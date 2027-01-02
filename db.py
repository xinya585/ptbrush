#!/usr/bin/env python
# -*- encoding: utf-8 -*-
'''
@File    :   db.py
@Time    :   2024/11/04 09:59:51
@Author  :   huihuidehui 
@Version :   1.0
'''

# here put the import lib
from datetime import datetime, timedelta
import peewee
from loguru import logger
from paths import data_dir

database = peewee.SqliteDatabase(
    str(data_dir() / 'ptbrush.db'),
    pragmas={
        'journal_mode': 'wal',
        'synchronous': 'normal',
        'cache_size': -32000,
        'mmap_size': 268435456,
        'temp_store': 'memory',
        'wal_autocheckpoint': 10000,
        # 多线程任务（刷流 / 抓种 / 删种）同时写时，默认 5 秒等锁会偶发
        # "database is locked"；放宽到 10 秒让写操作排队而不是报错。
        'busy_timeout': 10000,
    })


def hash_key(value) -> str:
    """infohash 的统一比较键（小写去空白）。

    qB 返回的 hash 是大写十六进制，而 seedmeta 里有的行是加种时按原样写的、有的行是
    后来按小写归一后写的，同一颗种子在两边可能大小写不同。凡是要「按 hash 对上同一颗种」
    的地方，比较前都过一次这里，别再各写各的 `.lower()`。
    """
    return str(value or "").strip().lower()


def hash_variants(values) -> list:
    """给 `SeedMeta.hash.in_()` 用的「原值 + 全小写 + 全大写」三种形态。

    库里 hash 大小写不统一（见 hash_key），直接 `in_(原值)` 只匹配得上其中一半，
    另一半会被当成「没有映射」——种子的归属、免费期、H&R 标记全丢掉，还会被重复补记一行。
    三种形态一起 IN 能吃掉两种写法；不用 `LOWER(hash)` 是为了别把 hash 上的索引废掉。
    """
    out = []
    seen = set()
    for value in values or ():
        raw = str(value or "").strip()
        if not raw:
            continue
        for variant in (raw, raw.lower(), raw.upper()):
            if variant not in seen:
                seen.add(variant)
                out.append(variant)
    return out


class BaseModel(peewee.Model):
    created_time = peewee.DateTimeField(default=datetime.now)
    updated_time = peewee.DateTimeField(default=datetime.now)

    class Meta:
        database = database


class Torrent(BaseModel):
    name = peewee.CharField()
    site = peewee.CharField(index=True)
    torrent_id = peewee.CharField(index=True)
    leechers = peewee.IntegerField(default=0)
    seeders = peewee.IntegerField(default=0)
    size = peewee.IntegerField(default=0)
    score = peewee.IntegerField(default=0)

    # 站点发布时间（选种「发布时间范围」与新鲜度评分的唯一依据）。
    # created_time 仍表示「首次入库时间」，两者不再混用；老数据这一列为 NULL。
    pub_time = peewee.DateTimeField(null=True, index=True)

    # free结束时间，默认值为当前时间点之后1天
    free_end_time = peewee.DateTimeField()

    # 促销类型：free / free_2x / 2x / half_down，老数据默认按 free 处理
    promotion = peewee.CharField(default="free", index=True)
    # 站点是否给这个种子标了 H&R，老数据默认 False
    hit_and_run = peewee.BooleanField(default=False, index=True)
    # 站点要求的 H&R 做种小时数（彩虹岛这类只写在详情页：H&R: 3day / 5day），0=未知按全局配置
    hit_and_run_hours = peewee.FloatField(default=0)

    brushed = peewee.BooleanField(default=False, index=True)

    class Meta:
        # torrend_id和site联合唯一索引
        indexes = (
            (('torrent_id', 'site'), True),
        )


class BrushTorrent(BaseModel):
    torrent = peewee.ForeignKeyField(Torrent, backref='brushes')
    up_total_size = peewee.BigIntegerField(default=0)  # 上传总大小
    upspeed = peewee.IntegerField(default=0)  # 当前上传速度

    dl_total_size = peewee.BigIntegerField(default=0)  # 下载总大小
    dlspeed = peewee.IntegerField(default=0)  # 当前下载速度


class QBStatus(BaseModel):
    dlspeed = peewee.IntegerField(default=0)    # 当前下载速度
    upspeed = peewee.IntegerField(default=0)    # 当前上传速度

    up_total_size = peewee.BigIntegerField(default=0)  # 上传总大小
    dl_total_size = peewee.BigIntegerField(default=0)  # 下载总大小
    free_space_size = peewee.BigIntegerField(default=0)  # 剩余磁盘空间


class BrushFailRecord(BaseModel):
    """刷流加种失败的记录：用于失败退避，避免同一候选反复消耗站点下载额度。"""

    site = peewee.CharField(index=True)
    torrent_id = peewee.CharField()
    reason = peewee.CharField(default="")

    class Meta:
        database = database
        indexes = (
            (("site", "torrent_id"), True),
        )

    def __str__(self):
        return f"{self.site}.{self.torrent_id}"


# ---------------------------------------------------------------- 站点数据
# 站点配置本身存在 config.toml 的 [[sites]] 里，下面三张表只存"站点侧的运行数据"，
# 全部按 domain（域名键）关联，站点改成中文名不影响任何一条记录。


class SiteUserData(peewee.Model):
    """站点账号快照：每抓一次存一条，按 domain + 日期 + 时间做唯一键。"""

    domain = peewee.CharField(index=True)
    name = peewee.CharField(default="")
    username = peewee.CharField(default="")
    user_level = peewee.CharField(default="")
    # 字节数，抓不到时为 0
    upload = peewee.BigIntegerField(default=0)
    download = peewee.BigIntegerField(default=0)
    ratio = peewee.FloatField(default=0)
    seeding = peewee.IntegerField(default=0)
    leeching = peewee.IntegerField(default=0)
    seeding_size = peewee.BigIntegerField(default=0)
    leeching_size = peewee.BigIntegerField(default=0)
    # 抓取状态与失败原因（成功时为空）
    ok = peewee.BooleanField(default=False)
    err_msg = peewee.CharField(default="")
    updated_day = peewee.CharField(index=True)
    updated_time = peewee.CharField()
    created_time = peewee.DateTimeField(default=datetime.now)

    class Meta:
        database = database
        indexes = (
            (("domain", "updated_day", "updated_time"), True),
        )


BASELINE_MAX_AGE_DAYS = 1   # 基线最多能比今天早 1 天（即落在昨天 0 点之后）


def site_snapshot_baseline(domain: str, today: str):
    """取「现状快照 + 今日增量基线」，返回 (snap, base, fell_back)。

    仪表盘的站点卡片和「每日汇总」通知都用这一套，别再各写一份：
    两边算法曾经不一样（仪表盘先取「今天最早一条有流量的」，汇总先取「昨天最后一条」），
    同一站点在仪表盘显示 10.1 GiB、汇总里报 12.3 GiB，用户会以为哪边算错了。

    规则：
    - 现状：最近一条；若这条是失败或无流量的空快照，退回最近一次成功的（fell_back=True）
    - 基线：今天之前最后一条有流量的（≈ 0 点那个点，能把 0 点起的上传全算上）→
      今天最早一条有流量的（昨天没有任何快照时的退路）→ 今天之前最后一条
    - 基线太老（早于昨天 0 点，站点断更 / 容器停过一整天）时按「没有基线」返回 None，
      否则相减出来的是好几天的累计增量，会被当成「今天上传」。
    """
    snap = (
        SiteUserData.select()
        .where(SiteUserData.domain == domain)
        .order_by(SiteUserData.created_time.desc())
        .first()
    )
    fell_back = False
    if snap is not None and (
        not snap.ok
        or not (int(snap.upload or 0) or int(snap.download or 0) or float(snap.ratio or 0))
    ):
        good = (
            SiteUserData.select()
            .where(
                (SiteUserData.domain == domain)
                & (SiteUserData.ok == True)  # noqa: E712
                & (SiteUserData.upload > 0)
            )
            .order_by(SiteUserData.created_time.desc())
            .first()
        )
        if good is not None:
            snap = good
            fell_back = True

    base = None
    snap_id = getattr(snap, "id", None)
    if snap_id is not None:
        base = (
            SiteUserData.select()
            .where(
                (SiteUserData.domain == domain)
                & (SiteUserData.updated_day < today)
                & (SiteUserData.upload > 0)
            )
            .order_by(SiteUserData.created_time.desc())
            .first()
        )
        if base is not None and base.id == snap_id:
            base = None
        if base is None:
            for row in (
                SiteUserData.select()
                .where((SiteUserData.domain == domain) & (SiteUserData.updated_day == today))
                .order_by(SiteUserData.created_time.asc())
            ):
                if row.id == snap_id:
                    continue
                if int(row.upload or 0) > 0:
                    base = row
                    break
        if base is None:
            # 最后一档：昨天最后一条（哪怕它是失败的空快照）。它的 upload=0 会被调用方
            # 的守卫判成「算不出来」，比硬凑一个数好
            base = (
                SiteUserData.select()
                .where((SiteUserData.domain == domain) & (SiteUserData.updated_day < today))
                .order_by(SiteUserData.created_time.desc())
                .first()
            )
            if base is not None and base.id == snap_id:
                base = None
    # 基线太老时不能相减：站点断更、容器停过一整天时，第一档会取到几天前的最后一条，
    # 用它算「今天上传」等于把好几天的累计增量当成今天的量发出去（仪表盘和每日汇总
    # 共用这一套，两边会一起虚高）。基线必须落在「昨天 0 点之后」才算能用；
    # 更早的按「没有基线」返回，调用方本来就有 base 为空的口径（显示 0 / 回未知）。
    if base is not None:
        try:
            today_start = datetime.strptime(str(today), "%Y-%m-%d")
        except (TypeError, ValueError):
            today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        oldest = today_start - timedelta(days=BASELINE_MAX_AGE_DAYS)
        created = getattr(base, "created_time", None)
        if created is not None and created < oldest:
            base = None
    return snap, base, fell_back


def snapshot_today_delta(snap, base, today: str, unknown_none: bool = False) -> tuple:
    """按站点账号页的累计值算「今日上传 / 今日下载（计费）」两个增量。

    口径（仪表盘「正在执行的刷流站点」那张卡片、每日汇总都直接用这个，只此一份）：
    - 现状快照必须还是今天的：今天一条成功快照都没刷出来时，算出来的是昨天一整天的
      增量，不能当成今天，返回 (0, 0)，前端另有「刷新失败」提示；
    - 基线必须是**真快照**：upload 或 download 至少有一个不为 0。两个都是 0 的那种是
      「登录失效 / 没拿到流量」的空快照，拿它相减会把站点几十 TiB 的累计量当成今日增量；
    - 「基线某一项为 0」不代表基线坏了，但要分两个指标看：
      * 下载（计费）：只要基线是真快照就能相减。一直只下免费种的账号累计计费下载本来就是
        0，以前要求「base.download>0 才肯相减」，这种站今天下了计费种也一直显示 0；
      * 上传：必须 base.upload>0 才算得出来。`base.upload=0` 既可能是「新号真的一字未传」，
        也可能是「那一行没解析出上传」——后者相减等于把站点累计上传（几十 TiB）当成今日上传，
        宁可显示 0（汇总侧显示「暂无」）也不给出一个假的大数。
    - `unknown_none=True` 时，「算不出来」的那一项返回 None 而不是 0，供每日汇总区分
      「今天真的 0」和「这条算不出来」，避免汇总与仪表盘各写一套守卫又漂移。
    """
    miss = (None, None) if unknown_none else (0, 0)
    if snap is None or base is None:
        return miss
    if getattr(base, "id", None) == getattr(snap, "id", None):
        return miss
    if str(getattr(snap, "updated_day", "") or "") != str(today):
        return miss
    base_up = int(getattr(base, "upload", 0) or 0)
    base_dl = int(getattr(base, "download", 0) or 0)
    if base_up <= 0 and base_dl <= 0:
        return miss
    up = int(getattr(snap, "upload", 0) or 0)
    dl = int(getattr(snap, "download", 0) or 0)
    if base_dl > 0:
        today_dl = max(0, dl - base_dl) if dl else 0
    elif dl > 0:
        # 基线计费下载为 0：这一项本身是正常数据，按 0 起算
        today_dl = dl
    else:
        today_dl = 0
    if base_up > 0:
        today_up = max(0, up - base_up) if up else 0
    else:
        today_up = None if unknown_none else 0
    return today_up, today_dl


class SiteStatistic(peewee.Model):
    """站点健康统计：每站一行，累加成功/失败次数，并记**最后一次**访问的耗时与状态。

    `seconds` 是最近一次的耗时（不是平均值），`lst_state` 0=成功 / 1=失败。
    """

    domain = peewee.CharField(unique=True)
    success = peewee.IntegerField(default=0)
    fail = peewee.IntegerField(default=0)
    seconds = peewee.IntegerField(default=0)
    # 最后一次访问状态：0 成功 / 1 失败
    lst_state = peewee.IntegerField(default=0)
    lst_mod_date = peewee.CharField(default="")
    created_time = peewee.DateTimeField(default=datetime.now)
    updated_time = peewee.DateTimeField(default=datetime.now)

    class Meta:
        database = database


class SiteIcon(peewee.Model):
    """站点图标缓存：favicon 抓一次存 base64，站点挂了也能正常显示。"""

    domain = peewee.CharField(unique=True)
    name = peewee.CharField(default="")
    url = peewee.CharField(default="")
    mime = peewee.CharField(default="image/x-icon")
    base64 = peewee.TextField(default="")
    created_time = peewee.DateTimeField(default=datetime.now)
    updated_time = peewee.DateTimeField(default=datetime.now)

    class Meta:
        database = database


def migrate_database():
    """执行数据库迁移，添加缺少的字段"""
    try:
        # 先看表在不在：brushaddlog 是新表，靠这个判断要不要做一次性回填
        try:
            _existing = {row[0] for row in database.execute_sql(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
        except Exception:  # noqa: BLE001
            _existing = set()
        _had_add_log = "brushaddlog" in _existing

        # 创建表（如果不存在）
        database.create_tables([
            Torrent, BrushTorrent, QBStatus,
            SiteUserData, SiteStatistic, SiteIcon,
            # 刷流加种失败退避表（失败候选次日重试）
            BrushFailRecord,
            # 每颗种子的当日下载流水（今日下载剔免费用）
            TorrentDayDl,
            # 删种记录（仪表盘「删种记录」模块）
            BrushDelRecord,
            # 种子 hash → 站点/免费时间的持久映射（替代把信息拼进种子名）
            SeedMeta,
            # 刷流加种流水（每日/每小时配额的唯一计数依据，只增不改）
            BrushAddLog,
            # 手工种自动导入的尝试记录（退避 / 失败上限，成功即删）
            SyncTry,
        ])

        # 第一次升级到带「加种流水」的版本：把近 7 天已加成功的种子补记进流水，
        # 否则升级瞬间所有站点的「今日已加」都会变 0，配额会放开跑一大截。
        if not _had_add_log:
            _backfill_add_log()

        # 策略页与规则引擎已移除：清掉历史规则 / 任务 / 审计表
        try:
            names = {row[0] for row in database.execute_sql(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            for table in ("rule", "task", "actionlog"):
                if table in names:
                    database.execute_sql(f'DROP TABLE IF EXISTS "{table}"')
                    logger.info(f"策略历史表已清理: {table}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"策略历史表清理失败: {e}")
        
        # torrentdaydl 结构升级：老版本没有 free_bytes / paid_bytes / is_free，重建即可
        try:
            cols = [c[1] for c in database.execute_sql("PRAGMA table_info(torrentdaydl)").fetchall()]
            if cols and "free_bytes" not in cols:
                database.execute_sql("DROP TABLE torrentdaydl")
                database.create_tables([TorrentDayDl])
                logger.info("torrentdaydl 结构升级完成（旧流水已清空重建）")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"torrentdaydl 结构检查失败: {e}")

        # 检查QBStatus表是否有free_space_size字段
        cursor = database.execute_sql("PRAGMA table_info(qbstatus)")
        columns = [column[1] for column in cursor.fetchall()]
        
        # 如果没有free_space_size字段，添加它
        if 'free_space_size' not in columns:
            logger.info("正在升级数据库：添加 free_space_size 字段到 QBStatus 表")
            with database.atomic():
                database.execute_sql("ALTER TABLE qbstatus ADD COLUMN free_space_size BIGINT DEFAULT 0")
            logger.info("数据库升级完成")

        # 种子表：促销类型 + H&R 标记（1.2.0 新增）
        cursor = database.execute_sql("PRAGMA table_info(torrent)")
        torrent_columns = [column[1] for column in cursor.fetchall()]
        if 'promotion' not in torrent_columns:
            logger.info("正在升级数据库：添加 promotion 字段到 Torrent 表")
            with database.atomic():
                database.execute_sql("ALTER TABLE torrent ADD COLUMN promotion VARCHAR(32) DEFAULT 'free'")
            database.execute_sql("CREATE INDEX IF NOT EXISTS torrent_promotion ON torrent(promotion)")
        if 'hit_and_run' not in torrent_columns:
            logger.info("正在升级数据库：添加 hit_and_run 字段到 Torrent 表")
            with database.atomic():
                database.execute_sql("ALTER TABLE torrent ADD COLUMN hit_and_run INTEGER DEFAULT 0")
            database.execute_sql("CREATE INDEX IF NOT EXISTS torrent_hit_and_run ON torrent(hit_and_run)")
        if 'hit_and_run_hours' not in torrent_columns:
            logger.info("正在升级数据库：添加 hit_and_run_hours 字段到 Torrent 表")
            with database.atomic():
                database.execute_sql("ALTER TABLE torrent ADD COLUMN hit_and_run_hours REAL DEFAULT 0")
        # 站点发布时间：与入库时间分开存，老数据留 NULL（选种时会记「缺少发布时间」）
        if 'pub_time' not in torrent_columns:
            logger.info("正在升级数据库：添加 pub_time 字段到 Torrent 表")
            with database.atomic():
                database.execute_sql("ALTER TABLE torrent ADD COLUMN pub_time DATETIME")
            database.execute_sql("CREATE INDEX IF NOT EXISTS torrent_pub_time ON torrent(pub_time)")
    except Exception as e:
        logger.error(f"数据库迁移失败: {str(e)}")
        raise
    # 迁移之后做一次完整性自检：索引坏了会让查询悄悄返回错结果（见函数说明）
    check_database_integrity()


def check_database_integrity() -> bool:
    """启动自检：索引与表不一致时重建索引，其它问题只告警。

    踩过的坑：torrent_pub_time 索引损坏后，「WHERE pub_time IS NULL」这类走索引的查询
    会返回假结果——实测 2600 多条 NULL 行被读成 0 条，另有一批老行看起来「发布时间在
    未来 8 小时」，据此排查会完全走偏。SQLite 的 REINDEX 是对这种问题的无损修复，
    所以这里只处理「row N missing from index X / wrong # of entries in index X」，
    其它完整性错误（页面损坏等）只记日志，绝不自动改动用户数据。
    """
    import re as _re

    try:
        rows = [str(r[0]) for r in database.execute_sql("PRAGMA quick_check").fetchall()]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"数据库完整性检查执行失败（跳过）: {e}")
        return True
    if not rows or rows == ["ok"]:
        return True

    bad_indexes, others = set(), []
    for msg in rows:
        m = _re.match(r"row \d+ missing from index (\w+)", msg) or \
            _re.match(r"wrong # of entries in index (\w+)", msg)
        if m:
            bad_indexes.add(m.group(1))
        elif msg != "ok":
            others.append(msg)

    for index in sorted(bad_indexes):
        try:
            database.execute_sql(f'REINDEX "{index}"')
            logger.warning(f"数据库索引 {index} 与表数据不一致，已自动重建（数据未改动）")
        except Exception as e:  # noqa: BLE001
            logger.error(f"重建索引 {index} 失败: {e}")
    if others:
        logger.error(
            "数据库完整性检查发现问题（未自动处理，建议先备份 data/ptbrush.db 再排查）: "
            + "；".join(others[:5])
        )
        return False
    return True

# 执行数据库迁移
# migrate_database()

class TorrentDayDl(BaseModel):
    """每颗种子的当日下载流水：用来把站点「毛下载量」里的免费时段剔出去。

    站点侧的下载量把免费流量也计进去了（家园实测如此），所以要靠本地的每分钟采样，
    按当时的促销状态把流量分到 free_bytes / paid_bytes 两个桶里。
    """

    hash = peewee.CharField(index=True)
    day = peewee.CharField(index=True)
    site = peewee.CharField(index=True, default="")
    base_size = peewee.BigIntegerField(default=0)
    last_size = peewee.BigIntegerField(default=0)
    free_bytes = peewee.BigIntegerField(default=0)
    paid_bytes = peewee.BigIntegerField(default=0)
    is_free = peewee.BooleanField(default=False)

    class Meta:
        database = database
        indexes = (
            (("hash", "day"), True),
        )

class BrushDelRecord(BaseModel):
    """一次删种：删了什么、为什么删。仪表盘「删种记录」直接读这张表。"""

    hash = peewee.CharField(index=True, default="")
    name = peewee.TextField(default="")
    site = peewee.CharField(index=True, default="")
    torrent_id = peewee.CharField(default="")
    size = peewee.BigIntegerField(default=0)
    uploaded = peewee.BigIntegerField(default=0)
    ratio = peewee.FloatField(default=0)
    seeding_time = peewee.BigIntegerField(default=0)
    reason = peewee.CharField(default="")          # 一句话原因，界面显示用
    rule = peewee.CharField(default="")            # 规则来源：过期/无活动/促销失效/条件/体积/手动
    detail = peewee.TextField(default="")          # 具体数值


class SeedMeta(BaseModel):
    """qB 种子 ↔ 站点 / 免费截止时间的持久映射，按 infohash 关联。

    加种成功后写一行；读种子时按 hash 查它，站点和免费时间就不再依赖种子名。
    Torrent 表只是候选池（每轮抓取会变），不能拿来长期对账，所以单独一张只增不改的表。
    """

    hash = peewee.CharField(unique=True, index=True)
    site = peewee.CharField(index=True)
    torrent_id = peewee.CharField(default="")
    name = peewee.CharField(default="")
    free_end_time = peewee.DateTimeField()

    class Meta:
        database = database


class SyncTry(BaseModel):
    """手工加进刷流分类的种子：自动导入的尝试记录（同一颗别每轮重打站点）。

    背景：老版本只在站点页留了一个「同步」按钮，手工拖进 qB 分类的种子要人点一次
    才能被认出来。做成定时自动导入后，麻烦的是「认不出来的那几颗」——每 5 分钟一轮
    都会重新导出 .torrent、再去站内搜一次，既打站点又刷日志。这张表按 infohash 记
    「试了几次、上次什么结果」，自动导入按它做退避：
    - 6 小时内试过的不再试（`AUTO_RETRY_HOURS`）；
    - 连续失败到 5 次就不再自动重试（`AUTO_MAX_ATTEMPTS`），留给站点页的手动同步；
    - **导入成功立刻删掉这一行**：seedmeta 里已有映射，这颗种子从此走正常管理链路。
    """

    hash = peewee.CharField(unique=True, index=True)
    attempts = peewee.IntegerField(default=0)
    status = peewee.CharField(default="")       # applied / unknown_site / no_tid / error ...
    message = peewee.CharField(default="")
    last_time = peewee.DateTimeField(default=datetime.now, index=True)

    class Meta:
        database = database


class BrushAddLog(peewee.Model):
    """刷流加种流水：每成功加一颗记一行，只增不改、不随删种回收。

    为什么单独一张表：每日/每小时加种配额如果从 seedmeta 反查，会踩两个坑——
    删种时 seedmeta 会被一起清掉（配额名额被「退回」，加完就删可以无限刷），
    拿不到 infohash 的种子又根本不会写 seedmeta（配额少算）。
    流水表只记「这一刻往下载器加成功了一颗」，删种、改名都不影响计数。
    只保留最近 7 天，够 24 小时/1 小时两个窗口用。
    """

    site = peewee.CharField(index=True)
    torrent_id = peewee.CharField(default="")
    hash = peewee.CharField(default="", index=True)
    created_time = peewee.DateTimeField(default=datetime.now, index=True)

    class Meta:
        database = database


def _backfill_add_log(days: int = 7) -> None:
    """一次性把近 N 天「刷流加的种」补进 BrushAddLog（只在新建表时跑）。"""
    try:
        cutoff = datetime.now() - timedelta(days=days)
        query = (
            SeedMeta.select(
                SeedMeta.hash, SeedMeta.site, SeedMeta.torrent_id, SeedMeta.created_time
            )
            .join(
                Torrent,
                on=(
                    (SeedMeta.site == Torrent.site)
                    & (SeedMeta.torrent_id == Torrent.torrent_id)
                ),
            )
            .where(
                (SeedMeta.created_time >= cutoff)
                & (Torrent.brushed == True)  # noqa: E712
                & (SeedMeta.torrent_id != "")
            )
        )
        rows = list(query)
        for row in rows:
            BrushAddLog.insert(
                site=str(row.site or ""),
                torrent_id=str(row.torrent_id or ""),
                hash=str(row.hash or ""),
                created_time=row.created_time,
            ).execute()
        logger.info(f"加种流水表初始化完成：已回填近 {days} 天 {len(rows)} 条记录")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"回填加种流水失败（配额从 0 开始计）: {e}")



