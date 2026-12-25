"""每日汇总：按站点统计**当天**（自然日 00:00 起）的加种、删种与上传量，一站点一条。

这里的口径是用户明确要求过的，重构代码时别退回旧口径：
- 一律当日：窗口是自然日 0 点到此刻，不是「近 24 小时」滚动窗；
- 上传也是当日增量：站点账号页快照的今日上传（与仪表盘「站点」卡片同一算法），
  不是 qB 的累计上传总量；
- 站点范围只取**参与刷流**的站点（brush.target_none / brush.target_sites 决定），
  不是配置里全部启用站点；
- 几个站点就发几条，各站只报自己的数，不合并成一条。

所有查询都做兜底：表不存在、配置读不到、账号页不给流量时退化成「未知」，
不因为统计失败而把通知本身搞挂。
"""

from datetime import datetime, timedelta

from loguru import logger

UNKNOWN = -1                       # 统计不出来时的取值：显示「未知」，不是 0
PER_SITE_COUNT_LABEL = "颗"
DEDUP_SECONDS = 20 * 3600          # 同一站点当天只报一次
REASON_TOP_N = 5                   # 删种原因最多列 5 条，避免正文太长


# ---------------------------------------------------------------- 时间窗口

def _day_start(now: datetime = None) -> datetime:
    """当天的 0 点，汇总窗口的起点。"""
    return (now or datetime.now()).replace(hour=0, minute=0, second=0, microsecond=0)


# ---------------------------------------------------------------- 站点范围

def _resolve_brush_sites() -> list:
    """[(站点名, domain)]：只取**参与刷流**的站点。

    与仪表盘「站点」卡片（web/blueprints/api_stats.py::get_brush_sites）同一套规则：
    - 勾了「不参与刷流」（target_none）→ 空列表，谁都不发；
    - 指定了参与站点（target_sites）→ 只发这些；
    - 没指定 → 发所有启用的站点。
    """
    from config.config import PTBrushConfig, normalize_target_sites, site_key

    cfg = PTBrushConfig()
    sites = list(cfg.sites or [])
    brush_cfg = cfg.brush

    if bool(getattr(brush_cfg, "target_none", False)):
        picked = []
    else:
        raw = list(getattr(brush_cfg, "target_sites", None) or [])
        targets = {str(k) for k in normalize_target_sites(raw, sites)}
        if targets:
            picked = [s for s in sites if str(site_key(s) or "") in targets]
        else:
            picked = [s for s in sites if getattr(s, "enabled", True)]

    pairs = []
    for site in picked:
        name = str(getattr(site, "name", "") or "")
        if name:
            pairs.append((name, str(site_key(site) or "")))
    return pairs


def _site_pairs() -> list:
    """_resolve_brush_sites 的安全版：读不到配置就当没有站点，本次不出汇总。"""
    try:
        return _resolve_brush_sites()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读参与刷流的站点失败，本次不出汇总: {e}")
        return []


# ---------------------------------------------------------------- 当日计数

def _count_today(model, site: str, day_start: datetime) -> int:
    """model 里该站点当天新增的条数；查不动时返回 UNKNOWN。"""
    try:
        return int(
            model.select()
            .where((model.site == site) & (model.created_time >= day_start))
            .count()
        )
    except Exception:  # noqa: BLE001
        return UNKNOWN


def _reasons_today(site: str, day_start: datetime, limit: int = REASON_TOP_N) -> dict:
    """当天删种原因 → 颗数，按颗数从多到少截前 limit 条。"""
    from db import BrushDelRecord

    reasons = {}
    try:
        rows = BrushDelRecord.select(BrushDelRecord.reason).where(
            (BrushDelRecord.site == site) & (BrushDelRecord.created_time >= day_start)
        )
        for row in rows:
            key = str(row.reason or "未知")[:40]
            reasons[key] = reasons.get(key, 0) + 1
    except Exception:  # noqa: BLE001
        pass
    return dict(sorted(reasons.items(), key=lambda kv: kv[1], reverse=True)[:limit])


# ---------------------------------------------------------------- 上传快照

def _latest_snapshot(domain: str):
    """最近一条账号页快照；若那条是刷新失败/无流量的空快照，退回最近一次成功的。"""
    from db import SiteUserData

    snap = (
        SiteUserData.select()
        .where(SiteUserData.domain == domain)
        .order_by(SiteUserData.created_time.desc())
        .first()
    )
    if snap is not None and (not snap.ok or not int(snap.upload or 0)):
        good = (
            SiteUserData.select()
            .where(
                (SiteUserData.domain == domain)
                & (SiteUserData.ok == True)  # noqa: E712
                & (SiteUserData.upload > 0)
            )
            .order_by(SiteUserData.created_time.desc())
            .first()
        )
        if good is not None:
            snap = good
    return snap


def _prev_day_snapshot(domain: str, today: str, exclude_id=None):
    """今天之前最后一条有流量的快照（≈ 0 点那个点），只往回找 2 天。"""
    from db import SiteUserData

    return (
        SiteUserData.select()
        .where(
            (SiteUserData.domain == domain)
            & (SiteUserData.updated_day < today)
            & (SiteUserData.upload > 0)
            & (SiteUserData.created_time >= _day_start() - timedelta(days=2))
        )
        .order_by(SiteUserData.created_time.desc())
        .first()
    )


def _first_today_snapshot(domain: str, today: str, exclude_id=None):
    """今天最早一条有流量的快照：没有昨天基线时的退路。"""
    from db import SiteUserData

    rows = (
        SiteUserData.select()
        .where((SiteUserData.domain == domain) & (SiteUserData.updated_day == today))
        .order_by(SiteUserData.created_time.asc())
    )
    for row in rows:
        if exclude_id is not None and row.id == exclude_id:
            continue
        if int(row.upload or 0) > 0:
            return row
    return None


def _site_today_upload(domain: str) -> int:
    """站点账号页口径的「当日上传」字节数，拿不到时返回 UNKNOWN。

    今日最新快照 − 基线。基线优先取「今天之前最后一条有流量的快照」（覆盖 0 点起
    整段），没有才退到「今天最早一条有流量的」；站点自己不给流量（馒头这类）或者
    现状还停在昨天时返回 UNKNOWN，别显示成 0，免得看成「今天一点没传」。
    """
    if not domain:
        return UNKNOWN

    try:
        today = datetime.now().strftime("%Y-%m-%d")
        snap = _latest_snapshot(domain)
        if snap is None:
            return UNKNOWN
        # 现状还停在昨天（今天全是失败快照）：今天的增量无从谈起
        if str(getattr(snap, "updated_day", "") or "") != today:
            return UNKNOWN
        up = int(snap.upload or 0)
        if up <= 0:
            return UNKNOWN

        base = _prev_day_snapshot(domain, today, exclude_id=snap.id)
        if base is None or base.id == snap.id:
            base = _first_today_snapshot(domain, today, exclude_id=snap.id)
        if base is None:
            # 只有一条快照、或找不到可用基线：这一天的增量算不出来
            return UNKNOWN
        return max(0, up - int(base.upload or 0))
    except Exception as e:  # noqa: BLE001
        logger.debug(f"算站点当日上传失败 {domain}: {e}")
        return UNKNOWN


# ---------------------------------------------------------------- 汇总与文案

def _summarize_site(name: str, domain: str, day_start: datetime) -> dict:
    from db import BrushAddLog, BrushDelRecord

    return {
        "site": name,
        "added": _count_today(BrushAddLog, name, day_start),
        "deleted": _count_today(BrushDelRecord, name, day_start),
        "reasons": _reasons_today(name, day_start),
        "upload_bytes": _site_today_upload(domain),
    }


def collect_summary_by_site(pairs: list = None) -> list:
    """当日各站点的概况：[{site, added, deleted, reasons, upload_bytes}]。

    只有当天真有动静（加种 / 删种 / 上传任一大于 0）的站点才进列表，
    免得推几条全是 0 的噪音。
    """
    day_start = _day_start()
    result = []
    for name, domain in (pairs if pairs is not None else _site_pairs()):
        row = _summarize_site(name, domain, day_start)
        if row["added"] <= 0 and row["deleted"] <= 0 and row["upload_bytes"] <= 0:
            continue
        result.append(row)
    return result


def _human_size(size: int) -> str:
    if size is None or size < 0:
        return "未知"
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TiB"


def _count_text(count: int) -> str:
    return "未知" if count is None or count < 0 else f"{count} {PER_SITE_COUNT_LABEL}"


def _site_message(row: dict) -> tuple:
    """单站点的 (标题, 字段, 正文)。"""
    title = f"PTBrush 每日汇总 · {row['site']}"
    fields = {
        "新增做种": _count_text(row.get("added")),
        "自动删种": _count_text(row.get("deleted")),
        "当日上传": _human_size(row.get("upload_bytes", UNKNOWN)),
    }
    blocks = [
        f"{reason}：{count} {PER_SITE_COUNT_LABEL}"
        for reason, count in (row.get("reasons") or {}).items()
    ] or ["今天还没有自动删种"]
    return title, fields, blocks


def _send_idle_notice(day: str) -> dict:
    """参与刷流的站点今天全都没动作：仍留一条，避免「没收到」被当成通知坏了。"""
    from notify import notify_event

    notify_event(
        "daily",
        "PTBrush 每日汇总",
        fields={"当日情况": "没有加种、删种与上传"},
        blocks=[f"{day} 00:00 起，所有站点都没有新的刷流动作"],
        dedup_key=f"daily:{day}",
        dedup_seconds=DEDUP_SECONDS,
        single=True,
    )
    return {"sent": True, "sites": [], "date": day}


def daily_summary() -> dict:
    """定时任务入口：默认 09:05 跑一次，一个站点一条；没订阅 daily 时什么也不做。"""
    from notify import notify_event

    day = datetime.now().strftime("%Y-%m-%d")
    try:
        pairs = _site_pairs()
        rows = collect_summary_by_site(pairs) if pairs else []
    except Exception as e:  # noqa: BLE001
        logger.warning(f"生成每日汇总失败: {e}")
        return {"sent": False, "error": str(e)}

    # 压根没在刷流：这不是「今天没动静」，没必要每天报一条
    if not pairs:
        logger.info("每日汇总跳过：没有参与刷流的站点")
        return {"sent": False, "sites": [], "date": day, "reason": "没有参与刷流的站点"}
    if not rows:
        return _send_idle_notice(day)

    sent_sites = []
    for row in rows:
        title, fields, blocks = _site_message(row)
        ok = notify_event(
            "daily",
            title,
            fields=fields,
            blocks=blocks,
            dedup_key=f"daily:{day}:{row['site']}",
            dedup_seconds=DEDUP_SECONDS,
            single=True,
        )
        if ok:
            sent_sites.append(row["site"])
    return {"sent": bool(sent_sites), "sites": sent_sites, "date": day}
