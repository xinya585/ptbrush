#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""
@File    :   mteam.py
@Time    :   2024/11/02 14:37:48
@Author  :   huihuidehui 
@Desc    :   None
"""


from datetime import datetime, timedelta
import json
from time import sleep
from typing import Generator, Optional

from loguru import logger
from model import Torrent
from ptsite import BaseSiteSpider
from ptsite.base import human_size
import jsonpath


class MTeamSpider(BaseSiteSpider):
    TYPE = "mteam"
    NAME = "M-Team"
    HOST = "api.m-team.cc"
    API = "api/torrent/search"
    TORRENT_API = "api/torrent/genDlToken"
    DETAIL_API = "api/torrent/detail"
    PAGE_SIZE = 200
    BODYS = [
        # 电影最新
        {
            "categories": [],
            "mode": "movie",
            "visible": 1,
            "pageNumber": 1,
            "pageSize": 200,
            "sortDirection": "DESC",
            "sortField": "CREATED_DATE",
            "discount":"FREE",
        },
        # 成人最新
        {
            "categories": [],
            "mode": "adult",
            "visible": 1,
            "pageNumber": 1,
            "pageSize": 200,
            "sortDirection": "DESC",
            "sortField": "CREATED_DATE",
            "discount":"FREE",
        },
        # 电视最新
        {
            "categories": [],
            "mode": "tvshow",
            "visible": 1,
            "pageNumber": 1,
            "pageSize": 200,
            "sortDirection": "DESC",
            "sortField": "CREATED_DATE",
            "discount":"FREE",
        },
        # 综合最新
        {
            "categories": [],
            "mode": "normal",
            "visible": 1,
            "pageNumber": 1,
            "pageSize": 200,
            "sortDirection": "DESC",
            "sortField": "CREATED_DATE",
            "discount":"FREE",
        },
        # 排行榜 下载数最多
        {
            "categories": [],
            "mode": "rankings",
            "visible": 1,
            "pageNumber": 1,
            "pageSize": 100,
            "sortDirection": "DESC",
            "sortField": "LEECHERS",
        },
    ]

    

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # M-Team 的 Web API 只用 x-api-key 鉴权：同时塞一个裸 Authorization 会被回 code=1「無效的請求」
        api_key = str(self.options.get("api_key") or "").strip()
        if api_key:
            self.headers["x-api-key"] = api_key
        token = str(self.options.get("token") or "").strip()
        if token:
            self.headers["Authorization"] = token
        self.headers.setdefault("Content-Type", "application/json")

    # 出错时日志里只留这么多字：整段响应（尤其是被劫持时拿回的网页）会把日志撑成几十 KB
    ERR_SNIPPET = 200

    def _brief(self, text: str) -> str:
        text = " ".join((text or "").split())
        head = text[:15].lower()
        tag = "[HTML]" if head.startswith(("<!doc", "<html", "<?xml")) else ""
        return f"{tag}{text[:self.ERR_SNIPPET]}"

    @staticmethod
    def _peer_of(resp) -> str:
        """尽力拿对端 IP，方便判断请求到底被导去了哪台机器（拿不到就返回空串）。"""
        try:
            sock = resp.raw._connection.sock
            return str(sock.getpeername()[0]) if sock else ""
        except Exception:
            return ""

    def _search_once(self, body):
        """请求一次搜索接口。返回 (data, err)；
        err 为 None 表示成功，否则形如 ("non_json", 摘要, 原文) 或 ("api", 说明, "")。"""
        resp = self.fetch(
            url=f"https://{self.HOST}/{self.API}",
            method="POST",
            data=json.dumps(body),
        )
        text = resp.text
        try:
            payload = json.loads(text)
        except Exception:
            meta = f"server={resp.headers.get('server', '?')} peer={self._peer_of(resp) or '?'}"
            return None, ("non_json", meta, text)
        # 正常是 {"code":0,"data":{...}}，但被劫持/被网关改写时可能回顶层数组或纯字符串：
        # 直接 .get 会 AttributeError，而这里没有被上层 try 包住，会把整轮抓种打断。
        if not isinstance(payload, dict):
            meta = f"server={resp.headers.get('server', '?')} peer={self._peer_of(resp) or '?'}"
            return None, ("non_json", meta, text)
        code = payload.get("code")
        if code not in (0, "0", None):
            return None, ("api", f"code={code} message={payload.get('message')}", "")
        data = payload.get("data")
        # search 接口正常是 {"data": {"data": [...], "total": N}}，但个别版本/网关会把
        # data 直接给成列表；以前固定 .get("data") 遇到 list 就 AttributeError，
        # 而这个异常在最外层没有被接住，会把整轮抓种打断。
        if isinstance(data, dict):
            return data.get("data"), None
        if isinstance(data, list):
            return data, None
        return None, None

    # 出口被劫持时拿回的是网页而不是 JSON，重试多半就通了；3 次足够把偶发失败压到很低
    SEARCH_TRIES = 3

    def free_torrents(self) -> Generator[Torrent, Torrent, Torrent]:
        for body in self._bodies():
            logger.info(
                f"searching mt body:{json.dumps(body, separators=(',', ':'), ensure_ascii=False)}"
            )
            data, err = None, None
            for attempt in range(1, self.SEARCH_TRIES + 1):
                data, err = self._search_once(body)
                if not err:
                    break
                if err[0] != "non_json":
                    break  # 401/403 这类换几次也没用，直接报出来
                if attempt < self.SEARCH_TRIES:
                    logger.warning(
                        f"mt search 第{attempt}次拿到非 JSON 响应（{err[1]}），2 秒后重试：{self._brief(err[2])}"
                    )
                    sleep(2)
            if err:
                if err[0] == "non_json":
                    logger.error(
                        f"mt search 连续 {self.SEARCH_TRIES} 次拿到非 JSON（{err[1]}），"
                        f"基本可判定出口异常/被劫持：{self._brief(err[2])}"
                    )
                else:
                    logger.error(f"mt search 接口拒绝（401/403 一般是 api_key 权限不足或已过期）：{err[1]}")
                sleep(60)
                continue
            if data:
                skipped = 0
                for item in data:
                    try:
                        promotion = self._promotion_of(item)
                        if not self._promotion_allowed(promotion):
                            continue
                        free_end = self._parse_free_end_time(item)
                        # 免费种却拿不到结束时间，按默认小时数估算，避免被当成永久免费
                        torrent = self._parse_torrent(
                            item,
                            promotion=promotion,
                            fallback_hours=promotion in ("free", "free_2x") and not free_end,
                        )
                        if torrent is None:
                            skipped += 1
                            continue
                        yield torrent
                    except Exception as e:  # noqa: BLE001
                        # 单条坏数据只丢这一条，整轮抓种继续
                        skipped += 1
                        logger.warning(
                            f"mt 种子解析失败，跳过这一条（id={item.get('id')}）：{e}"
                        )
                if skipped:
                    logger.warning(f"mt 本轮共跳过 {skipped} 条无法解析的种子（其余已正常返回）")

            # 睡会，别请求太快
            sleep(60)

    def _bodies(self):
        """按配置决定搜索条件：只要免费时用服务端 discount 过滤，否则放开让客户端筛。"""
        allow_only_free = set(self.promotions) <= {"free", "free_2x"} and "all" not in self.promotions
        bodies = []
        for body in self.BODYS:
            body = dict(body)
            if allow_only_free:
                body["discount"] = "FREE"
            else:
                # 让服务端不要用 FREE 过滤，否则 2X / 半价种子根本搜不出来
                body.pop("discount", None)
            bodies.append(body)
        return bodies

    def _promotion_of(self, item: dict) -> str:
        """把 M-Team 的 discount 归一化成 free / free_2x / 2x / half_down / none。"""
        discount = (jsonpath.jsonpath(item, "$.status.discount") or [""])[0] or ""
        discount = str(discount).upper()
        if "2X" in discount and "FREE" in discount:
            return "free_2x"
        if "FREE" in discount:
            return "free"
        if "2X" in discount:
            return "2x"
        if "50" in discount or "HALF" in discount:
            return "half_down"
        statuses = jsonpath.jsonpath(item, "$.status.mallSingleFree.status") or []
        if statuses and statuses[0] == "ONGOING":
            return "free"
        return "none"

    def _promotion_allowed(self, promotion: str) -> bool:
        if "all" in self.promotions:
            return True
        if promotion == "none":
            return False
        return promotion in self.promotions

    def _is_hit_and_run(self, item: dict) -> bool:
        for path in ("$.status.hr", "$.status.hitAndRun", "$.status.hitandrun", "$.hr"):
            values = jsonpath.jsonpath(item, path)
            if not values:
                continue
            value = values[0]
            # 接口把布尔写成 "false" / "0" / "no" 时不能当「非空即真」：以前只排了
            # 小写 "no"，"false"/"FALSE"/"N" 这些写法都会把整站种子标成有 H&R，
            # 排除 H&R 的加种分支于是一颗都不加。
            if isinstance(value, str):
                if value.strip().lower() in ("", "0", "false", "no", "none", "null", "n"):
                    continue
                return True
            if value in (False, 0, None):
                continue
            return True
        return False



    def _parse_free_end_time(self, item:dict)->Optional[str]:
        discount_end_times_1 = jsonpath.jsonpath(item, "$.status.discountEndTime")
        if discount_end_times_1 and discount_end_times_1[0]:
            return discount_end_times_1[0]
        discount_end_times_2 = jsonpath.jsonpath(item, "$.status.mallSingleFree.endDate")
        if discount_end_times_2 and discount_end_times_2[0]:
            return discount_end_times_2[0]
        return None
        

    def _parse_torrent(self, item: dict, promotion: str = "free", fallback_hours: bool = False) -> Optional[Torrent]:
        """把 mt 接口的一条记录转成 Torrent；关键字段缺失就返回 None（跳过这一条）。

        这里以前是「裸解析」：`item.get("status").get(...)` 遇到没有 status 的条目直接
        AttributeError，`int(item.get("size"))` 遇到空值/非纯数字直接 ValueError，
        而它是在 free_torrents 的生成器里被 yield 的——一颗坏条目会把整轮抓种打断，
        站点看着像「抓取失败」。抓种宁可少一条，也不能让整站停摆。
        """
        tid = item.get("id")
        if tid in (None, ""):
            logger.warning("mt 条目缺少 id，跳过")
            return None
        try:
            size = int(str(item.get("size")).replace(",", "").strip())
        except (TypeError, ValueError):
            logger.warning(f"mt 种子体积解析失败，跳过这一条（id={tid} size={item.get('size')!r}）")
            return None
        if size <= 0:
            # 体积 0 / 字段缺失：和 NexusPHP、Gazelle、PeerGo 三个适配器同口径，
            # 产出前就丢掉。0 体积一旦入库会覆盖候选库里上一次解析正确的体积，
            # 「体积区间」把大种当 0 字节放行，站点体积配额也不计它。
            logger.warning(f"mt 种子体积为 0 或缺失，跳过这一条（id={tid} size={item.get('size')!r}）")
            return None

        status = item.get("status") or {}
        free_end_time = None
        free_end_time_str = self._parse_free_end_time(item)
        if free_end_time_str:
            raw = str(free_end_time_str).strip()
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
                try:
                    free_end_time = datetime.strptime(raw[:19], fmt)
                    break
                except ValueError:
                    continue
            if free_end_time is None:
                logger.warning(f"mt 免费结束时间格式认不出（id={tid}：{raw[:32]!r}），按默认时长估算")
        if free_end_time is None:
            # 免费 / 2X免费 却拿不到（或认不出）结束时间：一律按站点配置的默认时长估算，
            # 绝不能退回下面那条「按 7 天永久免费」——那等于替站点担保这颗种能白下 7 天，
            # 免费其实早就结束的话，多下的每一个字节都记进下载量、白烧分享率。
            if fallback_hours or promotion in ("free", "free_2x"):
                free_end_time = datetime.now() + timedelta(hours=self.default_free_hours)
            else:
                free_end_time = datetime.now() + timedelta(days=7)

        published = self._created_time(item)
        torrent = Torrent(
            name=item.get("name") or str(tid),
            id=tid,
            seeders=self._int(status.get("seeders")),
            leechers=self._int(status.get("leechers")),
            size=size,
            created_time=published or datetime.now(),
            pub_time=published,
            free_end_time=free_end_time,
            site=self.site_name,
            promotion=promotion,
            hit_and_run=self._is_hit_and_run(item),
        )

        return torrent

    @staticmethod
    def _int(value) -> int:
        """接口里的计数可能是 "1,234" / 空 / None，别让 int() 把整轮抓种炸掉。"""
        try:
            return int(str(value).replace(",", "").strip() or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _created_time(item: dict) -> Optional[datetime]:
        """M-Team 的 createdDate（站点本地时间，形如 2026-12-18 21:38:50）；解析不到返回 None。"""
        raw = str(item.get("createdDate") or "").strip()
        if not raw:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(raw[:19], fmt)
            except ValueError:
                continue
        return None

    def search(self, keyword: str, limit: int = 60):
        """按关键字搜站内种子（搜片 → 跨站搜资源）。"""
        kw = (keyword or "").strip()
        if len(kw) < 2:
            return []
        body = {
            "keyword": kw,
            "pageNumber": 1,
            "pageSize": min(100, max(20, limit)),
            "visible": 1,
            "categories": [],
        }
        data, err = None, None
        for attempt in range(1, self.SEARCH_TRIES + 1):
            data, err = self._search_once(body)
            if not err or err[0] != "non_json":
                break
            if attempt < self.SEARCH_TRIES:
                sleep(1.5)
        if err:
            logger.warning(f"mt 站内搜索「{kw}」失败：{err[1] if err[0] != 'non_json' else self._brief(err[2])}")
            return []

        base = (self.options.get("base_url") or "https://kp.m-team.cc").rstrip("/")
        results = []
        for item in (data or []):
            status = item.get("status") or {}
            try:
                size = int(item.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            results.append({
                "id": item.get("id"),
                "name": item.get("name") or "",
                "subtitle": (item.get("smallDescr") or "").strip()[:220],
                "size": size,
                "size_text": human_size(size),
                "seeders": self._int(status.get("seeders")),
                "leechers": self._int(status.get("leechers")),
                "promotion": self._promotion_of(item),
                "hr": self._is_hit_and_run(item),
                "created": str(item.get("createdDate") or "")[:16],
                "detail_url": f"{base}/detail/{item.get('id')}",
            })
        results.sort(key=lambda x: x["seeders"], reverse=True)
        return results[:limit]

    def parse_torrent_link(self, torrent_id: str) -> str:
        """
        获取种子下载链接。

        M-Team 的两个接口要求不同的请求体编码：
        - search 要 application/json（headers 里常驻 Content-Type: application/json）
        - genDlToken 只认 form-urlencoded
        两者共用同一份 headers，带着 json 头发 form 体会被一律回 code=1「參數錯誤」，
        这正是馒头候选全部卡在「获取种子下载链接失败」的原因。这里临时摘掉
        Content-Type（不带头时 requests 自动按 form 编码），拿到响应再恢复。
        """
        content_type = self.headers.pop("Content-Type", None)
        try:
            response = self.fetch(
                url=f"https://{self.HOST}/{self.TORRENT_API}",
                method="POST",
                data={"id": str(torrent_id)},
            )
        finally:
            if content_type:
                self.headers["Content-Type"] = content_type
        try:
            payload = json.loads(response.text)
        except Exception:
            logger.error(f"mt genDlToken 返回非 JSON：{self._brief(response.text)}")
            return None
        # 网关/劫持把响应改写成顶层数组或纯字符串时，`payload.get` 会 AttributeError，
        # 一路冒到加种循环里只会记成「处理种子异常」（还带个 'list' object has no attribute 'get'），
        # 看不出是站点响应坏了。和同文件 _search_once 一样，先确认是对象再取字段。
        if not isinstance(payload, dict):
            logger.error(f"mt genDlToken 返回的不是 JSON 对象：{self._brief(response.text)}")
            return None
        code = payload.get("code")
        if code not in (0, "0", None):
            logger.error(
                f"mt genDlToken 被拒：code={code} message={payload.get('message')} id={torrent_id}"
            )
            return None
        data = payload.get("data")
        # 正常是字符串 URL，个别版本回 {"url": "..."}
        if isinstance(data, dict):
            return data.get("url") or ""
        return data or ""

    def torrent_missing(self, torrent_id) -> Optional[bool]:
        """站点上这颗种子还在不在：True=已删/不存在，False=还在，None=判断不了。

        M-Team 的详情接口 `api/torrent/detail` 只收 form 表单（带 JSON 头会被回
        「參數錯誤」），所以这里和 genDlToken 一样临时摘掉 Content-Type。
        只认明确信号：code=0 且有 data → 还在；code=1 且 message 是「種子未找到」→ 已删；
        其它（401、参数错误、非 JSON、网络失败）一律 None，交给下一轮再看。
        """
        tid = str(torrent_id or "").strip()
        if not tid.isdigit():
            return None
        content_type = self.headers.pop("Content-Type", None)
        try:
            resp = self.fetch(
                url=f"https://{self.HOST}/{self.DETAIL_API}",
                method="POST",
                data={"id": tid},
            )
        except Exception as e:  # noqa: BLE001
            logger.info(f"[{self.site_name}] 核对种子 {tid} 是否还在站点失败（不作结论）：{e}")
            return None
        finally:
            if content_type:
                self.headers["Content-Type"] = content_type
        code = int(getattr(resp, "status_code", 200) or 200)
        if code in (404, 410):
            return True
        try:
            payload = json.loads(resp.text or "")
        except Exception:  # noqa: BLE001
            logger.info(f"[{self.site_name}] 核对种子 {tid} 时详情接口返回非 JSON（不作结论）")
            return None
        # 同 parse_torrent_link：不是 JSON 对象（顶层数组/字符串）就别往里取字段，
        # 否则 AttributeError 会让「Tracker 报错 → 核对」整条判成失败而不是「判断不了」。
        if not isinstance(payload, dict):
            logger.info(f"[{self.site_name}] 核对种子 {tid} 时详情接口返回的不是 JSON 对象（不作结论）")
            return None
        if payload.get("code") in (0, "0"):
            # code=0 但 data 为空说明接口行为变了，别据此下结论
            return False if payload.get("data") else None
        message = str(payload.get("message") or "")
        if any(k in message for k in ("種子未找到", "种子未找到", "不存在", "未找到", "not found", "Not Found")):
            return True
        return None

    def download_torrent_content(self, torrent_link:str)->Optional[bytes]:
        """
        获取种子内容。

        失败一律返回 None，不往外抛：`add_brush_torrent` 是逐个种子调它的，
        这里抛异常会连带把整轮刷流打断（连诊断报告和通知都写不出来）。
        `fetch` 自己重试用尽后是 raise 而不是返回 None，所以必须在这里兜住；
        返回非 JSON 才说明拿到的是真种子，JSON 一律当错误页处理。
        """
        try:
            torrent_download_res = self.fetch(torrent_link, verify=False)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[{self.site_name}] 下载种子失败：{e}（link:{torrent_link}）")
            return None
        if torrent_download_res is None:
            logger.error(f"[{self.site_name}] 下载种子没有响应（link:{torrent_link}）")
            return None
        try:
            json.loads(torrent_download_res.text or "")
        except Exception:  # noqa: BLE001  非 JSON = 真的种子内容
            content = torrent_download_res.content
            if not content:
                logger.error(f"[{self.site_name}] 下载种子拿到空内容（link:{torrent_link}）")
                return None
            # 「非 JSON 就是种子」这个判定漏掉了 HTML：Cloudflare 502、站点维护页、
            # 登录墙都是 HTML，原样当种子交给 qBittorrent，加种只会报一个解析失败，
            # 用户看不到真正原因。这里补一道 bencode 校验，并说清响应是什么。
            if not self._looks_like_torrent(content):
                logger.error(
                    f"[{self.site_name}] 下载链接返回的不是种子（{self._describe_bad_body(torrent_download_res)}）"
                    f"（link:{torrent_link}）"
                )
                return None
            return content
        logger.error(f"mt download torrent link error:{torrent_download_res.text} link:{torrent_link}")
        return None
