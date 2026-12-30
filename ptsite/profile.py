"""站点账号概览：用户名、上传量、下载量、分享率、做种数，以及站点图标。

只给界面展示用，不参与刷流决策。每个站点的请求有缓存（默认 5 分钟），
避免界面每次刷新都去打站点。

抓到的结果会落库（按 domain 键）：每抓一次存一条快照、累加一次健康统计，
favicon 转 base64 存起来，站点临时打不开时卡片照样有图标。
"""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

import requests
import urllib3
from loguru import logger

from config.config import SiteModel, build_proxy_url, site_domain_of, site_key
from ptsite import store as site_store
from ptsite.throttle import (
    MAX_WAIT,
    SiteRateLimited,
    acquire as acquire_slot,
    cooldown_left,
    defer as defer_site,
    parse_cooldown,
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# ---- 账号信息解析：同一份数据在各站的模板里长得完全不一样，逐项多模式匹配 ----
# 实测到的几类结构：
#   ① 标准 NexusPHP（家园/我堡/open.cd）：
#      <font class="color_ratio">分享率：</font> 9.610
#      <font class='color_uploaded'>上传量：</font> 99.312 TB
#      <img class="arrowup" alt="Torrents seeding" ... />277
#   ② 纯 label 文本（TTG / 朋友）：
#      分享率 : 8.207  上传量 : 36.150 TB  做种活动 : 251
#   ③ img alt 标签（憨憨）：<img alt="上传">&nbsp;53.453 TB、[分享率]:&nbsp;10.625
#   ④ 紧凑指标 + JSON（观众）：
#      site-userbar__compact-metric--uploaded ... <span>170.522 TB</span>
#      data-uploader-stats="[{&quot;label&quot;:&quot;上传量：&quot;,...
#   ⑤ 站点把用户名塞在 class='XXX_Name' 的链接里，有的站（海豚）只写 "名字 Member"
_SIZE = r"[0-9][0-9.,]*\s*[KMGTPE]?i?B"
_NUM = r"[0-9][0-9,]*"

_HTML_PATTERNS = {
    "uploaded": [
        r"class=[\"']color_uploaded[\"'][^>]*>[^<]*<\s*/\s*font\s*>[^0-9]{0,20}(" + _SIZE + r")",
        r"alt=[\"']上传[\"'][^>]*>(?:&nbsp;|\s)*(" + _SIZE + r")",
        r"compact-metric--uploaded[^>]*>[^0-9]{0,60}(" + _SIZE + r")",
    ],
    "downloaded": [
        r"class=[\"']color_downloaded[\"'][^>]*>[^<]*<\s*/\s*font\s*>[^0-9]{0,20}(" + _SIZE + r")",
        r"alt=[\"']下载[\"'][^>]*>(?:&nbsp;|\s)*(" + _SIZE + r")",
        r"compact-metric--downloaded[^>]*>[^0-9]{0,60}(" + _SIZE + r")",
    ],
    "ratio": [
        # 憨憨这类方括号指标：先锁死 "[分享率]:" 这种明确写法，避免命中公告里的 "分享率大于1.05"
        r"\[分享率\][:：](?:&nbsp;|\s)*([0-9][0-9.,]*)",
        r"class=[\"']color_ratio[\"'][^>]*>[^<]*<\s*/\s*font\s*>[^0-9]{0,20}([0-9][0-9.,]*)",
        r"compact-metric--ratio[^>]*>[^0-9]{0,60}([0-9][0-9.,]*)",
    ],
    "seeding": [
        r"alt=[\"']做种数[\"'][^>]*>(?:&nbsp;|\s)*(" + _NUM + r")",
        r"Torrents seeding[^>]*>(?:&nbsp;|\s)*(" + _NUM + r")",
        r"alt=[\"']做种中[\"'][^>]*>[^0-9]{0,40}(" + _NUM + r")",
    ],
    "leeching": [
        r"alt=[\"']下载数[\"'][^>]*>(?:&nbsp;|\s)*(" + _NUM + r")",
        r"Torrents leeching[^>]*>(?:&nbsp;|\s)*(" + _NUM + r")",
        r"alt=[\"']下载中[\"'][^>]*>[^0-9]{0,40}(" + _NUM + r")",
    ],
}

_TEXT_PATTERNS = {
    "uploaded": [
        r"(?:上传量|上傳量)[^0-9]{0,2}[:：][^0-9]{0,8}(" + _SIZE + r")",
        r"(?:Uploaded)[^0-9]{0,2}[:：][^0-9]{0,8}(" + _SIZE + r")",
    ],
    "downloaded": [
        r"(?:下载量|下載量)[^0-9]{0,2}[:：][^0-9]{0,8}(" + _SIZE + r")",
        r"(?:Downloaded)[^0-9]{0,2}[:：][^0-9]{0,8}(" + _SIZE + r")",
    ],
    "ratio": [
        r"(?:分享率|分享比率)[^0-9]{0,4}[:：][^0-9]{0,4}([0-9][0-9.,]*)",
    ],
    # TTG：做种活动 :&nbsp; &nbsp; 251，中间的空白实体比较长
    "seeding": [
        r"(?:做种活动|做種活動)[^0-9]{0,30}(" + _NUM + r")",
        # 朋友：分享率/上传量 ... | 506 0 可连接
        r"(?:分享率|上传量)[^|]{0,240}\|\s*(" + _NUM + r")\s+" + _NUM,
        # M-Team：當前活動: 1 0（前一个做种数、后一个下载数）
        r"(?:當前活動|当前活动)[^0-9]{0,4}[:：][^0-9]{0,6}(" + _NUM + r")\s+" + _NUM,
    ],
    "leeching": [
        r"(?:下载中|下載中)[^0-9]{0,30}(" + _NUM + r")",
        r"(?:分享率|上传量)[^|]{0,240}\|\s*" + _NUM + r"\s+(" + _NUM + r")",
        r"(?:當前活動|当前活动)[^0-9]{0,4}[:：][^0-9]{0,6}" + _NUM + r"\s+(" + _NUM + r")",
    ],
}

# 观众这类模板把数据放在 JSON 属性里：label / value 成对出现
_PAIR_RE = re.compile(r'"label"\s*:\s*"([^"]{1,20})"\s*,\s*"value"\s*:\s*"([^"]{1,40})"')
# 用户名：绝大多数 NexusPHP 站是 userdetails.php 链接
_RE_USER_LINK = re.compile(
    r'userdetails\.php\?id=[0-9]+["\'&][^>]*>(?:\s|<[^>]+>)*([^<\n]{1,40})', re.I
)
# 也有的站是 class='UltimateUser_Name' / 'Rainbow_Name' 这种，不挂 userdetails
_RE_USER_CLASS = re.compile(
    r'class=["\'][A-Za-z0-9]+_Name["\'][^>]*>(?:\s|<[^>]+>)*([^<\n]{1,40})', re.I
)
# 海豚这类只写 "xinya585 Member"（无链接）
_RE_USER_MEMBER = re.compile(r"\s([A-Za-z0-9_.\-@]{2,24})\s+Member\b")
# 真正的用户等级写在用户名链接的 class 里：class='ExtremeUser_Name'、'NexusMaster_Name'、
# "UserClass_Name Elite_Name"、'Administrator_Name'（NexusPHP 站点都是这套写法）。
_RE_CLASS_LEVEL = re.compile(r"class\s*=\s*['\"]([^'\"]{0,120}?_Name)['\"]", re.I)
# 观众这类新模板把等级塞进头像的 data-uploader-badge="(教父)Nexus Master"
_RE_BADGE_LEVEL = re.compile(r"data-uploader-badge\s*=\s*[\"']([^\"']{1,60})[\"']", re.I)
# NexusPHP 等级 class 里常见的一层套壳，本身不是等级名
_LEVEL_CLASS_NOISE = {"userclass", "username"}
# 站点等级词表（NexusPHP / Gazelle 都用这套名字，中文站另有中文类名）。
# 只把「拆出来至少有一个词命中」的 class 当等级：观众的用户名链接挂的是
# class='Rainbow_Name'（彩虹头像环样式），它的等级只写在 data-uploader-badge 里。
_LEVEL_WORDS = {
    "nexusmaster": "Nexus Master",
    "extrememaster": "Extreme Master",
    "elitemaster": "Elite Master",
    "powermaster": "Power Master",
    "ultimatemaster": "Ultimate Master",
}
_LEVEL_KEYWORDS = {
    "user", "power", "elite", "crazy", "insane", "veteran", "extreme", "ultimate",
    "seeder", "retiree", "vip", "master", "nexus", "moderator", "administrator",
    "admin", "staff", "uploader", "donor", "legend", "member", "guru",
}
_RE_LEVEL = re.compile(
    r"(?i:等级|Level|用户等级)[^0-9A-Za-z]{0,6}"
    r"([0-9A-Za-z][0-9A-Za-z.]*(?:\s+[A-Z][0-9A-Za-z.]*){0,3})"
)


def _looks_like_level(value: str) -> bool:
    """判断抓到的「等级」到底是不是等级，而不是公告里带 level 的句子。

    海豚 index.php 顶上挂着一条公告：``the first time the site has launched the VIP
    level system.``，旧正则把后面的 ``system.`` 当成了用户等级，站点卡片上于是显示
    「等级：system.」——纯英文小写单词加句号，一眼就能看出是句子碎片。
    真实等级都是站点定义的名字（User / Power User / Elite / VIP / Lv.1 / 管理员…），
    不会是一个纯小写英文单词，也不会是纯数字（公告里的「2025-02-05」「按等级可建
    1–6 条」「可订阅 100–500 部」都是纯数字碎片），所以按这几条排除。
    """
    text = (value or "").strip()
    if not text or len(text) > 32:
        return False
    # 句子里被抓出来的碎片一定带句号：结尾的「system.」、句中带空格的「system. If」。
    # 等级名本身也可能带点（「Lv.1」「Lv.2」），所以只排这两种句子形状。
    if text.endswith(".") or re.search(r"\.\s", text):
        return False
    if re.fullmatch(r"[a-z]+", text):
        return False
    # 纯数字（年份、条数、配额）不是等级
    if re.fullmatch(r"[0-9,]+", text):
        return False
    return True


def _strip_tags(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def _decode_response(resp: requests.Response) -> str:
    """
    按字节判定页面编码。

    TTG 这类站点响应头不带 charset，requests 会退到 ISO-8859-1 解码，
    整页中文变乱码，所有中文关键词都匹配不到 —— 这是之前抓不到账号数据的根因之一。
    """
    raw = resp.content or b""
    ctype = (resp.headers.get("content-type") or "").lower()
    declared = re.search(r"charset=([\w\-]+)", ctype)
    if declared and declared.group(1).lower() not in ("iso-8859-1", "latin-1"):
        try:
            return raw.decode(declared.group(1))
        except (UnicodeDecodeError, LookupError):
            pass
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _first(patterns, text: str) -> str:
    for p in patterns:
        m = re.search(p, text, re.I)
        if m:
            return _clean(m.group(1))
    return ""


def _class_token_to_level(token: str) -> str:
    """把 class 里的等级标记还原成人能读的等级名。

    ``ExtremeUser`` → ``Extreme User``、``NexusMaster`` → ``Nexus Master``、
    ``Administrator`` → ``Administrator``、``VIP`` → ``VIP``；中文类名（憨憨的
    ``憨状可掬_Name``）原样返回。常见组合词查表，剩下的按大写字母切开。
    """
    token = str(token or "").strip()
    if not token:
        return ""
    if "-" in token or "_" in token:
        # 布局类名（torrent-uploader-wrap / site-userbar）不是等级，别拼成人话
        return ""
    known = _LEVEL_WORDS.get(token.lower())
    if known:
        return known
    if not token.isascii():
        # 中文站自定义等级（憨憨的「憨状可掬」之类）没有可切的词界，原样用
        return token
    parts = re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+", token)
    if not parts:
        return ""
    # 至少有一个词是等级词才算等级：Rainbow / Torrent / Default 这类样式名一律不算
    if not any(p.lower() in _LEVEL_KEYWORDS for p in parts):
        return ""
    return " ".join(parts)


def _level_from_markup(html: str) -> str:
    """从页面结构里取真实等级：先看用户名 class，再看新模板的 badge 属性。

    为什么不能只看正文里的「等级：xxx」：站点首页的公告/新闻里满是「等级」字样
    （「邀请等级下调至 Power User」「自定义规则按等级可建 1–6 条」「截止时间为
    2025-02-05」），正文正则抓到的是公告句子里的碎片，站点卡片上就显示成
    「2025」/「AI」/「RSS」/「Ban」。用户名旁边的 class 才是站点自己标账号等级的
    地方，稳定且唯一。
    """
    best = ""
    for attr in _RE_CLASS_LEVEL.findall(html):
        for raw in str(attr).split():
            # 只认真正以 _Name 结尾的那一段：观众的头像容器是
            # class="torrent-uploader-wrap site-userbar__name"，整串以 _name 结尾，
            # 但前一段 torrent-uploader-wrap 是布局类名，不是等级。
            if not raw.lower().endswith("_name"):
                continue
            token = raw[:-5]
            if not token or token.lower() in _LEVEL_CLASS_NOISE:
                continue
            # 转换不出人话（布局类名）就继续找下一个，别把结果占住导致 badge 被跳过
            name = _class_token_to_level(token)
            if name and not best:
                best = name
    if best:
        return best
    m = _RE_BADGE_LEVEL.search(html)
    if m:
        # "(教父)Nexus Master" → 去掉括号里的中文别名，只留站点定义的等级
        text = re.sub(r"^\s*[（(][^）)]{0,20}[）)]\s*", "", m.group(1)).strip()
        return _clean(text)
    return ""


def _parse_profile_html(html: str) -> Dict:
    """把页面里的账号信息解析出来；各模板都试一遍，取第一个命中的。"""
    txt = _strip_tags(html)

    # JSON 属性里的 label/value（观众）
    pairs = {}
    for label, value in _PAIR_RE.findall(html.replace("&quot;", '"')):
        pairs.setdefault(label.strip().rstrip("：:").strip(), value.strip())

    out: Dict[str, object] = {}
    for key in ("uploaded", "downloaded", "ratio", "seeding", "leeching"):
        out[key] = _first(_HTML_PATTERNS[key], html) or _first(_TEXT_PATTERNS[key], txt)

    if not out["uploaded"]:
        out["uploaded"] = pairs.get("上传量", "") or pairs.get("上傳量", "")
    if not out["downloaded"]:
        out["downloaded"] = pairs.get("下载量", "") or pairs.get("下載量", "")
    if not out["seeding"]:
        active = pairs.get("活跃", "") or pairs.get("活躍", "")
        m = re.search(r"↑\s*(" + _NUM + r")", active)
        out["seeding"] = m.group(1) if m else ""
    if not out["leeching"]:
        active = pairs.get("活跃", "") or pairs.get("活躍", "")
        m = re.search(r"↓\s*(" + _NUM + r")", active)
        out["leeching"] = m.group(1) if m else ""

    # 分享率兜底：解析值缺失、或明显被站内公告里的 "分享率大于1.05" 之类污染时，用上传/下载算
    up_bytes = site_store.parse_bytes(str(out["uploaded"]))
    down_bytes = site_store.parse_bytes(str(out["downloaded"]))
    if up_bytes and down_bytes:
        calc = up_bytes / max(down_bytes, 1)
        parsed = out["ratio"].replace(",", "")
        try:
            parsed_v = float(parsed) if parsed else 0.0
        except ValueError:
            parsed_v = 0.0
        if not parsed_v or abs(parsed_v - calc) / max(calc, 0.01) > 0.25:
            out["ratio"] = f"{calc:.3f}"

    user = ""
    for pattern in (_RE_USER_LINK, _RE_USER_CLASS):
        m = pattern.search(html)
        if m:
            user = _clean(m.group(1))
            if user:
                break
    if not user:
        m = _RE_USER_MEMBER.search(txt)
        if m:
            user = m.group(1)
    out["username"] = user

    # 站点自己标的等级（用户名 class / badge）优先；只有页面里没有这套结构时，
    # 才退回正文里的「等级：xxx」——那条路容易被公告句子带偏，见 _level_from_markup。
    out["user_level"] = _level_from_markup(html)
    if not out["user_level"]:
        for level in _RE_LEVEL.finditer(txt):
            if _looks_like_level(level.group(1)):
                out["user_level"] = _clean(level.group(1))
                break

    for key in ("seeding", "leeching"):
        digits = re.sub(r"[^\d]", "", str(out[key]))
        out[key] = int(digits) if digits else 0
    return out

_CACHE: Dict[tuple, Tuple[float, Dict]] = {}
_DEFAULT_TTL = 300


def _cache_key(site) -> tuple:
    """概览缓存的键：域名 + 站名。

    只按域名做键时，同一个域名下配了两条站点（换域名期间的残留、同一站的新旧两条）
    会共用一个槽：先抓的那条结果立刻被后抓的覆盖，第一轮之后命中缓存拿到的永远是
    最后那个站的数据，两张卡片显示同一份账号信息。站名改了会换一个键，5 分钟自然过期。
    """
    return (_domain(site), str(getattr(site, "name", "") or ""))

# 除数是 1024 进制，单位名就必须写二进制单位：以前这里写 PB/TB/GB/MB/KB，
# 站点卡片上「1.922 TB」其实是 1.922 TiB，和仪表盘、日志、通知里的 GiB/TiB 口径
# 对不上（同一堆字节在两个页面报不同的「TB」）。解析站点页面文本的单位表
# （nexusphp.py / rss.py 里认 "GB"）是另一回事：那是上游怎么写我们怎么读，保持原样。
_UNITS = (
    ("PiB", 1024 ** 5),
    ("TiB", 1024 ** 4),
    ("GiB", 1024 ** 3),
    ("MiB", 1024 ** 2),
    ("KiB", 1024),
)


def human_bytes(value) -> str:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return ""
    for unit, size in _UNITS:
        if n >= size:
            return f"{n / size:.3f} {unit}"
    return f"{int(n)} B"


def _count(value) -> int:
    """做种/下载数转整数：接口偶尔给「1,234」「12 个」「12.0」这类写法。

    以前直接 int(data.get("seeding") or 0)，站点把计数写成带千分位或带小数点的字符串时
    ValueError 会顺着 _mteam_result 抛出去，整次账号抓取被判失败，站点卡片一直显示未获取。
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value or "").strip().replace(",", "").replace("，", "")
    m = re.match(r"^(\d+)", text)
    return int(m.group(1)) if m else 0


def _clean(value: Optional[str]) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def _site_base(site: SiteModel) -> str:
    base = (site.base_url or "").strip().rstrip("/")
    # 兜底：绕过 SiteModel 校验的路径（老配置直传 dict）也要能抓，裸域名补 https
    if base and "://" not in base:
        base = "https://" + base
    return base


def _domain(site: SiteModel) -> str:
    """站点在配置里的稳定键：显式 domain 优先，其次 base_url / rss_url 推导，最后站点名。

    账号快照、健康统计、图标、流控和站点页读取用的必须是同一个键。以前这里只按
    base_url 现推域名（忽略配置里的 domain），用户把站点地址换成新域名之后，
    写入键跟着变成新域名、读取键还是配置里的旧 domain，站点卡片就一直显示「未抓取」、
    图标也出不来；M-Team 换镜像地址时还会认不出站点、把 API 打到网页镜像上。
    """
    return site_key(site) or site_domain_of(site.base_url or "")


def _header_value(site: SiteModel, key: str) -> str:
    for h in site.headers or []:
        if (h.key or "").lower() == key.lower():
            return h.value or ""
    return ""


def _new_session(site: SiteModel) -> requests.Session:
    """站点级会话：站点开关打开时走系统设置里的全局代理，否则直连。"""
    sess = requests.Session()
    sess.trust_env = False
    if bool(getattr(site, "proxy", False)):
        try:
            from config.config import PTBrushConfig

            proxy_cfg = PTBrushConfig().proxy
            proxy_url = build_proxy_url(proxy_cfg) if proxy_cfg and proxy_cfg.enabled else ""
        except Exception:  # noqa: BLE001 - 配置读失败时按直连处理，不让刷新整站崩掉
            proxy_url = ""
        if proxy_url:
            sess.proxies = {"http": proxy_url, "https": proxy_url}
    return sess


def _acquire(site: SiteModel) -> None:
    """按站点三元组申请一次请求许可；只有远端冷却太长时才放弃这一轮。"""
    key = _domain(site)
    # 自己配的配额上限：相邻最小间隔，以及「每 N 秒最多 M 个」的窗口长度 N。
    # 两者产生的等待都可能超过 MAX_WAIT，都不是限流信号，等够就该放行。
    own_wait = max(
        float(getattr(site, "limit_seconds", 0) or 0),
        float(getattr(site, "limit_interval", 0) or 0),
    ) + 0.05
    while True:
        # 远端 429 的整站冷却先单独看：只有它才可能「等不起」。
        # 不先看这一项、只按延迟大小判断，会把用户自配的慢速配额当成限流吞掉。
        left = cooldown_left(key)
        if left > MAX_WAIT:
            raise SiteRateLimited(f"站点处于限流冷却中，剩余 {int(left)} 秒")
        delay = acquire_slot(
            key,
            getattr(site, "limit_seconds", 0) or 0,
            getattr(site, "limit_interval", 0) or 0,
            getattr(site, "limit_count", 0) or 0,
        )
        if delay <= 0:
            return
        # 自己配的最小间隔 / 窗口配额（慢站填得比 MAX_WAIT 还大）不是限流，等够就行：
        # 不然这类站的账号刷新每次都在第二回请求上失败，报「处于限流冷却中」。
        if delay > own_wait and delay > MAX_WAIT:
            raise SiteRateLimited(f"站点处于限流冷却中，剩余 {int(delay)} 秒")
        time.sleep(delay + 0.03)


def _get(
    site: SiteModel,
    url: str,
    headers: Dict[str, str],
    timeout: int = 15,
    method: str = "GET",
    payload: Optional[Dict] = None,
) -> requests.Response:
    """带流控的请求；429 会把整站推开一段时间。"""
    _acquire(site)
    sess = _new_session(site)
    try:
        resp = sess.request(
            method, url, headers=headers, timeout=timeout, allow_redirects=True, verify=False, json=payload
        )
    finally:
        # 每个请求一个会话、用完就关：以前从不 close，连接池里的 socket 只能等 GC 回收。
        # 站点概览是 5 分钟一轮 × 每站 1~5 个请求（图标还要多试 5 个候选），一天下来
        # 上千个会话对象各自挂着 keep-alive 连接。响应体不是 stream 模式，已经读完，
        # 关掉会话不影响下面继续读 resp.status_code / resp.text。
        try:
            sess.close()
        except Exception:  # noqa: BLE001
            pass
    if resp.status_code == 429:
        seconds = parse_cooldown(_decode_response(resp))
        defer_site(_domain(site), seconds, f"HTTP 429 @ {url}")
        logger.warning(f"[{site.name}] 触发站点限流（429），整站冷却 {int(seconds)} 秒")
    return resp


def _fetch_nexusphp(site: SiteModel, timeout: int = 20) -> Dict:
    base = _site_base(site)
    if not base:
        return {"ok": False, "message": "缺 base_url"}
    resp = _get(
        site,
        f"{base}/index.php",
        headers={
            "Cookie": site.cookie or "",
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
        timeout=timeout,
    )
    if resp.status_code == 429:
        return {"ok": False, "message": "站点限流中（429），稍后自动重试"}
    if resp.status_code >= 400:
        return {"ok": False, "message": f"HTTP {resp.status_code}"}
    html = _decode_response(resp)
    final_url = resp.url or ""
    if "login.php" in final_url:
        return {"ok": False, "message": "Cookie 已失效，请重新登录站点后更新 Cookie"}

    info = _parse_profile_html(html)
    if not (info["uploaded"] or info["downloaded"] or info["username"]):
        return {"ok": False, "message": "页面里没找到账号信息（可能 Cookie 失效或站点改版）"}

    return {"ok": True, "message": "", **info}


def _mteam_uid(site: SiteModel) -> str:
    """馒头账号 uid：从 RSS 地址里的 uid= 取，其次读 options.uid。"""
    opts = getattr(site, "options", None) or {}
    uid = str(opts.get("uid") or "").strip()
    if uid.isdigit():
        return uid
    # 只配 rss_urls（多地址）的站点没有 rss_url 这个键，只看 rss_url 会把 uid 丢掉，
    # 请求就退化成「不带 uid」——馒头那边能返自己数据，但一旦账号解析不到就整站没流量
    from config.config import rss_url_list

    for rss in rss_url_list(opts):
        m = re.search(r"[?&]uid=(\d+)", rss)
        if m:
            return m.group(1)
    return ""


def _mteam_profile(site: SiteModel, api_base: str, headers: Dict[str, str], timeout: int) -> Dict:
    """POST /api/member/profile；返回 data 字典（空字典表示失败或没数据）。

    实测（2026-11-15）：带 x-api-key + 表单 uid 请求，返回的 data.memberCount 里
    就有 uploaded / downloaded / shareRate —— 馒头流量是拿得到的，之前只是没读这层。
    不带 uid 也能返回自己账号的数据，但带上更稳妥。表单体与 JSON 体都能过，
    这里统一用表单，跟 genDlToken 那条一致（JSON 头 + 表单体在 M-Team 上会报参数错误）。
    """
    full = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": UA,
    }
    full.update(headers)
    uid = _mteam_uid(site)
    _acquire(site)
    sess = _new_session(site)
    try:
        resp = sess.request(
            "POST",
            f"{api_base}/api/member/profile",
            headers=full,
            data={"uid": uid} if uid else {},
            timeout=timeout,
            allow_redirects=True,
            verify=False,
        )
    finally:
        # 同 _get：会话用完就关，别把 keep-alive 连接挂着等 GC
        try:
            sess.close()
        except Exception:  # noqa: BLE001
            pass
    if resp.status_code == 429:
        seconds = parse_cooldown(_decode_response(resp))
        defer_site(_domain(site), seconds, "HTTP 429 @ /api/member/profile")
        logger.warning(f"[{site.name}] 触发站点限流（429），整站冷却 {int(seconds)} 秒")
        return {}
    if resp.status_code >= 400:
        return {}
    try:
        payload = resp.json()
    except ValueError:
        return {}
    if str(payload.get("code") or "0") not in ("0", ""):
        # 「請求過於頻繁」这类业务错误：不写快照，交给下一轮
        logger.debug(f"[{site.name}] member/profile 返回 code={payload.get('code')}: {payload.get('message')}")
        return {}
    return payload.get("data") or {}


def _mteam_result(data: Dict, note: str = "") -> Dict:
    """把 member/profile 的返回值摊平成账号概览。

    流量在 data.memberCount 里（uploaded/downloaded/shareRate），
    早期版本读的是 data 顶层，所以永远拿不到数 —— 这是馒头一直显示 0 的原因。
    """
    mc = data.get("memberCount") or {}
    up_raw = mc.get("uploaded") if mc.get("uploaded") is not None else data.get("uploaded")
    down_raw = mc.get("downloaded") if mc.get("downloaded") is not None else data.get("downloaded")
    up = human_bytes(up_raw)
    down = human_bytes(down_raw)
    ratio = mc.get("shareRate") if mc.get("shareRate") is not None else data.get("ratio")
    if ratio in (None, ""):
        # 下载量为 0（新号 / 只下免费种）时不能拿 1 当分母：算出来是几十亿的假分享率
        try:
            down_num = float(down_raw or 0)
            ratio = round(float(up_raw or 0) / down_num, 3) if down_num > 0 else ""
        except (TypeError, ValueError):
            ratio = ""
    role = data.get("role")
    return {
        "ok": True,
        "message": note,
        "username": str(data.get("username") or ""),
        "user_level": str(data.get("title") or role or ""),
        "uploaded": up,
        "downloaded": down,
        "ratio": f"{ratio}" if ratio not in (None, "") else "",
        "seeding": _count(data.get("seeding")),
        "leeching": _count(data.get("leeching")),
    }


def _fetch_mteam(site: SiteModel, timeout: int = 20) -> Dict:
    base = _site_base(site)
    if not base:
        return {"ok": False, "message": "缺 base_url"}
    domain = _domain(site)
    # M-Team 的 API 挂在 api.m-team.io；zp.m-team.io 是网页版镜像，打 API 会 403
    api_base = "https://api.m-team.io" if "m-team" in domain.lower() else base
    cookie = (site.cookie or "").strip()
    key = (
        _header_value(site, "x-api-key")
        or (getattr(site, "api_key", "") or "")
        or (getattr(site, "token", "") or "")
        or ""
    )

    # 1) 有 Cookie 先按网页抓：网页的账号条里带上传/下载量
    if cookie:
        page = _fetch_nexusphp(site, timeout=timeout)
        if page.get("ok") and (page.get("uploaded") or page.get("downloaded")):
            page["message"] = ""
            return page
    # 2) 用 Cookie 调 M-Team 网页版同款接口（网页端就是靠登录态取数的）
    cookie_result: Dict = {}
    if cookie:
        data = _mteam_profile(site, api_base, {"Cookie": cookie}, timeout)
        # 流量在 data.memberCount 里，不在顶层：以前只判顶层的 uploaded/downloaded，
        # 于是「Cookie 拿到了账号但没读到顶层流量」被当成失败，直接掉到需要 API Key 的分支，
        # 只配 Cookie 的用户永远只能看到「Cookie 已失效」。
        mc = (data.get("memberCount") or {}) if isinstance(data, dict) else {}
        if data.get("uploaded") or data.get("downloaded") or mc.get("uploaded") or mc.get("downloaded"):
            return _mteam_result(data)
        if data:
            cookie_result = data
    # 3) 用 API Key 调 member/profile：memberCount 里就是真实流量
    if key:
        data = _mteam_profile(site, api_base, {"x-api-key": key}, timeout)
        if data:
            mc = data.get("memberCount") or {}
            note = ""
            if not (mc.get("uploaded") or mc.get("downloaded") or data.get("uploaded")):
                note = "已读到账号信息，但这个账号的流量字段为空"
            return _mteam_result(data, note)
    if cookie:
        if cookie_result:
            # Cookie 确实拿到了账号，但流量字段是空的（新号 / 全免费下载）：别再报「Cookie 失效」
            return _mteam_result(cookie_result, "已读到账号信息，但这个账号的流量字段为空")
        return {"ok": False, "message": "Cookie 已失效或页面里没找到账号信息，请重新登录 M-Team 后更新 Cookie"}
    return {
        "ok": False,
        "message": "M-Team 需要 Cookie 或 API Key：填 Cookie 能读上传/下载量，填 API Key 只能读账号名",
    }


def _fetch_peergo(site: SiteModel, timeout: int = 20) -> Dict:
    """PeerGo（rousi.pro 这类）：直接调 /api/v1/profile，Bearer API Key 鉴权。"""
    base = _site_base(site)
    if not base:
        return {"ok": False, "message": "缺 base_url"}
    key = (
        (getattr(site, "api_key", "") or "")
        or _header_value(site, "Authorization")
        or (getattr(site, "token", "") or "")
    ).strip()
    if key.lower().startswith("bearer "):
        key = key[7:].strip()
    if not key:
        return {
            "ok": False,
            "message": "PeerGo 站点需要 API Key：在站点设置里填「API Key」（用于读账号和种子列表），"
            "再填 Cookie（用于下载种子）",
        }
    from ptsite.peergo import PeerGoSpider

    spider = PeerGoSpider(
        cookie=(site.cookie or "").strip(),
        headers=list(getattr(site, "headers", None) or []),
        site_name=site.name,
        options={
            "base_url": base,
            "api_key": key,
            "domain": _domain(site),
            "timeout": timeout,
            "verify": True,
        },
    )
    try:
        return spider.profile()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": str(e)[:160]}
    finally:
        spider.close()


def fetch_site_profile(site: SiteModel, persist: bool = True) -> Dict:
    """抓单个站点的账号概览；失败不抛异常，返回 ok=False 与原因。"""
    started = time.time()
    domain = _domain(site)
    result: Dict = {
        "name": site.name,
        "domain": domain,
        "type": site.type or "",
        "username": "",
        "user_level": "",
        "uploaded": "",
        "downloaded": "",
        "ratio": "",
        "seeding": 0,
        "leeching": 0,
        "ok": False,
        "message": "",
        "seconds": 0,
    }
    stype = (site.type or "").lower()
    try:
        if stype == "mteam":
            data = _fetch_mteam(site)
        elif stype == "peergo":
            data = _fetch_peergo(site)
        elif stype == "rss":
            data = {"ok": False, "message": "RSS 订阅没有账号信息"}
        else:
            data = _fetch_nexusphp(site)
            # 只配了 API Key、没有 Cookie 的站（馒头就是这样配的）走页面抓不到东西，
            # 退回 API 分支再试一次
            if not data.get("ok") and not (site.cookie or "") and (
                getattr(site, "api_key", "") or getattr(site, "token", "")
            ):
                api_data = _fetch_mteam(site)
                if api_data.get("ok"):
                    data = api_data
        result.update(data)
    except SiteRateLimited as e:
        result["ok"] = False
        result["message"] = str(e)[:120]
    except Exception as e:  # 网络/解析异常都只影响这一个站
        logger.warning(f"[{site.name}] 读取站点概览失败：{e}")
        result["ok"] = False
        result["message"] = f"{type(e).__name__}: {e}"[:120]

    result["seconds"] = round(time.time() - started, 2)
    if persist and domain:
        site_store.save_snapshot(site, result, domain=domain)
        site_store.record_statistic(domain, bool(result["ok"]), result["seconds"])
    return result


def fetch_sites_overview(sites: List[SiteModel], ttl: int = _DEFAULT_TTL, force: bool = False) -> List[Dict]:
    """批量抓站点概览，带进程内缓存；多站并发，慢站不拖累其它站。"""
    sites = sites or []
    if not sites:
        return []

    now = time.time()
    # 按「站点在配置里的位置」对齐结果，不再用 domain 拼一张字典回填：
    # 以前是拿 domain 当键建 dict 再按 domain 拼回去，同一个域名下配了两条站点
    # （换域名期间的残留、同一站的新旧两条）时后抓到的会覆盖前面的，两张卡片显示同一份
    # 账号数据；配置里站点顺序也会被那张字典打乱。
    slots: List[Optional[Dict]] = [None] * len(sites)
    todo: List[Tuple[int, SiteModel]] = []
    for idx, site in enumerate(sites):
        cached = _CACHE.get(_cache_key(site))
        if not force and cached and now - cached[0] < ttl:
            # 给调用方**拷贝**：缓存里存的是原始抓取结果（uploaded 是站点页面原文），
            # 而调用方（站点页）会往这些 dict 里写 icon / cooldown，并把 uploaded /
            # downloaded 重排成界面口径（"99.312 TiB"、抓不到时甚至是「—」）。
            # 直接把缓存对象交出去，就等于让展示层改写缓存：下次命中缓存拿到的
            # 「原文」已经是展示文本，落库时 parse_bytes("—") 会被记成 0 流量。
            slots[idx] = dict(cached[1])
        else:
            todo.append((idx, site))

    if todo:
        # 并发别开太大：有的站（皇后）响应慢，一起挤会互相拖成超时
        with ThreadPoolExecutor(max_workers=min(4, len(todo))) as pool:
            pairs = list(zip(todo, pool.map(fetch_site_profile, [s for _i, s in todo])))
        for (idx, site), data in pairs:
            # 缓存存一份拷贝：本次返回的 dict 交给调用方随便改
            _CACHE[_cache_key(site)] = (time.time(), dict(data))
            slots[idx] = data

    return [item for item in slots if item is not None]


_MAX_ICON_BYTES = 256 * 1024


# 只有真的带 <svg 标签的 XML 才算 svg 图标；网页同样以 "<" 开头，不能混为一谈
_SVG_HINT_RE = re.compile(rb"<svg[\s>]", re.IGNORECASE)
# 状态码 200 的软 404 / 未登录跳转页：内容仍是网页
_HTML_HINT_RE = re.compile(
    rb"^<(?:!doctype\s+html|html|head|body|meta|title|script|div)\b", re.IGNORECASE
)


def _guess_mime(content: bytes, ctype: str = "") -> str:
    """按文件头判断图片类型：不同站点 favicon 有 ico / png / svg 好几种。

    认不出就返回空串（调用方据此跳过），**不要把网页当图标**：站点未登录、软 404、
    维护页都可能是 200 + HTML，以前只凭「内容以 < 开头」就判成 image/svg+xml，
    于是 HTML 被 base64 存进 SiteIcon、`/api/sites/icon` 按 svg 返回一段网页，
    站点页显示破图；更糟的是 `has_icon()` 从此为真，这颗站再也不会重抓图标。
    """
    if not content:
        return ""
    head = content[:8]
    if head[:4] == b"\x89PNG":
        return "image/png"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:4] == b"\x00\x00\x01\x00":
        return "image/x-icon"
    if head[:3] == b"GIF":
        return "image/gif"
    body = content[:2048]
    if ctype.startswith(("text/html", "application/xhtml")):
        return ""
    if _SVG_HINT_RE.search(body):
        return "image/svg+xml"
    if _HTML_HINT_RE.match(body.lstrip()):
        return ""
    if ctype.startswith("image/"):
        return ctype.split(";")[0].strip()
    # 认不出头的二进制仍按 ico 兜底（有些站点用 \x00\x00\x02\x00 的 cur / 变体 ico）
    return "image/x-icon"


_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_REL_RE = re.compile(r"""\brel\s*=\s*["']?([^"'>]+)""", re.IGNORECASE)
_HREF_RE = re.compile(r"""\bhref\s*=\s*["']?([^"'\s>]+)""", re.IGNORECASE)
_SIZES_RE = re.compile(r"""\bsizes\s*=\s*["']?([0-9]+)x[0-9]+""", re.IGNORECASE)


def _abs_url(base: str, href: str) -> str:
    """把页面里的图标地址补成绝对地址。"""
    base = str(base or "").rstrip("/")
    href = str(href or "").strip()
    if not base or not href:
        return ""
    if href.startswith("//"):
        return "https:" + href
    if href.startswith("http://") or href.startswith("https://"):
        return href
    if href.startswith("/"):
        return base + href
    return base + "/" + href


def _icon_candidates(html: str, base: str) -> List[str]:
    """从页面 <link> 里排图标候选：apple-touch-icon（大图优先）→ rel=icon → 默认路径。

    只试 /favicon.ico 的做法在很多站上只能拿到 16×16，放大后明显糊；页面里声明的
    apple-touch-icon 通常是 180×180，比 favicon 清晰一个量级。
    """
    apple: List[tuple] = []
    icons: List[str] = []
    for tag in _LINK_TAG_RE.findall(html or ""):
        rel_m = _REL_RE.search(tag)
        href_m = _HREF_RE.search(tag)
        if not rel_m or not href_m:
            continue
        rel = rel_m.group(1).strip().lower()
        if "icon" not in rel:
            continue
        href = href_m.group(1).strip()
        if not href or href.startswith("data:"):
            continue
        url = _abs_url(base, href)
        if not url:
            continue
        if "apple-touch-icon" in rel:
            size_m = _SIZES_RE.search(tag)
            px = int(size_m.group(1)) if size_m else 180
            apple.append((px, url))
        else:
            icons.append(url)
    apple.sort(key=lambda item: item[0], reverse=True)
    out = [u for _px, u in apple] + icons
    for tail in ("/favicon.ico", "/favicon.png", "/favicon.svg"):
        url = _abs_url(base, tail)
        if url:
            out.append(url)
    # 去重但保序，最多试 5 个：别让一个站把整轮同步拖住
    seen = set()
    unique: List[str] = []
    for url in out:
        if url in seen:
            continue
        seen.add(url)
        unique.append(url)
    return unique[:5]


def fetch_site_icon(site: SiteModel, timeout: int = 10) -> bool:
    """
    给站点补齐图标，只在「还没有图标」或「有更好的库图标可换」时动手。

    优先级固定为：站点库（128×128）→ 站点自己的 favicon.ico。这样图标无论从
    哪条在线流程进来，拿到都是同一份来源，不会出现「这个站图标比那个站糊」。
    只认真正的图片（有些站点的 favicon 返回 404 或 HTML），单站失败只记日志。
    """
    base = _site_base(site)
    if not base:
        return False
    domain = _domain(site)
    # 先试站点库：库里的图标是 128×128，比 favicon.ico 的 16×16 清晰得多
    try:
        from tasks.predessert import library_icon_ex

        hit = library_icon_ex(domain)
        if hit and site_store.save_icon(
                domain, site.name,
                f"repo:pre-dessert-sites/{hit[2]}.png" if hit[2] else f"repo:pre-dessert-sites/{domain}",
                hit[0], hit[1]):
            site_store.icon_clear_retry(domain)
            return True
    except Exception:  # noqa: BLE001
        pass
    # 已经有图标就不再抓：站点的 favicon.ico 只有 16×16，
    # 会把 pre-dessert-sites 同步进来的 128×128 图标覆盖掉（22px 下明显更糊）
    # 例外：库里存的其实是网页/空内容（老版本把 200 的 HTML 当 svg 存过），要重抓自愈，
    # 否则 has_icon 永远为真，这颗站的破图再也修不回来。
    try:
        from ptsite import store as _icon_store

        if _icon_store.has_icon(domain) and not _icon_store.icon_broken(domain):
            return True
    except Exception:
        pass
    # 失败退避：上一次没抓到的站按 1/3/7 天再来，避免每轮同步都被同一个站拖十几秒
    try:
        wait_until = site_store.icon_retry_after(domain)
        if wait_until and time.time() < wait_until:
            logger.debug(
                f"[{site.name}] 图标上次没抓到，退避到 "
                f"{time.strftime('%m-%d %H:%M', time.localtime(wait_until))} 再试"
            )
            return False
    except Exception:  # noqa: BLE001
        pass

    # 候选顺序：页面自己声明的 apple-touch-icon / rel=icon（通常比 favicon 清晰）→ 默认路径
    candidates: List[str] = []
    try:
        page = _get(site, base, headers={"User-Agent": UA}, timeout=timeout)
        if page.status_code < 400:
            candidates = _icon_candidates(page.text or "", base)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[{site.name}] 读页面找图标失败：{e}")
    if not candidates:
        candidates = [u for u in (
            _abs_url(base, "/favicon.ico"),
            _abs_url(base, "/favicon.png"),
            _abs_url(base, "/favicon.svg"),
        ) if u]
    for url in candidates:
        try:
            resp = _get(site, url, headers={"User-Agent": UA}, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[{site.name}] 抓图标失败 {url}：{e}")
            continue
        if resp.status_code >= 400:
            continue
        content = resp.content or b""
        if not content or len(content) > _MAX_ICON_BYTES:
            continue
        ctype = (resp.headers.get("content-type") or "").lower()
        mime = _guess_mime(content, ctype)
        if not mime:
            # 200 也可能是网页（未登录跳转 / 软 404 / 维护页）：当图标存进去只会显示破图
            logger.debug(
                f"[{site.name}] {url} 返回的不是图片（content-type={ctype or '无'}），跳过"
            )
            continue
        if site_store.save_icon(domain, site.name, url, content, mime):
            site_store.icon_clear_retry(domain)
            return True
    logger.debug(f"[{site.name}] 没有抓到可用图标")
    try:
        site_store.icon_mark_fail(domain)
    except Exception:  # noqa: BLE001
        pass
    return False




def clear_cache(only: Optional[List[Any]] = None) -> None:
    """清站点概览缓存。

    `only` 给站点列表时只清这几个站：`SiteDataService.refresh(only=[...])` 每 5 分钟
    只刷「参与刷流的那几个站」，以前它无条件清整张 `_CACHE`，等于把另外十几个站的
    概览一起打空 —— 用户随后打开站点页，17 个站全部 miss，又要并发重抓一轮，
    站点侧的请求量和站点页的等待时间都被这一句放大好几倍。
    """
    if not only:
        _CACHE.clear()
        return
    for site in only:
        try:
            _CACHE.pop(_cache_key(site), None)
        except Exception:  # noqa: BLE001
            continue
