"""快速开始的刷流参数套餐。

三套内置套餐是静态定义；另外提供三个自定义位，把用户当前 [brush] 配置
原样保存到 data/custom_presets.json。自定义位只存刷流参数，不碰站点、
下载器、保存目录等用户数据。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

from paths import data_dir

PRESETS: List[Dict[str, Any]] = [
    {
        "id": "brush-general",
        "name": "通用刷流",
        "badge": "",
        "desc": "只刷免费种、10-100 GiB、排除 H&R；下不动 5 分钟就让位，免费结束前止损；黑车 10 分钟、每小时最多加 10 个。",
        "highlights": ["并发 5", "体积 10-100 GiB", "黑车 5/0.5×10 分钟", "每小时最多 10 个"],
        "brush": {
            # 高频站点的刷新节奏是分钟级；这里受「抓种固定 10 分钟」限制，取配置下限 5 分钟补位更快
            "brush_interval": 5,
            "check_interval": 3,
            "max_downloading_torrents": 5,
            # 磁盘下限按用户要求三套统一 200 GiB
            "min_disk_space": "200GiB",
            "download_speed_min": 2.0,
            "slow_delete_speed": 1.0,
            # 慢车判定经验值：1 MiB/s 持续数分钟即视为下不动；分钟粒度取 5，且必须短于 download_cycle(20 分钟)
            "slow_delete_minutes": 5,
            "slow_up_delete_enabled": False,
            "slow_up_delete_minutes": 0,
            "slow_up_delete_speed": 0.1,
            # 家宽上传本来就间歇性为零，按分钟判「无上传就删」会误伤分享率，保持关闭
            "max_no_activate_time": 0,
            "free_end_delete_minutes": 10,
            "promotions": ["free", "free_2x"],
            "exclude_hr": True,
            "min_free_hours": 3,
            "size": "10-100",
            "seeder": "20",
            "pubtime": "60",
            "seed_time": 12,
            "hr_seed_time": 72,
            "seed_ratio": 1.0,
            # 保种总量上限默认关闭：家宽盘小但值因人而异，交给用户自己填
            "seed_volume_gb": 0,
            # 黑车：下载够快、上传几乎不动，占满下行占着位子；十分钟不动手就删
            "black_car_enabled": True,
            "black_car_dl_speed": 5.0,
            "black_car_up_speed": 0.5,
            "black_car_minutes": 10,
            # 慢车比单看下载速度稳：两侧都低才判，切 peer 抖一下不会误删
            "slow_car_enabled": True,
            "slow_car_dl_speed": 0.5,
            "slow_car_up_speed": 0.2,
            "slow_car_minutes": 10,
            # 48 小时还没下完，多半是永远下不完的种，兜住它
            "add_timeout_hours": 48,
            "ratio_mode": "download",
            # 断网/站点挂了几小时再恢复时，别让 RSS 里堆的新种一次涌进来
            "fetch_max_sleep_minutes": 30,
            "max_add_per_hour": 10,
            # 家宽不设速度闸，需要时按自己线路的八成分填
            "max_global_dl_speed": 0,
            "max_global_up_speed": 0,
            "auto_reannounce": True,
            "reannounce_minutes": 5,
        },
    },
    {
        "id": "seed-first",
        "name": "保种优先",
        "badge": "",
        "desc": "不追求激进删种，只把住「免费剩余必须够」：宁可少下，也不让种子下到一半免费结束；慢车不动手，添加超时放宽到 72 小时。",
        "highlights": ["并发 3", "体积 30-150 GiB", "做种 36 小时", "添加超时 72 小时"],
        "brush": {
            "brush_interval": 15,
            "check_interval": 10,
            "max_downloading_torrents": 3,
            # 磁盘下限按用户要求三套统一 200 GiB
            "min_disk_space": "200GiB",
            "download_speed_min": 1.0,
            "slow_delete_speed": 0.8,
            # 必须短于 download_cycle（默认 20 分钟），否则会先让出下载位、种子还没删
            "slow_delete_minutes": 15,
            "slow_up_delete_enabled": False,
            "slow_up_delete_minutes": 0,
            "slow_up_delete_speed": 0.1,
            "max_no_activate_time": 0,
            "free_end_delete_minutes": 10,
            "promotions": ["free", "free_2x"],
            "exclude_hr": True,
            # 免费剩余不足 6 小时宁可不下：保种号最怕下到一半免费结束、白吃下载量
            "min_free_hours": 6,
            "size": "30-150",
            "seeder": "10-40",
            "pubtime": "120",
            "seed_time": 36,
            "hr_seed_time": 72,
            "seed_ratio": 2.0,
            # 保种优先：总量上限默认关闭，需要锁死盘上保种体量时自己填
            "seed_volume_gb": 0,
            # 保种优先也怕黑车：下行被占死、一个字节传不出去，宽容到 20 分钟再删
            "black_car_enabled": True,
            "black_car_dl_speed": 8.0,
            "black_car_up_speed": 0.2,
            "black_car_minutes": 20,
            # 慢车容易误伤抢手种，保种优先这条默认关掉，只留黑车兜底（分钟数保持默认，避免误改）
            "slow_car_enabled": False,
            "slow_car_dl_speed": 0.5,
            "slow_car_up_speed": 0.2,
            "slow_car_minutes": 5,
            # 保种号愿意多等，三天下不完才放弃
            "add_timeout_hours": 72,
            "ratio_mode": "download",
            # 抓取本来就慢（15 分钟一轮），休眠阈值放到 1 小时
            "fetch_max_sleep_minutes": 60,
            "max_add_per_hour": 4,
            "max_global_dl_speed": 0,
            "max_global_up_speed": 0,
            "auto_reannounce": True,
            "reannounce_minutes": 5,
        },
    },
    {
        "id": "big-box",
        "name": "大硬盘盒子",
        "badge": "",
        "desc": "按抢新种的思路收窄体积：30-150 GiB 的小中包周转快，大包受限于不能拆包，只会长期占位；黑车慢车都收紧到 5 分钟。",
        "highlights": ["并发 10", "体积 30-150 GiB", "无上传 60 分钟腾位", "每小时最多 20 个"],
        "brush": {
            "brush_interval": 5,
            # 激进方案是秒级判定；这里取检查周期下限附近的 3 分钟
            "check_interval": 3,
            "max_downloading_torrents": 10,
            # 磁盘下限按用户要求三套统一 200 GiB，高于体积上限 150 GiB，留足单包下载与校验空间
            "min_disk_space": "200GiB",
            "download_speed_min": 3.0,
            # 10 个并发分摊下行时单种可能只有 1.2-1.4 MiB/s，阈值 1.5 会把还能下完的种误删
            "slow_delete_speed": 1.2,
            "slow_delete_minutes": 5,
            "slow_up_delete_enabled": True,
            "slow_up_delete_minutes": 15,
            "slow_up_delete_speed": 0.1,
            # 「无效做种」通常按完成许久且上传极低判；这里没有速度阈值，只能按零上传判，
            # 缩短到 60 分钟，盒子位子贵、一个种一小时没人拉基本就是废了
            "max_no_activate_time": 60,
            "free_end_delete_minutes": 10,
            "promotions": ["free", "free_2x"],
            "exclude_hr": True,
            "min_free_hours": 3,
            # 300 GiB 单包在盒子上要下很久，且 PTBrush 不支持拆包，改回 30-150
            "size": "30-150",
            "seeder": "1-60",
            "pubtime": "30",
            "seed_time": 6,
            "hr_seed_time": 72,
            "seed_ratio": 0.8,
            # 盒子盘大但也不是无限：需要控制总保种量时填（0 = 关闭）
            "seed_volume_gb": 0,
            # 盒子下行快，单种 8 MiB/s 以上、上传不到 0.5 就是白占带宽，5 分钟就腾位
            "black_car_enabled": True,
            "black_car_dl_speed": 8.0,
            "black_car_up_speed": 0.5,
            "black_car_minutes": 5,
            # 十个并发里最慢的那几个，双低满 5 分钟直接换掉
            "slow_car_enabled": True,
            "slow_car_dl_speed": 0.8,
            "slow_car_up_speed": 0.2,
            "slow_car_minutes": 5,
            # 盒子上一天下不完的包基本没价值，24 小时清掉
            "add_timeout_hours": 24,
            "ratio_mode": "download",
            "fetch_max_sleep_minutes": 30,
            # 盒子周转快，但一小时 20 个已经够站点风控喝一壶
            "max_add_per_hour": 20,
            "max_global_dl_speed": 0,
            "max_global_up_speed": 0,
            "auto_reannounce": True,
            "reannounce_minutes": 5,
        },
    },
]

CUSTOM_SLOT_COUNT = 3
CUSTOM_ID_PREFIX = "custom-"
_LOCK = threading.Lock()


def _custom_path():
    return data_dir() / "custom_presets.json"


def _safe_name(value: Any, slot: int) -> str:
    name = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    return (name or f"自定义套餐 {slot}")[:40]


def _read_slots() -> List[Optional[Dict[str, Any]]]:
    """读取三个自定义位；文件不存在、损坏或旧格式时都按空位处理。"""
    path = _custom_path()
    if not path.exists():
        return [None] * CUSTOM_SLOT_COUNT
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return [None] * CUSTOM_SLOT_COUNT
    if not isinstance(raw, list):
        return [None] * CUSTOM_SLOT_COUNT
    slots: List[Optional[Dict[str, Any]]] = []
    for index in range(CUSTOM_SLOT_COUNT):
        item = raw[index] if index < len(raw) else None
        if not isinstance(item, dict) or not isinstance(item.get("brush"), dict):
            slots.append(None)
            continue
        brush = dict(item.get("brush") or {})
        if not brush:
            slots.append(None)
            continue
        slots.append({
            "name": _safe_name(item.get("name"), index + 1),
            "brush": brush,
            "updated_at": str(item.get("updated_at") or ""),
            "source": "import" if item.get("source") == "import" else "current",
        })
    return slots


def _write_slots(slots: List[Optional[Dict[str, Any]]]) -> None:
    path = _custom_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(slots, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _num(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value or "0")
    if number == int(number):
        return str(int(number))
    return f"{number:g}"


def _to_num(value: Any) -> float:
    """判零/比较用的安全数值：脏值按 0（手改过的套餐文件不能让整页 500）。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _custom_highlights(brush: Dict[str, Any]) -> List[str]:
    size = str(brush.get("size") or "").strip()
    seed_time = _to_num(brush.get("seed_time"))
    seed_volume = _to_num(brush.get("seed_volume_gb"))
    slow_up = bool(brush.get("slow_up_delete_enabled"))
    return [
        f"并发 {_num(brush.get('max_downloading_torrents'))}",
        f"体积 {size} GiB" if size else "体积不限",
        f"做种 {_num(seed_time)} 小时" if seed_time > 0 else "不按做种删除",
        f"保种总量 {_num(seed_volume)} GiB" if seed_volume > 0 else "保种总量不限",
        f"盒子低速上传：{'开' if slow_up else '关'}",
    ]


def _custom_card(slot: int, item: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if item:
        updated = str(item.get("updated_at") or "")
        when = updated[5:16].replace("T", " ") if len(updated) >= 16 else ""
        origin = "从共享文件导入" if item.get("source") == "import" else "从当前刷流配置保存"
        return {
            "id": f"{CUSTOM_ID_PREFIX}{slot}",
            "name": item["name"],
            "badge": "自定义",
            "desc": origin + (f" · {when}" if when else ""),
            "highlights": _custom_highlights(item["brush"]),
            "brush": item["brush"],
            "custom": True,
            "source": item.get("source") or "current",
            "empty": False,
            "slot": slot,
            "updated_at": updated,
        }
    return {
        "id": f"{CUSTOM_ID_PREFIX}{slot}",
        "name": f"自定义套餐 {slot}",
        "badge": "自定义",
        "desc": "空位：把当前刷流配置的这份参数保存进来，之后可预览、导入或覆盖。",
        "highlights": [],
        "brush": {},
        "custom": True,
        "empty": True,
        "slot": slot,
        "updated_at": "",
    }


# 界面上合并成一项展示的多键分组（开关 + 阈值 + 分钟合成一行）
_MERGED_KEYS: List[List[str]] = [
    ["slow_up_delete_enabled", "slow_up_delete_minutes", "slow_up_delete_speed"],
    ["black_car_enabled", "black_car_dl_speed", "black_car_up_speed", "black_car_minutes"],
    ["slow_car_enabled", "slow_car_dl_speed", "slow_car_up_speed", "slow_car_minutes"],
    ["max_global_dl_speed", "max_global_up_speed"],
    ["auto_reannounce", "reannounce_minutes"],
]


def _count_params(brush: Dict[str, Any]) -> int:
    """套餐界面上可调的项数：合并展示的分组只算 1 项。"""
    keys = set(brush)
    merged = [group for group in _MERGED_KEYS if keys.intersection(group)]
    used = set().union(*merged) if merged else set()
    plain = keys - used
    return len(plain) + len(merged)


def _public_item(pack: Dict[str, Any]) -> Dict[str, Any]:
    item = {k: v for k, v in pack.items() if k not in ("brush", "rules", "task")}
    item["params"] = _count_params(pack.get("brush") or {})
    item.setdefault("custom", False)
    item.setdefault("empty", False)
    return item


def preset_list() -> List[Dict[str, Any]]:
    """内置套餐 + 三个自定义位（空位也会返回，前端用来占位）。"""
    result = [_public_item(pack) for pack in PRESETS]
    for slot, item in enumerate(_read_slots(), start=1):
        result.append(_public_item(_custom_card(slot, item)))
    return result


def saved_custom_presets() -> List[Dict[str, Any]]:
    """只返回已经保存了参数的自定义套餐，用于匹配/预览/导入。"""
    result = []
    for slot, item in enumerate(_read_slots(), start=1):
        if item:
            result.append(_custom_card(slot, item))
    return result


def all_presets() -> List[Dict[str, Any]]:
    return list(PRESETS) + saved_custom_presets()


def get_preset(preset_id: str) -> Optional[Dict[str, Any]]:
    for pack in all_presets():
        if pack["id"] == preset_id:
            return pack
    return None


def save_custom_preset(slot: int, name: str, brush: Dict[str, Any], source: str = "current") -> Dict[str, Any]:
    if slot < 1 or slot > CUSTOM_SLOT_COUNT:
        raise ValueError("自定义位不存在")
    if not isinstance(brush, dict) or not brush:
        raise ValueError("当前刷流配置为空，无法保存")
    updated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    with _LOCK:
        slots = _read_slots()
        slots[slot - 1] = {
            "name": _safe_name(name, slot),
            "brush": dict(brush),
            "updated_at": updated_at,
            "source": "import" if source == "import" else "current",
        }
        _write_slots(slots)
    return _custom_card(slot, slots[slot - 1])


def clear_custom_preset(slot: int) -> None:
    if slot < 1 or slot > CUSTOM_SLOT_COUNT:
        raise ValueError("自定义位不存在")
    with _LOCK:
        slots = _read_slots()
        slots[slot - 1] = None
        _write_slots(slots)


def rename_custom_preset(slot: int, name: str) -> Dict[str, Any]:
    """只改自定义套餐的显示名称，刷流参数和保存时间保持不变。"""
    if slot < 1 or slot > CUSTOM_SLOT_COUNT:
        raise ValueError("自定义位不存在")
    cleaned = str(name or "").replace("\r", " ").replace("\n", " ").strip()
    if not cleaned:
        raise ValueError("名称不能为空")
    with _LOCK:
        slots = _read_slots()
        item = slots[slot - 1]
        if not item:
            raise ValueError("这个自定义位还没有保存参数")
        item["name"] = cleaned[:40]
        slots[slot - 1] = item
        _write_slots(slots)
    return _custom_card(slot, slots[slot - 1])


def export_custom_preset(slot: int) -> Optional[Dict[str, Any]]:
    """导出一个可分享的自定义套餐文件内容；空位返回 None。

    导出的是「能给别人用」的那部分：只保留对外白名单里的键。自定义位里还存着
    qB 分类名、保护标签、时间窗、关键词这些本机环境项（个人快照比分享白名单多
    12 项），它们会随文件流到别人机器上，所以导出时剔除，并如实告诉用户剔了哪些。
    """
    pack = get_preset(f"{CUSTOM_ID_PREFIX}{slot}")
    if not pack:
        return None
    from web.preset_config import SHARE_KEYS

    brush = dict(pack.get("brush") or {})
    shared = {key: brush[key] for key in SHARE_KEYS if key in brush}
    omitted = sorted(key for key in brush if key not in shared)
    return {
        "format": "ptbrush-custom-preset",
        "version": 2,
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "name": pack["name"],
        "brush": shared,
        "omitted_keys": omitted,
    }
