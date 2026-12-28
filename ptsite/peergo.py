#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""
PeerGo 站点适配器（rousi.pro 这类新版 PT 站）。

和 NexusPHP / M-Team 都不一样：
- 网页是 React 前端，数据走 /api/v1 的 JSON 接口
- 账号 / 种子列表用个人 API Key：Authorization: Bearer pgk_xxx
- 下种子只认网页登录态（__Host-peergo_session），API Key 请求下载接口会回
  {"code":"web_session_required"}，所以站点配置里 API Key 和 Cookie 要一起填

接口（2026-11 实测）：
- GET /api/v1/profile             账号概览（上传/下载/分享率/做种与下载中）
- GET /api/v1/torrents?page&page_size   最新种子列表（服务端会忽略 query / promotion 过滤）
- GET /api/v1/torrents/{id}/download    种子文件（必须带 Cookie）
"""
import re
from datetime import datetime, timedelta
from time import sleep
from typing import Any, Dict, Generator, List, Optional

from loguru import logger

from model import Torrent
from ptsite import BaseSiteSpider
from ptsite.base import human_size

# 小数秒 + 紧跟的时区（或直接到结尾）。Python 3.10 的 fromisoformat 只认 3 位或 6 位小数，
# PeerGo 实测给的是 5 位（2026-11-29T03:09:28.97746Z），必须补齐到 6 位才解析得出来。
_ISO_FRAC_RE = re.compile(r"\.(\d{1,9})(?=[+-]\d{2}:?\d{2}$|$)")


def _pad_frac(text: str) -> str:
    """把小数秒统一成 6 位（不足补 0、超出截断）。"""
    def _repl(match):
        digits = match.group(1)
        return "." + digits[:6].ljust(6, "0")

    return _ISO_FRAC_RE.sub(_repl, text, count=1)


def _parse_iso(value: Any) -> Optional[datetime]:
    """解析 PeerGo 的 ISO 时间（2026-11-29T03:09:28.97746Z），失败返回 None。"""
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        # 小数位数不是 3/6（PeerGo 给 5 位）时先规整到 6 位再试。以前这里是按位置硬切
        # text[:26]+text[27:]，只对 7 位小数成立；5 位小数会被切成
        # "...28.97746+0:00" 这种坏串，于是 PeerGo 每个种子的 pub_time 都变成 None，
        # 抓种时的发布时限闸门把整站种子全判成「缺少发布时间」拒掉。
        fixed = _pad_frac(text)
        if fixed == text:
            return None
        try:
            dt = datetime.fromisoformat(fixed)
        except ValueError:
            return None
    # 统一成本地 naive 时间，后续和 datetime.now() 比较时不会带时区
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


class PeerGoSpider(BaseSiteSpider):
    TYPE = "peergo"
    NAME = "PeerGo"
    PAGE_SIZE = 100
    #: 刷流每轮翻多少页最新种子；服务端不支持促销过滤，只能在本地筛
    MAX_PAGES = 5
    ERR_SNIPPET = 200

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.base_url = str(
            self.options.get("base_url") or self.options.get("site_url") or ""
        ).rstrip("/")
        self.api_base = (self.base_url or "https://rousi.pro") + "/api/v1"
        api_key = str(self.options.get("api_key") or "").strip()
        if api_key:
            self.headers["Authorization"] = f"Bearer {api_key}"
        self.headers.setdefault("Accept", "application/json")

    # ---------------- 请求层 ---------------------------

    def _brief(self, text: str) -> str:
        return " ".join((text or "").split())[: self.ERR_SNIPPET]

    def _get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """GET 一个 /api/v1 接口，返回 data；失败抛 RuntimeError（带服务端说明）。"""
        url = f"{self.api_base}{path}"
        resp = self.fetch(url, params=params or {})
        text = resp.text or ""
        try:
            payload = resp.json()
        except ValueError:
            raise RuntimeError(
                f"接口返回非 JSON（HTTP {resp.status_code}）：{self._brief(text)}"
            )
        if resp.status_code >= 400 or str(payload.get("code") or "0") not in ("0", ""):
            message = payload.get("message") or payload.get("detail") or payload.get("title") or ""
            raise RuntimeError(
                f"接口拒绝（HTTP {resp.status_code} code={payload.get('code')}）：{message}"
            )
        data = payload.get("data")
        if data is None:
            # 2026-12 起列表接口改为顶层直接给 {"items": [...], "limit", "offset", "total"}，
            # 没有再包一层 data，这里原样返回，调用方按 items 取。
            if "items" in payload or "total" in payload:
                return payload
            return {}
        return data or {}

    # ---------------- 账号概览 ---------------------------

    @staticmethod
    def _num(value: Any) -> float:
        """流量字段可能给成 "1,234.5" 或 "1.5 TB"，别让一次脏值把账号概览整页打挂。"""
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value or "").strip().replace(",", "")
        try:
            return float(text)
        except (TypeError, ValueError):
            pass
        # 带单位的写法（"1.5 TB"）交给 store.parse_bytes，和体积字段同口径。
        # 以前注释里写了「1.5 TB 也要认」，实现却只 float() 一下，一次解析失败就
        # 把账号概览的上传/下载显示成 0，看着像站里数据丢了。
        try:
            from ptsite.store import parse_bytes

            return float(parse_bytes(text) or 0)
        except Exception:  # noqa: BLE001 - 兜底解析失败按 0
            return 0.0

    @staticmethod
    def _as_bool(value: Any) -> bool:
        """H&R 这类布尔字段：JSON 里可能是 true，也可能是 "false" / "0" / ""。

        直接 bool() 会把字符串 "false" 判成真（非空即真），于是整批种子被当成
        有 H&R —— add_brush_torrent 的排除 H&R 分支不下载它，保种侧也不敢删。
        """
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            return value.strip().lower() not in ("", "0", "false", "no", "none", "null")
        return bool(value)

    def profile(self) -> Dict[str, Any]:
        data = self._get_json("/profile")
        seeding = data.get("seeding_leeching_data") or {}
        up = self._num(data.get("uploaded"))
        down = self._num(data.get("downloaded"))
        ratio_raw = data.get("ratio")
        try:
            ratio = float(str(ratio_raw).replace(",", "")) if ratio_raw not in (None, "") else None
        except (TypeError, ValueError):
            ratio = None
        # 站点在零下载时会返回 999999 这种哨兵值，不能直接展示；按真实流量重算
        if not ratio or ratio >= 999999:
            ratio = round(up / down, 3) if down else 0
        return {
            "ok": True,
            "username": str(data.get("username") or data.get("display_name") or ""),
            # 等级文字（Lv.1）比数字好认，没有就退回数字
            "user_level": str(data.get("level_text") or data.get("level") or ""),
            "uploaded": human_size(up),
            "downloaded": human_size(down),
            "ratio": f"{ratio}",
            "seeding": self._int(seeding.get("seeding_count")),
            "leeching": self._int(seeding.get("leeching_count")),
        }

    # ---------------- 选种 ---------------------------

    @staticmethod
    def _promotion_of(item: Dict[str, Any]) -> str:
        promo = item.get("promotion")
        # 2026-12 起 promotion 直接是字符串（"free" / "none" / "2x" / "free_2x" / "half_down"）
        if isinstance(promo, str):
            text = promo.strip().lower()
            name = {
                "free": "free",
                "free_2x": "free_2x",
                "free2x": "free_2x",
                "2x_free": "free_2x",
                "2xfree": "free_2x",
                "half_down": "half_down",
                "halfdown": "half_down",
                "2x": "2x",
                "twoup": "2x",
            }.get(text, "none")
            # 字符串促销同样要看时效：列表接口有一页会把 promotion 还写成 "free"、
            # 而 promotion_until 已经过去了（促销刚结束那一页）。不看它就把已经
            # 不免费的种子当免费加进来，白烧下载量。
            if name != "none":
                until = _parse_iso(item.get("promotion_until"))
                if until and until < datetime.now():
                    return "none"
            return name
        promo = promo or {}
        if not promo.get("is_active"):
            return "none"
        until = _parse_iso(promo.get("until"))
        if until and until < datetime.now():
            return "none"
        try:
            down = float(promo.get("down_multiplier") if promo.get("down_multiplier") is not None else 1)
            up = float(promo.get("up_multiplier") if promo.get("up_multiplier") is not None else 1)
        except (TypeError, ValueError):
            return "none"
        if down == 0 and up >= 2:
            return "free_2x"
        if down == 0:
            return "free"
        if down <= 0.5:
            return "half_down"
        if up >= 2:
            return "2x"
        return "none"

    def _promotion_allowed(self, promotion: str) -> bool:
        if "all" in self.promotions:
            return True
        if promotion == "none":
            return False
        return promotion in self.promotions

    def _free_end_time(self, item: Dict[str, Any], promotion: str) -> datetime:
        promo = item.get("promotion")
        until = _parse_iso(promo.get("until")) if isinstance(promo, dict) else _parse_iso(
            item.get("promotion_until")
        )
        if until:
            return until
        # 列表接口的 promotion.until 恒为 null，单条详情接口才给精确到期时间。
        # 免费/促销种数量很少，按需补查一次详情即可，失败再退回默认小时数。
        if promotion != "none":
            detail = self._detail(item.get("id"))
            dp = (detail or {}).get("promotion")
            until = _parse_iso(dp.get("until")) if isinstance(dp, dict) else None
            if until:
                return until
        # 站点没写截止时间的免费种：按全局默认小时数估，避免被当成永久免费
        return datetime.now() + timedelta(hours=self.default_free_hours)

    def _detail(self, torrent_id: Any) -> Dict[str, Any]:
        """查单条种子详情；同一次运行内缓存，失败返回空。"""
        key = str(torrent_id or "")
        if not key:
            return {}
        cache = getattr(self, "_detail_cache", None)
        if cache is None:
            cache = self._detail_cache = {}
        if key in cache:
            return cache[key]
        try:
            data = self._get_json(f"/torrents/{key}")
        except Exception as e:  # noqa: BLE001 - 详情失败不应影响刷流
            logger.debug(f"[{self.site_name}] 查询种子 {key} 详情失败：{e}")
            data = {}
        cache[key] = data or {}
        return cache[key]


    @staticmethod
    def _int(value: Any) -> int:
        """接口计数可能给成 "1,234"；解析不了给 0，别让 int() 把整页抓种炸掉。"""
        if isinstance(value, (int, float)):
            return int(value)
        text = str(value or "").strip().replace(",", "")
        try:
            return int(float(text))
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _size_bytes(cls, value: Any) -> int:
        """体积字段：接口正常给字节数；万一给成 "1.5 GB" 这类带单位的文本也要认出来。

        以前体积和计数共用 _int()，文本写法解析失败就静默变成 0：种子体积 0 会
        被体积闸当成「0 字节」放行、又被站点体积配额统计成不占空间，界面上还
        显示 0 B，看不出是解析失败。这里带单位的交给 store.parse_bytes（1024 进制，
        与 NexusPHP / RSS 同口径），认不出来仍然是 0。
        """
        if isinstance(value, (int, float)):
            return max(0, int(value))
        text = str(value or "").strip()
        if not text:
            return 0
        try:
            return max(0, int(float(text.replace(",", ""))))
        except (TypeError, ValueError):
            pass
        try:
            from ptsite.store import parse_bytes

            return max(0, int(parse_bytes(text) or 0))
        except Exception:  # noqa: BLE001 - 兜底解析失败不拖垮抓种
            return 0

    def _to_torrent(self, item: Dict[str, Any], promotion: str) -> Torrent:
        published = _parse_iso(item.get("created_at") or item.get("uploaded_at"))
        return Torrent(
            id=self._int(item.get("id")),
            leechers=self._int(item.get("leechers")),
            seeders=self._int(item.get("seeders")),
            name=str(item.get("title") or item.get("name") or ""),
            created_time=published or datetime.now(),
            pub_time=published,
            free_end_time=self._free_end_time(item, promotion),
            size=self._size_bytes(item.get("size") or item.get("size_bytes")),
            site=self.site_name,
            promotion=promotion,
            hit_and_run=self._as_bool(item.get("hit_and_run") or item.get("hr") or False),
        )

    def _list_page(self, page: int) -> Dict[str, Any]:
        return self._get_json("/torrents", {"page": page, "page_size": self.PAGE_SIZE})

    def free_torrents(self) -> Generator[Torrent, Torrent, Torrent]:
        # 服务端忽略本地的促销过滤，同一批最新的免费种会在多页里重复出现；
        # 用 seen 去重，并且整页没有任何新条目就直接停，避免把同一条种子反复下给下载器。
        seen = set()
        for page in range(1, self.MAX_PAGES + 1):
            try:
                data = self._list_page(page)
            except RuntimeError as e:
                logger.error(f"[{self.site_name}] 拉取种子列表失败（第 {page} 页）：{e}")
                return
            items = data.get("torrents") or data.get("items") or []
            if not items:
                return
            fresh = 0
            for item in items:
                tid = item.get("id")
                if tid in seen:
                    continue
                seen.add(tid)
                fresh += 1
                promotion = self._promotion_of(item)
                if not self._promotion_allowed(promotion):
                    continue
                try:
                    t = self._to_torrent(item, promotion)
                    try:
                        size_ok = int(getattr(t, "size", 0) or 0) > 0
                    except (TypeError, ValueError):
                        size_ok = False
                except Exception as e:  # noqa: BLE001 - 单条坏数据只丢这一条
                    logger.warning(f"[{self.site_name}] 种子解析失败，跳过（id={tid}）：{e}")
                    continue
                # 体积解析不到（接口换了字段名 / 给了认不出的文本）时 _size_bytes 回 0：
                # 这种条目要丢掉，别拿去入库。与 NexusPHP / Gazelle / RSS 三个适配器同口径
                # （它们都在产出前判 size<=0）；以前这里直接 yield，0 体积会覆盖候选库里
                # 上一次解析正确的体积——「体积区间」把大种当 0 字节放行，站点体积配额也不计它。
                if not size_ok:
                    logger.debug(f"[{self.site_name}] {tid} 体积解析失败或为 0，跳过")
                    continue
                yield t
            if not fresh:
                return
            total = self._int(data.get("total"))
            if total and page * self.PAGE_SIZE >= total:
                return
            sleep(1.5)

    def search(self, keyword: str, limit: int = 60) -> List[Dict[str, Any]]:
        """站内搜索：服务端的 query 过滤对 API Key 不生效，只能在最新列表里本地匹配。"""
        kw = (keyword or "").strip().lower()
        if len(kw) < 2:
            return []
        results: List[Dict[str, Any]] = []
        for page in range(1, self.MAX_PAGES + 1):
            try:
                data = self._list_page(page)
            except RuntimeError as e:
                logger.warning(f"[{self.site_name}] 搜索「{kw}」第 {page} 页失败：{e}")
                break
            for item in (data.get("torrents") or data.get("items") or []):
                text = f"{item.get('title') or item.get('name') or ''} {item.get('subtitle') or ''}".lower()
                if kw not in text:
                    continue
                size = self._size_bytes(item.get("size") or item.get("size_bytes"))
                results.append({
                    "id": item.get("id"),
                    "name": item.get("title") or item.get("name") or "",
                    "subtitle": str(item.get("subtitle") or "").strip()[:220],
                    "size": size,
                    "size_text": human_size(size),
                    "seeders": self._int(item.get("seeders")),
                    "leechers": self._int(item.get("leechers")),
                    "promotion": self._promotion_of(item),
                    "hr": self._as_bool(item.get("hit_and_run") or item.get("hr") or False),
                    "created": str(item.get("created_at") or item.get("uploaded_at") or "")[:16].replace("T", " "),
                    "detail_url": f"{self.base_url}/torrents/{item.get('id')}",
                })
                if len(results) >= limit * 3:
                    break
            if len(results) >= limit * 3:
                break
            sleep(1.5)
        results.sort(key=lambda x: x["seeders"], reverse=True)
        return results[:limit]

    def parse_torrent_link(self, torrent_id: str) -> str:
        return f"{self.api_base}/torrents/{torrent_id}/download"
