from datetime import datetime
from typing import Tuple
from urllib.parse import urljoin, urlparse

from ruamel.yaml import CommentedMap

from app.sdk.config import settings
from app.sdk.logging import logger
from app.plugins.autosigninnew.sites import _ISiteSigninHandler
from app.sdk.network import RequestUtils
from app.sdk.utilities import StringUtils


class Tjupt(_ISiteSigninHandler):
    """北洋园签到。"""
    # 匹配的站点Url，每一个实现类都需要设置为自己的站点Url
    site_url = "tjupt.org"

    # 签到地址
    _status_url = 'https://www.tjupt.org/api/v2/attendance'
    _challenge_url = 'https://www.tjupt.org/api/v2/attendance/challenges'
    _submit_url = 'https://tjupt.org/api/v2/attendance'
    _records_url = 'https://tjupt.org/api/v2/attendance/records'
    _page_url = 'https://www.tjupt.org/v2/attendance'

    @classmethod
    def match(cls, url: str) -> bool:
        """
        根据站点Url判断是否匹配当前站点签到类，大部分情况使用默认实现即可
        :param url: 站点Url
        :return: 是否匹配，如匹配则会调用该类的signin方法
        """
        return True if StringUtils.url_equal(url, cls.site_url) else False

    def signin(self, site_info: CommentedMap) -> Tuple[bool, str]:
        """
        执行签到操作
        :param site_info: 站点信息，含有站点Url、站点Cookie、UA等信息
        :return: 签到结果信息
        """
        site = site_info.get("name")
        site_cookie = site_info.get("cookie")
        ua = site_info.get("ua")
        proxy = site_info.get("proxy")
        timeout = site_info.get("timeout")
        openai = site_info.get("openai")

        if not openai:
            logger.error("OpenAI 未配置")
            return False, "签到失败，OpenAI 未配置"

        return self._signin(
            site=site,
            site_cookie=site_cookie,
            ua=ua,
            proxy=proxy,
            timeout=timeout,
            openai=openai,
        )

    def login(self, site_info: CommentedMap) -> Tuple[bool, str]:
        """仅通过签到状态接口验证登录状态，避免回退旧 PHP 页面。"""
        site = site_info.get("name")
        response = self._request(
            "GET",
            self._status_url,
            site_info.get("cookie"),
            site_info.get("ua"),
            site_info.get("proxy"),
            site_info.get("timeout"),
        )
        if response is None:
            return False, "模拟登录失败，签到接口请求失败"
        if response.status_code in (401, 403):
            return False, "模拟登录失败，Cookie已失效"
        payload = self._json(response)
        if payload is None:
            return False, "模拟登录失败，签到接口返回数据异常"
        error_code, error_message = self._error(payload)
        if error_code == "unauthenticated":
            return False, f"模拟登录失败，{error_message or 'Cookie已失效'}"
        if response.status_code == 200 and isinstance(payload, dict):
            logger.info(f"{site} 模拟登录成功")
            return True, "模拟登录成功"
        return False, f"模拟登录失败，{error_message or f'状态码：{response.status_code}'}"

    def _data(self, payload):
        if not isinstance(payload, dict):
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else None

    def _request(self, method, url, site_cookie, ua, proxy, timeout,
                    json_body=None):
        headers = {
            "Accept": "application/json, text/plain, */*",
            "X-TJUPT-Request": "1",
            "User-Agent": ua,
        }
        if urlparse(url).hostname == "www.tjupt.org":
            headers.update({
                "Referer": self._page_url,
                "Origin": "https://www.tjupt.org",
            })
        else:
            headers["Referer"] = "https://tjupt.org/v2/attendance"
        request = RequestUtils(
            cookies=site_cookie,
            ua=ua,
            proxies=settings.PROXY if proxy else None,
            timeout=timeout or 20,
            headers=headers,
        )
        if method == "GET":
            return request.get_res(url=url)
        if json_body is None:
            return request.post_res(url=url, data=None)
        return request.post_res(url=url, json=json_body)

    def _json(self, response):
        try:
            return response.json()
        except ValueError:
            return None

    def _error(self, payload):
        if not isinstance(payload, dict):
            return None, None
        error = payload.get("error")
        if not isinstance(error, dict):
            return None, None
        return error.get("code"), error.get("message")

    def _signin(self, site, site_cookie, ua, proxy, timeout, openai):
        logger.debug(
            f"{site} 进入签到："
            f"access_token_present={'access_token=' in str(site_cookie or '')}"
        )
        status_res = self._request(
            "GET", self._status_url, site_cookie, ua, proxy, timeout
        )
        if status_res is None:
            logger.debug(f"{site} 签到状态接口请求失败")
            return False, '签到失败，签到接口请求失败'
        logger.debug(
            f"{site} 签到状态接口响应：HTTP {status_res.status_code}"
        )
        if status_res.status_code == 401 or status_res.status_code == 403:
            return False, '签到失败，Cookie已失效'
        payload = self._json(status_res)
        if payload is None:
            return False, '签到失败，签到接口返回数据异常'
        error_code, error_message = self._error(payload)
        if error_code == "attendance_already_done":
            logger.info(f"{site} 今日已签到")
            return True, '今日已签到'
        if status_res.status_code != 200 or error_code:
            detail = error_message or '获取签到信息失败'
            return False, f'签到失败，{detail}'
        data = self._data(payload)
        if not data:
            return False, '签到失败，签到接口返回数据异常'
        state = data.get("state")
        rules = data.get("rules")
        rules = rules if isinstance(rules, dict) else {}
        pledge = rules.get("pledge") if state == "first" else None
        logger.debug(
            f"{site} 签到状态：state={state}, "
            f"missed_days={data.get('missed_days')}, "
            f"available_complement={data.get('available_complement')}, "
            f"restart_reason={data.get('restart_reason')}, "
            f"pledge_present={bool(pledge)}"
        )
        if state == "attended":
            logger.info(f"{site} 今日已签到")
            return True, '今日已签到'

        mode_map = {
            "first": "continue",
            "continue": "continue",
            "can_complement": "complement",
            "restart": "restart",
        }
        mode = mode_map.get(state)
        if not mode:
            return False, f'签到失败，未知签到状态：{state}'
        if state == "first":
            if not pledge:
                return False, '签到失败，未获取到首次签到承诺'
        include_pledge = pledge is not None
        logger.debug(
            f"{site} 提交模式：state={state}, mode={mode}, "
            f"include_pledge={include_pledge}"
        )

        challenge_res = self._request(
            "POST", self._challenge_url,
            site_cookie, ua, proxy, timeout,
        )
        if challenge_res is None:
            logger.debug(f"{site} 签到出题请求失败")
            return False, '签到失败，获取签到题目失败'
        logger.debug(
            f"{site} 签到出题响应：HTTP {challenge_res.status_code}"
        )
        if challenge_res.status_code == 401 or challenge_res.status_code == 403:
            return False, '签到失败，Cookie已失效'
        challenge_payload = self._json(challenge_res)
        error_code, error_message = self._error(challenge_payload)
        if error_code == "attendance_already_done":
            logger.info(f"{site} 今日已签到")
            return True, '今日已签到'
        if challenge_res.status_code not in (200, 201):
            detail = error_message or '获取签到题目失败'
            return False, f'签到失败，{detail}'
        challenge = self._data(challenge_payload)
        if not challenge:
            return False, '签到失败，签到题目返回数据异常'

        challenge_id = challenge.get("challenge_id")
        image_url = challenge.get("image_url")
        choices = challenge.get("choices")
        choice_count = len(choices) if isinstance(choices, list) else 0
        logger.debug(
            f"{site} 签到题目：challenge_id={challenge_id}, "
            f"choice_count={choice_count}, "
            f"expires_in={challenge.get('expires_in')}, "
            f"changes_left={challenge.get('changes_left')}"
        )
        if not challenge_id or not image_url or not isinstance(choices, list) or not choices:
            return False, '签到失败，未获取到签到题目'
        image_url = urljoin("https://www.tjupt.org", image_url)
        logger.info(f"获取到签到图片 {image_url}")
        logger.info(f"获取到所有签到选项 {choices}")

        ok, img_base64 = self.download_image(
            image_url,
            site_cookie,
            ua,
            settings.PROXY if proxy else None,
            site,
        )
        if not ok:
            logger.error(f"签到失败，图片获取失败 {image_url}")
            return False, '签到失败，图片获取失败'

        ret, answer = openai.get_answer_with_img(
            "\n".join(str(choice) for choice in choices),
            img_base64,
        )
        if not ret:
            logger.error("ChatGPT请求失败，未返回答案")
            return False, '签到失败，ChatGPT未返回答案'
        logger.info(f"ChatGPT返回答案 {answer}")

        normalized_answer = str(answer).strip().lower()
        choice = next((
            index for index, option in enumerate(choices)
            if str(option).strip().lower() == normalized_answer
        ), None)
        if choice is None:
            return False, '签到失败，未获取到匹配答案'

        submit_body = {
            "challenge_id": challenge_id,
            "choice": choice,
            "mode": mode,
        }
        if pledge is not None:
            submit_body["pledge"] = pledge
        logger.debug(
            f"{site} 提交签到：challenge_id={challenge_id}, "
            f"choice_index={choice}, answer={choices[choice]}, mode={mode}, "
            f"include_pledge={include_pledge}"
        )
        submit_res = self._request(
            "POST", self._submit_url,
            site_cookie, ua, proxy, timeout,
            json_body=submit_body,
        )
        if submit_res is None:
            logger.debug(f"{site} 签到提交请求失败")
            return False, '签到失败，签到接口请求失败'
        logger.debug(
            f"{site} 签到提交响应：HTTP {submit_res.status_code}"
        )
        if submit_res.status_code == 401 or submit_res.status_code == 403:
            return False, '签到失败，Cookie已失效'
        submit_payload = self._json(submit_res)
        error_code, error_message = self._error(submit_payload)
        if error_code == "attendance_already_done":
            logger.info(f"{site} 今日已签到")
            return True, '今日已签到'
        if error_code == "attendance_challenge_expired":
            return False, '签到失败，签到题目已过期'
        if error_code == "attendance_mode_changed":
            return False, '签到失败，签到状态已变化，请重新运行'
        if submit_res.status_code not in (200, 201):
            detail = error_message or '签到接口请求失败'
            return False, f'签到失败，{detail}'
        result = self._data(submit_payload)
        logger.debug(
            f"{site} 签到提交结果：error_code={error_code or '-'}, "
            f"correct={(result or {}).get('correct')}"
        )
        if result and result.get("correct") is True:
            logger.info(f"{site} 签到成功")
            user = data.get("user")
            uid = user.get("id") if isinstance(user, dict) else None
            record = result.get("record")
            added = record.get("added") if isinstance(record, dict) else None
            if uid is None or not added:
                logger.debug(f"{site} 签到排行缺少uid或签到时间")
            else:
                self._rank(
                    site=site,
                    uid=uid,
                    added=added,
                    site_cookie=site_cookie,
                    ua=ua,
                    proxy=proxy,
                    timeout=timeout,
                )
            return True, '签到成功'
        if result and result.get("correct") is False:
            return False, '签到完成，答案有误'
        return False, '签到失败，未返回可确认的签到结果'

    def _rank(self, site, uid, added, site_cookie, ua, proxy, timeout):
        try:
            sign_time = datetime.strptime(str(added)[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            logger.debug(f"{site} 签到排行跳过，签到时间格式异常：{added}")
            return False
        rank_date = sign_time.strftime("%Y-%m-%d")
        format_hour = sign_time.strftime("%Y年%m月%d日%H时")
        url = f"{self._records_url}?page=1&per_page=100"
        records_res = self._request(
            "GET", url, site_cookie, ua, proxy, timeout
        )
        if records_res is None or records_res.status_code != 200:
            logger.debug(f"{site} 签到排行请求失败")
            return False
        payload = self._json(records_res)
        raw_records = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(raw_records, list):
            logger.debug(f"{site} 签到排行返回数据异常")
            return False
        today_records = [
            item.get("record")
            for item in raw_records
            if isinstance(item, dict)
            and isinstance(item.get("record"), dict)
            and item["record"].get("added_date") == rank_date
        ]

        today_records.sort(key=lambda record: record.get("added", ""))
        for index, record in enumerate(today_records):
            if record.get("uid") != uid:
                continue
            rank = index + 1
            logger.info(f"{site} {format_hour}签到排名为：{rank}")
            logger.debug(
                f"{site} 签到排行：uid={uid}, rank={rank}, "
                f"today_count={len(today_records)}"
            )
            return True

        logger.debug(f"{site} 签到排行第一页未找到uid={uid}")
        return False

