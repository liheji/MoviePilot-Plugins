import re
from urllib.parse import urlparse

from lxml import etree

from ..parser import apply_site_lock, evaluate_task
from .base import NexusTaskSite


TRACK_BY_LABEL = {
    "保种": "seed",
    "转种": "transfer",
    "发布": "publish",
}
CLAIM_FIELDS = ("action", "token", "track", "official", "tier")
STATUS_CODES = ("open", "active", "busy", "claimed")


def _classes(node) -> set:
    return set((node.get("class") or "").split())


def _has_class(node, name: str) -> bool:
    return name in _classes(node)


def _text(node) -> str:
    if node is None:
        return ""
    return " ".join(
        value.strip()
        for value in node.itertext()
        if value and value.strip()
    )


def _rows(root):
    return root.xpath(
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' ps-row ')]"
    )


def _row_fields(row):
    forms = row.xpath(
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' ps-act ')]"
        "//form"
    )
    if not forms:
        forms = row.xpath(".//form")
    if not forms:
        return {}, False
    form = forms[0]
    action_path = urlparse(form.get("action") or "").path
    valid_endpoint = (
        (form.get("method") or "").casefold() == "post"
        and action_path in {"task.php", "/task.php"}
    )
    fields = {}
    for node in form.xpath(".//input[@type='hidden'][@name]"):
        name = (node.get("name") or "").strip()
        if name:
            fields[name] = (node.get("value") or "").strip()
    return fields, valid_endpoint


def _status_code(row) -> str:
    status_node = row.xpath(
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' ps-status ')]"
        "//span[contains(concat(' ', normalize-space(@class), ' '), ' st ')]"
    )
    if status_node:
        classes = _classes(status_node[0])
        for code in STATUS_CODES:
            if code in classes:
                return code
    data_status = (row.get("data-status") or "").strip().casefold()
    if data_status:
        return data_status
    row_classes = _classes(row)
    for code in STATUS_CODES:
        if f"is-{code}" in row_classes:
            return code
    return ""


def _track_and_official(row, fields, name):
    parts = name.split()
    label = parts[0] if parts else ""
    track = fields.get("track") or TRACK_BY_LABEL.get(label, label)
    if fields.get("official") in {"0", "1"}:
        official = fields["official"]
    elif _has_class(row, "official") or ("官种" in parts and "非官种" not in parts):
        official = "1"
    else:
        official = "0"
    return track, official, label


def _claim_button(row):
    buttons = row.xpath(
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' ps-act ')]"
        "//button|"
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' ps-act ')]"
        "//input[@type='submit' or @type='button']"
    )
    if not buttons:
        buttons = row.xpath(".//button")
    return buttons[0] if buttons else None


class NovaHdTaskSite(NexusTaskSite):
    """NovaHD task catalog."""

    site_url = "novahd.top"

    @staticmethod
    def parse_tasks(html: str, now, hourly_magic: float = 0,
                    user_level: str = "", join_days=None):
        if not html:
            return []
        root = etree.HTML(html)
        if root is None:
            return []

        records = []
        tiers = {}
        for row in _rows(root):
            fields, valid_endpoint = _row_fields(row)
            name = (row.get("data-text") or "").strip()
            if not name:
                continue
            track, official, track_label = _track_and_official(
                row, fields, name
            )
            if not track:
                continue
            key = (track, official)
            tiers[key] = tiers.get(key, 0) + 1
            tier = fields.get("tier")
            if not (tier or "").isdigit():
                tier = str(tiers[key])
            records.append((row, fields, valid_endpoint, name, track,
                            official, track_label, tier))

        tasks = []
        for (row, fields, valid_endpoint, name, track, official,
             track_label, tier) in records:
            status_code = _status_code(row)
            status_node = row.xpath(
                ".//div[contains(concat(' ', normalize-space(@class), ' '), ' ps-status ')]"
                "//span[contains(concat(' ', normalize-space(@class), ' '), ' st ')]"
            )
            status_text = _text(status_node[0]) if status_node else ""
            detail_node = row.xpath(
                ".//div[contains(concat(' ', normalize-space(@class), ' '), ' ps-status ')]"
                "//small"
            )
            status_detail = _text(detail_node[0]) if detail_node else ""

            form_action = fields.get("action") or ""
            form_has_fields = all(fields.get(field) for field in CLAIM_FIELDS)
            button = _claim_button(row)
            if button is None:
                button_text = ""
            else:
                button_text = _text(button) or (button.get("value") or "")
            button_disabled = (
                button is None
                or button.get("disabled") is not None
                or _has_class(button, "disabled")
            )
            claimable = (
                status_code == "open"
                and valid_endpoint
                and form_action == "start"
                and form_has_fields
                and not button_disabled
                and any(
                    word in button_text
                    for word in ("开启", "领取", "认领", "开始")
                )
            )
            claimed = status_code in {"active", "claimed"}

            goal_nodes = row.xpath(
                ".//div[contains(concat(' ', normalize-space(@class), ' '), ' ps-goal ')]"
                "//b"
            )
            goal_text = _text(goal_nodes[0]) if goal_nodes else ""
            reward_nodes = row.xpath(
                ".//div[contains(concat(' ', normalize-space(@class), ' '), ' ps-reward ')]"
                "//b"
            )
            reward = _text(reward_nodes[0]) if reward_nodes else ""
            reward_blocks = row.xpath(
                ".//div[contains(concat(' ', normalize-space(@class), ' '), ' ps-reward ')]"
            )
            reward_text = _text(reward_blocks[0]) if reward_blocks else ""
            draw_match = re.search(r"抽奖\s*([\d,]+)\s*次", reward_text)

            metrics = []
            if goal_text:
                metrics.append(f"完成目标: {goal_text} 个")
            if draw_match:
                metrics.append(f"抽奖奖励: {draw_match.group(1)} 次")
            official_label = "官种" if official == "1" else "非官种"
            categories = [track_label] if track_label else []
            categories.append(official_label)

            unavailable_reason = status_text or status_code or "不可领取"
            if status_detail:
                unavailable_reason = f"{unavailable_reason}（{status_detail}）"

            claim_request = None
            if (
                valid_endpoint
                and form_action == "start"
                and form_has_fields
            ):
                claim_request = {
                    "path": "/task.php",
                    "data": {
                        field: fields[field]
                        for field in CLAIM_FIELDS
                    },
                }

            task = {
                "task_id": f"{track}:{official}:{tier}",
                "exam_id": None,
                "name": name,
                "metrics": metrics,
                "metric_values": {},
                "start": "",
                "end": "",
                "duration_hours": None,
                "target": "所有用户",
                "reward": reward,
                "reward_name": "完成奖励魔力",
                "penalty": "",
                "penalty_name": "",
                "extra_fields": {},
                "claimants": "不限",
                "claimed_count": 0,
                "claim_limit": None,
                "registered_days_min": None,
                "registered_days_max": None,
                "description": "",
                "action_text": button_text,
                "claimed": claimed,
                "claimable": claimable,
                "categories": categories,
                "seed_points": None,
                "publish": None,
                "upload": None,
                "download": None,
                "seeding_hours": None,
                "min_hourly_magic": None,
                "status_managed": True,
                "status_code": status_code,
                "status_text": status_text,
                "status_detail": status_detail,
                "unavailable_reason": unavailable_reason,
                "claim_request": claim_request,
            }
            task["state"] = evaluate_task(
                task, hourly_magic, now, user_level, join_days
            )
            tasks.append(task)
        return apply_site_lock(tasks)

    @staticmethod
    def claim_request(task):
        request = task.get("claim_request")
        if not isinstance(request, dict) or request.get("path") != "/task.php":
            raise ValueError("任务不包含可提交的领取表单")
        data = request.get("data")
        if not isinstance(data, dict) or not all(
            data.get(field) for field in CLAIM_FIELDS
        ):
            raise ValueError("任务领取表单字段不完整")
        if data.get("action") != "start":
            raise ValueError("任务领取表单操作无效")
        return "/task.php", {
            field: data[field]
            for field in CLAIM_FIELDS
        }

    @staticmethod
    def parse_claim_response(response, task):
        text = getattr(response, "text", "") or ""
        root = etree.HTML(text)
        if root is not None:
            messages = root.xpath(
                "//*[contains(concat(' ', normalize-space(@class), ' '), ' ps-msg ')]"
            )
            for node in messages:
                message = _text(node)
                if _has_class(node, "ps-ok"):
                    return True, message or "领取成功"
                if _has_class(node, "ps-bad"):
                    return False, message or "领取失败"

            expected = task.get("claim_request", {}).get("data") or {}
            for row in _rows(root):
                fields, _ = _row_fields(row)
                same_form = all(
                    fields.get(field) == expected.get(field)
                    for field in ("track", "official", "tier")
                )
                same_name = (
                    row.get("data-text") or ""
                ).strip() == (task.get("name") or "").strip()
                if (
                    (same_form or same_name)
                    and _status_code(row) in {"active", "claimed"}
                ):
                    return True, "已领取"
        return False, "领取响应未返回明确结果"
