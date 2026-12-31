import json
import os
import threading
import time
from pathlib import Path
from typing import List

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
    first_rss_url,
    normalize_target_sites,
    parse_tracker_map,
    rss_url_list,
    site_domain_of,
    site_key,
    validate_config_dict,
)
from ptsite import TorrentFetch, site_type_options
from paths import data_dir
from web.auth import login_required
from web.config_io import atomic_write, merge_with_mask, read_raw, with_config_lock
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


def _close_qbs(qbs) -> None:
    """把临时建的下载器客户端登出。

    QBTorrentService 构造时就已经逐台 auth_log_in 了，用完不 close 的话 qB 侧的
    会话只能等它自己重启才清：保存一次刷流配置会建一批（两个预览各一批），
    空转种面板每打开一次也会建一批。
    """
    for qb in qbs or []:
        try:
            qb.close()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"关闭下载器会话失败（忽略）: {e}")


def _int_or(value, default: int = 0) -> int:
    """任意值转 int，转不动退回默认：适配器/下载器给的"12 个"、"12.5"不该带崩整个接口。"""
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


def _serialize_brush(brush, sites=None) -> dict:
    return {
        "min_disk_space": humanize_size(brush.min_disk_space),
        "max_downloading_torrents": brush.max_downloading_torrents,
        "download_speed_min": getattr(brush, "download_speed_min", 2.0) or 0,
        "slow_delete_minutes": getattr(brush, "slow_delete_minutes", 15) or 0,
        "slow_delete_speed": getattr(brush, "slow_delete_speed", 1.0) or 0,
        "slow_up_delete_enabled": bool(getattr(brush, "slow_up_delete_enabled", False)),
        "slow_up_delete_minutes": getattr(brush, "slow_up_delete_minutes", 0) or 0,
        "slow_up_delete_speed": getattr(brush, "slow_up_delete_speed", 0.1) or 0,
        "max_no_activate_time": brush.max_no_activate_time,
        "free_end_delete_minutes": getattr(brush, "free_end_delete_minutes", 20),
        "work_time": brush.work_time or "",
        "work_time_hours": expand_work_time(brush.work_time or ""),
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
        "seed_time": getattr(brush, "seed_time", 12),
        "hr_seed_time": getattr(brush, "hr_seed_time", 72),
        "seed_ratio": getattr(brush, "seed_ratio", 1),
        # 保种总量上限（GiB，0 = 关闭）：达到后按做种时长从长到短删最早的
        "seed_volume_gb": float(getattr(brush, "seed_volume_gb", 0) or 0),
        # 掉线下载器忽略时长（小时，0 = 不忽略）：只影响保种总量的统计口径
        "seed_pool_offline_ignore_hours": float(
            getattr(brush, "seed_pool_offline_ignore_hours", 0) or 0
        ),
        "condition_delete_max_per_round": int(getattr(brush, "condition_delete_max_per_round", 20) or 0),
        "include": getattr(brush, "include", "") or "",
        "exclude": getattr(brush, "exclude", "") or "",
        "size": getattr(brush, "size", "1-100") or "",
        "seeder": getattr(brush, "seeder", "20") or "",
        "pubtime": getattr(brush, "pubtime", "60") or "",
        "fail_backoff_minutes": getattr(brush, "fail_backoff_minutes", 1440),
        "qb_category": getattr(brush, "qb_category", "ptbrush") or "ptbrush",
        "check_interval": getattr(brush, "check_interval", 5),
        # ---- 删种/抓种/抢种闸门（1.3.6）----
        "keep_tags": getattr(brush, "keep_tags", "") or "",
        "delete_window": getattr(brush, "delete_window", "") or "",
        "black_car_enabled": bool(getattr(brush, "black_car_enabled", False)),
        "black_car_dl_speed": float(getattr(brush, "black_car_dl_speed", 5.0) or 0),
        "black_car_up_speed": float(getattr(brush, "black_car_up_speed", 0.5) or 0),
        "black_car_minutes": int(getattr(brush, "black_car_minutes", 10) or 0),
        "slow_car_enabled": bool(getattr(brush, "slow_car_enabled", False)),
        "slow_car_dl_speed": float(getattr(brush, "slow_car_dl_speed", 0.5) or 0),
        "slow_car_up_speed": float(getattr(brush, "slow_car_up_speed", 0.2) or 0),
        "slow_car_minutes": int(getattr(brush, "slow_car_minutes", 5) or 0),
        "add_timeout_hours": float(getattr(brush, "add_timeout_hours", 0) or 0),
        "ratio_mode": getattr(brush, "ratio_mode", "download") or "download",
        "fetch_max_sleep_minutes": int(getattr(brush, "fetch_max_sleep_minutes", 0) or 0),
        "max_add_per_hour": int(getattr(brush, "max_add_per_hour", 0) or 0),
        "auto_reannounce": bool(getattr(brush, "auto_reannounce", True)),
        "reannounce_minutes": int(getattr(brush, "reannounce_minutes", 5) or 0),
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
    """整段回给页面：凭据 + 自动同步三项。

    三项必须一起回，否则「原样保存」会把它们抹成默认值（auto_sync 默认关闭），
    用户什么都没改，自动同步就被静默关掉了。
    """
    if cc is None:
        return {
            "server": "", "uuid": "", "password": "",
            "auto_sync": False, "sync_interval": 60,
            "sync_triggers": ["changed", "failed"],
        }
    return {
        "server": cc.server or "",
        "uuid": cc.uuid or "",
        "password": mask(cc.password),
        "auto_sync": bool(cc.auto_sync),
        "sync_interval": int(cc.sync_interval or 60),
        "sync_triggers": list(cc.sync_triggers or []),
    }


def _serialize_sites(sites) -> list:
    result = []
    for site in sites or []:
        options = site.options or {}
        # 只配 rss_urls（手写 TOML 的多地址）的站点，options 里没有 rss_url 这个键：
        # 直接读 options["rss_url"] 会让刷流配置页的站点表把「RSS 地址」显示成空，
        # 用户以为站点没配源、或者顺手再填一遍，等于凭空多抓一轮。统一走 first_rss_url。
        rss_url = first_rss_url(options)
        rss_urls = rss_url_list(options)
        result.append(
            {
                # 「参与刷流的站点」下拉的 value 直接用后端算出的稳定键（域名优先），
                # 前端不要自己再推导一遍，否则馒头这类 base_url 带子域名的站会错位
                "key": site_key(site),
                "name": site.name,
                "type": site.type or "",
                "base_url": site.base_url or "",
                "rss_url": rss_url,
                # 多地址配置额外带出来，前端只展示不写回；写回也不会把地址弄丢
                "rss_urls": rss_urls,
                "rss_multi_count": len(rss_urls),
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
                # 未填时按运行时的真实默认值显示：BaseSiteSpider 用的是 30 秒
                # （这里以前写 15，站点页的新建表单也是 15，和实际请求超时对不上）
                "timeout": options.get("timeout", 30),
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
        # rss_url 即使为空也要提交：空串在 merge_with_mask 里就是「这站不再用 RSS」的
        # 信号（那边会真的把 options.rss_url 删掉）。这里若把空值一起过滤掉，键就整个
        # 消失，下游只能当成「页面没提交这个字段」而保留老地址——用户把 RSS 地址清空
        # 再保存，地址又变回原样，站点仍在按旧地址抓种，界面上却看不出区别。
        item["options"] = {
            k: v for k, v in options.items() if k == "rss_url" or v not in (None, "")
        }
        sites_dict.append(item)

    brush_dict = {
        "min_disk_space": to_unit_string(b.min_disk_space.value, b.min_disk_space.unit),
        "site_quota": float(getattr(b, "site_quota", 0) or 0),
        "max_downloading_torrents": b.max_downloading_torrents,
        "download_speed_min": float(getattr(b, "download_speed_min", 2.0) or 0),
        "slow_delete_minutes": int(getattr(b, "slow_delete_minutes", 15) or 0),
        "slow_delete_speed": float(getattr(b, "slow_delete_speed", 1.0) or 0),
        "slow_up_delete_enabled": bool(getattr(b, "slow_up_delete_enabled", False)),
        "slow_up_delete_minutes": int(getattr(b, "slow_up_delete_minutes", 0) or 0),
        "slow_up_delete_speed": float(getattr(b, "slow_up_delete_speed", 0.1) or 0),
        "max_no_activate_time": b.max_no_activate_time,
        "free_end_delete_minutes": int(getattr(b, "free_end_delete_minutes", 20) or 0),
        "work_time": b.work_time,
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
        "seed_volume_gb": float(getattr(b, "seed_volume_gb", 0) or 0),
        "seed_pool_offline_ignore_hours": float(
            getattr(b, "seed_pool_offline_ignore_hours", 0) or 0
        ),
        "condition_delete_max_per_round": int(b.condition_delete_max_per_round or 0),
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
        cc_out = {
            "server": payload.cookiecloud.server,
            "uuid": payload.cookiecloud.uuid,
            "password": payload.cookiecloud.password,
        }
        # 自动同步三项：只有请求里带了才写。刷流配置页不提交这段，
        # 传了也只当「没动」，不能拿默认值把用户开的自动同步改成关闭。
        if payload.cookiecloud.auto_sync is not None:
            cc_out["auto_sync"] = bool(payload.cookiecloud.auto_sync)
        if payload.cookiecloud.sync_interval is not None:
            cc_out["sync_interval"] = int(payload.cookiecloud.sync_interval)
        if payload.cookiecloud.sync_triggers is not None:
            cc_out["sync_triggers"] = list(payload.cookiecloud.sync_triggers)
        result["cookiecloud"] = cc_out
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


# 只放 BrushConfig 上真有的数字字段。以前这里还列过 daily_add_limit，那是
# SiteConfig（每个站点自己一份）的字段，套在 brush 段上永远 getattr 不到，
# 属于永远匹配不上的死项，留着只会让人以为「每日上限也被回写了」。
_CLAMP_SYNC_FIELDS = (
    "brush_interval",
    "check_interval",
    "max_downloading_torrents",
    "max_add_per_hour",
    "fail_backoff_minutes",
)


def _sync_clamped_brush(merged: dict, cfg_obj) -> List[str]:
    """把「被校验器静默夹到合法范围」的刷流数字写回待落盘的 merged。

    BrushConfig 的若干字段用 `return max(5, v)` 这类写法兜底（brush_interval 填 1 → 5、
    max_downloading_torrents 填 0 → 1），目的是手改 toml 时程序还能起得来。但保存接口
    落盘的是 merge 之后的原始 dict，夹过的值不会回写：config.toml 里留着 1 / 0，
    而 GET 回来的是夹过的 5 / 1（GET 走模型），保存提示还按 1 / 0 说话。
    用户对着文件、页面、实际行为三边核对时永远对不上，也会误以为「填 1 真的能一分钟刷一次」。

    只处理数字型字段，且只在 merged 里已经有这个键时才改；返回被修正的说明，供提示用。
    """
    notes: List[str] = []
    brush_merged = merged.get("brush")
    if not isinstance(brush_merged, dict):
        return notes
    brush_obj = getattr(cfg_obj, "brush", None)
    if brush_obj is None:
        return notes
    for field in _CLAMP_SYNC_FIELDS:
        effective = getattr(brush_obj, field, None)
        if isinstance(effective, bool) or not isinstance(effective, (int, float)):
            continue
        want = brush_merged.get(field)
        if want is None:
            continue
        try:
            if int(want) == int(effective):
                continue
        except (TypeError, ValueError):
            pass
        notes.append(f"{field} {want} → {int(effective)}")
        brush_merged[field] = int(effective)
    return notes


# 文本型参数里会被校验器「规范化」的几项 + 界面名。
# size/seeder/pubtime 会把「区间写反」对调、把「0」整段归成空值（= 不限制），
# qb_category 空值回落 ptbrush，ratio_mode 非法值回落 download。
_TEXT_SYNC_FIELDS = (
    ("size", "种子体积范围"),
    ("seeder", "做种人数范围"),
    ("pubtime", "发布时间范围"),
    ("qb_category", "qB 分类名"),
    ("ratio_mode", "分享率口径"),
)


def _sync_normalized_brush(merged: dict, cfg_obj) -> List[str]:
    """把「被校验器规范化过的文本参数」写回待落盘的 merged。

    和 _sync_clamped_brush 同一类问题：保存接口落盘的是 merge 后的原始 dict，
    校验器改写过的值不会回写，于是 config.toml 里留着 `seeder = "0"`、页面回读
    却是「不限制」（0 在选种侧等于不限制）。用户照着文件核对时得到的是错的结论。
    """
    notes: List[str] = []
    brush_merged = merged.get("brush")
    brush_obj = getattr(cfg_obj, "brush", None)
    if not isinstance(brush_merged, dict) or brush_obj is None:
        return notes
    for field, label in _TEXT_SYNC_FIELDS:
        if field not in brush_merged:
            continue
        raw = brush_merged.get(field)
        raw_text = "" if raw is None else str(raw).strip()
        effective = str(getattr(brush_obj, field, "") or "").strip()
        if raw_text == effective:
            continue
        notes.append(f"{label}「{raw_text or '空'}」→「{effective or '不限制'}」")
        brush_merged[field] = effective
    return notes


def _error_details(exc: ValidationError) -> list:
    """把 pydantic 的校验错误压成能塞进 JSON 的形态。

    `exc.errors()` 的 ctx 里可能带原始异常对象（比如自定义校验器 raise ValueError），
    jsonify 一序列化就 500——用户看到的不是「哪一项填错了」，而是「服务器内部错误」。
    """
    out = []
    for item in exc.errors():
        loc = ".".join(str(part) for part in (item.get("loc") or ())) or "配置"
        out.append({"loc": loc, "msg": str(item.get("msg") or ""), "type": str(item.get("type") or "")})
    return out


@api_config_bp.route("/api/config", methods=["PUT"])
@login_required
@with_config_lock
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
        return jsonify({"error": "请求格式错误", "details": _error_details(e)}), 400

    try:
        new_dict = _payload_to_toml_dict(payload)
        old_dict = read_raw()
        merged = merge_with_mask(old_dict, new_dict)

        # 二次校验：跑现有 field_validator（如 parse_size / parse_time_ranges）
        try:
            cfg_obj = validate_config_dict(merged)
        except ValidationError as e:
            return jsonify({"error": "配置校验失败", "details": _error_details(e)}), 400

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

        # 写盘前先看一眼磁盘：配置目录所在分区满时，原子写会在 open(.tmp) 阶段抛
        # [Errno 28] No space left on device，报错只看得到 errno 看不出该清哪儿。
        # 提前判断 + 把剩余空间带进提示里，一眼能分清是磁盘满还是配置写错。
        free_mb = _free_mb_of(Path(str(CONFIG_FILE_PATH)).parent)
        if free_mb is not None and free_mb < 5:
            logger.error(f"保存配置中止：配置目录剩余空间仅 {free_mb:.1f} MiB")
            return jsonify({
                "error": f"保存失败：配置目录所在磁盘只剩 {free_mb:.1f} MiB，写不下配置了。"
                         f"请清理该分区（容器内是 /app/data，即宿主挂载给 ptbrush 的数据目录）后重试。",
                "disk_free_mb": free_mb,
            }), 507

        # 校验器会把越界值静默夹回合法范围（brush_interval 填 1 → 5、下载位上限填 0 → 1、
        # 每小时加种上限超界等），但落盘写的是 merged（夹之前的值）。后果是 config.toml 里
        # 留着 1/0，页面回读却是 5/1，保存后的提示还照着 1/0 说「每 1 分钟即时生效」——
        # 用户拿文件、提示和实际行为三边对不上。这里把被夹住的数字写回 merged，三边一致。
        clamped = _sync_clamped_brush(merged, cfg_obj)
        normalized = _sync_normalized_brush(merged, cfg_obj)

        atomic_write(merged)
        # 保种时间被改小时候先数一遍会命中多少颗，回给页面提示（下载器读不到就为 None）
        seed_preview = _seed_time_preview(old_dict, merged)
        # 保种总量改小同理：会删多少颗、放回多少 GiB、多少颗因没做满时长先留着
        volume_preview = _seed_volume_preview(old_dict, merged)
        # 间隔能即时生效就即时生效，省得为了改个数字重启容器。
        # 取校验后的值：填 1 分钟时 reschedule 内部也会夹到 5，提示里不能再写 1。
        try:
            brush_minutes = int(cfg_obj.brush.brush_interval)
        except (TypeError, ValueError):
            brush_minutes = 15
        try:
            check_minutes = int(cfg_obj.brush.check_interval)
        except (TypeError, ValueError):
            check_minutes = 10
        applied = reschedule_brush(brush_minutes)
        # 检查周期（删种/状态检查）也一起重排
        check_applied = reschedule_check(check_minutes)
        if applied and check_applied:
            message = (
                f"已保存，刷流间隔每 {brush_minutes} 分钟、检查周期每 {check_minutes} 分钟，均即时生效"
            )
        elif applied or check_applied:
            message = "已保存，部分周期已即时生效，其余重启容器后生效"
        else:
            message = "已保存，配置将在下次任务周期自动生效（重启容器后全部生效）"
        if clamped:
            message += "。以下数值超出允许范围，已按边界执行：" + "、".join(clamped)
        if normalized:
            message += "。以下参数按规则规范化后保存：" + "、".join(normalized)
        return jsonify({
            "ok": True,
            "message": message,
            "brush_interval_applied": applied,
            "check_interval_applied": check_applied,
            "sites_count": len(merged.get("sites") or []),
            "seed_preview": seed_preview,
            "seed_volume_preview": volume_preview,
            "rev": config_rev(),
        })
    except OSError as e:
        logger.exception("保存配置失败（磁盘/文件系统）")
        if getattr(e, "errno", None) == 28:
            free_mb = _free_mb_of(Path(str(CONFIG_FILE_PATH)).parent)
            where = f"（当前剩余 {free_mb:.1f} MiB）" if free_mb is not None else ""
            return jsonify({
                "error": f"保存失败：配置目录所在磁盘已满{where}，写不进 config.toml。"
                         f"请清理容器 /app/data 所在分区后重试。",
            }), 507
        return jsonify({"error": f"保存失败：{e}"}), 500
    except Exception as e:
        logger.exception("保存配置失败")
        return jsonify({"error": f"保存失败：{e}"}), 500


def _free_mb_of(path: Path):
    """目录所在分区的剩余空间（MiB）；读不到返回 None（不挡保存）。"""
    try:
        import shutil as _shutil

        target = path if path.exists() else path.parent
        usage = _shutil.disk_usage(str(target))
        return usage.free / (1024 * 1024)
    except Exception:  # noqa: BLE001
        return None


def _seed_time_preview(old_dict, new_dict):
    """把保种时间改小会立刻命中多少颗，先数一遍给页面提示。

    只在「新值 > 0 且比旧值小」时算：这时候下一次删种检查就会开始清，
    页面上得让人知道会删多少、以及每轮最多删多少。
    统计口径和条件删种一致：扣掉保护名单、逐颗走 `_delete_reason` 判，只数「做种时长」
    这条命中的——H&R 种按站点时数单独回收、不受这里改小影响，以前把它一起数进去，
    提示里的颗数会比实际删的多。H&R 名单读不到就不报数字。
    **手动暂停/停止的种子也要扣掉**（`USER_PAUSED_STATES`）：条件删种对这类种子一律跳过，
    它们的做种时长停在暂停那一刻、早就超过阈值，不扣的话改小保种时间会弹「有 N 颗已到期」，
    实际一颗都不删（提示数字比真实动作大）。
    下载器读不到就返回 None（不挡保存，也不编数字）。
    """
    try:
        old_t = float((old_dict.get("brush") or {}).get("seed_time") or 0)
        new_t = float((new_dict.get("brush") or {}).get("seed_time") or 0)
        per_round = int((new_dict.get("brush") or {}).get("condition_delete_max_per_round") or 0)
    except (TypeError, ValueError):
        return None
    if not new_t:
        return None
    if old_t and new_t >= old_t:
        return None
    qbs: list = []
    try:
        from tasks.services import USER_PAUSED_STATES, QBTorrentService

        svc = QBTorrentService()
        qbs = list(getattr(svc, "_qbs", None) or [])
        keep = svc._keep_tokens()
        # H&R 名单读不到就不报数字：这批种子留还是删取决于站点时数，拿本地标记硬数会把
        # 「会被保留的」也算进命中数。（只读库，不联网。）
        hr_keys = svc._hr_keys_or_skip("保种时间预览")
        if hr_keys is None:
            return None
        hit = 0
        skipped_paused = 0
        for qb in svc._qbs:
            try:
                for t in qb.torrents:
                    if svc._is_protected(t, keep):
                        continue
                    if (getattr(t, "state", "") or "") in USER_PAUSED_STATES:
                        # 条件删种对暂停/停止的种一律跳过（暂停后做种时长不再增长，
                        # 改小阈值时它们照样「已到期」），预览不扣掉就会多报颗数
                        skipped_paused += 1
                        continue
                    key = (str(getattr(t, "site", "") or ""), str(getattr(t, "torrent_id", "") or ""))
                    reason = svc._delete_reason(t, key in hr_keys, float(hr_keys.get(key, 0) or 0))
                    if reason and reason.startswith("做种"):
                        hit += 1
            except Exception as e:  # noqa: BLE001
                logger.warning(f"统计保种时间命中数失败：{e}")
                return None
        return {
            "seed_time": new_t,
            "hit": hit,
            "per_round": per_round,
            "skipped_paused": skipped_paused,
        }
    except Exception as e:  # noqa: BLE001
        logger.warning(f"保种时间预览不可用：{e}")
        return None
    finally:
        _close_qbs(qbs)


def _seed_volume_preview(old_dict, new_dict):
    """把「保种总量」改小会命中多少颗、能放回多少 GiB，先数一遍给页面提示。

    只在「新值 > 0 且比旧值小（旧值为 0 = 首次开启也算）」时算。口径和删种一致：
    `seeding_pool`（保护名单 / 手动暂停 / H&R 不计入）+ 时长优先（没做满 `seed_time`
    的种子不进候选，只算「会保留」）。下载器读不到就返回 None（不挡保存，也不编数字）。
    """
    try:
        old_gb = float((old_dict.get("brush") or {}).get("seed_volume_gb") or 0)
        new_gb = float((new_dict.get("brush") or {}).get("seed_volume_gb") or 0)
        per_round = int((new_dict.get("brush") or {}).get("condition_delete_max_per_round") or 0)
    except (TypeError, ValueError):
        return None
    if new_gb <= 0:
        return None
    if old_gb > 0 and new_gb >= old_gb:
        return None
    qbs: list = []
    try:
        from tasks.services import QBTorrentService

        svc = QBTorrentService()
        qbs = list(getattr(svc, "_qbs", None) or [])
        hr_keys = svc._hr_keys_or_skip("保种总量预览")
        if hr_keys is None:
            return None
        pool = svc.seeding_pool(hr_keys)
        items, total = pool
        if getattr(svc, "_pool_partial", False):
            # 有下载器读不到，总量是缺的，报出来的颗数/体积会偏小，干脆不报
            return None
        limit_bytes = int(new_gb * 1024 ** 3)
        if total <= limit_bytes:
            return None
        try:
            seed_time_h = float(getattr(svc._config.brush, "seed_time", 0) or 0)
        except (TypeError, ValueError):
            seed_time_h = 0.0
        need_seconds = int(seed_time_h * 3600) if seed_time_h > 0 else 0
        eligible = [
            item for item in items
            if need_seconds <= 0 or int(getattr(item[0], "seeding_time", 0) or 0) >= need_seconds
        ]
        blocked = len(items) - len(eligible)
        eligible.sort(key=lambda item: int(getattr(item[0], "seeding_time", 0) or 0), reverse=True)
        hit = 0
        freed = 0
        for _t, _qb, size in eligible:
            if total - freed <= limit_bytes:
                break
            hit += 1
            freed += size
        ignored = getattr(svc, "_pool_ignored", None) or []
        return {
            "seed_volume_gb": new_gb,
            "over_gb": round((total - limit_bytes) / 1024 ** 3, 1),
            "hit": hit,
            "freed_gb": round(freed / 1024 ** 3, 1),
            "keep_blocked": blocked,
            "per_round": per_round,
            # 有下载器掉线被忽略时，上面这些数字都没算它，提示里要讲明
            "ignored_count": len(ignored),
        }
    except Exception as e:  # noqa: BLE001
        logger.warning(f"保种总量预览不可用：{e}")
        return None
    finally:
        _close_qbs(qbs)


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
@with_config_lock
def update_downloaders():
    """整体保存下载器列表：新增 / 改别名 / 改地址 / 删除，都只动 downloaders 段。"""
    try:
        payload = DownloadersPayload.model_validate(request.get_json(silent=True) or {})
    except ValidationError as e:
        return jsonify({"error": "请求格式错误", "details": _error_details(e)}), 400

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
        rules_ignored = []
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
                # 非空、非 # 注释、却解析不出规则的行。以前这些行是静默丢掉的：
                # 界面显示「已保存」，实际一条都没生效，用户以为标签映射好了。
                for raw in rules_text.splitlines():
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    if not parse_tracker_map(line):
                        rules_ignored.append(line)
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
        # 有行被忽略时必须说出来，不能只看「已保存」就当规则生效了
        if rules_ignored:
            site_warnings.append(
                f"有 {len(rules_ignored)} 行 tracker 规则没解析出来，已忽略（每行写成「tracker 主机 站点域名」，一行一条）："
                + "、".join(rules_ignored[:3])
                + ("…" if len(rules_ignored) > 3 else "")
            )
        if alias_moves:
            logger.info("下载器别名迁移：" + "、".join(f"{k} → {v}" for k, v in alias_moves.items()))
        for w in site_warnings:
            logger.warning(w)
        validate_config_dict(merged)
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
                # 解析不出来被丢掉的行（语法不对/写成了说明文字），前端原样提示
                "tracker_map_ignored": rules_ignored[:20],
                "tracker_map_ignored_count": len(rules_ignored),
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
        return jsonify({"error": "请求格式错误", "details": _error_details(e)}), 400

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
            # 类型推断必须和真正抓种用的 resolve_type 同一口径：
            # 这里以前自己写了一套（只看 SITE_SPIDER_MAP / base_url / rss_url），
            # 填了 API Key 的 M-Team 站会被判成 NexusPHP，随后又要求 Cookie，
            # 明明能正常抓种的站点在「系统体检」里被标成「凭证缺失」。
            # SiteModel 的 api_key / token 存在顶层，适配器读的是 options，这里先补进 options。
            health_options = dict(getattr(s, "options", None) or {})
            if not health_options.get("api_key") and getattr(s, "api_key", ""):
                health_options["api_key"] = s.api_key
            if not health_options.get("token") and getattr(s, "token", ""):
                health_options["token"] = s.token
            try:
                resolved = TorrentFetch.resolve_type(s.name, s.type or "", s.base_url or "", health_options)
            except Exception:  # noqa: BLE001 - 推断不出来按「凭证看不全」处理，不让体检整体 500
                resolved = ""
            has_header = any(getattr(h, "value", "") for h in (s.headers or []))
            if resolved == "mteam":
                # M-Team 的鉴权头是 options.api_key（x-api-key）或 token（Authorization），
                # 两者都由适配器在请求时拼；只在 headers 里找会漏掉界面填 api_key 的正常配置
                valid = valid or bool(
                    str(health_options.get("api_key") or "").strip()
                    or str(health_options.get("token") or "").strip()
                    or has_header
                )
            elif resolved == "peergo":
                # PeerGo：API Key 读账号/列表，Cookie 下种，两者都算有效凭证
                valid = valid or bool(
                    (getattr(s, "api_key", "") or "").strip()
                    or (s.cookie or "").strip()
                    or any(h.value for h in (s.headers or []))
                )
            elif resolved == "nexusphp":
                valid = valid or bool(s.base_url and (s.cookie or has_header))
            elif resolved == "gazelle":
                # Gazelle 音乐站全靠网页 Cookie 抓列表
                valid = valid or bool(s.base_url and (s.cookie or has_header))
            elif resolved == "rss":
                # 只认 rss_url 会让「只配了 rss_urls（多地址）」的站点在系统体检里
                # 被标成「凭证缺失」，而它其实能正常抓种——跟 resolve_type 的口径对齐
                valid = valid or bool(first_rss_url(health_options))
        if not valid:
            missing.append("sites[*].credentials")
    return jsonify({"ok": not missing, "missing": missing})


@api_config_bp.route("/api/config/test-site", methods=["POST"])
@login_required
def test_site():
    try:
        payload = TestSitePayload.model_validate(request.get_json(silent=True) or {})
    except ValidationError as e:
        return jsonify({"error": "请求格式错误", "details": _error_details(e)}), 400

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
    # 代理开关：请求里没带（None）就沿用站点配置，不能当成「关」——
    # 站点开了代理才能连、测试却直连，结论会是一条假失败。
    proxy_enabled = payload.proxy if payload.proxy is not None else bool(
        getattr(old_site, "proxy", False) if old_site else False
    )

    try:
        site_model = SiteModel(
            name=payload.name,
            type=site_type,
            base_url=base_url,
            cookie=cookie,
            headers=headers,
            api_key=api_key,
            proxy=bool(proxy_enabled),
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
        svc = BrushService()
        added = svc.brush()
        if getattr(svc, "skipped_running", False):
            # 定时任务那一轮还没跑完：这一轮压根没执行，别报「本轮未加种」，
            # 更不能顺手把删种检查也跑一遍（用户以为这只是「没加到种」）。
            return jsonify({
                "ok": False,
                "skipped": True,
                "added": 0,
                "message": "上一轮刷流还在进行中（定时任务或刚点过一次），本次已跳过，避免重复加种；稍等几分钟再试",
            })
    except Exception as e:
        logger.exception(f"手动刷流失败: {e}")
        return jsonify({"message": f"刷流失败：{e}"}), 500

    result = {"added": int(added or 0)}
    checker = None
    try:
        checker = QBTorrentService()
        # 这三条不在 check_all() 里（定时任务 check_brush_torrents 把它们分开调度），
        # 手点这一轮也会跑，它们的删种数必须一起回给前端，否则提示里的「删 N 个」比实际少。
        # 以前只补了「免费到期 / 无上传」，漏了「低速删种」：定时任务会清慢下载的种，
        # 手点这一轮不清，提示里的删种数也少算这一条。
        expired = int(checker.clean_will_expired() or 0)
        no_activate = int(checker.clean_long_time_no_activate() or 0)
        slow_speed = int(checker.clean_by_slow_speed() or 0)
        check = dict(checker.check_all())
        check["expired"] = expired
        check["no_activate"] = no_activate
        check["slow_speed"] = slow_speed
        result["check"] = check
    except Exception as e:
        logger.exception(f"手动删种检查失败: {e}")
        result["check_error"] = str(e)
    finally:
        if checker is not None:
            _close_qbs(getattr(checker, "_qbs", None) or [])

    path = data_dir() / "brush_report.json"
    try:
        if path.exists():
            result["report"] = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return jsonify(result)


def _strict_hit_and_run_keys() -> set:
    """严格版 H&R 标记读取：读不到就抛异常，绝不返回空集合糊过去。

    QBTorrentService._hit_and_run_keys() 内部把异常吞了、失败时返回 {}，
    对「本轮要不要删」这种判断没问题，但对「一键删除前再确认一次」不行：
    读库失败会被当成「没有 H&R 种」，H&R 种就被当成普通空转种删掉了。
    """
    from db import Torrent as _TorrentDB

    return {
        (r.site, str(r.torrent_id))
        for r in _TorrentDB.select().where(_TorrentDB.hit_and_run == True)  # noqa: E712
    }


@api_config_bp.route("/api/brush/idle", methods=["GET"])
@login_required
def brush_idle():
    """列出「空转种」：免费期剩余不足 hours 小时（含已结束）且一点上传都没有的种子。"""
    from datetime import datetime, timedelta

    from tasks.services import USER_PAUSED_STATES, QBTorrentService

    try:
        hours = float(request.args.get("hours", 1) or 1)
    except (TypeError, ValueError):
        hours = 1.0
    hours = max(0.0, min(hours, 240.0))
    deadline = datetime.now() + timedelta(hours=hours)
    svc = QBTorrentService()
    qbs = list(getattr(svc, "_qbs", None) or [])
    items = []
    paused_skipped = 0
    try:
        hr_keys = set()
        try:
            hr_keys = _strict_hit_and_run_keys()
        except Exception as e:  # noqa: BLE001
            # 列不出来就要让人知道：这里读失败时列表可能混进 H&R 种。
            # 真正兜底的是删除接口——那边读不到会整批拒绝，不会真删。
            logger.warning(f"列出空转种时读取 H&R 标记失败，列表可能包含 H&R 种: {e}")
        # 保护名单里的种子不参与任何删种（包括这个手动清理面板）：列出来容易被误清
        keep = svc._keep_tokens()

        for qb in qbs:
            # 一台下载器掉线时列表少这一台的条目即可；以前整个面板直接 500，
            # 用户在「一键清理」前根本看不到其它台上真实的空转种
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                logger.warning(f"列出空转种时读取下载器失败，跳过该下载器: {e}")
                continue
            for t in torrents:
                # 没有免费截止时间的种子（非免费种、手工加进来的、RSS 行里没带免费信息）
                # 不属于「免费期快结束却零上传」：以前这里的条件是
                # `if t.free_end_time and t.free_end_time > deadline`，None 会直接落下来被列进
                # 「空转种」并支持一键删——和面板上写的「免费期剩余 1 小时内且零上传」不符，
                # 也和自动清理（clean_will_expired 对 free_end 为空的种子一律跳过）的口径相反，
                # 用户留着的非免费保种会被顺手清掉。没有截止时间就不进这个列表。
                if not t.free_end_time:
                    continue
                if t.free_end_time > deadline:
                    continue
                # 上传量 / 体积 / 进度全部走降级函数：下载器给的脏值只该让这一颗
                # 的字段显示 0，不该把整个空转种面板打成 500（面板打不开就一个都清不了）
                if _int_or(getattr(t, "up_total_size", 0)) > 0:
                    continue
                if (t.site, str(t.torrent_id)) in hr_keys:
                    continue
                if QBTorrentService._is_protected(t, keep):
                    continue
                # 用户手动暂停/停止的种不算「空转」：这是用户按住的种，免费期到了也不该由
                # 「一键清理」替人做决定（口径与自动删种九条路径一致，一律跳过）。
                if (getattr(t, "state", "") or "") in USER_PAUSED_STATES:
                    paused_skipped += 1
                    continue
                items.append({
                    "hash": t.hash,
                    "name": t.name,
                    "site": t.site,
                    "torrent_id": t.torrent_id,
                    "free_end_time": t.free_end_time.strftime("%m-%d %H:%M") if t.free_end_time else "",
                    "size": _int_or(getattr(t, "total_size", 0)) or _int_or(getattr(t, "size", 0)),
                    "progress": round(_float_or(getattr(t, "progress", 0)), 3),
                    "upspeed": _int_or(getattr(t, "upspeed", 0)),
                    "qb_alias": getattr(qb, "alias", "") or "",
                    # 排序用的真实时间（下面 pop 掉）：按 "12-31 23:00" 这种字符串排，
                    # 跨年那几天会把 01-01 排到 12-31 前面
                    "_free_end": t.free_end_time,
                })
        items.sort(key=lambda x: x["_free_end"] or datetime.max)
        for item in items:
            item.pop("_free_end", None)
        # 有下载器连不上时列表必然不完整（那几台上的空转种这次没看到）。
        # 一起返回，前端别把「查到的 0 个」当成「全都干净」。
        unavailable = [
            {"alias": alias, "url": url, "reason": reason}
            for alias, url, reason in getattr(svc, "_qb_failures", [])
        ]
        payload = {
            "hours": hours,
            "count": len(items),
            "items": items,
            "unavailable": unavailable,
            # 因为「用户手动暂停/停止」被跳过的颗数：列表里不出现它们，但要让面板说清
            # 为什么比 qB 里数出来的少，别让人以为是漏查
            "skipped_paused": paused_skipped,
        }
    finally:
        _close_qbs(qbs)
    return jsonify(payload)


def _idle_clean_gate(t, deadline) -> str:
    """删除前按「空转种」本身的口径复核一遍，返回 "delete" / "skip_active"。

    列表接口（/api/brush/idle）是按「免费期剩余不足 hours 小时（含已结束）且一点上传都没有」
    筛出 items 的，删除接口原来只认前端传上来的 hash：页面数据是几十秒前拉的，这期间那颗
    种子可能已经开始上传、或者站点把免费期延长了，点「全部删除」就会把正在正常做种的种子
    连文件一起删掉。保护名单 / H&R / 手动暂停都已经在删除侧兜过一道，这条口径也必须兜在这里。
    """
    if getattr(t, "free_end_time", None) is None:
        # 没有免费截止时间（非免费种、手工加进来的）：列表侧就不列，删除侧也不动
        return "skip_active"
    try:
        if t.free_end_time > deadline:
            # 免费期已经延长到 hours 之外：还在免费窗口里，不属于「快结束」
            return "skip_active"
    except TypeError:
        # 时间字段脏值：判不了就按不动处理，宁可少删
        return "skip_active"
    if _int_or(getattr(t, "up_total_size", 0)) > 0:
        # 已经有上传量：不算空转，留着继续做种
        return "skip_active"
    return "delete"


def _record_idle_deletions(svc, before: dict, hit: list) -> int:
    """把手动清理的种子写进「删种记录」，返回成功记账的条数。

    这一步发生在种子已经删掉之后，任何异常都不许往外抛：抛出去会被上层
    当成「删除失败」，把已经删掉的种子报成「qB 里还在」。
    """
    recorded = 0
    for h in hit:
        t = before.get(h)
        if t is None:
            continue
        parts = []
        try:
            if getattr(t, "free_end_time", None):
                left = (t.free_end_time - datetime.now()).total_seconds() / 3600
                parts.append(f"免费剩余 {left:.1f} 小时")
        except Exception:  # noqa: BLE001
            pass
        try:
            up = int(getattr(t, "up_total_size", 0) or 0)
            down = int(getattr(t, "dl_total_size", 0) or 0)
        except (TypeError, ValueError):
            up, down = 0, 0
        parts.append(f"已上传 {up / 1024 ** 3:.2f} GiB")
        parts.append(f"已下载 {down / 1024 ** 3:.2f} GiB")
        try:
            svc._record_deletion(
                t, "手动清理空转种（免费快结束且一直没有上传）", rule="手动",
                detail="，".join(parts),
            )
            recorded += 1
        except Exception as e:  # noqa: BLE001
            logger.warning(f"记录手动清理结果失败（种子已删除，不影响本次清理）: {e}")
    return recorded


@api_config_bp.route("/api/brush/idle/clean", methods=["POST"])
@login_required
def brush_idle_clean():
    """按 hash 删除指定的空转种（种子 + 文件一起删，删前 reannounce 声明）。"""
    from datetime import datetime, timedelta

    from tasks.services import USER_PAUSED_STATES, QBTorrentService

    payload = request.get_json(silent=True) or {}
    hashes = [str(h) for h in (payload.get("hashes") or []) if h]
    if not hashes:
        return jsonify({"message": "没有要删除的种子", "deleted": 0}), 400
    # 与列表接口同一个 hours 口径（默认 1 小时，上限 240）：前端传的是列表当时用的窗口，
    # 这里按它重算截止时间，删除前再核一遍「这颗现在还算是空转种吗」
    try:
        hours = float(payload.get("hours", 1) or 1)
    except (TypeError, ValueError):
        hours = 1.0
    hours = max(0.0, min(hours, 240.0))
    deadline = datetime.now() + timedelta(hours=hours)

    svc = QBTorrentService()
    qbs = list(getattr(svc, "_qbs", None) or [])
    keep = svc._keep_tokens()
    # H&R 种一票否决：这个面板是「一键清空转种」，删掉带 H&R 标记的种子会被站点记一次 H&R。
    # 列表页用的 svc._hit_and_run_keys() 内部吞异常返回 {}，读库失败时 H&R 种会被当成普通种
    # 列出来（上面那个 try/except 也救不了），所以删除前必须用严格版自己再核一遍：
    # 读不到标记就整批拒绝，宁可这次不删，也不能赌一把。
    try:
        hr_keys = _strict_hit_and_run_keys()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"手动清理空转种：读取 H&R 标记失败，为避免误删直接拒绝本次清理: {e}")
        _close_qbs(qbs)
        return jsonify({
            "message": f"读取 H&R 标记失败（{e}），为避免误删 H&R 种，本次没有删除任何种子",
            "deleted": 0,
            "failed": [],
        }), 503
    deleted, failed, skipped, skipped_hr = 0, [], [], []
    skipped_paused = []
    skipped_active = []
    unavailable = []
    try:
        for qb in qbs:
            matched = [h for h in hashes if h]
            try:
                before = {t.hash: t for t in qb.torrents}
            except Exception as e:  # noqa: BLE001
                # 这台下载器的种子状态读不到：请求里属于它的 hash 既没删也没法判，
                # 以前这里是空字典直接跳过，接口照样报「已删除 0 个」，用户以为清完了
                before = {}
                alias = getattr(qb, "alias", "") or getattr(qb, "qb_url", "") or ""
                logger.warning(f"手动清理空转种时读取下载器 {alias} 失败，跳过该台: {e}")
                unavailable.append({"alias": alias, "reason": str(e)[:160]})
            hit = [h for h in matched if h in before]
            if not hit:
                continue
            # 保护名单优先：就算前端把它混进来也不删
            protected = [h for h in hit if QBTorrentService._is_protected(before[h], keep)]
            if protected:
                skipped.extend(protected)
                hit = [h for h in hit if h not in protected]
            # H&R 同样一票否决：库里带 H&R 标记的种子一律跳过（前端列表也可能因为读库失败漏掉它们）
            hr_hit = [
                h for h in hit
                if (str(getattr(before[h], "site", "") or ""), str(getattr(before[h], "torrent_id", "") or "")) in hr_keys
            ]
            if hr_hit:
                skipped_hr.extend(hr_hit)
                hit = [h for h in hit if h not in hr_hit]
            # 用户手动暂停/停止的种永不由「一键清理」删：列表那侧已经滤掉，这里再兜一次，
            # 前端混进来（页面数据过期、手输 hash）也不动它们
            paused_hit = [
                h for h in hit
                if (getattr(before[h], "state", "") or "") in USER_PAUSED_STATES
            ]
            if paused_hit:
                skipped_paused.extend(paused_hit)
                hit = [h for h in hit if h not in paused_hit]
            # 最后兜「空转」这条口径本身：这段时间里开始上传、或免费期被延长的，不再算空转种。
            # 页面数据过期时点「全部删除」曾经会把正在做种的种子连文件删掉，这里一律跳过
            active_hit = [h for h in hit if _idle_clean_gate(before[h], deadline) != "delete"]
            if active_hit:
                skipped_active.extend(active_hit)
                hit = [h for h in hit if h not in active_hit]
            if not hit:
                continue
            try:
                qb.reannounce(hit)
                # 按「qB 真的删掉了哪些」记账：一批里删掉一部分是常态（某个种被别的任务
                # 占着、文件删不掉）。以前只认 delete_torrents 的布尔值，删掉 9 个剩 1 个
                # 会把整批算成「没删掉」——接口报「10 个没删掉（qB 里还在）」，其实 qB 里
                # 只剩 1 个；那 9 个既不写删种记录、也不计进本次清理数，删种历史和日报
                # 就此永久少这几条。delete_torrents_detail 正是为分批删除准备的返回值。
                _all_gone, gone, still = qb.delete_torrents_detail(hit)
            except Exception as e:
                logger.exception(f"手动清理空转种失败: {e}")
                failed.extend(hit)
                continue
            # 删除已经成功了，后面的记账必须单独兜住：写在同一个 try 里的话，
            # 记录删种日志时抛个异常（字段为空做除法之类）就会被当成「没删掉」，
            # 页面上报「N 个没删掉（qB 里还在）」，其实种子早就没了
            if gone:
                deleted += len(gone)
                logger.info(f"手动清理空转种 {len(gone)} 个: {gone}")
                _record_idle_deletions(svc, before, gone)
            if still:
                failed.extend(still)
    finally:
        _close_qbs(qbs)

    out = {"deleted": deleted, "failed": failed}
    msg = f"已删除 {deleted} 个空转种"
    if failed:
        msg += f"，{len(failed)} 个没删掉（qB 里还在）"
    if skipped:
        out["skipped_protected"] = skipped
        msg += f"，{len(skipped)} 个在保护名单里已跳过"
    if skipped_hr:
        out["skipped_hr"] = skipped_hr
        msg += f"，{len(skipped_hr)} 个带 H&R 标记已跳过"
    if skipped_paused:
        out["skipped_paused"] = skipped_paused
        msg += f"，{len(skipped_paused)} 个是你手动暂停/停止的已跳过"
    if skipped_active:
        # 不再算空转的（这期间开始上传了 / 免费期被延长了）：说清楚，别让人以为漏删
        out["skipped_active"] = skipped_active
        msg += f"，{len(skipped_active)} 个已经不算空转（已有上传或免费期延长）已跳过"
    if unavailable:
        # 有下载器读不到：列表/删除都不完整，必须说出来，别让「已删除 0 个」看着像都清干净了
        out["unavailable"] = unavailable
        msg += f"，{len(unavailable)} 台下载器读取失败，那台上的种子本次没有处理"
    out["message"] = msg
    return jsonify(out)


# 孤儿数据扫描的进度：扫描要递归统计每个条目的体积（800 GiB 的目录十几秒），
# 界面得能看见「正在对比哪个文件」。用一条后台线程 + 轮询快照，别把请求挂在那儿。
_ORPHAN_SCAN_LOCK = threading.Lock()
_ORPHAN_SCAN = {
    "id": "", "state": "idle", "phase": "", "done": 0, "total": 0,
    "name": "", "started": 0.0, "finished": 0.0, "result": None, "error": "",
}


def _orphan_scan_snapshot() -> dict:
    with _ORPHAN_SCAN_LOCK:
        return {
            "id": _ORPHAN_SCAN["id"],
            "state": _ORPHAN_SCAN["state"],
            "phase": _ORPHAN_SCAN["phase"],
            "done": _ORPHAN_SCAN["done"],
            "total": _ORPHAN_SCAN["total"],
            "name": _ORPHAN_SCAN["name"],
            "started": _ORPHAN_SCAN["started"],
            "finished": _ORPHAN_SCAN["finished"],
            "error": _ORPHAN_SCAN["error"],
            "result": _ORPHAN_SCAN["result"],
        }


def _orphan_scan_update(**fields) -> None:
    with _ORPHAN_SCAN_LOCK:
        _ORPHAN_SCAN.update(fields)


def _orphan_scan_worker(scan_id: str, min_age: int) -> None:
    """后台跑一遍全量扫描，把进度和最终结果写进 _ORPHAN_SCAN。"""
    from tasks.services import QBTorrentService

    items, groups, unavailable, roots = [], [], [], []
    qbs = []
    try:
        svc = QBTorrentService()
        qbs = list(getattr(svc, "_qbs", None) or [])
        unavailable.extend([
            {"alias": alias, "reason": reason}
            for alias, _url, reason in getattr(svc, "_qb_failures", [])
        ])
        if not qbs:
            raise RuntimeError("没有可用的下载器（都没连上或没配置）")
        for index, qb in enumerate(qbs):
            alias = getattr(qb, "alias", "") or getattr(qb, "qb_url", "") or ""

            def progress(phase, done, total, name, _index=index, _alias=alias):
                # 多台下载器时把进度折算成「第几台 + 这台走到哪」：
                # 读条目占 2%、列目录占 3%，其余 95% 是真正逐条对比的进度。
                # 不这样分段的话，一进「列目录」就 100%，下一秒又掉回去，看着像抽风。
                ratio = done / total if total else 0.0
                if phase.startswith("读取下载器"):
                    frac = 0.02 * ratio
                elif phase.startswith("列出保存目录"):
                    frac = 0.05 + 0.00 * ratio
                else:
                    frac = 0.05 + 0.95 * ratio
                overall = (_index + min(1.0, frac)) / max(1, len(qbs))
                _orphan_scan_update(
                    phase=phase,
                    done=int(overall * 1000),
                    total=1000,
                    name=(f"[{_alias}] {name}" if _alias else name),
                )

            scan = qb.orphan_files(min_age_seconds=min_age, progress=progress)
            if scan.get("error"):
                unavailable.append({"alias": scan.get("alias", ""), "reason": scan["error"]})
                continue
            for it in scan.get("items") or []:
                it["qb_alias"] = scan.get("alias", "")
                items.append(it)
            roots.extend(scan.get("roots") or [])
            for bad in scan.get("unreadable") or []:
                unavailable.append({
                    "alias": scan.get("alias", ""),
                    "reason": f"目录读不到：{bad.get('root')}（{bad.get('reason')}）",
                })
            groups.append({
                "alias": scan.get("alias", ""),
                "roots": scan.get("roots") or [],
                "count": scan.get("count", 0),
                "size": scan.get("size", 0),
            })
        items.sort(key=lambda x: int(x.get("size") or 0), reverse=True)
        result = {
            "min_age": min_age,
            "count": len(items),
            "size": sum(int(i.get("size") or 0) for i in items),
            "items": items,
            "groups": groups,
            "roots": sorted({r for r in roots if r}),
            "unavailable": unavailable,
        }
        _orphan_scan_update(state="done", phase="完成", done=1000, total=1000,
                            name="", result=result, finished=time.time())
    except Exception as e:  # noqa: BLE001
        logger.warning(f"孤儿数据扫描失败: {e}")
        _orphan_scan_update(state="error", error=str(e)[:300], finished=time.time())
    finally:
        _close_qbs(qbs)


@api_config_bp.route("/api/brush/orphans/scan", methods=["POST"])
@login_required
def brush_orphans_scan_start():
    """开始一次后台扫描；已经有一轮在跑就直接把那一轮的 id 交回去。"""
    payload = request.get_json(silent=True) or {}
    try:
        min_age = int(payload.get("min_age", 600) or 600)
    except (TypeError, ValueError):
        min_age = 600
    min_age = max(60, min(min_age, 86400))

    with _ORPHAN_SCAN_LOCK:
        if _ORPHAN_SCAN["state"] == "running":
            return jsonify({"scan_id": _ORPHAN_SCAN["id"], "reused": True})
        scan_id = f"{int(time.time() * 1000)}"
        _ORPHAN_SCAN.update({
            "id": scan_id, "state": "running", "phase": "准备中", "done": 0,
            "total": 1000, "name": "", "started": time.time(), "finished": 0.0,
            "result": None, "error": "",
        })
    threading.Thread(
        target=_orphan_scan_worker, args=(scan_id, min_age),
        name=f"ptbrush-orphan-scan-{scan_id}", daemon=True,
    ).start()
    return jsonify({"scan_id": scan_id, "reused": False})


@api_config_bp.route("/api/brush/orphans/scan/<scan_id>", methods=["GET"])
@login_required
def brush_orphans_scan_progress(scan_id):
    """查扫描进度；done 时 result 里就是 /api/brush/orphans 那套结构。"""
    snap = _orphan_scan_snapshot()
    if snap["id"] and snap["id"] != scan_id:
        return jsonify({"message": "这轮扫描已经被新的一轮替换了，请重新开始", "state": "gone"}), 409
    return jsonify(snap)


@api_config_bp.route("/api/brush/orphans", methods=["GET"])
@login_required
def brush_orphans():
    """列出「孤儿数据」：刷流保存目录里还在、qB 里已经没有对应条目的文件/目录。

    这是用户侧问题的兜底：软件删种时是带 delete_files 的，但 qB 的「删文件」是尽力而为
    ——文件被占用（校验/刮削/硬链接）时它会删掉条目却留下文件；用户在 qB 界面上手删
    没勾「同时删除文件」也会留下。条目没了、文件还在，这些数据就永远不会再被任何规则
    命中，只能一直占盘，所以单独做一次「目录 ↔ 条目」对账。

    同步版（不带进度）：界面走 /scan 那套异步接口，这里留给脚本和排障用。
    """
    from tasks.services import QBTorrentService

    try:
        min_age = int(request.args.get("min_age", 600) or 600)
    except (TypeError, ValueError):
        min_age = 600
    min_age = max(60, min(min_age, 86400))

    svc = QBTorrentService()
    qbs = list(getattr(svc, "_qbs", None) or [])
    items, groups, unavailable, roots = [], [], [], []
    try:
        for qb in qbs:
            scan = qb.orphan_files(min_age_seconds=min_age)
            if scan.get("error"):
                unavailable.append({"alias": scan.get("alias", ""), "reason": scan["error"]})
                continue
            for it in scan.get("items") or []:
                it["qb_alias"] = scan.get("alias", "")
                items.append(it)
            roots.extend(scan.get("roots") or [])
            if scan.get("unreadable"):
                for bad in scan["unreadable"]:
                    unavailable.append({
                        "alias": scan.get("alias", ""),
                        "reason": f"目录读不到：{bad.get('root')}（{bad.get('reason')}）",
                    })
            groups.append({
                "alias": scan.get("alias", ""),
                "roots": scan.get("roots") or [],
                "count": scan.get("count", 0),
                "size": scan.get("size", 0),
            })
        items.sort(key=lambda x: int(x.get("size") or 0), reverse=True)
    finally:
        _close_qbs(qbs)

    return jsonify({
        "min_age": min_age,
        "count": len(items),
        "size": sum(int(i.get("size") or 0) for i in items),
        "items": items,
        "groups": groups,
        "roots": sorted({r for r in roots if r}),
        # 有下载器/目录查不全时，这里的「0 个」不等于「全都干净」
        "unavailable": unavailable,
    })


@api_config_bp.route("/api/brush/orphans/clean", methods=["POST"])
@login_required
def brush_orphans_clean():
    """删掉指定的孤儿数据（只认重新扫描确认过、且不是刚落盘的那批）。"""
    from tasks.services import QBTorrentService

    payload = request.get_json(silent=True) or {}
    paths = [str(p) for p in (payload.get("paths") or []) if p]
    if not paths:
        return jsonify({"message": "没有要删除的数据", "deleted": 0}), 400
    try:
        min_age = int(payload.get("min_age", 600) or 600)
    except (TypeError, ValueError):
        min_age = 600
    min_age = max(60, min(min_age, 86400))

    svc = QBTorrentService()
    qbs = list(getattr(svc, "_qbs", None) or [])
    deleted, freed, failed, skipped, unavailable, details = 0, 0, [], [], [], []
    try:
        for qb in qbs:
            res = qb.delete_orphan_files(paths, min_age_seconds=min_age)
            if res.get("error"):
                unavailable.append({"alias": res.get("alias", ""), "reason": res["error"]})
                continue
            deleted += res.get("deleted", 0)
            freed += int(res.get("size") or 0)
            skipped += res.get("skipped", 0)
            failed.extend(res.get("failed") or [])
            details.extend(res.get("details") or [])
    finally:
        _close_qbs(qbs)

    out = {
        "deleted": deleted,
        "freed": freed,
        "failed": failed,
        "skipped": skipped,
        "details": details,
        "unavailable": unavailable,
    }
    msg = f"已删除 {deleted} 个孤儿数据，释放 {freed / 1024 ** 3:.2f} GiB"
    if failed:
        msg += f"，{len(failed)} 个删不掉（占用或权限问题，日志里有原因）"
    if skipped:
        # 这期间刚被加进 qB、或目录刚建还没写进条目：一律不删
        msg += f"，{skipped} 个已经对上 qB 条目/刚落盘，已跳过"
    if unavailable:
        msg += f"，{len(unavailable)} 台下载器查不全，那些目录本次没有处理"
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
