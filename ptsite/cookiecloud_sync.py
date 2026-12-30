"""CookieCloud 数据 → 站点 Cookie 的合并逻辑。

手动「同步到站点」和后台自动同步共用这一份，避免两边规则跑偏：

* 一个站点可能对应多个 cookie 域（登录态 + CF 通行证），全部合并成一条串；
* 内容没变化的站点不重复写配置，自动同步跑再勤也不会把 config.toml 写坏；
* 顺手维护自动同步的状态文件（上次检查 / 上次同步 / 上次数据指纹）。
"""
import hashlib
import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from paths import data_dir
from ptsite.cookiecloud import (
    cookie_domain_related,
    cookie_string_for_site,
    host_of,
)

_STATE_FILE = "cookiecloud_state.json"
_LOCK = threading.Lock()


def site_host(site: Any) -> str:
    """站点的主机名：base_url 优先，其次 rss_url。dict 和 SiteModel 都能用。"""

    def _get(key):
        return site.get(key) if isinstance(site, dict) else getattr(site, key, None)

    for key in ("base_url", "rss_url"):
        host = host_of(_get(key) or "")
        if host:
            return host
    options = _get("options") or {}
    if isinstance(options, dict):
        # 只填 `rss_urls`（多地址）的站点也要能拿到主机名，否则 CookieCloud
        # 同步时这站永远匹配不到自己的 cookie，Cookie 失效了也不会自动补。
        from config.config import first_rss_url

        return host_of(first_rss_url(options))
    return ""


def site_matches(site: Any, cookie_data: Dict[str, List[Dict[str, Any]]]) -> str:
    """返回与该站点匹配的 cookie 域名，没匹配到返回空串。

    只算站点自己或它的父域：wiki 这类子站域的 cookie 不能算到主站头上。
    """
    host = site_host(site)
    if not host:
        return ""
    best = ""
    for domain in cookie_data.keys():
        if cookie_domain_related(host, domain) and len(domain) > len(best):
            best = domain
    return best


def merge_into_sites(
    sites: List[Dict[str, Any]], cookie_data: Dict[str, List[Dict[str, Any]]]
) -> Dict[str, List[Dict[str, Any]]]:
    """把 CookieCloud 的 cookie 合并写回每个站点（就地修改 sites）。

    返回 {"synced": [...], "unchanged": [...], "skipped": [...]}：
    synced 是真的写入了新 cookie 的站点，unchanged 是内容和原来一致的站点。
    """
    synced: List[Dict[str, Any]] = []
    unchanged: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    for site in sites:
        name = site.get("name") or "(未命名)"
        host = site_host(site)
        if not host:
            skipped.append({"site": name, "reason": "站点没填 base_url（或 rss_url），没法匹配 cookie"})
            continue
        value, domains, cookie_count = cookie_string_for_site(host, cookie_data)
        if not value:
            if (site.get("api_key") or "").strip():
                skipped.append({"site": name, "reason": "该站用 API Key，不需要 CookieCloud 的 cookie"})
            else:
                skipped.append(
                    {"site": name, "reason": f"CookieCloud 里没有 {host} 可用的 cookie（可能都已过期）"}
                )
            continue
        if value == (site.get("cookie") or ""):
            unchanged.append({"site": name, "host": host})
            continue
        site["cookie"] = value
        synced.append({"site": name, "host": host, "domains": domains, "cookies": cookie_count})

    return {"synced": synced, "unchanged": unchanged, "skipped": skipped}


def fingerprint(cookie_data: Dict[str, List[Dict[str, Any]]]) -> str:
    """整份 cookie 数据的指纹：只用来判断「CookieCloud 里的东西变了没」。"""
    payload = json.dumps(cookie_data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def state_path() -> Path:
    return data_dir() / _STATE_FILE


def read_state() -> Dict[str, Any]:
    """读自动同步状态；文件不存在或坏了都当空状态，不影响主流程。"""
    path = state_path()
    try:
        if not path.exists():
            return {}
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_state(**fields) -> Dict[str, Any]:
    """合并写入状态文件（原子替换），返回写后的完整状态。"""
    with _LOCK:
        state = read_state()
        state.update({k: v for k, v in fields.items() if v is not None})
        path = state_path()
        # 临时文件名带 pid：便携版同时开两个实例时，两边都在自动同步 / 用户手动点同步，
        # 固定叫 .tmp 会让一个进程的 json.dump 和另一个的 open(..., "w") 撞在一起，
        # 最后 replace 上来的可能是一份两种内容混着的坏 JSON，状态（上次同步时间/指纹）就丢了。
        tmp = path.with_name("%s.tmp-%d" % (path.name, os.getpid()))
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception:
            # 状态文件写失败只影响页面上的「上次同步」展示，不该让同步本身失败
            pass
        return state


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def record_check(hash_value: Optional[str] = None, skip_reason: str = "") -> None:
    """记录一次「到点检查过」：更新时间、数据指纹，以及本轮为什么没同步。"""
    write_state(
        last_check_at=now_text(),
        last_hash=hash_value,
        last_skip=skip_reason or "",
    )


def record_sync(
    hash_value: str,
    trigger: str,
    message: str,
    synced: int = 0,
    unchanged: int = 0,
    skipped: int = 0,
    ok: bool = True,
) -> None:
    """记录一次真正的同步结果（手动同步也走这里，自动同步的指纹才不会立刻又触发一次）。"""
    write_state(
        last_check_at=now_text(),
        last_sync_at=now_text(),
        last_hash=hash_value,
        last_skip="",
        last_result={
            "ok": bool(ok),
            "trigger": trigger,
            "message": message,
            "synced": int(synced),
            "unchanged": int(unchanged),
            "skipped": int(skipped),
        },
    )
