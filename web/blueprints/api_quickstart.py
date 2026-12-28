"""快速开始与刷流参数套餐接口。

  GET  /api/presets                        套餐列表（含三个自定义位）
  POST /api/presets/<id>/preview           参数差异预览
  POST /api/presets/<id>/import            应用参数
  POST /api/presets/custom/<slot>/save     把当前刷流参数写入自定义位
  POST /api/presets/custom/<slot>/rename   修改自定义套餐名称
  GET  /api/presets/custom/<slot>/export   导出可分享的自定义套餐
  POST /api/presets/custom/<slot>/import   从分享文件导入到自定义位
  DELETE /api/presets/custom/<slot>        清空自定义位
  GET  /api/quickstart/summary             快速开始状态
"""
from flask import Blueprint, jsonify, request
from loguru import logger

from config.config import BrushConfig, PTBrushConfig
from web.auth import login_required
from web.preset_config import (
    GROUPS,
    SHARE_KEYS,
    apply_preset,
    matching_preset_id,
    preview_preset,
    snapshot_current_brush,
)
from web.presets import (
    CUSTOM_SLOT_COUNT,
    clear_custom_preset,
    export_custom_preset,
    get_preset,
    preset_list,
    rename_custom_preset,
    save_custom_preset,
)

api_quickstart_bp = Blueprint("api_quickstart", __name__)

# 分享文件里必须有的「核心项」：从最早就有的这十几项足以判断这是一套刷流参数。
# 后面版本新加的参数（黑车 / 慢车 / 加种闸门 / 站点体积配额…）缺失时按「不修改」处理，
# 否则 1.3.x 存下来的套餐文件在新版本里会被判成「缺少 N 项」直接导不进来。
CORE_PRESET_KEYS = {
    "promotions", "exclude_hr", "size", "seeder", "pubtime",
    "max_downloading_torrents", "seed_time", "hr_seed_time", "seed_ratio",
    "brush_interval", "check_interval",
}


@api_quickstart_bp.route("/api/presets", methods=["GET"])
@login_required
def api_presets():
    cfg = PTBrushConfig()
    site_count = len(cfg.sites or [])
    preset_id = matching_preset_id(cfg)
    preset = get_preset(preset_id) if preset_id else None
    return jsonify({
        "presets": preset_list(),
        "sites": site_count,
        "current": {
            "preset_id": preset_id or "",
            "preset_name": preset["name"] if preset else "",
            "matched": bool(preset_id),
        },
    })


@api_quickstart_bp.route("/api/presets/<preset_id>/preview", methods=["POST"])
@login_required
def api_preset_preview(preset_id):
    pack = get_preset(preset_id)
    if not pack:
        return jsonify({"error": "套餐不存在，或自定义位还没有保存参数"}), 404
    return jsonify(preview_preset(pack, PTBrushConfig()))


@api_quickstart_bp.route("/api/presets/<preset_id>/import", methods=["POST"])
@login_required
def api_preset_import(preset_id):
    pack = get_preset(preset_id)
    if not pack:
        return jsonify({"error": "套餐不存在，或自定义位还没有保存参数"}), 404
    try:
        return jsonify(apply_preset(pack))
    except ValueError as exc:
        # 套餐文件被手改坏（参数不是键值对之类）：按 400 说清楚，别落到 500
        return jsonify({"error": str(exc)}), 400


@api_quickstart_bp.route("/api/presets/custom/<int:slot>/save", methods=["POST"])
@login_required
def api_custom_preset_save(slot):
    if slot < 1 or slot > CUSTOM_SLOT_COUNT:
        return jsonify({"error": "自定义位不存在"}), 404
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name") or "").strip()
    brush = snapshot_current_brush()
    try:
        BrushConfig.model_validate(brush)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"当前刷流配置不合法，未保存：{exc}"}), 400
    try:
        pack = save_custom_preset(slot, name, brush)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({
        "ok": True,
        "preset": {
            "id": pack["id"],
            "name": pack["name"],
            "slot": pack["slot"],
            "updated_at": pack["updated_at"],
        },
    })


@api_quickstart_bp.route("/api/presets/custom/<int:slot>/rename", methods=["POST"])
@login_required
def api_custom_preset_rename(slot):
    if slot < 1 or slot > CUSTOM_SLOT_COUNT:
        return jsonify({"error": "自定义位不存在"}), 404
    payload = request.get_json(silent=True) or {}
    try:
        pack = rename_custom_preset(slot, payload.get("name"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({
        "ok": True,
        "preset": {
            "id": pack["id"],
            "name": pack["name"],
            "slot": pack["slot"],
            "updated_at": pack["updated_at"],
        },
    })


@api_quickstart_bp.route("/api/presets/custom/<int:slot>/export", methods=["GET"])
@login_required
def api_custom_preset_export(slot):
    if slot < 1 or slot > CUSTOM_SLOT_COUNT:
        return jsonify({"error": "自定义位不存在"}), 404
    payload = export_custom_preset(slot)
    if not payload:
        return jsonify({"error": "这个自定义位还没有保存参数"}), 404
    return jsonify(payload)


@api_quickstart_bp.route("/api/presets/custom/<int:slot>/import", methods=["POST"])
@login_required
def api_custom_preset_import(slot):
    if slot < 1 or slot > CUSTOM_SLOT_COUNT:
        return jsonify({"error": "自定义位不存在"}), 404
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name") or "").strip()
    raw = payload.get("brush")
    if not name:
        return jsonify({"error": "套餐名称不能为空"}), 400
    if not isinstance(raw, dict):
        return jsonify({"error": "文件里没有刷流参数"}), 400
    # 别人的分享文件只认对外白名单：不能借一个 json 把接收方的站点分类名、保护标签、
    # 时间窗这些本机环境项改掉（这些只在「存为我的套餐」的本机快照里出现）。
    allowed = set(SHARE_KEYS)
    missing = sorted(CORE_PRESET_KEYS - set(raw.keys()))
    if missing:
        return jsonify({"error": f"文件缺少 {len(missing)} 项关键刷流参数（{'、'.join(missing[:4])}），无法导入"}), 400
    brush = {key: raw[key] for key in allowed if key in raw}
    ignored = sorted(set(raw.keys()) - allowed)
    # 只拿一份副本补默认值去校验：文件里没有的键必须保持「不修改」，
    # 不能把 site_quota=0 之类默认值写进套餐，否则套用一次就把用户自己设的配额抹成不限制。
    probe = dict(brush)
    probe.setdefault("site_quota", 0)
    try:
        model = BrushConfig.model_validate(probe)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"自定义套餐参数不合法：{exc}"}), 400
    # 落盘必须是「校验器改写过之后」的生效值：size="80-10" 会被对调成 10-80、
    # seeder="0" 归成空值（= 不限制）、ratio_mode 非法值回落 download，而
    # brush_interval=1 这类数字会被 web 层夹到下限 5。以前这里存的是文件原文，
    # 于是预览说「1 分钟」、套用后实际是 5 分钟，而且这套自定义套餐永远认不出自己
    # （比较的是原文 vs 生效值，matching_preset_id 也匹配不上）。
    normalized = []
    merged = {"brush": dict(brush)}
    try:
        from types import SimpleNamespace

        from web.blueprints.api_config import _sync_clamped_brush, _sync_normalized_brush

        holder = SimpleNamespace(brush=model)
        normalized = _sync_clamped_brush(merged, holder) + _sync_normalized_brush(merged, holder)
        brush = merged["brush"]
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"自定义套餐导入：规范化回写失败（按原文保存）: {exc}")
    try:
        pack = save_custom_preset(slot, name, brush, source="import")
    except OSError as exc:
        return jsonify({"error": f"写入自定义套餐失败：{exc}"}), 500
    return jsonify({
        "ok": True,
        "preset": {
            "id": pack["id"],
            "name": pack["name"],
            "slot": pack["slot"],
            "updated_at": pack["updated_at"],
        },
        # 老版本导出的文件没有的新参数不会被改动，这里如实告诉用户跳过了哪些键
        "skipped_keys": ignored,
        "absent_keys": sorted(allowed - set(raw.keys())),
        # 被校验器规范化（区间对调、0 归空、越界数字夹到下限）过的几项
        "normalized": normalized,
    })


@api_quickstart_bp.route("/api/presets/custom/<int:slot>", methods=["DELETE"])
@login_required
def api_custom_preset_clear(slot):
    if slot < 1 or slot > CUSTOM_SLOT_COUNT:
        return jsonify({"error": "自定义位不存在"}), 404
    clear_custom_preset(slot)
    return jsonify({"ok": True})


@api_quickstart_bp.route("/api/quickstart/summary", methods=["GET"])
@login_required
def api_quickstart_summary():
    cfg = PTBrushConfig()
    sites = list(cfg.sites or [])
    total = len(sites)
    cookie_ok = sum(1 for s in sites if (s.cookie or s.api_key or s.token or s.public))
    downloaders = cfg.downloader_list()
    preset_id = matching_preset_id(cfg)
    preset = get_preset(preset_id) if preset_id else None
    save_path_ready = any(bool(getattr(d, "save_path", "")) for d in downloaders)
    return jsonify({
        "sites": {"total": total, "cookie_ok": cookie_ok},
        "downloaders": {"total": len(downloaders),
                        "alias": downloaders[0].alias if downloaders else ""},
        "brush": {"preset_id": preset_id, "preset_name": preset["name"] if preset else "",
                  "matched": bool(preset_id), "params": len(GROUPS)},
        "steps": [
            {"key": "downloader", "label": "下载器地址与账号", "done": len(downloaders) > 0,
             "detail": downloaders[0].alias if downloaders else "未配置", "to": "/downloader"},
            {"key": "sites", "label": "添加你自己的站点", "done": total > 0,
             "detail": f"{total} 个", "to": "/sites"},
            {"key": "cookies", "label": "站点 Cookie", "done": total > 0 and cookie_ok >= total,
             "detail": f"{cookie_ok} / {total} 已填" if total else "加站时填", "to": "/sites"},
            {"key": "brush", "label": "套用一套刷流参数", "done": bool(preset_id),
             "detail": preset["name"] if preset else "未套用", "to": "/start"},
            {"key": "save_path", "label": "选择保存目录", "done": save_path_ready,
             "detail": "已设置" if save_path_ready else "用下载器默认目录", "to": "/brush"},
        ],
    })
