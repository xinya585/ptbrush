#!/usr/bin/env python
# -*- encoding: utf-8 -*-
'''
@File    :   __init__.py
@Time    :   2024/11/04 10:34:05
@Author  :   huihuidehui 
@Version :   1.0
'''

# here put the import lib
import functools
from loguru import logger
from tasks.services import (
    PtTorrentService,
    QBTorrentService,
    BrushService,
    SiteDataService,
    purge_old_records,
    vacuum_database as _vacuum_database,
)
from tasks.housekeeping import purge_stale_files as _purge_stale_files

# 给所有任务加一个装饰器，进行错误捕获
_TASK_TITLES = {
    "fetch_pt_torrents": "抓取站点种子",
    "fetch_qb_torrents": "同步下载器种子",
    "fetch_qb_status": "采集下载器状态",
    "brush": "刷流加种",
    "sync_qb_site_tags": "同步站点标签",
    # 手工拖进刷流分类的种子：自动识别站点、补齐促销/免费期/H&R，纳入与自抓种一致的管理
    "sync_qb_manual_torrents": "手工种自动纳管",
    "check_brush_torrents": "删种与体检",
    "tracker_check": "Tracker 状态核对",
    "history_purge": "历史数据清理",
    "vacuum_database": "数据库瘦身",
    "disk_cleanup": "磁盘自清理",
    "refresh_site_data": "刷新站点数据",
    "refresh_brush_sites": "刷新刷流站点",
    "predessert_update": "站点库更新",
    # 首次启动那次单独挂一个 date 任务，函数名也是独立的；少了这一行，
    # 它抛异常时企微通知里只会看到 predessert_update_startup 这种英文函数名
    "predessert_update_startup": "站点配置库首次同步",
    "cookiecloud_auto_sync": "CookieCloud 同步",
    "notify_daily_summary": "每日汇总通知",
}


def _notify_task_failure(name: str, exc: BaseException) -> None:
    """任务整体抛异常时推一条 system 通知。

    catch_error 以前只写日志：刷流 / 删种 / 抓种整轮挂掉时，用户在微信上收不到任何消息，
    得主动去翻日志才知道「今天为什么没加种」。故障提醒吃 RATE_LIMIT_BYPASS，
    不会被加种量挤掉；同一个任务 1 小时内只提醒一次（与设置页「系统事件」的说明保持一致），
    避免每 5 分钟一条。
    """
    try:
        from notify import notify_event

        notify_event(
            "system",
            f"后台任务异常：{_TASK_TITLES.get(name, name)}",
            fields={
                "任务": name,
                "错误": f"{type(exc).__name__}: {exc}"[:180],
            },
            blocks=["可以在「日志」页搜索任务名查看完整堆栈"],
            level="error",
            dedup_key=f"task_fail:{name}",
            dedup_seconds=60 * 60,
        )
    except Exception as e:  # noqa: BLE001
        # 通知本身出错绝不能反过来影响任务
        logger.debug(f"发送任务异常通知失败（不影响任务）: {e}")


def catch_error(func):
    # functools.wraps 必须留着：调度器建 job 时没写 id 的会用随机 id，
    # 「任务屏」靠 job.func.__name__ 认任务，装饰器把名字吃掉就全变成 wrapper 了
    @functools.wraps(func)
    def wrapper():
        try:
            func()
        except Exception as e:
            # logger.exception 会带上完整 traceback；任务名一并打出来，否则光看一句话没法回溯
            name = getattr(func, "__name__", "unknown")
            logger.exception(f"任务执行出错[{name}]: {e}")
            _notify_task_failure(name, e)
    return wrapper



# 抓取PT站种子
@catch_error
def fetch_pt_torrents():
    PtTorrentService().fetcher()

# 抓取QB中的种子信息
@catch_error
def fetch_qb_torrents():
    QBTorrentService().fetcher()

# 抓取QB的信息
@catch_error
def fetch_qb_status():
    QBTorrentService().fetch_qb_status()

# 刷流
@catch_error
def brush():
    BrushService().brush()
    

# 给 qB 里缺站点标签的种子补标签（仪表盘做种数/做种量按标签核对）
@catch_error
def sync_qb_site_tags():
    QBTorrentService().sync_site_tags()


# 手工拖进刷流分类的种子：自动补成「软件认识的种子」，之后与自抓种同一条管理链路。
# 模块内部延迟导入：qb_sync 会连带拉 ptsite / 站点适配器，放在任务函数里导，
# 网页进程只是 import tasks 时不必为它多付启动时间。
@catch_error
def sync_qb_manual_torrents():
    from tasks.qb_sync import auto_import_manual

    auto_import_manual()


# 定期检查刷流种子：到期清理 + 无活跃清理 + 条件删种 + 动态删种（周期由 check_interval 控制）
@catch_error
def check_brush_torrents():
    service = QBTorrentService()
    # 每条规则各自兜异常：一条规则的意外错误（下载器 409、库被锁、单颗种子字段缺失）
    # 不该把同一轮后面的规则全带走，否则删种/体检会在同一个坑上每 5 分钟空转一次。
    for label, fn in (
        ("免费到期", service.clean_will_expired),
        ("无上传", service.clean_long_time_no_activate),
        ("低速删种", service.clean_by_slow_speed),
    ):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            logger.error(f"检查任务「{label}」异常，本轮跳过该规则、继续跑后面的规则: {e}")
    # seed 映射对账单独兜异常：check_all 是「条件删种 + 在途种体检」那一整套，
    # 里面任何一处意外（下载器 409、库被锁）都会抛上来，以前它没包 try，一挂就把
    # 后面的映射清理一起带走，下面这段注释承诺的「失败不影响本轮其它规则」反过来
    # 不成立。
    try:
        service.check_all()
    except Exception as e:  # noqa: BLE001
        logger.error(f"检查任务「删种与体检」异常，本轮跳过、继续跑映射清理: {e}")
    # 种子-站点映射对账：清掉指向「qB 里已不存在」的种子映射。
    # 不并进 check_all() 的返回：那个 dict 前端是逐项求和当「删种数」显示的，
    # 映射清理条数塞进去会被当成「删了 N 颗种子」，提示直接对不上。
    # 只在下载器全连上时才真删（方法内部自己判断），失败不影响本轮其它规则。
    try:
        service.purge_stale_seedmeta()
    except Exception as e:  # noqa: BLE001
        logger.error(f"清理失效种子映射异常，本轮跳过: {e}")


# Tracker 状态扫描：qB 里 tracker 报错的种，去站点核对是否被删，站点确实删了才删本地种子和文件。
# 单独挂一个任务（而不是塞进「删种与体检」）：核对要逐颗访问站点详情页、每颗歇 2 秒，
# 和 5 分钟一轮的删种检查混在一起会把检查任务拖长，屏幕上也看不出这活儿在干什么。
@catch_error
def tracker_check():
    QBTorrentService().clean_by_tracker_error()


@catch_error
def history_purge():
    """历史表瘦身：独立调度，每天固定时段跑，不再跟着 5 分钟检查任务扫大表。"""
    purge_old_records()

# 对数据库执行 VACUUM 瘦身（每 7 天一次，避免高频整库重写写废 SSD）
@catch_error
def vacuum_database():
    _vacuum_database()


# 磁盘自清理：日志 / 海报缓存 / 备份包 / 站点库快照过期就删，WAL 涨大就截断
@catch_error
def disk_cleanup():
    _purge_stale_files()


# 刷新站点账号数据（用户名 / 上传下载量 / 分享率 / 做种数 / 图标）
@catch_error
def refresh_site_data():
    SiteDataService().refresh()


# 只刷「正在执行的刷流站点」的账号数据：仪表盘那张卡每 5 分钟读一次，数据得跟上
@catch_error
def refresh_brush_sites():
    _refresh_brush_sites()


def _refresh_brush_sites():
    """只刷参与刷流的站点（外加 qB 里还挂着刷流种的站），避免 14 站全量刷新太频繁。

    「参与刷流」按全局口径：`target_none` → 一个都不刷；`target_sites` 有值 → 只刷这些；
    **空名单 = 全部站点参与**（和 `filter_target_sites` / 每日汇总的站点范围同一语义）。
    以前这里把空名单当成「一个都不参与」直接 return，默认玩法（不勾站点 = 全站刷流）下
    只要是 qB 里当前没有带刷流分类的种子，这个 5 分钟任务就彻底不刷新——仪表盘「站点」
    卡片的当日上传/做种数一直是旧值，每日汇总的当日上传也就没有可用快照，报成「未知」。
    """
    from config.config import PTBrushConfig, normalize_target_sites, site_key

    cfg = PTBrushConfig()
    sites = list(cfg.sites or [])
    brush_cfg = cfg.brush
    target_none = bool(getattr(brush_cfg, "target_none", False))
    only: list = []
    for key in normalize_target_sites(list(getattr(brush_cfg, "target_sites", None) or []), sites):
        only.append(str(key))
    try:
        qb_sites = QBTorrentService().brush_site_names()
        for name in qb_sites:
            for site in sites:
                if getattr(site, "name", "") == name:
                    key = site_key(site)
                    if key not in only:
                        only.append(key)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"取 qB 里的刷流站点失败（不影响刷新）: {e}")
    if only:
        SiteDataService().refresh(only=only)
        return
    if target_none:
        # 用户明确「一个站点都不参与刷流」，且 qB 里也没有挂着的刷流种：这一轮不刷新
        logger.debug("刷流站点刷新跳过：没有参与刷流的站点")
        return
    # 名单为空（或名单一条都对不上）= 全部已启用站点参与刷流：走 refresh() 的默认口径
    logger.debug("刷流站点刷新：参与名单为空，按「全部已启用站点」刷新")
    SiteDataService().refresh()


# 定期更新 pre-dessert-sites 站点配置库：同步站点图标 + 对比适配规则变化
@catch_error
def predessert_update():
    from tasks.predessert import update_library

    update_library(reason="计划任务")


# 站点库首次启动同步：只在新机器第一次启动时排一次，报告里能看出是开机触发的
@catch_error
def predessert_update_startup():
    from tasks.predessert import update_library

    update_library(reason="首次启动")


# CookieCloud 自动同步：周期内检查一次，按勾选的触发条件决定要不要把 cookie 写回站点
@catch_error
def cookiecloud_auto_sync():
    from tasks.cookiecloud_auto import auto_sync

    auto_sync()


# 每日汇总通知：按自然日统计当日新增做种 / 自动删种 / 当日上传，一个站点一条。
# 以前调度器直接注册 notify.summary.daily_summary，任务整轮抛异常时只在日志里留 Traceback，
# 不会推「后台任务异常」，_TASK_TITLES 里的中文名也永远用不上。包一层 catch_error 补齐这件事；
# daily_summary 延迟导入，通知模块出问题也不影响其它任务注册。
@catch_error
def notify_daily_summary():
    from notify.summary import daily_summary

    daily_summary()
