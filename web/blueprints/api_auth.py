from flask import Blueprint, jsonify, request, session
from pydantic import ValidationError

from web.auth import (
    LOGIN_LOCK_SECONDS,
    MAX_LOGIN_FAILURES,
    RESET_HINT,
    SESSION_KEY,
    check_password,
    clear_login_failures,
    is_authenticated,
    is_login_required,
    login_guard_state,
    login_required,
    note_login_failure,
)
from web.config_io import atomic_write, read_raw, with_config_lock
from web.config_schemas import ChangePasswordPayload, LoginPayload

api_auth_bp = Blueprint("api_auth", __name__)

_LOCK_MINUTES = max(1, int(round(LOGIN_LOCK_SECONDS / 60.0)))


def _locked_payload(seconds: int) -> dict:
    return {
        "error": f"密码连续输错 {MAX_LOGIN_FAILURES} 次，已锁定 {_LOCK_MINUTES} 分钟，请稍后再试",
        "locked": True,
        "retry_after": max(1, int(seconds)),
        "reset_hint": RESET_HINT,
    }


@api_auth_bp.route("/api/auth/state", methods=["GET"])
def state():
    guard = login_guard_state(request.remote_addr or "")
    return jsonify({
        "login_required": is_login_required(),
        "authenticated": is_authenticated(),
        # 登录页据此显示「还能试几次 / 还要等多久」，不用等用户先输错一次才知道被锁
        "locked_seconds": int(guard.get("locked_seconds") or 0),
        "failures_left": int(guard.get("failures_left") or 0),
        "max_failures": MAX_LOGIN_FAILURES,
        "lock_minutes": _LOCK_MINUTES,
    })


@api_auth_bp.route("/api/auth/login", methods=["POST"])
def login():
    remote = request.remote_addr or ""
    guard = login_guard_state(remote)
    if guard.get("locked_seconds"):
        # 锁定期间连密码都不校验：否则「猜中一次就解锁」等于没有锁定
        return jsonify(_locked_payload(guard["locked_seconds"])), 429

    try:
        payload = LoginPayload.model_validate(request.get_json(silent=True) or {})
    except ValidationError as e:
        return jsonify({"error": "请求格式错误", "details": e.errors()}), 400

    if not check_password(payload.password):
        after = note_login_failure(remote)
        if after.get("locked_seconds"):
            return jsonify(_locked_payload(after["locked_seconds"])), 429
        left = int(after.get("failures_left") or 0)
        return jsonify({
            "error": f"密码错误（再错 {left} 次将锁定 {_LOCK_MINUTES} 分钟）" if left else "密码错误",
            "failures_left": left,
            # 只剩最后一次机会时顺带把找回方式说出来，免得锁了才找
            "reset_hint": RESET_HINT if left <= 1 else "",
        }), 401

    clear_login_failures(remote)
    session[SESSION_KEY] = True
    session.permanent = True
    return jsonify({"ok": True})


@api_auth_bp.route("/api/auth/logout", methods=["POST"])
@login_required
def logout():
    session.pop(SESSION_KEY, None)
    return jsonify({"ok": True})


@api_auth_bp.route("/api/auth/change-password", methods=["POST"])
@login_required
@with_config_lock
def change_password():
    remote = request.remote_addr or ""
    # 改密这条口子必须吃同一套失败锁定：锁定只挂在 /api/auth/login 上时，
    # 拿着一个已经登录的会话就能对「当前密码」无限次试错（改密接口没有次数限制），
    # 猜中之后直接把密码改成自己的 —— 等于给爆破开了第二条不用排队的通道。
    # 已锁定时和登录接口一样：连密码都不校验，直接回锁定剩余时间。
    if is_login_required():
        guard = login_guard_state(remote)
        if guard.get("locked_seconds"):
            return jsonify(_locked_payload(guard["locked_seconds"])), 429

    try:
        payload = ChangePasswordPayload.model_validate(request.get_json(silent=True) or {})
    except ValidationError as e:
        return jsonify({"error": "请求格式错误", "details": e.errors()}), 400

    if not check_password(payload.current_password):
        after = note_login_failure(remote)
        if after.get("locked_seconds"):
            return jsonify(_locked_payload(after["locked_seconds"])), 429
        left = int(after.get("failures_left") or 0)
        return jsonify({
            "error": f"当前密码错误（再错 {left} 次将锁定 {_LOCK_MINUTES} 分钟）" if left else "当前密码错误",
            "failures_left": left,
            # 只剩最后一次机会时顺带把找回方式说出来，免得锁了才找
            "reset_hint": RESET_HINT if left <= 1 else "",
        }), 401

    raw = read_raw()
    web = dict(raw.get("web") or {})
    web["password"] = payload.new_password
    raw["web"] = web
    # 写盘失败（只读挂载、磁盘满、文件被占用）要明确告诉用户，而不是扔一个 500 空响应
    try:
        atomic_write(raw)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"保存失败：{e}"}), 500

    # 密码已经换掉了，之前攒下的登录失败计数没有意义：不清掉的话，用户连错几次后
    # 即便用新密码登录也会被锁 15 分钟，还得再去命令行找回。
    clear_login_failures()

    # 改密码后清除当前 session 强制重新登录（除非新密码为空表示关闭登录）
    if payload.new_password:
        session.pop(SESSION_KEY, None)
        return jsonify({"ok": True, "message": "密码已更新，请重新登录", "require_relogin": True})
    return jsonify({"ok": True, "message": "已关闭 Web 登录", "require_relogin": False})
