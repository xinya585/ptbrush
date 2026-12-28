"""消息通知：渠道配置、试发与发送历史。

页面 `/notify`（顶部「系统」菜单 → 通知）对应这些接口：

  GET    /api/notify                    通知配置（渠道、事件、窗口、限流、静默）+ 元数据 + 最近记录
  PUT    /api/notify                    只改 [notify] 段，不碰 brush / sites / downloaders
  POST   /api/notify/test               用页面上填的渠道参数试发一条（不落盘）
  POST   /api/notify/sample             用已保存的渠道试发某个事件的样例排版
  GET    /api/notify/history            发送历史（默认 50 条）
  POST   /api/notify/history/clear      清空发送历史
"""

from flask import Blueprint, jsonify, request

from config.config import (
    validate_config_dict,
    NOTIFY_CHANNEL_META,
    NOTIFY_CHANNEL_TYPES,
    NOTIFY_EVENTS,
    NotifyChannelConfig,
    NotifyConfig,
    PTBrushConfig,
)
from notify import clear_history, history, send_sample, send_test, status as notify_status
from notify.core import invalidate_config_cache
from web.auth import login_required
from web.config_io import atomic_write, read_raw, with_config_lock
from web.validation import friendly_error

api_notify_bp = Blueprint("api_notify", __name__)

# 校验报错里的字段名换成页面上的说法：pydantic 的 loc 是英文键，直接抛给用户看不懂
_FIELD_LABELS = {
    "enabled": "启用通知",
    "channels": "推送渠道",
    "type": "渠道类型",
    "name": "渠道名称",
    "events": "接收事件",
    "params": "渠道参数",
    "merge_window_minutes": "合并窗口（分钟）",
    "max_per_hour": "每小时最多发几条",
    "quiet_hours": "静默时段",
    "notify": "通知配置",
}


def _serialize_channel(channel) -> dict:
    """渠道回给前端：内网自用，参数跟站点 Cookie 一样明文回显，方便核对。"""
    return {
        "id": channel.id or "",
        "type": channel.type or "",
        "name": channel.name or "",
        "enabled": bool(channel.enabled),
        "events": list(channel.events or []),
        "params": dict(channel.params or {}),
    }


def _serialize_notify(cfg: NotifyConfig) -> dict:
    return {
        "enabled": bool(cfg.enabled),
        "channels": [_serialize_channel(c) for c in (cfg.channels or [])],
        "merge_window_minutes": int(cfg.merge_window_minutes or 0),
        "max_per_hour": int(cfg.max_per_hour or 0),
        "quiet_hours": cfg.quiet_hours or "",
    }


@api_notify_bp.route("/api/notify", methods=["GET"])
@login_required
def get_notify():
    try:
        cfg = PTBrushConfig()
        notify_cfg = cfg.notify or NotifyConfig()
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"读取通知配置失败：{e}"}), 500
    return jsonify({
        "notify": _serialize_notify(notify_cfg),
        "events": NOTIFY_EVENTS,
        "channel_types": NOTIFY_CHANNEL_META,
        "status": notify_status(),
        "history": history(20),
    })


@api_notify_bp.route("/api/notify", methods=["PUT"])
@login_required
@with_config_lock
def update_notify():
    body = request.get_json(silent=True) or {}
    raw_channels = body.get("channels")
    if raw_channels is None:
        raw_channels = ((read_raw().get("notify") or {}).get("channels") or [])

    channels = []
    ids = set()
    for idx, item in enumerate(raw_channels or [], 1):
        try:
            channel = NotifyChannelConfig.model_validate(item or {})
        except Exception as e:  # noqa: BLE001
            detail = friendly_error(e, _FIELD_LABELS, "配置不合法")
            return jsonify({"error": f"第 {idx} 个渠道配置有误：{detail}"}), 400
        if not channel.type:
            return jsonify({"error": f"第 {idx} 个渠道没选类型"}), 400
        # id 只用于前端定位渠道；没给就按位置补一个，重复则追加序号
        cid = (channel.id or "").strip() or f"ch{idx}"
        while cid in ids:
            cid += "_"
        ids.add(cid)
        channel.id = cid
        # 空值必须落成空串：前端某格没填会传 null，str(None) 会变成字符串 "None"，
        # 于是「必填校验」认为已经填了、发送侧带着字面量 None 去请求平台，报一段看不懂的错。
        # 与 CookieCloud 那次（传 null 落成 "None"）是同一种坑。
        channel.params = {
            k: ("" if v is None else str(v)) for k, v in (channel.params or {}).items()
        }
        channel.name = (channel.name or "").strip()[:40]
        channels.append(channel)

    # 启用中的渠道必须把必填参数填齐再保存：以前只存不校验，页面上照样回
    # 「通知已开启，共 N 个渠道生效」，可运行时每一条都会在 channels.send 里
    # 因为「缺少参数」直接失败——用户看着是开着的，实际一条都收不到，
    # 还要去翻发送记录里的失败原因才能发现。停用的渠道不校验（保存一半是常态）。
    for idx, channel in enumerate(channels, 1):
        if not channel.enabled:
            continue
        meta = NOTIFY_CHANNEL_TYPES.get(channel.type) or {}
        missing = [
            str(field.get("label") or field.get("key"))
            for field in (meta.get("fields") or [])
            if field.get("required")
            and not str((channel.params or {}).get(field.get("key")) or "").strip()
        ]
        if missing:
            label = channel.name or meta.get("label") or channel.type
            return jsonify({
                "error": f"第 {idx} 个渠道（{label}）还缺必填参数："
                         f"{'、'.join(missing)}；填好再保存，或者先把它停用"
            }), 400

    # 请求里没带哪个键，就沿用文件里的现值：避免「只改一处」的调用把其它项悄悄重置成默认值
    current = (read_raw().get("notify") or {})
    payload = {
        "enabled": body.get("enabled", current.get("enabled", False)),
        "channels": [c.model_dump() for c in channels],
        "merge_window_minutes": body.get("merge_window_minutes", current.get("merge_window_minutes", 5)),
        "max_per_hour": body.get("max_per_hour", current.get("max_per_hour", 30)),
        "quiet_hours": body.get("quiet_hours", current.get("quiet_hours", "")),
    }
    try:
        notify_cfg = NotifyConfig.model_validate(payload)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"通知配置没保存：{friendly_error(e, _FIELD_LABELS)}"}), 400

    raw = read_raw()
    raw["notify"] = notify_cfg.model_dump()
    try:
        validate_config_dict(raw)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"配置没保存：{friendly_error(e, _FIELD_LABELS)}"}), 400
    try:
        atomic_write(raw)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"保存失败：{e}"}), 500

    # 保存后立刻让发送侧按新配置走（缓存 10 秒，这里主动失效）
    invalidate_config_cache()
    enabled_count = len([c for c in channels if c.enabled])
    return jsonify({
        "ok": True,
        "message": (
            "通知已开启，共 {} 个渠道生效".format(enabled_count)
            if notify_cfg.enabled and enabled_count
            else ("通知已保存但总开关是关的，不会发送" if not notify_cfg.enabled else "通知已保存，但没有启用的渠道")
        ),
        "notify": _serialize_notify(PTBrushConfig().notify or NotifyConfig()),
    })


@api_notify_bp.route("/api/notify/test", methods=["POST"])
@login_required
def test_channel():
    body = request.get_json(silent=True) or {}
    try:
        channel = NotifyChannelConfig.model_validate(body.get("channel") or body)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "message": f"渠道配置有误：{e}"}), 200
    if not channel.type:
        return jsonify({"ok": False, "message": "请先选择渠道类型"}), 200
    result = send_test(channel)
    return jsonify(result), 200


@api_notify_bp.route("/api/notify/sample", methods=["POST"])
@login_required
def test_sample():
    body = request.get_json(silent=True) or {}
    event = str(body.get("event") or "delete").strip()
    return jsonify(send_sample(event)), 200


@api_notify_bp.route("/api/notify/daily/run", methods=["POST"])
@login_required
def run_daily_summary():
    """立刻跑一次「按站点当日汇总」。

    必须在 Web 进程里跑：daily_summary 只负责入队，真正发送的是 notify 的 worker
    线程。以前在容器外用临时 python 进程调用，事件只写进 notify_pending.json，
    主进程下一次落盘就把它们覆盖掉，看起来「跑成功了」却一条没发。
    """
    from notify.summary import daily_summary

    try:
        result = daily_summary()
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "message": f"生成汇总失败：{e}"}), 200
    sites = result.get("sites") or []
    if sites:
        msg = f"已按站点生成 {len(sites)} 条当日汇总，正在发送"
    elif result.get("sent"):
        msg = "今天各站点都没有刷流动作，已发送一条空汇总"
    elif result.get("reason"):
        # 「没有生成汇总：空汇总没有入队（…）」读起来是自相矛盾的（其实生成了，只是没入队）；
        # 统一说成「没有发送」，后面的 reason 自己会讲清楚是没入队、没参与站点还是统计出错。
        msg = f"没有发送：{result.get('reason')}"
    else:
        msg = "汇总没有入队（通知总开关关闭、没有渠道订阅「每日汇总」，或今天已经报过）"
    return jsonify({"ok": bool(result.get("sent")), "message": msg, "result": result}), 200


@api_notify_bp.route("/api/notify/history", methods=["GET"])
@login_required
def get_history():
    try:
        limit = int(request.args.get("limit", 50) or 50)
    except (TypeError, ValueError):
        limit = 50
    return jsonify({"history": history(limit), "status": notify_status()})


@api_notify_bp.route("/api/notify/history/clear", methods=["POST"])
@login_required
def clear_notify_history():
    clear_history()
    return jsonify({"ok": True, "message": "发送历史已清空"})

