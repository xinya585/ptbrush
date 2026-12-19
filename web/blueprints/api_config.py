import json
import os
import threading
from pathlib import Path

import qbittorrentapi
from datetime import datetime

from flask import Blueprint, jsonify, request
from loguru import logger
from pydantic import ValidationError

from config.config import (
    CONFIG_FILE_PATH,
    PROMOTION_META,
    PTBrushConfig,
    SiteModel,
    normalize_target_sites,
    parse_tracker_map,
    site_domain_of,
    site_key,
)
from ptsite import TorrentFetch, normalize_type, site_type_options
from paths import data_dir
from web.auth import login_required
from web.config_io import atomic_write, merge_with_mask, read_raw
from web.config_schemas import (
    ConfigPayload,
    DownloadersPayload,
    HeaderInput,
    TestDownloaderPayload,
    TestSitePayload,
)
from web.config_serializer import (
    expand_work_time,
    humanize_size,
    mask,
    to_unit_string,
)
from web.runtime import reschedule_brush, reschedule_check

api_config_bp = Blueprint("api_config", __name__)
TEST_DOWNLOADER_TIMEOUT = 5

def _serialize_brush(brush, sites=None) -> dict:
    return {
        "min_disk_space": humanize_size(brush.min_disk_space),
        "max_downloading_torrents": brush.max_downloading_torrents,
        "download_speed_min": getattr(brush, "download_speed_min", 0) or 0,
        "slow_delete_minutes": getattr(brush, "slow_delete_minutes", 0) or 0,
        "slow_delete_speed": getattr(brush, "slow_delete_speed", 0) or 0,
        "slow_up_delete_enabled": bool(getattr(brush, "slow_up_delete_enabled", False)),
        "slow_up_delete_minutes": getattr(brush, "slow_up_delete_minutes", 0) or 0,
        "slow_up_delete_speed": getattr(brush, "slow_up_delete_speed", 0) or 0,
        "max_no_activate_time": brush.max_no_activate_time,
        "free_end_delete_minutes": getattr(brush, "free_end_delete_minutes", 30),
        "work_time": brush.work_time or "",
        "work_time_hours": expand_work_time(brush.work_time or ""),
        "upload_cycle": brush.upload_cycle,
        "download_cycle": brush.download_cycle,
        "promotions": list(brush.promotions or []),
        "exclude_hr": bool(brush.exclude_hr),
        "min_free_hours": brush.min_free_hours,
        "brush_interval": brush.brush_interval,
        # 回给前端一律是域名键，和下拉框的 value 对齐（存量按站点名存的也能翻译过来）
        "target_sites": normalize_target_sites(brush.target_sites, sites) if sites is not None else list(brush.target_sites or []),
        # 「一个都不参与」开关：留空名单 + True 表示不刷任何站点（旧配置留空仍等于全部参与）
        "target_none": bool(getattr(brush, "target_none", False)),
        "site_rotate_fetch": bool(getattr(brush, "site_rotate_fetch", False)),
        "site_rotate_download": bool(getattr(brush, "site_rotate_download", False)),
        # ---- 刷流新增项 ----
        "seed_time": getattr(brush, "seed_time", 0),
        "hr_seed_time": getattr(brush, "hr_seed_time", 0),
        "seed_ratio": getattr(brush, "seed_ratio", 0),
        "include": getattr(brush, "include", "") or "",
        "exclude": getattr(brush, "exclude", "") or "",
        "size": getattr(brush, "size", "") or "",
        "seeder": getattr(brush, "seeder", "") or "",
        "pubtime": getattr(brush, "pubtime", "") or "",
        "fail_backoff_minutes": getattr(brush, "fail_backoff_minutes", 1440),
        "qb_category": getattr(brush, "qb_category", "ptbrush") or "ptbrush",
        "check_interval": getattr(brush, "check_interval", 5),
        # ---- 删种/抓种/抢种闸门（1.3.6）----
        "keep_tags": getattr(brush, "keep_tags", "") or "",
        "delete_window": getattr(brush, "delete_window", "") or "",
        "black_car_enabled": bool(getattr(brush, "black_car_enabled", False)),
        "black_car_dl_speed": float(getattr(brush, "black_car_dl_speed", 0) or 0),
        "black_car_up_speed": float(getattr(brush, "black_car_up_speed", 0) or 0),
        "black_car_minutes": int(getattr(brush, "black_car_minutes", 0) or 0),
        "slow_car_enabled": bool(getattr(brush, "slow_car_enabled", False)),
        "slow_car_dl_speed": float(getattr(brush, "slow_car_dl_speed", 0) or 0),
        "slow_car_up_speed": float(getattr(brush, "slow_car_up_speed", 0) or 0),
        "slow_car_minutes": int(getattr(brush, "slow_car_minutes", 0) or 0),
        "add_timeout_hours": float(getattr(brush, "add_timeout_hours", 0) or 0),
        "ratio_mode": getattr(brush, "ratio_mode", "download") or "download",
        "fetch_max_sleep_minutes": int(getattr(brush, "fetch_max_sleep_minutes", 0) or 0),
        "max_add_per_hour": int(getattr(brush, "max_add_per_hour", 0) or 0),
        "auto_reannounce": bool(getattr(brush, "auto_reannounce", True)),
        "reannounce_minutes": int(getattr(brush, "reannounce_minutes", 0) or 0),
        "max_global_dl_speed": float(getattr(brush, "max_global_dl_speed", 0) or 0),
        "max_global_up_speed": float(getattr(brush, "max_global_up_speed", 0) or 0),
        # 默认站点体积配额（GiB）：站点自己没设上限时用这个值，0 = 不限制
        "site_quota": float(getattr(brush, "site_quota", 0) or 0),
    }


def _serialize_downloader(dl) -> dict:
    if dl is None:
        return {
            "alias": "",
            "url": "",
            "auth_type": "password",
            "username": "",
            "password": "",
            "api_key": "",
            "save_path": "",
        }
    # 内网自用，密码/密钥直接明文回显，方便核对
    return {
        "alias": getattr(dl, "alias", "") or "",
        "url": dl.url,
        "auth_type": dl.auth_type,
        "username": dl.username,
        "password": dl.password or "",
        "api_key": dl.api_key or "",
        # 站点没填保存路径时用这个默认值
        "save_path": getattr(dl, "save_path", "") or "",
    }


def _serialize_downloaders(cfg: PTBrushConfig) -> list:
    """归一化后的下载器列表（老的单个 [downloader] 会变成一条 alias=默认）。"""
    return [_serialize_downloader(dl) for dl in cfg.downloader_list()]


def _serialize_cookiecloud(cc) -> dict:
    if cc is None:
        return {"server": "", "uuid": "", "password": ""}
    return {
        "server": cc.server or "",
        "uuid": cc.uuid or "",
        "password": mask(cc.password),
    }


def _serialize_sites(sites) -> list:
    result = []
    for site in sites or []:
        options = site.options or {}
        result.append(
            {
                # 「参与刷流的站点」下拉的 value 直接用后端算出的稳定键（域名优先），
                # 前端不要自己再推导一遍，否则馒头这类 base_url 带子域名的站会错位
                "key": site_key(site),
                "name": site.name,
                "type": site.type or "",
                "base_url": site.base_url or "",
                "rss_url": options.get("rss_url") or "",
                "cookie": mask(site.cookie or ""),
                "headers": [
                    {"key": h.key, "value": mask(h.value)} for h in (site.headers or [])
                ],
                "priority": getattr(site, "priority", 5),
                "enabled": bool(getattr(site, "enabled", True)),
                # 空串 = 用第一个（主下载器），别名则按名字绑定
                "downloader": getattr(site, "downloader", "") or "",
                "save_path": getattr(site, "save_path", "") or "",
                "api_key": mask(getattr(site, "api_key", "") or ""),
                "user_agent": options.get("user_agent") or "",
                "timeout": options.get("timeout", 15),
            }
        )
    return result


def _payload_to_toml_dict(payload: ConfigPayload) -> dict:
    """把 input schema 转成 toml 写入用的 dict 形态，保留人类可读单位字符串。"""
    b = payload.brush
    sites_dict = []
    for s in payload.sites:
        item = {
            "name": s.name,
            "base_url": s.base_url or "",
            "cookie": s.cookie,
            "headers": [{"key": h.key, "value": h.value} for h in s.headers],
        }
        # 解析方式留空 = 自动推断，不往 toml 里写空串
        if (s.type or "").strip():
            item["type"] = s.type.strip()
        # 刷流配置页只带站点名/地址/Cookie/RSS 这几个字段：优先级、启用状态、超时
        # 这些由「站点配置」页管的设置没传就不能写默认值，否则整份保存一次
        # 就把停用的站点重新启用、把改过的优先级和超时冲回 5 / 15。
        if s.priority is not None:
            item["priority"] = s.priority
        if s.enabled is not None:
            item["enabled"] = bool(s.enabled)
        if (s.api_key or "").strip():
            item["api_key"] = s.api_key
        # 下载器绑定与保存路径同理：空值不写，保留站点页里的设置
        if (s.downloader or "").strip():
            item["downloader"] = s.downloader
        if (s.save_path or "").strip():
            item["save_path"] = s.save_path.strip()
        options = {"rss_url": s.rss_url, "user_agent": s.user_agent}
        if s.timeout is not None:
            options["timeout"] = s.timeout
        item["options"] = {k: v for k, v in options.items() if v not in (None, "")}
        sites_dict.append(item)

    brush_dict = {
        "min_disk_space": to_unit_string(b.min_disk_space.value, b.min_disk_space.unit),
        "site_quota": float(getattr(b, "site_quota", 0) or 0),
        "max_downloading_torrents": b.max_downloading_torrents,
        "download_speed_min": float(getattr(b, "download_speed_min", 0) or 0),
        "slow_delete_minutes": int(getattr(b, "slow_delete_minutes", 0) or 0),
        "slow_delete_speed": float(getattr(b, "slow_delete_speed", 0) or 0),
        "slow_up_delete_enabled": bool(getattr(b, "slow_up_delete_enabled", False)),
        "slow_up_delete_minutes": int(getattr(b, "slow_up_delete_minutes", 0) or 0),
        "slow_up_delete_speed": float(getattr(b, "slow_up_delete_speed", 0) or 0),
        "max_no_activate_time": b.max_no_activate_time,
        "free_end_delete_minutes": int(getattr(b, "free_end_delete_minutes", 30) or 0),
        "work_time": b.work_time,
        "upload_cycle": b.upload_cycle,
        "download_cycle": b.download_cycle,
        "promotions": list(b.promotions or []),
        "exclude_hr": bool(b.exclude_hr),
        "min_free_hours": b.min_free_hours,
        "brush_interval": b.brush_interval,
        # 统一存域名：站点改成中文名之后选择项依然有效（同时剔除已删除的站点）。
        # 本次没提交站点列表时不做剔除：站点由独立接口维护，不能因为一次只改刷流参数
        # 就把「参与刷流的站点」整列清空。
        "target_sites": (
            normalize_target_sites(b.target_sites, sites_dict)
            if sites_dict
            else [str(t).strip() for t in (b.target_sites or []) if str(t).strip()]
        ),
        "target_none": bool(getattr(b, "target_none", False)),
        "site_rotate_fetch": bool(getattr(b, "site_rotate_fetch", False)),
        "site_rotate_download": bool(getattr(b, "site_rotate_download", False)),
        # ---- 刷流新增项 ----
        "seed_time": b.seed_time,
        "hr_seed_time": b.hr_seed_time,
        "seed_ratio": b.seed_ratio,
        "include": (b.include or "").strip(),
        "exclude": (b.exclude or "").strip(),
        "size": (b.size or "").strip(),
        "seeder": (b.seeder or "").strip(),
        "pubtime": (b.pubtime or "").strip(),
        "fail_backoff_minutes": b.fail_backoff_minutes,
        "qb_category": (b.qb_category or "ptbrush").strip() or "ptbrush",
        "check_interval": b.check_interval,
        # ---- 删种/抓种/抢种闸门（1.3.6）----
        "keep_tags": (b.keep_tags or "").strip(),
        "delete_window": (b.delete_window or "").strip(),
        "black_car_enabled": bool(b.black_car_enabled),
        "black_car_dl_speed": float(b.black_car_dl_speed or 0),
        "black_car_up_speed": float(b.black_car_up_speed or 0),
        "black_car_minutes": int(b.black_car_minutes or 0),
        "slow_car_enabled": bool(b.slow_car_enabled),
        "slow_car_dl_speed": float(b.slow_car_dl_speed or 0),
        "slow_car_up_speed": float(b.slow_car_up_speed or 0),
        "slow_car_minutes": int(b.slow_car_minutes or 0),
        "add_timeout_hours": float(b.add_timeout_hours or 0),
        "ratio_mode": b.ratio_mode or "download",
        "fetch_max_sleep_minutes": int(b.fetch_max_sleep_minutes or 0),
        "max_add_per_hour": int(b.max_add_per_hour or 0),
        "auto_reannounce": bool(b.auto_reannounce),
        "reannounce_minutes": int(b.reannounce_minutes or 0),
        "max_global_dl_speed": float(b.max_global_dl_speed or 0),
        "max_global_up_speed": float(b.max_global_up_speed or 0),
    }
    result = {
        "brush": brush_dict,
        "sites": sites_dict,
    }
    # CookieCloud 凭据归「安全设置」页管；刷流配置页不提交这段，不能顺手写空值把它抹掉
    if payload.cookiecloud is not None:
        result["cookiecloud"] = {
            "server": payload.cookiecloud.server,
            "uuid": payload.cookiecloud.uuid,
            "password": payload.cookiecloud.password,
        }
    # 下载器现在由独立的「下载器配置」页维护；刷流配置页不传这段时保留原值
    if payload.downloader is not None:
        result["downloader"] = {
            "url": payload.downloader.url,
            "auth_type": payload.downloader.auth_type,
            "username": payload.downloader.username,
            "password": payload.downloader.password,
            "api_key": payload.downloader.api_key,
            "save_path": payload.downloader.save_path,
        }
    return result


@api_config_bp.route("/api/config", methods=["GET"])
@login_required
def get_config():
    try:
        config = PTBrushConfig()
        return jsonify(
            {
                "brush": _serialize_brush(config.brush, config.sites),
                "downloader": _serialize_downloader(config.downloader_named()),
                "downloaders": _serialize_downloaders(config),
                "cookiecloud": _serialize_cookiecloud(config.cookiecloud),
                "sites": _serialize_sites(config.sites),
                "supported_sites": [
                    item["value"] for item in site_type_options()
                ],
                "site_types": site_type_options(),
                "promotion_types": [dict(item) for item in PROMOTION_META],
                # 页面拿这个版本号回传保存；不一致说明页面数据过期，拒绝保存
                "rev": config_rev(),
            }
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def config_rev() -> str:
    """配置文件的版本指纹：修改时间 + 大小。任何一次保存都会让它变，据此判断页面是不是拿的旧数据。"""
    try:
        st = os.stat(CONFIG_FILE_PATH)
        return f"{st.st_mtime_ns}-{st.st_size}"
    except Exception:
        return ""


@api_config_bp.route("/api/config", methods=["PUT"])
@login_required
def update_config():
    raw_body = request.get_json(silent=True) or {}
    page_rev = str(raw_body.pop("rev", "") or "")
    if page_rev:
        current = config_rev()
        if current and page_rev != current:
            return jsonify({
                "error": "配置在你打开页面之后被改动过（可能是另一个页面、另一个窗口，或站点/下载器保存过）。"
                         "为避免覆盖，这次没有保存。请刷新页面确认最新内容后重试。",
                "stale": True,
                "rev": current,
            }), 409

    try:
        payload = ConfigPayload.model_validate(raw_body)
    except ValidationError as e:
        return jsonify({"error": "请求格式错误", "details": e.errors()}), 400

    try:
        new_dict = _payload_to_toml_dict(payload)
        old_dict = read_raw()
        merged = merge_with_mask(old_dict, new_dict)

        # 二次校验：跑现有 field_validator（如 parse_size / parse_speed / parse_time_ranges）
        try:
            cfg_obj = PTBrushConfig.model_validate(merged)
        except ValidationError as e:
            return jsonify({"error": "配置校验失败", "details": e.errors()}), 400

        # 用「提交上来的原始站点键」校验（normalize 会把不存在的键直接过滤掉，那就查不出来了）：
        # 出现站点列表里没有的键，说明页面拿的是旧列表，直接拒绝而不是静默丢站点
        raw_targets = []
        if payload.brush is not None:
            raw_targets = [str(t).strip() for t in (payload.brush.target_sites or []) if str(t).strip()]
        pool = payload.sites or (cfg_obj.sites or [])
        known = {site_key(x) for x in (pool or [])}
        unknown = [k for k in raw_targets if k not in known]
        if unknown:
            return jsonify({
                "error": "配置里有当前站点列表中不存在的站点：" + "、".join(unknown)
                         + "。请刷新页面重新选择「参与刷流的站点」后保存。",
                "unknown_sites": unknown,
            }), 400

        # 名单变窄却没人动过开关 → 说明页面拿的是旧数据（这次就发生过：只点「填推荐值」保存，馒头被顺手踢掉）
        if payload.brush is not None and not bool(getattr(payload, "targets_touched", False)):
            pool_sites = cfg_obj.sites or []

            def _key_set(raw):
                # 空列表 = 全部站点参与，要展开成实际站点键再比，否则「恢复成全站」会被误判成缩窄
                norm = [str(k) for k in normalize_target_sites(raw, pool_sites)]
                if norm:
                    return set(norm)
                return {site_key(x) for x in pool_sites}

            old_norm = _key_set((old_dict.get("brush") or {}).get("target_sites") or [])
            new_norm = _key_set((merged.get("brush") or {}).get("target_sites") or [])
            removed = sorted(old_norm - new_norm)
            if removed:
                return jsonify({
                    "error": "这次保存会把参与刷流的站点从「{}」缩成「{}」，但你并没有改动站点开关，"
                             "页面数据可能过期。请刷新页面再做一次；确实不想刷这些站，"
                             "请在「参与刷流的站点」里手动关掉它们。".format(
                                 "、".join(sorted(old_norm)) or "全部站点",
                                 "、".join(sorted(new_norm)) or "全部站点",
                             ),
                    "removed_sites": removed,
                }), 400

        # 保存前后的刷流站点名单写进日志，方便回溯（以前这里丢过站点、事后无从查起）
        old_targets = [str(t) for t in ((old_dict.get("brush") or {}).get("target_sites") or [])]
        new_targets = [str(t) for t in ((merged.get("brush") or {}).get("target_sites") or [])]
        if old_targets != new_targets:
            logger.warning(
                "参与刷流站点变更：{} → {}".format(
                    "、".join(old_targets) or "全部站点",
                    "、".join(new_targets) or "全部站点",
                )
            )

        atomic_write(merged)
        # 间隔能即时生效就即时生效，省得为了改个数字重启容器
        applied = reschedule_brush(merged["brush"].get("brush_interval", 15))
        # 检查周期（删种/状态检查）也一起重排
        check_applied = reschedule_check(merged["brush"].get("check_interval", 10))
        brush_minutes = merged["brush"].get("brush_interval", 15)
        check_minutes = merged["brush"].get("check_interval", 10)
        if applied and check_applied:
            message = (
                f"已保存，刷流间隔每 {brush_minutes} 分钟、检查周期每 {check_minutes} 分钟，均即时生效"
            )
        elif applied or check_applied:
            message = "已保存，部分周期已即时生效，其余重启容器后生效"
        else:
            message = "已保存，配置将在下次任务周期自动生效（重启容器后全部生效）"
        return jsonify({
            "ok": True,
            "message": message,
            "brush_interval_applied": applied,
            "check_interval_applied": check_applied,
            "sites_count": len(merged.get("sites") or []),
            "rev": config_rev(),
        })
    except Exception as e:
        return jsonify({"error": f"保存失败：{e}"}), 500


def _resolve_secret(value: str, fallback: str) -> str:
    """前端传 *** 或空 → 用 fallback（旧值）；否则用前端的。"""
    return fallback if value in ("", "***") else value


def _clean_alias(raw: str, idx: int) -> str:
    alias = (raw or "").strip() or f"下载器{idx}"
    return alias[:20]


@api_config_bp.route("/api/downloaders", methods=["GET"])
@login_required
def get_downloaders():
    """下载器列表（支持多个 qBittorrent，每项带别名）+ tracker 映射规则。"""
    try:
        cfg = PTBrushConfig()
        return jsonify(
            {
                "downloaders": _serialize_downloaders(cfg),
                "tracker_map": (cfg.tracker_map.rules if cfg.tracker_map else "") or "",
            }
        )
    except Exception as e:
        return jsonify({"error": f"读取下载器配置失败：{e}"}), 500


@api_config_bp.route("/api/downloaders", methods=["PUT"])
@login_required
def update_downloaders():
    """整体保存下载器列表：新增 / 改别名 / 改地址 / 删除，都只动 downloaders 段。"""
    try:
        payload = DownloadersPayload.model_validate(request.get_json(silent=True) or {})
    except ValidationError as e:
        return jsonify({"error": "请求格式错误", "details": e.errors()}), 400

    items: list = []
    aliases: set = set()
    for idx, dl in enumerate(payload.downloaders, 1):
        url = (dl.url or "").strip().rstrip("/")
        if not url:
            return jsonify({"error": f"第 {idx} 个下载器没填地址"}), 400
        if not url.startswith(("http://", "https://")):
            return jsonify({"error": f"第 {idx} 个下载器地址要带 http:// 或 https://"}), 400
        alias = _clean_alias(dl.alias, idx)
        if alias in aliases:
            return jsonify({"error": f"下载器别名「{alias}」重复了，每个下载器要给不同的名字"}), 400
        aliases.add(alias)
        items.append(
            {
                "alias": alias,
                "url": url,
                "auth_type": dl.auth_type,
                "username": dl.username or "",
                "password": dl.password or "",
                "api_key": dl.api_key or "",
                "save_path": (dl.save_path or "").strip(),
            }
        )

    try:
        old = read_raw()
        old_items = [d for d in (old.get("downloaders") or []) if isinstance(d, dict)]
        legacy = old.get("downloader") if isinstance(old.get("downloader"), dict) else None
        pool = old_items + ([legacy] if legacy else [])

        # 别名改名迁移：同一地址的下载器换了别名时，站点里绑定的旧别名要跟着改，
        # 否则 _qb_for_site 找不到别名会静默退回主下载器——种子落到错误的盘、配额也按另一台算。
        alias_moves = _alias_moves(pool, items)

        for dl in items:
            # 按别名优先、其次按地址找历史值：留空则沿用原来的密码 / API Key
            prev = next((o for o in pool if (o.get("alias") or "").strip() == dl["alias"]), None)
            if prev is None:
                prev = next(
                    (o for o in pool if (o.get("url") or "").strip().rstrip("/") == dl["url"]), None
                )
            prev = prev or {}
            dl["password"] = _resolve_secret(dl["password"], prev.get("password", "") or "")
            dl["api_key"] = _resolve_secret(dl["api_key"], prev.get("api_key", "") or "")

        # tracker 映射规则：一起提交时随本次保存落盘；不传（None）表示这次不动规则
        rules_text = None
        rules_missing = []
        if payload.tracker_map is not None:
            rules_text = str(payload.tracker_map or "").replace("\r\n", "\n").strip("\n")
            try:
                parsed_rules = parse_tracker_map(rules_text)
                known = set()
                for s in (PTBrushConfig().sites or []):
                    domain = site_domain_of(getattr(s, "domain", "") or "")
                    if not domain:
                        domain = site_domain_of(getattr(s, "base_url", "") or "")
                    if domain:
                        known.add(domain)
                rules_missing = [
                    f"{k} -> {v}"
                    for k, v in parsed_rules.items()
                    if (site_domain_of(v) or v) not in known
                ]
            except Exception as e:  # noqa: BLE001
                logger.warning(f"解析 tracker 映射规则失败: {e}")

        merged = dict(old)
        merged["downloaders"] = items
        # 迁移收口：删掉单下载器老段，避免两份真相
        merged.pop("downloader", None)
        if rules_text is not None:
            merged["tracker_map"] = {"rules": rules_text}

        # 站点绑定的下载器别名跟着改名走；绑定到已删除别名的给出提示（否则会静默退回主下载器）
        site_warnings: list = []
        new_aliases = {dl["alias"] for dl in items}
        sites_raw = [s for s in (merged.get("sites") or []) if isinstance(s, dict)]
        for s in sites_raw:
            cur = str(s.get("downloader") or "").strip()
            if not cur:
                continue
            if cur in alias_moves:
                s["downloader"] = alias_moves[cur]
                site_warnings.append(
                    f"站点「{s.get('name') or s.get('domain') or ''}」的下载器绑定已随别名迁移：{cur} → {alias_moves[cur]}"
                )
            elif cur not in new_aliases:
                site_warnings.append(
                    f"站点「{s.get('name') or s.get('domain') or ''}」绑定的下载器「{cur}」已不存在，该站会退回主下载器"
                )
        if alias_moves:
            logger.info("下载器别名迁移：" + "、".join(f"{k} → {v}" for k, v in alias_moves.items()))
        for w in site_warnings:
            logger.warning(w)
        PTBrushConfig.model_validate(merged)
        atomic_write(merged)
        logger.info(
            "下载器列表已保存：" + (", ".join(d["alias"] for d in items) if items else "（空）")
        )
        if rules_text is not None:
            logger.info(
                "tracker 映射规则已保存："
                + (str(len(parse_tracker_map(rules_text))) + " 条" if rules_text.strip() else "（空）")
            )
            # 规则刚改过：后台按新规则补一遍 qB 站点标签，不用等下一个 10 分钟周期
            threading.Thread(target=_sync_site_tags_async, name="tracker-map-sync", daemon=True).start()
        cfg_after = PTBrushConfig()
        return jsonify(
            {
                "ok": True,
                "message": "下载器配置已保存" if items else "已清空下载器配置",
                "downloaders": _serialize_downloaders(cfg_after),
                "tracker_map": (cfg_after.tracker_map.rules if cfg_after.tracker_map else "") or "",
                # 映射域名在站点管理里不存在时，这些规则不会生效，前端提示用户
                "tracker_map_missing": rules_missing,
                "warnings": site_warnings,
            }
        )
    except Exception as e:
        return jsonify({"error": f"保存下载器配置失败：{e}"}), 500


def _alias_moves(pool: list, items: list) -> dict:
    """旧别名 → 新别名：同一地址的下载器改了名。

    只按地址对应，别按顺序猜：用户可能同时改地址和别名，那种情况无法自动判断，
    宁可不动（站点会退回主下载器并给出提示），也不要绑错盘。
    """
    moves: dict = {}
    for dl in items:
        for o in pool:
            o_alias = str(o.get("alias") or "").strip()
            o_url = str(o.get("url") or "").strip().rstrip("/")
            if o_alias and o_alias != dl["alias"] and o_url and o_url == dl["url"]:
                moves.setdefault(o_alias, dl["alias"])
    return moves


def _sync_site_tags_async() -> None:
    """保存 tracker 规则后异步补一次站点标签（失败只记日志，不影响保存接口）。"""
    try:
        from tasks import sync_qb_site_tags

        sync_qb_site_tags()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"按新的 tracker 映射规则补站点标签失败: {e}")


@api_config_bp.route("/api/config/test-downloader", methods=["POST"])
@login_required
def test_downloader():
    try:
        payload = TestDownloaderPayload.model_validate(request.get_json(silent=True) or {})
    except ValidationError as e:
        return jsonify({"error": "请求格式错误", "details": e.errors()}), 400

    cfg = PTBrushConfig()
    # 测试的是哪个下载器：优先按别名取它的历史凭据，取不到就退回主下载器
    prev = cfg.downloader_named(getattr(payload, "alias", "") or "")
    old_pwd = prev.password if prev else ""
    old_api_key = prev.api_key if prev else ""
    password = _resolve_secret(payload.password, old_pwd)
    api_key = _resolve_secret(payload.api_key, old_api_key)

    qb = None
    try:
        client_kwargs = {
            "host": payload.url,
            "REQUESTS_ARGS": {"timeout": TEST_DOWNLOADER_TIMEOUT},
        }
        if payload.auth_type == "api_key":
            client_kwargs["api_key"] = api_key
        else:
            client_kwargs["username"] = payload.username
            client_kwargs["password"] = password
        qb = qbittorrentapi.Client(**client_kwargs)
        qb.auth_log_in()
        return jsonify({"ok": True, "message": "连接成功"})
    except Exception as e:
        return jsonify({"ok": False, "message": f"连接失败：{e}"}), 200
    finally:
        if qb is not None:
            try:
                qb.auth_log_out()
            except Exception:
                pass


@api_config_bp.route("/api/config/health", methods=["GET"])
@login_required
def config_health():
    cfg = PTBrushConfig()
    missing = []
    dls = cfg.downloader_list()
    if not dls:
        missing.append("downloaders")
    else:
        # 任一连接缺关键项就算不健康：多下载器时逐条检查
        for idx, dl in enumerate(dls, 1):
            tag = f"downloaders[{dl.alias or idx}]"
            if not (dl.url or "").strip():
                missing.append(f"{tag}.url")
            if dl.auth_type == "api_key":
                if not dl.api_key:
                    missing.append(f"{tag}.api_key")
            else:
                # username 留空适配 qBittorrent 对可信地址放行登录的场景，不作为必填项
                if not dl.password:
                    missing.append(f"{tag}.password")
    if not cfg.sites:
        missing.append("sites")
    else:
        # 至少一个站点配置完整（按各自的解析器类型判断凭证）
        valid = False
        for s in cfg.sites:
            resolved = normalize_type(s.type) or (
                "mteam" if s.name in TorrentFetch.SITE_SPIDER_MAP
                else ("nexusphp" if s.base_url else ("rss" if (s.options or {}).get("rss_url") else ""))
            )
            if resolved == "mteam":
                valid = valid or any(h.value for h in (s.headers or []))
            elif resolved == "peergo":
                # PeerGo：API Key 读账号/列表，Cookie 下种，两者都算有效凭证
                valid = valid or bool(
                    (getattr(s, "api_key", "") or "").strip()
                    or (s.cookie or "").strip()
                    or any(h.value for h in (s.headers or []))
                )
            elif resolved == "nexusphp":
                valid = valid or bool(s.base_url and (s.cookie or any(h.value for h in (s.headers or []))))
            elif resolved == "gazelle":
                # Gazelle 音乐站全靠网页 Cookie 抓列表
                valid = valid or bool(s.base_url and (s.cookie or any(h.value for h in (s.headers or []))))
            elif resolved == "rss":
                valid = valid or bool((s.options or {}).get("rss_url"))
        if not valid:
            missing.append("sites[*].credentials")
    return jsonify({"ok": not missing, "missing": missing})


@api_config_bp.route("/api/config/test-site", methods=["POST"])
@login_required
def test_site():
    try:
        payload = TestSitePayload.model_validate(request.get_json(silent=True) or {})
    except ValidationError as e:
        return jsonify({"error": "请求格式错误", "details": e.errors()}), 400

    # 敏感值（cookie/header.value）若为 *** 或空，则从老配置回退
    cfg = PTBrushConfig()
    old_site = None
    for s in cfg.sites or []:
        if s.name == payload.name:
            old_site = s
            break
    old_cookie = old_site.cookie if old_site else ""
    cookie = _resolve_secret(payload.cookie, old_cookie)

    headers = []
    for h in payload.headers:
        old_value = ""
        if old_site:
            for oh in old_site.headers or []:
                if oh.key == h.key:
                    old_value = oh.value
                    break
        headers.append(HeaderInput(key=h.key, value=_resolve_secret(h.value, old_value)))

    base_url = (payload.base_url or (old_site.base_url if old_site else "") or "").strip()
    rss_url = (payload.rss_url or ((old_site.options or {}).get("rss_url") if old_site else "") or "").strip()
    site_type = (payload.type or (old_site.type if old_site else "") or "").strip()
    # API Key：空或 *** 时沿用老配置；PeerGo / M-Team 测试拉种都靠它
    api_key = _resolve_secret(
        payload.api_key, (getattr(old_site, "api_key", "") or "") if old_site else ""
    )
    options = dict(getattr(old_site, "options", None) or {})
    if base_url:
        options["base_url"] = base_url
    if rss_url:
        options["rss_url"] = rss_url

    try:
        site_model = SiteModel(
            name=payload.name,
            type=site_type,
            base_url=base_url,
            cookie=cookie,
            headers=headers,
            api_key=api_key,
            proxy=bool(payload.proxy),
            options=options,
        )
    except ValidationError as e:
        return jsonify({"ok": False, "message": f"配置不完整：{e.errors()[0]['msg']}"}), 200

    fetcher = None
    try:
        brush = cfg.brush
        fetcher = TorrentFetch(
            site_model,
            promotions=brush.promotions,
            exclude_hr=brush.exclude_hr,
            min_free_hours=brush.min_free_hours,
        )
        count = 0
        hr_count = 0
        promos = {}
        for torrent in fetcher.free_torrents:
            count += 1
            if torrent.hit_and_run:
                hr_count += 1
            promos[torrent.promotion] = promos.get(torrent.promotion, 0) + 1
            if count >= 5:
                break
        detail = f"其中 H&R {hr_count} 个，类型分布 {promos}" if count else ""
        return jsonify({
            "ok": True,
            "message": (
                f"解析器 {fetcher.site_type} 成功拉取 {count} 个种子（演示，仅尝试前 5 条）；"
                f"{detail}"
            ).strip("；"),
        })
    except Exception as e:
        return jsonify({"ok": False, "message": f"拉取失败：{e}"}), 200
    finally:
        if fetcher is not None:
            fetcher.close()


@api_config_bp.route("/api/brush/run", methods=["POST"])
@login_required
def brush_run():
    """手动跑一轮：选种加种 + 删种检查（与定时任务同一套逻辑），返回本轮诊断。"""
    from tasks.services import BrushService, QBTorrentService

    try:
        added = BrushService().brush()
    except Exception as e:
        logger.exception(f"手动刷流失败: {e}")
        return jsonify({"message": f"刷流失败：{e}"}), 500

    result = {"added": int(added or 0)}
    try:
        checker = QBTorrentService()
        checker.clean_will_expired()
        checker.clean_long_time_no_activate()
        result["check"] = checker.check_all()
    except Exception as e:
        logger.exception(f"手动删种检查失败: {e}")
        result["check_error"] = str(e)

    path = data_dir() / "brush_report.json"
    try:
        if path.exists():
            result["report"] = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return jsonify(result)


@api_config_bp.route("/api/brush/idle", methods=["GET"])
@login_required
def brush_idle():
    """列出「空转种」：免费期剩余不足 hours 小时（含已结束）且一点上传都没有的种子。"""
    from datetime import datetime, timedelta

    from tasks.services import QBTorrentService

    try:
        hours = float(request.args.get("hours", 1) or 1)
    except (TypeError, ValueError):
        hours = 1.0
    hours = max(0.0, min(hours, 240.0))
    deadline = datetime.now() + timedelta(hours=hours)
    svc = QBTorrentService()
    hr_keys = set()
    try:
        hr_keys = svc._hit_and_run_keys()
    except Exception:
        pass
    # 保护名单里的种子不参与任何删种（包括这个手动清理面板）：列出来容易被误清
    keep = svc._keep_tokens()

    items = []
    for qb in svc._qbs:
        for t in qb.torrents:
            if t.free_end_time and t.free_end_time > deadline:
                continue
            if int(t.up_total_size or 0) > 0:
                continue
            if (t.site, str(t.torrent_id)) in hr_keys:
                continue
            if QBTorrentService._is_protected(t, keep):
                continue
            items.append({
                "hash": t.hash,
                "name": t.name,
                "site": t.site,
                "torrent_id": t.torrent_id,
                "free_end_time": t.free_end_time.strftime("%m-%d %H:%M") if t.free_end_time else "",
                "size": int(t.total_size or t.size or 0),
                "progress": round(float(t.progress or 0), 3),
                "upspeed": int(t.upspeed or 0),
                "qb_alias": getattr(qb, "alias", "") or "",
            })
    items.sort(key=lambda x: x["free_end_time"])
    return jsonify({"hours": hours, "count": len(items), "items": items})


@api_config_bp.route("/api/brush/idle/clean", methods=["POST"])
@login_required
def brush_idle_clean():
    """按 hash 删除指定的空转种（种子 + 文件一起删，删前 reannounce 声明）。"""
    from tasks.services import QBTorrentService

    payload = request.get_json(silent=True) or {}
    hashes = [str(h) for h in (payload.get("hashes") or []) if h]
    if not hashes:
        return jsonify({"message": "没有要删除的种子", "deleted": 0}), 400

    svc = QBTorrentService()
    keep = svc._keep_tokens()
    deleted, failed, skipped = 0, [], []
    for qb in svc._qbs:
        matched = [h for h in hashes if h]
        try:
            before = {t.hash: t for t in qb.torrents}
        except Exception:
            before = {}
        hit = [h for h in matched if h in before]
        if not hit:
            continue
        # 保护名单优先：就算前端把它混进来也不删
        protected = [h for h in hit if QBTorrentService._is_protected(before[h], keep)]
        if protected:
            skipped.extend(protected)
            hit = [h for h in hit if h not in protected]
        if not hit:
            continue
        try:
            qb.reannounce(hit)
            # delete_torrents 会反查确认，返回 False 说明种子还在，不能算删掉
            if not qb.delete_torrents(hit):
                failed.extend(hit)
                continue
            deleted += len(hit)
            logger.info(f"手动清理空转种 {len(hit)} 个: {hit}")
            # 手动删的也进「删种记录」，原因写清楚是手动清的、当时什么状态
            for h in hit:
                t = before.get(h)
                if t is None:
                    continue
                parts = []
                try:
                    if t.free_end_time:
                        left = (t.free_end_time - datetime.now()).total_seconds() / 3600
                        parts.append(f"免费剩余 {left:.1f} 小时")
                except Exception:
                    pass
                parts.append(f"已上传 {getattr(t, 'up_total_size', 0) / 1024 ** 3:.2f} GiB")
                parts.append(f"已下载 {getattr(t, 'dl_total_size', 0) / 1024 ** 3:.2f} GiB")
                svc._record_deletion(
                    t, "手动清理空转种（免费快结束且一直没有上传）", rule="手动",
                    detail="，".join(parts),
                )
        except Exception as e:
            logger.exception(f"手动清理空转种失败: {e}")
            failed.extend(hit)

    out = {"deleted": deleted, "failed": failed}
    msg = f"已删除 {deleted} 个空转种"
    if failed:
        msg += f"，{len(failed)} 个没删掉（qB 里还在）"
    if skipped:
        out["skipped_protected"] = skipped
        msg += f"，{len(skipped)} 个在保护名单里已跳过"
    out["message"] = msg
    return jsonify(out)


@api_config_bp.route("/api/brush/report", methods=["GET"])
@login_required
def brush_report():
    """最近一轮刷流的运行诊断：候选数、被拒原因分布、实际加种数。"""
    path = data_dir() / "brush_report.json"
    if not path.exists():
        return jsonify({"available": False, "report": None})
    try:
        return jsonify({"available": True, "report": json.loads(path.read_text(encoding="utf-8"))})
    except Exception as e:
        logger.warning(f"读取刷流诊断报告失败: {e}")
        return jsonify({"available": False, "report": None, "error": str(e)})
