import hashlib
import re
import time
import traceback
import uuid
from datetime import datetime, timedelta
from typing import Any, List, Dict, Tuple, Optional
from urllib.parse import parse_qs, quote, urlparse

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from lxml import etree

from app.sdk.config import settings
from app.sdk.network import SitesHelper
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.schemas.types import MessageType
from app.sdk.network import RequestUtils


class TangPingHelper(_PluginBase):
    # ==================== 插件元数据 ====================
    plugin_name = "躺平PT助手"
    plugin_desc = "躺平PT自动领红包、抽奖累加器与勋章领取。\n支持自动领取红包、循环抽奖、自动领取魔力加成≥0的可领取勋章，各功能独立开关与定时，每日统计数据按天清除。"
    plugin_icon = "tangping.png"
    plugin_version = "2.0.0"
    plugin_author = "liheji"
    author_url = "https://github.com/liheji"
    plugin_config_prefix = "tangpinghelper_"
    plugin_order = 20
    auth_level = 2

    # ==================== 常量 ====================
    REDPACKET_LATEST_PATH = "/api/redpacket/latest"
    REDPACKET_CLAIM_PATH = "/api/redpacket/claim"
    REDPACKET_ANTIBOT_CHALLENGE_PATH = "/api/redpacket/antibot/challenge"
    REDPACKET_ANTIBOT_VERIFY_PATH = "/api/redpacket/antibot/verify"
    REDPACKET_ANTIBOT_DEVICE_KEY = "redpacket_antibot_device"
    REDPACKET_ANTIBOT_TOKEN_KEY = "redpacket_antibot_token"
    REDPACKET_DAILY_LIMIT_KEYWORDS = (
        "每天最多领", "每日领取上限", "今日领取上限", "今日上限",
        "每日上限", "超过领取上限", "今天最多领",
        "今日领取红包已达上限", "每天领取上限",
    )
    REDPACKET_SKIP_KEYWORDS = (
        "已经领取", "已领取", "抢完", "领完", "已过期",
        "不存在", "已售罄", "没有剩余", "已达上限",
    )
    LOTTERY_PAGE_PATH = "/omnibot_lottery.php"
    LOTTERY_DRAW_PATH = "/web/omnibot/lottery/draw"
    LOTTERY_DELAY = 5  # 固定每轮间隔（秒）
    LOTTERY_REQUEST_TIMEOUT = 120  # 批量抽奖耗时较长，避免服务端已执行但客户端提前断开
    MESSAGE_PAGE_PATH = "/messages.php"
    MESSAGE_DELETE_BATCH_SIZE = 10
    MESSAGE_DELETE_DELAY = 0.1  # 每批删除间隔（秒）
    MEDAL_PAGE_PATH = "/medal.php"
    MEDAL_AJAX_PATH = "/ajax.php"
    MEDAL_DELAY = 1.2  # 每次领取间隔（秒）
    MEDAL_MAX_PAGES = 200  # 分页安全上限

    # ==================== 私有属性 ====================
    _scheduler: Optional[BackgroundScheduler] = None

    # 配置属性
    _enabled: bool = False
    _notify: bool = False

    # 各功能独立开关
    _enabled_lottery: bool = False
    _enabled_redpacket: bool = False
    _enabled_medal: bool = False
    _delete_redpacket_messages: bool = True
    _delete_lottery_messages: bool = True

    # 各功能独立 cron
    _cron_lottery: str = ""
    _cron_redpacket: str = ""
    _cron_medal: str = ""

    # 各功能独立「立即」按钮
    _onlyonce_lottery: bool = False
    _onlyonce_redpacket: bool = False
    _onlyonce_medal: bool = False

    # ==================== 生命周期 ====================

    def init_plugin(self, config: dict = None):
        """初始化插件"""
        self.stop_service()

        if config:
            self._enabled = config.get("enabled", False)
            self._notify = config.get("notify", False)

            self._enabled_lottery = config.get("enabled_lottery", False)
            self._enabled_redpacket = config.get("enabled_redpacket", False)
            self._enabled_medal = config.get("enabled_medal", False)
            self._delete_redpacket_messages = config.get("delete_redpacket_messages", False)
            self._delete_lottery_messages = config.get("delete_lottery_messages", False)

            self._cron_lottery = config.get("cron_lottery") or "0 */6 * * *"
            self._cron_redpacket = config.get("cron_redpacket") or "*/10 * * * *"
            self._cron_medal = config.get("cron_medal") or "0 9 * * *"

            self._onlyonce_lottery = config.get("onlyonce_lottery", False)
            self._onlyonce_redpacket = config.get("onlyonce_redpacket", False)
            self._onlyonce_medal = config.get("onlyonce_medal", False)

            self.__update_config()

        # 站点自检：启用/立即运行前必须存在躺平PT站点，否则自动关闭并告警
        any_onlyonce = (self._onlyonce_lottery or self._onlyonce_redpacket
                        or self._onlyonce_medal)
        if self._enabled or any_onlyonce:
            if self._get_site_info(quiet=True) is None:
                logger.warning(
                    "[躺平PT助手] 未检测到躺平PT站点(tangpt.top)，"
                    "请先在站点管理中添加该站点及Cookie，插件已自动关闭"
                )
                self._enabled = False
                self._onlyonce_lottery = False
                self._onlyonce_redpacket = False
                self._onlyonce_medal = False
                self.__update_config()

        # 检查是否需要立即运行
        any_onlyonce = (self._onlyonce_lottery or self._onlyonce_redpacket
                        or self._onlyonce_medal)
        if self._enabled or any_onlyonce:
            if any_onlyonce:
                # 在重置前捕获需要执行的模块
                do_lottery = self._onlyonce_lottery
                do_redpacket = self._onlyonce_redpacket
                do_medal = self._onlyonce_medal

                # 立即重置开关
                self._onlyonce_lottery = False
                self._onlyonce_redpacket = False
                self._onlyonce_medal = False
                self.__update_config()

                # 调度执行（用闭包捕获的变量）
                self._scheduler = BackgroundScheduler(timezone=settings.TZ)
                logger.info("躺平PT助手服务启动，立即运行一次")
                self._scheduler.add_job(
                    func=self._run_immediate,
                    kwargs={
                        "do_lottery": do_lottery,
                        "do_redpacket": do_redpacket,
                        "do_medal": do_medal,
                    },
                    trigger='date',
                    run_date=datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3),
                    name="躺平PT助手"
                )
                if self._scheduler.get_jobs():
                    self._scheduler.print_jobs()
                    self._scheduler.start()

    def get_state(self) -> bool:
        return self._enabled

    def stop_service(self):
        """退出插件"""
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._scheduler.shutdown(wait=False)
                self._scheduler = None
        except Exception as e:
            logger.error(f"退出插件失败：{str(e)}")

    # ==================== 配置持久化 ====================

    def __update_config(self):
        """保存配置到持久化存储"""
        self.update_config({
            "enabled": self._enabled,
            "notify": self._notify,
            "enabled_lottery": self._enabled_lottery,
            "enabled_redpacket": self._enabled_redpacket,
            "enabled_medal": self._enabled_medal,
            "delete_redpacket_messages": self._delete_redpacket_messages,
            "delete_lottery_messages": self._delete_lottery_messages,
            "cron_lottery": self._cron_lottery,
            "cron_redpacket": self._cron_redpacket,
            "cron_medal": self._cron_medal,
            "onlyonce_lottery": self._onlyonce_lottery,
            "onlyonce_redpacket": self._onlyonce_redpacket,
            "onlyonce_medal": self._onlyonce_medal,
        })

    # ==================== 站点信息获取 ====================

    @staticmethod
    def _match_tangpt(site: Dict) -> bool:
        """判断站点是否为躺平PT（域名匹配 tangpt.top）"""
        url = site.get("url", "")
        domain = site.get("domain", "")
        return "tangpt.top" in url or "tangpt.top" in domain

    def _get_site_info(self, quiet: bool = False) -> Optional[Dict]:
        """自动从站点助手匹配躺平PT站点（含 Cookie），无需手动选择"""
        try:
            indexers = SitesHelper().get_indexers()
            for site in indexers:
                if self._match_tangpt(site):
                    logger.info(f"自动匹配到躺平PT站点: {site.get('name')} ({site.get('url')})")
                    return site
        except Exception as e:
            logger.error(f"获取站点信息失败: {str(e)}")
            traceback.print_exc()
            return None

        if not quiet:
            logger.warning("未找到躺平PT站点（tangpt.top），请在站点管理中添加")
        return None

    def _get_base_url(self, site_info: Dict) -> str:
        """从站点信息提取 base URL"""
        url = site_info.get("url", "")
        if url:
            # 去除末尾斜杠和 attendance.php 等路径
            url = url.replace("attendance.php", "")
            url = url.rstrip("/")
        return url or "https://www.tangpt.top"

    def _make_get_request(self, site_info: Dict, path: str):
        """使用站点 Cookie 发起 GET 请求"""
        base_url = self._get_base_url(site_info)
        full_url = f"{base_url}{path}"
        cookies = site_info.get("cookie")
        ua = site_info.get("ua")
        proxies = settings.PROXY if site_info.get("proxy") else None

        return RequestUtils(
            cookies=cookies,
            ua=ua,
            proxies=proxies,
            timeout=60
        ).get_res(url=full_url)

    def _make_post_request(self, site_info: Dict, path: str, data: dict = None,
                           timeout: int = 60, extra_headers: dict = None):
        """使用站点 Cookie 发起 POST 请求"""
        base_url = self._get_base_url(site_info)
        full_url = f"{base_url}{path}"
        cookies = site_info.get("cookie")
        ua = site_info.get("ua")
        proxies = settings.PROXY if site_info.get("proxy") else None

        headers = {
            'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
            'X-Requested-With': 'XMLHttpRequest',
            'Accept': 'application/json, text/javascript, */*; q=0.01',
        }
        if extra_headers:
            headers.update(extra_headers)

        return RequestUtils(
            cookies=cookies,
            ua=ua,
            proxies=proxies,
            headers=headers,
            timeout=timeout
        ).post_res(url=full_url, data=data)

    # ==================== 数据键（按天） ====================

    @staticmethod
    def _parse_daily_max(msg: str):
        """从服务端上限消息中提取每日最大数量，如 '每天最多领100个' → 100"""
        m = re.search(r'每天最多领\s*(\d+)\s*个', msg)
        return int(m.group(1)) if m else None

    @staticmethod
    def _parse_server_claimed_count(msg: str):
        """从服务端上限消息提取今天已领取数量。"""
        m = re.search(r'今天已经领取\s*(\d+)\s*个', msg or "")
        return int(m.group(1)) if m else None

    @classmethod
    def _is_redpacket_daily_limit(cls, msg: str) -> bool:
        """判断消息是否为每日领取上限，而非单个红包抢完"""
        if not msg:
            return False
        if any(
            keyword in msg for keyword in cls.REDPACKET_DAILY_LIMIT_KEYWORDS
        ):
            return True
        return (
            ("今日" in msg or "今天" in msg or "每天" in msg)
            and "领取" in msg
            and "上限" in msg
        )

    @classmethod
    def _is_redpacket_unavailable(cls, msg: str) -> bool:
        """判断单个红包是否已抢完、已领取或已过期"""
        return bool(msg) and any(
            keyword in msg for keyword in cls.REDPACKET_SKIP_KEYWORDS
        )

    def _today_key(self, prefix: str) -> str:
        """生成按天的存储键"""
        today = datetime.now().strftime("%Y-%m-%d")
        return f"{prefix}_{today}"

    def _clear_old_data(self):
        """清除非今日的统计数据"""
        prefixes = ["redpacket_stats", "lottery_stats", "medal_stats"]
        for prefix in prefixes:
            # 获取所有相关键（通过尝试昨天及以前的模式）
            for days_ago in range(1, 32):
                old_date = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
                old_key = f"{prefix}_{old_date}"
                old_data = self.get_data(old_key)
                if old_data is not None:
                    self.del_data(old_key)
                    logger.debug(f"已清除旧数据: {old_key}")

    def _get_redpacket_device(self) -> str:
        """获取持久化的红包设备标识。"""
        device = self.get_data(self.REDPACKET_ANTIBOT_DEVICE_KEY)
        if isinstance(device, str) and device:
            return device
        device = str(uuid.uuid4())
        self.save_data(self.REDPACKET_ANTIBOT_DEVICE_KEY, device)
        return device

    def _get_redpacket_token(self) -> Optional[Dict]:
        """读取仍在有效期和可用次数内的红包安全令牌。"""
        state = self.get_data(self.REDPACKET_ANTIBOT_TOKEN_KEY)
        if not isinstance(state, dict) or not state.get("token"):
            return None
        try:
            expires_at = float(state.get("expires_at") or 0)
            max_uses = int(state.get("max_uses") or 0)
            used = int(state.get("used") or 0)
        except (TypeError, ValueError):
            self.del_data(self.REDPACKET_ANTIBOT_TOKEN_KEY)
            return None
        if expires_at <= time.time() + 5 or max_uses <= 0 or used >= max_uses:
            self.del_data(self.REDPACKET_ANTIBOT_TOKEN_KEY)
            return None
        return state

    def _save_redpacket_token(self, data: Dict):
        self.save_data(self.REDPACKET_ANTIBOT_TOKEN_KEY, {
            "token": data.get("token"),
            "expires_at": data.get("expires_at"),
            "max_uses": data.get("max_uses"),
            "used": 0,
            "method": data.get("method", ""),
            "token_id": data.get("token_id", ""),
        })

    def _mark_redpacket_token_used(self):
        state = self.get_data(self.REDPACKET_ANTIBOT_TOKEN_KEY)
        if not isinstance(state, dict):
            return
        state["used"] = int(state.get("used", 0)) + 1
        if state["used"] >= int(state.get("max_uses", 0)):
            self.del_data(self.REDPACKET_ANTIBOT_TOKEN_KEY)
        else:
            self.save_data(self.REDPACKET_ANTIBOT_TOKEN_KEY, state)

    def _redpacket_request_headers(self, site_info: Dict,
                                   include_device: bool = False) -> Dict:
        base_url = self._get_base_url(site_info)
        parsed = urlparse(base_url)
        origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme else base_url
        headers = {
            "Origin": origin,
            "Referer": f"{base_url}/index.php",
        }
        state = self._get_redpacket_token()
        if state:
            headers["X-RedPacket-Device"] = self._get_redpacket_device()
            headers["X-RedPacket-Token"] = state["token"]
        elif include_device:
            headers["X-RedPacket-Device"] = self._get_redpacket_device()
        return headers

    @staticmethod
    def _redpacket_response_message(res, limit: int = 500) -> str:
        if res is None:
            return "无响应"
        text = getattr(res, "text", "") or ""
        if len(text) > limit:
            text = text[:limit] + "..."
        return f"HTTP {res.status_code}: {text}"

    @staticmethod
    def _solve_redpacket_pow(challenge_id: str, salt: str,
                             difficulty_bits: int) -> Optional[int]:
        if not challenge_id or not salt:
            return None
        bits = max(int(difficulty_bits or 0), 1)
        prefix = f"{salt}:{challenge_id}:"
        nonce = int(time.time() * 1000) % 1_000_000_000
        limit = min(nonce + 5_000_000, 2_147_483_647)
        while nonce < limit:
            digest = hashlib.sha256(f"{prefix}{nonce}".encode()).hexdigest()
            if int(digest, 16) >> (256 - bits) == 0:
                return nonce
            nonce += 1
        return None

    def _ensure_redpacket_antibot_token(
        self, site_info: Dict
    ) -> Tuple[bool, str]:
        """处理 RedPacket 428 安全验证并获取可复用令牌。"""
        headers = self._redpacket_request_headers(site_info, include_device=True)
        challenge_res = self._make_post_request(
            site_info,
            self.REDPACKET_ANTIBOT_CHALLENGE_PATH,
            data={"fallback": 1},
            extra_headers=headers,
        )
        if challenge_res is None or challenge_res.status_code != 200:
            return False, (
                "获取红包安全验证失败："
                + self._redpacket_response_message(challenge_res)
            )
        try:
            challenge = challenge_res.json() or {}
        except Exception:
            return False, "红包安全验证响应解析失败"

        mode = challenge.get("mode")
        logger.info(f"[红包] 安全验证模式: {mode or '未知'}")
        if mode == "disabled":
            return True, ""
        if mode != "pow":
            if mode == "turnstile":
                return False, "红包需要 Turnstile 人机验证，MoviePilot 无法自动完成"
            return False, f"不支持的红包安全验证模式: {mode or '未知'}"
        if challenge.get("require_confirm"):
            return False, "红包安全验证要求人工确认，已跳过自动领取"

        challenge_id = str(challenge.get("challenge_id") or "")
        salt = str(challenge.get("salt") or "")
        nonce = self._solve_redpacket_pow(
            challenge_id,
            salt,
            int(challenge.get("difficulty_bits") or 0),
        )
        if nonce is None:
            return False, "红包 PoW 安全验证求解失败"
        logger.info(
            f"[红包] PoW 安全验证已求解，难度 {challenge.get('difficulty_bits')} bits"
        )

        verify_res = self._make_post_request(
            site_info,
            self.REDPACKET_ANTIBOT_VERIFY_PATH,
            data={
                "challenge_id": challenge_id,
                "mode": "pow",
                "nonce": nonce,
                "confirm": 0,
            },
            extra_headers=headers,
        )
        if verify_res is None or verify_res.status_code != 200:
            return False, (
                "红包安全验证失败："
                + self._redpacket_response_message(verify_res)
            )
        try:
            verified = verify_res.json() or {}
        except Exception:
            return False, "红包安全验证结果解析失败"
        if not verified.get("ok") or not verified.get("token"):
            return False, verified.get("message") or "红包安全验证未通过"
        self._save_redpacket_token(verified)
        logger.info("[红包] 安全验证通过，已保存临时领取令牌")
        return True, ""

    def _claim_redpacket(
        self, site_info: Dict, packet_id: int
    ) -> Tuple[Optional[Any], str]:
        """领取红包；遇到 428 时完成安全验证并重试一次。"""
        headers = self._redpacket_request_headers(site_info)
        claim_res = self._make_post_request(
            site_info,
            self.REDPACKET_CLAIM_PATH,
            data={"packet_id": packet_id},
            extra_headers=headers,
        )
        if claim_res is not None and claim_res.status_code == 428:
            logger.warning(
                f"[红包] {packet_id} 需要安全验证，响应: "
                f"{self._redpacket_response_message(claim_res)}"
            )
            self.del_data(self.REDPACKET_ANTIBOT_TOKEN_KEY)
            verified, reason = self._ensure_redpacket_antibot_token(site_info)
            if not verified:
                return None, reason
            headers = self._redpacket_request_headers(site_info)
            claim_res = self._make_post_request(
                site_info,
                self.REDPACKET_CLAIM_PATH,
                data={"packet_id": packet_id},
                extra_headers=headers,
            )
            if claim_res is not None and claim_res.status_code == 428:
                return None, (
                    "红包安全验证后仍返回 428："
                    + self._redpacket_response_message(claim_res)
                )
        if claim_res is not None and claim_res.status_code == 200:
            self._mark_redpacket_token_used()
        return claim_res, ""

    # ==================== 通用页面解析 ====================

    @staticmethod
    def _node_text(node) -> str:
        """提取 lxml 节点文本并归一化空白"""
        if node is None:
            return ""
        return " ".join(text.strip() for text in node.itertext() if text.strip())

    @staticmethod
    def _parse_percent(value: str) -> Optional[float]:
        """解析百分比文本，如 '1%' -> 1.0，'-5%' -> -5.0"""
        if not value:
            return None
        text = (
            str(value).strip()
            .replace("％", "").replace("%", "")
            .replace("＋", "+").replace("－", "-").replace("−", "-")
            .replace(",", "").strip()
        )
        try:
            return float(text)
        except ValueError:
            return None

    def _run_redpacket(self, site_info: Dict) -> Dict:
        """执行红包领取，并在 finally 中批量删除本次捕获的红包消息 ID。"""
        stats = None
        try:
            stats = self._run_redpacket_core(site_info)
            return stats
        finally:
            message_ids = (stats or {}).get("message_ids", [])
            if self._delete_redpacket_messages and message_ids:
                try:
                    self._delete_message_ids(site_info, message_ids, "红包")
                except Exception as e:
                    logger.warning(
                        f"[消息清理] 清理红包消息失败，已跳过: {e}"
                    )

    def _run_redpacket_core(self, site_info: Dict) -> Dict:
        """
        自动领红包核心逻辑。
        返回统计信息字典。
        """
        stats = {
            "claimed_count": 0,
            "total_magic": 0,
            "daily_limit_reached": False,
            "limit_reason": "",
            "errors": [],
            "message_ids": [],
        }

        # 加载今日已有累计（固定键，避免跨午夜不一致）
        date_key = self._today_key("redpacket_stats")
        today_stats = self.get_data(date_key) or {}
        claimed_count = today_stats.get("claimed_count", 0)
        total_magic = today_stats.get("total_magic", 0)
        initial_claimed_count = claimed_count
        initial_total_magic = total_magic
        daily_limit = today_stats.get("daily_limit_reached", False)
        daily_max = today_stats.get("daily_max", 0)
        limit_reason = today_stats.get("limit_reason", "")
        server_reconciled_count = today_stats.get("server_reconciled_count", 0)
        stats["server_reconciled_count"] = server_reconciled_count

        server_claimed_count = self._parse_server_claimed_count(limit_reason)
        if server_claimed_count is not None and server_claimed_count > claimed_count:
            missing = server_claimed_count - claimed_count
            logger.warning(
                f"[红包] 服务端记录今日已领 {server_claimed_count} 个，"
                f"本地少记 {missing} 个，已按服务端数量校正"
            )
            claimed_count = server_claimed_count
            server_reconciled_count += missing
            stats["claimed_count"] = claimed_count
            stats["server_reconciled_count"] = server_reconciled_count
            self.save_data(date_key, {
                **today_stats,
                "claimed_count": claimed_count,
                "server_reconciled_count": server_reconciled_count,
            })

        # 旧版本把“红包已经抢完”等 422 误记为每日上限，自动清理
        if daily_limit and not self._is_redpacket_daily_limit(limit_reason):
            logger.warning(
                f"[红包] 检测到无效上限标记（{limit_reason or '无原因'}），自动重置"
            )
            daily_limit = False
            daily_max = 0
            limit_reason = ""
            self.save_data(date_key, {
                "claimed_count": claimed_count,
                "total_magic": total_magic,
                "daily_limit_reached": False,
                "daily_max": 0,
                "limit_reason": "",
                "last_run": today_stats.get("last_run", ""),
            })

        # 只信任服务端明确返回的每日上限，不自行假设固定数量。
        limit_reached = daily_limit or (daily_max > 0 and claimed_count >= daily_max)
        if limit_reached:
            logger.info("[红包] 今日已达领取上限，跳过")
            # 脏数据恢复：标记为 False 时，强制修复持久化
            if not daily_limit:
                self.save_data(date_key, {
                    "claimed_count": claimed_count,
                    "total_magic": total_magic,
                    "daily_limit_reached": True,
                    "daily_max": claimed_count,
                    "limit_reason": limit_reason,
                    "last_run": today_stats.get("last_run", ""),
                })
            return {
                "claimed_count": claimed_count,
                "total_magic": total_magic,
                "daily_limit_reached": True,
                "limit_reason": limit_reason,
                "last_run": today_stats.get("last_run", ""),
                "errors": [],
                "run_claimed_count": 0,
                "run_magic": 0,
                "server_reconciled_count": server_reconciled_count,
            }

        max_rounds = 200  # 安全上限，允许跨过多个已领完红包
        round_num = 0
        skipped_packet_ids = set()

        while round_num < max_rounds and not daily_limit:
            current_date_key = self._today_key("redpacket_stats")
            if current_date_key != date_key:
                self.save_data(date_key, {
                    "claimed_count": claimed_count,
                    "total_magic": total_magic,
                    "daily_limit_reached": (
                        daily_limit or stats["daily_limit_reached"]
                    ),
                    "daily_max": stats.get("daily_max") or daily_max,
                    "limit_reason": stats.get("limit_reason") or limit_reason,
                    "server_reconciled_count": stats["server_reconciled_count"],
                    "last_run": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })
                date_key = current_date_key
                today_stats = self.get_data(date_key) or {}
                claimed_count = today_stats.get("claimed_count", 0)
                total_magic = today_stats.get("total_magic", 0)
                daily_limit = today_stats.get("daily_limit_reached", False)
                daily_max = today_stats.get("daily_max", 0)
                limit_reason = today_stats.get("limit_reason", "")
                server_reconciled_count = today_stats.get(
                    "server_reconciled_count", 0
                )
                stats["claimed_count"] = claimed_count
                stats["total_magic"] = total_magic
                stats["daily_limit_reached"] = daily_limit
                stats["limit_reason"] = limit_reason
                stats["server_reconciled_count"] = server_reconciled_count
                if today_stats.get("daily_max"):
                    stats["daily_max"] = daily_max
                logger.info(
                    f"[红包] 日期已切换，开始新一天统计: {date_key}"
                )
                if daily_limit:
                    break

            round_num += 1
            logger.info(f"[红包] 第 {round_num} 轮查询...")

            # 1. 获取最新红包
            res = self._make_get_request(site_info, self.REDPACKET_LATEST_PATH)
            if res is None:
                msg = "获取红包列表失败：无响应"
                logger.warning(f"[红包] {msg}")
                stats["errors"].append(msg)
                break

            if res.status_code != 200:
                msg = f"获取红包列表失败：HTTP {res.status_code}"
                logger.warning(f"[红包] {msg}")
                stats["errors"].append(msg)
                break

            try:
                data = res.json()
            except Exception as e:
                msg = f"解析红包响应失败: {str(e)}"
                logger.warning(f"[红包] {msg}")
                stats["errors"].append(msg)
                break

            if not data or not data.get("ok"):
                logger.info("[红包] 当前无可用红包，结束查询")
                break

            items = data.get("items", [])
            if not isinstance(items, list) or len(items) == 0:
                logger.info("[红包] 红包列表为空，结束查询")
                break
            items = [
                item for item in items
                if (
                    item.get("id") not in skipped_packet_ids
                    and (
                        item.get("remain_count") is None
                        or int(item.get("remain_count") or 0) > 0
                    )
                )
            ]
            if not items:
                logger.info("[红包] 当前无可用红包，结束查询")
                break

            # 2. 取第一个红包领取
            packet = items[0]
            packet_id = packet.get("id")
            sender = packet.get("sender", "未知")
            logger.info(f"[红包] 发现红包 ID={packet_id} 发送者={sender}")

            claim_res, antibot_error = self._claim_redpacket(site_info, packet_id)

            if antibot_error:
                logger.warning(f"[红包] {antibot_error}")
                stats["errors"].append(antibot_error)
                break

            if claim_res is None:
                msg = f"领取红包 {packet_id} 失败：无响应"
                logger.warning(f"[红包] {msg}")
                stats["errors"].append(msg)
                break

            # 3. 处理领取结果
            if claim_res.status_code == 422:
                try:
                    resp_data = claim_res.json()
                    resp_msg = resp_data.get("message") or resp_data.get("msg") or ""
                except Exception:
                    resp_msg = ""

                if self._is_redpacket_daily_limit(resp_msg):
                    logger.warning(f"[红包] 每日上限已达到: {resp_msg}")
                    stats["daily_limit_reached"] = True
                    stats["limit_reason"] = resp_msg
                    stats["daily_max"] = (
                        self._parse_daily_max(resp_msg) or claimed_count
                    )
                    server_claimed_count = self._parse_server_claimed_count(resp_msg)
                    if (
                        server_claimed_count is not None
                        and server_claimed_count > claimed_count
                    ):
                        stats["server_reconciled_count"] += (
                            server_claimed_count - claimed_count
                        )
                        claimed_count = server_claimed_count
                    daily_limit = True
                    break

                logger.info(
                    f"[红包] 红包 {packet_id} 不可领取: "
                    f"{resp_msg or 'HTTP 422'}，跳过"
                )
                skipped_packet_ids.add(packet_id)
                if not self._is_redpacket_unavailable(resp_msg):
                    stats["errors"].append(
                        f"领取失败: {resp_msg or 'HTTP 422'}"
                    )
                time.sleep(1.2)
                continue

            if claim_res.status_code != 200:
                msg = (
                    f"领取红包 {packet_id} 失败："
                    f"{self._redpacket_response_message(claim_res)}"
                )
                logger.warning(f"[红包] {msg}")
                stats["errors"].append(msg)
                break

            try:
                claim_data = claim_res.json()
            except Exception as e:
                msg = f"解析领取响应失败: {str(e)}"
                logger.warning(f"[红包] {msg}")
                stats["errors"].append(msg)
                continue

            # 4. 判断领取结果
            if claim_data.get("ok"):
                magic = claim_data.get("magic_amount", 0)
                remain = claim_data.get("remain_count", 0)
                claimed_count += 1
                total_magic += magic
                claimed_packet_id = int(packet_id)
                if self._delete_redpacket_messages:
                    message_id = self._capture_redpacket_message_id(
                        site_info, claimed_packet_id
                    )
                    if (
                        message_id is not None
                        and message_id not in stats["message_ids"]
                    ):
                        stats["message_ids"].append(message_id)
                logger.info(
                    f"[红包] ✅ 领取成功，获得魔力:{magic}，剩余次数:{remain}，累计:{claimed_count}个/{total_magic}魔力")

                if remain == 0:
                    logger.info(
                        f"[红包] 红包 {packet_id} 已领完，继续查询下一个红包"
                    )
                    skipped_packet_ids.add(packet_id)
                    continue
            else:
                msg = claim_data.get("message", "")
                logger.info(f"[红包] ⚠️ 领取返回异常: {msg}")

                if self._is_redpacket_daily_limit(msg):
                    stats["daily_limit_reached"] = True
                    stats["limit_reason"] = msg
                    stats["daily_max"] = self._parse_daily_max(msg) or claimed_count
                    server_claimed_count = self._parse_server_claimed_count(msg)
                    if (
                        server_claimed_count is not None
                        and server_claimed_count > claimed_count
                    ):
                        stats["server_reconciled_count"] += (
                            server_claimed_count - claimed_count
                        )
                        claimed_count = server_claimed_count
                    daily_limit = True
                    break

                if self._is_redpacket_unavailable(msg):
                    logger.info(f"[红包] 红包 {packet_id} 已处理，跳过")
                    skipped_packet_ids.add(packet_id)
                else:
                    stats["errors"].append(f"领取失败: {msg}")
                    break

            # 5. 间隔等待
            time.sleep(1.2)

        if round_num >= max_rounds:
            logger.warning("[红包] 达到最大轮次限制，强制停止")

        stats["claimed_count"] = claimed_count
        stats["total_magic"] = total_magic
        stats["run_claimed_count"] = claimed_count - initial_claimed_count
        stats["run_magic"] = total_magic - initial_total_magic
        stats["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # 保存今日累计数据（复用入口处固定的键）
        self.save_data(date_key, {
            "claimed_count": claimed_count,
            "total_magic": total_magic,
            "daily_limit_reached": daily_limit or stats["daily_limit_reached"],
            "daily_max": stats.get("daily_max") or daily_max,
            "limit_reason": stats.get("limit_reason") or limit_reason,
            "server_reconciled_count": stats["server_reconciled_count"],
            "last_run": stats["last_run"],
        })

        logger.info(
            f"[红包] 本次完成：本次领取 {stats['run_claimed_count']} 个，"
            f"魔力 +{stats['run_magic']}；今日累计 {claimed_count} 个，"
            f"{total_magic} 魔力"
        )
        return stats

    # ==================== 抽奖模块 ====================

    def _parse_lottery_remaining(self, html: str) -> int:
        """从抽奖页面 HTML 解析今日剩余可抽次数"""
        if not html:
            return -1

        root = etree.HTML(html)
        if root is None:
            return -1

        scripts = root.xpath("//script")
        # 优先从 JS 状态对象解析
        for script in scripts:
            m = re.search(r'"dailyDrawRemaining"\s*:\s*(\d+)', self._node_text(script))
            if m:
                remaining = int(m.group(1))
                logger.info(f"[抽奖] 今日剩余抽奖次数: {remaining}")
                return remaining

        # 备选：从页面文案解析（保留脚本内文案兜底）
        texts = [self._node_text(root)]
        texts.extend(self._node_text(script) for script in scripts)
        for text in texts:
            m = re.search(r'今天还可以抽\s*(\d+)\s*次', text)
            if m:
                remaining = int(m.group(1))
                logger.info(f"[抽奖] 今日剩余抽奖次数(文案): {remaining}")
                return remaining
        logger.warning("[抽奖] 无法解析剩余抽奖次数")
        return -1

    @staticmethod
    def _parse_human_number(value: str) -> Optional[float]:
        """解析带千分位和 K/M/B、万/亿 单位的数值。"""
        if value is None:
            return None
        text = str(value).strip().replace(",", "").replace("，", "")
        match = re.search(r'([+-]?\d+(?:\.\d+)?)\s*([KMBkmb万亿]?)', text)
        if not match:
            return None
        multipliers = {
            "K": 1_000, "M": 1_000_000, "B": 1_000_000_000,
            "万": 10_000, "亿": 100_000_000,
        }
        return float(match.group(1)) * multipliers.get(match.group(2).upper(), 1)

    def _parse_lottery_balance(self, html: str) -> Optional[float]:
        """从抽奖首屏解析用户魔力余额。"""
        if not html:
            return None

        root = etree.HTML(html)
        if root is None:
            return None

        nodes = root.xpath(
            "//*["
            "@id='userbonus' or @id='user_bonus' or @id='user-bonus' "
            "or @id='bonus_balance' or @id='user_balance' "
            "or contains(concat(' ', normalize-space(@class), ' '), ' user-bonus ') "
            "or contains(concat(' ', normalize-space(@class), ' '), ' user_bonus ')"
            "]"
        )
        for node in nodes:
            for raw_value in (
                self._node_text(node),
                node.get("data-balance"),
                node.get("data-bonus"),
                node.get("data-user-bonus"),
            ):
                value = self._parse_human_number(raw_value)
                if value is not None:
                    return value

        scripts = root.xpath("//script")
        for script in scripts:
            text = self._node_text(script)
            match = re.search(
                r'(?:"|\')?(?:user_bonus|userBonus|bonus_balance)(?:"|\')?'
                r'\s*[:=]\s*["\']?([+-]?\d[\d,]*(?:\.\d+)?\s*[KMBkmb万亿]?)',
                text,
            )
            if match:
                value = self._parse_human_number(match.group(1))
                if value is not None:
                    return value

        # 仅在明确的用户信息区域中匹配“魔力值”，避免误取奖池中的魔力数值。
        for node in root.xpath(
            "//*[@id='info_block' or @id='userinfo' or @id='user-info' "
            "or contains(concat(' ', normalize-space(@class), ' '), ' user-info ')]"
        ):
            match = re.search(
                r'魔力值\s*(?:\[\s*使用\s*[:：]\s*)?'
                r'([+-]?\d[\d,]*(?:\.\d+)?\s*[KMBkmb万亿]?)',
                self._node_text(node),
            )
            if match:
                value = self._parse_human_number(match.group(1))
                if value is not None:
                    return value
        return None

    @staticmethod
    def _parse_message_ids(html: str, title: str) -> List[int]:
        """从消息搜索结果中提取标题完全匹配的消息 ID。"""
        if not html:
            return []

        root = etree.HTML(html)
        if root is None:
            return []

        message_ids = []
        seen = set()
        for anchor in root.xpath(
            "//a[contains(@href, 'action=viewmessage')]"
        ):
            if TangPingHelper._node_text(anchor) != title:
                continue
            query = parse_qs(urlparse(anchor.get("href") or "").query)
            raw_id = next(iter(query.get("id") or []), "")
            if not raw_id.isdigit():
                continue
            message_id = int(raw_id)
            if message_id not in seen:
                seen.add(message_id)
                message_ids.append(message_id)
        return message_ids

    def _find_message_ids(
        self, site_info: Dict, keyword: str, title: str,
        place: str, label: str
    ) -> Optional[List[int]]:
        search_path = (
            f"{self.MESSAGE_PAGE_PATH}?action=viewmailbox"
            f"&keyword={quote(keyword, safe='')}&place={place}&box=1"
        )
        try:
            res = self._make_get_request(site_info, search_path)
        except Exception as e:
            logger.warning(f"[消息清理] 查询{label}消息失败: {e}")
            return None
        if res is None or res.status_code != 200:
            status = res.status_code if res is not None else "无响应"
            logger.warning(f"[消息清理] 查询{label}消息失败: HTTP {status}")
            return None
        return self._parse_message_ids(res.text or "", title)

    def _delete_message_ids(
        self, site_info: Dict, message_ids: List[int], label: str
    ) -> Dict[str, int]:
        stats = {"deleted": 0, "failed": 0}
        unique_ids = list(dict.fromkeys(int(item) for item in message_ids))
        for offset in range(0, len(unique_ids), self.MESSAGE_DELETE_BATCH_SIZE):
            batch = unique_ids[offset:offset + self.MESSAGE_DELETE_BATCH_SIZE]
            data = {
                "action": "moveordel",
                "messages[]": [str(message_id) for message_id in batch],
                "delete": "删除",
                "box": "1",
            }
            try:
                res = self._make_post_request(
                    site_info, self.MESSAGE_PAGE_PATH, data=data
                )
            except Exception as e:
                res = None
                reason = str(e)
            else:
                reason = (
                    f"HTTP {res.status_code}" if res is not None else "无响应"
                )

            if res is not None and 0 < res.status_code < 400:
                stats["deleted"] += len(batch)
            else:
                stats["failed"] += len(batch)
                logger.warning(
                    f"[消息清理] 批量删除{label}消息失败: {reason}，"
                    f"IDs={batch}"
                )
            if offset + self.MESSAGE_DELETE_BATCH_SIZE < len(unique_ids):
                time.sleep(self.MESSAGE_DELETE_DELAY)
        return stats

    def _capture_redpacket_message_id(
        self, site_info: Dict, packet_id: int
    ) -> Optional[int]:
        """领取成功后立即捕获对应的红包消息 ID，失败不影响继续领取。"""
        title = f"您领取了红包 #{packet_id}"
        message_ids = self._find_message_ids(
            site_info,
            str(packet_id),
            title,
            "body",
            f"红包 {packet_id}",
        )
        if message_ids is None:
            return None
        if not message_ids:
            logger.warning(
                f"[消息清理] 未找到红包 {packet_id} 的领取消息，已跳过"
            )
            return None
        return max(message_ids)

    def _capture_latest_lottery_message_id(
        self, site_info: Dict
    ) -> Optional[int]:
        """每次抽奖成功后立即捕获最新一条抽奖汇总消息 ID。"""
        message_ids = self._find_message_ids(
            site_info,
            "站内抽奖结果汇总",
            "站内抽奖结果汇总",
            "title",
            "抽奖",
        )
        if message_ids is None:
            return None
        if not message_ids:
            logger.warning("[消息清理] 未找到本次抽奖汇总消息，已跳过")
            return None
        return max(message_ids)

    def _run_lottery(self, site_info: Dict) -> Dict:
        """执行抽奖，并在 finally 中批量删除本次捕获的抽奖消息 ID。"""
        stats = None
        try:
            stats = self._run_lottery_core(site_info)
            return stats
        finally:
            message_ids = (stats or {}).get("message_ids", [])
            if self._delete_lottery_messages and message_ids:
                try:
                    self._delete_message_ids(site_info, message_ids, "抽奖")
                except Exception as e:
                    logger.warning(
                        f"[消息清理] 清理抽奖消息失败，已跳过: {e}"
                    )

    def _run_lottery_core(self, site_info: Dict) -> Dict:
        """
        抽奖累加器核心逻辑。
        1. 先抓 omnibot_lottery.php 解析今日剩余次数
        2. 每次请求抽 100 次，循环直到 ok=false（次数用完）
        3. 固定间隔 5 秒
        """
        # 加载今日已有累计（固定键，避免跨午夜不一致）
        date_key = self._today_key("lottery_stats")
        today_stats = self.get_data(date_key) or {}
        # 旧版统计缺少可信首屏余额或无回执记账，升级后重建当日数据。
        if today_stats and today_stats.get("data_version", 1) < 8:
            logger.warning("[抽奖] 检测到旧版统计口径，重建今日抽奖数据")
            today_stats = {}
        total_draws = today_stats.get("total_draws", 0)
        total_cost = today_stats.get("total_cost", 0)
        total_compensated = today_stats.get("total_compensated", 0)
        total_awarded = today_stats.get("total_awarded", 0)
        summary_acc = today_stats.get("summary", {})
        balance_before = today_stats.get("balance_before")
        balance_before_estimated = today_stats.get("balance_before_estimated", False)
        cost_per_draw = today_stats.get("cost_per_draw", 0)
        unconfirmed_count = today_stats.get("unconfirmed_count", 0)
        unconfirmed_draws = today_stats.get("unconfirmed_draws", 0)
        unconfirmed_draws_without_cost = today_stats.get(
            "unconfirmed_draws_without_cost", 0
        )
        incomplete = today_stats.get("incomplete", False)

        stats = {
            "request_count": today_stats.get("request_count", 0),
            "total_draws": total_draws,
            "total_cost": total_cost,
            "total_compensated": total_compensated,
            "total_awarded": total_awarded,
            "balance_before": balance_before,
            "balance_before_estimated": balance_before_estimated,
            "first_bonus_after": today_stats.get("first_bonus_after"),
            "last_bonus_after": today_stats.get("last_bonus_after"),
            "summary": summary_acc,
            "net_change": None,
            "net_change_estimated": True,
            "unconfirmed_count": unconfirmed_count,
            "unconfirmed_draws": unconfirmed_draws,
            "unconfirmed_draws_without_cost": unconfirmed_draws_without_cost,
            "incomplete": incomplete,
            "errors": [],
            "message_ids": [],
            "stopped_early": False,
            "stop_reason": "",
            "start_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        # 先获取抽奖页面，检查剩余次数
        logger.info("[抽奖] 获取抽奖页面...")
        page_html = None
        try:
            res = self._make_get_request(site_info, self.LOTTERY_PAGE_PATH)
            if res and res.status_code == 200:
                page_html = res.text
        except Exception as e:
            logger.warning(f"[抽奖] 获取抽奖页面失败: {str(e)}")

        page_balance = self._parse_lottery_balance(page_html or "")
        if page_balance is not None and balance_before is None:
            balance_before = page_balance
            balance_before_estimated = False
            logger.info(f"[抽奖] 抽奖前余额: {page_balance}")
        elif page_html and balance_before is None:
            logger.warning("[抽奖] 无法从首屏解析余额，将在首次成功回执后使用估算值")

        remaining = self._parse_lottery_remaining(page_html or "")
        if remaining == 0:
            logger.info("[抽奖] 今日剩余抽奖次数为 0，跳过")
            stats["stop_reason"] = "今日次数已用完"
            return stats
        if remaining > 0:
            logger.info(f"[抽奖] 今日还可抽 {remaining} 次，开始循环")

        # 合法的抽奖档位（服务器仅接受这些值）
        VALID_DRAW_COUNTS = [100, 50, 20, 10, 1]

        i = 0
        while True:
            i += 1
            # 根据剩余次数自适应 count：选 ≤ remaining 的最大合法档位
            if remaining > 0:
                batch = next((c for c in VALID_DRAW_COUNTS if c <= remaining), 1)
            else:
                batch = 100
            remaining_before = remaining
            logger.info(f"[抽奖] 第 {i} 次请求（count={batch}）...")

            stats["request_count"] += 1
            res = self._make_post_request(
                site_info,
                self.LOTTERY_DRAW_PATH,
                data={"count": batch},
                timeout=self.LOTTERY_REQUEST_TIMEOUT,
            )

            if res is None:
                msg = f"第 {i} 次请求失败：无响应"
                logger.warning(f"[抽奖] {msg}")
                stats["errors"].append(msg)
                stats["incomplete"] = True
                time.sleep(3)

                # 请求可能已在服务端执行。通过抽奖页剩余次数核对，
                # 确认已执行后再继续，避免盲目重试导致重复扣费。
                reconciled_remaining = -1
                try:
                    check_res = self._make_get_request(site_info, self.LOTTERY_PAGE_PATH)
                    if check_res and check_res.status_code == 200:
                        reconciled_remaining = self._parse_lottery_remaining(check_res.text or "")
                except Exception as e:
                    logger.warning(f"[抽奖] 无响应请求核对失败: {str(e)}")

                if 0 <= reconciled_remaining < remaining_before:
                    consumed = min(batch, remaining_before - reconciled_remaining)
                    unconfirmed_draws += consumed
                    unconfirmed_count += 1
                    total_draws += consumed
                    if cost_per_draw > 0:
                        total_cost += consumed * cost_per_draw
                    else:
                        unconfirmed_draws_without_cost += consumed
                    stats["unconfirmed_draws"] = unconfirmed_draws
                    stats["unconfirmed_draws_without_cost"] = (
                        unconfirmed_draws_without_cost
                    )
                    stats["unconfirmed_count"] = unconfirmed_count
                    stats["total_draws"] = total_draws
                    stats["total_cost"] = total_cost
                    remaining = reconciled_remaining
                    logger.warning(
                        f"[抽奖] 无响应请求已由服务端执行 {consumed} 次，"
                        "已按已知单价补记消耗；奖励明细不完整"
                    )
                    if remaining <= 0:
                        stats["stopped_early"] = True
                        stats["stop_reason"] = "服务端已无可抽次数，且存在无回执批次"
                        break
                    continue

                stats["stopped_early"] = True
                stats["stop_reason"] = "抽奖请求无响应，已停止以避免重复抽奖"
                break

            try:
                data = res.json()
            except Exception as e:
                msg = f"第 {i} 次解析响应失败: {str(e)}"
                logger.warning(f"[抽奖] {msg}")
                stats["errors"].append(msg)
                stats["stopped_early"] = True
                stats["stop_reason"] = msg
                break

            ok = data.get("ok")

            if ok is True:
                if self._delete_lottery_messages:
                    message_id = self._capture_latest_lottery_message_id(
                        site_info
                    )
                    if (
                        message_id is not None
                        and message_id not in stats["message_ids"]
                    ):
                        stats["message_ids"].append(message_id)
                draw_count = data.get("draw_count", 0)
                cost = data.get("total_cost", 0)
                compensated = data.get("total_compensated_bonus", 0)
                awarded = 0
                bonus_after = data.get("user_bonus_after")

                total_draws += draw_count
                total_cost += cost
                total_compensated += compensated

                if stats["first_bonus_after"] is None and bonus_after is not None:
                    stats["first_bonus_after"] = bonus_after
                if bonus_after is not None:
                    stats["last_bonus_after"] = bonus_after

                results = data.get("results")
                if not isinstance(results, list) or not results:
                    msg = "抽奖响应缺少 results 结构化明细"
                    logger.warning(f"[抽奖] {msg}")
                    stats["errors"].append(msg)
                    stats["incomplete"] = True
                    stats["stopped_early"] = True
                    stats["stop_reason"] = msg
                    break

                # 结构化结果最可靠：bonus_delta 含补偿，扣除 comp_bonus 后才是实际奖励。
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    try:
                        bonus_delta = float(item.get("bonus_delta") or 0)
                        comp_bonus = float(item.get("comp_bonus") or 0)
                    except (TypeError, ValueError):
                        continue
                    awarded += max(0, bonus_delta - comp_bonus)
                    for entry in item.get("summary_entries") or []:
                        if not isinstance(entry, dict):
                            continue
                        label = str(entry.get("label") or "").strip()
                        if not label:
                            continue
                        try:
                            amount = float(entry.get("amount") or 0)
                        except (TypeError, ValueError):
                            amount = 0
                        raw_value = (
                            entry.get("granted_amount")
                            if "granted_amount" in entry
                            else amount
                        )
                        try:
                            value = float(raw_value or 0)
                        except (TypeError, ValueError):
                            continue
                        try:
                            granted = float(
                                entry.get("granted_amount")
                                if "granted_amount" in entry
                                else amount
                            )
                        except (TypeError, ValueError):
                            granted = 0
                        try:
                            entry_compensation = float(
                                entry.get("comp_bonus_total") or 0
                            )
                        except (TypeError, ValueError):
                            entry_compensation = 0
                        try:
                            requested = float(entry.get("requested_amount") or 0)
                        except (TypeError, ValueError):
                            requested = 0
                        if requested <= 0 and entry_compensation > 0:
                            requested = 1
                        entry_key = str(entry.get("key") or "")
                        unit = str(entry.get("unit") or "")
                        if label not in summary_acc:
                            summary_acc[label] = {
                                "value": 0,
                                "unit": unit,
                                "key": entry_key,
                                "requested": 0,
                                "granted": 0,
                                "compensated": 0,
                                "compensated_count": 0,
                                "medal_names": [],
                            }
                        elif entry_key and not summary_acc[label].get("key"):
                            summary_acc[label]["key"] = entry_key
                        summary_acc[label]["requested"] += requested
                        summary_acc[label]["granted"] += granted
                        summary_acc[label]["compensated"] += entry_compensation
                        summary_acc[label]["value"] += value
                        if item.get("is_compensated") or entry_compensation > 0:
                            summary_acc[label]["compensated_count"] += 1
                        for medal_name in entry.get("medal_names") or []:
                            names = summary_acc[label].setdefault("medal_names", [])
                            if medal_name not in names:
                                names.append(medal_name)
                total_awarded += awarded

                reported_cost_per_draw = data.get("cost_per_draw")
                if reported_cost_per_draw is not None:
                    cost_per_draw = reported_cost_per_draw
                elif draw_count:
                    cost_per_draw = cost / draw_count
                    if unconfirmed_draws_without_cost > 0:
                        total_cost += unconfirmed_draws_without_cost * cost_per_draw
                        unconfirmed_draws_without_cost = 0
                        stats["unconfirmed_draws_without_cost"] = 0

                # 首轮没有服务端 before 余额时，用本轮实际收支反推供展示；
                # 净变化仍独立按抽奖自身的奖励、补偿和消耗计算。
                if balance_before is None and bonus_after is not None:
                    explicit_before = data.get("user_bonus_before")
                    if explicit_before is not None:
                        balance_before = explicit_before
                        balance_before_estimated = False
                    else:
                        balance_before = (
                            bonus_after - awarded - compensated + cost
                        )
                        balance_before_estimated = True

                if remaining > 0:
                    remaining = max(0, remaining - draw_count)

                logger.info(
                    f"[抽奖] ✅ 第{i}次 抽奖{draw_count}次 "
                    f"消耗:{cost} 获得:{awarded} 补偿:{compensated}"
                )

            elif ok is False:
                fail_msg = data.get("message") or data.get("msg") or "服务器返回失败"
                logger.info(f"[抽奖] ⏹ 停止: {fail_msg}")

                if stats["last_bonus_after"] is None:
                    bonus_after = data.get("user_bonus_after")
                    if bonus_after is not None:
                        stats["last_bonus_after"] = bonus_after

                # 首次即失败 → 次数用完，静默退出
                if i == 1:
                    stats["stopped_early"] = True
                    stats["stop_reason"] = fail_msg
                    logger.info("[抽奖] 首次即失败（次数已用完），静默退出")
                    break

                stats["stopped_early"] = True
                stats["stop_reason"] = fail_msg
                break
            else:
                logger.warning(f"[抽奖] ⚠️ 未知响应状态 (ok={ok})，停止抽奖")
                stats["stopped_early"] = True
                stats["stop_reason"] = f"未知响应状态: ok={ok}"
                break

            # 固定 5 秒间隔
            time.sleep(self.LOTTERY_DELAY)

        stats["total_draws"] = total_draws
        stats["total_cost"] = total_cost
        stats["total_compensated"] = total_compensated
        stats["total_awarded"] = total_awarded
        stats["summary"] = summary_acc
        stats["balance_before"] = balance_before
        stats["balance_before_estimated"] = balance_before_estimated
        stats["end_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # 净变化只统计抽奖自身收支，不能混入同时运行的红包等其他余额变化。
        stats["net_change"] = total_awarded + total_compensated - total_cost
        stats["net_change_estimated"] = bool(stats["incomplete"])

        # 保存今日累计数据（复用入口处固定的键）
        self.save_data(date_key, {
            "data_version": 8,
            "request_count": stats["request_count"],
            "total_draws": total_draws,
            "total_cost": total_cost,
            "total_compensated": total_compensated,
            "total_awarded": total_awarded,
            "balance_before": stats["balance_before"],
            "balance_before_estimated": stats["balance_before_estimated"],
            "first_bonus_after": stats["first_bonus_after"],
            "last_bonus_after": stats["last_bonus_after"],
            "summary": summary_acc,
            "net_change": stats["net_change"],
            "net_change_estimated": stats["net_change_estimated"],
            "cost_per_draw": cost_per_draw,
            "unconfirmed_count": stats["unconfirmed_count"],
            "unconfirmed_draws": stats["unconfirmed_draws"],
            "unconfirmed_draws_without_cost": stats["unconfirmed_draws_without_cost"],
            "incomplete": stats["incomplete"],
            "start_time": stats["start_time"],
            "end_time": stats["end_time"],
            "stop_reason": stats["stop_reason"],
        })

        logger.info(
            f"[抽奖] 本次完成：请求{stats['request_count']}次 "
            f"抽奖{total_draws}次 消耗{total_cost} 获得{total_awarded} "
            f"净变化{stats['net_change']:+}"
        )
        return stats

    # ==================== 勋章模块 ====================

    def _parse_medals(self, html: str) -> List[Dict]:
        """
        解析勋章列表页面，提取每枚勋章的购买状态。
        可领取的判定：存在 class="buy" 且未 disabled 的按钮，且魔力加成 >= 0。
        """
        if not html:
            return []

        root = etree.HTML(html)
        if root is None:
            return []

        medals = []
        for row in root.xpath("//tr"):
            cells = row.xpath("./td")
            if len(cells) < 3:
                continue
            first_text = self._node_text(cells[0])
            if not first_text.isdigit():
                continue
            medal_id = int(first_text)

            buttons = [
                button for button in row.xpath('.//input[@type="button"]')
                if button.get("data-id") == str(medal_id)
            ]

            if not buttons:
                continue

            bonus = self._node_text(cells[5]) if len(cells) > 5 else ""
            bonus_value = self._parse_percent(bonus)

            buy_buttons = [b for b in buttons if "buy" in (b.get("class") or "").split()]
            button_claimable = any(b.get("disabled") is None for b in buy_buttons)
            claimable = (
                button_claimable
                and bonus_value is not None
                and bonus_value >= 0
            )
            status_button = buy_buttons[0] if buy_buttons else next(
                (b for b in buttons if "gift" not in (b.get("class") or "").split()), None
            )

            name_cell = cells[2] if len(cells) > 2 else None
            name_tags = name_cell.xpath(".//h1") if name_cell is not None else []
            name = self._node_text(name_tags[0]) if name_tags else (
                self._node_text(name_cell) if name_cell is not None else f"勋章 {medal_id}"
            )

            price = self._node_text(cells[6]) if len(cells) > 6 else ""
            status_value = (status_button.get("value") or "") if status_button is not None else ""

            if claimable:
                status = "可领取"
            elif button_claimable and bonus_value is not None and bonus_value < 0:
                status = "加成为负"
            elif button_claimable and bonus_value is None:
                status = "加成未知"
            elif status_button is None or "已经购买" in status_value:
                status = "已购买"
            elif "已过可购买时间" in status_value:
                status = "已过期"
            else:
                status = status_value or "不可领取"

            medals.append({
                "id": medal_id,
                "name": name,
                "price": price,
                "bonus": bonus,
                "bonus_value": bonus_value,
                "claimable": claimable,
                "status": status,
            })
        return medals

    def _parse_medal_max_page(self, html: str) -> int:
        """解析勋章列表最大分页下标（页面从 0 开始）"""
        if not html:
            return 0

        root = etree.HTML(html)
        if root is None:
            return 0

        pages = []
        for href in root.xpath("//a/@href"):
            query = parse_qs(urlparse(href).query)
            pages.extend(int(p) for p in query.get("page", []) if p.isdigit())

        for script in root.xpath("//script"):
            m = re.search(r'\bmaxpage\s*=\s*(\d+)', self._node_text(script))
            if m:
                pages.append(int(m.group(1)))
                break

        return max(pages) if pages else 0

    def _fetch_all_medals(self, site_info: Dict, stats: Dict) -> Dict[int, Dict]:
        """逐页抓取全部勋章，返回 {id: medal}"""
        all_medals: Dict[int, Dict] = {}
        page_loaded = False
        page_index = 0
        max_page = 0

        while page_index <= max_page and page_index < self.MEDAL_MAX_PAGES:
            path = f"{self.MEDAL_PAGE_PATH}?page={page_index}"
            res = self._make_get_request(site_info, path)
            if res is None or res.status_code != 200:
                msg = f"获取勋章第 {page_index} 页失败: HTTP {res.status_code if res else '无响应'}"
                logger.warning(f"[勋章] {msg}")
                stats["errors"].append(msg)
                break

            html = res.text
            if not page_loaded:
                page_loaded = True
                max_page = self._parse_medal_max_page(html)
                logger.info(f"[勋章] 列表共 {max_page + 1} 页")

            page_medals = self._parse_medals(html)
            for medal in page_medals:
                all_medals.setdefault(medal["id"], medal)

            stats["pages"] += 1
            page_index += 1
            if page_index <= max_page:
                time.sleep(0.3)

        if not page_loaded:
            return all_medals

        stats["total_medals"] = len(all_medals)
        return all_medals

    def _buy_medal(self, site_info: Dict, medal_id: int) -> Tuple[bool, str]:
        """调用 ajax.php 购买/领取勋章"""
        data = {
            "action": "buyMedal",
            "params[medal_id]": medal_id,
        }
        res = self._make_post_request(site_info, self.MEDAL_AJAX_PATH, data=data)
        if res is None:
            return False, "领取请求无响应"
        if res.status_code != 200:
            return False, f"HTTP {res.status_code}"

        try:
            result = res.json()
        except Exception:
            return False, f"响应解析失败: {(res.text or '')[:120]}"

        ret = result.get("ret")
        msg = result.get("msg") or result.get("message") or ""
        if str(ret) == "0":
            return True, msg or "领取成功"
        return False, msg or f"ret={ret}"

    def _run_medal_claim(self, site_info: Dict) -> Dict:
        """自动领取所有可领取勋章（购买）"""
        stats = {
            "pages": 0,
            "total_medals": 0,
            "claimable_count": 0,
            "claimed_count": 0,
            "claimed_names": [],
            "failed": [],
            "errors": [],
            "start_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        logger.info("[勋章] 获取勋章列表...")
        all_medals = self._fetch_all_medals(site_info, stats)
        if not all_medals:
            stats["errors"].append("未解析到任何勋章")
            stats["end_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            logger.warning("[勋章] 未解析到任何勋章")
            return stats

        negative_bonus = [
            m for m in all_medals.values() if m["status"] == "加成为负"
        ]
        if negative_bonus:
            names = "、".join(
                f"{m['name']}({m['bonus']})" for m in negative_bonus[:10]
            )
            logger.info(
                f"[勋章] 魔力加成为负，禁止领取 {len(negative_bonus)} 枚: {names}"
            )

        unknown_bonus = [
            m for m in all_medals.values() if m["status"] == "加成未知"
        ]
        if unknown_bonus:
            logger.warning(
                f"[勋章] {len(unknown_bonus)} 枚勋章魔力加成无法解析，按禁止领取处理"
            )

        claimable = sorted(
            [m for m in all_medals.values() if m["claimable"]],
            key=lambda m: m["id"],
        )
        stats["claimable_count"] = len(claimable)
        logger.info(
            f"[勋章] 共 {stats['total_medals']} 枚，可领取 {len(claimable)} 枚"
        )
        if not claimable:
            logger.info("[勋章] 没有可领取的勋章")

        for medal in claimable:
            logger.info(
                f"[勋章] 领取: {medal['name']} (ID={medal['id']}, "
                f"价格={medal['price'] or '未知'}, 加成={medal['bonus'] or '未知'})"
            )
            success, msg = self._buy_medal(site_info, medal["id"])
            if success:
                stats["claimed_count"] += 1
                stats["claimed_names"].append(medal["name"])
                logger.info(f"[勋章] ✅ 领取成功: {medal['name']} - {msg}")
            else:
                stats["failed"].append({"name": medal["name"], "id": medal["id"], "msg": msg})
                logger.warning(f"[勋章] ❌ 领取失败: {medal['name']} - {msg}")
                if any(k in msg for k in ["登录", "权限", "Cookie", "cookie", "签到"]):
                    stats["errors"].append(f"登录状态异常，提前停止: {msg}")
                    break
            time.sleep(self.MEDAL_DELAY)

        stats["end_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # 按天累计领取结果
        date_key = self._today_key("medal_stats")
        today_stats = self.get_data(date_key) or {}
        today_names = list(today_stats.get("claimed_names", []))
        for name in stats["claimed_names"]:
            if name not in today_names:
                today_names.append(name)
        self.save_data(date_key, {
            "claimed_count": today_stats.get("claimed_count", 0) + stats["claimed_count"],
            "claimed_names": today_names,
            "total_medals": stats["total_medals"],
            "claimable_count": stats["claimable_count"],
            "last_run": stats["end_time"],
            "errors": stats["errors"],
        })

        logger.info(
            f"[勋章] 本次完成：领取 {stats['claimed_count']}/{stats['claimable_count']} 枚，"
            f"失败 {len(stats['failed'])} 枚"
        )
        return stats

    # ==================== 统一调度 ====================

    def _run_immediate(self, do_lottery: bool = False, do_redpacket: bool = False,
                       do_medal: bool = False):
        """「立即」按钮调度入口，只执行被点击的模块"""
        try:
            self.__run_immediate_inner(do_lottery, do_redpacket, do_medal)
        except Exception as e:
            logger.error(f"躺平PT助手执行异常: {str(e)}")
            traceback.print_exc()

    def __run_immediate_inner(self, do_lottery: bool, do_redpacket: bool,
                              do_medal: bool = False):
        logger.info("=" * 50)
        logger.info(
            f"躺平PT助手 立即执行: "
            f"抽奖={'✅' if do_lottery else '❌'} "
            f"红包={'✅' if do_redpacket else '❌'} "
            f"勋章={'✅' if do_medal else '❌'}"
        )

        try:
            self._clear_old_data()
        except Exception as e:
            logger.warning(f"清除旧数据时出错: {str(e)}")

        site_info = self._get_site_info()
        if not site_info:
            logger.error("⛔ 未找到躺平PT站点！")
            return

        site_name = site_info.get("name", "躺平PT")
        logger.info(f"使用站点: {site_name} (auto-matched)")

        redpacket_stats = None
        lottery_stats = None
        medal_stats = None

        if do_redpacket:
            logger.info("[红包] 立即领取...")
            try:
                redpacket_stats = self._run_redpacket(site_info)
            except Exception as e:
                logger.error(f"[红包] 异常: {str(e)}")
                traceback.print_exc()

        if do_lottery:
            logger.info("[抽奖] 立即抽奖...")
            try:
                lottery_stats = self._run_lottery(site_info)
            except Exception as e:
                logger.error(f"[抽奖] 异常: {str(e)}")
                traceback.print_exc()

        if do_medal:
            logger.info("[勋章] 立即领取...")
            try:
                medal_stats = self._run_medal_claim(site_info)
            except Exception as e:
                logger.error(f"[勋章] 异常: {str(e)}")
                traceback.print_exc()

        if self._notify and (redpacket_stats or lottery_stats or medal_stats):
            self._send_notification(
                site_name, redpacket_stats, lottery_stats, medal_stats
            )

        logger.info("躺平PT助手 立即执行完成")
        logger.info("=" * 50)

    def _send_notification(self, site_name: str, redpacket_stats: Dict = None,
                           lottery_stats: Dict = None,
                           medal_stats: Dict = None):
        """组装并发送通知消息"""
        parts = [f"【躺平PT助手】{site_name}\n"]

        if redpacket_stats:
            rp = redpacket_stats
            parts.append("🧧 红包领取:")
            parts.append(f"  · 本次领取: {rp.get('run_claimed_count', 0)} 个")
            parts.append(f"  · 本次获得魔力: {rp.get('run_magic', 0)}")
            parts.append(f"  · 今日累计: {rp.get('claimed_count', 0)} 个 / {rp.get('total_magic', 0)} 魔力")
            if rp.get("daily_limit_reached"):
                parts.append(f"  · 状态: 已达到每日上限 ({rp.get('limit_reason', '')})")
            if rp.get("errors"):
                parts.append(f"  · 错误: {'; '.join(rp['errors'][:3])}")
            if rp.get("server_reconciled_count", 0):
                parts.append(
                    f"  · 服务端补正: 比本地回执多 "
                    f"{rp.get('server_reconciled_count', 0)} 次，魔力明细不完整"
                )

        if lottery_stats:
            ls = lottery_stats
            summary = ls.get("summary", {})
            summary_magic = summary.get("魔力值", {})
            awarded = (
                summary_magic.get("value", 0)
                if isinstance(summary_magic, dict)
                else summary_magic
            )
            if not awarded:
                awarded = ls.get("total_awarded", 0)
            nc = awarded + ls.get("total_compensated", 0) - ls.get("total_cost", 0)
            net_estimated = bool(
                ls.get("incomplete") or ls.get("unconfirmed_count", 0)
            )
            parts.append("🎰 抽奖累加:")
            parts.append(f"  · 请求次数: {ls.get('request_count', 0)}")
            parts.append(f"  · 累计抽奖: {ls.get('total_draws', 0)} 次")
            parts.append(f"  · 消耗魔力: {ls.get('total_cost', 0):,}")
            parts.append(f"  · 获得魔力: {awarded:,}")
            sign = "+" if nc >= 0 else ""
            net_label = "净变化(不完整)" if net_estimated else "净变化"
            parts.append(f"  · {net_label}: {sign}{nc:,}")
            if ls.get("incomplete") or ls.get("unconfirmed_count", 0):
                parts.append(
                    f"  · 统计提示: {ls.get('unconfirmed_count', 0)} 批无回执，"
                    "抽奖次数和消耗已核对，奖励明细不完整"
                )
            if ls.get("stop_reason"):
                parts.append(f"  · 停止原因: {ls['stop_reason']}")
            if ls.get("errors"):
                unique_errors = list(set(ls["errors"]))[:3]
                parts.append(f"  · 提示: {'; '.join(unique_errors)}")

        if medal_stats:
            ms = medal_stats
            parts.append("🏅 勋章领取:")
            parts.append(f"  · 本次领取: {ms.get('claimed_count', 0)} 枚")
            parts.append(f"  · 可领取: {ms.get('claimable_count', 0)} 枚")
            parts.append(f"  · 勋章总数: {ms.get('total_medals', 0)} 枚")
            if ms.get("claimed_names"):
                parts.append(f"  · 已领取: {'、'.join(ms['claimed_names'][:5])}")
            if ms.get("failed"):
                first_fail = ms["failed"][0]
                parts.append(
                    f"  · 失败: {len(ms['failed'])} 枚（{first_fail.get('name')}: {first_fail.get('msg')}）"
                )
            if ms.get("errors"):
                parts.append(f"  · 错误: {'; '.join(ms['errors'][:3])}")

        text = "\n".join(parts)
        self.post_message(
            mtype=MessageType.SiteMessage,
            title="【躺平PT助手】执行结果",
            text=text,
        )

    # ==================== 定时服务注册 ====================

    def _parse_cron(self, cron_str: str) -> Optional[CronTrigger]:
        """解析 cron 表达式，兼容 6 字段（自动去秒）"""
        if not cron_str or not cron_str.strip():
            return None
        try:
            parts = str(cron_str).strip().split()
            if len(parts) == 6:
                expr = " ".join(parts[1:])
            else:
                expr = str(cron_str).strip()
            return CronTrigger.from_crontab(expr)
        except Exception as e:
            logger.error(f"cron 解析失败 [{cron_str}]: {str(e)}")
            return None

    def get_service(self) -> List[Dict[str, Any]]:
        """注册插件定时服务——每个功能独立 cron"""
        if not self.get_state():
            return []
        services = []
        # 抽奖
        if self._enabled_lottery:
            trigger = self._parse_cron(self._cron_lottery)
            if trigger:
                services.append({
                    "id": "TangPingHelper.Lottery",
                    "name": "躺平PT-自动抽奖",
                    "trigger": trigger,
                    "func": self.run_lottery_service,
                    "kwargs": {}
                })
        # 红包
        if self._enabled_redpacket:
            trigger = self._parse_cron(self._cron_redpacket)
            if trigger:
                services.append({
                    "id": "TangPingHelper.Redpacket",
                    "name": "躺平PT-自动领红包",
                    "trigger": trigger,
                    "func": self.run_redpacket_service,
                    "kwargs": {}
                })
        # 勋章
        if self._enabled_medal:
            trigger = self._parse_cron(self._cron_medal)
            if trigger:
                services.append({
                    "id": "TangPingHelper.Medal",
                    "name": "躺平PT-自动领勋章",
                    "trigger": trigger,
                    "func": self.run_medal_service,
                    "kwargs": {}
                })
        return services

    def run_lottery_service(self):
        """定时服务：抽奖"""
        self._run_single("抽奖", self._run_lottery)

    def run_redpacket_service(self):
        """定时服务：红包"""
        self._run_single("红包", self._run_redpacket)

    def run_medal_service(self):
        """定时服务：勋章"""
        self._run_single("勋章", self._run_medal_claim)

    def _run_single(self, name: str, func):
        """执行单个模块并发送通知"""
        try:
            self._clear_old_data()
        except Exception as e:
            logger.warning(f"清除旧数据时出错: {str(e)}")

        site_info = self._get_site_info()
        if not site_info:
            logger.error(f"⛔ [{name}] 未找到站点")
            return
        logger.info(f"[{name}] 定时任务开始...")
        try:
            stats = func(site_info)
        except Exception as e:
            logger.error(f"[{name}] 执行异常: {str(e)}")
            traceback.print_exc()
            stats = {"errors": [str(e)]}
        if self._notify and stats:
            _key_map = {"抽奖": "lottery", "红包": "redpacket", "勋章": "medal"}
            kwargs = {f"{_key_map.get(name, name)}_stats": stats}
            self._send_notification(site_info.get("name", "躺平PT"), **kwargs)
        logger.info(f"[{name}] 定时任务完成")

    # ==================== API 接口 ====================

    def get_api(self) -> List[Dict[str, Any]]:
        """注册插件 API"""
        return []

    # ==================== 配置表单 ====================

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """拼装插件配置页面"""
        return [
            {
                'component': 'VForm',
                'content': [
                    # 第一排：启用插件 + 执行通知
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enabled',
                                            'label': '启用插件',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'notify',
                                            'label': '执行通知',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'delete_redpacket_messages',
                                            'label': '清理红包领取消息',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'delete_lottery_messages',
                                            'label': '清理抽奖汇总消息',
                                        }
                                    }
                                ]
                            },
                        ]
                    },
                    # 第二排：自动抽奖 | 抽奖周期 | 立即抽奖
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enabled_lottery',
                                            'label': '自动抽奖',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 6},
                                'content': [
                                    {
                                        'component': 'VCronField',
                                        'props': {
                                            'model': 'cron_lottery',
                                            'label': '自动抽奖周期',
                                            'placeholder': '留空则不定时执行',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'onlyonce_lottery',
                                            'label': '立即抽奖',
                                        }
                                    }
                                ]
                            },
                        ]
                    },
                    # 第四排：自动领红包 | 红包周期 | 立即领红包
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enabled_redpacket',
                                            'label': '自动领红包',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 6},
                                'content': [
                                    {
                                        'component': 'VCronField',
                                        'props': {
                                            'model': 'cron_redpacket',
                                            'label': '领红包周期',
                                            'placeholder': '留空则不定时执行',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'onlyonce_redpacket',
                                            'label': '立即领红包',
                                        }
                                    }
                                ]
                            },
                        ]
                    },
                    # 第五排：自动领勋章 | 勋章周期 | 立即领勋章
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enabled_medal',
                                            'label': '自动领勋章',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 6},
                                'content': [
                                    {
                                        'component': 'VCronField',
                                        'props': {
                                            'model': 'cron_medal',
                                            'label': '领勋章周期',
                                            'placeholder': '留空则不定时执行',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'onlyonce_medal',
                                            'label': '立即领勋章',
                                        }
                                    }
                                ]
                            },
                        ]
                    },

                    # 说明
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'density': 'compact',
                                            'text': '自动匹配 tangpt.top 站点（需先在站点管理中配置）。'
                                                    '抽奖默认每6h执行一次（0 */6 * * *），红包默认每10min执行一次（*/10 * * * *），'
                                                    '勋章默认每天9点执行一次（0 9 * * *），'
                                                    '留空则不定时执行。'
                                                    '抽奖固定循环至次数用完（间隔5s）；红包循环领取至无红包；'
                                                    '勋章会遍历全部分页，领取所有魔力加成≥0且可领取（含购买）的勋章；'
                                                    '加成为负或无法解析的勋章禁止领取。'
                                                    '红包与抽奖消息清理可分别关闭；开启时按本次捕获的消息 ID 分批删除，每批最多10条。'
                                        }
                                    }
                                ]
                            },
                        ]
                    },
                ]
            }
        ], {
            "enabled": False,
            "notify": True,
            "enabled_lottery": False,
            "enabled_redpacket": False,
            "enabled_medal": False,
            "delete_redpacket_messages": True,
            "delete_lottery_messages": True,
            "cron_lottery": "0 */6 * * *",
            "cron_redpacket": "*/10 * * * *",
            "cron_medal": "0 9 * * *",
            "onlyonce_lottery": False,
            "onlyonce_redpacket": False,
            "onlyonce_medal": False,
        }

    # ==================== 统计详情页面 ====================

    def get_page(self) -> List[dict]:
        """拼装插件详情页面，展示当日统计数据（现代化全宽设计）"""
        date_str = datetime.now().strftime("%Y-%m-%d")
        redpacket_data = self.get_data(f"redpacket_stats_{date_str}") or {}
        lottery_data = self.get_data(f"lottery_stats_{date_str}") or {}
        medal_data = self.get_data(f"medal_stats_{date_str}") or {}

        if not any([redpacket_data, lottery_data, medal_data]):
            return [{
                'component': 'VAlert',
                'props': {
                    'type': 'info', 'variant': 'tonal',
                    'text': f'今日（{date_str}）暂无统计数据，等待定时任务执行',
                    'class': 'mt-4',
                }
            }]

        page = [
            # 页面标题
            self._page_title(f'📊 今日统计（{date_str}）'),
        ]

        # ── 红包模块 ──
        if redpacket_data:
            rp = redpacket_data
            claimed = rp.get('claimed_count', 0)
            daily_max = rp.get('daily_max', 0)
            limit_flag_valid = (
                rp.get('daily_limit_reached')
                and self._is_redpacket_daily_limit(rp.get('limit_reason', ''))
            )
            limit_reached = (
                limit_flag_valid
                or (daily_max > 0 and claimed >= daily_max)
            )
            limit_text = '已达上限' if limit_reached else '正常'
            limit_color = '#ef4444' if limit_reached else '#22c55e'

            page.append(self._section_header('🧧', '红包领取', '#f97316'))
            page.append(self._metric_grid([
                {'label': '今日领取', 'value': str(rp.get('claimed_count', 0)), 'color': '#f97316'},
                {'label': '今日魔力', 'value': self._fmt_num(rp.get('total_magic', 0)), 'color': '#22c55e'},
                {'label': '上限状态', 'value': limit_text, 'color': limit_color},
                {'label': '最后执行', 'value': rp.get('last_run', '-'), 'color': '#94a3b8'},
            ]))
            if rp.get("server_reconciled_count", 0):
                page.append({
                    'component': 'VAlert',
                    'props': {
                        'type': 'warning',
                        'variant': 'tonal',
                        'text': (
                            f"服务端记录比回执多 "
                            f"{rp.get('server_reconciled_count', 0)} 次。"
                            "已校正今日领取次数，但缺失回执无法恢复对应魔力明细。"
                        ),
                        'class': 'mb-2',
                    }
                })

        # ── 勋章模块 ──
        if medal_data:
            md = medal_data
            page.append(self._section_header('🏅', '勋章领取', '#eab308'))
            page.append(self._metric_grid([
                {'label': '今日领取', 'value': str(md.get('claimed_count', 0)), 'unit': '枚', 'color': '#eab308'},
                {'label': '可领取', 'value': str(md.get('claimable_count', 0)), 'unit': '枚', 'color': '#22c55e'},
                {'label': '勋章总数', 'value': str(md.get('total_medals', 0)), 'unit': '枚', 'color': '#0ea5e9'},
                {'label': '最后执行', 'value': md.get('last_run', '-'), 'color': '#94a3b8'},
            ]))
            names = md.get('claimed_names', [])
            if names:
                page.append({
                    'component': 'VRow',
                    'content': [{
                        'component': 'VCol', 'props': {'cols': 12},
                        'content': [{
                            'component': 'div',
                            'props': {'class': 'text-caption text-grey mb-1'},
                            'text': '今日已领取勋章'
                        }] + [{
                            'component': 'VChip',
                            'props': {'color': 'grey-lighten-4', 'size': 'small',
                                      'variant': 'flat', 'class': 'mr-2 mb-1'},
                            'text': name
                        } for name in names[:30]]
                    }]
                })

        # ── 抽奖模块 ──
        if lottery_data:
            ls = lottery_data
            legacy_stats = ls.get('data_version', 1) < 8
            summary = ls.get('summary', {})
            summary_magic = summary.get('魔力值', {})
            awarded = (
                summary_magic.get('value', 0)
                if isinstance(summary_magic, dict)
                else summary_magic
            )
            if not awarded:
                awarded = ls.get('total_awarded', 0)
            balance_before = ls.get('balance_before')
            nc = awarded + ls.get('total_compensated', 0) - ls.get('total_cost', 0)
            net_estimated = bool(
                legacy_stats
                or ls.get('incomplete')
                or ls.get('unconfirmed_count', 0)
            )
            nc_color = '#22c55e' if nc >= 0 else '#ef4444'
            if balance_before is not None:
                balance_label = (
                    '抽奖前余额(估)'
                    if ls.get('balance_before_estimated')
                    else '抽奖前余额'
                )
                balance_value = balance_before
            elif ls.get('first_bonus_after') is not None:
                balance_label = '首抽后余额'
                balance_value = ls.get('first_bonus_after')
            else:
                balance_label = '开始余额'
                balance_value = None

            page.append(self._section_header('🎰', '抽奖统计', '#8b5cf6'))
            page.append(self._metric_grid([
                {'label': '请求次数', 'value': str(ls.get('request_count', 0)), 'color': '#8b5cf6'},
                {'label': '累计抽奖', 'value': self._fmt_num(ls.get('total_draws', 0)), 'unit': '次',
                 'color': '#f59e0b'},
                {'label': '消耗魔力', 'value': self._fmt_num(ls.get('total_cost', 0)), 'color': '#ef4444'},
                {'label': '获得魔力', 'value': self._fmt_num(awarded), 'color': '#22c55e'},
                {'label': '补偿魔力', 'value': self._fmt_num(ls.get('total_compensated', 0)), 'color': '#a78bfa'},
                {'label': '净变化(不完整)' if net_estimated else '净变化',
                 'value': f"{'+' if nc > 0 else ''}{self._fmt_num(nc)}", 'color': nc_color},
                {'label': balance_label, 'value': self._fmt_num(balance_value), 'color': '#94a3b8'},
                {'label': '最终余额', 'value': self._fmt_num(ls.get('last_bonus_after')), 'color': '#f59e0b'},
            ]))

            if legacy_stats or ls.get('incomplete') or ls.get('unconfirmed_count', 0):
                if legacy_stats:
                    alert_text = "旧版抽奖统计存在漏记；下一次抽奖运行会自动重建今日数据。"
                else:
                    alert_text = (
                        f"{ls.get('unconfirmed_count', 0)} 批抽奖请求无回执；"
                        f"已按服务端剩余次数补记 {ls.get('unconfirmed_draws', 0)} 次，"
                        "消耗按已知单价估算，奖励明细不完整。"
                    )
                page.append({
                    'component': 'VAlert',
                    'props': {
                        'type': 'warning',
                        'variant': 'tonal',
                        'text': alert_text,
                        'class': 'mb-2',
                    }
                })

            # 执行时间
            start = ls.get('start_time', '-')
            end = ls.get('end_time', '-')
            page.append({
                'component': 'VRow',
                'content': [{
                    'component': 'VCol',
                    'props': {'cols': 12},
                    'content': [{
                        'component': 'VChip',
                        'props': {'color': 'grey-lighten-3', 'size': 'small', 'variant': 'flat',
                                  'prepend-icon': 'mdi-clock-outline'},
                        'text': f'{start} ~ {end}'
                    }]
                }]
            })

            # 权益明细
            summary = ls.get('summary', {})
            if summary:
                preferred = [
                    '魔力值', '谢谢惠顾', '上传量', '补签卡', '邀请',
                    '邀请已发放', '彩虹ID', 'VIP', '勋章', '永久彩虹ID',
                ]
                keys = sorted(summary.keys(),
                              key=lambda k: (preferred.index(k) if k in preferred else len(preferred), k))
                chips = []
                for key in keys:
                    item = summary[key]
                    val = item.get('value', 0) if isinstance(item, dict) else item
                    unit = item.get('unit', '') if isinstance(item, dict) else ''
                    requested = item.get('requested', 0) if isinstance(item, dict) else 0
                    granted = item.get('granted', val) if isinstance(item, dict) else val
                    compensated = item.get('compensated', 0) if isinstance(item, dict) else 0
                    if val == 0 and requested == 0 and compensated == 0:
                        continue
                    if requested > 0:
                        text = f'{key}: 抽中 {self._fmt_num(requested)} {unit}'
                        if granted > 0:
                            text += f'，实发 {self._fmt_num(granted)} {unit}'
                        if compensated > 0:
                            text += f'，折算 {self._fmt_num(compensated)} 魔力'
                    else:
                        text = f'{key}: {self._fmt_num(val)} {unit}'
                    chips.append({
                        'component': 'VChip',
                        'props': {'color': 'grey-lighten-4', 'size': 'small', 'variant': 'flat',
                                  'class': 'mr-2 mb-1'},
                        'text': text
                    })
                if chips:
                    page.append({
                        'component': 'VRow',
                        'content': [{
                            'component': 'VCol', 'props': {'cols': 12},
                            'content': [{
                                'component': 'div',
                                'props': {'class': 'text-caption text-grey mb-1'},
                                'text': '🎁 权益明细'
                            }] + chips
                        }]
                    })

        return page

    # ── 页面组件辅助方法 ──

    @staticmethod
    def _page_title(text: str) -> dict:
        return {
            'component': 'VRow',
            'content': [{
                'component': 'VCol', 'props': {'cols': 12},
                'content': [{
                    'component': 'h3',
                    'props': {'class': 'text-h5 font-weight-bold mb-4'},
                    'text': text
                }]
            }]
        }

    @staticmethod
    def _section_header(icon: str, title: str, color: str) -> dict:
        return {
            'component': 'VRow',
            'content': [{
                'component': 'VCol', 'props': {'cols': 12},
                'content': [{
                    'component': 'div',
                    'props': {'class': 'd-flex align-center mb-2 mt-2'},
                    'content': [
                        {'component': 'span', 'props': {'class': 'text-h6 mr-2'}, 'text': icon},
                        {'component': 'span', 'props': {'class': 'text-h6 font-weight-bold', 'style': f'color: {color}'}, 'text': title},
                    ]
                }]
            }]
        }

    @staticmethod
    def _metric_grid(metrics: list) -> dict:
        """生成响应式指标网格，每行 4 个（移动端 2 个）"""
        cols = []
        for m in metrics:
            cols.append({
                'component': 'VCol',
                'props': {'cols': 6, 'sm': 3},
                'content': [{
                    'component': 'VCard',
                    'props': {'variant': 'flat', 'class': 'mb-2', 'color': '#f8fafc'},
                    'content': [{
                        'component': 'VCardText',
                        'props': {'class': 'pa-3 text-center'},
                        'content': [
                            {
                                'component': 'div',
                                'props': {'class': 'text-caption text-grey text-uppercase mb-1'},
                                'text': m.get('label', '')
                            },
                            {
                                'component': 'div',
                                'props': {
                                    'class': 'text-h6 font-weight-bold',
                                    'style': f"color: {m.get('color', '#0f172a')}"
                                },
                                'text': m.get('value', '-')
                            },
                        ]
                    }]
                }]
            })
        return {
            'component': 'VRow',
            'content': cols,
        }

    @staticmethod
    def _fmt_num(val) -> str:
        """格式化数字：超过千位使用 K/M/B，否则直接展示"""
        if val is None:
            return '-'
        try:
            val = float(val)
        except (TypeError, ValueError):
            return str(val)
        abs_val = abs(val)
        if abs_val >= 1e9:
            return f"{val / 1e9:.2f}B"
        if abs_val >= 1e6:
            return f"{val / 1e6:.2f}M"
        if abs_val >= 1e3:
            return f"{val / 1e3:.2f}K"
        if val == int(val):
            return f"{int(val):,}"
        return f"{val:,.1f}"
