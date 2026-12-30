# -*- coding: utf-8 -*-
"""参数广场：把自定义刷流参数共享到公网，也能拉别人的参数回来套用。

数据落在 Cloudflare Worker + D1（share-worker/），本文件只做三件事：
1. 把用户提交的参数清洗成「只含刷流参数」的白名单，去掉站点、下载器、目录、分类名；
2. 用 BrushConfig 逐项校验，越界的值直接拒绝，不把坏配置写进 config.toml；
3. 代理 Worker 的列表 / 详情 / 提交 / 计数 / 删除，网络不通时给一句人话。

接口：
    GET    /api/share/list                参数广场列表（sort=new|hot, q, limit, offset）
    GET    /api/share/detail/<id>         单条详情
    POST   /api/share/preview             预览某套分享参数和本地配置的差异
    POST   /api/share/apply               直接套用到当前刷流配置
    POST   /api/share/save                存进某个自定义位（不套用）
    POST   /api/share/publish             发布本地自定义位或当前参数
    POST   /api/share/<id>/import         导入计数 +1
    DELETE /api/share/<id>                凭 delete_token 删除自己的分享
    GET    /api/share/mine                本地保存的「我分享过的」记录
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests
from flask import Blueprint, jsonify, request

from config.config import BrushConfig, PTBrushConfig, bare_host, site_domain_of
from web.auth import login_required
from web.boolflag import truthy
from web.preset_config import SHARE_KEYS, apply_preset, preview_preset
from web.presets import (
    CUSTOM_SLOT_COUNT,
    get_preset,
    save_custom_preset,
)

api_share_bp = Blueprint("api_share", __name__)

# 共享池地址：默认走公开的 Worker，自建时用环境变量指到自己的部署
SHARE_API = (os.environ.get("PTBRUSH_SHARE_API") or "https://share.133132131.xyz").rstrip("/")
TIMEOUT = 12
MINE_LIMIT = 30

# 允许出现在分享包里的键：直接用 preset_config 里那份对外白名单（唯一来源，
# 和「存为我的套餐」的个人快照区分开——个人快照多出来的 12 项规则不对外）。
SHARED_KEYS: List[str] = list(SHARE_KEYS)
SHARED_KEY_SET = set(SHARED_KEYS)

# share_mine.json 的读改写要串起来：发布 / 删除 / 计数三条路径都在改同一份小 JSON。
# 以前临时文件名固定成 path+".tmp" 又不加锁，两个请求同时进来会互相踩掉对方的临时文件
# （一个 os.replace 时另一个的 tmp 已经没了 → FileNotFoundError；或者丢一条刚记下的分享）。
_MINE_LOCK = threading.RLock()

# 分享 ID 的形状：Worker 发的是短随机串。路径里的这一段会原样拼进上游 URL，
# 不校验的话 `../sites` 之类能借这个转发通道打到广场的其它接口上
_SHARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _share_id_ok(share_id: Any) -> str:
    """校验路径里的分享 ID；不合法返回空串（调用方按 404 / 400 回）。"""
    text = str(share_id or "").strip()
    return text if _SHARE_ID_RE.match(text) else ""


def _mine_path() -> str:
    from paths import data_dir

    return os.path.join(str(data_dir()), "share_mine.json")


def _read_mine() -> List[Dict[str, Any]]:
    path = _mine_path()
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _write_mine(items: List[Dict[str, Any]]) -> None:
    path = _mine_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _MINE_LOCK:
        # 临时文件名带上 pid + 线程 id：同进程多线程、或旧进程还没退出时都不会撞名
        tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(items[:MINE_LIMIT], fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


def _remember_share(entry: Dict[str, Any]) -> None:
    # 读改写整段持锁：只锁写入的话，两个并发发布仍会一个覆盖另一个的「新增一条」
    with _MINE_LOCK:
        items = [it for it in _read_mine() if it.get("id") != entry.get("id")]
        items.insert(0, entry)
        _write_mine(items)


def _forget_share(share_id: str) -> None:
    with _MINE_LOCK:
        _write_mine([it for it in _read_mine() if it.get("id") != share_id])


def _check_share_values(picked: Dict[str, Any]) -> None:
    """别人的参数进来时要额外挡一道「数值合理性」。

    BrushConfig 只校验了格式（10 / 10-80）和部分范围，像 size="99999-1"
    （下限大于上限）或 min_free_hours=-5 这种能过校验但会让接收方的刷流
    悄悄失效。广场的参数只可能来自陌生人，这里按最保守的口径拒掉。
    """
    checks = [
        ("size", "种子体积范围", 0, 100000),
        ("seeder", "做种人数范围", 0, 100000),
        ("pubtime", "发布时间范围", 0, 100000),
    ]
    for key, label, low, high in checks:
        raw = str(picked.get(key) or "").strip()
        if not raw:
            continue
        parts = raw.split("-")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            raise ValueError("%s：只填数字或区间，例如 10 或 10-80" % label)
        if any(n < low or n > high for n in nums):
            raise ValueError("%s：数值超出合理区间（%s-%s）" % (label, low, high))
        if len(nums) == 2 and nums[0] > nums[1]:
            raise ValueError("%s：下限不能大于上限（%s）" % (label, raw))
    simple = [
        ("min_free_hours", "免费剩余不足", 0, 720),
        ("max_downloading_torrents", "下载位", 0, 100),
        ("max_no_activate_time", "无活跃时间", 0, 10080),
        # 默认站点体积配额（GiB）：站点侧同样是 0 ~ 1000000
        ("site_quota", "默认站点体积配额", 0, 1000000),
    ]
    for key, label, low, high in simple:
        if key not in picked:
            continue
        try:
            value = float(picked.get(key))
        except (TypeError, ValueError):
            raise ValueError("%s：必须是数字" % label)
        if value < low or value > high:
            raise ValueError("%s：超出合理区间（%s-%s）" % (label, low, high))


def _sanitize_brush(raw: Any) -> Dict[str, Any]:
    """只留白名单键，并且用 BrushConfig 校验一遍类型和范围。"""
    if not isinstance(raw, dict) or not raw:
        raise ValueError("参数为空")
    picked: Dict[str, Any] = {}
    for key, value in raw.items():
        if key not in SHARED_KEY_SET:
            continue
        if isinstance(value, (dict, list)) and key != "promotions":
            continue
        picked[key] = value
    if not picked:
        raise ValueError("这套参数里没有可共享的刷流项")
    try:
        model = BrushConfig.model_validate(picked)
    except Exception as exc:  # pydantic 的报错对用户太长，只取第一条说清哪个字段不对
        hint = ""
        errors = getattr(exc, "errors", None)
        if callable(errors):
            try:
                first = errors()[0]
                field = ".".join(str(p) for p in first.get("loc") or [])
                hint = "%s：%s" % (field, first.get("msg") or "")
            except Exception:
                hint = ""
        if not hint:
            detail = [line.strip() for line in str(exc).splitlines() if line.strip()]
            hint = detail[-1] if detail else "格式不对"
        raise ValueError("参数超出允许范围（%s）" % hint)
    _check_share_values(picked)
    dumped = model.model_dump()
    return {key: dumped[key] for key in picked if key in dumped}


def _call(
    method: str,
    path: str,
    payload: Optional[dict] = None,
    headers: Optional[dict] = None,
    params: Optional[dict] = None,
    timeout: Optional[int] = None,
) -> dict:
    url = SHARE_API + path
    last_exc: Optional[Exception] = None
    for attempt in range(2):  # 接口偶发握手抖动，重试一次再报错
        try:
            resp = requests.request(
                method,
                url,
                json=payload,
                params=params,
                headers=headers or {},
                timeout=timeout or TIMEOUT,
                proxies=_proxies(),
            )
            break
        except requests.RequestException as exc:
            last_exc = exc
            if attempt == 0:
                continue
    else:
        raise ShareApiError(
            "连不上参数广场（%s）：%s，请检查网络或系统设置里的代理后重试"
            % (SHARE_API, getattr(last_exc, "__class__", type(last_exc)).__name__),
            502,
        )
    try:
        data = resp.json()
    except ValueError:
        raise ShareApiError("参数广场返回了非 JSON 内容（HTTP %s）" % resp.status_code, 502)
    if not isinstance(data, dict):
        # 上游被劫持/换实现时可能回一段数组或字符串，直接 .get 会 AttributeError，
        # 冒泡出去就变成「500 内部错误」，这里按「广场返回内容不对」处理
        raise ShareApiError("参数广场返回的内容格式不对（HTTP %s）" % resp.status_code, 502)
    if not resp.ok or not data.get("ok"):
        raise ShareApiError(
            data.get("error") or ("参数广场返回 HTTP %s" % resp.status_code),
            resp.status_code if resp.status_code in (400, 404, 410, 429) else 502,
        )
    return data


def _proxies() -> Optional[dict]:
    """跟随系统设置里的全局代理，避免国内网络直连广场接口失败。"""
    try:
        from config.config import PTBrushConfig, build_proxy_url

        conf = PTBrushConfig().proxy
        if not getattr(conf, "enabled", False):
            return None
        proxy = build_proxy_url(conf)
    except Exception:
        return None
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


def _err(exc: Exception, status: int = 400):
    return jsonify({"ok": False, "error": str(exc)}), status


def _err_up(exc: Exception, fallback: int = 502):
    """上游报错按它自己的状态码回：404 是「这条没了」、429 是「今天次数用完」。

    以前发布 / 导入计数 / 删除三条路径一律 `_err(exc, 502)`，把上游的 404、429
    全压成 502，前端只能提示成「广场服务异常」，用户分不清是广场挂了还是这条
    参数已下架、还是今天分享次数用完了。
    """
    status = exc.status if isinstance(exc, ShareApiError) else fallback
    return _err(exc, status)


class ShareApiError(RuntimeError):
    """参数广场上游报错。带上游 HTTP 状态码，调用方才能区分「这条不存在」和「广场挂了」。

    以前所有上游错误都退化成 502：请求一条已被删除的分享，前端看到的是
    「参数广场服务异常」，用户会去查网络/代理，其实只是这条参数不在了。
    """

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = int(status or 502)


def _clean_site(raw: Any) -> str:
    """站点域名统一小写；空串就是「通用」，不合法就当通用处理。"""
    site = str(raw or "").strip().lower()
    if not site:
        return ""
    import re

    if not re.match(r"^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$", site):
        return ""
    try:  # 备用域名统一归到该站主域名，别在广场里拆成好几条
        from tasks.predessert import library_map

        site = library_map().get(site, site)
    except Exception:
        pass
    return site


def _with_quota_row(result: Dict[str, Any], brush: Dict[str, Any], config: PTBrushConfig) -> Dict[str, Any]:
    """站点体积配额在预览里补一行，免得悄悄改了。

    1.4.11 起 site_quota 已进预设字段表，preview_preset 已经会算这一行，
    这里只在结果里没有它的时候补（apply_preset 返回的是统计值，没有 items）。
    """
    if "site_quota" not in brush:
        return result
    try:
        current = float(getattr(config.brush, "site_quota", 0) or 0)
        target = float(brush.get("site_quota") or 0)
    except (TypeError, ValueError):
        return result
    if abs(current - target) < 1e-9:
        return result
    fmt = lambda v: "不限制" if v <= 0 else "%g GiB" % v
    if isinstance(result.get("items"), list):
        if any(str(i.get("key") or "") == "site_quota" for i in result["items"]):
            return result
        result["items"].append(
            {"key": "site_quota", "label": "默认站点体积配额", "current": fmt(current), "target": fmt(target)}
        )
        result["changed"] = len(result["items"])
    # else：apply_preset 返回的是统计值（没有 items），而它的 changed 来自
    # preview_preset —— 预设字段表自 1.4.11 起已含 site_quota，这一行早就被算进去了。
    # 以前这里再加 1，套用套餐时「本次改动 N 项」会凭空多一项：
    # 实际只改了站点体积配额，提示却说改了 2 项。
    return result


def _site_catalog() -> List[Dict[str, Any]]:
    """本站已知的 PT 站点：站点库按「一个站」聚合，再补配置名与图标名。

    站点库里同一个站常有多个域名（如彩虹岛 ptchdbits.co / bj.chddiy.xyz / js.* / hn.*），
    这里合并成一条，只保留一个主域名；本机配置里用的那个域名优先当主域名。

    配置侧的身份是站点键（luckpt.de），而库里的域名常写子域名入口（pt.luckpt.de）：
    只按字面比会把同一个站列成「库里那条未配置 + 配置那条已配置」两条，
    所以按 ①配置里出现过的原始主机名 ②原样域名 ③归一后的站点键（主域名只对应库里一个站时）
    三级依次对。
    """
    configured: Dict[str, str] = {}
    hosts_of: Dict[str, set] = {}
    try:
        for site in PTBrushConfig().sites or []:
            if isinstance(site, dict):
                raw_domain = str(site.get("domain") or "").strip()
                name = str(site.get("name") or "")
                options = site.get("options") if isinstance(site.get("options"), dict) else {}
                raw_url = str(site.get("base_url") or (options or {}).get("rss_url") or "")
            else:
                raw_domain = str(getattr(site, "domain", "") or "").strip()
                name = str(getattr(site, "name", "") or "")
                options = getattr(site, "options", None) or {}
                raw_url = str(
                    getattr(site, "base_url", "")
                    or ((options.get("rss_url") if isinstance(options, dict) else "") or "")
                )
            # 没有显式 domain 的站点（CookieCloud 一键加的站只写 base_url、手写 config.toml
            # 也只填 base_url）：这里必须和站点页、刷流、tracker 归属同一口径推域名，
            # 否则这些站在参数广场永远显示「未配置」，点进去也没有「本站已配置」标记。
            domain = (raw_domain or site_domain_of(raw_url)).strip().lower()
            if not domain:
                continue
            configured.setdefault(domain, name or domain)
            # 记下这个站在配置里出现过的原始主机名（含子域名），用来和库里的域名直接对
            for raw_host in (raw_domain, bare_host(raw_url)):
                host = str(raw_host or "").strip().lower()
                if host:
                    hosts_of.setdefault(domain, set()).add(host)
    except Exception:
        pass

    by_raw_host: Dict[str, str] = {}
    for site_key_, raws in hosts_of.items():
        for host in raws:
            if host not in ("", site_key_):
                by_raw_host.setdefault(host, site_key_)

    catalog: Dict[str, Dict[str, Any]] = {}
    alias_index: Dict[str, str] = {}
    try:
        from tasks.predessert import library_groups

        groups = library_groups()
        # 一个主域名在库里对应「几个站」：多于一个就不许按站点键归一（dmhy.org 这种）。
        # 这里必须收站集合，不能按命中主机计数——彩虹岛（ptchdbits.co）自己在库里就带
        # bj/js/hn.chddiy.xyz 三个入口，全归一到 chddiy.xyz，按主机数会记成 3，
        # 于是「按站点键归一」整条路被自己的备用域名关掉：配置里写 chddiy.xyz 的用户
        # 会在广场里看到彩虹岛两条（一条未配置、一条已配置）。同 predessert._canon_index 口径。
        canon_owner: Dict[str, set] = {}
        for group in groups:
            for host in [group["domain"]] + list(group.get("aliases") or []):
                canon = site_domain_of(host)
                if canon and canon != host:
                    canon_owner.setdefault(canon, set()).add(group["domain"])

        for group in groups:
            hosts = [group["domain"]] + list(group.get("aliases") or [])
            key = next((by_raw_host[h] for h in hosts if h in by_raw_host), None)
            if not key:
                key = next((h for h in hosts if h in configured), None)
            if not key:
                for host in hosts:
                    canon = site_domain_of(host)
                    if canon and canon in configured and len(canon_owner.get(canon) or ()) == 1:
                        key = canon
                        break
            primary = key or group["domain"]
            name = configured.get(primary) or group.get("name") or primary
            catalog[primary] = {
                "domain": primary,
                "name": name,
                "configured": "1" if key else "0",
                "aliases": [h for h in hosts if h != primary],
            }
            for host in hosts:
                alias_index[host] = primary
    except Exception:
        pass

    # 配置里存在、但站点库没收录的站：单独成条
    for domain, name in configured.items():
        if domain in alias_index:
            continue
        catalog[domain] = {"domain": domain, "name": name, "configured": "1", "aliases": []}
        alias_index[domain] = domain

    # 图标表里的名字：只用来补名，不新增重复条目
    try:
        from db import SiteIcon

        for row in SiteIcon.select(SiteIcon.domain, SiteIcon.name):
            domain = str(row.domain or "").lower()
            if not domain:
                continue
            key = alias_index.get(domain, domain)
            entry = catalog.get(key)
            if entry:
                if (not entry.get("name") or entry["name"] == entry["domain"]) and row.name:
                    entry["name"] = row.name
            else:
                catalog[domain] = {"domain": domain, "name": row.name or domain, "configured": "0", "aliases": []}
                alias_index[domain] = domain
    except Exception:
        pass
    return list(catalog.values())


_SITES_CACHE: Dict[str, Any] = {"ts": 0.0, "counts": {}, "ready": False}
_SITES_TTL = 60


@api_share_bp.route("/api/share/sites", methods=["GET"])
@login_required
def api_share_sites():
    """参数广场首页：本地站点目录 + 每个站已被分享的条数（失败也把目录给出去）。

    站点目录来自本机，秒回；每个站的套数要问 Worker，网络差时会拖慢首屏，
    所以计数带 60 秒缓存，并且拿不到新数据时沿用上一次的结果。
    """
    counts: Dict[str, int] = {}
    error = ""
    fresh = _SITES_CACHE["ready"] and (time.time() - _SITES_CACHE["ts"] < _SITES_TTL)
    if fresh:
        counts = dict(_SITES_CACHE["counts"])
    else:
        try:
            data = _call("GET", "/api/share/sites", timeout=6)
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    counts[str(item.get("site") or "")] = int(item.get("count") or 0)
                except (TypeError, ValueError):
                    # 一条脏计数不该让整份「每站几套」作废
                    continue
            _SITES_CACHE.update({"ts": time.time(), "counts": dict(counts), "ready": True})
        except Exception as exc:
            error = str(exc)
            if _SITES_CACHE["ready"]:
                counts = dict(_SITES_CACHE["counts"])
                error = ""

    catalog = _site_catalog()
    alias_index: Dict[str, str] = {}
    for site in catalog:
        alias_index[site["domain"]] = site["domain"]
        for alias in site.get("aliases") or []:
            alias_index[alias] = site["domain"]

    # 别人可能在备用域名下发布过，这里按主域名归并
    merged: Dict[str, int] = {}
    for domain, count in counts.items():
        key = alias_index.get(domain, domain)
        merged[key] = merged.get(key, 0) + int(count)

    sites = []
    # 图标地址统一由后端给（带内容指纹版本号）：参数广场自己拼不带版本号的地址，
    # 换完 logo 浏览器会拿缓存显示旧图一小时
    from ptsite.store import icon_url

    for site in catalog:
        domain = site["domain"]
        sites.append(
            {
                "domain": domain,
                "name": site["name"],
                "configured": site.get("configured") == "1",
                "count": merged.get(domain, 0),
                "aliases": site.get("aliases") or [],
                "icon": icon_url(domain),
            }
        )
    known = {s["domain"] for s in sites}
    for domain, count in merged.items():  # 目录里没有、但别人分享过的站也放进来
        if domain and domain not in known:
            sites.append({
                "domain": domain,
                "name": domain,
                "configured": False,
                "count": count,
                "aliases": [],
                "icon": icon_url(domain),
            })
    sites.sort(key=lambda s: (0 if s["configured"] else 1, str(s["name"])))
    return jsonify(
        {
            "ok": True,
            "items": sites,
            "general": counts.get("", 0),
            "total": sum(int(s["count"]) for s in sites) + counts.get("", 0),
            "error": error,
        }
    )


@api_share_bp.route("/api/share/list", methods=["GET"])
@login_required
def api_share_list():
    sort = "hot" if request.args.get("sort") == "hot" else "new"
    q = (request.args.get("q") or "").strip()
    try:
        limit = max(1, min(48, int(request.args.get("limit") or 24)))
        offset = max(0, int(request.args.get("offset") or 0))
    except (TypeError, ValueError):
        limit, offset = 24, 0
    params = {"sort": sort, "q": q, "limit": limit, "offset": offset}
    # 只有真的指定了站点才传 site：传空串 Worker 会当成「通用参数」过滤，
    # 不传才是全部站点。前端站点页总会带上 site（通用页是空串）。
    if "site" in request.args:
        params["site"] = _clean_site(request.args.get("site"))
    try:
        data = _call("GET", "/api/share", params=params)
    except Exception as exc:
        return _err(exc, 502)
    return jsonify(data)


@api_share_bp.route("/api/share/detail/<share_id>", methods=["GET"])
@login_required
def api_share_detail(share_id: str):
    sid = _share_id_ok(share_id)
    if not sid:
        return _err(ValueError("分享编号不对"), 404)
    try:
        data = _call("GET", "/api/share/%s" % sid)
    except ShareApiError as exc:
        # 这条参数不存在/已下架要按 404 回，别让前端提示成「广场服务异常」
        return _err(exc, exc.status)
    except Exception as exc:
        return _err(exc, 502)
    return jsonify(data)


@api_share_bp.route("/api/share/preview", methods=["POST"])
@login_required
def api_share_preview():
    body = request.get_json(silent=True) or {}
    try:
        brush = _sanitize_brush(body.get("brush"))
    except ValueError as exc:
        return _err(exc)
    name = str(body.get("name") or "分享的参数").strip()[:24]
    pack = {"id": "share", "name": name, "brush": brush}
    result = _with_quota_row(preview_preset(pack, PTBrushConfig()), brush, PTBrushConfig())
    result["sanitized"] = brush
    return jsonify(result)


@api_share_bp.route("/api/share/apply", methods=["POST"])
@login_required
def api_share_apply():
    body = request.get_json(silent=True) or {}
    try:
        brush = _sanitize_brush(body.get("brush"))
    except ValueError as exc:
        return _err(exc)
    name = str(body.get("name") or "分享的参数").strip()[:24]
    share_id = str(body.get("share_id") or "").strip()
    try:
        before = PTBrushConfig()  # 配额那行要在写盘前对比，否则算出来永远是 0
        result = apply_preset({"id": "share", "name": name, "brush": brush})
        result = _with_quota_row(result, brush, before)
    except Exception as exc:
        return _err(exc, 400)
    if share_id:
        try:
            _call("POST", "/api/share/%s/import" % share_id)
        except Exception:
            pass  # 计数失败不影响本次套用
    return jsonify(result)


@api_share_bp.route("/api/share/save", methods=["POST"])
@login_required
def api_share_save():
    body = request.get_json(silent=True) or {}
    try:
        slot = int(body.get("slot"))
    except (TypeError, ValueError):
        return _err(ValueError("自定义位不正确"))
    if slot < 1 or slot > CUSTOM_SLOT_COUNT:
        return _err(ValueError("自定义位不存在"))
    try:
        brush = _sanitize_brush(body.get("brush"))
    except ValueError as exc:
        return _err(exc)
    name = str(body.get("name") or "分享的参数").strip()[:24]
    try:
        card = save_custom_preset(slot, name, brush, source="import")
    except Exception as exc:
        return _err(exc, 400)
    share_id = str(body.get("share_id") or "").strip()
    if share_id:
        try:
            _call("POST", "/api/share/%s/import" % share_id)
        except Exception:
            pass
    return jsonify({"ok": True, "preset": card})


@api_share_bp.route("/api/share/publish", methods=["POST"])
@login_required
def api_share_publish():
    body = request.get_json(silent=True) or {}
    slot = body.get("slot")
    source = "current"
    # slot 可能是 None / "" / 0 / "0"：前端偶尔把「用当前参数」传成字符串 "0"，
    # 以前 `slot not in (None, "", 0)` 认不出字符串 "0"，会去取 custom-0 这个不存在的位，
    # 用户看到的是「这个自定义位还没有保存参数」。统一先转成整数再判断。
    slot_text = str(slot).strip() if slot is not None else ""
    try:
        slot_num = int(slot_text) if slot_text else 0
    except (TypeError, ValueError):
        return _err(ValueError("自定义位不正确"))
    if slot_num:
        pack = get_preset("custom-%s" % slot_num)
        if not pack:
            return _err(ValueError("这个自定义位还没有保存参数"))
        raw_brush = pack.get("brush") or {}
        default_name = pack.get("name") or "自定义套餐 %s" % slot_num
        source = "custom"
    else:
        try:
            raw_brush = PTBrushConfig().brush.model_dump()
        except Exception as exc:  # noqa: BLE001
            # 配置文件读坏时发布接口不该直接 500，给一句能看懂的话
            return _err(ValueError("读不到本机的刷流参数：%s" % exc), 400)
        default_name = "我的刷流参数"

    try:
        brush = _sanitize_brush(raw_brush)
    except ValueError as exc:
        return _err(exc)

    name = str(body.get("name") or default_name).strip()[:24]
    if not name:
        return _err(ValueError("参数名称不能为空"))
    note = str(body.get("note") or "").strip()[:60]
    raw_site = str(body.get("site") or "").strip()
    site = _clean_site(raw_site)
    if raw_site and not site:
        # 发布时站点写错不要静默变成「通用」，否则这条参数会跑到所有人的首页
        return _err(ValueError("站点标识不对，请从下拉里重新选一个"))

    try:
        data = _call(
            "POST",
            "/api/share",
            {
                "name": name,
                "note": note,
                "site": site,
                "brush": brush,
                # 传 "false" 时 bool() 是 True：会把「不公开 IP」发成「公开 IP」
                "ip_public": truthy(body.get("ip_public"), False),
                "client_version": _version(),
            },
        )
    except Exception as exc:
        return _err_up(exc)

    _remember_share(
        {
            "id": data.get("id"),
            "name": name,
            "note": note,
            "site": site,
            "delete_token": data.get("delete_token"),
            "created_at": data.get("created_at") or datetime.now().astimezone().isoformat(timespec="seconds"),
            "source": source,
        }
    )
    _SITES_CACHE["ts"] = 0.0  # 让首页的「每站几套」立刻重算，不然要等 60 秒
    return jsonify({"ok": True, "id": data.get("id"), "created_at": data.get("created_at")})


@api_share_bp.route("/api/share/<share_id>/import", methods=["POST"])
@login_required
def api_share_count(share_id: str):
    sid = _share_id_ok(share_id)
    if not sid:
        return _err(ValueError("分享编号不对"))
    try:
        data = _call("POST", "/api/share/%s/import" % sid)
    except Exception as exc:
        # 这条已下架要按 404 回、次数用完按 429，别压成 502
        return _err_up(exc)
    return jsonify(data)


@api_share_bp.route("/api/share/<share_id>", methods=["DELETE"])
@login_required
def api_share_delete(share_id: str):
    sid = _share_id_ok(share_id)
    if not sid:
        return _err(ValueError("分享编号不对"))
    token = ""
    for item in _read_mine():
        if item.get("id") == sid:
            token = item.get("delete_token") or ""
            break
    if not token:
        return _err(ValueError("这条记录不在本机，删不了（只保留本机发布过的分享）"))
    try:
        _call("DELETE", "/api/share/%s" % sid, headers={"X-Delete-Token": token})
    except Exception as exc:
        # 平台上已经没有了（删过、被举报隐藏、库被清过），本机记录也一并清掉。
        # 主判据是上游状态码：以前只按错误文案里的「不存在/已下架」匹配，上游改一句措辞
        # 就会退化成 502，用户看到「广场服务异常」却查不出原因。
        status = int(getattr(exc, "status", 0) or 0)
        if status in (404, 410) or "不存在" in str(exc) or "已下架" in str(exc):
            _forget_share(sid)
            _SITES_CACHE["ts"] = 0.0
            return jsonify({"ok": True, "gone": True})
        return _err_up(exc)
    _forget_share(sid)
    _SITES_CACHE["ts"] = 0.0  # 删完首页立刻少一套，不等 60 秒缓存过期
    return jsonify({"ok": True})


@api_share_bp.route("/api/share/mine", methods=["GET"])
@login_required
def api_share_mine():
    return jsonify({"ok": True, "items": _read_mine()})


def _version() -> str:
    try:
        from version import get_version

        return get_version()
    except Exception:
        return ""