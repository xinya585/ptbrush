"""每日汇总：按站点统计**当天**（自然日 00:00 起）的加种、删种与上传量，一站点一条。

口径说明（这几条是用户明确要求的，改代码时别退回旧口径）：
- 一律当日：窗口是 datetime.now() 的自然日 0 点到此刻，不是「近 24 小时」滚动窗；
- 上传也是当日增量：站点账号页快照的今日上传（与仪表盘「站点」卡片同一个算法），
  不是 qB 的累计上传总量；
- 几个站点就发几条，各站只报自己的数，不做合并成一条。

所有查询都做兜底：表不存在、站点配置读不到、账号页拿不到流量时退化成「未知」，
不影响通知本身。
"""

from datetime import datetime, timedelta

from loguru import logger


def _day_start() -> datetime:
    """当天的 0 点：汇总窗口的起点。"""
    return datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)


def _count_today(model, site: str, day_start: datetime) -> int:
    try:
        return int(
            model.select()
            .where((model.site == site) & (model.created_time >= day_start))
            .count()
        )
    except Exception:  # noqa: BLE001
        return -1


def _reasons_today(site: str, day_start: datetime, limit: int = 5) -> dict:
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


def _site_today_upload(domain: str) -> int:
    """站点账号页口径的「当日上传」字节数，拿不到时返回 -1（未知）。

    算法与仪表盘站点卡片一致（web/blueprints/api_stats.py::get_brush_sites）：
    今日最新快照 − 今日基线。基线取「今天最早一条有流量的快照」，没有就退
    「今天之前最后一条有流量的」；站点自己不给流量（馒头这类）时返回未知，
    不要显示成 0，免得看成「今天一点没传」。
    """
    if not domain:
        return -1
    try:
        from db import SiteUserData
    except Exception:  # noqa: BLE001
        return -1

    try:
        today = datetime.now().strftime("%Y-%m-%d")
        day_start = _day_start()
        snap = (
            SiteUserData.select()
            .where(SiteUserData.domain == domain)
            .order_by(SiteUserData.created_time.desc())
            .first()
        )
        if snap is None:
            return -1
        # 最新一条可能是「刷新失败」的空快照，退回最近一次成功且有流量的
        if not snap.ok or not int(snap.upload or 0):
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
        # 现状还停在昨天（今天全是失败快照）：今天的增量无从谈起，报未知
        if str(getattr(snap, "updated_day", "") or "") != today:
            return -1
        up = int(snap.upload or 0)
        if up <= 0:
            return -1

        today_rows = list(
            SiteUserData.select()
            .where((SiteUserData.domain == domain) & (SiteUserData.updated_day == today))
            .order_by(SiteUserData.created_time.asc())
        )
        # 基线要覆盖「0 点起」这一段：站点快照 5 分钟一条，昨天最后一条≈0 点时点了。
        # 只有昨天之前完全没有可用快照（新加的站点）时，才退到「今天最早一条有流量的」，
        # 那种情况下 0 点到第一条成功快照之间的上传只能丢掉——总比整天显示 0 强。
        prev_row = (
            SiteUserData.select()
            .where(
                (SiteUserData.domain == domain)
                & (SiteUserData.updated_day < today)
                & (SiteUserData.upload > 0)
                & (SiteUserData.created_time >= day_start - timedelta(days=2))
            )
            .order_by(SiteUserData.created_time.desc())
            .first()
        )

        base = None
        if prev_row is not None and prev_row.id != snap.id and int(prev_row.upload or 0) > 0:
            base = prev_row
        else:
            for row in today_rows:
                if row.id == snap.id:
                    continue
                if int(row.upload or 0) > 0:
                    base = row
                    break
        if base is None or base.id == snap.id or int(base.upload or 0) <= 0:
            # 只有一条快照、或基线本身没数：这一天的增量算不出来
            return -1
        return max(0, up - int(base.upload or 0))
    except Exception as e:  # noqa: BLE001
        logger.debug(f"算站点当日上传失败 {domain}: {e}")
        return -1


def _site_pairs() -> list:
    """[(站点名, domain)]：**只取参与刷流的站点**，与仪表盘「站点」卡片同一套挑选规则。

    三条分支（和 web/blueprints/api_stats.py::get_brush_sites 保持一致）：
    - 勾了「不参与刷流」→ 空的，谁都不发；
    - 指定了参与站点（brush.target_sites）→ 只发这些；
    - 没指定 → 发所有启用的站点。
    以前这里取的是「配置里全部站点」，于是把没参与刷流的站也每天推一条，纯噪音。
    """
    try:
        from config.config import PTBrushConfig, normalize_target_sites, site_key

        cfg = PTBrushConfig()
        sites = list(cfg.sites or [])
        brush_cfg = cfg.brush or None
        raw_targets = list(getattr(brush_cfg, "target_sites", None) or [])
        targets = [str(k) for k in normalize_target_sites(raw_targets, sites)]
        if bool(getattr(brush_cfg, "target_none", False)):
            picked = []
        elif targets:
            picked = [s for s in sites if str(site_key(s) or "") in set(targets)]
        else:
            picked = [s for s in sites if getattr(s, "enabled", True)]
        pairs = []
        for s in picked:
            name = str(getattr(s, "name", "") or "")
            if name:
                pairs.append((name, str(site_key(s) or "")))
        return pairs
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读参与刷流的站点失败，本次不出汇总: {e}")
        return []


def collect_summary_by_site() -> list:
    """当日各站点的概况：[{site, added, deleted, reasons, upload_bytes}]。

    只有当天真有动静（加种 / 删种 / 上传三者任一 > 0）的站点才会进列表，
    免得几个站点推几条全是 0 的噪音。
    """
    from db import BrushAddLog, BrushDelRecord

    day_start = _day_start()
    result = []
    for name, domain in _site_pairs():
        added = _count_today(BrushAddLog, name, day_start)
        deleted = _count_today(BrushDelRecord, name, day_start)
        reasons = _reasons_today(name, day_start)
        upload = _site_today_upload(domain)
        if added <= 0 and deleted <= 0 and upload <= 0:
            continue
        result.append(
            {
                "site": name,
                "added": added,
                "deleted": deleted,
                "reasons": reasons,
                "upload_bytes": upload,
            }
        )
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


def daily_summary() -> dict:
    """定时任务入口：默认 09:05 跑一次，一个站点一条；没订阅 daily 时什么也不做。"""
    from notify import notify_event

    try:
        rows = collect_summary_by_site()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"生成每日汇总失败: {e}")
        return {"sent": False, "error": str(e)}

    day = datetime.now().strftime("%Y-%m-%d")
    sent_sites = []
    if not rows:
        # 没有任何参与刷流的站点：这不是「今天没动静」，是压根没在刷，没必要每天报一条
        if not _site_pairs():
            logger.info("每日汇总跳过：没有参与刷流的站点")
            return {"sent": False, "sites": [], "date": day, "reason": "没有参与刷流的站点"}
        # 参与刷流的站点今天全都没动作：仍留一条，避免「没收到」被当成通知坏了
        notify_event(
            "daily",
            "PTBrush 每日汇总",
            fields={"当日情况": "没有加种、删种与上传"},
            blocks=[f"{day} 00:00 起，所有站点都没有新的刷流动作"],
            dedup_key=f"daily:{day}",
            dedup_seconds=20 * 3600,
            single=True,
        )
        return {"sent": True, "sites": [], "date": day}

    for row in rows:
        site = row["site"]
        blocks = [
            f"{reason}：{count} 颗" for reason, count in (row.get("reasons") or {}).items()
        ] or ["今天还没有自动删种"]
        fields = {
            "新增做种": ("未知" if row["added"] < 0 else f"{row['added']} 颗"),
            "自动删种": ("未知" if row["deleted"] < 0 else f"{row['deleted']} 颗"),
            "当日上传": _human_size(row.get("upload_bytes", -1)),
        }
        ok = notify_event(
            "daily",
            f"PTBrush 每日汇总 · {site}",
            fields=fields,
            blocks=blocks,
            dedup_key=f"daily:{day}:{site}",
            dedup_seconds=20 * 3600,
            single=True,
        )
        if ok:
            sent_sites.append(site)
    return {"sent": bool(sent_sites), "sites": sent_sites, "date": day}
