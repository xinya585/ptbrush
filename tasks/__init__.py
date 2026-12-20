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
from time import sleep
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


# 清理长时间没有上传的种子
@catch_error
def clean_long_time_no_activate_torrents():
    QBTorrentService().clean_long_time_no_activate()

# 清理即将过期种子


# 定期检查刷流种子：到期清理 + 无活跃清理 + 条件删种 + 动态删种（周期由 check_interval 控制）
@catch_error
def check_brush_torrents():
    service = QBTorrentService()
    service.clean_will_expired()
    service.clean_long_time_no_activate()
    # 低速/等待删种：刷流任务里也会跑一遍（清出来的下载位本轮就能补），这里再跑一次
    # 是为了让「检查周期」这段说明成立：轮不到刷流（不在工作时间）时也能按周期清理
    service.clean_by_slow_speed()
    service.check_all()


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
    """只刷参与刷流的站点（外加 qB 里还挂着刷流种的站），避免 14 站全量刷新太频繁。"""
    from config.config import PTBrushConfig, normalize_target_sites, site_key

    cfg = PTBrushConfig()
    sites = list(cfg.sites or [])
    only: list = []
    for key in normalize_target_sites(list(getattr(cfg.brush, "target_sites", None) or []), sites):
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
    if not only:
        return
    SiteDataService().refresh(only=only)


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
