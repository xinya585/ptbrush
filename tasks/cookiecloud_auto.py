"""CookieCloud 自动同步任务。

调度器每 sync_interval 分钟调一次（周期在 Web 端改完即时生效），这里负责：
1. 开关没开 / 没配 UUID → 直接跳过；
2. 拉一次 CookieCloud，算出 cookie 数据指纹；
3. 按配置的触发条件判断这轮要不要真写：
   - always  到点就同步
   - changed CookieCloud 里的 cookie 内容变了（和上次看到的指纹比）
   - failed  有站点最近一次抓取提示 Cookie 失效
   - missing 有站点没填 Cookie，而 CookieCloud 里有它的登录态
4. 命中就把 cookie 合并写回站点（内容没变化的站点不重复写配置）。

状态（上次检查 / 上次同步 / 指纹 / 结果）写进 data/cookiecloud_state.json，
站点配置页的卡片上直接展示，不用翻日志。
"""
import re
from typing import Any, Dict, List, Tuple

from loguru import logger

from config.config import PTBrushConfig, site_domain_of
from ptsite.cookiecloud import DEFAULT_SERVER, cookie_domains, cookie_string_for_site, fetch_cookie_cloud
from ptsite.cookiecloud_sync import (
    fingerprint,
    merge_into_sites,
    now_text,
    read_state,
    record_check,
    record_sync,
    site_host,
    write_state,
)
from web.config_io import atomic_write, locked_update, read_raw

# 站点抓取失败时，只有这类提示才算「Cookie 失效」，网络超时之类的别瞎同步
_AUTH_HINT = re.compile(r"cookie|登录|失效|401|403|unauthor|forbidden", re.I)


def _site_key(site: Any) -> str:
    if isinstance(site, dict):
        return str(site.get("domain") or "") or site_host(site) or str(site.get("name") or "")
    from config.config import first_rss_url

    return (
        str(getattr(site, "domain", "") or "")
        or site_domain_of(
            getattr(site, "base_url", "") or first_rss_url(getattr(site, "options", None) or {})
        )
        or str(getattr(site, "name", "") or "")
    )


def _failed_sites(sites: List[Any]) -> List[str]:
    """最近一次抓取就失败、且失败原因是 Cookie/登录问题的站点名。"""
    try:
        from ptsite.store import latest_snapshots

        snapshots = latest_snapshots()
    except Exception as e:  # noqa: BLE001
        logger.debug(f"读取站点快照失败，跳过 Cookie 失效判断：{e}")
        return []

    hits: List[str] = []
    for site in sites:
        if (getattr(site, "api_key", "") or "").strip():
            continue
        snap = snapshots.get(_site_key(site)) or {}
        if not snap or snap.get("ok"):
            continue
        if _AUTH_HINT.search(str(snap.get("message") or "")):
            hits.append(str(getattr(site, "name", "") or _site_key(site)))
    return hits


def _missing_sites(sites: List[Any], cookie_data: Dict[str, List[Dict[str, Any]]]) -> List[str]:
    """还没填 Cookie、但 CookieCloud 里正好有这个站登录态的站点。"""
    hits: List[str] = []
    for site in sites:
        if (getattr(site, "api_key", "") or "").strip():
            continue
        if (getattr(site, "cookie", "") or "").strip():
            continue
        host = site_host(site)
        if not host:
            continue
        value, _domains, _count = cookie_string_for_site(host, cookie_data)
        if value:
            hits.append(str(getattr(site, "name", "") or host))
    return hits


def _decide(
    triggers: List[str],
    fp: str,
    state: Dict[str, Any],
    sites: List[Any],
    cookie_data: Dict[str, List[Dict[str, Any]]],
) -> Tuple[bool, str]:
    """返回 (这轮要不要同步, 命中的条件说明)。多个条件用「、」连起来。"""
    if "always" in triggers:
        return True, "定时"

    hits: List[str] = []
    if "changed" in triggers:
        last_hash = str((state or {}).get("last_hash") or "")
        if not last_hash or last_hash != fp:
            hits.append("CookieCloud 有更新")
    if "failed" in triggers:
        bad = _failed_sites(sites)
        if bad:
            hits.append(f"{len(bad)} 个站点 Cookie 失效")
    if "missing" in triggers:
        miss = _missing_sites(sites, cookie_data)
        if miss:
            hits.append(f"{len(miss)} 个站点缺少 Cookie")
    if hits:
        return True, "、".join(hits)
    return False, "没有命中触发条件"


def auto_sync() -> int:
    """按配置检查并同步一次，返回真正更新的站点数（0 表示没动）。"""
    cfg = PTBrushConfig()
    cc = cfg.cookiecloud
    if not cc or not cc.auto_sync:
        return 0

    server = (cc.server or "").strip() or DEFAULT_SERVER
    uuid = (cc.uuid or "").strip()
    if not uuid:
        logger.warning("CookieCloud 自动同步已开启，但还没填 UUID，跳过本轮")
        record_check(skip_reason="未填写 UUID")
        return 0

    try:
        data = fetch_cookie_cloud(server, uuid, cc.password or "")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"CookieCloud 自动同步跳过：拉取失败 {e}")
        write_state(last_check_at=now_text(), last_skip=f"拉取失败：{e}")
        return 0

    cookie_data = cookie_domains(data)
    if not cookie_data:
        record_check(skip_reason="CookieCloud 里没有 cookie_data（插件可能还没上传过）")
        return 0

    fp = fingerprint(cookie_data)
    triggers = list(cc.sync_triggers or [])
    sites = list(cfg.sites or [])
    hit, why = _decide(triggers, fp, read_state(), sites, cookie_data)
    if not hit:
        record_check(hash_value=fp, skip_reason=why)
        logger.debug(f"CookieCloud 自动同步：{why}")
        return 0

    raw = read_raw()
    raw_sites = raw.get("sites") or []
    if not raw_sites:
        record_check(hash_value=fp, skip_reason="还没有配置任何站点")
        return 0

    # 在配置锁内基于最新配置合并：这里只写 cookie 字段，但整份写回时若用早前的旧快照，
    # 用户这一分钟内在页面上保存的任何改动都会被抹掉。
    def _apply(latest):
        sites = latest.get("sites") or []
        if not sites:
            return {"synced": [], "unchanged": [], "skipped": []}
        result = merge_into_sites(sites, cookie_data)
        if result["synced"]:
            latest["sites"] = sites
            atomic_write(latest)
        return result

    result = locked_update(_apply)
    synced = len(result["synced"])
    unchanged = len(result["unchanged"])
    skipped = len(result["skipped"])

    if synced:
        message = f"已同步 {synced} 个站点"
        if unchanged:
            message += f"（{unchanged} 个无变化）"
        logger.info(f"CookieCloud 自动同步完成（{why}）：{message}")
    else:
        message = "没有站点的 cookie 需要更新"
        logger.debug(f"CookieCloud 自动同步无更新（{why}）")

    record_sync(fp, trigger=why, message=message, synced=synced, unchanged=unchanged, skipped=skipped)
    return synced
