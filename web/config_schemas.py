"""
PUT /api/config 的输入校验 schema。

跟 PTBrushConfig 区分开：这里接受"前端友好的 {value, unit}"形态，
校验通过后再走 web.config_serializer.to_unit_string 拼成 toml 中的字符串字段。
"""
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from config.config import parse_time_ranges


SizeUnit = Literal["B", "KiB", "MiB", "GiB", "TiB"]


class SizeWithUnit(BaseModel):
    value: float = Field(ge=0)
    unit: SizeUnit


class BrushInput(BaseModel):
    min_disk_space: SizeWithUnit
    # 默认站点体积配额（GiB，0=不限制）：站点自己没单独设上限时用这个值
    site_quota: float = Field(default=0, ge=0, le=1_000_000)
    max_downloading_torrents: int = Field(ge=1, le=100)
    # 低速种子不占下载位：低于该下载速度（MiB/s）持续 download_cycle 秒（「判定窗口」，默认 1200 秒）就不计入上限；0 关闭
    download_speed_min: float = Field(default=2.0, ge=0, le=1024)
    slow_delete_minutes: int = Field(default=15, ge=0, le=1440)
    slow_delete_speed: float = Field(default=1.0, ge=0, le=1024)
    # 低速上传持续 N 分钟就删（盒子专用）：独立开关 + 阈值单位 MiB/s，0 分钟或 0 阈值关闭
    slow_up_delete_enabled: bool = False
    slow_up_delete_minutes: int = Field(default=0, ge=0, le=1440)
    slow_up_delete_speed: float = Field(default=0.1, ge=0, le=1024)
    # 无上传超时（分钟，0 = 关闭）：只对已下完的种生效，判的是「连续 N 分钟上传都是 0」。
    # 必须挡住负数——-1 分钟等于「所有已完成的种都超时」，下一次删种检查会把整批保种删掉，
    # 而这一项在 config.config 里没有边界，只能在校验层拦。
    max_no_activate_time: int = Field(default=0, ge=0, le=100000)
    free_end_delete_minutes: int = Field(default=20, ge=0, le=60)
    work_time: str = ""
    # 下载低速判定窗口（秒）：低于 download_speed_min 持续这么久就不占下载位
    download_cycle: int = Field(default=1200, ge=60)
    # 选种条件：允许的促销类型（free / free_2x / 2x / half_down / all）
    promotions: List[str] = ["free", "free_2x"]
    # 是否排除带 H&R 标记的种子
    exclude_hr: bool = True
    # 免费剩余不足 N 小时不下载
    min_free_hours: int = Field(default=5, ge=0, le=720)
    # 刷流任务执行间隔，单位分钟，底线 5 分钟（出厂默认 10）
    brush_interval: int = Field(default=10, ge=5, le=1440)
    # 参与刷流的站点（站点名），留空表示全部站点
    target_sites: List[str] = []
    # 留空名单时是否表示「一个都不参与」：True 则不刷任何站点（只有少数站点时用来关掉最后一个）
    target_none: bool = False
    # 多站点轮值：抓种侧每轮只抓一个站；下载侧按站点轮流分配并发位
    site_rotate_fetch: bool = False
    site_rotate_download: bool = False

    # ---- 刷流安全阀（全部带默认值，老前端不下发也不会报错）----
    seed_time: float = Field(default=12, ge=0)
    hr_seed_time: float = Field(default=72, ge=0)
    seed_ratio: float = Field(default=1.0, ge=0)
    # 保种总量上限（GiB，0 = 关闭）：正在做种的已完成种子合计体积达到它就按做种时长从长到短删
    seed_volume_gb: float = Field(default=0, ge=0, le=1_000_000)
    # 掉线下载器忽略时长（小时，0 = 不忽略）：连续读不到满这么久就不计入保种总量统计
    seed_pool_offline_ignore_hours: float = Field(default=0, ge=0, le=720)
    # 条件删种每轮上限（0 = 不限制）；老前端不下发时用 20，避免整批同秒删
    condition_delete_max_per_round: int = Field(default=20, ge=0, le=500)
    include: str = ""
    exclude: str = ""
    size: str = "1-100"
    seeder: str = "20"
    pubtime: str = "60"
    fail_backoff_minutes: int = Field(default=1440, ge=0)
    qb_category: str = "ptbrush"
    check_interval: int = Field(default=5, ge=1, le=1440)

    # ---- 删种/抓种/抢种闸门（1.3.6，全部带默认值，老前端不下发也能用）----
    # 保护名单：标签或分类名，逗号分隔，命中就不参与任何自动删种
    keep_tags: str = ""
    # 删种时间窗（"8-22" / "20-23,0-6"），留空=全天
    delete_window: str = ""
    # 黑车：下载高 + 上传极低
    black_car_enabled: bool = False
    black_car_dl_speed: float = Field(default=5.0, ge=0, le=1024)
    black_car_up_speed: float = Field(default=0.5, ge=0, le=1024)
    black_car_minutes: int = Field(default=10, ge=0, le=1440)
    # 慢车：下载低 + 上传低
    slow_car_enabled: bool = False
    slow_car_dl_speed: float = Field(default=0.5, ge=0, le=1024)
    slow_car_up_speed: float = Field(default=0.2, ge=0, le=1024)
    slow_car_minutes: int = Field(default=5, ge=0, le=1440)
    # 添加超时：加入后 N 小时仍未下完就删
    add_timeout_hours: float = Field(default=0, ge=0, le=720)
    # 分享率口径：download / size
    ratio_mode: Literal["download", "size"] = "download"
    # 抓种闸门
    fetch_max_sleep_minutes: int = Field(default=0, ge=0, le=1440)
    max_add_per_hour: int = Field(default=0, ge=0, le=1000)
    # 抢种闸门
    auto_reannounce: bool = True
    reannounce_minutes: int = Field(default=5, ge=0, le=60)
    max_global_dl_speed: float = Field(default=0, ge=0, le=10240)
    max_global_up_speed: float = Field(default=0, ge=0, le=10240)

    @field_validator("size", "seeder", "pubtime")
    @classmethod
    def _validate_number_range(cls, v: str) -> str:
        import re
        v = str(v or "").strip()
        if not v:
            return ""
        if not re.fullmatch(r"\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?", v):
            raise ValueError("请输入数字或数字范围，例如 10 或 10-80")
        # 区间写反自动对调，避免存进去之后整站候选被静默过滤
        if "-" in v:
            low, high = v.split("-", 1)
            if float(low) > float(high):
                return f"{high}-{low}"
        return v

    @field_validator("include", "exclude")
    @classmethod
    def _validate_regex(cls, v: str) -> str:
        import re
        if v:
            try:
                re.compile(v)
            except re.error as e:
                raise ValueError(f"正则表达式无效：{e}")
        return v or ""

    @field_validator("work_time")
    @classmethod
    def _validate_work_time(cls, v: str) -> str:
        if v:
            parse_time_ranges(v)
        return v

    @field_validator("delete_window")
    @classmethod
    def _validate_delete_window(cls, v: str) -> str:
        """删种时间窗和 work_time 同一套语法，写错当场报错。"""
        if v:
            parse_time_ranges(v)
        return v

    @field_validator("promotions")
    @classmethod
    def _validate_promotions(cls, v: List[str]) -> List[str]:
        from config.config import normalize_promotions

        normalized = normalize_promotions(v)
        if not normalized:
            raise ValueError("促销类型至少要选一种")
        return normalized


class DownloaderInput(BaseModel):
    # 别名：站点绑定下载器时按它匹配
    alias: str = "默认"
    url: str
    auth_type: Literal["password", "api_key"] = "password"
    username: str = ""
    password: str = ""
    api_key: str = ""
    # 该下载器的默认保存路径：站点没填时种子落这里；留空用 qB 默认目录/_ptbrush
    save_path: str = ""


class DownloadersPayload(BaseModel):
    """下载器列表整体提交（新增/改名/删除都走这一个 PUT）。"""

    downloaders: List[DownloaderInput] = []
    # 下载器页的 tracker 映射规则文本；不传表示这次不改规则
    tracker_map: Optional[str] = None


class HeaderInput(BaseModel):
    key: str
    value: str = ""


class SiteInput(BaseModel):
    name: str
    # 解析器类型：mteam / nexusphp / rss；留空则后端自动推断
    type: str = ""
    # NexusPHP 站的根地址
    base_url: str = ""
    # RSS 站的订阅地址（保存时写入 options.rss_url）
    rss_url: str = ""
    cookie: str = ""
    headers: List[HeaderInput] = []
    # 下面三项（优先级 / 启用状态 / 超时）只有「站点配置」页会改。
    # 刷流配置页整份保存时不带它们，必须保持 None，让 merge 沿用 toml 里的原值；
    # 一旦给默认值（5 / True / 15），保存一次刷流配置就会把站点页里的设置冲成默认。
    priority: Optional[int] = Field(default=None, ge=0, le=999)
    enabled: Optional[bool] = None
    # 此站点使用的下载器别名；留空表示用第一个（主下载器）
    downloader: str = ""
    # 此站点的保存路径；留空则用所绑定下载器的默认保存路径
    save_path: str = ""
    # 站点 API Key（敏感字段，回传 *** 时后端保留旧值）
    api_key: str = ""
    # 站点请求用的 User-Agent（保存时写入 options.user_agent）
    user_agent: str = ""
    # 站点请求超时（秒），0 表示不限制（保存时写入 options.timeout）；None = 本次不改
    timeout: Optional[int] = Field(default=None, ge=0, le=300)
    # 是否走系统设置里的全局代理
    proxy: bool = False


class CookieCloudInput(BaseModel):
    # CookieCloud 服务器地址，留空则用公共服务器
    server: str = ""
    uuid: str = ""
    # 敏感字段：回传 *** 时后端保留旧值
    password: str = ""
    # 自动同步三项：None 表示「本次不改」。以前这里没有它们，GET 回来的
    # cookiecloud 段再 PUT 回去时，config.toml 里的这三行会被整段替换抹掉，
    # 用户什么都没改却把自动同步悄悄关了（auto_sync 默认 False）。
    auto_sync: Optional[bool] = None
    sync_interval: Optional[int] = Field(default=None, ge=5, le=1440)
    sync_triggers: Optional[List[Literal["always", "changed", "failed", "missing"]]] = None


class ConfigPayload(BaseModel):
    brush: BrushInput
    # 用户是否真的动过「参与刷流的站点」开关：没动过却把名单改窄，视为页面数据过期，直接拒绝
    targets_touched: bool = False
    # 下载器由独立的「下载器配置」页维护，刷流配置页可以不传
    downloader: Optional[DownloaderInput] = None
    sites: List[SiteInput] = []
    # 凭据已搬到「安全设置」页：这个页面不传时不要写空值覆盖已有配置
    cookiecloud: Optional[CookieCloudInput] = None


class TestDownloaderPayload(BaseModel):
    # 要测试哪个下载器：带上别名才能匹配到它自己保存的密码
    alias: str = ""
    url: str
    auth_type: Literal["password", "api_key"] = "password"
    username: str = ""
    password: str = ""
    api_key: str = ""


class TestSitePayload(BaseModel):
    name: str
    type: str = ""
    base_url: str = ""
    rss_url: str = ""
    cookie: str = ""
    # API Key（PeerGo / M-Team 这类走 API 的站需要；回传 *** 时后端保留旧值）
    api_key: str = ""
    # 测试连接也按站点的代理开关走全局代理；None = 本次没提，沿用站点配置里的开关
    # （旧前端不带这个字段时不能按 False 处理，否则「开了代理能连、测试报连不上」）
    proxy: Optional[bool] = None
    headers: List[HeaderInput] = []


class LoginPayload(BaseModel):
    password: str


class ChangePasswordPayload(BaseModel):
    # 当前密码：若当前未启用登录，可传空串
    current_password: str = ""
    # 新密码：传空串表示"关闭登录"
    new_password: str
