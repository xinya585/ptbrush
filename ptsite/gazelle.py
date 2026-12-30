#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""
Gazelle 站点适配器（DIC Music / 海豚 这类基于 Gazelle 的音乐站）。

和 NexusPHP 的差异：
- 列表页是 `torrents.php`，一行 `<tr class="torrent*">` 代表一个种子，
  种子 ID 在下载链接里（`torrents.php?action=download&id=203953&authkey=…&torrent_pass=…`）
- 免费标记是 `<strong class="torrent_label tooltip tl_free" title="免费下载 (剩余 2 周, 1 天)">`，
  剩余时间写在 title 里，没有绝对截止时间
- 下载必须带页面里的 authkey / torrent_pass，不能只凭 id 拼

服务端支持 `torrents.php?freetorrent=1` 直接只返回免费种，省掉本地过滤和翻页成本。
"""
import html
import re
from datetime import datetime, timedelta
from typing import Dict, Generator, List, Optional

from loguru import logger

from model import Torrent
from ptsite.base import BaseSiteSpider, opt_number

ROW_RE = re.compile(r'<tr[^>]*class="[^"]*\btorrent\b[^"]*"[\s\S]*?</tr>', re.I)
DL_RE = re.compile(r'torrents\.php\?action=download&(?:amp;)?id=(\d+)([^"\'\s]*)', re.I)
TITLE_RE = re.compile(
    r'torrents\.php\?id=\d+&(?:amp;)?torrentid=\d+[^>]*>([^<]{1,300})<', re.I
)
ARTIST_RE = re.compile(r'artist\.php\?id=\d+[^>]*>([^<]{1,120})<', re.I)
SIZE_RE = re.compile(r'<td[^>]*class="[^"]*\btd_size\b[^"]*"[^>]*>\s*([\d.,]+\s*[KMGT]i?B)\s*<', re.I)
SEED_RE = re.compile(r'<td[^>]*class="[^"]*\btd_seeders\b[^"]*"[^>]*>\s*([\d,]+)\s*<', re.I)
LEECH_RE = re.compile(r'<td[^>]*class="[^"]*\btd_leechers\b[^"]*"[^>]*>\s*([\d,]+)\s*<', re.I)
TIME_RE = re.compile(r'<span[^>]*class="[^"]*\btime\b[^"]*"[^>]*title="([^"]{6,40})"', re.I)
FREE_RE = re.compile(r'class="[^"]*\btl_free\b[^"]*"([^>]*)>', re.I)
HR_RE = re.compile(r'\btl_hr\b|hitandrun|hit_and_run', re.I)
# 免费剩余时间：三种粒度都可能单独出现（只给周 / 只给天 / 只给小时），中英文都要认。
# 中文翻译站是「免费下载 (剩余 2 周, 1 天)」，Gazelle 原站是 "Free download (2 weeks, 1 day)"。
REMAIN_RE = re.compile(r"(\d+)\s*周(?:\s*[,，]?\s*(\d+)\s*天)?")
REMAIN_DAY_ONLY_RE = re.compile(r"(\d+)\s*天")
REMAIN_HOUR_RE = re.compile(r"(\d+)\s*(?:小时|时)")
REMAIN_EN_WEEK_RE = re.compile(r"(\d+)\s*weeks?\b(?:\s*[,，]?\s*(?:and\s*)?(\d+)\s*days?)?", re.I)
REMAIN_EN_DAY_RE = re.compile(r"(\d+)\s*days?\b", re.I)
REMAIN_EN_HOUR_RE = re.compile(r"(\d+)\s*hours?\b", re.I)
# 分钟粒度。中文站会把「2 天 52 分」这种「天 + 分」直接写出来（不给小时），
# 英文站则是 "2 days 52 minutes"。以前只认周/天/小时，分钟一律丢掉：
# 「剩余 2 天 52 分」算成 48 小时，「剩余 0 天 52 分」算成 0 —— 后者立刻被判
# 免费已结束（免费剩余时长门槛拦掉本可再刷的种、免费到期删种到点就删）。
REMAIN_MIN_RE = re.compile(r"(\d+)\s*分(?:钟)?")
REMAIN_EN_MIN_RE = re.compile(r"(\d+)\s*mins?\b|(\d+)\s*minutes?\b", re.I)


def _looks_permanent_free(title: str) -> bool:
    """判断 tl_free 的 title 是不是「永久免费」而不是限时免费。

    海豚这类站的全站免费期里，标签文案就是「免费下载！」/ "Free"（没有括号、
    没有任何数字）；限时免费则会带「(剩余 2 天 52 分)」这类时长。
    只看「带免费字样、且一个数字都没有」这一种形状，模板改了（title 变成空串
    或别的文案）时仍然回落到默认时长，不会把整站都当成永久免费。
    """
    text = html.unescape(title or "").strip()
    if not text:
        return False
    if not re.search(r"免费|free", text, re.I):
        return False
    return not re.search(r"\d", text)



def _parse_size(text: str) -> int:
    """把 "265.31 MB" 这类文本换成字节数；Gazelle 小数位不固定，不能走整数解析。

    体积上千兆时 Gazelle 的模板会用 `number_format` 写成 "1,234.56 MB"（千分位逗号），
    原来的正则只认 ``[\\d.]+``，这种写法直接解析成 0，于是整颗种子被当成「体积解析失败」
    跳过——站里体积最大的那批种子正是 FREE 主力，等于白白少一个候选。
    """
    text = (text or "").strip().replace(",", "").replace("，", "")
    m = re.match(r"\s*([\d.]+)\s*([KMGT])(?:i?B)?\s*$", text, re.I)
    if not m:
        return 0
    factor = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}
    try:
        return int(float(m.group(1)) * factor.get(m.group(2).upper(), 0))
    except (TypeError, ValueError):
        return 0


def _parse_created(text: str) -> Optional[datetime]:
    text = (text or "").strip()
    if not text:
        return None
    for fmt in ("%b %d %Y, %H:%M", "%b %d %Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _parse_remain(title: str) -> Optional[timedelta]:
    """把 tl_free 的 title 换成剩余免费时长；抠不到返回 None（由调用方回落到默认小时数）。

    中英文、四种粒度都要认，且要**按段累加**：

    - 英文原站：``Free download (2 weeks, 1 day)``
    - 中文翻译站：``免费下载 (剩余 2 周, 1 天)``
    - 只给一种粒度：``剩余 2 周`` / ``剩余 3 天`` / ``剩余 6 小时``
    - 天 + 分钟（海豚实测的写法）：``剩余 2 天 52 分`` / ``剩余 0 天 52 分``

    以前只认单段：要么「周（可带天）」，要么「仅天」，要么「仅小时」，后面接的
    更细粒度一律丢掉。于是 ① 英文站的免费种全部落回默认 24 小时；
    ② 「剩余 2 天 52 分」被算成 48 小时（少 52 分钟）；③ 更要紧的是
    「剩余 0 天 52 分」被算成 0 —— free_end_time 直接等于「现在」，这颗本该再免费
    52 分钟的种子会被「免费剩余时长不足」拦掉，已加种的还会被「免费到期删种」立即删掉。
    """
    text = html.unescape(title or "")
    if not text:
        return None
    low = text.lower()
    total = timedelta()
    found = False

    # 天：先看「周（可带天）」，再看「仅天」，中文优先、英文兜底
    hit = REMAIN_RE.search(text)
    if hit:
        total += timedelta(days=int(hit.group(1) or 0) * 7 + int(hit.group(2) or 0))
        found = True
    else:
        hit = REMAIN_DAY_ONLY_RE.search(text)
        if hit:
            total += timedelta(days=int(hit.group(1)))
            found = True
        else:
            hit = REMAIN_EN_WEEK_RE.search(low)
            if hit:
                total += timedelta(days=int(hit.group(1) or 0) * 7 + int(hit.group(2) or 0))
                found = True
            else:
                hit = REMAIN_EN_DAY_RE.search(low)
                if hit:
                    total += timedelta(days=int(hit.group(1)))
                    found = True

    # 小时：跟在「天」后面的小时也要算进去（"剩余 1 天 23 小时"）
    hit = REMAIN_HOUR_RE.search(text)
    if hit:
        total += timedelta(hours=int(hit.group(1)))
        found = True
    else:
        hit = REMAIN_EN_HOUR_RE.search(low)
        if hit:
            total += timedelta(hours=int(hit.group(1)))
            found = True

    # 分钟：同上
    hit = REMAIN_MIN_RE.search(text)
    if hit:
        total += timedelta(minutes=int(hit.group(1)))
        found = True
    else:
        hit = REMAIN_EN_MIN_RE.search(low)
        if hit:
            total += timedelta(minutes=int(hit.group(1) or hit.group(2) or 0))
            found = True

    return total if found else None


class GazelleSpider(BaseSiteSpider):
    """Gazelle 音乐站（DIC Music 等）。"""

    TYPE = "gazelle"
    NAME = "Gazelle"
    ERR_SNIPPET = 200
    #: 免费种列表最多翻多少页（服务端已按免费过滤，一般 1-2 页就到底）
    MAX_PAGES = 3

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.base_url = str(
            self.options.get("base_url") or self.options.get("site_url") or ""
        ).rstrip("/")
        self._links: Dict[str, str] = {}

    # ---------------- 请求 ---------------------------

    def _url(self, path: str) -> str:
        if path.startswith("http"):
            return path
        return f"{self.base_url}/{path.lstrip('/')}"

    def _brief(self, text: str) -> str:
        return " ".join((text or "").split())[: self.ERR_SNIPPET]

    # ---------------- 解析 ---------------------------

    def _free_end(self, row: str) -> datetime:
        """从 tl_free 的 title 里抠剩余免费时长，抠不到就用默认免费时长。"""
        m = FREE_RE.search(row)
        attrs = m.group(1) if m else ""
        title_m = re.search(r'title="([^"]*)"', attrs, re.I)
        title = html.unescape(title_m.group(1)) if title_m else ""
        now = datetime.now()
        remain = _parse_remain(title)
        if remain is not None:
            return now + remain
        if _looks_permanent_free(title):
            # 「免费下载！」这种是**永久免费**（全站免费期的种），站点根本没给截止时间。
            # 按默认 24 小时记账等于把它当「24 小时后免费就结束」的临时种：
            # 免费到期删种会在 24 小时后把仍在下载的种连文件删掉，促销复核也会把它
            # 当成「已经不免费了」。这里给远期占位，和 services 里「站点没给免费截止
            # 时间 → 按 1 年后处理」是同一口径。
            logger.debug(f"[{self.site_name}] 免费标签没有截止时间（永久免费）：{title!r}")
            return now + timedelta(days=365)
        hours = opt_number(
            self.options.get("default_free_hours"), 24, "default_free_hours", self.site_name
        )
        return now + timedelta(hours=hours)

    def _rows(self, page: int) -> List[str]:
        params = "freetorrent=1&order_by=time&order_way=desc"
        if page > 1:
            params += f"&page={page}"
        resp = self.fetch(self._url(f"/torrents.php?{params}"))
        text = resp.text or ""
        # 只认「被重定向到登录页」或「页面上真有登录表单」这两种情况，
        # 不能简单搜 password 关键字：Gazelle 的外壳页常带改密脚本，会误判。
        if "/login.php" in (resp.url or "") or 'name="password"' in text[:6000]:
            raise RuntimeError("登录态失效：返回的是登录页")
        return ROW_RE.findall(text)

    def free_torrents(self) -> Generator[Torrent, Torrent, Torrent]:
        emitted = 0
        seen = set()
        for page in range(1, self.MAX_PAGES + 1):
            try:
                rows = self._rows(page)
            except Exception as e:  # noqa: BLE001
                if page == 1:
                    # 第一页就失败：这轮一个候选都没抓到（登录态失效、被 CF 拦、网络不通）。
                    # 以前这里同样只写一行日志就 break，上层拿到的是「站点 ok、抓到 0 个」——
                    # 海豚只靠列表页抓种，cookie 一失效界面就一片正常、永远没有候选，
                    # 用户只能靠翻日志发现。抛给上层，让它把本站记成「抓取失败」并推通知。
                    # 第 2 页之后失败仍有候选入池，维持只记日志、不算整站失败。
                    raise RuntimeError(f"第 1 页抓取失败：{e}") from e
                logger.error(f"[{self.site_name}] 第 {page} 页抓取失败：{e}")
                break
            if not rows:
                break
            fresh = 0
            for raw in rows:
                row = html.unescape(raw)
                if not FREE_RE.search(row):
                    continue
                dl = DL_RE.search(row)
                if not dl:
                    continue
                tid = dl.group(1)
                if tid in seen:
                    continue
                seen.add(tid)
                fresh += 1
                self._links[tid] = f"torrents.php?action=download&id={tid}{dl.group(2)}"

                title_m = TITLE_RE.search(row)
                title = html.unescape(title_m.group(1)).strip() if title_m else tid
                artist_m = ARTIST_RE.search(row)
                if artist_m:
                    title = f"{html.unescape(artist_m.group(1)).strip()} - {title}"

                size_m = SIZE_RE.search(row)
                size = _parse_size(size_m.group(1)) if size_m else 0
                seed_m = SEED_RE.search(row)
                seeders = int(seed_m.group(1).replace(",", "")) if seed_m else 0
                leech_m = LEECH_RE.search(row)
                leechers = int(leech_m.group(1).replace(",", "")) if leech_m else 0
                time_m = TIME_RE.search(row)
                created = _parse_created(time_m.group(1)) if time_m else None

                if size <= 0:
                    logger.debug(f"[{self.site_name}] {tid} 体积解析失败，跳过")
                    continue

                yield Torrent(
                    id=int(tid),
                    name=title,
                    size=size,
                    seeders=seeders,
                    leechers=leechers,
                    created_time=created or datetime.now(),
                    pub_time=created,
                    free_end_time=self._free_end(row),
                    site=self.site_name,
                    promotion="free",
                    hit_and_run=bool(HR_RE.search(row)),
                    hr_hours=0,
                )
                emitted += 1
            if not fresh:
                break
        logger.info(f"[{self.site_name}] Gazelle 免费种产出 {emitted}")

    def parse_torrent_link(self, torrent_id: str) -> str:
        cached = self._links.get(str(torrent_id))
        if cached:
            return self._url(cached)
        authkey = self.options.get("authkey") or ""
        torrent_pass = self.options.get("torrent_pass") or ""
        path = f"torrents.php?action=download&id={torrent_id}"
        if authkey:
            path += f"&authkey={authkey}"
        if torrent_pass:
            path += f"&torrent_pass={torrent_pass}"
        return self._url(path)

