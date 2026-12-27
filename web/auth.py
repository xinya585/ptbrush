"""
登录鉴权：login_required 装饰器 + 当前登录状态判定 + 失败锁定。

策略：
- [web].password 为空 → 所有人都视为已登录（保持对老用户透明）
- [web].password 非空 → session 必须存在 SESSION_KEY 才视为登录
- 同一来源连续输错 MAX_LOGIN_FAILURES 次 → 锁 LOGIN_LOCK_SECONDS 秒；
  锁定期间即使密码正确也一律拒绝（否则暴力猜密码可以靠「猜中一次」翻盘）。
  计数与锁定只在内存里：重启进程即解除，代价是攻击者若能重启容器就已经有了更高权限。
- 忘记密码（或怀疑被人试锁了）：`python main.py --reset-password`
  （Docker：`docker exec ptbrush python main.py --reset-password`）清空登录密码并解除锁定，
  进入界面后到「设置 → 安全」重新设置。
"""
import threading
import time
from functools import wraps
from typing import Callable, Dict, Tuple

from flask import jsonify, session

from config.config import PTBrushConfig

SESSION_KEY = "ptbrush_authed"

# 连续失败多少次锁定、锁多久
MAX_LOGIN_FAILURES = 5
LOGIN_LOCK_SECONDS = 15 * 60

# 锁定 / 失败计数：只在进程内存里，按来源地址分开算
_GUARD_LOCK = threading.Lock()
_GUARD: Dict[str, Dict[str, float]] = {}

RESET_HINT = (
    "忘记密码：在运行 PTBrush 的机器上执行 python main.py --reset-password"
    "（Docker：docker exec ptbrush python main.py --reset-password），"
    "会清空登录密码并解除锁定；进入界面后到「设置 → 安全」重新设置密码。"
)


def is_login_required() -> bool:
    cfg = PTBrushConfig()
    return bool(cfg.web and cfg.web.password)


def is_authenticated() -> bool:
    if not is_login_required():
        return True
    return bool(session.get(SESSION_KEY))


def check_password(password: str) -> bool:
    cfg = PTBrushConfig()
    if not (cfg.web and cfg.web.password):
        return True
    return password == cfg.web.password


# --------------------------------------------------------------- 失败锁定
def _key_of(remote: str) -> str:
    return str(remote or "local")


def login_guard_state(remote: str = "") -> Dict[str, int]:
    """该来源当前还能试几次、还要等多久：{locked_seconds, failures_left}。

    注意：没锁定的时候**不能**把计数清掉——登录页一进来就会读这个接口，
    清了等于每次请求都把前面的失败次数抹平，5 次锁定永远攒不到。
    """
    key = _key_of(remote)
    now = time.time()
    with _GUARD_LOCK:
        row = _GUARD.get(key)
        if not row:
            return {"locked_seconds": 0, "failures_left": MAX_LOGIN_FAILURES}
        until = float(row.get("until") or 0)
        if until > now:
            return {"locked_seconds": int(until - now) + 1, "failures_left": 0}
        if until:
            # 上一轮锁定刚到期：计数重新起算
            row["count"] = 0
            row["first"] = now
            row["until"] = 0
        if now - float(row.get("first") or now) > LOGIN_LOCK_SECONDS:
            # 失败是散着来的（隔了超过一个锁定周期才又错）：不算连续，重新起算
            row["count"] = 0
            row["first"] = now
        left = MAX_LOGIN_FAILURES - int(row.get("count") or 0)
        return {"locked_seconds": 0, "failures_left": max(0, left)}


def note_login_failure(remote: str = "") -> Dict[str, int]:
    """记一次密码错误，返回记完后的状态（可能已经进入锁定）。"""
    key = _key_of(remote)
    now = time.time()
    with _GUARD_LOCK:
        row = _GUARD.get(key)
        if not row:
            row = {"count": 0, "first": now, "until": 0}
            _GUARD[key] = row
        until = float(row.get("until") or 0)
        if until > now:
            # 锁定中又被拒一次：不累加，直接回剩余时间
            return {"locked_seconds": int(until - now) + 1, "failures_left": 0}
        if until:
            # 上一轮锁定刚到期又错了一次：从 1 重新起算
            row["count"] = 0
            row["until"] = 0
        if now - float(row.get("first") or now) > LOGIN_LOCK_SECONDS:
            # 失败是散着来的（隔了超过一个锁定周期才又错）：不算连续，重新起算
            row["count"] = 0
            row["first"] = now
        row["count"] = int(row.get("count") or 0) + 1
        if row["count"] >= MAX_LOGIN_FAILURES:
            row["until"] = now + LOGIN_LOCK_SECONDS
            return {"locked_seconds": LOGIN_LOCK_SECONDS, "failures_left": 0}
        return {
            "locked_seconds": 0,
            "failures_left": MAX_LOGIN_FAILURES - int(row["count"]),
        }


def clear_login_failures(remote: str = "") -> None:
    """登录成功 / 重置密码后清计数；不传来源就全清。"""
    with _GUARD_LOCK:
        if remote:
            _GUARD.pop(_key_of(remote), None)
        else:
            _GUARD.clear()


# --------------------------------------------------------------- 找回密码
def reset_web_password() -> Tuple[bool, str]:
    """清空 [web].password（关闭登录）并解除全部锁定，给 --reset-password 用。"""
    try:
        from web.config_io import atomic_write, read_raw
    except Exception as e:  # noqa: BLE001
        return False, f"加载配置读写模块失败：{e}"
    try:
        raw = read_raw()
    except Exception as e:  # noqa: BLE001
        return False, f"读取配置文件失败：{e}"
    web = dict(raw.get("web") or {})
    had = bool(str(web.get("password") or "").strip())
    web.pop("password", None)
    raw["web"] = web
    try:
        atomic_write(raw)
    except Exception as e:  # noqa: BLE001
        return False, f"写入配置文件失败：{e}"
    clear_login_failures()
    if had:
        return True, (
            "已清空 Web 登录密码并解除失败锁定。\n"
            "现在直接刷新页面即可进入，请在「设置 → 安全」里重新设置密码。"
        )
    return True, "当前本来就没有设置登录密码（登录已关闭），已解除失败锁定。"


def login_required(view: Callable) -> Callable:
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not is_authenticated():
            return jsonify({"error": "未登录"}), 401
        return view(*args, **kwargs)

    return wrapped
