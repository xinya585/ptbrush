#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""
站点运行数据的仓储层：账号快照、统计、图标三张表。

三张表全部按 domain（域名键）关联：
- 站点改名 → 数据都还在（键没变）
- 站点删了再建（同一个域名）→ 历史快照和图标直接复用

只做读写，不掺业务：
- SiteUserData   每次抓账号概览存一条快照，按 domain + 日期 + 时间唯一
- SiteStatistic  每站一行，累计成功/失败次数、本轮耗时、最后访问状态
- SiteIcon       favicon 的 base64 缓存，站点挂了也能正常显示图标
"""
import base64
import hashlib
import json
import re
import threading
from datetime import datetime
from typing import Any, Dict, Optional
from urllib.parse import quote

from loguru import logger

from db import SiteIcon, SiteStatistic, SiteUserData

_SIZE_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([KMGTPE])?i?B", re.I)
_UNIT = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4, "P": 1024 ** 5, "E": 1024 ** 6}


def parse_bytes(value: Any) -> int:
    """把 "99.051 TB" / "1024" / "" 这类值转成字节数，解析不了返回 0。"""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value).strip()
    if not text:
        return 0
    # 千分位逗号先去掉：站点偶尔给 "1,024.5 GB"，不处理会被正则从中间截成 "024.5 GB"，
    # 传上来的上传量直接少一位数
    text = text.replace(",", "").replace("，", "")
    match = _SIZE_RE.search(text)
    if match:
        try:
            return int(float(match.group(1)) * _UNIT.get((match.group(2) or "").upper(), 1))
        except (TypeError, ValueError):
            return 0
    # 没有单位时按「纯字节数」理解，但**不能把小数点当分隔符吃掉**：
    # 以前这里 re.sub(r"[^\d]","") 会把 "12.5" 变成 125（放大 10 倍），
    # 站点把流量写成不带单位的裸小数时，账号概览的上传/下载量就整数量级错。
    bare = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)", text)
    if bare:
        try:
            return max(0, int(float(bare.group(1))))
        except (TypeError, ValueError):
            return 0
    digits = re.sub(r"[^\d]", "", text)
    if "." in text and len(digits) > 1:
        # 带小数点又没走到上面的分支，说明原文是「多段数字 / 小数 + 怪字符」的混合写法
        # （"12.5x"、"1.5 万" 这类）。这里把非数字全删掉会把小数变成整数（"12.5"→"125"，
        # 放大 10 倍），流量口径错一个数量级比返回 0 危险得多：宁可当「没给数」。
        return 0
    return int(digits) if digits else 0


_SIZE_TEXT_RE = re.compile(r"^[0-9][0-9.,]*\s*[KMGTPE]?i?B$", re.I)


def size_text(value: Any) -> str:
    """把站点页面上的流量写法转成界面统一的二进制单位文本（只用于展示）。

    PT 站页面普遍写成 "99.312 TB"，而 NexusPHP 的 TB 本来就是 1024 进制：直接回显
    会和界面其它地方的 GiB/TiB 混着报（同一堆字节在两处标签不同，且按它填体积会差 10%）。
    这里只做展示归一，不动中转与落库的字节数（快照仍按 parse_bytes 精确入库，避免
    3 位小数重排带来的精度损失）；解析不出单位的（"--"、"不可用"、空）原样返回，
    不要吞成 0 —— 那会让「站点没给数」看起来像「流量为零」。
    """
    text = str(value or "").strip()
    if not text or not _SIZE_TEXT_RE.match(text):
        return text
    from ptsite.profile import human_bytes  # 延迟导入：profile 依赖本模块，避免循环导入

    return human_bytes(parse_bytes(text))


def _domain_of(site: Any, fallback: str = "") -> str:
    if isinstance(site, dict):
        return str(site.get("domain") or "") or fallback
    from config.config import first_rss_url, site_domain_of

    return (
        str(getattr(site, "domain", "") or "")
        or site_domain_of(
            getattr(site, "base_url", "") or first_rss_url(getattr(site, "options", None) or {})
        )
        or fallback
        or str(getattr(site, "name", "") or "")
    )


def save_snapshot(site: Any, result: Dict, domain: str = "") -> Optional[SiteUserData]:
    """把一次账号概览抓取结果落库（成功失败都记，失败的原因留证）。"""
    key = domain or _domain_of(site)
    if not key:
        return None
    now = datetime.now()
    try:
        payload = dict(
            domain=key,
            name=str(result.get("name") or getattr(site, "name", "") or ""),
            username=str(result.get("username") or ""),
            user_level=str(result.get("user_level") or ""),
            upload=parse_bytes(result.get("uploaded")),
            download=parse_bytes(result.get("downloaded")),
            ratio=_to_float(result.get("ratio")),
            seeding=_to_int(result.get("seeding")),
            leeching=_to_int(result.get("leeching")),
            seeding_size=parse_bytes(result.get("seeding_size")),
            leeching_size=parse_bytes(result.get("leeching_size")),
            ok=bool(result.get("ok")),
            err_msg=str(result.get("message") or "")[:250],
            updated_day=now.strftime("%Y-%m-%d"),
            updated_time=now.strftime("%H:%M:%S"),
        )
        row = (
            SiteUserData.select()
            .where(
                (SiteUserData.domain == key)
                & (SiteUserData.updated_day == payload["updated_day"])
                & (SiteUserData.updated_time == payload["updated_time"])
            )
            .first()
        )
        if row is None:
            return SiteUserData.create(**payload)
        # 同一秒又抓到一次（手动刷新正好撞上定时轮询）：把这一秒的快照覆盖成本次结果。
        # 以前直接 create，唯一键冲突后整条丢弃、只留一行 warning —— 快照序列少一个点，
        # 仪表盘与每日汇总的「今日增量基线」可能因此落到更早的那条上（或干脆找不到基线）。
        # 同一秒本来就分不出先后，用后到的数据覆盖是唯一不丢信息的做法。
        for field, value in payload.items():
            setattr(row, field, value)
        row.save()
        return row
    except Exception as e:  # 站点改版导致字段怪值等，不该拖垮抓取
        logger.warning(f"站点 {key} 快照写入失败：{e}")
        return None


def _to_int(value: Any) -> int:
    """做种/下载数转整数：站点页面偶尔给「12 个」「12(3)」「12.5」这类，别让它把整次抓取带崩。

    **只认开头那一段数字**：以前是 ``re.sub(r"[^\\d]", "", ...)`` 把所有数字拼起来，
    于是 "12(3)" 变成 123、"12.5" 变成 125、"12.0" 变成 120 —— 跟 parse_bytes 早期那个
    「小数点被当分隔符吃掉」是同一个坑，站点把做种数写成小数或带括号注记时，
    站点卡片上的做种数会凭空放大一个量级。
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value or "").strip().replace(",", "").replace("，", "")
    m = re.match(r"^(\d+)", text)
    if m:
        return int(m.group(1))
    # 「做种 12 个」这种数字不在开头的写法，退回全文第一段数字
    m = re.search(r"(\d+)", text)
    return int(m.group(1)) if m else 0


def _to_float(value: Any) -> float:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


def record_statistic(domain: str, ok: bool, seconds: float = 0) -> None:
    """更新站点健康统计：成功/失败累加，记录最后一次结果与耗时。"""
    if not domain:
        return
    now = datetime.now()
    try:
        row, created = SiteStatistic.get_or_create(domain=domain)
        if ok:
            row.success = (row.success or 0) + 1
        else:
            row.fail = (row.fail or 0) + 1
        row.seconds = int(seconds or 0)
        row.lst_state = 0 if ok else 1
        row.lst_mod_date = now.strftime("%Y-%m-%d %H:%M:%S")
        row.updated_time = now
        row.save()
    except Exception as e:
        logger.warning(f"站点 {domain} 统计写入失败：{e}")


def latest_snapshots() -> Dict[str, Dict]:
    """每个站点最近一次快照：domain -> 摘要。

    用 GROUP BY 取 MAX(id) 的子查询，只回「每站最新那一行」。以前是全表
    `ORDER BY domain, id DESC` 再在 Python 里跳过重复：快照表按站每天几十条、
    保留 90 天，十来个站就是几十万行，每次打开站点页都要把整表排一遍。
    """
    result: Dict[str, Dict] = {}
    try:
        from peewee import fn

        newest = SiteUserData.select(fn.MAX(SiteUserData.id)).group_by(SiteUserData.domain)
        rows = SiteUserData.select().where(SiteUserData.id.in_(newest))
        for row in rows:
            if row.domain in result:
                continue
            result[row.domain] = {
                "domain": row.domain,
                "name": row.name,
                "username": row.username,
                "user_level": row.user_level,
                "upload": row.upload,
                "download": row.download,
                "ratio": row.ratio,
                "seeding": row.seeding,
                "leeching": row.leeching,
                "seeding_size": row.seeding_size,
                "leeching_size": row.leeching_size,
                "ok": bool(row.ok),
                "message": row.err_msg,
                "updated_at": f"{row.updated_day} {row.updated_time}",
            }
    except Exception as e:
        logger.warning(f"读取站点快照失败：{e}")
    return result


def statistic_of(domain: str) -> Dict:
    try:
        row = SiteStatistic.get_or_none(SiteStatistic.domain == domain)
    except Exception:
        row = None
    if not row:
        return {"success": 0, "fail": 0, "seconds": 0, "lst_state": 0, "lst_mod_date": ""}
    return {
        "success": row.success or 0,
        "fail": row.fail or 0,
        "seconds": row.seconds or 0,
        "lst_state": row.lst_state or 0,
        "lst_mod_date": row.lst_mod_date or "",
    }


def _icon_src(url: str) -> str:
    """图标来源：库图（repo: 前缀）/ 站点 favicon（http 前缀）/ 其它手工来源。"""
    text = str(url or "")
    if text.startswith("repo:"):
        return "library"
    if text.startswith("http"):
        return "favicon"
    return "manual" if text else ""


def save_icon(domain: str, name: str, url: str, content: bytes, mime: str = "image/x-icon") -> bool:
    """把图标二进制存成 base64。

    两条不写规则（都是为了「同一张图不被反复判成变了」）：
    - 内容相同：直接返回 True，**连 url 都不改**。以前比的是「内容 + url」，两种来源写法
      （repo:xxx.png / repo:xxx 域名）会轮流把对方判成变了，版本号跟着跳一次，浏览器白下一遍。
    - 已有的是库图、新来的是站点 favicon 且内容不同：不覆盖。库图是 128×128，
      favicon.ico 只有 16×16，谁后写谁生效的话图标会时清时糊。
    """
    if not content or not domain:
        return False
    try:
        encoded = base64.b64encode(content).decode("ascii")
    except Exception:
        return False
    now = datetime.now()
    try:
        row = SiteIcon.get_or_none(SiteIcon.domain == domain)
        if row:
            if row.base64 == encoded:
                return True
            if _icon_src(row.url) == "library" and _icon_src(url) != "library":
                logger.debug(f"站点 {domain} 已有库图标，跳过 favicon 覆盖（{url}）")
                return True
            row.base64 = encoded
            row.url = url
            row.name = name or row.name
            row.mime = mime or "image/x-icon"
            row.updated_time = now
            row.save()
        else:
            SiteIcon.create(
                domain=domain,
                name=name or "",
                url=url or "",
                mime=mime or "image/x-icon",
                base64=encoded,
                updated_time=now,
            )
        return True
    except Exception as e:
        logger.warning(f"站点 {domain} 图标写入失败：{e}")
        return False


def icon_record(domain: str) -> Dict[str, str]:
    """图标原始记录：mime / base64 / 更新时间，接口按它拼响应。"""
    try:
        row = SiteIcon.get_or_none(SiteIcon.domain == domain)
    except Exception:
        row = None
    if not row or not row.base64:
        return {}
    return {
        "mime": row.mime or "image/x-icon",
        "base64": row.base64,
        "updated_at": row.updated_time.strftime("%Y-%m-%d %H:%M:%S") if row.updated_time else "",
    }


def icon_version(domain: str) -> str:
    """图标版本号：**内容指纹**（sha1 前 10 位），拼进 /api/sites/icon?domain=&v=。

    以前用 updated_time（分钟级）：同一张图被别的来源路径重写一次，版本号就跳一格，
    浏览器把一模一样的图再下一遍。改成内容指纹后，内容不变版本号永远不变。
    """
    try:
        row = SiteIcon.get_or_none(SiteIcon.domain == domain)
    except Exception:
        row = None
    if not row or not row.base64:
        return ""
    try:
        raw = base64.b64decode(row.base64)
    except Exception:
        return ""
    if not raw:
        return ""
    return hashlib.sha1(raw).hexdigest()[:10]


def icon_url(domain: str) -> str:
    """站点图标的接口地址（带内容指纹版本号）。

    图标响应是 `Cache-Control: public, max-age=3600`。地址里不带版本号时，换完 logo
    浏览器还会拿缓存显示旧图最多一小时——站点页早就带上 `&v=` 了，仪表盘的刷流站点
    表、参数广场的站点格子各自又拼了一遍不带版本号的地址，于是「站点页已经是新图、
    别处还是旧图」。这里统一拼一处：所有调用方都走它，换图标时全站同时变。
    """
    text = str(domain or "").strip()
    if not text:
        return ""
    base = f"/api/sites/icon?domain={quote(text, safe='')}"
    ver = icon_version(text)
    return f"{base}&v={ver}" if ver else base


def has_icon(domain: str) -> bool:
    try:
        row = SiteIcon.get_or_none(SiteIcon.domain == domain)
    except Exception:
        row = None
    return bool(row and row.base64)


# 网页/空内容的特征：老版本把 200 + HTML 的 favicon 地址当成 svg 图标存进过库
_HTML_HEAD_RE = re.compile(rb"^<(?:!doctype\s+html|html|head|body|meta|title)\b", re.IGNORECASE)


def icon_broken(domain: str) -> bool:
    """库里存的图标其实是网页或空内容时返回 True（供抓取侧决定「重抓自愈」）。

    只判「明显不是图片」：内容是空的、以 <!doctype html/<html 开头、mime 不是 image/、
    mime 写着 svg 但内容里没有 <svg 标签。判不出来的一律当成好图，不折腾。
    """
    try:
        row = SiteIcon.get_or_none(SiteIcon.domain == domain)
    except Exception:
        row = None
    if row is None:
        return False
    try:
        body = base64.b64decode(row.base64 or "")
    except Exception:
        return True
    if not body:
        return True
    mime = str(row.mime or "").lower()
    if not mime.startswith("image/"):
        return True
    if _HTML_HEAD_RE.match(body[:2048].lstrip()):
        return True
    if mime == "image/svg+xml" and b"<svg" not in body[:2048].lower():
        return True
    return False


_RETRY_LOCK = threading.Lock()
_RETRY_FILE = "icon_retry.json"
_RETRY_STEPS = (1 * 86400, 3 * 86400, 7 * 86400)


def _retry_path():
    from paths import data_dir

    return data_dir() / _RETRY_FILE


def _retry_load() -> Dict[str, Dict[str, float]]:
    try:
        raw = json.loads(_retry_path().read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _retry_save(data: Dict[str, Dict[str, float]]) -> None:
    try:
        path = _retry_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"图标重试记录写入失败（忽略）：{e}")


def icon_retry_after(domain: str) -> float:
    """该站图标抓取的下次可尝试时间戳；0 表示没有退避限制。

    失败的站以前每次同步都重抓一遍，两个 10 秒超时的站就能让整轮同步多等二十秒。
    """
    if not domain:
        return 0.0
    with _RETRY_LOCK:
        row = _retry_load().get(domain) or {}
    try:
        return float(row.get("next") or 0)
    except (TypeError, ValueError):
        return 0.0


def icon_mark_fail(domain: str) -> float:
    """记一次抓取失败并返回下次可尝试时间戳（1/3/7 天递进，封顶 7 天）。"""
    if not domain:
        return 0.0
    with _RETRY_LOCK:
        data = _retry_load()
        row = dict(data.get(domain) or {})
        fails = int(row.get("fails") or 0) + 1
        delay = _RETRY_STEPS[min(fails, len(_RETRY_STEPS)) - 1]
        next_at = datetime.now().timestamp() + delay
        data[domain] = {"fails": fails, "next": next_at}
        _retry_save(data)
    return next_at


def icon_clear_retry(domain: str) -> None:
    """抓到图标就清掉退避记录。"""
    if not domain:
        return
    with _RETRY_LOCK:
        data = _retry_load()
        if data.pop(domain, None) is not None:
            _retry_save(data)


def icon_retry_report() -> Dict[str, Dict[str, float]]:
    """给报告/页面用的退避快照：{domain: {fails, next}}。"""
    with _RETRY_LOCK:
        return dict(_retry_load())


def rename_domain(old: str, new: str) -> None:
    """站点换了域名键：快照 / 健康统计 / 图标三张表里的旧键并到新键上。

    站点换镜像域名（比如 .net → .org）时，domain 就是这三张表的主键：
    不迁的话仪表盘那张账号卡先显示「未抓取」、图标变成空白、健康统计从 0 重算，
    要等后面几轮抓取才慢慢补回来，看起来像站点刚被删了又加。
    """
    old_key = str(old or "").strip()
    new_key = str(new or "").strip()
    if not old_key or not new_key or old_key == new_key:
        return
    for model in (SiteUserData, SiteStatistic, SiteIcon):
        try:
            model.update(domain=new_key).where(model.domain == old_key).execute()
        except Exception as e:  # 新键上已有同一秒的快照 / 已有统计行：删旧键行，别留双份
            logger.info(f"站点域名键 {old_key} → {new_key} 迁移 {model.__name__} 冲突，改删旧键行：{e}")
            try:
                model.delete().where(model.domain == old_key).execute()
            except Exception as e2:
                logger.warning(f"清理旧域名键 {old_key} 的 {model.__name__} 行失败：{e2}")


def cleanup(days: int = 90) -> int:
    """清掉过老的快照，避免表无限膨胀；每站最近一条永远保留。

    1.4.8 之前这里直接按日期删，把「90 天没刷新过的站」唯一一条快照也删了，
    站点页会整块变空——所以删除时要排除每站最新那条。
    """
    if days <= 0:
        return 0
    from datetime import timedelta

    from peewee import fn

    keep_after = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    try:
        newest_per_site = (
            SiteUserData.select(fn.MAX(SiteUserData.id))
            .group_by(SiteUserData.domain)
        )
        return (
            SiteUserData.delete()
            .where(
                (SiteUserData.updated_day < keep_after)
                & (SiteUserData.id.not_in(newest_per_site))
            )
            .execute()
        )
    except Exception as e:
        logger.warning(f"清理站点历史快照失败：{e}")
        return 0
