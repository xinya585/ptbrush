import re
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request

from loguru import logger as log

from db import (
    BrushDelRecord,
    BrushTorrent,
    QBStatus,
    Torrent,
    TorrentDayDl,
    site_snapshot_baseline,
)
from model import Torrent as TorrentModel
from web.auth import login_required

api_stats_bp = Blueprint("api_stats", __name__)

# 状态采样每 10 分钟一次；超过 15 分钟没新样本就当作已过期，不再把旧数字当成实时状态
STATUS_STALE_AFTER = timedelta(minutes=15)


def _close_qbs(qbs) -> None:
    """逐个登出这批临时下载器客户端；单台失败只记日志。

    仪表盘接口里的 QBTorrentService() 是「按请求新建一批、用完即弃」的，构造里就会
    auth_log_in。不登出的话前端每轮轮询（10~30 秒一次）× 每台下载器都会在 qB 上留一个
    会话，一天下来是几千个，直到重启容器才清掉。
    """
    for qb in qbs or []:
        try:
            qb.close()
        except Exception as e:  # noqa: BLE001
            log.debug(f"登出临时下载器客户端失败（忽略）: {e}")



def _empty_status():
    return {
        "upspeed": 0,
        "dlspeed": 0,
        "up_total": 0,
        "dl_total": 0,
        "free_space": 0,
        "timestamp": "",
        "total_managed": 0,
    }


@api_stats_bp.route("/api/stats")
@login_required
def get_stats():
    try:
        now = datetime.now()

        try:
            from config.config import PTBrushConfig

            configured = bool(PTBrushConfig().downloader_list())
        except Exception:
            # 配置读不到时不要直接把页面打空，按已配置处理
            configured = True

        # 没有下载器就没有“实时状态”可言。44446 这类沿用了旧数据卷的环境，
        # QBStatus 里可能还留着几天前的最后一条采样，不能拿来当当前状态。
        if not configured:
            return jsonify({
                "configured": False,
                "stale": False,
                "status": _empty_status(),
                "torrents": [],
                "total_active": 0,
                "total_managed": 0,
                "seed_volume": 0,
                "unrecognized": None,
            })

        latest_status = QBStatus.select().order_by(QBStatus.created_time.desc()).first()
        stale = bool(
            latest_status
            and latest_status.created_time
            and latest_status.created_time < now - STATUS_STALE_AFTER
        )

        # 分数和展示名从库里补：qB 里的名字带 __meta 后缀，速度/流量只有 qB 是实时准确的
        score_of = {}
        for t in Torrent.select().where(Torrent.brushed == True):
            score_of[(t.site, str(t.torrent_id))] = int(t.score or 0)

        torrents_data = []
        # qB 连不上时这个值给 None，前端显示「—」，不要拿历史记录凑数
        total_managed = None
        # 未识别（认不出站点归属）单独一类：不并进「管理种子」，也不进做种体积
        unrecognized = None
        # 做种体积（字节）：本软件管理范围内「已下完 + 正在做种」的种子体积合计，
        # 就是刷流占着盘的那部分。和下面表格用的是同一次 qB 拉取，不额外发请求；
        # qB 连不上时同样给 None（前端显示「—」），别用 0 假装盘上没东西。
        seed_volume = None
        qbs = []
        try:
            from tasks.services import QBTorrentService, SEEDING_STATES

            svc = QBTorrentService()
            qbs = list(getattr(svc, "_qbs", None) or [])
            total_active = 0
            total_managed = 0
            seed_volume = 0
            unrecognized = {"count": 0, "size": 0, "items": []}
            if not svc._qbs:
                # 配了下载器但一台都建不起客户端（关着 / 密码错 / 网络断）：这时上面的
                # 0 会被当成「盘上确实没种子」。与「qB 连不上就显示 —」的既定口径对齐，
                # 走下面的回退分支把这几个实时指标一律作废成 None。
                raise RuntimeError("没有可用的下载器连接：下载器配置存在但客户端全部建立失败")
            for qb in svc._qbs:
                # 「管理种子」只数认得出站点归属的；认不出的单独归到「未识别」一类，
                # 两类加起来才是 qB 分类里的总数（以前卡片直接数分类总数，两种口径混在一起）
                managed_rows = list(qb.torrents)
                total_managed += len(managed_rows)
                for t in managed_rows:
                    if int(t.upspeed or 0) > 0 or int(t.dlspeed or 0) > 0:
                        total_active += 1
                    # 与「未识别」同一口径：优先 total_size（含未勾选的文件），退回 size。
                    # 反过来（size 优先）会让「只勾了部分文件」的种子体积偏小，
                    # 做种体积卡片和未识别那块的数字对不上，谁也说不清差在哪。
                    _size = int(getattr(t, "total_size", 0) or getattr(t, "size", 0) or 0)
                    if _size > 0 and getattr(t, "completed", False) and \
                            str(getattr(t, "state", "") or "") in SEEDING_STATES:
                        seed_volume += _size
                    torrents_data.append(
                        {
                            "name": re.sub(r"__meta\..*$", "", t.name or ""),
                            "site": t.site,
                            # 表格里显示「已选体积」（size 优先），与上面卡片的「占盘体积」
                            # （total_size 优先）是两个用途，第 115 轮已定，不要统一。
                            "size": int(getattr(t, "size", 0) or getattr(t, "total_size", 0) or 0),
                            "upspeed": int(t.upspeed or 0),
                            "dlspeed": int(t.dlspeed or 0),
                            "up_total": int(t.up_total_size or 0),
                            "dl_total": int(t.dl_total_size or 0),
                            "free_end_time": t.free_end_time.strftime("%Y-%m-%d %H:%M:%S") if t.free_end_time else "",
                            "score": score_of.get((t.site, str(t.torrent_id)), 0),
                        }
                    )
                # 认不出的明细是 QBittorrent 特有的，换成别的下载器实现时没有这项：
                # 取不到就当没有，不能让一个属性把整个实时口径打成「—」
                for item in getattr(qb, "unrecognized", None) or ():
                    unrecognized["count"] += 1
                    unrecognized["size"] += int(item.get("size") or 0)
                    unrecognized["items"].append(item)
            unrecognized["items"].sort(key=lambda x: int(x.get("size") or 0), reverse=True)
            unrecognized["items"] = unrecognized["items"][:50]
            torrents_data.sort(
                key=lambda x: (
                    datetime.strptime(x["free_end_time"], "%Y-%m-%d %H:%M:%S") <= now if x["free_end_time"] else True,
                    x["free_end_time"] or "9999",
                )
            )
            torrents_data = torrents_data[:20]
        except Exception as e:
            log.warning(f"实时种子列表获取失败，回退数据库采样: {e}")
            # 多下载器时第一台采到一半、第二台抛异常也会走到这里：那时 torrents_data
            # 里已经躺着上一台的实时行，不先清空就会和下面补的采样行叠在一起，
            # 同一个种子出现两条、速度还是两个口径。
            torrents_data = []
            # 做种体积同理：这台已经加了一半、那台抛异常时留下的半截数字不能用
            seed_volume = None
            # 管理种子数也是逐台累加的：半截数字会被当成准确值显示，同样作废成「—」
            total_managed = None
            # 未识别同理：拿不到实时分类就不显示这一类，别用库里的老记录冒充
            unrecognized = None
            brushed = list(Torrent.select().where(Torrent.brushed == True))
            brushed.sort(key=lambda t: (t.free_end_time <= now, t.free_end_time))
            brushed = brushed[:20]
            need = {t.id for t in brushed}
            latest = {}
            for bt in BrushTorrent.select().order_by(BrushTorrent.created_time.desc()):
                if bt.torrent_id in need and bt.torrent_id not in latest:
                    latest[bt.torrent_id] = bt
                if len(latest) >= len(need):
                    break
            # 这里以前还会按 BrushTorrent 最近 5 分钟的快照数算 total_active。qB 连不上时
            # 那个数看着像真的，却和「做种体积 / 管理种子 / 未识别」几张卡的「—」对不上，
            # 用户会以为还有一批种在跑。活跃数改为 None（卡片显示「—」），种子列表仍用库采样。
            total_active = None
            for row in brushed:
                bt = latest.get(row.id)
                try:
                    torrent_model = TorrentModel.model_validate(row, from_attributes=True)
                    free_end = torrent_model.free_end_time.strftime("%Y-%m-%d %H:%M:%S")
                except Exception as row_err:  # noqa: BLE001
                    # 单行脏数据（比如手工改过库里的 free_end_time / score）不该让整个
                    # 仪表盘 500：这一条跳过，其余种子照常显示。
                    log.warning(f"回退采样里有一条种子无法解析，已跳过: {row_err}")
                    continue
                torrents_data.append(
                    {
                        "name": torrent_model.name,
                        "site": torrent_model.site,
                        "size": int(torrent_model.size or 0),
                        "upspeed": bt.upspeed if bt else 0,
                        "dlspeed": bt.dlspeed if bt else 0,
                        "up_total": bt.up_total_size if bt else 0,
                        "dl_total": bt.dl_total_size if bt else 0,
                        "free_end_time": free_end,
                        "score": torrent_model.score,
                    }
                )
        finally:
            # 这批客户端只为本次请求建的，读完就登出
            _close_qbs(qbs)

        return jsonify(
            {
                "configured": True,
                "stale": stale,
                "status": {
                    "upspeed": 0 if stale or not latest_status else latest_status.upspeed,
                    "dlspeed": 0 if stale or not latest_status else latest_status.dlspeed,
                    "up_total": 0 if stale or not latest_status else latest_status.up_total_size,
                    "dl_total": 0 if stale or not latest_status else latest_status.dl_total_size,
                    "free_space": 0 if stale or not latest_status or not hasattr(latest_status, "free_space_size") else latest_status.free_space_size,
                    "timestamp": latest_status.created_time.strftime("%Y-%m-%d %H:%M:%S") if latest_status else "",
                },
                "torrents": torrents_data,
                "total_active": total_active,
                "total_managed": total_managed,
                "seed_volume": seed_volume,
                "unrecognized": unrecognized,
            }
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@api_stats_bp.route("/api/brush/sites")
@login_required
def get_brush_sites():
    """正在参与刷流的站点：账号级分享率/上传/下载/做种数/做种量 + 今日增量。

    数据取 siteuserdata 快照（参与刷流的站点每 5 分钟刷新一次），今日增量用「今天最早一条」当基线。
    馒头这类接口不返回流量的站点会返回 ok=False，前端显示「未获取」。
    """
    try:
        from config.config import PTBrushConfig, normalize_target_sites, site_key

        cfg = PTBrushConfig()
        sites = list(cfg.sites or [])
        brush_cfg = cfg.brush or None
        raw_targets = list(getattr(brush_cfg, "target_sites", None) or [])
        targets = [str(k) for k in normalize_target_sites(raw_targets, sites)]
        if bool(getattr(brush_cfg, "target_none", False)):
            picked = []
        elif targets:
            picked = [s for s in sites if site_key(s) in set(targets)]
        else:
            picked = [s for s in sites if getattr(s, "enabled", True)]

        # 「正在执行」还包括 qB 里还挂着刷流种的站点：用户可能刚把某站踢出参与名单，
        # 但它的种子还在做种赚上传，这里也要能看到。
        # 做种数/做种量只按 qB 的站点标签统计（老种子缺标签时由定时任务补齐）。
        #
        # 「参与刷流的站点数」（target_count）只在白名单口径下有意义：target_none 时一个站都不刷，
        # 必须是 0。以前这个值取的是最终 picked 的长度，而下面为了「还在做种的旧站也要看得见」
        # 会往 picked 里追加 qB 里还有标签的站点，于是 target_none 的账号会在这个字段上
        # 报出「十几站在刷」，和真实配置正好相反。故在追加之前先把口径定下来。
        target_count = len(picked)
        qb_map = {}
        qbs = []
        try:
            from tasks.services import QBTorrentService

            svc = QBTorrentService()
            qbs = list(getattr(svc, "_qbs", None) or [])
            qb_map = svc.seeding_by_site_tag() or {}
            live_sites = set(svc.brush_site_names())
            known = {getattr(x, "name", "") for x in picked}
            for s in sites:
                if getattr(s, "name", "") in live_sites and getattr(s, "name", "") not in known:
                    picked.append(s)
                    known.add(getattr(s, "name", ""))
        except Exception:
            pass
        finally:
            # 同上：这次统计完就把这批客户端登出，别让它跟着进程挂着
            _close_qbs(qbs)

        today = datetime.now().strftime("%Y-%m-%d")
        # 图标地址统一走 ptsite.store.icon_url：带内容指纹版本号，换 logo 后仪表盘立刻跟着变
        from ptsite.store import icon_url

        rows = []
        for site in picked:
            domain = site_key(site)
            # 现状快照 + 今日增量基线：与「每日汇总」通知共用 db.site_snapshot_baseline，
            # 两边各算一套时同一站点会给出两个数（仪表盘 10.1 GiB、汇总 12.3 GiB）。
            snap, base, fell_back = site_snapshot_baseline(domain, today)
            # 最新一条是「刷新失败」或没拿到流量时的空快照（刚重启容器很常见），
            # 直接显示会变成一排「—」。上面已经退回到最近一次成功且有流量的快照，
            # 卡片照常显示旧数，这里补一句这是哪一次的数据。
            stale_note = ""
            if fell_back and snap is not None:
                if snap.updated_day == today:
                    stamp = snap.updated_time
                else:
                    stamp = snap.updated_day[5:] + " " + snap.updated_time
                stale_note = "刷新失败，显示 {} 的数据".format(stamp)
            up = int(snap.upload or 0) if snap else 0
            dl = int(snap.download or 0) if snap else 0
            today_up = today_dl = 0
            # 现状快照还停在昨天（今天一条成功快照都没刷出来）时不算「今日增量」：
            # 否则算出来的是昨天一整天的增量，却被当成「今日上传」显示出来。
            # 「每日汇总」通知在同一分支上直接回「未知」，两边口径要对齐。
            if (
                snap
                and str(getattr(snap, "updated_day", "") or "") == today
                and base
                and base.id != snap.id
            ):
                # 基线的流量为 0 时不能相减：那是「登录失效 / 没拿到流量」的空快照，
                # 直接减会把站点累计量当成当日增量。以前上传和下载共用一个 `up` 守卫，
                # 只下载不上传的站点（新加站、只刷下载）今日下载会被一起吞成 0。
                if up and int(base.upload or 0):
                    today_up = max(0, up - int(base.upload or 0))
                if dl and int(base.download or 0):
                    today_dl = max(0, dl - int(base.download or 0))
            # 站点账号页的「下载量」本身只累计计费流量：免费种子下多少都不涨
            # （实测 TTG 一天下了 353G 免费种，站点下载量一动不动；天空只有计费那部分才跳）。
            # 所以这里的站点增量就是计费量，不能再减一遍本机记录的免费量，否则会把真实计费减成 0。
            # 本机流水（TorrentDayDl）只作为参考展示：免费/计费分桶留个痕，方便核对。
            free_dl = 0
            try:
                for rec in TorrentDayDl.select().where(
                    (TorrentDayDl.day == today) & (TorrentDayDl.site == str(site.name))
                ):
                    free_dl += int(rec.free_bytes or 0)
            except Exception:
                free_dl = 0
            # 站点侧口径的今日下载量（站点账号页只累计计费流量），单独留一份给前端对照
            today_dl_site = today_dl

            qb_agg = qb_map.get(str(site.name), {})
            # 做种数/做种量一律按 qB 标签口径：标签里带这个站名的已完成种子才算
            seeding = int(qb_agg.get("seeding") or 0)
            seeding_size = int(qb_agg.get("seeding_size") or 0)
            # 账号数据三项全零 = 这个站接口不给我们流量（馒头），按「未获取」处理，不要显示成 0
            has_account = bool(snap) and bool(up or dl or float(snap.ratio or 0))
            rows.append(
                {
                    "domain": domain,
                    "name": site.name,
                    "icon": icon_url(domain),
                    "ok": bool(snap and snap.ok and has_account),
                    "ratio": float(snap.ratio or 0) if snap else 0.0,
                    "upload": up,
                    "download": dl,
                    "seeding": seeding,
                    "seeding_size": seeding_size,
                    "today_up": today_up,
                    "today_dl": today_dl,
                    "today_dl_site": today_dl_site,
                    "today_dl_free": free_dl,
                    "updated_at": (snap.updated_day + " " + snap.updated_time) if snap else "",
                    "message": (snap.err_msg or "") if snap else "还没有抓到账号数据",
                    "note": stale_note,
                }
            )
        rows.sort(key=lambda x: (-x["today_up"], -x["upload"]))
        return jsonify(
            {
                "sites": rows,
                "count": len(rows),
                # 白名单口径（追加「还在做种的旧站」之前的数），见上面 target_count 的注释
                "target_count": target_count,
                "updated_at": max([r["updated_at"] for r in rows], default=""),
            }
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@api_stats_bp.route("/api/brush/deletions")
@login_required
def get_brush_deletions():
    """最近的删种记录：删了什么、为什么删。仪表盘「删种记录」模块读这个。"""
    try:
        limit = int(request.args.get("limit", 60) or 60)
    except (TypeError, ValueError):
        limit = 60
    limit = max(1, min(limit, 200))
    rows = []
    try:
        for rec in (
            BrushDelRecord.select()
            .order_by(BrushDelRecord.created_time.desc())
            .limit(limit)
        ):
            rows.append({
                "time": rec.created_time.strftime("%m-%d %H:%M:%S") if rec.created_time else "",
                "name": (rec.name or "").split("__meta.")[0],
                "site": rec.site or "",
                "reason": rec.reason or "",
                "rule": rec.rule or "",
                "detail": rec.detail or "",
                "size": int(rec.size or 0),
                "uploaded": int(rec.uploaded or 0),
                "ratio": float(rec.ratio or 0),
                "seeding_hours": round(float(rec.seeding_time or 0) / 3600, 1),
            })
    except Exception as e:  # noqa: BLE001
        log.warning(f"读取删种记录失败: {e}")
    return jsonify({"deletions": rows, "count": len(rows)})


def _clear_del_records(keep_days=None):
    """清空删种记录（只删记录表）。keep_days>0 时只删更早的，给将来留口子。"""
    q = BrushDelRecord.delete()
    if keep_days:
        cutoff = datetime.now() - timedelta(days=float(keep_days))
        q = q.where(BrushDelRecord.created_time < cutoff)
    return int(q.execute() or 0)


@api_stats_bp.route("/api/brush/deletions/clear", methods=["POST"])
@login_required
def clear_brush_deletions():
    """仪表盘「删种记录」的清空按钮。

    只清 BrushDelRecord 这张展示用表：qB 里的种子、Torrent 表、每日加种计数、
    站点统计全都不受影响，也不会让已经删掉的种子被重新加回来
    （去重靠 qB 分类列表和 Torrent.brushed，不读这张表）。
    """
    try:
        payload = request.get_json(silent=True) or {}
        keep_days = payload.get("keep_days")
        n = _clear_del_records(keep_days)
        log.info(f"已清空删种记录 {n} 条" + (f"（保留最近 {keep_days} 天）" if keep_days else ""))
        return jsonify({"deleted": n, "message": f"已清空 {n} 条删种记录"})
    except Exception as e:  # noqa: BLE001
        log.error(f"清空删种记录失败: {e}")
        return jsonify({"error": str(e)}), 500
