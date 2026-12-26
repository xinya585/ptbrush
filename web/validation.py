"""把 pydantic 的校验错误翻成给用户看的一句话。

为什么不在接口里直接 f"{e}"：pydantic v2 的 str(ValidationError) 是一大段英文
（"1 validation error for NotifyConfig / Input should be less than or equal to 120 /
For further information visit https://errors.pydantic.dev/2.13/v/value_error"），
前端弹出来的 toast 里就是这个样子——用户看到的是框架的调试信息，不是「哪一项填错了」。

这里只做一件事：取第一条错误，把 loc 翻成中文字段名，把英文 msg 换成等价的
中文说法；拿不准的类型就保留原 msg，至少字段名是中文的。
"""
from typing import Iterable, Mapping, Optional


def _first_error(exc) -> Optional[dict]:
    try:
        errors = exc.errors() or []
    except Exception:  # noqa: BLE001
        return None
    for item in errors:
        if isinstance(item, dict):
            return item
    return None


def _field_name(loc: Iterable, labels: Mapping[str, str]) -> str:
    """loc = ('channels', 0, 'params', 'agent_id') → 「第 1 个渠道/params/agent_id」。"""
    parts = []
    for part in loc:
        if isinstance(part, int):
            if parts:
                parts[-1] = f"第 {part + 1} 个{labels.get(parts[-1], parts[-1])}"
            else:
                parts.append(f"第 {part + 1} 项")
            continue
        text = str(part)
        parts.append(labels.get(text, text))
    return "/".join([p for p in parts if p])


def _message(item: dict, labels: Mapping[str, str]) -> str:
    msg = str(item.get("msg") or "").strip()
    typ = str(item.get("type") or "")
    ctx = item.get("ctx") or {}
    # 自定义校验器统一是 "Value error, <我们自己的中文>"：把前缀去掉就是原话
    if msg.startswith("Value error, "):
        msg = msg[len("Value error, "):]
    elif typ.startswith("greater_than_equal") or typ == "greater_than":
        msg = f"不能小于 {ctx.get('ge', ctx.get('gt', ''))}".strip()
    elif typ.startswith("less_than_equal") or typ == "less_than":
        msg = f"不能大于 {ctx.get('le', ctx.get('lt', ''))}".strip()
    elif typ in ("int_parsing", "int_type", "int_from_float"):
        msg = "要填整数"
    elif typ in ("float_parsing", "float_type"):
        msg = "要填数字"
    elif typ in ("bool_parsing", "bool_type"):
        msg = "要是开关值（true/false）"
    elif typ == "string_type":
        msg = "要是文本"
    elif typ == "missing":
        msg = "不能为空"
    elif typ.startswith("string_too_long") or typ.startswith("too_long"):
        msg = f"太长了（最多 {ctx.get('max_length', '')} 个字）".strip()
    return msg or "取值不合法"


def friendly_error(exc, labels: Optional[Mapping[str, str]] = None, fallback: str = "参数不合法") -> str:
    """GenerationError → 「合并窗口：不能大于 120」这样的一句话。"""
    item = _first_error(exc)
    if item is None:
        text = str(exc or "").strip()
        # 不是 pydantic 的错（直接 raise ValueError 之类）：原话比英文堆栈更有用
        return text.splitlines()[0] if text else fallback
    labels = labels or {}
    name = _field_name(item.get("loc") or (), labels)
    msg = _message(item, labels)
    # 我们自己的校验器文案常常已经带了字段名（"静默时段格式应为 …"），别再说两遍
    if not name or msg.startswith(name):
        return msg
    return f"{name}：{msg}"
