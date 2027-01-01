#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""
NexusPHP 通用适配器。

国内绝大多数 PT 站（含各种改版、换皮站）的种子列表都是 NexusPHP 结构：
一行一个种子，标题链到 details.php?id=xxx，下载走 download.php?id=xxx。

解析策略（不按固定列号取值，避免 rowspan 折叠分类列导致错位）：
1. 以 <tr> 切块，块内出现 details.php?id= 才算种子行
2. 找到「文本形如 1.23 GB」的单元格下标 i，则 seeders=cells[i+1]、leechers=cells[i+2]
   （NexusPHP 列序固定为 大小 -> 种子 -> 下载 -> 完成）
3. 促销识别三路并行：属性标记 / 正文中文标记 / 标题里的【免费】
4. 免费结束时间：优先解析「剩余时间 3天5小时」，解析不到按 default_free_hours 估算
"""
import base64
import html
import json
import re
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Generator, List, Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree as ET

from loguru import logger

from model import Torrent
from ptsite.base import BaseSiteSpider, _SafeFormat, human_size, opt_number, parse_iso_datetime, strip_tags, to_int

TR_OPEN_RE = re.compile(r"<tr\b[^>]*>", re.I)
# 必须排除 userdetails.php?id=xxx（页头"欢迎回来"里的用户链接），它的尾巴
# 恰好含有 details.php?id=... 这段子串，会把整块页头误判成种子行
DETAIL_RE = re.compile(r"(?<![A-Za-z])(?:plugin_)?details\.php\?id=(\d+)", re.I)
# 少数 NexusPHP 改版站不挂 details.php，改挂 download.php?id= 或
# torrents.php?action=download&id=（海豚/DIC Music 这类音乐站）。
# 取种子 id 时按「详情 → 下载链接」的顺序找，保证拿到的是种子 id 而不是分组 id。
ALT_ID_RES = [
    re.compile(r"(?<![A-Za-z])download\.php\?id=(\d+)", re.I),
    re.compile(r"action=download(?:&amp;|&)id=(\d+)", re.I),
    re.compile(r"(?<![A-Za-z])torrents\.php\?id=(\d+)", re.I),
]
# 「种子名」链接：details.php?id=NNN 的 <a> 里带 <b> 且文本够长。
# 做种数/下载数/评论数也是 details 链接（<b>414</b>），靠长度与纯数字区分，
# 用来判断「下一片段是不是已经换成了另一个种子」。
NAME_LIKE_RE = re.compile(
    r"""<a\b[^>]*(?<![A-Za-z])(?:plugin_)?details\.php\?id=\d+[^>]*>\s*<b>\s*([^<]{6,})""", re.I
)
# 任意「种子锚点」：用来在没有 <tr> 的 div 版式站里切行
ANY_ID_RE = re.compile(
    r"(?<![A-Za-z])(?:plugin_)?details\.php\?id=\d+"
    r"|(?<![A-Za-z])download\.php\?id=\d+"
    r"|action=download(?:&amp;|&)id=\d+",
    re.I,
)
SIZE_CELL_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(TiB|GiB|MiB|KiB|TB|GB|MB|KB|B)$", re.I)
CELL_SPLIT_RE = re.compile(r"<td\b[^>]*>", re.I)

SIZE_UNITS = {
    # PT 站显示的 "GB" 其实是 1024 进制：NexusPHP 用 /1024/1024/1024 格式化，
    # 只是把 GiB 写成了 GB（TTG 详情页同一个种子写 "23.22 GB (24,935,589,932 字节)"，
    # 24,935,589,932 / 1024³ = 23.22，按 1000³ 算则是 24.94，对不上）。
    # 这里以前按 1000 进制，于是列表页解析出的体积比真实值小 7.4%（GB）/4.9%（TB）：
    # 体积上限判断偏松（105GiB 的种能过 100GiB 的闸）、站点体积配额统计偏低、
    # qb 补齐时拿真实字节来比会误报「体积与站内不一致，可能只选了部分文件」。
    # profile / gazelle / store / 前端的换算一律是 1024 进制，这里跟它们对齐。
    "B": 1,
    "KB": 1024,
    "MB": 1024 ** 2,
    "GB": 1024 ** 3,
    "TB": 1024 ** 4,
    "KIB": 1024,
    "MIB": 1024 ** 2,
    "GIB": 1024 ** 3,
    "TIB": 1024 ** 4,
}

# 春天的「1日返还 / 3日返还 / 14日返还」：下载量先照常扣，满 N 天后才返还，
# 属于延迟免费而不是立即免费 —— 抓下来要先实打实占掉下载量，不能算进 free。
# 站点在促销格写「[ 1日返还 ]」，列表页图标 class 是 torrent-pro-refund-*。
REFUND_RE = re.compile(r"(?:[0-9]{1,2}|[一二三四五六七八九十]{1,3})\s*[日天]\s*返[还還]", re.I)
# 详情页「行为」那一行的操作按钮文案本身带「免费」二字（春天：加入保种(免费+加速)），
# 它就在促销窗口里，会被 free_texts 的「免费」命中，导致整站所有种子（含返还、半价、普通种）
# 全判成免费。判促销前先把这类按钮文字剔掉。
ACTION_NOISE_RE = re.compile(r"加入保种\s*[（(][^）)]{0,16}[）)]", re.I)

# 按促销强度从强到弱匹配，先命中先返回（"pro_free2up" 里也含 free，必须排前面）
PROMO_PATTERNS = [
    # 返还类不算免费，必须排在 free 前面，否则 class="torrent-pro-refund-*" 会被后面的规则吃掉。
    # 只认返还专用的 class，不认裸 "refund"：详情页顶部导航的「[ 返还 ]」链接 href 里
    # 可能带 refund 字样，认裸词会把整站种子（含真免费）全判成返还。
    (re.compile(r"torrent-pro-refund|refund-(?:left|right)|pro_refund", re.I), "refund"),
    (re.compile(r"twoupfree|pro_free2up|free2up|2xfree|2x_free|free_2x", re.I), "free_2x"),
    (re.compile(r"halfdown|pro_50|50pctdown|half_down|half_down_free", re.I), "half_down"),
    (re.compile(r"twoup|pro_2up|doubleup|pro_2x", re.I), "2x"),
    (
        re.compile(
            r"freeleech|pro_free"
            r"|class\s*=\s*[\"'][^\"']*free[^\"']*[\"']"
            r"|alt\s*=\s*[\"'][^\"']*free[^\"']*[\"']"
            # 图标文件名也算：TTG 详情的免费标记是 <img src="/pic/ico_free.gif">，
            # 没有 class/alt 可认，只在图片路径里写着 free。
            r"|src\s*=\s*[\"'][^\"']*(?:free|freeleech)[^\"']*[\"']",
            re.I,
        ),
        "free",
    ),
]
# H&R（Hit and Run）标记：多数站用 hitandrun 图标 / class，个别写在标题
HIT_AND_RUN_RE = re.compile(r"hitandrun|hit_and_run|hit-run|hit\s*and\s*run|h\s*&\s*r", re.I)
# 个别站（彩虹岛 ptchdbits）列表页不带任何 HR 标记，只在详情页写一行
# `<b>H&R: </b>3day` / `5day`；这里按「N day」判有没有 HR 考核
HR_DETAIL_RE = re.compile(r"H(?:&amp;|&)R\s*:?\s*(?:&nbsp;)?\s*</b>\s*([^<]{1,20})", re.I)
HR_DAYS_RE = re.compile(r"([\d.]+)\s*(?:day|d|天)", re.I)
# 详情页判定结果按 (站点, 种子 id) 缓存，避免每轮都去请求详情页
_HR_DETAIL_CACHE: Dict[tuple, tuple] = {}
HR_DETAIL_CACHE_TTL = 6 * 3600
# RSS 模式：RSS 条目只带标题/链接，促销、免费截止、体积、做种数都要去详情页取。
# 一轮抓种里同一条会被多次读到（RSS 固定只有几十条），缓存 10 分钟就够。
_DETAIL_STATUS_CACHE: Dict[tuple, tuple] = {}
DETAIL_STATUS_TTL = 600
# 「优惠历史」promotion.php?id=N 的缓存（瓷器/HDWinG 这类站只能从这里读促销）。
# 详情页读不到促销时每颗种子要多一次请求，同一轮里 detail_status 与加种前的促销复核
# 会重复读同一颗，靠这个缓存压掉一半。
_PROMO_HISTORY_CACHE: Dict[tuple, tuple] = {}
# 「读到了页面但读不出内容」的空状态（促销 none、体积 0、无 H&R）只能短缓存：
# 登录墙做得很长的站会绕过 _LOGIN_WALL_RE 的长度阈值，解析出来一包空状态，
# 按 10 分钟缓存等于这 10 分钟里整站种子都被当「体积 0 非免费」判掉，
# 抓种静默 0 产出。按 60 秒缓存，既不会每条每轮都重查，也不会把一次失败固化 10 分钟。
DETAIL_STATUS_BAD_TTL = 60
# 「已经核对过、这颗现在确实没有促销」的负缓存：详情页 10 分钟、优惠历史 3 分钟太短，
# 瓷器这类只能读 promotion.php 的站，一轮列表页兜底 + 一轮 RSS 就要为同一批老种重读一遍。
# 拉到 30 分钟：老种刚被管理员挂上免费最多晚半小时发现（新种第一次读到就判，不受影响），
# 换来的是第二轮起几乎不再为老种花请求。free 结论仍然只缓存 10 分钟（到期删种要准）。
DETAIL_STATUS_NONE_TTL = 1800
PROMO_HISTORY_NONE_TTL = 1800
# RSS 逐条核对前的优惠历史预筛（rss_promo_prefilter）只对「发帖超过这么久」的条目下结论：
# 刚发出来的种，管理员/系统的免费记录可能还没写进 promotion.php，这时判「没促销」会漏抓。
# 10 分钟足够站点把记录写进去，也不会把整页新种都放过详情页。
RSS_PREFILTER_MIN_AGE = 600
# RSS 条目自带的下载直链缓存（`_link_cache`）：只是「别为同一条重复拼 download.php」
# 的小优化。站点与 RSS 条目都可能累计几万颗种子，无上限涨下去一年就是几百 MB 常驻字典，
# 而 RSS 每轮都会重新给出这些链接，清空没有任何副作用。
LINK_CACHE_MAX = 5000
# 详情页说「这颗种子不在了」的明确措辞。只有命中这些（或 404/410）才下「站点已删种」的结论；
# 登录失效、2FA、限流页、改版空壳一律不算，交给调用方当作「判断不了」。
TORRENT_MISSING_RE = re.compile(
    r"(种子不存在|種子不存在|种子已删除|種子已刪除|该种子已被删除|該種子已被刪除|"
    r"种子已被删除|種子已被刪除|没有找到该种子|沒有找到該種子|未找到该种子|"
    # NexusPHP 原版的详情页兜底：id 查不到时渲染「错误 没有该ID的种子」
    r"没有该\s*ID\s*的种子|沒有該\s*ID\s*的種子|没有该id的种子|"
    r"torrent\s+not\s+found|torrent\s+has\s+been\s+deleted|invalid\s+torrent|"
    r"no\s+torrent\s+with\s+(this|that)\s+id|"
    r"the\s+torrent\s+you\s+requested\s+could\s+not\s+be\s+found)",
    re.I,
)
# 种子被站点冻结（还没删）的措辞：页面还在、下载链接没了，qB 的 tracker 回 "Torrent frozen"。
# 这种不能当「站点删种」删本地文件，但也不能一直当成「判断不了」。
TORRENT_FROZEN_RE = re.compile(
    r"(种子已被冻结|种子被冻结|种子已凍結|種子已被凍結|種子被凍結|"
    r"该种子已被冻结|該種子已被凍結|\[冻结\]|\[凍結\]|禁止下载|禁止下載|"
    r"torrent\s+(?:has\s+been\s+)?frozen|frozen\s+torrent)",
    re.I,
)
# 登录页/2FA 页的典型标记：出现这些说明「没登录或没验证」，不是种子被删
_LOGIN_WALL_RE = re.compile(r"takelogin\.php|take2fa\.php|login\.php\?", re.I)
# 详情页里指向「本种」的锚点（download.php?id=N / details.php?id=N）。
# 促销复核用它区分两种情况：有锚点、只是没有促销图标 = 站点明确说这颗不免费（"none"）；
# 连锚点都没有 = 这根本不是详情页（登录墙/维护页/验证码页），不能下结论（None）。
_DETAIL_ANCHOR_RE = re.compile(r"(?:download|details)\.php\?id=\d+", re.I)
# 详情页里「优惠历史 → 点击查询」的入口（瓷器/HDWinG 这类 hdchina 派生站）：
# 这类站服务端不在详情页/列表页渲染促销（列表是空的 sp_state_placeholder 占位），
# 促销只能从 promotion.php?id=N 的表格里读。
PROMO_HISTORY_LINK_RE = re.compile(r"promotion\.php\?id=\d+", re.I)
# 「优惠历史」页面的表头。正常页一定带这四个字（没有历史的种是「只有表头、没有数据行」）。
# 表头都没有 = 这不是优惠历史页：Cookie 失效跳到登录页、站点维护页、站点改版换了模板，
# 这三种都是 HTTP 200 的「假正常页」，只有靠表头才分得出来。
PROMO_HISTORY_HEADER_RE = re.compile(r"优惠类型|優惠類型")

# 「优惠历史」表格里的优惠类型文字 → 内部促销值；同时生效多行时按这个顺序取最划算的
_PROMO_RANK = {"free_2x": 4, "free": 3, "2x": 2, "half_down": 1}


def _promo_from_label(label: str) -> str:
    """把「优惠类型」单元格归一化成 free / free_2x / 2x / half_down，认不出返回空串。

    实测瓷器写的是英文 `Free` / `50%`；中文站可能写「免费」「2X免费」「半价」。
    30% 这类内部没有对应类型的优惠一律不认（返回空），宁可当没促销也不乱下结论。
    """
    text = (label or "").strip().lower()
    if not text:
        return ""
    free = ("free" in text) or ("免费" in text) or ("免費" in text)
    two = ("2x" in text) or ("２ｘ" in text) or ("双倍" in text) or ("2倍" in text)
    if free and two:
        return "free_2x"
    if free:
        return "free"
    if two:
        return "2x"
    if ("50%" in text) or ("50％" in text) or ("半价" in text) or ("半價" in text) or ("五折" in text):
        return "half_down"
    return ""
TAG_ANY_RE = re.compile(r"<[^>]+>")
# 判措辞前先把脚本/样式整块丢掉，再剥标签：只认页面上真正渲染出来的文字
_SCRIPT_STYLE_RE = re.compile(
    r"(<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>|[<>][^<>]*>)", re.S | re.I)
TITLE_ATTR_RE = re.compile(r"""title\s*=\s*["']([^"']+)["']""", re.I)
DATETIME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\s*(\d{2}:\d{2}(?::\d{2})?)")
# 「优惠剩余时间」的写法各家不同：天空/家园/观众/猫站写「4时9分」（小时=时、分钟=分），
# 高清杜比写「1天23时」，另一些站写「3小时20分钟」「2 days 5 hrs」「left: 30 min」。
# 原来的正则只认「小时/分钟」，遇到短格式会把 0 天 0 时 0 分算出来，直接掉进 +24h 兜底，
# 免费截止被系统性高估一天，免费到期后种子还在跑，站点就把流量记成下载量。
# 注意：不要用裸 left 做锚点，种子名里 "The Leftovers" 这种词会被误当成剩余时间。
REMAIN_RE = re.compile(
    r"(?:优惠剩余时间|剩余时间|剩餘時間|离过期时间还有|離過期時間還有|过期时间还有|限时|限時|剩余|剩餘|time\s*left)\s*[:：]?\s*"
    r"([0-9０-９a-zA-Z天日時时分秒小時\s]+)",
    re.I,
)
# 「剩余时间」里的天数：中文写「1天」「3日」，英文写「2 days」「5 day」「1d」。
# 以前这里只认 天/日，英文站的「2 days 5 hrs」会被算成 0 天 5 小时——免费期整整
# 少算两天，种子在「免费时间不足」那一步被拦掉，等于白丢一个免费种。
# d 要带边界，避免把 "5dxyz" 这种碎片当成天数。
REMAIN_DAY_RE = re.compile(r"([0-9０-９]+)\s*(?:天|日|days?\b|d\b)", re.I)
REMAIN_HOUR_RE = re.compile(r"([0-9０-９]+)\s*(?:小时|小時|hour|hrs|hr|h|时|時)", re.I)
REMAIN_MIN_RE = re.compile(r"([0-9０-９]+)\s*(?:分钟|分鐘|minute|mins|min|m|分)", re.I)
REMAIN_SEC_RE = re.compile(r"([0-9０-９]+)\s*(?:秒|sec|s)", re.I)
# 促销格里的绝对截止时间：<span title="2026-12-04 00:28:41">4时9分</span>
# 绝对时间比「还剩多少」可靠（不受请求延迟/页面缓存影响），优先用它。
FREE_END_ABS_RE = re.compile(
    r"""title\s*=\s*["']([0-9]{4}-[0-9]{1,2}-[0-9]{1,2}\s+[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?)["']""",
    re.I,
)
# 绝对时间的可信窗口：只认「未来且不超过 40 天」的时间戳，避免把发种时间、做种记录算进来
FREE_END_MAX_DAYS = 40
# 彩虹岛/CHDBits 的 h1 写法：(限时<span title="2026-12-18 01:27:28">10时6分</span>)
# 这一格才是免费截止。页面里同时还有一条与「发布时间」同值的时间戳（比截止时间早整整一轮，
# 常见是早 12 小时），如果把它也拿去 min()，免费截止会被算到过去，种子全部误判「免费时间不足」。
REMAIN_LIMIT_ABS_RE = re.compile(
    r"(?:限时|限時)[^\n]{0,80}?title\s*=\s*[\"']"
    r"([0-9]{4}-[0-9]{1,2}-[0-9]{1,2}\s+[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?)[\"']",
    re.I,
)
# 一个绝对时间戳要能当免费截止，它旁边必须真的写着促销：
# 观众站的窗口里只有「由 匿名 发布于 1天前」这一个戳，没有促销格，
# 旧逻辑把发布时间当截止，整站免费种都被算成「早已过期」。
PROMO_CONTEXT_RE = re.compile(
    r"限时|限時|剩余时间|剩餘時間|免费|免費|pro_free|pro_2x|pro_2up|twoupfree|promotion-tag|优惠",
    re.I,
)

_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")

# 详情页正文的「本种子…免费」声明（TTG：「本种子限时不计流量（Freeleech）下载！…到期时间为…」）。
# 主语是「本种子」，推荐区/评论区的促销图标不会这样写，可以越出 3200 字符窗口直接用全文判定。
SELF_FREE_RE = re.compile(
    r"本[种子種]\s*(?:限时|限時|免费|免費)?[^。！!<]{0,40}?"
    r"(?:freeleech|不计流量|不計流量|免费下载|免費下載|免流量)",
    re.I,
)

# 页面直接写死「到期时间为 2026-12-18 05:10」的站（TTG 的免费提示就是这种写法）。
# 这种是站点自己算好的绝对时间，比「还剩 10 小时」可靠，也不依赖 title 属性。
FREE_END_EXPLICIT_RE = re.compile(
    r"(?:到期时间|到期時間|过期时间|過期時間|结束时间|結束時間|expires?(?:\s*at)?|end\s*time)"
    r"\s*[:：为是]?\s*([0-9]{4}-[0-9]{1,2}-[0-9]{1,2}\s+[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?)",
    re.I,
)

LOGIN_RE = re.compile(r"(takelogin\.php|login\.php\?returnto|你还没有登录|请先登录|please login)", re.I)

# 种子名单元格里通常两行：粗体主标题 + `<br>` 后的副标题/标签。
# 副标题里常有「中字」「特效字幕」「简繁英」这类信息，主标题是英文时只有这里能看到。
SUB_BR_RE = re.compile(r"<br\s*/?>(.*?)(?:</td>|<td\b|</tr>)", re.S | re.I)


def split_tr_chunks(text: str) -> List[str]:
    """把页面按每个 `<tr` 的出现位置切成片段（内层 `<tr` 也算切点）。

    为什么不用 `<tr>…</tr>`：改版站（HDHome / CHD 这类）把种子名塞在内嵌
    小表格里（`<td><table class="torrentname"><tr><td>`），内层 `<tr>` 会把
    外层行切断，而且这类页面常常缺 `</tr>`，配平也配不平。切片段 + 由调用方
    把「含 details 链接的片段」与其后紧邻的片段拼回来，才不依赖闭合标签。
    """
    starts = [m.start() for m in TR_OPEN_RE.finditer(text)]
    if not starts:
        return []
    ends = starts[1:] + [len(text)]
    return [text[s:e] for s, e in zip(starts, ends)]


class NexusPhpSpider(BaseSiteSpider):
    TYPE = "nexusphp"
    # RSS 默认一次拉多少条：太小会漏掉免费种（新种把窗口挤满），太大则详情页请求变多、易被限流
    DEFAULT_RSS_ROWS = 50
    # 列表页兜底一轮最多核对多少颗的优惠历史（默认关，开了以后每颗一次请求，别无限翻）
    DEFAULT_LIST_PROMO_MAX = 120

    def __init__(self, cookie: str = "", headers=None, site_name: str = "", options: Optional[Dict[str, Any]] = None):
        super().__init__(cookie, headers, site_name, options)
        opts = self.options
        self.base_url = (opts.get("base_url") or "").rstrip("/")
        if not self.base_url:
            raise ValueError(f"[{self.site_name}] nexusphp 适配器需要 base_url")
        paths = opts.get("browse_paths") or opts.get("browse_path") or "torrents.php"
        # TTG（totheglory.im）的种子列表挂在 browse.php，torrents.php 直接 404
        if paths == "torrents.php" and "totheglory" in self.base_url:
            paths = "browse.php"
        self.browse_paths = [paths] if isinstance(paths, str) else list(paths)
        self.pages = max(1, int(opt_number(opts.get("pages", 1), 1, "pages", self.site_name)))
        self.page_param = opts.get("page_param", "page")
        self.page_start = max(0, int(opt_number(opts.get("page_start", 0), 0, "page_start", self.site_name)))
        self.default_free_hours = max(
            0.0,
            opt_number(opts.get("default_free_hours", 24), 24, "default_free_hours", self.site_name),
        )
        self.download_url_template = opts.get("download_url_template") or ""
        # 站点把链接协议写错时（如彩虹岛的 httpss://），只提醒一次，别每颗种子刷一行
        self._bad_scheme_logged = False
        self.free_texts = list(opts.get("free_texts") or ["免费", "限时免费", "促销", "２Ｘ免费", "2X免费"])
        # HR 判定位置：list=按列表页标记（默认）；detail=列表页没有标记，逐条查详情页
        # 彩虹岛（ptchdbits）属于后者，列表页连 hitandrun 类名都没有，只有详情页写 H&R: Nday
        mode = str(opts.get("hr_check") or "").strip().lower()
        if mode not in ("list", "detail"):
            mode = "detail" if "ptchdbits" in self.base_url.lower() else "list"
        self.hr_check_detail = mode == "detail"

        # ---- RSS 源模式 ----
        # 站点填了 rss_url 就把「种子列表」换成 RSS：RSS 只负责给 id/标题/download 链接，
        # 促销、免费剩余、H&R、体积、做种数全部用 cookie 到详情页核对。
        # rss_fetch=false 可以显式关掉（想留着 RSS 但仍然按列表页抓的站）。
        # `rss_urls` 多地址也认：第一个当「主 RSS 地址」（站点身份/passkey 推导都用它），
        # 全部地址逐条拉（见 _rss_free_torrents）。以前只读 rss_url，只填多地址的站
        # 会静默退回列表页抓取。
        from config.config import first_rss_url, rss_url_list

        self.rss_urls_all = rss_url_list(opts)
        self.rss_url = first_rss_url(opts) or str(opts.get("rss_url") or "").strip()
        self.rss_fetch = bool(self.rss_urls_all or self.rss_url) and self._truthy(opts.get("rss_fetch"), True)
        self.rss_detail_check = self._truthy(opts.get("rss_detail_check"), True)
        # rows：RSS 一次给多少条，决定「抓种窗口」有多大。
        # 站点默认只给 10 条，新种几分钟就把免费种挤出窗口，抓种会整段漏掉
        # （彩虹岛、高清杜比实测：rows=10 只抓到 6 条免费种，调到 50 条同一个站抓到 33 条）。
        # 所以 0/不填一律按 50 处理，不再有「按地址原样」这个容易踩坑的分支。
        self.rss_rows = int(opt_number(opts.get("rss_rows") or 0, 0, "rss_rows", self.site_name))
        if self.rss_rows <= 0:
            self.rss_rows = self.DEFAULT_RSS_ROWS
        # 单轮最多产出多少条（0 表示不限）
        self.rss_max = int(opt_number(opts.get("rss_max") or 0, 0, "rss_max", self.site_name))
        # ---- 列表页 + 优惠历史兜底（站点级开关，默认关）----
        # 给「促销只在 promotion.php 里、RSS 窗口又很窄」的站（瓷器 / HDWinG 派生站）补一条通道：
        # RSS 只给最近 rows 条，滑出窗口的免费种再也抓不到；列表页一页有一百多颗、覆盖更宽，
        # 但列表页促销格对这些站是空占位，只能逐颗读一次优惠历史。代价 = 1 次列表页 + N 次
        # promotion.php（N 上限 list_promo_max），配合 30 分钟负缓存，第二轮起基本不再花请求。
        self.list_promo_fallback = self._truthy(opts.get("list_promo_fallback"), False)
        self.list_promo_max = int(
            opt_number(opts.get("list_promo_max") or 0, 0, "list_promo_max", self.site_name)
        )
        if self.list_promo_max <= 0:
            self.list_promo_max = self.DEFAULT_LIST_PROMO_MAX
        # ---- RSS 逐条核对前先用优惠历史筛一遍（站点级开关，默认关）----
        # 开了以后，RSS 的每一条先花 1 次请求读 promotion.php 判促销：
        # 判「不可能是免费」的直接不进详情页（详情页是最贵的一次请求，实测瓷器 ~5 秒/颗）；
        # 判免费 / 判不了 / 新种（发帖不足 10 分钟，优惠历史可能还没落库）才照常读详情页拿
        # 体积、做种数、H&R、免费截止。判过没促销的种子有 30 分钟负缓存，第二轮起几乎零成本。
        # 只对这种站开：优惠历史不可靠的站（详情页才写促销）开了会漏抓，所以默认关。
        self.rss_promo_prefilter = self._truthy(opts.get("rss_promo_prefilter"), False)
        # 下载模板里可以写 {passkey}：站点通常只在 RSS 地址里带 passkey（页面没有单独填它的地方），
        # 所以没写 options.passkey 时从 rss_url 里取一次，否则模板会拼出一个空 passkey 的直链，
        # 加种时被站点回登录页 / 403，表现为「下载种子内容失败」且看不出原因。
        self.passkey = str(opts.get("passkey") or "").strip()
        if not self.passkey:
            # passkey 在任意一条 RSS 地址里都可能出现，按「主地址优先，再依次看其它地址」取。
            for one_url in [self.rss_url] + list(self.rss_urls_all or []):
                guess = re.search(r"[?&]passkey=([^&\s]+)", one_url or "")
                if guess:
                    self.passkey = guess.group(1).strip()
                    break
        # RSS 里带的直链（多数带 passkey），优先用它下载，避免再拼 download.php 被站点当 404
        self._link_cache: Dict[str, str] = {}

    @staticmethod
    def _truthy(value, default: bool = True) -> bool:
        """配置里的开关容错：true/1/yes 为真，false/0/no/off/否 为假。"""
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() not in ("", "0", "false", "no", "off", "否")

    # ---------------- 地址拼装 ---------------------------

    def _promotion_variants(self) -> List[Dict[str, Any]]:
        """按促销筛选拼出的列表页参数变体。

        NexusPHP 家族用 `spstate` 过滤促销，但**各站编号含义不统一**：
        HDHome 实测 spstate=1 是无促销、2 是免费、3 是 2X、4 是 2X免费；
        另一些站的 0/1/2 含义又不一样。所以这里不猜语义，把候选编号挨个抓
        一遍，最后统一交给 `_promotion_of` 按真实标记过滤 —— 宁可多请求几页，
        也不要因为映射猜错而漏掉免费种。

        站点可在 options 里用 promotion_params 覆盖（例如 [{"spstate": 2}]）。
        """
        if "all" in self.promotions:
            return []  # 不限促销时抓默认列表页就够
        conf = self.options.get("promotion_params")
        if conf:
            return [dict(p) for p in conf]
        nums = [1, 2, 3, 4]
        # 5/6 在部分站是更弱的促销：朋友站实测 spstate=6 整页 50% 下载、5 是半价精选，
        # 1~4 里完全没有半价种。只勾免费类促销时没必要多抓这两页，勾了半价才加上。
        if any(p in self.promotions for p in ("half_down", "2x")):
            nums += [5, 6]
        return [{"spstate": n} for n in nums]

    def _browse_urls(self) -> List[str]:
        browse_params = self.options.get("browse_params")
        extra = self.options.get("extra_params") or {}
        if isinstance(extra, str):
            extra = dict(p.split("=", 1) for p in extra.split("&") if "=" in p)
        base_variants: List[Dict[str, Any]] = []
        if browse_params:
            for item in browse_params:
                params = dict(item) if isinstance(item, dict) else {}
                params.update(extra)
                base_variants.append(params)
        else:
            base_variants.append(dict(extra))

        promo_variants = self._promotion_variants()
        variants: List[Dict[str, Any]] = []
        if promo_variants:
            for pv in promo_variants:
                for bv in base_variants:
                    params = dict(bv)
                    params.update(pv)
                    variants.append(params)
        else:
            variants = base_variants

        urls = []
        for path in self.browse_paths:
            base = urljoin(self.base_url + "/", path)
            for params in variants:
                for page in range(self.page_start, self.page_start + self.pages):
                    query = dict(params)
                    if self.pages > 1 or page > self.page_start:
                        query[self.page_param] = page
                    full = f"{base}?{urlencode(query)}" if query else base
                    urls.append(full)
        return urls

    # ---------------- 抓取 ---------------------------

    def _rows_of(self, text: str) -> List[str]:
        """把 HTML 拼回「一行一个种子」。

        HDHome / CHD 这类改版站的一个种子会横跨两个外层 <tr>：名字与促销图标在
        `<tr class="sticky_top">`，大小 / 做种 / 下载在紧接着的下一段。所以从
        含种子链接的片段开始，往后累积，直到出现容量格为止；一旦下一片段里
        出现了「长标题链接」就说明已经换到下一个种子了，立刻收手。

        单层结构的站（绝大多数 NexusPHP），拼第一片就能找到容量格，行为与
        原来的一行一段完全一致。
        """
        row_split = str(self.options.get("row_split") or "").strip()
        if row_split:
            # 站点给了 row_split（行首标记的正则）就精确切行：按锚点留余量的切法会把
            # 「上一行末尾的促销标签 / 下一行开头的图标」滚进本行窗口，造成促销错配。
            # TTG 的 <tr> 里一个种子的信息横跨多段，通用合并逻辑会把相邻两个种子并成
            # 一行（840870 的行里混进了 32850、842226 的 free 图标），所以必须按行首切。
            chunks = []
            starts = [m.start() for m in re.finditer(row_split, text, re.I)]
            for k, start in enumerate(starts):
                end = starts[k + 1] if k + 1 < len(starts) else len(text)
                seg = text[start:end]
                if DETAIL_RE.search(seg) or any(r.search(seg) for r in ALT_ID_RES):
                    chunks.append(seg)
            # 每一段本身就是完整一行，不能再走下面的「向后合并」逻辑，否则会把相邻两行
            # 拼成一个种子（憨憨 100 行会被合并成 50 行）
            return chunks
        chunks = split_tr_chunks(text)
        if not chunks:
            # div 版式站（憨憨这类 Tailwind 改版 NexusPHP）没有 <tr>，退回「种子锚点」
            # 切片：每个锚点向前留 400 字符余量（名字通常在链接里），一直切到下一个
            # 锚点的余量位置为止。
            anchors = sorted({max(0, m.start() - 400) for m in ANY_ID_RE.finditer(text)})
            for k, start in enumerate(anchors):
                end = anchors[k + 1] if k + 1 < len(anchors) else len(text)
                seg = text[start:end]
                if ANY_ID_RE.search(seg):
                    chunks.append(seg)
        rows: List[str] = []
        i = 0
        while i < len(chunks):
            if not (DETAIL_RE.search(chunks[i]) or any(r.search(chunks[i]) for r in ALT_ID_RES)):
                i += 1
                continue
            joined = chunks[i]
            j = i + 1
            while j < len(chunks) and j <= i + 4:
                if NAME_LIKE_RE.search(chunks[j]):
                    break  # 下一片段是下一个种子的标题，别吞进来
                joined += chunks[j]
                j += 1
                if self._parse_numbers(self._split_cells(joined))[0] > 0:
                    break
            rows.append(joined)
            i = j
        return rows

    # 详情页上的促销标记写在 <font class='free' ...> / class='twoupfree' 这类属性里。
    # 列表页的推断会因为「剩余时间」估不出来而误判，详情页是判断是否真免费的唯一权威信号。
    #
    # 但详情页不能全文扫描：不少站的底部有「同片其他版本」表格，那些版本各带自己的
    # 促销图标（天空 642737 的免费图标属于 1080p/720p 版本，本种 2160p 并不免费）。
    # 所以只扫「本种子标题 + 促销标签」附近的一小段窗口，锚点取以下几类元素最早出现处。
    DETAIL_ANCHORS = ["<h1", 'class="title"', 'class="torrent-title"', "torrent-title"]

    DETAIL_PROMO = [
        # 春天的 1日/3日/14日返还：列表页图标 class 是 torrent-pro-refund-left/right
        (re.compile(r'class=["\'][^"\']*torrent-pro-refund', re.I), "refund"),
        (re.compile(r"class=['\"](?:twoupfree|pro_free2up|free2up|2xfree|free_2x)['\"]", re.I), "free_2x"),
        # 憨憨（Tailwind 改版）：标题下方的促销标签，2X免费 与 免费 是不同类名，必须排在前面
        (re.compile(r'class=["\'][^"\']*promotion-tag-2xfree', re.I), "free_2x"),
        (re.compile(r"class=['\"](?:halfdown|half_down|pro_50)['\"]", re.I), "half_down"),
        (re.compile(r"class=['\"](?:twoup|pro_2up)['\"]", re.I), "2x"),
        (re.compile(r"class=['\"](?:free|freeleech|pro_free)['\"]", re.I), "free"),
        # 憨憨：标题后的免费标签（非免费种这里是空的 div，CSS 里同名文本不会被 class=" 前缀命中）
        (re.compile(r'class=["\'][^"\']*promotion-tag-free', re.I), "free"),
    ]

    # 明确指向「本种子」的站内专属文案，出现在详情页正文（介绍最下方）而不是标题区，
    # 允许全文匹配。TTG 的免费种会在介绍末尾追加一行红色 Freeleech 说明。
    DETAIL_PROMO_TEXT = [
        (re.compile(r"限时不计流量", re.I), "free"),
    ]

    @classmethod
    def _detail_window(cls, html: str, torrent_id) -> str:
        """截取详情页里属于「本种子」的标题窗口，避免把别的种子/别的版本的促销图标算进来。

        注意不要改成「以 <h1 为锚点」：大页面的关联推荐区里还挂着别的免费种，
        全文找 pro_free 会把它们算到本种头上，只有下载链接这一段的图标才属于本种。
        """
        anchors = list(cls.DETAIL_ANCHORS) + [
            f"download.php?id={torrent_id}",
            f"details.php?id={torrent_id}",
        ]
        positions = sorted({p for p in (html.find(a) for a in anchors) if p >= 0})
        if not positions:
            return ""
        start = positions[0]
        return html[max(0, start - 600): start + 2600]

    def promotion_of_torrent(self, torrent_id) -> Optional[str]:
        """读种子详情页，返回站点当前给的促销类型；拿不到「本种详情页」时返回 None。

        返回 None 的语义是「这次判断不了，别下结论」：「促销复核」拿到 None 只跳过、
        不删种。反过来返回 "none" 就是「站点明确说这颗不免费」，复核会立刻删种。
        区别很关键：Cookie 过期、站点 404、二次验证拦截时页面里一个促销图标都没有，
        以前这里会如实返回 "none"，复核把该站所有在下载的种子连文件删掉
        （白烧下载量，还可能踩 H&R）。所以这里补上和 `_detail_status` 同一套拦截。
        """
        try:
            tid = int(torrent_id)
            url = f"{self.base_url}/details.php?id={tid}"
            resp = self.fetch(url)
            html = resp.text or ""
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{self.site_name}] 详情页取促销失败 id={torrent_id}: {e}")
            return None
        status_code = int(getattr(resp, "status_code", 200) or 0)
        if status_code and status_code >= 400:
            self._warn_promo_page_once(
                f"详情页 {torrent_id} 返回 HTTP {status_code}，本次促销复核不下结论"
            )
            return None
        if not html.strip():
            self._warn_promo_page_once(f"详情页 {torrent_id} 返回空内容，本次促销复核不下结论")
            return None
        if _LOGIN_WALL_RE.search(html) and len(html) < 40000:
            self._warn_promo_page_once(
                "详情页被登录墙/二次验证拦截（Cookie 失效或站点要求 2FA），"
                "本次促销复核不下结论；请重新复制 Cookie"
            )
            return None
        # 窗口定位失败时退回「本种标题起 4000 字符」，与 _parse_detail_page 同口径。
        # 绝不能退回整个 html：详情页底部「同片其他版本」表格里每个版本各带自己的促销图标，
        # 全文扫描会把别的版本的 free 算到本种头上（天空 642737 就是典型），
        # 「促销复核」据此以为还在免费、该删的不删。
        window = self._detail_window(html, tid)
        if not window:
            h1 = html.find("<h1")
            window = html[h1:][:4000] if h1 >= 0 else html[:4000]
        for pattern, name in self.DETAIL_PROMO:
            if pattern.search(window):
                return name
        for pattern, name in self.DETAIL_PROMO_TEXT:
            if pattern.search(html):
                return name
        # 与 _parse_detail_page 对齐：那边还会认正文里「本种子…免费下载」这类声明。
        # 这里不认的话，同一个详情页加种时判 free、到「促销复核」却判 none，复核会把
        # 刚到手的免费种当「促销已结束」直接删掉（白烧下载量，还可能踩 H&R）。
        if SELF_FREE_RE.search(strip_tags(html)):
            return "free"
        # 到这里是「页面上没有任何促销标记」：只有确认这一页真是本种的详情页
        # （正文里带 download.php / details.php 链接）才能把它当 "none"。
        # 登录墙、维护页、验证码页同样没有促销图标，但它们不含这些锚点——
        # 不区分的话，Cookie 一过期整站种子会被当成「促销已结束」删掉。
        if not _DETAIL_ANCHOR_RE.search(html):
            self._warn_promo_page_once(
                f"详情页 {torrent_id} 不含本种下载/详情锚点（很可能是登录墙或错误页），"
                "本次促销复核不下结论；请重新复制 Cookie"
            )
            return None
        # 瓷器（HDWinG/hdchina）这类站：详情页和列表页都不渲染促销（列表是空的
        # <span class="sp_state_placeholder">，服务端不填），唯一可信来源是
        # 「优惠历史 → promotion.php?id=」。这里放在最后：只有确认这是真详情页
        # 且页面上确实挂着优惠历史入口时才多拉一次，别给别的站凭空加请求。
        if PROMO_HISTORY_LINK_RE.search(html):
            hist = self._promotion_from_history(tid)
            if hist is None:
                # 优惠历史页取不到 / 是登录墙维护页：这次判不了，别把「判不了」说成「不免费」，
                # 否则促销复核会立刻删掉正在免费的种
                return None
            if hist and hist.get("unreliable"):
                # 优惠历史页这次是 HTTP 4xx/5xx 或空响应：同样只是「判不了」。
                # 以前把 unreliable 的 none 原样返回，「促销复核」就把它当「促销已结束」，
                # 立刻把正在免费下载的种子连文件删掉（白烧下载量，还可能踩 H&R）——
                # 一次 CDN 502 就能触发。这里和 hist is None 一样不下结论。
                self._warn_promo_page_once(
                    f"优惠历史页 {torrent_id} 返回异常（HTTP 错误或空内容），"
                    "本次促销复核不下结论"
                )
                return None
            if hist:
                return str(hist.get("promotion") or "none")
        return "none"

    def _promotion_from_history(self, torrent_id) -> Optional[Dict[str, Any]]:
        """从「种子优惠详情」promotion.php?id=N 读出当前生效的促销。

        瓷器（HDWinG / hdchina 派生站）服务端**不在详情页渲染促销**，列表页里也只是
        `<span class="sp_state_placeholder" id="N"></span>` 这种空占位（站点自己的 JS
        也没填），所以详情页和列表页都读不到「免费」——实测 850457、850498 正在 Free 到
        第二天，详情页里一个「免费 / Free」字样都没有（免费=0、free=0、2X=0）。
        唯一可信来源是这个表格：优惠类型 / 开始时间 / 截止时间 / 操作人。

        只认「开始 <= 现在 < 截止」的行（同一颗会堆多条记录，管理员记录和系统记录常常
        重叠）；多行同时生效时按 free_2x > free > 2x > half_down 取最划算的一条。
        拉不到页面返回 None（不下结论）；页面上没有生效行返回 {"promotion": "none"}。
        """
        tid = str(torrent_id)
        key = (self.domain_key, tid)
        now_ts = time.time()
        hit = _PROMO_HISTORY_CACHE.get(key)
        if hit:
            # 读到「免费」缓存久一点（10 分钟）；读到「无促销」按负缓存 30 分钟——
            # 这些站每条列表页种子都要单独读一次优惠历史，老种绝大多数一直没促销，
            # 3 分钟缓存等于每轮都重读一遍同一批。代价：老种刚被挂上免费最多晚半小时发现
            # （新种第一次读到就判，不受影响）。free 结论仍按 10 分钟，到期删种要准。
            ttl = PROMO_HISTORY_NONE_TTL if str(hit[1].get("promotion") or "none") == "none" else 600
            if now_ts - hit[0] < ttl:
                return dict(hit[1])
        try:
            resp = self.fetch(f"{self.base_url}/promotion.php?id={tid}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{self.site_name}] 优惠历史页取不到 id={tid}: {e}")
            return None
        text = resp.text or ""
        if int(getattr(resp, "status_code", 200) or 0) >= 400 or not text.strip():
            logger.warning(
                f"[{self.site_name}] 优惠历史页异常 id={tid}"
                f"（HTTP {getattr(resp, 'status_code', '?')}），本条按「无促销」处理"
            )
            # unreliable 标记：调用方（促销复核）继续按 none 处理，维持「宁可判无促销」的老行为；
            # 但 RSS 预筛不能拿它下结论 —— 请求失败被当成「这颗没促销」就会整轮把免费种筛掉。
            return {"promotion": "none", "unreliable": True}
        # 200 也可能是「假正常页」（登录墙 / 维护页 / 改版模板）：连「优惠类型」表头都没有。
        # 以前这里直接返回 none，一旦 Cookie 在免费期内失效，促销复核会把正在免费的种
        # 判成「促销已结束」删掉。没有表头就不下结论（None），让调用方保留原判定。
        if not PROMO_HISTORY_HEADER_RE.search(text):
            self._warn_promo_page_once(
                f"优惠历史页 {tid} 没有「优惠类型」表头（很可能是登录墙或维护页），"
                "本次促销复核不下结论；请重新复制 Cookie"
            )
            return None
        now = datetime.now()
        best: Optional[Dict[str, Any]] = None
        best_rank = -1
        # 注意：这里必须先按 <tr> 切行再剥标签。若先对整个页面做去标签（脚本/样式整块丢），
        # <tr>/<td> 也会一起没了，一行都匹配不到——2027-01-01 第一版就是这样，线上仍报
        # 「全都不是免费种」。
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", text, re.S):
            cells = [strip_tags(c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
            if len(cells) < 3:
                continue
            label, start_raw, end_raw = cells[0], cells[1], cells[2]
            promotion = _promo_from_label(label)
            if not promotion:
                continue
            start = self._parse_promo_time(start_raw)
            end = self._parse_promo_time(end_raw)
            if start is None or end is None or not (start <= now < end):
                continue
            rank = _PROMO_RANK.get(promotion, 0)
            if rank > best_rank:
                best_rank = rank
                best = {
                    "promotion": promotion,
                    "free_end": end if promotion in ("free", "free_2x") else None,
                }
        if best:
            logger.debug(
                f"[{self.site_name}] 优惠历史 {tid}：当前 {best['promotion']}，"
                f"截止 {best.get('free_end') or '（非免费种，不计截止）'}"
            )
            _PROMO_HISTORY_CACHE[key] = (now_ts, dict(best))
            if len(_PROMO_HISTORY_CACHE) > 4000:
                _PROMO_HISTORY_CACHE.clear()
            return best
        _PROMO_HISTORY_CACHE[key] = (now_ts, {"promotion": "none"})
        return {"promotion": "none"}

    @staticmethod
    def _parse_promo_time(raw: str) -> Optional[datetime]:
        text = (raw or "").strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        return None

    def _warn_promo_page_once(self, message: str) -> None:
        """同一轮里同站只警告一次：促销复核每轮会对该站每颗在下载的种子调一次。"""
        if getattr(self, "_promo_page_warned", False):
            logger.debug(f"[{self.site_name}] {message}")
            return
        self._promo_page_warned = True
        logger.warning(f"[{self.site_name}] {message}")

    def _rss_prefilter_skip(self, torrent_id, created, title_promotion) -> bool:
        """RSS 逐条核对前先看优惠历史：能不能确定「这颗不可能是本轮要的促销」。

        返回 True 表示可以省掉这颗的详情页请求。只在下面几种情况才敢省：
        - 站点开了 rss_promo_prefilter（默认关，只给优惠历史可靠的站开）；
        - 标题里没有明写免费（标题写了免费就以详情页为准，别自己推翻）；
        - 发帖时间够久（>= RSS_PREFILTER_MIN_AGE）：刚发出来的种，站点可能还没写优惠记录；
        - 优惠历史读得到、且不是请求失败兜底出来的 none（unreliable）；
        - 读到的促销不在本站允许列表里（允许的 2X/50% 之类仍然要详情页拿体积和 H&R）。

        任何一步拿不准都返回 False，也就是照旧读详情页——宁可多花一次请求，也不要漏抓免费种。
        """
        if not getattr(self, "rss_promo_prefilter", False):
            return False
        if str(title_promotion or "").lower() in ("free", "free_2x"):
            return False
        if created:
            try:
                age = (datetime.now() - created).total_seconds()
            except TypeError:
                age = None
            if age is not None and age < RSS_PREFILTER_MIN_AGE:
                return False
        try:
            hist = self._promotion_from_history(torrent_id)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[{self.site_name}] 优惠历史预筛异常 id={torrent_id}: {e}")
            return False
        if not hist or hist.get("unreliable"):
            return False
        promotion = str(hist.get("promotion") or "none")
        if self._promotion_allowed(promotion):
            return False
        return True

    def free_torrents(self) -> Generator[Torrent, Torrent, Torrent]:
        if self.rss_fetch:
            seen_ids = set()
            for torrent in self._rss_free_torrents():
                seen_ids.add(str(getattr(torrent, "id", "")))
                yield torrent
            # RSS 窗口之外的新种（老一点、但仍在列表页第一页）由兜底通道补：
            # 只在这个站点显式打开 list_promo_fallback 时走，默认关不影响其它站。
            if self.list_promo_fallback:
                yield from self._list_promo_fallback(seen_ids)
            return
        urls = self._browse_urls()
        rows_total = 0
        last_text = ""
        seen_pages = set()
        for idx, url in enumerate(urls):
            logger.info(f"[{self.site_name}] 抓取列表页({idx + 1}/{len(urls)})：{url}")
            try:
                resp = self.fetch(url)
            except Exception as e:  # noqa: BLE001
                logger.error(f"[{self.site_name}] 列表页请求失败：{e}")
                continue
            last_text = resp.text or ""
            rows = self._rows_of(last_text)
            ids = set()
            for row in rows:
                m = DETAIL_RE.search(row)
                if m:
                    ids.add(m.group(1))
            signature = frozenset(ids)
            if signature and signature in seen_pages:
                # 不支持促销筛选的站，几个变体会返回同一页内容，不必重复解析
                logger.info(f"[{self.site_name}] 该页与已抓页面内容重复，跳过")
                continue
            if signature:
                seen_pages.add(signature)
            logger.info(f"[{self.site_name}] 本页解析到 {len(rows)} 个种子行")
            rows_total += len(rows)
            for row in rows:
                try:
                    torrent = self._parse_row(row)
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"[{self.site_name}] 行解析失败：{e}")
                    continue
                if torrent is not None:
                    yield torrent
        if rows_total == 0 and LOGIN_RE.search(last_text):
            raise Exception(f"[{self.site_name}] cookie 可能已失效（返回的是登录页），请重新复制 Cookie")

    # ---------------- RSS 源模式 ---------------------------
    #
    # 站点在选项里填了 rss_url 时，列表来源就是 RSS：
    #   RSS 负责「有哪些新种」——稳定、不被改版影响、不用翻列表页；
    #   cookie 负责「这个种现在什么状态」——逐条读 details.php，拿促销、免费截止、
    #   H&R、体积、做种数。两者分工，谁坏了都只影响一半。

    RSS_ID_RE = re.compile(r"[?&](?:id|torrent_id|tid)=(\d+)", re.I)
    # 详情页「基本信息」行：<b>大小：</b>57.37 GB —— 不扫简介里的 "Disc Size: ... bytes"
    # TTG 写「尺寸」，且标签和值分在两个单元格里（尺寸</td><td>23.22 GB (24,935,589,932 字节)），
    # strip_tags 之后是「尺寸23.22 GB」，中间没有冒号，所以冒号要可选、并允许跨单元格。
    DETAIL_SIZE_RE = re.compile(
        r"(?:文件大小|文件尺寸|大小|尺寸|體積|体积|Size)\s*[：:]?\s*"
        r"(?:</?b>\s*)*(?:</t[dh]>\s*<t[dh][^>]*>\s*)?"
        r"([\d.,]+)\s*(TiB|GiB|MiB|KiB|TB|GB|MB|KB)\b",
        re.I,
    )
    # 做种/下载：彩虹岛写「93个做种者」，多数 NexusPHP 写「做种 93」或「Seeders: 93」
    # 繁体站（皇后 open.cd / 某些镜像）写「0 個做種者 | 17 個下載者」：
    # 只认简体「做种者」「下载者」时两个数都读成 0，做种数一旦参与筛选
    # （站点 seeder_range / 仪表盘展示）就等于把整站种子当成没人做种。
    DETAIL_SEEDERS_RES = (
        re.compile(r"(\d+)\s*个?\s*做种者"),
        re.compile(r"(\d+)\s*[个個]?\s*做種者"),
        re.compile(r"(\d+)\s*个?\s*seeder", re.I),
        re.compile(r"做种[^0-9]{0,30}?(\d+)"),
        re.compile(r"Seeders?\s*[：:]?\s*(\d+)", re.I),
    )
    DETAIL_LEECHERS_RES = (
        re.compile(r"(\d+)\s*个?\s*下载者"),
        re.compile(r"(\d+)\s*[个個]?\s*下載者"),
        re.compile(r"(\d+)\s*个?\s*leecher", re.I),
        re.compile(r"Leechers?\s*[：:]?\s*(\d+)", re.I),
        re.compile(r"下载(?:者|人数)?[^0-9]{0,20}?(\d+)"),
    )
    # 详情页文本形式的 H&R：彩虹岛/部分站在 <font>H&R:</font></a>3day
    DETAIL_HR_RE = re.compile(
        r"H(?:&amp;|&)R\s*:?\s*(?:&nbsp;)*(?:</?\w+[^>]*>\s*)*([^<\s]{1,12})", re.I
    )

    def _rss_url_with_rows(self, url: str = "") -> str:
        """按 rss_rows 改写 RSS 地址里的 rows 参数。

        rss_rows 恒为正值（0/不填在初始化时已经落到 DEFAULT_RSS_ROWS），
        这里不再有「原样请求」的分支，避免用户地址里写死 rows=10 又把窗口卡小。

        改写时必须是「键值对列表」，不能先 dict(parse_qsl(...))：NexusPHP 的
        torrentrss.php 用重复键表达多选条件（我堡的
        `standard[]=2&standard[]=1&standard[]=5` 就是把三类一起勾上），
        dict 只留最后一个值，等于把用户配的筛选条件悄悄改成单选 ——
        RSS 直接少一大半条目，日志、仪表盘上都看不出原因。
        """
        url = str(url or "").strip() or self.rss_url
        if self.rss_rows <= 0:
            return url
        parts = urlsplit(url)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        rows = str(self.rss_rows)
        out: List[tuple] = []
        replaced = False
        for key, value in pairs:
            if key.lower() == "rows":
                # 地址里重复写了 rows 时只留一个（多值会让站点按最后一个算，行为不可预期），
                # 键名沿用用户自己的大小写
                if replaced:
                    continue
                out.append((key, rows))
                replaced = True
            else:
                out.append((key, value))
        if not replaced:
            out.append(("rows", rows))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(out), parts.fragment))

    @staticmethod
    def _rss_fields(item) -> Dict[str, str]:
        """把 RSS 一个 <item> 摊平成 tag -> 文本；enclosure 单独存 url 与 length。"""
        fields: Dict[str, str] = {}
        for child in item:
            tag = child.tag.split("}")[-1].lower()
            if tag == "enclosure":
                fields["enclosure"] = child.attrib.get("url", "") or ""
                fields["enclosure_length"] = child.attrib.get("length", "") or ""
                fields["enclosure_type"] = child.attrib.get("type", "") or ""
                continue
            if tag not in fields:
                fields[tag] = (child.text or "").strip()
        return fields

    @classmethod
    def _rss_id(cls, *candidates: str) -> Optional[int]:
        for text in candidates:
            if not text:
                continue
            m = cls.RSS_ID_RE.search(text)
            if m:
                return int(m.group(1))
        return None

    @staticmethod
    def _rss_time(raw: str) -> Optional[datetime]:
        """RSS 发布时间 → 本地 naive 时间；解析不到返回 None（不回落到 now()）。

        NexusPHP 输出的是 `Fri, 18 Dec 2026 21:38:50 +0800`，但走 CDN / 镜像的站
        也可能给 +0000；必须按时区换算，否则「发布时间范围」会整整差 8 小时。
        """
        if not raw:
            return None
        raw = raw.strip()
        try:
            dt = parsedate_to_datetime(raw)
        except Exception:  # noqa: BLE001
            dt = None
        if dt is not None:
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return dt
        # 非 RFC822 的 ISO8601（小数秒位数不定 / 偏移不带冒号）：交给 base 统一补位。
        # 以前这里按位置硬切 text[:26]+text[27:]，只对 7 位小数成立，5 位会被切成坏串，
        # 发布时间解析不出来 → 整站被「发布时间范围」判「缺少发布时间」。
        dt = parse_iso_datetime(raw)
        if dt is not None:
            return dt
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(raw[:19], fmt)
            except ValueError:
                continue
        return None

    @classmethod
    def _usable_rss_enclosure(cls, url: str, enc_type: str = "") -> bool:
        """RSS 的 <enclosure> 是不是种子下载地址（而不是封面图 / 详情页跳转）。

        以前只要 enclosure 非空就「拿它当下载直链 + 从它里面抠种子 id」：
        封面图地址常写成 `cover.jpg?coverid=9` 甚至 `img.php?id=9`，前者会抠出错误 id，
        后者两者都错——id 是图片的、下载地址也是那张图，加种必失败还会把站推进退避。

        判据（命中任一即可，图片一律先排除）：
        - 路径以 .torrent 结尾；
        - `type` 声明 bittorrent（`application/x-bittorrent` 是站点自己给的权威信号）；
        - 地址里带 `id=`（NexusPHP 最常见的 `download.php?id=123`）；
        - 路径是 download.php 且查询串里带 hash/passkey/token。
          最后这条是 HDWinG（瓷器，hdwing.org）这类站：直链写成
          `download.php?hash=<base64url>&uid=<uid>`，既没有 `id=`、也不以 .torrent 结尾，
          以前整站被判定「enclosure 不可用」——不采信它的 length（50 条全部报「体积缺失」
          直接跳过，抓种 0 产出），加种时也拿不到真正的直链。
        """
        if not url:
            return False
        if "image/" in (enc_type or "").lower():
            return False
        low = url.lower()
        path = low.split("?", 1)[0]
        if re.search(r"\.(?:jpe?g|png|webp|gif|bmp|avif)$", path):
            return False
        # 图片接口（img.php?id=… / poster.php?id=…）路径先一票否决：有的站给封面图也挂
        # `type=application/x-bittorrent`，把 type 放在前面会让 img.php?id= 被当成直链、
        # id 也从图片参数里抠（第 203 轮的回归就是这么抓出来的）。
        if re.search(r"/(?:img|image|images|cover|covers|poster|posters|pic|pics?)\b", path):
            return False
        if path.endswith(".torrent"):
            return True
        if "bittorrent" in (enc_type or "").lower():
            return True
        if cls.RSS_ID_RE.search(url):
            return True
        if path.endswith("download.php") and re.search(
                r"[?&](?:hash|passkey|pass_key|token|auth|key)=", low):
            return True
        return False

    def _rss_free_torrents(self) -> Generator[Torrent, Torrent, Torrent]:
        """RSS 源模式：逐个地址拉，任一地址有效即算这一轮有效。

        以前这里只认 `rss_url` 一条地址：只配了 `rss_urls`（手写多地址/镜像/分频道）
        的 NexusPHP 站点，`rss_fetch` 直接是 False，抓种会静默退回列表页抓取——
        界面上的 RSS 地址填好了，实际却在爬网页，促销还得靠列表页猜。
        现在按 `rss_url` 在前、`rss_urls` 依次追加的顺序逐个拉；单地址时行为不变。
        """
        # 本轮 RSS 是否真的拿到了列表：限流/解析失败时保持 False，
        # 调用方据此「保留上一轮 RSS 条目」，不要拿空结果把上一轮记录冲掉。
        self.rss_round_ok = False
        self.rss_empty_reason = ""
        urls = list(getattr(self, "rss_urls_all", None) or ([self.rss_url] if self.rss_url else []))
        if not urls:
            self.rss_empty_reason = "站点没有可用的 RSS 地址"
            logger.warning(f"[{self.site_name}] {self.rss_empty_reason}")
            return
        emitted_total = 0
        any_ok = False
        reasons: List[str] = []
        for one_url in urls:
            budget = 0
            if self.rss_max:
                budget = max(0, int(self.rss_max) - emitted_total)
                if budget <= 0:
                    break
            emitted, ok, reason = yield from self._rss_from_url(one_url, budget)
            emitted_total += int(emitted or 0)
            any_ok = any_ok or bool(ok)
            if reason:
                reasons.append(str(reason))
        if any_ok:
            self.rss_round_ok = True
            self.rss_empty_reason = ""
            if reasons:
                logger.info(
                    f"[{self.site_name}] RSS 部分地址没取到（{len(urls)} 个里 {len(reasons)} 个）："
                    + "；".join(reasons)
                )
        else:
            self.rss_round_ok = False
            self.rss_empty_reason = "；".join(reasons) or "RSS 一个地址都没拉到"

    def _rss_from_url(self, url: str, budget: int = 0):
        """拉一个 RSS 地址并逐条产出；返回 (产出条数, 本轮该地址是否有效, 失败原因)。

        `budget` 是本轮还剩多少产出额度（0 = 不限），多地址时由外层统一扣。
        """
        url = self._rss_url_with_rows(url)
        logger.info(f"[{self.site_name}] RSS 模式：拉取 {url}")
        try:
            resp = self.fetch(url)
        except Exception as e:  # noqa: BLE001
            # 多地址时一条源连不上不能把整站标成失败：交给外层按「其它源有效即算有效」判
            msg = f"RSS 请求失败：{e}"
            logger.warning(f"[{self.site_name}] {msg}（{url}）")
            self.rss_empty_reason = msg
            return 0, False, msg
        try:
            root = ET.fromstring(resp.content or b"")
        except ET.ParseError as e:
            snippet = strip_tags(resp.text or "")[:120]
            # 彩虹岛这类站对 RSS 做了刷新限流：60 秒内重复拉会直接回一段纯文本。
            # 限流是站点的正常保护，不是故障：本轮直接跳过（保留上一轮 RSS 条目继续参与选种），
            # 不要把整站标成「抓取失败」，否则日志和仪表盘会被刷成红色。
            if re.search(r"refresh|try\s*again|too\s+(?:many|frequent)|限流|稍后", snippet, re.I):
                # 限流要留原因：上层靠 rss_empty_reason 区分「这一轮没有新种」和「根本没拉到」，
                # 站点配置页的「模拟抓取」也把它当错误提示出来。以前只打一行 warning，
                # 接口照样回 ok、0 条，界面上只显示「无数据」，用户只能靠翻容器日志猜。
                self.rss_empty_reason = f"RSS 被站点限流（60 秒内重复刷新），本轮跳过：{snippet}"
                logger.warning(f"[{self.site_name}] {self.rss_empty_reason}")
                return 0, False, self.rss_empty_reason
            msg = f"[{self.site_name}] RSS 解析失败：{e}；返回内容片段：{snippet}"
            logger.warning(msg)
            self.rss_empty_reason = msg
            return 0, False, msg
        items = [node for node in root.iter() if node.tag.split("}")[-1].lower() == "item"]
        logger.info(f"[{self.site_name}] RSS 共 {len(items)} 条")
        if not items:
            tag = root.tag.split("}")[-1].lower()
            if tag in ("feed", "rdf"):
                # Atom/RDF 源没有 <item>：不是「这一轮没有新种」，是格式不认。
                # 以前这里当「0 条也是一轮有效结果」处理，上层会拿空结果覆盖上一轮候选，
                # 仪表盘只显示「成功 0 个」，日志里没有任何提示。
                self.rss_empty_reason = "RSS 源是 Atom/RDF 格式（没有 <item>），只支持 RSS 2.0"
                logger.warning(
                    f"[{self.site_name}] {self.rss_empty_reason}；本轮保留上一轮条目"
                )
                return 0, False, self.rss_empty_reason
            if tag != "rss":
                # 合法 XML 但不是 RSS：登录页、维护页、接口改版后的错误包都可能长这样。
                # 和 Atom 同理，不能当成「这一轮 0 条」把上一轮候选冲掉。
                self.rss_empty_reason = f"RSS 返回的不是 RSS 文档（根节点 {tag}），本轮保留上一轮条目"
                logger.warning(f"[{self.site_name}] {self.rss_empty_reason}")
                return 0, False, self.rss_empty_reason
        # 拿到合法 XML 才算「这一轮 RSS 有效」：0 条也是一轮有效结果，
        # 和限流/解析失败要区分开，前者该覆盖轮次，后者必须保留上一轮。
        round_ok = True

        emitted = 0
        checked = 0
        skipped_promo = 0
        skipped_known = 0
        skipped_keyword = 0
        detail_failed = 0
        detail_unusable = 0
        item_errors = 0
        size_unknown = 0
        prefiltered = 0
        skip_ids = getattr(self, "skip_detail_ids", None) or set()
        for item in items:
            if budget and emitted >= budget:
                break
            # 逐条兜异常：一条 RSS 条目解析崩（站点改版、详情页字段怪值、时间格式不认识）
            # 不该把整轮 RSS 全部赔掉——外层是「按站点 try」，抛出等于整站被标抓取失败，
            # 本轮所有条目一起丢，而且每 10 分钟重复一次。列表页模式已是逐行 try，这里对齐。
            try:
                fields = self._rss_fields(item)
                title = strip_tags(fields.get("title", ""))
                link = fields.get("link", "")
                enclosure = fields.get("enclosure", "")
                # enclosure 不可用（封面图/详情跳转）时先看 <link>/<guid> 取 id，
                # 否则会抠出图片参数里的 id，站上根本没有这颗种。
                enc_ok = self._usable_rss_enclosure(enclosure, fields.get("enclosure_type", ""))
                if enc_ok:
                    torrent_id = self._rss_id(enclosure, link, fields.get("guid", ""))
                else:
                    torrent_id = self._rss_id(link, fields.get("guid", ""), enclosure)
                if torrent_id is None or not title:
                    continue
                # 已经刷过的条目不再读详情页：它们不可能再被选中，白白给站点加 1 次请求。
                # 一轮 50 条里通常只有几条是新的，全部核对等于每 10 分钟给站点刷 50 个详情页。
                if str(torrent_id) in skip_ids:
                    skipped_known += 1
                    continue
                # 站点排除关键词只看标题，而这里已经拿到标题了：命中就别再往下读详情页。
                # 以前这类条目要开完详情页才在上层被丢掉 —— 一条关键词种白花一次请求，
                # 一轮下来能和真正的免费种抢几十次。产出结果不变，只是不再白读。
                keywords = getattr(self, "exclude_keywords", None) or []
                if keywords and any(kw in title.lower() for kw in keywords):
                    skipped_keyword += 1
                    continue
                if enc_ok:
                    self._remember_link(torrent_id, enclosure)

                created = self._rss_time(fields.get("pubdate", "") or fields.get("date", ""))
                # 只有确认 <enclosure> 就是种子地址（enc_ok）才采信它的 length：
                # 封面图 / 详情页跳转的 enclosure 也带 length，那是图片字节数（几十 KB），
                # 当成体积会让整站条目被判「太小」或「体积缺失」，而且配额计算全是假数。
                size = 0
                if enc_ok:
                    try:
                        size = int(fields.get("enclosure_length") or 0)
                    except ValueError:
                        size = 0
                promotion = self._promotion_of(title, title)
                seeders = leechers = 0
                free_end: Optional[datetime] = None
                hit_and_run = False
                hr_hours = 0.0

                if self.rss_detail_check:
                    # 先花 1 次便宜的优惠历史请求筛掉「肯定不是要的促销」的条目：
                    # 一审一轮 RSS 50~100 条、详情页每颗约 5 秒，全核一轮十几分钟；
                    # 这些站 90% 的条目是没促销的老种，预筛后详情页只剩免费那几颗。
                    if self._rss_prefilter_skip(torrent_id, created, promotion):
                        prefiltered += 1
                        skipped_promo += 1
                        continue
                    status = self._detail_status(torrent_id, title)
                    if status:
                        checked += 1
                        promotion = status.get("promotion") or promotion
                        # 详情页是这颗种的权威信息：真读出了体积就以它为准，
                        # RSS 的 enclosure length 只在详情页没给出时兜底。
                        size = int(status.get("size") or 0) or size
                        seeders = int(status.get("seeders") or 0)
                        leechers = int(status.get("leechers") or 0)
                        hit_and_run = bool(status.get("hit_and_run"))
                        hr_hours = float(status.get("hr_hours") or 0)
                        created = status.get("created") or created
                        free_end = status.get("free_end")
                        # 详情页「读到了」但连体积都解析不出来（登录页/2FA 拦截页/改版），
                        # 等于这次核对白做：促销也会被当成 none，条目全被当「非免费」筛掉。
                        # 单独计数，供结尾判「这一轮到底有没有真的读到内容」。
                        if int(status.get("size") or 0) <= 0:
                            detail_unusable += 1
                    else:
                        detail_failed += 1

                if not self._promotion_allowed(promotion):
                    skipped_promo += 1
                    continue
                if size <= 0:
                    size_unknown += 1
                    logger.debug(f"[{self.site_name}] RSS 条目 {torrent_id} 拿不到体积，跳过：{title[:40]}")
                    continue

                if promotion in ("free", "free_2x"):
                    if free_end is None:
                        free_end = datetime.now() + timedelta(hours=self.default_free_hours)
                else:
                    free_end = datetime.now() + timedelta(days=7)

                logger.debug(
                    f"[{self.site_name}] RSS 命中 {torrent_id} 促销={promotion} "
                    f"做种={seeders} 体积={size / 1024 / 1024:.0f}MiB HR={'是' if hit_and_run else '否'} {title[:50]}"
                )
                yield Torrent(
                    id=torrent_id,
                    name=title,
                    size=size,
                    seeders=seeders,
                    leechers=leechers,
                    created_time=created or datetime.now(),
                    pub_time=created,
                    free_end_time=free_end,
                    site=self.site_name,
                    promotion=promotion,
                    hit_and_run=hit_and_run,
                    hr_hours=hr_hours,
                )
                emitted += 1
            except Exception as e:  # noqa: BLE001
                item_errors += 1
                if item_errors <= 3:
                    logger.warning(f"[{self.site_name}] RSS 条目解析失败，跳过这一条：{e}")
                continue

        logger.info(
            f"[{self.site_name}] RSS 模式完成：条目 {len(items)}，详情核对 {checked}，"
            f"促销不符 {skipped_promo}，产出 {emitted}"
            + (f"，已刷过跳过 {skipped_known}" if skipped_known else "")
            + (f"，排除关键词跳过 {skipped_keyword}" if skipped_keyword else "")
            + (f"，优惠历史预筛掉 {prefiltered}" if prefiltered else "")
            + (f"，详情页没取到 {detail_failed}" if detail_failed else "")
            + (f"，条目解析失败 {item_errors}" if item_errors else "")
            + (f"，体积缺失 {size_unknown}" if size_unknown else "")
            + (f"，详情页读不出内容 {detail_unusable}" if detail_unusable else "")
        )
        # 「RSS 有条目、但一条都没产出」里，如果不是「全被促销筛掉（这一轮确实没免费种）」
        # 也不是「全是已刷过的旧条目」，那多半是抓取链路坏了：Cookie 失效导致详情页拿不到
        # 体积/促销、站点改了 RSS 字段、条目格式全不对。这种轮次不能算有效——否则上层
        # 会拿空结果覆盖上一轮候选，该站直接「成功 0 个」且没有任何提示。
        if items and emitted == 0 and skipped_known < len(items):
            broken = detail_failed or detail_unusable or size_unknown or item_errors
            if broken:
                reason = (
                    f"RSS 有 {len(items)} 条但一条都没产出（详情页没取到 {detail_failed}、"
                    f"详情页读不出内容 {detail_unusable}、体积缺失 {size_unknown}、"
                    f"解析失败 {item_errors}、促销不符 {skipped_promo}）"
                )
                self.rss_empty_reason = reason
                logger.warning(
                    f"[{self.site_name}] {reason}：本轮保留上一轮条目。"
                    f"若这一项长期非 0，多半是 Cookie 失效或站点改版，请重新复制 Cookie 或检查 RSS 地址"
                )
                return emitted, False, reason
        return emitted, bool(round_ok), ""

    def _list_promo_fallback(self, seen_ids=None):
        """列表页 + 优惠历史兜底：把 RSS 窗口外的免费种补进本轮候选（站点级开关）。

        为什么需要：瓷器（HDWinG）的 RSS 只给最近 rows 条，一颗种几分钟就被挤出去；
        列表页第一页有一百多颗、覆盖更宽，但列表页的促销格是空的
        `<span class="sp_state_placeholder">`，促销只能逐颗读 promotion.php。
        所以这条通道的顺序是「先花 1 次请求读优惠历史判免费，只对免费的再读 1 次详情页
        拿体积/做种数/H&R」，一轮的成本 ≈ 1 次列表页 + N 颗优惠历史（N 上限
        list_promo_max）+ 极少数详情页；已判无促销的种子走 30 分钟负缓存，
        第二轮起基本不再花请求。

        宁可漏抓也不误加：详情页取不到（None）或体积读不出来的一律跳过，
        因为 H&R 标记只在详情页里，猜错会把 H&R 种当普通种加进来、删了就挨考核。
        """
        if not self.list_promo_fallback:
            return
        seen = {str(x) for x in (seen_ids or set()) if str(x)}
        skip_ids = {str(x) for x in (getattr(self, "skip_detail_ids", None) or set())}
        urls = self._browse_urls()
        if not urls:
            logger.info(f"[{self.site_name}] 列表页兜底：站点没有可用的列表页地址，本轮跳过")
            return
        budget = int(self.list_promo_max or 0)
        logger.info(
            f"[{self.site_name}] 列表页兜底：从 {urls[0]} 补抓 RSS 窗口外的免费种，"
            f"最多核对 {budget if budget > 0 else '不限'} 颗的优惠历史"
        )
        try:
            resp = self.fetch(urls[0])
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{self.site_name}] 列表页兜底：列表页请求失败，本轮跳过：{e}")
            return
        text = resp.text or ""
        rows = self._rows_of(text)
        checked = emitted = 0
        not_free = no_detail = no_hist = 0
        for row in rows:
            torrent_id = self._torrent_id(row)
            if torrent_id is None:
                continue
            tid = str(torrent_id)
            if tid in seen or tid in skip_ids:
                continue
            if budget > 0 and checked >= budget:
                break
            checked += 1
            try:
                hist = self._promotion_from_history(tid)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[{self.site_name}] 列表页兜底：优惠历史读取异常 id={tid}: {e}")
                continue
            if hist is None or hist.get("unreliable"):
                # 优惠历史页取不到（登录墙/维护页/网络/HTTP 错误）：这一颗不下结论，下一轮再试
                no_hist += 1
                continue
            promotion = str(hist.get("promotion") or "none")
            if promotion not in ("free", "free_2x") or not self._promotion_allowed(promotion):
                not_free += 1
                continue
            try:
                status = self._detail_status(torrent_id, "")
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[{self.site_name}] 列表页兜底：详情页核对异常 id={tid}: {e}")
                no_detail += 1
                continue
            if not status:
                # 详情页没取到 / 被登录墙拦：拿不到 H&R 与体积，不能猜着加
                no_detail += 1
                continue
            size = int(status.get("size") or 0)
            if size <= 0:
                no_detail += 1
                continue
            # 详情页读不到促销标记（瓷器这类站服务端根本不渲染促销，只有优惠历史里有）
            # 时不能拿它推翻已经读到的 free：以前就是 `status.get("promotion") or promotion`
            # 把 none 覆盖上去，免费种被当「非免费」丢掉（实测一轮 40 颗里 26 颗这样被扔）。
            detail_promo = str(status.get("promotion") or "").strip().lower()
            if detail_promo and detail_promo != "none":
                promotion = detail_promo
            if promotion not in ("free", "free_2x"):
                not_free += 1
                continue
            # 免费截止优先用详情页（更权威），详情页没有就用优惠历史给的截止，
            # 都没有才按 default_free_hours 兜底——别把「明天下午到期」的种记成「+24 小时」。
            free_end = status.get("free_end") or hist.get("free_end")
            if not free_end:
                free_end = datetime.now() + timedelta(hours=self.default_free_hours)
            try:
                solved = Torrent(
                    id=torrent_id,
                    name=str(status.get("name") or "") or self._parse_name(row),
                    size=size,
                    seeders=int(status.get("seeders") or 0),
                    leechers=int(status.get("leechers") or 0),
                    created_time=status.get("created") or datetime.now(),
                    pub_time=status.get("created"),
                    free_end_time=free_end,
                    site=self.site_name,
                    promotion=promotion,
                    hit_and_run=bool(status.get("hit_and_run")),
                    hr_hours=float(status.get("hr_hours") or 0),
                )
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[{self.site_name}] 列表页兜底：条目构造失败 id={tid}: {e}")
                continue
            if not solved.name:
                # 名字是空的条目下游既不能做同名保护、也不能在搜片里对上，直接丢
                continue
            yield solved
            emitted += 1
        logger.info(
            f"[{self.site_name}] 列表页兜底完成：本页 {len(rows)} 行，核对优惠历史 {checked} 颗，"
            f"产出 {emitted} 颗"
            + (f"，非免费 {not_free}" if not_free else "")
            + (f"，优惠历史没取到 {no_hist}" if no_hist else "")
            + (f"，详情页没取到 {no_detail}" if no_detail else "")
        )

    def _detail_status(self, torrent_id: int, title: str = "") -> Optional[Dict[str, Any]]:
        """读一次详情页，把这条种子的当前状态整包解析出来（带 10 分钟缓存）。

        只有「确实拿到详情页」的解析结果才写缓存：HTTP 错误页、登录墙、2FA
        拦截页解析出来是一包空状态（促销 none、体积 0、无 H&R），以前照样缓存
        10 分钟——这 10 分钟里同站所有种子都按「体积 0 非免费」被判掉，抓种
        静默 0 产出，比 RSS 元数据判断更差。这类页面直接返回 None，让调用方
        退回 RSS 元数据，并且不缓存，下一轮重试。
        """
        key = (self.domain_key, int(torrent_id))
        now = time.time()
        cached = _DETAIL_STATUS_CACHE.get(key)
        if cached:
            ttl = cached[2] if len(cached) > 2 else DETAIL_STATUS_TTL
            if now - cached[1] < ttl:
                return cached[0]
        try:
            resp = self.fetch(self._detail_url(int(torrent_id)))
            page = resp.text or ""
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{self.site_name}] 详情页 {torrent_id} 请求失败，本条按 RSS 元数据判断：{e}")
            return None
        if not page.strip():
            logger.warning(f"[{self.site_name}] 详情页 {torrent_id} 返回空内容")
            return None
        status_code = int(getattr(resp, "status_code", 200) or 0)
        if status_code and status_code >= 400:
            logger.warning(
                f"[{self.site_name}] 详情页 {torrent_id} 返回 HTTP {status_code}，"
                f"本条按 RSS 元数据判断（不缓存）"
            )
            return None
        if _LOGIN_WALL_RE.search(page) and len(page) < 40000:
            if not getattr(self, "_loginwall_warned", False):
                self._loginwall_warned = True
                logger.warning(
                    f"[{self.site_name}] 详情页被登录墙/二次验证拦截（Cookie 失效或站点要求 2FA），"
                    f"本轮退回 RSS 元数据判断；请重新复制 Cookie"
                )
            return None
        try:
            status = self._parse_detail_page(page, int(torrent_id), title)
        except Exception as e:  # noqa: BLE001
            # 详情页解析炸掉只影响这一条：调用方会退回 RSS 元数据判断促销，
            # 不能让一个版式怪异的页面把整轮 RSS 抓取带走。
            logger.warning(f"[{self.site_name}] 详情页 {torrent_id} 解析失败，本条按 RSS 元数据判断：{e}")
            return None
        # 详情页读不到促销、但页面挂着「优惠历史」入口（瓷器/HDWinG 这类）时，
        # 去 promotion.php 读当前生效的优惠。否则这颗明明免费，也会被当「促销不符」筛掉，
        # 界面上整站显示「全都不是免费的」——2027-01-01 线上就是这样（850457/850498 正在 Free）。
        if status.get("promotion") == "none" and PROMO_HISTORY_LINK_RE.search(page):
            hist = self._promotion_from_history(torrent_id)
            if hist is None:
                # 优惠历史页取不到（登录墙/维护页/网络）：这条的判断没有结论，
                # 返回 None 让调用方退回 RSS 元数据，别按「不免费」处理，也别把空结果缓存 10 分钟
                return None
            if hist.get("unreliable"):
                # 优惠历史页这次是 HTTP 错误/空响应：同样是「判不了」。不能按 none 写进
                # `_DETAIL_STATUS_CACHE` —— 这个结果会以 DETAIL_STATUS_NONE_TTL（30 分钟）
                # 负缓存，30 分钟里这颗种子在 RSS 抓种、列表页兜底里一律被判「非免费」，
                # 一次站点 5xx 就能让整站抓种空转半小时。这里直接不下结论、也不缓存。
                self._warn_promo_page_once(
                    f"优惠历史页 {torrent_id} 返回异常（HTTP 错误或空内容），"
                    "详情页这条不下结论（不缓存）"
                )
                return None
            if hist:
                promotion = str(hist.get("promotion") or "none")
                status["promotion"] = promotion
                if promotion in ("free", "free_2x"):
                    end = hist.get("free_end")
                    status["free_end"] = end or (datetime.now() + timedelta(hours=self.default_free_hours))
                elif promotion != "none":
                    # 2X / 50% 这类不是免费：免费截止时间按「远期」占位，别让免费到期规则误删
                    status["free_end"] = datetime.now() + timedelta(days=7)
                elif status.get("free_end"):
                    status["free_end"] = None
        if len(_DETAIL_STATUS_CACHE) > 8000:
            _DETAIL_STATUS_CACHE.clear()
        # 体积读不出来的那一包（促销 none / 体积 0）只短缓存：它多半不是「这颗种真的没有
        # 体积」，而是登录墙太长绕过了上面的长度阈值、或者站点改版。按 10 分钟缓存等于
        # 把这 10 分钟里整站种子都判成「体积 0 非免费」，抓种静默 0 产出。
        usable = int(status.get("size") or 0) > 0
        # 「体积读得出来、但促销是 none」= 这颗现在确实没促销（不是登录墙那种空包），
        # 按 30 分钟负缓存：瓷器这类站每颗都要读一次详情页 + 一次优惠历史，
        # 老种大多数一直没促销，10 分钟缓存等于每轮重读同一批。
        # 促销一旦读到 free 仍只按 10 分钟缓存，免费截止不会被缓存拖旧。
        if not usable:
            ttl = DETAIL_STATUS_BAD_TTL
        elif str(status.get("promotion") or "none") == "none":
            ttl = DETAIL_STATUS_NONE_TTL
        else:
            ttl = DETAIL_STATUS_TTL
        _DETAIL_STATUS_CACHE[key] = (status, now, ttl)
        return status

    def _parse_detail_page(self, page: str, torrent_id: int, title: str = "") -> Dict[str, Any]:
        """详情页 → 促销 / 体积 / 做种数 / 免费截止 / H&R / 发布时间。

        只从 <h1>（本种标题）往后找，页头「欢迎回来 … H&R: 0」那一片是账号总数据，
        不能拿来当成本种的 H&R，否则会把所有种子都判成 H&R。
        """
        h1 = page.find("<h1")
        body = page[h1:] if h1 >= 0 else page
        # 2FA 拦截页（take2fa.php）已在 _detail_status 里统一拦掉、根本不进这里解析，
        # 也就不必在这里再检测一遍——那条 warning 由 _detail_status 打。
        window = self._detail_window(page, torrent_id) or body[:4000]
        plain = strip_tags(window)

        promotion = "none"
        for pattern, name in self.DETAIL_PROMO:
            if pattern.search(window):
                promotion = name
                break
        if promotion == "none":
            promotion = self._promotion_of(window, plain)

        # 窗口里没促销、但详情页正文写着「本种子限时不计流量（Freeleech）下载！」（TTG 就是这样，
        # 这段提示离 download.php 锚点很远，3200 字符窗口够不着）。这句话主语是「本种子」，
        # 推荐区/评论区的图标不会有这种写法，所以可以安全地越过窗口用全文判定。
        plain_all = strip_tags(body)
        m_self = SELF_FREE_RE.search(plain_all)
        self_free_plain = (
            plain_all[max(0, m_self.start() - 20): m_self.end() + 240] if m_self else ""
        )
        if promotion == "none" and self_free_plain:
            promotion = "free"

        created = self._detail_created(body)
        free_end: Optional[datetime] = None
        if promotion in ("free", "free_2x"):
            now_ref = datetime.now()
            free_end = self._parse_free_end(window, plain, created or now_ref)
            # 窗口靠图标认出了 free（TTG 的 /pic/ico_free.gif），但截止时间写在正文那句
            # 「离过期时间还有10 小时，到期时间为…」里，窗口够不着 → 会落到 default_free_hours
            # 兜底，把 10 小时免费当成默认值。落到兜底时改用正文那一段重算。
            guess = now_ref + timedelta(hours=self.default_free_hours)
            if self_free_plain and abs((free_end - guess).total_seconds()) < 180:
                alt = self._parse_free_end(self_free_plain, self_free_plain, created or now_ref)
                if abs((alt - guess).total_seconds()) >= 180:
                    free_end = alt

        size = self._detail_size(body)
        seeders, leechers = self._detail_peers(body)
        hit_and_run, hr_hours = self._detail_hr(body)
        name = self._detail_title(window) or title

        logger.debug(
            f"[{self.site_name}] 详情 {torrent_id}：促销={promotion} 体积={size} "
            f"做种={seeders}/{leechers} HR={hit_and_run} 免费截止={free_end}"
        )
        return {
            "promotion": promotion,
            "size": size,
            "seeders": seeders,
            "leechers": leechers,
            "free_end": free_end,
            "created": created,
            "hit_and_run": hit_and_run,
            "hr_hours": hr_hours,
            "name": name,
        }

    def _detail_size(self, body: str) -> int:
        plain = html.unescape(strip_tags(body)).replace("\xa0", " ")
        m = self.DETAIL_SIZE_RE.search(plain)
        if not m:
            return 0
        try:
            value = float(m.group(1).replace(",", ""))
        except ValueError:
            return 0
        # SIZE_UNITS 里 GB/TB/MB/KB 本来就按 1024 进制换算（站点是把 GiB 写成 GB），
        # 不需要再在这里把 GB 改写成 GiB，两处各写一遍只会有一处忘了改
        unit = m.group(2).upper()
        return int(value * SIZE_UNITS.get(unit, 1))

    def _detail_peers(self, body: str) -> tuple:
        plain = html.unescape(strip_tags(body)).replace("\xa0", " ")
        seeders = leechers = 0
        for pattern in self.DETAIL_SEEDERS_RES:
            m = pattern.search(plain)
            if m:
                seeders = to_int(m.group(1), 0)
                break
        for pattern in self.DETAIL_LEECHERS_RES:
            m = pattern.search(plain)
            if m:
                leechers = to_int(m.group(1), 0)
                break
        return seeders, leechers

    def _detail_hr(self, body: str) -> tuple:
        """本种 H&R：先看图标/class 标记，再看「H&R: 3day」这种文本。

        先剥掉脚本/样式与 HTML 注释：瓷器详情页每颗都有一行
        `<!-- H&R: <b style="color:green">0</b> -->`，不剥的话整个站都会被判成 HR。
        """
        body = self._strip_scripts(body)
        for tag in TAG_ANY_RE.findall(body):
            if HIT_AND_RUN_RE.search(tag):
                m = self.DETAIL_HR_RE.search(tag) or self.DETAIL_HR_RE.search(body)
                days = HR_DAYS_RE.search(m.group(1)) if m else None
                return True, float(days.group(1)) * 24 if days else 0.0
        m = self.DETAIL_HR_RE.search(body)
        if m:
            days = HR_DAYS_RE.search(m.group(1))
            if days:
                hours = float(days.group(1)) * 24
                if hours > 0:
                    return True, hours
        return False, 0.0

    # 详情页里「发布时间」的标签。只认这些明确写法，不能用裸「上传」：
    # TTG 页面有「上传者」「上传量」「上传」导航，裸匹配会顺着往后捞到
    # 「离过期时间还有20 小时，到期时间为2026-12-19 19:15」这种截止时间，
    # 于是发布时间比现在晚一天，发布时间范围直接失效。
    DETAIL_CREATED_RE = re.compile(
        r"(?:发布时间|發佈時間|发布於|发布于|發佈於|发布日期|發佈日期|添加时间|添加時間"
        r"|上传时间|上傳時間|上传于|上傳於)\s*[:：]?\s*(?:<[^>]+>\s*)*",
        re.I,
    )

    def _detail_created(self, body: str) -> Optional[datetime]:
        """详情页「发布于 <span title="2023-07-09 22:36:47">」→ 发布时间。

        只认明确标签后面的第一个绝对时间，且必须是过去时间（留 10 分钟时钟偏差）；
        拿不到或落到未来（多半是捞到了免费截止）就返回 None，交给 RSS 的 pubDate 兜底，
        绝不拿它去污染发布时间。
        """
        tolerant = datetime.now() + timedelta(minutes=10)
        for m in self.DETAIL_CREATED_RE.finditer(body):
            seg = body[m.end(): m.end() + 120]
            stamp = TITLE_ATTR_RE.search(seg)
            cand: Optional[datetime] = None
            if stamp:
                cand = self._abs_to_datetime(stamp.group(1))
            if cand is None:
                found = DATETIME_RE.search(seg)
                if found:
                    cand = self._to_datetime(found.group(1), found.group(2))
            if cand is not None and cand <= tolerant:
                return cand
        return None

    def _detail_title(self, window: str) -> str:
        """详情页 h1 的种子名，去掉促销图标与「(限时 6天22时)」。"""
        m = re.search(r"<h1[^>]*>(.*?)</h1>", window, re.S | re.I)
        if not m:
            return ""
        seg = re.sub(r"<img\b[^>]*>", " ", m.group(1), flags=re.I)
        text = html.unescape(strip_tags(seg)).replace("\xa0", " ")
        # 只清「(限时 6天22时)」这种促销尾巴：「限时」后面必须紧跟数字，否则片名里的
        # 「限时救援」「限时同居」会被前面的两个字削掉，名字从此少一截。
        text = re.sub(r"[（(]?\s*限时\s*[0-9０-９][\d天日時时分秒\s]*[)）]?", " ", text)
        return re.sub(r"\s+", " ", text).strip()

    # ---------------- 行解析 ---------------------------

    def _torrent_id(self, row: str) -> Optional[int]:
        """按「详情 → download.php → action=download → 分组链接」的顺序取种子 id。"""
        m = DETAIL_RE.search(row)
        if m:
            return int(m.group(1))
        for pattern in ALT_ID_RES:
            m = pattern.search(row)
            if m:
                return int(m.group(1))
        return None

    @staticmethod
    def _strip_scripts(text: str) -> str:
        """剥掉整行里夹带的 `<script>` / `<style>` 与 **HTML 注释**。

        TTG 每行尾部会带 freeleech-hint.js 这类脚本，文件名里的 free 会被促销匹配
        当成免费标签；样式表里的 class 名同理。刷流与搜片两条路径都必须先剥再判。

        注释也必须剥：注释不是渲染出来的内容，用户根本看不到。瓷器（HDWinG）详情页
        每颗种子都挂着一行 `<!-- H&R: <b style="color:green">0</b> -->`（值是 0，
        意思是这颗没有 H&R 考核），而 `<[^>]+>` 会把 `<!-- H&R: <b style=...>` 整段
        当成一个「标签」扫到，HIT_AND_RUN_RE 命中的就是注释里的那三个字 ——
        2027-01-01 实测整站 50 颗全被判 HR、8 颗免费种全被「H&R 排除」拦掉。
        """
        out = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
        out = re.sub(r"<script\b.*?</script>", " ", out, flags=re.S | re.I)
        return re.sub(r"<style\b.*?</style>", " ", out, flags=re.S | re.I)

    def _parse_row(self, row: str) -> Optional[Torrent]:
        torrent_id = self._torrent_id(row)
        if torrent_id is None:
            return None

        # 行里常混着页面级脚本/样式（TTG 每行尾部带 freeleech-hint.js 之类的 <script>，
        # 文件名里的 free 会被促销匹配当成免费标签）。判定前先把脚本与样式整体剥掉。
        clean = self._strip_scripts(row)
        plain = strip_tags(clean)
        promotion = self._promotion_of(clean, plain)
        if not self._promotion_allowed(promotion):
            return None
        hit_and_run = self._is_hit_and_run(clean, plain)

        cells = self._split_cells(row)
        size, seeders, leechers = self._parse_numbers(cells)
        if size <= 0:
            return None

        name = self._parse_name(row)
        if not name:
            return None

        # 列表页没有 HR 标记的站：等这条种子真的通过前几道筛选了，再花一次详情页请求确认
        hr_hours = 0.0
        if self.hr_check_detail and not hit_and_run:
            hit_and_run, hr_hours = self._hr_from_detail(torrent_id)
        created_time = self._parse_created_time(row, plain)
        if promotion in ("free", "free_2x"):
            free_end = self._parse_free_end(row, plain, created_time or datetime.now())
        else:
            # 非免费促销没有「免费截止」的概念，给个占位值，避免被当成过期种子
            free_end = datetime.now() + timedelta(days=7)

        return Torrent(
            id=torrent_id,
            name=name,
            size=size,
            seeders=seeders,
            leechers=leechers,
            created_time=created_time or datetime.now(),
            pub_time=created_time,
            free_end_time=free_end,
            site=self.site_name,
            promotion=promotion,
            hit_and_run=hit_and_run,
            hr_hours=hr_hours,
        )

    def _split_cells(self, row: str) -> List[str]:
        parts = CELL_SPLIT_RE.split(row)[1:]
        cells: List[str] = []
        for part in parts:
            # &nbsp; 必须解码成空白：NexusPHP 常见 "8.44&nbsp;GB"，
            # 不解码的话大小正则会认为整格不是容量，一行就废了
            text = html.unescape(strip_tags(part)).replace("\xa0", " ")
            cells.append(re.sub(r"\s+", " ", text).strip())
        if len(cells) < 3:
            # div 版式站没有 <td>：退回按 </div> 切块，至少让大小/做种数能落到独立格
            parts = re.split(r"</div>", row)
            cells = []
            for part in parts:
                text = html.unescape(strip_tags(part)).replace("\xa0", " ")
                text = re.sub(r"\s+", " ", text).strip()
                if text:
                    cells.append(text)
        return cells

    def _parse_numbers(self, cells: List[str]) -> tuple:
        for i, cell in enumerate(cells):
            m = SIZE_CELL_RE.match(cell.replace(",", "").strip())
            if not m:
                continue
            size = int(float(m.group(1)) * SIZE_UNITS[m.group(2).upper()])
            tail = cells[i + 1: i + 4]
            numbers = [to_int(c, -1) for c in tail]
            numbers = [n for n in numbers if n >= 0]
            if len(numbers) >= 2:
                return size, numbers[0], numbers[1]
            if len(numbers) == 1:
                return size, numbers[0], 0
            return size, 0, 0
        return 0, 0, 0

    def _promotion_of(self, row: str, plain: str) -> str:
        """返回 free / free_2x / 2x / half_down / refund / none。"""
        # 0) 操作按钮文案里的「免费」不是促销标记（春天：加入保种(免费+加速)），先剔掉
        plain = ACTION_NOISE_RE.sub(" ", plain)
        # 1) 标签属性优先（class / alt / title / 图标文件名都算）
        for tag in TAG_ANY_RE.findall(row):
            for pattern, promotion in PROMO_PATTERNS:
                if pattern.search(tag):
                    return promotion

        # 2) 返还类促销（1日/3日/14日返还）不算免费，必须排在「免费」判定之前
        if REFUND_RE.search(plain):
            return "refund"

        # 3) 正文中文标记
        lowered = plain.lower()
        if any(token and token.lower() in lowered for token in ("2x免费", "２ｘ免费", "免费 2x", "双倍免费")):
            return "free_2x"
        if re.search(r"【\s*(免费|限时免费|2X免费)\s*】", plain, re.I):
            return "free_2x" if "2x" in plain.lower() else "free"
        for token in self.free_texts:
            if token and token.lower() in lowered:
                return "free"
        # 英文/图像站的免费写法：TTG 详情页是「本种子限时不计流量（Freeleech）下载！」，
        # 既没有中文「免费」，也没有 pro_free 之类的 class，只能认这些词。
        if re.search(r"freeleech|free\s*leech|free\s*download|not\s*counted|不计流量|不計流量|免流量", plain, re.I):
            return "free"
        if "半价" in plain or "50%" in plain:
            return "half_down"
        return "none"

    def _promotion_allowed(self, promotion: str) -> bool:
        if "all" in self.promotions:
            return True
        if promotion == "none":
            return False
        return promotion in self.promotions

    def _is_hit_and_run(self, row: str, plain: str) -> bool:
        for tag in TAG_ANY_RE.findall(row):
            if HIT_AND_RUN_RE.search(tag):
                return True
        return bool(HIT_AND_RUN_RE.search(plain))

    def _detail_url(self, torrent_id: int) -> str:
        return urljoin(self.base_url + "/", "details.php?id={}&hit=1".format(int(torrent_id)))

    def torrent_state(self, torrent_id) -> Optional[str]:
        """站点上这颗种子是什么状态：missing / exists / frozen，判断不了回 None。

        Tracker 报错的种子要靠这个结论才敢删本地文件，所以只认明确信号：
        - HTTP 404/410 → missing；
        - 详情页正常、页内有本种的下载链接 → exists（最强信号，优先级最高：页脚/模板里的
          「如种子已被删除请报告」这类文案也可能命中 missing 措辞，误判一次就删文件）；
        - 详情页出现「种子不存在 / 已被删除」这类措辞 → missing；
        - 详情页是正常种子页、但有「种子已被冻结 / Torrent frozen」措辞、且没有下载链接
          → frozen（站点没删，只是禁了下发；不能当删种处理）；
        登录页、2FA 页、限流页、空页面、既没下载链接也没有本种标题的页面，一律返回 None。
        """
        try:
            tid = int(torrent_id)
        except (TypeError, ValueError):
            return None
        url = self._detail_url(tid)
        try:
            resp = self.fetch(url)
        except Exception as e:  # noqa: BLE001
            logger.info(f"[{self.site_name}] 核对种子 {tid} 是否还在站点失败（不作结论）：{e}")
            return None
        code = int(getattr(resp, "status_code", 200) or 200)
        if code in (404, 410):
            return "missing"
        page = resp.text or ""
        if not page.strip():
            return None
        # 先判「还在」：正常详情页一定有本种的下载链接，这是最强、最不会被模板文案干扰的信号。
        # 它必须排在下面的「种子不存在/已被删除」措辞之前 —— 站点页脚、JS 模板里常有
        # 「如种子已被删除请报告」这类说明文字，命中一次就下 missing 结论，
        # Tracker 报错时会把本地种子连文件一起删掉，不可逆。
        if re.search(r"download\.php\?id={}\b".format(tid), page):
            return "exists"
        # 措辞只在「去掉标签的正文」里找：站点脚本/模板里可能带着「已删除」这类字样，
        # 直接用原始 HTML 匹配容易误判成删种，进而把本地种子连文件一起删掉。
        plain = _SCRIPT_STYLE_RE.sub(" ", page)
        if TORRENT_MISSING_RE.search(plain):
            return "missing"
        # 登录失效 / 2FA / 限流：页面里没有种子信息，不能当成「被删」
        if _LOGIN_WALL_RE.search(page) and len(page) < 40000:
            return None
        # 页面在但下载链接被拿掉：站点冻结种子时会显示「[冻结] / 你被禁止下载」
        if "<h1" in page and TORRENT_FROZEN_RE.search(plain):
            return "frozen"
        if "<h1" in page and re.search(r"details\.php\?id={}\b".format(tid), page):
            return "exists"
        return None

    def torrent_missing(self, torrent_id) -> Optional[bool]:
        """兼容旧接口：True=已删/不存在，False=还在（含冻结），None=判断不了。"""
        state = self.torrent_state(torrent_id)
        if state is None:
            return None
        return state == "missing"

    def _hr_from_detail(self, torrent_id: int) -> tuple:
        """查详情页的 `H&R: Nday`，返回 (是否 H&R, 要求做种小时数)。

        结果按 (域名, 种子 id) 缓存 6 小时：一轮刷流里同一条种子会被重复解析，
        跨轮也没必要重查。**只缓存「真的拿到详情页」的结论**：请求失败、登录墙、
        错误页一律不缓存——以前失败也把 (False, 0) 写进缓存，一次网络抖动就让这颗
        H&R 种子在接下来 6 小时里被当成普通种：抓种不排除、库里记成非 H&R，
        之后删种规则照删，站点那边照样记 H&R 处罚。请求失败时本次仍按「没有 HR」
        返回（宁可漏标也不误判成 HR），但下一次会重新查。
        """
        key = (self.domain_key, int(torrent_id))
        now = time.time()
        cached = _HR_DETAIL_CACHE.get(key)
        if cached and now - cached[2] < HR_DETAIL_CACHE_TTL:
            return cached[0], cached[1]

        has_hr, hours = False, 0.0
        trusted = False
        try:
            resp = self.fetch(self._detail_url(torrent_id))
            status = int(getattr(resp, "status_code", 200) or 0)
            text = getattr(resp, "text", "") or ""
            # 登录墙 / 2FA / 错误页：内容不可信，不能用来下「不是 H&R」的结论
            if status and status < 400 and not (
                _LOGIN_WALL_RE.search(text) and len(text) < 40000
            ):
                trusted = True
                m = HR_DETAIL_RE.search(text)
                if m:
                    days = HR_DAYS_RE.search(m.group(1))
                    if days:
                        hours = float(days.group(1)) * 24
                        has_hr = hours > 0
                if has_hr:
                    logger.debug(f"[{self.site_name}] 种子 {torrent_id} 详情页显示 H&R：{m.group(1).strip()}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{self.site_name}] 查种子 {torrent_id} 详情页失败，本轮按无 H&R 处理（不缓存）：{e}")

        if trusted:
            if len(_HR_DETAIL_CACHE) > 5000:
                _HR_DETAIL_CACHE.clear()
            _HR_DETAIL_CACHE[key] = (has_hr, hours, now)
        return has_hr, hours

    def _clean_name(self, text: str) -> str:
        """标题里的 <br />、&nbsp; 会带出换行和多余空白，统一压成单空格。"""
        return re.sub(r"\s+", " ", html.unescape(strip_tags(text))).strip()

    @staticmethod
    def _looks_like_name(text: str) -> bool:
        # 8 字符起算：TTG 的日系短标题（BADガール 逢沢りな）只有 11 个字符，
        # 阈值定得太高会把这类行整行丢掉（漏抓）。锚点本身都是种子详情链接，不会误取导航文字。
        if len(text) < 8 or "\n" in text or "\r" in text:
            return False
        return bool(re.search(r"[\u3040-\u30ff\u4e00-\u9fa5A-Za-z]{3,}", text))

    def _parse_name(self, row: str) -> str:
        best = ""
        for pattern in (
            r"""<a\b([^>]*[^A-Za-z](?:plugin_)?details\.php\?id=\d+[^>]*)>(.*?)</a>""",
            r"""<a\b([^>]*href=["']?(?<![A-Za-z])/t/\d+/[^>]*)>(.*?)</a>""",  # TTG 短链 /t/<id>/
        ):
            for m in re.finditer(pattern, row, re.S | re.I):
                attrs, inner = m.group(1), m.group(2)
                text = self._clean_name(inner)
                title_attr = TITLE_ATTR_RE.search(attrs)
                if title_attr:
                    titled = self._clean_name(title_attr.group(1))
                    if len(titled) > len(text):
                        text = titled
                if self._looks_like_name(text) and len(text) > len(best):
                    best = text
        if best:
            return best
        # 没有 details.php 的站（音乐站/改版站）：名字挂在 download 或分组链接上，
        # 这类锚点里常带 title 属性，优先取 title，其次取链接文本
        for attrs, inner in re.findall(r"""<a\b([^>]*)>(.*?)</a>""", row, re.S | re.I):
            if not re.search(
                r"(?:download\.php\?id=|action=download|torrents\.php\?id=)", attrs, re.I
            ):
                continue
            text = self._clean_name(inner)
            title_attr = TITLE_ATTR_RE.search(attrs)
            if title_attr:
                titled = self._clean_name(title_attr.group(1))
                if len(titled) > len(text):
                    text = titled
            if self._looks_like_name(text) and len(text) > len(best):
                best = text
        if best:
            return best
        # 兜底：列表里最长的那格就是种子名（会带上格式/促销尾巴，但比空标题安全）
        for cell in self._split_cells(row):
            text = self._clean_name(cell)
            if self._looks_like_name(text) and len(text) > len(best):
                best = text
        return best

    def _parse_created_time(self, row: str, plain: str) -> Optional[datetime]:
        """列表页「发布时间」列 → 时间；只有相对时间（2时9分）又没有绝对时间戳时返回 None。

        NexusPHP 的列表把绝对时间放在 `title` 里（`<span title="2026-12-18 21:38:50">2时9分</span>`），
        绝大多数站都有；少数站只渲染相对文案，这种情况不能拿 now() 冒充发布时间，
        否则「发布时间范围」永远放行。

        坑：一行里不止一个时间戳。促销格是 `<span title="2026-12-19 21:45:00">剩余 1天</span>`，
        而且常常排在发布时间前面，早先「取第一个 title」的实现会把免费截止当成发布时间，
        结果是未来时间 —— 对「发布时间范围」来说等于整站放行或整站误杀。
        现在的规则：只收「不晚于当前（留 10 分钟时钟偏差）」且上下文里没有促销字样的戳，
        多个候选取最早的（发布时间必然早于免费截止），一个都没有才返回 None。
        """
        tolerant = datetime.now() + timedelta(minutes=10)
        candidates: List[datetime] = []

        def collect(text: str) -> None:
            for m in DATETIME_RE.finditer(text or ""):
                dt = self._to_datetime(m.group(1), m.group(2))
                if dt is None or dt > tolerant:
                    continue
                ctx = text[max(0, m.start() - 80): m.end() + 80]
                if PROMO_CONTEXT_RE.search(ctx):
                    continue
                candidates.append(dt)

        # title 是站点写死的绝对时间，优先；整行纯文本只作兜底
        for value in TITLE_ATTR_RE.findall(row):
            collect(value)
        if not candidates:
            collect(plain or "")
        return min(candidates) if candidates else None

    @staticmethod
    def _to_datetime(date_str: str, time_str: str) -> Optional[datetime]:
        fmt = "%Y-%m-%d %H:%M:%S" if time_str.count(":") == 2 else "%Y-%m-%d %H:%M"
        try:
            return datetime.strptime(f"{date_str} {time_str}", fmt)
        except ValueError:
            return None

    @staticmethod
    def _abs_to_datetime(value: str) -> Optional[datetime]:
        """把 title 里的 'YYYY-MM-DD HH:MM(:SS)' 转成 datetime，格式不认返回 None（不回落到当前时间）。"""
        m = DATETIME_RE.search(value or "")
        if not m:
            return None
        date_str, time_str = m.group(1), m.group(2)
        fmt = "%Y-%m-%d %H:%M:%S" if time_str.count(":") == 2 else "%Y-%m-%d %H:%M"
        try:
            return datetime.strptime(f"{date_str} {time_str}", fmt)
        except ValueError:
            return None

    def _parse_free_end(self, row: str, plain: str, created_time: datetime) -> datetime:
        """算免费截止时间：绝对时间优先，「还剩多久」其次，两个都拿到就取更早的那个。

        为什么要两个来源 + 取更早：
        - 绝对时间（`title="2026-12-04 00:28:41"`）是站点算好的，最准；
        - 「剩余 4时9分」依赖请求时刻，页面有缓存/延迟时会偏大；
        - 两者任一被高估，后果都是「已经不免费了还以为免费」，直接烧下载量。
          所以宁可提前几分钟停种，也不要多跑半小时。都拿不到才回落 default_free_hours，
          再由每轮的「促销复核」用详情页权威信号兜底。
        """
        now = datetime.now()
        candidates: List[datetime] = []

        normalized = html.unescape(plain or "").translate(_FULLWIDTH_DIGITS).replace("\xa0", " ")
        # 页面直接写死的「到期时间为 YYYY-MM-DD HH:MM」最准（TTG 用这种写法）
        explicit = FREE_END_EXPLICIT_RE.search(normalized)
        if explicit:
            explicit_dt = self._abs_to_datetime(explicit.group(1))
            if explicit_dt and now - timedelta(days=7) <= explicit_dt <= now + timedelta(days=FREE_END_MAX_DAYS):
                candidates.append(explicit_dt)
        m = REMAIN_RE.search(normalized)
        if m:
            chunk = m.group(1)
            days = sum(int(x) for x in REMAIN_DAY_RE.findall(chunk))
            hours = sum(int(x) for x in REMAIN_HOUR_RE.findall(chunk))
            minutes = sum(int(x) for x in REMAIN_MIN_RE.findall(chunk))
            seconds = sum(int(x) for x in REMAIN_SEC_RE.findall(chunk))
            delta = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
            if delta.total_seconds() > 0:
                candidates.append(now + delta)

        # 绝对时间优先在「剩余时间」这段附近找（促销格里才有 title），找不到再扫整行
        raw = html.unescape(row or "").translate(_FULLWIDTH_DIGITS).replace("\xa0", " ")
        anchor = REMAIN_RE.search(raw)
        latest = now + timedelta(days=FREE_END_MAX_DAYS)
        # 「限时」这一格就是权威值：拿到了就只信它，绝不回退去全页挑时间戳。
        # 过期了也照实返回过去的时间，交给选种策略按「免费时间不足」拦掉——
        # 回退反而会把发布时间当截止时间，把还免费的种子误杀。
        limit_stamp = REMAIN_LIMIT_ABS_RE.search(raw)
        if limit_stamp:
            limit_dt = self._abs_to_datetime(limit_stamp.group(1))
            # 过期照实返回（交给选种按「免费时间不足」拦掉，绝不回退去别处挑时间戳）；
            # 但离谱的未来值不能当截止：页面里别的「限时」字样顺带捞到活动时间/预告
            # 就会让免费期被高估几个月，免费结束后种子还在跑，站点把流量记成下载量。
            # 上限与上面的绝对时间戳保持一致（FREE_END_MAX_DAYS）。
            if limit_dt and limit_dt <= latest:
                return limit_dt
        texts = [raw[max(0, anchor.start() - 300): anchor.end() + 300]] if anchor else []
        texts.append(raw)
        for text in texts:
            stamps = []
            expired: List[datetime] = []
            for m_abs in FREE_END_ABS_RE.finditer(text):
                value = m_abs.group(1)
                # 时间戳旁边必须有促销字样才算数，否则就是发布时间/发种时间/编辑时间
                ctx = text[max(0, m_abs.start() - 240): m_abs.end() + 60]
                if not PROMO_CONTEXT_RE.search(ctx):
                    continue
                dt = self._abs_to_datetime(value)
                if not dt or dt > latest:
                    continue
                # 只认「未来（留 5 分钟容差）」的时间戳；页面里那条与发布时间同值的旧戳
                # 一旦参与 min()，免费截止会被拉回过去，还免费的种子全被判「免费时间不足」。
                if dt >= now - timedelta(minutes=5):
                    stamps.append(dt)
                elif dt >= now - timedelta(days=7):
                    expired.append(dt)
            if stamps:
                candidates.append(min(stamps))
                break
            if expired:
                # 窗口里只有已经过去的截止时间：说明这一格已经不是有效免费了。
                # 返回最近的那个过去时间，让选种按「免费时间不足」拦掉；
                # 不能丢弃后落到 default_free_hours 兜底，那等于凭空多送 24 小时。
                candidates.append(max(expired))
                break

        if candidates:
            return min(candidates)
        return now + timedelta(hours=self.default_free_hours)

    # ---------------- 站内搜索（跨站搜资源） ---------------------------

    # 各站搜索参数不统一：主流 NexusPHP 用 search，少数（TTG 等）用 searchstr，
    # 按顺序试，命中就停，避免为一个参数差异把整站都搜不到
    SEARCH_VARIANTS = (
        {"search": "{kw}", "search_area": "0", "search_mode": "0", "incldead": "1"},
        {"searchstr": "{kw}", "search_area": "0", "search_mode": "0", "incldead": "1"},
        {"search": "{kw}"},
        {"searchstr": "{kw}"},
    )

    def _search_path(self) -> str:
        return urljoin(self.base_url + "/", self.browse_paths[0])

    def _parse_subtitle(self, row: str, name: str = "") -> str:
        """取种子名单元格 `<br>` 之后的副标题（含站点标签文字），只作字幕/匹配判断用。

        只在「含详情链接的那一格」里找 `<br>`：整行的第一个 `<br>` 常常落在剩余时间/
        分类格里（会抓到「13时」这种碎片），那类单元格里没有 details.php 链接，直接跳过。
        """
        name_head = (name or "")[:24]
        for cell in self._split_cells(row):
            m = SUB_BR_RE.search(cell)
            if not m:
                continue
            head = cell[:m.start()]
            if "details.php?id=" not in head and "/t/" not in head:
                continue
            # 名字只写在 <a title> / onmouseover 里时 strip_tags 后看不到，所以两处都比一遍；
            # 完全对不上名字的格子（分类、简介）不拿来当副标题
            if name_head not in head and name_head not in self._clean_name(head):
                continue
            text = self._clean_name(m.group(1))
            # 我堡这类站的副标题藏在 onmouseover 的 JS 字符串里，尾部会拖出
            # ', 'trail', true, 'delay' … 这种参数，截断掉
            text = re.split(r"'\s*,\s*'", text, maxsplit=1)[0]
            text = text.strip(" ',\";")
            if not text or len(text) < 3:
                continue
            if text.startswith(name) and len(text) > len(name) + 4:
                text = text[len(name):].strip()
            if re.fullmatch(r"[\[\]（）()·|\-—\s]+", text):
                continue
            return text[:220]
        return ""

    def _parse_list_row(self, row: str) -> Optional[Dict[str, Any]]:
        """列表行 → 搜索结果字典。不做促销筛选，搜到什么都给用户看。"""
        torrent_id = self._torrent_id(row)
        if torrent_id is None:
            return None
        name = self._parse_name(row)
        if not name:
            return None
        # 与刷流路径同口径：先剥 <script>/<style> 再判促销，否则行尾脚本文件名里的 free
        # 会让搜索结果把非免费种标成免费。
        clean = self._strip_scripts(row)
        plain = strip_tags(clean)
        size, seeders, leechers = self._parse_numbers(self._split_cells(row))
        created = self._parse_created_time(row, plain)
        return {
            "id": torrent_id,
            "name": name,
            "subtitle": self._parse_subtitle(row, name),
            "tags": self._parse_row_tags(row, name),
            "size": size,
            "size_text": human_size(size),
            "seeders": seeders,
            "leechers": leechers,
            "promotion": self._promotion_of(clean, plain),
            "hr": self._is_hit_and_run(clean, plain),
            "created": created.strftime("%Y-%m-%d %H:%M") if created else "",
            "detail_url": urljoin(self.base_url + "/", f"details.php?id={torrent_id}"),
        }

    def _parse_row_tags(self, row: str, name: str = "") -> str:
        """取「名字之后」那一小段纯文字，用作字幕标记的补充依据。

        名字后面紧跟的通常是站点的标签区（中字 / 特效字幕 / 国语 / HDR…）和 onmouseover
        里带出来的中文副标题；从名字往后的这一段属于本行，不会误取上一行的尾巴。
        """
        pos = row.find(name[:24]) if name else -1
        if pos < 0:
            return ""
        tail = strip_tags(row[pos:])
        return re.sub(r"\s+", " ", tail).strip()[:260]

    def search(self, keyword: str, limit: int = 60) -> List[Dict[str, Any]]:
        kw = (keyword or "").strip()
        if len(kw) < 2:
            return []
        seen = set()
        results: List[Dict[str, Any]] = []
        last_text = ""
        for variant in self.SEARCH_VARIANTS:
            params = {k: (kw if v == "{kw}" else v) for k, v in variant.items()}
            url = f"{self._search_path()}?{urlencode(params)}"
            try:
                resp = self.fetch(url)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[{self.site_name}] 搜索请求失败 {url}：{e}")
                continue
            last_text = resp.text or ""
            for row in self._rows_of(last_text):
                item = self._parse_list_row(row)
                if not item or item["id"] in seen:
                    continue
                seen.add(item["id"])
                results.append(item)
            if results:
                break
        if not results:
            # 页面是登录/二次验证页时，别当成「本站没有这个资源」糊过去
            if LOGIN_RE.search(last_text) or "take2fa.php" in last_text:
                raise Exception("站点要求重新登录或二次验证，cookie 已失效")
            if last_text and len(kw) >= 4 and "搜索" not in last_text:
                # 页面能打开但结构异常：把情况抛出去，界面上能看出来是哪一站的问题
                logger.warning(f"[{self.site_name}] 搜索页未解析到任何种子行，可能是版式差异")
        results.sort(key=lambda x: x["seeders"], reverse=True)
        return results[:limit]

    # 链接里「冒号前的协议」：正常是 http / https，站点写错时可能是 httpss / htps 等
    _SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")

    def _fix_link_scheme(self, url: str) -> str:
        """把站点页面里写坏的协议前缀修回来，别原样丢给 requests。

        彩虹岛的详情页把 download.php 链接写成 `httpss://ptchdbits.co/...`（站点自己
        多了个 s）。urljoin 认得出它是「绝对地址」于是原样返回，requests 拿到就抛
        InvalidSchema，重试三次后报「下载种子失败」——详情页明明挂着下载链接，却一颗
        也加不上；又因为链接非空，不会退回按 base_url 拼的兜底写法，等于整条路堵死。

        这里只做协议归一：`https` 原样返回；`http` 跟 base_url 看齐（base 是 https 就
        升级成 https）；其它写法一律按 base_url 的协议重建。认不出的（javascript: 之类）
        原样返回，交给调用方判空。
        """
        u = (url or "").strip()
        if not u or not self._SCHEME_RE.match(u):
            return u
        low = u.lower()
        if low.startswith("https://"):
            return u
        try:
            base_scheme = (urlsplit(self.base_url).scheme or "https").lower()
        except ValueError:
            base_scheme = "https"
        if base_scheme not in ("http", "https"):
            base_scheme = "https"
        if low.startswith("http://"):
            if base_scheme == "http":
                return u
            fixed = "https://" + u[7:]
        else:
            fixed = f"{base_scheme}://" + u.split("://", 1)[1]
            if not self._bad_scheme_logged:
                self._bad_scheme_logged = True
                logger.warning(
                    f"[{self.site_name}] 站点页面里的下载链接协议写错了（{u[:20]}…），"
                    f"按 {base_scheme} 修正后使用"
                )
        return fixed

    def _remember_link(self, torrent_id, url: str) -> None:
        """记下 RSS 条目自带的下载直链，供 `parse_torrent_link` 直接用。

        缓存只省一次「拼 download.php 再撞 404」的尝试，没有正确性依赖：RSS 每轮都会
        重新给出链接，所以超过上限整表清空即可，不必算淘汰顺序。
        """
        if len(self._link_cache) > LINK_CACHE_MAX:
            self._link_cache.clear()
        self._link_cache[str(torrent_id)] = url

    def _format_download_template(self, torrent_id) -> str:
        """按 `download_url_template` 拼下载链接；套不上（未知占位符、畸形花括号）返回空串。

        模板是能手改的（套餐文件 / config.toml 直接写）：出现 `{hash}` 这类没提供的占位符时，
        `str.format` 会抛 KeyError，整颗种子记「处理种子异常」，模板也就彻底不可用；
        这里未知占位符按空串填，真的套不上再退回详情页取真链。
        """
        try:
            passkey = getattr(self, "passkey", "") or str(self.options.get("passkey") or "")
            return self.download_url_template.format_map(_SafeFormat(
                base_url=self.base_url,
                id=torrent_id,
                passkey=passkey,
            ))
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"[{self.site_name}] 下载模板套不上（{e}），改从详情页取链接: {self.download_url_template}"
            )
            return ""

    def parse_torrent_link(self, torrent_id: str) -> str:
        # RSS 模式：条目里自带带 passkey 的直链，直接用它，别再拼 download.php 撞 404
        cached = self._link_cache.get(str(torrent_id))
        if cached:
            return self._fix_link_scheme(cached)
        if self.download_url_template:
            templated = self._format_download_template(torrent_id)
            if templated:
                return self._fix_link_scheme(templated)
        # TTG 走 /dl/<id>/<token>、天空走带 sign 的 download.php，凭空拼 download.php?id=
        # 会被站点当 404（点下载就回「下载到的内容是空的」）。详情页里其实带着完整链接，
        # 先取一次真实链接，取不到再退回老写法。
        link = self._download_link_from_details(torrent_id)
        if link:
            return link
        return f"{self.base_url}/download.php?id={torrent_id}"

    # 详情页里的下载入口：TTG 是 /dl/<id>/<token>，天空/多数 NexusPHP 是 download.php?...
    DETAIL_DL_RES = (
        re.compile(r'href="([^"]*?/dl/[0-9]+/[^"\'<>]+)"', re.I),
        re.compile(r'(?:action|href)="([^"]*?download\.php\?[^"\'<>]+)"', re.I),
    )

    @staticmethod
    def _link_is_tid(url: str, tid: str) -> bool:
        """链接里的种子 id 必须真的是它：id=123 不能命中 id=1234，/dl/123/ 不能命中 /dl/1234/。

        详情页常挂着「同片其他版本 / 相关推荐」的下载按钮，以前按子串 `"id=123" in url`
        判断，会把 id=1234 那种链接当成本种的下载地址，于是加进 qB 的是另一颗种子
        （白占下载位与站点配额，还可能带 H&R）。
        """
        if not url or not tid:
            return False
        if re.search(r"/dl/%s(?!\d)" % re.escape(tid), url, re.I):
            return True
        return bool(re.search(r"[?&(]id=%s(?!\d)" % re.escape(tid), url, re.I))

    @staticmethod
    def _downhash_tid(url: str) -> str:
        """从 downhash 链接里读出它属于哪个种子。

        这类链接（樱花等站）形如 `download.php?downhash=<uid>.<jwt头>.<jwt载荷>.<签名>`，
        载荷是 base64url 的 JSON，里面带 `id`（就是种子 id）。拿到它才能确认这条链接
        是「本种」的，而不是详情页下方「相关推荐 / 同片其他版本」里别人的下载按钮——
        以前第二轮直接取第一个 downhash，认错了就会把别人那颗种子加进 qB。
        读不出来（站点换格式、载荷不是 JSON）返回空串，由调用方决定敢不敢用。
        """
        hit = re.search(r"downhash=([^&\"'\s<>]+)", url or "")
        if not hit:
            return ""
        for part in hit.group(1).split(".")[1:]:
            text = part.strip()
            if not text:
                continue
            try:
                raw = base64.urlsafe_b64decode((text + "=" * (-len(text) % 4)).encode("ascii"))
                data = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(data, dict):
                continue
            for key in ("id", "tid", "torrent_id", "torrentId", "torrent"):
                value = data.get(key)
                if isinstance(value, (int, str)) and str(value).strip().isdigit():
                    return str(value).strip()
        return ""

    @staticmethod
    def _hashtoken_tid(url: str) -> str:
        """从 `download.php?hash=<署名串>&uid=...` 里读出它属于哪个种子。

        瓷器（HDWinG/hdchina）这类站的下载按钮是 `download.php?hash=<base64url>&uid=<uid>`：
        链接里既没有字面 `id=`、也不是 `/dl/<id>/`，所以 `_link_is_tid` 对它永远不成立。
        载荷是「base64url 明文前缀 + '.' + base64url 签名」，明文前缀形如
        `1\\n850387\\n329877`（版本号 / 种子 id / uid，实测）。

        注意必须按 '.' 切开只解前缀段：整串一起解会被签名段带歪——真实 token 64 字符
        里含 1 个点，按整串算 padding 会直接抛 "Incorrect padding"，一颗种子都认不出来
        （第 250 轮上线后就是这样，线上仍退回 `download.php?id=` 404）。
        点前那段解不出来时再退回整串解一次，兼容没有点/点只是分隔符以外用途的站点。

        读不出来（站点换结构、载荷被整体加密）返回空串，由调用方决定敢不敢用——
        和 downhash 同一套口径：解不出 id 时不猜，宁可退回带 id 的老写法。
        """
        hit = re.search(r"hash=([^&\"'\s<>]+)", url or "")
        if not hit:
            return ""
        token = hit.group(1)
        segments = [token.split(".", 1)[0], token] if "." in token else [token]
        for seg in segments:
            if not seg:
                continue
            try:
                raw = base64.urlsafe_b64decode((seg + "=" * (-len(seg) % 4)).encode("ascii"))
            except Exception:  # noqa: BLE001
                continue
            # 只认「1~2 位版本号 / 换行 / 1~10 位种子 id / 换行 / uid」这种明文前缀，
            # 免得把别的站完全不相关的 hash 参数误读成种子 id
            m = re.match(rb"^\d{1,2}[\r\n]+(\d{1,10})[\r\n]+\d{1,12}", raw or b"")
            if m:
                return m.group(1).decode("ascii", "ignore")
        return ""

    def _download_link_from_details(self, torrent_id: str) -> str:
        tid = str(torrent_id)
        try:
            resp = self.fetch(f"{self.base_url}/details.php?id={tid}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{self.site_name}] 详情页取下载链接失败 id={tid}: {e}")
            return ""
        text = resp.text or ""
        # 第一轮只认「能直接下的」链接：/dl/<id>/<token>、带 sign= 或 passkey= 的 download.php
        # 两轮都必须 id 对得上（见 _link_is_tid）：推荐区里别人的下载按钮不能被当成自己的
        for pattern in self.DETAIL_DL_RES:
            for m in pattern.finditer(text):
                url = html.unescape(m.group(1)).strip()
                if not self._link_is_tid(url, tid):
                    continue
                if "/dl/" in url or "sign=" in url or "passkey=" in url:
                    return self._fix_link_scheme(urljoin(self.base_url + "/", url))
        # 第二轮：部分站（樱花这类）用 download.php?downhash=<jwt> 做鉴权，链接里没有
        # 字面的 id=，而裸 download.php?id= 会被站点直接跳登录页，所以带 token 的要先认。
        # 但这一轮同样必须核对 id：载荷能解出种子 id 的，只认对得上的那条；解不出来时
        # 也只在「整页只有这一条 downhash」时才敢用，多条一律不猜（宁可退回第三轮）。
        downhash_links: List[str] = []
        for m in re.finditer(r'download\.php\?downhash=[^"\'\s<>]+', text):
            link = html.unescape(m.group(0)).strip()
            if link not in downhash_links:
                downhash_links.append(link)
        if downhash_links:
            matched = [u for u in downhash_links if self._downhash_tid(u) == tid]
            if matched:
                return self._fix_link_scheme(urljoin(self.base_url + "/", matched[0]))
            readable = [u for u in downhash_links if self._downhash_tid(u)]
            if not readable and len(downhash_links) == 1:
                return self._fix_link_scheme(urljoin(self.base_url + "/", downhash_links[0]))
            logger.info(
                f"[{self.site_name}] 种子 {tid} 详情页有 {len(downhash_links)} 条 downhash 链接"
                "但都对不上这个种子，不猜，改用带 id 的下载链接"
            )
        # 第二轮补：瓷器这类 `download.php?hash=<署名串>&uid=<uid>` 的下载按钮。
        # 以前这一轮不存在，只能落到下面的 _link_is_tid 放宽轮——而 hash 链接里没有 id=，
        # 永远对不上，最终退回 `download.php?id=<tid>`。HDWinG 对裸 id 下载直接 404
        # （实测「哎呀…您访问的页面不存在」），于是整站不管有没有免费种都加不进去：
        # 加种阶段「下载种子内容失败」。这里只认 id 对得上的那条。
        hash_links: List[str] = []
        for m in re.finditer(r'download\.php\?hash=[^"\'\s<>]+', text):
            link = html.unescape(m.group(0)).strip()
            if link not in hash_links:
                hash_links.append(link)
        if hash_links:
            matched = [u for u in hash_links if self._hashtoken_tid(u) == tid]
            if matched:
                return self._fix_link_scheme(urljoin(self.base_url + "/", matched[0]))
            readable = [u for u in hash_links if self._hashtoken_tid(u)]
            if not readable and len(hash_links) == 1:
                return self._fix_link_scheme(urljoin(self.base_url + "/", hash_links[0]))
            logger.info(
                f"[{self.site_name}] 种子 {tid} 详情页有 {len(hash_links)} 条 hash 下载链接"
                "但都对不上这个种子，不猜，改用带 id 的下载链接"
            )
        # 第三轮放宽：同一 id 的裸 download.php 就行（部分站不校验签名）
        for pattern in self.DETAIL_DL_RES:
            for m in pattern.finditer(text):
                url = html.unescape(m.group(1)).strip()
                if self._link_is_tid(url, tid):
                    return self._fix_link_scheme(urljoin(self.base_url + "/", url))
        return ""
