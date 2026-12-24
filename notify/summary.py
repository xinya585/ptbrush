"""每日汇总：把近 24 小时的加种、删种，加上下载器的累计上传量，整理成一条通知。

为什么单独一个文件：汇总要读几张业务表（加种流水、删种记录、下载器状态），
放在 notify 包里不污染「事件队列」那套通用逻辑，也让 main.py 里只挂一个 job。
所有查询都做兜底：表不存在或字段缺失时退化成「未知」，不影响通知本身。
"""

from datetime import datetime, timedelta

from loguru import logger


def _count_recent(model, hours: int = 24) -> int:
    cutoff = datetime.now() - timedelta(hours=hours)
    try:
        return int(model.select().where(model.created_time >= cutoff).count())
    except Exception:  # noqa: BLE001
        return -1


def collect_summary() -> dict:
    """近 24 小时的概况：加种数、删种数、删种原因 Top、上传量。"""
    from db import BrushAddLog, BrushDelRecord, QBStatus

    added = _count_recent(BrushAddLog, 24)
    deleted = _count_recent(BrushDelRecord, 24)

    reasons = {}
    try:
        cutoff = datetime.now() - timedelta(hours=24)
        rows = BrushDelRecord.select(BrushDelRecord.reason).where(BrushDelRecord.created_time >= cutoff)
        for row in rows:
            key = str(row.reason or "未知")[:40]
            reasons[key] = reasons.get(key, 0) + 1
    except Exception:  # noqa: BLE001
        pass

    uploaded = -1
    try:
        # 只读最新一条采样：qbstatus 记的是「从开始用 qB 累积到现在的上传总量」，
        # 不是近 24 小时的增量，所以文案写「累计上传」，别让人误读成当天上传。
        latest = QBStatus.select().order_by(QBStatus.created_time.desc()).first()
        if latest is not None:
            uploaded = int(getattr(latest, "up_total_size", 0) or 0)
    except Exception:  # noqa: BLE001
        pass

    return {
        "added": added,
        "deleted": deleted,
        "reasons": dict(sorted(reasons.items(), key=lambda kv: kv[1], reverse=True)[:5]),
        "uploaded_bytes": uploaded,
    }


def _human_size(size: int) -> str:
    if size is None or size < 0:
        return "未知"
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TiB"


def daily_summary() -> dict:
    """定时任务入口：默认 09:00 跑一次；没开通知或没有渠道订阅 daily 时什么也不做。"""
    from notify import notify_event

    try:
        data = collect_summary()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"生成每日汇总失败: {e}")
        return {"sent": False, "error": str(e)}

    blocks = [
        f"{reason}：{count} 颗" for reason, count in (data.get("reasons") or {}).items()
    ] or ["近 24 小时没有自动删种"]
    fields = {
        "新增做种": ("未知" if data["added"] < 0 else f"{data['added']} 颗"),
        "自动删种": ("未知" if data["deleted"] < 0 else f"{data['deleted']} 颗"),
        "累计上传": _human_size(data.get("uploaded_bytes")),
    }
    # 一天只发一条：进程在 09:05 前后重启、或者手动触发，都不该再补一条
    sent = notify_event(
        "daily",
        "PTBrush 每日汇总",
        fields=fields,
        blocks=blocks,
        dedup_key=f"daily:{datetime.now().strftime('%Y-%m-%d')}",
        dedup_seconds=20 * 3600,
    )
    return {"sent": bool(sent), **data}
