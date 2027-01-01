from pathlib import Path
import shutil
import warnings
from typing import Any, Dict, List, Literal, Optional, Tuple, Type, Union
from loguru import logger
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)
import re
from datetime import time
import datetime


from paths import bundle_dir, data_dir

CONFIG_FILE_PATH = data_dir() / "config.toml"


class HeaderParam(BaseModel):
    key: str
    value: str


# HTTP 头值里不能出现的字符：换行 / 回车 / 制表符 / 其它控制字符
_HEADER_BAD_CHARS = re.compile(r"[\r\n\t\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_header_value(value: Optional[str]) -> str:
    """把 Cookie、请求头值这类要直接进 HTTP 头的字符串清洗成合法单行。

    urllib3 对头值有严格校验：以空白开头、含回车换行都会被判 InvalidHeader，
    请求根本发不出去。用户从浏览器 DevTools 复制 Cookie 时很容易带上换行和空格，
    所以在模型入口统一处理：去掉控制字符，再剥掉首尾空白。
    """
    if value is None:
        return ""
    return _HEADER_BAD_CHARS.sub("", str(value)).strip()


# 促销类型：站点列表里的 Free / 2XFree / 2X / 50% 等标记，统一归一化成这几个值
PROMOTION_META = [
    {"value": "free", "label": "免费", "description": "下载不计下载量"},
    {"value": "free_2x", "label": "2X免费", "description": "下载免费，上传双倍"},
    {"value": "2x", "label": "2X上传", "description": "上传量双倍，下载照常计量"},
    {"value": "half_down", "label": "50%下载", "description": "下载量按一半计算"},
    {"value": "all", "label": "不限制", "description": "不挑促销类型，非促销种子也会下载（费下载量，慎用）"},
]

PROMOTION_ALIASES = {
    "free": "free",
    "freeleech": "free",
    "免费": "free",
    "免费下载": "free",
    "free_2x": "free_2x",
    "free2x": "free_2x",
    "2xfree": "free_2x",
    "2x_free": "free_2x",
    "2x免费": "free_2x",
    "免费2x": "free_2x",
    "双倍免费": "free_2x",
    "2x": "2x",
    "2倍": "2x",
    "双倍": "2x",
    "twoup": "2x",
    "half_down": "half_down",
    "halfdown": "half_down",
    "50": "half_down",
    "50%": "half_down",
    "半价": "half_down",
    "五折": "half_down",
    "all": "all",
    "不限": "all",
    "any": "all",
}

VALID_PROMOTIONS = {item["value"] for item in PROMOTION_META}


_PROMOTIONS_SPLIT_RE = re.compile(r"[,，;；、/|]+|\s+")


def _promotion_items(values) -> List[Any]:
    """把促销类型的各种写法摊平成「一项一项」的列表。

    字符串必须先按分隔符切开再逐项归一：以前 `normalize_promotions` 直接
    `for raw in values`，传进来的是 `"free,2x"` 就会被按**字符**迭代
    （'f'、'r'、'e'…），一个都认不出，返回空列表。站点级 `options.promotions`
    是自由字典里的一项，手改 config.toml 写成字符串时正是这样：
    校验抛「没有合法值」→ 整份配置加载失败 → 服务起不来、界面也打不开。
    """
    if values is None:
        return []
    if isinstance(values, str):
        return [x for x in _PROMOTIONS_SPLIT_RE.split(values) if x]
    if isinstance(values, (list, tuple, set)):
        return list(values)
    return [values]


def normalize_promotions(values) -> List[str]:
    """把用户写的促销类型（中英文、别名、大小写混杂）归一化成标准值列表。"""
    result = []
    for raw in _promotion_items(values):
        key = str(raw).strip().lower().replace(" ", "")
        mapped = PROMOTION_ALIASES.get(key, key)
        if mapped in VALID_PROMOTIONS and mapped not in result:
            result.append(mapped)
    if "all" in result:
        return ["all"]
    return result


class SiteModel(BaseModel):
    name: str
    # 站名来源："" / "library" / "user"
    #   "library" 名字来自站点库（pre-dessert-sites 的中文名），库里改名时自动跟；
    #   "user"    用户在站点编辑里自己改过，站点库更新永不覆盖；
    #   ""        老配置没有这个键：站点库同步只补标记，名字不是空的就不动（见 predessert._sync_names）。
    name_source: str = ""
    # 解析器类型：mteam / nexusphp / rss，留空时按站点名、base_url、rss_url 自动推断
    type: str = ""
    # 站点域名键：跨表关联（图标/统计/账号快照）和流控隔离都用它。
    # 没填时由 base_url 或 rss_url 自动推导，站点改成中文名也不影响键
    domain: str = ""
    # NexusPHP 类站点必填：站点根地址，如 https://pt.example.com
    base_url: str = ""
    cookie: Optional[str] = ""
    headers: Optional[List[HeaderParam]] = []
    # 站点优先级：数字越小越优先。用于「候选比下载位多」时先挑哪个站的种子；
    # 只在关闭「下载位轮值」时生效（轮值本身是公平轮流，不看优先级），同优先级按评分排
    priority: int = 5
    # 站点启用/停用：停用的站点不抓种、不刷流，cookie 仍保留
    enabled: bool = True
    # 此站点使用的下载器别名；留空表示用第一个（主下载器）
    downloader: str = ""
    # 此站点的保存路径：留空则用所绑定下载器的默认保存路径
    save_path: str = ""
    # 本站种子写入 qB 时的单种上传限速，单位 MiB/s；0 表示不单独限速（跟随全局），None 等同默认 100
    upload_limit: Optional[float] = 100.0
    # 站点 API Key（M-Team 这类走 x-api-key 的站）
    api_key: Optional[str] = ""
    # 备用令牌：少数站点用 Authorization: Bearer <token> 而不是 API Key
    token: Optional[str] = ""
    # 是否通过系统设置里的全局代理访问该站点
    proxy: bool = False
    # 本站排除关键词：种子名命中任意一个就跳过，逗号或换行分隔
    filter: str = ""
    # 备注：纯展示，不参与抓取
    note: str = ""
    # 公开站点标记：只用于界面徽标，不影响抓取
    public: bool = False
    # 流控：相邻两次请求的最小间隔，单位秒，0 表示不限
    limit_seconds: int = 0
    # 流控：统计窗口长度，单位秒，0 表示不启用窗口计数
    limit_interval: int = 0
    # 流控：窗口内允许的最大请求数，0 表示不限
    limit_count: int = 0
    # 访问频率模式：
    #   ""        → 老行为。三项里有填数就按三项走；三项都是 0 则用 options.request_interval
    #               （默认 3 秒）当相邻间隔，保证站点默认就有一个安全间隔。
    #   "custom"  → 完全按三项来，三项都是 0 就是彻底不限速（站点编辑里打开开关时写这个）。
    # 有这一层是因为「三项都是 0」在老配置里随处可见，直接当成不限速会让所有站瞬间失去节流。
    limit_mode: str = ""
    # 每日加种配额：本站任意 24 小时内最多往下载器加几个种子。0 表示不启用，
    # 数字由用户自己填。和上面的 limit_* 不是一回事：那三项管的是「请求频率」，
    # 这一项管的是「本站每天能进下载器几颗种子」。
    daily_add_limit: int = 0
    # 站点体积配额（GiB）：本站种子在下载器里合计占用的上限（已完成 + 下载中）。
    # 0 表示本站不做单独限制——跟着「刷流配置 - 默认站点体积配额」走（那里也是 0 就是不限）。
    # 抓种前、加种前都按这个值挡：已占 ≥ 上限就不抓/不加，报告里按站显示。
    site_quota: float = 0
    # 体积配额模式（三态，解决「全局有默认值、但这一站要放开」）：
    #   "default"       → 跟随刷流配置的默认站点体积配额（显式写死，不再看 site_quota 的数字）
    #   "unlimited"     → 本站不限（默认值再大也不管这一站）
    #   "custom"        → 用上面的 site_quota（必须 > 0，否则按跟随默认处理）
    # ""（老配置没有这个键）→ 按数字推断：site_quota > 0 视为 custom，= 0 视为 default。
    # 注意「显式 default」和「老配置没写」必须能分开：前者以模式为准，后者才允许推断。
    site_quota_mode: str = ""
    # 适配器的细粒度参数：pages / request_interval / user_agent / timeout / rss_url 等
    options: Optional[Dict[str, Any]] = {}

    @model_validator(mode="after")
    def _validate_type_requirements(self):
        from ptsite import normalize_type

        # 先把请求头类字段洗干净：从浏览器复制 Cookie / 请求头时常带换行、制表符、
        # 前导空格，urllib3 会在发请求前直接抛 InvalidHeader，站点看着填满了却用不了
        self.cookie = clean_header_value(self.cookie)
        self.api_key = (self.api_key or "").strip()
        self.token = (self.token or "").strip()
        for h in self.headers or []:
            h.key = (h.key or "").strip()
            h.value = clean_header_value(h.value)

        # 站名来源归一：只认 library / user，其它写法（大小写、空格）一律按空处理
        self.name_source = str(self.name_source or "").strip().lower()
        if self.name_source not in ("library", "user"):
            self.name_source = ""

        # 站点地址没写协议时补 https://：requests 不做协议推断，裸域名会直接报
        # Invalid URL 'xxx/index.php': No scheme supplied，抓账号、抓种、下载全挂。
        # 同时要把「协议头后面多余的斜杠」收干净：从浏览器地址栏复制过来常带 //，
        # 拼成 https:////pt.example.com，requests 报 Invalid URL ... No host supplied，
        # 站点抓不到种、图标也抓不到，界面上却看不出哪里填错了。
        raw_base = (self.base_url or "").strip()
        if raw_base:
            if "://" not in raw_base:
                raw_base = "https://" + raw_base
            scheme, _, rest = raw_base.partition("://")
            rest = rest.lstrip("/")
            head, sep, tail = rest.partition("/")
            tail = tail.strip("/")
            self.base_url = f"{scheme}://{head}" + (f"/{tail}" if sep and tail else "")
        else:
            # 只剩空格时原样留着（不改成空串）：config.toml 里已经存着这种脏值的用户，
            # 改成空串会让「必须填写 base_url」的校验在**加载配置**时抛错，整个应用打不开。
            # 「地址只有空格」由写入口（web.site_store._check_base_url）拦下来。
            self.base_url = self.base_url or ""

        # 域名键：显式填了就归一化，没填就从站点地址推导。
        # RSS 地址取「rss_url 或 rss_urls 的第一条」：只配多地址的站点以前推不出键，
        # 落成空键后参与刷流的选择项、站点数据与图标都对不上。
        raw_domain = self.domain or self.base_url or first_rss_url(self.options) or ""
        resolved_domain = site_domain_of(raw_domain)
        if resolved_domain:
            self.domain = resolved_domain

        # options 归一成字典：这个字段声明成 Optional，备份 / 套餐 / 站点编辑接口
        # 都可能把 null 原样传进来（JSON 有 null，TOML 没有）。以前下面几句直接用
        # self.options.get(...)，遇到 null 抛的是 AttributeError，落盘前的校验
        # （validate_config_dict / build_site）只认 ValidationError，结果一个空
        # options 变成 500「内部错误」，而不是一句「站点 x 必须填写 base_url」。
        options = dict(self.options or {})
        self.options = options

        resolved = normalize_type(self.type)
        if resolved == "nexusphp" and not (self.base_url or options.get("base_url")):
            raise ValueError(f"站点 {self.name} 使用 nexusphp 解析器时必须填写 base_url")
        if resolved == "rss" and not (options.get("rss_url") or options.get("rss_urls")):
            raise ValueError(f"站点 {self.name} 使用 rss 解析器时必须在 options 里填写 rss_url")

        # 站点级促销 / H&R 覆盖（不填就跟随全局 [brush] 配置）
        if options.get("promotions"):
            normalized = normalize_promotions(options["promotions"])
            if not normalized:
                raise ValueError(
                    f"站点 {self.name} 的 options.promotions 没有合法值，可填："
                    + "、".join(sorted(VALID_PROMOTIONS))
                )
            options["promotions"] = normalized
            self.options = options
        return self

    @field_validator("limit_seconds", "limit_interval", "limit_count")
    @classmethod
    def _non_negative(cls, v):
        try:
            return max(0, int(v or 0))
        except (TypeError, ValueError):
            return 0

    @field_validator("daily_add_limit")
    @classmethod
    def _daily_limit_range(cls, v):
        """每日加种配额：0 = 不启用；上限 999 和界面输入框保持一致，避免两边说法不同。"""
        try:
            return min(999, max(0, int(v or 0)))
        except (TypeError, ValueError):
            return 0

    @field_validator("priority")
    @classmethod
    def _priority_range(cls, v):
        """站点优先级：0-999，和界面输入框一致。手改 toml 写成负数/超大数时夹到边界，
        不抛错——否则整份配置读不出来，程序直接起不来。"""
        try:
            return min(999, max(0, int(v)))
        except (TypeError, ValueError):
            return 5

    @field_validator("limit_mode")
    @classmethod
    def _limit_mode(cls, v):
        """只认「自定义」这一种显式模式，其余（含老配置没写）一律按默认语义处理。"""
        raw = str(v or "").strip().lower()
        if raw in ("custom", "own", "set"):
            return "custom"
        return ""

    @field_validator("site_quota")
    @classmethod
    def _quota_non_negative(cls, v):
        try:
            return max(0.0, float(v or 0))
        except (TypeError, ValueError):
            return 0.0

    @field_validator("upload_limit")
    @classmethod
    def _upload_limit_range(cls, v):
        """单种上传限速（MiB/s）：0 = 跟随下载器全局，负数没有意义。

        界面上最小值是 0，但接口直接提交 / 手改 config.toml 能塞进 -5，站点卡片就会
        显示「-5 MiB/s」这种不可能的值（加种时按「>0 才限速」处理，实际等于不限速）。
        这里夹到 0（语义等同跟随全局），非数字回落默认 100；None 保留，表示「没填」。
        """
        if v is None:
            return None
        try:
            return max(0.0, float(v))
        except (TypeError, ValueError):
            return 100.0

    @field_validator("site_quota_mode")
    @classmethod
    def _quota_mode(cls, v):
        """体积配额三态归一。

        「显式 default」要保留成 "default"，不能归一成空串：空串代表「老配置没这个键、
        允许按 site_quota 的数字推断」，如果把显式 default 也压成空串，用户在配置里
        写了「跟随默认」但数字没清零，就会被推断成「自定义」，静默绕开全局默认值。
        认不出的值仍旧回落成空串（按老配置推断）。
        """
        raw = str(v or "").strip().lower()
        if raw in ("unlimited", "none", "off", "no_limit"):
            return "unlimited"
        if raw in ("custom", "own", "set"):
            return "custom"
        if raw in ("default", "follow", "inherit", "跟随默认"):
            return "default"
        return ""


class QBConfig(BaseModel):
    # 下载器别名：给站点绑定下载器时按它匹配，改别名后站点里的绑定要跟着改
    alias: str = "默认"
    url: str = ""
    auth_type: Literal["password", "api_key"] = "password"
    username: str = ""
    password: str = ""
    api_key: str = ""
    # 该下载器的默认保存路径：站点没单独填时种子落这里；留空用 qB 分类路径（默认目录/_ptbrush）
    save_path: str = ""


def _host_of(url: str) -> str:
    """从站点地址里取域名，取不到返回空串。"""
    try:
        from urllib.parse import urlparse

        raw = (url or "").strip()
        if not raw:
            return ""
        netloc = urlparse(raw if "://" in raw else "https://" + raw).netloc.lower()
        netloc = netloc.split("@")[-1].split(":")[0]
        return netloc[4:] if netloc.startswith("www.") else netloc
    except Exception:
        return ""


def build_proxy_url(source) -> str:
    """
    从全局代理配置（ProxyConfig 或字典）拼出 requests 用的代理地址。

    支持 http / https / socks5 / socks5h；用户名密码会做 URL 编码。
    没填或端口非法时返回空串。
    """
    from urllib.parse import quote

    def _get(key: str, default: Any = "") -> Any:
        if isinstance(source, dict):
            value = source.get(key)
        else:
            value = getattr(source, key, default)
        return default if value is None else value

    proxy_type = str(_get("type") or _get("proxy_type") or "").strip().lower()
    host = str(_get("host") or _get("proxy_host") or "").strip()
    try:
        port = int(_get("port") or _get("proxy_port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not proxy_type or not host or not (0 < port <= 65535):
        return ""
    scheme = {"socks5": "socks5", "socks5h": "socks5h", "http": "http", "https": "https"}.get(
        proxy_type, "http"
    )
    username = str(_get("username") or _get("proxy_username") or "")
    password = str(_get("password") or _get("proxy_password") or "")
    auth = ""
    if username:
        auth = quote(username, safe="") + ":" + quote(password, safe="") + "@"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6 字面量
    return f"{scheme}://{auth}{host}:{port}"


# 二级公共后缀（co.uk / com.cn / co.jp …）：三段式主机名的「主体」只有一段，
# 压成末两段会得到 co.uk、com.cn 这种公共后缀本身。
_SECOND_LEVEL_LABELS = frozenset((
    "ac", "co", "com", "edu", "go", "gob", "gouv", "gov", "mil", "ne", "net",
    "or", "org", "sch",
))


def first_rss_url(options) -> str:
    """站点 options 里的「第一条 RSS 地址」：`rss_url` 优先，其次 `rss_urls` 的第一条。

    以前只有「看 rss_url」的判断，只配了 `rss_urls`（手写多地址/镜像/分频道）的站点
    会被当成「没填 RSS 地址」：域名键推不出来（键落到空、参与刷流的选择项对不上）、
    模拟抓取按网页抓取跑、界面上的 RSS 地址框是空的。三处都统一走这个函数。
    """
    opts = options if isinstance(options, dict) else {}
    single = str(opts.get("rss_url") or "").strip()
    if single:
        return single
    multi = opts.get("rss_urls")
    if isinstance(multi, str):
        multi = [multi]
    for item in multi if isinstance(multi, (list, tuple)) else []:
        if isinstance(item, str) and item.strip():
            return item.strip()
    return ""


def rss_url_list(options) -> List[str]:
    """站点 options 里的全部 RSS 地址（`rss_url` 在前，`rss_urls` 依次追加，去重保序）。

    `rss_urls` 是手写 TOML 的自由项，可能是单个字符串、也可能混着非字符串脏值；
    只配 `rss_url` 的站点行为不变（列表里就只有那一条）。界面展示、导出、日志
    需要「几条源」时用这个函数，别再各自去猜 options 里的结构。
    """
    opts = options if isinstance(options, dict) else {}
    out: List[str] = []
    single = str(opts.get("rss_url") or "").strip()
    if single:
        out.append(single)
    multi = opts.get("rss_urls")
    if isinstance(multi, str):
        multi = [multi]
    for item in multi if isinstance(multi, (list, tuple)) else []:
        if isinstance(item, str) and item.strip():
            url = item.strip()
            if url not in out:
                out.append(url)
    return out


def site_domain_of(url: str) -> str:
    """
    把一个地址归一成站点域名键。

    域名提取规则：
    - 去掉 scheme、去掉末尾路径、去掉端口、去掉 www.
    - 域名标签 ≤3 段时取末两段（pt.example.com -> example.com，zp.m-team.io -> m-team.io）
    - 3 段且末两段是公共后缀（example.co.uk / xxx.com.cn）时保留三段：
      否则会得到 co.uk、com.cn 这种公共后缀当站点键，两个 .co.uk 站点会撞成同一个键
      （加站时被判「域名已被占用」，站点数据与图标也互相串）
    - 超过 3 段原样保留（避免把 a.b.c.d 这种真多级域名切错）
    """
    host = _host_of(url)
    if not host:
        return ""
    host = host.lstrip(".")
    labels = [x for x in host.split(".") if x]
    if not labels:
        return ""
    if len(labels) > 3:
        return ".".join(labels)
    if len(labels) == 3 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL_LABELS:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:]) if len(labels) >= 2 else labels[0]


def bare_host(value: str) -> str:
    """把 tracker 地址/域名归一成裸主机名：小写、去 scheme、去端口和路径。"""
    text = str(value or "").strip()
    if not text:
        return ""
    host = _host_of(text) or text
    return host.strip().lower().lstrip(".").strip(".")


TRACKER_MAP_SEPARATORS = ("->", "→", "=>", "=", ":", "：")
# 明确的映射箭头：出现这些符号时一定是「左边 -> 右边」，优先按它切
TRACKER_MAP_ARROWS = ("->", "→", "=>", "=")
# 主机名合法形态：字母数字与 - _ .，不允许斜杠、空格、冒号（那是端口/协议残留）
_HOST_SHAPE_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9]([a-z0-9\-_]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9\-_]{0,61}[a-z0-9])?)*$")


def _looks_like_host(value: str) -> bool:
    """归一后的字符串是否像个主机名（用来挡掉解析残渣）。"""
    text = str(value or "").strip()
    if not text or "/" in text or " " in text or ":" in text:
        return False
    return bool(_HOST_SHAPE_RE.match(text))


def _split_tracker_rule(line: str):
    """把一行规则切成 (左, 右)；切不出来返回 ("", "")。

    顺序有讲究：箭头最先认，其次是「空格分隔」，最后才认冒号。
    以前不分轻重一律按 ":" 先切，于是带端口的写法会被端口那个冒号劈开：
    `tracker.open.cd:2710 open.cd` 解析成 `tracker.open.cd -> 2710 open.cd`，
    右边成了残渣、这条规则静默失效（界面看着填了，实际一颗种子都没映射上）。
    """
    for sep in TRACKER_MAP_ARROWS:
        if sep in line:
            left, _, right = line.partition(sep)
            return left.strip(), right.strip()
    # 空格分隔：拿掉只由分隔符组成的片段（例如 "a.com : b.com" 中间那个 ":"）
    parts = [
        p for p in line.split()
        if p and not set(p) <= set("".join(TRACKER_MAP_SEPARATORS))
    ]
    # 只认「恰好两段」：一行就是一条规则，左右各一个主机名。
    # 以前是 >= 2 取前两段，于是顺手写在里面的说明行（"bad line here" 这种）
    # 会被切成 `bad -> line` 收进规则表，界面上还会多出一条「映射域名在站点管理里
    # 不存在」的警告，用户根本看不懂这条规则是哪来的。三段以上必然不是规则。
    if len(parts) == 2:
        return parts[0], parts[1]
    for sep in (":", "："):
        if sep in line:
            left, _, right = line.partition(sep)
            return left.strip(), right.strip()
    return "", ""


def parse_tracker_map(text: str) -> Dict[str, str]:
    """
    解析下载器页里填的 tracker 映射规则，返回 {tracker 主机: 站点域名}。

    每行一条，支持 -> / → / => / = / 空格 / : 作为分隔符；空行与 # 开头的行忽略。
    同一 tracker 出现多次时：后面的规则覆盖前面的。

    左右两边都必须像一个主机名才会收进规则表：只贴一行 announce 地址
    （`https://tracker.x.com/announce`）不会再被冒号切成
    `https -> //tracker.x.com/announce` 这种残渣规则，直接忽略即可。
    """
    rules: Dict[str, str] = {}
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        left, right = _split_tracker_rule(line)
        left, right = bare_host(left), bare_host(right)
        if not _looks_like_host(left) or not _looks_like_host(right):
            continue
        if left and right and left != right:
            rules[left] = right
    return rules


def resolve_tracker_site(host: str, rules: Dict[str, str], sites) -> str:
    """
    按自定义映射规则把 tracker 主机解析成站点名。

    - 规则按 tracker 主机精确匹配；匹配不到再按后缀匹配（a.b.com 命中规则 b.com）
    - 映射目标必须是「站点管理」里已存在的域名，否则这条规则不生效，返回空串
    """
    key = bare_host(host)
    if not key or not rules:
        return ""
    target = rules.get(key, "")
    if not target:
        for rule_key, rule_target in rules.items():
            if key.endswith("." + rule_key):
                target = rule_target
                break
    if not target:
        return ""
    want = site_domain_of(target) or target
    for site in sites or []:
        if isinstance(site, dict):
            domain = str(site.get("domain") or "")
            url = site.get("base_url") or first_rss_url(site.get("options") or {})
            name = str(site.get("name") or "")
        else:
            domain = str(getattr(site, "domain", "") or "")
            # 只填 rss_urls 的站点（手写配置/CookieCloud 只给地址）也要能从 RSS 地址推域名，
            # 否则「tracker 主机 → 站点」的映射规则永远命不中这一站。
            url = getattr(site, "base_url", "") or first_rss_url(getattr(site, "options", None) or {})
            name = str(getattr(site, "name", "") or "")
        if not name:
            continue
        if site_domain_of(domain) == want or (not domain and site_domain_of(url) == want):
            return name
    return ""


def site_key(site) -> str:
    """
    站点的稳定标识。

    站点名是可以改的（很多人会把 hdsky.me 改成「天空」），所以「参与刷流的站点」
    这种跨会话保存的选择项不能拿名字当键，否则改名之后选择就对不上了。
    优先用显式 domain，其次从地址推导，最后才退回站点名。
    """
    if isinstance(site, dict):
        explicit = str(site.get("domain") or "")
        opts = site.get("options") or {}
        url = site.get("base_url") or first_rss_url(opts)
        fallback = str(site.get("name") or "")
    else:
        explicit = str(getattr(site, "domain", "") or "")
        url = getattr(site, "base_url", "") or ""
        if not url:
            # 只填 rss_urls（多地址）的站点也要能推出同一把键，否则「参与刷流的站点」
            # 里选中的域名和这里算出来的站点名对不上，选择会静默失效。
            url = first_rss_url(getattr(site, "options", None) or {})
        fallback = str(getattr(site, "name", "") or "")
    return explicit or site_domain_of(url) or fallback


def targets_site(target_sites, site, none=False) -> bool:
    """这个站点是否在「参与刷流的站点」里；target_sites 为空表示全部参与（none=True 表示一个都不参与）。

    选择项按「裸主机名」比较：站点键是归一段（site_domain_of）算出来的，手写配置或照抄
    base_url 填进去的却是完整主机名（`pt.keepfrds.com`）。以前只做字面比，这一项谁都对
    不上，整条名单会被 normalize_target_sites 剔成空列表 —— 而空列表的含义是「全部站点
    参与」，于是「只刷朋友站」悄悄变成「17 个站全刷」。这里把选择项也过一遍同一个归一段
    再比，两种写法都能落到同一个站上。
    """
    if none:
        return False
    target = {str(t).strip() for t in (target_sites or []) if str(t).strip()}
    if not target:
        return True
    if isinstance(site, dict):
        name = str(site.get("name") or "")
    else:
        name = str(getattr(site, "name", "") or "")
    key = site_key(site)
    if name in target or key in target:
        return True
    for item in target:
        bare = site_domain_of(item)
        if bare and bare == key:
            return True
    return False


def filter_target_sites(target_sites, sites, none=False) -> List[Any]:
    """按「参与刷流的站点」过滤站点列表。"""
    if none:
        return []
    return [s for s in (sites or []) if targets_site(target_sites, s)]


def enabled_sites(sites) -> List[Any]:
    """只看启用的站点：站点卡片里「状态=停用」的站点不抓种、不刷流。"""
    result = []
    for s in sites or []:
        enabled = s.get("enabled", True) if isinstance(s, dict) else getattr(s, "enabled", True)
        if enabled:
            result.append(s)
    return result


def target_site_names(target_sites, sites, none=False) -> List[str]:
    """把选择项翻译成当前站点名集合（数据库里按站点名存的）。"""
    return [str(s.get("name") if isinstance(s, dict) else getattr(s, "name", "")) for s in filter_target_sites(target_sites, sites, none)]


def normalize_target_sites(target_sites, sites) -> List[str]:
    """
    把手里的选择项归一成域名键，顺带剔除已经不存在的站点。

    兼容存量的站点名写法：老配置里存的是 hdsky.me 或「天空」，保存时统一换成域名。
    """
    result: List[str] = []
    target = {str(t).strip() for t in (target_sites or []) if str(t).strip()}
    # 空 = 全部站点参与，保持空着，这样以后新加的站点才会自动加入
    if not target:
        return []
    for site in sites or []:
        if not targets_site(target_sites, site):
            continue
        key = site_key(site)
        if key and key not in result:
            result.append(key)
    # 一条都没对上：说明名单里存的是已经不存在的站点（删站/换域名的迁移没走到）。
    # 这时返回空列表等于「全部站点参与」，是范围放大的方向，所以留一句日志便于回溯。
    if target and not result:
        try:
            from loguru import logger as _logger

            _logger.warning(
                "参与刷流的站点名单一条都对不上（{}），按「全部站点参与」处理；"
                "请到站点页重新勾选".format("、".join(sorted(target)))
            )
        except Exception:  # noqa: BLE001
            pass
    return result


def parse_size(size: Union[str, int]) -> int:
    """Convert size string with units to bytes
    
    Supports formats like:
    - 1024 (assumed bytes)
    - "1024B"
    - "1KiB", "1MiB", "1GiB", "1TiB"
    - "1KB", "1MB", "1GB", "1TB"（与 KiB/MiB/GiB/TiB 同义，同样按 1024 进制）
    - "5G", "100M", "1T"（单字母按二进制算，见下面的说明）
    """
    if isinstance(size, (int, float)):
        return int(size)
        
    size = str(size).upper().strip()
    if size.isdigit():
        return int(size)
        
    units = {
        'B': 1,
        # 单字母/两字母缩写是 PT 圈最常见的写法（"5G"、"100M"、"1Ti"），按二进制算，
        # 与 KiB 同义。以前只认 "GB" / "GiB"，手改 config.toml 写成 `min_disk_space = "5G"`
        # 会让这条校验直接抛错 —— 而它挂在字段校验上，等于整份配置加载失败：服务起不来、
        # 所有接口 500、配置页也打不开，用户没法从界面改回来，只能进容器改文件。
        'K': 1024, 'KI': 1024,
        'M': 1024 ** 2, 'MI': 1024 ** 2,
        'G': 1024 ** 3, 'GI': 1024 ** 3,
        'T': 1024 ** 4, 'TI': 1024 ** 4,
        'KIB': 1024,
        'MIB': 1024 ** 2, 
        'GIB': 1024 ** 3,
        'TIB': 1024 ** 4,
        # 带 B 的写法也按 1024 进制：PT 圈习惯把 GiB 写成 GB，界面统一显示 GiB，
        # 若这里按 1000 进制，手填 "100GB" 就会和界面上的 100 GiB 差 7.4%，磁盘闸与配额都跟着偏
        'KB': 1024,
        'MB': 1024 ** 2,
        'GB': 1024 ** 3,
        'TB': 1024 ** 4
    }
    
    match = re.match(r'^(\d+(?:\.\d+)?)\s*([A-Z]+)$', size)
    if not match:
        raise ValueError(f"Invalid size format: {size}")
        
    value, unit = match.groups()
    if unit not in units:
        raise ValueError(f"Invalid unit: {unit}")
        
    return int(float(value) * units[unit])


def parse_time_ranges(time_ranges: str) -> list[tuple[time, time]]:
    """Parse time ranges string to list of (start_time, end_time) tuples
    
    Supports formats like:
    - "1-4" (1:00-4:59)
    - "12-18" (12:00-18:59)
    - "20-23,0-6" (20:00-23:59 and 0:00-6:59)
    """
    if not time_ranges:
        return []
        
    result = []
    # 分隔符同时认中英文逗号/分号，并容忍空格与末尾多写的分隔符。
    # 以前只按英文逗号硬切、不 strip：`1-4, 12-18`（逗号后顺手打了空格）、
    # `1-4，12-18`（中文逗号）、`1-4,`（末尾多一个逗号）都会抛
    # 「Invalid time range format」，而这条校验挂在 work_time / delete_window 的
    # 字段校验上，等于手改 config.toml 多打一个空格整份配置就加载不起来。
    for raw in re.split(r"[,，;；]+", str(time_ranges)):
        time_range = raw.replace(" ", "").replace("\u3000", "").strip()
        if not time_range:
            continue
        if not re.match(r'^\d{1,2}-\d{1,2}$', time_range):
            raise ValueError(f"Invalid time range format: {time_range}")
            
        start, end = map(int, time_range.split('-'))
        if not (0 <= start <= 23 and 0 <= end <= 23):
            raise ValueError(f"Hours must be between 0-23: {time_range}")
        if start > end:
            # “23-2” 这种写法解析得出来，但 start<=now<=end 永远不成立，
            # 表现为「到点也不刷/也不删」的静默失效，这里直接报错让用户拆开写。
            raise ValueError(
                f"时间窗起点不能大于终点: {time_range}"
                f"（跨零点请拆成两段，例如 23-23,0-2）"
            )
            
        result.append((
            time(hour=start),
            time(hour=end, minute=59, second=59)
        ))
    
    return result


# 这几个刷流参数在「保存接口」（web.config_schemas.BrushInput）里有严格校验，
# 但 config.toml 可以手改、自定义套餐也能整份导入，走的是模型层这条路径。
# 模型层没有边界时，非法值会把语义改掉而界面上看起来正常：
#   高速/低速的判定窗口 0 → 所有低速种「瞬间」不占下载位，下载位超发；
#   无上传超时 -1 → 语义反成「立即超时」，一轮就把种子全删了。
# 统一夹回合法区间并告警（不抛异常：抛了整份配置加载失败、服务起不来，
# 用户只能进容器改文件，比夹值糟糕得多）。brush_interval / check_interval /
# max_downloading_torrents 原有的 field_validator 只夹了下限、没有上限，
# 这里补上另一端并统一告警，避免「界面限 1~100、手改 1000 就真按 1000 跑」。
_BRUSH_CLAMPS = {
    "brush_interval": (5, 1440, "刷流间隔", "分钟"),
    "check_interval": (1, 1440, "检查周期", "分钟"),
    "download_cycle": (60, 86400, "低速判定窗口", "秒"),
    "max_downloading_torrents": (1, 100, "下载位上限", "个"),
    "max_no_activate_time": (0, 100000, "无上传超时", "分钟"),
}
# 配置每次加载都会跑一遍这里，同一句告警只在进程内说一次，别把日志刷满
_BRUSH_CLAMP_WARNED: set = set()


def _int_str_to_int(v):
    """TOML 里把整数写成带引号的 `"10"`、或套餐文件把数字存成字符串时，pydantic 的
    int 类型直接报 int_parsing，整份配置加载失败、服务起不来、配置页也打不开。
    这里只把「纯数字字符串」转成 int，其余原样返回交给 pydantic 正常报错。"""
    if isinstance(v, str):
        s = v.strip()
        try:
            return int(s)
        except ValueError:
            try:
                return int(float(s))
            except ValueError:
                return v
    return v


class BrushConfig(BaseModel):

    # 保留最小剩余磁盘空间，支持单位如 "1GiB"、"100MiB" 等，默认单位为B
    min_disk_space: Union[str, int] = 100 * 1024 * 1024 * 1024  # 100GiB

    # 默认站点体积配额（GiB）：给「站点配置里没单独设体积上限」的站点用的默认值，
    # 站点自己填了（SiteConfig.site_quota）就以站点自己的为准。
    # 超过上限后不再为该站点抓种/加种（已完成 + 下载中一起算，按 qB 的站点标签统计）。
    # 0 表示不限制。保种场景用它把「永久保种」变成「有额度的保种」。
    site_quota: float = Field(default=0, ge=0, le=1_000_000)

    # 位于下载状态的种子数上限，当qb中下载状态种子数大于此值时不会添加新的任务
    max_downloading_torrents: int = 5

    # 低速种子不占下载位：未完成种子的下载速度低于该值（MiB/s）并持续 download_cycle 秒以上，
    # 就不计入 max_downloading_torrents；0 表示关闭这条判断（等待状态本来就不占位）
    download_speed_min: float = Field(default=2.0, ge=0, le=1024)
    # 低速种子持续多少分钟就删：0 表示不删。
    # 只对没下完、且速度一直低于 slow_delete_speed（下面那条独立的阈值，
    # 不是 download_speed_min）的种子生效，一直卡在等待/排队的也按同一时长计时；H&R 种子跳过。
    # 出厂默认 15 分钟（3 个检查周期）：必须短于 download_cycle（20 分钟），
    # 这样死种先被删掉、下载位随删释放，不会出现「已经开始让位、种子还赖在位里」的超发。
    # 死种阈值仍取 1.0：5 个下载位分摊下行时单种只有 1.2~1.4 MiB/s，
    # 阈值定到 1.5 会把「还能在免费期内下完」的种误删。
    slow_delete_minutes: int = Field(default=15, ge=0, le=1440)
    # 低速删种自己的阈值（MiB/s）：和「低速种子不占下载位」分开配，互不影响
    slow_delete_speed: float = Field(default=1.0, ge=0, le=1024)

    # 低速上传删种的独立开关（盒子专用）。默认关闭：这条规则杀伤力大（针对全部已下完的种子），
    # 只有明确打开、且阈值和分钟都 > 0 才会真删；关掉开关时下面两个数字只是记住的草稿。
    slow_up_delete_enabled: bool = False
    # 低速上传持续多少分钟就删（盒子专用）：只判已经下载完成的种子，
    # 上传速度一直低于 slow_up_delete_speed（MiB/s）并持续 N 分钟，就删掉腾保种位/带宽。
    # 0 表示关闭。盒子上位子有限，一个 200G 的种挂着只跑 0.05 MiB/s，不如换新热门种。
    # H&R 种子跳过（删了要挨站点处罚）。
    slow_up_delete_minutes: int = Field(default=0, ge=0, le=1440)
    # 低速上传的阈值（MiB/s）：盒子上单种 0.1 MiB/s 以下基本就是没人拉了；默认 0.1
    slow_up_delete_speed: float = Field(default=0.1, ge=0, le=1024)

    # 「平均上传速度计算周期」已移除：全仓从来没有消费方，配置页也不渲染，
    # 只在「我的套餐」预览里显示成「上传限速周期 600 秒」，让人以为改了会限速。
    # 旧 config.toml / 旧套餐文件里的 upload_cycle 由 extra="ignore" 与套餐键白名单忽略。
    download_cycle: int = 1200  # 低速不占位的判定窗口（秒），默认 1200 秒即 20 分钟（两个刷流轮次）：
    # 取整数倍刷流间隔，判定才落在轮次边界上；同时必须长于 slow_delete_minutes，
    # 保证「先删死种、后让位」的顺序，避免并发超发

    # 「单个种子最大体积 / 大包瘦身」已整体移除：以前填非 0 值会让超限的文件
    # 被置为不下载，界面上又早已没有这个开关，属于看不见的隐性行为。旧 config.toml 里的
    # torrent_max_size 由 extra="ignore" 直接忽略。

    # 「无上传超时」：只对已下载完成的种子生效——连续 N 分钟上传速度都是 0 就删。
    # 只看上传侧（下完的种子本来就不下载），未下完的种子交给「低速下载持续就删」。
    # 0 表示关闭，也是出厂默认（界面默认同样是 0）；采样周期 5 分钟，填 1~4 按 5 分钟执行。
    max_no_activate_time: int = 0
    # 免费期结束前多少分钟就把没下完的种删掉（0 关闭，10/20/30 三档）
    free_end_delete_minutes: int = Field(default=20, ge=0, le=60)
    
    # 工作时间范围，格式如: "1-4" 表示1:00-4:59, "20-23,0-6" 表示20:00-23:59和0:00-6:59
    # 留空则表示24小时工作
    work_time: str = ""

    # 自动下载哪些促销类型的种子（多选）：free / free_2x / 2x / half_down / all
    # 默认只挑「免费」和「2X免费」，即下载不计流量
    promotions: List[str] = ["free", "free_2x"]

    # 是否排除带 H&R（Hit and Run）标记的种子，默认排除
    exclude_hr: bool = True

    # 免费剩余时间不足 N 小时的种子不下载，避免刚下完免费就结束；0 表示不限制
    # 上界与 Web 表单一致（720 小时＝30 天），手改 config.toml 填离谱值也会在加载时报错
    min_free_hours: int = Field(default=5, ge=0, le=720)

    # 刷流任务执行间隔，单位分钟，最小 5 分钟（填更小的值会被按 5 处理）
    # 出厂默认 10 分钟：和候选库抓取同频，避免 5 分钟一轮反复啃同一批旧数据
    brush_interval: int = 10

    # 参与刷流的站点（按域名多选）：只在这些站点上抓种和刷流
    # 用域名而不是站点名当键，站点改成中文名之后选择项依然有效
    # 留空表示所有已配置站点都参与；存量配置里的站点名写法也能识别
    target_sites: List[str] = []

    # 「所有站点都不参与」：target_sites 留空在旧语义里等于「全部参与」，
    # 只有一个站点时会把唯一的开关关掉又弹回来，所以单独用这个开关表达「一个都不刷」。
    # 默认 False（保持老配置语义：留空=全部）。
    target_none: bool = False

    # 多站点轮值（两个独立开关，默认关闭，老配置行为不变）：
    # 抓种轮值：每个抓种周期只抓一个站点，按站点顺序轮流，降低多站同时请求的频控压力。
    site_rotate_fetch: bool = False
    # 下载位轮值：每一轮挑种按站点轮流分配下载位，避免高分站把并发位占满；
    # 多出来的那个位子每轮换一个站，长期看各站拿到的槽位更平均。
    site_rotate_download: bool = False

    # ---- 刷流安全阀（新字段全部带默认值，老配置可直接加载）----

    # 「站点分享率闸」已整体移除（1.4.7）：判定函数长期恒放行，界面也没有开关，
    # 留着 site_ratio_control / site_ratio_target 只会让人误以为调了有效。
    # 旧 config.toml 里的这两个键由 extra="ignore" 直接忽略。

    # 条件删种（0 表示关闭该条件）
    seed_time: float = Field(default=12, ge=0)      # 做种时长达到 N 小时就删
    hr_seed_time: float = Field(default=72, ge=0)   # H&R 种子做种达到 N 小时才删（0=不额外要求，只认站点时数；两处都没给时数则一直保留，不按分享率删）
    seed_ratio: float = Field(default=1.0, ge=0)     # 分享率达到 N 就删（仅对已完成种子）；实测做种 12h 只到 0.1~0.4，3.0 永不触发
    # 保种总量上限（GiB；0 = 关闭）：已下完且正在做种的种子合计体积达到这个数，
    # 就按「做种时长从长到短」把最早的种子删掉，直到回到上限以下（动态删种 / FIFO 回收）。
    # 和 site_quota 的分工：site_quota 是加种闸门（该站占用超了就不再抓种/加种），这里管
    # 已经在保种的存量——盘上堆太多老种时按先后顺序回收，不区分站点。
    # 只统计正在做种的已完成种子：保护名单、手动暂停（pausedUP/stoppedUP）和 H&R 未做满的
    # 种子既不计入总量、也不会被这条删掉，避免保护名单把额度锁死、只能去删别的种。
    # 时长优先：没做满 seed_time 的种子计入总量但不删（它们还背着站点的做种义务），
    # 所以总量超限、池子里全是没做满时长的种子时这一轮既不删也不加种，等它们做满再回收。
    seed_volume_gb: float = Field(default=0, ge=0, le=1_000_000)
    # 条件删种每轮上限：把「一次改小保种时间、整批种子同秒被删」摊成多轮。
    # 0 = 不限制（老行为）。约束做种时长与分享率（这两条在 clean_by_conditions 里合成一份
    # 候选列表、共用这一个额度），保种总量单独算一份、各轮最多删这么多颗；
    # 止损类规则（免费到期、促销失效、黑车慢车、低速、添加超时）不受影响，否则会白烧下载量。
    condition_delete_max_per_round: int = Field(default=20, ge=0, le=500)
    # 掉线下载器忽略时长（小时，0 = 不忽略）：只影响「保种总量」统计。多下载器时只要有一台
    # 读不到，总量就算不全，加种会被暂停（宁可少加，不在总量未知时堆种子）。某台长期掉线会
    # 一直卡着，填上时长后：连续读不到满这么多小时就先不计入它，它一读得到立刻重新计入。
    seed_pool_offline_ignore_hours: float = Field(default=0, ge=0, le=720)

    # 已移除的四个「哑参数」：seed_size（累计上传 N GB 删）、download_time（下载耗时超 N 小时删）、
    # seed_avgspeed（平均上传低于 N 删）、delete_size_range（动态保种体积）。它们只存在于配置与接口里，
    # 删种侧从来没有实现，填了也不会生效，1.4.3 起直接去掉；旧 config.toml 里的这几个键由 extra="ignore" 忽略。

    # ---- 删种闸门（1.3.6）----
    # 保护标签/分类：逗号分隔，命中 qB 的标签或分类就不参与任何自动删种（等宽保种目录用）
    keep_tags: str = ""
    # 删种时间窗，格式同 work_time（"8-22" / "20-23,0-6"），留空=全天都可以删。
    # 只限制「条件类」删种（做种时长/分享率/黑车/慢车/添加超时/低速），
    # 免费到期、促销失效这类止损规则不受它约束，否则会白烧下载量。
    delete_window: str = ""

    # 黑车：下载速度高、上传却极低——占着下载位和带宽，几乎不产上传
    black_car_enabled: bool = False
    black_car_dl_speed: float = Field(default=5.0, ge=0, le=1024)   # 下载速度高于（MiB/s）
    black_car_up_speed: float = Field(default=0.5, ge=0, le=1024)   # 上传速度低于（MiB/s）
    black_car_minutes: int = Field(default=10, ge=0, le=1440)       # 两个条件同时持续多久

    # 慢车：下载和上传都低——既下不完也传不出去，纯占位（比单看下载速度更准，抖动不会误删）
    slow_car_enabled: bool = False
    slow_car_dl_speed: float = Field(default=0.5, ge=0, le=1024)
    slow_car_up_speed: float = Field(default=0.2, ge=0, le=1024)
    slow_car_minutes: int = Field(default=5, ge=0, le=1440)

    # 添加超时：加入下载器超过 N 小时仍未下完就删（不看状态，卡住的种也回收）；0 关闭
    add_timeout_hours: float = Field(default=0, ge=0, le=720)

    # 分享率口径：download = 上传/下载（默认）；size = 上传/种子体积（贴近站点保种考核）
    ratio_mode: str = "download"

    # ---- 抓种闸门（1.3.6）----
    # 最长休眠：上次成功抓种已经超过 N 分钟，本轮抓到的种子全部丢弃，只更新时间戳。
    # 防断网/站点挂了几小时后恢复，一次涌入几十个种子把下载位挤爆。0 关闭。
    fetch_max_sleep_minutes: int = Field(default=0, ge=0, le=1440)
    # 每小时最多往下载器加 N 个种（时间维度限速，站点风控视角比并发位更安全）；0 关闭
    max_add_per_hour: int = Field(default=0, ge=0, le=1000)

    # ---- 抢种闸门（1.3.6）----
    # 新种加种后自动汇报：qB 里新种的 peer 名单是冷的，前几分钟每分钟 reannounce 一次能更快抢到下游
    auto_reannounce: bool = True
    reannounce_minutes: int = Field(default=5, ge=0, le=60)
    # 下载器全局速度闸：当前下载/上传速度高于阈值就本轮不加种（0 关闭），盒子被限速时最有用
    max_global_dl_speed: float = Field(default=0, ge=0, le=10240)
    max_global_up_speed: float = Field(default=0, ge=0, le=10240)

    # 选种增强（留空不启用）
    include: str = ""   # 标题/描述必须匹配的正则
    exclude: str = ""   # 标题/描述命中就跳过
    size: str = "1-100"  # 体积范围（GiB）："100" 表示不超过 100 GiB，"10-80" 表示这个区间
    seeder: str = "20"   # 做种人数范围："30" 表示不超过 30，"10-50" 表示这个区间
    pubtime: str = "60"  # 发布时间范围（分钟）："60" 表示 60 分钟内，"10-120" 表示这个区间

    # 下载失败退避（分钟）：加种失败的候选在这段时间内不再重试，避免反复消耗站点下载额度
    fail_backoff_minutes: int = Field(default=1440, ge=0)

    # 本工具在 qBittorrent 里使用的分类名（留空用默认 ptbrush）
    qb_category: str = "ptbrush"

    # 删种与种子状态检查的独立周期（分钟），与刷流周期分开
    # 出厂默认 5 分钟：比刷流间隔（10 分钟）更勤，下不动/等待的种子能更快腾出并发位
    check_interval: int = Field(default=5, ge=1, le=1440)

    @model_validator(mode="before")
    @classmethod
    def _coerce_int_str(cls, data):
        """手改 config.toml 写成 `brush_interval = "10"`（带引号）时，别让整份配置加载失败。"""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        for key in _BRUSH_CLAMPS:
            if key in data:
                data[key] = _int_str_to_int(data[key])
        return data

    @model_validator(mode="after")
    def _clamp_numeric_bounds(self):
        """把几个「没写边界就会改变行为」的数值夹回合法区间，并解释原因（详见 _BRUSH_CLAMPS）。"""
        for key, (low, high, label, unit) in _BRUSH_CLAMPS.items():
            raw = getattr(self, key, None)
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            fixed = max(low, min(high, value))
            if fixed == value:
                continue
            object.__setattr__(self, key, fixed)
            msg = f"「{label}」填了 {value}{unit}，超出 {low}~{high}{unit} 的合法范围，按 {fixed}{unit} 执行"
            if key not in _BRUSH_CLAMP_WARNED:
                _BRUSH_CLAMP_WARNED.add(key)
                logger.warning(msg)
        mode = str(getattr(self, "ratio_mode", "download") or "download").strip().lower()
        if mode not in ("download", "size"):
            object.__setattr__(self, "ratio_mode", "download")
            if "ratio_mode" not in _BRUSH_CLAMP_WARNED:
                _BRUSH_CLAMP_WARNED.add("ratio_mode")
                logger.warning(
                    f"「分享率口径」填了 {mode!r}（只认 download = 上传/下载、size = 上传/种子体积），按 download 执行"
                )
        return self

    @model_validator(mode="after")
    def _warn_slow_delete_order(self):
        """「死种先删、再让位」靠 slow_delete_minutes < download_cycle 保证。

        反过来的话（比如把删种分钟数改成 30、判定窗口还是 20 分钟），一颗死种会先被
        「低速不占位」放行、下载位被下一颗顶上，删种却要再过 10 分钟才轮到它 ——
        下载位短暂超发，盘和带宽都白占。这是配置组合问题，不夹用户的值，只提醒。
        """
        try:
            slow_min = int(getattr(self, "slow_delete_minutes", 0) or 0)
            window_min = int(getattr(self, "download_cycle", 1200) or 0) / 60
        except (TypeError, ValueError):
            return self
        if slow_min > 0 and window_min > 0 and slow_min > window_min:
            key = f"slow_order:{slow_min}:{window_min:g}"
            if key not in _BRUSH_CLAMP_WARNED:
                _BRUSH_CLAMP_WARNED.add(key)
                logger.warning(
                    f"「低速下载持续就删」填了 {slow_min} 分钟，比「低速判定窗口」{window_min:g} 分钟还长："
                    f"死种会先被算作「不占下载位」、之后才被删，下载位可能短暂超发；"
                    f"把删种分钟数改到 {window_min:g} 分钟以内即可恢复「先删再让位」"
                )
        return self

    @field_validator("qb_category", mode="before")
    def validate_qb_category(cls, v):
        """分类名留空/只有空格 → 回落 ptbrush（和配置说明、接口返回、前端保存一致）。

        以前只有接口层和前端做过兜底，模型和运行时没有：手改 config.toml 写
        `qb_category = ""`、或套用一个存过空值的自定义套餐，运行时拿到的就是空串。
        qB 的 /torrents/info?category= 空串不是「不过滤」，而是筛「未分类」——线上实测
        空串返回 0 颗、ptbrush 有 376 颗。于是 `QBittorrent.torrents` 全空：
        并发位判断永远觉得没人下载（一轮轮往下载器里塞种子）、删种规则没有候选、
        站点体积配额统计归零、H&R 保留与复核也看不到种子。模型层统一收口。
        """
        name = str(v or "").strip()
        return name or "ptbrush"

    @field_validator("promotions", mode="before")
    def validate_promotions(cls, v):
        """促销类型在模型层就摊平：手改 config.toml 写成 `promotions = "free"`
        （或者 `"free,2x"`）时，先按分隔符切开再归一，而不是让 pydantic 的
        List[str] 直接报「Input should be a valid list」把整份配置带崩。
        """
        normalized = normalize_promotions(v)
        if not normalized:
            raise ValueError(
                "promotions 至少要选一种促销类型，可填："
                + "、".join(sorted(VALID_PROMOTIONS))
            )
        return normalized
    
    @field_validator('min_disk_space')
    def validate_min_disk_space(cls, v):
        """最小剩余空间解析不了时回落出厂默认（100 GiB），而不是让整份配置加载失败。

        这是一条「读盘路径」的容错：手改 config.toml 写成 `min_disk_space = "50 G B"`
        或漏了单位，`parse_size` 抛 ValueError，以前会直接把 PTBrushConfig() 打穿——
        所有接口 500、配置页打不开、定时任务也读不到配置，用户只能进容器改文件。
        写入口（web.config_schemas.BrushInput 的 SizeWithUnit）仍然是严格校验，
        界面提交错字照样拿到 400 和提示；这里只负责「已经存进盘里的脏值别把服务弄挂」。
        回落默认值而不是 0：0 等于关掉磁盘下限，盘写满照刷更糟。
        """
        try:
            return parse_size(v)
        except ValueError as e:
            if "min_disk_space" not in _BRUSH_CLAMP_WARNED:
                _BRUSH_CLAMP_WARNED.add("min_disk_space")
                logger.warning(
                    f"「最小剩余空间」= {v!r} 解析不了（{e}）：按出厂默认 100 GiB 处理，"
                    f"config.toml 未改动；请在配置页把它改成 20G / 100GiB 这样的写法"
                )
            return 100 * 1024 * 1024 * 1024

    @field_validator('work_time')
    def validate_work_time(cls, v):
        try:
            parse_time_ranges(v)
            return v
        except ValueError as e:
            raise ValueError(f"Invalid work_time value: {e}")

    @field_validator('max_downloading_torrents')
    def validate_max_downloading_torrents(cls, v):
        """下载位上限必须 ≥ 1。

        界面上是 1~100 的数字框，但手改 config.toml 写 0 或负数时，选种侧
        `uncompleted_count >= 上限` 恒成立，等于「永远不加种」，日志里只有一句
        「下载位已满」，看起来像 qB 卡住了。这里按 1 兜底，跟 brush_interval 一样
        走「拦住离谱值」而不是「让整份配置加载失败」（配置加载失败会直接起不来）。
        """
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise ValueError("max_downloading_torrents 必须是整数")
        return max(1, n)

    @field_validator('brush_interval')
    def validate_brush_interval(cls, v):
        """刷流间隔的下限是 5 分钟：填更小的值直接按 5 处理，避免把下载器打爆。"""
        try:
            minutes = int(v)
        except (TypeError, ValueError):
            raise ValueError("brush_interval 必须是整数分钟数")
        return max(5, minutes)

    @field_validator('check_interval', mode="before")
    def validate_check_interval(cls, v):
        """删种/状态检查周期夹到 1~1440 分钟。

        这条以前只靠 Field(ge=1, le=1440)：手改 config.toml 写 `check_interval = 0`
        （想「关掉」检查）或写个 2000，pydantic 校验直接抛错，整份配置起不来 ——
        服务不启动、所有接口 500、配置页也打不开，用户只能进容器改文件。
        和 brush_interval / max_downloading_torrents 一样改成「夹到边界」。
        """
        try:
            minutes = int(v)
        except (TypeError, ValueError):
            raise ValueError("check_interval 必须是整数分钟数")
        return min(1440, max(1, minutes))

    @field_validator('target_sites', mode="before")
    def validate_target_sites(cls, v):
        """参与刷流的站点名单：手写字符串也认。

        `target_sites` 是 `List[str]`，TOML 里写成 `target_sites = "a.com, b.com"`
        会让 pydantic 报「Input should be a valid list」，整份配置加载失败。
        这里按逗号/顿号/空白切开；空串/空列表都归一成 `[]`（= 全部站点参与），
        与界面「一个都不刷」用 `target_none` 表达的既有语义一致。
        """
        if v is None:
            return []
        if isinstance(v, str):
            return [x for x in _PROMOTIONS_SPLIT_RE.split(v) if x]
        if isinstance(v, (list, tuple, set)):
            return [str(x).strip() for x in v if str(x).strip()]
        return v

    @field_validator('delete_window')
    def validate_delete_window(cls, v):
        """删种时间窗和 work_time 同一套语法，写错直接报错，别静默当成全天。"""
        try:
            parse_time_ranges(v or "")
            return v or ""
        except ValueError as e:
            raise ValueError(f"Invalid delete_window value: {e}")

    @field_validator('ratio_mode')
    def validate_ratio_mode(cls, v):
        mode = str(v or "download").strip().lower()
        return mode if mode in ("download", "size") else "download"

    @field_validator("size", "seeder", "pubtime")
    def validate_number_range(cls, v):
        """单值或区间必须形如 10 或 10-80，空值表示不启用。

        区间写反（80-10）时自动对调成 10-80：以前这种值能存进配置，
        然后选种侧 `parts[0] <= x <= parts[1]` 永远不成立，整站种子被静默全部过滤，
        表面上像是「不抓种了」，实际是区间反了。
        """
        if v is None:
            return ""
        v = str(v).strip()
        if not v:
            return ""
        if not re.fullmatch(r"\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?", v):
            raise ValueError("请输入数字或数字范围，例如 10 或 10-80")
        if "-" in v:
            low, high = v.split("-", 1)
            if float(low) > float(high):
                v = f"{high}-{low}"
        # 单值填 0 等于「上限 0」：以前能存进配置，选种侧会因此把整站种子全部筛掉，
        # 表面上像「不抓种了」。0 在这里统一归成空值（= 不限制），和界面文案一致。
        if float(v.split("-", 1)[0]) <= 0 and float(v.split("-")[-1]) <= 0:
            return ""
        return v

    @field_validator("include", "exclude")
    def validate_regex(cls, v):
        """提前把正则编译一遍，配置写错了保存时就报，不用等到跑任务。"""
        if v:
            try:
                re.compile(v)
            except re.error as e:
                raise ValueError(f"正则表达式无效：{e}")
        return v or ""

    def is_work_time(self) -> bool:
        """Check if current time is in work time ranges"""
        if not self.work_time:
            return True
            
        now = datetime.datetime.now().time()
        ranges = parse_time_ranges(self.work_time)
        return any(start <= now <= end for start, end in ranges)


# CookieCloud 自动同步的触发条件（可多选，任一命中就同步）
COOKIECLOUD_TRIGGERS = ("always", "changed", "failed", "missing")


class CookieCloudConfig(BaseModel):
    # CookieCloud 服务器地址（自建或公共）。留空则用公共的 https://ccc.youcl.com
    server: str = ""
    # CookieCloud 的 UUID（浏览器插件里能看到）
    uuid: str = ""
    # CookieCloud 的密码，只在本机解密用
    password: str = ""
    # 自动同步开关：关掉后只保留手动「同步到站点」
    auto_sync: bool = False
    # 检查间隔（分钟）：每这么久去 CookieCloud 拉一次数据、判断要不要写回站点
    sync_interval: int = 60
    # 自动触发条件，任一命中即同步：
    #   always  = 到点就同步（忽略其它条件）
    #   changed = CookieCloud 里的 cookie 内容有变化
    #   failed  = 有站点的 Cookie 已失效（最近一次抓取提示 Cookie 失效）
    #   missing = 有站点没填 Cookie，而 CookieCloud 里正好有这个站的登录态
    sync_triggers: List[str] = ["changed", "failed"]

    @field_validator("sync_interval")
    @classmethod
    def _check_sync_interval(cls, value):
        try:
            value = int(value)
        except (TypeError, ValueError):
            return 60
        return max(5, min(1440, value))

    @field_validator("sync_triggers", mode="before")
    @classmethod
    def _check_sync_triggers(cls, value):
        if isinstance(value, str):
            value = [value]
        items = [str(v).strip() for v in (value or []) if str(v).strip()]
        keep: List[str] = []
        for item in items:
            if item in COOKIECLOUD_TRIGGERS and item not in keep:
                keep.append(item)
        # 全空等于永不触发，退回默认条件，免得开关打开了却什么都不做
        return keep or ["changed", "failed"]


class WebConfig(BaseModel):
    # Web 端登录密码；为空时不要求登录（保留对老用户的兼容性）
    password: str = ""
    # Flask session 签名 key；为空时启动会自动生成并写回 toml
    secret_key: str = ""


class UpdateConfig(BaseModel):
    # 安装包下载节点：cf = Cloudflare，cn = 国内节点，ov = 海外节点。
    # 只管「下到哪个节点」，更新清单始终三个节点自动挑最快的。
    download_node: str = "cf"


class TrackerMapConfig(BaseModel):
    """
    下载器页的「Tracker 域名映射规则」。

    规则文本每行一条：tracker 域名 -> 映射域名（也支持 → / : / 空格 分隔），
    # 开头与空行忽略。映射目标必须是「站点管理」里已有的域名才生效，
    命中后 qB 里该 tracker 的种子会打上对应站点的站点标签。
    """
    # 原始规则文本，原样保存，便于在页面上继续编辑
    rules: str = ""


# ---------------------------------------------------------------------------
# 消息通知
#
# 参考 MoviePilot 的通知设计，只保留对刷流工具有用的部分：
#   1. 事件分类：每一类事件单独开关，渠道可以只订自己关心的那几类；
#   2. 渠道可插拔：类型决定参数字段（见 NOTIFY_CHANNEL_META），加渠道不用改调度；
#   3. 结构化消息：标题 + 字段 + 段落，各渠道按自己的能力渲染成文本/markdown；
#   4. 合并窗口：加种、删种这种高频事件按窗口合并成一条，避免刷屏；
#   5. 限流与静默时段：每小时最多发几条、夜里不发。
# ---------------------------------------------------------------------------

# 事件定义。default=True 表示「渠道没勾任何事件」时默认就收这一类。
NOTIFY_EVENTS = [
    {
        "value": "brush_add",
        "label": "加种成功",
        "default": True,
        "desc": "刷流任务往下载器新加了种子，一轮合并成一条（含每颗名字、站点、体积）",
    },
    {
        "value": "brush_blocked",
        "label": "刷流被挡",
        "default": True,
        "desc": "下载位已满、磁盘余量不足、站点配额到顶、速度闸触发等，本轮一颗没加",
    },
    {
        "value": "delete",
        "label": "自动删种",
        "default": True,
        "desc": "做种时长/分享率/慢车黑车/免费到期/Tracker 报错等自动删种，按原因汇总",
    },
    {
        "value": "hr",
        "label": "H&R 保护",
        "default": True,
        "desc": "站点确认是 H&R 种子而保留不删，或 H&R 复核发现站点判种失败",
    },
    {
        "value": "site_error",
        "label": "站点异常",
        "default": True,
        "desc": "站点抓种失败、账号数据抓取失败、Cookie 失效，附失败原因；同一批站点 6 小时内只提醒一次",
    },
    {
        "value": "system",
        "label": "系统事件",
        "default": False,
        "desc": "程序启动/升级后重启、后台定时任务异常退出（同一任务 1 小时内只提醒一次）",
    },
    {
        "value": "daily",
        "label": "每日汇总",
        "default": False,
        "desc": "每天 09:05 按站点分别推送当日（0 点起）的加种、删种与当日上传量，一个站点一条",
    },
]

NOTIFY_EVENT_VALUES = [item["value"] for item in NOTIFY_EVENTS]
NOTIFY_EVENT_LABELS = {item["value"]: item["label"] for item in NOTIFY_EVENTS}
# 渠道没勾事件时的默认订阅集合：只收「出事了/有动作」的，系统与每日汇总默认不发
DEFAULT_NOTIFY_EVENTS = [item["value"] for item in NOTIFY_EVENTS if item["default"]]
# 这几类事件天生高频，必须走合并窗口；其余（系统、站点异常、每日汇总）立即发
MERGE_WINDOW_EVENTS = ["brush_add", "brush_blocked", "delete", "hr"]

# 渠道定义：type -> 展示名 + 参数字段。前端按这份元数据动态生成表单，
# 新增一个渠道只要在这里加一项、在 notify/channels.py 里加一个 sender。
# 只保留三家用得上的：企业微信（应用 / 群机器人）、Telegram、飞书。
NOTIFY_CHANNEL_META = [
    {
        "value": "wecom_app",
        "label": "企业微信应用",
        "desc": "自建应用消息（管理后台 → 应用管理 → 自建）：用 corpid + secret 换 token 后推给指定成员，不依赖群；需要把出口公网 IP 加进「企业可信IP」",
        "fields": [
            {"key": "corpid", "label": "企业 ID（corpid）", "placeholder": "管理后台 → 我的企业 → 企业信息里的企业 ID", "required": True},
            {"key": "secret", "label": "应用 Secret", "placeholder": "自建应用的 Secret，别填成通讯录同步的", "secret": True, "required": True},
            {"key": "agentid", "label": "应用 AgentId", "placeholder": "纯数字，例如 1000002", "required": True},
            {"key": "touser", "label": "接收成员（可选）", "placeholder": "留空 = 全员 @all；多个用 | 分隔"},
            {"key": "api_url", "label": "API 地址（可选）", "placeholder": "默认 https://qyapi.weixin.qq.com", "wide": True},
        ],
    },
    {
        "value": "wechat",
        "label": "企业微信群机器人",
        "desc": "群机器人 Webhook，markdown 消息；需要在企业微信客户端里创建群机器人后取地址",
        "fields": [
            {"key": "webhook", "label": "Webhook 地址", "placeholder": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...", "secret": True, "required": True, "wide": True},
        ],
    },
    {
        "value": "telegram",
        "label": "Telegram",
        "desc": "Bot 直接发消息，支持话题群组",
        "fields": [
            {"key": "bot_token", "label": "Bot Token", "placeholder": "123456789:AA...", "secret": True, "required": True},
            {"key": "chat_id", "label": "Chat ID", "placeholder": "-1001234567890 或 @频道名", "required": True},
            {"key": "topic_id", "label": "话题 ID（可选）", "placeholder": "超级群的话题 ID，留空发到主频道"},
            {"key": "api_url", "label": "API 地址（可选）", "placeholder": "https://api.telegram.org", "wide": True},
        ],
    },
    {
        "value": "feishu",
        "label": "飞书机器人",
        "desc": "自定义机器人 Webhook，支持签名校验",
        "fields": [
            {"key": "webhook", "label": "Webhook 地址", "placeholder": "https://open.feishu.cn/open-apis/bot/v2/hook/...", "secret": True, "required": True, "wide": True},
            {"key": "secret", "label": "签名密钥（可选）", "placeholder": "开了签名校验才需要填", "secret": True},
        ],
    },
]

NOTIFY_CHANNEL_TYPES = {item["value"]: item for item in NOTIFY_CHANNEL_META}


class NotifyChannelConfig(BaseModel):
    """一个通知渠道实例。

    type 决定参数集合（见 NOTIFY_CHANNEL_META），params 原样落盘：
    内网自用工具，凭据和站点 Cookie 一样明文保存，不做加密。
    """

    # 前端用的稳定标识：改名/调顺序都不影响它，删渠道按它匹配
    id: str = ""
    type: str = ""
    name: str = ""
    enabled: bool = True
    # 订阅的事件；留空 = 默认集合（DEFAULT_NOTIFY_EVENTS，不含系统与每日汇总）
    events: List[str] = []
    params: Dict[str, str] = {}

    @field_validator("type")
    @classmethod
    def _check_type(cls, value):
        key = (value or "").strip().lower()
        if key and key not in NOTIFY_CHANNEL_TYPES:
            raise ValueError(f"不支持的通知渠道类型：{value}")
        return key

    @field_validator("events", mode="before")
    @classmethod
    def _check_events(cls, value):
        if isinstance(value, str):
            value = [value]
        keep: List[str] = []
        for raw in value or []:
            key = str(raw).strip().lower()
            if key in NOTIFY_EVENT_VALUES and key not in keep:
                keep.append(key)
        return keep

    @field_validator("params", mode="before")
    @classmethod
    def _check_params(cls, value):
        out: Dict[str, str] = {}
        for k, v in (value or {}).items():
            # TOML 里手写的数字/布尔也统一按字符串处理，sender 里再做类型转换
            out[str(k)] = "" if v is None else str(v)
        return out

    @model_validator(mode="after")
    def _prune_params(self):
        """只留这个渠道类型声明过的参数。

        不然换个类型（例如从 SMTP 换成 Webhook）时，上一个渠道的账号密码会一直
        跟着这条记录走：看不见、发不出去，但会跟着配置和备份到处复制。
        """
        meta = NOTIFY_CHANNEL_TYPES.get(self.type or "")
        allowed = {f["key"] for f in (meta or {}).get("fields") or []}
        if allowed and self.params:
            dropped = [k for k in self.params if k not in allowed]
            if dropped:
                self.params = {k: v for k, v in self.params.items() if k in allowed}
        return self

    def accepts(self, event: str) -> bool:
        """这个渠道要不要收该事件。events 留空 = 收默认集合。"""
        pool = self.events or DEFAULT_NOTIFY_EVENTS
        return event in pool


class NotifyConfig(BaseModel):
    """[notify] 段：总开关、渠道列表、合并窗口、限流与静默时段。"""

    enabled: bool = False
    channels: List[NotifyChannelConfig] = []
    # 合并窗口（分钟）：同一类高频事件在窗口内合并成一条；0 = 不合并
    merge_window_minutes: int = Field(default=5, ge=0, le=120)
    # 每小时最多发几条；0 = 不限制。超过的直接丢弃并记进发送历史
    max_per_hour: int = Field(default=30, ge=0, le=500)
    # 静默时段："23:30-07:30"（支持跨零点），空 = 全天可发
    quiet_hours: str = ""

    @model_validator(mode="before")
    @classmethod
    def _drop_unknown_channels(cls, value):
        """丢掉老配置里已经不再支持的渠道类型。

        渠道收敛到企业微信 / Telegram / 飞书三家后，旧 config.toml 里若还留着
        bark、smtp 之类的条目，直接校验会整体报错、连累整个配置读不出来，
        所以这里先按类型白名单过滤掉，剩下的正常校验。
        """
        if not isinstance(value, dict):
            return value
        rows = value.get("channels")
        if not isinstance(rows, list):
            return value
        kept = []
        for item in rows:
            if isinstance(item, dict):
                if str(item.get("type") or "").strip().lower() not in NOTIFY_CHANNEL_TYPES:
                    continue
            kept.append(item)
        out = dict(value)
        out["channels"] = kept
        return out

    @field_validator("quiet_hours")
    @classmethod
    def _check_quiet_hours(cls, value):
        text = (value or "").strip()
        if not text:
            return ""
        hit = re.fullmatch(r"(\d{1,2}):(\d{1,2})\s*-\s*(\d{1,2}):(\d{1,2})", text)
        if not hit:
            raise ValueError("静默时段格式应为 23:00-07:30")
        h1, m1, h2, m2 = (int(x) for x in hit.groups())
        if not (0 <= h1 <= 23 and 0 <= h2 <= 23 and 0 <= m1 <= 59 and 0 <= m2 <= 59):
            raise ValueError("静默时段的小时或分钟不合法")
        return f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}"

    def quiet_now(self, now: datetime.datetime = None) -> bool:
        """当前是否落在静默时段内（支持 23:00-07:00 这种跨零点写法）。"""
        if not self.quiet_hours:
            return False
        try:
            start_text, end_text = self.quiet_hours.split("-", 1)
            sh, sm = (int(x) for x in start_text.split(":"))
            eh, em = (int(x) for x in end_text.split(":"))
        except Exception:  # noqa: BLE001
            return False
        moment = now or datetime.datetime.now()
        cur = moment.hour * 60 + moment.minute
        start = sh * 60 + sm
        end = eh * 60 + em
        if start == end:
            return False
        if start < end:
            return start <= cur < end
        # 跨零点：22:00-07:00 → [22:00, 24:00) ∪ [00:00, 07:00)
        return cur >= start or cur < end


class ProxyConfig(BaseModel):
    """全局代理：站点里的「使用代理」开关打开后都走这一套。"""
    enabled: bool = False
    # http / https / socks5 / socks5h；socks5h 表示 DNS 也交给代理解析
    type: str = "http"
    host: str = ""
    port: int = Field(default=0, ge=0, le=65535)
    username: str = ""
    password: str = ""


class _LenientTomlSource(TomlConfigSettingsSource):
    """读盘专用：站点级 options.promotions 认不出时丢掉这一项，而不是让整份配置加载失败。

    SiteModel 的校验器对「站点写了 promotions、但一个合法值都认不出」是抛 ValueError 的，
    这在**写入口**（validate_config_dict / 站点编辑接口）是对的：用户提交非法值要拿到 400
    和可选值提示。但同一个校验器也跑在**读盘**路径上：手改 config.toml 写了
    `promotions = "免费种"` 这类错字，PTBrushConfig() 直接抛 ValidationError，
    于是每个接口、每个定时任务都读不出配置——界面打不开，也就没有地方能把这个错字改回来。

    这里只处理读盘：认不出的促销项删掉（语义等同「没填」→ 跟随全局刷流配置），
    记一条告警说明是哪个站、写的什么。空值（None / 空串 / 空列表）不归这里管，
    它是「没填」的合法写法（跟随全局由 TorrentFetch 注入）。
    """

    _warned: set = set()

    def __call__(self) -> Dict[str, Any]:
        data = super().__call__()
        if not isinstance(data, dict):
            return data
        self._fix_brush_promotions(data)
        self._fix_site_promotions(data)
        return data

    def _fix_brush_promotions(self, data: Dict[str, Any]) -> None:
        """全局 [brush].promotions 认不出时回落出厂默认（free / free_2x），而不是让配置加载失败。

        出厂默认是「只挑免费种」，是这里最保守的选择：宁可少刷，也不会因为一个错字
        去下非免费种烧下载量。写入口（validate_config_dict）仍严格报错，界面能拿到提示。
        """
        brush = data.get("brush")
        if not isinstance(brush, dict) or "promotions" not in brush:
            return
        raw = brush.get("promotions")
        if normalize_promotions(raw):
            return
        brush["promotions"] = ["free", "free_2x"]
        key = ("[brush]", repr(raw)[:80])
        if key not in self._warned:
            self._warned.add(key)
            logger.warning(
                f"[brush] promotions = {raw!r} 认不出任何促销类型，已按出厂默认 "
                f"free / free_2x 处理（可用值：{'、'.join(sorted(VALID_PROMOTIONS))}）；"
                f"config.toml 未改动"
            )

    def _fix_site_promotions(self, data: Dict[str, Any]) -> None:
        self._fix_sites(data.get("sites"))

    def _fix_sites(self, sites) -> None:
        if not isinstance(sites, list):
            return
        for idx, site in enumerate(sites):
            if not isinstance(site, dict):
                continue
            options = site.get("options")
            if not isinstance(options, dict) or "promotions" not in options:
                continue
            raw = options.get("promotions")
            if raw is None:
                continue  # "没填"，交给下面的注入逻辑
            if isinstance(raw, str) and not raw.strip():
                continue  # 空串同样是没填
            if isinstance(raw, (list, tuple, set)) and not any(
                str(x).strip() for x in raw if x is not None
            ):
                continue  # 空列表 / 全是空白的列表同样是没填
            if normalize_promotions(raw):
                continue  # 认得出，交给 SiteModel 归一
            options.pop("promotions", None)
            site_name = str(site.get("name") or f"第 {idx + 1} 个站点")
            key = (site_name, repr(raw)[:80])
            if key not in self._warned:
                self._warned.add(key)
                logger.warning(
                    f"站点 {site_name} 的 options.promotions = {raw!r} 认不出任何促销类型，"
                    f"已忽略该项、按跟随全局刷流配置处理（可用值："
                    f"{'、'.join(sorted(VALID_PROMOTIONS))}）；config.toml 未改动"
                )


class PTBrushConfig(BaseSettings):
    # 多下载器：[[downloaders]] 数组，每项带 alias 别名；站点按别名绑定
    downloaders: Optional[List[QBConfig]] = []
    # 老配置兼容：单个 [downloader] 段，读取时自动当作 alias="默认" 的那一条
    downloader: Optional[QBConfig] = None
    sites: Optional[List[SiteModel]] = []
    brush: Optional[BrushConfig] = BrushConfig()
    web: Optional[WebConfig] = WebConfig()
    proxy: Optional[ProxyConfig] = ProxyConfig()
    cookiecloud: Optional[CookieCloudConfig] = CookieCloudConfig()
    update: Optional[UpdateConfig] = UpdateConfig()
    # 消息通知（TOML 段 [notify] 与 [[notify.channels]]）
    notify: Optional[NotifyConfig] = NotifyConfig()
    # 下载器页的自定义 tracker 映射规则（TOML 段 [tracker_map]）
    tracker_map: Optional[TrackerMapConfig] = TrackerMapConfig()

    # extra="ignore"：旧 config.toml / 旧备份里已经被删掉的历史键（如 seed_size、delete_size_range）
    # 不报错、直接忽略，保证升级时老配置能直接加载。
    model_config = SettingsConfigDict(toml_file=str(CONFIG_FILE_PATH), extra="ignore")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: Type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> Tuple[PydanticBaseSettingsSource, ...]:
        return (_LenientTomlSource(settings_cls, toml_file=str(CONFIG_FILE_PATH)),)

    @classmethod
    def init_config(cls):
        if not CONFIG_FILE_PATH.exists():
            # 打包后 config.example.toml 在只读资源目录里，开发态就在 config/ 下
            example_config_path = bundle_dir() / "config" / "config.example.toml"
            if not example_config_path.exists():
                example_config_path = Path(__file__).parent / "config.example.toml"
            CONFIG_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(example_config_path, CONFIG_FILE_PATH)
            logger.info(
                f"配置文件不存在已为您创建新的配置文件：{CONFIG_FILE_PATH.absolute()}"
            )
            logger.info("请编辑配置文件添加站点信息以及下载器信息后，开始刷流~")
        else:
            logger.info(
                f"配置文件已存在：{CONFIG_FILE_PATH.absolute()}，跳过初始化配置文件"
            )



    def downloader_list(self) -> List[QBConfig]:
        """
        归一化后的下载器列表。

        - 优先用 [[downloaders]] 数组；
        - 数组为空时回退老的单个 [downloader] 段（当作一条 alias="默认"）；
        - 别名去重：空别名或重名自动补成「下载器N」，保证站点里存的别名能稳定匹配。
        """
        items = [d for d in (self.downloaders or []) if d is not None and (d.url or "").strip()]
        if not items:
            single = self.downloader
            if single is not None and (single.url or "").strip():
                single.alias = (single.alias or "").strip() or "默认"
                return [single]
            return []

        used: set = set()
        for idx, dl in enumerate(items, 1):
            alias = (dl.alias or "").strip()
            if not alias:
                alias = f"下载器{idx}"
            base, n = alias, 2
            while alias in used:
                alias = f"{base}-{n}"
                n += 1
            dl.alias = alias
            used.add(alias)
        return items

    def downloader_named(self, alias: str = "") -> Optional[QBConfig]:
        """按别名取下载器；别名没填或匹配不到时退回列表第一个（即「主下载器」）。"""
        items = self.downloader_list()
        if not items:
            return None
        key = (alias or "").strip()
        if key:
            for dl in items:
                if (dl.alias or "").strip() == key:
                    return dl
        return items[0]

    def tracker_rules(self) -> Dict[str, str]:
        """解析后的自定义 tracker 映射规则；没配或解析不出时返回空 dict。"""
        try:
            return parse_tracker_map((self.tracker_map.rules if self.tracker_map else "") or "")
        except Exception:
            return {}


class _DictOnlyConfig(PTBrushConfig):
    """只吃入参、不读 config.toml 的同款配置模型（校验专用）。

    PTBrushConfig 是 BaseSettings，settings_customise_sources 只保留了 toml 源，
    于是 `PTBrushConfig.model_validate(某个字典)` 会把字典丢掉、转身去校验磁盘上那份文件。
    各写入接口（保存配置 / 还原备份 / 改通知 / 站点 / 安全项）原先都靠这一句做「落盘前把关」，
    实际上一次都没校验到要写的内容：填个非法的体积范围也能写进 toml，下次启动
    PTBrushConfig() 解析失败，程序直接起不来。这里把源换成入参，校验的才是真正要落盘的东西。
    """

    # 只吃入参：这里不带 toml_file，免得 pydantic-settings 每次都告警「toml_file 会被忽略」
    model_config = SettingsConfigDict(extra="ignore")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: Type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> Tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)


def validate_config_dict(raw: Dict[str, Any]) -> PTBrushConfig:
    """按传入的整套配置字典做完整校验（不读、不写 config.toml）。

    校验失败抛 pydantic.ValidationError，调用方按需要转成 400。
    """
    with warnings.catch_warnings():
        # 子类继承来的 model_config 里带着 toml_file，但源里没有 toml，
        # pydantic-settings 会用一次 UserWarning 提醒；这里是刻意的，静掉即可
        warnings.filterwarnings("ignore", message=r"Config key `toml_file`", category=UserWarning)
        return _DictOnlyConfig.model_validate(raw or {})


if __name__ == "__main__":
    e = PTBrushConfig()
    e.brush.is_work_time()
# PTBrushConfig.init_config()
# print(PTBrushConfig().model_dump_json())
