"""主线程与 Web 线程共享的运行时对象。

调度器在主线程里建好，注册到这里之后，Web 线程保存配置时就能直接改调度，
不用重启容器让新配置生效。
"""

from datetime import datetime, timedelta

_scheduler = None

BRUSH_JOB_ID = "brush_job"
# 删种与状态检查的独立任务（周期由 [brush].check_interval 控制，与刷流周期分开）
CHECK_JOB_ID = "brush_check_job"
# Tracker 状态扫描（固定 10 分钟，相位在整点后 4 分钟，避开刷流/抓种/删种）
TRACKER_JOB_ID = "tracker_check_job"
# CookieCloud 自动同步（周期由 [cookiecloud].sync_interval 控制）
COOKIECLOUD_JOB_ID = "cookiecloud_sync_job"


def set_scheduler(scheduler):
    """由 main.py 在创建调度器后调用一次。"""
    global _scheduler
    _scheduler = scheduler


def job_snapshot():
    """只读快照：每个定时任务的下次触发时间与周期，给「任务屏」用。

    调度器跑在 main 线程，这里只遍历 get_jobs()（APScheduler 内部自带锁），
    Web 线程每秒读一次也不会挡住任务执行。返回 None 表示当前进程没有注册调度器
    （PTBRUSH_WEB_ONLY=1 的预览容器、或单独起 web 服务跑测试），调用方据此区分
    「只开网页」和「任务异常全停」。
    """
    scheduler = _scheduler
    if scheduler is None:
        return None
    now = datetime.now()
    jobs = []
    try:
        raw_jobs = scheduler.get_jobs()
    except Exception:
        return None
    for job in raw_jobs:
        trigger = getattr(job, "trigger", None)
        next_run = getattr(job, "next_run_time", None)
        interval = getattr(trigger, "interval", None)
        try:
            next_ts = next_run.timestamp() if next_run else None
        except Exception:
            next_ts = None
        # cron 的各字段一并带出去：屏幕上要显示「每天 03:20」这种时刻表，
        # 靠 str(trigger) 反解析不如直接读 CronTrigger.fields
        cron = None
        fields = getattr(trigger, "fields", None)
        if fields:
            cron = {}
            for field in fields:
                name = getattr(field, "name", "")
                if name in ("second", "minute", "hour", "day", "day_of_week"):
                    try:
                        cron[name] = str(field)
                    except Exception:
                        pass
        jobs.append(
            {
                "id": job.id,
                # 没写 id 的 job 拿到的是随机 uuid，只能靠函数名认；
                # tasks 里的装饰器已经用 functools.wraps 保住原名
                "func_name": getattr(getattr(job, "func", None), "__name__", ""),
                "next_run": next_ts,
                "interval": interval.total_seconds() if interval else None,
                "cron": cron,
                "trigger": str(trigger) if trigger is not None else "",
            }
        )
    return {"now": now.timestamp(), "jobs": jobs}




def _align_phase(scheduler, job_id: str, minutes: int, offset_seconds: int = 0) -> None:
    """把任务的下次运行对齐到「整点网格 + 相位」，保存配置后不会把错峰打乱。

    reschedule_job 会把 next_run_time 改成 now+interval，多保存几次配置，
    刷流/删种/抓种就会重新撞回同一秒。这里按当天零点起算的网格重算下一次时间。
    """
    try:
        now = datetime.now()
        base = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(seconds=offset_seconds)
        step = max(1, int(minutes)) * 60
        if base <= now:
            passed = (now - base).total_seconds()
            base = base + timedelta(seconds=(int(passed // step) + 1) * step)
        scheduler.modify_job(job_id, next_run_time=base)
    except Exception:  # noqa: BLE001
        # 对齐失败不影响任务本身（只是相位退化成 now+interval）
        pass


def reschedule_brush(minutes) -> bool:
    """把刷流任务改成每 minutes 分钟一次；返回是否真的改成功了。

    调度器还没注册（比如单独起 web 服务跑测试）时返回 False，调用方据此
    决定要不要提示用户重启。
    """
    scheduler = _scheduler
    if scheduler is None:
        return False
    try:
        minutes = max(5, int(minutes))
    except (TypeError, ValueError):
        return False
    try:
        scheduler.reschedule_job(BRUSH_JOB_ID, trigger="interval", minutes=minutes)
        # 刷流占整点相位（:00），和抓种（:02）、删种检查（:03）错开
        _align_phase(scheduler, BRUSH_JOB_ID, minutes, 0)
        return True
    except Exception:
        return False


def reschedule_check(minutes) -> bool:
    """把删种/状态检查任务改成每 minutes 分钟一次；返回是否真的改成功了。"""
    scheduler = _scheduler
    if scheduler is None:
        return False
    try:
        minutes = max(1, int(minutes))
    except (TypeError, ValueError):
        return False
    try:
        scheduler.reschedule_job(CHECK_JOB_ID, trigger="interval", minutes=minutes)
        # 与 main.py 里的起点保持一致：整点后 3 分钟起跑
        _align_phase(scheduler, CHECK_JOB_ID, minutes, 180)
        return True
    except Exception:
        return False


def reschedule_cookiecloud(minutes) -> bool:
    """把 CookieCloud 自动同步改成每 minutes 分钟检查一次；返回是否改成功。

    和刷流间隔一样：调度器没注册（单独跑 web 测试）时返回 False，调用方决定要不要提示重启。
    """
    scheduler = _scheduler
    if scheduler is None:
        return False
    try:
        minutes = max(5, min(1440, int(minutes)))
    except (TypeError, ValueError):
        return False
    try:
        scheduler.reschedule_job(COOKIECLOUD_JOB_ID, trigger="interval", minutes=minutes)
        return True
    except Exception:
        return False
