"""站点管理接口。

三层数据分工：
- 配置：config.toml 的 [[sites]]，由 web.site_store 做单站增删改（不再整份覆盖）
- 运行数据：SQLite 里的 siteuserdata / sitestatistic / siteicon 三张表，按 domain 关联
- 流控：ptsite.throttle 的内存状态，按 domain 隔离

路由一览：
  GET    /api/sites                     站点列表（配置 + 最新快照 + 统计 + 图标）
  GET    /api/sites/support             支持的类型与字段说明
  GET    /api/sites/library             站点配置库里的「名称 → 域名」（新建站点下拉 + 自动填地址）
  GET    /api/sites/overview            仪表盘用的批量账号概览（兼容老接口）
  GET    /api/sites/icon?domain=        站点图标（base64 解码后直接返回二进制）
  POST   /api/sites                     新增
  PUT    /api/sites                     更新（body 里 old_domain 定位原站点）
  DELETE /api/sites/<key>               删除（key 可以是域名或站点名）
  POST   /api/sites/<key>/refresh       只刷新这一个站点的账号数据与图标
  POST   /api/sites/test                测试未保存的站点配置
"""
import base64
import json
import os
import threading
import time
from datetime import datetime, timedelta

from flask import Blueprint, Response, jsonify, request
from loguru import logger

from config.config import PTBrushConfig, first_rss_url, site_domain_of, validate_config_dict
from ptsite import TorrentFetch, site_type_options, throttle
from ptsite import store as site_store_db
from ptsite.profile import clear_cache, fetch_site_icon, fetch_site_profile, fetch_sites_overview, human_bytes
from web.auth import login_required
from web.config_io import atomic_write, config_lock, read_raw
from web.config_serializer import mask

from web.site_store import (
    SiteStoreError,
    build_site,
    delete_site,
    list_sites_raw,
    upsert_site,
)

api_sites_bp = Blueprint("api_sites", __name__)

# 站点编辑框里可改的 options 项：其余开关（pages / request_interval 等）留在 toml 里不暴露
_EDITABLE_OPTIONS = (
    "rss_url", "rss_fetch", "rss_detail_check", "rss_rows",
    # RSS 逐条核对前先用优惠历史筛（只给「促销只写在 promotion.php」的站开，默认关）
    "rss_promo_prefilter",
    "list_promo_fallback", "list_promo_max",
    "user_agent", "timeout", "request_interval", "pages",
    # 单站抓种周期（分钟）：0/空 = 每个抓种周期都抓；填了就以它为准
    "fetch_interval",
)


def _truthy(value, default: bool = True) -> bool:
    """配置开关归一：true/1/yes 为真，false/0/no/off 为假。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("", "0", "false", "no", "off", "否")


def _key_of(site) -> str:
    explicit = str(getattr(site, "domain", "") or "")
    if explicit:
        return explicit
    return site_domain_of(getattr(site, "base_url", "") or "") or str(getattr(site, "name", "") or "")


def _find_site(key: str):
    """按域名或站点名找配置里的站点。"""
    sites = PTBrushConfig().sites or []
    for site in sites:
        if _key_of(site) == key or str(site.name or "") == key:
            return site
    return None


def _status_of(site, snapshot) -> str:
    if not getattr(site, "enabled", True):
        return "disabled"
    if not snapshot:
        return "unknown"
    return "ok" if snapshot.get("ok") else "error"


def _opt_int(options: dict, key: str, default: int = 0) -> int:
    """options 里的任意值转 int；写错值退回默认，别把整个接口打成 500。

    options 是自由字典（toml 里手改、老版本遗留、别的分支写进来的键都算），
    pages = "10页"、rss_rows = true 这类值以前会直接抛 ValueError，
    GET /api/sites 整页报「读取站点失败」，用户连改回配置的入口都没有。
    """
    value = options.get(key)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _opt_float(options: dict, key: str, default: float = 0.0) -> float:
    """同上，转 float。"""
    value = options.get(key)
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int_or(value, default: int = 0) -> int:
    """任意值转 int，转不动退回默认：适配器解析出的「12 个」「12.5」不该带崩整份结果。"""
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float_or(value, default: float = 0.0) -> float:
    """同上，转 float。"""
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _site_payload(site, snapshot=None, statistic=None) -> dict:
    """单站返回给前端的完整视图（配置 + 运行数据）。"""
    domain = _key_of(site)
    options = dict(site.options or {})
    snap = snapshot or {}
    daily_used = _daily_add_used()
    secret_headers = []
    for h in site.headers or []:
        key = getattr(h, "key", "") or (h.get("key") if isinstance(h, dict) else "")
        if not key:
            continue
        secret_headers.append({
            "key": key,
            "value": (getattr(h, "value", "") or (h.get("value") if isinstance(h, dict) else "") or ""),
        })

    # 上传限速：默认 100 MiB/s，0 表示跟随全局（None 视为默认值）
    _upload_limit = getattr(site, "upload_limit", None)
    upload_limit = 100.0 if _upload_limit is None else float(_upload_limit)

    # 超时：没配这项时回运行时的真实默认值（BaseSiteSpider 用 30 秒）。
    # 以前回 0，站点卡片上写着「超时 0 = 不限制」，实际请求却在 30 秒后超时。
    # options 是自由字典，写错值不能把整个列表打成 500，退回默认值即可。
    try:
        timeout_value = int(options["timeout"]) if options.get("timeout") is not None else 30
    except (TypeError, ValueError):
        timeout_value = 30

    def rss_list_of(opts: dict) -> list:
        """options.rss_urls 归一成地址列表（单个字符串按一条处理，空串丢掉）。"""
        multi = opts.get("rss_urls")
        if isinstance(multi, str):
            multi = [multi]
        return [str(x).strip() for x in multi if str(x).strip()] if isinstance(multi, (list, tuple)) else []

    rss_multi = rss_list_of(options)
    return {
        # ---- 配置 ----
        "domain": domain,
        # 稳定键给前端当选择项用（参与刷流的站点、下载器别名联动），
        # 和 /api/config 里的 key 保持同一个值，避免前端从 base_url 推导出 zp.m-team.io
        "key": domain,
        "name": site.name,
        "type": site.type or "",
        "base_url": site.base_url or "",
        "url": site.base_url or first_rss_url(options),
        # rss_url 给单地址（含「rss_urls 的第一条」），rss_urls 原样列出多地址供界面展示：
        # 只配多地址的站点以前这两项全空，编辑框看着像「没填 RSS 地址」
        "rss_url": first_rss_url(options),
        "rss_urls": rss_multi,
        "rss_multi_count": len(rss_multi),
        "priority": int(site.priority or 0),
        "enabled": bool(site.enabled),
        "public": bool(getattr(site, "public", False)),
        "proxy": bool(getattr(site, "proxy", False)),
        "filter": getattr(site, "filter", "") or "",
        "note": getattr(site, "note", "") or "",
        "downloader": site.downloader or "",
        "save_path": site.save_path or "",
        "upload_limit": upload_limit,
        "user_agent": options.get("user_agent") or "",
        # 见上面的 timeout_value：未配置 = 运行时的 30 秒，不是 0
        "timeout": timeout_value,
        "request_interval": _opt_float(options, "request_interval", 0.0),
        "pages": _opt_int(options, "pages", 0),
        # RSS 抓种：填了 rss_url 时默认用 RSS 当种子来源，cookie 只用来核对详情
        "rss_fetch": _truthy(options.get("rss_fetch"), True),
        "rss_detail_check": _truthy(options.get("rss_detail_check"), True),
        "rss_rows": _opt_int(options, "rss_rows", 0),
        # RSS 逐条核对前先用优惠历史筛（默认关）：省掉非免费条目的详情页请求
        "rss_promo_prefilter": _truthy(options.get("rss_promo_prefilter"), False),
        # 列表页 + 优惠历史兜底（默认关）：RSS 窗口外的免费种靠列表页补，逐颗读 promotion.php
        "list_promo_fallback": _truthy(options.get("list_promo_fallback"), False),
        "list_promo_max": _opt_int(options, "list_promo_max", 0),
        # 单站抓种周期（分钟）：0 表示跟随全局抓种节奏
        "fetch_interval": _opt_int(options, "fetch_interval", 0),
        "limit_seconds": int(getattr(site, "limit_seconds", 0) or 0),
        "limit_interval": int(getattr(site, "limit_interval", 0) or 0),
        "limit_count": int(getattr(site, "limit_count", 0) or 0),
        # 访问频率模式："" = 默认（三项都 0 时按 3 秒间隔），custom = 完全按三项（全 0 即不限速）
        "limit_mode": str(getattr(site, "limit_mode", "") or ""),
        # 每日加种配额：本站每 24 小时最多加几个种，0 = 不启用（用户自己填数字）
        "daily_add_limit": int(getattr(site, "daily_add_limit", 0) or 0),
        # 站点体积配额（GiB）：本站合计占用上限，0 = 跟随刷流配置里的默认值/不限
        "site_quota": float(getattr(site, "site_quota", 0) or 0),
        # 体积配额三态："" = 跟随默认，custom = 用上面的数字，unlimited = 本站不限
        "site_quota_mode": str(getattr(site, "site_quota_mode", "") or ""),
        # 下载器里本站当前已占体积（GiB），取自最近一次刷流报告；没有报告时为 None
        "site_used_gb": _site_used_gb().get(site.name),
        # 近 24 小时本站已加种数（和刷流闸同一张 seedmeta 表，口径一致）
        "daily_add_used": int(daily_used.get(site.name, 0)),
        # 凭据不在列表接口里回显：列表接口会被日志、截图、浏览器缓存带走，
        # 公网映射时等于把整站 Cookie 摊在明面上。这里只报「有没有」，
        # 明文走 GET /api/sites/<key>/secret，编辑框打开时才按需取一次。
        "cookie": "",
        "api_key": "",
        "token": "",
        "headers": [{"key": h["key"], "value": mask(h["value"])} for h in secret_headers],
        "has_cookie": bool(site.cookie),
        "has_api_key": bool(site.api_key),
        "has_token": bool(getattr(site, "token", "") or ""),
        # ---- 运行数据（来自 SQLite，按 domain 关联）----
        "username": snap.get("username", ""),
        "user_level": snap.get("user_level", ""),
        "uploaded": human_bytes(snap.get("upload")) if snap.get("upload") is not None else "",
        "downloaded": human_bytes(snap.get("download")) if snap.get("download") is not None else "",
        "ratio": ("%.3f" % snap["ratio"]) if snap.get("ratio") is not None else "",
        # 站点接口不给做种数时（馒头 member/profile 就没有）退回 qB 实际做种数
        "seeding": snap.get("seeding") or _qb_seed_stats().get(site.name, {}).get("seeding", 0),
        "leeching": snap.get("leeching", 0),
        "uploaded_bytes": snap.get("upload", 0),
        "downloaded_bytes": snap.get("download", 0),
        "status": _status_of(site, snap),
        "message": snap.get("message", ""),
        "updated_at": snap.get("updated_at", ""),
        "icon": _icon_url(domain),
        # 站名来源与库里叫法：编辑弹窗据此显示「名字跟随站点库」并提供「用库名」
        "name_source": str(getattr(site, "name_source", "") or ""),
        "library_name": _library_name(domain),
        "statistic": statistic or {},
        "cooldown": int(throttle.cooldown_left(domain)),
    }


def _library_name(domain: str) -> str:
    """站点库里这个站的中文名（取不到返回空串）。

    走 library_lookup：库里按子域名入口收录的站（pt.luckpt.de），
    配置侧的站点键（luckpt.de）也能查到库名，编辑弹窗才给得出「用库名」。
    """
    try:
        from tasks.predessert import library_lookup

        entry = library_lookup(domain)
        return str((entry or {}).get("name") or "")
    except Exception:  # noqa: BLE001
        return ""


_QB_SEED_CACHE: dict = {"ts": 0.0, "data": {}}

# 每日加种数：{站点名: 近24小时已加颗数}，30 秒缓存，站点页一次请求只查一遍库
_DAILY_USED_CACHE: dict = {"ts": 0.0, "data": {}}


def _daily_add_used() -> dict:
    """近 24 小时各站加种成功数。

    直接复用刷流闸的计数函数（同一张加种流水表、同一个滚动窗口），
    界面上的「今日已加」和真正拦截时的计数保证一致；手动同步 qB 补记、
    以及删种都不影响这个数。
    """
    now = time.time()
    if now - float(_DAILY_USED_CACHE.get("ts") or 0) < 30:
        return _DAILY_USED_CACHE.get("data") or {}
    data: dict = {}
    try:
        # 延迟导入：api_sites 在应用初始化时就会被导入，模块级互相引用会成环
        from tasks.services import site_daily_used

        data = site_daily_used()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"统计站点每日加种数失败（界面显示 0）: {e}")
        data = {}
    _DAILY_USED_CACHE["ts"] = now
    _DAILY_USED_CACHE["data"] = data
    return data


# 站点体积占用：{站点名: 已占 GiB}，读刷流报告里的现成结果（不额外打 qB），60 秒缓存
_SITE_USED_CACHE: dict = {"ts": 0.0, "data": {}}


def _site_used_gb() -> dict:
    """各站当前体积占用（GiB），直接取刷流报告里算好的 site_usage。

    站点页只是展示，没必要为它每开一次页面就打一遍下载器；刷流每轮已经统计过，
    报告落地后这里读文件即可。报告还没有或过期，就返回空，界面按「未知」显示。
    """
    now = time.time()
    if now - float(_SITE_USED_CACHE.get("ts") or 0) < 60:
        return _SITE_USED_CACHE.get("data") or {}
    data: dict = {}
    try:
        import json

        from paths import data_dir

        payload = json.loads((data_dir() / "brush_report.json").read_text(encoding="utf-8"))
        for row in payload.get("site_usage") or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("site") or "")
            if not name:
                continue
            # 单行脏值不能把整张占用表清空：以前 float("x") 一抛，外层 except 把 data
            # 整个置空，站点页所有站的「已占体积」一起变「未知」，看着像报告没了。
            try:
                data[name] = float(row.get("used_gb") or 0)
            except (TypeError, ValueError, AttributeError):
                continue
    except Exception:  # noqa: BLE001
        data = {}
    _SITE_USED_CACHE["ts"] = now
    _SITE_USED_CACHE["data"] = data
    return data


def _qb_seed_stats() -> dict:
    """qB 里按站点聚合的做种数与做种量；30 秒缓存，站点页一次请求只打一遍 qB。"""
    now = time.time()
    if now - float(_QB_SEED_CACHE.get("ts") or 0) < 30:
        return _QB_SEED_CACHE.get("data") or {}
    data: dict = {}
    qbs: list = []
    try:
        from tasks.services import QBTorrentService

        svc = QBTorrentService()
        qbs = list(getattr(svc, "_qbs", None) or [])
        for qb in qbs:
            # 一台下载器掉线只该少这一台的数，不能把其它台上真实做种的站点一起打成 0
            # （站点页「做种数」在站点接口不给该字段时就是靠这里兜底的：馒头等站的
            # 做种数会整列变 0，看着像种子全没了，而且这里 30 秒缓存会把这个 0 留住）
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                logger.warning(f"站点页统计做种时读取下载器失败，跳过该下载器: {e}")
                continue
            for t in torrents:
                name = str(t.site or "")
                if not name:
                    continue
                agg = data.setdefault(name, {"seeding": 0, "seeding_size": 0})
                # progress / total_size 也可能被别的适配器写成怪值：单颗脏值只该少了
                # 它自己那一颗，不该让整张聚合表被外层 except 清空（所有站一起变 0）
                if _float_or(getattr(t, "progress", 0)) >= 1.0:
                    agg["seeding"] += 1
                    agg["seeding_size"] += _int_or(getattr(t, "total_size", 0))
    except Exception:
        data = {}
    finally:
        # 这批客户端是临时建的（构造函数里就已经登录），查完必须登出：站点页和仪表盘
        # 每 30 秒就会新建一批，不登出的话 qB 侧的会话只能等它自己重启才清，
        # 一天下来几千个死会话堆在那台下载器里。
        for qb in qbs:
            try:
                qb.close()
            except Exception as e:  # noqa: BLE001
                logger.debug(f"站点页统计做种后关闭下载器会话失败（忽略）: {e}")
    _QB_SEED_CACHE["ts"] = now
    _QB_SEED_CACHE["data"] = data
    return data


def _icon_url(domain: str) -> str:
    """图标地址带版本号，换图标后不会命中浏览器旧缓存（拼法统一在 ptsite.store.icon_url）。"""
    return site_store_db.icon_url(domain)


def _all_site_payloads() -> list:
    cfg = PTBrushConfig()
    sites = cfg.sites or []
    snapshots = site_store_db.latest_snapshots()
    payloads = []
    for site in sites:
        domain = _key_of(site)
        statistic = site_store_db.statistic_of(domain)
        payloads.append(_site_payload(site, snapshots.get(domain), statistic))
    # 卡片默认按中文站名升序（优先级设置已下线，排序只在页面上做）
    payloads.sort(key=lambda x: str(x["name"] or ""))
    return payloads


# ----------------------------------------------------------------- 读接口
@api_sites_bp.route("/api/sites", methods=["GET"])
@login_required
def sites_list():
    """站点列表：配置 + 每个站最近一次快照 + 健康统计。"""
    try:
        payloads = _all_site_payloads()
    except Exception as e:
        logger.exception("读取站点列表失败")
        return jsonify({"error": f"读取站点失败：{e}"}), 500
    return jsonify({"sites": payloads, "total": len(payloads)})


@api_sites_bp.route("/api/sites/support", methods=["GET"])
@login_required
def sites_support():
    """支持的解析器类型 + 编辑框字段说明（前端拿来渲染下拉与提示）。"""
    return jsonify(
        {
            "types": site_type_options(),
            "editable_options": list(_EDITABLE_OPTIONS),
            "limit_help": {
                "limit_seconds": "相邻两次请求的最小间隔（秒）；打开自定义后填 0 才是不限",
                "limit_interval": "统计窗口长度（秒），和下面的次数一起生效",
                "limit_count": "窗口内允许的最大请求数，0 = 不限",
                "limit_mode": "访问频率模式：关掉时按默认 3 秒间隔，custom = 完全按三项（全 0 即不限速）",
                "daily_add_limit": "本站每 24 小时最多往下载器加几个种子（用户自定义），0 = 不启用",
                "site_quota": "本站种子在下载器里合计占用的体积上限（GiB），0 = 不单独限制、跟随刷流配置的默认值",
                "site_quota_mode": "体积配额三态：跟随默认 / 本站不限 / 自定义（自定义时用上面的数字）",
            },
        }
    )


_LIB_TYPE = {
    # 站点库里 schema 写法五花八门：同一种程序有几个名字，NexusPHP 的站还会标成
    # 各自站点的专属 schema（ttg / hdsky / chdbits…）。这里统一归到本程序的四个适配器上，
    # 认不出来的留空，前端就不替用户选解析方式。
    "nexusphp": "nexusphp",
    "ttg": "nexusphp",
    "hdsky": "nexusphp",
    "chdbits": "nexusphp",
    "u2": "nexusphp",
    "opencd": "nexusphp",
    "zhuque": "nexusphp",
    "pt52pt": "nexusphp",
    "attendance_captcha": "nexusphp",
    "mteam": "mteam",
    "m-team": "mteam",
    "mtorrent": "mteam",
    "peergo": "peergo",
    "rousi": "peergo",
    "gazelle": "gazelle",
    "dicmusic": "gazelle",
    "dic": "gazelle",
}
# 少数库条目没写 schema，按站点 id 兜一下（这几个是明确非 NexusPHP 的）
_LIB_SID_TYPE = {
    "dic": "gazelle",
    "mteam": "mteam",
    "rousi": "peergo",
}


@api_sites_bp.route("/api/sites/library", methods=["GET"])
@login_required
def sites_library():
    """站点配置库（pre-dessert-sites）里的站：名称、域名、备用域名、解析方式。

    前端「新建站点」的站点名称下拉用它：选中名字顺手把地址与解析方式填上，
    省掉用户去站点里翻域名这一步。已配置的站标 added=True，页面里给个「已添加」提示，
    但仍可选中（有的是要按备用域名再加一份配置）。
    """
    try:
        from tasks.predessert import library_groups
    except Exception as e:
        logger.exception("读取站点库失败")
        return jsonify({"error": f"站点库读不到：{e}", "sites": [], "total": 0}), 500
    try:
        groups = library_groups() or []
    except Exception as e:
        logger.exception("读取站点库失败")
        return jsonify({"error": f"站点库读不到：{e}", "sites": [], "total": 0}), 500
    try:
        configured = {_key_of(s) for s in (PTBrushConfig().sites or [])}
    except Exception:
        configured = set()
    items = []
    for g in groups:
        domain = str(g.get("domain") or "")
        sid = str(g.get("sid") or "").strip().lower()
        schema = str(g.get("schema") or "").strip().lower()
        items.append(
            {
                "sid": g.get("sid") or "",
                "name": g.get("name") or "",
                "domain": domain,
                "aliases": list(g.get("aliases") or []),
                "type": _LIB_TYPE.get(schema) or _LIB_SID_TYPE.get(sid, ""),
                "schema": g.get("schema") or "",
                "added": bool(domain) and (domain in configured or site_domain_of(domain) in configured),
            }
        )
    # 按站名排（中文按 pinyin 没法在纯 Python 里做，交给前端按中文排序；这里给稳定顺序）
    items.sort(key=lambda x: (str(x["name"] or ""), str(x["domain"] or "")))
    return jsonify({"sites": items, "total": len(items)})


@api_sites_bp.route("/api/sites/icon", methods=["GET"])
@login_required
def sites_icon():
    """站点图标：直接返回图片二进制（浏览器按 content-type 渲染）。"""
    domain = (request.args.get("domain") or "").strip()
    record = site_store_db.icon_record(domain)
    if not record:
        # 站点库里收录、但本机还没配置的站点：直接从站点库文件取图标
        try:
            from tasks.predessert import library_icon

            hit = library_icon(domain)
        except Exception:
            hit = None
        if not hit:
            # 站点库也缺图的站：短缓存一下，别每次打开广场都重复打 404
            miss = Response(status=404)
            miss.headers["Cache-Control"] = "public, max-age=600"
            return miss
        content, mime = hit
        resp = Response(content, mimetype=mime)
        resp.headers["Cache-Control"] = "public, max-age=21600"
        return resp
    try:
        content = base64.b64decode(record["base64"])
    except Exception:
        bad = Response(status=404)
        bad.headers["Cache-Control"] = "public, max-age=600"
        return bad
    resp = Response(content, mimetype=record.get("mime") or "image/x-icon")
    # 地址里的 v 是图标内容指纹：对得上就长缓存；没带 v（老页面、参数广场这类自己拼的
    # 地址）或 v 已过期（刚换过 logo）时必须回源校验，否则换完图标还能看到旧图一小时。
    if (request.args.get("v") or "").strip() == site_store_db.icon_version(domain):
        resp.headers["Cache-Control"] = "public, max-age=3600"
    else:
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@api_sites_bp.route("/api/sites/predessert", methods=["GET"])
@login_required
def predessert_status():
    """GET /api/sites/predessert —— 上一次「站点配置库」更新结果（含适配规则变化）。"""
    try:
        from tasks.predessert import maybe_update_async, read_report

        # 打开站点页顺带检查：距上次同步超过 3 天就后台跑一次（定时任务仍兜底）
        triggered = maybe_update_async()
        report = read_report()
    except Exception as e:  # noqa: BLE001
        return jsonify({"available": False, "error": str(e)}), 500
    return jsonify({"available": bool(report), "report": report, "background": triggered})


@api_sites_bp.route("/api/sites/predessert/sync", methods=["POST"])
@login_required
def predessert_sync():
    """POST /api/sites/predessert/sync —— 立即更新一次（平时由计划任务每周一 04:19 跑）。"""
    try:
        from tasks.predessert import update_library

        report = update_library(reason="手动触发")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"手动更新站点配置库失败：{e}")
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": bool(report.get("ok")), "report": report})


@api_sites_bp.route("/api/sites/overview", methods=["GET"])
@login_required
def sites_overview():
    """GET /api/sites/overview?refresh=1
    仪表盘用的批量账号概览；refresh=1 强制忽略缓存重新抓取。
    """
    force = request.args.get("refresh") in ("1", "true", "yes")
    if force:
        clear_cache()
    try:
        cfg = PTBrushConfig()
    except Exception as e:
        return jsonify({"error": f"读取配置失败：{e}"}), 500

    sites = cfg.sites or []
    if not sites:
        return jsonify({"sites": [], "message": "尚未配置任何站点"})

    rows = fetch_sites_overview(sites, force=force)
    snapshots = site_store_db.latest_snapshots()
    for row in rows:
        row["icon"] = _icon_url(row.get("domain", ""))
        row["cooldown"] = int(throttle.cooldown_left(row.get("domain", "")))
        snap = snapshots.get(row.get("domain", "")) or {}
        # 快照抓成功就用快照，哪怕流量是 0：零流量（新号、纯下载站）是**已知的 0**，
        # 以前按真值判断，0 会被当成「没有数据」回落实时抓取，于是同一站点在仪表盘
        # 显示「—」、在站点页却显示「0 B」。只有快照缺失或抓取失败（ok=False）才回落，
        # 而实时值是站点页面原文（"99.312 TB"），要按界面口径重排一次。
        if snap.get("ok"):
            row["uploaded"] = human_bytes(snap.get("upload"))
            row["downloaded"] = human_bytes(snap.get("download"))
        else:
            # 回落值也可能什么都没有（实时抓取同样失败）：给个「—」，别留空格子
            row["uploaded"] = site_store_db.size_text(row.get("uploaded", "")) or "—"
            row["downloaded"] = site_store_db.size_text(row.get("downloaded", "")) or "—"
    return jsonify({"sites": rows})


# ----------------------------------------------------------------- 写接口
def _bad_request(message: str, status: int = 400):
    return jsonify({"error": message}), status


@api_sites_bp.route("/api/sites", methods=["POST"])
@login_required
def sites_create():
    """新增站点：校验域名 / 站点名唯一后写进 [[sites]]。"""
    payload = request.get_json(silent=True) or {}
    try:
        site = upsert_site(payload)
    except SiteStoreError as e:
        return _bad_request(str(e))
    except Exception as e:
        logger.exception("新增站点失败")
        return _bad_request(f"新增站点失败：{e}", 500)
    logger.info(f"新增站点：{site.get('name')}（{site.get('domain') or site.get('base_url')}）")
    # 新增后顺手抓一次账号数据和图标，卡片不用空着等定时任务
    refreshed = _refresh_one(site.get("domain") or site.get("name"))
    return jsonify({"ok": True, "site": refreshed or site})


@api_sites_bp.route("/api/sites", methods=["PUT"])
@login_required
def sites_update():
    """更新站点：body 里的 old_domain 用来定位原站点（支持改名和换域名）。"""
    payload = request.get_json(silent=True) or {}
    old_key = str(payload.pop("old_domain", "") or payload.get("domain", "") or "")
    if not old_key:
        return _bad_request("缺少 old_domain，无法定位要更新的站点")
    old_name = ""
    old_domain = ""
    for item in list_sites_raw():
        if _raw_domain(item) == old_key or str(item.get("name") or "") == old_key:
            old_name = str(item.get("name") or "")
            old_domain = _raw_domain(item)
            break
    try:
        site = upsert_site(payload, old_domain=old_key)
    except SiteStoreError as e:
        return _bad_request(str(e))
    except Exception as e:
        logger.exception("更新站点失败")
        return _bad_request(f"更新站点失败：{e}", 500)
    new_name = str(site.get("name") or "")
    if old_name and new_name and old_name != new_name:
        _migrate_site_name(old_name, new_name)
    # 换域名（换镜像 / 站点迁域名）时，域名键就是「参与刷流的站点」里的那一项：
    # 不迁的话这一项会指向已经不存在的旧域名，该站从此静默不参与刷流，
    # 站点卡片上的勾也变成未选，用户要挨个站重新勾一次才能恢复。
    new_domain = _raw_domain(site)
    if old_domain and new_domain and old_domain != new_domain:
        _migrate_site_domain(old_domain, new_domain)
    logger.info(f"更新站点：{site.get('name')}（{site.get('domain') or site.get('base_url')}）")
    refreshed = _refresh_one(site.get("domain") or site.get("name"))
    return jsonify({"ok": True, "site": refreshed or site, "renamed": bool(old_name and new_name and old_name != new_name)})


def _migrate_site_name(old_name: str, new_name: str) -> None:
    """站点改名后把各处按「站点名」存的引用一起迁走。

    站点名是统计、配额、加种流水、删种记录、失败退避、RSS 轮次分组的键；
    只改 config.toml 的话，改名后的站近 24h 加种数、体积占用、删种历史全部归零，
    旧名字还会留在仪表盘上变成一条查不到配置的孤儿记录。
    """
    if not old_name or not new_name or old_name == new_name:
        return
    # 1) 配置：参与刷流的站点列表
    try:
        with config_lock():
            raw = read_raw()
            brush = dict(raw.get("brush") or {})
            targets = [str(t) for t in (brush.get("target_sites") or [])]
            if old_name in targets:
                brush["target_sites"] = [new_name if t == old_name else t for t in targets]
                raw["brush"] = brush
                atomic_write(raw)
                logger.info(f"站点改名迁移：参与刷流列表 {old_name} → {new_name}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"站点改名迁移「参与刷流列表」失败（跳过）: {e}")

    # 2) 运行库：所有按站点名分组的表
    try:
        from db import (
            BrushAddLog,
            BrushDelRecord,
            BrushFailRecord,
            SeedMeta,
            Torrent,
            TorrentDayDl,
        )
        for model in (Torrent, SeedMeta, BrushAddLog, TorrentDayDl, BrushDelRecord, BrushFailRecord):
            try:
                moved = model.update(site=new_name).where(model.site == old_name).execute()
                if moved:
                    logger.info(f"站点改名迁移：{model.__name__} {moved} 行 {old_name} → {new_name}")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"站点改名迁移 {model.__name__} 失败（跳过）: {e}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"站点改名迁移运行库失败（跳过）: {e}")

    # 3) RSS 轮次记录以站点名为键，不迁会让该站 RSS 锁失效一轮
    try:
        from tasks.services import _load_rss_round, _rss_round_file

        rounds = _load_rss_round()
        if old_name in rounds:
            rounds[new_name] = rounds.pop(old_name)
            # 和 BrushService._write_rss_round 一样原子替换：刷流线程随时在读这份文件，
            # 直接 write_text 会先截断再写，撞上读的瞬间就变成「没有轮次」而放开选种。
            path = _rss_round_file()
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(rounds, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
            logger.info(f"站点改名迁移：RSS 轮次记录 {old_name} → {new_name}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"站点改名迁移 RSS 轮次失败（跳过）: {e}")

    # 3.5) 抓种状态里的站点键：单站抓种周期读的就是它。改名不迁的话该站会被当成
    # 「从没抓过」，刚设的长周期立刻失效、下一轮就抓，旧名字还留一条孤儿记录。
    try:
        from tasks.services import migrate_fetch_state_site_name

        migrate_fetch_state_site_name(old_name, new_name)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"站点改名迁移抓种状态失败（跳过）: {e}")

    # 4) qB 站点标签：放后台做，别让一次改名卡住接口；失败只影响标签显示
    threading.Thread(
        target=_retag_site_async, args=(old_name, new_name), name="site-retag", daemon=True
    ).start()


def _retag_site_async(old_name: str, new_name: str) -> None:
    """把 qB 里旧站点标签换成新站点标签（新标签也要加，否则仪表盘按标签统计会漏）。"""
    try:
        from qbittorrent import QBittorrent

        cfg = PTBrushConfig()
        category = getattr(cfg.brush, "qb_category", "ptbrush")
        for dl in cfg.downloader_list():
            try:
                qb = QBittorrent(
                    dl.url, dl.username, dl.password, dl.auth_type,
                    dl.api_key, dl.save_path, category,
                )
                infos = qb.qb.torrents_info(category=category) or []
                hashes = [
                    str(i.get("hash"))
                    for i in infos
                    if old_name in [t.strip() for t in str(i.get("tags") or "").split(",")]
                ]
                if not hashes:
                    continue
                qb.qb.torrents_add_tags(tags=new_name, torrent_hashes=hashes)
                qb.qb.torrents_remove_tags(tags=old_name, torrent_hashes=hashes)
                logger.info(f"站点改名迁移：{len(hashes)} 颗种子标签 {old_name} → {new_name}")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"迁移下载器标签失败（{dl.url}，跳过）: {e}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"站点改名迁移下载器标签失败（跳过）: {e}")


def _migrate_site_domain(old_domain: str, new_domain: str) -> None:
    """站点换域名后，把「参与刷流的站点」里的旧域名键换成新域名键。

    选择项存的是 domain（site_key），换域名后旧键就再也对不上任何站点：
    targets_site() 会判成「不参与」，该站从此不抓种、不刷流，界面上也只是一句
    「未参与」，很容易被当成站点自己失效。这里按旧键原地替换，顺带去重。
    """
    if not old_domain or not new_domain or old_domain == new_domain:
        return
    try:
        with config_lock():
            raw = read_raw()
            brush = dict(raw.get("brush") or {})
            targets = [str(t) for t in (brush.get("target_sites") or [])]
            # 注意：这里不能用 return 提前退出函数。没参与刷流的站点（target_sites 是空的
            # 「全部参与」，或者用户压根没勾它）本来就不在列表里，但下面的搜片开关、
            # 账号快照/统计/图标同样按域名键存，一样要迁——以前这里直接 return，
            # 非刷流站换域名后快照变「未抓取」、图标空白、统计归零、搜片开关失效。
            if old_domain in targets:
                out: list = []
                for t in targets:
                    value = new_domain if t == old_domain else t
                    if value and value not in out:
                        out.append(value)
                brush["target_sites"] = out
                raw["brush"] = brush
                atomic_write(raw)
                logger.info(f"站点换域名迁移：参与刷流列表 {old_domain} → {new_domain}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"站点换域名迁移「参与刷流列表」失败（跳过）: {e}")
    # 搜片开关也按域名键存、没记录的站点默认参与：不搬的话用户在搜片里关掉的站，
    # 换个域名就自己又开了。
    try:
        from web import search_store

        search_store.rename_site_domain(old_domain, new_domain)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"站点换域名迁移「搜片开关」失败（跳过）: {e}")
    # 账号快照 / 健康统计 / 图标三张表也以域名为主键：不搬会让卡片先变「未抓取」、
    # 图标空白、统计从 0 重算。
    try:
        from ptsite.store import rename_domain

        rename_domain(old_domain, new_domain)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"站点换域名迁移「快照/统计/图标」失败（跳过）: {e}")


def _sync_references(domain: str, name: str) -> str:
    """删站点后清掉引用：刷流选择项里如果有它，一并剔除（引用清理）。

    返回一句给界面看的说明，空串表示没有额外影响。
    """
    note = ""
    with config_lock():
        raw = read_raw()
        brush = dict(raw.get("brush") or {})
        targets = list(brush.get("target_sites") or [])
        cleaned = [t for t in targets if str(t) not in (domain, name)]
        changed = cleaned != targets
        if changed:
            brush["target_sites"] = cleaned
            logger.info(f"已从「参与刷流的站点」里移除 {domain or name}（剩 {len(cleaned)} 个）")
        # 空列表的语义是「全部站点参与」。删掉的正好是名单里最后一个站、而配置里还剩别的站时，
        # 留成空列表会把「只刷这几个」直接翻成「全都刷」：那些用户根本没勾的站会从下一轮起
        # 开始被抓种、加种，悄悄占下载位和流量。这种收窄改成「一个都不参与」，让用户自己回去勾。
        # 配置里一个站都不剩时不改：那时空列表本来就等于不刷任何站，留着空还能让后加的站直接参与。
        # 剩下的站点：把被删的这个自己排除掉。调用方（sites_delete）先删配置再清引用，
        # 正常不会读到它；这里再排一次，函数单独被调用时结论也一致。
        remaining = [
            s for s in (raw.get("sites") or [])
            if isinstance(s, dict)
            and _raw_domain(s) != domain
            and str(s.get("name") or "") != name
        ]
        if (not cleaned and targets and remaining
                and not bool(brush.get("target_none"))):
            brush["target_none"] = True
            changed = True
            note = (
                "参与刷流的名单里没有别的站点了，已改成「没有站点参与刷流」"
                "（否则会翻成「全部站点都刷」）。要刷别的站，请到站点页把它们勾上。"
            )
            logger.warning(
                f"删除 {domain or name} 后参与刷流名单会变空，已改成「没有站点参与」，避免变成全站参与"
            )
        if changed:
            raw["brush"] = brush
            atomic_write(raw)
    return note


@api_sites_bp.route("/api/sites/<path:key>", methods=["DELETE"])
@login_required
def sites_delete(key: str):
    """删除站点（key 可以是域名，也可以是站点名）。"""
    try:
        removed = delete_site(key)
    except SiteStoreError as e:
        return _bad_request(str(e))
    except Exception as e:
        logger.exception("删除站点失败")
        return _bad_request(f"删除站点失败：{e}", 500)
    # 键的算法必须和 site_store._domain_of / _raw_domain 一致：显式 domain 优先，
    # 其次从 base_url（没有就用 rss_url）推导，最后才退回站点名。
    # 以前这里先按 base_url 推导，配了显式 domain（换镜像但仍用旧域名当键）的站点
    # 删掉后，它在「参与刷流的站点」里的旧键不会被清掉，留一条对不上任何站点的悬空项，
    # 接口回的 removed.domain 也和前端卡片上的键不一致。
    domain = _raw_domain(removed) or str(removed.get("name") or "")
    note = _sync_references(domain, str(removed.get("name") or ""))
    logger.info(f"已删除站点：{removed.get('name')}（{domain or key}）")
    return jsonify({"ok": True, "removed": {"name": removed.get("name"), "domain": domain}, "note": note})


def _refresh_one(key: str) -> dict:
    """抓单个站点：账号数据 + 图标，返回它在列表里的完整视图。"""
    if not key:
        return {}
    site = _find_site(key)
    if site is None:
        return {}
    domain = _key_of(site)
    clear_cache()
    try:
        fetch_site_profile(site, persist=True)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"刷新站点 {site.name} 账号数据失败：{e}")
    try:
        fetch_site_icon(site)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"刷新站点 {site.name} 图标失败：{e}")

    snapshot = site_store_db.latest_snapshots().get(domain)
    statistic = site_store_db.statistic_of(domain)
    return _site_payload(site, snapshot, statistic)


@api_sites_bp.route("/api/sites/<path:key>/refresh", methods=["POST"])
@login_required
def sites_refresh(key: str):
    """只刷新这一个站点，不惊动其它站。"""
    site = _find_site(key)
    if site is None:
        return _bad_request(f"没有找到站点：{key}", 404)
    data = _refresh_one(key)
    if not data:
        return _bad_request("刷新失败", 500)
    logger.info(f"已刷新站点：{data['name']}（{data['status']}｜{data.get('message') or '正常'}）")
    return jsonify({"ok": True, "site": data})


@api_sites_bp.route("/api/sites/<path:key>/secret", methods=["GET"])
@login_required
def sites_secret(key: str):
    """按需回显单个站点的明文凭据。

    列表接口只回「有没有设置」，明文放在这里单独取：编辑框打开时取一次，
    页面其它地方（卡片、日志、截图、浏览器缓存）都看不到 Cookie。
    """
    site = _find_site(key)
    if site is None:
        return _bad_request(f"没有找到站点：{key}", 404)
    headers = []
    for h in site.headers or []:
        hkey = getattr(h, "key", "") or (h.get("key") if isinstance(h, dict) else "")
        if not hkey:
            continue
        hval = getattr(h, "value", "") or (h.get("value") if isinstance(h, dict) else "") or ""
        headers.append({"key": hkey, "value": hval})
    logger.info(f"查看站点凭据：{site.name}")
    resp = jsonify({
        "ok": True,
        "name": site.name,
        "cookie": site.cookie or "",
        "api_key": getattr(site, "api_key", "") or "",
        "token": getattr(site, "token", "") or "",
        "headers": headers,
    })
    # 明文凭据不进浏览器缓存、不落代理日志
    resp.headers["Cache-Control"] = "no-store"
    return resp


@api_sites_bp.route("/api/sites/test", methods=["POST"])
@login_required
def sites_test():
    """测试未保存的站点配置：只抓一次、不落库，用来验证 Cookie / 地址填对没有。"""
    payload = request.get_json(silent=True) or {}
    old_key = str(payload.pop("old_domain", "") or "")
    base = None
    if old_key:
        for item in list_sites_raw():
            # 必须和 upsert / 删除一样按「显式 domain 优先」的规则比键：
            # 站点配了 domain 且和 base_url 推导结果不一致时，按 base_url 比会找不到原站点，
            # 掩码 cookie（***）就没法还原本地保存的那份，测试结果会被误判成“Cookie 无效”。
            if _raw_domain(item) == old_key or str(item.get("name") or "") == old_key:
                base = item
                break
    try:
        site = build_site(payload, base=base)
    except SiteStoreError as e:
        return _bad_request(str(e))
    result = fetch_site_profile(site, persist=False)
    # 站点页面上的流量文本（"99.312 TB" / "0.00 KB"）按界面口径重排一次，
    # 否则连接测试的提示会和站点页其它数字的 GiB/TiB 混着写
    for key in ("uploaded", "downloaded"):
        result[key] = site_store_db.size_text(result.get(key))
    return jsonify({"ok": bool(result.get("ok")), "result": result})


# 模拟抓取一次最多返回多少条：详情页核对是逐条请求，条数太大会把页面拖到超时
_PROBE_DEFAULT = 20
_PROBE_MAX = 100
# 没配 rss_rows 的站点按这个量抓够样本：和 NexusPHP 适配器的 DEFAULT_RSS_ROWS 同值，
# 模拟结果才不会因为「只看了 RSS 最前面几条」而把整站判成没有免费种。
_PROBE_DEFAULT_SAMPLE = 50


def _probe_mode(site, options) -> str:
    """模拟抓取结果里「来源」的判定：必须和真正跑起来的适配器一致。

    以前只看 site.type 显式值，type 留空（「自动（按凭证推断）」）的站点一律显示
    「站点列表页」—— 只填了 API Key 的 M-Team 站明明是走 x-api-key 接口，却被说成
    网页抓取。后来补了「有 rss_url 且开着 rss_fetch 就是 RSS」，又反过来把 Gazelle
    站（海豚）算错了：Gazelle 适配器只解析 torrents.php 列表页、根本不读 RSS，
    站点上留着的 rss_url 多半是从站点复制按钮顺手带过来的。来源报成 RSS 会让人
    抓不到种时先去改 RSS 地址，实际该看的是 Cookie 和列表页。

    口径：显式类型优先（mteam / peergo 各自上报；gazelle 是页面抓取；rss 是 RSS），
    没写类型再按凭证推断（有 api_key 就是 M-Team），最后才按「填了 RSS 且开着
    rss_fetch」判 RSS —— 这条规则只对 NexusPHP 这类会真的去读 RSS 的适配器成立。
    """
    explicit_type = str(getattr(site, "type", "") or "").strip().lower()
    inferred_type = explicit_type
    if not inferred_type and str(getattr(site, "api_key", "") or "").strip():
        inferred_type = "mteam"
    if inferred_type in ("mteam", "peergo"):
        return inferred_type
    if inferred_type == "gazelle":
        return "page"
    if inferred_type == "rss" or (first_rss_url(options) and _truthy(options.get("rss_fetch"), True)):
        return "rss"
    return "page"


@api_sites_bp.route("/api/sites/probe", methods=["POST"])
@login_required
def sites_probe():
    """模拟抓取：按站点当前配置跑一次抓种，只读、不落库、不动 QB。

    与正式抓种的区别只有两点：
    1. 促销不预过滤（用 all 抓全），每条单独标出「按刷流设置是否会被拦、拦在哪」；
    2. 请求间隔压到 1 秒，条数默认 20 条，避免一次点按钮打出上百个详情页请求。
    """
    payload = request.get_json(silent=True) or {}
    old_key = str(payload.pop("old_domain", "") or "")
    try:
        limit = int(payload.pop("limit", _PROBE_DEFAULT) or _PROBE_DEFAULT)
    except (TypeError, ValueError):
        limit = _PROBE_DEFAULT
    limit = max(1, min(limit, _PROBE_MAX))

    base = None
    if old_key:
        for item in list_sites_raw():
            if _raw_domain(item) == old_key or str(item.get("name") or "") == old_key:
                base = item
                break
    try:
        site = build_site(payload, base=base)
    except SiteStoreError as e:
        return _bad_request(str(e))

    brush = PTBrushConfig().brush
    # 先按站点自己的策略算好「会不会被拦」，再去改 options 做全量抓取。
    # 否则模拟结果会按全局促销/免费时长判，和真正刷流时（站点 options 优先）对不上。
    from tasks.services import site_filter_policy
    site_promos, site_exclude_hr, site_min_free_hours = site_filter_policy(site, brush)

    options = dict(site.options or {})
    try:
        options["request_interval"] = min(float(options.get("request_interval") or 3), 1.0)
    except (TypeError, ValueError):
        options["request_interval"] = 1.0
    options["promotions"] = ["all"]
    options["exclude_hr"] = False
    options["min_free_hours"] = 0
    # rss_max 是「产出条数上限」，不是「RSS 拉几行」：以前把界面的 limit（默认 20）
    # 直接当上限，排在第 21 位之后的免费种根本进不了模拟结果 —— TTG、我堡实测
    # 前 4 条全是非免费，界面上就成了「一条都不通过」，看着像站点抓取坏了。
    # 现在按站点真实一轮的 rss_rows（没配就 50）抓够，再按 limit 展示。
    try:
        rows = int((site.options or {}).get("rss_rows") or 0)
    except (TypeError, ValueError):
        rows = 0
    sample = max(limit, rows or _PROBE_DEFAULT_SAMPLE)
    sample = min(sample, _PROBE_MAX)
    options["rss_max"] = sample
    site.options = options

    # 报给界面的「来源」必须和真正跑起来的适配器一致（口径见 _probe_mode）
    mode = _probe_mode(site, options)

    allowed = {str(p).lower() for p in site_promos} or {"free", "free_2x"}
    exclude_hr = bool(site_exclude_hr)
    try:
        min_free_hours = float(site_min_free_hours or 0)
    except (TypeError, ValueError):
        min_free_hours = 0.0
    now = datetime.now()

    def reason_of(torrent) -> str:
        # 促销缺省值和 tasks.services.filter_candidate_reason 保持同一口径：适配器没给
        # promotion 时按 free 算（真实选种就是这么判的）。这里留空串会让这种种子在模拟里
        # 报「促销不符」、真正刷流却放行，用户对着模拟结果白改配置。
        promo = str(getattr(torrent, "promotion", "") or "free").lower()
        if "all" not in allowed and promo not in allowed:
            return "促销不符"
        if exclude_hr and bool(getattr(torrent, "hit_and_run", False)):
            return "H&R 排除"
        if promo in ("free", "free_2x") and min_free_hours and getattr(torrent, "free_end_time", None):
            # 手改配置留下字符串时间戳时不能让整个模拟接口 500，按「这条没结论」跳过
            try:
                if torrent.free_end_time < now + timedelta(hours=min_free_hours):
                    return "免费时间不足"
            except TypeError:
                pass
        return ""

    def fmt_dt(value) -> str:
        """时间字段格式化：拿到字符串/数字这类脏值时退回原样，别让整次模拟作废。

        手改 config.toml 或适配器解析失败都可能留下非 datetime 的
        free_end_time / created_time，以前这里直呼 .strftime()，AttributeError
        一出整份结果变「模拟抓取失败」，前面已经判好的种子也一起丢掉。
        """
        if not value:
            return ""
        try:
            return value.strftime("%Y-%m-%d %H:%M")
        except (AttributeError, ValueError):
            return str(value)

    started = time.time()
    items: list = []
    error = ""
    rss_reason = ""
    fetcher = None
    try:
        fetcher = TorrentFetch(site)
        for torrent in fetcher.free_torrents:
            reason = reason_of(torrent)
            try:
                free_left = round((torrent.free_end_time - now).total_seconds() / 3600.0, 1)
            except (TypeError, AttributeError):
                free_left = None
            items.append({
                "id": torrent.id,
                "name": torrent.name,
                "site": torrent.site,
                # 和 reason_of 同一份归一值：下面促销统计按它分组，
                # 空值直接当 free，不然「缺促销」的种子自成一类、还和判定结论矛盾
                "promotion": str(getattr(torrent, "promotion", "") or "free").lower(),
                # 这里全部走 _int_or / _float_or：适配器解析出的脏值（"12.5"、"2天"、
                # "3 个"）以前会让整份模拟结果变「模拟抓取失败」，前面已经判好的种子
                # 也一起丢掉 —— 和 174 轮把 hr_hours 的 float 收进 try 是同一类问题，
                # 这次连体积/做种数/下载数/分数一起兜住。
                "size": _int_or(torrent.size),
                "size_text": human_bytes(_int_or(torrent.size)),
                "seeders": _int_or(torrent.seeders),
                "leechers": _int_or(torrent.leechers),
                "created": fmt_dt(torrent.created_time),
                "free_end": fmt_dt(torrent.free_end_time),
                "free_left_hours": free_left,
                "hit_and_run": bool(torrent.hit_and_run),
                "hr_hours": _float_or(getattr(torrent, "hr_hours", 0)),
                "score": _int_or(getattr(torrent, "score", 0)),
                "reason": reason,
                "allowed": not reason,
            })
            if len(items) >= sample:
                break
    except Exception as e:  # noqa: BLE001
        logger.warning(f"站点 {site.name} 模拟抓取失败：{e}")
        error = str(e)[:300]
    finally:
        if fetcher is not None:
            # 限流 / RSS 格式不认时适配器不抛异常、只是产出 0 条：把原因读出来，
            # 否则界面只能显示「无数据」，用户没法判断是站点限流还是真的没免费种。
            try:
                rss_reason = str(getattr(fetcher, "rss_empty_reason", "") or "")
            except Exception:  # noqa: BLE001
                rss_reason = ""
            try:
                fetcher.close()
            except Exception:  # noqa: BLE001
                pass

    if not error and rss_reason:
        error = rss_reason[:300]

    promo_stat: dict = {}
    free_stat = {"expired": 0, "lt1h": 0, "h1_6": 0, "gt6h": 0, "none": 0}
    reasons: dict = {}
    for it in items:
        promo_stat[it["promotion"]] = promo_stat.get(it["promotion"], 0) + 1
        if it["reason"]:
            reasons[it["reason"]] = reasons.get(it["reason"], 0) + 1
        if it["promotion"] in ("free", "free_2x"):
            left = it["free_left_hours"]
            if left is None:
                free_stat["none"] += 1
            elif left <= 0:
                free_stat["expired"] += 1
            elif left < 1:
                free_stat["lt1h"] += 1
            elif left <= 6:
                free_stat["h1_6"] += 1
            else:
                free_stat["gt6h"] += 1
        else:
            free_stat["none"] += 1

    return jsonify({
        "ok": not error,
        "error": error,
        "site": site.name,
        "type": site.type or "",
        "mode": mode,
        # 这次模拟有没有把「列表页 + 优惠历史兜底」也跑上：界面据此标一句，
        # 否则结果里出现 RSS 窗口外的种子会被当成适配器乱抓。
        "list_promo_fallback": _truthy(options.get("list_promo_fallback"), False),
        "elapsed": round(time.time() - started, 1),
        "count": len(items),
        "passed": sum(1 for it in items if it["allowed"]),
        "limit": limit,
        # 这次实际抓了多少条（= rss_max），和展示上限 limit 分开报：
        # 界面说「共 N 条」时才不会把「只看了前 20 条」当成「整站就这么几条」。
        "sample": sample,
        "promotions": promo_stat,
        "free": free_stat,
        "reasons": reasons,
        # 这里报「本次判定实际用的策略」：站点 options 里配了促销/免费时长就以站点为准，
        # 只看全局 [brush] 会让人对不上——页面明明写着只刷免费，模拟结果却按全局拦。
        "filter": {
            "promotions": list(site_promos or []),
            "exclude_hr": exclude_hr,
            "min_free_hours": min_free_hours,
            "global_promotions": list(brush.promotions or []),
            "global_min_free_hours": float(getattr(brush, "min_free_hours", 5) or 0),
        },
        "items": items,
    })


@api_sites_bp.route("/api/sites/qb-sync", methods=["POST"])
@login_required
def sites_qb_sync():
    """同步 qB 里手工加进来的种子。

    软件只认「加种时记下的 infohash 映射」，手工拖进分类的种子没有这一行，
    会被统计、删种、下载位判断全部跳过。这里导出每颗种子的 .torrent，
    用 comment 里的详情页地址反推站点 + 种子 ID，再读详情页补齐促销、
    免费截止、H&R，最后写进 hash 映射表。

    body: {apply: true|false, limit: 1-200, hash: "指定单个 hash 调试"}
    apply=false 只预演，不写库。
    """
    payload = request.get_json(silent=True) or {}
    # 用 _truthy：JSON 里传字符串 "false" / "0" 时 bool("false") 是 True，
    # 以前「预演」请求会被当成真写库，等于绕过 apply=false 这道只读保护。
    apply = _truthy(payload.get("apply", True), True)
    only_hash = str(payload.get("hash") or "").strip()
    try:
        limit = int(payload.get("limit") or 200)
    except (TypeError, ValueError):
        limit = 200

    from tasks.qb_sync import sync_unknown_torrents

    try:
        result = sync_unknown_torrents(apply=apply, limit=limit, only_hash=only_hash)
    except Exception as e:  # noqa: BLE001
        logger.exception("同步 qB 种子失败")
        return _bad_request(f"同步失败：{e}", 500)

    if result.get("error") and not result.get("items"):
        return jsonify(result), 500
    if result.get("ready"):
        logger.info(
            f"同步 qB 种子：新识别 {result.get('ready')} 颗"
            f"（写入 {result.get('applied')} 颗，预演 {not apply}）"
        )
    return jsonify(result)


def _raw_domain(item: dict) -> str:
    """从 toml 原始字典里取域名键（和 web.site_store._domain_of 同规则）。"""
    explicit = str(item.get("domain") or "")
    if explicit:
        return site_domain_of(explicit) or explicit
    url = item.get("base_url") or first_rss_url(item.get("options") or {})
    return site_domain_of(url) or ""


@api_sites_bp.route("/api/sites/<path:key>/proxy", methods=["POST"])
@login_required
def sites_toggle_proxy(key: str):
    """只翻转站点的「使用系统代理」开关，不触发账号刷新。

    卡片上的代理按钮走这里：改完立刻返回，下一次抓种 / 刷新 / 下载自然按新开关走。
    """
    body = request.get_json(silent=True) or {}
    # 同上：body.proxy 传 "false" 时 bool("false") == True，会把开关「关」变成「开」
    value = _truthy(body.get("proxy", False), False)
    site = _find_site(key)
    if site is None:
        return _bad_request(f"没有找到站点：{key}", 404)

    with config_lock():
        raw = read_raw()
        found = False
        for item in raw.get("sites") or []:
            if _raw_domain(item) == key or str(item.get("name") or "") == key:
                item["proxy"] = value
                found = True
                break
        if not found:
            return _bad_request(f"配置里没有找到站点：{key}", 404)

        try:
            validate_config_dict(raw)
        except Exception as e:  # noqa: BLE001
            return _bad_request(f"配置校验失败：{e}", 400)
        try:
            atomic_write(raw)
        except Exception as e:  # noqa: BLE001
            return _bad_request(f"保存失败：{e}", 500)

    logger.info(f"站点 {site.name}（{key}）代理开关 → {'开' if value else '关'}")
    return jsonify({
        "ok": True,
        "proxy": value,
        "message": f"{site.name} 已{'开启' if value else '关闭'}系统代理",
    })


@api_sites_bp.route("/api/sites/bulk-delete", methods=["POST"])
@login_required
def sites_bulk_delete():
    """批量删除站点。

    mode=all      —— 删掉配置里的全部站点
    mode=invalid  —— 只删「最近一次刷新失败」的站点（status=error）；
                     从没抓取过（unknown）和手动停用的（disabled）不算无效，保留
    站点配置、Cookie / API Key、刷流引用一起清；已下载的种子与历史统计保留。
    """
    payload = request.get_json(silent=True) or {}
    mode = str(payload.get("mode") or "").strip().lower()
    if mode not in ("all", "invalid"):
        return _bad_request("mode 只能是 all 或 invalid")

    sites = list_sites_raw()
    if not sites:
        return jsonify({"ok": True, "count": 0, "removed": [], "message": "没有站点可删"})

    snapshots = site_store_db.latest_snapshots()

    def status_of(item: dict) -> str:
        # enabled 手写成字符串 "false" 时 bool("false") 是 True：会被当成「启用」，
        # 批量清无效站时把用户手动停用的站一起删掉。
        if not _truthy(item.get("enabled", True), True):
            return "disabled"
        snap = snapshots.get(_raw_domain(item))
        if not snap:
            return "unknown"
        return "ok" if snap.get("ok") else "error"

    if mode == "all":
        targets = list(sites)
        remaining = []
    else:
        targets = [item for item in sites if status_of(item) == "error"]
        remaining = [item for item in sites if status_of(item) != "error"]

    flip_note = ""
    skipped_unknown = 0
    if mode == "invalid":
        skipped_unknown = sum(1 for item in sites if status_of(item) == "unknown")

    if not targets:
        message = "没有最近一次刷新失败的站点"
        if skipped_unknown:
            message = f"没有刷新失败的站点；另有 {skipped_unknown} 个站点还没抓取过，不计入无效"
        return jsonify({"ok": True, "count": 0, "removed": [], "message": message})

    with config_lock():
        keys = {_raw_domain(t) for t in targets if _raw_domain(t)}
        names = {str(t.get("name") or "") for t in targets if t.get("name")}
        # 上面读站点列表到这一行之间可能又有请求增删过站点，这里按锁内最新内容重算，
        # 否则整份写回时会把刚新增的站点一起抹掉
        latest = list_sites_raw()
        if mode == "all":
            remaining = []
        else:
            remaining = [
                item
                for item in latest
                if not (_raw_domain(item) in keys or str(item.get("name") or "") in names)
            ]
        raw = read_raw()
        raw["sites"] = remaining
        brush = dict(raw.get("brush") or {})
        old_targets = list(brush.get("target_sites") or [])
        new_targets = [t for t in old_targets if str(t) not in keys and str(t) not in names]
        brush_changed = False
        if new_targets != old_targets:
            brush["target_sites"] = new_targets
            brush_changed = True
            logger.info(f"批量删除时顺带从「参与刷流的站点」移除 {len(old_targets) - len(new_targets)} 个")
        # 空列表的语义是「全部站点参与」：批量删掉的正好是名单里最后几个站、而配置里还剩别的站时，
        # 留成空列表会把「只刷这几个」直接翻成「全都刷」，那些没勾过的站会从下一轮起被抓种、加种。
        # 和单个删除的 _sync_references() 同一口径：这种收窄改成「一个都不参与」，让用户自己回去勾。
        # 配置里一个站都不剩时不动（那时空列表本来就等于不刷任何站），名单本来就空的也不动。
        if not new_targets and old_targets and remaining and not bool(brush.get("target_none")):
            brush["target_none"] = True
            brush_changed = True
            flip_note = (
                "参与刷流的名单里没有别的站点了，已改成「没有站点参与刷流」"
                "（否则会翻成「全部站点都刷」）。要刷别的站，请到站点页把它们勾上。"
            )
            logger.warning(
                f"批量删除（{mode}）后参与刷流名单会变空，已改成「没有站点参与」，避免变成全站参与"
            )
        if brush_changed:
            raw["brush"] = brush
        atomic_write(raw)

    from ptsite.profile import clear_cache
    from ptsite import throttle

    clear_cache()
    throttle.reset()

    removed = [
        {
            "name": t.get("name"),
            "domain": _raw_domain(t),
            "status": status_of(t),
        }
        for t in targets
    ]
    logger.info(f"批量删除站点（{mode}）：{len(removed)} 个 → {', '.join(str(r['name']) for r in removed)}")
    return jsonify(
        {
            "ok": True,
            "count": len(removed),
            "removed": removed,
            "remaining": len(remaining),
            "skipped_unknown": skipped_unknown,
            "message": f"已删除 {len(removed)} 个站点",
            "note": flip_note,
        }
    )


