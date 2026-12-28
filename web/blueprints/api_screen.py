"""任务屏：后台定时任务的倒计时数据。

屏幕页只读这一个接口，1 秒本地走一次倒计时，每 20 秒回来重新对一次表。
接口本身不改任何状态：任务周期由调度器决定（刷流/检查/CookieCloud 的间隔
在配置页改完即时生效），这里只负责把「下次什么时候跑、周期多长」掏出来。
"""

from datetime import datetime

from flask import Blueprint, jsonify

from web import runtime
from web.auth import login_required

api_screen_bp = Blueprint("api_screen", __name__)

# 屏幕上的顺序、名字和配色。id 就是 main.py 里 add_job 的 id；
# 万一哪天有任务没写 id（APScheduler 会拿函数名当 id），按函数名兜底也能对上。
# accent 只影响前端配色，四个一组循环用完即可。
SCREEN_TASKS = [
    {
        "id": "brush_job",
        "name": "刷流挑种",
        "group": "刷流",
        "hint": "从候选库挑种加进下载器",
        "accent": "mint",
    },
    {
        "id": "brush_check_job",
        "name": "删种与体检",
        "group": "刷流",
        "hint": "过期清理、条件删种、低速清理",
        "accent": "sky",
    },
    {
        "id": "tracker_check_job",
        "name": "Tracker 状态扫描",
        "group": "刷流",
        "hint": "tracker 报错 → 去站点核对是否删种",
        "accent": "ice",
    },
    {
        "id": "fetch_pt_torrents",
        "name": "站点抓种",
        "group": "采集",
        "hint": "RSS 拉取候选种子",
        "accent": "violet",
    },
    {
        "id": "fetch_qb_status",
        "name": "下载器速率",
        "group": "采集",
        "hint": "记录上传/下载速度与剩余空间",
        "accent": "ice",
    },
    {
        "id": "fetch_qb_torrents",
        "name": "种子状态采样",
        "group": "采集",
        "hint": "逐个记录 qB 种子进度",
        "accent": "indigo",
    },
    {
        "id": "brush_site_refresh",
        "name": "刷流站点账号",
        "group": "采集",
        "hint": "刷新参与刷流站点的上传量与分享率",
        "accent": "cyan",
    },
    {
        "id": "site_data_refresh",
        "name": "全站账号数据",
        "group": "采集",
        "hint": "全部站点账号信息与图标",
        "accent": "mint",
    },
    {
        "id": "cookiecloud_sync_job",
        "name": "CookieCloud 同步",
        "group": "维护",
        "hint": "按触发条件把 Cookie 写回站点",
        "accent": "sky",
    },
    {
        "id": "qb_site_tags",
        "name": "qB 标签补齐",
        "group": "维护",
        "hint": "给老种子补站点标签",
        "accent": "violet",
    },
    {
        "id": "history_purge",
        "name": "历史记录清理",
        "group": "维护",
        "hint": "按保留天数清历史表",
        "accent": "ice",
    },
    {
        "id": "disk_cleanup",
        "name": "磁盘自清理",
        "group": "维护",
        "hint": "日志、缓存、备份包过期回收",
        "accent": "indigo",
    },
    {
        "id": "vacuum_database",
        "name": "数据库瘦身",
        "group": "维护",
        "hint": "VACUUM 回收空闲页",
        "accent": "cyan",
    },
    {
        "id": "predessert_update",
        "name": "站点库更新",
        "group": "维护",
        "hint": "拉取站点图标与适配快照",
        "accent": "mint",
    },
    {
        "id": "predessert_first_sync",
        "name": "站点库首次同步",
        "group": "维护",
        "hint": "新装机器开局补一次站点库",
        "accent": "sky",
    },
    {
        "id": "notify_daily_summary",
        "name": "每日汇总通知",
        "group": "维护",
        "hint": "每天 09:05 按站点推当日加种、删种与当日上传",
        "accent": "violet",
    },
]

_WEEKDAY_CN = {
    "mon": "周一",
    "tue": "周二",
    "wed": "周三",
    "thu": "周四",
    "fri": "周五",
    "sat": "周六",
    "sun": "周日",
}


def _every_text(seconds):
    """把间隔秒数说成人话：15 秒 / 5 分钟 / 6 小时 / 7 天。"""
    try:
        sec = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    if sec < 60:
        return "每 %d 秒" % sec
    if sec % 86400 == 0:
        return "每 %d 天" % (sec // 86400)
    if sec % 3600 == 0:
        return "每 %d 小时" % (sec // 3600)
    if sec % 60 == 0:
        return "每 %d 分钟" % (sec // 60)
    return "每 %d 分 %d 秒" % (sec // 60, sec % 60)


def _zero_pad(value):
    try:
        return "%02d" % int(value)
    except (TypeError, ValueError):
        return str(value)


def _cron_text(cron):
    """cron 触发器说成人话：每 15 秒 / 每分钟 / 每天 03:19 / 15:19 / 周一 04:19。"""
    if not isinstance(cron, dict):
        return ""
    sec = str(cron.get("second") or "*")
    minute = str(cron.get("minute") or "*")
    hour = str(cron.get("hour") or "*")
    dow = str(cron.get("day_of_week") or "*")

    # 秒级 / 分钟级的「每 N」写法（*/15 这种），先说成周期，比时刻表好读
    if hour == "*" and minute == "*" and sec.startswith("*/"):
        try:
            return "每 %d 秒" % int(sec.split("/", 1)[1])
        except (IndexError, ValueError):
            return ""
    if hour == "*" and sec in ("0", "*") and minute.startswith("*/"):
        try:
            return "每 %d 分钟" % int(minute.split("/", 1)[1])
        except (IndexError, ValueError):
            return ""
    if hour == "*" and minute == "*" and sec in ("0", "*"):
        return "每分钟"

    # hour 允许 "3,15" 这种多值写法，逐个补齐到两位更像时刻表
    hours = [h.strip() for h in hour.split(",")]
    if minute.isdigit():
        stamps = ["%s:%s" % (_zero_pad(h) if h.isdigit() else h, _zero_pad(minute)) for h in hours]
    else:
        stamps = ["%s:%s" % (h, minute) for h in hours]
    body = " / ".join(stamps)
    if dow in (None, "", "*", "?"):
        return "每天 " + body
    day = _WEEKDAY_CN.get(dow.lower(), dow)
    return "%s %s" % (day, body)


def _trigger_text(job):
    """把一条任务说成周期：每 15 秒 / 每 5 分钟 / 每天 03:39 / 每周一 04:19。"""
    if not isinstance(job, dict):
        return ""
    interval_seconds = job.get("interval")
    if interval_seconds:
        return _every_text(interval_seconds)
    cron = job.get("cron")
    if isinstance(cron, dict):
        text = _cron_text(cron)
        if text:
            return text
    text = str(job.get("trigger") or "")
    if text.startswith("date["):
        return "一次性"
    return text


@api_screen_bp.route("/api/screen/tasks")
@login_required
def screen_tasks():
    """后台任务清单 + 下次触发时间，给「任务屏」实时倒计时。"""
    try:
        snap = runtime.job_snapshot()
        if snap is None:
            # 没有调度器：PTBRUSH_WEB_ONLY=1 的预览容器是正常情况，其余情况说明后台任务没起来
            return jsonify(
                {
                    "available": False,
                    "now": datetime.now().timestamp(),
                    "tasks": [],
                    "note": "当前进程没有运行后台调度（只开网页模式），屏幕没有可倒计时的任务",
                }
            )

        jobs = {}
        for job in (snap.get("jobs") or []):
            # 有显式 id 的任务按 id 认（main.py 现在每个任务都显式给了 id）；
            # 函数名再兜一层，以后新增任务忘写 id 时屏幕也不会静默漏掉它
            if job.get("id"):
                jobs[job["id"]] = job
            if job.get("func_name"):
                jobs.setdefault(job["func_name"], job)
        now_ts = snap.get("now") or datetime.now().timestamp()
        tasks = []
        for meta in SCREEN_TASKS:
            job = jobs.get(meta["id"])
            if not job:
                continue
            next_run = job.get("next_run")
            interval = job.get("interval")
            tasks.append(
                {
                    "id": meta["id"],
                    "name": meta["name"],
                    "group": meta["group"],
                    "hint": meta["hint"],
                    "accent": meta["accent"],
                    "next_run": next_run,
                    # 还没排上下次触发（date 任务刚跑完、或任务被暂停）时不参与倒计时
                    "pending": next_run is None,
                    "interval": interval,
                    "interval_text": _trigger_text(job),
                    "remaining": max(0, int(round(next_run - now_ts))) if next_run else None,
                }
            )
        # 最近的排前面：屏幕第一屏永远是「马上要跑的那个」
        tasks.sort(key=lambda t: (t["next_run"] is None, t["next_run"] or 0))
        return jsonify(
            {
                "available": True,
                "now": now_ts,
                "tasks": tasks,
                "total": len(tasks),
                "note": "",
            }
        )
    except Exception as e:  # noqa: BLE001
        return jsonify({"available": False, "now": datetime.now().timestamp(), "tasks": [], "note": str(e)}), 500
