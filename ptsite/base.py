#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""
站点适配器公共基类。

把各站通用的能力抽到这里：
- cookie 字符串 -> RequestsCookieJar，并同时塞进请求头
- 默认 UA、重试、请求间隔限速
- 错误页识别（站点出错时往往返回 JSON / HTML 登录页，而不是种子）
- HTML 文本工具

子类只需要关心「这个站怎么解析」。
"""
import re
from abc import ABC, abstractmethod
from datetime import datetime
from http.cookies import SimpleCookie
from time import sleep
from typing import Any, Dict, Generator, Iterable, Optional
from urllib.parse import urlsplit

import requests
from loguru import logger
from requests.cookies import RequestsCookieJar

from model import Torrent
from ptsite.throttle import (
    MAX_WAIT,
    SiteRateLimited,
    acquire as acquire_slot,
    cooldown_left,
    defer as defer_site,
    parse_cooldown,
)
from config.config import site_domain_of

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

# 站点配置里 timeout=0 表示「不限制」。requests 收 None 会真的无限等待，一个卡死的
# 连接就能把抓种线程永久挂住，所以这里换成「连接 15 秒、读 600 秒」的兜底上限。
UNLIMITED_CONNECT_TIMEOUT = 15.0
UNLIMITED_READ_TIMEOUT = 600.0

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"[ \t\u3000]+")
_CHARSET_RE = re.compile(r"charset=([\w\-]+)", re.I)
# 「options 里有 proxy_url 但代理开关关着」每站只提示一次，别让每轮抓种都刷一条
_PROXY_IGNORE_WARNED = set()


def fix_encoding(response: requests.Response) -> requests.Response:
    """
    修正响应编码。

    站点响应头不带 charset 时 requests 会退到 ISO-8859-1，整页中文变乱码，
    "免费" / "做种数" 这类关键词一个都匹配不到。这里按字节判定真实编码：
    先严格 UTF-8，再 GB18030，都失败才用 requests 自己的判定。
    """
    try:
        raw = response.content or b""
        ctype = response.headers.get("content-type") or ""
        if "image/" in ctype or "octet-stream" in ctype:
            return response
        declared = _CHARSET_RE.search(ctype)
        if declared and declared.group(1).lower() not in ("iso-8859-1", "latin-1"):
            response.encoding = declared.group(1)
            return response
        for enc in ("utf-8", "gb18030"):
            try:
                raw.decode(enc)
                response.encoding = enc
                break
            except (UnicodeDecodeError, LookupError):
                continue
        else:
            response.encoding = response.apparent_encoding or "utf-8"
    except Exception:  # noqa: BLE001
        pass
    return response


def build_cookie_jar(cookie: str) -> RequestsCookieJar:
    """把浏览器里复制出来的整条 Cookie 字符串转成 cookie jar。"""
    jar = RequestsCookieJar()
    if not cookie:
        return jar
    cookie = cookie.strip().strip(";")
    try:
        parsed = SimpleCookie()
        parsed.load(cookie)
        for key, morsel in parsed.items():
            jar.set(key, morsel.value)
        if jar:
            return jar
    except Exception:  # noqa: BLE001
        pass
    # 退化路径：手工切分，容忍畸形字段
    for part in cookie.split(";"):
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        key, value = key.strip(), value.strip()
        if key:
            jar.set(key, value)
    return jar


def strip_tags(html: str) -> str:
    return _SPACE_RE.sub(" ", _TAG_RE.sub(" ", html or "")).strip()


# ISO8601 里的小数秒（位数不定：3 / 5 / 6 / 7 位都有）与「不带冒号」的时区偏移
_ISO_FRAC_RE = re.compile(r"\.(\d{1,9})(?=(?:[+-]\d{2}:?\d{2})?[Zz]?$)")
_ISO_OFFSET_BARE_RE = re.compile(r"([+-]\d{2})(\d{2})$")


def pad_iso_fraction(text: str) -> str:
    """把 ISO 时间里的小数秒统一补/截成 6 位（Python 3.10 的 fromisoformat 只认 3/6 位）。"""
    return _ISO_FRAC_RE.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text or "", count=1)


def parse_iso_datetime(value: Any) -> Optional[datetime]:
    """ISO8601 时间串 → 本地 naive datetime；解析不了返回 None（绝不回落到 now()）。

    Python 3.10 的 `fromisoformat` 只认 3 位或 6 位小数秒、只认带冒号的偏移，
    而站点会给出 `2026-11-29T03:09:28.97746Z`（5 位）、`…+0800`（无冒号）这类写法：
    以前两个适配器都用「按位置硬切 text[:26] + text[27:]」硬掰，只对 7 位小数成立，
    5 位小数被切成 `…28.97746+0:00` 这种坏串 —— 发布时间解析失败 → pub_time=None →
    「发布时间范围」把整站种子判成「缺少发布时间」，抓种看着成功却一条候选都没有。
    这里统一把小数秒补成 6 位、偏移补上冒号，再交给 fromisoformat。
    """
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    text = _ISO_OFFSET_BARE_RE.sub(r"\1:\2", text)
    for candidate in (text, pad_iso_fraction(text)):
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        # 统一成本地 naive：和 datetime.now() 比较时不会因为带时区抛 TypeError
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    return None


class _SafeFormat(dict):
    """`str.format_map` 用：模板里出现没提供的占位符时按空串填，不抛 KeyError。

    下载模板是能手改的（config.toml / 套餐文件），写个 `{hash}` 之类没提供的占位符时
    `str.format` 会抛 KeyError，整颗种子被记成「处理种子异常」，模板也就彻底不可用。
    """

    def __missing__(self, key):  # noqa: D105
        return ""


def opt_number(value: Any, default: float, label: str, site_name: str = "") -> float:
    """
    站点 options 里的数字取值。

    options 是自由字典（站点编辑、参数广场导入、手改 config.toml 都能写进来），
    写错一个值（"30s" / "abc" / null / 列表）不该让整个适配器构造失败——
    那样这个站连抓种、抓账号、下种子全会挂，而且报错是「could not convert string to float」，
    用户根本定位不到是哪个字段。这里统一退回默认值并留一条 WARNING。
    """
    if value is None or value == "":
        return float(default)
    try:
        if isinstance(value, bool):
            raise TypeError("bool")
        return float(value)
    except (TypeError, ValueError):
        logger.warning(
            f"[{site_name or '站点'}] 站点参数 {label}={value!r} 不是有效数字，按默认 {default} 处理"
        )
        return float(default)


def to_int(text: str, default: int = 0) -> int:
    if text is None:
        return default
    digits = re.sub(r"[^\d]", "", str(text))
    return int(digits) if digits else default


def human_size(num_bytes) -> str:
    """把字节数写成 1.2 GiB 这种给人看的样式（按 1024 进制）。"""
    try:
        value = float(num_bytes or 0)
    except (TypeError, ValueError):
        return "—"
    if value <= 0:
        return "—"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TiB"


class BaseSiteSpider(ABC):
    """所有站点适配器的基类。"""

    #: 适配器类型标识，对应配置里的 sites.type
    TYPE = ""

    def __init__(
        self,
        cookie: str = "",
        headers: Optional[Iterable[Any]] = None,
        site_name: str = "",
        options: Optional[Dict[str, Any]] = None,
    ):
        self.site_name = site_name or self.TYPE
        self.options = dict(options or {})
        self.cookie = cookie if isinstance(cookie, str) else ""
        self.cookie_jar = build_cookie_jar(self.cookie)

        self.headers = {
            "accept": "*/*",
            "user-agent": self.options.get("user_agent") or DEFAULT_UA,
        }
        for h in headers or []:
            key = getattr(h, "key", None) or (h.get("key") if isinstance(h, dict) else None)
            if not key:
                continue
            value = getattr(h, "value", None)
            if value is None:
                value = h.get("value", "") if isinstance(h, dict) else ""
            self.headers[key] = value

        # UA 留空（配置里没填、或 headers 里给了空值）会让中间设备把请求当成异常流量：
        # 馒头站实测 UA 为空时 api.m-team.cc 会被导到 Google 首页（server: gws），UA 有值即正常
        if not str(self.headers.get("user-agent") or "").strip():
            self.headers["user-agent"] = DEFAULT_UA

        self.timeout = max(
            0.0, opt_number(self.options.get("timeout", 30), 30, "timeout", self.site_name)
        )
        self.request_interval = max(
            0.0,
            opt_number(self.options.get("request_interval", 3), 3, "request_interval", self.site_name),
        )
        # 重试次数：0 或负数会让 fetch 的 range(1, retries+1) 一次都不跑，
        # 于是每一次请求都直接抛「请求失败：（None）」，整个站点彻底不可用。
        retries = int(opt_number(self.options.get("retries", 3), 3, "retries", self.site_name))
        if retries < 1:
            logger.warning(f"[{self.site_name}] 站点参数 retries={retries} 无效（至少 1 次），按 1 次处理")
            retries = 1
        elif retries > 10:
            retries = 10
        self.retries = retries
        self.verify = bool(self.options.get("verify", True))
        # 选种策略：允许的促销类型 / 免费剩余小时估算 / 免费剩余不足多久不下载
        raw_promotions = self.options.get("promotions")
        if raw_promotions is None or raw_promotions == []:
            raw_promotions = ["free", "free_2x"]
        elif isinstance(raw_promotions, str):
            # 手写成 promotions = "free" 时不能按字符拆开，否则得到 f/r/e/e 一个都匹配不上
            raw_promotions = [p for p in re.split(r"[,，\s]+", raw_promotions) if p.strip()]
        else:
            raw_promotions = list(raw_promotions)
        cleaned: list = []
        for item in raw_promotions:
            if item is None:
                continue  # 列表里混了 None 时 str(None) 会变成 "none" 这个假促销类型
            text = str(item).strip().lower()
            if text:
                cleaned.append(text)
        self.promotions = cleaned
        self.default_free_hours = max(
            0.0, opt_number(self.options.get("default_free_hours", 24), 24, "default_free_hours", self.site_name)
        )
        self.min_free_hours = max(
            0.0, opt_number(self.options.get("min_free_hours", 3), 3, "min_free_hours", self.site_name)
        )
        self._last_request_at = 0.0
        self._session = requests.Session()

        # 站点域名键：流控隔离、账号快照、图标缓存都用它，站点改中文名不影响
        from config.config import first_rss_url

        self.domain_key = (
            str(self.options.get("domain") or "")
            or site_domain_of(self.options.get("base_url") or first_rss_url(self.options))
            or self.site_name
        )
        # 流控三元组。两种语义，靠站点配置里的 limit_mode 区分：
        #   limit_mode="custom"：完全按三项走，三项都是 0 就是彻底不限速；
        #   其它（含老配置没写这个键）：三项里有填数就照填的数，三项都是 0 时退回
        #   request_interval（默认 3 秒）。老配置里大量站点是「三项都写 0」，
        #   直接当成不限速会让这些站瞬间失去节流，所以默认语义必须保留安全间隔。
        def _num(value):
            try:
                return float(value or 0)
            except (TypeError, ValueError):
                return 0.0

        gap = _num(self.options.get("limit_seconds"))
        interval = _num(self.options.get("limit_interval"))
        count = int(_num(self.options.get("limit_count")))
        mode = str(self.options.get("limit_mode") or "").strip().lower()
        if mode != "custom" and not (gap or interval or count):
            gap = self.request_interval or 0
        self.limit_seconds = gap
        self.limit_interval = interval
        self.limit_count = count
        # 站点排除关键词：命中即跳过（逗号 / 换行分隔）
        self.exclude_keywords = [
            kw.strip().lower()
            for kw in re.split(r"[,，\n]", str(self.options.get("filter") or ""))
            if kw.strip()
        ]
        # 代理：站点开关打开时，上层会把系统设置里的全局代理拼成 proxy_url 注入。
        # options 里可能残留旧的 proxy_url（手改 config.toml、套餐文件带过来的）：只要
        # 站点「走代理」开关是关的，就不能用它 —— 以前只要 proxy_url 非空就装进
        # session.proxies，于是界面把开关关掉、甚至系统设置里停用了全局代理，这个站
        # 照样走代理，用户看不出来，日志里也没有任何痕迹。
        self.proxy_url = str(self.options.get("proxy_url") or "")
        self.use_proxy = bool(self.options.get("proxy", False))
        if self.proxy_url and not self.use_proxy:
            if self.site_name not in _PROXY_IGNORE_WARNED:
                _PROXY_IGNORE_WARNED.add(self.site_name)
                logger.warning(
                    f"[{self.site_name}] options 里有 proxy_url 但站点代理开关是关的，已忽略这个代理"
                )
            self.proxy_url = ""
        self._session.trust_env = self.use_proxy
        if self.proxy_url:
            self._session.proxies = {"http": self.proxy_url, "https": self.proxy_url}
            self._session.trust_env = False

    # ---------------- 请求层 ---------------------------

    def _throttle(self):
        """
        申请一次请求许可。

        走站点级三元组限流（limit_seconds / limit_interval + limit_count），
        命中远端 429 后还会有一段时间的整站冷却；冷却太长时直接放弃本轮，不把线程挂死。
        """
        if not (self.limit_seconds or self.limit_interval or self.limit_count):
            left = cooldown_left(self.domain_key)
            if left <= 0:
                return
            if left > MAX_WAIT:
                raise SiteRateLimited(
                    f"站点 {self.site_name} 正在限流冷却中，剩余 {int(left)} 秒，稍后再试"
                )
            sleep(left)
            return

        while True:
            # 远端 429 的整站冷却先单独看：只有它才可能「等不起」，剩余太长就放弃本轮。
            # 不看这一项、只按下面的延迟大小判断，会把用户自己配的慢速配额一起吞掉。
            left = cooldown_left(self.domain_key)
            if left > MAX_WAIT:
                raise SiteRateLimited(
                    f"站点 {self.site_name} 正在限流冷却中，剩余 {int(left)} 秒，稍后再试"
                )
            delay = acquire_slot(
                self.domain_key, self.limit_seconds, self.limit_interval, self.limit_count
            )
            if delay <= 0:
                return
            # 自己配的配额（相邻最小间隔 limit_seconds，**以及窗口内最多几次
            # limit_interval / limit_count**）都不是限流信号，等够就该放行。
            # 以前这里不分来源，延迟只要超过 MAX_WAIT 就抛「请求过于频繁」：
            # 慢站把间隔填到 120 秒以上（比如 180）之后，该站每一次抓种、下载种子、
            # 刷新账号都会在第二次请求起直接失败，报错还是「请求过于频繁」——
            # 参数看着生效了，实际把站变成完全不可用，也查不到原因。
            # 那次只补了 limit_seconds；「每 N 秒最多 M 个」这种写法（比如
            # limit_interval=180 / limit_count=2）的等待同样能达到 N 秒，依然会被判成限流，
            # 所以这里要取两个自配上限里更大的那个。
            own_wait = max(
                float(self.limit_seconds or 0), float(self.limit_interval or 0)
            ) + 0.05
            if delay > own_wait and delay > MAX_WAIT:
                raise SiteRateLimited(
                    f"站点 {self.site_name} 请求过于频繁，需要再等 {int(delay)} 秒"
                )
            # 多等 30ms，避免刚好卡在边界上又被判一次超限
            sleep(delay + 0.03)

    # 链接里「冒号前的协议」：正常是 http / https，站点写错时可能是 httpss / htps 等
    _SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")

    def _normalize_url(self, url: str) -> str:
        """把站点页面/接口里写坏的协议前缀修回来，别原样丢给 requests。

        NexusPHP 的详情页链接在解析阶段已经修过一次（`_fix_link_scheme`），但那道
        处理只盖得住 NexusPHP 的详情页：RSS 模式的直链是站点自己吐的 XML、M-Team
        走 API 字段，两边都绕过它。彩虹岛（ptchdbits）详情页就会把 download.php
        写成 `httpss://`，曾经因此整条加种路堵死。

        抓页面、下种子最终都走 `fetch`，统一在这里兜一次：http / https 原样用；
        其它写法一律按站点自己的协议重建；认不出的（javascript: 这类没有 ://）原样
        返回，交给上层照旧判空 / 报错。
        """
        text = str(url or "").strip()
        if not text or not self._SCHEME_RE.match(text):
            return url
        low = text.lower()
        if low.startswith("http://") or low.startswith("https://"):
            return url
        try:
            # RSS / M-Team 这类适配器没有 base_url 属性（它们的地址在 rss_url / 接口常量里），
            # 直接读 self.base_url 会抛 AttributeError，而这里只 except 了 ValueError：
            # 站点把链接写成 httpss:// 时整个 fetch 直接炸，报错还是「没有 base_url 属性」，
            # 用户完全看不出是链接协议的问题。
            opts = getattr(self, "options", None) or {}
            from config.config import first_rss_url

            base = (
                getattr(self, "base_url", "")
                or opts.get("base_url")
                or first_rss_url(opts)
                or ""
            )
            base_scheme = (urlsplit(str(base)).scheme or "https").lower()
        except ValueError:
            base_scheme = "https"
        if base_scheme not in ("http", "https"):
            base_scheme = "https"
        fixed = f"{base_scheme}://" + text.split("://", 1)[1]
        # 一次会话只报一次，别让同一站每个请求都刷一条
        if not getattr(self, "_bad_scheme_warned", False):
            try:
                self._bad_scheme_warned = True
            except Exception:  # noqa: BLE001
                pass
            logger.warning(
                f"[{self.site_name}] 站点给的地址协议写错了（{text[:28]}…），已按 {base_scheme} 修正后请求"
            )
        return fixed

    def fetch(self, url: str, method: str = "GET", data: Any = None, *args, **kwargs) -> requests.Response:
        """带重试和限速的请求。签名保持与老版本兼容。"""
        url = self._normalize_url(url)
        if self.timeout > 0:
            timeout_arg: Any = (self.timeout, self.timeout)
        else:
            # 站点配置里 timeout=0 表示「不限制」。但 requests 的 None 是真正的无限等待：
            # 一个卡死的连接就能把这轮抓种线程永久挂住（界面一直显示「正在抓取」、
            # 日志里什么都没有，只能手动重启）。这里换成「连接 15 秒、读 600 秒」，
            # 语义上仍算不限制，但保证线程不会永远回不来。
            timeout_arg = (UNLIMITED_CONNECT_TIMEOUT, UNLIMITED_READ_TIMEOUT)
            if not getattr(self, "_unlimited_timeout_warned", False):
                try:
                    self._unlimited_timeout_warned = True
                except Exception:  # noqa: BLE001
                    pass
                logger.info(
                    f"[{self.site_name}] 站点超时设置为不限制，实际按连接 {int(UNLIMITED_CONNECT_TIMEOUT)} 秒 / 读取 {int(UNLIMITED_READ_TIMEOUT)} 秒兜底"
                )
        kwargs.setdefault("timeout", timeout_arg)
        kwargs.setdefault("verify", self.verify)
        cookies = self.cookie_jar if self.cookie_jar else None
        last_error: Optional[Exception] = None
        for attempt in range(1, self.retries + 1):
            self._throttle()
            try:
                import time as _time

                self._last_request_at = _time.time()
                response = self._session.request(
                    method, url, headers=self.headers, cookies=cookies, data=data, *args, **kwargs
                )
                # 远端直接限流：按它给的冷却时间把整个站点推开，后面的请求不再硬撞
                if response.status_code == 429:
                    seconds = parse_cooldown(response.text)
                    defer_site(self.domain_key, seconds, f"HTTP 429 @ {url}")
                    logger.warning(
                        f"[{self.site_name}] 触发站点限流（429），整站冷却 {int(seconds)} 秒后再请求"
                    )
                    if attempt >= self.retries:
                        return fix_encoding(response)
                    sleep(min(seconds, MAX_WAIT))
                    continue
                if response.status_code in (403, 429, 502, 503, 504) and attempt < self.retries:
                    logger.warning(f"[{self.site_name}] {url} 返回 {response.status_code}，第{attempt}次重试")
                    sleep(1.5 * attempt)
                    continue
                return fix_encoding(response)
            except SiteRateLimited:
                raise
            except Exception as e:  # noqa: BLE001
                last_error = e
                logger.warning(f"[{self.site_name}] 请求失败 {url}（第{attempt}次）：{e}")
                sleep(1.5 * attempt)
        raise Exception(f"[{self.site_name}] 请求失败：{url}（{last_error}）")

    def close(self):
        try:
            self._session.close()
        except Exception:  # noqa: BLE001
            pass

    # ---------------- 种子存在性核对 ---------------------------
    def torrent_state(self, torrent_id) -> Optional[str]:
        """站点上这颗种子的状态：missing / exists / frozen，判断不了回 None。

        默认实现返回 None（不下结论）。只有能稳定解析详情页的适配器（NexusPHP）才实现，
        别的站宁可「不动」，也不要因为解析失败误删种子。
        """
        return None

    def torrent_missing(self, torrent_id) -> Optional[bool]:
        """站点上这颗种子还在不在：True=已删除/不存在，False=还在，None=判断不了。

        默认实现返回 None（不下结论）。只有能稳定解析详情页的适配器（NexusPHP）才实现，
        别的站宁可「不动」，也不要因为解析失败误删种子。
        """
        return None

    # ---------------- 通用工具 ---------------------------

    # 响应正文像登录页时的典型标记（NexusPHP 的 takelogin.php、通用 login.php、英文提示）
    _LOGIN_HINT_RE = re.compile(
        r"takelogin\.php|take2fa\.php|login\.php\?|please\s+log\s*in|"
        r"你还没有登录|请先登录|請先登入|請先登錄|请先登入",
        re.I,
    )

    @staticmethod
    def _looks_like_torrent(content: Optional[bytes]) -> bool:
        """判断拿到的是不是真种子。

        以前只看前 200 字节里有没有 "announce"，两头都不稳：
        - 误判成种子：错误页正文里出现 "announce"（比如公告栏标题 Announcements）就放过去，
          最后是 qBittorrent 加种报一个看不出原因的解析错误；
        - 误判成错误页：bencode 字典的键是排序的，"announce" 只在它是第一个键时才靠前。
          没有 announce（或键被写乱）的合法种子，前 200 字节里可能一个 announce 都搜不到，
          于是好种子被判「不是种子」，直接丢掉。

        改成先看这确实是个 bencode 字典（首字节 'd'，错误页/JSON 都不会是），
        再在更大窗口里找 "4:info"（任何种子都有的键）或 "8:announce"。
        """
        if not content:
            return False
        if not content.startswith(b"d"):
            return False
        # 窗口要够大：bencode 的键按字节序排，info 排在 comment / announce-list 之后，
        # 而 comment 完全可以是一整段介绍（几 KB）。只扫前 4 KiB 会把这类合法种子判成
        # 错误页直接丢掉。这里只是内存里的 in 检查，放大窗口不增加任何网络开销。
        head = content[:65536]
        return b"4:info" in head or b"8:announce" in head

    @classmethod
    def _describe_bad_body(cls, resp: requests.Response) -> str:
        """把「不是种子」的响应说清楚：状态码、类型，以及是不是登录页。"""
        bits = [f"HTTP {getattr(resp, 'status_code', '?')}"]
        ctype = str((getattr(resp, "headers", {}) or {}).get("Content-Type") or "").split(";")[0].strip()
        if ctype:
            bits.append(ctype)
        try:
            text = resp.text or ""
        except Exception:  # noqa: BLE001
            text = ""
        if cls._LOGIN_HINT_RE.search(text[:4000]):
            bits.append("像是没登录 / 登录态失效，请更新站点 Cookie")
        elif getattr(resp, "status_code", 200) in (401, 403):
            bits.append("站点拒了这个下载请求（Cookie 失效、权限不足或站点开启了二次验证）")
        elif getattr(resp, "status_code", 200) == 404:
            bits.append("下载地址 404，种子可能已被站点删除")
        return " · ".join(bits)

    @abstractmethod
    def free_torrents(self) -> Generator[Torrent, Torrent, Torrent]:
        raise NotImplementedError

    def search(self, keyword: str, limit: int = 60):
        """按关键字搜站内种子（「搜片 → 跨站搜资源」用）。

        默认实现返回空：RSS 这类没有站内搜索能力的适配器直接跳过，
        上层只用关心「这个站有没有搜到」，不用判断适配器类型。
        """
        return []

    @abstractmethod
    def parse_torrent_link(self, torrent_id: str) -> str:
        raise NotImplementedError

    def download_torrent_content(self, torrent_link: str) -> Optional[bytes]:
        """默认实现：下载并校验是不是真的种子。"""
        try:
            resp = self.fetch(torrent_link)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[{self.site_name}] 下载种子失败：{e}")
            return None
        content = resp.content or b""
        if not self._looks_like_torrent(content):
            # 报错要说清是「Cookie 失效」「站点删种」还是「返回了错误页」，
            # 否则日志里只有一句「不是种子」，用户不知道该去改 Cookie 还是换站
            logger.error(
                f"[{self.site_name}] 下载链接返回的不是种子（{self._describe_bad_body(resp)}）："
                f"{strip_tags(resp.text)[:120]}"
            )
            return None
        return content
