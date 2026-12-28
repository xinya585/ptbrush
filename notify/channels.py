"""各通知渠道的发送实现。

设计约束（沿用 MoviePilot 的思路，但只保留用得上的部分）：

1. 一个渠道 = 一个纯函数，输入是「渠道参数 + 已渲染好的消息」，输出是 (是否成功, 说明)。
   不在这里读配置、不在这里做重试与去重——那些统一在 core 里做，sender 越笨越不容易出 bug。
2. 参数缺什么由 NOTIFY_CHANNEL_META 的 required 声明，这里先做一次兜底校验，
   免得带着空 token 去请求平台、拿到一段看不懂的错误。
3. 所有请求都走 requests、统一超时；配置了全局代理就跟着走（站点能走代理，通知也应该能）。
"""

import base64
import hashlib
import hmac
import threading
import time
import urllib.parse
from typing import Dict, List, Optional, Tuple

import requests
from loguru import logger

from config.config import NOTIFY_CHANNEL_TYPES

TIMEOUT = 10


def _check_required(kind: str, params: Dict[str, str]) -> Optional[str]:
    """按元数据检查必填参数，返回缺失项描述（None 表示齐全）。"""
    meta = NOTIFY_CHANNEL_TYPES.get(kind) or {}
    missing = []
    for field in meta.get("fields") or []:
        if field.get("required") and not str(params.get(field["key"]) or "").strip():
            missing.append(field.get("label") or field["key"])
    return "缺少参数：" + "、".join(missing) if missing else None


def _post(url: str, proxies=None, **kwargs) -> requests.Response:
    kwargs.setdefault("timeout", TIMEOUT)
    return requests.post(url, proxies=proxies or None, **kwargs)


def _short(text: str, limit: int = 220) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def _as_int(value, default=None):
    """平台偶尔把错误码写成字符串，这里统一转，转不动就当没有。"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _http_ok(resp: requests.Response, ok_codes=(200,), expect_json=True, code_ok=(0, 200)) -> Tuple[bool, str]:
    """统一的响应判定：HTTP 码 + 平台上常见的 errcode/ok 字段。"""
    if resp.status_code not in ok_codes:
        return False, f"HTTP {resp.status_code}：{_short(resp.text)}"
    if not expect_json:
        return True, "已发送"
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return True, "已发送"
    if not isinstance(data, dict):
        return True, "已发送"
    # 企业微信：errcode=0 成功
    if "errcode" in data and str(data.get("errcode")) not in ("0", "None"):
        if _as_int(data.get("errcode")) != 0:
            return False, f"平台返回 {data.get('errcode')}：{data.get('errmsg') or ''}"
    # 飞书：code=0 成功（新版）；老版是 StatusCode=0
    for key in ("code", "StatusCode"):
        if key in data:
            value = _as_int(data.get(key))
            # 解析不出来的码不当作成功：宁可让人在「发送记录」里看到原文，也不要假报成功
            if value is None or value not in code_ok:
                return False, f"平台返回 {data.get(key)}：{data.get('msg') or data.get('StatusMessage') or ''}"
    if "code" not in data and data.get("ok") is False:
        return False, _short(str(data))
    return True, "已发送"


# ---------------------------------------------------------------- 各渠道实现
def _send_telegram(params, msg, proxies) -> Tuple[bool, str]:
    token = str(params.get("bot_token") or "").strip()
    chat_id = str(params.get("chat_id") or "").strip()
    api = (str(params.get("api_url") or "").strip() or "https://api.telegram.org").rstrip("/")
    payload = {
        "chat_id": chat_id,
        "text": msg.telegram_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    topic = str(params.get("topic_id") or "").strip()
    if topic:
        try:
            payload["message_thread_id"] = int(topic)
        except ValueError:
            pass
    resp = _post(f"{api}/bot{token}/sendMessage", proxies=proxies, json=payload)
    return _http_ok(resp)


def _send_wechat(params, msg, proxies) -> Tuple[bool, str]:
    url = str(params.get("webhook") or "").strip()
    # 群机器人 markdown 正文上限 4096 字节，超了整个请求会被平台直接拒掉（errcode 40058），
    # 日报这种长消息尤其容易踩到——以前截断发出去，后半段内容就没了；现在按行拆成几条。
    parts = _split_markdown(msg.markdown, 3900)
    for idx, part in enumerate(parts, 1):
        resp = _post(url, proxies=proxies, json={"msgtype": "markdown", "markdown": {"content": part}})
        ok, detail = _http_ok(resp)
        if not ok:
            if idx > 1:
                # 前面的段已经真的发出去了。这里再报 False，上层会重试整条消息（3 次）
                # 外加两轮补发，用户会收到同一份日报好几遍。按「已发送」收口，把哪一段
                # 没发出去写进说明，页面的发送记录里能看到。
                return True, (
                    f"前 {idx - 1}/{len(parts)} 段已发出，第 {idx} 段发送失败（为避免重复不再补发）：{detail}"
                )
            return False, (f"第 {idx}/{len(parts)} 段：{detail}" if len(parts) > 1 else detail)
    return True, _join_note(parts)


# 企业微信应用消息：access_token 有效期 7200s、有调用频次限制，
# 所以按「api + corpid + secret」缓存，快过期才重新取；42001/40014 表示 token 失效，重取一次再发。
_WECOM_TOKENS: Dict[str, Tuple[str, float]] = {}
_WECOM_LOCK = threading.Lock()
WECOM_API = "https://qyapi.weixin.qq.com"


# 分段被截断时加在最后一段末尾的提示。`_join_note` 靠这个后缀判断「是否真的丢了内容」，
# 所以两处必须共用同一个常量，不能各写一份字符串。
TRUNCATE_NOTE = "\n…（内容过长，后面的未发送）"


def _bytes_cut(text: str, limit: int = 2048) -> str:
    """企业微信 markdown/text 正文上限 2048 字节，按字节截断（中文 3 字节，不能按字符数算）。"""
    raw = str(text or "").encode("utf-8")
    if len(raw) <= limit:
        return str(text or "")
    # 留出省略号和一点余量，保证截断后仍然在上限内
    return raw[: max(0, limit - 40)].decode("utf-8", "ignore") + "…"


def _split_markdown(text: str, limit: int = 2000, max_parts: int = 4) -> List[str]:
    """按行把正文拆成若干段，每段不超过 limit 字节（企业微信按字节算，中文 3 字节）。

    企业微信应用消息的 markdown 上限是 2048 字节、群机器人是 4096 字节，超了整个请求
    会被平台拒掉。以前是硬截断：合并了十几条删种、或者字段多一些的每日汇总，后半段
    连同一整行时间都会被切掉，用户以为看到的就是全部。改成拆成多条发，条数封顶
    max_parts 段，真超了才在最后一段末尾标一句「后面的未发送」。
    """
    text = str(text or "")
    if len(text.encode("utf-8")) <= limit:
        return [text]
    parts: List[str] = []
    buf: List[str] = []
    size = 0
    for line in text.splitlines():
        if len(line.encode("utf-8")) > limit:
            line = _bytes_cut(line, limit)
        need = len(line.encode("utf-8")) + (1 if buf else 0)
        if buf and size + need > limit:
            parts.append("\n".join(buf))
            buf = []
            size = 0
            need = len(line.encode("utf-8"))
        buf.append(line)
        size += need
    if buf:
        parts.append("\n".join(buf))
    if len(parts) > max_parts:
        parts = parts[:max_parts]
        parts[-1] += TRUNCATE_NOTE
    return parts


def _join_note(parts: List[str], ok_note: str = "已发送") -> str:
    """分段发送时把「分了几条」写进结果，页面的发送记录能看出来。

    真被 max_parts 截断时也得说清楚：只写「已分 4 条发送」会让发送记录看起来
    「全都发出去了」，而实际上后面的内容没发出——正文末尾那行提示在记录里看不到
    （记录只存 detail 与字段摘要）。
    """
    if len(parts) <= 1:
        return ok_note
    tail = "，后面的内容未发送" if parts and parts[-1].endswith(TRUNCATE_NOTE) else ""
    return f"内容较长，已分 {len(parts)} 条发送{tail}"


def _wecom_token(corpid: str, secret: str, api: str, proxies) -> Tuple[str, str]:
    """取 access_token，返回 (token, 错误说明)。拿不到时 token 为空。"""
    key = f"{api}|{corpid}|{secret}"
    now = time.time()
    with _WECOM_LOCK:
        hit = _WECOM_TOKENS.get(key)
        if hit and hit[1] - now > 120:
            return hit[0], ""
    try:
        resp = requests.get(
            f"{api}/cgi-bin/gettoken",
            params={"corpid": corpid, "corpsecret": secret},
            proxies=proxies or None,
            timeout=TIMEOUT,
        )
    except requests.exceptions.Timeout:
        return "", f"获取 access_token 超时（{TIMEOUT}s）"
    except requests.exceptions.RequestException as e:
        return "", _short(f"获取 access_token 网络错误：{e}")
    ok, detail = _http_ok(resp)
    if not ok:
        return "", f"获取 access_token 失败：{detail}"
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return "", "获取 access_token 失败：返回不是 JSON"
    token = str(data.get("access_token") or "")
    if not token:
        return "", "获取 access_token 失败：返回里没有 access_token"
    try:
        expires = int(data.get("expires_in") or 7200)
    except (TypeError, ValueError):
        expires = 7200
    with _WECOM_LOCK:
        _WECOM_TOKENS[key] = (token, now + expires)
    return token, ""


def _wecom_invalid_receivers(resp) -> str:
    """企业微信 message/send 的「有人没收到」会放在 invaliduser/invalidparty/invalidtag 里。

    关键点：这时 errcode 仍然是 0、errmsg 仍然是 ok。以前只看 errcode，于是
    AgentId 对、Secret 对、只是接收人写成了不存在的成员（或 @all 被管理员禁掉）时，
    界面报「已发送」，实际一条都没送到——人去手机上看不到消息，只能怀疑是不是没触发。
    """
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(data, dict):
        return ""
    bad = []
    for key, label in (("invaliduser", "成员"), ("invalidparty", "部门"), ("invalidtag", "标签")):
        value = str(data.get(key) or "").strip()
        if value:
            bad.append("%s %s" % (label, value.replace("|", "、")))
    return "；".join(bad)


def _send_wecom_app(params, msg, proxies) -> Tuple[bool, str]:
    """企业微信「自建应用」消息：corpid + secret 换 access_token，再 message/send 推给成员。"""
    corpid = str(params.get("corpid") or "").strip()
    secret = str(params.get("secret") or "").strip()
    agent_raw = str(params.get("agentid") or "").strip()
    try:
        agentid = int(agent_raw)
    except ValueError:
        return False, "AgentId 需要是纯数字"
    touser = str(params.get("touser") or "").strip() or "@all"
    api = (str(params.get("api_url") or "").strip() or WECOM_API).rstrip("/")

    # 应用消息的 markdown 上限是 2048 字节：超了不是拒收，而是被我们截掉——合并十几条
    # 删种的通知正好会踩到，后半段和整行时间一起消失。按行拆成几条发（最多 4 条）。
    parts = _split_markdown(msg.markdown, 2000)
    token, err = _wecom_token(corpid, secret, api, proxies)
    if not token:
        return False, err
    refreshed = False
    bad_receivers: List[str] = []
    for idx, part in enumerate(parts, 1):
        body = {
            "touser": touser,
            "msgtype": "markdown",
            "agentid": agentid,
            "markdown": {"content": part},
        }
        resp = _post(f"{api}/cgi-bin/message/send", proxies=proxies, params={"access_token": token}, json=body)
        ok, detail = _http_ok(resp)
        # 42001 token 过期 / 40014 非法 token：清缓存重取一次（平台侧提前失效很常见）
        if not ok and not refreshed and ("42001" in detail or "40014" in detail):
            refreshed = True
            with _WECOM_LOCK:
                _WECOM_TOKENS.pop(f"{api}|{corpid}|{secret}", None)
            token, err = _wecom_token(corpid, secret, api, proxies)
            if not token:
                return False, err
            resp = _post(f"{api}/cgi-bin/message/send", proxies=proxies,
                         params={"access_token": token}, json=body)
            ok, detail = _http_ok(resp)
        if not ok:
            if idx > 1:
                # 同上：前几段已经发出去了，报 False 只会让上层整条重试 + 补发，
                # 剩下的人收到重复内容。
                return True, (
                    f"前 {idx - 1}/{len(parts)} 段已发出，第 {idx} 段发送失败（为避免重复不再补发）：{detail}"
                )
            return False, (f"第 {idx}/{len(parts)} 段：{detail}" if len(parts) > 1 else detail)
        bad = _wecom_invalid_receivers(resp)
        if bad and bad not in bad_receivers:
            bad_receivers.append(bad)
    if bad_receivers:
        # 平台已经接受了请求（errcode=0），消息投给了有效接收人，只是这里列出的成员/部门/标签
        # 无效。以前返回 False，上层按「没发出去」重试整条再补发两轮，等于给收到的人重复轰炸；
        # 发送记录里也一直是 ✗，看不出「其实大部分送到了」。
        return True, _join_note(parts) + "；但这些接收人不存在或已停用：" + "；".join(bad_receivers)
    return True, _join_note(parts)


def _send_feishu(params, msg, proxies) -> Tuple[bool, str]:
    url = str(params.get("webhook") or "").strip()
    secret = str(params.get("secret") or "").strip()
    body: Dict[str, object] = {
        # 飞书自定义机器人只认纯文本 / 富文本卡片；纯文本最稳，链接与换行都能保留
        "msg_type": "text",
        "content": {"text": msg.text},
    }
    if secret:
        ts = str(int(time.time()))
        string_to_sign = f"{ts}\n{secret}".encode("utf-8")
        sign = base64.b64encode(
            hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        body["timestamp"] = ts
        body["sign"] = sign
    resp = _post(url, proxies=proxies, json=body)
    return _http_ok(resp)


_SENDERS = {
    "telegram": _send_telegram,
    "wechat": _send_wechat,
    "wecom_app": _send_wecom_app,
    "feishu": _send_feishu,
}


def send(kind: str, params: Dict[str, str], msg, proxies=None) -> Tuple[bool, str]:
    """把一条消息发到一个渠道。任何异常都收敛成 (False, 原因)，绝不往上抛。"""
    sender = _SENDERS.get(kind)
    if sender is None:
        return False, f"不支持的渠道类型：{kind}"
    missing = _check_required(kind, params or {})
    if missing:
        return False, missing
    try:
        ok, detail = sender(params or {}, msg, proxies)
        if not ok:
            logger.warning(f"通知发送失败（{kind}）：{detail}")
        return ok, detail
    except requests.exceptions.Timeout:
        return False, f"请求超时（{TIMEOUT}s）"
    except requests.exceptions.RequestException as e:
        return False, _short(f"网络错误：{e}")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"通知发送异常（{kind}）")
        return False, _short(f"{type(e).__name__}: {e}")


def proxy_map(proxy_cfg) -> Optional[dict]:
    """全局代理转成 requests 的 proxies 参数；没开代理返回 None。"""
    try:
        if proxy_cfg is None or not getattr(proxy_cfg, "enabled", False):
            return None
        host = (getattr(proxy_cfg, "host", "") or "").strip()
        port = int(getattr(proxy_cfg, "port", 0) or 0)
        if not host or not port:
            return None
        scheme = (getattr(proxy_cfg, "type", "") or "http").strip().lower()
        user = (getattr(proxy_cfg, "username", "") or "").strip()
        pwd = (getattr(proxy_cfg, "password", "") or "").strip()
        auth = ""
        if user:
            auth = urllib.parse.quote(user, safe="")
            if pwd:
                auth += ":" + urllib.parse.quote(pwd, safe="")
            auth += "@"
        url = f"{scheme}://{auth}{host}:{port}"
        return {"http": url, "https": url}
    except Exception:  # noqa: BLE001
        return None
