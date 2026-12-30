#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""
站点配置的局部读写。

老版本只能整份保存配置（PUT /api/config 全量），改一个站点也要把 14 个站全传一遍，
前端漏字段就会静默丢配置。这里提供站点段（config.toml 的 [[sites]]）的增删改，
复用 config_io 的 read_raw / atomic_write（原子写 + 进程内锁）。

约定：
- 站点唯一键是 domain（域名键），name 也必须唯一（数据库里 Torrent.site 存的是站点名）
- 提交 cookie / api_key / token 为 "***" 或空时，沿用原值（前端本来就没拿到明文）
"""
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from config.config import SiteModel, first_rss_url, site_domain_of
from web.config_io import atomic_write, read_raw, with_config_lock
from web.config_serializer import is_masked

# 主机名里绝不可能出现的字符（含空格、括号、引号）：从聊天记录里粘地址时常带进来，
# 存下来以后每个请求都抛 InvalidURL，站点永远抓不到种
_BAD_HOST_CHARS = set(" \t\r\n\u3000()<>\"'`,;\\|")


def _check_base_url(site: SiteModel) -> None:
    """站点地址可用性校验（只作用于「新增/编辑站点」这条写路径）。

    规范化（补协议头、收多余斜杠）已经在 SiteModel 里做过了，这里只挡住「规范化之后
    依然不可能是网址」的输入：没有主机名（https://、http:///x）、主机名带空格/括号、
    端口不是数字。以前这些值会原样存进 config.toml，界面上一句提示都没有，
    用户只会看到「抓取失败」，以为是站点的问题。
    """
    raw = str(getattr(site, "base_url", "") or "")
    url = raw.strip()
    name = str(getattr(site, "name", "") or "")
    if not url:
        if raw:
            # 只填了空格：不算「没填」，否则会绕过 nexusphp 的必填校验存成没地址的站点
            raise SiteStoreError(f"站点「{name}」的地址只有空格，请填写网址或留空")
        # 真的没填：是否合法由 SiteModel 按解析器类型决定（rss 站点不需要 base_url）
        return
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise SiteStoreError(f"站点「{name}」的地址只支持 http/https：{url}")
    netloc = parts.netloc
    host = parts.hostname or ""
    if not netloc or not host:
        raise SiteStoreError(
            f"站点「{name}」的地址缺少主机名（{url}），应填成 https://pt.example.com 这种形式"
        )
    if set(netloc) & _BAD_HOST_CHARS:
        raise SiteStoreError(
            f"站点「{name}」的地址里有空格或非法字符（{url}），请检查后再保存"
        )
    try:
        parts.port
    except ValueError:
        raise SiteStoreError(f"站点「{name}」的地址端口不是数字（{url}），应填成 https://pt.example.com:8443 这种形式") from None


class SiteStoreError(Exception):
    """站点写入失败（校验不通过），消息直接给前端展示。"""


def list_sites_raw() -> List[Dict[str, Any]]:
    raw = read_raw()
    sites = raw.get("sites") or []
    return [dict(item) for item in sites if isinstance(item, dict)]


def _domain_of(site: Dict[str, Any]) -> str:
    explicit = str(site.get("domain") or "")
    if explicit:
        return site_domain_of(explicit) or explicit
    # 没有 base_url 的纯 RSS 站点（含只配 rss_urls 的多地址站点）：从 RSS 地址推键，
    # 和 SiteModel 的 domain 推导同一口径（first_rss_url 会照顾 rss_urls）
    url = site.get("base_url") or first_rss_url(site.get("options") or {})
    return site_domain_of(url) or ""


def _library_site_name(domain: str) -> str:
    """站点库里这个站的中文名（取不到返回空串）。仅用于判断新站名是不是用户自己起的。

    走 library_lookup：这里传进来的是归一后的站点键（luckpt.de），
    库里按子域名入口（pt.luckpt.de）收录的站也要查得到，否则加站时会把
    「恰好等于库名」的名字判成用户自定义，name_source 被冻成 user，库改名后不再跟随。
    """
    raw = str(domain or "").strip().lower()
    if not raw:
        return ""
    try:
        from tasks.predessert import library_lookup

        entry = library_lookup(raw)
        return str((entry or {}).get("name") or "")
    except Exception:  # noqa: BLE001
        return ""


def build_site(payload: Dict[str, Any], base: Optional[Dict[str, Any]] = None) -> SiteModel:
    """
    把前端提交的字段合成 SiteModel 并跑一遍校验。

    base 是该站点在 toml 里的原值：提交里没给的字段（比如 options 里的
    pages / request_interval）以及被掩码的敏感字段都从 base 继承。
    """
    merged: Dict[str, Any] = {}
    if base:
        merged.update({k: v for k, v in base.items() if v is not None})

    incoming = dict(payload or {})
    # options 是嵌套字典，站点编辑框只暴露少数几项，其余必须保留老值
    new_options = incoming.pop("options", None)
    if new_options is not None:
        old_options = dict((base or {}).get("options") or {})
        for key, value in dict(new_options).items():
            if value is not None:
                old_options[key] = value
        merged["options"] = old_options

    # upload_limit 传 None 视为「没填」：沿用老站点的值（没有就用模型默认 100），
    # 避免前端把输入框清空后提交 null 导致整站保存报校验失败
    merged.update({
        k: v for k, v in incoming.items()
        if k != "options" and not (k == "upload_limit" and v is None)
    })

    # 体积配额三态：只有「明确选了形态」才动数字。
    # - default / unlimited：数字留着只会误导（_dump 也会把它清掉），这里先清零；
    # - 空串：表示「这次没说形态」（界面在非自定义时就是这么发的，或者调用方只改数字），
    #   不能当成「跟随默认」把数字清掉——`_dump` 与运行时的 site_quota_mode() 都规定
    #   「没有模式键时按数字推断：>0 即自定义」，写入口却把数字悄悄清零，两条路径的
    #   语义就打架了：同一份「site_quota = 500、没有 mode」手写在 toml 里生效，
    #   经接口提交一次却变成「跟随默认」，站点配额凭空消失。
    incoming_mode = str(incoming.get("site_quota_mode") or "").strip().lower()
    if "site_quota_mode" in incoming and incoming_mode in ("default", "unlimited"):
        merged["site_quota"] = 0

    # 站名来源：用户改了名字就记 user（此后站点库更新不再覆盖）；
    # 明确声明「跟库」（name_source=library，站点页「用库名」按钮走这条）时保留 library；
    # 其余沿用原值，新站默认 library（库里改名时能跟上，用户一改就自动转 user）。
    src = str(incoming.get("name_source") or "").strip().lower()
    base_src = str((base or {}).get("name_source") or "").strip().lower()
    old_name = str((base or {}).get("name") or "")
    new_name = str(merged.get("name") or "")
    if src not in ("library", "user"):
        if base and old_name and new_name and new_name != old_name:
            # 名字变了就是用户改的：不管老标记是 library 还是不标，都得转 user，
            # 否则下一次站点库同步会把用户刚改的名字默默改回去（页面上的「跟随站点库」
            # 也还在，让人以为是自己没保存成功）。以前只在老标记不是 library 时才转，
            # 于是「跟随库的站被改名」恰好是唯一漏掉的那种，靠前端 @input 打标记兜着。
            # 「用库名」按钮会显式带 name_source=library，走不到这里。
            src = "user"
        elif base_src in ("library", "user"):
            src = base_src
        elif not base and new_name:
            # 新建站：名字就是库里的中文名（或库没收录这个站）→ 标 library，以后跟库走；
            # 自己起了个和库不一样的名字 → 标 user，库更新不覆盖
            lib = _library_site_name(merged.get("domain") or merged.get("base_url") or "")
            src = "library" if (not lib or new_name == lib) else "user"
    merged["name_source"] = src

    # 掩码 / 未提交的敏感字段沿用原值；**显式提交了空值 = 用户要清空**。
    # 以前「空值一律沿用原值」，结果用户想把某站的 Cookie / API Key 删掉（换用
    # CookieCloud 自动注入、站点不再需要登录、Key 填错了要清掉）在界面上永远做不到：
    # 清空保存后旧值又回来，只能手改 config.toml。凭据明文从 /secret 按需取，
    # 输入框空着有两种含义，前端会在「明文没取到」时提交 *** 而不是空串，
    # 所以这里收到空串就可以认定是用户主动清空。
    for field in ("cookie", "api_key", "token"):
        value = merged.get(field, "")
        explicit = field in incoming
        # 顺序不能反：is_masked("") 也是 True（空串一直被视为「保留旧值」），
        # 所以「显式清空」必须先判——前端带了这个键、值是空的，就是用户要删掉它；
        # 没带这个键才是「保留」。
        if explicit and not str(value or "").strip():
            merged[field] = ""
        elif is_masked(value):
            merged[field] = (base or {}).get(field, "")
        elif value in (None, "") and base and base.get(field):
            merged[field] = (base or {}).get(field, "")

    headers = merged.get("headers")
    if isinstance(headers, list):
        base_headers = {}
        for h in (base or {}).get("headers") or []:
            if isinstance(h, dict) and h.get("key"):
                base_headers[str(h["key"])] = str(h.get("value") or "")
        cleaned = []
        for h in headers:
            if not isinstance(h, dict) or not (h.get("key") or ""):
                continue
            key = str(h["key"])
            value = h.get("value") or ""
            # 列表接口里的请求头只回 ***，原样提交上来时按 key 找回原值，
            # 否则只改一个备注也会把 Authorization 之类改成字面量 ***
            if is_masked(value):
                value = base_headers.get(key, "")
            cleaned.append({"key": key, "value": value})
        merged["headers"] = cleaned

    # domain 由地址推导，别让前端传脏值
    if not merged.get("domain"):
        merged["domain"] = _domain_of(merged)

    try:
        site = SiteModel(**merged)
    except Exception as exc:
        # pydantic 的 ValidationError 带结构化 errors()，其它异常直接给原文
        detail = exc.errors() if hasattr(exc, "errors") else exc
        raise SiteStoreError(f"站点配置校验失败：{detail}") from exc
    _check_base_url(site)
    return site


def _dump(site: SiteModel) -> Dict[str, Any]:
    data = site.model_dump(exclude_none=True)
    data["headers"] = [{"key": h.get("key", ""), "value": h.get("value", "")} for h in data.get("headers") or []]
    options = {k: v for k, v in (data.get("options") or {}).items() if v is not None}
    # RSS 地址被清空就整条删掉：留一个空串在 toml 里既难看，也容易被别处的
    # 「空值不算改」逻辑又当成没改过
    if not str(options.get("rss_url") or "").strip():
        options.pop("rss_url", None)
    data["options"] = options
    # 空串的敏感字段不写进 toml，保持文件干净
    for field in ("cookie", "api_key", "token"):
        if data.get(field) == "":
            data.pop(field, None)
    if not data.get("domain"):
        data.pop("domain", None)
    # 没有来源标记（老站/未知）就不写这个键，配置里不多一行噪音
    if not data.get("name_source"):
        data.pop("name_source", None)
    # 站点没单独填保存路径就不写这个键
    if data.get("save_path") == "":
        data.pop("save_path", None)
    # 站点体积配额三态：跟随默认（不写键）/ 自定义（写 site_quota）/ 本站不限（写 mode）
    mode = str(data.get("site_quota_mode") or "").strip().lower()
    if mode == "default":
        # 明确选择「跟随默认」时，残留的旧数字不能把它又变回 custom
        data.pop("site_quota_mode", None)
        data.pop("site_quota", None)
    elif mode == "unlimited":
        # 不限的站点留着数字只会在下次编辑时误导用户，直接不写
        data.pop("site_quota", None)
        data["site_quota_mode"] = "unlimited"
    elif data.get("site_quota"):
        # 老配置只有数字没有模式：按「自定义」落盘，语义不变，顺便补上模式键
        data["site_quota_mode"] = "custom"
    else:
        # 跟随默认：两个键都不写，配置里最干净
        data.pop("site_quota_mode", None)
        data.pop("site_quota", None)
    return data


def _check_unique(sites: List[Dict[str, Any]], candidate: SiteModel, skip_index: int = -1) -> None:
    for i, site in enumerate(sites):
        if i == skip_index:
            continue
        existing_domain = _domain_of(site)
        existing_name = str(site.get("name") or "")
        if candidate.domain and existing_domain and candidate.domain == existing_domain:
            raise SiteStoreError(f"域名 {candidate.domain} 已经被站点「{existing_name}」占用，不能重复添加")
        if candidate.name and candidate.name == existing_name:
            raise SiteStoreError(f"站点名「{candidate.name}」已存在，请换一个名字（站点名在数据库里是唯一键）")


@with_config_lock
def upsert_site(payload: Dict[str, Any], old_domain: str = "") -> Dict[str, Any]:
    """
    新增或更新一个站点。

    old_domain 为空 → 追加；不为空 → 定位原站点后原地替换（支持站点改名和换域名）。
    返回写入后的站点 dict。
    """
    sites = list_sites_raw()
    index = -1
    if old_domain:
        for i, site in enumerate(sites):
            if _domain_of(site) == old_domain or str(site.get("name") or "") == old_domain:
                index = i
                break
        if index < 0:
            raise SiteStoreError(f"没有找到要更新的站点：{old_domain}")

    base = sites[index] if index >= 0 else None
    site = build_site(payload, base=base)
    _check_unique(sites, site, skip_index=index)

    dumped = _dump(site)
    # 旧键要在替换前取：改名 / 换域名后旧键的流控状态留着也没人用，
    # 下面顺手清掉它
    old_key = _domain_of(sites[index]) if index >= 0 else ""
    if index >= 0:
        sites[index] = dumped
    else:
        sites.append(dumped)

    raw = read_raw()
    raw["sites"] = sites
    atomic_write(raw)
    from ptsite.profile import clear_cache
    from ptsite import throttle

    clear_cache()
    # 只清这个站点自己的流控状态。以前这里无条件 throttle.reset() 全清，
    # 于是改一个站的备注就把其它站刚撞上的 429 冷却一起抹掉，
    # 那些慢站立刻又被拿去请求，限流只会被拉得更长。
    if old_key:
        throttle.reset(old_key)
    new_key = _domain_of(dumped)
    if new_key and new_key != old_key:
        throttle.reset(new_key)
    return dumped


@with_config_lock
def delete_site(domain: str) -> Dict[str, Any]:
    """删掉一个站点，返回被删的原始字典（调用方拿它的名字去清理引用）。"""
    sites = list_sites_raw()
    target = None
    remaining: List[Dict[str, Any]] = []
    for site in sites:
        if target is None and (
            _domain_of(site) == domain or str(site.get("name") or "") == domain
        ):
            target = site
            continue
        remaining.append(site)
    if target is None:
        raise SiteStoreError(f"没有找到要删除的站点：{domain}")

    raw = read_raw()
    raw["sites"] = remaining
    atomic_write(raw)
    from ptsite.profile import clear_cache
    from ptsite import throttle

    clear_cache()
    throttle.reset(_domain_of(target))
    return target
