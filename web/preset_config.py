"""快速开始套餐 -> 刷流配置参数。

这里有两份白名单，用途不同，别混着改：

- SHARE_KEYS（对外）：能进参数广场、能进导出的分享文件。只放「换个环境也成立」的刷流
  参数，站点名单、下载器分类、保存目录这类一律不进去，别人套用不会碰到你的环境。
- PERSONAL_KEYS（对内）：「存为我的套餐」的快照范围，= SHARE_KEYS + PERSONAL_ONLY_GROUPS。
  只在本机保存与套用，多出来的 12 项是纯刷流规则（删种上限、时间窗、关键词、保护标签、
  分类名、退避、上下行周期、轮值开关），存了就该能原样恢复。

两份都不含 target_sites / target_none：站点名单属于「站点配置」域，旧套餐把已删站点
复活会让刷流静默空转，这类改动应在站点页明确做一次。套餐也不动下载器、保存路径。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

from loguru import logger

from config.config import (
    PROMOTION_META,
    PTBrushConfig,
    parse_size,
    parse_time_ranges,
    validate_config_dict,
)
from config.config import BrushConfig as _BrushConfig
from web.config_io import atomic_write, read_raw, with_config_lock
from web.presets import PRESETS, saved_custom_presets
from web.runtime import reschedule_brush, reschedule_check

_PROMO_LABELS = {item["value"]: item["label"] for item in PROMOTION_META}
# 促销白名单是**无序集合**（filter_candidate_reason 只用 `in` 判断要不要这种促销），
# 但配置里是列表，顺序取决于用户当初勾选的先后 / 套餐文件的写法。显示时一律按
# PROMOTION_META 的固定顺序排，比较时按集合比，否则「免费、2X免费」和
# 「2X免费、免费」会被预览判成改了一项，当前套餐也认不出来。
_PROMO_ORDER = {item["value"]: idx for idx, item in enumerate(PROMOTION_META)}

# (配置键, 界面名)；slow_up_delete / black_car / slow_car / speed_gate / auto_reannounce
# 是把「开关 + 阈值 + 分钟」合成一项展示
GROUPS: List[Tuple[str, str]] = [
    ("promotions", "促销范围"),
    ("exclude_hr", "排除 H&R"),
    ("min_free_hours", "免费剩余不足"),
    # 默认站点体积配额：站点配置里没单独设上限的站按它算，0 = 不限制
    ("site_quota", "默认站点体积配额"),
    ("size", "种子体积范围"),
    ("seeder", "做种人数范围"),
    ("pubtime", "发布时间范围"),
    ("max_downloading_torrents", "最大同时下载"),
    ("min_disk_space", "最小剩余磁盘"),
    ("download_speed_min", "低速不占位阈值"),
    ("slow_delete_speed", "低速下载删种阈值"),
    ("slow_delete_minutes", "低速下载持续"),
    ("slow_up_delete", "低速上传删种（盒子专用）"),
    ("max_no_activate_time", "无上传超时"),
    ("free_end_delete_minutes", "免费结束前删种"),
    ("seed_time", "做种时长"),
    ("hr_seed_time", "H&R 做种时长"),
    ("seed_ratio", "分享率"),
    # 保种总量上限：按做种时长从长到短的动态回收
    ("seed_volume_gb", "保种总量上限"),
    ("brush_interval", "刷流间隔"),
    ("check_interval", "检查周期"),
    # 1.3.6 新增的删种组合规则与抓种 / 加种闸门
    ("black_car", "黑车（下载快不上传）"),
    ("slow_car", "慢车（下载上传双低）"),
    ("add_timeout_hours", "添加超时"),
    ("ratio_mode", "分享率口径"),
    ("fetch_max_sleep_minutes", "最长休眠"),
    ("max_add_per_hour", "每小时加种上限"),
    ("speed_gate", "下载器速度闸"),
    ("reannounce", "新种自动汇报"),
]

# 合并展示的分组：套餐里可能只写到其中几个键，缺的按 0 / 空处理。
# 注意分组名不能和自己的成员键同名（reannounce 这组本身就叫 auto_reannounce 字段），
# 否则 _normalize 会自己递归自己。
MERGED_KEYS: Dict[str, Tuple[str, ...]] = {
    "slow_up_delete": ("slow_up_delete_enabled", "slow_up_delete_minutes", "slow_up_delete_speed"),
    "black_car": ("black_car_enabled", "black_car_dl_speed", "black_car_up_speed", "black_car_minutes"),
    "slow_car": ("slow_car_enabled", "slow_car_dl_speed", "slow_car_up_speed", "slow_car_minutes"),
    "speed_gate": ("max_global_dl_speed", "max_global_up_speed"),
    "reannounce": ("auto_reannounce", "reannounce_minutes"),
}

# 只进「我的套餐」、不进对外分享的纯刷流规则项。
# 这些键换个环境依然成立，但带着别人的站点分类名、时间段套到自己机器上容易让人意外，
# 所以分享文件（含广场）一律剔除，本机快照照存。
PERSONAL_ONLY_GROUPS: List[Tuple[str, str]] = [
    ("condition_delete_max_per_round", "每轮最多删种"),
    ("seed_pool_offline_ignore_hours", "掉线下载器忽略时长"),
    ("delete_window", "删种时间窗"),
    ("work_time", "工作时间"),
    ("include", "包含关键词"),
    ("exclude", "排除关键词"),
    ("keep_tags", "保护标签 / 分类"),
    ("qb_category", "qB 分类名"),
    ("fail_backoff_minutes", "失败退避"),
    ("site_rotate_fetch", "抓种轮值"),
    ("site_rotate_download", "加种轮值"),
    # 「下载限速周期」其实是「低速种子多久不占位」的判定窗口，不是限速值，
    # 标签按真实语义写，免得用户在套餐预览里以为这是限速开关。
    ("download_cycle", "低速判定窗口"),
]


def _flatten(keys: List[str]) -> List[str]:
    """把分组名展开成真实配置键（合并展示的分组展开成它的成员键）。"""
    out: List[str] = []
    for key in keys:
        out.extend(MERGED_KEYS.get(key, (key,)))
    return list(dict.fromkeys(out))


# 对外：广场分享、导出分享文件、导入别人的分享文件都只认这份
SHARE_KEYS: List[str] = _flatten([key for key, _ in GROUPS])
# 对内：存为我的套餐 / 套用我的套餐
PERSONAL_ONLY_KEYS: List[str] = _flatten([key for key, _ in PERSONAL_ONLY_GROUPS])
PERSONAL_KEYS: List[str] = list(dict.fromkeys(SHARE_KEYS + PERSONAL_ONLY_KEYS))
# 预览里按顺序展示的全部分组
PREVIEW_GROUPS: List[Tuple[str, str]] = list(GROUPS) + list(PERSONAL_ONLY_GROUPS)

_SIZE_KEYS = {"min_disk_space"}
_NUMBER_KEYS = {
    "max_downloading_torrents", "min_free_hours", "slow_delete_minutes",
    "max_no_activate_time", "free_end_delete_minutes", "seed_time",
    "hr_seed_time", "seed_ratio", "brush_interval", "check_interval",
    "add_timeout_hours", "fetch_max_sleep_minutes", "max_add_per_hour",
    "site_quota", "seed_volume_gb",
    # 黑车 / 慢车 / 低速上传 / 自动汇报这几个组合项的「分钟数」成员：
    # 漏在这里就会退回按字符串比（5 与 5.0 判成不同），预览里出现
    # 「左右文字一模一样却说改了」，套用后「我的套餐」也永远认不出是同一套。
    "black_car_minutes", "slow_car_minutes", "slow_up_delete_minutes",
    "reannounce_minutes",
    # 只在「我的套餐」里出现的数值项
    "condition_delete_max_per_round", "seed_pool_offline_ignore_hours",
    "fail_backoff_minutes",
    "download_cycle",
}
_SPEED_KEYS = {
    "download_speed_min", "slow_delete_speed", "slow_up_delete_speed",
    "black_car_dl_speed", "black_car_up_speed",
    "slow_car_dl_speed", "slow_car_up_speed",
    "max_global_dl_speed", "max_global_up_speed",
}
_BOOL_KEYS = {
    "exclude_hr", "slow_up_delete_enabled", "site_rotate_fetch", "site_rotate_download",
    "auto_reannounce", "black_car_enabled", "slow_car_enabled",
}


def _num(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value or "0")
    if number == int(number):
        return str(int(number))
    return f"{number:g}"


def _bytes(value: Any) -> int:
    try:
        return int(parse_size(value))
    except (TypeError, ValueError):
        return 0


def _fmt_bytes(value: Any) -> str:
    size = _bytes(value)
    if size <= 0:
        return "0"
    for unit, factor in (("TiB", 1024 ** 4), ("GiB", 1024 ** 3), ("MiB", 1024 ** 2), ("KiB", 1024)):
        if size >= factor:
            return f"{size / factor:.2f}".rstrip("0").rstrip(".") + f" {unit}"
    return f"{size} B"


def _fmt_speed(value: Any) -> str:
    return f"{_num(value)} MiB/s"


def _fmt_bool(value: Any) -> str:
    return "是" if bool(value) else "否"


def _fmt_promotions(value: Any) -> str:
    # 套餐文件可能被别人手改过：非列表的脏值不能让整页预览 500，按「只有一个值」处理
    if isinstance(value, str):
        raw_items: List[Any] = [value] if value.strip() else []
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw_items = list(value)
    elif value is None:
        raw_items = []
    else:
        raw_items = [value]
    values = [str(v) for v in raw_items]
    if len(values) > 1:
        # 顺序按 PROMOTION_META 固定：预览两侧排版一致，用户不会因为「免费在前 / 在后」
        # 以为参数改了（真正生效的只有「包含哪种促销」）。
        fallback = len(_PROMO_ORDER) + 1
        values.sort(key=lambda v: _PROMO_ORDER.get(v, fallback))
    labels = [_PROMO_LABELS.get(v, v) for v in values]
    return "、".join(labels) or "不限制"


def _fmt_value(key: str, value: Any) -> str:
    if key == "promotions":
        return _fmt_promotions(value)
    if key == "exclude_hr":
        return _fmt_bool(value)
    if key == "min_free_hours":
        return "不限制" if int(_as_float(value)) <= 0 else f"{_num(value)} 小时"
    if key == "site_quota":
        return "不限制" if _as_float(value) <= 0 else f"{_num(value)} GiB"
    if key == "size":
        return f"{value} GiB" if str(value or "").strip() else "不限制"
    if key == "seeder":
        return f"{value} 人" if str(value or "").strip() else "不限制"
    if key == "pubtime":
        return f"{value} 分钟" if str(value or "").strip() else "不限制"
    if key == "max_downloading_torrents":
        return f"{_num(value)} 个"
    if key == "min_disk_space":
        return "不限制" if _bytes(value) <= 0 else _fmt_bytes(value)
    if key == "download_speed_min":
        return "关闭" if _as_float(value) <= 0 else _fmt_speed(value)
    if key == "slow_delete_speed":
        return "关闭" if _as_float(value) <= 0 else _fmt_speed(value)
    if key == "slow_delete_minutes":
        return "关闭" if int(_as_float(value)) <= 0 else f"{_num(value)} 分钟"
    if key == "max_no_activate_time":
        return "关闭" if int(_as_float(value)) <= 0 else f"{_num(value)} 分钟"
    if key == "free_end_delete_minutes":
        return "关闭" if int(_as_float(value)) <= 0 else f"提前 {_num(value)} 分钟"
    if key == "seed_time":
        return "关闭" if _as_float(value) <= 0 else f"{_num(value)} 小时"
    if key == "hr_seed_time":
        return "不单独限制" if _as_float(value) <= 0 else f"{_num(value)} 小时"
    if key == "seed_ratio":
        return "关闭" if _as_float(value) <= 0 else _num(value)
    if key == "seed_volume_gb":
        return "关闭" if _as_float(value) <= 0 else f"{_num(value)} GiB"
    if key == "brush_interval":
        return f"{_num(value)} 分钟"
    if key == "check_interval":
        return f"{_num(value)} 分钟"
    if key == "add_timeout_hours":
        return "关闭" if _as_float(value) <= 0 else f"{_num(value)} 小时"
    if key == "ratio_mode":
        return "上传 / 种子体积" if str(value or "") == "size" else "上传 / 下载"
    if key == "fetch_max_sleep_minutes":
        return "关闭" if int(_as_float(value)) <= 0 else f"{_num(value)} 分钟"
    if key == "max_add_per_hour":
        return "关闭" if int(_as_float(value)) <= 0 else f"{_num(value)} 个 / 小时"
    if key == "condition_delete_max_per_round":
        return "不限制" if int(_as_float(value)) <= 0 else f"每轮最多 {_num(value)} 颗"
    if key == "fail_backoff_minutes":
        return "不等待" if int(_as_float(value)) <= 0 else f"失败后等 {_num(value)} 分钟"
    if key == "download_cycle":
        return "跟随 qB" if int(_as_float(value)) <= 0 else f"{_num(value)} 秒"
    if key in ("delete_window", "work_time"):
        text = str(value or "").strip()
        if not text:
            return "全天"
        # 展示口径必须和真正生效的解析器一致：parse_time_ranges 支持中英文逗号/分号、
        # 段间空格、跳过空段。以前这里按 text.split(",") 只认英文逗号，配置写成
        # "1-4，12-18" 时 int("4，12") 抛错、整段原样输出，套餐摘要/参数广场里看到的
        # 就是原始串，用户会以为参数没生效。
        try:
            ranges = parse_time_ranges(text)
        except ValueError:
            return text
        if not ranges:
            return "全天"
        return "、".join("%02d:00-%02d:59" % (start.hour, end.hour) for start, end in ranges)
    if key in ("include", "exclude"):
        text = str(value or "").strip()
        return text if text else "不限"
    if key == "keep_tags":
        text = str(value or "").strip()
        return text if text else "无"
    if key == "qb_category":
        return str(value or "") or "默认分类"
    if key in ("site_rotate_fetch", "site_rotate_download"):
        return "开启" if bool(value) else "关闭"
    return str(value)


def _as_int(value: Any, default: int = 0) -> int:
    return int(_as_float(value, float(default)))


def _slow_up_summary(data: Dict[str, Any]) -> str:
    enabled = bool(data.get("slow_up_delete_enabled"))
    minutes = _as_int(data.get("slow_up_delete_minutes"))
    speed = _as_float(data.get("slow_up_delete_speed"))
    if not enabled or minutes <= 0 or speed <= 0:
        return "关闭"
    return f"开启（{_fmt_speed(speed)} / {minutes} 分钟）"


def _black_car_summary(data: Dict[str, Any]) -> str:
    enabled = bool(data.get("black_car_enabled"))
    dl = _as_float(data.get("black_car_dl_speed"))
    up = _as_float(data.get("black_car_up_speed"))
    minutes = _as_int(data.get("black_car_minutes"))
    if not enabled or minutes <= 0 or dl <= 0 or up <= 0:
        return "关闭"
    return f"开启（下载 ≥{_num(dl)} 且上传 <{_num(up)} MiB/s，{minutes} 分钟）"


def _slow_car_summary(data: Dict[str, Any]) -> str:
    enabled = bool(data.get("slow_car_enabled"))
    dl = _as_float(data.get("slow_car_dl_speed"))
    up = _as_float(data.get("slow_car_up_speed"))
    minutes = _as_int(data.get("slow_car_minutes"))
    if not enabled or minutes <= 0 or dl <= 0 or up <= 0:
        return "关闭"
    return f"开启（下载 <{_num(dl)} 且上传 <{_num(up)} MiB/s，{minutes} 分钟）"


def _speed_gate_summary(data: Dict[str, Any]) -> str:
    dl = _as_float(data.get("max_global_dl_speed"))
    up = _as_float(data.get("max_global_up_speed"))
    if dl <= 0 and up <= 0:
        return "关闭"
    parts = []
    if dl > 0:
        parts.append(f"下行 ≥{_num(dl)}")
    if up > 0:
        parts.append(f"上行 ≥{_num(up)}")
    return "、".join(parts) + " MiB/s 不加种"


def _auto_reannounce_summary(data: Dict[str, Any]) -> str:
    enabled = bool(data.get("auto_reannounce"))
    minutes = _as_int(data.get("reannounce_minutes"))
    if not enabled or minutes <= 0:
        return "关闭"
    return f"开启（加种后 {minutes} 分钟）"


_MERGED_SUMMARY = {
    "slow_up_delete": _slow_up_summary,
    "black_car": _black_car_summary,
    "slow_car": _slow_car_summary,
    "speed_gate": _speed_gate_summary,
    "reannounce": _auto_reannounce_summary,
}


def _current_raw(config: PTBrushConfig) -> Dict[str, Any]:
    b = config.brush
    return {
        "promotions": list(b.promotions or []),
        "exclude_hr": bool(b.exclude_hr),
        "min_free_hours": int(b.min_free_hours or 0),
        "site_quota": float(b.site_quota or 0),
        "size": b.size or "",
        "seeder": b.seeder or "",
        "pubtime": b.pubtime or "",
        "max_downloading_torrents": int(b.max_downloading_torrents or 0),
        "min_disk_space": _bytes(b.min_disk_space),
        "download_speed_min": float(b.download_speed_min or 0),
        "slow_delete_speed": float(b.slow_delete_speed or 0),
        "slow_delete_minutes": int(b.slow_delete_minutes or 0),
        "slow_up_delete_enabled": bool(b.slow_up_delete_enabled),
        "slow_up_delete_minutes": int(b.slow_up_delete_minutes or 0),
        "slow_up_delete_speed": float(b.slow_up_delete_speed or 0),
        "max_no_activate_time": int(b.max_no_activate_time or 0),
        "free_end_delete_minutes": int(b.free_end_delete_minutes or 0),
        "seed_time": float(b.seed_time or 0),
        "hr_seed_time": float(b.hr_seed_time or 0),
        "seed_ratio": float(b.seed_ratio or 0),
        "seed_volume_gb": float(b.seed_volume_gb or 0),
        "brush_interval": int(b.brush_interval or 0),
        "check_interval": int(b.check_interval or 0),
        # 1.3.6 删种组合规则
        "black_car_enabled": bool(b.black_car_enabled),
        "black_car_dl_speed": float(b.black_car_dl_speed or 0),
        "black_car_up_speed": float(b.black_car_up_speed or 0),
        "black_car_minutes": int(b.black_car_minutes or 0),
        "slow_car_enabled": bool(b.slow_car_enabled),
        "slow_car_dl_speed": float(b.slow_car_dl_speed or 0),
        "slow_car_up_speed": float(b.slow_car_up_speed or 0),
        "slow_car_minutes": int(b.slow_car_minutes or 0),
        "add_timeout_hours": float(b.add_timeout_hours or 0),
        "ratio_mode": str(b.ratio_mode or "download"),
        # 1.3.6 抓种 / 加种闸门
        "fetch_max_sleep_minutes": int(b.fetch_max_sleep_minutes or 0),
        "max_add_per_hour": int(b.max_add_per_hour or 0),
        "max_global_dl_speed": float(b.max_global_dl_speed or 0),
        "max_global_up_speed": float(b.max_global_up_speed or 0),
        "auto_reannounce": bool(b.auto_reannounce),
        "reannounce_minutes": int(b.reannounce_minutes or 0),
        # 只在「我的套餐」里存的纯刷流规则项（对外分享白名单不含这些）
        "condition_delete_max_per_round": int(b.condition_delete_max_per_round or 0),
        "seed_pool_offline_ignore_hours": float(b.seed_pool_offline_ignore_hours or 0),
        "delete_window": str(b.delete_window or ""),
        "work_time": str(b.work_time or ""),
        "include": str(b.include or ""),
        "exclude": str(b.exclude or ""),
        "keep_tags": str(b.keep_tags or ""),
        "qb_category": str(b.qb_category or ""),
        "fail_backoff_minutes": int(b.fail_backoff_minutes or 0),
        "site_rotate_fetch": bool(b.site_rotate_fetch),
        "site_rotate_download": bool(b.site_rotate_download),
        "download_cycle": int(b.download_cycle or 0),
    }


def snapshot_current_brush() -> Dict[str, Any]:
    """把当前已保存的刷流配置拍平成自定义套餐可用的参数。"""
    return _current_raw(PTBrushConfig())


def _as_float(value: Any, default: float = 0.0) -> float:
    """数值比较用：认不出的值按 default，绝不抛错（预览不能因为一个脏值整页 500）。"""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


_RANGE_KEYS = {"size", "seeder", "pubtime"}  # 「10」或「10-80」这类区间文本
_TIME_KEYS = {"delete_window", "work_time"}  # 「1-4,12-18」这类时间段文本

# 套餐一律不碰的键：站点名单属于「站点配置」域（本模块开头两份白名单都不含它们）。
# preview 从头到尾不展示这两项，套用却会把它们原样写进 config.toml —— 一份手改过的
# custom_presets.json 就能把用户的刷流范围改掉，甚至让刷流静默空转。
_BLOCKED_PRESET_KEYS = {"target_sites", "target_none"}


def _range_norm(value: Any) -> tuple:
    """体积 / 人数 / 时间区间的比较口径：只比数字本身。

    这几个参数界面存的是文本（「300」或「10-80」）。套餐文件里可能写成数字 300，
    也可能写成 300.0；直接按字符串比就成了「300 != 300.0」，预览说改了、套用后
    还是认不出是同一套。这里统一抽出数字比较，空值一律是空元组。
    """
    text = str(value if value is not None else "").strip()
    if not text:
        return ()
    nums = re.findall(r"\d+(?:\.\d+)?", text)
    return tuple(float(n) for n in nums)


def _time_norm(value: Any) -> tuple:
    """时间段文本的比较口径：按真正生效的解析结果比（全角逗号、空格不影响）。"""
    text = str(value or "").strip()
    if not text:
        return ()
    try:
        return tuple((start.hour, end.hour) for start, end in parse_time_ranges(text))
    except ValueError:
        return ("raw", text)


def _normalize(key: str, value: Any) -> Any:
    if key in MERGED_KEYS:
        data = value if isinstance(value, dict) else {}
        return tuple(_normalize(sub, data.get(sub)) for sub in MERGED_KEYS[key])
    if key in _SIZE_KEYS:
        return _bytes(value)
    if key in _RANGE_KEYS:
        return _range_norm(value)
    if key in _TIME_KEYS:
        return _time_norm(value)
    if key in _SPEED_KEYS or key in _NUMBER_KEYS:
        return _as_float(value)
    if key in _BOOL_KEYS:
        return bool(value)
    if key in ("promotions",):
        # 集合比：促销白名单没有「先后」含义，只有「包含哪些」。以前按列表比，
        # 同一套参数换个勾选顺序就成了「改了一项」，matching_preset_id 也认不出来。
        # 脏值（非列表）按「单个值」处理，预览不能因为一个手改过的字段 500。
        if isinstance(value, str):
            items: List[Any] = [value] if value.strip() else []
        elif isinstance(value, (list, tuple, set, frozenset)):
            items = list(value)
        elif value is None:
            items = []
        else:
            items = [value]
        return frozenset(str(v) for v in items)
    # 兜底：套餐文件里的数字可能写成 5 / 5.0 / "5"（手改过、别的版本导出过），
    # 只要是数字就按数值比，别退回字符串比（"5" != "5.0" 会被当成「改了这一项」）。
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, (int, float)):
        return _as_float(value)
    return str(value or "").strip()


def _group_pair(key: str, current: Dict[str, Any], target: Dict[str, Any]) -> Tuple[str, str]:
    if key in _MERGED_SUMMARY:
        # 组合项的摘要必须按「套餐没写的成员沿用当前值」算：套餐里只带
        # black_car_enabled=true、不带三个阈值时，直接拿 target 算会得出「关闭」，
        # 于是预览出现「关闭 → 关闭」却算作一项改动，用户看不懂到底改了什么。
        merged = dict(current)
        merged.update({k: v for k, v in target.items() if v is not None})
        return _MERGED_SUMMARY[key](current), _MERGED_SUMMARY[key](merged)
    return _fmt_value(key, current.get(key)), _fmt_value(key, target.get(key))


def preview_preset(pack: Dict[str, Any], config: PTBrushConfig) -> Dict[str, Any]:
    current = _current_raw(config)
    # brush 本身可能是脏值（手改过的套餐文件）：当成「不带参数」，别让 dict() 抛异常
    raw_brush = pack.get("brush")
    target = dict(raw_brush) if isinstance(raw_brush, dict) else {}
    items = []
    for key, label in PREVIEW_GROUPS:
        # 套餐里没写的键就是「不修改」：老版本存下来的自定义套餐只有 19 项，
        # 对外分享文件也只有 SHARE_KEYS，不能因为缺新键就在预览里报成「开启 -> 关闭」，
        # 应用时其实不会动它。
        if key in MERGED_KEYS:
            members = tuple(m for m in MERGED_KEYS[key] if m in target)
            if not members:
                continue
            changed = tuple(_normalize(m, current.get(m)) for m in members) != tuple(
                _normalize(m, target.get(m)) for m in members
            )
        else:
            if key not in target:
                continue
            changed = _normalize(key, current.get(key)) != _normalize(key, target.get(key))
        if changed:
            old_text, new_text = _group_pair(key, current, target)
            items.append({"key": key, "label": label, "current": old_text, "target": new_text})
    return {
        "preset": {"id": pack["id"], "name": pack["name"]},
        "items": items,
        "changed": len(items),
        "total": len(PREVIEW_GROUPS),
    }


def matching_preset_id(config: PTBrushConfig) -> str:
    # 自定义位优先：用户刚把当前参数存进自定义位时，应当显示这套自定义套餐，
    # 而不是被内容相同的某套内置套餐抢走。
    for pack in saved_custom_presets():
        if preview_preset(pack, config)["changed"] == 0:
            return pack["id"]
    matches = [p["id"] for p in PRESETS if preview_preset(p, config)["changed"] == 0]
    return matches[0] if len(matches) == 1 else ""


@with_config_lock
def apply_preset(pack: Dict[str, Any]) -> Dict[str, Any]:
    current = PTBrushConfig()
    preview = preview_preset(pack, current)

    raw = read_raw()
    brush = dict(raw.get("brush") or {})
    pack_brush = pack.get("brush")
    if pack_brush is None:
        pack_brush = {}
    if not isinstance(pack_brush, dict):
        # 手改过 / 别的版本写坏的自定义套餐：给一句人话，别在 with_config_lock 里抛一团栈
        raise ValueError("这套套餐里的参数不是键值对，无法套用")
    skipped: List[str] = []
    for key, value in pack_brush.items():
        if key in _BLOCKED_PRESET_KEYS:
            skipped.append(key)
            continue
        brush[key] = value
    # 历史套餐 / 历史 config.toml 里可能残留已经删掉的键（如 upload_cycle、torrent_max_size）：
    # 这里按当前模型的字段表过一遍，避免套用一次就把死键重新写回 config.toml。
    known = set(_BrushConfig.model_fields)
    if known:
        brush = {k: v for k, v in brush.items() if k in known}
    raw["brush"] = brush

    # 写入前跑一遍完整校验，避免套餐值把 config.toml 写坏
    cfg = validate_config_dict(raw)
    # 校验器会把越界值静默夹到合法范围（brush_interval 填 1 → 5、下载位填 0 → 1），
    # 但这里落盘的 raw 是夹之前的值：config.toml 留着 1/0，页面回读走模型却是 5/1
    # （GET 读模型、调度也按模型跑），用户对着文件核对时永远对不上，还会误以为
    # 「填 1 真能一分钟刷一次」。保存配置接口早就把夹过的值回写了，套餐套用这条
    # 路径漏了同一步，这里补上。函数放在 api_config 里（它 import 本模块，反向
    # import 只能在调用时做，模块加载期会循环）。
    clamped: List[str] = []
    normalized: List[str] = []
    try:
        from web.blueprints.api_config import _sync_clamped_brush, _sync_normalized_brush

        clamped = _sync_clamped_brush(raw, cfg)
        # 文本型参数同理：套餐里的 seeder="0"（= 不限制）会被校验器改成空串，
        # 不回写就变成「文件写 0、页面显示不限制」，和上面数字字段是同一类问题
        normalized = _sync_normalized_brush(raw, cfg)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"套餐套用：越界值回写失败（按原值落盘）: {e}")
    atomic_write(raw)

    # 用校验后的「生效值」排期：模型会把 1 分钟这类越界值夹到下限（5 分钟），
    # 拿 raw 里的原值排期会让页面显示 5 分钟、实际调度按 1 分钟跑。
    applied = reschedule_brush(int(cfg.brush.brush_interval or 10))
    check_applied = reschedule_check(int(cfg.brush.check_interval or 5))
    return {
        "ok": True,
        "changed": preview["changed"],
        "total": preview["total"],
        "preset": {"id": pack["id"], "name": pack["name"]},
        "brush_interval_applied": applied,
        "check_interval_applied": check_applied,
        # 被夹到边界的字段说明（如 brush_interval 1 → 5），前端拼在成功提示后面
        "clamped": clamped,
        # 被校验器规范化过的文本参数（如 seeder 0 → 不限制），同样拼在提示后面
        "normalized": normalized,
        # 套餐里带进来但按边界丢弃的键（只会是 target_sites / target_none）
        "skipped_keys": sorted(skipped),
        "brush": _current_raw(PTBrushConfig()),
    }

