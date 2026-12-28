"""备份与恢复。

  GET  /api/backup/info      备份范围（会打包哪些文件）、历史备份列表
  GET  /api/backup/export    打包并下载（config.toml + ptbrush.db + 其它状态 json）
  POST /api/backup/import    上传备份包并恢复（导入前自动备份当前数据，导入后需重启生效）
  POST /api/backup/restart   重启进程（容器依赖 restart 策略，Windows 便携版自启）

备份包结构（zip）：
  meta.json     版本 / 导出时间 / 文件清单
  config.toml   站点、下载器、刷流、Web、CookieCloud 等全部配置
  ptbrush.db    站点账号快照、统计、图标、种子与删种记录（VACUUM 快照，一致导出）
  search.json   搜片站点开关与 TMDB 配置
  ptlist_cache.json  PT 站点名字缓存（可选）
日志、升级包、历史备份不进包。
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file
from loguru import logger

try:
    import tomllib  # py3.11+
except ImportError:  # pragma: no cover
    import tomli as tomllib  # type: ignore

from paths import data_dir
from version import get_version
from web.auth import login_required

api_backup_bp = Blueprint("api_backup", __name__)

BACKUP_PREFIX = "ptbrush-backup"
MAX_IMPORT_BYTES = 300 * 1024 * 1024     # 上传包上限
MAX_UNPACK_BYTES = 800 * 1024 * 1024     # 解压后总大小上限
# data/backups 里最多留几份。体积跟库同量级（实测库 352 MiB 时单份约 100 MiB），
# 5 份约 500 MiB；这是上限不是常态，housekeeping 还会把超过 14 天的清掉。
KEEP_BACKUPS = 5


def _db_path() -> Path:
    return data_dir() / "ptbrush.db"


def _backup_dir() -> Path:
    path = data_dir() / "backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _collect_files() -> list:
    """data 目录里要进备份的文件：日志、升级包、历史备份、sqlite 临时文件都不带。"""
    root = data_dir()
    rows = []
    for p in root.iterdir():
        if not p.is_file():
            continue
        if p.name.startswith("ptbrush.db"):      # 数据库单独走 VACUUM 快照
            continue
        if p.name.startswith("ptbrush.log") or p.suffix == ".log":
            continue
        if p.suffix in (".part", ".tmp", ".lock"):
            continue
        rows.append(p)
    return sorted(rows, key=lambda x: x.name)


def _vacuum_into(src: Path, dest: Path) -> None:
    """SQLite 一致性快照：VACUUM INTO 会等写完并生成一份可独立打开的库。"""
    con = sqlite3.connect(str(src))
    try:
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:  # noqa: BLE001
            pass
        quoted = str(dest).replace("'", "''")
        con.execute(f"VACUUM INTO '{quoted}'")
    finally:
        con.close()


def _backup_api_into(src: Path, dest: Path) -> None:
    """SQLite 在线备份 API：VACUUM INTO 用不了时的一致性快照。

    以前这里直接 `zf.write(主库文件)`。WAL 模式下（本项目 `journal_mode=wal`、
    `wal_autocheckpoint=10000`）已提交的数据先落在 `-wal` 里，主库文件可能长时间还是旧的：
    实测新建的库里插了行、`-wal` 有 386 KiB，裸拷主库拿出来连 `brushaddlog` 这张表都不存在。
    于是「数据库快照失败 → 改用直接拷贝」这条路导出的备份看着成功，导入时却被判成
    「不像是 PTBrush 的数据库」，或者干脆是几天前的旧状态 —— 假成功比失败更糟。
    backup API 会自己处理 WAL，产出的文件同样能独立打开。
    """
    src_con = sqlite3.connect(str(src), timeout=10)
    try:
        dst_con = sqlite3.connect(str(dest))
        try:
            src_con.backup(dst_con)
        finally:
            dst_con.close()
    finally:
        src_con.close()


def _zip_size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0


def write_backup(dest: Path, reason: str = "manual") -> dict:
    """把当前数据打进 dest（zip），返回 meta。"""
    files = []
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        db = _db_path()
        if db.exists():
            with tempfile.TemporaryDirectory(prefix="ptbrush-snap-") as td:
                snap = Path(td) / "ptbrush.db"
                try:
                    _vacuum_into(db, snap)
                    zf.write(snap, "ptbrush.db")
                    files.append({"name": "ptbrush.db", "size": snap.stat().st_size})
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"VACUUM 快照失败，改用 SQLite 在线备份：{e}")
                    try:
                        _backup_api_into(db, snap)
                        zf.write(snap, "ptbrush.db")
                        files.append({"name": "ptbrush.db", "size": snap.stat().st_size})
                    except Exception as e2:  # noqa: BLE001
                        # 最后兜底：裸拷主库。WAL 模式下可能丢掉还在 -wal 里没落盘的写入，
                        # 必须留一条 error 级别的日志，别让它静默变成「看起来成功的旧备份」。
                        logger.error(f"数据库在线备份也失败，只能裸拷主库（可能丢最新数据）：{e2}")
                        zf.write(db, "ptbrush.db")
                        files.append({"name": "ptbrush.db", "size": db.stat().st_size})
        for p in _collect_files():
            # 打包期间文件被清掉（后台清理 / 用户手动删）不该让整次导出 500，
            # 少一个状态文件比导不出来强。
            try:
                zf.write(p, p.name)
            except OSError as e:
                logger.warning(f"备份时跳过读不到的文件：{p.name}（{e}）")
                continue
            files.append({"name": p.name, "size": _zip_size(p)})

        meta = {
            "app": "ptbrush",
            "version": get_version(),
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "reason": reason,
            "files": files,
        }
        zf.writestr("meta.json", json.dumps(meta, ensure_ascii=False, indent=2))
    meta["archive"] = dest.name
    meta["archive_size"] = _zip_size(dest)
    return meta


def _backup_rows() -> list:
    """data/backups 下的 zip，按修改时间新→旧；读不到 stat 的（刚好被删）直接跳过。"""
    rows = []
    for p in _backup_dir().glob("*.zip"):
        try:
            st = p.stat()
        except OSError:
            continue
        rows.append((st.st_mtime, p))
    rows.sort(key=lambda x: x[0], reverse=True)
    return rows


def _prune_backups() -> None:
    for _mtime, p in _backup_rows()[KEEP_BACKUPS:]:
        try:
            p.unlink()
        except OSError:
            pass


def _list_backups() -> list:
    rows = []
    for mtime, p in _backup_rows()[:KEEP_BACKUPS]:
        rows.append({
            "name": p.name,
            "size": _zip_size(p),
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)),
        })
    return rows


@api_backup_bp.route("/api/backup/info", methods=["GET"])
@login_required
def backup_info():
    files = []
    db = _db_path()
    if db.exists():
        files.append({"name": "ptbrush.db", "size": _zip_size(db), "desc": "站点账号快照 / 统计 / 图标 / 种子记录"})
    for p in _collect_files():
        files.append({"name": p.name, "size": _zip_size(p), "desc": ""})
    return jsonify({
        "version": get_version(),
        "data_dir": str(data_dir()),
        "files": files,
        "backups": _list_backups(),
    })


@api_backup_bp.route("/api/backup/export", methods=["GET"])
@login_required
def backup_export():
    name = f"{BACKUP_PREFIX}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    dest = _backup_dir() / name
    try:
        meta = write_backup(dest, reason="export")
    except Exception as e:  # noqa: BLE001
        logger.exception("导出备份失败")
        # 失败时 dest 是个半截 zip：留着的话 `_list_backups` 会把它当成一份可用备份
        # 显示出来（它还是最新的一份，`_prune_backups` 也会保它），用户下载回来导入
        # 只会得到「不是有效的 zip」。打包失败就当场删掉，别让坏包混进备份列表。
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        return jsonify({"error": f"打包失败：{e}"}), 500
    _prune_backups()
    logger.info(f"已导出备份 {name}（{meta['archive_size'] // 1024} KiB，{len(meta['files'])} 个文件）")
    return send_file(
        str(dest),
        mimetype="application/zip",
        as_attachment=True,
        download_name=name,
        max_age=0,
    )


def _safe_extract(zf: zipfile.ZipFile, dest: Path, limit: int = MAX_UNPACK_BYTES) -> list:
    """按白名单解压到 dest；拒绝绝对路径和 .. 越界，并按实际写出量卡总量（防伪造 size 的压缩包）。"""
    names = []
    written = 0
    root = dest.resolve()
    for info in zf.infolist():
        name = info.filename
        if not name or name.endswith("/"):
            continue
        parts = Path(name).parts
        if name.startswith("/") or name.startswith("\\") or ".." in parts:
            raise ValueError(f"备份包里有非法路径：{name}")
        target = dest / name
        # Windows 上 "C:/x" 这种带盘符的名字是绝对路径，dest / name 会直接跳出 dest；
        # 光靠上面的前缀和 ".." 检查挡不住，这里按解析后的真实路径再确认一次。
        try:
            target.resolve().relative_to(root)
        except (ValueError, OSError):
            raise ValueError(f"备份包里有非法路径：{name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as out:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                written += len(chunk)
                if written > limit:
                    raise ValueError(f"解压后超过 {limit // 1048576} MiB，拒绝导入")
                out.write(chunk)
        names.append(name)
    return names


# 备份包里除 config.toml / ptbrush.db 之外，允许覆盖进 data 目录的「状态文件」后缀。
# 白名单而不是黑名单：防止有人把 .py / .sh / .so 之类的文件塞进备份包，一次导入
# 就往数据目录里落一个可执行文件（数据目录在容器里是挂载盘，别的地方可能会执行它）。
_ALLOWED_EXTRA_SUFFIXES = {".json", ".toml", ".txt", ".yaml", ".yml"}
_REQUIRED_DB_TABLES = {"torrent", "seedmeta"}


def _validate_backup_db(path: Path) -> None:
    """确认备份包里的 ptbrush.db 是个能打开的 PTBrush 库。

    导入是「直接覆盖线上库」，一旦拷进去的是半截文件 / 别的程序的库，
    重启后程序起不来，而那时已经没法从页面里把导入前的自动备份恢复回去。
    所以覆盖之前先只读打开做一次 quick_check，并核对关键表是否存在。
    """
    if not path.exists():
        return
    try:
        con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"备份里的 ptbrush.db 打不开：{e}") from e
    try:
        try:
            rows = [str(r[0]) for r in con.execute("PRAGMA quick_check").fetchall()]
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"备份里的 ptbrush.db 校验失败：{e}") from e
        if rows and rows != ["ok"]:
            raise ValueError(f"备份里的 ptbrush.db 已损坏：{rows[0]}")
        try:
            tables = {str(r[0]) for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"备份里的 ptbrush.db 读不出表结构：{e}") from e
        missing = sorted(_REQUIRED_DB_TABLES - tables)
        if missing:
            raise ValueError(
                "备份里的 ptbrush.db 不像是 PTBrush 的数据库（缺少表：" + "、".join(missing) + "）"
            )
    finally:
        con.close()


@api_backup_bp.route("/api/backup/import", methods=["POST"])
@login_required
def backup_import():
    upload = request.files.get("file")
    if upload is None:
        return jsonify({"error": "请选择备份文件（.zip）"}), 400

    tmp = Path(tempfile.mkdtemp(prefix="ptbrush-import-"))
    zf = None
    # 上传先流式落到临时文件再读：原来 upload.read() 会把整个包（上限 300 MiB）
    # 一次性读进内存，小内存机器上导入一次就可能被 OOM 杀掉。
    upload_path = tmp / "upload.zip"
    unpack_dir = tmp / "unpack"
    try:
        upload.save(str(upload_path))
        size = upload_path.stat().st_size
        if not size:
            return jsonify({"error": "备份文件是空的"}), 400
        if size > MAX_IMPORT_BYTES:
            return jsonify({"error": f"备份文件超过 {MAX_IMPORT_BYTES // 1048576} MiB，拒绝导入"}), 400

        try:
            zf = zipfile.ZipFile(str(upload_path))
        except Exception:  # noqa: BLE001
            return jsonify({"error": "不是有效的 zip 备份包"}), 400
        # 注意：zf 要在 finally 里关。Windows 上一个开着的文件句柄会让下面的
        # rmtree(tmp) 删不掉临时目录（ignore_errors 把错误吞掉），反复导入会攒下磁盘垃圾。

        infos = zf.infolist()
        unpack_total = sum(max(0, i.file_size) for i in infos)
        if unpack_total > MAX_UNPACK_BYTES:
            return jsonify({"error": "解压后超过 800 MiB，拒绝导入"}), 400

        names = {i.filename for i in infos if not i.filename.endswith("/")}
        if "config.toml" not in names:
            return jsonify({"error": "这个包里没有 config.toml，不像是 PTBrush 的备份"}), 400

        try:
            extracted = _safe_extract(zf, unpack_dir)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

        # 1) 校验备份里的配置能解析（按备份里的字典校验，不是按当前磁盘上的配置）
        from config.config import validate_config_dict

        try:
            cfg_text = (unpack_dir / "config.toml").read_bytes()
            cfg_dict = tomllib.loads(cfg_text.decode("utf-8"))
            validate_config_dict(cfg_dict)
        except Exception as e:  # noqa: BLE001
            return jsonify({"error": f"备份里的 config.toml 不合法：{e}"}), 400

        # 1.5) 数据库要先确认能打开、表齐全，再谈覆盖：覆盖完再发现坏了就只能进容器手改了
        try:
            _validate_backup_db(unpack_dir / "ptbrush.db")
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

        # 2) 导入前先把当前数据整体备份一份
        auto_name = f"{BACKUP_PREFIX}-auto-before-import-{time.strftime('%Y%m%d-%H%M%S')}.zip"
        auto_path = _backup_dir() / auto_name
        try:
            write_backup(auto_path, reason="before-import")
            logger.info(f"导入前已自动备份当前数据：{auto_name}")
            # 自动备份也要走保留策略：以前只在手动导出时清理，反复导入会把 data/backups 撑爆
            _prune_backups()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"导入前自动备份失败（继续导入）：{e}")
            # 同上：失败留下的半截包会被当成「导入前自动备份」，真出问题时拿它回滚
            # 才发现是坏包。删掉更诚实——这一步本来就在失败分支里。
            try:
                auto_path.unlink(missing_ok=True)
            except OSError:
                pass
            auto_name = ""

        # 2.5) 替换前先记下这台机器当前的登录凭据。备份是「站点 / 刷流 / 下载器」的配置快照，
        # 但 [web].password 是打开这台机器的钥匙：整份覆盖会把密码换成备份里那份
        # （导入很久以前的备份就是旧密码，导入别人的备份包就是别人的密码），
        # secret_key 一起被换掉还会让当前会话全部失效——用户当场被踢回登录页，
        # 又不知道旧密码，只能去容器里 --reset-password 才能回来。
        # 所以只保留 password / secret_key 两项，[web] 的其它设置照备份恢复。
        try:
            from web.config_io import read_raw

            keep_web = {
                k: v
                for k, v in ((read_raw().get("web") or {}).items())
                if k in ("password", "secret_key")
            }
        except Exception as e:  # noqa: BLE001
            logger.warning(f"导入前读取当前登录凭据失败，按备份原样导入：{e}")
            keep_web = None

        # 3) 关闭数据库连接后替换文件（Windows 下打开着的 db 是换不掉的）
        db_closed = False
        try:
            from db import database

            database.close()
            db_closed = True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"关闭数据库连接失败：{e}")

        replaced = []
        root = data_dir()
        applied = []        # 已替换成功的目标文件名，失败时按这份清单回滚

        def _put(src: Path, dst: Path) -> None:
            # 先写同目录临时文件再 os.replace：中途磁盘满 / 进程被杀时，
            # 目标文件要么是旧的要么是新的，不会留下一份半截的 config.toml
            # （半截 toml 会让程序下次启动直接解析失败）。
            tmp_dst = dst.with_name(dst.name + ".import-tmp")
            try:
                shutil.copy2(src, tmp_dst)
                os.replace(tmp_dst, dst)
            finally:
                if tmp_dst.exists():
                    try:
                        tmp_dst.unlink()
                    except OSError:
                        pass
            applied.append(dst.name)

        try:
            _put(unpack_dir / "config.toml", root / "config.toml")
            replaced.append("config.toml")

            src_db = unpack_dir / "ptbrush.db"
            if src_db.exists():
                for suffix in ("-wal", "-shm", "-journal"):
                    (root / f"ptbrush.db{suffix}").unlink(missing_ok=True)
                _put(src_db, _db_path())
                replaced.append("ptbrush.db")

            for name in extracted:
                if name in ("config.toml", "ptbrush.db", "meta.json"):
                    continue
                if "/" in name:
                    continue
                # 数据库的 wal/shm/journal 混进来会和刚换的 db 打架，直接跳过
                if name.startswith("ptbrush.db"):
                    continue
                if Path(name).suffix.lower() not in _ALLOWED_EXTRA_SUFFIXES:
                    logger.warning(f"备份包里这个文件不是状态文件，跳过：{name}")
                    continue
                _put(unpack_dir / name, root / name)
                replaced.append(name)
        except Exception as e:  # noqa: BLE001
            logger.exception("导入替换阶段出错，尝试回滚")
            rolled = False
            restored: list = []
            unrestored: list = []
            if auto_name and auto_path.exists():
                try:
                    with tempfile.TemporaryDirectory(prefix="ptbrush-rollback-") as td2:
                        with zipfile.ZipFile(auto_path) as bz:
                            _safe_extract(bz, Path(td2))
                        for name in applied:
                            src2 = Path(td2) / name
                            if not src2.exists():
                                # 导入前不存在这个状态文件（是这次导入新加进来的），
                                # 自动备份里自然没有它的副本，回滚时补不回去，必须如实上报
                                unrestored.append(name)
                                continue
                            if name.startswith("ptbrush.db"):
                                for suffix in ("-wal", "-shm"):
                                    (root / f"ptbrush.db{suffix}").unlink(missing_ok=True)
                            tmp_rb = root / (name + ".rollback-tmp")
                            shutil.copy2(src2, tmp_rb)
                            os.replace(tmp_rb, root / name)
                            restored.append(name)
                    rolled = bool(restored)
                    logger.warning(
                        f"导入失败，已用 {auto_name} 回滚 {len(restored)} 个文件"
                        + (f"，{len(unrestored)} 个没有导入前副本：{', '.join(unrestored[:5])}" if unrestored else "")
                    )
                except Exception as e2:  # noqa: BLE001
                    logger.error(f"回滚失败，数据可能不一致：{e2}")
            if not applied:
                note = "，本次没有文件被替换，数据未改动"
            elif rolled and not unrestored:
                note = "，已回滚到导入前数据"
            elif rolled:
                note = (
                    "，已回滚 %d 个文件；另有 %d 个文件在导入前不存在或没进自动备份，"
                    "无法回滚（%s），请手动检查"
                    % (len(restored), len(unrestored), "、".join(unrestored[:5]))
                )
            else:
                note = "，请手动恢复备份"
            return jsonify({
                "error": f"替换文件失败：{e}" + note,
                "replaced": replaced,
                "rolled_back": restored,
                "not_rolled_back": unrestored,
            }), 500

        # 3.5) 把当前登录凭据写回新配置（见 2.5 的理由）。这一步失败不影响导入本身：
        # 各文件已经替换好了，只是登录设置跟着备份走了一趟，提示一下让用户留意即可。
        login_kept = False
        if keep_web is not None:
            try:
                from web.config_io import atomic_write, locked_update

                def _restore_web(raw):
                    web = dict(raw.get("web") or {})
                    for key in ("password", "secret_key"):
                        if key in keep_web:
                            web[key] = keep_web[key]
                        else:
                            # 当前就没设密码 / 没有 key：不能让备份把它带回来
                            web.pop(key, None)
                    raw["web"] = web
                    atomic_write(raw)

                locked_update(_restore_web)
                login_kept = True
                logger.info("导入备份：已保留当前的 Web 登录密码与 secret_key（[web] 其它设置按备份恢复）")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"导入备份：恢复当前登录凭据失败（登录设置已变成备份里的值）：{e}")

        # 4) 清缓存；调度器里的站点对象要重启才会重新加载
        try:
            from ptsite.profile import clear_cache
            from ptsite import throttle

            clear_cache()
            throttle.reset()
        except Exception:  # noqa: BLE001
            pass

        if db_closed:
            try:
                from db import database

                database.connection()
            except Exception:  # noqa: BLE001
                pass
    finally:
        if zf is not None:
            try:
                zf.close()
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(tmp, ignore_errors=True)

    logger.info(f"已导入备份：替换 {len(replaced)} 个文件（{', '.join(replaced)}）")
    return jsonify({
        "ok": True,
        "need_restart": True,
        "replaced": replaced,
        "auto_backup": auto_name,
        # 前端据此提示「登录密码没被备份里的值替换」
        "login_kept": bool(login_kept),
        "message": "配置已导入，重启 PTBrush 后全部生效"
                   + ("；Web 登录密码与密钥保持当前不变" if login_kept else ""),
    })


def _restart_process() -> None:
    time.sleep(0.8)
    try:
        if getattr(sys, "frozen", False) and sys.platform == "win32":
            subprocess.Popen([sys.executable], close_fds=True, cwd=str(Path(sys.executable).parent))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"重启前拉起新进程失败：{e}")
    logger.info("按用户请求重启进程")
    os._exit(0)


@api_backup_bp.route("/api/backup/restart", methods=["POST"])
@login_required
def backup_restart():
    """重启进程。容器里依赖 --restart 策略被 docker 拉起；Windows 便携版会自己再启动一个。"""
    threading.Thread(target=_restart_process, daemon=True).start()
    return jsonify({"ok": True, "message": "正在重启，约 5 秒后刷新页面"})
