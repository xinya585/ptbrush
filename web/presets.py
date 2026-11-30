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
        "desc": "只刷免费种、10-100 GiB、排除 H&R；下不动 5 分钟就让位，免费结束前止损。",
        "highlights": ["并发 5", "体积 10-100 GiB", "低速 1 MiB/s×5 分钟删", "免费剩 3 小时内不碰"],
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
        },
    },
    {
        "id": "seed-first",
        "name": "保种优先",
        "badge": "",
        "desc": "不追求激进删种，只把住「免费剩余必须够」：宁可少下，也不让种子下到一半免费结束。",
        "highlights": ["并发 3", "体积 30-150 GiB", "做种 36 小时", "免费剩 6 小时内不碰"],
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
        },
    },
    {
        "id": "big-box",
        "name": "大硬盘盒子",
        "badge": "",
        "desc": "按抢新种的思路收窄体积：30-150 GiB 的小中包周转快，大包受限于不能拆包，只会长期占位。",
        "highlights": ["并发 10", "体积 30-150 GiB", "无上传 60 分钟腾位", "盒子低速上传：开"],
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


def _custom_highlights(brush: Dict[str, Any]) -> List[str]:
    size = str(brush.get("size") or "").strip()
    seed_time = float(brush.get("seed_time") or 0)
    slow_up = bool(brush.get("slow_up_delete_enabled"))
    return [
        f"并发 {_num(brush.get('max_downloading_torrents'))}",
        f"体积 {size} GiB" if size else "体积不限",
        f"做种 {_num(seed_time)} 小时" if seed_time > 0 else "不按做种删除",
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
        "desc": "空位：把当前刷流配置的 19 项参数保存进来，之后可预览、导入或覆盖。",
        "highlights": [],
        "brush": {},
        "custom": True,
        "empty": True,
        "slot": slot,
        "updated_at": "",
    }


def _public_item(pack: Dict[str, Any]) -> Dict[str, Any]:
    item = {k: v for k, v in pack.items() if k not in ("brush", "rules", "task")}
    # 低速上传开关 / 阈值 / 分钟在界面上合并成 1 项，所以可调项比配置键少 2
    item["params"] = max(0, len(pack.get("brush") or {}) - 2)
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
    """导出一个可分享的自定义套餐文件内容；空位返回 None。"""
    pack = get_preset(f"{CUSTOM_ID_PREFIX}{slot}")
    if not pack:
        return None
    return {
        "format": "ptbrush-custom-preset",
        "version": 1,
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "name": pack["name"],
        "brush": dict(pack.get("brush") or {}),
    }
