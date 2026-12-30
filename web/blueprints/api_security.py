"""系统设置：全局代理 + CookieCloud 凭据 + Web 访问密码。

页面 `/security` 对应的接口：

  GET    /api/security                      初始数据（全局代理、CookieCloud、Web 登录状态）
  PUT    /api/security/cookiecloud          只改 [cookiecloud] 段，不碰 brush / sites / downloaders
  DELETE /api/security/cookiecloud          整段清除 [cookiecloud]（服务器 / UUID / 密码）
  PUT    /api/security/proxy                只改 [proxy] 段
  DELETE /api/security/proxy                整段清除 [proxy]（关闭全局代理并清空地址端口账号）
  POST   /api/security/proxy/test           用当前填写的代理发一次测试请求
"""
import time

import requests
from flask import Blueprint, jsonify, request

from config.config import COOKIECLOUD_TRIGGERS, PTBrushConfig, build_proxy_url, validate_config_dict
from ptsite.cookiecloud_sync import read_state
from web.auth import is_login_required, login_required
from web.boolflag import truthy
from web.config_io import atomic_write, read_raw, with_config_lock
from web.config_serializer import MASKED_SENTINEL
from web.runtime import reschedule_cookiecloud

api_security_bp = Blueprint("api_security", __name__)

PROXY_TYPES = ("http", "https", "socks5", "socks5h")
PROXY_TEST_URL = "https://www.cloudflare.com/cdn-cgi/trace"


def _serialize_proxy(raw: dict) -> dict:
    p = raw or {}
    return {
        "enabled": bool(p.get("enabled", False)),
        "type": p.get("type", "http") or "http",
        "host": p.get("host", "") or "",
        "port": int(p.get("port", 0) or 0),
        "username": p.get("username", "") or "",
        # 同站点凭据一致：本机自用，密码明文回显方便核对和修改
        "password": p.get("password", "") or "",
    }


def _validated_proxy(body: dict) -> dict:
    # 请求体里传的是 "false" 时 bool("false") 是 True：会把系统代理「关」存成「开」，
    # 下一轮抓种/加种/校验全走代理（地址没填时还会误报「请填写代理地址」）。
    enabled = truthy(body.get("enabled"), False)
    proxy_type = (body.get("type") or "http").strip().lower()
    host = (body.get("host") or "").strip()
    try:
        port = int(body.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""

    if proxy_type not in PROXY_TYPES:
        raise ValueError("代理类型只支持 HTTP / HTTPS / SOCKS5 / SOCKS5(远程DNS)")
    if enabled or host or port:
        if not host:
            raise ValueError("请填写代理地址")
        if not (0 < port <= 65535):
            raise ValueError("代理端口必须是 1-65535")
    return {
        "enabled": enabled,
        "type": proxy_type,
        "host": host,
        "port": port,
        "username": username,
        "password": password,
    }


def _serialize_cookiecloud(raw: dict) -> dict:
    cc = raw or {}
    saved = cc.get("password", "") or ""
    triggers = cc.get("sync_triggers")
    if not isinstance(triggers, list):
        triggers = ["changed", "failed"]
    try:
        interval = int(cc.get("sync_interval") or 60)
    except (TypeError, ValueError):
        interval = 60
    return {
        "server": cc.get("server", "") or "",
        "uuid": cc.get("uuid", "") or "",
        # 密码不回填任何内容：前端初始应为空，是否已保存只通过 has_password 表示。
        # 需要保留旧密码时，前端显式回传 *** 哨兵；空字符串表示用户确实要清空。
        "password": "",
        "has_password": bool(saved),
        "auto_sync": bool(cc.get("auto_sync", False)),
        "sync_interval": max(5, min(1440, interval)),
        "sync_triggers": [t for t in triggers if t in COOKIECLOUD_TRIGGERS] or ["changed", "failed"],
    }


def _normalize_auto(body: dict, old: dict) -> tuple:
    """校验自动同步三项：开关 / 间隔 / 触发条件；请求里没带的沿用旧值。"""
    auto_sync = bool(body["auto_sync"]) if "auto_sync" in body else bool(old.get("auto_sync", False))
    raw_interval = body["sync_interval"] if "sync_interval" in body else old.get("sync_interval", 60)
    try:
        interval = int(raw_interval)
    except (TypeError, ValueError):
        raise ValueError("同步间隔必须是数字（分钟）")
    if not 5 <= interval <= 1440:
        raise ValueError("同步间隔需在 5 - 1440 分钟之间")

    raw_triggers = body["sync_triggers"] if "sync_triggers" in body else old.get("sync_triggers", [])
    if isinstance(raw_triggers, str):
        raw_triggers = [raw_triggers]
    triggers = []
    for item in raw_triggers or []:
        item = str(item).strip()
        if item in COOKIECLOUD_TRIGGERS and item not in triggers:
            triggers.append(item)
    if not triggers:
        raise ValueError("请至少勾选一个自动触发条件")
    return auto_sync, interval, triggers


@api_security_bp.route("/api/security", methods=["GET"])
@login_required
def get_security():
    try:
        PTBrushConfig()  # 能读通就说明 toml 本身没问题
    except Exception as e:
        return jsonify({"error": f"读取配置失败：{e}"}), 500
    raw = read_raw()
    return jsonify({
        # 以 toml 原文为准，避免 mask 逻辑把 password 变成 *** 之后看不出到底有没有设置
        "proxy": _serialize_proxy(raw.get("proxy") or {}),
        "cookiecloud": _serialize_cookiecloud(raw.get("cookiecloud") or {}),
        # 自动同步的上次检查 / 上次同步结果（data/cookiecloud_state.json）
        "cookiecloud_sync": read_state(),
        "web": {"login_required": is_login_required()},
    })


@api_security_bp.route("/api/security/proxy", methods=["PUT"])
@login_required
@with_config_lock
def update_proxy():
    body = request.get_json(silent=True) or {}
    old = read_raw().get("proxy") or {}
    if (body.get("password") or "") == MASKED_SENTINEL:
        body["password"] = old.get("password", "") or ""
    try:
        proxy = _validated_proxy(body)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    raw = read_raw()
    raw["proxy"] = proxy
    try:
        validate_config_dict(raw)
    except Exception as e:
        return jsonify({"error": f"配置校验失败：{e}"}), 400
    try:
        atomic_write(raw)
    except Exception as e:
        return jsonify({"error": f"保存失败：{e}"}), 500
    return jsonify({
        "ok": True,
        "message": "代理配置已保存，打开站点开关后立即生效",
        "proxy": _serialize_proxy(proxy),
    })


@api_security_bp.route("/api/security/proxy", methods=["DELETE"])
@login_required
@with_config_lock
def clear_proxy():
    """整段删除 [proxy]：关闭全局代理并清空地址/端口/账号密码。

    只动 [proxy] 段，站点上的「使用代理」开关保留；没有代理配置时这些站点自动直连。
    """
    raw = read_raw()
    removed = raw.pop("proxy", None) is not None
    try:
        validate_config_dict(raw)
    except Exception as e:
        return jsonify({"error": f"配置校验失败：{e}"}), 400
    try:
        atomic_write(raw)
    except Exception as e:
        return jsonify({"error": f"保存失败：{e}"}), 500
    return jsonify({
        "ok": True,
        "removed": removed,
        "message": "代理配置已清除，全局代理已关闭（站点上的代理开关保留）",
        "proxy": _serialize_proxy({}),
    })


@api_security_bp.route("/api/security/proxy/test", methods=["POST"])
@login_required
def test_proxy():
    body = request.get_json(silent=True) or {}
    old = read_raw().get("proxy") or {}
    if (body.get("password") or "") == MASKED_SENTINEL:
        body["password"] = old.get("password", "") or ""
    try:
        proxy = _validated_proxy(body)
    except ValueError as e:
        return jsonify({"ok": False, "message": str(e)}), 200
    if not proxy.get("enabled"):
        return jsonify({"ok": False, "message": "全局代理未启用"}), 200
    proxy_url = build_proxy_url(proxy)
    if not proxy_url:
        return jsonify({"ok": False, "message": "代理地址或端口不完整"}), 200

    started = time.time()
    try:
        resp = requests.get(
            PROXY_TEST_URL,
            proxies={"http": proxy_url, "https": proxy_url},
            timeout=(6, 12),
            verify=False,
        )
        cost = int((time.time() - started) * 1000)
        if resp.status_code >= 400:
            return jsonify({"ok": False, "message": f"代理返回 HTTP {resp.status_code}"}), 200
        ip = ""
        for line in (resp.text or "").splitlines():
            if line.startswith("ip="):
                ip = line[3:].strip()
                break
        return jsonify({
            "ok": True,
            "message": f"代理可用，延迟 {cost} ms" + (f"，出口 IP {ip}" if ip else ""),
            "latency": cost,
            "ip": ip,
        }), 200
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "message": f"代理连接失败：{e}"}), 200


@api_security_bp.route("/api/security/cookiecloud", methods=["PUT"])
@login_required
@with_config_lock
def update_cookiecloud():
    body = request.get_json(silent=True) or {}
    raw = read_raw()
    old = raw.get("cookiecloud") or {}

    # 请求里没带的键沿用旧值。这条接口也用于「只改同步间隔」「只勾触发条件」这类局部提交，
    # 以前无条件从 body 取 server/uuid/password，没带的就成了空串 → 服务器地址和 UUID 被一起
    # 抹掉，自动同步此后每轮只报「还没填 UUID」，站点 cookie 再也不会自动更新。
    # str(x) 对 None 会得到 "None"：前端把输入框清成 null 时，会把 "None" 当服务器地址/UUID
    # 写进配置，之后每轮自动同步都去请求 http://None，站点 cookie 再也更新不了。统一先 or "" 归一。
    server = str(body["server"] or "").strip() if "server" in body else str(old.get("server") or "").strip()
    uuid = str(body["uuid"] or "").strip() if "uuid" in body else str(old.get("uuid") or "").strip()
    # 密码不做 strip：凭据要按原样存回，前后空格也是密码的一部分（以前 strip 过，
    # 首尾带空格的 CookieCloud 密码会被静默改写，之后每轮解密都失败，却看不到谁改的）。
    # 代理密码、站点 cookie 都是原样存的，这里跟它们对齐。
    password = (str(body["password"] or "") if "password" in body else (old.get("password", "") or ""))

    if server and not server.startswith(("http://", "https://")):
        return jsonify({"error": "CookieCloud 地址必须以 http:// 或 https:// 开头"}), 400

    # 只有显式回传 *** 才表示“沿用旧密码”；空字符串是用户清空了输入框，应当真正清除。
    if password == MASKED_SENTINEL:
        password = old.get("password", "") or ""
    try:
        auto_sync, sync_interval, sync_triggers = _normalize_auto(body, old)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    raw["cookiecloud"] = {
        "server": server,
        "uuid": uuid,
        "password": password,
        "auto_sync": auto_sync,
        "sync_interval": sync_interval,
        "sync_triggers": sync_triggers,
    }

    try:
        validate_config_dict(raw)
    except Exception as e:
        return jsonify({"error": f"配置校验失败：{e}"}), 400

    try:
        atomic_write(raw)
    except Exception as e:
        return jsonify({"error": f"保存失败：{e}"}), 500

    # 间隔改了要让调度器立刻按新周期跑，不必重启容器
    rescheduled = reschedule_cookiecloud(sync_interval)
    message = "CookieCloud 配置已保存"
    if auto_sync:
        message += f"，自动同步已开启（每 {sync_interval} 分钟检查一次）"
    else:
        message += "，自动同步已关闭"
    return jsonify({
        "ok": True,
        "message": message,
        "rescheduled": rescheduled,
        "cookiecloud": _serialize_cookiecloud(raw["cookiecloud"]),
    })


@api_security_bp.route("/api/security/cookiecloud", methods=["DELETE"])
@login_required
@with_config_lock
def clear_cookiecloud():
    """整段删除 [cookiecloud]：服务器地址、UUID、密码一起清掉。

    已经同步进站点的 cookie 不受影响（那是各站点自己的配置）。
    """
    raw = read_raw()
    removed = raw.pop("cookiecloud", None) is not None
    try:
        validate_config_dict(raw)
    except Exception as e:
        return jsonify({"error": f"配置校验失败：{e}"}), 400
    try:
        atomic_write(raw)
    except Exception as e:
        return jsonify({"error": f"保存失败：{e}"}), 500
    return jsonify({
        "ok": True,
        "removed": removed,
        "message": "CookieCloud 凭据已清除（已同步到站点的 cookie 保留）",
        "cookiecloud": _serialize_cookiecloud({}),
    })

