#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""
站点适配器入口。

对外只暴露两件事：
- BaseSiteSpider：所有适配器的基类（实现在 ptsite.base）
- TorrentFetch：按配置里的 site.type 选出对应适配器

选择适配器的优先级：
1. 配置里写了 type（支持 m-team / mt / nexusphp / nexus / rss 等别名）
2. 没写 type，但站点名叫 M-Team（老配置零改动继续可用）
3. 填了 base_url -> nexusphp
4. options 里填了 rss_url -> rss
5. 都没有 -> 报错并列出可用类型
"""
from typing import Any, Dict, Generator, List, Optional
import re

from ptsite.base import BaseSiteSpider  # noqa: F401

# 视频/音频扩展名：qB 里单文件种子的 name 会带扩展名，站点标题一般不带，
# 按名字精确比对前先剥掉，否则永远匹配不上。
_MEDIA_EXT_RE = re.compile(
    r"\.(mkv|mp4|avi|ts|m2ts|wmv|mov|flv|rmvb|iso|mpg|mpeg|m4v|webm|mp3|flac|wav|ape|m4a|aac|ogg|dts)$",
    re.I,
)


def _strip_media_ext(name: str) -> str:
    return _MEDIA_EXT_RE.sub("", (name or "").strip())


def _norm_title(name: str) -> str:
    """比对用归一化：去掉扩展名、折叠空白、忽略大小写。"""
    return re.sub(r"\s+", " ", _strip_media_ext(name)).strip().lower()

TYPE_ALIASES = {
    "mteam": "mteam",
    "m-team": "mteam",
    "m_team": "mteam",
    "mt": "mteam",
    "nexusphp": "nexusphp",
    "nexus": "nexusphp",
    "nexus_php": "nexusphp",
    "php": "nexusphp",
    "rss": "rss",
    "rssfeed": "rss",
    "feed": "rss",
    "peergo": "peergo",
    "peer-go": "peergo",
    "peer_go": "peergo",
    "pg": "peergo",
    "gazelle": "gazelle",
    "dic": "gazelle",
    "dicmusic": "gazelle",
}

# 给 Web 界面用的类型元数据
SITE_TYPE_META = [
    {
        "value": "mteam",
        "label": "M-Team",
        "description": "使用 x-api-key 请求头鉴权",
        "needs_cookie": False,
        "needs_base_url": False,
        "needs_rss_url": False,
        "default_name": "M-Team",
        "default_headers": [{"key": "x-api-key", "value": ""}],
    },
    {
        "value": "nexusphp",
        "label": "NexusPHP",
        "description": "填站点地址 + 浏览器 Cookie，适配绝大多数国内 PT 站",
        "needs_cookie": True,
        "needs_base_url": True,
        "needs_rss_url": False,
        "default_name": "新站点",
        "default_headers": [],
    },
    {
        "value": "peergo",
        "label": "PeerGo",
        "description": "新版 React 站（如 rousi.pro）：API Key 读账号与种子列表，Cookie 用于下种，两条都要填",
        "needs_cookie": True,
        "needs_base_url": True,
        "needs_rss_url": False,
        "needs_api_key": True,
        "default_name": "新站点",
        "default_headers": [],
    },
    {
        "value": "gazelle",
        "label": "Gazelle",
        "description": "音乐站（如 DIC Music）：填站点地址 + 浏览器 Cookie，免费种全靠列表页 tl_free 标记",
        "needs_cookie": True,
        "needs_base_url": True,
        "needs_rss_url": False,
        "default_name": "新站点",
        "default_headers": [],
    },
]


def normalize_type(type_hint: str) -> str:
    hint = (type_hint or "").strip().lower().replace(" ", "")
    return TYPE_ALIASES.get(hint, "")


def site_type_options() -> List[Dict[str, Any]]:
    return [dict(item) for item in SITE_TYPE_META]


def _is_blank_promotions(value) -> bool:
    """站点 options 里的促销是否等于「没填」：None / 空串 / 全是空白的列表。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set)):
        return not any(str(x or "").strip() for x in value)
    return False


class TorrentFetch:
    # 放在类体里 import：此时 ptsite.base 已加载完，不会循环导入
    from ptsite.mteam import MTeamSpider
    from ptsite.nexusphp import NexusPhpSpider
    from ptsite.gazelle import GazelleSpider
    from ptsite.peergo import PeerGoSpider
    from ptsite.rss import RssSpider

    # 老接口：按站点名找适配器（M-Team 老配置继续可用）
    SITE_SPIDER_MAP = {"M-Team": MTeamSpider}
    # 新接口：按类型找适配器
    ADAPTERS = {
        "mteam": MTeamSpider,
        "nexusphp": NexusPhpSpider,
        "rss": RssSpider,
        "peergo": PeerGoSpider,
        "gazelle": GazelleSpider,
    }

    def __init__(
        self,
        site: Any = None,
        cookie: str = "",
        headers=None,
        promotions: Optional[List[str]] = None,
        exclude_hr: Optional[bool] = None,
        min_free_hours: Optional[float] = None,
    ):
        """
        两种用法：
        - TorrentFetch(site_model, promotions=[...], exclude_hr=True)：site_model 是 config.config.SiteModel（推荐），
          promotions / exclude_hr / min_free_hours 是全局选种策略；站点 options 里写了就优先用站点的
        - TorrentFetch("M-Team", cookie=..., headers=...)：兼容老写法
        """
        if isinstance(site, str):
            name = site
            type_hint = ""
            base_url = ""
            options: Dict[str, Any] = {}
        elif site is not None:
            name = getattr(site, "name", "") or ""
            type_hint = getattr(site, "type", "") or ""
            base_url = getattr(site, "base_url", "") or ""
            options = dict(getattr(site, "options", None) or {})
            if getattr(site, "cookie", None):
                cookie = site.cookie
            if getattr(site, "headers", None):
                headers = site.headers
        else:
            name, type_hint, base_url, options = "", "", "", {}

        # 全局选种策略注入 options，站点自己配了就以站点为准。
        # 「站点写了个空值」和「站点根本没写」必须是同一件事：选种/加种前促销复核
        # 两处（tasks.services.site_filter_policy）都按「空 → 跟随全局」算，抓种这边
        # 若把空列表照旧传给适配器，base 会把它当成「用户就要出厂默认 free/free_2x」，
        # 同一份站点配置就有了两套策略：非免费种在抓种阶段直接被丢掉，选种那边再也
        # 看不到，界面上只表现成「这个站候选很少 / 促销不符一堆」，查不到原因。
        if promotions is not None and _is_blank_promotions(options.get("promotions")):
            options["promotions"] = list(promotions)
        # exclude_hr / min_free_hours 同理：站点写了 null 时 base 会退回自己的默认
        # （True / 3 小时），而选种侧按全局算，口径同样会分叉。
        if exclude_hr is not None and options.get("exclude_hr") is None:
            options["exclude_hr"] = bool(exclude_hr)
        if min_free_hours is not None and options.get("min_free_hours") is None:
            options["min_free_hours"] = float(min_free_hours)

        resolved = self.resolve_type(name, type_hint, base_url, options)
        self.site_name = name or resolved
        self.site_type = resolved
        spider_class = self.ADAPTERS[resolved]

        if base_url and not options.get("base_url"):
            options["base_url"] = base_url

        # 把站点级配置注入适配器：域名键、流控三元组、代理开关、排除关键词、备用令牌
        if site is not None and not isinstance(site, str):
            options.setdefault("domain", getattr(site, "domain", "") or "")
            use_proxy = bool(getattr(site, "proxy", False))
            proxy_url = ""
            if use_proxy:
                try:
                    from config.config import PTBrushConfig, build_proxy_url

                    proxy_cfg = PTBrushConfig().proxy
                    if proxy_cfg and getattr(proxy_cfg, "enabled", False):
                        proxy_url = build_proxy_url(proxy_cfg)
                except Exception as e:  # noqa: BLE001
                    from loguru import logger

                    logger.warning(f"读取全局代理配置失败，站点 {getattr(site, 'name', '')} 暂不走代理：{e}")
            # 只有系统设置里启用了全局代理且地址有效，站点开关才真正生效
            options["proxy"] = bool(proxy_url)
            if proxy_url:
                options["proxy_url"] = proxy_url
            options.setdefault("filter", getattr(site, "filter", "") or "")
            options.setdefault("limit_seconds", int(getattr(site, "limit_seconds", 0) or 0))
            options.setdefault("limit_interval", int(getattr(site, "limit_interval", 0) or 0))
            options.setdefault("limit_count", int(getattr(site, "limit_count", 0) or 0))
            options.setdefault("limit_mode", str(getattr(site, "limit_mode", "") or ""))
            token = getattr(site, "token", "") or ""
            if token and not options.get("token"):
                options["token"] = token
            # api_key 在站点里是独立字段，得转进 options 让适配器拼成鉴权头，
            # 否则走 API 的站点（如馒头）每次请求都是 401
            api_key = getattr(site, "api_key", "") or ""
            if api_key and not options.get("api_key"):
                options["api_key"] = api_key

        self._spider: BaseSiteSpider = spider_class(
            cookie=cookie or "",
            headers=headers or [],
            site_name=self.site_name,
            options=options,
        )

    def promotion_of_torrent(self, torrent_id) -> Optional[str]:
        """透传：读种子详情页判断当前促销，供「促销复核」每轮止损用。

        之前只有 `_spider`，没把适配器的方法暴露到 TorrentFetch 上，调用方用
        `hasattr(client, "promotion_of_torrent")` 判断，永远拿到 False —— 促销复核
        实际上从未执行过，免费结束的种子会一直跑到下完。这里补上显式委托。
        """
        fn = getattr(self._spider, "promotion_of_torrent", None)
        if fn is None:
            return None
        return fn(torrent_id)

    def torrent_state(self, torrent_id) -> Optional[str]:
        """透传：站点上这颗种子是 missing / exists / frozen，判断不了回 None。"""
        fn = getattr(self._spider, "torrent_state", None)
        if fn is None:
            return None
        try:
            return fn(torrent_id)
        except Exception as e:  # noqa: BLE001
            from loguru import logger

            logger.warning(f"[{self.site_name}] 核对种子 {torrent_id} 状态时出错，按「不动」处理: {e}")
            return None

    def state_check_supported(self) -> bool:
        """适配器自己实现了 torrent_state 吗（能直接给出 missing/exists/frozen）。

        base.BaseSiteSpider 的默认实现只回 None，所以「继承了但还是 None」不等于没实现。
        调用方（Tracker 报错核对）在 state 为 None 时本来会再走一次 torrent_missing 兜底，
        但 NexusPHP 的 torrent_missing 内部就是再调一次 torrent_state —— 同一颗种子在同一
        轮里对站点打两次详情页，Cookie 失效、429 限流的站上纯属浪费，还可能把本来就紧张
        的请求配额挤掉。只有没实现 torrent_state 的适配器（M-Team 这类走接口判断的）才需要
        兜底。
        """
        fn = getattr(type(self._spider), "torrent_state", None)
        return fn is not None and fn is not BaseSiteSpider.torrent_state

    def find_torrent_id(self, name: str) -> str:
        """按种子名在站内搜出种子 ID（映射缺失时的兜底）。

        只认「去掉扩展名后完全同名」的结果：名字只相近的种子可能是另一个版本，
        拿它的详情页去核对会得出错误结论。搜不到返回空串。
        """
        keyword = _strip_media_ext(str(name or "")).strip()
        if not keyword:
            return ""
        try:
            hits = self.search(keyword, limit=30) or []
        except Exception as e:  # noqa: BLE001
            from loguru import logger

            logger.info(f"[{self.site_name}] 按名字搜种子失败（不作结论）：{e}")
            return ""
        want = _norm_title(keyword)
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            if _norm_title(_strip_media_ext(str(hit.get("name") or ""))) == want:
                tid = str(hit.get("id") or "").strip()
                if tid.isdigit():
                    return tid
        return ""

    def torrent_missing(self, torrent_id) -> Optional[bool]:
        """透传：站点上这颗种子还在不在（True=已删，False=还在，None=判断不了）。

        给「Tracker 报错 → 去站点核对」用：只有明确回 True 才删本地种子和文件。
        适配器没实现（M-Team/Gazelle/PeerGo）时返回 None，一律不动。
        """
        fn = getattr(self._spider, "torrent_missing", None)
        if fn is None:
            return None
        try:
            return fn(torrent_id)
        except Exception as e:  # noqa: BLE001
            from loguru import logger

            logger.warning(f"[{self.site_name}] 核对种子 {torrent_id} 是否存在时出错，按「不动」处理: {e}")
            return None

    @classmethod
    def resolve_type(cls, name: str, type_hint: str, base_url: str, options: Optional[Dict[str, Any]]) -> str:
        options = options or {}
        normalized = normalize_type(type_hint)
        if normalized:
            return normalized
        if name in cls.SITE_SPIDER_MAP:
            return "mteam"
        # 填了 API Key 的站点基本就是 M-Team 这类走 API 的站：
        # 只看 base_url 会把 zp.m-team.io 判成 NexusPHP，取链必然失败
        if str(options.get("api_key") or "").strip():
            return "mteam"
        if base_url:
            # DIC Music 这类 Gazelle 音乐站不是 NexusPHP 版式，自动推断会抓空
            if "dicmusic." in base_url.lower():
                return "gazelle"
            return "nexusphp"
        if options.get("rss_url") or options.get("rss_urls"):
            return "rss"
        raise ValueError(
            f"无法判断站点 {name!r} 的解析器类型，请在配置里补 type；"
            f"可用类型：{', '.join(cls.ADAPTERS.keys())}"
        )

    @property
    def rss_round_ok(self) -> bool:
        """本轮 RSS 是否真的拿到了列表（仅 RSS 站点有意义）。

        限流、解析失败、全部请求失败时适配器会把它置 False：调用方必须保留
        上一轮的条目，不能拿空结果覆盖，否则一次抖动就会让该站一整个周期没有候选。
        非 RSS 适配器没有这个属性，默认 True。
        """
        return bool(getattr(self._spider, "rss_round_ok", True))

    @property
    def rss_empty_reason(self) -> str:
        """本轮 RSS 为什么没算有效（Atom 源 / 有条目但一条都没产出），给日志与仪表盘用。"""
        return str(getattr(self._spider, "rss_empty_reason", "") or "")

    def set_skip_detail_ids(self, ids) -> None:
        """告诉适配器哪些种子已经刷过，不必再读详情页（只为省站点请求量）。"""
        try:
            self._spider.skip_detail_ids = {str(i) for i in (ids or []) if str(i).strip()}
        except Exception:  # noqa: BLE001
            pass

    @property
    def free_torrents(self) -> Generator[Any, Any, Any]:
        """
        逐条产出种子。

        站点级排除关键词在这里统一过一道：命中就不往下走，
        这样所有适配器都不用各自实现一遍。
        """
        keywords = getattr(self._spider, "exclude_keywords", []) or []
        skipped = 0
        for torrent in self._spider.free_torrents():
            if keywords:
                title = str(getattr(torrent, "name", "") or "").lower()
                if any(kw in title for kw in keywords):
                    skipped += 1
                    continue
            yield torrent
        if skipped:
            from loguru import logger

            logger.info(f"站点 {self.site_name} 按排除关键词跳过 {skipped} 个种子")

    def parse_torrent_link(self, torrent_id) -> str:
        return self._spider.parse_torrent_link(torrent_id)

    def search(self, keyword: str, limit: int = 60):
        """站内按关键字搜索（搜片页跨站搜资源用）。"""
        searcher = getattr(self._spider, "search", None)
        if not searcher:
            return []
        return searcher(keyword, limit=limit)

    def download_torrent_content(self, torrent_link: str) -> Optional[bytes]:
        return self._spider.download_torrent_content(torrent_link)

    def close(self):
        self._spider.close()
