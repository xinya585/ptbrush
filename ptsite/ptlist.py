"""PT 站点域名清单（xinya585/pt-tracker-rules）。

CookieCloud 里拉下来动辄一百多个域名，绝大多数是普通网站。要靠这两份
Surge/Clash 风格的 `DOMAIN-SUFFIX` 清单判断哪些域名属于 PT 站，
才能把"只配了家园"变成"浏览器登录过的 PT 站都配上"。

清单每行形如：

    DOMAIN-SUFFIX,hdhome.org
    DOMAIN-SUFFIX,hdchina.org # [已关站]

末尾 `#` 后面的状态注释（[已关站] / [病危] / [状态未知]）一律丢弃：
那是维护者的主观标注，会过时（站点复活了清单也未必改）。这里只取域名，
当"这个域名是不是 PT 站"的判断依据，能不能用交给实际请求去验证。

拉不到清单时退回本地缓存（data/ptlist_cache.json），缓存默认 24 小时。
"""
import json
import time
from typing import Any, Dict, List, Optional

import requests
import urllib3

from paths import data_dir

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

LIST_URLS = {
    "domestic": "https://raw.githubusercontent.com/xinya585/pt-tracker-rules/main/pt_domestic.list",
    "foreign": "https://raw.githubusercontent.com/xinya585/pt-tracker-rules/main/pt_foreign.list",
}

DATA_DIR = data_dir()
CACHE_FILE = DATA_DIR / "ptlist_cache.json"
CACHE_TTL = 24 * 3600
# 有一组清单没拉到（走缓存兜底）时的重试间隔。清单本身按周更新，不需要每分钟重试；
# 但按 24 小时算就等于「一次失败按一天压住」，新站一周都进不来。
# 6 小时是个折中：raw.githubusercontent 在部分网络环境本就不通，别把它变成
# 每次打开 CookieCloud 预览都卡两个 10 秒超时。
RETRY_TTL = 6 * 3600

# 这些前缀下面挂的是 API / tracker / 文档域名，不是站点入口，自动建站时跳过。
# 注意别按「小前缀」一刀切：u2.（U2 分享园 u2.dmhy.org）、share.（花园 share.dmhy.org）、
# abroad./cf./na.（AGSVP 海外站、麒麟的 CF/北美镜像）都是**能登录的真实站点入口**，
# 以前把它们也当接口域名，一键建站时直接跳过、还提示「是接口/资源域名」。
NON_SITE_PREFIXES = ("api.", "mtapi.", "tracker.", "www2.", "wiki.", "docs.")

# M-Team 走官方 API（要 API Key），cookie 对它没用
M_TEAM_MARK = "m-team.cc"

_LISTS: Optional[Dict[str, Any]] = None
_LISTS_AT: float = 0.0


def normalize_host(host: str) -> str:
    return (host or "").strip().lstrip(".").lower()


def _parse(text: str) -> "tuple[List[Dict[str, str]], List[str]]":
    """把 .list 文本拆成（域名条目, 关键词）。

    `DOMAIN-KEYWORD` 的语义是「域名里包含这个词」，不是「以此结尾」：以前把它当
    域名收进 entries，lookup 按 `h.endswith("." + d)` 比较，一条 `DOMAIN-KEYWORD,pt`
    就能让全世界的 `.pt` 域名（葡萄牙国别域）都被判成 PT 站。所以关键词单独存，
    只做包含匹配，而且排在域名命中之后。
    """
    entries: List[Dict[str, str]] = []
    keywords: List[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "#" in line:
            line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if "," in line:
            kind, _, domain = line.partition(",")
            kind = kind.strip().upper()
            if kind == "DOMAIN-KEYWORD":
                kw = normalize_host(domain)
                if kw:
                    keywords.append(kw)
                continue
            if kind not in ("DOMAIN-SUFFIX", "DOMAIN"):
                continue
        else:
            domain = line
        domain = normalize_host(domain)
        if domain:
            entries.append({"domain": domain})
    return entries, keywords


def parse_list(text: str) -> List[Dict[str, str]]:
    """把 .list 文本解析成 [{"domain": ...}]。

    只取域名：行尾 `#` 后面的状态注释直接丢掉，不往系统里带任何站点状态；
    `DOMAIN-KEYWORD` 行也不混进域名表（见 `_parse`）。
    """
    return _parse(text)[0]


def load_lists(force: bool = False, timeout: int = 10) -> Dict[str, Any]:
    """拉两份清单，带 24 小时本地缓存；拉失败时用缓存兜底。"""
    cache = None
    try:
        if CACHE_FILE.exists():
            cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        cache = None

    if cache and not force and time.time() - float(cache.get("fetched_at") or 0) < CACHE_TTL:
        return cache

    prev_at = 0.0
    if cache:
        try:
            prev_at = float(cache.get("fetched_at") or 0)
        except (TypeError, ValueError):
            prev_at = 0.0

    result: Dict[str, Any] = {"fetched_at": time.time(), "domestic": [], "foreign": [], "errors": []}
    for group, url in LIST_URLS.items():
        try:
            resp = requests.get(url, timeout=timeout)
            resp.raise_for_status()
            entries, keywords = _parse(resp.text)
            result[group] = entries
            result[group + "_keywords"] = keywords
        except Exception as e:
            if cache and cache.get(group):
                result[group] = cache[group]
                result["errors"].append(f"{group} 拉取失败（用缓存）：{e}")
            else:
                result["errors"].append(f"{group} 拉取失败：{e}")
            if cache and cache.get(group + "_keywords"):
                result[group + "_keywords"] = cache[group + "_keywords"]

    # 有一次失败就不认这次的时间戳：失败分支把旧清单原样搬回来了，若把 fetched_at
    # 写成「现在」，这份旧清单又会被 24 小时 TTL 按住，清单里新增的 PT 站一天都进不来。
    if result["errors"]:
        result["fetched_at"] = prev_at

    if result["domestic"] or result["foreign"]:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            CACHE_FILE.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return result


def get_lists(force: bool = False) -> Dict[str, Any]:
    """进程内缓存，避免每次预览都读文件；但**到期要重新取一次**。

    以前只在第一次调用时 load，之后进程活着就一直用同一份：容器一跑几个月，
    「每周新增的 PT 站」永远进不来，用户只能重启容器或者手动点一次刷新。
    这里把 get_lists 自己的取回时刻记住，超过 CACHE_TTL 就再走 load_lists
    （它自带文件缓存的 TTL 判断，没真过期时不会打网络）。
    """
    global _LISTS, _LISTS_AT
    now = time.time()
    # 上一轮有一组没拉到（用缓存兜底）时按 RETRY_TTL 重试，而不是跟着成功的 24 小时走：
    # 进程内这层以前不看结果，一次失败就把旧清单按住一整天。
    ttl = RETRY_TTL if (_LISTS and _LISTS.get("errors")) else CACHE_TTL
    if _LISTS is None or force or (now - _LISTS_AT) >= ttl:
        _LISTS = load_lists(force=force)
        _LISTS_AT = now
    return _LISTS


def lookup(host: str, lists: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, str]]:
    """判断 host 是否属于 PT 站，返回 {"domain", "group"}，不属于返回 None。"""
    lists = lists or get_lists()
    h = normalize_host(host)
    if not h:
        return None
    best: Optional[Dict[str, str]] = None
    for group in ("domestic", "foreign"):
        for entry in lists.get(group) or []:
            d = entry["domain"]
            if h == d or h.endswith("." + d):
                if best is None or len(d) > len(best["domain"]):
                    best = {"domain": d, "group": group}
    if best:
        return best
    # 域名后缀都没命中，再看关键词（清单里的 DOMAIN-KEYWORD 行）：包含匹配，
    # 命中的是「某个站的自定义域名」，所以只在域名没命中时才用，避免抢了精确结果。
    for group in ("domestic", "foreign"):
        for kw in lists.get(group + "_keywords") or []:
            if kw and kw in h:
                return {"domain": kw, "group": group, "type": "keyword"}
    return None


def skip_reason(host: str, hit: Dict[str, str]) -> str:
    """这个 PT 站域名能不能自动建成站点；能就返回空串，不能返回原因。

    只看域名本身的结构（接口域名 / 需要 API Key 的站），不看清单里的状态注释。
    """
    h = normalize_host(host)
    if M_TEAM_MARK in h:
        return "M-Team 走官方 API（需要 API Key），请在站点卡片里手工添加"
    for prefix in NON_SITE_PREFIXES:
        if h.startswith(prefix):
            return f"{prefix}* 是接口/资源域名，不是站点入口"
    return ""


def count_pt(lists: Optional[Dict[str, Any]] = None) -> Dict[str, int]:
    lists = lists or get_lists()
    return {
        "domestic": len(lists.get("domestic") or []),
        "foreign": len(lists.get("foreign") or []),
        "total": len(lists.get("domestic") or []) + len(lists.get("foreign") or []),
    }
