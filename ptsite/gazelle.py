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
from typing import Any, Dict, Generator, List, Optional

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
REMAIN_RE = re.compile(r"剩余\s*([\d得]+)\s*周?[,\s，]*([\d]+)?\s*天", re.I)
REMAIN_DAY_ONLY_RE = re.compile(r"剩余\s*(\d+)\s*天", re.I)
REMAIN_HOUR_RE = re.compile(r"剩余\s*(\d+)\s*小时", re.I)


def _parse_size(text: str) -> int:
    """把 "265.31 MB" 这类文本换成字节数；Gazelle 小数位不固定，不能走整数解析。"""
    m = re.match(r"\s*([\d.]+)\s*([KMGT])(?:i?B)?\s*$", (text or "").strip(), re.I)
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
        """从 tl_free 的 title 里抠「剩余 N 周, M 天」，抠不到就用默认免费时长。"""
        m = FREE_RE.search(row)
        attrs = m.group(1) if m else ""
        title_m = re.search(r'title="([^"]*)"', attrs, re.I)
        title = html.unescape(title_m.group(1)) if title_m else ""
        now = datetime.now()
        if "周" in title:
            hit = REMAIN_RE.search(title)
            if hit:
                weeks = int(re.sub(r"\D", "", hit.group(1)) or 0)
                days = int(hit.group(2) or 0)
                return now + timedelta(days=weeks * 7 + days)
        hit = REMAIN_DAY_ONLY_RE.search(title)
        if hit:
            return now + timedelta(days=int(hit.group(1)))
        hit = REMAIN_HOUR_RE.search(title)
        if hit:
            return now + timedelta(hours=int(hit.group(1)))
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

