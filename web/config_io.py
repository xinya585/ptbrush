"""
配置 toml 文件读写：原子写、进程内锁、敏感字段 mask 合并。

配置备份能力已下线：保存时不再往 backups/ 落快照，也不再写 config.toml.bak。
写盘仍走 `.tmp` + `os.replace()` 的原子替换，中途失败不会留下半份配置。

**整段「读-改-写」都要在 `config_lock()` 里做**：只锁写入的话，两个写者
（页面保存 / CookieCloud 同步 / 站点改名迁移）各自先读到旧内容再整份写回，
后写的那个会把前一个刚写进去的改动整段抹掉——典型症状是「刚保存完配置，
站点的 cookie 又变回旧值，站点直接登录失效」。
"""
import functools
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, TypeVar

import tomli_w

try:
    import tomllib  # py3.11+
except ImportError:  # pragma: no cover
    import tomli as tomllib  # type: ignore

from config.config import CONFIG_FILE_PATH, first_rss_url, site_domain_of
from web.config_serializer import is_masked

# 可重入：一个请求里往往是「进锁 → 改 → atomic_write（内部也要进同一把锁）」
_LOCK = threading.RLock()


def _tmp_path() -> Path:
    """临时文件名带上进程号。

    `_LOCK` 只是进程内可重入锁，挡不住另一个进程：便携版被双击两次、或 CLI
    `--reset-password` 与运行中的 Web 同时写配置，两边会往同一个固定
    `config.toml.tmp` 里写——一个 `os.replace` 之后另一个的临时文件就没了
    （或者两份 toml 交错写进同一份文件，读回校验通过不了直接放弃本次写入）。
    带上 pid 之后各写各的，最后 `os.replace` 仍然是原子的。
    """
    return Path("%s.%d.tmp" % (CONFIG_FILE_PATH, os.getpid()))

T = TypeVar("T")


@contextmanager
def config_lock():
    """整段读-改-写用的可重入锁；所有写 config.toml 的路径都要经过它。"""
    with _LOCK:
        yield


def with_config_lock(func: Callable[..., T]) -> Callable[..., T]:
    """给「整份读进内存、再整份写回」的视图函数加锁（路由上加装饰器即可）。"""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with _LOCK:
            return func(*args, **kwargs)

    return wrapper


def locked_update(mutator: Callable[[Dict[str, Any]], T]) -> T:
    """持锁读最新配置 → 交给 mutator(read-modify)，mutator 内部自行 atomic_write。

    用于后台/辅助写者（CookieCloud 同步、站点改名迁移等）：它们不能拿着几秒前
    读到的旧快照整份覆盖，必须基于锁内的最新内容再改。
    """
    with _LOCK:
        return mutator(read_raw())


def read_raw() -> Dict[str, Any]:
    """以原始 dict 形态读 toml；不存在时返回空 dict（不抛错）。"""
    if not Path(CONFIG_FILE_PATH).exists():
        return {}
    with open(CONFIG_FILE_PATH, "rb") as f:
        return tomllib.load(f)


def atomic_write(data: Dict[str, Any]) -> None:
    """
    把整份配置写回 toml：
    1. tomli_w.dump 到 .tmp
    2. os.replace(.tmp, config.toml) 原子替换
    全程持锁。不再留任何备份副本（快照与 .bak 都已下线）。
    """
    with _LOCK:
        tmp = _tmp_path()
        try:
            with open(tmp, "wb") as f:
                tomli_w.dump(data, f)
        except Exception:
            # 序列化失败（值不可写进 toml）时别把自己的临时文件留在数据目录里
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        # 落盘前把刚写出的内容读回来验一遍：配置读不动就等于整个应用挂掉
        # （鉴权、状态、所有接口都要读它），宁可不换文件也不能留下一份坏配置。
        try:
            with open(tmp, "rb") as f:
                tomllib.load(f)
        except Exception as e:  # noqa: BLE001
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise RuntimeError(f"配置序列化结果无法解析，已放弃本次写入：{e}") from e
        os.replace(tmp, CONFIG_FILE_PATH)


def merge_with_mask(old: Dict[str, Any], new: Dict[str, Any]) -> Dict[str, Any]:
    """
    把前端提交的 new 合并到 old：
    - downloader.password、downloader.api_key、sites[i].cookie、sites[i].headers[j].value
      这些敏感字段
      若提交值是 "" 或 "***"，保留 old 中的值
    - 其他字段直接用 new 的
    - 返回新的 dict，old 不会被改
    """
    # 以老配置为底再叠加新值：这样 config.toml 里本文不认识的段
    # （如 [cookiecloud]、以后再加的段）不会被一次保存动作抹掉
    merged: Dict[str, Any] = dict(old)
    merged.update(new)
    old_downloader = old.get("downloader", {}) or {}
    old_sites = old.get("sites", []) or []

    # downloader.password / downloader.api_key（老的单个 [downloader] 段）
    dl = dict(merged.get("downloader") or {})
    if is_masked(dl.get("password", "")):
        dl["password"] = old_downloader.get("password", "")
    if is_masked(dl.get("api_key", "")):
        dl["api_key"] = old_downloader.get("api_key", "")
    merged["downloader"] = dl

    # 多下载器 [[downloaders]]：与老单条段同时存在时以列表为准，
    # 敏感字段按别名沿用旧值，避免整份保存时把别家的密码清空
    old_list = [d for d in (old.get("downloaders") or []) if isinstance(d, dict)]
    new_list = merged.get("downloaders")
    if isinstance(new_list, list):
        fixed = []
        for d in new_list:
            d = dict(d)
            prev = {}
            for o in old_list:
                if (o.get("alias") or "").strip() == (d.get("alias") or "").strip():
                    prev = o
                    break
            if is_masked(d.get("password", "")):
                d["password"] = prev.get("password", "") or ""
            if is_masked(d.get("api_key", "")):
                d["api_key"] = prev.get("api_key", "") or ""
            fixed.append(d)
        merged["downloaders"] = fixed
        if fixed:
            merged.pop("downloader", None)

    # sites[i].cookie 和 headers[j].value
    new_sites = list(merged.get("sites") or [])
    # 刷流配置页只提交刷流字段时可能完全不带 sites（或带空数组）。
    # 站点增删改走独立的「站点配置」接口，这里空列表绝不能当成「删除全部站点」，
    # 否则一次只改刷流参数的保存就会把 [[sites]] 整段抹掉。
    if not new_sites:
        merged["sites"] = list(old.get("sites") or [])
        new_sites = list(merged["sites"])
    merged_sites = []
    for i, site in enumerate(new_sites):
        site = dict(site)
        # 按域名键匹配老站点（站点名可以改，域名键更稳）；匹配不到再按位置 / 站点名兜底
        old_site = {}
        domain = site_domain_of(
            site.get("domain")
            or site.get("base_url")
            # 只配 rss_urls（多地址）的站点三个字段都是空，推不出 domain 就会掉到
            # 「按位置 / 站点名」兜底：同一次保存里改了站名，老站点匹配不上，
            # options（含 rss_urls / pages / limit_*）与 domain 会被整段覆盖成新的几个键
            or first_rss_url(site.get("options") or {})
            or ""
        )
        if domain:
            for cand in old_sites:
                cand_domain = site_domain_of(
                    cand.get("domain")
                    or cand.get("base_url")
                    or first_rss_url(cand.get("options") or {})
                    or ""
                )
                if cand_domain and cand_domain == domain:
                    old_site = cand
                    break
        if not old_site and i < len(old_sites) and old_sites[i].get("name") == site.get("name"):
            old_site = old_sites[i]
        if not old_site:
            for cand in old_sites:
                if cand.get("name") == site.get("name"):
                    old_site = cand
                    break

        # 以老配置为底再叠加新值：整份保存时前端只带原来那几个字段，
        # domain / limit_seconds / limit_interval / limit_count / proxy / filter / note / public
        # 这些新增字段不能被一次保存抹掉
        merged_site = {k: v for k, v in old_site.items() if v is not None}
        merged_site.update({k: v for k, v in site.items() if v is not None})
        site = merged_site

        # 站点 Cookie：与 api_key 同一口径——显式提交空值 = 清空，掩码 = 沿用旧值。
        # 顺序同样不能反（is_masked("") 为 True）。
        raw_cookie = site.get("cookie")
        if "cookie" in site and not str(raw_cookie or "").strip():
            site.pop("cookie", None)
        elif is_masked(raw_cookie or ""):
            site["cookie"] = old_site.get("cookie", "")
        # 站点级 API Key 同属敏感字段。老站点本来没有这个键时不要凭空写上空的 api_key，
        # 免得每保存一次配置就多出一行 `api_key = ""`（纯脏数据，翻 diff 时很吵）
        raw_key = site.get("api_key")
        # 顺序不能反：is_masked("") 也是 True（空串被视为「保留旧值」），先判显式清空。
        if "api_key" in site and not str(raw_key or "").strip():
            # 显式清空（这次确实提交了空 api_key）：toml 里不留 `api_key = ""` 这种脏数据，
            # 与 rss_url 的清空口径一致；没提交这个键时 `"api_key" in site` 就不成立，
            # 老站点的 Key 不会被「默认空串」误清。
            site.pop("api_key", None)
        elif is_masked(raw_key or ""):
            if "api_key" in old_site:
                site["api_key"] = old_site.get("api_key", "")
            else:
                site.pop("api_key", None)

        # 适配器参数：UI 只改 rss_url 这类少数字段，手工写进 toml 的 pages/request_interval
        # 等不能被保存动作抹掉，所以以老配置为底再叠加新值
        old_options = dict(old_site.get("options") or {})
        new_options = dict(site.get("options") or {})
        merged_options = dict(old_options)
        for k, v in new_options.items():
            if v is None or v == "":
                # rss_url 是界面上的输入框：用户把它清空，意思就是「这站不再用 RSS」，
                # 必须真的删掉这个键。以前空值统一忽略，清空后再保存又会被老值写回来，
                # 站点列表里看不出区别、实际仍在按 RSS 抓种。
                if k == "rss_url":
                    merged_options.pop(k, None)
                # 其余适配器参数（pages / request_interval / user_agent …）留空表示「界面上没填」，
                # 不能拿空值把手工写在 toml 里的值抹掉
                continue
            merged_options[k] = v
        site["options"] = merged_options

        new_headers = []
        old_headers = old_site.get("headers", []) or []
        for h in site.get("headers", []) or []:
            h = dict(h)
            if is_masked(h.get("value", "")):
                # 按 key 找老 header 的 value
                for oh in old_headers:
                    if oh.get("key") == h.get("key"):
                        h["value"] = oh.get("value", "")
                        break
                else:
                    h["value"] = ""
            new_headers.append(h)
        site["headers"] = new_headers
        merged_sites.append(site)
    merged["sites"] = merged_sites

    # web.secret_key 不允许前端覆盖；从 old 继承
    web = dict(merged.get("web") or {})
    if "secret_key" in (old.get("web") or {}):
        web["secret_key"] = (old.get("web") or {}).get("secret_key", "")
    if is_masked(web.get("password", "")):
        web["password"] = (old.get("web") or {}).get("password", "")
    merged["web"] = web

    # [cookiecloud] 段逐键合并：调用方经常只提交凭据三个键（刷流配置页 / 老页面），
    # auto_sync、sync_interval、sync_triggers 不能因为「没出现在请求里」就被抹成默认值
    # ——auto_sync 默认是 False，一次原样保存就会把用户开着的自动同步悄悄关掉。
    old_cc = old.get("cookiecloud") or {}
    cc = dict(old_cc)
    for k, v in (new.get("cookiecloud") or {}).items():
        if v is None:
            continue
        cc[k] = v
    if is_masked(cc.get("password", "")):
        cc["password"] = old_cc.get("password", "")
    merged["cookiecloud"] = cc

    return merged


def ensure_secret_key() -> str:
    """启动时调用：若 [web].secret_key 为空，生成并写回；返回当前 secret_key。

    生成动作也是「读-判断-写」，必须整段持锁：不然两个写者（Web 启动 + CLI
    `--reset-password`、或便携版被双击两次）各自读到空值、各自生成一把新 key、
    后写的覆盖前面的，先那一批 session 就全失效了。
    """
    with _LOCK:
        raw = read_raw()
        web = raw.get("web") or {}
        if web.get("secret_key"):
            return web["secret_key"]
        new_key = os.urandom(32).hex()
        web["secret_key"] = new_key
        raw["web"] = web
        atomic_write(raw)
        return new_key
