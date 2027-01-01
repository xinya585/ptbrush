#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""
RSS 适配器。

站点提供带 passkey 的 RSS 时最省事：不用 cookie、不用解析 HTML。
缺点是 RSS 里通常没有做种/下载人数，只能给个兜底值（assume_seeders / assume_leechers），
所以评分会偏低，选种优先级不如页面抓取。
"""
import re
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Generator, List, Optional
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree as ET

from loguru import logger

from model import Torrent
from ptsite.base import BaseSiteSpider, _SafeFormat, opt_number, parse_iso_datetime, strip_tags

# 前面必须不是「单词字符」：`?coverid=123` / `posterid=5` 这类参数里也含 `id=`，
# 不加边界会被当成种子 id（实测会拿封面图的 id 当种子 id，并把它当下载地址去加种）。
ID_RE = re.compile(r"(?<![\w])(?:id|torrent_id|tid)=(\d+)", re.I)
# 图片类 enclosure 的判据：type 声明 image/*，或路径以图片后缀结尾。
# 有些站的 <enclosure> 放的是封面图，以前只看「地址里带 id=」就当成种子下载地址。
IMAGE_TYPE_RE = re.compile(r"^image/", re.I)
IMAGE_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp|gif|bmp|avif)$", re.I)
# 图片类接口的路径（`img.php?id=1`、`poster.php?id=1`）：带 id 参数也不算种子地址
IMAGE_PATH_RE = re.compile(r"/(?:img|image|images|cover|covers|poster|posters|pic|pics?)\b", re.I)
# 「id → 下载地址」缓存的上限：每轮每站整页 ~50 条，长年累月会一直涨。
# 超过就丢掉最早的一半，保证内存有天花板，同时最近用到的全留着。
LINK_CACHE_LIMIT = 20000
SIZE_RE = re.compile(r"^([\d,]+(?:\.\d+)?)\s*(TiB|GiB|MiB|KiB|TB|GB|MB|KB|B)$", re.I)
SIZE_UNITS = {
    # 同 nexusphp：PT 站/RSS 里写的 "GB" 是 1024 进制（NexusPHP 按 /1024 格式化，
    # 只是标签写成 GB），按 1000 进制算会系统性低估 7.4%，体积闸与配额都跟着偏。
    "B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4,
    "KIB": 1024, "MIB": 1024 ** 2, "GIB": 1024 ** 3, "TIB": 1024 ** 4,
}


class RssSpider(BaseSiteSpider):
    TYPE = "rss"

    def __init__(self, cookie: str = "", headers=None, site_name: str = "", options: Optional[Dict[str, Any]] = None):
        super().__init__(cookie, headers, site_name, options)
        opts = self.options
        single = opts.get("rss_url") or ""
        multi = opts.get("rss_urls") or []
        # rss_urls 是手写 TOML / 套餐文件里的自由项，写成单个字符串时
        # list("http://…") 会把它拆成几百个单字符「地址」，每个都当 RSS 去请求，
        # 日志刷满请求失败、这一站永远抓不到种。这里统一按「一条或多条」归一。
        if isinstance(multi, str):
            multi = [multi]
        urls: List[str] = []
        if isinstance(single, str) and single.strip():
            urls.append(single.strip())
        for item_url in multi if isinstance(multi, (list, tuple)) else []:
            if isinstance(item_url, str) and item_url.strip():
                urls.append(item_url.strip())
        # 同一个地址出现两次（rss_url 与 rss_urls 第一条重复 / 手写 TOML 里写重了）时
        # 以前会顺序抓两遍：站点请求量凭空翻倍、更容易吃 429，条目也会在同轮重复产出。
        # 去重保序，别的行为不变。
        deduped: List[str] = []
        for _u in urls:
            if _u not in deduped:
                deduped.append(_u)
        self.rss_urls: List[str] = deduped
        if not self.rss_urls:
            raise ValueError(f"[{self.site_name}] rss 适配器需要在 options 里填 rss_url")
        self.default_free_hours = max(
            0.0, opt_number(opts.get("default_free_hours", 24), 24, "default_free_hours", self.site_name)
        )
        self.assume_seeders = max(0, int(opt_number(opts.get("assume_seeders", 1), 1, "assume_seeders", self.site_name)))
        self.assume_leechers = max(
            0, int(opt_number(opts.get("assume_leechers", 1), 1, "assume_leechers", self.site_name))
        )
        self.keep_all = bool(opts.get("keep_all", False))
        if self.keep_all:
            # 老参数 keep_all=True 等价于「不挑促销类型」
            self.promotions = ["all"]
        # 注意：别把 "2X" 放进 free_texts —— 它属于 2X 促销而不是免费，否则 "标题带2X" 会被误判成免费
        self.free_texts = list(opts.get("free_texts") or ["免费", "限时", "Free", "FREE"])
        self.download_template = opts.get("download_template") or ""
        # 显式填的 passkey 优先于地址里带的：老行为就是「options 里有就用它」，
        # 这里单独存下来，供多地址配置下按源选 passkey 时保持同一优先级。
        self._explicit_passkey = str(opts.get("passkey") or "").strip()
        self.passkey = self._explicit_passkey or self._guess_passkey()
        self._link_cache: Dict[str, str] = {}
        # 「id → 这条条目来自哪条 RSS 地址」。一个站配多条 rss_urls（镜像 / 分频道 /
        # 手写 TOML）时，下载链接必须按条目自己的源拼主机，否则第二条源的种子会被拼到
        # 第一条源的主机上（主机不对、passkey 也可能是另一套），加种必然失败。
        self._origin_url: Dict[str, str] = {}
        # 「RSS 地址 → 这条地址里的 passkey」：不同源可能各用各的 passkey
        self._passkey_of: Dict[str, str] = {}
        for _url in self.rss_urls:
            _pk = self._passkey_in(_url)
            if _pk:
                self._passkey_of[_url] = _pk

    # ---------------- 工具 ---------------------------

    @staticmethod
    def _passkey_in(url: str) -> str:
        """这条 RSS 地址里带的 passkey（没有就是空串）。"""
        qs = parse_qs(urlparse(str(url or "")).query)
        for key in ("passkey", "pass_key", "key"):
            if qs.get(key):
                return qs[key][0]
        return ""

    def _guess_passkey(self) -> str:
        for url in getattr(self, "rss_urls", []) or []:
            pk = self._passkey_in(url)
            if pk:
                return pk
        return ""

    def _resolve_download_link(self, torrent_id: str, link: str) -> str:
        # 主机与 passkey 都按「这颗种子来自哪条 RSS」取；取不到才退回第一条地址。
        # 以前一律用 rss_urls[0]：多地址配置下第二条源的种子会被拼到第一条源的主机上。
        # passkey 优先级与构造函数一致：显式 options.passkey > 该源地址里的 passkey > 老口径。
        origin = (getattr(self, "_origin_url", None) or {}).get(str(torrent_id)) or ""
        base = urlparse(origin or self.rss_urls[0])
        passkey = (
            getattr(self, "_explicit_passkey", "")
            or (getattr(self, "_passkey_of", None) or {}).get(origin)
            or self.passkey
        )
        if self.download_template:
            # 模板里可能写了别的占位符（{hash} 之类），也可能会被手改出半个花括号：
            # 套不上就退回后面的 passkey / details 兜底，别让这一条直接抛异常。
            try:
                return self.download_template.format_map(_SafeFormat(
                    base_url=f"{base.scheme}://{base.netloc}",
                    id=torrent_id,
                    passkey=passkey,
                ))
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    f"[{self.site_name}] 下载模板套不上（{e}），改按 passkey / 详情页兜底: {self.download_template}"
                )
        if passkey:
            return f"{base.scheme}://{base.netloc}/download.php?id={torrent_id}&passkey={passkey}"
        # 兜底：用条目里的 details 链接（部分站允许直接下载）
        return link

    @staticmethod
    def _text(node, tag: str) -> str:
        for child in node:
            if child.tag.split("}")[-1].lower() == tag:
                return (child.text or "").strip()
        return ""

    def _parse_size(self, item) -> int:
        """体积：enclosure 的 length 最准；其次是 <size>/<contentLength> 里的字节数或 "1.2 GB"。

        体积上万兆时站点常写成 "1,234.56 MB"（千分位逗号），原来的 `isdigit()` 与
        `SIZE_RE` 都不认逗号，整条体积解析成 0 后被判「缺体积」丢掉。
        """
        for child in item:
            tag = child.tag.split("}")[-1].lower()
            if tag == "enclosure":
                # 封面图 / 详情页跳转的 <enclosure> 同样带 length，但那是图片字节数（几十 KB）。
                # 以前无条件采信：整站条目都被当成「几十 KB 的小种」，被体积下限一刀切掉，
                # 或者拿着假体积去算站点配额。不可用时跳过，继续看 <size>/<contentLength>。
                if self._usable_enclosure(
                    child.attrib.get("url", "") or "",
                    child.attrib.get("type", "") or "",
                ):
                    length = (child.attrib.get("length") or "").replace(",", "").strip()
                    if length.isdigit() and int(length) > 0:
                        return int(length)
            if tag in ("size", "contentlength", "length"):
                length = (child.text or "").strip()
                plain = length.replace(",", "")
                if plain.isdigit():
                    return int(plain)
                m = SIZE_RE.match(length)
                if m:
                    try:
                        return int(float(m.group(1).replace(",", "")) * SIZE_UNITS[m.group(2).upper()])
                    except (TypeError, ValueError):
                        continue
        return 0

    # ---------------- 抓取 ---------------------------

    def free_torrents(self) -> Generator[Torrent, Torrent, Torrent]:
        # 只有真的拉到并解析成功至少一份 RSS，才允许调用方覆盖轮次记录；
        # 全部请求/解析失败时保持 False，避免「一次网络抖动」把上一轮候选清空。
        self.rss_round_ok = False
        # 「拿到了列表但一条都没产出」也要算这一轮无效：以前只要 XML 解析成功就置 True，
        # 于是体积字段全缺、或者站点给的是 Atom 源时，上层照样拿空结果覆盖上一轮候选，
        # 仪表盘上只显示「抓取成功 0 个」，日志里一条对应提示都没有，用户无从下手。
        self.rss_empty_reason = ""
        # 多地址时按「任一地址有效即算这一轮有效」汇总：以前是每条源各自覆盖这两个字段，
        # 最后一条源限流/格式不对时会出现 rss_round_ok=True 但 rss_empty_reason 还留着
        # 「被限流」的矛盾状态——站点配置页的模拟抓取和探针会把它当成这一轮失败。
        any_ok = False
        reasons: List[str] = []
        for url in self.rss_urls:
            logger.info(f"[{self.site_name}] 拉取 RSS：{url}")
            try:
                resp = self.fetch(url)
            except Exception as e:  # noqa: BLE001
                logger.error(f"[{self.site_name}] RSS 请求失败：{e}")
                reasons.append(f"RSS 请求失败：{e}")
                self.rss_empty_reason = reasons[-1]
                continue
            try:
                root = ET.fromstring(resp.content)
            except ET.ParseError as e:
                snippet = strip_tags(resp.text or "")[:120]
                # 站点限流时回的是纯文本（「Prevent refresh and try again after 60s」这类），
                # 以前只把它当「解析失败」记一行就 continue，上层看到的是「本轮没产出」，
                # 仪表盘提示是空的。限流和格式错误都要写进 rss_empty_reason。
                if re.search(r"refresh|try\s*again|too\s+(?:many|frequent)|限流|稍后", snippet, re.I):
                    self.rss_empty_reason = f"RSS 被站点限流，本轮跳过：{snippet}"
                    reasons.append(self.rss_empty_reason)
                    logger.warning(f"[{self.site_name}] {self.rss_empty_reason}")
                    continue
                logger.error(f"[{self.site_name}] RSS 解析失败：{e}")
                self.rss_empty_reason = f"RSS 解析失败：{e}；返回内容片段：{snippet}"
                reasons.append(self.rss_empty_reason)
                continue

            root_tag = root.tag.split("}")[-1].lower()
            items = [node for node in root.iter() if node.tag.split("}")[-1].lower() == "item"]
            logger.info(f"[{self.site_name}] RSS 共 {len(items)} 条")
            if not items and root_tag in ("feed", "rdf"):
                # Atom / RDF 源没有 <item>：这不是「这一轮没有新种」，是格式不认
                self.rss_empty_reason = "RSS 源是 Atom/RDF 格式（没有 <item>），只支持 RSS 2.0"
                reasons.append(self.rss_empty_reason)
                logger.warning(f"[{self.site_name}] {self.rss_empty_reason}：{url}")
                continue
            if not items and root_tag != "rss":
                # 合法 XML 但不是 RSS（维护页、登录跳转页、接口改版后的错误包）：
                # 以前会被当成「这一轮 0 条」算有效轮次，等着覆盖上一轮候选。
                self.rss_empty_reason = f"RSS 返回的不是 RSS 文档（根节点 {root_tag}），保留上一轮条目"
                reasons.append(self.rss_empty_reason)
                logger.warning(f"[{self.site_name}] {self.rss_empty_reason}：{url}")
                continue
            stats = {"promo": 0, "size": 0, "title": 0, "id": 0, "error": 0}
            emitted_here = 0
            for item in items:
                try:
                    torrent = self._parse_item(item, stats, origin_url=url)
                except Exception as e:  # noqa: BLE001
                    stats["error"] += 1
                    logger.debug(f"[{self.site_name}] RSS 条目解析失败：{e}")
                    continue
                if torrent:
                    emitted_here += 1
                    yield torrent
            if items and emitted_here == 0:
                # 全被促销筛掉是正常结果（这一轮没有免费种）；但「体积全缺 / 条目格式全不对 /
                # 解析全炸」说明抓取链路坏了，不能拿空结果覆盖上一轮候选。
                broken = stats["size"] or stats["title"] or stats["id"] or stats["error"]
                if broken:
                    self.rss_empty_reason = (
                        f"RSS 有 {len(items)} 条但一条都没产出（缺体积 {stats['size']}、"
                        f"缺标题 {stats['title']}、缺 id {stats['id']}、解析异常 {stats['error']}）"
                    )
                    reasons.append(self.rss_empty_reason)
                    logger.warning(f"[{self.site_name}] {self.rss_empty_reason}，保留上一轮条目")
                    continue
            any_ok = True
        if any_ok:
            self.rss_round_ok = True
            self.rss_empty_reason = ""
            if reasons:
                logger.info(
                    f"[{self.site_name}] RSS 部分地址没取到（{len(self.rss_urls)} 个里 {len(reasons)} 个）："
                    + "；".join(reasons)
                )
        else:
            self.rss_round_ok = False
            self.rss_empty_reason = "；".join(reasons) or "RSS 一个地址都没拉到"

    def _cache_link(self, torrent_id: str, link: str) -> None:
        """把「id → 下载地址」记进缓存，并按上限裁掉最早的一半。"""
        if not link:
            return
        self._link_cache[str(torrent_id)] = link
        if len(self._link_cache) > LINK_CACHE_LIMIT:
            drop = len(self._link_cache) - LINK_CACHE_LIMIT // 2
            for key in list(self._link_cache.keys())[:drop]:
                self._link_cache.pop(key, None)
                # 来源地址同一份上限一起裁，别让它单方面涨到几十万条
                (getattr(self, "_origin_url", None) or {}).pop(key, None)

    @staticmethod
    def _usable_enclosure(url: str, enc_type: str) -> bool:
        """enclosure 是不是「种子下载地址」。

        有些站的 <enclosure> 放的是封面图（type=image/jpeg）甚至详情页跳转：原来只要
        有 enclosure 就拿它当下载地址缓存，而 id 又是从 <link> 里解出来的——加种时拿一张
        图片的 URL 去下载，必然失败，还会把该站推进失败退避。判据放宽一点：地址里带
        id（下载页）、以 .torrent 结尾、或 type 声明 Bittorrent 都算；其它一律不信。

        但「带 id」不能光看字符串：封面图的地址常写成 `cover.jpg?coverid=123`，里面也有
        `id=`。所以 type 声明 image/* 或路径以图片后缀结尾的，一律不算种子地址。
        """
        if not url:
            return False
        if IMAGE_TYPE_RE.search(enc_type or ""):
            return False
        low = url.lower()
        path = low.split("?", 1)[0]
        if IMAGE_EXT_RE.search(path):
            return False
        if ID_RE.search(url):
            # 图片接口常把参数写成 img.php?id=…，路径里带 img/image/cover/poster 的一律不信
            if IMAGE_PATH_RE.search(path):
                return False
            return True
        if low.split("?", 1)[0].endswith(".torrent"):
            return True
        if "bittorrent" in (enc_type or "").lower():
            return True
        # HDWinG（瓷器）这类站的直链是 `download.php?hash=…&uid=…`：没有 id=、不以
        # .torrent 结尾，靠 type 声明也能认出来；type 缺省时按「download.php + 下载类
        # 参数」兜底，否则整站条目会被判「enclosure 不可用」→ 体积全丢、一条都产不出。
        if low.split("?", 1)[0].endswith("download.php") and re.search(
                r"[?&](?:hash|passkey|pass_key|token|auth|key)=", low):
            return True
        return False

    def _parse_item(self, item, stats: Optional[Dict[str, int]] = None,
                    origin_url: str = "") -> Optional[Torrent]:
        def _miss(reason: str):
            if stats is not None:
                stats[reason] = stats.get(reason, 0) + 1
            return None

        title = strip_tags(self._text(item, "title"))
        link = self._text(item, "link")
        enclosure = ""
        enc_type = ""
        for child in item:
            if child.tag.split("}")[-1].lower() == "enclosure":
                enclosure = child.attrib.get("url", "")
                enc_type = child.attrib.get("type", "") or ""
                break
        usable = self._usable_enclosure(enclosure, enc_type)
        # id 的取值顺序要跟着「哪个地址才是种子地址」走：
        # enclosure 不可用（封面图/详情跳转）时必须先看 <link>，否则会拿封面图上的参数
        # 当种子 id —— 站上根本没有这个 id，下载地址还是那张图，加种必然失败。
        if usable:
            m = ID_RE.search(enclosure or "") or ID_RE.search(link or "")
        else:
            m = ID_RE.search(link or "") or ID_RE.search(enclosure or "")
        if not m:
            return _miss("id")
        torrent_id = int(m.group(1))
        # 先记来源：下面按来源拼下载链接（多地址配置下每一源的主机/passkey 都可能不同）。
        # 没传来源（直接调 _parse_item 的单测、老调用方）时退回第一条地址，保持旧行为。
        # 用 hasattr 兜一下「没走 __init__ 的实例」：老回归脚本里有直接给属性赋值的构造方式，
        # 少这个字典就整条解析抛异常、整轮 RSS 变成「有 N 条但一条都没产出」。
        if not hasattr(self, "_origin_url"):
            self._origin_url = {}
        self._origin_url[str(torrent_id)] = origin_url or (self.rss_urls[0] if self.rss_urls else "")
        if usable:
            self._cache_link(str(torrent_id), enclosure)
        elif link:
            # 没有可用的 <enclosure>、只有 <link> 的源：把「加种时真正会用的地址」提前算好缓存下来。
            # 以前只缓存 enclosure，这类源走到 parse_torrent_link 时兜底传的是空串，
            # _resolve_download_link 又直接把它当结果返回 → 链接为空，每颗种子都记
            # 「获取下载链接失败」，还会把整个站推进失败退避（1440 分钟不再刷）。
            # 取链接失败（options 畸形等）只影响这一条的下载地址，退回 link 本身，不让解析炸。
            try:
                resolved = self._resolve_download_link(str(torrent_id), link)
            except Exception:  # noqa: BLE001
                resolved = link
            if resolved:
                self._cache_link(str(torrent_id), resolved)

        if not title:
            return _miss("title")
        promotion = self._promotion_of(title)
        if not self._promotion_allowed(promotion):
            return _miss("promo")

        size = self._parse_size(item)
        if size <= 0:
            return _miss("size")

        created = self._parse_time(item)
        if promotion in ("free", "free_2x"):
            free_end = datetime.now() + timedelta(hours=self.default_free_hours)
        else:
            free_end = datetime.now() + timedelta(days=7)

        return Torrent(
            id=torrent_id,
            name=title,
            size=size,
            seeders=self.assume_seeders,
            leechers=self.assume_leechers,
            created_time=created or datetime.now(),
            pub_time=created,
            free_end_time=free_end,
            site=self.site_name,
            promotion=promotion,
            hit_and_run=self._is_hit_and_run(title),
        )

    def _promotion_of(self, title: str) -> str:
        lowered = title.lower()
        if any(t in lowered for t in ("2x免费", "2x free", "free 2x", "2xfree", "双倍免费", "免费2x")):
            return "free_2x"
        for token in self.free_texts:
            if token and token.lower() in lowered:
                return "free_2x" if "2x" in lowered else "free"
        if "50%" in title or "半价" in title:
            return "half_down"
        if "2x" in lowered or "双倍" in title:
            return "2x"
        return "none"

    def _promotion_allowed(self, promotion: str) -> bool:
        if "all" in self.promotions:
            return True
        if promotion == "none":
            return False
        return promotion in self.promotions

    @staticmethod
    def _is_hit_and_run(title: str) -> bool:
        return bool(re.search(r"hitandrun|hit_and_run|h\s*&\s*r|hit\s*and\s*run", title, re.I))



    @staticmethod
    def _parse_time(item) -> Optional[datetime]:
        """解析条目发布时间（本地 naive）。解析不到返回 None，不用 now() 冒充。

        RSS 的 pubDate 是 RFC822，带时区（国内站 +0800，国外站可能是 +0000）。
        以前直接 replace(tzinfo=None) 等于把时区扔了：+0000 的站会凭空老 8 小时，
        只要设了「发布时间范围」就整站被误杀。这里统一换算到本地时区再抹掉 tzinfo。
        """
        raw = RssSpider._text(item, "pubdate") or RssSpider._text(item, "date")
        if not raw:
            return None
        raw = raw.strip()
        try:
            dt = parsedate_to_datetime(raw)
        except Exception:  # noqa: BLE001
            dt = None
        if dt is not None:
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return dt
        # 不是 RFC822 的写法（部分镜像/自定义源直接给 ISO8601，小数秒位数不定）：
        # 交给 base.parse_iso_datetime 统一补位，别再按位置硬切（5 位小数会被切坏）。
        dt = parse_iso_datetime(raw)
        if dt is not None:
            return dt
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(raw[:19], fmt)
            except ValueError:
                continue
        return None

    # ---------------- 下载 ---------------------------

    def parse_torrent_link(self, torrent_id: str) -> str:
        cached = self._link_cache.get(str(torrent_id))
        if cached:
            return cached
        return self._resolve_download_link(str(torrent_id), "")
