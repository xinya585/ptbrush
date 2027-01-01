"""pre-dessert-sites 站点配置库的定期更新。

这个库（GitHub `mantou568/pre-dessert-sites`）里对我们真正有用的只有两样：
① `site_favicon/*.png` 的 128×128 站点图标；② 各站 `sites/*.json` 适配定义，
可以用来发现「某站的账号信息解析规则变了」。其余（订阅、签到、公告）我们不使用。

所以这个任务只做两件事：
- 图标有变化就写进 siteicon（不覆盖更清晰的？没有更清晰的，仓库图标就是最清晰的）；
- 把在用的适配文件存一份快照，下次下载时对比，变了就在日志里列出来，
  提示「该站解析可能失效，需要人工看一眼」，但绝不自动改我们自己的解析代码。

省钱约定（2026-11-16）：解压完即删 `main.zip`，不再保留上一版 `repo_prev` 副本
（差异比对用的是 `snapshots/`，repo_prev 从来没被读过）。同步频率改为每周一次。
"""
import json
import shutil
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

import requests
from loguru import logger

from config.config import PTBrushConfig, site_domain_of, site_key
from paths import data_dir
from ptsite import store as site_store

LIB_URL = "https://codeload.github.com/mantou568/pre-dessert-sites/zip/refs/heads/main"
DATA_DIR = data_dir() / "predessert"
REPO_DIR = DATA_DIR / "repo"
REPORT_FILE = DATA_DIR / "last_update.json"
SNAPSHOT_DIR = DATA_DIR / "snapshots"
MAX_ICON_BYTES = 256 * 1024

# 仓库用的是站点真实入口域名，这里对到我们的域名键（跟导入脚本保持同一张表）
ALIAS = {
    "www.open.cd": "open.cd",
    "pt.keepfrds.com": "keepfrds.com",
    "kp.m-team.cc": "m-team.io",
    "api.m-team.cc": "m-team.io",
    "mtapi.m-team.cc": "m-team.io",
    "www.uhddolby.com": "uhddolby.com",
}


def _norm_domain(value) -> str:
    d = str(value or "").strip().split("://", 1)[-1].split("/", 1)[0].lower()
    if d.startswith("www."):
        d = d[4:]
    return ALIAS.get(d, d)


def _canon_index(groups: list) -> dict:
    """主域名（站点键口径）→ 库里的那个站，只收「一个主域名只对应库里一个站」的。

    库里的域名常写子域名入口（pt.luckpt.de、p.t-baozi.cc），而配置侧一律按站点键
    （luckpt.de、t-baozi.cc）查库：没有这张表，这类站拿不到库名、库图标，适配变化
    也永远不比对，参数广场还会把同一个站列成「未配置 + 已配置」两条。

    共用主域名的不能收：动漫花园（share.dmhy.org）和幼儿园（u2.dmhy.org）归一后
    都是 dmhy.org，按主域名并起来会把两个站当成一个。
    """
    owners: dict = {}
    for group in groups:
        hosts = [group["domain"]] + list(group.get("aliases") or [])
        for host in hosts:
            canon = site_domain_of(host)
            if canon and canon != host:
                owners.setdefault(canon, set()).add(group["domain"])
    out: dict = {}
    for canon, primaries in owners.items():
        if len(primaries) != 1:
            continue
        primary = next(iter(primaries))
        entry = next((g for g in groups if g["domain"] == primary), None)
        if entry:
            out[canon] = entry
    return out


ETAG_FILE = DATA_DIR / "etag.txt"
TRY_FILE = DATA_DIR / "last_try.txt"


class _NotModified(Exception):
    """上游站点库没有变化（ETag / Last-Modified 命中 304）。"""


def _download(dest: Path, timeout: int = 60) -> int:
    """下载库压缩包；返回字节数（失败抛异常，由调用方兜底）。

    带条件请求：上次拿到的 ETag / Last-Modified 原样带回去，上游没变就是 304，
    连 26 MiB 的包都不用下、更不用解压。以前每次（周一 / 手动 / 启动）都整包重来。
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    headers = {}
    try:
        raw_tag = ETAG_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        raw_tag = ""
    # 缓存里存两种校验值：上游给 ETag 就存 ETag，只给 Last-Modified 就存 "lm:" 前缀值。
    # 以前不分类型一律塞进 If-None-Match：对只回 Last-Modified 的上游，服务端只按 ETag
    # 比对，这个头永远不命中，于是每周都把 26 MiB 的包整包重下一遍，条件请求等于没写。
    if raw_tag.startswith("lm:"):
        headers["If-Modified-Since"] = raw_tag[3:]
    elif raw_tag:
        headers["If-None-Match"] = raw_tag
    # 下载中的临时文件带上线程/随机后缀：两个下载同时写同一个 .part 会互相截断
    tmp = dest.with_name(f"{dest.name}.part.{uuid.uuid4().hex[:8]}")
    try:
        with requests.get(LIB_URL, headers=headers, timeout=timeout, stream=True,
                          allow_redirects=True) as resp:
            if resp.status_code == 304:
                raise _NotModified()
            resp.raise_for_status()
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        fh.write(chunk)
        size = tmp.stat().st_size
        if size < 2 * 1024 * 1024:
            raise ValueError(f"下载内容过小（{size} 字节），可能不是有效的压缩包")
        tmp.replace(dest)
        # 按类型存：ETag 原样存，只有 Last-Modified 时存成 "lm:…"，
        # 下次拼成 If-Modified-Since（见函数开头），让条件请求真的能命中 304。
        etag = resp.headers.get("ETag") or ""
        last_modified = resp.headers.get("Last-Modified") or ""
        new_tag = etag or (f"lm:{last_modified}" if last_modified else "")
        if new_tag:
            try:
                ETAG_FILE.write_text(new_tag, encoding="utf-8")
            except OSError:
                pass
        return size
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _extract(zip_path: Path, dest: Path) -> None:
    """解压并去掉压缩包里的顶层目录（xxx-main/）。

    先解到 tmp、再整体换掉 dest：以前是先 rmtree(dest) 再解压，压缩包坏了或磁盘满了
    就会把现有的图标库和适配快照一起清空，等于一次失败把上一次的成果也丢了。
    换目录时先把旧的改名挪开、失败再挪回来，任何时刻 dest 都不会「不存在」。
    """
    base = dest.parent
    tag = uuid.uuid4().hex[:8]
    # 上一次跑挂掉留下的半成品目录，顺手清掉（不然后面会一直叠着）
    for stale in base.glob("_extract_*"):
        shutil.rmtree(stale, ignore_errors=True)
    tmp = base / f"_extract_tmp-{tag}"
    with zipfile.ZipFile(zip_path) as zf:
        # 先开包再建目录：包本身是坏的时候，不该在 data/predessert 里留下一个空目录
        tmp.mkdir(parents=True, exist_ok=True)
        try:
            # extractall 自己会剥掉绝对路径和 ".."，不会写出 tmp 之外
            zf.extractall(tmp)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    roots = list(tmp.iterdir())
    src = roots[0] if len(roots) == 1 and roots[0].is_dir() else tmp

    staging = base / f"_extract_new-{tag}"
    staging.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        shutil.move(str(item), str(staging / item.name))

    old = base / f"_extract_old-{tag}"
    moved_aside = False
    if dest.exists():
        try:
            dest.rename(old)
            moved_aside = True
        except OSError:
            # 改名失败（被占用之类）就退回原来的做法
            shutil.rmtree(dest, ignore_errors=True)
    try:
        staging.replace(dest)
    except OSError:
        if moved_aside and not dest.exists():
            try:
                old.rename(dest)
            except OSError as e:
                logger.warning(f"[pre-dessert-sites] 回滚旧站点库失败：{e}")
        raise
    shutil.rmtree(old, ignore_errors=True)
    shutil.rmtree(tmp, ignore_errors=True)


def _site_map(repo: Path) -> dict:
    """仓库 domain → (适配 id, 站点名)。"""
    by_domain = {}
    sites_dir = repo / "site_config" / "sites"
    if not sites_dir.exists():
        return by_domain
    for fn in sites_dir.glob("*.json"):
        try:
            cfg = json.loads(fn.read_text(encoding="utf-8"))
        except Exception:
            continue
        sid = str(cfg.get("id") or fn.stem)
        name = str(cfg.get("name") or sid)
        for key in ("domain", "additional_domain"):
            raw = cfg.get(key)
            for item in raw if isinstance(raw, list) else [raw]:
                host = _norm_domain(item)
                if host:
                    by_domain.setdefault(host, (sid, name))
    # 配置侧是按站点键（luckpt.de）来查的，库里的域名却常是子域名入口（pt.luckpt.de）。
    # 同一个主域名只对应库里一个站时补一条站点键别名，这类站才有库名、库图标和适配对比。
    owners: dict = {}
    for host, val in by_domain.items():
        canon = site_domain_of(host)
        if canon and canon != host:
            owners.setdefault(canon, set()).add(val[0])
    for canon, sids in owners.items():
        if canon in by_domain or len(sids) != 1:
            continue
        sid = next(iter(sids))
        by_domain[canon] = next(v for v in by_domain.values() if v[0] == sid)
    return by_domain


def _sync_names(site_map: dict) -> list:
    """把站点库里的中文名回写到 config.toml，返回改名清单。

    为什么要有 name_source：
    - "user"    用户自己改过名字 → 永不覆盖（库里的叫法不一定比用户的好）；
    - "library" 名字来自站点库 → 库里改名了就跟；
    - ""（老配置，没有这个键）→ 首次同步只做一次判定：名字是空的、或者干脆就是域名，
      说明没人给它起过名字，用库名并标 library；名字是用户自己起过的（既不是域名也不是库名），
      直接标 user 冻结，绝不在升级后的第一轮把界面上的站名悄悄换掉。
    """
    try:
        from web.config_io import atomic_write, config_lock, read_raw
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[pre-dessert-sites] 读配置模块失败，跳过改名同步：{e}")
        return []

    renamed = []
    marked_user = []
    try:
        with config_lock():
            raw = read_raw()
            sites = list(raw.get("sites") or [])
            changed = False
            for item in sites:
                if not isinstance(item, dict):
                    continue
                domain = _norm_domain(item.get("domain") or item.get("base_url") or "")
                # 配置里写的是子域名入口、库里的主域名也不同时，按站点键（去掉子域名）
                # 再查一次，别让这类站的站名永远跟不上库（图标与适配比对走同一个 helper）
                hit = _map_lookup(site_map, domain)
                if not hit:
                    continue
                lib_name = str(hit[1] or "").strip()
                cur = str(item.get("name") or "").strip()
                src = str(item.get("name_source") or "").strip().lower()
                if src == "user":
                    continue
                if not lib_name:
                    continue
                if cur == lib_name:
                    if src != "library":
                        item["name_source"] = "library"
                        changed = True
                    continue
                if src != "library":
                    # 老配置首次判定
                    if cur and cur != domain:
                        item["name_source"] = "user"
                        marked_user.append({"domain": domain, "name": cur})
                        changed = True
                        continue
                item["name"] = lib_name
                item["name_source"] = "library"
                renamed.append({"domain": domain, "old": cur, "new": lib_name})
                changed = True
            if changed:
                raw["sites"] = sites
                atomic_write(raw)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[pre-dessert-sites] 站点名同步失败（跳过，不影响图标）：{e}")
        return []

    # 改名要连带把「参与刷流站点 / 统计 / 加种流水」里按站名存的引用一起迁走
    if renamed:
        try:
            from web.blueprints.api_sites import _migrate_site_name

            for row in renamed:
                _migrate_site_name(row["old"], row["new"])
                logger.info(
                    f"[pre-dessert-sites] 站名跟随站点库：{row['old']} → {row['new']}"
                    f"（{row['domain']}）"
                )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[pre-dessert-sites] 站名迁移引用失败（名字已改）：{e}")
    if marked_user:
        logger.debug(
            "[pre-dessert-sites] "
            + str(len(marked_user))
            + " 个站点已有自定义站名，标记为 user，后续库更新不再覆盖"
        )
    return renamed


def _flatten_diff(old, new, path="", out=None) -> list:
    """找出两份 JSON 的差异路径，只记到两级，够定位是哪块规则变了。"""
    if out is None:
        out = []
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(set(old) | set(new)):
            _flatten_diff(old.get(key), new.get(key), f"{path}.{key}" if path else key, out)
        return out
    if isinstance(old, list) and isinstance(new, list):
        if old != new:
            out.append(path or "list")
        return out
    if old != new:
        out.append(path or "value")
    return out


def _diff_summary(paths, limit: int = 6) -> list:
    """把差异路径压到 section 级：requests.search.fields.x → requests.search。"""
    sections = []
    for path in paths:
        parts = str(path).split(".")
        key = ".".join(parts[:2]) if len(parts) > 1 else parts[0]
        if key not in sections:
            sections.append(key)
    return sections[:limit]


_LIB_CACHE = {"key": None, "map": {}, "groups": [], "canon": {}}


def _lib_stamp():
    try:
        return (REPO_DIR / "site_config" / "sites").stat().st_mtime_ns
    except OSError:
        return 0


def _load_library():
    """扫一遍站点库：返回 (groups, alias_map)。

    groups 按「一个站」聚合，备用域名收进 aliases，避免同名站点在列表里出现好几次；
    alias_map 是「任意域名 → 该站主域名」，取图标、统计分享数时都用它归一。
    """
    key = _lib_stamp()
    if key and _LIB_CACHE["key"] == key and _LIB_CACHE["groups"]:
        return _LIB_CACHE["groups"], _LIB_CACHE["map"]
    groups = []
    alias_map = {}
    sites_dir = REPO_DIR / "site_config" / "sites"
    for fn in sorted(sites_dir.glob("*.json")):
        try:
            cfg = json.loads(fn.read_text(encoding="utf-8"))
        except Exception:
            continue
        sid = str(cfg.get("id") or fn.stem)
        name = str(cfg.get("name") or sid)
        hosts = []
        for key_name in ("domain", "additional_domain"):
            raw = cfg.get(key_name)
            for item in raw if isinstance(raw, list) else [raw]:
                host = _norm_domain(item)
                if host and host not in hosts:
                    hosts.append(host)
        if not hosts:
            continue
        groups.append({"sid": sid, "name": name, "domain": hosts[0], "aliases": hosts[1:],
                       "schema": str(cfg.get("schema") or "")})
        for host in hosts:
            alias_map.setdefault(host, hosts[0])
    _LIB_CACHE["key"] = key
    _LIB_CACHE["groups"] = groups
    _LIB_CACHE["map"] = alias_map
    _LIB_CACHE["canon"] = _canon_index(groups)
    return groups, alias_map


def library_groups() -> list:
    """站点库里的站（按站聚合，含备用域名）。"""
    return _load_library()[0]


def library_map() -> dict:
    """域名 → 该站在库里的主域名（含备用域名，用于图标与计数归一）。"""
    return _load_library()[1]


def library_lookup(host: str):
    """按主机名在站点库里找一个站，返回 groups 里那条 {sid,name,domain,aliases} 或 None。

    先按原样主机名（含备用域名、ALIAS 表）找；找不到再按站点键口径找一次——
    配置里写 pt.luckpt.de、库里也是 pt.luckpt.de 但配置侧存的键是 luckpt.de 时，
    全靠这一步对上。主域名被两个站共用的（dmhy.org）不参与第二步，不会并错站。
    """
    key = str(host or "").strip().lower()
    if not key:
        return None
    groups, alias_map = _load_library()
    primary = alias_map.get(key) or alias_map.get(_norm_domain(key))
    if primary:
        entry = next((g for g in groups if g["domain"] == primary), None)
        if entry:
            return entry
    return _LIB_CACHE.get("canon", {}).get(site_domain_of(key))


def library_icon_ex(domain: str):
    """从站点库文件里取图标：返回 (bytes, mime, sid) 或 None。

    带上 sid 是为了让所有写入方用同一个来源标记 `repo:pre-dessert-sites/<sid>.png`：
    profile 侧以前自己拼 `repo:pre-dessert-sites/<域名>`，和这里写法不同，
    同一张图会被判成「变了」反复重写，图标版本号跟着跳。

    查找走 library_lookup：站点键（luckpt.de）也能对上库里按子域名入口
    （pt.luckpt.de）收录的站，这类站以前在图标同步里一律查不到库图。
    """
    entry = library_lookup(domain)
    if not entry:
        return None
    png = REPO_DIR / "site_favicon" / f"{entry['sid']}.png"
    try:
        content = png.read_bytes()
    except OSError:
        return None
    if not content or len(content) > MAX_ICON_BYTES:
        return None
    return content, "image/png", str(entry["sid"])


def library_icon(domain: str):
    """从站点库文件里取图标：返回 (bytes, mime) 或 None。"""
    hit = library_icon_ex(domain)
    return (hit[0], hit[1]) if hit else None


def _map_lookup(site_map: dict, domain: str):
    """在 domain → (sid, 库名) 表里查一个站，查不到再按站点键口径查一次。

    库里的域名常写子域名入口（pt.luckpt.de、zp.m-team.io），而配置侧存的是站点键
    （luckpt.de、m-team.io）；反过来，用户手写过 `domain = "pt.xxx"` 的配置又会带着
    子域名去查主域名口径的表。以前只有站名同步做了这一步，图标和适配比对直接
    `site_map.get(domain)`，于是这类站「站名跟得上库、图标永远是空白、适配变化也
    永远不报警」——三条链路对不上同一个站。
    """
    hit = site_map.get(domain)
    if hit:
        return hit
    canon = site_domain_of(domain)
    if canon and canon != domain:
        return site_map.get(canon)
    return None


def _used_sites() -> dict:
    """我们配置里在用的站点：domain → SiteModel。"""
    cfg = PTBrushConfig()
    return {site_key(s): s for s in (cfg.sites or []) if site_key(s)}


def _sync_icons(repo: Path, site_map: dict, used: dict) -> dict:
    """图标同步：库里有 128×128 的用库图，库里没有的站当场在线补抓 favicon。

    图标只由这一条在线流程负责补齐：库里有适配就取库图（更清晰），
    库里没收录 / 没配图标的站（比如只在小圈子里用的站）就走站点自己的
    favicon 在线抓一次入库，这样每个在用站点最终都有图标，不会出现「这站永远没图」。
    内容没变就不写库，避免每次刷新都把十几个站重写一遍。
    """
    filled, updated, same, missing = [], [], 0, []
    online = []
    icons_dir = repo / "site_favicon"
    for domain, site in used.items():
        hit = _map_lookup(site_map, domain)
        content = b""
        sid = ""
        if hit:
            sid = hit[0]
            png = icons_dir / f"{sid}.png"
            if png.exists():
                try:
                    content = png.read_bytes()
                except OSError:
                    content = b""
        if not content or len(content) > MAX_ICON_BYTES:
            # 库里没有可用图标：用站点在线抓到的 favicon 兜底（已有图标就不再抓）
            had_icon = site_store.has_icon(domain)
            try:
                from ptsite.profile import fetch_site_icon

                if fetch_site_icon(site):
                    if not had_icon and site_store.has_icon(domain):
                        online.append(f"{domain}←favicon")
                    continue
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[pre-dessert-sites] {domain} 在线补抓图标失败：{e}")
            missing.append(domain)
            continue
        record = site_store.icon_record(domain)
        cur = record.get("base64") or ""
        if cur:
            import base64

            try:
                cur_bytes = base64.b64decode(cur)
            except Exception:
                cur_bytes = b""
            if cur_bytes == content:
                same += 1
                continue
        changed = bool(cur)
        url = f"repo:pre-dessert-sites/{sid}.png"
        # 图标记录里的站名用当前配置里的名字：用户自定义过名字时显示他自己的叫法
        if site_store.save_icon(
                domain, getattr(site, "name", "") or hit[1], url, content, "image/png"):
            (updated if changed else filled).append(f"{domain}←{sid}")
        else:
            # save_icon 返回 False 表示没写进库（库被锁、磁盘满、域名空）：不能记成「已更新」，
            # 否则报告写着「图标更新 N 个」，页面上还是旧图或空白，下一个更新周期也不知道要再试。
            missing.append(domain)
    return {
        "filled": filled,
        "updated": updated,
        "same": same,
        "missing": missing,
        "online": online,
    }


def _sync_adapters(repo: Path, site_map: dict, used: dict) -> list:
    """把在用的适配文件存快照并对比上一版；返回变化摘要（不自动改代码）。"""
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    changed = []
    for domain in used:
        hit = _map_lookup(site_map, domain)
        if not hit:
            continue
        sid = hit[0]
        src = repo / "site_config" / "sites" / f"{sid}.json"
        if not src.exists():
            continue
        try:
            new_cfg = json.loads(src.read_text(encoding="utf-8"))
        except Exception:
            continue
        snap = SNAPSHOT_DIR / f"{domain}.json"
        old_cfg = None
        if snap.exists():
            try:
                old_cfg = json.loads(snap.read_text(encoding="utf-8"))
            except Exception:
                old_cfg = None
        if old_cfg is not None:
            paths = _flatten_diff(old_cfg, new_cfg)
            if paths:
                changed.append({
                    "domain": domain,
                    "adapter": sid,
                    "sections": _diff_summary(paths),
                    "paths": paths[:12],
                })
        # 原子替换：半截 JSON 会让下一轮把「解析失败」当成「从没有旧快照」，适配变化就漏报一次——
        # 而适配变化是站点抓取规则改动时唯一的预警。写不进去（磁盘满 / 权限）也只跳过这一站，
        # 不能让一次写盘失败把整轮更新标成失败（图标可能已经同步成功了）。
        try:
            snap_tmp = snap.with_name(f"{snap.name}.tmp-{uuid.uuid4().hex[:8]}")
            snap_tmp.write_text(json.dumps(new_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            snap_tmp.replace(snap)
        except OSError as e:
            logger.warning(f"[pre-dessert-sites] {domain} 适配快照写入失败（跳过该站）：{e}")
    return changed


def _write_report(payload: dict) -> None:
    """写更新报告（原子替换）。

    站点页会在每次打开时读这份报告判断「要不要后台补一次更新」，直接 write_text
    时读的一方可能读到半截 JSON：解析失败就当成「从没更新过」，于是刚更新完又触发
    一轮下载。先写临时文件再 replace，读到的要么是旧报告、要么是完整的新报告。
    """
    REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = REPORT_FILE.with_name(f"{REPORT_FILE.name}.tmp-{uuid.uuid4().hex[:8]}")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(REPORT_FILE)
    except OSError:
        # 临时文件写不了（磁盘满/权限）时退回直接写：报告本身不是关键数据
        try:
            tmp.unlink()
        except OSError:
            pass
        REPORT_FILE.write_text(text, encoding="utf-8")


def read_report() -> dict:
    try:
        return json.loads(REPORT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


_UPDATE_LOCK = threading.Lock()


def maybe_update_async(min_hours: float = 72, retry_hours: float = 6) -> bool:
    """打开站点页时顺带检查：距上次同步超过 min_hours 就后台跑一次。

    定时任务仍然兜底（长期不开页面的机器），这里是为了「库更新了、人也正好在看」时
    不用等下一周。retry_hours 防抖动：上次尝试失败也会留下时间戳，
    连续刷新页面不会反复触发下载。
    """
    now = datetime.now()
    report = read_report()
    try:
        last = datetime.strptime(str(report.get("time") or ""), "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        last = None
    # 上一次是失败的话，不该跟着「成功要隔 72 小时」的节奏等：一次临时断网
    # （GitHub 超时、解压失败）按 72 小时算，等于这周都不再试了，retry_hours 白写。
    # 成功（含 304 跳过）才用 min_hours，失败用 retry_hours。
    window = min_hours if report.get("ok") else retry_hours
    if last and (now - last).total_seconds() < window * 3600:
        return False
    try:
        tried = datetime.strptime(TRY_FILE.read_text(encoding="utf-8").strip(), "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        tried = None
    if tried and (now - tried).total_seconds() < retry_hours * 3600:
        return False
    if _UPDATE_LOCK.locked():
        return False
    try:
        TRY_FILE.parent.mkdir(parents=True, exist_ok=True)
        TRY_FILE.write_text(now.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    except OSError:
        pass
    threading.Thread(
        target=update_library, kwargs={"reason": "打开站点页触发"}, daemon=True
    ).start()
    return True


def update_library(reason: str = "计划任务") -> dict:
    """站点库更新的唯一入口：计划任务 / 启动首次同步 / 手动「立即更新」都走这里。

    三个入口共用 data/predessert 下的 main.zip 和解压目录，同一进程里并发跑会互相
    删掉对方正在解压或正在读的目录（表现为图标库忽然变空、报告写着解压失败）。
    所以这里用非阻塞锁：撞上了就直接返回「正在更新」，不排队也不覆盖对方的报告。
    """
    if not _UPDATE_LOCK.acquire(blocking=False):
        logger.info(f"[pre-dessert-sites] 已有一次更新在进行，本次跳过（{reason}）")
        return {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "reason": reason,
            "ok": False,
            "busy": True,
            "message": "已经有一次站点库更新在进行，本次跳过，稍后看结果即可",
            "seconds": 0,
        }
    try:
        return _do_update(reason)
    finally:
        _UPDATE_LOCK.release()


def _do_update(reason: str) -> dict:
    """下载 → 解压 → 同步图标 → 对比适配 → 写报告。整个流程失败不影响刷流。"""
    started = time.time()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    logger.info(f"[pre-dessert-sites] 开始更新（{reason}）")
    report = {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "reason": reason,
        "ok": False,
        "message": "",
        "seconds": 0,
    }
    try:
        zip_path = DATA_DIR / "main.zip"
        try:
            size = _download(zip_path)
        except _NotModified:
            report["ok"] = True
            report["skipped"] = True
            report["message"] = "上游站点库没有变化（条件请求命中 304），本次跳过下载与解压"
            logger.info(f"[pre-dessert-sites] {report['message']}")
            report["seconds"] = round(time.time() - started, 1)
            _write_report(report)
            return report
        report["zip_bytes"] = size

        # 解压后立刻删包：不再让 26 MiB 的 main.zip 常驻，需要时会自动重下
        try:
            _extract(zip_path, REPO_DIR)
        finally:
            # 解压失败（包是坏的）也要把包删掉，否则 26 MiB 会一直躺到下次成功为止
            try:
                zip_path.unlink()
            except OSError:
                pass

        site_map = _site_map(REPO_DIR)
        report["repo_sites"] = len(list((REPO_DIR / "site_config" / "sites").glob("*.json")))

        # 站名先同步（紧跟库里的中文名），再算「在用的站点」：图标记录里写的是站点
        # 当前名字，拿改名前的 SiteModel 会把旧名写进图标行；更麻烦的是内容没变时
        # save_icon 直接返回不动那一行，旧名字就永远停在那里了。
        try:
            report["names_updated"] = _sync_names(site_map)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[pre-dessert-sites] 站名同步异常（跳过）：{e}")
            report["names_updated"] = []
        used = _used_sites()
        report["matched_sites"] = len([d for d in used if _map_lookup(site_map, d)])
        icons = _sync_icons(REPO_DIR, site_map, used)
        report["icons"] = icons
        try:
            report["icon_retry"] = site_store.icon_retry_report()
        except Exception:  # noqa: BLE001
            report["icon_retry"] = {}
        adapters = _sync_adapters(REPO_DIR, site_map, used)
        report["adapters_changed"] = adapters

        report["ok"] = True
        # 注意：这些数字要先算出来再用，不能把带引号的表达式塞进外层 f-string ——
        # 运行镜像是 Python 3.10，f-string 里不能嵌套同引号的表达式（3.12 才允许）。
        online_n = len(icons.get("online") or [])
        missing_n = len(icons["missing"])
        extra = ""
        if online_n:
            extra += f"、库里没有而在线补抓 {online_n}"
        if missing_n:
            extra += f"、仍缺 {missing_n}"
        names_n = len(report.get("names_updated") or [])
        if names_n:
            extra += f"、站名跟随库更新 {names_n} 个"
        msg = (
            f"库内站点 {report['repo_sites']} 个，命中我们用到的 {report['matched_sites']} 个；"
            f"图标新增 {len(icons['filled'])}、更新 {len(icons['updated'])}、未变 {icons['same']}{extra}；"
            f"适配变化 {len(adapters)} 个"
        )
        report["message"] = msg
        logger.info(f"[pre-dessert-sites] 更新完成：{msg}")
        for item in adapters:
            logger.warning(
                f"[pre-dessert-sites] {item['domain']}（{item['adapter']}）适配有变化："
                f"{', '.join(item['sections'])} —— 若该站账号数据抓取异常，检查这里的解析规则"
            )
        for domain in icons.get("online") or []:
            logger.info(f"[pre-dessert-sites] 库里没有适配，已在线补抓图标：{domain}")
        for domain in icons["missing"]:
            logger.warning(f"[pre-dessert-sites] {domain} 图标还没拿到（库里没适配、favicon 也没抓到），下次更新会再试")
    except Exception as e:  # 网络/解压/写库失败都不该影响刷流
        report["message"] = f"{type(e).__name__}: {e}"[:200]
        logger.warning(f"[pre-dessert-sites] 更新失败：{report['message']}")
    report["seconds"] = round(time.time() - started, 1)
    _write_report(report)
    return report
