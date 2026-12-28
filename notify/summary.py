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

from datetime import datetime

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

def _site_today_upload(domain: str) -> int:
    """站点账号页口径的「当日上传」字节数，拿不到时返回 UNKNOWN。

    今日最新快照 − 基线。快照挑选与基线优先级直接复用 db.site_snapshot_baseline，
    和仪表盘「站点」卡片是同一段代码——两边各写一套时，同一站点会给出两个数
    （仪表盘先取「今天最早一条有流量的」，汇总先取「昨天最后一条」，差一个刷新周期）。
    站点自己不给流量（馒头这类）或者现状还停在昨天时返回 UNKNOWN，别显示成 0，
    免得看成「今天一点没传」。
    """
    if not domain:
        return UNKNOWN

    try:
        from db import site_snapshot_baseline

        today = datetime.now().strftime("%Y-%m-%d")
        snap, base, _fell_back = site_snapshot_baseline(domain, today)
        if snap is None:
            return UNKNOWN
        # 现状还停在昨天（今天全是失败快照）：今天的增量无从谈起
        if str(getattr(snap, "updated_day", "") or "") != today:
            return UNKNOWN
        up = int(snap.upload or 0)
        if up <= 0:
            return UNKNOWN
        if base is None or base.id == snap.id:
            # 只有一条快照、或找不到可用基线：这一天的增量算不出来
            return UNKNOWN
        base_up = int(base.upload or 0)
        if base_up <= 0:
            # 基线是「失败 / 没拿到流量」的空快照（容器或站点断了一整天，昨天最后一条
            # 是登录失效那种）。它的 upload 是 0，直接相减会把站点**累计**上传（几十 TiB）
            # 当成「当日上传」发出去；仪表盘那边有 base.upload>0 的守卫，同一站显示 0，
            # 两边又对不上。这里按「算不出来」处理，和仪表盘同口径。
            return UNKNOWN
        return max(0, up - base_up)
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


def _has_news(row: dict) -> bool:
    """这个站点今天要不要单发一条明细：任一项明确大于 0。

    各项都是 0（真没动作）不出明细，免得推几条全是 0 的噪音；
    有 UNKNOWN（统计不出来）的站点也不单发——「不知道」不该当成一条站的日报。
    但「不知道」绝不能被当成「没有」：全站都没有明细时，daily_summary 会再看一遍
    有没有统计失败，改用「统计不完整」的文案（见 `_send_idle_notice`）。
    以前的过滤条件是「三项都 <= 0 就跳过」，UNKNOWN 正好是 -1，于是「表读不动、
    账号页不给流量」被静默当成「没有动作」，整批查不动时还会推一句
    「所有站点都没有新的刷流动作」——统计已经失败，却说成没动作。
    """
    return any(
        isinstance(v, int) and v > 0
        for v in (row.get("added"), row.get("deleted"), row.get("upload_bytes"))
    )


def _has_unknown(row: dict) -> bool:
    """这一站的统计里有没有「算不出来」的项（UNKNOWN）。"""
    return any(v == UNKNOWN for v in (row.get("added"), row.get("deleted"), row.get("upload_bytes")))


def collect_summary_by_site(pairs: list = None, keep_unknown: bool = False) -> list:
    """当日各站点的概况：[{site, added, deleted, reasons, upload_bytes}]。

    默认只收「今天真有动作」的站点（判定见 `_has_news`）。
    `keep_unknown=True` 额外带上「没有明确动作、但有统计不出来的项」的站点，
    只给 daily_summary 在「一条明细都没有」时判断是「真没动作」还是「统计失败」用。
    """
    day_start = _day_start()
    result = []
    for name, domain in (pairs if pairs is not None else _site_pairs()):
        try:
            row = _summarize_site(name, domain, day_start)
        except Exception as e:  # noqa: BLE001
            # 单个站点统计炸了不能拖累整批：以前这里不兜，一场异常直接冒到 daily_summary，
            # 接口回 {"sent": False, "error": ...}，其它站点当天一条汇总都没有。
            # 这一站按「三项都算不出来」处理，让 keep_unknown 的复核把它列进「统计不完整」，
            # 其它站照常出明细。
            logger.warning(f"站点「{name}」当日统计失败（按未知处理，不影响其它站点）: {e}")
            row = {
                "site": name,
                "added": UNKNOWN,
                "deleted": UNKNOWN,
                "reasons": {},
                "upload_bytes": UNKNOWN,
            }
        if _has_news(row) or (keep_unknown and _has_unknown(row)):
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
    ]
    if not blocks:
        deleted = row.get("deleted")
        if isinstance(deleted, int) and deleted > 0:
            # 有删种但原因明细一条都没查到（记录表查询失败）：不能写「今天还没有自动删种」，
            # 那会和上面「自动删种 N 颗」自相矛盾。
            blocks = ["删种原因明细读取失败，颗数见上方字段"]
        elif isinstance(deleted, int) and deleted < 0:
            # 删种计数本身就查不出来（记录表读不动，字段显示「未知」）：同样不能写
            # 「今天还没有自动删种」，那等于把「不知道」说成「没有」。
            blocks = ["删种记录读取失败，本次颗数未知"]
        else:
            blocks = ["今天还没有自动删种"]
    return title, fields, blocks


def _send_idle_notice(day: str, unknown_sites: list = None) -> dict:
    """参与刷流的站点今天全都没有明细：仍留一条，避免「没收到」被当成通知坏了。

    unknown_sites 非空说明这些站点有统计不出来的项（表读不动 / 账号页不给流量），
    这时文案必须说「统计不完整」，不能写成「所有站点都没有新的刷流动作」——
    那等于把「不知道」说成「没有」。
    """
    from notify import notify_event

    unknown = [str(s) for s in (unknown_sites or []) if s]
    if unknown:
        names = "、".join(unknown[:5])
        if len(unknown) > 5:
            names += f" 等 {len(unknown)} 个站点"
        fields = {"当日情况": "统计不完整"}
        blocks = [f"{day} 00:00 起，{names} 的加种/删种/上传没能统计出来，不代表今天没有动作"]
    else:
        fields = {"当日情况": "没有加种、删种与上传"}
        blocks = [f"{day} 00:00 起，所有站点都没有新的刷流动作"]

    ok = notify_event(
        "daily",
        "PTBrush 每日汇总",
        fields=fields,
        blocks=blocks,
        dedup_key=f"daily:{day}",
        dedup_seconds=DEDUP_SECONDS,
        single=True,
    )
    # 这里以前无条件回 sent=True：通知总开关关着、没有渠道订阅「每日汇总」、
    # 或者当天已经报过（去重命中）时，事件根本没入队，接口却回「已生成一条空汇总」。
    return {"sent": bool(ok), "sites": [], "date": day,
            "reason": "" if ok else "空汇总没有入队（通知总开关关闭、没有渠道订阅每日汇总，或今天已经报过）"}


def daily_summary() -> dict:
    """定时任务入口：默认 09:05 跑一次，一个站点一条；没订阅 daily 时什么也不做。"""
    from notify import notify_event

    day = datetime.now().strftime("%Y-%m-%d")
    try:
        pairs = _site_pairs()
        rows = collect_summary_by_site(pairs) if pairs else []
    except Exception as e:  # noqa: BLE001
        logger.warning(f"生成每日汇总失败: {e}")
        # 带着 sites / date / reason 一起回：接口按这几个键组织文案，只给 error 的话
        # 页面上会落到「汇总没有入队（通知总开关关闭…）」那段兜底文案，把「统计查询炸了」
        # 说成「开关没开 / 今天报过了」，用户照着去改配置也修不好。
        return {"sent": False, "sites": [], "date": day, "error": str(e),
                "reason": f"生成汇总时出错：{e}"}

    # 压根没在刷流：这不是「今天没动静」，没必要每天报一条
    if not pairs:
        logger.info("每日汇总跳过：没有参与刷流的站点")
        return {"sent": False, "sites": [], "date": day, "reason": "没有参与刷流的站点"}
    if not rows:
        # 没有任何明细：再核一遍是「真没动作」还是「统计失败」。
        # 只在没有明细时多查一轮（每天最多一次），换掉「统计失败也说没动作」的误导。
        try:
            unknown_rows = collect_summary_by_site(pairs, keep_unknown=True)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"复核统计是否失败时出错（按没有动作处理）: {e}")
            unknown_rows = []
        unknown_sites = [r.get("site") for r in unknown_rows if r.get("site")]
        return _send_idle_notice(day, unknown_sites)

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
