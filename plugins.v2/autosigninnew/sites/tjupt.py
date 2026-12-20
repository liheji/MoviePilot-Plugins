from datetime import datetime
from typing import Tuple
from urllib.parse import urljoin, urlparse

from lxml import etree
from ruamel.yaml import CommentedMap

from app.core.config import settings
from app.log import logger
from app.plugins.autosigninnew.sites import _ISiteSigninHandler
from app.utils.http import RequestUtils
from app.utils.string import StringUtils


class Tjupt(_ISiteSigninHandler):
    """
    北洋签到
    """
    # 匹配的站点Url，每一个实现类都需要设置为自己的站点Url
    site_url = "tjupt.org"

    # 签到地址
    _sign_in_url = 'https://www.tjupt.org/attendance.php'
    _v2_status_url = 'https://www.tjupt.org/api/v2/attendance'
    _v2_challenge_url = 'https://www.tjupt.org/api/v2/attendance/challenges'
    _v2_submit_url = 'https://tjupt.org/api/v2/attendance'
    _v2_records_url = 'https://tjupt.org/api/v2/attendance/records'
    _v2_page_url = 'https://www.tjupt.org/v2/attendance'

    # 已签到
    _sign_regex = ['<a href="attendance.php">今日已签到</a>']

    # 签到成功
    _succeed_regex = ['这是您的首次签到，本次签到获得\\d+个魔力值。',
                      '签到成功，这是您的第\\d+次签到，已连续签到\\d+天，本次签到获得\\d+个魔力值。',
                      '重新签到成功，本次签到获得\\d+个魔力值',
                      '<a href="attendance.php">今日已签到</a>',
                      '[今日已签到]']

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
        render = site_info.get("render")
        timeout = site_info.get("timeout")
        openai = site_info.get("openai")

        if not openai:
            logger.error("ChatGPT插件未配置")
            return False, '签到失败，ChatGPT插件未配置'

        probe_res = RequestUtils(
            cookies=site_cookie,
            ua=ua,
            proxies=settings.PROXY if proxy else None,
            timeout=timeout or 20,
        ).get_res(url=self._sign_in_url, allow_redirects=False)
        probe_status = probe_res.status_code if probe_res else None
        probe_location = probe_res.headers.get("Location", "") if probe_res else ""
        logger.debug(
            f"{site} 旧签到入口探测：status={probe_status}, "
            f"location={probe_location or '-'}"
        )
        if (
            probe_res is not None
            and probe_res.status_code == 302
            and urlparse(probe_location).path.rstrip("/") == "/v2/attendance"
        ):
            return self._signin_v2(
                site=site,
                site_cookie=site_cookie,
                ua=ua,
                proxy=proxy,
                timeout=timeout,
                openai=openai,
            )

        # 获取北洋签到页面html
        html_text = self.get_page_source(url=self._sign_in_url,
                                         cookie=site_cookie,
                                         ua=ua,
                                         proxy=proxy,
                                         render=render,
                                         timeout=timeout)

        # 获取签到后返回html，判断是否签到成功
        if not html_text:
            logger.error(f"{site} 签到失败，请检查站点连通性")
            return False, '签到失败，请检查站点连通性'

        if "login.php" in html_text:
            logger.error(f"{site} 签到失败，Cookie已失效")
            return False, '签到失败，Cookie已失效'

        sign_status = self.sign_in_result(html_res=html_text,
                                          regexs=self._sign_regex)
        if sign_status:
            logger.info(f"{site} 今日已签到")
            return True, '今日已签到'

        # 没有签到则解析html
        html = etree.HTML(html_text)
        if not html:
            return False, '签到失败'
        img_url_list = html.xpath('//table[@class="captcha"]//img/@src')
        img_url = img_url_list[0] if img_url_list else ''

        if not img_url:
            logger.error(f"{site} 签到失败，未获取到签到图片")
            return False, '签到失败，未获取到签到图片'

        # 签到图片
        img_url = "https://www.tjupt.org" + img_url
        logger.info(f"获取到签到图片 {img_url}")

        # 签到答案选项
        values = html.xpath("//input[@name='ban_robot']/@value")
        options = html.xpath("//input[@name='ban_robot']/following-sibling::text()")

        if not values or not options:
            logger.error(f"{site} 签到失败，未获取到答案选项")
            return False, '签到失败，未获取到答案选项'

        # value+选项
        answers = list(zip(values, options))
        logger.info(f"获取到所有签到选项 {options}")

        ok, img_base64 = self.download_image(img_url, site_cookie, ua, proxy, site)
        if not ok:
            logger.error(f"签到失败，图片获取失败 {img_url}")
            return False, '签到失败，图片获取失败'

        ret, result = openai.get_answer_with_img("\n".join(options), img_base64)
        if not ret:
            logger.error("ChatGPT请求失败，未返回答案")
            return False, '签到失败，ChatGPT未返回答案'

        logger.info(f"ChatGPT返回答案 {result}")
        for value, answer in answers:
            if str(result).lower().strip() == str(answer).lower().strip():
                # 匹配成功
                return self.__signin(
                    answer=value,
                    site_cookie=site_cookie,
                    ua=ua,
                    proxy=proxy,
                    site=site
                )

        # 没有匹配签到成功，则签到失败
        return False, '签到失败，未获取到匹配答案'

    def _v2_data(self, payload):
        if not isinstance(payload, dict):
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else None

    def _v2_request(self, method, url, site_cookie, ua, proxy, timeout,
                    json_body=None):
        headers = {
            "Accept": "application/json, text/plain, */*",
            "X-TJUPT-Request": "1",
            "User-Agent": ua,
        }
        if urlparse(url).hostname == "www.tjupt.org":
            headers.update({
                "Referer": self._v2_page_url,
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

    def _v2_json(self, response):
        try:
            return response.json()
        except ValueError:
            return None

    def _v2_error(self, payload):
        if not isinstance(payload, dict):
            return None, None
        error = payload.get("error")
        if not isinstance(error, dict):
            return None, None
        return error.get("code"), error.get("message")

    def _signin_v2(self, site, site_cookie, ua, proxy, timeout, openai):
        logger.debug(
            f"{site} 进入v2签到："
            f"access_token_present={'access_token=' in str(site_cookie or '')}"
        )
        status_res = self._v2_request(
            "GET", self._v2_status_url, site_cookie, ua, proxy, timeout
        )
        if status_res is None:
            logger.debug(f"{site} v2签到状态接口请求失败")
            return False, '签到失败，签到接口请求失败'
        logger.debug(
            f"{site} v2签到状态接口响应：HTTP {status_res.status_code}"
        )
        if status_res.status_code == 401 or status_res.status_code == 403:
            return False, '签到失败，Cookie已失效'
        payload = self._v2_json(status_res)
        if payload is None:
            return False, '签到失败，签到接口返回数据异常'
        error_code, error_message = self._v2_error(payload)
        if error_code == "attendance_already_done":
            logger.info(f"{site} 今日已签到")
            return True, '今日已签到'
        if status_res.status_code != 200 or error_code:
            detail = error_message or '获取签到信息失败'
            return False, f'签到失败，{detail}'
        data = self._v2_data(payload)
        if not data:
            return False, '签到失败，签到接口返回数据异常'
        state = data.get("state")
        rules = data.get("rules")
        rules = rules if isinstance(rules, dict) else {}
        pledge = rules.get("pledge") if state == "first" else None
        logger.debug(
            f"{site} v2签到状态：state={state}, "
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
            f"{site} v2提交模式：state={state}, mode={mode}, "
            f"include_pledge={include_pledge}"
        )

        challenge_res = self._v2_request(
            "POST", self._v2_challenge_url,
            site_cookie, ua, proxy, timeout,
        )
        if challenge_res is None:
            logger.debug(f"{site} v2签到出题请求失败")
            return False, '签到失败，获取签到题目失败'
        logger.debug(
            f"{site} v2签到出题响应：HTTP {challenge_res.status_code}"
        )
        if challenge_res.status_code == 401 or challenge_res.status_code == 403:
            return False, '签到失败，Cookie已失效'
        challenge_payload = self._v2_json(challenge_res)
        error_code, error_message = self._v2_error(challenge_payload)
        if error_code == "attendance_already_done":
            logger.info(f"{site} 今日已签到")
            return True, '今日已签到'
        if challenge_res.status_code not in (200, 201):
            detail = error_message or '获取签到题目失败'
            return False, f'签到失败，{detail}'
        challenge = self._v2_data(challenge_payload)
        if not challenge:
            return False, '签到失败，签到题目返回数据异常'

        challenge_id = challenge.get("challenge_id")
        image_url = challenge.get("image_url")
        choices = challenge.get("choices")
        choice_count = len(choices) if isinstance(choices, list) else 0
        logger.debug(
            f"{site} v2签到题目：challenge_id={challenge_id}, "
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
            f"{site} v2提交签到：challenge_id={challenge_id}, "
            f"choice_index={choice}, answer={choices[choice]}, mode={mode}, "
            f"include_pledge={include_pledge}"
        )
        submit_res = self._v2_request(
            "POST", self._v2_submit_url,
            site_cookie, ua, proxy, timeout,
            json_body=submit_body,
        )
        if submit_res is None:
            logger.debug(f"{site} v2签到提交请求失败")
            return False, '签到失败，签到接口请求失败'
        logger.debug(
            f"{site} v2签到提交响应：HTTP {submit_res.status_code}"
        )
        if submit_res.status_code == 401 or submit_res.status_code == 403:
            return False, '签到失败，Cookie已失效'
        submit_payload = self._v2_json(submit_res)
        error_code, error_message = self._v2_error(submit_payload)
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
        result = self._v2_data(submit_payload)
        logger.debug(
            f"{site} v2签到提交结果：error_code={error_code or '-'}, "
            f"correct={(result or {}).get('correct')}"
        )
        if result and result.get("correct") is True:
            logger.info(f"{site} 签到成功")
            user = data.get("user")
            uid = user.get("id") if isinstance(user, dict) else None
            record = result.get("record")
            added = record.get("added") if isinstance(record, dict) else None
            if uid is None or not added:
                logger.debug(f"{site} v2签到排行缺少uid或签到时间")
            else:
                self._v2_rank(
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

    def _v2_rank(self, site, uid, added, site_cookie, ua, proxy, timeout):
        try:
            sign_time = datetime.strptime(str(added)[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            logger.debug(f"{site} v2签到排行跳过，签到时间格式异常：{added}")
            return False
        rank_date = sign_time.strftime("%Y-%m-%d")
        format_hour = sign_time.strftime("%Y年%m月%d日%H时")
        url = f"{self._v2_records_url}?page=1&per_page=100"
        records_res = self._v2_request(
            "GET", url, site_cookie, ua, proxy, timeout
        )
        if records_res is None or records_res.status_code != 200:
            logger.debug(f"{site} v2签到排行请求失败")
            return False
        payload = self._v2_json(records_res)
        raw_records = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(raw_records, list):
            logger.debug(f"{site} v2签到排行返回数据异常")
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
                f"{site} v2签到排行：uid={uid}, rank={rank}, "
                f"today_count={len(today_records)}"
            )
            return True

        logger.debug(f"{site} v2签到排行第一页未找到uid={uid}")
        return False

    def __signin(self, answer, site_cookie, ua, proxy, site):
        """
        签到请求
        """
        data = {
            'ban_robot': answer,
            'submit': '提交'
        }
        logger.debug(f"提交data {data}")
        sign_in_res = RequestUtils(cookies=site_cookie,
                                   ua=ua,
                                   proxies=settings.PROXY if proxy else None
                                   ).post_res(url=self._sign_in_url, data=data)
        if not sign_in_res or sign_in_res.status_code != 200:
            logger.error(f"{site} 签到失败，签到接口请求失败")
            return False, '签到失败，签到接口请求失败'

        # 获取签到后返回html，判断是否签到成功
        sign_status = self.sign_in_result(html_res=sign_in_res.text,
                                          regexs=self._succeed_regex)
        if sign_status:
            logger.info(f"{site} 签到成功")
            self.__rank(site_cookie, ua, proxy, site)
            return True, '签到成功'
        else:
            logger.error(f"{site} 签到失败，请到页面查看")
            return False, '签到失败，请到页面查看'

    def __rank(self, site_cookie, ua, proxy, site):
        """
        排名
        """
        # 当前时间
        from datetime import datetime
        timenow = datetime.now()
        format_hour = timenow.strftime("%Y年%m月%d日%H时")
        format_time = timenow.strftime("%Y-%m-%d %H:%M")[:-1]

        try:
            sign_in_rank = RequestUtils(
                cookies=site_cookie, ua=ua,
                proxies=settings.PROXY if proxy else None
            ).get_res('https://tjupt.org/topten.php?type=7&subtype=today_attend&orderby=added&order=DESC&all=1')

            if not sign_in_rank or sign_in_rank.status_code != 200:
                logger.error(f"{site} 获取{format_hour}签到排名失败")
                return False

            from lxml import etree
            html = etree.HTML(sign_in_rank.text)
            if len(html) <= 0:
                logger.error(f"{site} 获取{format_hour}签到排名失败")
                return False

            # 用户名
            xpath_user = html.xpath('//table[@id="info_block"]//td//span[1]/text()')
            username = xpath_user[0] if xpath_user else ''

            # 签到列表
            rank_list = []
            tr_elements = html.xpath('//td[@class="embedded"]//tr')
            for tr in tr_elements:
                second_td = tr.xpath('./td[2]')
                third_td = tr.xpath('./td[3]')
                if not second_td or not third_td:
                    continue
                second_td_text = second_td[0].text or ''.join(second_td[0].itertext()).strip()
                third_td_text = third_td[0].text or ''.join(third_td[0].itertext()).strip()
                if third_td_text.startswith(format_time):
                    rank_list.append({"user_name": second_td_text, "sign_time": third_td_text})

            rank_list.sort(key=lambda x: x['sign_time'])

            for i, item in enumerate(rank_list):
                if item['user_name'] == username:
                    logger.info(f"{site} {format_hour}签到排名为：{i + 1}")
                    return True
        except Exception as e:
            logger.error(f"{site} 获取{format_hour}签到排名失败，信息：{str(e)}")

        logger.error(f"{site} 获取{format_hour}签到排名失败")
        return False
