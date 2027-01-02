#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""把 qB 里手工加进来的种子补成「软件认识的种子」。

背景：软件按 infohash 查 SeedMeta 认种子。手工往 ptbrush 分类里拖种子的，
数据库里没有这一行，名字里也没有 __meta 后缀，于是整颗种子被跳过——
不统计、不删种、不占下载位。本模块负责把它们补齐：

1. 从 qB 导出这颗种子的 .torrent，读 comment 里的详情页 URL
   （PT 站的 comment 基本都是 https://站点/details.php?id=12345），
   直接拿到 站点 + 种子 ID —— 最可靠，不靠猜；
2. comment 里没有可用 URL 时，用 tracker 域名匹配已配置站点，
   再按种子名到站内搜索页找 ID（置信度低一些，只在名字完全一致时才认）；
3. 拿到 站点+ID 后复用站点适配器的详情页解析（nexusphp._detail_status），
   补出促销类型、免费截止时间、H&R、体积、做种数；
4. 写 SeedMeta（按 hash 关联，永久生效）+ 顺带更新候选池 Torrent 表里的
   促销/免费期/H&R，让删种规则和当日流量统计都能正常读到它。

只读预演（apply=False）不写任何东西，界面「同步」按钮先跑它看结果。
"""
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from loguru import logger

from config.config import PTBrushConfig, site_domain_of
from db import SeedMeta, Torrent as TorrentDB, SyncTry, hash_key
from ptsite import TorrentFetch

# comment / 页面里出现的 URL；中文标点、括号、引号都当边界
URL_RE = re.compile(r"https?://[^\s<>\"'）)\]】,，；;]+", re.I)
# 详情页 / 下载页里的种子 ID：details.php?id=1、download.php?id=1、?torrent_id=1
TID_RE = re.compile(r"[?&](?:id|torrent_id|tid|torrentid)=(\d+)", re.I)
# PeerGo 这类 React 站：/torrents/12345
TID_PATH_RE = re.compile(r"/torrents?/(\d{1,12})(?:[/?#]|$)", re.I)

# 单次同步最多处理多少颗未识别的种子（每颗要导一次 qB 文件 + 可能一次详情页请求）
MAX_ITEMS = 200
# 详情页解析不出来时给的兜底免费期：按「非免费」处理，别让「免费到期」规则误删
UNKNOWN_FREE_DAYS = 365
# 免费种但解析不出截止时间时给的天数（与适配器默认值保持一致）
DEFAULT_FREE_DAYS = 7


# --------------------------------------------------------------- bencode
def _bdecode_str(data: bytes, i: int) -> Tuple[str, int]:
    j = data.index(b":", i)
    length = int(data[i:j])
    start = j + 1
    return data[start:start + length].decode("utf-8", "replace"), start + length


def _bdecode_skip(data: bytes, i: int) -> int:
    """跳过一个 bencode 值（info 段动辄几 MiB，没必要解出来）。"""
    c = data[i:i + 1]
    if c == b"i":
        return data.index(b"e", i) + 1
    if c in (b"l", b"d"):
        i += 1
        while True:
            # 必须显式判越界：data[i:i+1] 取到头之后是 b""，而 b"" != b"e" 恒真，
            # 截断的 .torrent（导出中断、种子损坏）会在这里死循环，把整个同步任务
            # 连同调度线程一起挂住，只能重启容器才恢复。抛出去由调用方按解析失败处理。
            if i >= len(data):
                raise ValueError("bencode 数据被截断（长度 %d）" % len(data))
            if data[i:i + 1] == b"e":
                return i + 1
            if c == b"d":
                i = _bdecode_skip(data, i)  # key
            i = _bdecode_skip(data, i)      # value
    return _bdecode_str(data, i)[1]


def _bdecode_value(data: bytes, i: int) -> Tuple[Any, int]:
    c = data[i:i + 1]
    if c == b"i":
        j = data.index(b"e", i)
        return int(data[i + 1:j]), j + 1
    if c == b"l":
        i += 1
        out = []
        while True:
            if i >= len(data):  # 同上：截断时不能让 while data[i:i+1] != b"e" 空转
                raise ValueError("bencode 列表被截断（长度 %d）" % len(data))
            if data[i:i + 1] == b"e":
                return out, i + 1
            value, i = _bdecode_value(data, i)
            out.append(value)
    if c == b"d":
        i += 1
        out = {}
        while True:
            if i >= len(data):
                raise ValueError("bencode 字典被截断（长度 %d）" % len(data))
            if data[i:i + 1] == b"e":
                return out, i + 1
            key, i = _bdecode_str(data, i)
            value, i = _bdecode_value(data, i)
            out[key] = value
    return _bdecode_str(data, i)


def parse_torrent_meta(content: bytes) -> Dict[str, Any]:
    """只解析 .torrent 的顶层字段（announce / comment / 名称类），info 段整体跳过。"""
    if not content or content[:1] != b"d":
        return {}
    i = 1
    out: Dict[str, Any] = {}
    total = len(content)
    while i < total:
        c = content[i:i + 1]
        if c == b"e":
            break
        try:
            key, i = _bdecode_str(content, i)
        except Exception:  # noqa: BLE001
            break
        try:
            if key == "info":
                i = _bdecode_skip(content, i)
                continue
            value, i = _bdecode_value(content, i)
        except Exception:  # noqa: BLE001
            break
        out[key] = value
    return out


# --------------------------------------------------------------- 站点匹配
def _host_of(url: str) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _norm_host(host: str) -> str:
    h = str(host or "").strip().lower().lstrip(".")
    return h[4:] if h.startswith("www.") else h


def _same_host(a: str, b: str) -> bool:
    """a 与 b 相同，或一方是另一方的子域（pt.x.com / x.com 视为同站）。"""
    if not a or not b:
        return False
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def _rss_hosts_of(options: Dict[str, Any]) -> List[str]:
    """options 里 rss_url / rss_urls 的域名，两种写法都认。

    只认 `rss_url` 时，只配了复数 `rss_urls` 的站点（手写 TOML 常见）域名进不了
    hosts 集合，手工拖进来的种子按 tracker 域名匹配不到它，全被判 unknown_site。
    """
    out: List[str] = []
    single = options.get("rss_url")
    if isinstance(single, str) and single.strip():
        out.append(single.strip())
    multi = options.get("rss_urls")
    if isinstance(multi, str):
        multi = [multi]
    if isinstance(multi, (list, tuple)):
        out.extend(str(u).strip() for u in multi if isinstance(u, str) and str(u).strip())
    return out


def _site_index(cfg) -> List[Dict[str, Any]]:
    rows = []
    for site in cfg.sites or []:
        options = dict(getattr(site, "options", None) or {})
        domain = str(getattr(site, "domain", "") or "") or site_domain_of(getattr(site, "base_url", "") or "")
        hosts = set()
        for url in [getattr(site, "base_url", "") or ""] + _rss_hosts_of(options):
            host = _host_of(url)
            if host:
                hosts.add(_norm_host(host))
        if domain:
            hosts.add(_norm_host(domain))
        rows.append({
            "site": site,
            "domain": domain,
            "name": str(getattr(site, "name", "") or ""),
            "hosts": hosts,
        })
    return rows


def _match_site(host: str, index: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """按域名认站点：完全相等优先，其次取最长（最具体）的子域匹配。

    配置里同时有 x.com 和 pt.x.com 时，pt.x.com 的种子只能算 pt.x.com 那个站。
    原来按配置顺序返回第一个「相等或互为子域」的站点，父域排前面就把子域的种子
    全认到父域上——站点写错，促销、免费期、站点配额、当日流量、删种阈值全都按错
    的那个站判定。
    """
    h = _norm_host(host)
    if not h:
        return None
    for row in index:
        for candidate in row["hosts"]:
            if h == candidate:
                return row
    best: Optional[Dict[str, Any]] = None
    best_len = -1
    for row in index:
        for candidate in row["hosts"]:
            if _same_host(h, candidate) and len(candidate) > best_len:
                best, best_len = row, len(candidate)
    return best


def _tid_of(url: str) -> str:
    m = TID_RE.search(url or "") or TID_PATH_RE.search(url or "")
    return m.group(1) if m else ""


def _urls_in(text: str) -> List[str]:
    return URL_RE.findall(str(text or ""))


def _resolve_site(comment: str, announce_hosts: List[str], index: List[Dict[str, Any]]):
    """从 comment（取种子 ID）和 tracker 域名（定站点）里认出站点。

    返回 (站点行, 种子ID, 来源说明)。

    站点以 **tracker 域名**为主依据：qB 里这颗种子是靠 announce 连的，它属于哪个站由
    tracker 决定。comment 只负责给种子 ID，而且优先用「与 tracker 同一个站」的那条。
    原来 comment 无条件优先，转载来的种子（comment 留着原发站的详情页 URL、tracker
    指向当前站）会被认成原发站，再拿原发站的详情去写当前站这颗种子的映射——站点写错，
    促销、免费期、站点配额、当日流量、删种阈值全跟着错，候选池里原发站同 ID 的那颗
    种子还会被一起改成「已刷」。

    认站顺序：
    1. comment 里属于 tracker 站集合、且带种子 ID 的链接（站点与连接方式互相印证，最准）；
    2. tracker 认得出站、comment 说的却是别的站 → 以 tracker 为准，ID 交给站内搜索；
    3. tracker 认不出（公共 tracker、或域名不在配置里）→ 退回 comment 优先，保持原行为。
    """
    urls = [u for u in _urls_in(comment) if u.lower().startswith("http")]

    tracker_rows: List[Dict[str, Any]] = []
    for host in [h for h in announce_hosts if h]:
        row = _match_site(host, index)
        if row is None or any(row is r for r in tracker_rows):
            continue
        tracker_rows.append(row)

    def _in_tracker(row: Optional[Dict[str, Any]]) -> bool:
        return row is not None and any(row is r for r in tracker_rows)

    for url in urls:
        matched = _match_site(_host_of(url), index)
        if not _in_tracker(matched):
            continue
        tid = _tid_of(url)
        if tid:
            return matched, tid, "comment"

    if tracker_rows:
        for url in urls:
            matched = _match_site(_host_of(url), index)
            if matched is not None and matched is not tracker_rows[0] and _tid_of(url):
                logger.debug(
                    f"comment 指向 {matched['name']}，tracker 指向 {tracker_rows[0]['name']}，"
                    f"按 tracker 认站（转载/原帖链接）：{comment[:80]}"
                )
                break
        return tracker_rows[0], "", "tracker+搜索"

    comment_row = None
    for url in urls:
        matched = _match_site(_host_of(url), index)
        if not matched:
            continue
        if comment_row is None:
            comment_row = matched
        tid = _tid_of(url)
        if tid:
            return matched, tid, "comment"
    if comment_row is not None:
        return comment_row, "", "comment+搜索"
    return None, "", ""


# --------------------------------------------------------------- 详情核对
def _detail_of(fetcher, torrent_id: str, name: str) -> Optional[Dict[str, Any]]:
    """复用站点适配器的详情页解析；不支持详情页的适配器返回 None。"""
    spider = getattr(fetcher, "_spider", None)
    reader = getattr(spider, "_detail_status", None)
    if reader is None:
        return None
    return reader(int(torrent_id), name)


def _norm_name(text: str) -> str:
    """种子名归一：小写、去扩展名、点/下划线/破折号改空格、去标点。

    站内标题是「Marco Polo S02 2160p NF WEB-DL DDP.5.1 DV H.265-CHDWEB」，
    qB 里的文件名是「Marco.Polo.S02.2160p.NF.WEB-DL.DDP.5.1.DV.H.265-CHDWEB」，
    不归一对不上；HDR10+ 这类标记统一去掉加号后也能对上。
    """
    s = str(text or "").lower().strip()
    s = re.sub(r"\.(mkv|mp4|ts|m2ts|avi|iso|rmvb|wmv)$", "", s)
    s = re.sub(r"[._\-]+", " ", s)
    s = re.sub(r"[\[\]()【】（）:：,，/\\|+&%'\"~!?、]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _squash(text: str) -> str:
    """压成纯字母数字再比对：「DDP5.1」与「DDP 5.1」、「H.265」与「H265」视为相同。"""
    s = str(text or "").lower().strip()
    s = re.sub(r"\.(mkv|mp4|ts|m2ts|avi|iso|rmvb|wmv)$", "", s)
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", s)


def _name_relation(a: str, b: str) -> int:
    """2 = 完全相同；1 = 一方是另一方的前缀/包含（够长才算）；0 = 无关。"""
    a, b = _squash(a), _squash(b)
    if not a or not b:
        return 0
    if a == b:
        return 2
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 24 and long_.startswith(short):
        return 1
    if len(short) >= 30 and short in long_:
        return 1
    return 0


def _queries_of(name: str) -> List[str]:
    """搜索词逐级缩短：完整名 → 前 8/6/5/4/3 个词。

    站内搜索对「带 BD / .mkv / 组名」的长查询经常直接回落成「最新发布」列表，
    只有缩短到片名主体才真正匹配，所以按长度一档一档往下试。
    """
    raw = str(name or "").strip()
    out: List[str] = []
    if raw:
        out.append(raw)
    tokens = _norm_name(raw).split()
    for n in (8, 6, 5, 4, 3, 2):
        if len(tokens) >= n:
            query = " ".join(tokens[:n])
            if query and query not in out:
                out.append(query)
    # 别再按 6 条截断：完整名 + 六档缩短一共 7 条，截成 6 条正好把最后一档
    # （前 3 / 前 2 个词）砍掉，而「中文片名 / 别名的长查询被站点回落成最新发布」
    # 恰恰要靠最短那一档才能搜出来，等于把注释里写的那条路堵死了。
    return out[:7]


def _size_close(a: int, b: int) -> bool:
    """体积是否一致：差 2% 或 32 MiB 以内都算同一颗（详情页是四舍五入的字面值）。"""
    if not a or not b:
        return False
    return abs(a - b) <= max(int(a * 0.02), 32 * 1024 * 1024)


def _pick_by_size(fetcher, picks: List[Tuple[int, Dict[str, Any]]],
                  qb_size: int, name: str) -> Tuple[str, Optional[Dict[str, Any]], int, str]:
    """在候选里按体积找出唯一那颗；返回 (id, detail, 核对条数, 说明)。"""
    hits = []
    checks = 0
    for rel, row in picks[:6]:
        tid = str(row.get("id") or "")
        if not tid:
            continue
        checks += 1
        try:
            detail = _detail_of(fetcher, tid, name)
        except Exception:  # noqa: BLE001
            continue
        if not detail:
            continue
        dsize = int(detail.get("size") or 0)
        if qb_size:
            if _size_close(qb_size, dsize):
                hits.append((rel, tid, detail, dsize))
        elif rel == 2:
            hits.append((rel, tid, detail, dsize))

    if not hits:
        return "", None, checks, "候选体积都对不上（可能只选了部分文件，或站内已无此资源）"

    # 名字完全一致（squash 后一字不差、rel==2）是比「体积相近」更强的证据。体积校验的职责
    # 是从模糊命中里挑一条，不能反过来把唯一一条完全同名的候选否掉：H.265 / H265、
    # HDR10+ 这类只差标点的同名种子，以前会因为另有模糊命中体积几乎一样，被判「无法唯一
    # 确定」而白留给「同步 qB 种子」。
    strong = [h for h in hits if h[0] == 2]
    if strong:
        strong.sort(key=lambda x: abs(x[3] - qb_size))
        if len(strong) > 1 and abs(strong[0][3] - strong[1][3]) <= max(strong[0][3] * 0.01, 16 * 1024 * 1024):
            return "", None, checks, "有多条同名同体积的候选，无法唯一确定"
        best = strong[0]
        return best[1], best[2], checks, "搜索 + 体积校验（名字完全一致）"

    if len(hits) > 1:
        hits.sort(key=lambda x: (-x[0], abs(x[3] - qb_size)))
        # 前两条体积几乎一样又都只是模糊匹配：无法唯一确定，宁可不认
        if abs(hits[0][3] - hits[1][3]) <= max(hits[0][3] * 0.01, 16 * 1024 * 1024):
            return "", None, checks, "有多条体积相近的候选，无法唯一确定"
    else:
        hits.sort(key=lambda x: -x[0])
    best = hits[0]
    return best[1], best[2], checks, "搜索 + 体积校验"


def _match_by_search(fetcher, name: str, qb_size: int) -> Tuple[str, Optional[Dict[str, Any]], int, str]:
    """comment 里没有种子 ID 时：站内搜名字 → 用体积交叉校验出唯一一条。

    中文片名在英文站搜出来的标题完全不同（血与冰淇淋三部曲 →
    Blood and Ice Cream Trilogy），这种只能靠体积确认，且候选必须很少；
    候选一多说明搜索词没收敛，宁可漏也不乱认。
    """
    clean = str(name or "").strip()
    if len(clean) < 4:
        return "", None, 0, "名字太短，无法搜索"
    searcher = getattr(fetcher, "search", None)
    if not searcher:
        return "", None, 0, "该站点不支持站内搜索"

    norm_full = _norm_name(clean)
    checks_total = 0
    last_rows = 0
    for query in _queries_of(clean):
        try:
            rows = searcher(query, limit=20) or []
        except Exception as e:  # noqa: BLE001
            logger.warning(f"按名字搜索失败（{query[:40]}）：{e}")
            return "", None, checks_total, f"站内搜索失败：{str(e)[:80]}"
        if not rows:
            continue
        last_rows = max(last_rows, len(rows))
        related = []
        for row in rows:
            rel = _name_relation(norm_full, _norm_name(row.get("name")))
            if rel:
                related.append((rel, row))
        if related:
            picks = related
        elif len(rows) <= 3:
            # 候选只有一两条：多半是中文名/别名搜出的唯一结果，允许体积确认
            picks = [(0, row) for row in rows]
        elif len(query.split()) <= 2:
            # 最后一档兜底：查询只剩片名两个词，可能返回整页同片不同版本，
            # 这时交给体积做唯一性判定（体积差 2% 以内且只有一条才算）
            picks = [(0, row) for row in rows[:6]]
        else:
            # 返回了一整页却没一条名字相关 → 站点把空搜索回落成「最新发布」，缩短查询再试
            continue
        tid, detail, checks, why = _pick_by_size(fetcher, picks, qb_size, clean)
        checks_total += checks
        if tid:
            return tid, detail, checks_total, why
        if related:
            # 名字对得上但体积不合（选了下部分文件），不必再缩短查询
            return "", None, checks_total, why

    if not last_rows:
        return "", None, checks_total, "站内没搜到这个种子（可能已下架或被删）"
    return "", None, checks_total, f"搜到 {last_rows} 条但都对不上，站内可能已无此资源"


def _persist(qb_hash: str, site_name: str, torrent_id: str, name: str,
             free_end: datetime, detail: Optional[Dict[str, Any]]) -> None:
    """写 hash 映射 + 更新候选池里的促销/免费期，让删种与统计都能读到。"""
    detail = detail or {}
    promotion = str(detail.get("promotion") or "none").lower()
    hit_and_run = bool(detail.get("hit_and_run"))
    hr_hours = float(detail.get("hr_hours") or 0)
    size = int(detail.get("size") or 0)
    seeders = int(detail.get("seeders") or 0)
    leechers = int(detail.get("leechers") or 0)

    # 写库统一用 `hash_key`（小写去空白）：seedmeta 的 hash 上有唯一索引，而 SQLite 的
    # 唯一约束按字节比较，大小写不同的同一颗种会各占一行；统一小写后新数据不会再分裂。
    SeedMeta.insert(
        hash=hash_key(qb_hash),
        site=site_name,
        torrent_id=str(torrent_id),
        name=name,
        free_end_time=free_end,
    ).on_conflict_replace().execute()

    try:
        row, _created = TorrentDB.get_or_create(
            site=site_name, torrent_id=str(torrent_id),
            defaults={"name": name, "free_end_time": free_end},
        )
        row.name = name or row.name
        row.free_end_time = free_end
        row.promotion = promotion or "none"
        row.hit_and_run = hit_and_run
        row.hit_and_run_hours = hr_hours
        if size:
            row.size = size
        if seeders:
            row.seeders = seeders
        if leechers:
            row.leechers = leechers
        row.brushed = True
        row.updated_time = datetime.now()
        row.save()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"更新候选池记录失败（{site_name}.{torrent_id}）：{e}")


# --------------------------------------------------------------- 主流程
# 旧版本里「站点没配限速」的默认间隔是 3 秒；配置模型后来把默认改成了 0（不限速），
# 所以这个常量只用来识别「还是旧默认值」的站点，不能再拿它当兜底默认值用。
LEGACY_DEFAULT_LIMIT = 3.0
# 手动同步时压到的间隔（秒）
MANUAL_SYNC_LIMIT = 1.0


def _loosen_default_limit(spider) -> None:
    """手动同步的提速：把「还是旧默认 3 秒」的站点压到 1 秒。

    只动 3 秒这一种情况：
    - 0 表示站点没配限速（配置默认就是 0），压不压都一样，别去改；
    - 1 / 2 秒是用户自己设的、比同步提速更严格的间隔，必须尊重，不能借着
      「手动点的一次性动作」把用户的站点限速设置悄悄放宽。
    """
    if spider is None:
        return
    try:
        current = float(getattr(spider, "limit_seconds", 0) or 0)
    except (TypeError, ValueError):
        return
    if current != LEGACY_DEFAULT_LIMIT:
        return
    try:
        spider.limit_seconds = MANUAL_SYNC_LIMIT
    except Exception as e:  # noqa: BLE001
        logger.debug(f"调整同步间隔失败（保持原值）: {e}")


def _free_end_for(detail: Optional[Dict[str, Any]], now: datetime) -> Tuple[datetime, str]:
    """按详情页结果给免费截止时间；返回 (时间, 依据说明)。"""
    if not detail:
        return now + timedelta(days=UNKNOWN_FREE_DAYS), "无详情页"
    promotion = str(detail.get("promotion") or "none").lower()
    free_end = detail.get("free_end")
    if promotion in ("free", "free_2x"):
        if isinstance(free_end, datetime):
            # 详情页给的是「已经过去的免费截止」，说明这颗种子早就不免费了。
            # 适配器的 _parse_free_end 返回过去时间是故意的（选种时要按「免费时间不足」
            # 拦掉），但这里不能照抄：这些种子是已经在 qB 里的（多半是手工加的），
            # 直接写一个过去的 free_end，下一轮「免费到期」规则会立刻把它连文件删掉，
            # 白烧下载量还可能踩 H&R。按非免费兜底，只交给保种/分享率规则处理。
            if free_end <= now:
                return now + timedelta(days=UNKNOWN_FREE_DAYS), "免费期已结束（按非免费处理）"
            return free_end, "详情页"
        return now + timedelta(days=DEFAULT_FREE_DAYS), "免费但无截止时间"
    return now + timedelta(days=UNKNOWN_FREE_DAYS), "非免费"


def sync_unknown_torrents(apply: bool = True, limit: int = MAX_ITEMS,
                          only_hash: str = "", skip_hashes: Optional[set] = None,
                          loosen: bool = True, quiet: bool = False) -> Dict[str, Any]:
    """扫描 qB 分类里软件不认识的种子并补齐。

    apply=False 只预演：不写 SeedMeta / 候选池，返回「能补成什么样」。

    skip_hashes：这些 infohash 本轮直接跳过（自动导入用它做退避，见 db.SyncTry）。
    loosen：是否把「还是旧版默认 3 秒」的站点间隔临时压到 1 秒——只给手动同步用；
    定时自动导入必须尊重站点自己的限速，不能借后台任务悄悄放宽。
    quiet：没有新种要处理时把汇总日志降到 debug。定时任务每 5 分钟一轮，
    分类里本来就没有手工种时不该每轮往日志里写一条一样的「同步完成」。
    """
    started = time.time()
    try:
        limit = max(1, min(int(limit or MAX_ITEMS), MAX_ITEMS))
    except (TypeError, ValueError):
        limit = MAX_ITEMS

    cfg = PTBrushConfig()
    index = _site_index(cfg)
    if not index:
        return {"ok": False, "error": "还没有配置任何站点，先添加站点再同步", "items": []}

    from tasks.services import QBTorrentService

    svc = QBTorrentService()
    if not svc._qbs:
        return {"ok": False, "error": "没有配置下载器（qB），先到设置里填写", "items": []}

    known = set()
    try:
        # infohash 统一按小写比对：qB 返回的 hash 都是小写，而 seedmeta 里的行可能来自
        # 手工导入 / 历史版本（有大小写混用）。不做归一的话，这类种子每轮都被当成「未识别」，
        # 白导一次 .torrent、白读一次详情页，还会按小写 hash 再写一条重复映射。
        known = {str(row.hash).strip().lower() for row in SeedMeta.select(SeedMeta.hash)}
    except Exception as e:  # noqa: BLE001
        # 读不到已有映射时不能当成「一颗都不认识」继续跑：那样会把分类里所有种子
        # 当成新种子重新认站点、重写免费截止时间，等于把已有的 H&R/免费期信息洗掉
        logger.error(f"读取已有 hash 映射失败，本轮同步中止：{e}")
        return {"ok": False, "error": f"读取已有种子映射失败：{str(e)[:120]}", "items": []}

    fetchers: Dict[str, TorrentFetch] = {}
    items: List[Dict[str, Any]] = []
    seen = set()
    total = 0
    recognized = 0
    truncated = 0
    skipped = 0
    error = ""

    def fetcher_of(row: Dict[str, Any]) -> Optional[TorrentFetch]:
        key = row["domain"] or row["name"]
        if key in fetchers:
            return fetchers[key]
        try:
            fetcher = TorrentFetch(row["site"])
        except Exception as e:  # noqa: BLE001
            logger.warning(f"站点 {row['name']} 适配器创建失败：{e}")
            fetchers[key] = None
            return None
        fetchers[key] = fetcher
        if loosen:
            _loosen_default_limit(getattr(fetcher, "_spider", None))
        return fetcher

    try:
        for qb in svc._qbs:
            try:
                infos = qb.qb.torrents_info(category=qb.category) or []
            except Exception as e:  # noqa: BLE001
                logger.warning(f"读取 qB 分类 {qb.category} 失败：{e}")
                error = f"读取 qB 失败：{e}"
                continue
            for info in infos:
                qb_hash = str(info.get("hash") or "")
                if not qb_hash:
                    continue
                total += 1
                # 变量名不能叫 hash_key：那是 db 里导入的归一化函数，同名会把函数遮蔽成字符串，
                # 本函数以后任何一次 hash_key(...) 调用都会 TypeError。
                hkey = qb_hash.strip().lower()
                if hkey in known:
                    recognized += 1
                    continue
                if only_hash and hkey != str(only_hash).strip().lower():
                    continue
                # 自动导入的退避：这颗最近试过、或已经失败到上限，本轮不再碰它
                # （不计进 items，否则日志里「本轮处理 N 颗」会被退避的种子撑大）
                if skip_hashes and hkey in skip_hashes:
                    skipped += 1
                    continue
                if qb_hash in seen:
                    continue
                seen.add(qb_hash)
                if len(items) >= limit:
                    truncated += 1
                    continue

                name = str(info.get("name") or "").split("__meta.")[0]
                item: Dict[str, Any] = {
                    "hash": qb_hash,
                    "name": name,
                    "site": "",
                    "torrent_id": "",
                    "source": "",
                    "status": "",
                    "message": "",
                    "promotion": "",
                    "free_end": "",
                    "free_left_hours": None,
                    "hit_and_run": False,
                    "hr_hours": 0.0,
                    "size": int(info.get("size") or 0),
                    "candidates": 0,
                }

                # ---- 1. 导出 .torrent，读 comment ----
                comment = ""
                announce_hosts: List[str] = []
                try:
                    content = qb.qb.torrents_export(torrent_hash=qb_hash)
                    meta = parse_torrent_meta(content or b"")
                    comment = str(meta.get("comment") or "")
                    # announce_hosts 只放 tracker / web seed 的域名：它是「这颗种靠哪个站
                    # 连出去的」的唯一依据。以前把 comment 里的 URL 域名也塞进来，等于让
                    # comment 站也进了 tracker 集合，_resolve_site 里「comment 优先但要
                    # 属于 tracker 站集合」这道闸门形同虚设 —— 转载种子的 comment 指向
                    # 原发站时，站点又会被认成原发站（认错站 → 促销/免费期/配额/删种阈值
                    # 全跟着错）。comment 的 URL 由 _resolve_site 自己解析。
                    for key in ("announce", "url-list"):
                        value = meta.get(key)
                        if isinstance(value, str):
                            announce_hosts.append(_host_of(value))
                    for group in (meta.get("announce-list") or []):
                        for url in (group if isinstance(group, list) else [group]):
                            announce_hosts.append(_host_of(str(url)))
                except Exception as e:  # noqa: BLE001
                    item["status"] = "error"
                    item["message"] = f"导出种子失败：{str(e)[:120]}"
                    items.append(item)
                    continue

                row, torrent_id, source = _resolve_site(comment, announce_hosts, index)

                if row is None:
                    hosts = sorted({h for h in announce_hosts if h})
                    item["status"] = "unknown_site"
                    item["message"] = ("comment / tracker 里的站点不在配置中："
                                       + ("、".join(hosts[:3]) if hosts else "没有可识别信息"))
                    items.append(item)
                    continue

                item["site"] = row["name"]

                # ---- 3. 拿 ID 并核对详情页 ----
                fetcher = fetcher_of(row)
                if fetcher is None:
                    item["status"] = "error"
                    item["message"] = "站点适配器创建失败，检查该站配置"
                    items.append(item)
                    continue

                detail: Optional[Dict[str, Any]] = None
                notes: List[str] = []
                if not torrent_id:
                    torrent_id, detail, checks, why = _match_by_search(fetcher, name, item["size"])
                    item["candidates"] = checks
                    if not torrent_id:
                        item["status"] = "no_tid"
                        item["message"] = why
                        items.append(item)
                        continue
                    source = "搜索+体积"

                item["torrent_id"] = str(torrent_id)
                item["source"] = source or "comment"
                if detail is None:
                    try:
                        detail = _detail_of(fetcher, torrent_id, name)
                    except Exception as e:  # noqa: BLE001
                        item["status"] = "detail_failed"
                        item["message"] = f"详情页读取失败：{str(e)[:120]}"
                        items.append(item)
                        continue
                if detail is None:
                    item["status"] = "no_detail"
                    notes.append("该站点不支持详情页核对，按非免费兜底")
                else:
                    item["promotion"] = str(detail.get("promotion") or "")
                    item["hit_and_run"] = bool(detail.get("hit_and_run"))
                    item["hr_hours"] = float(detail.get("hr_hours") or 0)
                    dsize = int(detail.get("size") or 0)
                    if dsize and item["size"] and not _size_close(item["size"], dsize):
                        notes.append(
                            f"体积与站内不一致（qB {item['size'] / 1024 ** 3:.1f} GiB / "
                            f"站内 {dsize / 1024 ** 3:.1f} GiB），可能只选了部分文件"
                        )
                    if dsize:
                        item["size"] = dsize
                    if detail.get("name"):
                        item["name"] = str(detail.get("name"))

                now = datetime.now()
                free_end, basis = _free_end_for(detail, now)
                item["free_end"] = free_end.strftime("%Y-%m-%d %H:%M")
                item["free_left_hours"] = round((free_end - now).total_seconds() / 3600.0, 1)
                item["message"] = "；".join([basis] + notes)

                if apply:
                    try:
                        _persist(qb_hash, row["name"], str(torrent_id),
                                 item["name"] or name, free_end, detail)
                        item["status"] = "applied"
                    except Exception as e:  # noqa: BLE001
                        item["status"] = "error"
                        item["message"] = f"写入失败：{str(e)[:120]}"
                else:
                    item["status"] = "dry"
                items.append(item)
    finally:
        for fetcher in fetchers.values():
            if fetcher is None:
                continue
            try:
                fetcher.close()
            except Exception:  # noqa: BLE001
                pass

    applied = sum(1 for it in items if it["status"] == "applied")
    ready = sum(1 for it in items if it["status"] in ("applied", "dry"))
    blocked = sum(1 for it in items if it["status"] in ("unknown_site", "no_tid", "no_detail"))
    failed = sum(1 for it in items if it["status"] in ("error", "detail_failed"))

    summary = (
        f"qB 种子同步：分类内 {total} 颗，已识别 {recognized}，"
        f"新识别 {ready}（写入 {applied}），站点未配置/无 ID {blocked}，失败 {failed}"
        + (f"，退避跳过 {skipped} 颗" if skipped else "")
        + (f"，本轮上限 {limit} 颗，还剩 {truncated} 颗下轮再同步" if truncated else "")
    )
    if quiet and not items and not error:
        # 定时任务每一轮都会走到这里：分类里本来就没有手工种时，别每 5 分钟写一条一样的日志
        logger.debug(f"qB 种子同步：分类内 {total} 颗全部已识别，没有手工种待导入")
    else:
        logger.info(summary)
    return {
        "ok": not error,
        "error": error,
        "apply": bool(apply),
        "total": total,
        "recognized": recognized,
        "unknown": len(items),
        "applied": applied,
        "ready": ready,
        "blocked": blocked,
        "failed": failed,
        "skipped": skipped,
        "truncated": truncated,
        "elapsed": round(time.time() - started, 1),
        "items": items,
    }


# --------------------------------------------------------------- 定时自动导入
# 每轮最多自动处理多少颗手工种：一颗要导一次 .torrent，至多再加一次站内搜索和一次详情页。
# 6 颗 × 5 分钟一轮 ≈ 每小时七十来颗，刚拖进来的一批种十来分钟就能全部纳管；
# 又不至于因为分类里堆着几百颗认不出的种子，把站点连着打到 429。
AUTO_LIMIT = 6
# 同一颗种子的重试间隔：「站点没配 / 站内已下架」这类认不出的种子，重复试也不会有新结果。
# 6 小时一次足够覆盖「刚把站点加进配置」这种真实变化，也不会每轮都去搜一遍。
AUTO_RETRY_HOURS = 6
# 连续试满这么多次还在失败，就不再自动重试（站点页的手动「同步」按钮不受这个限制）
AUTO_MAX_ATTEMPTS = 5


def _load_skip(now: datetime) -> set:
    """本轮要退避的 infohash：最近试过的、以及失败到上限的。"""
    skip = set()
    try:
        since = now - timedelta(hours=AUTO_RETRY_HOURS)
        for row in SyncTry.select():
            hkey = hash_key(row.hash or "")
            if not hkey:
                continue
            if int(row.attempts or 0) >= AUTO_MAX_ATTEMPTS:
                # 试到上限：留给手动同步，自动这边彻底放手
                skip.add(hkey)
                continue
            last = row.last_time
            if last and last > since:
                skip.add(hkey)
    except Exception as e:  # noqa: BLE001
        # 读不到退避表就当没有退避：宁可多重试一轮，也不要因为这张表坏了让手工种永远不纳管
        logger.warning(f"读取手工种导入尝试记录失败，本轮不做退避: {e}")
    return skip


def _note_try(qb_hash: str, status: str, message: str, now: datetime) -> None:
    """记一次失败的尝试（成功的不记，直接删行）。"""
    hkey = hash_key(qb_hash)
    if not hkey:
        return
    try:
        row = SyncTry.get_or_none(SyncTry.hash == hkey)
        if row is None:
            row = SyncTry(hash=hkey, attempts=0)
        row.attempts = int(row.attempts or 0) + 1
        row.status = str(status or "")[:64]
        row.message = str(message or "")[:200]
        row.last_time = now
        row.save()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"记录手工种导入尝试失败（不影响本轮结果）: {e}")


def _clear_try(qb_hash: str) -> None:
    hkey = hash_key(qb_hash)
    if not hkey:
        return
    try:
        SyncTry.delete().where(SyncTry.hash == hkey).execute()
    except Exception as e:  # noqa: BLE001
        logger.debug(f"清理手工种导入记录失败（种子已纳管，不影响管理）: {e}")


def auto_import_manual(limit: int = AUTO_LIMIT) -> Dict[str, Any]:
    """定时入口：把刷流分类里手工加的种子自动补成「软件认识的种子」。

    与站点页「同步」按钮的区别只有三点，别当成两套逻辑：
    - 每轮只处理几颗（AUTO_LIMIT），一颗一颗来，走站点自己的限速（不借后台任务放宽）；
    - 用 SyncTry 退避：最近试过 / 失败到上限的本轮不碰，避免每 5 分钟重打站点；
    - 无需人工点按钮，5 分钟内自动纳管。

    纳管之后与软件自己抓种下载的种子完全同一条链路：
    - seedmeta 建立 hash → 站点/ID/免费截止映射：仪表盘列表能显示站点与免费到期，
      「免费到期」规则按它判断；
    - 候选池 Torrent 补齐促销/H&R/H&R 时长/体积/做种数（`brushed=True`）：分数、
      「条件删种」「保种总量」「Tracker 核对」「今日下载（计费）」都按这张表读；
    - 站点标签由 sync_qb_site_tags 补齐，仪表盘按站点统计做种数/做种量。
    """
    now = datetime.now()
    skip = _load_skip(now)
    try:
        result = sync_unknown_torrents(
            apply=True, limit=limit, skip_hashes=skip, loosen=False, quiet=True,
        )
    except Exception as e:  # noqa: BLE001
        logger.error(f"手工种自动导入失败: {e}")
        return {"ok": False, "auto": True, "error": str(e)[:200], "applied": 0, "items": []}

    items = list(result.get("items") or [])
    applied = 0
    for item in items:
        qb_hash = str(item.get("hash") or "")
        status = str(item.get("status") or "")
        if status == "applied":
            applied += 1
            _clear_try(qb_hash)
            logger.info(
                f"手工种已纳管：{item.get('site') or '?'}.{item.get('torrent_id') or '?'} "
                f"{(item.get('name') or '')[:60]}" + (f"（{item['message']}）" if item.get("message") else "")
            )
        else:
            # 认不出 / 没 ID / 详情页失败：记一次，之后按退避跳过
            _note_try(qb_hash, status, str(item.get("message") or ""), now)
    # 只留最近 30 天：种子被删掉之后没人再来清这张表，别让它无限长
    try:
        SyncTry.delete().where(SyncTry.last_time < now - timedelta(days=30)).execute()
    except Exception as e:  # noqa: BLE001
        logger.debug(f"清理过期手工种导入记录失败: {e}")

    if items:
        logger.info(
            f"手工种自动导入：本轮处理 {len(items)} 颗，纳管 {applied} 颗，"
            f"待重试 {len(items) - applied} 颗，退避跳过 {result.get('skipped') or 0} 颗"
        )
    result["auto"] = True
    return result