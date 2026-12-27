"""通知调度：事件入队 → 合并窗口 → 限流/静默判断 → 分发到各渠道 → 记录历史。

为什么要有队列和后台线程：
刷流一轮可能连续加种十几颗、删种几十颗，如果每颗都同步发一次 HTTP，
任务会被网络拖慢（TG/企业微信单次 200~1500ms），站点那边的请求节奏也会被打乱。
所以业务代码只往队列里塞一条记录（几微秒），真正的发送交给一个常驻线程，
并且在高频事件上做合并：5 分钟内的「删种」合成一条，而不是刷 30 条消息。

这套结构与 MoviePilot 的通知模块一致的地方：结构化消息（标题/字段/段落）、
事件分类订阅、渠道可插拔、试发。不同在于这里不做消息模板引擎——
刷流工具的文案很固定，模板反而增加维护成本和出错面。
"""

import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from loguru import logger

from config.config import (
    MERGE_WINDOW_EVENTS,
    NOTIFY_EVENT_LABELS,
    NOTIFY_EVENT_VALUES,
    NotifyChannelConfig,
    NotifyConfig,
)
from notify import channels
from paths import data_dir

HISTORY_LIMIT = 200
_SENT_WINDOW = 3600  # 限流窗口：1 小时
# 额度满了也不压的事件：故障类本身有去重，丢了就是「出问题没人知道」；
# 每日汇总是一天一次、一个站点一条的固定条数（按站点按天去重），
# 被上限压掉就是「站点多的用户后几站每天都没有汇总」，而且第二天仍按同样顺序丢同一批。
RATE_LIMIT_BYPASS = {"site_error", "system", "daily"}

_LOCK = threading.Lock()
# 队列/历史的落盘串行锁：临时文件是固定名字，两个线程同时写会写出半个 JSON
_IO_LOCK = threading.Lock()
_PENDING: List[dict] = []
_SENT_AT: List[float] = []
# 去重表：key -> (记录时刻, 到期时刻)。到期时刻按写入时的 dedup_seconds 算好存下来，
# 清理时就不会被「后来某个窗口更短的事件」提前清掉（以前按调用方窗口清，长窗口会被误删）。
_DEDUP: Dict[str, Tuple[float, float]] = {}
_WORKER: Optional[threading.Thread] = None
_HISTORY: Optional[List[dict]] = None
_CFG_CACHE: Dict[str, object] = {"at": 0.0, "cfg": None, "proxy": None}


def _history_path():
    return data_dir() / "notify_history.json"


def _pending_path():
    return data_dir() / "notify_pending.json"


def _state_path():
    return data_dir() / "notify_state.json"


def _save_state() -> None:
    """把「去重表 + 每小时计数」落盘：重启（热更/崩溃）后去重窗口和限流额度不归零。

    以前这两张表只活在内存里，进程一重启就等于「从没提醒过」——
    候选全被筛掉这类 6 小时去重的事件，每热更一次就再推一遍；
    每小时上限也跟着清零，重启后额度重新算。文件很小，写一次几毫秒。
    """
    try:
        with _LOCK:
            dedup = {str(k): [float(v[0]), float(v[1])] for k, v in _DEDUP.items()}
            sent = [float(t) for t in _SENT_AT]
        payload = {"dedup": dedup, "sent_at": sent}
        with _IO_LOCK:
            path = _state_path()
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"通知状态落盘失败（不影响发送）：{e}")


def _load_state() -> None:
    """启动时读回去重表与每小时计数，顺手清掉已经过期的项。"""
    try:
        path = _state_path()
        if not path.exists():
            return
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"通知状态读取失败（按空表启动）：{e}")
        return
    now = time.time()
    dedup: Dict[str, Tuple[float, float]] = {}
    for k, v in (data.get("dedup") or {}).items():
        try:
            at, exp = float(v[0]), float(v[1])
        except (TypeError, ValueError, IndexError):
            continue
        if now < exp:
            dedup[str(k)] = (at, exp)
    sent: List[float] = []
    for t in (data.get("sent_at") or []):
        try:
            ts = float(t)
        except (TypeError, ValueError):
            continue
        if now - ts < _SENT_WINDOW:
            sent.append(ts)
    with _LOCK:
        _DEDUP.clear()
        _DEDUP.update(dedup)
        _SENT_AT[:] = sent
    if dedup or sent:
        logger.info(f"恢复通知状态：去重 {len(dedup)} 条、近 1 小时已发 {len(sent)} 条")


# 合并窗口最长 120 分钟，队列落盘后重启再读回来；超过这个时长的事件就不再补发，
# 否则停机一晚上会把几十条过时消息攒到早上一起炸出来。
PENDING_MAX_AGE = 3 * 3600

# 渠道全发失败时的补发节奏（秒）：先隔 1 分钟、再隔 3 分钟各试一次，三次都不行才放弃。
# 原来「失败即丢」——企微 token 接口抖一下、TG 被限流几十秒，这条提醒就永远没了，
# 而出事时最需要发出去的恰恰是这一类。补发沿用原条目（at 不动，消息里的时间还是事发时间），
# 队列落盘带 attempt/retry_at，中途重启也不会把补发计划弄丢。
RETRY_DELAYS = (60, 180)


def _save_pending(items: Optional[List[dict]] = None) -> None:
    """把待发队列落盘：合并窗口内重启（热更、崩溃、断电）不会把已发生的事件丢掉。

    items 不给时按「当前内存队列」写：两个线程（入队、出队发送）都会触发落盘，
    谁后写谁说了算，拿旧快照去覆盖就会把对方刚入队的事件抹掉。写文件本身也要串行，
    否则同一个 .tmp 被两边同时写会写出半个 JSON。
    """
    try:
        if items is None:
            with _LOCK:
                items = list(_PENDING)
        with _IO_LOCK:
            path = _pending_path()
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"保存待发通知队列失败（不影响发送）: {e}")


def _normalize_pending_item(item) -> Optional[dict]:
    """把落盘的条目对齐成内部结构：缺字段的补默认值，类型不对的纠正。

    以前只校验 event/at，_compose 里直接 `it["title"]` 取键。文件里只要有一条缺字段
    的旧条目（换过版本写下的队列、手改过、写到一半断电），整个 `_flush_due()` 就会抛
    KeyError 中断——而这一批条目此时已经从队列里摘掉了，于是一整批通知（包括格式完全
    正常的那几条）一起静默消失，只有日志里一行异常。
    """
    if not isinstance(item, dict):
        return None
    event = str(item.get("event") or "").strip()
    if event not in NOTIFY_EVENT_VALUES:
        return None
    try:
        at = float(item.get("at") or 0)
    except (TypeError, ValueError):
        return None
    if at <= 0:
        return None
    title = str(item.get("title") or "").strip() or NOTIFY_EVENT_LABELS.get(event, event)
    fields = item.get("fields")
    if isinstance(fields, dict):
        fields = {str(k): str(v) for k, v in fields.items() if v is not None}
    else:
        fields = {}
    blocks = item.get("blocks")
    if isinstance(blocks, list):
        blocks = [str(x) for x in blocks if str(x).strip()][:40]
    else:
        blocks = []
    level = str(item.get("level") or "info")
    if level not in ("info", "warn", "error"):
        level = "info"
    try:
        attempt = max(0, int(item.get("attempt") or 0))
    except (TypeError, ValueError):
        attempt = 0
    retry_at = item.get("retry_at")
    if retry_at is not None:
        try:
            retry_at = float(retry_at or 0)
        except (TypeError, ValueError):
            retry_at = None
    out = dict(item)
    out.update({
        "event": event,
        "title": title,
        "fields": fields,
        "blocks": blocks,
        "level": level,
        "at": at,
        "attempt": attempt,
        "retry_at": retry_at,
        "single": bool(item.get("single")),
        "dedup_key": str(item.get("dedup_key") or ""),
        "dedup_at": 0.0,
    })
    try:
        out["dedup_at"] = float(item.get("dedup_at") or 0)
    except (TypeError, ValueError):
        out["dedup_at"] = 0.0
    return out


def _load_pending() -> List[dict]:
    """启动时读回上次没发完的队列，丢掉太旧的与结构不对的条目。"""
    path = _pending_path()
    if not path.exists():
        return []
    try:
        rows = json.loads(path.read_text(encoding="utf-8")) or []
    except Exception as e:  # noqa: BLE001
        logger.debug(f"读取待发通知队列失败（忽略）: {e}")
        return []
    now = time.time()
    keep = []
    for item in rows if isinstance(rows, list) else []:
        row = _normalize_pending_item(item)
        if row is None:
            continue
        if now - float(row["at"]) > PENDING_MAX_AGE:
            continue
        keep.append(row)
    return keep[:500]


# --------------------------------------------------------------- 消息对象
#: Telegram sendMessage 的正文上限是 4096，而且按 UTF-16 码元算：
#: emoji / 生僻字占 2 个码元，按 Python 字符数算会超限。留一点余量取 4000。
TELEGRAM_TEXT_LIMIT = 4000


def _utf16_len(text: str) -> int:
    """按 Telegram 的口径数长度（UTF-16 码元），不要用 len()。"""
    return len(str(text or "").encode("utf-16-le")) // 2


def _html_escape(text: str) -> str:
    return (
        str(text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


@dataclass
class NotifyMessage:
    """一条待发通知：标题 + 键值字段 + 段落列表。

    同一个对象给所有渠道用，各渠道按自己的能力取 text / markdown / telegram_html，
    不做「每个渠道一套模板」——刷流的文案结构很稳定，多套模板只会多几处不一致。
    """

    event: str
    title: str
    fields: Dict[str, str] = field(default_factory=dict)
    blocks: List[str] = field(default_factory=list)
    level: str = "info"
    at: float = 0.0

    @property
    def time_text(self) -> str:
        moment = datetime.fromtimestamp(self.at or time.time())
        return moment.strftime("%Y-%m-%d %H:%M:%S")

    @property
    def text(self) -> str:
        lines = [self.title]
        for key, value in (self.fields or {}).items():
            if value in (None, ""):
                continue
            lines.append(f"{key}：{value}")
        for block in self.blocks or []:
            lines.append(f"· {block}")
        lines.append(self.time_text)
        return "\n".join(lines)

    @property
    def markdown(self) -> str:
        lines = [f"**{self.title}**"]
        for key, value in (self.fields or {}).items():
            if value in (None, ""):
                continue
            lines.append(f"- {key}：{value}")
        if self.blocks:
            lines.append("")
            for block in self.blocks or []:
                lines.append(f"- {block}")
        lines.append("")
        lines.append(f"<font color=\"comment\">{self.time_text}</font>")
        return "\n".join(lines)

    def _telegram_html_raw(self) -> str:
        lines = [f"<b>{_html_escape(self.title)}</b>"]
        for key, value in (self.fields or {}).items():
            if value in (None, ""):
                continue
            lines.append(f"{_html_escape(key)}：{_html_escape(value)}")
        if self.blocks:
            lines.append("")
            for block in self.blocks or []:
                lines.append(f"· {_html_escape(block)}")
        lines.append("")
        lines.append(f"<i>{self.time_text}</i>")
        return "\n".join(lines)

    @property
    def telegram_html(self) -> str:
        html = self._telegram_html_raw()
        if _utf16_len(html) <= TELEGRAM_TEXT_LIMIT:
            return html
        # 超长（合并了几十条事件、或日报明细很长）要截断，但不能像以前那样直接 html[:4000]：
        # 1) Telegram 的 4096 是按 UTF-16 单元算的，emoji / 生僻字占 2 个，按字符切会超限；
        # 2) 切在 `&amp;` 中间、或把 `<b>` 切开，parse_mode=HTML 会整条回 400
        #    can't parse entities / unsupported start tag —— 一条都发不出去，比截断更糟。
        kept: List[str] = []
        used = 0
        budget = TELEGRAM_TEXT_LIMIT - 16          # 给省略号和补的收尾标签留余量
        for ch in html:
            width = 2 if ord(ch) > 0xFFFF else 1
            if used + width > budget:
                break
            kept.append(ch)
            used += width
        cut = "".join(kept)
        amp = cut.rfind("&")                        # 半个 HTML 实体：退到 & 之前
        if amp != -1 and ";" not in cut[amp:]:
            cut = cut[:amp]
        lt = cut.rfind("<")                         # 半个标签：退到 < 之前
        if lt != -1 and ">" not in cut[lt:]:
            cut = cut[:lt]
        for tag in ("b", "i"):                      # 补上被截掉的收尾标签
            if cut.count(f"<{tag}>") > cut.count(f"</{tag}>"):
                cut += f"</{tag}>"
        return cut + "…"


# --------------------------------------------------------------- 配置与缓存
def invalidate_config_cache() -> None:
    """保存配置后调用：让下一次发送立刻按新配置走，不用等缓存过期。"""
    with _LOCK:
        _CFG_CACHE["at"] = 0.0


def _config() -> Tuple[Optional[NotifyConfig], Optional[dict]]:
    """读 [notify] 段与全局代理，缓存 10 秒。

    删种一轮可能触发几十次事件，每次都完整解析一遍 config.toml 太浪费，
    但缓存又不能太久——用户在页面上关掉通知后，应该几秒内就真的不发。
    """
    now = time.time()
    with _LOCK:
        if _CFG_CACHE["cfg"] is not None and now - float(_CFG_CACHE["at"] or 0) < 10:
            return _CFG_CACHE["cfg"], _CFG_CACHE["proxy"]  # type: ignore[return-value]
    notify_cfg: Optional[NotifyConfig]
    proxy: Optional[dict]
    try:
        from config.config import PTBrushConfig

        cfg = PTBrushConfig()
        notify_cfg = cfg.notify or NotifyConfig()
        proxy = channels.proxy_map(cfg.proxy)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取通知配置失败（本轮不发通知）: {e}")
        return None, None
    with _LOCK:
        _CFG_CACHE.update({"at": now, "cfg": notify_cfg, "proxy": proxy})
    return notify_cfg, proxy


# --------------------------------------------------------------- 发送历史
def _load_history() -> List[dict]:
    global _HISTORY
    with _LOCK:
        if _HISTORY is not None:
            return _HISTORY
    rows: List[dict] = []
    path = _history_path()
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                rows = [x for x in data if isinstance(x, dict)][:HISTORY_LIMIT]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取通知发送历史失败（按空处理）: {e}")
    with _LOCK:
        _HISTORY = rows
    return rows


def _save_history(rows: List[dict]) -> None:
    path = _history_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _IO_LOCK:
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(rows[:HISTORY_LIMIT], ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"写入通知发送历史失败: {e}")


def _save_history_locked(rows: List[dict]) -> None:
    """已经是「内存里最新那份」时落盘：调用方必须持有 _LOCK。

    持锁写是为了防止两个线程把各自的旧快照写回去：以前 _record 先在锁外读一份 rows、
    锁外再写文件，页面上点「测试」与 worker 发送同时发生时会丢一条历史。
    """
    _save_history(rows)


def _merge_key_of(msg: NotifyMessage) -> str:
    """同一条通知的「身份」：同一 msg 被补发多次时共用一个历史行。

    用 event + at（入队时刻）+ title 生成：补发是拿同一个 NotifyMessage 重发，
    三个值都不变；不同事件、不同标题、不同时刻都必然不同，不会误合并。
    """
    return "%s|%.3f|%s" % (str(msg.event or ""), float(msg.at or 0), str(msg.title or ""))


def _record(msg: NotifyMessage, results: List[dict], skipped: str = "", merge_key: str = "") -> None:
    """落一条发送历史。

    merge_key 非空且已有同一行的记录时**原地更新**那一行（时间 / 结果 / 尝试次数），
    而不是再插一条：否则「先失败记 ✗、补发成功记 ✓」会在页面上留下同一事件的两行，
    用户会以为真的发了两条。首次失败到补发成功之间只有一行，最终状态就是那一行。
    """
    global _HISTORY
    _load_history()  # 首次调用要先把磁盘上的历史读进内存，后面都基于内存那份改
    item = {
        "time": msg.time_text,
        "event": msg.event,
        "event_label": NOTIFY_EVENT_LABELS.get(msg.event, msg.event),
        "title": msg.title,
        "level": msg.level,
        # 正文也要落历史：只存标题的话，「每日汇总 / 站点异常」这类靠字段说话的
        # 消息，事后在页面上只能看到一句标题，核对不了当时到底报了什么数字。
        "fields": {str(k): str(v) for k, v in (msg.fields or {}).items() if v not in (None, "")},
        "blocks": [str(x) for x in (msg.blocks or [])][:20],
        "channels": results,
    }
    if skipped:
        item["skipped"] = skipped
    if merge_key:
        item["merge_key"] = merge_key
    with _LOCK:
        # 一律基于「此刻内存里的最新列表」插入，不能拿锁外读到的旧快照覆盖
        rows = list(_HISTORY or [])
        if merge_key:
            for idx, old in enumerate(rows):
                if old.get("merge_key") != merge_key:
                    continue
                merged = dict(old)
                merged["time"] = item["time"]
                merged["channels"] = results
                # 记录一共发了几轮（首轮 1，每补发一次 +1），页面上标「第 N 轮」
                merged["attempts"] = int(old.get("attempts") or 1) + 1
                if skipped:
                    merged["skipped"] = skipped
                else:
                    merged.pop("skipped", None)
                rows[idx] = merged
                _HISTORY = rows[:HISTORY_LIMIT]
                _save_history_locked(list(_HISTORY))
                return
        item["attempts"] = 1
        _HISTORY = ([item] + rows)[:HISTORY_LIMIT]
        _save_history_locked(list(_HISTORY))


def history(limit: int = 50) -> List[dict]:
    rows = _load_history()
    return list(rows[: max(1, min(int(limit or 50), HISTORY_LIMIT))])


def clear_history() -> None:
    global _HISTORY
    with _LOCK:
        _HISTORY = []
    _save_history([])


def status() -> dict:
    now = time.time()
    with _LOCK:
        sent_last_hour = len([t for t in _SENT_AT if now - t < _SENT_WINDOW])
        pending = len(_PENDING)
        worker_alive = bool(_WORKER and _WORKER.is_alive())
    return {"pending": pending, "sent_last_hour": sent_last_hour, "worker": worker_alive}


# --------------------------------------------------------------- 入队
def notify_event(
    event: str,
    title: str,
    fields: Optional[Dict[str, str]] = None,
    blocks: Optional[List[str]] = None,
    level: str = "info",
    dedup_key: str = "",
    dedup_seconds: float = 0,
    single: bool = False,
) -> bool:
    """业务侧唯一入口：塞一条事件进队列，返回是否真的入队（便于调试与埋点自检）。

    dedup_key + dedup_seconds 用来压重复提醒（例如同一站点 6 小时内只报一次抓取失败）；
    合并窗口解决「一轮里几十条同类事件」，去重解决「同一个毛病每 5 分钟报一次」。
    single=True 表示这条不许和其它同类事件合并成「（N 条）」——每日汇总一个站点一条，
    合并就把各站的数字搅在一起了。
    """
    if event not in NOTIFY_EVENT_VALUES:
        return False
    cfg, _ = _config()
    if cfg is None or not cfg.enabled:
        return False
    targets = [c for c in (cfg.channels or []) if c.enabled and c.accepts(event)]
    if not targets:
        return False

    # 去重只「查」不「记」：静默时段里被跳过的事件，不该把去重窗口也吃掉，
    # 否则静默结束、问题还在，却再也不会提醒。确认真的要入队时才落去重。
    dedup_on = bool(dedup_key and dedup_seconds > 0)
    if dedup_on:
        now0 = time.time()
        with _LOCK:
            hit = _DEDUP.get(dedup_key)
            # hit = (记录时刻, 到期时刻)：只看到期时刻，窗口内才算重复
            if hit and now0 < float(hit[1]):
                return False

    if cfg.quiet_now():
        _record(
            NotifyMessage(event=event, title=title, fields=dict(fields or {}),
                          blocks=list(blocks or []), level=level, at=time.time()),
            [],
            skipped="静默时段内，未发送",
        )
        return False

    if dedup_on:
        stamp = time.time()
        with _LOCK:
            _DEDUP[dedup_key] = (stamp, stamp + float(dedup_seconds))
            # 只清「自己已经过期」的键：别拿本次调用的窗口去衡量别的键，
            # 否则一条 6 小时的去重会被后面某条 10 分钟的事件顺手清掉，重复提醒又冒出来。
            for key in [k for k, v in _DEDUP.items() if float(v[1]) <= stamp]:
                _DEDUP.pop(key, None)
        _save_state()
    else:
        stamp = 0.0

    item = {
        "event": event,
        "title": str(title or ""),
        "fields": {str(k): str(v) for k, v in (fields or {}).items() if v is not None},
        "blocks": [str(x) for x in (blocks or []) if str(x).strip()][:40],
        "level": level if level in ("info", "warn", "error") else "info",
        "at": time.time(),
        # 去重键跟着条目走：真的发出去了才保留，被上限/静默/渠道失败挡掉时要还回去
        "dedup_key": dedup_key if dedup_on else "",
        # 记下这次写进 _DEDUP 的时间戳：还键时对比一下，别误清新占了这个键的条目
        "dedup_at": stamp if dedup_on else 0.0,
        "single": bool(single),
    }
    with _LOCK:
        _PENDING.append(item)
        # 兜底：异常情况下队列堆太多，丢掉最旧的，避免内存和延迟无限增长
        dropped: List[dict] = []
        if len(_PENDING) > 500:
            dropped = _PENDING[: len(_PENDING) - 500]
            del _PENDING[: len(_PENDING) - 500]
    if dropped:
        # 被挤掉的条目不会再发，去重键得还回去，不然它占着 6 小时窗口
        _clear_dedup(dropped)
        logger.warning(f"待发通知队列超过 500 条，丢弃最旧 {len(dropped)} 条")
    # 不传快照：落盘函数自己按当前队列写，避免和「出队发送」线程互相覆盖
    _save_pending()
    _ensure_worker()
    return True


def _clear_dedup(items: List[dict]) -> None:
    """把条目的去重键还回去：没真发出去的事件，不该占着 6 小时的去重窗口。

    只清「本进程记录的那次」——条目里带着入队时写进 _DEDUP 的时间戳（dedup_at），
    对不上说明这个键已经被后来新的一条重新占了，替它清掉就等于把新的窗口提前放开。
    """
    popped = False
    with _LOCK:
        for it in items:
            key = str(it.get("dedup_key") or "")
            if not key:
                continue
            hit = _DEDUP.get(key)
            if hit is None:
                continue
            try:
                stamp = float(it.get("dedup_at") or 0)
            except (TypeError, ValueError):
                stamp = 0.0
            if stamp and abs(float(hit[0]) - stamp) > 1e-6:
                continue
            _DEDUP.pop(key, None)
            popped = True
    if popped:
        _save_state()


def _ensure_worker() -> None:
    global _WORKER
    with _LOCK:
        if _WORKER and _WORKER.is_alive():
            return
        # 兜底：模块导入时没恢复成功（比如当时的 data 目录还没挂好），这里再补一次。
        # 必须在队列为空时才补，否则会和调用方刚入队的事件重复落盘。
        if not _PENDING:
            restored = _load_pending()
            if restored:
                _PENDING.extend(restored)
                logger.info(f"恢复待发通知 {len(restored)} 条（上次进程退出时还在合并窗口里）")
        _WORKER = threading.Thread(target=_loop, name="ptbrush-notify", daemon=True)
        _WORKER.start()


def _restore_at_import() -> None:
    """进程启动、任何事件入队之前，先把上次没发完的队列读回内存。

    否则「启动通知」这类启动阶段立刻入队的事件会先把空队列写回磁盘，
    把上次遗留的待发事件覆盖掉——重启前攒下的消息就永久丢了。
    """
    try:
        rows = _load_pending()
    except Exception:  # noqa: BLE001
        rows = []
    # 去重表与每小时计数同样要在任何事件入队前读回来：
    # 否则热更重启后被 6 小时去重压着的事件会立刻再推一遍。
    try:
        _load_state()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"恢复通知状态失败（按空表继续）：{e}")
    uniq = []
    if rows:
        seen = set()
        for item in rows:
            key = (item.get("event"), item.get("title"), round(float(item.get("at") or 0), 3))
            if key in seen:
                continue
            seen.add(key)
            uniq.append(item)
        with _LOCK:
            _PENDING[:0] = uniq
        logger.info(f"恢复待发通知 {len(uniq)} 条（上次进程退出时还在合并窗口里）")
    # 关键：worker 平时是「有事件入队」时才拉起的，启动阶段只恢复队列不会触发它。
    # 不在这里拉起来，恢复出来的事件会一直躺在队列里，直到下一条新事件才被带出去
    # （运气差就等到过期被清掉，等于丢消息）。
    # 也不能只在「恢复了队列」时才拉：队列空时 worker 不起，挂机期间攒下的合并窗口
    # 事件同样要等下一颗新事件才有人处理，状态栏还会一直显示「队列没在跑」。
    _ensure_worker()


# 注意：_restore_at_import() 的调用点放在文件末尾（_loop / _flush_due 定义之后），
# 它现在会顺手拉起 worker 线程，不能在这里调用。


# --------------------------------------------------------------- 调度
def _loop() -> None:
    while True:
        try:
            time.sleep(1)
            _flush_due()
        except Exception:  # noqa: BLE001
            logger.exception("通知队列处理异常（1 秒后重试）")
            time.sleep(1)


def _save_inflight(queue_snapshot: List[dict], rows: List[dict]) -> None:
    """把「正在发送的这一批」也写进队列文件：at-least-once 兜底。

    出队 → 发送 → 记录历史之间，这批条目只活在内存里。启动后马上被 docker restart
    掐掉、或者断电，它们既不在内存队列里、也不在文件里，等于凭空消失（以前就是这样）。
    所以发送前先按「60 秒后补发」的形态写一份，每处理完一组就把它从这份里摘掉重写：
    真在发送中途挂掉，重启后读回来的就是还没发完的那几组（极端情况下会重发一条）。
    """
    _save_pending(list(queue_snapshot) + list(rows))


def _flush_due() -> None:
    cfg, proxy = _config()
    if cfg is None:
        return
    window = max(0, int(cfg.merge_window_minutes or 0)) * 60
    now = time.time()
    due: List[dict] = []
    with _LOCK:
        keep: List[dict] = []
        for item in _PENDING:
            # 补发条目按 retry_at 单独排队：at 是事发时间（消息里要用它显示），
            # 不能再拿合并窗口去算，否则「1 分钟后补发」会被 5 分钟窗口再加一层延迟
            retry_at = item.get("retry_at")
            if retry_at is not None:
                try:
                    ready = now >= float(retry_at or 0)
                except (TypeError, ValueError):
                    ready = True
            else:
                limit = window if item["event"] in MERGE_WINDOW_EVENTS else 0
                ready = now - float(item["at"] or 0) >= limit
            if ready:
                due.append(item)
            else:
                keep.append(item)
        _PENDING[:] = keep
        queue_snapshot = list(_PENDING)
    if not due:
        return
    # 出队即落盘：这行之后别的线程可能又入队一条，写旧快照会把它抹掉
    _save_pending(queue_snapshot)

    # 正在发送的这一批带上临时 token，做「崩溃也能补发」的兜底落盘
    # 补发节奏被清空（RETRY_DELAYS=()，等于关掉补发）时也要有个落点，不能在这步炸掉
    retry_hint = float(RETRY_DELAYS[0]) if RETRY_DELAYS else 60.0
    inflight: Dict[int, dict] = {}
    for token, item in enumerate(due, 1):
        item["_inflight"] = token
        row = {k: v for k, v in item.items() if k != "_inflight"}
        row["retry_at"] = now + retry_hint
        inflight[token] = row
    _save_inflight(queue_snapshot, list(inflight.values()))

    def _finish(items_done: List[dict]) -> None:
        """这一组已经有结论（发出/丢弃/重新入队）了：把它从「正在发送」里摘掉重写。"""
        for it in items_done:
            try:
                inflight.pop(int(it.get("_inflight") or 0), None)
            except (TypeError, ValueError):
                continue
        with _LOCK:
            snapshot = list(_PENDING)
        _save_inflight(snapshot, list(inflight.values()))

    # 分组：默认同一事件合并成一条；打了 single 的条目各自成组。
    # 每日汇总就是「一站点一条」，合并成「每日汇总（12 条）」会把各站的数字混在一起。
    grouped: List[Tuple[str, List[dict]]] = []
    for item in due:
        if item.get("single"):
            grouped.append((item["event"], [item]))
            continue
        for _ev, bucket in grouped:
            if _ev == item["event"] and not bucket[0].get("single"):
                bucket.append(item)
                break
        else:
            grouped.append((item["event"], [item]))

    # 总开关是在入队之后被关掉的：这些事件不能再发出去，否则「关掉通知还会收到消息」
    if not cfg.enabled:
        total = sum(len(v) for _e, v in grouped)
        _record(
            NotifyMessage(event=grouped[0][0], title=f"通知已关闭，丢弃 {total} 条待发事件",
                          at=time.time()),
            [],
            skipped="通知总开关已关闭，未发送",
        )
        _clear_dedup(due)
        _finish(due)
        return

    # 入队时不在静默、出队时已经进入静默：这条也不能发（否则静默时段照样响）
    if cfg.quiet_now():
        for event, items in grouped:
            try:
                title = _compose(event, items).title
            except Exception:  # noqa: BLE001
                title = NOTIFY_EVENT_LABELS.get(event, event)
            _record(
                NotifyMessage(
                    event=event,
                    title=title,
                    fields={"条数": f"{len(items)} 条"},
                    level="info",
                    at=float(items[-1].get("at") or time.time()),
                ),
                [],
                skipped="静默时段内，未发送",
            )
        _clear_dedup(due)
        _finish(due)
        return

    for event, items in grouped:
        # 单组出错不能拖累同批的其它组：以前 _compose 抛一次异常，剩下的组就永远
        # 发不出去了（它们已经从队列里摘掉），而日志里只有一行「队列处理异常」。
        try:
            msg = _compose(event, items)
        except Exception as e:  # noqa: BLE001
            logger.exception(f"拼装通知失败，丢弃 {len(items)} 条（{event}）")
            _record(
                NotifyMessage(
                    event=event,
                    title=f"通知拼装失败，{len(items)} 条未发送",
                    fields={"原因": f"{type(e).__name__}: {e}"[:200]},
                    level="error",
                    at=time.time(),
                ),
                [],
                skipped="消息拼装失败，未发送",
            )
            _finish(items)
            continue
        try:
            sent, retryable = _dispatch(cfg, proxy, msg)
        except Exception:  # noqa: BLE001
            logger.exception(f"分发通知失败（{event}）")
            # 分发本身炸了（DNS、代理库、拼包）也当「渠道暂时不行」，给补发机会
            sent, retryable = False, True
        if sent:
            _finish(items)
            continue
        delay = _retry_delay(items) if retryable else None
        if delay is None:
            # 被每小时上限挡掉、没有渠道订阅、或者补发次数用尽：把去重键还回去，
            # 否则下一次真的出问题时会因为「6 小时内报过」而不吭声
            _clear_dedup(items)
            _finish(items)
            continue
        requeued = []
        for it in items:
            it = dict(it)
            it.pop("_inflight", None)
            it["attempt"] = int(it.get("attempt") or 0) + 1
            it["retry_at"] = time.time() + delay
            requeued.append(it)
        with _LOCK:
            _PENDING.extend(requeued)
        _finish(items)
        logger.warning(
            f"通知没发出去，{int(delay)} 秒后补发（本条第 {requeued[0]['attempt']} 次重试，"
            f"共 {len(RETRY_DELAYS)} 次机会）：{msg.title}")


def _retry_delay(items: List[dict]) -> Optional[float]:
    """这次失败后还要不要再补发：返回等待秒数，None 表示次数用尽。"""
    used = max(int(it.get("attempt") or 0) for it in items) if items else 0
    if used >= len(RETRY_DELAYS):
        return None
    return float(RETRY_DELAYS[used])


def _compose(event: str, items: List[dict]) -> NotifyMessage:
    """把同一事件的若干条合并成一条消息。

    只有一条时保持业务侧的原始文案；多条时标题改成「事件名（N 条）」，
    正文列前 12 条，其余折成「另有 N 条」，避免一条消息几百行。
    """
    items = sorted(items, key=lambda x: float(x.get("at") or 0))
    if len(items) == 1:
        it = items[0]
        return NotifyMessage(
            event=event,
            title=it["title"],
            fields=it["fields"],
            blocks=it["blocks"],
            level=it["level"],
            at=float(it["at"]),
        )
    label = NOTIFY_EVENT_LABELS.get(event, event)
    first, last = items[0], items[-1]
    blocks = []
    for it in items[:12]:
        extra = it["blocks"][0] if it["blocks"] else ""
        blocks.append(f"{it['title']}｜{extra}" if extra else it["title"])
    if len(items) > 12:
        blocks.append(f"…另有 {len(items) - 12} 条，详见「日志」页")
    level = "warn" if any(x["level"] in ("warn", "error") for x in items) else "info"
    return NotifyMessage(
        event=event,
        title=f"{label}（{len(items)} 条）",
        fields={"时间范围": f"{datetime.fromtimestamp(float(first['at'])).strftime('%H:%M')}"
                          f" ~ {datetime.fromtimestamp(float(last['at'])).strftime('%H:%M')}"},
        blocks=blocks,
        level=level,
        at=float(last["at"]),
    )


def _rate_limited(cfg: NotifyConfig) -> bool:
    """只做判断，不占额度：额度要等「真的发出去」才记，否则渠道坏了会把一小时的名额白烧掉。"""
    limit = int(cfg.max_per_hour or 0)
    now = time.time()
    with _LOCK:
        # 不论有没有设上限都要顺手清一遍：max_per_hour=0（不限制）时以前直接 return，
        # _SENT_AT 只增不减，长期跑下来就是个一直涨的表。
        _SENT_AT[:] = [t for t in _SENT_AT if now - t < _SENT_WINDOW]
        if limit <= 0:
            return False
        return len(_SENT_AT) >= limit


def _count_sent() -> None:
    """发出去一条才记一次，用于每小时上限。"""
    with _LOCK:
        _SENT_AT.append(time.time())
    _save_state()


def _dispatch(cfg: NotifyConfig, proxy: Optional[dict], msg: NotifyMessage) -> Tuple[bool, bool]:
    """发给所有订阅该事件的渠道。

    返回 (是否至少有一条真的发出去了, 是否值得过一会儿补发)：
    第二个值只在「确实该发、但所有渠道都失败」时为真。被每小时上限挡掉、
    或者订阅已经取消，都不该补发——补发只会白白再撞一次上限、再刷一条历史。
    """
    targets = [c for c in (cfg.channels or []) if c.enabled and c.accepts(msg.event)]
    if not targets:
        # 订阅在出队前被取消：不报错，但也算没发出去（调用方会把去重键还回去）
        return False, False
    if _rate_limited(cfg):
        # 每小时上限是防「刷流加种 / 删种」这类高频事件刷屏的。
        # 站点故障与后台任务异常本身有去重（6 小时 / 1 小时），量很有限，
        # 每日汇总又是一天一次、一个站点一条的固定条数，都不该被商用量挤掉——
        # 真出问题时反而最需要它，而汇总被压掉就是「有的站每天都没有」。
        if msg.event not in RATE_LIMIT_BYPASS:
            logger.warning(
                f"通知已达每小时上限 {cfg.max_per_hour} 条，本条丢弃：{msg.title}"
                f"（可在顶部「系统」菜单 → 通知页里调大上限）"
            )
            _record(msg, [], skipped=f"超过每小时上限 {cfg.max_per_hour} 条，未发送",
                    merge_key=_merge_key_of(msg))
            return False, False
        logger.warning(
            f"通知已达每小时上限 {cfg.max_per_hour} 条，但属于必送提醒（故障 / 每日汇总），照发：{msg.title}")

    results: List[dict] = []
    for channel in targets:
        ok, detail = _send_with_retry(channel, proxy, msg)
        results.append({
            "name": channel.name or channel.type,
            "type": channel.type,
            "ok": bool(ok),
            "detail": detail,
        })
    sent = [r for r in results if r["ok"]]
    logger.info(
        f"通知已处理：{msg.title} → "
        + "、".join(f"{r['name']}{'✓' if r['ok'] else '✗'}" for r in results)
    )
    _record(msg, results, merge_key=_merge_key_of(msg))
    if sent:
        _count_sent()
    if not sent and results:
        logger.warning("这条通知没有任何渠道发送成功，检查渠道参数或网络（本条不占每小时额度）")
    return bool(sent), (not sent and bool(results))


def _send_with_retry(channel: NotifyChannelConfig, proxy: Optional[dict], msg: NotifyMessage) -> Tuple[bool, str]:
    """失败重试 2 次（间隔 3s / 6s）：平台偶发抖动很常见，但也没必要无限重试。"""
    detail = ""
    for attempt in range(3):
        ok, detail = channels.send(channel.type, channel.params or {}, msg, proxy)
        if ok:
            return True, detail
        if attempt < 2:
            time.sleep(3 * (attempt + 1))
    return False, detail


# --------------------------------------------------------------- 测试与样例
def _sample_message(event: str = "test", title: str = "") -> NotifyMessage:
    label = NOTIFY_EVENT_LABELS.get(event, event)
    return NotifyMessage(
        event=event if event in NOTIFY_EVENT_VALUES else "system",
        title=title or f"PTBrush 测试通知（{label}）",
        fields={"来源": "通知页 → 渠道测试", "说明": "能收到这条，说明渠道参数可用"},
        blocks=["这是一条测试消息，不会影响刷流任务", "真实通知会带上站点、种子数、删种原因等字段"],
        level="info",
        at=time.time(),
    )


def send_test(channel: NotifyChannelConfig) -> dict:
    """页面上「测试」按钮：用提交上来的渠道参数立即发一条，不落盘、不进队列。"""
    cfg, proxy = _config()
    msg = _sample_message(title=f"PTBrush 测试通知（{channel.name or channel.type}）")
    ok, detail = channels.send(channel.type, channel.params or {}, msg, proxy)
    _record(msg, [{"name": channel.name or channel.type, "type": channel.type, "ok": ok, "detail": detail}])
    return {"ok": ok, "detail": detail, "message": ("发送成功，" + detail) if ok else f"发送失败：{detail}"}


def send_sample(event: str = "delete") -> dict:
    """用当前已启用的渠道试发一条该事件的样例，方便在页面上看真实排版。"""
    cfg, proxy = _config()
    if cfg is None or not cfg.enabled:
        return {"ok": False, "message": "通知总开关没打开"}
    targets = [c for c in (cfg.channels or []) if c.enabled and c.accepts(event)]
    if not targets:
        return {"ok": False, "message": "没有渠道订阅这个事件"}
    msg = _sample_message(event=event)
    results = []
    for channel in targets:
        ok, detail = channels.send(channel.type, channel.params or {}, msg, proxy)
        results.append({"name": channel.name or channel.type, "type": channel.type, "ok": ok, "detail": detail})
    _record(msg, results)
    ok_any = any(r["ok"] for r in results)
    return {
        "ok": ok_any,
        "results": results,
        "message": "已发送" if ok_any else "全部渠道发送失败",
    }

# 进程启动就把上次没发完的队列接回来，并把 worker 拉起来（两者必须一起做）
_restore_at_import()
