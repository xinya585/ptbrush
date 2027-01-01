#!/usr/bin/env python
# -*- encoding: utf-8 -*-
'''
@File    :   task.py
@Time    :   2024/11/04 09:56:17
@Author  :   huihuidehui 
@Version :   1.0
'''


from datetime import datetime, timedelta
import functools
import json
import os
import threading
import time
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

from paths import data_dir

# 未完成、但不该占「下载位」的状态：等待（没有速度）/ 排队 / 暂停
# 注意 pausedDL/stoppedDL 同时出现在下面 USER_PAUSED_STATES 里：它们「不占下载位」是对的，
# 但**不是**「卡在等待下不动」——低速删种会先把暂停态排除掉，别让它被当等待删掉。
_IDLE_DOWNLOAD_STATES = {"stalledDL", "queuedDL", "pausedDL", "stoppedDL"}

# 低速计时：{hash: 首次低于阈值的秒级时间戳}。
# 放模块级而不是实例上——BrushService 每轮刷流都会重新 new 一个，
# 挂在实例上等于每轮清零，「持续低速」永远判不出来。
_SLOW_SINCE: Dict[str, float] = {}

# 等待计时：{hash: 进入等待/排队状态的秒级时间戳}，给「低速下载持续就删」数等待时长用
_WAITING_SINCE: Dict[str, float] = {}

# 低速上传计时：{hash: 首次低于上传阈值的秒级时间戳}，给「低速上传持续就删（盒子专用）」用。
# 和下载侧的三本表完全独立：一个种可能下载很快、上传却一直没人拉。
_SLOW_UP_SINCE: Dict[str, float] = {}

# 黑车/慢车计时：{hash: (规则名, 首次同时满足两个条件的秒级时间戳)}。
# 组合条件必须靠「持续窗口」才准：单次采样里速度天然会抖，按下瞬时值删会误伤抢手种。
_CAR_SINCE: Dict[str, tuple] = {}
# 黑车/慢车「阈值填 0 已按关闭处理」的提示去重：以前每轮都打，四条全归零时
# 5 分钟一轮就是一天上千行，把日志挤满。按提示文本记住已说过的，配置改回来再清空。
_CAR_ZERO_WARNED: Set[str] = set()

# 上面两本表是「低速下载持续就删」的计时（阈值 slow_delete_speed），
# 下面这本是「低速下载不占下载位」的计时（阈值 download_speed_min / download_cycle）。
# 必须分开：以前共用一本，删种分支每轮都会把「速度够删种阈值」的条目 pop 掉，
# 结果 1~10 MiB/s 的种子永远攒不满 10 分钟，『持续低速不占位』对它们完全失效。
# 等待/排队（stalledDL、queuedDL）不需要计时：进了等待态就当场不占位。
_SLOW_IDLE_SINCE: Dict[str, float] = {}

# 删种记录的短时去重表：{hash: 记录时间戳}。
# 「刷流」（10 分钟）与「删种与状态检查」（5 分钟）会在同一秒同时触发，
# 两个任务读到的是同一份种子列表，同一个种子会被删两次、记两条记录。
_DELETED_RECENT: Dict[str, float] = {}
# 这两个任务跑在不同线程里，「先 get 再 setitem」不是原子操作：
# 两边可以同时读到「没有记录」再各自写一条，去重形同虚设（生产上就是这么留下
# 只差 1 毫秒的两条删种记录的）。判重与写标记一起放进这把锁。
_DELETED_LOCK = threading.Lock()

# 删前 H&R 复核缓存：{(站点, 种子ID): (核对时间戳, (是否H&R, 站点要求小时))}。
# 只缓存最近 12 小时的结果（含「不是 H&R」的否定结论），
# 免得每轮删种都把同一批种子拿去打一遍站点详情页。
_HR_VERIFY_CACHE: Dict[tuple, tuple] = {}
# 连续核对失败计数：站点短暂抽风时先保留，连续失败 3 次才放行，避免一颗种子因为站点
# 挂了被永久挂在「待核对」里删不掉。
_HR_VERIFY_FAILS: Dict[tuple, int] = {}
_HR_VERIFY_MAX_FAILS = 3
_HR_VERIFY_TTL = 12 * 3600
# 缓存条目上限：按「站点 × 种子ID」增长，TTL 只在读的时候判，过期 key 不会自己消失。
# 每轮最多核 4 颗、5 分钟一轮，一天上限几百条，一年就是十几万条常驻内存（进程只有重启才释放）。
# 超上限整表清空：清掉最多让这些种子下一轮重新核一次，代价远小于内存一直涨。
_HR_VERIFY_CACHE_MAX = 2000
# 每轮最多核对几颗：详情页有站点限速（默认 3 秒一颗），一轮里核对太多会把
# 5 分钟的检查任务拖长。超出的这轮先保留、下一轮继续核，宁可晚删也不误删。
_HR_VERIFY_PER_ROUND = 4
# 「H&R 做种时长填 0 且站点没给时数」的提示只打一次：这种情况每轮都会遇到，
# 每颗种子打一条会把日志刷满。用列表当可变标志，重启后重新提示一次。
_HR_NO_HOURS_WARNED = [False]


def _cache_hr_verify(key, stamp, value) -> None:
    """写 H&R 复核缓存；超过上限整表清空（连续失败计数一起清）。

    TTL 只在读的时候判，旧 key 不会自己消失，条目数按「核过的种子」单调增长。
    和 _DETAIL_STATUS_CACHE / _link_cache 同一处理：清空的代价只是这些种子下一轮
    重新核一次详情页，比常驻内存一路涨小得多。
    """
    if len(_HR_VERIFY_CACHE) >= _HR_VERIFY_CACHE_MAX:
        _HR_VERIFY_CACHE.clear()
        _HR_VERIFY_FAILS.clear()
    _HR_VERIFY_CACHE[key] = (stamp, value)

# 「下载不计量」的促销只有这两种。注意别拿「促销白名单」当免费判定：
# promotions 里的 2x / half_down / all 表示「这种促销也允许下载」，下载照样按站点规则计量，
# 用白名单判会把计费流量记进「今日免费下载」。
_FREE_PROMOTIONS = ("free", "free_2x")


def _promo_is_free(promo) -> bool:
    """这个促销值是不是「下载不计量」（只认 free / free_2x）。"""
    return str(promo or "").strip().lower() in _FREE_PROMOTIONS

# 多站点轮值游标：抓种和下载位各用一套，记录下一轮从哪个站点开始。
# 放模块级：BrushService / PtTorrentService 每轮都会重新 new，挂在实例上会每轮归零。
# 还要落盘（data/rotation.json）：只放内存的话，容器一重启游标就回 0，
# 每重启一次都是「配置里第一个站点」再抓一轮——重启多了排在后面的站点会被
# 长期饿着（实测连着重启三次，彩虹岛连抓三轮、春天等了 80 分钟）。
_ROTATION_CURSOR: Dict[str, int] = {"fetch": 0, "download": 0}
_ROTATION_KINDS = ("fetch", "download")
_ROTATION_LOADED = False
_ROTATION_FILE = "rotation.json"

# 刷流互斥锁：手动点「立即刷流」和 5 分钟的定时任务可能同时进来，
# 两轮会各自读同一份候选池、把同一颗种子往下载器里加两遍。
# 拿不到锁就跳过这一轮，不排队——下一轮本来就是 5 分钟后。
_BRUSH_LOCK = threading.Lock()

# 清理类任务的「同时只跑一份」锁：刷流任务和检查任务周期相同，
# 经常在同一秒一起触发，同一个清理函数会被两个线程各跑一遍
# （白查一次 qB / 站点，慢速删种还可能对同一颗种重复删、重复记删种记录）。
# 同一个清理函数拿不到锁就直接跳过——另一个线程正在做同一件事，结果一样。
_CLEAN_LOCKS: Dict[str, threading.Lock] = {}


def single_flight(name: str):
    """同名清理函数串行化：已有线程在跑就跳过本次（返回 0）。"""
    def deco(fn):
        lock = _CLEAN_LOCKS.setdefault(name, threading.Lock())

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            if not lock.acquire(blocking=False):
                logger.debug(f"{name} 正在另一次任务里执行，本次跳过")
                return 0
            try:
                return fn(*args, **kwargs)
            finally:
                lock.release()

        return wrapper

    return deco


def _rotation_path() -> Path:
    return data_dir() / _ROTATION_FILE


def _load_rotation() -> None:
    """把上次退出时的游标读回来（只读一次）；文件缺失/损坏就从头轮。"""
    global _ROTATION_LOADED
    if _ROTATION_LOADED:
        return
    _ROTATION_LOADED = True
    try:
        raw = json.loads(_rotation_path().read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(raw, dict):
        return
    for kind in _ROTATION_KINDS:
        try:
            _ROTATION_CURSOR[kind] = max(0, int(raw.get(kind) or 0))
        except (TypeError, ValueError):
            continue


def _save_rotation() -> None:
    """游标很小（几十字节），每轮覆盖写一次；写失败只影响重启后的起点，不打断本轮。"""
    try:
        path = _rotation_path()
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(_ROTATION_CURSOR, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:
        logger.debug(f"保存轮值游标失败（重启后会从第一个站点轮起）: {e}")


def _rotation_start(kind: str, count: int) -> int:
    """取本轮轮值的起始下标，并把游标推进到下一轮。"""
    if count <= 0:
        return 0
    _load_rotation()
    start = int(_ROTATION_CURSOR.get(kind, 0)) % count
    # 存绝对值而不是取模后的值：可抓站点数变化时（加站/减站）也能继续往后轮
    _ROTATION_CURSOR[kind] = start + 1
    _save_rotation()
    return start


# Tracker 报错核对的时间表：{(站点, 种子ID): 上次核对时间戳}。
# 站点答不上来时（限流、登录失效、页面改版）不能每 5 分钟重问一遍，
# 同一颗种子 6 小时内只核对一次。
_TRACKER_CHECK_AT: Dict[str, float] = {}

# tracker 消息扫描的游标：{"qb地址|分类": 下一轮从第几个种子开始扫}。
# 整库逐颗查 tracker 太贵（每颗一次 HTTP），所以每轮只扫一段、轮转着把库过一遍。
_TRACKER_SCAN_CURSOR: Dict[str, int] = {}

# tracker 回复里「站点那边没有这颗种子了」的措辞。命中只代表「可疑」，还要去站点详情页
# 核实才能删——站点临时抽风、passkey 失效也会回类似的字，不能直接照着删。
FATAL_TRACKER_MSG_RE = re.compile(
    r"(unregistered\s+torrent|torrent\s+not\s+registered|not\s+registered\s+torrent|"
    r"torrent\s+not\s+found|torrent\s+deleted|invalid\s+torrent|"
    r"该种子不存在|种子不存在|种子已被删除|种子已删除|没有该\s*ID\s*的种子|"
    r"種子不存在|種子已刪除)",
    re.I,
)

# 站点把种子冻结了（没删）的 tracker 文案：qB 会把它归到「Tracker 错误」，
# 但站点上种子还在，按约定不能删本地文件，只提示。
FROZEN_TRACKER_MSG_RE = re.compile(r"(torrent\s+frozen|frozen\s+torrent|种子.{0,4}冻结|種子.{0,4}凍結)", re.I)

# qB 的 tracker status：0 禁用 / 1 未联系 / 2 正常 / 3 更新中 / 4 不工作 / 5 出错。
# 4 和 5 都算「明确报错」——只认 4 会把 qB 5.x 标成 5 的报错整批漏掉。
TRACKER_ERROR_STATUS = (4, 5)

# 「保种总量（动态删种）」只认这几种状态：正在做种、排队上传、校验后上传、强制上传。
# pausedUP（手动暂停）与 stoppedUP（已停）不算：用户暂停就是在说「这颗留着」，
# 把它计入总量会让规则拿别的种子去补偿，等于变相删掉用户想留的种。
SEEDING_STATES = ("uploading", "stalledUP", "queuedUP", "checkingUP", "forcedUP")

# 用户主动暂停/停止的种子。qB 里这两种状态速度恒为 0，低速类规则（低速下载/低速上传）
# 如果照速度判，会把「用户想留着所以先停下」的种子当成「没速度、没价值」删掉，而删种
# 是连已下载文件一起删的。暂停属于用户意图，和「等待/排队」不是一回事——保种总量也不把
# pausedUP/stoppedUP 计入（见上面 SEEDING_STATES 的注释，同一套口径）。
USER_PAUSED_STATES = ("pausedDL", "pausedUP", "stoppedDL", "stoppedUP")



class _DelSnapshot:
    """把 qB 的种子信息包成「删种记录」需要的形状。

    `_record_deletion` 只读属性（hash/name/site/torrent_id/体积/已上传/分享率/做种时长），
    这里按 qB torrents_info 的字段换算一次，免得为了记一条删种记录去构造完整客户端对象。
    """

    def __init__(self, torrent_hash: str, name: str, site: str, torrent_id: str, info: dict):
        self.hash = str(torrent_hash or "")
        self.name = str(name or "")
        self.site = str(site or "")
        self.torrent_id = str(torrent_id or "")
        info = info if isinstance(info, dict) else {}

        # 字段换算一律兜底：这个快照是在「种子已经从 qB 里删掉」之后才构造的，
        # 它一抛异常，删种记录就写不进去（仪表盘/日报/删种历史永久缺这一条）、
        # 便宜期映射也不会被清，异常还会穿出整条核对循环、让这一轮剩下的候选都不处理。
        # qB 版本差异（size 是字符串、completion_on 缺失/为 0）在这里只降级成 0，不打断记账。
        def _int(key: str) -> int:
            try:
                return int(info.get(key) or 0)
            except (TypeError, ValueError, AttributeError):
                return 0

        def _float(key: str) -> float:
            try:
                return float(info.get(key) or 0)
            except (TypeError, ValueError, AttributeError):
                return 0.0

        size = _int("size")
        self.size = size
        self.total_size = _int("total_size") or size
        self.up_total_size = _int("uploaded")
        self.ratio = _float("ratio")
        completion_on = _int("completion_on")
        # completion_on 是 qB 的完成时间戳（秒）。取到未来时间（时钟漂移/版本差异）时
        # 不记成负的做种时长：删种记录里出现「做种 -3.2 h」比记 0 更误导。
        self.seeding_time = max(0, int(time.time() - completion_on)) if completion_on > 0 else 0


def site_quota_bytes(cfg) -> int:
    """体积配额（字节）；0 表示不限制。

    cfg 既可以是站点配置（每站自己的上限），也可以是刷流配置（全局默认上限），
    两边字段同名，取值方式一致。直接传数字时按 GiB 处理——曾经有调用方顺手把
    `brush.site_quota` 的数值传进来，结果被当成「没有上限」，配额静默失效。
    """
    if isinstance(cfg, (int, float)) and not isinstance(cfg, bool):
        quota_gb = max(0.0, float(cfg))
        return int(quota_gb * 1024 ** 3) if quota_gb > 0 else 0
    try:
        quota_gb = float(getattr(cfg, "site_quota", 0) or 0)
    except (TypeError, ValueError):
        quota_gb = 0.0
    return int(quota_gb * 1024 ** 3) if quota_gb > 0 else 0


def site_quota_mode(cfg) -> str:
    """站点体积配额的生效模式：default / custom / unlimited。

    显式写死的模式优先；只有「老配置里没有这个键」（归一后是空串）才按 site_quota
    的数字推断，保证升级后原有「填了数字就生效」的站点不会被改语义的同时，
    也不会把用户明确选的「跟随默认」重新推断成自定义。
    """
    raw = str(getattr(cfg, "site_quota_mode", "") or "").strip().lower()
    if raw == "unlimited":
        return "unlimited"
    if raw in ("custom", "own", "set"):
        return "custom" if site_quota_bytes(cfg) > 0 else "default"
    if raw in ("default", "follow", "inherit"):
        return "default"
    if site_quota_bytes(cfg) > 0:
        return "custom"
    return "default"


def resolve_site_quota(site_cfg, brush_cfg) -> int:
    """站点实际生效的体积上限（字节）：0 表示不限。

    - 本站「不限」→ 0，不管默认值多大；
    - 本站「自定义」→ 用站点自己的值；
    - 其余（跟随默认 / 老配置没填）→ 回落到刷流配置的默认值。

    为什么站点优先：1633 GiB 的站和 590 GiB 的站用一个上限本来就没意义，
    真正需要按站定的是「这站最多占多少盘」，全局值只当兜底。
    """
    mode = site_quota_mode(site_cfg)
    if mode == "unlimited":
        return 0
    if mode == "custom":
        own = site_quota_bytes(site_cfg)
        return own if own > 0 else site_quota_bytes(brush_cfg)
    # default（含显式「跟随默认」）：哪怕 site_quota 里还留着旧数字也不管，一律用全局默认值
    return site_quota_bytes(brush_cfg)


def site_usage_bytes(qbs, names) -> Dict[str, int]:
    """按 qB 站点标签统计每个站点当前占用体积（已完成 + 下载中一起算）。

    站点标签由 sync_site_tags 定时打在种子上，手工加的种子也会补；没有标签的种子
    不计入——所以配额是「已知归属」的口径，宁可少算也不要错算到别的站点上。
    """
    usage: Dict[str, int] = {}
    wanted = {str(n) for n in (names or []) if str(n).strip()}
    if not wanted:
        return usage
    for qb in qbs or []:
        try:
            infos = qb.qb.torrents_info(category=qb.category) or []
        except Exception as e:  # noqa: BLE001
            logger.warning(f"统计站点占用体积失败: {e}")
            continue
        for i in infos:
            try:
                size = int(i.get("total_size") or i.get("size") or 0)
                if size <= 0:
                    continue
                hit = {t.strip() for t in str(i.get("tags") or "").split(",") if t.strip()} & wanted
            except Exception as e:  # noqa: BLE001
                # 单条种子字段脏（体积不是数字 / tags 不是字符串）只丢这一条。
                # 以前这段没有兜底，一个脏值就中断整个统计函数：配额判定拿不到任何数，
                # 加种侧与诊断报告一起变空，排查时只看到「统计失败」却不知道是哪颗种子。
                logger.debug(f"统计站点占用时跳过一条异常种子: {e}")
                continue
            for tag in hit:
                usage[tag] = usage.get(tag, 0) + size
    return usage


from loguru import logger
from config.config import (
    PTBrushConfig,
    SiteModel,
    enabled_sites,
    filter_target_sites,
    first_rss_url,
    parse_time_ranges,
    parse_tracker_map,
    resolve_tracker_site,
    site_domain_of,
    site_key,
    target_site_names,
)


def _norm_domain(raw: str) -> str:
    """站点域名归一成裸域名：去掉协议、路径、首尾空格，转小写。"""
    d = str(raw or "").strip().lower()
    for prefix in ("https://", "http://"):
        if d.startswith(prefix):
            d = d[len(prefix):]
    d = d.split("/", 1)[0].split("?", 1)[0].strip()
    return d
from model import Torrent, brush_score
from db import (
    BrushAddLog,
    BrushFailRecord,
    BrushTorrent,
    QBStatus,
    SeedMeta,
    Torrent as TorrentDB,
    TorrentDayDl,
    BrushDelRecord,
    database,
    hash_key,
    hash_variants,
)
from qbittorrent import QBittorrent
from infohash import infohash_v1
from ptsite import TorrentFetch


def _opt_truthy(value, default: bool = True) -> bool:
    """站点 options 里的开关容错：true/1/yes 为真，false/0/no/off/否 为假。

    空串与纯空白按「没填」处理，跟随 default。以前把空串也归进「假」：
    站点编辑框清空后提交 ""，`exclude_hr` 会被静默关掉（H&R 种照样加进来）、
    `rss_fetch` 会被静默关掉（RSS 站点退回翻旧库），和「没填就跟随全局」的语义正好相反。
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return default
    return text not in ("0", "false", "no", "off", "否")


def _site_uses_rss(site: Any) -> bool:
    """站点是不是「RSS 取种」模式：填了 rss_url / rss_urls 且没关 rss_fetch。

    这类站点的种子来源只有 RSS，cookie 只负责逐条读详情页，
    刷流选种也必须只在这批 RSS 条目里挑，不能捞历史候选。

    `rss_urls`（复数）是手写 TOML / 套餐文件里支持的多地址写法（见 ptsite/rss.py），
    这里以前只认 `rss_url`：只填了复数的站点会被判成「非 RSS 站点」，
    `_site_pool_cond` 于是不加限制、直接从候选库里捞几天前的旧种去加 ——
    正是本函数注释里警告的那种行为。
    """
    opts = getattr(site, "options", None) or {}

    def _has_url(value: Any) -> bool:
        # 单个字符串 / 列表两种写法都算；空串和空列表不算
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, (list, tuple)):
            return any(isinstance(v, str) and v.strip() for v in value)
        return False

    if not (_has_url(opts.get("rss_url")) or _has_url(opts.get("rss_urls"))):
        return False
    return _opt_truthy(opts.get("rss_fetch"), True)


def rss_round_should_write(site_ok: bool, round_ok: bool, ids) -> bool:
    """这一轮抓种要不要覆盖该站的 RSS 轮次记录（= 该站候选池的锁）。

    三种情况：
    - 本轮真抓到了条目（ids 非空）→ 一定覆盖。站点抓到一半抛异常也算：已入库的条目
      本来就是这一轮的真实 RSS 条目，不记进轮次就变成「库里有、白名单没有」，选种永远看不见。
    - 本轮没抓到条目、但抓取过程是干净的（ok 且适配器 rss_round_ok）→ 写空轮次。
      RSS 这一轮确实没有可下条目时不能翻旧账，否则下架/过期的种子会被重新加进来。
    - 本轮整站抓取异常（适配器构造就炸、中途抛异常）→ **保留**上一轮记录。
      以前只看 rss_round_ok：适配器构造失败时它是 None 上的默认值 True，于是一次瞬时异常
      就把该站上一轮的候选窗口整个清空（该站这个周期一个候选都没有，白抓也白等），
      和「限流/解析失败要保留上一轮」的既定口径自相矛盾。
    """
    if ids:
        return True
    return bool(site_ok and round_ok)


# 站点异常通知的去重命名空间：抓种失败、RSS 取种异常、账号数据抓取失败是三种不同的毛病。
# 以前「抓种失败」和「账号数据抓取失败」拼出来的键一模一样（都是 site_error:站点名），
# 同一批站点同时出这两种问题时，后发生的那条会被前一条的 6 小时窗口整条压掉：
# 微信里只看到「抓取失败」，看不到「Cookie 失效」，或者反过来。
_SITE_ERROR_PREFIX = {
    "fetch": "site_error:fetch:",
    "rss": "site_error:rss:",
    "data": "site_error:data:",
}


def site_error_dedup_key(kind: str, names) -> str:
    """站点异常通知的去重键：按来源分命名空间，站点名排序去重后拼上。

    kind: fetch（整站抓种失败）/ rss（RSS 取不到列表）/ data（账号数据刷新失败）。
    未知 kind 退回旧的 site_error: 前缀，不影响以后新加的调用点。
    """
    prefix = _SITE_ERROR_PREFIX.get(str(kind or "").strip(), "site_error:")
    cleaned = sorted({str(n).strip() for n in (names or []) if str(n).strip()})
    return prefix + ",".join(cleaned)


def _rss_round_file() -> Path:
    return data_dir() / "rss_round.json"


# RSS 轮次滚动窗口：上一轮条目在这么多分钟内继续留在白名单里。
# 站点轮转抓取一般 10 分钟一轮、多站轮完一圈要半小时以上，窗口取 90 分钟正好覆盖同一站连续 2~3 轮；再长就会轮到几小时前的旧种。
RSS_ROUND_KEEP_MINUTES = 90
# 白名单条数上限：站点每轮 20~50 条，留出连续几轮的余量即可，避免文件无限膨胀。
RSS_ROUND_MAX_IDS = 200
_RSS_ROUND_LOCK = threading.Lock()


def _merge_rss_round_ids(prev: Any, new_ids: Sequence[str], now: datetime) -> List[str]:
    """把上一轮 id（仍在滚动窗口内）并到本轮后面，新条目优先、去重、有上限。

    prev 是本站在 rss_round.json 里的旧记录。新条目为空时直接返回空列表：RSS 这一轮
    确实没有可下条目就是「空轮次」，不能拿旧条目兜底（那等于翻旧账）。
    """
    fresh: List[str] = []
    if new_ids and isinstance(prev, dict):
        raw_time = str(prev.get("time") or "").strip()
        try:
            prev_time = datetime.strptime(raw_time, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            prev_time = None
        if prev_time is not None and now - prev_time <= timedelta(minutes=RSS_ROUND_KEEP_MINUTES):
            for x in prev.get("ids") or []:
                s = str(x).strip()
                if s and s not in new_ids:
                    fresh.append(s)
    out: List[str] = []
    for s in list(new_ids) + fresh:
        if s and s not in out:
            out.append(s)
    return out[:RSS_ROUND_MAX_IDS]


def _load_rss_round() -> Dict[str, Any]:
    """读 RSS 轮次记录：{站点名: {"time": ..., "ids": [...]}}。"""
    try:
        raw = json.loads(_rss_round_file().read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _rss_allowed_map(config) -> Dict[str, Set[str]]:
    """{站点名/域名: 最近一轮 RSS 的种子 id}，只含「填了 RSS 且已有轮次记录」的站点。

    用 SQL 过滤而不是先查 200 条再筛：RSS 站点每轮只有 20 条左右，
    旧种分数往往更高，先 limit 会把新种挤在池子外面，过滤完反而一条都不剩。

    记住「空轮次」也是有效轮次：RSS 这轮确实没有任何符合促销的条目时，必须返回空集合
    （选种结果为空），而不是像以前那样把该站当成「没有轮次」而放开限制 —— 放开后会从
    候选库里翻出几周前的旧种，那些种子在站上早就没人做种、促销也过期了。
    """
    rounds = _load_rss_round()
    allowed: Dict[str, Set[str]] = {}
    if not rounds:
        return allowed
    for site in getattr(config, "sites", None) or []:
        if not _site_uses_rss(site):
            continue
        rec = rounds.get(str(site.name))
        if not isinstance(rec, dict):
            continue
        ids = {str(x) for x in (rec.get("ids") or []) if str(x).strip()}
        allowed[str(site.name)] = ids
        domain = str(getattr(site, "domain", "") or "").strip()
        if domain:
            allowed[domain] = ids
    return allowed


def _rss_ids_for(config, site_name: str, allowed_map: Optional[Dict[str, Set[str]]] = None) -> Optional[Set[str]]:
    """该站点本轮允许选的 RSS 种子 id；None 表示不是 RSS 站点（或还没抓过，不过滤）。

    注意：空集合是有效返回值（这一轮 RSS 没有可下条目），和 None 的「没有限制」不是一回事。
    allowed_map 传进来时直接用：调用方一次要问多个站时，别每站都把轮次文件读一遍。
    """
    if allowed_map is None:
        allowed_map = _rss_allowed_map(config)
    return allowed_map.get(str(site_name))


def _site_pool_cond(config, site_name: str, allowed_map: Optional[Dict[str, Set[str]]] = None):
    """单站候选条件：RSS 站点锁在最近一轮 RSS 条目里，其它站按原样。

    除了轮次 id，再补一条「最近 RSS_ROUND_KEEP_MINUTES 分钟内被 RSS 抓过」的兜底：
    updated_time 只在抓种入库时写，等价于「这一轮 RSS 里确实见过它」。轮次文件写失败、
    或者某一轮中途断掉漏记 id 时，这些已入库的真实候选仍然能被选中，不会变成死数据。

    allowed_map 是 `_rss_allowed_map` 的结果，多站一起拼条件时由调用方算一次传下来。
    """
    cond = TorrentDB.site == site_name
    ids = _rss_ids_for(config, site_name, allowed_map)
    if ids is None:
        return cond
    if not ids:
        # 有轮次记录但这一轮 0 条：该站本轮没有候选，绝不能回退去翻旧库
        # （id 是自增主键，不可能小于 0，这里只借它构造一个恒假条件）
        return cond & (TorrentDB.id < 0)
    cutoff = datetime.now() - timedelta(minutes=RSS_ROUND_KEEP_MINUTES)
    return cond & ((TorrentDB.torrent_id.in_(sorted(ids))) | (TorrentDB.updated_time >= cutoff))


def _sites_pool_cond(config, names: List[str]):
    """多站候选条件：逐站拼 OR，各自套自己的 RSS 限制。

    轮次白名单只读一次：以前每个站点各自调一次 `_rss_allowed_map`，一次选种要把
    rss_round.json 读 N 遍、把站点配置过 N×N 遍；站点多的时候（17 站）纯属白读，
    而且两次读之间若正好抓种写了轮次，同一次选种里不同站点会拿不同版本的白名单。
    """
    cond = None
    allowed = _rss_allowed_map(config)
    for name in names:
        piece = _site_pool_cond(config, name, allowed)
        cond = piece if cond is None else (cond | piece)
    return cond


def site_filter_policy(site, brush_cfg):
    """站点实际生效的选种策略：(促销白名单, 排除 H&R, 免费剩余小时)。

    站点 options 里写了就用站点的，没写才跟随刷流全局设置。选种、促销复核、
    模拟抓取的「是否会被拦」都用这一份，避免三处各算一套得出不同结论。
    """
    opts = getattr(site, "options", None) or {}
    try:
        promotions = opts.get("promotions") or list(getattr(brush_cfg, "promotions", None) or [])
    except Exception:
        promotions = list(getattr(brush_cfg, "promotions", None) or [])
    if isinstance(promotions, str):
        # 手改 config.toml 时可能写成 "free,free_2x"；按分隔符拆开，别按字符迭代
        promotions = [p for p in re.split(r"[,，\s]+", promotions) if p]
    promotions = [str(p) for p in (promotions or []) if str(p).strip()]

    exclude_hr = _opt_truthy(
        opts.get("exclude_hr", getattr(brush_cfg, "exclude_hr", True)),
        bool(getattr(brush_cfg, "exclude_hr", True)),
    )

    min_free = opts.get("min_free_hours", getattr(brush_cfg, "min_free_hours", 5))
    if min_free is None:
        min_free = getattr(brush_cfg, "min_free_hours", 5)
    try:
        min_free = float(min_free or 0)
    except (TypeError, ValueError):
        min_free = float(getattr(brush_cfg, "min_free_hours", 5) or 0)
    return promotions, bool(exclude_hr), min_free


# ---------------- 站点每日加种配额：抓种闸与加种闸共用同一套口径 ----------------
# 刻意用「滚动 24 小时」而不是自然日：容器时区经常是 UTC，按 00:00 切会整体偏 8 小时，
# 用户早上看到的「今天已用」其实是昨天的账。滚动窗口没有时区歧义。
DAILY_ADD_WINDOW = timedelta(hours=24)


def site_daily_limits(config) -> Dict[str, int]:
    """{站点名: 每日上限}，只收录用户自己填了正数的站点（0 = 不启用）。"""
    limits: Dict[str, int] = {}
    for site in getattr(config, "sites", None) or []:
        try:
            limit = int(getattr(site, "daily_add_limit", 0) or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit > 0 and str(getattr(site, "name", "") or ""):
            limits[str(site.name)] = limit
    return limits


def record_brush_add(site: str, torrent_id: str, torrent_hash: str = "") -> None:
    """记一条「刷流加种成功」流水。

    只增不改：删种时不会回收名额，所以「加 10 颗 → 删 10 颗 → 再加 10 颗」
    不会绕过每日/每小时配额；算不出 infohash 的种子也照样计数。
    """
    try:
        BrushAddLog.insert(
            site=str(site or ""),
            torrent_id=str(torrent_id or ""),
            hash=str(torrent_hash or ""),
        ).execute()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"写加种流水失败（这一颗不计入配额）: {site} {torrent_id} -> {e}")


def _brushed_add_count(cutoff: datetime, names: Optional[List[str]] = None) -> int:
    """近一段时间「刷流加的种」有几颗。

    以 BrushAddLog（只增流水）为唯一口径：
    - 手动「同步 qB 种子」不写这张表，点一次同步不会把每小时上限 / 站点配额瞬间吃满；
    - 删种不会删流水，配额名额不会被「退回」；
    - 拿不到 infohash 的种子也有流水，不会漏算。
    """
    try:
        query = BrushAddLog.select().where(BrushAddLog.created_time >= cutoff)
        if names:
            query = query.where(BrushAddLog.site.in_(list(names)))
        return int(query.count())
    except Exception as e:  # noqa: BLE001
        logger.warning(f"统计加种流水失败（按 0 处理）: {e}")
        return 0


def site_daily_used(names: Optional[List[str]] = None, window: timedelta = DAILY_ADD_WINDOW) -> Dict[str, int]:
    """近 24 小时每个站点「刷流加种」成功了几颗（口径见 _brushed_add_count）。

    站点页的「今日已加」、抓种闸、加种闸都读这一个函数，界面显示与真正拦截不会打架。
    """
    names = list(names or [])
    cutoff = datetime.now() - window
    used: Dict[str, int] = {}
    try:
        query = BrushAddLog.select(BrushAddLog.site).where(BrushAddLog.created_time >= cutoff)
        if names:
            query = query.where(BrushAddLog.site.in_(names))
        for row in query:
            site_name = str(row.site or "")
            used[site_name] = used.get(site_name, 0) + 1
    except Exception as e:  # noqa: BLE001
        logger.warning(f"统计站点每日加种数失败，按 0 处理: {e}")
        used = {}
    if names:
        return {n: int(used.get(n, 0)) for n in names}
    return used


def filter_candidate_reason(candidate, promotions, exclude_hr=True, min_free_hours=3, now=None):
    """
    选种的三条基本规则，返回具体不合格原因（供刷流诊断归类），空串表示合格：
    1. 促销类型必须在白名单里（promotions 含 all 表示不限制）
    2. exclude_hr 为真时，丢弃站点标记了 H&R 的种子
    3. 免费 / 2X免费 的种子，剩余免费时间必须还够 min_free_hours 小时
       （非免费促销没有免费截止，跳过这条检查）

    选种（_accept）、促销复核、抓种模拟都读这一份，避免三处各算一套。
    """
    now = now or datetime.now()
    allowed = set(str(p).lower() for p in (promotions or ["free", "free_2x"]))
    allowed = set(["free", "free_2x"]) if not allowed else allowed
    item = candidate
    promotion = str(getattr(item, "promotion", "free") or "free").lower()
    if "all" not in allowed and promotion not in allowed:
        return "促销不符"
    if exclude_hr and bool(getattr(item, "hit_and_run", False)):
        return "H&R 排除"
    free_end = getattr(item, "free_end_time", None)
    if promotion in ("free", "free_2x") and min_free_hours and free_end:
        try:
            if free_end < now + timedelta(hours=float(min_free_hours)):
                return "免费时间不足"
        except TypeError:
            pass
    return ""


def migrate_fetch_state_site_name(old_name: str, new_name: str) -> bool:
    """站点改名后把 `fetch_state.json` 里的站点键一起迁走，动了文件返回 True。

    这份状态里的 `sites` 按站点名记「该站上次抓完的时刻」，是单站抓种周期
    （站点配置里填的「抓种周期（分钟）」）的唯一依据。改名不迁的话键就断了：
    下一次读到空值按「从没抓过」处理，刚设了 180 分钟周期的站会立刻被抓一次，
    周期形同失效；旧名字还会在文件里留一条查不到的孤儿记录。
    """
    if not old_name or not new_name or old_name == new_name:
        return False
    path = PtTorrentService._state_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except Exception as e:  # noqa: BLE001
        logger.warning(f"站点改名迁移抓种状态失败（读不了 {path.name}，跳过）: {e}")
        return False
    if not isinstance(raw, dict):
        return False
    sites = raw.get("sites")
    if not isinstance(sites, dict) or old_name not in sites:
        return False

    def _ts(value) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    moved = sites.pop(old_name)
    # 新名字下已经有记录（改回原名再改一次）时取较晚的那个时刻，别把更新的记录盖回旧的
    sites[new_name] = max(_ts(moved), _ts(sites.get(new_name)))
    raw["sites"] = sites
    tmp = path.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"站点改名迁移抓种状态失败（写不进去，跳过）: {e}")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    logger.info(f"站点改名迁移：抓种状态 {old_name} → {new_name}")
    return True


# 从PT站获取种子
class PtTorrentService():

    def __init__(self):
        self._config = PTBrushConfig()

    def _qbs(self) -> List[QBittorrent]:
        """临时建一批下载器客户端（构造不联网），只为统计「按站点标签的占用体积」。

        PtTorrentService 平时不碰下载器；抓种前的配额闸门需要知道各站当前占用，
        所以这里按配置临时建一次，查询完就丢弃，不缓存连接。
        """
        clients, _by_alias, failures = build_qb_clients(self._config)
        if failures:
            logger.warning(
                f"{len(failures)} 台下载器连不上，站点体积占用只统计可用那几台: "
                + "、".join(a for a, _u, _r in failures)
            )
        return clients

    def _split_by_quota(self, sites, brush):
        """抓种前按「每站自己的体积配额」分堆，返回 (还能抓的站点, 已满站点明细, 上限表)。

        站点在站点配置里填了「体积上限」就用自己的，没填就用刷流配置里的默认值；
        两处都是 0 表示不限制。统计失败（下载器连不上）时原样返回、照常抓种，
        宁可多抓一轮，也不要因为统计不到就把整个抓种停掉。
        """
        sites = list(sites or [])
        if not sites:
            return sites, [], {}
        limits = {s.name: resolve_site_quota(s, brush) for s in sites}
        if not any(v > 0 for v in limits.values()):
            return sites, [], limits
        clients: List[QBittorrent] = []
        try:
            clients = self._qbs()
            usage = site_usage_bytes(clients, [s.name for s in sites])
        except Exception as e:  # noqa: BLE001
            logger.warning(f"统计站点占用失败，本轮照常抓种: {e}")
            return sites, [], limits
        finally:
            # 这里建的客户端只用来统计体积，用完必须关：每轮抓种都会新建一批
            # （构造里就 auth_log_in + 建分类），不关的话每个抓种周期都留一批 HTTP 会话，
            # 一天下来就是几百个连接句柄没释放。
            for client in clients:
                try:
                    client.close()
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"关闭临时下载器客户端失败（忽略）: {e}")
        keep, full = [], []
        for s in sites:
            cap = int(limits.get(s.name, 0) or 0)
            if cap <= 0:
                keep.append(s)
                continue
            used = int(usage.get(s.name, 0))
            if used >= cap:
                full.append({
                    "name": s.name,
                    "used_gb": round(used / 1024 ** 3, 1),
                    "cap_gb": round(cap / 1024 ** 3, 1),
                })
            else:
                keep.append(s)
        return keep, full, limits

    # ---------------------------------------------------------- 抓种状态
    @staticmethod
    def _state_path() -> Path:
        return data_dir() / "fetch_state.json"

    def _read_fetch_state(self) -> Dict[str, object]:
        """读「上次成功抓种时间」和「各站上次抓种时间」，用于休眠闸门与单站周期。"""
        try:
            raw = json.loads(self._state_path().read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("last_success", 0)
                raw.setdefault("sites", {})
                return raw
        except Exception:
            pass
        return {"last_success": 0, "sites": {}}

    def _write_fetch_state(self, state: Dict[str, object]) -> None:
        # 原子替换：这份状态会被刷流轮（休眠闸、单站周期）和抓种轮同时读，
        # 直接 write_text 是先截断再写，撞上读的瞬间会读到半份 JSON —— 读侧把解析
        # 失败当成「没有状态」，最长休眠闸与单站抓种周期会一起静默失效一轮。
        path = self._state_path()
        tmp = path.with_suffix(".json.tmp")
        try:
            tmp.write_text(
                json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(tmp, path)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"写抓种状态失败（不影响抓种）: {e}")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def fetcher(self):
        """
        抓取种子，并进行存储
        """
        config = self._config
        sites = enabled_sites(config.sites)
        brush = config.brush
        # 只抓参与刷流的站点：target_sites 为空表示全部站点（target_none=True 表示一个都不刷）
        # 键是站点域名，站点改名不影响选择（同时也兼容存量按站点名存的写法）
        target = {str(n) for n in (getattr(brush, "target_sites", None) or []) if str(n).strip()}
        if bool(getattr(brush, "target_none", False)):
            logger.info("「参与刷流的站点」一个都没开，本轮跳过抓种")
            sites = []
        elif target:
            before = len(sites)
            sites = filter_target_sites(target, sites)
            logger.info(
                f"已按「参与刷流的站点」筛选：配置 {before} 个站点，本次只处理 {len(sites)} 个"
                f"（{'、'.join(s.name for s in sites) or '无'}）"
            )
        # 抓种轮值：两个及以上站点时，每个抓种周期只抓一个站，按配置顺序轮流。
        # 只影响「这一轮抓谁的种」，候选库里其它站的旧种子仍然可以参与下载位轮值。
        rotate_fetch = bool(getattr(brush, "site_rotate_fetch", False))

        # 没有可抓站点时要说清楚原因，不能继续走到配额分支里被误报成「站点配额已满」。
        if not sites:
            msg = "没有可抓取的站点（未启用任何站点，或「参与刷流的站点」为空/未匹配到）"
            logger.info(msg)
            self._write_fetch_round(0, [], rotate_fetch, skipped=msg)
            return

        # ---- 抓种前的站点配额闸门（体积 + 每日加种）----
        # 已经满额的站点，这一轮连抓种都不抓：抓回来也只会被加种阶段的配额挡掉，
        # 白占站点请求、白占候选库，还容易把「候选很多但加不进去」误解成配置有问题。
        sites, full_sites, quota_limits = self._split_by_quota(sites, brush)
        if full_sites:
            logger.info(
                "站点体积配额已满，本轮不抓这些站：" + "、".join(
                    f"{x['name']} {x['used_gb']}/{x['cap_gb']}GiB" for x in full_sites
                ) + "（腾出空间后自动恢复）"
            )
        # 每日加种配额同理：近 24 小时已经加满的站，这一轮不再请求站点
        daily_limits = site_daily_limits(self._config)
        daily_full: List[Dict[str, object]] = []
        if daily_limits and sites:
            used_map = site_daily_used([s.name for s in sites if s.name in daily_limits])
            keep_sites = []
            for s in sites:
                limit = int(daily_limits.get(s.name, 0) or 0)
                used = int(used_map.get(s.name, 0) or 0)
                if limit > 0 and used >= limit:
                    daily_full.append({"name": s.name, "used": used, "limit": limit})
                else:
                    keep_sites.append(s)
            sites = keep_sites
            if daily_full:
                logger.info(
                    "站点每日加种配额已满，本轮不抓这些站：" + "、".join(
                        f"{x['name']} 近24h {x['used']}/{x['limit']} 个" for x in daily_full
                    ) + "（额度过期后自动恢复）"
                )
        # 配额已满、本轮根本没去抓的站点也要留痕，不然界面上像「这站凭空消失了」
        skipped_rows: List[Dict[str, object]] = [
            {"name": x["name"], "count": 0, "ok": True, "error": "", "skipped": "体积配额已满"}
            for x in full_sites
        ] + [
            {"name": x["name"], "count": 0, "ok": True, "error": "", "skipped": "每日配额已满"}
            for x in daily_full
        ]
        if not sites:
            parts = []
            if full_sites:
                parts.append("体积配额已满：" + "、".join(
                    f"{x['name']} {x['used_gb']}/{x['cap_gb']}GiB" for x in full_sites))
            if daily_full:
                parts.append("每日配额已满：" + "、".join(
                    f"{x['name']} 近24h {x['used']}/{x['limit']} 个" for x in daily_full))
            msg = "站点配额已满，本轮跳过抓种（" + "；".join(parts) + "）"
            self._write_fetch_round(0, skipped_rows, rotate_fetch, skipped=msg)
            return

        logger.info(
            f"开始抓取PT站点种子，本轮候选站点 {len(sites)} 个"
            f"（促销类型:{'/'.join(brush.promotions)}，排除H&R:{brush.exclude_hr}）"
        )
        state = self._read_fetch_state()
        now_ts = time.time()
        # ---- 最长休眠闸门 ----
        # 断网/站点挂了几小时再恢复时，RSS 和列表页里会堆着这段时间的全部新种，
        # 一次全抓进候选库会被下一轮刷流一口气加进下载器。这里直接整轮丢弃。
        try:
            guard_minutes = int(getattr(brush, "fetch_max_sleep_minutes", 0) or 0)
        except Exception:
            guard_minutes = 0
        try:
            last_success = float(state.get("last_success") or 0)
        except (TypeError, ValueError):
            # fetch_state.json 是会被手改、也会被旧版本写过的文件。以前这里直接
            # float() 在 try 外，一个 "2026-12-28 10:00" 之类的脏值就让整轮抓种抛异常：
            # 本轮一颗种都抓不到，而且 _write_fetch_round 也执行不到，
            # 仪表盘「本轮抓取站点」会一直停在上一次的内容上。
            last_success = 0.0
        if guard_minutes > 0 and last_success:
            idle_minutes = (now_ts - last_success) / 60
            if idle_minutes > guard_minutes:
                msg = (
                    f"上次成功抓种距今 {idle_minutes:.0f} 分钟，超过「最长休眠」{guard_minutes} 分钟："
                    f"本轮抓到的种子全部丢弃，只更新时间戳，避免一次性涌入把下载位挤爆"
                )
                logger.warning(msg)
                state["last_success"] = now_ts
                self._write_fetch_state(state)
                self._write_fetch_round(0, skipped_rows, rotate_fetch, skipped=msg)
                return
        # ---- 单站抓种周期覆盖 ----
        # 站点 options 里填了 fetch_interval（分钟）就以它为准，没到点这轮先不抓这个站。
        # 有的站对抓取频率很敏感（M-Team 有流控、CHD 不支持并发），统一按全局周期抓不合适。
        raw_sites = state.get("sites")
        # 不是 dict（被人改成 list / 字符串 / null）就当成空：dict("abc") 会抛异常，
        # 同样会把整轮抓种打断在 try 之外。
        site_state = dict(raw_sites) if isinstance(raw_sites, dict) else {}
        skipped_sites: List[str] = []
        skipped_names: List[str] = []
        picked = []
        for s in sites:
            try:
                interval = int((getattr(s, "options", None) or {}).get("fetch_interval") or 0)
            except (TypeError, ValueError):
                interval = 0
            try:
                last = float(site_state.get(s.name) or 0)
            except (TypeError, ValueError):
                # 单站记录脏了只影响这一站：当成「从没抓过」，本轮照常抓，
                # 不要让它把整轮（含其它站点）一起带崩。
                last = 0.0
            if interval > 0 and last and (now_ts - last) < interval * 60:
                skipped_sites.append(f"{s.name}（上次 {(now_ts - last) / 60:.0f} 分钟前 / 周期 {interval} 分钟）")
                # 留痕的站点名直接记下来：以前是回头从上面这串文案里按「（」切开取名字，
                # 站点名本身带全角括号时会被截断，仪表盘上就多出一条对不上站点的记录
                skipped_names.append(str(s.name))
                continue
            picked.append(s)
        if skipped_sites:
            logger.info("按站点抓种周期跳过：" + "、".join(skipped_sites))
            skipped_rows.extend(
                {"name": name, "count": 0, "ok": True, "error": "", "skipped": "未到抓种周期"}
                for name in skipped_names
            )
        sites = picked
        # 抓种轮值：两个及以上「本轮可抓」的站点时，一个抓种周期只抓一个，按配置顺序轮流。
        # 必须放在单站周期过滤之后：否则被轮到的站恰好没到自己的周期，这一轮就空转，
        # 轮值游标却已经前进，多站 + 单站周期并存时会有站点长期轮不到。
        if rotate_fetch and len(sites) > 1:
            start = _rotation_start("fetch", len(sites))
            total = len(sites)
            sites = [sites[start]]
            logger.info(
                f"多站点抓种轮值：本轮只抓 {sites[0].name}"
                f"（第 {start + 1}/{total} 个，共 {total} 个可抓站点轮流）"
            )
        elif not sites:
            msg = "本轮没有到抓种周期的站点"
            if skipped_sites:
                msg += "：" + "、".join(skipped_sites)
            logger.info(msg)
            self._write_fetch_round(0, skipped_rows, rotate_fetch, skipped=msg)
            return
        count = 0
        # 每站记「这一站真正抓完的时刻」，不能统一用本轮开始时间 now_ts：
        # 一轮 18 站串起来跑，最后一站往往比 now_ts 晚十几分钟（瓷器 200 条实测一轮 ~20 分钟），
        # 拿轮次开始时间当该站上次抓种时间，站点自己的 fetch_interval 会被算短、提前放行，
        # 「最长休眠」闸门也会把本程序自己的耗时当成站点失联时长，误丢整轮候选。
        ok_sites: List[Tuple[str, float]] = []
        # 配额已满 / 未到周期的站点都留痕，不然界面上像「这站凭空消失了」
        site_rows: List[Dict[str, object]] = list(skipped_rows)
        for site in sites:
            logger.info(f'开始处理站点:{site.name}, 正在初始化抓取器...')
            torrent_fetcher = None
            site_count = 0
            site_failed = 0
            site_ids: List[str] = []
            ok = True
            error = ""
            try:
                # 抓种也用「该站实际生效的策略」：站点在 options 里单独写了促销/H&R/免费剩余时，
                # 这里若照抄全局值，站点允许的种子会在抓种这一步就被丢掉，选种那边再也看不到，
                # 「站点覆盖全局」等于只在选种阶段成立一半。
                site_promos, site_exclude_hr, site_min_free = site_filter_policy(site, brush)
                torrent_fetcher = TorrentFetch(
                    site,
                    promotions=site_promos,
                    exclude_hr=site_exclude_hr,
                    min_free_hours=site_min_free,
                )
                # 已经刷过的种子不会再被选中：告诉适配器别为它们再读详情页。
                # 不这么做，RSS 站点每轮都要把整页 50 条详情重新核对一遍（约 3 秒一条）。
                torrent_fetcher.set_skip_detail_ids(self._brushed_torrent_ids(site.name))
                for torrent in torrent_fetcher.free_torrents:
                    logger.info(
                        f"从{site.name}抓取到种子: {torrent.name}, 促销: {torrent.promotion}, "
                        f"H&R: {'是' if torrent.hit_and_run else '否'}, 大小: {torrent.size/1024/1024:.2f} MiB, "
                        f"做种数: {torrent.seeders}, 下载数: {torrent.leechers}, 评分: {torrent.score}"
                    )
                    # 单条入库失败只丢这一条：唯一键冲突、等锁超时、字段异常都不该把本站
                    # 剩下的候选一起赔掉（以前一条抛异常，整站被标「抓取失败」，同批几十条
                    # 正常种子都进不了候选池，而且每 10 分钟重复一次）。
                    try:
                        self._insert_or_update_torrent(torrent)
                    except Exception as e:  # noqa: BLE001
                        site_failed += 1
                        if site_failed <= 3:
                            logger.warning(
                                f"种子入库失败，跳过这一条（{site.name} / {torrent.id}）: {e}"
                            )
                        continue
                    site_ids.append(str(torrent.id))
                    site_count += 1
                    count += 1
                if site_failed:
                    logger.warning(f"站点{site.name}有 {site_failed} 条种子入库失败，已跳过")
                logger.info(f"站点{site.name}处理完成，已抓取{site_count}个种子")
            except Exception as e:
                # 单个站点出错不拖垮其它站
                ok = False
                error = str(e)[:120]
                logger.error(f"站点{site.name}抓取失败，跳过：{e}")
            finally:
                if torrent_fetcher is not None:
                    torrent_fetcher.close()
            # 每站都要留痕（包括 0 个和抓失败的）：仪表盘「本轮抓取站点」直接读这份
            site_rows.append({"name": site.name, "count": site_count, "ok": ok, "error": error})
            if ok:
                ok_sites.append((site.name, time.time()))
            # 填了 RSS 的站点：记下本轮 RSS 条目，刷流选种只从这批里挑（cookie 只负责读详情）。
            # 抓取成功但这一轮 RSS 为空，也要写空轮次：否则会一直沿用上一轮旧条目，
            # 把已经下架/过期的 RSS 种子当成新候选重新加进来。
            # 例外：RSS 被站点限流 / 解析失败 / 全部请求失败时，适配器会把 rss_round_ok 置 False，
            # 这时必须保留上一轮记录 —— 一次网络抖动不该让该站这个周期一个候选都没有。
            if not _site_uses_rss(site):
                continue
            round_ok = bool(getattr(torrent_fetcher, "rss_round_ok", True))
            if rss_round_should_write(ok, round_ok, site_ids):
                # 站点抓到一半断掉（某条脏数据、详情取链异常）时 ok=False，但前面已经入库的
                # 条目是这一轮真实 RSS 条目：不记进轮次的话，它们会「库里有、白名单没有」，
                # 选种阶段永远看不见，等于白抓。所以有入库条目就照记（空轮次语义不受影响）。
                self._write_rss_round(site, site_ids, keep_names=[str(s.name) for s in (config.sites or [])])
                if not round_ok or not ok:
                    reason = str(getattr(torrent_fetcher, "rss_empty_reason", "") or "").strip()
                    logger.warning(
                        f"站点{site.name} 本轮 RSS 未完整取到"
                        + (f"（{reason}）" if reason else "")
                        + f"，但已入库 {len(site_ids)} 条，先按这批记轮次"
                    )
            else:
                site_rows[-1]["skipped"] = (
                    "RSS 被限流或没取到列表，保留上一轮条目" if ok else "抓取异常，保留上一轮条目"
                )
                reason = str(getattr(torrent_fetcher, "rss_empty_reason", "") or "").strip()
                site_rows[-1]["rss_note"] = reason
                logger.warning(
                    f"站点{site.name} 本轮 RSS 没取到有效列表（限流/解析失败"
                    + (f"：{reason}" if reason else "")
                    + f"），保留上一轮 {len(_load_rss_round().get(str(site.name), {}).get('ids') or [])} 条不覆盖"
                )
        logger.info(f"抓取PT站点种子完成，本轮共抓取到{count}个种子")
        # 记下各站本次抓取时间（单站周期要用），并更新「上次成功抓种」时间（休眠闸门要用）。
        # 只有真的抓成功才更新 last_success：一直失败说明站点或网络有问题，不能算「醒着」。
        # 时间取「各站抓完的时刻」与「整轮结束时刻」：一轮本身可能跑几十分钟，
        # 用轮次开始时间会把单站周期算短、把休眠时长算长（见上面 ok_sites 的注释）。
        for name, done_ts in ok_sites:
            site_state[name] = done_ts
        state["sites"] = site_state
        if ok_sites:
            state["last_success"] = time.time()
        self._write_fetch_state(state)
        self._write_fetch_round(count, site_rows, rotate_fetch)
        self._notify_fetch_problems(site_rows)

    @staticmethod
    def _notify_fetch_problems(site_rows: List[Dict[str, object]]) -> None:
        """抓种阶段有站点失败时推一条通知。

        仪表盘的「本轮抓取站点」只在卡片上写「抓取失败」，具体原因（Cookie 失效、
        页面结构变了、被限流……）只在日志里；这里把原因一并推出去。
        - 整站抓取失败 → 带异常原因
        - RSS 站点没取到列表（限流/解析失败）→ 说明保留了上一轮条目
        同类型的同一批站点 6 小时内只提醒一次，避免站点挂掉后每个抓种周期都响。
        """
        problems: List[str] = []
        hard = 0
        for row in site_rows or []:
            name = str(row.get("name") or "未知站点")
            if row.get("ok") is False:
                problems.append(f"{name}：{str(row.get('error') or '抓取失败')[:100]}")
                hard += 1
            elif str(row.get("skipped") or "").startswith("RSS"):
                note = str(row.get("rss_note") or "").strip()
                problems.append(
                    f"{name}：RSS 没取到有效列表"
                    + (f"（{note[:80]}）" if note else "（限流或解析失败）")
                    + "，已保留上一轮条目"
                )
        if not problems:
            return
        try:
            from notify import notify_event

            names = sorted({p.split("：", 1)[0] for p in problems})
            blocks = problems[:10]
            if len(problems) > 10:
                blocks.append(f"…另有 {len(problems) - 10} 个站点异常")
            blocks.append("下一轮抓种会自动重试；一直失败请检查该站的 Cookie 与连通性。")
            notify_event(
                "site_error",
                f"站点抓种失败 {hard} 个" if hard else f"站点 RSS 取种异常 {len(problems)} 个",
                fields={"站点": "、".join(names)},
                blocks=blocks,
                level="warn",
                dedup_key=site_error_dedup_key("rss" if not hard else "fetch", names),
                dedup_seconds=6 * 3600,
            )
        except Exception as e:  # noqa: BLE001
            logger.debug(f"发送抓种失败通知失败（忽略）: {e}")

    def _write_fetch_round(self, total: int, sites: List[Dict[str, object]], rotated: bool,
                           skipped: str = "") -> None:
        """把本轮抓种结果落成 data/fetch_round.json，供仪表盘「本轮抓取站点」直接展示。

        刷流（挑种加种）和抓种是两个独立周期，所以这份记录带自己的时间戳；
        界面按「抓取时间」显示，避免把上一轮的抓种结果当成这一轮。
        """
        payload = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "total": int(total),
            "rotated": bool(rotated),
            "sites": sites,
        }
        if skipped:
            # 被休眠闸门整轮丢弃时留痕：仪表盘能直接看出「这轮为什么是 0」
            payload["skipped"] = skipped
        try:
            path = data_dir() / "fetch_round.json"
            # 原子替换：Web 端随时可能读它，直接 write_text 是先截断再写，
            # 撞上读的瞬间就拿到半份 JSON（仪表盘「本轮抓取站点」整块消失一轮）。
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as e:
            logger.warning(f"写抓种轮次记录失败（不影响抓种）: {e}")

    # ---- RSS 轮次记录：RSS 站点的种子来源只有 RSS ----
    #
    # 填了 RSS 的站点，列表页不再是来源，cookie 只负责逐条读详情页（促销/H&R/体积/做种）。
    # 所以选种也必须锁在「最近一轮 RSS 条目」里，否则会从候选库里翻出几周前的旧种，
    # 那些种子在站上早已没人做种、促销也过期了。

    def _brushed_torrent_ids(self, site_name: str) -> Set[str]:
        """该站点已经刷过的种子 id（RSS 抓种时跳过它们的详情页，省站点请求）。"""
        try:
            rows = TorrentDB.select(TorrentDB.torrent_id).where(
                (TorrentDB.site == str(site_name)) & (TorrentDB.brushed == True)  # noqa: E712
            )
            return {str(r.torrent_id) for r in rows if str(r.torrent_id or "").strip()}
        except Exception as e:  # noqa: BLE001
            logger.debug(f"读取已刷种子 id 失败（不影响抓种）: {e}")
            return set()

    def _write_rss_round(self, site: Any, ids: List[str], keep_names: Optional[Sequence[str]] = None) -> None:
        """记下某站最近一轮 RSS 的种子 id（按站点名存，同一站多份解析器也只有一份）。

        上一轮记录不再直接丢弃：RSS 站点的候选池就锁在这份 id 里，轮次一覆盖，上一轮
        「已经入库、但没抢到下载位 / 被选种条件挡下」的候选立刻从选种视野里消失，之后
        除非它又被 RSS 顶上来，否则永远选不到（实测：彩虹岛库里有 5 颗合格未刷候选、
        春天有 4 颗 7~22 分钟前发布且做种 ≤ 上限，全都不在本轮 id 里）。

        所以按「滚动窗口」合并：上一轮记录还在 ``RSS_ROUND_KEEP_MINUTES`` 分钟内就并进来
        （新条目在前，最多 ``RSS_ROUND_MAX_IDS`` 条），超过窗口的旧条目照旧自然过期。
        空轮次仍然清空（RSS 这一轮确实没有任何可下条目时不能翻旧账），语义不变。

        读改写整体加锁：抓种线程和网页端触发的抓取可能同时写这个文件，先读后写不加锁
        会把另一份刚写进去的站点条目覆盖掉（表现为「某一站刚抓的候选选不到」）。

        keep_names 传了配置里的全部站点名时，顺手把已从配置里删掉/改名的站点记录清掉：
        这些键不会再被任何站点命中（选种按当前站点名取），留着只会让文件越来越长。
        """
        path = _rss_round_file()
        now = datetime.now()
        new_ids = [str(i) for i in ids if str(i).strip()]
        keep = {str(n).strip() for n in (keep_names or []) if str(n).strip()}
        with _RSS_ROUND_LOCK:
            data: Dict[str, object] = {}
            try:
                if path.exists():
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        data = raw
            except Exception:
                data = {}
            if keep:
                dropped = [k for k in data if k not in keep and k != str(site.name)]
                for k in dropped:
                    data.pop(k, None)
                if dropped:
                    logger.info("RSS 轮次文件清理掉停用/改名站点的旧记录: " + "、".join(dropped[:8]))
            prev = data.get(str(site.name))
            merged = _merge_rss_round_ids(prev, new_ids, now)
            data[str(site.name)] = {
                "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                "ids": merged,
            }
            try:
                # 原子替换：刷流线程会同时读这个文件，直接 write_text 会先截断再写，
                # 撞上读的瞬间就会读到半份 JSON（被当成「没有轮次」而放开选种）。
                tmp = path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, path)
                logger.info(
                    f"RSS 轮次已记录：{site.name} 本轮 {len(new_ids)} 条"
                    + (f"（并入上一轮，合计 {len(merged)} 条）" if len(merged) > len(new_ids) else "")
                    + "，选种只在这批里挑"
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"写 RSS 轮次记录失败（不影响刷流）: {e}")

    def _insert_or_update_torrent(self, torrent: Torrent):
        updated_time = datetime.now()
        # 发布时间由适配器解析，解析不到就是 None——绝不能用入库时间顶替，
        # 否则「发布时间范围」会把刚入库的老种当成新种放过去。
        pub_time = getattr(torrent, "pub_time", None)
        hr_new = bool(getattr(torrent, "hit_and_run", False))
        try:
            hr_hours_new = float(getattr(torrent, "hr_hours", 0) or 0)
        except (TypeError, ValueError):
            hr_hours_new = 0.0
        logger.info(f"正在更新种子信息: 站点={torrent.site}, ID={torrent.id}, 名称={torrent.name}")
        # H&R 的两个字段故意不进 on_conflict 的更新字典：适配器拿不到详情页时给的是
        # (hit_and_run=False, hr_hours=0)，那是「没读到」，不是「站点说这颗不是 H&R」——
        # 详情页请求失败（登录墙/2FA/错误页）和「这颗已经刷过、跳过详情」都会走到这条。
        # 以前它们跟着无条件覆盖：一颗 72 小时的彩虹岛 H&R 种，下一轮抓种后库里就变成
        # 「非 H&R、0 小时」，低速/等不到下载/免费到期/保种总量这些规则按普通种照删，
        # 站点那边照样记 H&R 处罚。与上面 name/size 同一口径：读到的才写，而且只往保守方向写。
        TorrentDB.insert(name=torrent.name, site=torrent.site, torrent_id=torrent.id, leechers=torrent.leechers, seeders=torrent.seeders,
                         size=torrent.size, free_end_time=torrent.free_end_time, score=torrent.score,
                         promotion=torrent.promotion, hit_and_run=hr_new,
                         hit_and_run_hours=hr_hours_new,
                         pub_time=pub_time,
                         ).on_conflict(conflict_target=[TorrentDB.site, TorrentDB.torrent_id], update=dict(
                             updated_time=updated_time, leechers=torrent.leechers, seeders=torrent.seeders,
                             free_end_time=torrent.free_end_time, score=torrent.score,
                             promotion=torrent.promotion)).execute()
        # 已有的 H&R 标记不会被「没读到」清掉：只补写 True，时长只往大了写。
        if hr_new:
            try:
                (TorrentDB.update(hit_and_run=True)
                 .where((TorrentDB.site == torrent.site)
                        & (TorrentDB.torrent_id == torrent.id)
                        & (TorrentDB.hit_and_run != True))  # noqa: E712
                 .execute())
            except Exception as e:  # noqa: BLE001
                logger.warning(f"补写 H&R 标记失败（不影响入库）: {e}")
        if hr_hours_new > 0:
            try:
                (TorrentDB.update(hit_and_run_hours=hr_hours_new)
                 .where((TorrentDB.site == torrent.site)
                        & (TorrentDB.torrent_id == torrent.id)
                        & (TorrentDB.hit_and_run_hours < hr_hours_new))
                 .execute())
            except Exception as e:  # noqa: BLE001
                logger.warning(f"补写 H&R 时长失败（不影响入库）: {e}")
        # 名字和体积「有条件地」刷新，故意不放进 on_conflict 的更新字典：
        # 站点重新发布（改标题、改体积）时要跟着改，但这一轮解析失败拿到的
        # 空名字 / 0 体积绝不能写回库里——一旦覆盖，上一次解析正确的值就没了：
        # 「体积区间」会把大种当 0 字节放行、站点体积配额不把它算作占用、
        # 「包含/排除关键词」按空名字判，一直到这颗种子被删掉重抓才恢复。
        new_name = str(torrent.name or "").strip()
        try:
            new_size = int(torrent.size or 0)
        except (TypeError, ValueError):
            new_size = 0
        if new_name:
            try:
                (TorrentDB.update(name=torrent.name)
                 .where((TorrentDB.site == torrent.site)
                        & (TorrentDB.torrent_id == torrent.id)
                        & (TorrentDB.name != torrent.name))
                 .execute())
            except Exception as e:  # noqa: BLE001
                logger.debug(f"刷新候选名字失败（不影响入库）: {e}")
        if new_size > 0:
            try:
                (TorrentDB.update(size=new_size)
                 .where((TorrentDB.site == torrent.site)
                        & (TorrentDB.torrent_id == torrent.id)
                        & (TorrentDB.size != new_size))
                 .execute())
            except Exception as e:  # noqa: BLE001
                logger.debug(f"刷新候选体积失败（不影响入库）: {e}")
        # 老行 pub_time 为空（升级前的历史数据 / 上一轮没解析出来），这一轮拿到了就补上
        if pub_time:
            try:
                (TorrentDB.update(pub_time=pub_time)
                 .where((TorrentDB.site == torrent.site)
                        & (TorrentDB.torrent_id == torrent.id)
                        & (TorrentDB.pub_time.is_null(True)))
                 .execute())
            except Exception as e:  # noqa: BLE001
                logger.debug(f"补写发布时间失败（不影响主流程）: {e}")


def build_qb_clients(config) -> Tuple[List["QBittorrent"], Dict[str, "QBittorrent"], List[Tuple[str, str, str]]]:
    """按配置逐台建 qB 客户端：一台连不上只跳过它，别让整个服务/整轮任务起不来。

    `QBittorrent.__init__` 里就 `auth_log_in()`（还会建分类），下载器重启、改了密码、
    NAS 断网那一会儿都会直接抛异常。以前三个构造函数（QBTorrentService / BrushService /
    PtTorrentService._qbs）都是裸循环，于是「任意一台连不上」→ 构造就抛：
    定时任务整轮不做（catch_error 只留一条日志）、`/api/brush/idle` 直接 500，
    第 72/81 轮写在循环里的按台隔离根本执行不到。这里把「建客户端」也按台隔离。

    返回 (可用客户端列表, 别名→客户端, 失败明细 [(别名, 地址, 原因)])。
    """
    clients: List["QBittorrent"] = []
    by_alias: Dict[str, "QBittorrent"] = {}
    failures: List[Tuple[str, str, str]] = []
    if config is None:
        return clients, by_alias, failures
    category = getattr(getattr(config, "brush", None), "qb_category", "ptbrush")
    try:
        downloaders = list(config.downloader_list() or [])
    except Exception as e:  # noqa: BLE001
        logger.error(f"读取下载器配置失败：{e}")
        return clients, by_alias, failures
    for dl in downloaders:
        alias = (getattr(dl, "alias", "") or "").strip() or "默认"
        url = str(getattr(dl, "url", "") or "")
        try:
            client = QBittorrent(
                dl.url,
                dl.username,
                dl.password,
                dl.auth_type,
                dl.api_key,
                dl.save_path,
                category,
            )
        except Exception as e:  # noqa: BLE001
            reason = f"{type(e).__name__}: {str(e).splitlines()[0][:150]}" if str(e) else type(e).__name__
            failures.append((alias, url, reason))
            logger.warning(f"下载器「{alias}」（{url}）连不上，本次跳过这一台：{reason}")
            continue
        clients.append(client)
        by_alias[alias] = client
    return clients, by_alias, failures


def _notify_all_downloaders_down(failures: List[Tuple[str, str, str]]) -> None:
    """所有下载器都建不出客户端时推一条 system 通知（1 小时去重）。

    没有这条通知，进程会安静地什么都不做：刷流/删种/状态采集全部在构造阶段就退出，
    日志里只有一行 warning，用户在微信上什么也收不到——这正是「下载器挂了没人知道」的老毛病。
    """
    if not failures:
        return
    try:
        from notify import notify_event

        notify_event(
            "system",
            f"所有下载器都连不上（{len(failures)} 台）",
            fields={
                "下载器": "、".join(f"{a}（{u}）" for a, u, _r in failures)[:180],
                "错误": (failures[0][2] or "")[:150],
            },
            blocks=["刷流、删种、状态采集都会暂停，直到下载器恢复；可在「下载器」页测试连接"],
            level="error",
            dedup_key="qb_all_down",
            dedup_seconds=60 * 60,
        )
    except Exception as e:  # noqa: BLE001
        logger.debug(f"发送「下载器全连不上」通知失败（不影响任务）: {e}")


# 掉线下载器 WARNING 去重：一轮刷流里 seeding_pool 会被调用多次（删种 / 加种闸门 / 预览），
# 同一段掉线只报一次，否则一台长期关机的机器会把日志刷满同样的告警。
# 键是下载器地址 + 这一段的掉线起点，起点变了（恢复后又掉）会重新报一条。
_OFFLINE_WARNED = {}


# 从qb获取种子状态、以及下载器状态、 清理临近过期的种子
class QBTorrentService():

    def __init__(self):
        self._config = PTBrushConfig()
        # 多下载器：[[downloaders]] 每条建一个客户端，清理/瘦身要逐个下载器跑一遍；
        # 状态采集与限额判断仍以主下载器（列表第一条）为准。
        # 逐台建、连不上的跳过并记进 _qb_failures：构造函数不能因为一台掉线就整体抛出去，
        # 否则所有走 QBTorrentService 的接口与任务会一起失效。
        self._qbs, self._qb_of, self._qb_failures = build_qb_clients(self._config)
        self._qb = self._qbs[0] if self._qbs else None


    def fetch_qb_status(self):
        """采集 QB 采样：绑了多台下载器时按「合计」写一条。

        以前只采主下载器（self._qb）。站点可以各自绑下载器，副盘上跑满、
        主盘闲着的时候，仪表盘的上传/下载速度、累计流量、剩余空间全都不动，
        看着像整台机器没在传。现在逐台累加：单下载器时数值与以前完全一致，
        一台都问不到就不写样本（别拿 0 盖掉上一份真实采样）。
        """
        if not self._qbs:
            if self._qb_failures:
                # 全是「建客户端就失败」（下载器关着/密码错/网络断）：这不是「没配置」，
                # 白跑一轮还没人知道，必须发一条通知
                logger.warning(
                    "所有下载器都连不上，本次不写QB状态样本："
                    + "；".join(f"{a}（{u}）{r}" for a, u, r in self._qb_failures)
                )
                _notify_all_downloaders_down(self._qb_failures)
            else:
                logger.warning("没有配置任何下载器，跳过QB状态采集")
            return
        dlspeed = upspeed = up_total = dl_total = free_space = 0
        answered = 0
        errors = []
        for qb in self._qbs:
            try:
                st = qb.status
            except Exception as e:  # noqa: BLE001
                logger.warning(f"读取下载器状态失败，这一台本次跳过: {e}")
                errors.append((str(getattr(qb, "qb_url", "") or ""), f"{type(e).__name__}: {e}"))
                continue
            answered += 1
            dlspeed += int(st.dlspeed or 0)
            upspeed += int(st.upspeed or 0)
            up_total += int(st.up_total_size or 0)
            dl_total += int(st.dl_total_size or 0)
            free_space += int(st.free_space_size or 0)
        if not answered:
            logger.warning("所有下载器状态都读取失败，本次不写QB状态样本")
            self._notify_dashboard_status_failure(errors)
            return
        logger.info(
            f"正在记录QB状态（{answered} 台下载器合计）- 上传速度: {upspeed/1024/1024:.2f}MiB/s, "
            f"下载速度: {dlspeed/1024/1024:.2f}MiB/s, 剩余空间: {free_space/1024/1024/1024:.2f}GiB"
        )
        QBStatus.create(
            dlspeed=dlspeed,
            upspeed=upspeed,
            free_space_size=free_space,
            up_total_size=up_total,
            dl_total_size=dl_total,
        )

    @staticmethod
    def _notify_dashboard_status_failure(errors) -> None:
        """所有下载器都采不到状态时推一条 system 通知。

        以前这里只写一句 warning：任务本身没抛异常，`catch_error` 的任务级故障通知
        也就不会触发，于是 qB 掉线/改端口/改密码之后，仪表盘的速度与剩余空间停在
        最后一次成功采样上，用户那边一条消息都收不到（「仪表盘失败也要通知」正是
        这个场景）。这里按 1 小时去重推一条，system 事件吃 RATE_LIMIT_BYPASS，
        不会被加种量挤掉；通知自身出错只写 debug，绝不影响采样任务。
        """
        try:
            from notify import notify_event

            rows = list(errors or [])
            blocks = [f"{url or '下载器'}：{msg[:120]}" for url, msg in rows[:5]]
            if len(rows) > 5:
                blocks.append(f"…另有 {len(rows) - 5} 台下载器失败")
            blocks.append("仪表盘的速度、累计流量与剩余空间会停在最后一次成功采样，检查 qB 是否在线、地址/账号/API Key 是否被改过")
            notify_event(
                "system",
                f"仪表盘数据采集失败：{len(rows) or 1} 台下载器都连不上",
                fields={"下载器": f"{len(rows) or 1} 台", "影响": "仪表盘停止更新"},
                blocks=blocks,
                level="error",
                dedup_key="dashboard_status_fail",
                dedup_seconds=60 * 60,
            )
        except Exception as e:  # noqa: BLE001
            logger.debug(f"发送仪表盘采集失败通知失败（不影响采样任务）: {e}")

    @staticmethod
    def _record_deletion(torrent, reason, rule="", detail=""):
        """记一条删种记录，仪表盘的「删种记录」模块读的就是这张表。"""
        # 去重窗口的占位时间。写库失败时要把它撤掉：以前占位在写库之前就落下，
        # 一次 SQLite 写锁失败就让这颗种子白占 3 分钟窗口，同一颗再被另一条规则删掉时
        # 记录直接丢掉，仪表盘和历史里都看不到这次删种。
        mark_at = None
        mark_hash = ""
        try:
            # 「刷流」和「删种与状态检查」两个任务每 10 分钟会在同一秒撞在一起，
            # 两边都读到同一份种子列表，会把同一个种子记两遍（22:49:36 的 Matilda
            # 就是两条只差 1 毫秒的记录）。这里按 hash 做 3 分钟去重。
            h = str(getattr(torrent, "hash", "") or "")
            if h:
                now = time.time()
                with _DELETED_LOCK:
                    last = _DELETED_RECENT.get(h)
                    if last and now - last < 180:
                        return
                    _DELETED_RECENT[h] = now
                    mark_at, mark_hash = now, h
                    for k, v in list(_DELETED_RECENT.items()):
                        if now - v > 600:
                            _DELETED_RECENT.pop(k, None)
            BrushDelRecord.create(
                hash=str(getattr(torrent, "hash", "") or ""),
                # qB 里的名字带 __meta.站点.id.endTime.时间 后缀，记录里只留干净名
                name=str(getattr(torrent, "name", "") or "").split("__meta.")[0][:200],
                site=str(getattr(torrent, "site", "") or ""),
                torrent_id=str(getattr(torrent, "torrent_id", "") or ""),
                size=int(getattr(torrent, "total_size", 0) or getattr(torrent, "size", 0) or 0),
                uploaded=int(getattr(torrent, "up_total_size", 0) or 0),
                ratio=float(getattr(torrent, "ratio", 0) or 0),
                seeding_time=int(getattr(torrent, "seeding_time", 0) or 0),
                reason=str(reason or "")[:100],
                rule=str(rule or "")[:40],
                detail=str(detail or "")[:500],
            )
            # 通知：所有删种路径最终都会走到这里（条件删种、慢车黑车、免费到期、
            # Tracker 报错、站点删种、手动清理），在这里发一次就不会漏；
            # 一轮里几十颗由合并窗口攒成一条，用户看到的是「自动删种（N 条）」。
            try:
                from notify import notify_event

                size_gb = (int(getattr(torrent, "total_size", 0) or getattr(torrent, "size", 0) or 0)) / 1024 ** 3
                notify_event(
                    "delete",
                    f"删种：{str(reason or '未知原因')[:40]}",
                    fields={
                        "站点": str(getattr(torrent, "site", "") or "未知"),
                        "原因": str(reason or "")[:60],
                        "体积": f"{size_gb:.1f} GiB",
                        "做种": f"{int(getattr(torrent, 'seeding_time', 0) or 0) / 3600:.1f} h",
                        "分享率": f"{float(getattr(torrent, 'ratio', 0) or 0):.2f}",
                    },
                    blocks=[str(getattr(torrent, "name", "") or "").split("__meta.")[0][:90]],
                )
            except Exception as e:  # noqa: BLE001
                logger.debug(f"发送删种通知失败（不影响删种）: {e}")
        except Exception as e:  # noqa: BLE001
            if mark_at is not None:
                # 写库没成功：撤掉这次占位，让下一轮（或另一条规则）还能记这条删种。
                # 只在占位仍是自己写的那个时间戳时才撤，避免把别的线程刚占的名额删掉。
                with _DELETED_LOCK:
                    if _DELETED_RECENT.get(mark_hash) == mark_at:
                        _DELETED_RECENT.pop(mark_hash, None)
            logger.warning(f"记录删种记录失败: {e}")

    def brush_site_names(self):
        """qB 里当前还挂着刷流种的站点名（中文站名），给「正在执行的刷流站点」用。"""
        names = set()
        for qb in self._qbs:
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                # 一台掉线不影响其它台上的刷流站点照样显示在「正在执行」里
                logger.warning(f"读取下载器种子失败，刷流站点名跳过该下载器: {e}")
                continue
            for t in torrents:
                if getattr(t, "site", ""):
                    names.add(str(t.site))
        return sorted(names)

    # ------------------------------------------------------------ 站点标签
    @staticmethod
    def _tags_of(info: dict) -> Set[str]:
        raw = str((info or {}).get("tags") or "")
        return {x.strip() for x in raw.split(",") if x.strip()}

    def _site_by_hash(self, hashes: List[str]) -> Dict[str, str]:
        """infohash → 站点名。优先 seedmeta（加种时写的最准），查不到再按种子名兜底。

        返回的键统一是小写（`hash_key`）：seedmeta 里 hash 的大小写不统一，查询按
        「原值 + 小写 + 大写」三种形态一起 IN，取值一律用 `hash_key(键)`，调用方也一样。
        """
        mapping: Dict[str, str] = {}
        for chunk in [hashes[i:i + 200] for i in range(0, len(hashes), 200)]:
            try:
                for row in SeedMeta.select().where(SeedMeta.hash.in_(hash_variants(chunk))):
                    if row.site:
                        mapping[hash_key(row.hash)] = str(row.site)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"按 hash 读站点映射失败（补标签继续）: {e}")
        return mapping

    def _site_by_tracker(self, qb, hashes: List[str]) -> Dict[str, str]:
        """infohash → 站点名，按 tracker 域名匹配配置里的站点。

        两种来源，自定义规则优先：
        1. 下载器页填的「Tracker 域名映射规则」（tracker 主机 → 站点域名，目标站点必须在站点管理里存在）
        2. 规则没命中时按 tracker 的 announce 域名后缀自动匹配：
           tracker.totheglory.im → totheglory.im
        """
        mapping: Dict[str, str] = {}
        try:
            # 域名键不能只取显式 domain：手写 config.toml / 老配置里通常只有 base_url
            # （甚至只有 rss_url），那样 d 会是空串、整站被后面的过滤丢掉，
            # 「tracker.totheglory.im → totheglory.im」这条自动匹配就永远不生效，
            # 老种子与手工种的站点标签一直补不上（仪表盘按标签统计做种数/量少算）。
            sites = []
            for s in enabled_sites(self._config.sites):
                raw_domain = (
                    getattr(s, "domain", "")
                    or getattr(s, "base_url", "")
                    or first_rss_url(getattr(s, "options", None) or {})
                )
                d = _norm_domain(site_domain_of(raw_domain) or raw_domain)
                if d:
                    sites.append((str(s.name), d))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"读取站点配置失败，跳过 tracker 兜底: {e}")
            return mapping
        sites = [(n, d) for n, d in sites if d]
        try:
            rules = parse_tracker_map((self._config.tracker_map.rules if self._config.tracker_map else "") or "")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"解析自定义 tracker 映射规则失败: {e}")
            rules = {}
        all_sites = list(self._config.sites or [])
        for h in hashes:
            try:
                trackers = qb.qb.torrents_trackers(h) or []
            except Exception:  # noqa: BLE001
                continue
            for tr in trackers:
                url = str((tr or {}).get("url") or "")
                # 只认 http(s) 会把 udp:// 的 announce 整批跳过：不少站的主 tracker 就是
                # udp，这些种子的站点标签永远补不上，仪表盘按标签统计的做种数/做种量跟着少算。
                # 统一走 _tracker_host（urlsplit 支持 udp），DHT/PeX 这类伪 tracker
                # 取不到主机名，自然被过滤掉。
                host = self._tracker_host(url)
                if not host:
                    continue
                # 先看自定义规则：命中就直接用规则映射出的站点标签
                custom = resolve_tracker_site(host, rules, all_sites) if rules else ""
                if custom:
                    mapping[h] = custom
                    break
                for name, domain in sites:
                    if host == domain or host.endswith("." + domain):
                        mapping[h] = name
                        break
                if h in mapping:
                    break
        return mapping

    @staticmethod
    def _meta_suffix_site(raw_name: str) -> Tuple[str, str]:
        """老命名「原名__meta.<站点>.<种子ID>.<免费截止>」里拆出 (原名, 站点)。

        1.3.x 之前加种时会把这串后缀拼进种子名，后缀里的站点是加种时写死的，
        比「按名字到库里反查」准（同一部剧在两个站同名的情况很常见）。没有后缀
        就返回 (原名, "")，调用方继续走别的来源。
        """
        raw = str(raw_name or "")
        if "__meta." not in raw:
            return raw, ""
        base, _, rest = raw.partition("__meta.")
        site = rest.split(".")[0].strip()
        return base.strip(), site

    @staticmethod
    def _name_site_map(rows) -> Dict[str, str]:
        """(种子名, 站点) 列表 → 种子名到站点的映射，**同名跨站的不给结论**。

        以前是 `setdefault`：同一部剧在两个站同名时，谁先扫到就用谁的站点，
        剩下的那些种子会被打上错站的标签——做种数/做种量按错站统计，站点体积
        配额也跟着错站算（一站看着满了、另一站还是空）。现在同名跨站的名字
        直接从映射里剔掉，让调用方走 tracker 兜底（那里按 announce 域名判，是准的）。
        """
        seen: Dict[str, Set[str]] = {}
        for name, site in rows or []:
            key = str(name or "")
            value = str(site or "")
            if not key or not value:
                continue
            seen.setdefault(key, set()).add(value)
        return {name: next(iter(sites)) for name, sites in seen.items() if len(sites) == 1}

    def sync_site_tags(self) -> int:
        """把 qB 里缺站点标签的种子补上标签，返回补标数量。

        「本轮加种」会直接带标签；老种子（1.3.x 之前加的、或手工加进分类的）没有标签，
        仪表盘按标签统计做种数/做种量就会漏算，所以定时扫一遍补齐。
        站点来源：老命名的 __meta 后缀 > seedmeta 的 hash 映射 > 种子名在库里反查
        （同名跨站不给结论）> tracker 域名兜底。
        已经有「站点名标签」的种子一律不再动：用户自己打的其他标签不算数（仍然要补），
        但已有站名标签的（含同一颗种子跨站辅种）不再加第二个，避免做种数与体积双计。
        """
        if not self._qbs:
            return 0
        total = 0
        for qb in self._qbs:
            try:
                infos = [i for i in (qb.qb.torrents_info(category=qb.category) or []) if i.get("hash")]
            except Exception as e:  # noqa: BLE001
                logger.warning(f"补站点标签时读取种子列表失败: {e}")
                continue
            if not infos:
                continue
            hash_map = self._site_by_hash([str(i.get("hash")) for i in infos])
            # 老命名后缀：`原名__meta.<站点>.<ID>.<截止>` 里的站点是加种时写死的，最准
            suffix_site: Dict[str, str] = {}
            for i in infos:
                base, site = self._meta_suffix_site(i.get("name"))
                if base and site:
                    suffix_site[str(i.get("hash"))] = site
            # 名字兜底：老种子没进 seedmeta 时，用库里的种子名反查站点
            by_name: Dict[str, str] = {}
            try:
                names = [self._meta_suffix_site(i.get("name"))[0] for i in infos]
                names = [n for n in names if n]
                if names:
                    rows = []
                    for chunk in [names[i:i + 200] for i in range(0, len(names), 200)]:
                        for row in TorrentDB.select(TorrentDB.name, TorrentDB.site).where(TorrentDB.name.in_(chunk)):
                            rows.append((str(row.name), str(row.site or "")))
                    # 同名跨站时不给结论（以前 setdefault 谁先扫到用谁，会打错站标签）
                    by_name = self._name_site_map(rows)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"按种子名反查站点失败（补标签继续）: {e}")

            unresolved: List[str] = []
            site_of: Dict[str, str] = {}
            tagged: Dict[str, Set[str]] = {}
            # 「已经有标签」要按「已经有站点名标签」算：用户自己给种子打的标签
            # （保护、film、中字…）也占着 tags 字段，以前只要 tags 非空就不再走
            # tracker 兜底，这些种子永远补不上站点标签，仪表盘按标签统计的
            # 做种数/做种量会一直漏算它们。
            # 反过来，已经有站点名标签的（含跨站辅种）不再加第二个：同一颗种子
            # 挂两个站名，做种数和体积会在两站各算一遍，站点体积配额也会双计。
            known_sites = {str(getattr(s, "name", "") or "") for s in (self._config.sites or [])}
            known_sites.discard("")
            for i in infos:
                h = str(i.get("hash"))
                tags = self._tags_of(i)
                tagged[h] = tags
                if tags & known_sites:
                    continue
                site = (suffix_site.get(h) or hash_map.get(hash_key(h))
                        or by_name.get(self._meta_suffix_site(i.get("name"))[0]) or "")
                if site:
                    site_of[h] = site
                else:
                    unresolved.append(h)
            if unresolved:
                # 只对「还没有站点名标签、且前两步没查到」的种子看 tracker，
                # 避免每轮几百次请求
                site_of.update(self._site_by_tracker(qb, unresolved))
                if unresolved:
                    logger.info(f"tracker 兜底解析站点：{len(unresolved)} 颗待查，命中 "
                                f"{sum(1 for h in unresolved if h in site_of)} 颗")

            grouped: Dict[str, List[str]] = {}
            for h, site in site_of.items():
                if not site or site in tagged.get(h, set()):
                    continue
                if tagged.get(h, set()) & known_sites:
                    continue
                grouped.setdefault(site, []).append(h)
            for site, hashes in grouped.items():
                try:
                    qb.qb.torrents_add_tags(tags=site, torrent_hashes=hashes)
                    total += len(hashes)
                    logger.info(f"给 {len(hashes)} 颗种子补站点标签「{site}」")
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"补站点标签「{site}」失败（{len(hashes)} 颗）: {e}")
        return total

    def seeding_by_site_tag(self) -> Dict[str, Dict[str, int]]:
        """按 qB 站点标签统计做种数/做种量（只认已完成、正在做种的种子）。

        返回 {站点名: {"seeding": 个数, "seeding_size": 字节}}。标签取 qB 的 tags 字段，
        没有标签的种子不计入——老种子由 sync_site_tags 定时补齐。
        """
        result: Dict[str, Dict[str, int]] = {}
        for qb in self._qbs:
            try:
                infos = qb.qb.torrents_info(category=qb.category) or []
            except Exception as e:  # noqa: BLE001
                logger.warning(f"按标签统计做种失败: {e}")
                continue
            for i in infos:
                progress = float(i.get("progress") or 0)
                # 阈值与 qbittorrent 的「完成判定」一致：qB 会把「未选中文件 / 边界校验」
                # 的种子 progress 压到 0.9999，按 < 1.0 判就永远不算做种，这些种子在
                # 仪表盘按标签的做种数/做种量里一直是漏的（做种体积因此偏小）。
                if progress < 0.9999:
                    continue
                size = int(i.get("total_size") or i.get("size") or 0)
                for tag in self._tags_of(i):
                    agg = result.setdefault(tag, {"seeding": 0, "seeding_size": 0})
                    agg["seeding"] += 1
                    agg["seeding_size"] += size
            # 统计里带上标签清单，方便调用方区分「站名标签」和用户自己的其它标签
        return result

    # ------------------------------------------------------ 删种闸门（1.3.6）
    # 三件事：① 保护名单（标签/分类）② 删种时间窗 ③ 分享率口径

    def _keep_tokens(self) -> Set[str]:
        """「保护标签/分类」拆成集合：逗号、分号、顿号、空白都当分隔符，统一转小写。"""
        raw = str(getattr(self._config.brush, "keep_tags", "") or "")
        return {x.strip().lower() for x in re.split(r"[,，;；、\s]+", raw) if x.strip()}

    @classmethod
    def _is_protected(cls, torrent, tokens: Set[str]) -> bool:
        """qB 标签或分类命中保护名单 → 这颗种子不参与任何自动删种。

        标签用逗号拆（qB 返回的就是逗号串），分类单独比一次：用户习惯两种都写，
        分不清该填哪个时随便填一个都能生效。
        """
        if not tokens:
            return False

        def _field(key: str) -> str:
            # qbittorrent-api 的对象和 torrents_info 的 dict 都支持，别写两套判定
            if isinstance(torrent, dict):
                return str(torrent.get(key) or "")
            return str(getattr(torrent, key, "") or "")

        tags = {x.strip().lower() for x in _field("tags").split(",") if x.strip()}
        if tags & tokens:
            return True
        return _field("category").strip().lower() in tokens

    def _in_delete_window(self) -> bool:
        """现在是否在「删种时间窗」内；没配窗口就是全天都可以删。"""
        raw = str(getattr(self._config.brush, "delete_window", "") or "").strip()
        if not raw:
            return True
        try:
            ranges = parse_time_ranges(raw)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"删种时间窗配置无法解析，按全天处理: {raw}（{e}）")
            return True
        if not ranges:
            return True
        now = datetime.now().time()
        return any(start <= now <= end for start, end in ranges)

    def _effective_ratio(self, torrent) -> float:
        """按配置的口径算分享率。

        download = 上传 / 下载（qB 自带的 ratio，最常用）；
        size     = 上传 / 种子体积（贴近站点「保种考核」的口径：要求的是上传量占体积的比例）。
        """
        mode = str(getattr(self._config.brush, "ratio_mode", "download") or "download").lower()
        if mode == "size":
            size = float(getattr(torrent, "total_size", 0) or getattr(torrent, "size", 0) or 0)
            if size > 0:
                return float(getattr(torrent, "up_total_size", 0) or 0) / size
        return float(getattr(torrent, "ratio", 0) or 0)

    @single_flight("clean_by_slow_speed")
    def clean_by_slow_speed(self):
        """
        低速下载持续 N 分钟就删（独立阈值，只按本规则的 slow_delete_speed 判断；只看下载侧，不涉及上传）

        两类都算「下不动」：
        - 速度低于 slow_delete_speed（MiB/s）并持续 N 分钟；
        - 一直卡在等待/排队状态（界面显示「等待」）持续 N 分钟还没动起来
          （用户手动暂停/停止的不算：那是「先别下」，不是「下不动」）。
        填 0 分钟或阈值填 0 都表示关闭。H&R 种子跳过（删了要挨站点处罚）。
        """
        try:
            minutes = int(getattr(self._config.brush, "slow_delete_minutes", 15) or 0)
        except Exception:
            minutes = 0
        try:
            threshold_mbps = float(getattr(self._config.brush, "slow_delete_speed", 1.0) or 0)
        except Exception:
            threshold_mbps = 0.0
        if minutes <= 0 or threshold_mbps <= 0:
            # 关着（或阈值填 0）的时候把计时清空：否则关几小时再打开，旧时间戳还在，
            # 一开就把当下正慢的种子直接判成「已持续低速 N 分钟」当场删掉。
            # 上传侧 clean_by_slow_upload 早就是这么处理的，这里补齐。
            _SLOW_SINCE.clear()
            _WAITING_SINCE.clear()
            return 0
        window = minutes * 60
        hr_keys = self._hr_keys_or_skip("低速删种")
        if hr_keys is None:
            return 0
        keep = self._keep_tokens()
        if not self._in_delete_window():
            logger.info(
                f"当前不在删种时间窗（{getattr(self._config.brush, 'delete_window', '')}），"
                f"本轮跳过低速删种，计时保留"
            )
            return 0
        now = time.time()
        count = 0
        logger.info(
            f"开始清理下不动的种子：低于 {threshold_mbps:.2f} MiB/s 或一直等待，"
            f"持续 {minutes} 分钟以上就删"
        )
        alive = set()
        for qb in self._qbs:
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                # 一台下载器连不上不该让整条规则（甚至整轮刷流）跟着停：只跳过这一台
                logger.warning(f"读取下载器种子失败，低速删种跳过该下载器: {e}")
                continue
            for torrent in torrents:
                if torrent.completed:
                    continue
                alive.add(torrent.hash)
                if self._is_protected(torrent, keep):
                    # 保护名单里的种不删，计时也要清：否则用户把它移出保护名单的那一轮，
                    # 旧时间戳还在，会当场判成「已持续低速 N 分钟」直接连文件删掉。
                    _SLOW_SINCE.pop(torrent.hash, None)
                    _WAITING_SINCE.pop(torrent.hash, None)
                    continue
                state = (getattr(torrent, "state", "") or "")
                if state in USER_PAUSED_STATES:
                    # 用户手动暂停/停止：不是「下不动」，是「先别下」。照速度判会把它当等待态
                    # 到点删掉（连文件一起删）。清计时，用户恢复后重新起算。
                    _SLOW_SINCE.pop(torrent.hash, None)
                    _WAITING_SINCE.pop(torrent.hash, None)
                    continue
                if state in _IDLE_DOWNLOAD_STATES:
                    # 等待中：速度本来就是 0，单独按「卡在等待多久」判断
                    since = _WAITING_SINCE.setdefault(torrent.hash, now)
                    _SLOW_SINCE.pop(torrent.hash, None)
                    if now - since < window:
                        continue
                    reason, rule = "一直卡在等待状态，没开始下载", "等待"
                    detail = f"{state} 已持续 {int((now - since) / 60)} 分钟未动（阈值 {minutes} 分钟）"
                    speed_mb = 0.0
                else:
                    _WAITING_SINCE.pop(torrent.hash, None)
                    speed_mb = (getattr(torrent, "dlspeed", 0) or 0) / 1024 / 1024
                    if speed_mb >= threshold_mbps:
                        _SLOW_SINCE.pop(torrent.hash, None)
                        continue
                    since = _SLOW_SINCE.setdefault(torrent.hash, now)
                    if now - since < window:
                        continue
                    reason, rule = "下载速度持续过低", "低速"
                    detail = (
                        f"{speed_mb:.2f} MiB/s 低于 {threshold_mbps:.2f} MiB/s，"
                        f"已持续 {int((now - since) / 60)} 分钟未下完"
                    )

                if (str(torrent.site or ""), str(torrent.torrent_id or "")) in hr_keys:
                    # H&R 种永不按这条删，计时同样清掉：H&R 标记被改掉（站点改判/用户改配置）
                    # 之后从那一刻重新起算，不会「一解禁就当场删」。
                    _SLOW_SINCE.pop(torrent.hash, None)
                    _WAITING_SINCE.pop(torrent.hash, None)
                    logger.info(f"下不动但带 H&R 标记，保留继续处理: {torrent.name}")
                    continue

                logger.info(f"{reason}，删除种子: {torrent.name} | {detail}")
                try:
                    # 删种会反查 qB 确认真的不在了；返回 False 说明没删掉，
                    # 这时候不能继续记删种记录（统计/通知会说删了，其实还在盘上）
                    if not qb.delete_torrents([torrent.hash]):
                        logger.warning(f"删除下不动的种子未成功（下载器返回失败），下一轮重试: {torrent.name}")
                        continue
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"删除下不动的种子失败: {e}")
                    continue
                self._record_deletion(torrent, reason, rule=rule, detail=detail)
                _SLOW_SINCE.pop(torrent.hash, None)
                _WAITING_SINCE.pop(torrent.hash, None)
                count += 1

        # 已经删掉/下完的，计时一并清掉
        for book in (_SLOW_SINCE, _WAITING_SINCE):
            for h in list(book.keys()):
                if h not in alive:
                    book.pop(h, None)
        logger.info(f"清理下不动的种子完成，本次删除种子数:{count}")
        return count

    @single_flight("clean_by_slow_upload")
    def clean_by_slow_upload(self):
        """
        低速上传持续 N 分钟就删（盒子专用）

        只判**已经下载完成**的种子：下载中的种还在抢带宽、做种价值还没成形，
        拿它当下的上传速度去判"没价值"会误删抢手种。已下完的种挂着只有
        0.0x MiB/s，才说明这个种真没人要。

        上传速度一直低于 slow_up_delete_speed（MiB/s），持续 slow_up_delete_minutes
        分钟就删掉，把保种位和上传带宽让给新热门种。盒子上位子有限，一个种挂着
        只有 0.0x MiB/s，留着纯占坑。

        - H&R 种子跳过（删了要挨站点处罚，由它自己的做种时长规则回收）；
        - 用户手动暂停/停止的种子跳过：暂停状态下上传速度必然是 0，照速度判会把它删掉，
          恢复做种后重新计时；
        - 独立开关 slow_up_delete_enabled：关着就完全不判（阈值/分钟只是草稿），
          打开后还要求阈值和分钟都 > 0，双保险；
        - 计时从上传掉到阈值以下那一刻起算，中途回升就清零。
        """
        if not bool(getattr(self._config.brush, "slow_up_delete_enabled", False)):
            # 关着的时候把计时清空：否则关了几小时再打开，旧时间戳会让种子立刻被判超时删掉
            _SLOW_UP_SINCE.clear()
            return 0
        try:
            minutes = int(getattr(self._config.brush, "slow_up_delete_minutes", 0) or 0)
        except Exception:
            minutes = 0
        try:
            threshold_mbps = float(getattr(self._config.brush, "slow_up_delete_speed", 0.1) or 0)
        except Exception:
            threshold_mbps = 0.0
        if minutes <= 0 or threshold_mbps <= 0:
            _SLOW_UP_SINCE.clear()
            return 0
        window = minutes * 60
        hr_keys = self._hr_keys_or_skip("低速上传清理")
        if hr_keys is None:
            return 0
        keep = self._keep_tokens()
        if not self._in_delete_window():
            logger.info("当前不在删种时间窗，本轮跳过低速上传清理")
            return 0
        now = time.time()
        count = 0
        logger.info(
            f"开始清理低速上传的种子（盒子专用，只判已下载完成的种子）：低于 "
            f"{threshold_mbps:.2f} MiB/s 持续 {minutes} 分钟以上就删"
        )
        alive = set()
        for qb in self._qbs:
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                # 一台下载器连不上不该让整条规则（甚至整轮刷流）跟着停：只跳过这一台
                logger.warning(f"读取下载器种子失败，低速上传清理跳过该下载器: {e}")
                continue
            for torrent in torrents:
                # 只看下载完成的种子：还在下的种上传低是正常的，不能据此删
                if not torrent.completed:
                    continue
                alive.add(torrent.hash)
                if self._is_protected(torrent, keep):
                    # 同「低速下载」：跳过时清计时，移出保护名单后重新起算。
                    _SLOW_UP_SINCE.pop(torrent.hash, None)
                    continue
                if (getattr(torrent, "state", "") or "") in USER_PAUSED_STATES:
                    # 用户手动暂停/停止的做种：上传速度必然是 0，照速度判等于「一暂停就等着
                    # 窗口到点被删」。抬头是用户意图，清计时，恢复做种后重新起算。
                    _SLOW_UP_SINCE.pop(torrent.hash, None)
                    continue
                upspeed_mbps = (getattr(torrent, "upspeed", 0) or 0) / 1024 / 1024
                if upspeed_mbps >= threshold_mbps:
                    _SLOW_UP_SINCE.pop(torrent.hash, None)
                    continue
                since = _SLOW_UP_SINCE.setdefault(torrent.hash, now)
                if now - since < window:
                    continue
                if (str(torrent.site or ""), str(torrent.torrent_id or "")) in hr_keys:
                    logger.info(f"低速上传但带 H&R 标记，保留继续做种: {torrent.name}")
                    # 跳过时清计时：H&R 标记被站点撤掉后重新起算，别让旧时间戳当场判超时。
                    _SLOW_UP_SINCE.pop(torrent.hash, None)
                    continue
                detail = (
                    f"{upspeed_mbps:.2f} MiB/s 低于 {threshold_mbps:.2f} MiB/s，"
                    f"已持续 {int((now - since) / 60)} 分钟（阈值 {minutes} 分钟）"
                )
                logger.info(f"上传速度持续过低，删除种子: {torrent.name} | {detail}")
                try:
                    # 删前先汇报一次做种数据，别让站点少记一轮上传
                    qb.reannounce([torrent.hash])
                    if not qb.delete_torrents([torrent.hash]):
                        logger.warning(f"删除低速上传的种子未成功（下载器返回失败），下一轮重试: {torrent.name}")
                        continue
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"删除低速上传的种子失败: {e}")
                    continue
                self._record_deletion(
                    torrent, "长时间没有有效上传", rule="低速上传", detail=detail
                )
                _SLOW_UP_SINCE.pop(torrent.hash, None)
                count += 1
        # 已经删掉/掉出列表的种子清掉计时，别让表越攒越大
        for h in list(_SLOW_UP_SINCE.keys()):
            if h not in alive:
                _SLOW_UP_SINCE.pop(h, None)
        logger.info(f"低速上传清理完成，本次删除种子数:{count}")
        return count

    def clean_will_expired(self):
        """
        清理临近过期的种子（配了多个下载器时每个都清一遍）
        """
        # 兜底默认跟配置模型保持一致（20 分钟）：这里以前写 30，字段缺失时会和界面显示对不上
        minutes = int(getattr(self._config.brush, "free_end_delete_minutes", 20) or 0)
        if minutes <= 0:
            logger.info("免费期提前删种已关闭（阈值 0 分钟），跳过")
            return 0
        logger.info(f'开始清理即将过期的种子：免费截止前 {minutes} 分钟')
        count = 0
        current_timestamp = datetime.now().timestamp()
        # 截止时间戳：免费结束前 N 分钟
        expire_timestamp = current_timestamp + minutes * 60
        # H&R 种子不能按这个逻辑删，否则会吃站点的 H&R 处罚
        hr_keys = self._hr_keys_or_skip("免费到期删种")
        if hr_keys is None:
            return 0
        keep = self._keep_tokens()
        for qb in self._qbs:
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                # 一台下载器连不上不该让整条规则（甚至整轮刷流）跟着停：只跳过这一台
                logger.warning(f"读取下载器种子失败，免费到期删种跳过该下载器: {e}")
                continue
            for torrent in torrents:
                if torrent.completed:
                    continue
                # 保护名单的种子连「免费到期」也不动：用户显式标了留着，就按留着处理
                if self._is_protected(torrent, keep):
                    continue
                if (getattr(torrent, "state", "") or "") in USER_PAUSED_STATES:
                    # 用户手动暂停/停止的种一律不自动删：暂停着不会继续吃下载量，
                    # 留着等免费期结束也没有额外代价；删了反而把用户想留的数据删掉。
                    continue

                free_end = getattr(torrent, "free_end_time", None)
                if not free_end:
                    continue
                free_timestamp = free_end.timestamp()
                if free_timestamp > expire_timestamp:
                    continue

                is_hr = (torrent.site, str(torrent.torrent_id)) in hr_keys
                if is_hr:
                    # H&R 种即使免费要结束也得留着下完并做种，删了要挨罚
                    logger.info(
                        f"H&R 种子免费期即将结束但仍未下完，保留继续处理: {torrent.name}")
                    continue

                # 抢上传视角：免费期结束还没下完，就已经抢不到这波上传了，
                # 留着半截文件和种子只会占磁盘、占并发位，连种子带文件一起删。
                logger.info(
                    f"免费期即将结束仍未下完，删除种子与文件: {torrent.name}, Free结束时间:{torrent.free_end_time}")
                # 单颗删失败不能往外抛：这个函数排在 check_brush_torrents 的第一位，
                # 抛出去会让后面的「无上传 / 低速 / 条件删种 / 促销复核 / 黑车 / 超时」整轮都不跑，
                # 每 5 分钟重复一次，等于所有清理规则集体停摆。
                try:
                    qb.reannounce([torrent.hash])
                    if not qb.delete_torrents([torrent.hash]):
                        logger.warning(f"免费到期删种未成功（下载器返回失败），下一轮重试: {torrent.name}")
                        continue
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"免费到期删种失败（下一轮重试）: {torrent.name} -> {e}")
                    continue
                self._record_deletion(
                    torrent, "免费期结束还没下完", rule="免费到期",
                    detail=f"免费截止 {free_end.strftime('%m-%d %H:%M')}（阈值 {minutes} 分钟），"
                           f"已下 {getattr(torrent, 'dl_total_size', 0) / 1024 ** 3:.1f} GiB",
                )
                count += 1

        logger.info(f"清理即将过期的种子完成，本次删除种子数:{count}")
        return count

    def fetcher(self):
        """
        获取所有正在刷流的种子，记录其信息（配了多个下载器时逐个采集）

        逐条兜异常：这个函数是「删种与体检」唯一的状态来源，一颗种子写库失败
        （唯一键冲突 / 等锁超时 / 字段异常）不该让后面的种子和整台下载器都跳过——
        否则那 5 分钟里所有删除规则都拿不到数据，表现成「完全不删种」，而且每轮重复。
        """
        logger.info("开始抓取QB中种子状态")
        count = 0
        failed = 0
        answered = 0
        for qb in self._qbs:
            # 下载器级隔离：一台掉线（连不上 / 认证失败）只跳过这一台。
            # 以前这里是裸的 `for torrent in qb.torrents`，第一台抛异常整个任务就中断，
            # 那 5 分钟里所有删种规则都拿不到状态，表现成「一台掉线，全部不删种」。
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                logger.warning(f"读取下载器种子失败，本轮状态采集跳过该下载器: {e}")
                continue
            answered += 1
            for torrent in torrents:
                count += 1
                try:
                    self._record_torrent_stat(torrent)
                except Exception as e:  # noqa: BLE001
                    failed += 1
                    if failed <= 3:
                        logger.warning(
                            f"种子状态入库失败，跳过这一条（{torrent.site} / {torrent.torrent_id}）: {e}"
                        )
                    continue
        if self._qbs and not answered:
            logger.warning("所有下载器都读不到种子，本轮没有采集到任何种子状态")
        if failed:
            logger.warning(f"本轮有 {failed} 颗种子状态入库失败，已跳过（其余 {count - failed} 颗正常）")
        logger.info(f"抓取QB中种子状态完成，本轮共记录{count - failed}个种子状态")

    def _track_day_download(self, torrent):
        """把每分钟的下载增量按当前促销状态记进免费/计费两个桶。"""
        try:
            # 没有 infohash 就没法「按种子」归集当日流水：(hash, day) 上有唯一索引，
            # 所有无 hash 的种子只会共用 ("", 今天) 这一行——先是第二颗直接撞唯一索引
            # 丢记录，再是不同种子的下载量挤进同一行的 last_size 差值里，免费/计费两个桶
            # 一起被搅乱（仪表盘「今日免费」和日报都会跟着错）。
            # 归一也走 hash_key：写库的小写、qB 返回值大小写不一，不归一会把同一颗种子拆成两行。
            h = hash_key(getattr(torrent, "hash", "") or "")
            if not h:
                return
            today = datetime.now().strftime("%Y-%m-%d")
            size = int(torrent.dl_total_size or 0)
            row = TorrentDayDl.get_or_none(hash=h, day=today)
            if row is None:
                # 加种时就记下了促销，先用它初始化；后面每 5 分钟的详情页复核会覆盖
                # 「免费」只认免费/2X免费；白名单里可能还有 2X、50% 下载，用白名单判会把计费流量算成免费
                # 促销读不出来（空值/候选库没这颗）时按「计费」起算：本机流水只作参考，
                # 但把未知当免费会让「今日免费」虚高、把真实计费藏起来，方向错了不好发现。
                # 免费期已经过去的候选也不能当免费：那是入库时的促销，加种时早就到期了。
                is_free = False
                try:
                    cand = TorrentDB.get_or_none(
                        site=str(torrent.site or ""), torrent_id=str(torrent.torrent_id or "")
                    )
                    if cand is not None:
                        promo = str(cand.promotion or "").strip().lower()
                        if _promo_is_free(promo):
                            end = getattr(cand, "free_end_time", None)
                            is_free = (end is None) or (end > datetime.now())
                except Exception:
                    pass
                TorrentDayDl.create(
                    hash=h, day=today, site=str(torrent.site or ""),
                    base_size=size, last_size=size, is_free=is_free,
                )
                return
            delta = max(0, size - int(row.last_size or 0))
            if delta:
                if row.is_free:
                    row.free_bytes = int(row.free_bytes or 0) + delta
                else:
                    row.paid_bytes = int(row.paid_bytes or 0) + delta
            row.last_size = size
            if torrent.site:
                row.site = str(torrent.site)
            row.updated_time = datetime.now()
            row.save()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"记录当日下载流水失败: {e}")

    def _record_torrent_stat(self, torrent):
        """把一个 QB 种子落库：TorrentDB 标记已刷流，并留一条 BrushTorrent 采样。"""
        torrent_db, flag = TorrentDB.get_or_create(
            site=torrent.site, torrent_id=torrent.torrent_id,
            defaults={'name': torrent.name, 'brushed': True, 'free_end_time': torrent.free_end_time})
        torrent_db.brushed = True
        torrent_db.save()
        BrushTorrent.create(
            torrent=torrent_db,
            up_total_size=torrent.up_total_size,
            upspeed=torrent.upspeed,
            dl_total_size=torrent.dl_total_size,
            dlspeed=torrent.dlspeed,
        )
        self._track_day_download(torrent)
        logger.info(f"记录种子状态: {torrent.name} - 上传速度: {torrent.upspeed/1024/1024:.2f} MiB/s, 下载速度: {torrent.dlspeed/1024/1024:.2f} MiB/s, 已上传: {torrent.up_total_size/1024/1024:.2f} MiB, 已下载: {torrent.dl_total_size/1024/1024:.2f} MiB")

    @staticmethod
    def _hold_paused_zero_upload(records) -> int:
        """暂停/停止的种：把「连续 0 上传」采样收成一条并刷新到当前时刻。

        「无上传超时」按 BrushTorrent 里连续 0 上传采样的时间跨度算窗口，而状态采集照常
        每轮给暂停的种也写一条 0 上传采样。不处理的话：暂停 30 分钟 → 恢复 → 第一轮就按
        「已经 30 分钟没上传」把它连文件删掉，正是用户口径里要防的「暂停不删、恢复后重新
        起算」。这里把这段收成一条并把时间刷成现在，等价于暂停期间不计时。

        返回收掉的重复采样条数（0 表示只有一条或没有，无需处理）。
        """
        zero = []
        for rec in reversed(list(records or [])):
            if getattr(rec, "upspeed", 0) != 0:
                break
            zero.append(rec)
        if not zero:
            return 0
        keep = zero[0]
        others = [rec.id for rec in zero[1:]]
        if others:
            try:
                BrushTorrent.delete().where(BrushTorrent.id << others).execute()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"暂停种收拢重复 0 上传采样失败: {e}")
        try:
            keep.created_time = datetime.now()
            keep.save()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"暂停种刷新 0 上传采样时间失败: {e}")
        return len(others)

    @staticmethod
    def _zero_upload_minutes(records) -> float:
        """最近一段「连续 0 上传」持续了多少分钟；最近一次采样还在上传时返回 0。

        records 必须按 created_time 升序（调用方就是这么取的）。起点取第一条 0 上传采样的
        时间：以前取的是最后一条还有上传的采样时间，等于把那次采样到第一次 0 采样之间的
        一个采样周期（check_interval，默认 5 分钟）也算成「没有上传」，阈值填最小值 5 分钟时
        误差接近一倍，会把刚掉速的种子提前删掉。按第一条 0 采样算只会少算、不会多算，
        宁可晚删一轮也不误删。
        """
        if not records:
            return 0.0
        latest = records[-1]
        if getattr(latest, "upspeed", 0) != 0:
            return 0.0
        end_time = latest.created_time
        start_time = end_time
        for rec in reversed(records[:-1]):
            if getattr(rec, "upspeed", 0) != 0:
                break
            start_time = rec.created_time
        try:
            return max(0.0, (end_time - start_time).total_seconds() / 60)
        except TypeError:
            return 0.0

    def clean_long_time_no_activate(self):
        """
        清理长时间没有上传的种子（页面上的「无上传超时」）

        只看上传速度：已下完的种子连续 N 分钟上传速度都是 0，就认定没人拉、删掉腾位置。
        还没下完的种子不受这条影响（下不动的由「低速下载持续就删」管）。

        H&R 种子跳过：它只按做种时长回收。这条规则以前不看 H&R 标记——老种挂着 0 上传是
        常态，一开「无上传超时」就会把带 H&R 的种连文件删掉，站点直接记一次 H&R 处罚。
        其它自动删种规则（低速下载/低速上传/黑车慢车/免费到期/添加超时/条件删种）全都
        跳过 H&R，这里补齐，口径统一成「H&R 只走它自己的做种时长」。
        用户手动暂停/停止的种子也跳过：暂停状态下上传速度恒为 0，那是「先停一下」，
        不是「没人拉」，照 0 上传判会把用户想留的种连文件删掉。
        """
        try:
            max_no_activate_time = int(getattr(self._config.brush, "max_no_activate_time", 0) or 0)
        except (TypeError, ValueError):
            max_no_activate_time = 0
        if max_no_activate_time <= 0:
            logger.info("无上传超时清理已关闭，跳过本次任务")
            return 0
        # 阈值下限 5 分钟：采样周期本身就是 5 分钟，比它更小的阈值没有判定意义。
        # 提示放在循环外，一次运行只打一条——以前写在逐颗循环里，几十颗种子就是几十条同样的告警。
        if max_no_activate_time < 5:
            logger.warning(
                f"无上传超时阈值填了 {max_no_activate_time} 分钟（小于 5 分钟），按 5 分钟执行")
            max_no_activate_time = 5
        if not self._in_delete_window():
            logger.info("当前不在删种时间窗，本轮跳过「无上传超时」清理")
            return 0
        keep = self._keep_tokens()
        # H&R 名单读不到就整条规则不删（fail-closed）：删错一颗 H&R 种的代价比少删几颗大
        hr_keys = self._hr_keys_or_skip("无上传超时")
        if hr_keys is None:
            return 0

        logger.info("开始清理长时间没有上传的种子")
        # 多下载器：种子池合并所有下载器，删除时按 hash 找回它所属的客户端
        qb_torrents = []
        hash_owner = {}
        answered = 0
        for qb in self._qbs:
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                logger.warning(f"读取下载器种子失败，无上传清理跳过该下载器: {e}")
                continue
            answered += 1
            for t in torrents:
                qb_torrents.append(t)
                hash_owner[t.hash] = qb
        # 关键：有下载器没答上话时，不能把「这台上的种子」当成「下载器里已不存在」。
        # 下面的「已不存在」分支会把这颗种子的采样记录直接删掉，误判一次它就再也没人管了
        # （没有历史速度就算不出「无上传时长」）。所以只有全部下载器都答上话才允许清理。
        all_answered = bool(self._qbs) and answered == len(self._qbs)
        if not all_answered:
            logger.warning(
                f"有下载器读不到种子（{answered}/{len(self._qbs)} 台应答），"
                f"本轮不清理「QB 中已不存在」的采样记录"
            )

        # (站点, 种子ID) → infohash：1.2 之后加种不再把「站点.ID」拼进种子名，
        # 只按名字匹配会把所有种子都判成「QB 中已不存在」，顺手把采样记录全删掉。
        meta_hash: Dict[tuple, str] = {}
        try:
            for row in SeedMeta.select(SeedMeta.site, SeedMeta.torrent_id, SeedMeta.hash):
                meta_hash[(str(row.site or ""), str(row.torrent_id or ""))] = str(row.hash or "")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"读取种子 hash 映射失败，无上传清理退回按站点/ID 匹配: {e}")

        # 统计出所有正在刷流以及历史刷流的种子ID
        brush_torrents = BrushTorrent.select().group_by(BrushTorrent.torrent)
        torrents = set([brush_torrent.torrent for brush_torrent in brush_torrents])
        logger.info(f"当前数据库中共有{len(torrents)}个种子记录需要检查")
        
        # 处理每个torrent
        cleaned_count = 0
        for torrent in torrents:
            # 查询出所有记录
            brush_torrent_records = list(BrushTorrent.select().where(BrushTorrent.torrent == torrent).order_by(BrushTorrent.created_time.asc()))
            if not brush_torrent_records:
                continue

            # 查询对应的 qB 中的种子：hash 映射最准，其次 (站点, 种子ID)，最后才是老的「名字里带 站点.ID」
            key = (str(torrent.site or ""), str(torrent.torrent_id or ""))
            mapped_hash = meta_hash.get(key, "")
            target_qb_torrent = [i for i in qb_torrents if mapped_hash and i.hash == mapped_hash]
            if not target_qb_torrent and key[0] and key[1]:
                target_qb_torrent = [
                    i for i in qb_torrents
                    if str(i.site or "") == key[0] and str(i.torrent_id or "") == key[1]
                ]
            if not target_qb_torrent and key[0] and key[1]:
                legacy_name = f"{key[0]}.{key[1]}"
                target_qb_torrent = [i for i in qb_torrents if legacy_name in str(i.name or "")]
            if not target_qb_torrent:
                # 名字保持站点原名后，还能按「标题完全相同」兜一层，避免把没识别的老种当已删除
                target_qb_torrent = [
                    i for i in qb_torrents
                    if str(i.name or "").split("__meta.")[0] == str(torrent.name or "")
                ]
            if not target_qb_torrent:
                if not all_answered:
                    # 有下载器没应答：查不到很可能只是那台读不到，不能当已删除
                    continue
                # 确认不在下载器里了：采样记录没有保留意义
                logger.info(f"种子 {torrent.name} 在QB中已不存在，清理相关记录")
                BrushTorrent.delete().where(BrushTorrent.torrent == torrent).execute()
                continue
            target_qb_torrent = target_qb_torrent[0]
            if not target_qb_torrent.completed:
                # 只按上传判断，未下完的种子交给下载侧规则，这里不动。
                # 但 0 上传采样仍然要收拢：下载期间上传本来就是 0（PT 站下种时基本不抢
                # 上传），不收拢的话「下完那一刻」会把整段下载时间当成「连续 0 上传」，
                # 一颗下了 8 小时才完的种，进规则的第一个 5 分钟就会被判超时连文件删掉。
                self._hold_paused_zero_upload(brush_torrent_records)
                continue
            if (str(torrent.site or ""), str(torrent.torrent_id or "")) in hr_keys:
                # H&R 种子只按做种时长回收（同一个坑：删了就挨站点处罚）。
                # 采样也要收拢，否则 H&R 标记变化后会把保留期间的 0 上传算进窗口。
                self._hold_paused_zero_upload(brush_torrent_records)
                logger.info(f"无上传但带 H&R 标记，保留继续做种: {torrent.name}")
                continue
            if (getattr(target_qb_torrent, "state", "") or "") in USER_PAUSED_STATES:
                # 用户手动暂停/停止的做种：上传速度恒为 0，不是「没人拉」而是「先停一下」。
                # 跳过之外还要把暂停期间的 0 上传采样收成一条：采样是持续写库的，光跳过不
                # 重算，恢复第一轮就会把暂停时长算进窗口、刚恢复就被删。
                self._hold_paused_zero_upload(brush_torrent_records)
                continue
            if self._is_protected(target_qb_torrent, keep):
                # 保护名单里的种子不做「无上传」回收，保种目录要留着。
                # 采样同样要收拢：否则用户把它移出保护名单那一轮，保护期间的 0 上传会被
                # 算成「无上传时长」，当场到点连文件删掉。
                self._hold_paused_zero_upload(brush_torrent_records)
                continue
            
            inactive_duration = self._zero_upload_minutes(brush_torrent_records)
            if inactive_duration <= 0:
                # 最近一次采样还在上传（或只采到一次 0）：跳过
                continue
            if inactive_duration > max_no_activate_time:
                logger.info(f"清理无上传种子: {torrent.name}, 无上传时长: {inactive_duration:.1f}分钟, 超过配置阈值: {max_no_activate_time}分钟")
                owner = hash_owner.get(target_qb_torrent.hash)
                if owner is None:
                    # 找不到所属下载器时既不删也不记账：以前这里跳过删除却照样清采样、
                    # 照样写「已删除」历史，结果是记录说删了、盘上还在；而且采样一清，
                    # 这颗种子就再也算不出「无上传时长」，永久留在盘上没人管。
                    logger.warning(f"无上传删种找不到所属下载器，跳过这一颗: {torrent.name}")
                    continue
                # 和其它删种分支一致：删前先汇报一次做种数据，别让站点少记一次
                # 删失败只影响这一颗（不能往外抛，否则 check_brush_torrents 后面几条规则整轮不跑）
                try:
                    owner.reannounce([target_qb_torrent.hash])
                    if not owner.delete_torrent(target_qb_torrent.hash):
                        logger.warning(
                            f"无上传删种未成功（下载器返回失败），保留采样记录下一轮重试: {torrent.name}")
                        continue
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"无上传删种失败（保留采样记录下一轮重试）: {torrent.name} -> {e}")
                    continue
                # 采样记录必须等下载器确认删掉之后再清：先清后删的话，一旦删失败，
                # 下一轮就没有历史速度可算「无上传时长」，这颗种子会永久留在盘上没人管。
                BrushTorrent.delete().where(BrushTorrent.torrent == torrent).execute()
                self._record_deletion(
                    target_qb_torrent, "长时间没有上传", rule="无上传",
                    detail=f"已 {inactive_duration:.0f} 分钟上传速度为 0（阈值 {max_no_activate_time} 分钟）",
                )
                cleaned_count += 1
            
        logger.info(f"长时间没有上传的种子清理完成，本次共清理{cleaned_count}个")
        # 采样表现已改为按周期独立清理（tasks.clean → purge_old_records），
        # 这里不再兼职 7 天清理，避免「开关关着就永远不清理」的老问题。
        return cleaned_count

    # ------------------------------------------------ 条件删种 / 动态删种

    def _hit_and_run_keys(self) -> Dict[tuple, float]:
        """所有带 H&R 标记的种子 (站点, 种子ID) → 站点要求的做种小时数（0=按全局设置）。

        返回 dict 也能直接当 set 用（`key in hr_keys` 行为不变），只是多带了小时数，
        彩虹岛的 5day 种才不会被 72 小时规则提前删掉。

        注意：读库失败时返回空集合是「fail-open」——删种规则会以为这批里没有 H&R 种。
        自动删种路径请改用 `_hr_keys_or_skip()`，读不到就整条规则不删。
        """
        try:
            rows = TorrentDB.select().where(TorrentDB.hit_and_run == True)  # noqa: E712
            return {
                (r.site, str(r.torrent_id)): float(r.hit_and_run_hours or 0)
                for r in rows
            }
        except Exception as e:
            logger.warning(f"读取 H&R 标记失败: {e}")
            return {}

    def _hit_and_run_keys_strict(self) -> Dict[tuple, float]:
        """严格版：读失败直接抛异常，绝不把「读不到」当成「没有 H&R 种」。"""
        rows = TorrentDB.select().where(TorrentDB.hit_and_run == True)  # noqa: E712
        return {
            (r.site, str(r.torrent_id)): float(r.hit_and_run_hours or 0)
            for r in rows
        }

    def _hr_keys_or_skip(self, rule: str) -> Optional[Dict[tuple, float]]:
        """自动删种前取 H&R 名单；读不到就返回 None，让调用方整条规则跳过。

        删错 H&R 种会被站点记处罚，比这一轮少删几颗严重得多，所以这里一律 fail-closed。
        """
        try:
            return self._hit_and_run_keys_strict()
        except Exception as e:
            logger.warning(f"{rule}：读取 H&R 标记失败，本轮跳过该规则（不删任何种子）: {e}")
            return None

    @staticmethod
    def _rule_of_reason(reason: str) -> str:
        """条件删种的几条规则各自给一个规则名，供仪表盘「删种记录」区分。"""
        reason = str(reason or "")
        if reason.startswith("H&R"):
            return "H&R"
        if reason.startswith("做种"):
            return "做种时长"
        if reason.startswith("分享率"):
            return "分享率"
        if reason.startswith("保种总量"):
            return "保种总量"
        return "条件"

    def _delete_reason(self, t, is_hr: bool, hr_hours: float = 0) -> Optional[str]:
        """
        单个种子的删除理由，返回 None 表示不删。
        删种判定顺序：H&R 种单独分支 → 做种时长 → 分享率（仅已完成，且不作用于 H&R 种）。
        「累计上传量」「未完成下载耗时」「平均上传速度」三条已下线，配置字段保留只为兼容旧 config.toml。
        """
        cfg = self._config.brush
        # 分享率按配置的口径算：download=上传/下载；size=上传/种子体积
        ratio = self._effective_ratio(t)
        # H&R 种子无论如何都走单独分支，绝不落进普通条件，避免被站点记 H&R
        if is_hr:
            # 站点自己在详情页写了要求（彩虹岛 3day / 5day），取它和全局设置里更长的那个
            need_hours = max(float(cfg.hr_seed_time or 0), float(hr_hours or 0))
            if need_hours:
                # H&R 只看做种时长，分享率再高也不提前删，避免没做满站点要求被判 H&R
                if t.seeding_time >= need_hours * 3600:
                    return f"H&R 做种达到 {need_hours:g} 小时"
                return None
            # 一项时长要求都没有（hr_seed_time=0 且站点详情页也没写出时数）：
            # 这时唯一还能“到期”的条件只剩分享率，但站点判 H&R 看的是做满做种时长，
            # 分享率再高也可能照罚。以前这里会落到分享率分支，默认 1.0 就能把 H&R 种删掉，
            # 和上面「H&R 只看做种时长」「绝不落进普通条件」的写法自相矛盾。
            # 现在按 fail-closed 处理：要求未知就不删，和其它几条 H&R 保护
            # （免费到期 / 低速下载 / 低速上传 / 添加超时 / 删前复核）保持同一口径。
            # 想回收就把「H&R 做种时长」填上；填 0 表示不做时长回收、一直保种。
            if not _HR_NO_HOURS_WARNED[0]:
                _HR_NO_HOURS_WARNED[0] = True
                logger.warning(
                    "「H&R 做种时长」为 0 且站点详情页没给出要求的小时数：这类 H&R 种子只保留、"
                    "不再按分享率删除（分享率高也可能被判 H&R）；需要回收请把该时长填上"
                )
            return None
        if cfg.seed_time and t.seeding_time >= float(cfg.seed_time) * 3600:
            return f"做种达到 {cfg.seed_time} 小时"
        if cfg.seed_ratio and t.completed and ratio >= float(cfg.seed_ratio):
            return f"分享率达到 {cfg.seed_ratio}"
        return None

    @staticmethod
    def _set_day_promo(hash_value, site_name, is_free, last_size=None):
        """把某个种子今天的促销状态记进下载流水表，后面按它把流量分到免费/计费桶。"""
        try:
            # 没有 hash 就归集不到具体种子：(hash, day) 唯一索引下，所有无 hash 的种子
            # 只会共用同一行 is_free，促销状态互相覆盖，两个桶都跟着错。跳过这一颗即可。
            key = hash_key(hash_value)
            if not key:
                return
            today = datetime.now().strftime("%Y-%m-%d")
            row = TorrentDayDl.get_or_none(hash=key, day=today)
            if row is None:
                # 这里新建行时必须把「当前已下载量」当基线（与 _track_day_download 一致）：
                # 留 0 的话，下一分钟的采样会把这颗种子从加种至今的全部下载量都算成今天的增量，
                # 仪表盘「今日免费下载」和日报就会凭空多出几十上百 GiB。
                size = max(0, int(last_size or 0))
                TorrentDayDl.create(
                    hash=key, day=today, site=str(site_name or ""), is_free=bool(is_free),
                    base_size=size, last_size=size,
                )
            elif bool(row.is_free) != bool(is_free):
                row.is_free = bool(is_free)
                row.updated_time = datetime.now()
                row.save()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"记录当日促销状态失败: {e}")

    def _promo_allowed_of(self, site: SiteModel) -> list:
        """站点自己配了促销勾选就用站点的，没配就跟随全局刷流设置。"""
        return site_filter_policy(site, self._config.brush)[0]

    def verify_free_status(self) -> int:
        """
        促销复核：在下的种子每轮向站点详情页确认是否仍然免费。

        列表页给的「剩余免费」有时是估算值（站点没写剩余时间时按 24 小时猜），
        免费其实已经结束还继续下，站点就把流量记进下载量 —— 白烧分享率。
        详情页是权威信号：一旦不再是免费/2X免费，立刻删种止损。
        """
        cfg = self._config.brush
        allowed = list(cfg.promotions or [])
        sites_cfg = list(self._config.sites or [])
        if not allowed and not any((getattr(s, "options", None) or {}).get("promotions") for s in sites_cfg):
            # 全局和站点都没配白名单：没有「允许的促销」这个概念，不做复核也不删种
            return 0
        # 勾了「不限制」= 什么促销都接受，就没有「不再免费」这个概念，只刷新标记、绝不删种
        allow_all = "all" in allowed
        site_map = {str(getattr(s, "name", "") or ""): s for s in sites_cfg}
        clients = {}
        keep = self._keep_tokens()
        count = 0
        # 每站的促销白名单：站点自己配了就用站点的（和选种/加种前复核同一份策略），
        # 不能拿全局白名单去判——站点配了「2X 也下」的话，全局没勾 2X 会把刚加进来的种误删。
        site_promos: Dict[str, list] = {}
        site_allow_all: Dict[str, bool] = {}
        try:
            for qb in self._qbs:
                try:
                    torrents = qb.torrents
                except Exception as e:  # noqa: BLE001
                    # 一台下载器连不上不该让整条规则（甚至整轮刷流）跟着停：只跳过这一台
                    logger.warning(f"读取下载器种子失败，促销复核跳过该下载器: {e}")
                    continue
                for torrent in torrents:
                    if torrent.completed:
                        continue
                    # 保护名单：连「促销失效」也不删，用户明确标了要留
                    if self._is_protected(torrent, keep):
                        continue
                    if (getattr(torrent, "state", "") or "") in USER_PAUSED_STATES:
                        # 手动暂停/停止的种一律不自动删：暂停着本来就不再产生下载量，
                        # 促销结束也不会白烧分享率，留着不删由用户自己决定
                        continue
                    site = site_map.get(str(getattr(torrent, "site", "") or ""))
                    if site is None or not getattr(torrent, "torrent_id", None):
                        continue
                    if site.name not in site_promos:
                        promos = self._promo_allowed_of(site)
                        site_promos[site.name] = promos
                        site_allow_all[site.name] = "all" in promos
                    allowed_site = site_promos[site.name]
                    if not allowed_site and not allow_all:
                        # 该站没有可用白名单：判不了「是否仍免费」，按不动处理
                        continue
                    keep_this_site = allow_all or site_allow_all[site.name]
                    client = clients.get(site.name)
                    if client is None:
                        try:
                            client = TorrentFetch(site, promotions=None, exclude_hr=False, min_free_hours=0)
                        except Exception as e:  # noqa: BLE001
                            logger.warning(f"[{site.name}] 建站点客户端失败，跳过促销复核: {e}")
                            client = False
                        clients[site.name] = client
                    if client is False or not hasattr(client, "promotion_of_torrent"):
                        continue
                    try:
                        promo = client.promotion_of_torrent(torrent.torrent_id)
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"[{site.name}] 促销复核异常: {e}")
                        continue
                    if promo is None:
                        # 详情页没取到（网络/解析问题），不下结论，避免误删
                        continue
                    # 当日「免费/计费」分桶只认促销本身是不是免费（free / free_2x）。
                    # 以前这里传的是「命中白名单 / 允许任意促销」，等于把 promotions 当免费判定：
                    # 勾了 2X、半价或「不限制」的站，计费下载会被记进「今日免费下载」，
                    # 仪表盘的免费/计费两个数一起失真。白名单只管「能不能下」，不管「收不收费」。
                    self._set_day_promo(
                        torrent.hash, torrent.site,
                        _promo_is_free(promo),
                        int(getattr(torrent, "dl_total_size", 0) or 0),
                    )
                    if keep_this_site or promo in allowed_site:
                        continue
                    # 其余情况（none / half_down / 2x 等）都视为不再免费
                    logger.info(
                        f"站点已不再免费（当前促销: {promo}），删除种子止损: {torrent.name}")
                    try:
                        qb.reannounce([torrent.hash])
                        if not qb.delete_torrents([torrent.hash]):
                            logger.warning(f"删除非免费种子未成功（下载器返回失败），下一轮重试: {torrent.name}")
                            continue
                        self._record_deletion(
                            torrent, "促销已经结束，再下要计入下载量", rule="促销失效",
                            detail=f"详情页当前促销：{promo}",
                        )
                        count += 1
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"删除非免费种子失败: {e}")
        finally:
            # 每站一个 TorrentFetch，里面挂着 requests.Session：本轮用完必须关掉。
            # 以前这里直接 return count，会话靠 GC 收，同时开着的连接和站点流控状态都留在内存里，
            # 10 分钟一轮的检查任务跑久了就是一路漏。
            for _cli in clients.values():
                if not _cli:
                    continue
                try:
                    _cli.close()
                except Exception:  # noqa: BLE001
                    pass
        if count:
            logger.info(f"促销复核完成，本轮因「不再免费」删除 {count} 个种子")
        return count

    def _verify_hr_at_site(self, torrent) -> Optional[tuple]:
        """删前按站点详情页确认这颗种子是否 H&R。

        为什么需要这一步：H&R 保护只认数据库里的标记，而标记是「抓种那一刻」从详情页
        抄下来的。手工加进 qB 的种子、老版本加种、抓种时详情页没解析出来的种子都没有
        这个标记，会直接落进普通种子的做种时长规则里被删掉——站点那边是要记 H&R 的。

        返回值：
        - ("hr", 要求小时)  确认是 H&R，调用方保留并回写标记
        - ("not_hr", 0)     确认不是 H&R，可以照常删
        - "unsupported"     该站点没有详情页解析，压根核不了 → 放行（否则该站永远删不掉）
        - "failed"          这轮没拿到（网络/解析失败）→ 调用方先保留，连续失败 3 次才放行

        结果缓存 12 小时（含否定结论与 unsupported），避免反复打站点。
        """
        key = (str(getattr(torrent, "site", "") or ""), str(getattr(torrent, "torrent_id", "") or ""))
        if not key[0] or not key[1]:
            return "unsupported"
        now_ts = time.time()
        cached = _HR_VERIFY_CACHE.get(key)
        if cached and now_ts - cached[0] < _HR_VERIFY_TTL:
            return cached[1]

        site = None
        for s in (self._config.sites or []):
            try:
                if str(getattr(s, "name", "") or "") == key[0] or site_key(s) == key[0]:
                    site = s
                    break
            except Exception:  # noqa: BLE001
                continue
        if site is None:
            _cache_hr_verify(key, now_ts, "unsupported")
            return "unsupported"

        client = None
        try:
            client = TorrentFetch(site, promotions=None, exclude_hr=False, min_free_hours=0)
            reader = getattr(getattr(client, "_spider", None), "_detail_status", None)
            if reader is None:
                # 站点适配器没有详情页解析：永远核不出来，缓存后放行，别把它卡死
                _cache_hr_verify(key, now_ts, "unsupported")
                return "unsupported"
            detail = reader(int(key[1]), getattr(torrent, "name", "") or "")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"H&R 复核失败（{key[0]}.{key[1]}）：{e}")
            return "failed"
        finally:
            # 适配器里挂着一个 requests.Session（连接池），不关就等于每次复核漏一个会话；
            # 这条规则每轮最多核 3 颗、10 分钟一轮，跑一天就是几百个没关的会话。
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
        if not detail:
            return "failed"

        is_hr = bool(detail.get("hit_and_run"))
        try:
            hours = float(detail.get("hr_hours") or 0)
        except (TypeError, ValueError):
            # 详情页小时数是脏值（解析残留、"3day" 之类）：按「要求未知」当 0 处理，
            # 别让一个非数字把整条条件删种规则抛掉（这一行在下面的 try 之外）。
            hours = 0.0
        result = ("hr", hours) if is_hr else ("not_hr", 0)
        _cache_hr_verify(key, now_ts, result)
        _HR_VERIFY_FAILS.pop(key, None)
        logger.info(
            f"H&R 复核：{key[0]}.{key[1]} → {'是 H&R' if is_hr else '不是 H&R'}"
            + (f"（站点要求 {hours:g} 小时）" if is_hr and hours else "")
        )
        if is_hr:
            # 回写标记：下一轮 _hit_and_run_keys 就能认出来，走 H&R 分支。
            # 这里不能再用 get_or_create 直接插新行：候选表 Torrent 的 free_end_time 是
            # 非空列，本地没有这颗（手动加进下载器的种、或候选记录被历史清理删掉）时
            # 插入会撞 NOT NULL，异常被下面吞掉，于是「站点确认是 H&R」只留在内存缓存里，
            # 重启就没了；之后保种总量 / 低速上传 / 免费到期这些规则又把它当普通种删掉。
            # 现在的处理：有候选行就原地更新；没有就补一条 brushed=True 的「账本行」——
            # 选种只查 brushed == False，所以它不会被挑中，只用来承载 H&R 标记。
            try:
                row = TorrentDB.get_or_none(
                    TorrentDB.site == key[0], TorrentDB.torrent_id == key[1]
                )
                if row is None:
                    TorrentDB.create(
                        site=key[0],
                        torrent_id=key[1],
                        name=getattr(torrent, "name", "") or "",
                        size=int(getattr(torrent, "size", 0) or 0),
                        # 占位用一年后：这颗不参与选种，免费期只是为了让非空列有值
                        free_end_time=datetime.now() + timedelta(days=365),
                        brushed=True,
                        hit_and_run=True,
                        hit_and_run_hours=hours,
                    )
                    logger.info(
                        f"候选库里没有这颗种子，已补一条 H&R 账本行（不参与选种）: {key[0]}.{key[1]}"
                    )
                else:
                    row.hit_and_run = True
                    row.hit_and_run_hours = hours
                    row.updated_time = datetime.now()
                    row.save()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"H&R 标记回写失败（{key[0]}.{key[1]}）：{e}")
        return result

    def clean_by_conditions(self) -> int:
        """条件删种：做种时长 / 分享率（H&R 另有单独分支）。

        1.4.15 起两处改动：
        - 每轮有上限（condition_delete_max_per_round，默认 20 颗）：一次把保种时间改小，
          原来会在同一秒把几百颗种子连着文件一起删；现在按做种时长从长到短排队，
          每轮删上限这么多，剩下的下一轮继续。
        - 删前 H&R 复核：本地没有 H&R 标记的种子，先把站点详情页核一遍，是 H&R 就保留并回写。
        - 用户手动暂停/停止的种子一律跳过：暂停期间做种时长本来就不增长，按「已达成」回收
          等于把用户留着的东西删掉（删种是连文件一起删的）。
        """
        cfg = self._config.brush
        enabled = any([cfg.seed_time, cfg.hr_seed_time, cfg.seed_ratio])
        if not enabled:
            logger.info("条件删种全部为 0（未启用），跳过本次")
            return 0
        hr_keys = self._hr_keys_or_skip("条件删种")
        if hr_keys is None:
            return 0
        keep = self._keep_tokens()
        if not self._in_delete_window():
            logger.info("当前不在删种时间窗，本轮跳过条件删种")
            return 0

        # ---- 1. 逐颗判条件，先全部收齐（此时一颗都还没删） ----
        candidates = []          # [(torrent, reason)]
        skipped_protected = 0
        skipped_paused = 0
        for qb in self._qbs:
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                logger.error(f"读取下载器种子失败，条件删种跳过该下载器: {e}")
                continue
            for t in torrents:
                if self._is_protected(t, keep):
                    skipped_protected += 1
                    continue
                if (getattr(t, "state", "") or "") in USER_PAUSED_STATES:
                    # 手动暂停/停止的种一律不自动删（做种时长、分享率、H&R 时长都不判）：
                    # 暂停期间做种时长本来就不增长，按「已达成条件」回收等于把用户留着的东西删掉
                    skipped_paused += 1
                    continue
                hr_hours = hr_keys.get((t.site, str(t.torrent_id)), 0)
                is_hr = (t.site, str(t.torrent_id)) in hr_keys
                reason = self._delete_reason(t, is_hr, hr_hours)
                if reason:
                    candidates.append((t, reason, qb))

        if not candidates:
            if skipped_protected:
                logger.info(f"条件删种：{skipped_protected} 颗种子命中保护名单，跳过")
            if skipped_paused:
                logger.info(f"条件删种：{skipped_paused} 颗种子被你手动暂停/停止，跳过")
            logger.info("条件删种完成，本次共删除 0 个种子")
            return 0

        by_rule: Dict[str, int] = {}
        for _t, reason, _qb in candidates:
            by_rule[self._rule_of_reason(reason)] = by_rule.get(self._rule_of_reason(reason), 0) + 1
        rule_text = "、".join(f"{k} {v} 颗" for k, v in by_rule.items())

        # ---- 2. 排队 + 限流：做种越久越先走，剩下的下一轮接着删 ----
        candidates.sort(key=lambda item: int(getattr(item[0], "seeding_time", 0) or 0), reverse=True)
        try:
            limit = int(getattr(cfg, "condition_delete_max_per_round", 20) or 0)
        except (TypeError, ValueError):
            limit = 20
        picked = candidates if limit <= 0 else candidates[:limit]
        deferred = max(0, len(candidates) - len(picked))
        logger.info(
            f"条件删种：本轮命中 {len(candidates)} 颗（{rule_text}）"
            + (f"，按每轮上限 {limit} 颗先处理 {len(picked)} 颗，其余 {deferred} 颗下一轮继续" if deferred else "")
        )

        # ---- 3. 删前 H&R 复核：本地没标记的，先去站点确认 ----
        verified = 0
        kept_hr = 0
        # 「还没核完先留着」单独计数：以前和「站点确认是 H&R」共用一个变量，
        # 汇总里会把「本轮核对配额用完、根本还没去站点核」的种子也说成
        # 「站点确认为 H&R 保留 N 颗」，日志读起来像站点真的确认过。
        kept_pending = 0
        # H&R 复核开关只看「普通规则会不会删已完成种子」：做种时长 / 分享率开着就要核。
        # 以前这里绑的是 hr_seed_time，于是把「H&R 保种时长」填 0（界面上写着「不做时长回收，最稳妥」）
        # 会顺手把「这颗到底是不是 H&R」的核对也关掉——本地没标记的 H&R 种会被当成普通种删掉，
        # 站点那边照样记 H&R 处罚。两件事必须解耦。
        need_check = bool(getattr(cfg, "seed_time", 12)) or bool(getattr(cfg, "seed_ratio", 1))
        to_delete: Dict[int, List[str]] = {}
        keep_hashes: Set[str] = set()
        for t, reason, _qb in picked:
            if not need_check:
                break
            if not str(reason).startswith(("做种", "分享率")):
                continue  # H&R 分支本身已经按 hr_seed_time 判过，不用核
            key = (str(t.site or ""), str(t.torrent_id or ""))
            cached = _HR_VERIFY_CACHE.get(key)
            if cached and time.time() - cached[0] < _HR_VERIFY_TTL:
                result = cached[1]              # 用缓存不占本轮配额
            elif verified < _HR_VERIFY_PER_ROUND:
                verified += 1
                result = self._verify_hr_at_site(t)
            else:
                # 本轮核对配额用完：这颗先留着，下一轮再核。宁可晚删，不拿没核过的种子冒险
                keep_hashes.add(t.hash)
                kept_pending += 1
                deferred += 1
                continue

            if isinstance(result, tuple) and result[0] == "hr":
                keep_hashes.add(t.hash)
                kept_hr += 1
                logger.info(f"条件删种跳过（站点确认是 H&R，要求 {result[1]:g} 小时）：{t.name}")
                try:
                    from notify import notify_event

                    notify_event(
                        "hr",
                        "H&R 种子已保留（站点确认）",
                        fields={
                            "站点": str(t.site or "未知"),
                            "要求做种": f"{float(result[1] or 0):g} 小时",
                            "原因": str(reason),
                        },
                        blocks=[str(t.name or "").split("__meta.")[0][:90]],
                        level="warn",
                        # 同一颗种子只要还在保留状态，每轮检查都会命中；不压就是每 10 分钟一条
                        dedup_key=f"hr:{t.hash}",
                        dedup_seconds=6 * 3600,
                    )
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"发送 H&R 通知失败（不影响删种）: {e}")
            elif result == "unsupported":
                continue                        # 站点核不了，按原规则删
            elif result == "failed":
                fails = _HR_VERIFY_FAILS.get(key, 0) + 1
                _HR_VERIFY_FAILS[key] = fails
                if fails < _HR_VERIFY_MAX_FAILS:
                    keep_hashes.add(t.hash)
                    kept_pending += 1
                    deferred += 1
                    continue
                logger.warning(f"H&R 复核连续 {fails} 次失败，本颗按原规则处理：{t.name}")

        for t, reason, qb in picked:
            if t.hash in keep_hashes:
                continue
            to_delete.setdefault(id(qb), []).append(t.hash)

        deleted = 0
        qb_by_id = {}
        for _t, _r, qb in picked:
            qb_by_id[id(qb)] = qb
        for key, hashes in to_delete.items():
            qb = qb_by_id.get(key)
            if qb is None or not hashes:
                continue
            hash_set = set(hashes)
            removed = []
            try:
                # 删之前先汇报一次，让站点尽快记下这一轮做种数据
                qb.reannounce(hashes)
                detail = getattr(qb, "delete_torrents_detail", None)
                if callable(detail):
                    ok, removed, left = detail(hashes)
                else:
                    ok = qb.delete_torrents(hashes)
                    removed = hashes if ok else []
                    left = [] if ok else hashes
                if not ok:
                    # 一批里只剩几颗删不掉时，只有那几颗顺延下一轮；真删掉的那批要照常记账，
                    # 否则下一轮它们已不在列表里、任何规则都不再命中，删种记录永久缺失
                    deferred += len(left) or len(hashes)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"条件删种执行失败：{e}")
                deferred += len(hashes)
                continue
            removed_set = {str(h).lower() for h in removed if h}
            for t, reason, _qb2 in picked:
                if t.hash in hash_set and str(t.hash or "").lower() in removed_set:
                    logger.info(f"条件删种: {t.name}（{reason}）")
                    self._record_deletion(t, reason, rule=self._rule_of_reason(reason))
                    deleted += 1

        if skipped_protected:
            logger.info(f"条件删种：{skipped_protected} 颗种子命中保护名单，跳过")
        summary = f"条件删种完成，本次共删除 {deleted} 个种子"
        extra = []
        if kept_hr:
            extra.append(f"站点确认为 H&R 保留 {kept_hr} 颗")
        if kept_pending:
            extra.append(f"H&R 还没核完先留着 {kept_pending} 颗")
        if deferred:
            extra.append(f"顺延到下一轮 {deferred} 颗")
        if extra:
            summary += "（" + "，".join(extra) + "）"
        logger.info(summary)
        return deleted

    @single_flight("clean_by_seed_volume")
    def clean_by_seed_volume(self) -> int:
        """动态删种：保种总量超过上限时，按「做种时长从长到短」删掉最早的种子。

        触发条件只有一个数字：`brush.seed_volume_gb`（GiB，0 = 关闭）。总量 = 正在做种的
        已完成种子体积之和；超过上限就从头删，删到回到上限以下为止。

        与其它参数的分工（这几条是刻意的，别改成互相覆盖）：
        - 与「做种时长 / 分享率」并存：那两条按「做够了没有」删，属于到期回收；这里按
          「盘上堆太多」删，属于容量回收。同一个检查周期里先跑条件删种，这条看到的是
          删完之后的总量，不会把同一颗种子重复算两次。
        - 时长优先：还没做满「做种时长」的种子不进候选。它们还背着站点的做种义务，按容量
          回收等于把到期回收那条路绕过去；它们照旧计入总量（确实占着盘），所以总量超限、
          池子里全是没做满时长的种子时这一轮一颗都不删、也不加种，等它们做满时长后自然
          进回收队列。`seed_time` 填 0 表示没有时长义务，不受此限。
        - 与 `site_quota` 不冲突：site_quota 管「加种闸门」（该站占用超了就不再抓种/加种），
          这条管「已经在保种的存量」；加种侧也会在读到这里超限时本轮不加种，避免边加边删。
        - 与保护名单 / 手动暂停 / H&R：这些种子既不计入总量、也不会被这条删掉（见 seeding_pool）。
        - 与删种时间窗：属于条件类，受它约束。免费到期、促销失效这两条止损规则只看「还在
          下载」的种子（`if torrent.completed: continue`），删的不是已完成做种的那批，腾不出
          这里的额度；检查顺序上本规则也排在促销复核之前，两条各删各的、互不影响。
        - 每轮最多删 `condition_delete_max_per_round` 颗（0 = 不限制），剩下的下一轮继续，
          避免一次把几百颗种子连着文件一起删。
        """
        cfg = self._config.brush
        try:
            limit_gb = float(getattr(cfg, "seed_volume_gb", 0) or 0)
        except (TypeError, ValueError):
            limit_gb = 0.0
        if limit_gb <= 0:
            return 0
        if not self._in_delete_window():
            logger.info("当前不在删种时间窗，本轮跳过保种总量删种")
            return 0
        # H&R 名单读不到就整条不删：删错 H&R 种要挨站点处罚，比少删几颗严重得多
        hr_keys = self._hr_keys_or_skip("保种总量删种")
        if hr_keys is None:
            return 0

        pool = self.seeding_pool(hr_keys)
        seeding, total = pool
        if getattr(self, "_pool_partial", False):
            logger.warning(
                "保种总量统计不完整（有下载器读不到），本轮按已读到的部分判断；"
                "少算只会少删，不会误删"
            )
        limit_bytes = int(limit_gb * 1024 ** 3)
        # 排除明细（H&R / 保护名单 / 手动暂停…）在这条规则的每条日志后面都带上：
        # 「上限没触发」最常见的原因不是规则坏了，而是用户按仪表盘「做种体积」设的数，
        # 而那个数把这批不能删的种子也算进去了。
        excluded_note = self._pool_excluded_summary()
        if total <= limit_bytes:
            logger.info(
                f"保种总量 {total / 1024 ** 3:.2f} GiB，未超过上限 {limit_gb:g} GiB，跳过"
                + excluded_note
            )
            return 0

        # 时长优先：没做满「做种时长」的种子不进候选。它们仍然计入总量（确实占着盘），
        # 只是不可删——否则盘一满就把才做种两小时的种子连文件删掉，把到期回收那条路绕过。
        try:
            seed_time_h = float(getattr(cfg, "seed_time", 0) or 0)
        except (TypeError, ValueError):
            seed_time_h = 0.0
        need_seconds = int(seed_time_h * 3600) if seed_time_h > 0 else 0
        eligible = [
            item for item in seeding
            if need_seconds <= 0 or int(getattr(item[0], "seeding_time", 0) or 0) >= need_seconds
        ]
        blocked = len(seeding) - len(eligible)

        # 最早的先走：seeding_time 越大 = 完成做种越早
        seeding = eligible
        seeding.sort(key=lambda item: int(getattr(item[0], "seeding_time", 0) or 0), reverse=True)
        try:
            cap = int(getattr(cfg, "condition_delete_max_per_round", 20) or 0)
        except (TypeError, ValueError):
            cap = 20

        picked: List[tuple] = []
        freed = 0
        capped = False
        for t, qb, size in seeding:
            if total - freed <= limit_bytes:
                break
            if cap > 0 and len(picked) >= cap:
                capped = True
                break
            picked.append((t, qb, size))
            freed += size
        if not picked:
            if blocked:
                logger.info(
                    f"保种总量 {total / 1024 ** 3:.2f} GiB 超过上限 {limit_gb:g} GiB，"
                    f"但其余 {blocked} 颗都还没做满保种时长 {seed_time_h:g} 小时，"
                    f"本轮不删（时长优先）" + excluded_note
                )
            return 0
        # 「还有几颗要删」只在被每轮上限截住时才存在：正常删到上限以下就是收工，
        # 剩下那些种子本来就该留着（以前把整池剩余都算成「留到下一轮」，日志会
        # 出现「删 1 颗，另有 199 颗留到下一轮」，看着像被限流，其实已经够了）。
        deferred = 0
        # 下一轮「照着现在这个上限还能不能压下去」：只有把剩下的可删种子全删光、
        # 总量还是超上限，才算真的卡住了（卡在时长或池子不够）。
        still = total - freed
        if capped:
            for _t, _qb, size in seeding[len(picked):]:
                if still <= limit_bytes:
                    break
                still -= size
                deferred += 1
        left_eligible = len(seeding) - len(picked)
        exhausted = capped and left_eligible > 0 and deferred >= left_eligible and still > limit_bytes
        # 删后到底回没回到上限以下，要按真实数字说：以前只要没撞到每轮上限就写
        # 「删后已回到上限以下」，可池子里可能有一大批没做满保种时长的种子被时长优先挡住，
        # 把这些合格的种子全删完仍然超上限——那时日志一边说「已回到上限以下」、
        # 一边又说「另有 N 颗还没做满时长保留」，两句自相矛盾，用户会以为容量已经回落，
        # 其实下一轮也不会再删（可删的都删完了），盘一直超着。
        after = total - freed
        if after <= limit_bytes:
            # 这里只是「打算删」的预告：真正腾出多少要看删除执行结果，所以只说到「预计回到」，
            # 不要在这里断言「已在上限以下」——删失败时那句就是假话。
            tail = f"，删后预计回到 {after / 1024 ** 3:.2f} GiB"
        elif blocked:
            tail = (
                f"，删完预计仍超出 {after / 1024 ** 3:.2f} GiB：剩下 {blocked} 颗都没做满保种时长 "
                f"{seed_time_h:g} 小时（时长优先，等它们做满后自然进回收队列）"
            )
        else:
            tail = (
                f"，删完预计仍超出 {after / 1024 ** 3:.2f} GiB（池子里已经没有可删的种子，"
                f"可放宽「保种总量」上限或调小「做种时长」）"
            )
        if capped:
            if exhausted:
                # 撞了每轮上限，但把剩下的可删种子下一轮全删光也回不到上限以下：
                # 真正卡住的是「时长优先」那批，不能只说「预计再删 N 颗」让人以为在慢慢往下压。
                tail = "，撞到每轮上限；剩下的可删种子全删完也到不了上限以下"
                if blocked:
                    tail += (
                        f"，另有 {blocked} 颗没做满保种时长 {seed_time_h:g} 小时，要等它们做满"
                    )
            elif deferred:
                tail = f"，撞到每轮上限，下一轮预计再删 {deferred} 颗"
        logger.info(
            f"保种总量 {total / 1024 ** 3:.2f} GiB 超过上限 {limit_gb:g} GiB，"
            f"本轮按做种时长从长到短删 {len(picked)} 颗（约 {freed / 1024 ** 3:.2f} GiB）"
            + tail
            + excluded_note
        )

        # 按下载器分组批量删：同一台只汇报一次、只发一次删除请求
        by_qb: Dict[int, tuple] = {}
        for t, qb, size in picked:
            entry = by_qb.setdefault(id(qb), (qb, [], 0))
            entry[1].append(t)
            by_qb[id(qb)] = (qb, entry[1], entry[2] + size)

        deleted = 0
        deferred_fail = 0
        # 删除失败的这批体积没有真的腾出来：`freed` 是挑选阶段的「打算删」，
        # 若直接拿它算「删后总量」，日志会宣称已经回到上限以下，而盘上其实还堆着。
        failed_bytes = 0
        for qb, torrents, qb_bytes in by_qb.values():
            hashes = [t.hash for t in torrents if t.hash]
            # 这一批里「拿不到 hash、删不了」的体积。删除失败时要从 qb_bytes 里扣掉它，
            # 因为这份体积上面已经加进 failed_bytes 过一次了：qb_bytes 是整批（含 missing），
            # 再加一次就是把这几颗算了两遍 —— 「删后总量」虚高，日志会据此建议用户去放宽
            # 「保种总量」上限，实际盘上并没有那么满。
            missing_bytes = 0
            if not hashes:
                # 全都没有 hash（qB 拉不到指纹）：这批没法删，体积同样要算回未腾出
                deferred_fail += len(torrents)
                failed_bytes += qb_bytes
                continue
            # 同一批里「部分有 hash、部分没有」是最容易出错的一档：能指名删的只有有 hash 的，
            # 没 hash 的那几颗既不会被删、也不该算成腾出了体积。以前只兜了「整批都没有 hash」，
            # 部分缺失时那几颗被当成删成功 —— 汇总会宣称「已在上限以下」，盘上其实还堆着，
            # 删种记录里也会多出一条从没真删过的种子。
            missing = [t for t in torrents if not t.hash]
            if missing:
                # 体积与保种总量/仪表盘同口径：优先 total_size（含未选中文件），退回 size。
                missing_bytes = sum(
                    int(getattr(t, "total_size", 0) or 0) or int(getattr(t, "size", 0) or 0)
                    for t in missing
                )
                deferred_fail += len(missing)
                failed_bytes += missing_bytes
                logger.warning(
                    f"保种总量删种：{len(missing)} 颗种子拿不到 infohash，没法指名删除，"
                    f"约 {missing_bytes / 1024 ** 3:.2f} GiB 仍占着盘（下一轮重试）"
                )
            try:
                # 和其它删种分支一致：删前先汇报一次，让站点尽快记下这一轮做种数据
                qb.reannounce(hashes)
                # 按「到底删掉了哪些」记账：qB 删一批只删掉一部分是常态（某个种被别的任务
                # 占着、文件删不掉）。以前只认 delete_torrents 的布尔值，一批里删掉 9 颗剩 1 颗
                # 也会被整批算成「没删成」——那 9 颗既不写删种记录（删种历史/日报永久少几条），
                # 体积又整批计进 failed_bytes，「删后总量」虚高，日志还会建议用户去放宽
                # 「保种总量」上限，而盘上其实已经腾出来了。条件删种那边早就改用 detail 了。
                detail = getattr(qb, "delete_torrents_detail", None)
                if callable(detail):
                    _all_gone, gone, still = detail(hashes)
                else:
                    gone = list(hashes) if qb.delete_torrents(hashes) else []
                    still = [] if gone else list(hashes)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"保种总量删种执行失败（下一轮重试）: {e}")
                deferred_fail += len(hashes)
                failed_bytes += max(0, qb_bytes - missing_bytes)
                continue
            gone_set = {str(h).lower() for h in (gone or [])}
            still_set = {str(h).lower() for h in (still or [])}
            deleted_this = 0
            for t in torrents:
                h = str(getattr(t, "hash", "") or "").lower()
                if not h:
                    # 没 hash 的没删成（见上面 missing 那段），别在「删种记录」里记成已删
                    continue
                if h in gone_set and h not in still_set:
                    deleted_this += 1
                    continue
                # 没被确认删掉的一颗颗算「仍占着盘」，不再整批一起算
                deferred_fail += 1
                failed_bytes += (
                    int(getattr(t, "total_size", 0) or 0) or int(getattr(t, "size", 0) or 0)
                )
            deleted += deleted_this
            for t in torrents:
                if not t.hash:
                    continue
                h = str(t.hash or "").lower()
                if h in still_set or h not in gone_set:
                    continue
                self._record_deletion(
                    t,
                    f"保种总量 {total / 1024 ** 3:.1f} GiB 超过 {limit_gb:g} GiB，删最早的",
                    rule="保种总量",
                )

        after_real = total - freed + failed_bytes
        summary = f"保种总量删种完成，本次共删除 {deleted} 个种子"
        if after_real > limit_bytes and not capped:
            if blocked:
                summary += (
                    f"（删后总量仍约 {after_real / 1024 ** 3:.2f} GiB，"
                    f"高于上限 {limit_gb:g} GiB：可删的这批已经删完，"
                    f"剩下的 {blocked} 颗要等它们做满保种时长）"
                )
            else:
                summary += (
                    f"（删后总量仍约 {after_real / 1024 ** 3:.2f} GiB，"
                    f"高于上限 {limit_gb:g} GiB：池子里可删的种子已经删完，"
                    f"可放宽「保种总量」上限）"
                )
        elif after_real <= limit_bytes:
            # 真实剩余（已扣掉没删掉的那部分）确实回到上限以下，才可以这样说
            summary += f"（删后回到 {after_real / 1024 ** 3:.2f} GiB，已在上限以下）"
        if deferred:
            # 与上面的预告保持一套说法：剩余可删的种子全删光也回不到上限以下时，
            # 不能再说「下一轮预计再删 N 颗」，否则看起来像在慢慢往下压，其实卡在时长上
            if exhausted:
                summary += "（受每轮上限限制，剩下的可删种子全删完也到不了上限以下"
                if blocked:
                    summary += f"，另有 {blocked} 颗没做满保种时长 {seed_time_h:g} 小时"
                summary += "）"
            else:
                summary += f"（受每轮上限限制，下一轮预计再删 {deferred} 颗）"
        if deferred_fail:
            summary += (
                f"（{deferred_fail} 颗删除失败、约 {failed_bytes / 1024 ** 3:.2f} GiB 仍占着盘，"
                f"下一轮重试）"
            )
        if exhausted and blocked:
            # 卡在「可删的删完了、剩下的没做满时长」时，把口径差额也带上：
            # 这时用户最想不通的就是「明明盘上比上限多」，答案通常在 H&R / 暂停那批里。
            summary += excluded_note
        logger.info(summary)
        return deleted

    # ------------------------------------------------- 掉线下载器的持久记录
    @staticmethod
    def _offline_state_path() -> Path:
        return data_dir() / "qb_offline_state.json"

    def _read_offline_state(self) -> Dict[str, float]:
        """{下载器地址: 第一次读不到的时间戳}，用于「掉线满 N 小时就先不计入」。

        落盘而不是只放内存：进程重启后掉线时长要接着算，否则每重启一次就重新计时，
        配了 6 小时的用户永远等不到忽略生效。
        """
        try:
            raw = json.loads(self._offline_state_path().read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                out: Dict[str, float] = {}
                for key, value in raw.items():
                    try:
                        stamp = float(value or 0)
                    except (TypeError, ValueError):
                        continue
                    if stamp > 0:
                        out[str(key)] = stamp
                return out
        except Exception:  # noqa: BLE001
            pass
        return {}

    def _write_offline_state(self, state: Dict[str, float]) -> None:
        path = self._offline_state_path()
        tmp = path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"写下载器掉线状态失败（不影响统计，下次再写）: {e}")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def seeding_pool(
        self,
        hr_keys: Optional[Dict[tuple, float]] = None,
    ) -> Tuple[List[tuple], int]:
        """当前「可回收保种池」：([(torrent, qb, size)], 合计字节)。

        删种与加种闸门共用这一个口径，两处不能各算一套：
        - 只算已下完、状态在 SEEDING_STATES 的种子（正在做种）；
        - 保护名单、H&R 名单里的种子不算——它们不能被删，计进总量只会逼规则去删别的种；
        - 体积与仪表盘「做种体积」、站点配额统计同一口径：优先 qB 的 `total_size`
          （种子总大小，含未选中的文件），退回 `size`（已选中文件）。以前这里反着取
          `size` 优先，于是仪表盘显示「做种体积 3692 GiB」、保种总量规则却算出 3400 GiB，
          用户按仪表盘设的上限永远触发不了，两块数字对不上还查不出原因。

        hr_keys 不传时按 `_hit_and_run_keys()`（读失败当没有 H&R）——只用于闸门这类
        「算大一点没关系」的场景；真正要删的路径必须传严格读出来的名单。

        返回值里的 `total` 只在 `self._pool_partial` 为 False 时才代表真实总量：只要有一台
        下载器读不到，就少算了那台的种子。**删种侧**少算只是少删几颗（安全），**加种闸门**
        少算会以为还没到上限、继续往盘里塞，所以要拿 `_pool_partial` 单独判一道。
        """
        if hr_keys is None:
            hr_keys = self._hit_and_run_keys()
        keep = self._keep_tokens()
        items: List[tuple] = []
        total = 0
        self._pool_partial = False
        self._pool_ignored = []
        # 被口径排除掉的那几类（暂停/停止、H&R、保护名单、没下完、体积读不出）按类别记颗数和体积：
        # 「保种总量」规则和仪表盘「做种体积」不是一套口径（后者包含 H&R / 保护名单 / 手动暂停），
        # 用户照着仪表盘的数字设上限、规则却一直不触发时，唯一的解释就在这几个数字里。
        self._pool_excluded: Dict[str, Dict[str, int]] = {}

        def _excluded(kind: str, size: int) -> None:
            slot = self._pool_excluded.setdefault(kind, {"count": 0, "bytes": 0})
            slot["count"] += 1
            slot["bytes"] += max(0, int(size or 0))
        # 掉线下载器忽略时长：0 = 一台读不到就算总量不完整（默认，最保守）
        try:
            ignore_hours = float(
                getattr(getattr(self._config, "brush", None), "seed_pool_offline_ignore_hours", 0) or 0
            )
        except (TypeError, ValueError):
            ignore_hours = 0.0
        offline = self._read_offline_state()
        offline_changed = False
        now_ts = time.time()
        for qb in self._qbs:
            key = str(getattr(qb, "qb_url", "") or "")
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                since = float(offline.get(key) or 0) if key else 0.0
                if key and since <= 0:
                    # 第一次读不到：从此刻开始计时（重启后从状态文件里读回来，不重新计时）
                    since = now_ts
                    offline[key] = since
                    offline_changed = True
                hours = (now_ts - since) / 3600 if since > 0 else 0.0
                if ignore_hours > 0 and since > 0 and hours >= ignore_hours:
                    # 掉线够久：先不计入它，别让一台长期关机的机器把加种一直卡住
                    self._pool_ignored.append({"url": key, "hours": round(hours, 1)})
                    if _OFFLINE_WARNED.get(key) != since:
                        _OFFLINE_WARNED[key] = since
                        logger.warning(
                            f"下载器 {key} 已连续 {hours:.1f} 小时读不到，超过「掉线下载器忽略时长」"
                            f"{ignore_hours:g} 小时，保种总量统计先不计入它: {e}"
                        )
                    continue
                logger.warning(f"统计保种总量时读取下载器失败，该下载器未计入（总量不完整）: {e}")
                self._pool_partial = True
                continue
            if key and key in offline:
                # 读得到了：立刻清掉掉线起点，重新计入
                offline.pop(key, None)
                offline_changed = True
                _OFFLINE_WARNED.pop(key, None)
            for t in torrents:
                state = str(getattr(t, "state", "") or "")
                size = int(getattr(t, "total_size", 0) or 0) or int(getattr(t, "size", 0) or 0)
                if size <= 0:
                    _excluded("size_zero", 0)
                    continue
                if not getattr(t, "completed", False):
                    _excluded("unfinished", size)
                    continue
                if state not in SEEDING_STATES:
                    # 手动暂停/停止单独一类（用户意图：这颗留着），其余（error/missingFiles 等）归「其它状态」
                    _excluded("paused" if state in USER_PAUSED_STATES else "other_state", size)
                    continue
                if self._is_protected(t, keep):
                    _excluded("protected", size)
                    continue
                if (str(t.site or ""), str(t.torrent_id or "")) in hr_keys:
                    _excluded("hr", size)
                    continue
                items.append((t, qb, size))
                total += size
        if offline_changed:
            self._write_offline_state(offline)
        return items, total

    # 排除类别的展示名：顺序也是日志里的顺序（用户最想看到的是「暂停了几颗」）
    _POOL_EXCLUDED_LABELS = (
        ("paused", "手动暂停/停止"),
        ("hr", "H&R"),
        ("protected", "保护名单"),
        ("other_state", "其它状态（报错/缺文件等）"),
        ("unfinished", "没下完"),
    )

    def _pool_excluded_summary(self) -> str:
        """把 `seeding_pool` 排除掉的那几类拼成一句人话，附在「保种总量」日志后面。

        为什么要有这段：`seeding_pool` 按产品口径排除了 H&R、保护名单、手动暂停/停止的种子
        （它们不能被删，计进总量只会逼规则去删别的种），而仪表盘「做种体积」卡片是把这些
        全算进去的。用户照仪表盘的数去设「保种总量上限」，数字永远对不上、规则看着像没生效。
        有差额时把来源写清楚，比反复解释口径省事。
        """
        data = getattr(self, "_pool_excluded", None) or {}
        parts: List[str] = []
        total_bytes = 0
        for key, label in self._POOL_EXCLUDED_LABELS:
            slot = data.get(key) or {}
            count = int(slot.get("count") or 0)
            size = int(slot.get("bytes") or 0)
            if count <= 0 or size <= 0:
                continue
            total_bytes += size
            parts.append(f"{label} {count} 颗 {size / 1024 ** 3:.1f} GiB")
        if not parts:
            return ""
        return (
            f"（另有 {total_bytes / 1024 ** 3:.1f} GiB 按口径不计入保种总量："
            + "、".join(parts)
            + "；仪表盘「做种体积」包含这部分，所以会比这里大）"
        )

    def _pool_excluded_payload(self) -> Dict[str, Dict[str, float]]:
        """同一份排除明细的结构化版本，给接口/诊断卡用（体积统一 GiB）。"""
        data = getattr(self, "_pool_excluded", None) or {}
        out: Dict[str, Dict[str, float]] = {}
        for key, label in self._POOL_EXCLUDED_LABELS:
            slot = data.get(key) or {}
            count = int(slot.get("count") or 0)
            size = int(slot.get("bytes") or 0)
            if count <= 0 or size <= 0:
                continue
            out[key] = {"label": label, "count": count, "gb": round(size / 1024 ** 3, 1)}
        return out

    @single_flight("clean_by_car_rules")
    def clean_by_car_rules(self) -> int:
        """黑车 / 慢车：两条「下载+上传」组合规则。

        单看下载速度只能识别「下不动」，看不出「下得飞快但一点也传不出去」——
        后者才是最亏的：占满下行、吃光下载位，上传却接近 0。所以这两条都要求
        **下载和上传两个条件同时满足，并且连续满足 N 分钟**，避免速度抖动时误删。

        - 黑车：下载 ≥ black_car_dl_speed 且上传 < black_car_up_speed
        - 慢车：下载 < slow_car_dl_speed 且上传 < slow_car_up_speed
        只判未下载完成的种子（下完的种上传低交给「低速上传持续就删」）。
        H&R 种子、保护名单、用户手动暂停/停止的种子跳过（暂停时两侧速度都是 0，
        照阈值判会稳定命中「慢车」）；不在删种时间窗时整轮不动。
        """
        cfg = self._config.brush
        black_dl = float(getattr(cfg, "black_car_dl_speed", 5.0) or 0)
        black_up = float(getattr(cfg, "black_car_up_speed", 0.5) or 0)
        black_min = int(getattr(cfg, "black_car_minutes", 10) or 0)
        slow_dl = float(getattr(cfg, "slow_car_dl_speed", 0.5) or 0)
        slow_up = float(getattr(cfg, "slow_car_up_speed", 0.2) or 0)
        slow_min = int(getattr(cfg, "slow_car_minutes", 5) or 0)
        black_on = bool(getattr(cfg, "black_car_enabled", False)) and black_min > 0
        slow_on = bool(getattr(cfg, "slow_car_enabled", False)) and slow_min > 0
        # 四个阈值里任何一个填 0，这条规则都不会按用户以为的方式工作，和「低速下载 /
        # 低速上传」两条规则一样，0 一律按「该规则不生效」处理，并且把是哪一项归零说清楚：
        #   - 黑车下载下限 0：变成「但凡在下载的都算黑车」，配上上传阈值会在 N 分钟后
        #     把整批未完成种子连文件删光；
        #   - 其余三项 0：比较式恒假（速度不可能小于 0），规则看着是开的、日志也说在跑，
        #     实际一颗种子都不会命中，用户以为清理在工作，其实一直空转。
        zero_off: List[str] = []
        if black_on and black_dl <= 0:
            zero_off.append("黑车下载下限 black_car_dl_speed=0（等于任何下载速度都算黑车，会误删整批未完成种）")
            black_on = False
        if black_on and black_up <= 0:
            zero_off.append("黑车速度上限 black_car_up_speed=0（上传速度不可能小于 0，规则永远不会命中）")
            black_on = False
        if slow_on and slow_dl <= 0:
            zero_off.append("慢车下载上限 slow_car_dl_speed=0（下载速度不可能小于 0，规则永远不会命中）")
            slow_on = False
        if slow_on and slow_up <= 0:
            zero_off.append("慢车速度上限 slow_car_up_speed=0（上传速度不可能小于 0，规则永远不会命中）")
            slow_on = False
        for item in zero_off:
            if item in _CAR_ZERO_WARNED:
                continue
            _CAR_ZERO_WARNED.add(item)
            logger.warning(f"{item}，已按关闭处理；要用这条规则请把阈值调到大于 0")
        if not zero_off:
            _CAR_ZERO_WARNED.clear()
        if not black_on and not slow_on:
            _CAR_SINCE.clear()
            return 0
        if not self._in_delete_window():
            logger.info("当前不在删种时间窗，本轮跳过黑车/慢车清理")
            return 0
        hr_keys = self._hr_keys_or_skip("黑车/慢车清理")
        if hr_keys is None:
            return 0
        keep = self._keep_tokens()
        now = time.time()
        count = 0
        logger.info(
            "开始黑车/慢车检查："
            + (f"黑车 {black_dl:g}+ MiB/s 下载但上传 <{black_up:g} MiB/s 持续 {black_min} 分钟；" if black_on else "黑车关闭；")
            + (f"慢车 下载 <{slow_dl:g} 且上传 <{slow_up:g} MiB/s 持续 {slow_min} 分钟" if slow_on else "慢车关闭")
        )
        alive = set()
        for qb in self._qbs:
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                # 一台下载器连不上不该让整条规则（甚至整轮刷流）跟着停：只跳过这一台
                logger.warning(f"读取下载器种子失败，黑车/慢车清理跳过该下载器: {e}")
                continue
            for torrent in torrents:
                if torrent.completed:
                    continue
                alive.add(torrent.hash)
                if self._is_protected(torrent, keep):
                    # 同「低速下载」：跳过时清计时，移出保护名单后重新起算。
                    _CAR_SINCE.pop(torrent.hash, None)
                    continue
                if (getattr(torrent, "state", "") or "") in USER_PAUSED_STATES:
                    # 用户手动暂停/停止的下载种：dlspeed/upspeed 都是 0，照阈值判会稳定命中
                    # 「慢车」，窗口到点连文件删掉。暂停是用户意图，清计时跳过。
                    _CAR_SINCE.pop(torrent.hash, None)
                    continue
                dl = (getattr(torrent, "dlspeed", 0) or 0) / 1024 / 1024
                up = (getattr(torrent, "upspeed", 0) or 0) / 1024 / 1024
                kind = ""
                # 黑车优先：下载快 + 上传极低，信息量比「双双偏低」更大
                if black_on and dl >= black_dl and up < black_up:
                    kind = "black"
                elif slow_on and dl < slow_dl and up < slow_up:
                    kind = "slow"
                if not kind:
                    _CAR_SINCE.pop(torrent.hash, None)
                    continue
                window = (black_min if kind == "black" else slow_min) * 60
                state = _CAR_SINCE.get(torrent.hash)
                if not state or state[0] != kind:
                    # 换规则或第一次命中：从这一刻重新计时
                    _CAR_SINCE[torrent.hash] = (kind, now)
                    continue
                if now - state[1] < window:
                    continue
                if (str(torrent.site or ""), str(torrent.torrent_id or "")) in hr_keys:
                    # H&R 种不按这条删，计时清掉：H&R 标记变化后从那一刻重新起算。
                    _CAR_SINCE.pop(torrent.hash, None)
                    logger.info(f"黑车/慢车但带 H&R 标记，保留继续处理: {torrent.name}")
                    continue
                if kind == "black":
                    reason, rule = "下载快但几乎不上传（黑车）", "黑车"
                    detail = (
                        f"下载 {dl:.2f} MiB/s（阈值 ≥{black_dl:g}）、上传 {up:.2f} MiB/s"
                        f"（阈值 <{black_up:g}），已持续 {int((now - state[1]) / 60)} 分钟"
                    )
                else:
                    reason, rule = "下载与上传双低（慢车）", "慢车"
                    detail = (
                        f"下载 {dl:.2f} MiB/s（阈值 <{slow_dl:g}）、上传 {up:.2f} MiB/s"
                        f"（阈值 <{slow_up:g}），已持续 {int((now - state[1]) / 60)} 分钟"
                    )
                logger.info(f"{reason}，删除种子: {torrent.name} | {detail}")
                try:
                    # 删前汇报一次，别让站点少记这一轮
                    qb.reannounce([torrent.hash])
                    if not qb.delete_torrents([torrent.hash]):
                        logger.warning(f"删除黑车/慢车种子未成功（下载器返回失败），下一轮重试: {torrent.name}")
                        continue
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"删除黑车/慢车种子失败: {e}")
                    continue
                self._record_deletion(torrent, reason, rule=rule, detail=detail)
                _CAR_SINCE.pop(torrent.hash, None)
                count += 1
        for h in list(_CAR_SINCE.keys()):
            if h not in alive:
                _CAR_SINCE.pop(h, None)
        logger.info(f"黑车/慢车清理完成，本次删除种子数:{count}")
        return count

    def clean_by_add_timeout(self) -> int:
        """添加超时：加入下载器后「真正在下载」的累计时长超过 N 小时仍未下完就删。

        计时用 qB 的 `time_active`（libtorrent 的 active_duration，累计活动时长）：
        **手动暂停/停止的时段不算**，所以「你按了暂停 → 恢复后立刻被判超时删掉」不会发生，
        暂停也不会累计成超时；但**排队、等待（stalledDL）的时段是照算的**（生产上实测
        `time_active ≈ 加入后经过的时间`），这条规则本来就是用来收「一直没连上 peer、
        永远下不完」的种，等待时间算进去才是预期语义。
        老版本 qB 没有这个字段（读不到/为 0）时退回「加入后经过的挂钟时间」，行为与以前一致。
        这条兜底的是「一直在下但下不完」的种（低速但速度不为 0、反复重连 tracker）。

        0 小时关闭；H&R 种子、保护名单、以及用户手动暂停/停止的种子跳过；不在删种时间窗时不动。
        """
        hours = float(getattr(self._config.brush, "add_timeout_hours", 0) or 0)
        if hours <= 0:
            return 0
        if not self._in_delete_window():
            logger.info("当前不在删种时间窗，本轮跳过添加超时清理")
            return 0
        hr_keys = self._hr_keys_or_skip("添加超时清理")
        if hr_keys is None:
            return 0
        keep = self._keep_tokens()
        limit = hours * 3600
        count = 0
        for qb in self._qbs:
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                # 一台下载器连不上不该让整条规则（甚至整轮刷流）跟着停：只跳过这一台
                logger.warning(f"读取下载器种子失败，添加超时清理跳过该下载器: {e}")
                continue
            for torrent in torrents:
                if torrent.completed:
                    continue
                if self._is_protected(torrent, keep):
                    continue
                if (getattr(torrent, "state", "") or "") in USER_PAUSED_STATES:
                    # 手动暂停/停止的种一律不自动删：暂停时下载计时本来就不增长，
                    # 「加入这么久还没下完」是用户自己按了暂停，不是下不动
                    continue
                # 优先用 qB 的累计活动时长（手动暂停/停止的时段不算，排队/等待照算）；字段缺失或为 0 时退回挂钟
                active = float(getattr(torrent, "active_time", 0) or 0)
                dltime = float(getattr(torrent, "dltime", 0) or 0)
                elapsed = active if active > 0 else dltime
                if elapsed < limit:
                    continue
                if (str(torrent.site or ""), str(torrent.torrent_id or "")) in hr_keys:
                    logger.info(f"添加超时但带 H&R 标记，保留继续处理: {torrent.name}")
                    continue
                timed_by = "累计活动" if active > 0 else "加入时长（qB 未给活动时长，按挂钟算）"
                detail = (
                    f"{timed_by} {elapsed / 3600:.1f} 小时仍未下完"
                    f"（阈值 {hours:g} 小时，进度 {float(getattr(torrent, 'progress', 0) or 0) * 100:.1f}%）"
                )
                logger.info(f"添加超时，删除种子: {torrent.name} | {detail}")
                try:
                    qb.reannounce([torrent.hash])
                    if not qb.delete_torrents([torrent.hash]):
                        logger.warning(f"删除超时种子未成功（下载器返回失败），下一轮重试: {torrent.name}")
                        continue
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"删除超时种子失败: {e}")
                    continue
                self._record_deletion(torrent, "下载耗时超过上限仍未下完", rule="添加超时", detail=detail)
                count += 1
        logger.info(f"添加超时清理完成，本次删除种子数:{count}")
        return count

    # ------------------------------------------------ Tracker 报错核对
    # qB 各版本对「Tracker 报错」的表达方式完全不一样，所以判定不能依赖某一个过滤值：
    #   - 4.3+ 的 WebUI 有 status_filter="errored"（state 为 error / missingFiles）；
    #   - 更老的版本没有这个过滤值，传进去直接 400（或者压根没 include_trackers 参数）；
    #   - 最要命的一种：站点把种子删了，qB 里 state 仍然是「做种中」，只有 tracker 的
    #     状态消息写着 "Unregistered torrent" —— 这种在旧版界面上根本没有单独的菜单。
    # 所以这里三层兜底：服务端 errored 过滤 → 全量列表里按 state 判断 → tracker 消息扫描
    # （每轮只扫一段，轮转着把所有种过一遍）。三层都只是「找可疑对象」，真正删不删
    # 仍然要站点详情页确认，宁可漏检也不误删。
    @staticmethod
    def _tracker_error_text(info: dict) -> str:
        """从 qB 的种子信息里拼出 tracker 报错原文，给日志和删种记录用。"""
        msgs: List[str] = []
        for tr in (info.get("trackers") or []):
            if not isinstance(tr, dict):
                continue
            msg = str(tr.get("msg") or tr.get("message") or "").strip()
            if msg:
                msgs.append(msg)
            elif tr.get("status") == 4:
                msgs.append("tracker 没有响应")
        return "；".join(dict.fromkeys(msgs))[:200]

    @staticmethod
    def _tracker_host(url: str) -> str:
        try:
            return str(urlsplit(str(url or "")).hostname or "").strip().lower()
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _host_matches(host: str, domain: str) -> bool:
        """tracker 主机名是否落在该域名下：只认「完全相同」或「是它的子域」。

        以前这里写的是 `domain in host` 子串比较：站点 hdsky.me 会把
        tracker.hdsky.men（另一个站）也判成「同站」，删种前这道跨站兜底就形同虚设。
        """
        host_key = str(host or "").strip().lower()
        domain_key = str(domain or "").strip().lower()
        if host_key.startswith("www."):
            host_key = host_key[4:]
        if domain_key.startswith("www."):
            domain_key = domain_key[4:]
        if not host_key or not domain_key:
            return False
        return host_key == domain_key or host_key.endswith("." + domain_key)

    def _tracker_matches_site(self, info: dict, site_cfg) -> bool:
        """Tracker 域名是否对得上映射站点。

        同名种子可能同时存在于多个站，单靠「名字 → 站点」兜底有误删风险：
        A 站没有这颗种，不代表 B 站也没有。删之前要求至少有一个 tracker 域名
        属于该站（含 tracker_map 自定义映射）；一个都对不上就只记日志、不动种子。
        """
        trackers = [t for t in (info.get("trackers") or []) if isinstance(t, dict)]
        hosts = [self._tracker_host(t.get("url") or "") for t in trackers]
        hosts = [h for h in hosts if h]
        if not hosts:
            # 拿不到 tracker 地址时无法交叉核对；此时仍以 SeedMeta/唯一名字映射为准
            return True

        domains = set()
        for value in (getattr(site_cfg, "domain", ""), getattr(site_cfg, "base_url", "")):
            raw = str(value or "").strip().lower()
            if not raw:
                continue
            host = self._tracker_host(raw if "://" in raw else "http://" + raw)
            if host:
                domains.add(host[4:] if host.startswith("www.") else host)
        if not domains:
            return True

        try:
            rules = self._config.tracker_rules() or {}
        except Exception:  # noqa: BLE001
            rules = {}
        normalized_rules = {
            str(k or "").strip().lower(): str(v or "").strip().lower()
            for k, v in rules.items()
        }
        for host in hosts:
            if any(self._host_matches(host, domain) for domain in domains):
                return True
            mapped = normalized_rules.get(host, "")
            if mapped and any(self._host_matches(mapped, d) for d in domains):
                return True
        return False

    @staticmethod
    def _is_real_tracker(tr: dict) -> bool:
        """过滤 qB 列表里的 DHT / PeX / LSD 伪 tracker，只留真正的 HTTP(S) tracker。"""
        if not isinstance(tr, dict):
            return False
        url = str(tr.get("url") or "").strip()
        if not url:
            return False
        try:
            return bool(urlsplit(url).hostname)
        except Exception:  # noqa: BLE001
            return False

    @classmethod
    def _tracker_is_error(cls, tr: dict) -> bool:
        """单个 tracker 是否明确处于报错状态。

        - 命中「站点已删种 / 种子不存在」这类文案，算明确报错；
        - 命中「种子被冻结」文案，也算报错（qB 把它归在 Tracker 错误里）；
        - qB 的 status=4（not working）或 status=5（error）算明确报错；
        - status=0/1/2/3、没有 status、或只有含糊文案，都不算「已确认报错」，
          保守按「还可能有救」处理。
        """
        msg = str(tr.get("msg") or tr.get("message") or "").strip()
        if msg and FATAL_TRACKER_MSG_RE.search(msg):
            return True
        if msg and FROZEN_TRACKER_MSG_RE.search(msg):
            return True
        try:
            status = int(tr.get("status"))
        except (TypeError, ValueError):
            status = None
        return status in TRACKER_ERROR_STATUS

    @classmethod
    def _all_trackers_errored(cls, info: dict) -> bool:
        """是否这颗种子的「全部真实 tracker」都明确报错。

        只要还有一个 tracker 正常、正在更新、未联系、被禁用或状态不明，就不能删：
        同一颗种子可能同时挂着多个站的 tracker（转载/辅种），一个站删种不代表
        另一个站也删了。忽略 DHT/PeX/LSD 伪 tracker，否则它们的状态会让判定永远不成立。
        """
        trackers = [t for t in (info.get("trackers") or []) if cls._is_real_tracker(t)]
        if not trackers:
            return False
        return all(cls._tracker_is_error(t) for t in trackers)

    @staticmethod
    def _attach_trackers(client, info: dict) -> List[dict]:
        """给种子补上 tracker 明细：老版本客户端一次拿不回来，只能按 hash 单查。"""
        if info.get("trackers"):
            return info["trackers"]
        h = str(info.get("hash") or "")
        trs: List[dict] = []
        if h:
            try:
                trs = [t if isinstance(t, dict) else {} for t in (client.torrents_trackers(h) or [])]
            except Exception as e:  # noqa: BLE001
                logger.debug(f"读取种子 {h[:8]} 的 tracker 明细失败: {e}")
                trs = []
        info["trackers"] = trs
        return trs

    def _scan_tracker_msgs(self, qb, all_infos: List[dict], limit: int = 400) -> List[dict]:
        """挑出「有 tracker 在报错」的种子，作为核对候选。

        不能只认「Unregistered torrent」这类已删种文案：qB 把「Torrent frozen」
        「unexpected end of file」这些也算 Tracker 错误，老版本更是只在 tracker 状态
        消息里体现，没有任何过滤菜单。所以候选口径统一为：
        任一真实 HTTP(S) tracker 的 status >= 4，或带非空状态消息。
        候选不等于删除，后面仍要「全部 tracker 都报错 + 站点核对」才动手。

        整库逐颗查 tracker 太贵，默认一次取 400 颗（qB 5.x 的 info 能直接带 trackers），
        超过时按游标轮转着把库过一遍。
        """
        if not all_infos:
            return []
        total = len(all_infos)
        limit = max(1, min(int(limit or 0), total))
        key = f"{getattr(qb, 'qb_url', '')}|{getattr(qb, 'category', '')}"
        start = int(_TRACKER_SCAN_CURSOR.get(key, 0)) % total
        window = (all_infos + all_infos)[start:start + limit]
        _TRACKER_SCAN_CURSOR[key] = (start + limit) % total
        hits: List[dict] = []
        for info in window:
            trs = [t for t in self._attach_trackers(qb.qb, info) if self._is_real_tracker(t)]
            if not trs:
                continue
            if any(self._tracker_is_error(t) for t in trs):
                hits.append(info)
        return hits

    def _errored_torrent_infos(self, qb) -> List[dict]:
        """挑出「看起来 Tracker 报错」的种子，兼容新旧 qB。"""
        client = qb.qb
        rows: List[dict] = []
        errored_supported = True
        try:
            rows = client.torrents_info(
                status_filter="errored", category=qb.category, include_trackers=True
            ) or []
        except TypeError:
            # 客户端库太老，没有 include_trackers 这个参数
            try:
                rows = client.torrents_info(status_filter="errored", category=qb.category) or []
                for info in rows:
                    self._attach_trackers(client, info)
            except Exception as e:  # noqa: BLE001
                errored_supported = False
                logger.info(f"[{qb.category}] 这个 qB 版本不认 errored 筛选，改用全量扫描: {e}")
        except Exception as e:  # noqa: BLE001
            errored_supported = False
            logger.info(f"[{qb.category}] 这个 qB 版本不认 errored 筛选，改用全量扫描: {e}")

        try:
            # 一次把 tracker 明细带回来：不带的话，下面按窗口扫 200 颗种就要额外发
            # 200 次 torrents_trackers 请求（每 5 分钟一轮），qB 和站点都会被拖慢。
            # 老客户端库没有这个参数（TypeError）才退回逐颗补。
            try:
                all_infos = client.torrents_info(
                    category=qb.category, include_trackers=True
                ) or []
            except TypeError:
                all_infos = client.torrents_info(category=qb.category) or []
        except Exception as e:  # noqa: BLE001
            logger.warning(f"读取 qB 种子列表失败（Tracker 核对跳过这一台）: {e}")
            return rows

        if not errored_supported:
            rows = []
            for info in all_infos:
                state = str(info.get("state") or "")
                low = state.lower()
                if low == "missingfiles" or "error" in low:
                    self._attach_trackers(client, info)
                    rows.append(info)

        seen = {str(i.get("hash") or "") for i in rows}
        for info in self._scan_tracker_msgs(qb, all_infos):
            h = str(info.get("hash") or "")
            if h and h not in seen:
                rows.append(info)
                seen.add(h)
        return rows

    def _site_by_tracker_info(self, info: dict, sites: dict):
        """映射缺失时，按这颗种子挂的 tracker 域名反查站点配置。

        规则和「补站点标签」的 tracker 兜底一致：自定义「Tracker 域名映射规则」优先，
        其次按 tracker 主机名与站点 domain 的后缀匹配（tracker.totheglory.im → totheglory.im）。
        """
        hosts = [
            self._tracker_host(t.get("url") or "")
            for t in (info.get("trackers") or [])
            if isinstance(t, dict)
        ]
        hosts = [h for h in hosts if h]
        if not hosts:
            return None
        try:
            rules = parse_tracker_map(
                (self._config.tracker_map.rules if self._config.tracker_map else "") or ""
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"解析自定义 tracker 映射规则失败: {e}")
            rules = {}
        all_sites = list(self._config.sites or [])
        for host in hosts:
            custom = resolve_tracker_site(host, rules, all_sites) if rules else ""
            if custom and custom in sites:
                return sites[custom]
            for name, cfg in sites.items():
                # 和「补站点标签」的 tracker 兜底同口径：显式 domain → base_url → rss_url。
                # 只取 domain 的话，CookieCloud 一键添加 / 手写配置里的站点（只有 base_url）
                # 域名算空、永远匹配不上，这些站的 Tracker 报错种就一直核对不了、删不掉。
                raw_domain = (
                    getattr(cfg, "domain", "")
                    or getattr(cfg, "base_url", "")
                    or first_rss_url(getattr(cfg, "options", None) or {})
                )
                dom = _norm_domain(site_domain_of(raw_domain) or raw_domain)
                if dom and (host == dom or host.endswith("." + dom)):
                    return cfg
        return None

    @staticmethod
    def _find_site_tid(site_cfg, name: str) -> str:
        """按种子名在站内搜出种子 ID（只认去掉扩展名后完全同名）。"""
        fetcher = None
        try:
            fetcher = TorrentFetch(site_cfg)
            fn = getattr(fetcher, "find_torrent_id", None)
            if fn is None:
                return ""
            return str(fn(name) or "")
        except Exception as e:  # noqa: BLE001
            logger.info(f"按名字在站点搜种子失败（{getattr(site_cfg, 'name', '')}）: {e}")
            return ""
        finally:
            if fetcher is not None:
                try:
                    fetcher.close()
                except Exception:  # noqa: BLE001
                    pass

    def clean_by_tracker_error(self, cap: int = 12, ttl_hours: float = 6.0) -> int:
        """qB 里 Tracker 报错的种子，去站点核对：站点已经删种就本地也删（含已下载文件）。

        为什么必须核对：Tracker 报错的原因很多——站点删种只是其中一种，
        还有 passkey 失效、Cookie 过期、站点临时 502、被限流、客户端被临时封。
        后几种如果直接按报错删种，等于把还能做种的种子白白删掉。

        判定口径（保守优先）：
        - 只有这颗种子的所有真实 tracker 都明确报错（status=4 或站点删种文案），
          才继续去站点核对；任一 tracker 正常/未联系/禁用/状态不明都保留，
          避免跨站辅种被一个站的 404 连带删掉；
        - 只有站点详情页明确说「种子不存在 / 已被删除」，或详情页 404，才算站点删种；
        - 取不到详情页、登录失效、2FA 拦截、限流冷却，一律不下结论，留着下一轮再看；
        - 同一颗种子 `ttl_hours` 内只核对一次，每轮最多核对 `cap` 颗，每颗之间歇 2 秒，
          避免判不出来时每 5 分钟把站点问一遍、被判成风控；
        - 保护名单与「用户手动暂停/停止」的种子直接保留，不去站点核对、也不删。
        """
        if not self._qbs:
            return 0
        try:
            sites = {str(s.name): s for s in enabled_sites(self._config.sites or [])}
        except Exception as e:  # noqa: BLE001
            logger.warning(f"读取站点配置失败，跳过 Tracker 报错核对: {e}")
            return 0
        if not sites:
            return 0

        # 一次问清：先按服务端过滤取「出错状态」，再用 tracker 消息兜底（老版本没有 errored）
        pending: List[tuple] = []
        for qb in self._qbs:
            try:
                infos = self._errored_torrent_infos(qb)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"读取 Tracker 报错种子失败: {e}")
                continue
            for info in infos:
                h = str(info.get("hash") or "")
                if h:
                    pending.append((qb, info, h))
        if not pending:
            return 0

        # hash → (站点, 种子ID)：先查加种时记的映射，再用候选库按名字兜底。
        # 查询按三种大小写形态一起 IN、键统一小写，取值也用 hash_key（见 _site_by_hash 的说明）。
        hash_map: Dict[str, tuple] = {}
        hashes = [h for _, _, h in pending]
        try:
            for chunk in [hashes[i:i + 200] for i in range(0, len(hashes), 200)]:
                for row in SeedMeta.select().where(SeedMeta.hash.in_(hash_variants(chunk))):
                    hash_map[hash_key(row.hash)] = (str(row.site or ""), str(row.torrent_id or ""))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"按 hash 读取站点映射失败（Tracker 核对继续）: {e}")
        by_name: Dict[str, tuple] = {}
        try:
            names = [str(i.get("name") or "").split("__meta.")[0] for _, i, _ in pending]
            names = [n for n in names if n]
            name_hits: Dict[str, Set[tuple]] = {}
            for chunk in [names[i:i + 200] for i in range(0, len(names), 200)]:
                for row in TorrentDB.select().where(TorrentDB.name.in_(chunk)):
                    key = str(row.name)
                    name_hits.setdefault(key, set()).add((str(row.site or ""), str(row.torrent_id or "")))
            # 同名种子在多个站都存在时不能按名字兜底：可能拿 A 站的 404 去删 B 站的种。
            # 只有「名字唯一对应一个站点+种子ID」才允许作为映射。
            for name, hits in name_hits.items():
                hits = {h for h in hits if h[0] and h[1]}
                if len(hits) == 1:
                    by_name[name] = next(iter(hits))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"按名字读取种子记录失败（Tracker 核对继续）: {e}")

        now = time.time()
        checked = deleted = kept = skipped = 0
        protected = ttl_skipped = 0
        # 只靠内存判断就保留的颗数（tracker 没全报错 / 域名对不上映射站）：
        # 这些一颗都没打站点，单独计数，免得总结里把「看了一下 tracker 状态」
        # 报成「去站点核对过」。
        held = 0
        # 保护名单（标签/分类）对这颗种同样生效：文档承诺「命中保护名单不参与任何自动删种」，
        # 站点删种也算自动删种的一种——用户显式标了留着，就不在这里替他删。
        keep = self._keep_tokens()
        for qb, info, h in pending:
            if checked >= cap:
                logger.info(f"本轮 Tracker 核对已达上限 {cap} 颗，剩下的下一轮继续")
                break
            if keep and self._is_protected(info, keep):
                protected += 1
                logger.info(
                    f"Tracker 报错但命中保护名单，按用户标记保留（不核对站点）: {info.get('name') or h}"
                )
                continue
            if str(info.get("state") or "") in USER_PAUSED_STATES:
                # 手动暂停/停止的种一律不自动删：站点那边真删了，本地也只是一份占盘的数据，
                # 删不删由用户决定。这里不占核对配额、也不去打站点。
                kept += 1
                logger.info(
                    f"Tracker 报错但种被你手动暂停/停止，按用户意图保留: {info.get('name') or h}"
                )
                continue
            name = str(info.get("name") or "").split("__meta.")[0]
            err = self._tracker_error_text(info)

            site, tid = hash_map.get(hash_key(h)) or by_name.get(name) or ("", "")
            site_cfg = sites.get(site) if site else None
            if site_cfg is None or not tid:
                # 映射缺失（老种子、或库里记录被历史清理删掉）：先按 tracker 域名认站点，
                # 再按名字在站内精确搜种子 ID；两样都拿不到就只报备、不动手。
                guess = site_cfg or self._site_by_tracker_info(info, sites)
                if guess is not None:
                    site = str(getattr(guess, "name", "") or site)
                    site_cfg = guess
                    if not tid:
                        tid = self._find_site_tid(guess, name)
            missing_by_tracker = False
            if site_cfg is not None and not tid:
                # 站点认出来了，但站内按名字搜不到这颗种子：
                # tracker 又明确回「未注册 / 不存在」时，按站点已删种处理；
                # 其它模糊报错只报备，不动手。
                if FATAL_TRACKER_MSG_RE.search(err or ""):
                    missing_by_tracker = True
                    logger.warning(
                        f"站点内按名字搜不到该种子，tracker 又报未注册，按站点删种处理: {name}"
                        f"（{site}）｜{err}"
                    )
            if site_cfg is None or (not tid and not missing_by_tracker):
                logger.info(
                    f"Tracker 报错但找不到站点/种子 ID，无法去站点核对（保留）: {name}"
                    + (f"，原因: {err}" if err else "")
                )
                skipped += 1
                continue

            key = f"{site}:{tid or name}"
            last = _TRACKER_CHECK_AT.get(key)
            if last and now - last < ttl_hours * 3600:
                ttl_skipped += 1
                continue

            # 「核对」只在真的要打站点时才算数（见下面写完冷却那一段）：这两道闸是
            # 纯内存判断，以前在这里就 checked += 1，于是每轮总结都报「核对 11 颗」，
            # 实际一颗站点请求都没发出去，用户按这个数以为在正常核对站点。
            # 必须先确认「全部真实 tracker 都报错」才允许进入站点核对：
            # 只要还有 tracker 正常/未联系/禁用/状态不明，就保留种子，避免跨站辅种误删。
            if not self._all_trackers_errored(info):
                logger.info(
                    f"Tracker 有报错，但并非全部 tracker 都报错，保留: {name}（{site} {tid}）"
                    + (f"，原因: {err}" if err else "")
                )
                kept += 1
                held += 1
                # 这两道闸不打站点，sleep 在这里只是白等：生产上 11 颗这样的种
                # 每 10 分钟空睡 22 秒，把删种/状态检查那一轮整体往后拖。
                continue

            if not self._tracker_matches_site(info, site_cfg):
                logger.warning(
                    f"Tracker 报错但域名与映射站点对不上，先不动: {name}（映射 {site} {tid}）"
                    f"｜{err or '无 tracker 文案'}"
                )
                kept += 1
                held += 1
                continue

            # 到这里才写 6 小时冷却：上面两道（tracker 是否全部报错、域名是否对得上映射站）
            # 都是纯内存判断、没打站点，下一轮结果可能就变了。以前在它们之前就写冷却，
            # 某颗种先因「还有 tracker 正常」被保留、一小时后那台 tracker 也报错，
            # 却要等满 6 小时才轮到核对，站点早删掉的种子白占半天下载位和磁盘。
            # 与「删失败不占冷却、下一轮就该再试」的口径保持一致。
            # 计数也挪到这里：从这一行往下才开始真打站点（拉详情页/站内搜名字），
            # 这样「核对 N 颗」与 cap 上限都只针对真实站点请求。
            checked += 1
            _TRACKER_CHECK_AT[key] = now
            state: Optional[str] = "missing" if missing_by_tracker else None
            fetcher = None
            if not missing_by_tracker:
                try:
                    fetcher = TorrentFetch(site_cfg)
                    fn = getattr(fetcher, "torrent_state", None)
                    if fn is not None:
                        state = fn(tid)
                    if state is None and not fetcher.state_check_supported():
                        # 兼容没有 torrent_state 的适配器：退回布尔判断。
                        # 适配器自己实现了 torrent_state 的（NexusPHP）不再兜底：它的
                        # torrent_missing 内部就是再调一次 torrent_state，再问一遍等于同一颗
                        # 种在同一轮里对站点打两次详情页，Cookie 失效/限流的站上纯浪费。
                        missing = fetcher.torrent_missing(tid)
                        state = "missing" if missing is True else ("exists" if missing is False else None)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Tracker 报错核对失败（按「不动」处理）{site} {tid}: {e}")
                    state = None
                finally:
                    if fetcher is not None:
                        try:
                            fetcher.close()
                        except Exception:  # noqa: BLE001
                            pass

            if state == "frozen":
                logger.warning(
                    f"站点把种子冻结了（没删），按「站点未删种」保留: {name}（{site} {tid}）"
                    + (f"，原因: {err}" if err else "")
                )
                kept += 1
                time.sleep(2)
                continue

            if state != "missing":
                if state == "exists":
                    logger.info(
                        f"Tracker 报错但站点上种子还在，保留继续做种: {name}（{site} {tid}）"
                        + (f"，原因: {err}" if err else "")
                    )
                else:
                    logger.info(
                        f"Tracker 报错，站点状态核对不了，先不动: {name}（{site} {tid}）"
                        + (f"，原因: {err}" if err else "")
                    )
                kept += 1
                time.sleep(2)
                continue

            detail = (
                ("站点内搜不到该种子（tracker 报未注册）" if missing_by_tracker else f"站点已删除该种子（{site} {tid}）")
                + (f"，Tracker 报错: {err}" if err else "")
            )
            logger.warning(f"站点已删种，本地一并删除（含已下载文件）: {name} | {detail}")
            try:
                ok = qb.delete_torrents([h])
            except Exception as e:  # noqa: BLE001
                ok = False
                logger.error(f"删除站点已删种的种子失败: {name} -> {e}")
            if ok:
                self._record_deletion(
                    _DelSnapshot(h, name, site, tid, info),
                    "站点已删除该种子（Tracker 报错后核对确认）",
                    rule="站点删种",
                    detail=detail,
                )
                deleted += 1
            else:
                # 删失败不占 6 小时冷却：站点那边已经确认没这颗种了，
                # 下一轮就该再试一次，否则要白占一个下载位/磁盘 6 小时。
                _TRACKER_CHECK_AT.pop(key, None)
            time.sleep(2)
        if pending:
            logger.info(
                f"Tracker 报错核对：候选 {len(pending)} 颗，去站点核对 {checked} 颗，"
                f"确认站点删种并清理 {deleted} 颗，保留 {kept} 颗（其中 {held} 颗只看了 tracker 状态、没打站点），"
                f"缺站点映射跳过 {skipped} 颗，"
                f"命中保护名单 {protected} 颗，{ttl_hours:g} 小时内已核对过跳过 {ttl_skipped} 颗"
            )
        # 清掉过期的核对记录，别让字典无限长
        for k in [k for k, v in _TRACKER_CHECK_AT.items() if now - v > 7 * 86400]:
            _TRACKER_CHECK_AT.pop(k, None)
        return deleted

    def purge_stale_seedmeta(self, grace_minutes: int = 10) -> int:
        """清掉指向「qB 里已不存在」的种子映射（脏账），返回删除条数。

        为什么要清：正常删种会顺手清 SeedMeta，但在 qB 里手动删、qB 按自身的
        目标参数删、加种后又被别的工具清走这几种情况，映射会留下来只增不减。
        攒久了这张表里一大半都指向不存在的种子（生产上实测 904 行里 466 行已失效），
        按 hash 做归属/免费期核对时全是空转，表也一直长。

        两条保护：
        1. 只在「配置里的下载器全部连上」时才做。某台掉线时它的种子不在集合里，
           照删会把那台盘上的映射整批抹掉，它一回来种子就全成「未识别」。
        2. 最近 grace_minutes 分钟内有加种流水的 hash 不删：加种成功先写映射，
           qB 还没把它列进种子列表的这几秒里，不能当成「已不存在」。
        """
        if not self._qbs or self._qb_failures:
            return 0
        alive = set()
        for qb in self._qbs:
            try:
                data = qb.qb.torrents_info().data or []
            except Exception as e:  # noqa: BLE001
                # 读不到就当这轮没算过：宁可留着，也不能拿半份集合去删
                logger.warning(f"核对种子映射时读取下载器种子失败，本轮跳过: {e}")
                return 0
            for item in data:
                h = hash_key(item.get("hash"))
                if h:
                    alive.add(h)
        if not alive:
            # 连得上却一颗种子都读不到：要么真是空库，要么接口返回异常，别把整张表清空
            return 0
        cutoff = datetime.now() - timedelta(minutes=max(0, int(grace_minutes)))
        fresh = set()
        try:
            for r in BrushAddLog.select(BrushAddLog.hash).where(BrushAddLog.created_time >= cutoff):
                h = hash_key(r.hash)
                if h:
                    fresh.add(h)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"读加种流水失败，本轮按「无保护」处理: {e}")
        victims = []
        # 只取 id 和 hash：整行实例化要把每颗种子的 name/site/torrent_id/free_end_time
        # 都读出来，表一大（生产上失效行占一半）就是纯浪费，这里只做一次集合比对。
        for r in SeedMeta.select(SeedMeta.id, SeedMeta.hash):
            h = hash_key(r.hash)
            if not h or h in alive or h in fresh:
                continue
            victims.append(r.id)
        if not victims:
            return 0
        removed = 0
        for i in range(0, len(victims), 500):
            chunk = victims[i:i + 500]
            try:
                removed += int(SeedMeta.delete().where(SeedMeta.id.in_(chunk)).execute() or 0)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"清理失效种子映射失败（这一批 {len(chunk)} 条）: {e}")
        if removed:
            logger.info(f"清理失效种子映射 {removed} 条（对应种子在 qB 里已不存在）")
        return removed

    def check_all(self) -> dict:
        """一次检查里跑完条件删种 + 保种总量 + 促销复核 + 低速上传清理 + 黑车/慢车 + 添加超时，
        供 check_interval 调度。

        「保种总量」（volume）放在条件删种之后：到期该走的先走，剩下的存量再按容量回收，
        同一颗种子不会在一轮里被两条规则重复判一次。促销复核（promo）只处理还在下载的种子，
        删不到已完成做种的那批，所以它替不了 volume 的额度、顺序先后也不影响容量回收结果。

        每条规则单独兜异常：某个规则炸了（库锁、下载器接口变更、单条数据脏）只跳过它，
        不让整轮检查停在那一条上——否则后面几条规则会永远轮不到。
        """
        counts: Dict[str, int] = {}
        for key, fn in (
            ("conditions", self.clean_by_conditions),
            ("volume", self.clean_by_seed_volume),
            ("promo", self.verify_free_status),
            ("slow_up", self.clean_by_slow_upload),
            ("car", self.clean_by_car_rules),
            ("timeout", self.clean_by_add_timeout),
        ):
            try:
                counts[key] = fn()
            except Exception as e:  # noqa: BLE001
                logger.error(f"删种检查「{key}」异常，本轮跳过该规则（其它规则继续）: {e}")
                counts[key] = 0
        return {
            "conditions": counts["conditions"], "volume": counts["volume"],
            "promo": counts["promo"], "slow_up": counts["slow_up"],
            "car": counts["car"], "timeout": counts["timeout"],
        }


# 刷流逻辑
class BrushService():
    def __init__(self):
        self._config = PTBrushConfig()
        # 站点可以各自绑定下载器：按别名建客户端，加种时按站点自己的配置选。
        # 一台连不上只跳过它并记进 _qb_failures，不能让整轮刷流在构造阶段就抛出去。
        self._qbs, self._qb_of, self._qb_failures = build_qb_clients(self._config)
        # 主下载器：剩余空间/任务数/限速这些全局判断以它为准
        self._qb = self._qbs[0] if self._qbs else None
        # 本轮刷流的诊断数据：候选数 / 被拒原因 / 实际加种数
        self.last_stats: Dict[str, object] = {"candidates": 0, "filtered": 0, "added": 0, "reasons": {}}
        # 「这一轮根本没跑（上一轮还在进行中）」的标记，给手动触发接口回真实原因
        self.skipped_running = False

    def _qb_for_site(self, site_config):
        """按站点绑定的别名取下载器；没绑定或别名失效时退回主下载器。"""
        if not self._qbs:
            return None
        alias = (getattr(site_config, "downloader", "") or "").strip()
        if alias and alias in self._qb_of:
            return self._qb_of[alias]
        return self._qb

    def _drop_sites_with_dead_downloader(self, names: List[str]):
        """去掉「绑定的下载器在配置里、但本轮建不出客户端」的站点。

        返回 (保留下来的站点名列表, 一句说明跳过原因的提示)。别名压根不在配置里
        （下载器被删过、配置被手改）不算在这里：那种情况仍按老行为退回主下载器，
        否则这类机器会整站静默停刷。
        """
        failed = {str(a) for a, _u, _r in (self._qb_failures or []) if str(a).strip()}
        if not failed:
            return names, ""
        by_name = {
            str(getattr(s, "name", "") or ""): s for s in (self._config.sites or [])
        }
        kept: List[str] = []
        skipped: List[Tuple[str, str]] = []
        for name in names:
            alias = (getattr(by_name.get(name), "downloader", "") or "").strip() if by_name.get(name) else ""
            if alias and alias in failed:
                skipped.append((name, alias))
            else:
                kept.append(name)
        if not skipped:
            return kept, ""
        note = (
            "这些站点绑定的下载器本轮连不上，整轮跳过（不退回主下载器，避免种子落到另一块盘）: "
            + "、".join(f"{n}→{a}" for n, a in skipped)
        )
        logger.warning(note)
        return kept, note

    def _free_space_by_downloader(self) -> Dict[int, int]:
        """{id(下载器): 剩余字节}，一轮只查一次。

        查询失败（异常）的下载器不收录，按「未知」放行；但答了 0 的必须收下：
        那是盘真的满了，以前把 0 一起当「未知」丢掉，绑这块盘的站点会退回用
        主下载器的余量照样往里加种，加进去就是满盘红种。
        """
        out: Dict[int, int] = {}
        for qb in self._qbs:
            try:
                free = int(qb.status.free_space_size or 0)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"读取下载器剩余空间失败（按未知处理）: {e}")
                continue
            out[id(qb)] = max(0, free)
        return out

    def _free_space_by_site(self, free_map: Optional[Dict[int, int]] = None) -> Dict[str, int]:
        """{站点名: 该站绑定的下载器剩余字节}。

        站点绑了不同下载器时，它们的盘是各自独立的：只看主下载器会出现
        「主盘满了整轮停摆，其实副盘还很空」或「副盘满了还往它上面塞」两种误判。
        答了 0 的下载器照样收录（键在 = 这台盘已满），只有「查不到」才不收录，
        让调用方按「未知」处理 —— 这两种情况在选种时是完全不同的结论。
        """
        free_map = free_map if free_map is not None else self._free_space_by_downloader()
        out: Dict[str, int] = {}
        for site in list(getattr(self._config, "sites", None) or []):
            qb = self._qb_for_site(site)
            free = free_map.get(id(qb)) if qb is not None else None
            if free is None:
                continue
            out[str(getattr(site, "name", "") or "")] = int(free)
        return out

    @staticmethod
    def _site_avail(site_name: str, free_by_site: Dict[str, int], free_bytes: int) -> tuple:
        """某个站点这一轮可用的剩余字节，返回 (字节, 这个数字是否可信)。

        键在 free_by_site 里 = 该站绑定的下载器答了，哪怕答的是 0（盘真的满了）也算可信；
        只有「压根没读到」（下载器掉线/没绑定）才算未知。旧代码把 0 当未知，
        于是满盘的站点会退回用主下载器的余量照样加种，加进去就是满盘红种。
        """
        if site_name in free_by_site:
            return int(free_by_site[site_name] or 0), True
        fallback = int(free_bytes or 0)
        return fallback, fallback > 0

    def _disk_free_gate(self) -> tuple:
        """整轮「还有没有地方下」的判断值：返回 (剩余字节, 是否读到真实值)。

        以前只读主下载器，主盘一满就整轮不出种，哪怕别的盘还空着。
        第二个返回值区分两件完全不同的事：
        - (0, True)：下载器答了，盘真的满了；
        - (0, False)：一台都没答上来（qB 连不上 / 认证失败 / 端口不通）。
        以前两种情况都是 0，报告一律写「下载盘剩余 0.0 GiB，低于下限」，
        用户看到就去清磁盘，实际是下载器掉线了，排查方向整个跑偏。
        """
        values = []
        for qb in self._qbs or []:
            try:
                values.append(int(qb.status.free_space_size or 0))
            except Exception as e:  # noqa: BLE001
                logger.debug(f"读取下载器剩余空间失败（按未知处理）: {e}")
                continue
        if values:
            return max(values), True
        # 一台都没答：先分清「根本没有下载器」和「有下载器但都读不到」。
        # 没有下载器时旧代码会拿 qb_free_space_size 的兜底 0 当「答了 0」，返回 (0, True)，
        # 上游就报「下载盘剩余 0.0 GiB，低于下限」，把排查方向带到清磁盘上；
        # 实际是配置里一条下载器都没建出来，两种情况的处理完全不同。
        if self._qb is None:
            logger.warning("当前没有可用的下载器，本轮不加种（原因记为读不到余量）")
            return 0, False
        # 老配置只有一条下载器时再试一次
        try:
            return int(self.qb_free_space_size or 0), True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"读取下载器剩余空间失败，本轮不加种（原因记为读不到余量）: {e}")
            return 0, False

    
    @property
    def qb_free_space_size(self) -> int:
        """
        当前qb剩余空间
        """
        if not self._qb:
            return 0
        return self._qb.status.free_space_size

    def _downloading_breakdown(self):
        """
        未完成种子按「是不是真的在下」拆开数，返回 (占下载位的, 等待中的, 持续低速的)。

        等待（stalledDL，qB 里显示「等待」）、排队（queuedDL）、暂停都不占下载位；
        下载速度低于 download_speed_min（MiB/s）并且持续 download_cycle 秒以上也不占位。
        统计跨全部下载器合并计数——站点可以绑定不同下载器，只看主下载器会让别的下载器上的种子白占位。
        """
        if not self._qbs:
            return 0, 0, 0
        cfg = self._config.brush
        try:
            threshold = float(getattr(cfg, "download_speed_min", 2.0) or 0) * 1024 * 1024
        except Exception:
            threshold = 0.0
        try:
            window = max(60, int(getattr(cfg, "download_cycle", 1200) or 1200))
        except Exception:
            window = 600
        active = waiting = slow = 0
        now = time.time()
        alive = set()
        for qb in self._qbs:
            try:
                torrents = qb.torrents
            except Exception as e:  # noqa: BLE001
                logger.warning(f"读取下载器种子失败，下载位统计跳过该下载器: {e}")
                continue
            for i in torrents:
                if i.completed:
                    continue
                alive.add(i.hash)
                state = (getattr(i, "state", "") or "")
                if state in _IDLE_DOWNLOAD_STATES:
                    # 等待/排队/暂停：当场就不占下载位，不需要再按秒数攒窗口
                    _SLOW_IDLE_SINCE.pop(i.hash, None)
                    waiting += 1
                    continue
                if threshold > 0 and int(getattr(i, "dlspeed", 0) or 0) < threshold:
                    since = _SLOW_IDLE_SINCE.setdefault(i.hash, now)
                    if now - since >= window:
                        slow += 1
                        continue
                else:
                    _SLOW_IDLE_SINCE.pop(i.hash, None)
                active += 1
        # 已经把种子删掉/下完的，计时也清掉，避免字典越来越大
        for h in list(_SLOW_IDLE_SINCE.keys()):
            if h not in alive:
                _SLOW_IDLE_SINCE.pop(h, None)
        return active, waiting, slow

    @property
    def uncompleted_count(self) -> int:
        """
        当前真正在下载的刷流任务数（等待中、持续低速的不算）
        """
        return self._downloading_breakdown()[0]

    def get_brush_torrent(self, count: int = 10) -> List[Torrent]:
        """
        从种子库挑出可以下载的种子。

        先按评分从高到低取一个较大的候选池，再逐站套用选种策略
        （全局 [brush].promotions / exclude_hr / min_free_hours，站点 options 里写了则覆盖），
        这样多站可以各用各的规则。
        """
        # 每轮开头先把统计清零：下面「一个站都不参与」「参与站点没匹配上」「候选池为空」
        # 三处会提前 return，不清零的话上一轮的 added / added_items 会留在这轮的诊断报告里
        # （仪表盘显示「本轮加种 N 颗」，实际一颗没加），并且会再推一条和上轮一模一样的
        # 「刷流加种 N 颗」通知 —— 用户看到的就是重复通知。
        self.last_stats = {
            "candidates": 0,
            "checked": 0,
            "filtered": 0,
            "added": 0,
            "added_items": [],
            "reasons": {},
            "daily_cap": {},
            "selected": [],
        }
        # 要 0 个名额就直接返回：非轮值分支是「先 append 再判 len>=count」，
        # count=0 时会挑出 1 颗并真的加进下载器，白白多占一个下载位。
        if int(count or 0) <= 0:
            logger.debug(f"本轮需要加种数为 {count}，不挑种")
            return []
        cfg = self._config.brush
        # 存量候选的评分是按老公式算的，这里按「抢上传」公式重算一遍，避免旧分把老种顶上来
        self._refresh_candidate_scores()
        pool_size = max(count * 30, 200)
        # 只从参与刷流的站点里挑种：target_sites 为空表示全部站点（target_none=True 表示一个都不刷）
        # 选择项按域名存，这里翻译成当前站点名（数据库里 site 列存的是站点名）
        if bool(getattr(cfg, "target_none", False)):
            logger.info("「参与刷流的站点」一个都没开，本轮不挑种")
            return []
        target = {str(n) for n in (getattr(cfg, "target_sites", None) or []) if str(n).strip()}
        all_sites = enabled_sites(self._config.sites or [])
        names = target_site_names(target, all_sites)
        if not names:
            logger.warning("「参与刷流的站点」没匹配到任何已启用站点，本次不挑种")
            return []

        # 站点绑了下载器、但那台下载器本轮连不上时，这个站整轮跳过：
        # 退回到主下载器加种，种子会落到另一块盘（保存目录、体积配额、剩余空间也全按主盘算），
        # 比这一轮少刷更要紧。别名压根不在配置里（下载器被删过）仍按老行为退回主下载器，
        # 否则手改过配置的机器会整站静默停刷。
        names, _dl_skip_note = self._drop_sites_with_dead_downloader(names)
        if not names:
            if _dl_skip_note:
                logger.warning(f"{_dl_skip_note}；本轮没有可刷的站点")
            return []

        # 下载位轮值：按站点分别取候选池，再轮流取种。
        # 不能只取全局 top N：高分站会把池子占满，其它站连进入筛选的机会都没有。
        rotate_download = bool(getattr(cfg, "site_rotate_download", False)) and len(names) > 1
        site_candidates: Dict[str, list] = {}
        if rotate_download:
            per_site_pool = max(count * 20, 120)
            candidates = []
            # 轮次白名单一次读齐：下面每个站点都要用它拼自己的候选条件
            rss_allowed = _rss_allowed_map(self._config)
            for name in names:
                rows = list(
                    TorrentDB.select()
                    .where((TorrentDB.brushed == False)  # noqa: E712
                           & _site_pool_cond(self._config, name, rss_allowed))
                    .order_by(TorrentDB.score.desc())
                    .limit(per_site_pool)
                )
                site_candidates[name] = rows
                candidates.extend(rows)
        else:
            candidates = list(
                TorrentDB.select()
                .where((TorrentDB.brushed == False) & _sites_pool_cond(self._config, names))  # noqa: E712
                .order_by(TorrentDB.score.desc())
                .limit(pool_size)
            )
        if not candidates:
            rss_names = [n for n in names if _rss_ids_for(self._config, n) is not None]
            if rss_names:
                logger.info(
                    "本轮没有可挑的候选：RSS 站点（" + "、".join(rss_names)
                    + "）的候选只取最近一轮 RSS 条目，本轮 RSS 为空或条目都不符合选种条件"
                )
            return []

        # 站点优先级：数字小的先挑（多站同时有新种时先刷优先级高的）。
        # 只在关闭「下载位轮值」时生效——轮值本身就是为了公平轮流，和优先级是两套语义。
        prio = {
            str(getattr(s, "name", "") or ""): int(getattr(s, "priority", 5) or 0)
            for s in (self._config.sites or [])
        }
        if not rotate_download and len(set(prio.values())) > 1:
            # 同优先级内仍按评分从高到低（数据库查出来的顺序），优先级只在跨站之间起决定作用
            candidates.sort(key=lambda r: (prio.get(str(r.site), 5), -(r.score or 0)))
            logger.info(
                "站点优先级生效（数字小的先挑）: "
                + "、".join(f"{r.site}({prio.get(str(r.site), 5)})" for r in candidates[:5])
            )

        # 每个站点各自的策略（站点 options 优先，没写跟随全局）
        policies: dict = {}
        for site in self._config.sites or []:
            policies[site.name] = site_filter_policy(site, cfg)

        # 没有配置的站点用全局策略
        fallback = (cfg.promotions, bool(cfg.exclude_hr), float(cfg.min_free_hours))

        reasons: Dict[str, int] = {}
        # qB 里还没下完的同名种子（按站点归类），用于跨站同名保护
        unfinished = self._unfinished_titles_by_site()
        # 下载盘余量：全局闸只管「余量低于多少就不再新增」，管不了「这一颗本身就装不下」。
        # 906 GiB 的包配上 849 GiB 余量，加进去必然把盘塞满、一堆种子变红，
        # 所以单颗体积超过当前余量的直接不选（体积放行不了就等腾出空间再说）。
        # 多下载器时按「站点绑定的那台」算余量，各台的盘互不相关。
        free_map = self._free_space_by_downloader()
        free_by_site = self._free_space_by_site(free_map)
        # 主下载器读不到余量时不炸整轮：站点绑了别的下载器时它本来就可能是掉线的那台，
        # 这时按「未知」处理（0 + avail_known=False），由各站绑定的下载器各自判定。
        try:
            free_bytes = int(self.qb_free_space_size or 0)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"读取主下载器剩余空间失败（按未知处理）: {e}")
            free_bytes = 0
        min_free_bytes = int(getattr(cfg, "min_disk_space", 100 * 1024 ** 3) or 0)
        # 站点绑定的下载器自己已经跑满：只跳过这个站，不整轮停
        speed_blocked = self._speed_blocked_sites()

        # 站点每日加种配额：进候选池前先把每个站「今天还剩几个名额」算出来。
        # 名额为 0 的站点整站在本轮跳过 —— 不去请求详情页、不占下载位、也不参与轮值，
        # 放在这一层而不是加种循环里，是因为候选池里可能有几十条同站种子，
        # 到循环里再逐条判会把站点请求量和日志都白白烧掉。
        daily_limits = self._daily_add_limits()
        daily_left: Dict[str, int] = {}
        daily_full: Dict[str, int] = {}
        if daily_limits:
            daily_used = self._daily_add_used([n for n in names if n in daily_limits])
            for name, limit in daily_limits.items():
                if name not in names:
                    continue
                used = int(daily_used.get(name, 0) or 0)
                left = max(0, limit - used)
                daily_left[name] = left
                if left <= 0:
                    daily_full[name] = used
                    logger.info(
                        f"[{name}] 每日加种配额已用满（近 24 小时 {used}/{limit}），本轮不选该站的种子"
                    )
                else:
                    logger.info(f"[{name}] 每日加种配额：近 24 小时已加 {used} 个，还剩 {left} 个名额")

        def _accept(row) -> tuple:
            """按站点策略检查一个候选，返回 (是否合格, 不合格原因)。"""
            promotions, exclude_hr, min_free_hours = policies.get(row.site, fallback)
            why = filter_candidate_reason(row, promotions, exclude_hr, min_free_hours)
            if why:
                return False, why
            # 失败退避：上一轮加种失败过的候选，短期内不再重试，避免反复烧站点下载额度
            if self._in_backoff(row.site, row.torrent_id):
                return False, "失败退避中"
            # 该站绑定的下载器已经跑满：先不加，等它腾出带宽
            if str(row.site) in speed_blocked:
                logger.debug(f"站点下载器速度已达闸门: {row.site} {speed_blocked[str(row.site)]}")
                return False, "下载器速度已达闸门"
            # 选种增强：包含/排除正则、体积区间、做种人数区间、发布时间区间
            ok, why = self._pass_extra_filters(row)
            if not ok:
                return False, why
            # 单颗体积不能超过「该站绑定的下载器」当前余量；该站没绑定/查不到时退回主下载器
            need = int(getattr(row, "size", 0) or 0)
            avail, avail_known = self._site_avail(str(row.site), free_by_site, free_bytes)
            if min_free_bytes > 0 and avail_known and avail < min_free_bytes:
                logger.debug(
                    f"站点下载盘余量不足: {row.site} 剩 {avail / 1024 ** 3:.1f} GiB"
                    f" < 下限 {min_free_bytes / 1024 ** 3:.1f} GiB"
                )
                return False, "下载盘余量不足"
            if avail_known and avail <= 0:
                logger.debug(f"站点下载盘已满: {row.site}")
                return False, "下载盘余量不足"
            if avail_known and need > avail:
                logger.debug(
                    f"装不下: {row.name[:40]} 体积 {need / 1024 ** 3:.1f} GiB > 剩余 {avail / 1024 ** 3:.1f} GiB"
                )
                return False, "超出剩余空间"
            # 跨站同名未完成保护：别的站点正在下这个片子，先别重复下
            site_of_title = unfinished.get(str(row.name))
            if site_of_title and row.site not in site_of_title:
                return False, "其他站点同名种子未下完"
            # 站点每日加种配额：名额用完了这一轮就不再从该站选。
            # 这里只判不扣——扣减挪到「真的进 selected_db」那一刻（见 _commit_daily），
            # 否则轮值分支先给每站预筛 count 个候选、最后只用掉一部分，
            # 被丢掉的那部分也把名额吃掉了，limit 小时同一轮会白白少加。
            if row.site in daily_left:
                if daily_left[row.site] <= 0:
                    return False, "站点每日配额已满"
            return True, ""

        def _commit_daily(row) -> None:
            """选中一颗就占掉一个名额，保证同一轮里不会超发（配额 1 时不会一口气加 3 颗）。"""
            if row.site in daily_left:
                daily_left[row.site] = max(0, daily_left[row.site] - 1)

        selected_db = []
        checked = 0
        if rotate_download:
            # 每个站点先各自筛出至多 count 个合格候选，避免一个站把检查预算吃光
            buckets: Dict[str, list] = {name: [] for name in names}
            for name in names:
                for row in site_candidates.get(name, []):
                    if len(buckets[name]) >= count:
                        break
                    checked += 1
                    ok, why = _accept(row)
                    if not ok:
                        reasons[why] = reasons.get(why, 0) + 1
                        continue
                    buckets[name].append(row)

            # 按站点轮流取：每一轮每个站拿一个，多出来的位子下一轮换站先拿
            start = _rotation_start("download", len(names))
            order = names[start:] + names[:start]
            while len(selected_db) < count:
                moved = False
                for name in order:
                    if not buckets.get(name):
                        continue
                    # 名额已经用完的站，剩下的候选不能再取——_commit_daily 只扣不判，
                    # 少了这一道，站 A 有 3 个合格候选、每日配额只有 1 时会被连取 3 颗。
                    if name in daily_left and daily_left[name] <= 0:
                        continue
                    row = buckets[name].pop(0)
                    _commit_daily(row)
                    selected_db.append(row)
                    moved = True
                    if len(selected_db) >= count:
                        break
                if not moved:
                    break

            dist: Dict[str, int] = {}
            for row in selected_db:
                dist[row.site] = dist.get(row.site, 0) + 1
            if dist:
                logger.info(
                    "多站点下载位轮值：本轮从 "
                    + "、".join(f"{k} {v} 个" for k, v in dist.items())
                    + f"（起始站点 {order[0]}）"
                )
        else:
            for row in candidates:
                checked += 1
                ok, why = _accept(row)
                if not ok:
                    reasons[why] = reasons.get(why, 0) + 1
                    continue
                selected_db.append(row)
                _commit_daily(row)
                if len(selected_db) >= count:
                    break

        # 只统计真正检查过的候选：选满即停，没看过的不能算成「被筛掉」
        self.last_stats = {
            "candidates": len(candidates),
            "checked": checked,
            "filtered": checked - len(selected_db),
            "added": 0,
            "added_items": [],
            "reasons": reasons,
            # 本轮被每日配额整站挡掉的站点：{站点名: 近24h已加数}，给报告和排障用
            "daily_cap": dict(daily_full),
            # 选中后没加进去的计数与原因明细（见 _note_add_failed）
            "add_failed": 0,
            "fail_reasons": {},
            "rotate_fetch": bool(getattr(cfg, "site_rotate_fetch", False)),
            "rotate_download": rotate_download,
            "selected": [
                {
                    "name": r.name,
                    "site": r.site,
                    "size_gb": round((r.size or 0) / 1024 ** 3, 2),
                    # 站点发布时间与本轮选种时的「已发布分钟数」，方便对着站点列表核对
                    "pub_time": r.pub_time.strftime("%m-%d %H:%M") if getattr(r, "pub_time", None) else "",
                    "pub_minutes": int((datetime.now() - r.pub_time).total_seconds() // 60) if getattr(r, "pub_time", None) else None,
                }
                for r in selected_db
            ],
        }
        skipped = checked - len(selected_db)
        if skipped > 0:
            logger.info(
                f"检查候选种子 {checked} 个（候选池 {len(candidates)} 个），按选种策略筛掉 {skipped} 个，"
                f"原因明细: {reasons}"
            )
        # 候选全被选种条件筛掉：这是「刷流空转」最常见的形态（做种人数上限、体积上限、
        # 发布时间窗任一填得比站点现状严），以前只有一条 INFO 日志，企业微信里一条提醒
        # 都没有，用户可以连着几小时不知道刷流已经一颗都加不进去。这里升级成 WARNING，
        # 并把 all_filtered / top_reason 落进诊断报告，由 _notify_round 去重后提醒一次。
        if checked > 0 and not selected_db:
            top_reason = ""
            if reasons:
                top_reason = max(reasons.items(), key=lambda kv: int(kv[1] or 0))[0]
            self.last_stats["all_filtered"] = True
            self.last_stats["top_reason"] = top_reason
            logger.warning(
                f"候选 {checked} 个全部被选种条件筛掉，本轮加种为 0（主要原因: {top_reason or '未知'}，"
                f"明细: {reasons}）—— 检查「做种人数 / 体积 / 发布时间」是否比站点现状更严"
            )

        # 抢上传：同样是「能下」，先下体积小的——下完就能进做种，槽位周转更快；
        # 大包让它排队等下一轮，避免五个并发位被大包长期占住、一个都出不了种。
        selected_db.sort(key=lambda r: (r.size or 0))
        logger.info(
            "本轮选种（按抢上传排序）: " + " | ".join(
                f"{r.name[:40]}({r.size / 1024 ** 3:.1f}GiB)" for r in selected_db[:5]
            )
        )

        return [
            Torrent(
                id=i.torrent_id,
                leechers=i.leechers,
                name=i.name,
                seeders=i.seeders,
                created_time=i.created_time,
                pub_time=i.pub_time,
                free_end_time=i.free_end_time,
                size=i.size,
                site=i.site,
                promotion=i.promotion or "free",
                hit_and_run=bool(i.hit_and_run),
            )
            for i in selected_db
        ]

    def _refresh_candidate_scores(self) -> None:
        """按新公式重算未刷种子的评分（只改分数变了的行，避免每轮全表重写）。"""
        try:
            rows = list(TorrentDB.select().where(TorrentDB.brushed == False))  # noqa: E712
        except Exception as e:
            logger.warning(f"重算候选评分时读取种子库失败（跳过）: {e}")
            return
        changed = 0
        for r in rows:
            try:
                new_score = brush_score(r.leechers, r.seeders, r.size, r.pub_time, r.promotion)
            except Exception:
                continue
            if r.score != new_score:
                r.score = new_score
                r.save(only=[TorrentDB.score])
                changed += 1
        if changed:
            logger.info(f"已按抢上传公式重算 {changed} 个候选种子的评分")

    def _get_site_config(self, site: str) -> Optional[SiteModel]:
        for i in self._config.sites:
            if i.name == site:
                return i
        return None

    def _set_brushed(self, torrent: Torrent):
        torrent_db = TorrentDB.get_or_none(
            TorrentDB.site == torrent.site, TorrentDB.torrent_id == torrent.id)
        if torrent_db is None:
            return
        torrent_db.brushed = True
        torrent_db.save()

    def _note_add_failed(self, reason: str) -> None:
        """记一次「选中了但没加进去」，按原因累加。

        以前这些失败只写日志不计数：一轮选中 5 颗、实际加 0 颗时，诊断报告里
        只有「候选 / 已检查」，看不出是取链失败、种子内容下载失败，还是下载器拒收。
        用户看到「添加 0」只能翻日志。
        """
        reason = str(reason or "未知原因").split("：")[0][:40]
        self.last_stats["add_failed"] = int(self.last_stats.get("add_failed") or 0) + 1
        reasons = self.last_stats.setdefault("fail_reasons", {})
        reasons[reason] = int(reasons.get(reason) or 0) + 1

    def _promo_allowed_of(self, site: SiteModel) -> list:
        """站点自己配了促销勾选就用站点的，没配就跟随全局刷流设置。"""
        return site_filter_policy(site, self._config.brush)[0]

    def _sync_db_promotion(self, torrent: Torrent, promo: str) -> None:
        """详情页判定和库里存的不一致时，以详情页为准把库里的旧值改掉。"""
        try:
            row = TorrentDB.get_or_none(
                TorrentDB.site == torrent.site, TorrentDB.torrent_id == torrent.id)
            if row is None or str(row.promotion or "") == promo:
                return
            old = row.promotion
            row.promotion = promo
            row.save(only=[TorrentDB.promotion])
            logger.info(f"库内促销值已按详情页纠正: {torrent.name} {old} -> {promo}")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"纠正库内促销值失败（忽略）: {e}")

    def _verify_promo_before_add(self, torrent: Torrent, site: SiteModel, client) -> bool:
        """
        加种前的促销复核：种子库里的 promotion 可能是旧的判定结果（站点改过促销体系、
        或者老版本误判把返还/半价当成免费），直接照库加种就会白下。
        详情页是权威信号，不通过就不加，顺手把这颗标记成已处理，别每一轮反复试。
        取不到详情页（网络/解析失败）时不做结论、放行，避免误杀。
        """
        try:
            promos = self._promo_allowed_of(site)
            if not promos or "all" in promos:
                return True
            checker = getattr(client, "promotion_of_torrent", None)
            if checker is None:
                return True
            promo = checker(torrent.id)
            if promo is None:
                return True
            if promo in promos:
                self._sync_db_promotion(torrent, promo)
                return True
            logger.info(
                "加种前促销复核未通过（详情页当前促销: {}，允许: {}），跳过: {} (站点:{})".format(
                    promo, "/".join(promos), torrent.name, torrent.site))
            self._set_brushed(torrent)
            self.last_stats["promo_rejected"] = int(self.last_stats.get("promo_rejected") or 0) + 1
            self.last_stats.setdefault("promo_rejected_items", []).append(
                {"name": torrent.name, "site": torrent.site, "promo": promo}
            )
            return False
        except Exception as e:  # noqa: BLE001
            logger.warning(f"加种前促销复核异常（放行）: {torrent.name} -> {e}")
            return True

    def add_brush_torrent(self, torrents: List[Torrent]):

        # 本轮新加进去的 hash，按下载器分组；循环结束后统一排自动汇报
        new_by_qb: List[tuple] = []

        # 站点体积配额：站点在站点配置里填的值优先，没填才用刷流配置里的默认值。
        # 进循环前算一次各站占用，之后每加成功一颗就地累加，保证同一轮里也不会「一口气超发」。
        quota_limits = self._site_quota_map()
        has_quota = any(v > 0 for v in quota_limits.values())
        site_usage: Dict[str, int] = {}
        if has_quota:
            try:
                site_usage = self._site_usage_bytes()
            except Exception as e:  # noqa: BLE001
                # 统计失败不能把整轮加种带走：以前这里是裸调用，一次异常就冒泡到
                # _brush_once —— 本轮剩下的候选一颗都不加，连诊断报告和通知都不写，
                # 界面上看起来就是「刷流停了」。本轮按「占用未知」继续，
                # 单颗体积还有磁盘余量闸兜底，下一轮统计恢复后配额自然收紧。
                logger.warning(f"统计站点占用体积失败，本轮按占用未知继续加种: {e}")
                site_usage = {}
        quota_blocked: List[dict] = []
        if has_quota:
            logger.info(
                "站点体积配额：{}；当前占用 {}".format(
                    "、".join(f"{k} {v / 1024 ** 3:.1f}GiB"
                             for k, v in quota_limits.items() if v > 0),
                    "、".join(f"{k} {v / 1024 ** 3:.2f}GiB" for k, v in site_usage.items()) or "无",
                )
            )

        for torrent in torrents:
            # 站点级「排除 H&R」优先：抓种/选种都按站点 options 判断，加种这一道也必须同一口径，
            # 否则站点明确允许 H&R，选出来的种子会在最后一步被全局开关悄悄丢掉。
            site_config = self._get_site_config(torrent.site)
            site_exclude_hr = bool(self._config.brush.exclude_hr)
            if site_config is not None:
                site_exclude_hr = bool(site_filter_policy(site_config, self._config.brush)[1])
            # 下载前再兜一道：配置可能刚刚被改过
            if torrent.hit_and_run and site_exclude_hr:
                logger.info(f"跳过 H&R 种子（按站点/全局排除H&R设置）: {torrent.name} (站点:{torrent.site})")
                # 不标记为「已处理」：和站点配额那条同理，「排除 H&R」是用户随时能改回的开关。
                # 以前这里顺手 _set_brushed，之后用户把「排除 H&R」关掉（想刷 H&R 种），
                # 这批候选已经被永久打成 brushed，再也不会被挑中——明明是配置过滤掉的，
                # 却被当成「已经处理过了」。
                continue

            # 站点体积配额：该站已有占用 + 这颗的体积 超过该站上限就跳过（体积未知的放行，
            # 交给下游的磁盘下限兜底，避免因为 RSS 行缺体积把整个站点堵死）
            site_k = str(torrent.site or "")
            cap = int(quota_limits.get(site_k, 0) or 0)
            if cap > 0:
                cand_size = int(torrent.size or 0)
                used = site_usage.get(site_k, 0)
                if self._quota_exceeded(cap, used, cand_size):
                    logger.info(
                        "站点体积配额已满，跳过种子: {} (站点:{}，已占 {:.2f}GiB + 本种 {:.2f}GiB > 上限 {:.1f}GiB)".format(
                            torrent.name, torrent.site,
                            used / 1024 ** 3, cand_size / 1024 ** 3, cap / 1024 ** 3,
                        )
                    )
                    # 不标记为「已处理」：配额是临时状态，腾出空间后这颗还能再被挑中
                    quota_blocked.append({
                        "name": torrent.name,
                        "site": torrent.site,
                        "size_gb": round(cand_size / 1024 ** 3, 2),
                        "used_gb": round(used / 1024 ** 3, 2),
                        "cap_gb": round(cap / 1024 ** 3, 1),
                    })
                    continue

            if not site_config:
                logger.error(f"获取站点{torrent.site}配置失败，跳过种子{torrent.name}")
                # 这条也要进诊断报告：候选都被这一条挡掉时，报告里不能只有「添加 0」没有原因
                self._note_add_failed("站点配置缺失")
                continue
            
            logger.info(f"正在处理种子: {torrent.name} (站点:{torrent.site}, ID:{torrent.id})")
            # 适配器构造本身也可能抛（站点配置缺字段、按凭证推断类型失败、会话初始化异常）。
            # 和下面取链/下载内容同样处理：只影响这一颗。以前构造写在 try 外面，一抛就穿出
            # 整个 add_brush_torrent，本轮剩下的候选一颗都不处理、连诊断报告和通知都不写。
            torrent_fetch = None
            try:
                torrent_fetch = TorrentFetch(site_config)
                # 加种前促销复核：库里可能存着旧的误判值（比如返还被当成免费），
                # 详情页才是准的，不通过就不下，别拿真金白银的下载量去赌
                if not self._verify_promo_before_add(torrent, site_config, torrent_fetch):
                    continue
                torrent_link = torrent_fetch.parse_torrent_link(torrent.id)
                if not torrent_link:
                    logger.error(f"获取种子下载链接失败，跳过种子{torrent.name}")
                    self._record_failure(torrent.site, torrent.id, "获取下载链接失败")
                    self._note_add_failed("获取下载链接失败")
                    continue
                # 站点没给免费截止时间时不能直接 strftime（会 AttributeError 打断整轮加种），
                # 用一个远期占位，免费到期规则自然就不会碰它
                end_time = getattr(torrent, "free_end_time", None)
                if not end_time:
                    end_time = datetime.now() + timedelta(days=365)
                    logger.warning(f"站点没给免费截止时间，暂按 1 年后处理（免费到期规则不会动它）: {torrent.name}")
                # 种子名保持站点原名。站点、免费截止时间加种后按 infohash 记进数据库，
                # 不再拼进名字（拼了会让转种/转发到其他站点时文件名多出 garbage 后缀）
                torrent_rename = torrent.name
                torrent_content = torrent_fetch.download_torrent_content(torrent_link)
                if not torrent_content:
                    logger.error(f"下载种子内容失败，跳过种子{torrent.name}")
                    self._record_failure(torrent.site, torrent.id, "下载种子内容失败")
                    self._note_add_failed("下载种子内容失败")
                    continue
            except Exception as e:  # noqa: BLE001
                # 适配器抛异常（取链失败、站点详情页解析炸了、下载种子时 fetch 重试用尽……）
                # 只影响这一颗：这里以前只有 finally，异常会一路冒到 _brush_once，
                # 整轮刷流直接中断——连诊断报告和通知都不写，界面上看起来像「刷流停了」。
                logger.error(f"处理种子异常，跳过这一颗: {torrent.name}（{torrent.site}）-> {e}")
                self._record_failure(torrent.site, torrent.id, f"处理种子异常：{e}")
                self._note_add_failed("处理种子异常")
                continue
            finally:
                # 会话按需关闭：构造就失败时 torrent_fetch 还是 None，不能在这里再抛一次
                if torrent_fetch is not None:
                    try:
                        torrent_fetch.close()
                    except Exception as e:  # noqa: BLE001
                        logger.debug(f"关闭站点会话失败（忽略）: {e}")
            # 站点绑定哪个下载器就推给哪个；没绑定就用主下载器
            qb = self._qb_for_site(site_config)
            if qb is None:
                logger.error(f"没有可用的下载器，跳过种子{torrent.name}")
                # 同样是「选中了却没加进去」，只写日志的话诊断报告里只会显示「添加 0」
                self._note_add_failed("没有可用下载器")
                continue
            # 站点填了保存路径就用它，没填则用下载器的默认保存路径（分类路径）
            site_save_path = (getattr(site_config, "save_path", "") or "").strip()
            target_path = site_save_path or (getattr(qb, "default_save_path", "") or "")
            # 记下加种前的 hash 集合：万一算不出 infohash（比如 v2-only 种子），用差集兜底
            before_hashes = None
            try:
                before_hashes = {x.get("hash") for x in qb.qb.torrents_info(category=qb.category)}
            except Exception as e:  # noqa: BLE001
                logger.debug(f"加种前读取种子列表失败（忽略）: {e}")
            # 站点上传限速（MiB/s，0 表示跟随全局）：加种请求里就带上，避免大种子
            # 加进去后 1 秒内查不到 hash、补写被整段跳过的老问题
            raw_limit = getattr(site_config, "upload_limit", None)
            try:
                site_limit = 100.0 if raw_limit is None else float(raw_limit)
            except (TypeError, ValueError):
                site_limit = 100.0
            try:
                res = qb.download_torrent_url(
                    torrent_content,
                    torrent_rename,
                    save_path=site_save_path,
                    upload_limit=site_limit,
                    site_tag=str(torrent.site or ""),
                )
            except Exception as e:  # noqa: BLE001
                # 下载器抛异常只影响这一颗，不能让整轮刷流中断（qB 409 重复种子曾经直接打挂整轮）
                logger.error(f"加种请求异常，跳过这一颗: {torrent.name} -> {e}")
                self._record_failure(torrent.site, torrent.id, "下载器请求异常")
                self._note_add_failed("下载器请求异常")
                # 这里**不能**标记成「已处理」：下载器忙/短暂 5xx/网络抖动都会走到这个分支，
                # 标记后这颗候选就永久退出候选池，明明只是临时故障也再不会重试。
                # 其它几条失败路径（取链、内容、拒收）都不标记，靠失败退避控制重试节奏。
                continue
            if res:
                logger.info(
                    f"成功添加种子到QB: {torrent.name} (大小:{torrent.size/1024/1024:.2f} MiB, "
                    f"保存路径:{target_path or 'qB默认(_ptbrush)'})"
                )
                # 到这里「加种」已经成功了：后面的记账、补限速、写 hash 映射每一步都可能抛
                # （SQLite 写锁、qB 忙时暂时不响应、库行被别的任务删掉），以前整段裸奔，
                # 一次异常就冒泡出 add_brush_torrent，本轮剩下的候选一颗都不处理、
                # 连诊断报告和通知都不写 —— 界面上看起来就是「刷流突然停了」。
                # 现在每步单独兜：这一步失败只影响这一颗的账，下一轮还能自愈。
                new_hash = ""
                try:
                    new_hash = self._remember_hash(qb, torrent, torrent_content, end_time, before_hashes)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"记录种子 hash 映射失败（不影响本轮继续）: {torrent.name} -> {e}")
                # 配额流水：加种成功这一刻就记，删种不回收名额（口径见 record_brush_add）。
                # 放在 _remember_hash 之后但自身有 try，hash 拿不到也照样计数。
                record_brush_add(torrent.site, torrent.id, new_hash)
                try:
                    self._set_brushed(torrent)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"标记种子已处理失败（不影响本轮继续）: {torrent.name} -> {e}")
                # 加种时已带 upLimit；对忽略该参数的老 qB 再补写一次，幂等
                if new_hash:
                    try:
                        qb.set_upload_limit(new_hash, site_limit)
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"补写上传限速失败（不影响本轮继续）: {torrent.name} -> {e}")
                    if bool(getattr(self._config.brush, "auto_reannounce", True)):
                        new_by_qb.append((qb, new_hash))
                self.last_stats["added"] = int(self.last_stats.get("added") or 0) + 1
                # 配额就地累加：同一轮里后续候选按「已经加进去的」重新算。
                # 键必须用站点名（site_k）；这里以前误写成模块级的 site_key 函数对象，
                # 结果同一轮里几颗种子都按「加种前的占用」判，站点配额一轮能被冲破好几次。
                if int(quota_limits.get(site_k, 0) or 0) > 0:
                    site_usage[site_k] = site_usage.get(site_k, 0) + int(torrent.size or 0)
                self.last_stats.setdefault("added_items", []).append(
                    {
                        "name": torrent.name,
                        "site": torrent.site,
                        "size_gb": round((torrent.size or 0) / 1024 ** 3, 2),
                    }
                )
            else:
                logger.error(f"添加种子到QB失败: {torrent.name}")
                self._record_failure(torrent.site, torrent.id, "下载器拒绝加种")
                self._note_add_failed("下载器拒绝加种")

        # 新种自动汇报：同一批、同一个下载器的种子合成一次线程，别一颗一个线程
        if quota_blocked:
            self.last_stats["quota_blocked"] = quota_blocked
            self.last_stats["quota_skipped"] = len(quota_blocked)
            logger.info(f"本轮有 {len(quota_blocked)} 个候选因站点配额被跳过")

        promo_rejected = int(self.last_stats.get("promo_rejected") or 0)
        if promo_rejected:
            logger.info(f"本轮有 {promo_rejected} 个候选因「加种前促销复核」不通过被跳过（详情页已不是允许的促销）")

        if new_by_qb:
            try:
                minutes = int(getattr(self._config.brush, "reannounce_minutes", 5) or 0)
            except (TypeError, ValueError):
                minutes = 0
            grouped: Dict[int, tuple] = {}
            for qb, h in new_by_qb:
                key = id(qb)
                if key not in grouped:
                    grouped[key] = (qb, [])
                grouped[key][1].append(h)
            for qb, hashes in grouped.values():
                self._start_reannounce(qb, hashes, minutes)

    @staticmethod
    def _put_seed_meta(hash_value, torrent: Torrent, end_time) -> str:
        """把 hash → 站点/ID/免费期 写进 seedmeta，成功返回写入的 hash，失败返回空串。

        写库统一用 `hash_key`（小写去空白）：hash 上有唯一索引，而 SQLite 的唯一约束按
        字节比较，大小写不同的同一颗种会各写一行；统一小写后不会再分裂。
        """
        if not hash_value:
            return ""
        key = hash_key(hash_value)
        if not key:
            return ""
        try:
            SeedMeta.insert(
                hash=key,
                site=torrent.site,
                torrent_id=str(torrent.id),
                name=torrent.name,
                free_end_time=end_time,
            ).on_conflict_replace().execute()
            return key
        except Exception as e:  # noqa: BLE001
            logger.warning(f"写入种子 hash 映射失败: {e}")
            return ""

    @staticmethod
    def _drop_seed_meta(hash_value) -> None:
        """删掉一条 seedmeta 映射（校验没过时把抢写的脏行清掉）。

        按三种大小写形态一起删：只按原值精确匹配会漏掉大小写不同的同一颗种子的行。
        """
        if not hash_value:
            return
        try:
            SeedMeta.delete().where(SeedMeta.hash.in_(hash_variants([hash_value]))).execute()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"清理种子 hash 映射失败: {e}")

    def _remember_hash(self, qb, torrent: Torrent, torrent_content: bytes, end_time, before_hashes=None):
        """加种成功后把 infohash 与该种子的站点、免费截止时间记进 seedmeta，读取时不再依赖种子名。

        infohash 是从种子内容算出来的、不依赖下载器确认，所以**先落盘再校验**：
        加种成功到写映射之间只有几十毫秒，但升级/重启容器正好落在这段里时，
        这颗种子就再没有 hash 映射；而 qB 里的名字往往是种子内部名（带站点头、点号分隔），
        和站点标题对不上，名字兜底也认不出来 —— 于是它既不计入做种体积、也不会被自动删种，
        只能人工去 qB 里翻。校验没过（v2-only 等）时再把抢写的错映射删掉，不留脏行。
        """
        target_hash = infohash_v1(torrent_content)
        seeded_hash = self._put_seed_meta(target_hash, torrent, end_time)
        if target_hash:
            # 大种子（几十上百 GiB）qB 解析慢，0.9 秒内常常还查不到，这里给到约 5 秒
            for _ in range(10):
                try:
                    if qb.qb.torrents_info(torrent_hashes=target_hash):
                        break
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"校验 infohash 出错: {e}")
                time.sleep(0.5)
            else:
                target_hash = ""
        if not target_hash and before_hashes is not None:
            # 算不出 v1 hash（v2-only 种子等）：拿加种前后的差集，多出来那一个就是它
            for _ in range(6):
                try:
                    after = {x.get("hash") for x in qb.qb.torrents_info(category=qb.category)}
                    added = [h for h in (after - before_hashes) if h]
                    if len(added) == 1:
                        target_hash = added[0]
                        break
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"按差集定位新种子失败: {e}")
                time.sleep(0.5)
        if not target_hash:
            # v2 种子算不出 v1 hash，或刚加进去还没被 qB 收录：按名字在分类里反查一次。
            # 反查必须排除「库里已经有归属」的 hash —— 那些是别的种子。分类里出现同名旧种
            # （同一部剧两个站都发、或者转种留在同一分类里）时，以前直接取第一条同名，
            # 会把**旧种的站点/ID 改成刚加的这颗**：旧种从此按错误的站点判促销与免费期、
            # 当日流量记到别的站、配额也算错，而真正那颗新种反而仍然没有归属。
            taken = None
            try:
                taken = {hash_key(row.hash) for row in SeedMeta.select(SeedMeta.hash)}
            except Exception as e:  # noqa: BLE001
                # 读不到已有映射就不做名字反查：让这颗暂时按「未识别」留着（下一轮还能补），
                # 也好过把别人的归属改掉。
                logger.warning(f"读取已有 hash 映射失败，跳过按名字反查: {e}")
            if taken is not None:
                try:
                    cands = []
                    for t in qb.qb.torrents_info(category=qb.category):
                        if str(t.get("name") or "").split("__meta.")[0] != torrent.name:
                            continue
                        h = t.get("hash") or ""
                        if h and hash_key(h) not in taken:
                            cands.append(h)
                    if len(cands) == 1:
                        target_hash = cands[0]
                    elif cands:
                        # 同名且都没归属的多条：分不清哪条是刚加的，宁可不认
                        logger.warning(
                            f"分类里有 {len(cands)} 颗同名且都还没有归属的种子，"
                            f"无法确定哪一颗是刚加的: {torrent.name}"
                        )
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"按名字反查 infohash 失败: {e}")
        if not target_hash:
            if seeded_hash:
                # 这里以前会把「抢先写的映射」删掉，理由是「校验没过说明 hash 错了」。
                # 但校验没过最常见的真实原因是 qB 还没来得及把种子列出来（大种子解析慢、
                # qB 正在忙、容器刚重启），而 v1 种子的 hash 是从种子内容算出来的、本来就是对
                # 的：删掉之后这颗种子就彻底失去归属——不计做种体积、也不会被自动删种，
                # 只能在下载器里看着它占盘（生产上就这么攒出过一堆「未识别」）。
                # 现在只在「查到了另一个真 hash」时才删旧行（见下面的 seeded_hash != target_hash），
                # 什么都没查到时保留映射：多一行没人用的记录没成本，丢一行归属是不可逆的。
                logger.warning(
                    f"qB 暂时没列出这颗种子，先保留已写入的 hash 映射（收录后自动认回）: {torrent.name}"
                )
            else:
                logger.warning(f"没能拿到种子的 infohash，这颗种子暂时按名字兜底识别: {torrent.name}")
            return ""
        if seeded_hash and seeded_hash != target_hash:
            # 真正的 hash 跟先写的那个不一样：删掉旧行，下面重写正确的一条
            self._drop_seed_meta(seeded_hash)
            seeded_hash = ""
        if not seeded_hash:
            # 算不出 v1 hash（走差集/名字兜底拿到 hash）时这里才需要补写
            self._put_seed_meta(target_hash, torrent, end_time)
        return target_hash

    # ------------------------------------------------------------ 选种辅助

    def _unfinished_titles_by_site(self) -> Dict[str, Set[str]]:
        """qB 里还没下完的种子 → 标题到站点的映射，用于跨站同名保护。"""
        result: Dict[str, Set[str]] = {}
        for qb in self._qbs:
            try:
                for t in qb.torrents:
                    if t.completed:
                        continue
                    title = str(t.name).split("__meta.")[0]
                    if title:
                        result.setdefault(title, set()).add(t.site)
            except Exception as e:
                logger.warning(f"读取下载器种子用于重复保护失败: {e}")
        return result

    def _in_backoff(self, site: str, torrent_id) -> bool:
        """这个候选是否还在失败退避窗口内。"""
        minutes = int(getattr(self._config.brush, "fail_backoff_minutes", 1440) or 0)
        if minutes <= 0:
            return False
        cutoff = datetime.now() - timedelta(minutes=minutes)
        try:
            row = (
                BrushFailRecord.select()
                .where(
                    (BrushFailRecord.site == site)
                    & (BrushFailRecord.torrent_id == str(torrent_id))
                    # 退避窗口按「最近一次失败」算：反复失败的候选每失败一次就重新计时，
                    # created_time 只记首次出现，不能拿来判窗口。
                    & (BrushFailRecord.updated_time >= cutoff)
                )
                .first()
            )
        except Exception:
            return False
        return row is not None

    def _record_failure(self, site: str, torrent_id, reason: str) -> None:
        """记录一次加种失败，供失败退避使用。"""
        try:
            row, _ = BrushFailRecord.get_or_create(
                site=site, torrent_id=str(torrent_id), defaults={"reason": reason[:200]}
            )
            row.reason = reason[:200]
            # created_time 只表示首次记录；最近一次失败写在 updated_time。
            # 之前两者都改 created_time，导致库里出现 created 晚于 updated 的怪记录。
            row.created_time = row.created_time or datetime.now()
            row.updated_time = datetime.now()
            row.save()
        except Exception as e:
            logger.warning(f"记录加种失败退避失败（不影响主流程）: {e}")

    @staticmethod
    def _num_range(text):
        """把 "100" / "10-80" 解析成 (下限, 上限)；解析不了或上限 <= 0 返回 None（= 不启用）。

        单值统一折成 (0, 上限)：体积 / 做种人数 / 发布时间三项的语义就是「单值是上限」，
        以前三个分支各写一遍，填 0 会变成「上限 0」把整站种子全筛掉，还不报错。
        """
        raw = str(text or "").strip()
        if not raw:
            return None
        try:
            parts = [float(x) for x in raw.split("-")]
        except (TypeError, ValueError):
            logger.warning(f"范围参数无法解析，按不限制处理: {raw}")
            return None
        if len(parts) == 1:
            low, high = 0.0, parts[0]
        elif len(parts) == 2:
            low, high = min(parts), max(parts)
        else:
            logger.warning(f"范围参数格式不对，按不限制处理: {raw}")
            return None
        if high <= 0:
            # 0 / 0-0 当作「不限制」：界面上写的是「留空不限制」，填 0 的用户意图也是不限制
            return None
        return low, high

    def _pass_extra_filters(self, row) -> tuple:
        """
        选种增强条件：
        - include/exclude：对标题做正则匹配
        - size：单值是上限（填 100 表示只下 100 GiB 以内），区间要求落在区间内（单位 GiB）
        - seeder：单值是上限，区间要求落在区间内
        - pubtime：按站点发布时间计算；单值是上限（只看最近多少分钟发布的），
          区间要求落在区间内。站点没给发布时间的种子按「缺少发布时间」拒绝。

        不合格原因只回类别（体积超限 / 做种人数不符 …），具体数值进日志，
        避免诊断面板里堆出几十条「体积 125.1 GiB …」这种一次性文案。
        """
        cfg = self._config.brush
        name = str(getattr(row, "name", "") or "")
        if cfg.include:
            try:
                if not re.search(cfg.include, name, re.I):
                    return False, "不符合包含规则"
            except re.error as e:
                # 正则写错时按不限制处理，但不能一声不响：否则用户以为「包含规则」在生效
                logger.warning(f"包含规则不是合法正则（{cfg.include!r}），本轮跳过它: {e}")
        if cfg.exclude:
            try:
                if re.search(cfg.exclude, name, re.I):
                    return False, "命中排除规则"
            except re.error as e:
                logger.warning(f"排除规则不是合法正则（{cfg.exclude!r}），本轮跳过它: {e}")
        size_range = self._num_range(cfg.size)
        if size_range:
            gb = float(getattr(row, "size", 0) or 0) / 1024 ** 3
            low, high = size_range
            if not (low <= gb <= high):
                if low <= 0:
                    logger.debug(f"体积不符: {gb:.1f} GiB 超过上限 {high:g} GiB")
                else:
                    logger.debug(f"体积不符: {gb:.1f} GiB 不在 {cfg.size} GiB 区间内")
                return False, "体积超限"
        seeder_range = self._num_range(cfg.seeder)
        if seeder_range:
            seeders = int(getattr(row, "seeders", 0) or 0)
            low, high = seeder_range
            if not (low <= seeders <= high):
                if low <= 0:
                    logger.debug(f"做种人数不符: {seeders} 超过上限 {high:g}")
                else:
                    logger.debug(f"做种人数不符: {seeders} 不在 {cfg.seeder} 区间内")
                return False, "做种人数不符"
        pubtime_range = self._num_range(cfg.pubtime)
        if pubtime_range:
            # 只认站点发布时间；拿不到发布时间的不参与判断（明确拒绝并归类，避免静默放行）
            published = getattr(row, "pub_time", None)
            if not published:
                logger.debug(f"缺少发布时间，跳过：{name[:40]}")
                return False, "缺少发布时间"
            minutes = (datetime.now() - published).total_seconds() / 60
            # 站点时钟只可能差几分钟；晚于当前 10 分钟以上的「发布时间」不是发布时间
            # （常见于误抓到免费截止），按拿不到处理，免得把老种当新种放过去
            if minutes < -10:
                logger.debug(f"发布时间在未来（{published}），当作缺少发布时间跳过：{name[:40]}")
                return False, "缺少发布时间"
            # 站点服务器时钟略快于本地时会算出很小的负数，按 0 分钟处理
            minutes = max(0.0, minutes)
            low, high = pubtime_range
            if not (low <= minutes <= high):
                if low <= 0:
                    logger.debug(f"发布时间超限: 已发布 {minutes:.0f} 分钟，超过上限 {high:g} 分钟")
                    return False, "发布时间超限"
                logger.debug(f"发布时间不符: 已发布 {minutes:.0f} 分钟，不在 {cfg.pubtime} 区间内")
                return False, "发布时间不符"
        return True, ""

    def _site_usage_bytes(self) -> Dict[str, int]:
        """按 qB 站点标签统计每个站点当前占用体积（已完成 + 下载中一起算）。"""
        return site_usage_bytes(self._qbs, self._target_site_labels())

    def _site_quota_bytes(self) -> int:
        """刷流配置里的「默认站点体积配额」（字节）；0 表示没有默认上限。"""
        return site_quota_bytes(self._config.brush)

    @staticmethod
    def _quota_exceeded(cap: int, used: int, size: int) -> bool:
        """加种前的那道算式：已占 + 本种 > 上限 就挡；体积未知（size<=0）放行交下游兜底。"""
        return bool(cap > 0 and size > 0 and used + size > cap)

    def _site_quota_map(self) -> Dict[str, int]:
        """每个站点实际生效的体积上限（字节）：站点自己设了用自己的，没设回落到默认值。"""
        cfg = self._config.brush
        out: Dict[str, int] = {}
        for site in list(getattr(self._config, "sites", None) or []):
            name = str(getattr(site, "name", "") or "")
            if not name:
                continue
            out[name] = resolve_site_quota(site, cfg)
        # 目标站点里可能有对不上配置的旧名字，按默认值兜一个，别让它们绕过配额
        default = site_quota_bytes(cfg)
        for name in self._target_site_labels():
            out.setdefault(name, default)
        return out

    def _target_site_labels(self) -> List[str]:
        """把「参与刷流站点」的域名键翻译成中文站名，空选择表示全部站点参与。"""
        cfg = self._config.brush
        sites = list(getattr(self._config, "sites", None) or [])
        try:
            if bool(getattr(cfg, "target_none", False)):
                return []
            if cfg.target_sites:
                return [n for n in target_site_names(cfg.target_sites, sites) if n]
            return [str(getattr(x, "name", "") or "") for x in sites if getattr(x, "name", None)]
        except Exception:
            return list(cfg.target_sites or [])

    def _judge_payload(self) -> Dict[str, object]:
        """选种阈值快照：写进每一轮诊断报告，方便核对「界面配置」与「实际生效」是否一致。"""
        cfg = self._config.brush
        return {
            "promotions": list(cfg.promotions or []),
            "size_range": cfg.size,
            "seeder_range": cfg.seeder,
            "pubtime": cfg.pubtime,
            "min_free_hours": cfg.min_free_hours,
            "exclude_hr": bool(cfg.exclude_hr),
            "site_rotate_fetch": bool(getattr(cfg, "site_rotate_fetch", False)),
            "site_rotate_download": bool(getattr(cfg, "site_rotate_download", False)),
            "target_sites": list(cfg.target_sites or []),
            # 界面显示用中文站名；target_sites 留域名键备查
            "target_site_names": self._target_site_labels(),
        }

    @staticmethod
    def _read_fetch_round() -> Optional[Dict[str, object]]:
        """读最近一次抓种结果（data/fetch_round.json）；缺失或损坏返回 None，界面自行隐藏。"""
        try:
            raw = (data_dir() / "fetch_round.json").read_text(encoding="utf-8")
            payload = json.loads(raw)
            if not isinstance(payload, dict) or not isinstance(payload.get("sites"), list):
                return None
            return payload
        except Exception:
            return None

    def _quota_report_rows(self) -> List[Dict[str, object]]:
        """诊断报告里的「站点配额」明细：每站已占多少、上限多少、有没有满。

        两套配额的口径都写在这里，和真正挡人的地方保持一致：
        - 体积：按 qB 站点标签统计，和加种前 `_split_by_quota` 同口径；
        - 每日：按 BrushAddLog 近 24 小时的加种条数，和加种前 `_daily_add_limits` 同口径；
        哪一套没开（0）就照样报「已用」、上限记 0，界面上显示「未设上限」，
        方便先看清各站到底压了多少盘、加了几个种，再决定要不要设上限。
        """
        default_bytes = self._site_quota_bytes()
        quota_map = self._site_quota_map()
        # 哪些站是「自己在站点配置里填了上限」，和「跟随默认值」区分开：
        # 直接比较两个数值会把「自己填得刚好等于默认值」误标成跟随默认
        own_quota = {}
        unlimited = set()
        for site in list(getattr(self._config, "sites", None) or []):
            name = str(getattr(site, "name", "") or "")
            if not name:
                continue
            mode = site_quota_mode(site)
            if mode == "unlimited":
                unlimited.add(name)
            elif mode == "custom" and site_quota_bytes(site) > 0:
                own_quota[name] = site_quota_bytes(site)
        try:
            usage = self._site_usage_bytes()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"统计站点配额失败（诊断报告跳过这块）: {e}")
            return []
        labels = self._target_site_labels() or sorted(usage)
        try:
            daily_limits = self._daily_add_limits()
            daily_used = self._daily_add_used(list(labels))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"统计站点每日加种数失败（诊断里按 0 显示）: {e}")
            daily_limits, daily_used = {}, {}
        rows: List[Dict[str, object]] = []
        for name in labels:
            used = int(usage.get(name, 0))
            limit = int(daily_limits.get(name, 0) or 0)
            added = int(daily_used.get(name, 0) or 0)
            quota_bytes = int(quota_map.get(name, default_bytes) or 0)
            rows.append({
                "site": name,
                "used_gb": round(used / 1024 ** 3, 1),
                "quota_gb": round(quota_bytes / 1024 ** 3, 1) if quota_bytes > 0 else 0,
                # 站点自己单独设了上限就打个标，界面能区分「本站专用」和「跟随默认」
                "quota_own": bool(name in own_quota),
                # 三态：default / custom / unlimited，界面按它显示「跟随默认 / 本站上限 / 本站不限」
                "quota_mode": "unlimited" if name in unlimited else ("custom" if name in own_quota else "default"),
                "pct": int(min(100, used * 100 / quota_bytes)) if quota_bytes > 0 else 0,
                "full": bool(quota_bytes > 0 and used >= quota_bytes),
                "daily_limit": limit,
                "daily_used": added,
                "daily_full": bool(limit > 0 and added >= limit),
            })
        return rows

    def _write_report(self, **extra) -> None:
        """把本轮刷流结果写成 data/brush_report.json，供 Web 端展示运行诊断。"""
        data = {"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        data.update(self.last_stats)
        data.update(extra)
        # 保种总量快照：设了上限的轮次每轮都带上（已用 / 上限），
        # 让仪表盘不只在「被拦住」时才看得到这个数字。
        snap = getattr(self, "_seed_volume_snapshot", None)
        if snap and "seed_volume_gb" not in data:
            data.update(snap)
        # 站点体积配额明细：每轮都带上（没开配额时为空表），界面上按站显示「已占/上限」，
        # 这样「为什么这轮没加种」在诊断卡里能一眼看到，不用去翻日志。
        if "site_usage" not in data:
            try:
                rows = self._quota_report_rows()
            except Exception as e:  # noqa: BLE001
                logger.debug(f"整理站点配额明细失败（忽略）: {e}")
                rows = []
            if rows:
                data["site_usage"] = rows
                data.setdefault("site_quota_gb", round(self._site_quota_bytes() / 1024 ** 3, 1))
        # 「本轮没有加到种子」时最需要知道的是「这轮到底抓了哪几个站、抓没抓到」，
        # 所以把最近一次抓种结果一并带上（带时间戳，和刷流轮次分开）。
        fetch = self._read_fetch_round()
        if fetch:
            data["fetch"] = fetch
        try:
            path = data_dir() / "brush_report.json"
            # 原子替换：仪表盘每次刷新都读这份，直接 write_text 会先截断再写，
            # 撞上读的瞬间拿到半份 JSON，诊断卡整块空白一轮。
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as e:
            logger.warning(f"写刷流诊断报告失败（不影响刷流）: {e}")
        # 一轮结束只有一个收口：通知就挂在这里，各种「为什么没加种」的分支
        # 不用各自埋一遍，也不会漏掉某一支
        self._notify_round(extra)

    # 「本轮没加种」的拦截原因 → 给通知看的中文说明
    _BLOCK_REASONS = {
        "speed_gate": "下载器实时速度已到闸门",
        "low_disk": "下载盘剩余空间不足",
        # 读不到余量 ≠ 盘满：报错文案要指向下载器连通性，别让人去清磁盘
        "disk_unknown": "读不到下载器剩余空间",
        "full": "下载位（并发）已占满",
        "hourly_cap": "每小时加种上限已用完",
        "quota_full": "站点体积配额已满",
        "daily_cap": "站点每日加种配额已满",
        # 保种总量已达上限：等删种把存量降下来，否则加了也会被按最早的删掉
        "seed_volume_full": "保种总量已达上限",
        # 有下载器读不到、总量算不全：不是超限也不是出错，但确实一颗没加，
        # 不通知的话多下载器用户的那台机器掉线了也不知道刷流已经停了
        "seed_pool_unknown": "保种总量统计不完整（有下载器读不到）",
    }

    def _notify_round(self, extra: Dict[str, object]) -> None:
        """把一轮刷流的结果转成通知事件。

        - 有加种：发 brush_add，带每颗的名字/站点/体积（合并窗口会吃掉同一轮的这批）
        - 本轮被挡：发 brush_blocked，说明「为什么这颗都没加」
        - 其它（正常完成但没候选）：不发，避免每 5 分钟一条噪音
        """
        try:
            from notify import notify_event

            result = str(extra.get("result") or "")
            added = int(self.last_stats.get("added") or 0)
            if result == "completed" and added > 0:
                items = list(self.last_stats.get("added_items") or [])
                sites: Dict[str, int] = {}
                for item in items:
                    site = str(item.get("site") or "")
                    sites[site] = sites.get(site, 0) + 1
                blocks = []
                for item in items[:10]:
                    size = item.get("size_gb")
                    size_text = f"，{size} GiB" if size else ""
                    blocks.append(f"{str(item.get('name') or '')[:80]}（{item.get('site') or '未知站点'}{size_text}）")
                if len(items) > 10:
                    blocks.append(f"…另有 {len(items) - 10} 颗")
                # `uncompleted` 是**加种前**的下载位占用数，这一轮又推进去 added 颗，
                # 剩余位必须再减掉它们：以前只减 uncompleted，加 3 颗的那一轮通知里
                # 仍然报加种前的空位数，看着像还有位子没用上。
                limit_n = int(extra.get("limit") or 0)
                used_before = int(extra.get("uncompleted") or 0)
                remaining = max(0, limit_n - used_before - added) if limit_n else 0
                fields = {
                    "本轮加种": f"{added} 颗",
                    "站点": "、".join(f"{k}×{v}" for k, v in sorted(sites.items()) if k) or "未知",
                    "剩余下载位": f"{remaining}",
                }
                notify_event(
                    "brush_add",
                    f"刷流加种 {added} 颗",
                    fields=fields,
                    blocks=blocks,
                )
                return
            # 候选有、但一颗都没被选上：不是「没候选」的安静轮次，而是「选种条件太严」。
            # 这类空转可以持续几小时（做种人数上限 50 撞上站点平均 150 就是这种），
            # 光看界面「候选 45 / 加种 0」看不出是配置问题，所以按原因去重后提醒一次。
            if result == "completed" and added == 0 and self.last_stats.get("all_filtered"):
                top = str(self.last_stats.get("top_reason") or "")
                detail = "、".join(
                    f"{k} ×{int(v or 0)}"
                    for k, v in sorted(
                        (self.last_stats.get("reasons") or {}).items(),
                        key=lambda kv: -int(kv[1] or 0),
                    )
                    if int(v or 0) > 0
                )
                notify_event(
                    "brush_blocked",
                    "刷流未加种：候选全部被选种条件筛掉",
                    fields={
                        "主要原因": top or "未知",
                        "原因明细": detail or "无",
                        "候选 / 已检查": "{} / {}".format(
                            int(self.last_stats.get("candidates") or 0),
                            int(self.last_stats.get("checked") or 0),
                        ),
                        "说明": "候选都在库里，但被「做种人数 / 体积 / 发布时间 / 促销」等条件筛掉了，"
                                "请按上面的主要原因放宽对应设置",
                    },
                    level="warn",
                    # 同一个主要原因 6 小时只提醒一次：条件放宽之前每轮都是同一批候选被同一套规则挡掉
                    dedup_key=f"blocked:all_filtered:{top}",
                    dedup_seconds=6 * 3600,
                )
                return
            if result in self._BLOCK_REASONS:
                message = str(extra.get("message") or "") or self._BLOCK_REASONS[result]
                fields = {"原因": self._BLOCK_REASONS[result], "说明": message}
                if extra.get("disk_free_gb") is not None:
                    fields["下载盘剩余"] = f"{extra.get('disk_free_gb')} GiB"
                notify_event(
                    "brush_blocked",
                    f"刷流未加种：{self._BLOCK_REASONS[result]}",
                    fields=fields,
                    level="warn",
                    # 同一个拦截原因半小时内只提醒一次：配额/下载位不会 5 分钟就恢复，
                    # 不压一下就是每轮一条，一天几十条
                    dedup_key=f"blocked:{result}",
                    dedup_seconds=30 * 60,
                )
        except Exception as e:  # noqa: BLE001
            logger.debug(f"发送刷流通知失败（不影响刷流）: {e}")

    def _speed_limits(self) -> tuple:
        """(下行闸门, 上行闸门)，单位 MiB/s；两个都是 0 表示关闭。"""
        try:
            max_dl = float(getattr(self._config.brush, "max_global_dl_speed", 0) or 0)
            max_up = float(getattr(self._config.brush, "max_global_up_speed", 0) or 0)
        except (TypeError, ValueError):
            return 0.0, 0.0
        return max(max_dl, 0.0), max(max_up, 0.0)

    def _speed_statuses(self) -> Dict[int, tuple]:
        """{id(下载器): (下行 MiB/s, 上行 MiB/s)}，每个下载器只读一次。

        站点可以各绑自己的下载器，所以速度闸不能只看主下载器：
        A 站绑的盘已经跑满、B 站绑的盘还很空时，应该只挡 A 站。
        """
        out: Dict[int, tuple] = {}
        for qb in self._qbs or []:
            try:
                status = qb.status
            except Exception as e:  # noqa: BLE001
                logger.debug(f"读取下载器全局速度失败（按未知处理）: {e}")
                continue
            dl = float(getattr(status, "dlspeed", 0) or 0) / 1024 / 1024
            up = float(getattr(status, "upspeed", 0) or 0) / 1024 / 1024
            out[id(qb)] = (dl, up)
        return out

    def _speed_gate(self, statuses: Optional[Dict[int, tuple]] = None) -> str:
        """下载器全局速度闸：返回拦截原因，空串表示放行。

        判定的是 qB 当前的实时下行/上行，不是单种速度：线已经跑满时再加新种，
        只会把带宽摊薄到老种上，两边都进不了做种。

        多个下载器时，只有「全部下载器都到了闸门」才整轮停；
        只有部分下载器跑满的情况，由 _speed_blocked_sites() 按站点各自拦。
        """
        max_dl, max_up = self._speed_limits()
        if max_dl <= 0 and max_up <= 0:
            return ""
        if statuses is None:
            statuses = self._speed_statuses()
        if not statuses:
            return ""
        hits = []
        for dl, up in statuses.values():
            # 每台下载器只要有一个方向到闸门就算「这台跑满」；有一台没满就整轮继续
            hit_dl = max_dl > 0 and dl >= max_dl
            hit_up = max_up > 0 and up >= max_up
            if not hit_dl and not hit_up:
                return ""
            if hit_dl:
                hits.append(("下载", dl, max_dl))
            if hit_up:
                hits.append(("上传", up, max_up))
        kind, value, limit = max(hits, key=lambda x: (x[1] / x[2]) if x[2] else 0)
        return f"{kind}速度 {value:.1f} MiB/s 已达闸门 {limit:g} MiB/s，本轮不加种"

    def _speed_blocked_sites(self, statuses: Optional[Dict[int, tuple]] = None) -> Dict[str, str]:
        """{站点名: 拦截原因}：该站绑定的下载器自己已经跑满的情况。"""
        max_dl, max_up = self._speed_limits()
        if max_dl <= 0 and max_up <= 0:
            return {}
        if statuses is None:
            statuses = self._speed_statuses()
        if not statuses:
            return {}
        out: Dict[str, str] = {}
        for site in self._config.sites or []:
            qb = self._qb_for_site(site)
            stat = statuses.get(id(qb)) if qb is not None else None
            if not stat:
                continue
            dl, up = stat
            if max_dl > 0 and dl >= max_dl:
                out[site.name] = f"下载器下载速度 {dl:.1f} MiB/s 已达闸门 {max_dl:g} MiB/s"
            elif max_up > 0 and up >= max_up:
                out[site.name] = f"下载器上传速度 {up:.1f} MiB/s 已达闸门 {max_up:g} MiB/s"
        return out

    def _hourly_add_usage(self) -> tuple:
        """最近一小时刷流加了多少个种子，返回 (已用, 上限)；上限 0 表示关闭。

        以加种流水（只增表）为口径：手动「同步 qB 种子」不写流水，不会把这一小时
        的上限瞬间吃满；删种也不退名额，删了再加绕不过闸门。
        """
        try:
            limit = int(getattr(self._config.brush, "max_add_per_hour", 0) or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0:
            return 0, 0
        cutoff = datetime.now() - timedelta(hours=1)
        try:
            used = _brushed_add_count(cutoff)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"统计每小时加种数失败，按 0 处理: {e}")
            used = 0
        return int(used), limit

    # ---------------- 站点每日加种配额 ----------------
    # 站点级配额：本站任意 24 小时内最多往下载器加几颗种子，0 表示不启用。
    # 刻意用「滚动 24 小时」而不是自然日：容器时区经常是 UTC，按 00:00 切会整体偏 8 小时，
    # 用户早上看到的「今天已用」其实是昨天的账。滚动窗口没有时区歧义，
    # 语义也更严格——任何 24 小时内都不会超过这个数。
    DAILY_WINDOW = timedelta(hours=24)

    def _daily_add_limits(self) -> Dict[str, int]:
        """{站点名: 每日上限}，只收录用户自己填了正数的站点。"""
        return site_daily_limits(self._config)

    def _daily_add_used(self, names: Optional[List[str]] = None) -> Dict[str, int]:
        """近 24 小时每个站点加种成功了几颗，口径与每小时闸一致（只增流水 BrushAddLog）。"""
        return site_daily_used(names, self.DAILY_WINDOW)

    @staticmethod
    def _start_reannounce(qb, hashes: List[str], minutes: int) -> None:
        """新种加种后在前 N 分钟每分钟汇报一次，抢 peer。

        qB 新加进去的种，tracker 返回的 peer 名单是冷的；连续汇报几次能更快拿到
        刚发布的种子那批下游。线程是 daemon，容器退出不会拖住进程。
        """
        if not hashes or minutes <= 0:
            return

        def _worker():
            deadline = time.time() + minutes * 60
            rounds = 0
            while time.time() < deadline:
                time.sleep(60)
                try:
                    qb.reannounce(hashes)
                    rounds += 1
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"自动汇报失败（忽略）: {e}")
                    break
            if rounds:
                logger.info(f"新种自动汇报结束：{len(hashes)} 颗种子共汇报 {rounds} 轮")

        try:
            threading.Thread(target=_worker, name="ptbrush-reannounce", daemon=True).start()
            logger.info(f"已安排新种自动汇报：{len(hashes)} 颗种子，持续 {minutes} 分钟（每分钟一次）")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"启动自动汇报线程失败（不影响加种）: {e}")

    def brush(self) -> int:
        """刷流入口（带互斥锁）：手动触发与定时任务撞车时，后到的这一轮直接跳过。

        不加锁时两轮会各自读同一份候选池、把同一颗种子往下载器里加两次，
        下载器那边虽然会按 hash 去重，但日志、加种计数、站点请求量都会被重复记账。
        「不是跑完了、是被跳过」这件事记在 self.skipped_running 上：
        手动触发那条接口要据此告诉用户真实原因，而不是报一句「本轮未加种」。
        """
        self.skipped_running = False
        if not _BRUSH_LOCK.acquire(blocking=False):
            logger.info("上一轮刷流还在进行中（手动触发或定时任务），本次跳过，避免重复加种")
            self.skipped_running = True
            return 0
        try:
            return self._brush_once()
        finally:
            _BRUSH_LOCK.release()

    def _brush_once(self) -> int:
        """
        刷流入口,返回添加种子的个数
        """
        logger.info("刷流任务开始...")
        # 保种总量快照：每轮刷流重新测一次，供诊断卡显示「已用 / 上限」；
        # 本轮没设上限就清空，避免上一轮的旧数字挂在这轮的诊断里。
        self._seed_volume_snapshot = None
        # 没配置下载器或站点时不要跑刷流：否则每轮都会写一份「0 候选」的诊断报告，
        # 看起来像历史记录一直残留。初始化状态下仪表盘应当保持空白。
        if not self._qbs:
            logger.info("没有配置下载器，跳过刷流")
            return 0
        if not self._config.sites:
            logger.info("没有配置站点，跳过刷流")
            return 0
        # 先把「一直没速度」的种子按 slow_delete_minutes 清掉，清出来的下载位本轮就能补；
        # 盒子专用那条（低速上传就删）一并跑，保种位也能同时腾出来。
        # 删种逻辑在 QBTorrentService（H&R 判定、删种记录都在那边），这里借它的实例跑一遍
        cleaner = QBTorrentService()
        # 这三条「顺手清理」原来是裸调用：任何一条抛异常（下载器 409 重复种、库被别的任务
        # 占着写锁、单颗种子字段缺失）都会一路冒到 tasks.brush 的 catch_error，整轮刷流直接
        # 中断、还要推一条「任务执行出错」通知 —— 其实只要跳过这条清理，加种照常能跑。
        # 与 check_brush_torrents 里「每条规则各自兜异常、一条挂了继续跑后面的」保持同一口径。
        for label, fn in (
            ("低速下载删种", cleaner.clean_by_slow_speed),
            ("低速上传删种", cleaner.clean_by_slow_upload),
            ("黑车慢车删种", cleaner.clean_by_car_rules),
        ):
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                logger.error(f"刷流前「{label}」异常，跳过这条清理、本轮继续刷流: {e}")

        # 下载器速度闸：当前下行/上行已经贴近线速时不再加种，
        # 否则新种会和老种抢带宽，两边都下不快（盒子被限速、家宽跑满时最常见）。
        # 多下载器时这里只判「全都跑满」，部分跑满的下载器由选种时按站点各自拦。
        speed_statuses = self._speed_statuses()
        gate = self._speed_gate(speed_statuses)
        if gate:
            logger.info(gate)
            self.last_stats = {"candidates": 0, "filtered": 0, "added": 0, "reasons": {}}
            self._write_report(result="speed_gate", message=gate, **self._judge_payload())
            return 0

        # 检查当前下载器的剩余空间：
        # 站点可以各绑一台下载器、各用各的盘，所以只有「所有下载器都低于下限」才整轮停；
        # 某一台满了，选种时会把绑在它上面的站点单独跳过（见 _accept 的下载盘余量判定）。
        free_gate, free_known = self._disk_free_gate()
        if not free_known:
            # 一台下载器都没给出剩余空间：这是「读不到」，不是「盘满了」。
            # 别拿 0 去和下限比、再报一句「剩余 0.0 GiB 低于下限」，那会把排查方向带到清磁盘上。
            msg = "读不到下载器剩余空间（下载器可能连不上、地址或账号不对），本轮没有加种"
            logger.warning(msg)
            self.last_stats = {"candidates": 0, "filtered": 0, "added": 0, "reasons": {}}
            self._write_report(result="disk_unknown", message=msg, **self._judge_payload())
            return 0
        if free_gate < self._config.brush.min_disk_space:
            free_gb = free_gate / 1024 / 1024 / 1024
            min_gb = self._config.brush.min_disk_space / 1024 / 1024 / 1024
            logger.info(f"qb剩余空间不足，停止刷流，当前剩余空间为:{free_gb:.2f}GiB")
            self.last_stats = {"candidates": 0, "filtered": 0, "added": 0, "reasons": {}}
            self._write_report(
                result="low_disk",
                message=f"下载盘剩余 {free_gb:.1f} GiB，低于下限 {min_gb:.1f} GiB，本轮没有加种",
                disk_free_gb=round(free_gb, 1),
                min_disk_gb=round(min_gb, 1),
                **self._judge_payload(),
            )
            return 0

        # 保种总量闸：盘上正在做种的存量已经达到「保种总量上限」时，本轮不再加种。
        # 否则会出现「这一轮加一颗、下一轮又按最早的删一颗」的白烧下载量；等删种规则把
        # 总量降回上限以下，下一轮自然继续加。口径与删种一致（保护名单/暂停/H&R 不计入）。
        try:
            volume_limit_gb = float(getattr(self._config.brush, "seed_volume_gb", 0) or 0)
        except (TypeError, ValueError):
            volume_limit_gb = 0.0
        if volume_limit_gb > 0:
            gate_result, gate_msg, gate_snapshot = self._seed_volume_gate(cleaner, volume_limit_gb)
            # 快照无论拦不拦都要存：诊断卡要显示「保种总量 已用 / 上限」
            if gate_snapshot:
                self._seed_volume_snapshot = gate_snapshot
            if gate_result:
                (logger.warning if gate_result == "seed_pool_unknown" else logger.info)(gate_msg)
                self.last_stats = {"candidates": 0, "filtered": 0, "added": 0, "reasons": {}}
                self._write_report(
                    result=gate_result,
                    message=gate_msg,
                    **self._judge_payload(),
                )
                return 0


        # 检查当前刷流任务个数, 同时计算出还需要添加的刷流任务数
        uncompleted_count, waiting_count, slow_count = self._downloading_breakdown()
        if waiting_count or slow_count:
            logger.info(
                f"下载位统计：真正在下载 {uncompleted_count} 个，"
                f"等待中 {waiting_count} 个、持续低速 {slow_count} 个不占下载位"
            )
        if uncompleted_count >= self._config.brush.max_downloading_torrents:
            limit = self._config.brush.max_downloading_torrents
            logger.info(f"qb中刷流任务数已达到配置上限({limit})，停止刷流")
            self.last_stats = {"candidates": 0, "filtered": 0, "added": 0, "reasons": {}}
            self._write_report(
                result="full",
                message=f"下载位已占满（{uncompleted_count}/{limit}），等有种子下完或删种后再加",
                uncompleted=uncompleted_count,
                limit=limit,
                disk_free_gb=round(free_gate / 1024 ** 3, 1),
                **self._judge_payload(),
            )
            return 0
        need_add_count = self._config.brush.max_downloading_torrents - uncompleted_count
        logger.info(f"qb中刷流任务数:{uncompleted_count}, 还需要添加的种子数:{need_add_count}")

        # 每小时加种上限：并发位管的是「同时下几个」，管不了「一小时往里塞了多少」。
        # 站点风控看的是后者的量，盒子限速时也需要按时间摊开。
        hourly_used, hourly_limit = self._hourly_add_usage()
        if hourly_limit > 0:
            left = hourly_limit - hourly_used
            if left <= 0:
                msg = f"最近一小时已加 {hourly_used} 个种子，达到每小时上限 {hourly_limit}，本轮不加种"
                logger.info(msg)
                self.last_stats = {"candidates": 0, "filtered": 0, "added": 0, "reasons": {}}
                self._write_report(
                    result="hourly_cap", message=msg,
                    hourly_used=hourly_used, hourly_limit=hourly_limit,
                    **self._judge_payload(),
                )
                return 0
            if need_add_count > left:
                logger.info(f"每小时上限还剩 {left} 个名额，本轮只加 {left} 个（原本要加 {need_add_count} 个）")
                need_add_count = left

        # 从种子库中取出评分较高的种子添加至QB中进行刷流
        torrents = self.get_brush_torrent(need_add_count)
        logger.info(f"从种子库中获取到{len(torrents)}个待添加种子，开始添加到QB中...")
        self.add_brush_torrent(torrents)

        # 真实成功数：加种失败（取链/内容/下载器拒收）的不能算进「成功添加」
        added = int(self.last_stats.get("added") or 0)
        logger.info(f"刷流任务完成：选中 {len(torrents)} 个待添加种子，实际添加到下载器 {added} 个")

        # 站点体积配额：这一轮有没有因为配额被挡掉，单独报出来，
        # 免得界面上只看到「候选 N、添加 0」却不知道原因。
        quota_default_gb = round(self._site_quota_bytes() / 1024 ** 3, 1)
        quota_skipped = int(self.last_stats.get("quota_skipped") or 0)
        quota_extra: Dict[str, object] = {}
        if quota_default_gb > 0:
            quota_extra["site_quota_gb"] = quota_default_gb
        if quota_skipped > 0:
            # 哪怕这一轮还加了别的种子，被配额挡掉多少也要落进报告：
            # 以前只在「本轮一颗没加」时写，配额挡了一部分的时候界面上完全看不到。
            quota_extra["quota_skipped"] = quota_skipped
        # 选中了但没加进去的数量（取链失败 / 内容下载失败 / 下载器拒收 / 请求异常），
        # 按原因分类落进诊断报告：以前这些只有日志一行，界面只显示「添加 0」。
        add_failed = int(self.last_stats.get("add_failed") or 0)
        if add_failed > 0:
            fail_reasons = dict(self.last_stats.get("fail_reasons") or {})
            quota_extra["add_failed"] = add_failed
            if fail_reasons:
                quota_extra["fail_reasons"] = fail_reasons
            logger.info(f"本轮有 {add_failed} 颗选中后没能加进下载器，原因明细: {fail_reasons}")
        # 「站点体积配额已满，本轮没有加种」只在配额挡住了全部候选时才成立。
        # 以前只判 quota_skipped > 0：配额挡下 1 颗、另外 4 颗因为取链失败/促销复核没过，
        # 报告照样写「配额已满，本轮没有加种」，把真正的原因盖掉了，用户按提示去加配额也无效。
        if added == 0 and quota_skipped > 0 and quota_skipped >= max(1, len(torrents)):
            names = sorted({str(x.get("site") or "") for x in (self.last_stats.get("quota_blocked") or [])})
            msg = "站点体积配额已满（{}），本轮没有加种".format(
                "、".join(n for n in names if n) or "目标站点"
            )
            logger.info(msg)
            self._write_report(
                result="quota_full",
                message=msg,
                uncompleted=uncompleted_count,
                limit=self._config.brush.max_downloading_torrents,
                disk_free_gb=round(free_gate / 1024 ** 3, 1),
                **quota_extra,
                **self._judge_payload(),
            )
            return added
        # 站点每日加种配额：整轮一颗没加、且确实是配额挡住的，单独报一条，
        # 免得仪表盘上只看到「候选 N、添加 0」，不知道是配额在起作用。
        daily_cap = dict(self.last_stats.get("daily_cap") or {})
        # 同理：体积配额已经挡掉候选时不抢这个原因（两种配额同时起作用时，
        # 报一条能照着修的就够了，两条原因互相遮蔽反而看不出先动哪个）。
        if added == 0 and daily_cap and not quota_skipped:
            limits = self._daily_add_limits()
            msg = "站点每日加种配额已满（{}），本轮没有加种".format(
                "、".join(f"{k} 近24h {v}/{limits.get(k, 0)}" for k, v in sorted(daily_cap.items()))
            )
            logger.info(msg)
            self._write_report(
                result="daily_cap",
                message=msg,
                uncompleted=uncompleted_count,
                limit=self._config.brush.max_downloading_torrents,
                disk_free_gb=round(free_gate / 1024 ** 3, 1),
                daily_cap=daily_cap,
                **quota_extra,
                **self._judge_payload(),
            )
            return added
        self._write_report(
            result="completed",
            uncompleted=uncompleted_count,
            limit=self._config.brush.max_downloading_torrents,
            need_add=need_add_count,
            disk_free_gb=round(free_gate / 1024 ** 3, 1),
            **quota_extra,
            **self._judge_payload(),
        )
        return added


    def _seed_volume_gate(self, cleaner, volume_limit_gb: float):
        """保种总量闸：返回 (result, message, snapshot)。

        - result 为空字符串 = 放行，继续往下判断下载位 / 速率等闸门；
        - `seed_volume_full` = 存量已到上限，等删种降下来；
        - `seed_pool_unknown` = 有下载器读不到、总量算不全。这时**不能按「没超限」放行**：
          放行等于在总量未知的情况下继续往盘里堆种子，最后靠删种或磁盘满兜底。
          宁可这一轮不加，等下载器恢复。
        snapshot 是给诊断卡用的「已用 / 上限」。seeding_pool() 一定会返回结果
        （读不到的下载器由它自己记进 _pool_partial），这里不再有「读不到池子」的分支。
        """
        pool = cleaner.seeding_pool()
        _items, seeding_bytes = pool
        seeding_gb = seeding_bytes / 1024 ** 3
        snapshot = {
            "seed_volume_gb": round(seeding_gb, 1),
            "seed_volume_limit_gb": round(volume_limit_gb, 1),
        }
        # 口径差额（H&R / 保护名单 / 手动暂停…）：仪表盘「做种体积」把它们算进去了，
        # 这里只算「能删的」，把差多少颗、多少 GiB 一并给出去，诊断卡就不用再解释。
        excluded = cleaner._pool_excluded_payload()
        if excluded:
            snapshot["seed_volume_excluded"] = excluded
            snapshot["seed_volume_excluded_gb"] = round(
                sum(float(item.get("gb") or 0) for item in excluded.values()), 1
            )
        ignored = getattr(cleaner, "_pool_ignored", None) or []
        if ignored:
            # 有下载器掉线够久、被排除在统计外：这个「已用」比真实存量小，
            # 必须在界面上标出来，否则用户会把 60 / 5120 当成真实总量。
            snapshot["seed_pool_ignored"] = [
                {"url": str(item.get("url") or ""), "hours": item.get("hours")} for item in ignored
            ]
        if getattr(cleaner, "_pool_partial", False):
            return (
                "seed_pool_unknown",
                f"保种总量统计不完整（有下载器读不到，只统计到 {seeding_gb:.1f} GiB / "
                f"上限 {volume_limit_gb:g} GiB），本轮不加种",
                snapshot,
            )
        if seeding_bytes >= volume_limit_gb * 1024 ** 3:
            return (
                "seed_volume_full",
                f"保种总量 {seeding_gb:.1f} GiB 已达到上限 {volume_limit_gb:g} GiB，"
                f"本轮没有加种（等删种把存量降回上限以下；还没做满保种时长的种子不会被删，"
                f"要等它们做满）" + cleaner._pool_excluded_summary(),
                snapshot,
            )
        return "", "", snapshot


# 单独的 VACUUM 任务：原本每分钟在 clean_long_time_no_activate 里执行，
# 改为每 7 天调度一次，避免对 SSD 造成高频整库重写。
def vacuum_database():
    logger.info("开始对数据库进行 VACUUM 瘦身（每 7 天一次）...")
    database.execute_sql('VACUUM;')
    logger.info("VACUUM 完成")


def purge_old_records(days_keep_samples: int = 7, days_keep_daydl: int = 30,
                      days_keep_stale: int = 3, days_keep_delrec: int = 30,
                      days_keep_addlog: int = 7) -> Dict[str, int]:
    """清理只增不减的历史表，别再让它攒到几百 MiB。

    这几条以前都挂在「无上传超时」那个开关下面，开关是 0（出厂默认）时整段被跳过，
    于是 brushtorrent 采样表一路涨（实测 410 万行 / 库 397 MiB），
    连带每周 VACUUM 都要整库重写一遍。这里改成独立调度，跟删种开关无关；
    调度在 main.py 里固定为每天 03:19 / 15:19 各跑一次，不再跟着 5 分钟检查任务跑。

    - brushtorrent：种子状态采样，只留最近 7 天（仪表盘趋势图够用）
    - qbstatus：下载器状态采样（每 15 秒一条），只留最近 7 天，界面只读最新一条
    - torrentdaydl：每日下载流水，只留最近 30 天
    - torrent：免费期已过 3 天、且从来没进过下载器的候选，选种时只会被判「免费时间不足」，
      属于纯噪音，删掉；brushed=1 的行是刷过流的记录，一律不动
    - brushdelrecord：仪表盘「删种记录」，只留最近 30 天（手动清空按钮仍然在）。
      这张表纯展示用，删掉旧记录不影响 qB 里的种子、统计和加种计数
    - brushaddlog：加种流水，只留最近 7 天（配额只看 24 小时 / 1 小时，留 7 天足够排障），
      天数由 days_keep_addlog 控制
    - brushfailrecord：加种失败退避记录，超过 30 天已经不可能还在退避窗口里

    保留天数传 0 或负数表示「这条不清理」，避免手误传 0 变成「全删」。
    """
    out = {
        "brushtorrent": 0, "qbstatus": 0, "torrentdaydl": 0, "torrent": 0,
        "brushdelrecord": 0, "brushaddlog": 0, "brushfailrecord": 0,
    }
    now = datetime.now()
    try:
        if days_keep_samples > 0:
            out["brushtorrent"] = BrushTorrent.delete().where(
                BrushTorrent.created_time < (now - timedelta(days=days_keep_samples))
            ).execute()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"清理 brushtorrent 历史失败（跳过）: {e}")
    try:
        if days_keep_samples > 0:
            out["qbstatus"] = QBStatus.delete().where(
                QBStatus.created_time < (now - timedelta(days=days_keep_samples))
            ).execute()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"清理 qbstatus 历史失败（跳过）: {e}")
    try:
        if days_keep_daydl > 0:
            cutoff_day = (now - timedelta(days=days_keep_daydl)).strftime("%Y-%m-%d")
            out["torrentdaydl"] = TorrentDayDl.delete().where(
                TorrentDayDl.day < cutoff_day
            ).execute()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"清理 torrentdaydl 历史失败（跳过）: {e}")
    try:
        if days_keep_stale > 0:
            out["torrent"] = TorrentDB.delete().where(
                (TorrentDB.brushed == False)  # noqa: E712
                & (TorrentDB.free_end_time.is_null(False))
                & (TorrentDB.free_end_time < (now - timedelta(days=days_keep_stale)))
            ).execute()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"清理过期未用候选失败（跳过）: {e}")
    try:
        if days_keep_delrec > 0:
            out["brushdelrecord"] = BrushDelRecord.delete().where(
                BrushDelRecord.created_time < (now - timedelta(days=days_keep_delrec))
            ).execute()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"清理删种记录历史失败（跳过）: {e}")
    try:
        # 以前这里写死 7 天、不受任何参数控制：调用方传 days_keep_*=0 想要「什么都不清」时，
        # 加种流水照样被删。配额只读 24 小时/1 小时，7 天本来也够，但这个口径得能被调用方
        # 统一控制（排障时要留更久的流水核对「某天到底加了几颗」）。
        if days_keep_addlog > 0:
            out["brushaddlog"] = BrushAddLog.delete().where(
                BrushAddLog.created_time < (now - timedelta(days=days_keep_addlog))
            ).execute()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"清理加种流水历史失败（跳过）: {e}")
    try:
        if days_keep_delrec > 0:
            # 按 updated_time 判：退避窗口本身就是按「最近一次失败」算的，
            # 一颗种子反复失败时 created_time 可能是几十天前，按它删会把
            # 还在退避窗口里的记录清掉，下一轮又去烧站点请求。
            out["brushfailrecord"] = BrushFailRecord.delete().where(
                BrushFailRecord.updated_time < (now - timedelta(days=days_keep_delrec))
            ).execute()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"清理加种失败记录历史失败（跳过）: {e}")
    total = sum(out.values())
    if total:
        logger.info(
            f"历史数据清理完成：采样 {out['brushtorrent']} 条、下载器状态 {out['qbstatus']} 条、"
            f"当日流水 {out['torrentdaydl']} 条、过期未用候选 {out['torrent']} 条、"
            f"删种记录 {out['brushdelrecord']} 条、加种流水 {out['brushaddlog']} 条、"
            f"失败记录 {out['brushfailrecord']} 条，共 {total} 条"
        )
    return out


# 站点运行数据：账号快照 + 健康统计 + 图标（定时刷新）
class SiteDataService:
    def __init__(self):
        self._config = PTBrushConfig()

    def refresh(self, only: Optional[List[str]] = None):
        """
        刷新站点账号数据。

        - 默认刷全部「已启用」的站点；only 里给域名/站点名时只刷这几个
        - 每站的结果都会写进 siteuserdata（快照）与 sitestatistic（成功/失败）
        - 图标只在本地还没有缓存时去抓，站点挂了也继续用旧图标
        """
        from concurrent.futures import ThreadPoolExecutor

        from config.config import site_key
        from ptsite import store as site_store
        from ptsite.profile import clear_cache, fetch_site_icon, fetch_sites_overview

        sites = enabled_sites(self._config.sites or [])
        if only:
            wanted = {str(x) for x in only if str(x).strip()}
            sites = [s for s in sites if site_key(s) in wanted or s.name in wanted]
        if not sites:
            logger.info("没有需要刷新数据的站点，跳过本次站点数据刷新")
            return 0

        logger.info(f"开始刷新 {len(sites)} 个站点的账号数据...")
        # 只清这几站的概览缓存：无参 clear_cache() 会把其它站的缓存一起打空，
        # 之后整页站点卡片全部 miss、又要并发重抓一轮。本函数在 5 分钟的
        # refresh_brush_sites 里只带「参与刷流的那几个站」，清全量等于每 5 分钟
        # 把另外十几个站的概览缓存打掉一次。
        clear_cache(sites)
        rows = fetch_sites_overview(sites, ttl=0, force=True)

        # 图标：只补还没缓存过的，避免每次刷新都把 favicon 重抓一遍。
        # 逐站兜底：以前是列表推导里裸调 has_icon、pool.map 里裸调 fetch_site_icon，
        # 一台下载器/一次 DB 抖动就能让整轮刷新中断，连后面的成功统计、失败通知
        # 和 90 天清理都不执行。
        todo_icon = []
        for site in sites:
            try:
                if not site_store.has_icon(site_key(site)):
                    todo_icon.append(site)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"站点 {getattr(site, 'name', '')} 图标缓存查询失败: {e}")
        if todo_icon:
            logger.info(f"有 {len(todo_icon)} 个站点还没有图标，开始抓取...")

            def _fetch_one(site):
                try:
                    return site, bool(fetch_site_icon(site))
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"站点 {getattr(site, 'name', '')} 图标抓取失败: {e}")
                    return site, False

            with ThreadPoolExecutor(max_workers=min(4, len(todo_icon))) as pool:
                for site, ok in pool.map(_fetch_one, todo_icon):
                    if ok:
                        logger.info(f"站点 {site.name} 图标已缓存")

        ok_count = sum(1 for r in rows if r.get("ok"))
        logger.info(f"站点数据刷新完成：成功 {ok_count} 个，失败 {len(rows) - ok_count} 个")
        failed_rows = [row for row in rows if not row.get("ok")]
        for row in failed_rows:
            logger.warning(f"站点 {row.get('name')} 数据抓取失败：{row.get('message')}")
        if failed_rows:
            # 通知：同一个站点 6 小时内只提醒一次（dedup），否则 Cookie 失效后每轮都报，
            # 20 分钟的刷新周期会把人烦到关掉通知
            try:
                from notify import notify_event

                blocks = [
                    f"{row.get('name') or '未知站点'}：{str(row.get('message') or '抓取失败')[:80]}"
                    for row in failed_rows[:10]
                ]
                if len(failed_rows) > 10:
                    blocks.append(f"…另有 {len(failed_rows) - 10} 个站点失败")
                names = sorted({str(r.get("name") or "") for r in failed_rows if r.get("name")})
                notify_event(
                    "site_error",
                    f"站点数据抓取失败 {len(failed_rows)} 个",
                    fields={"站点": "、".join(names) or "未知"},
                    blocks=blocks,
                    level="warn",
                    dedup_key=site_error_dedup_key("data", names),
                    dedup_seconds=6 * 3600,
                )
            except Exception as e:  # noqa: BLE001
                logger.debug(f"发送站点异常通知失败: {e}")
        site_store.cleanup(days=90)
        return len(rows)

