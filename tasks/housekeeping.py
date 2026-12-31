#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""磁盘自清理：运行日志 / 海报缓存 / 备份包 / 站点库快照，外加 WAL 检查点。

这些都挂在 data 目录下，而且天生"只增不减"，只是长胖的速度差很多：
日志约 60MiB/天（loguru 按十进制 10 MB 一滚，实测 4 小时一个），备份包约 25MiB/次，海报缓存几十 KB/次，
站点库快照 10KiB 级。分开各占一个调度槽没意义，统一放进每天 03:39 的一个任务里，
跑完汇总成一行日志，既能兜住 loguru 自己的 retention，也不依赖某个业务任务有没有在跑。

阈值是按容器里的实测体积估的（db 早期 111MiB，2026-12 已涨到 352MiB 并继续长；日志单个 9.6MiB、海报 62 个文件 2.4MiB）：
- 日志 3 天            ≈ 18 个文件 / 170MiB，够覆盖一个周末的排障窗口
- 海报缓存 30 天 / 200 MiB 上限，正常永远碰不到上限，只是防它哪天被刷爆
- 备份包 14 天 / 至少留 1 份，和 api_backup.KEEP_BACKUPS 一起封顶（单份跟库同量级，实测 ~100 MiB，5 份约 500 MiB）
- 站点库快照留最近 10 份，纯属别让目录无限长
- WAL 超过 32 MiB 就截断（实测涨到过 40 MiB），省下这块虚占
"""
import time
from datetime import datetime
from pathlib import Path
from typing import Dict

from loguru import logger

from db import database
from paths import data_dir

# 日志：跟 main.py 里 loguru 的 retention 保持一致，这里只是兜底（日志不再轮转时也能清）
LOG_KEEP_DAYS = 3
# 海报缓存（cache/poster/*.img）：30 天没被再访问过就删，另设总量上限
POSTER_KEEP_DAYS = 30
POSTER_MAX_MIB = 200
# 备份包（backups/*.zip）：14 天过期，但至少留最新一份，避免用户一份备份都没有
BACKUP_KEEP_DAYS = 14
BACKUP_MIN_KEEP = 1
# 站点库快照（predessert/snapshots/*.json）：每站一份、同步时原地覆盖，
# 所以按「只清已删除站点」处理，不设份数上限（见 purge_snapshots）
# SQLite WAL：超过这个体积就做一次 TRUNCATE 检查点
WAL_TRIGGER_MIB = 32


def _mib(size: int) -> float:
    return round(size / 1024 / 1024, 1)


def _older_than(path: Path, days: int) -> bool:
    try:
        return (time.time() - path.stat().st_mtime) > days * 86400
    except OSError:
        return False


def _mtime(path: Path) -> float:
    """取修改时间；文件刚好被别的进程删掉/换掉时给 0，别让整轮清理因为一行排序崩掉。"""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _is_file(path: Path) -> bool:
    """glob 出来的路径可能刚好被别的进程删掉，is_file() 会抛 OSError，这里统一吞掉。"""
    try:
        return path.is_file()
    except OSError:
        return False


def _unlink(path: Path) -> int:
    """删一个文件，返回释放的字节数；失败只记日志不抛，别让一个坏文件挡住整轮清理。"""
    try:
        size = path.stat().st_size
        path.unlink()
        return size
    except OSError as e:
        logger.warning(f"清理 {path.name} 失败: {e}")
        return 0


def purge_logs(keep_days: int = LOG_KEEP_DAYS) -> Dict[str, float]:
    """清掉过期的轮转日志；正在写的 ptbrush.log 永远不动。"""
    freed, count = 0, 0
    for p in data_dir().glob("ptbrush*.log*"):
        if p.name == "ptbrush.log" or not _is_file(p):
            continue
        if _older_than(p, keep_days):
            size = _unlink(p)
            if size:
                freed += size
                count += 1
    return {"files": count, "mib": _mib(freed)}


def purge_poster_cache(keep_days: int = POSTER_KEEP_DAYS, max_mib: int = POSTER_MAX_MIB) -> Dict[str, float]:
    """海报缓存：先按 30 天过期，再按总量上限淘汰最旧的。"""
    folder = data_dir() / "cache" / "poster"
    if not folder.exists():
        return {"files": 0, "mib": 0.0}
    files = [p for p in folder.glob("*.img") if _is_file(p)]
    freed, count = 0, 0
    alive = []
    for p in files:
        if _older_than(p, keep_days):
            size = _unlink(p)
            if size:
                freed += size
                count += 1
        else:
            alive.append(p)

    total = 0
    for p in alive:
        try:
            total += p.stat().st_size
        except OSError:
            continue
    if total > max_mib * 1024 * 1024:
        alive.sort(key=_mtime)
        limit = max_mib * 1024 * 1024
        for p in alive:
            if total <= limit:
                break
            try:
                size = p.stat().st_size
            except OSError:
                continue
            _unlink(p)
            if p.exists():      # 删失败就别把 total 算掉，否则会多删后面的文件
                continue
            total -= size
            freed += size
            count += 1
    return {"files": count, "mib": _mib(freed)}


def purge_backups(keep_days: int = BACKUP_KEEP_DAYS, min_keep: int = BACKUP_MIN_KEEP) -> Dict[str, float]:
    """备份包：过期就删，但至少保留最新的一份。"""
    folder = data_dir() / "backups"
    if not folder.exists():
        return {"files": 0, "mib": 0.0}
    files = sorted((p for p in folder.glob("*.zip") if _is_file(p)),
                   key=_mtime, reverse=True)
    freed, count = 0, 0
    for p in files[min_keep:]:
        if _older_than(p, keep_days):
            size = _unlink(p)
            if size:
                freed += size
                count += 1
    return {"files": count, "mib": _mib(freed)}


def purge_snapshots() -> Dict[str, float]:
    """站点库快照只清「已经不在配置里的站点」。

    这里的快照是「每站一份、每次同步原地覆盖」（predessert._sync_adapters 写
    snapshots/<域名>.json），历史版本并不留多份。以前按「留最近 10 份」删，
    用了 10 个以上站点的用户会被删掉一部分站的比对基线，下次同步时没有旧版可比，
    适配规则明明变了也报「无变化」——等于静默失去变更提醒。所以改成按站点列表清理：
    站点删掉后快照才会被回收，配置读不到就一个都不删。
    """
    folder = data_dir() / "predessert" / "snapshots"
    if not folder.exists():
        return {"files": 0, "mib": 0.0}
    try:
        from config.config import PTBrushConfig, site_key

        used = {site_key(s) for s in (PTBrushConfig().sites or []) if site_key(s)}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"站点库快照清理跳过（读不到站点配置）：{e}")
        return {"files": 0, "mib": 0.0}
    if not used:
        return {"files": 0, "mib": 0.0}
    freed, count = 0, 0
    for p in folder.glob("*.json"):
        if p.stem in used or not _is_file(p):
            continue
        size = _unlink(p)
        if size:
            freed += size
            count += 1
    return {"files": count, "mib": _mib(freed)}


def checkpoint_wal(trigger_mib: int = WAL_TRIGGER_MIB) -> bool:
    """WAL 涨过 32MiB 就做一次 TRUNCATE 检查点，把文件收回去。

    必须看 PRAGMA 的返回值：SQLite 返回 (busy, log_frames, checkpointed_frames)，
    busy=1 表示还有别的连接占着库（网页正在读仪表盘、或某个任务持着读事务）——
    这时 TRUNCATE 一个页面都截不了，wal 文件还是原来那么大。以前只要 SQL 没抛异常
    就返回 True，日志写「WAL 已截断」，可文件体积一点没变，排查磁盘占用时对不上账。
    """
    wal = data_dir() / "ptbrush.db-wal"
    try:
        if not wal.exists() or wal.stat().st_size < trigger_mib * 1024 * 1024:
            return False
        cur = database.execute_sql("PRAGMA wal_checkpoint(TRUNCATE);")
        row = cur.fetchone() if cur is not None else None
        busy = 0
        if row:
            try:
                busy = int(row[0] or 0)
            except (TypeError, ValueError):
                busy = 0
        if busy:
            logger.info("WAL 这轮没能截断：还有连接占着数据库，等下一轮 03:39 再试")
            return False
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"WAL 检查点失败（下次再试）: {e}")
        return False


def purge_orphan_files(min_age_seconds: int = 1800) -> Dict[str, float]:
    """每日对账一次「刷流保存目录 ↔ 下载器条目」，删掉 qB 里已经没有条目的数据。

    qB 的「删种同时删文件」是尽力而为：文件被占用（校验、刮削、硬链接正在写）时它会
    删掉条目却留下文件；用户在下载器界面上手删时没勾选「同时删除文件」也会留下。
    条目没了、文件还在，这些数据再也不会被任何规则命中，只能一直占盘。

    这里只走「确认无对应条目 + 落盘超过 min_age_seconds」的那批；任何一台下载器
    查不全（种子列表读不到）就整台跳过，宁可不删也不猜。
    """
    try:
        from tasks.services import build_qb_clients
        from config.config import PTBrushConfig
    except Exception as e:  # noqa: BLE001
        logger.warning(f"孤儿数据对账：模块加载失败，跳过: {e}")
        return {"files": 0, "mib": 0.0, "error": str(e)}

    try:
        clients, _by_alias, failures = build_qb_clients(PTBrushConfig())
    except Exception as e:  # noqa: BLE001
        logger.warning(f"孤儿数据对账：建下载器客户端失败，跳过: {e}")
        return {"files": 0, "mib": 0.0, "error": str(e)}
    if not clients:
        logger.info("孤儿数据对账：没有可用下载器，跳过")
        return {"files": 0, "mib": 0.0}

    deleted, freed, skipped_fresh, errors = 0, 0, 0, []
    try:
        for qb in clients:
            scan = qb.orphan_files(min_age_seconds=min_age_seconds)
            if scan.get("error"):
                errors.append(f"{scan.get('alias', '')}: {scan['error']}")
                continue
            targets = [it["path"] for it in scan.get("items") or [] if not it.get("fresh")]
            skipped_fresh += len(scan.get("items") or []) - len(targets)
            if not targets:
                continue
            res = qb.delete_orphan_files(targets, min_age_seconds=min_age_seconds)
            if res.get("error"):
                errors.append(f"{res.get('alias', '')}: {res['error']}")
                continue
            deleted += res.get("deleted", 0)
            freed += int(res.get("size") or 0)
            if res.get("failed"):
                errors.append(f"{res.get('alias', '')}: {len(res['failed'])} 条删不掉")
    finally:
        for c in clients:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass

    if deleted:
        logger.info(
            f"孤儿数据对账：删除 {deleted} 条（qB 里没有对应条目），释放 {freed / 1024 ** 3:.2f} GiB"
        )
    if errors:
        logger.warning("孤儿数据对账：" + "；".join(errors[:5]))
    return {
        "files": deleted,
        "mib": round(freed / 1024 / 1024, 1),
        **({"skipped_fresh": skipped_fresh} if skipped_fresh else {}),
        **({"error": "；".join(errors[:5])} if errors else {}),
    }


def purge_stale_files() -> Dict[str, Dict[str, float]]:
    """每日清理入口：日志 / 海报缓存 / 备份包 / 站点库快照 / 孤儿数据 + WAL 检查点。"""
    started = datetime.now()

    def _one(name, fn):
        # 单项失败（权限、文件被别人换掉…）不许拖累其余几项，也不许连 WAL 都不截
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"磁盘清理：{name} 这一项失败，其余照常: {e}")
            return {"files": 0, "mib": 0.0, "error": str(e)}

    result = {
        "logs": _one("日志", purge_logs),
        "poster_cache": _one("海报缓存", purge_poster_cache),
        "backups": _one("备份包", purge_backups),
        "snapshots": _one("站点库快照", purge_snapshots),
        "orphans": _one("孤儿数据", purge_orphan_files),
    }
    wal_done = checkpoint_wal()
    total_files = sum(v.get("files", 0) for v in result.values())
    total_mb = round(sum(v.get("mib", 0.0) for v in result.values()), 1)
    failed = [k for k, v in result.items() if v.get("error")]
    detail = " / ".join(f"{k} {v['files']}个{v['mib']}MiB" for k, v in result.items() if v.get("files"))
    logger.info(
        f"磁盘清理完成（{started.strftime('%H:%M')}）：释放 {total_mb}MiB（{total_files} 个文件）"
        + (f"，{detail}" if detail else "，无过期文件")
        + (f"，失败项 {','.join(failed)}" if failed else "")
        + ("，WAL 已截断" if wal_done else "")
    )
    return result

