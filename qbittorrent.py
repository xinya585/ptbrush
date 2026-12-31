#!/usr/bin/env python
# -*- encoding: utf-8 -*-
"""
@File    :   qbittorrent.py
@Time    :   2024/11/03 09:18:15
@Author  :   huihuidehui 
@Desc    :   None
"""
from datetime import datetime, timedelta
from pathlib import Path
import os
import re
import shutil
import time
from collections.abc import Mapping
from typing import List, Optional
import qbittorrentapi
from loguru import logger
from pydantic import BaseModel

from db import SeedMeta, Torrent as TorrentDB, hash_key, hash_variants


def _chunks(items, size: int):
    """SQLite 的 IN 查询参数有上限，长的 hash 列表分批查。"""
    for i in range(0, len(items), size):
        yield items[i:i + size]


class QBitorrentTorrent(BaseModel):
    site: str
    name: str
    torrent_id: str
    completed: bool = False  # 是否下载完成
    free_end_time: datetime
    upspeed: int     # 上传速度 字节
    up_total_size: int
    dl_total_size: int
    dlspeed: int
    hash:str=""
    size:int=0
    # ---- 删种条件要用的实时字段（qB 的 torrent_info）----
    progress: float = 0.0        # 下载进度 0~1
    ratio: float = 0.0           # 分享率
    seeding_time: int = 0        # 下载完成后已做种多少秒
    dltime: int = 0              # 加入后经过多少秒（挂钟，排队/暂停期间也在走）
    active_time: int = 0         # qB 的 time_active：累计活动时长（暂停/排队期间不涨）
    iatime: int = 0              # 距上次有上传或下载多少秒
    avg_upspeed: int = 0         # 累计平均上传速度 字节/秒
    total_size: int = 0          # 种子总大小（含未选中文件）
    state: str = ""              # qB 的原始状态，如 downloading / stalledDL / queuedDL
    category: str = ""           # qB 分类名（保护名单判定用）
    tags: str = ""               # qB 标签（逗号分隔，保护名单判定用）

class QBittorrentStatus(BaseModel):
    dl_total_size: int
    up_total_size: int
    upspeed: int
    dlspeed: int
    free_space_size:int


def _is_torrents_add_success(response) -> bool:
    if isinstance(response, str):
        return response != "Fails."

    if not isinstance(response, Mapping):
        return False

    failed_values = [
        value for key, value in response.items()
        if "fail" in str(key).lower() or "error" in str(key).lower()
    ]
    return not any(bool(value) for value in failed_values)


def _match_row_by_name(by_name: dict, tags: str, raw_name: str):
    """按名字兜底认种子：同名候选跨多个站点时只认「标签能唯一定位」的那一条。

    qB 标签里写着站点名（加种时写入、sync_site_tags 会给老种子补）。同一部剧两个站
    都发、种子名一字不差时，以前直接取候选池里第一条，会把站点与种子 ID 认到别的站上：
    那一行被误标成「已刷」、当天流量记到别的站、删种也按别站的促销/免费期判。
    所以多站同名时只有标签能唯一定位才认，认不出就留给「同步 qB 种子」补。

    名字里带 __meta. 尾巴但正则认不出（id 不是纯数字、被手工改过）的老种子，
    用拆掉尾巴的名字再兜一次——查询侧本来就是按拆过的名字建索引的。
    """
    candidates = list(by_name.get(raw_name) or [])
    if not candidates:
        head = raw_name.split("__meta.")[0]
        if head and head != raw_name:
            candidates = list(by_name.get(head) or [])
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    tag_set = {t.strip() for t in str(tags or "").split(",") if t.strip()}
    hits = [r for r in candidates if str(getattr(r, "site", "") or "") in tag_set]
    sites = {str(getattr(r, "site", "") or "") for r in hits}
    if len(sites) == 1:
        return hits[0]
    return None


class QBittorrent:

    # 同一个下载器/分类/目标路径只提示一次，避免每次建客户端都刷日志
    _category_mismatch_warned = set()

    def close(self):
        self.qb.auth_log_out()

    
    
    def __init__(
        self,
        qb_url: str,
        username: str = "",
        password: str = "",
        auth_type: str = "password",
        api_key: str = "",
        save_path: str = "",
        category: str = "ptbrush",
    ):
        self.qb_url = qb_url
        client_kwargs = {"host": qb_url}
        if auth_type == "api_key":
            client_kwargs["api_key"] = api_key
        else:
            client_kwargs["username"] = username
            client_kwargs["password"] = password
        self.qb = qbittorrentapi.Client(**client_kwargs)
        self.qb.auth_log_in()

        # 该下载器的默认保存路径：站点没单独填就用这里，留空则用 qB 默认目录下的 _ptbrush
        self.default_save_path = (save_path or "").strip()

        # 受此项目管理的种子所带有的分类名（配置里可改，留空按默认 ptbrush）
        self.category = (category or "").strip() or "ptbrush"
        self._create_category(self.category)

    @property
    def status(self) -> QBittorrentStatus:
        result = self.qb.sync_maindata().server_state
        
        return QBittorrentStatus(
            dl_total_size=result.alltime_dl,
            up_total_size=result.alltime_ul,
            free_space_size=result.free_space_on_disk,
            upspeed=result.up_info_speed,
            dlspeed=result.dl_info_speed
        )

    def count_torrents(self) -> int:
        """分类里实际有多少个种子（直接问 qB，和 qB 界面上的分类计数一致）。

        `torrents` 属性会拿数据库补站点/免费期，对不上库的种子会被跳过，
        所以它只适合做刷流管理，不适合拿来当「分类总数」展示。
        """
        try:
            data = self.qb.torrents_info(category=self.category).data
        except Exception as e:  # noqa: BLE001
            logger.warning(f"统计 qB 分类 {self.category} 种子数失败: {e}")
            raise
        return sum(1 for i in data if i.get("hash"))

    @property
    def torrents(self) -> List[QBitorrentTorrent]:
        """本软件管得着的种子（能按 hash 或名字认出站点归属）。"""
        return self._scan()[0]

    @property
    def unrecognized(self) -> List[dict]:
        """分类里认不出站点归属的种子，单独归到「未识别」一类。

        这些种子在 qB 的刷流分类里、确实占着盘，但库里既没有 hash 映射、名字也和候选池
        对不上（例如加种成功后被重启打断），所以不计入做种体积、也不会被自动删种。
        以前它们被直接跳过、界面上完全看不到；现在单独列出来，至少能看见、能手动处理。
        `site_hint` 是 qB 标签（本软件加种时会写站点名），只作参考，没有建立归属关系。
        """
        return self._scan()[1]

    def _scan(self):
        """拉一次分类里的种子，返回 (认得出的条目, 认不出的原始信息)，5 秒内复用同一份。

        仪表盘一次要「管理种子数 + 做种体积 + 种子列表 + 未识别」，共用一个入口就别重复请求 qB。
        """
        cache = getattr(self, "_scan_cache", None)
        now_sec = datetime.now().timestamp()
        if cache and now_sec - cache[0] < 5:
            return cache[1], cache[2]

        # return []
        infos = [i for i in self.qb.torrents_info(category=self.category).data if i.get('hash')]
        if not infos:
            self._scan_cache = (now_sec, [], [])
            return [], []

        # 主索引：infohash → 持久映射表。加种成功后会把 hash + 站点 + 免费截止时间记进 seedmeta，
        # 种子名保持站点原名，转种到别的站时文件名不会被 __meta 后缀污染。
        rows = {}
        try:
            hashes = [i.get('hash') for i in infos]
            for chunk in _chunks(hashes, 200):
                # 「原值 + 小写 + 大写」都查一遍，再按小写键存进 rows（下面查找也用小写键）：
                # seedmeta 里 hash 的大小写并不统一，只按 qB 给的写法精确匹配，
                # 大小写不同的那批会被当成「没有映射」→ 判未识别、白导一次 .torrent、白读一次详情页。
                for row in SeedMeta.select().where(SeedMeta.hash.in_(hash_variants(chunk))):
                    rows[hash_key(row.hash)] = row
        except Exception as e:  # noqa: BLE001
            logger.warning(f"按 hash 读取种子映射失败，改用名字兜底: {e}")

        # 兜底索引：种子名 → 数据库记录（列表）。同一个名字可能对应多个站点的候选行
        # （同一部剧两个站都发），所以这里全收下来，挑的时候再按站点标签定。
        # 老种子没回写 hash，或者 v2 种子算不出 v1 hash。
        by_name = {}
        try:
            names = [(i.get('name') or '').split('__meta.')[0] for i in infos]
            names = [n for n in names if n]
            for chunk in _chunks(names, 200):
                for row in TorrentDB.select().where(TorrentDB.name.in_(chunk)):
                    by_name.setdefault(row.name, []).append(row)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"按名字读取种子记录失败: {e}")

        result = []
        # 认不出站点归属的种子（没有 hash 映射、名字也对不上候选池）：不进管理范围，
        # 但要单独列进「未识别」，否则它们永远不露面、只剩下载器里能看到
        unmatched = []
        # 老种子（名字里还带 __meta）反向补 hash：解析出站点/ID 后把 qB 的 hash 写回库，
        # 之后它们也走 hash 关联，名字以后怎么变都不影响识别。幂等，重复请求只是重复写同值。
        backfill = []
        now_ts = int(datetime.now().timestamp())
        for i in infos:
            raw_name = i.get('name') or ''
            row = rows.get(hash_key(i.get('hash')))
            if row is not None:
                site = row.site
                torrent_id = row.torrent_id
                end_time = row.free_end_time or (datetime.now() + timedelta(days=365))
                name = row.name
            else:
                # 老数据：名字里还带着 __meta.站点.id.endTime.时间，照旧从名字里还原一次
                meta = re.search(
                    r'__meta\.(.*?)\.(\d+)\.endTime\.(.*)', raw_name)
                if meta:
                    site, torrent_id, end_str = meta.groups()
                    try:
                        end_time = datetime.strptime(end_str, "%Y-%m-%d-%H:%M:%S")
                    except ValueError:
                        end_time = datetime.now() + timedelta(days=365)
                    name = raw_name.split('__meta.')[0]
                    backfill.append((site, str(torrent_id), name, end_time, i.get('hash') or ''))
                else:
                    fallback = _match_row_by_name(by_name, i.get('tags'), raw_name)
                    if fallback is None:
                        # 既没有 hash 记录、名字也不是本软件加的：跳过管理，但记进「未识别」
                        unmatched.append({
                            "hash": i.get('hash') or '',
                            "name": (raw_name or '').split('__meta.')[0],
                            # 体积与「管理种子」同一口径：优先 total_size（含未选中的文件），
                            # 退回 size。以前这里只取 size（已选中文件），仪表盘上「未识别体积」
                            # 和「做种体积」两块口径不同，数字对不上也查不出来。
                            "size": int(i.get('total_size') or i.get('size') or 0),
                            "state": i.get('state') or '',
                            "tags": i.get('tags') or '',
                            "site_hint": ((i.get('tags') or '').split(',')[0] or '').strip(),
                            "added_on": int(i.get('added_on') or 0),
                            "seeding_time": max(
                                int(i.get('seeding_time') or 0),
                                (now_ts - int(i.get('completion_on') or 0))
                                if int(i.get('completion_on') or 0) > 0 else 0,
                            ),
                            "progress": float(i.get('progress') or 0),
                            "ratio": float(i.get('ratio') or 0),
                            "up_total": int(i.get('uploaded') or 0),
                            "dl_total": int(i.get('downloaded') or 0),
                        })
                        continue
                    site = fallback.site
                    torrent_id = fallback.torrent_id
                    end_time = fallback.free_end_time or (datetime.now() + timedelta(days=365))
                    name = fallback.name
                    # Torrent 只是候选池，本身不存 hash 字段；能走到这里说明 SeedMeta 里没有这条 hash 映射，
                    # 直接补记一次即可，别去读候选池上不存在的属性（否则整轮任务抛异常、刷流停摆）。
                    backfill.append((site, str(torrent_id), name, end_time, i.get('hash') or ''))
            up_total_size = i.get('uploaded') if i.get('uploaded') else 0
            upspeed = i.get('upspeed') if i.get('upspeed') else 0
            dl_total_size = i.get('downloaded') if i.get('downloaded') else 0
            dlspeed = i.get('dlspeed') if i.get('dlspeed') else 0
            torrent_hash = i.get('hash')
            # qB 对还没拿到元数据的种子（磁力 metaDL）会把 size 给成 null，
            # `i.get('size', 0)` 只在键缺失时兜底、值是 null 时仍返回 None，
            # pydantic 校验 int 会直接抛，一抛整个 torrents/unrecognized 都用不了。
            size = int(i.get('size') or 0)

            # 删种条件用的时间戳换算，qB 给的是 epoch 秒，0 表示还没到那个阶段
            added_on = i.get('added_on') or 0
            completion_on = i.get('completion_on') or 0
            last_activity = i.get('last_activity') or 0
            dltime = now_ts - added_on if added_on > 0 else 0
            # qB 的 time_active：真正处于「活动」状态的累计秒数，暂停 / 排队期间不涨。
            # 「添加超时」要的正是这个数：用挂钟会把用户暂停的几个小时也算成「下不动」，
            # 暂停很久的种一恢复就在下一轮被当场删掉（暂停时计时不清、恢复后不重算）。
            active_time = int(i.get('time_active') or 0)
            # 做种时长取「qB 自己的 seeding_time」和「完成后的挂钟时间」里更大的那个：
            # - qB 的字段只算真正处于做种状态的时间，暂停/排队期间不涨，单用它会让保种期被无限拉长；
            # - 挂钟（now - completion_on）会把暂停时间也算进去，但重新校验/重新加种会把
            #   completion_on 重置，单用它又会被「重加种」清零。
            # 两个取大值：既不白等，也不会因为一次重加种把已经做的时间抹掉。
            wall_seeding = now_ts - completion_on if completion_on > 0 else 0
            seeding_time = max(wall_seeding, int(i.get('seeding_time') or 0))
            iatime = now_ts - last_activity if last_activity > 0 else 0

            progress = float(i.get('progress') or 0)
            ratio = float(i.get('ratio') or 0)
            state = i.get('state') or ''
            # 完成判定：进度到 1 最准。但 qB 给的 progress 会被「未选中文件 / 边界校验」
            # 压到 0.9999 这种值，completion_on 在重新校验、重新加种后也可能为 0，
            # 单看任意一个都会把「其实已经在下做种」的种子判成没完成 ——
            # 于是「下载完成后的做种时长」这类判据永远不计入，该删的一直不删。
            # 补两条：进度 ≥ 0.9999，或状态已经进入上传阶段（UP 系列）。
            up_states = ("uploading", "stalledup", "pausedup", "queuedup",
                         "checkingup", "forcedup")
            completed = (
                progress >= 0.9999
                or state.lower() in up_states
                or completion_on > 0
            )
            total_size = i.get('total_size') or size
            avg_upspeed = int(up_total_size / dltime) if dltime else 0

            result.append(QBitorrentTorrent(
                hash=torrent_hash,
                name=name,
                site=site,
                torrent_id=torrent_id,
                upspeed=upspeed,
                up_total_size=up_total_size,
                dl_total_size=dl_total_size,
                dlspeed=dlspeed,
                free_end_time=end_time,
                completed=completed,
                size=size,
                progress=progress,
                ratio=ratio,
                seeding_time=seeding_time,
                dltime=dltime,
                active_time=active_time,
                iatime=iatime,
                avg_upspeed=avg_upspeed,
                total_size=total_size,
                state=state,
                category=i.get('category') or '',
                tags=i.get('tags') or '',
            ))
        if backfill:
            try:
                written = 0
                for site_key, tid, sname, end_t, thash in backfill:
                    if not thash:
                        continue
                    # 冲突时保留已有那一行，不覆盖：能走到 backfill 说明这次「按 hash
                    # 没查到映射」，有两种原因——(a) 确实是老种子没写过，(b) 上面那次
                    # SeedMeta 批量查询刚好失败 / 老行是混合大小写没被 hash_variants 覆盖。
                    # 后两种情况下库里其实有这一颗的映射，而它记的是加种当时算出来的
                    # 免费截止时间与站点原名；这里兜底拿到的是候选池（TorrentDB）的值，
                    # 可能是默认占位（now+1 天 / now+365 天）。用 replace 写回去就把准确
                    # 的免费期换成了占位值，免费到期删种会提前或永远不触发。
                    # ignore 只补缺的行，已有的一律不动。
                    SeedMeta.insert(
                        hash=hash_key(thash),
                        site=site_key,
                        torrent_id=tid,
                        name=sname or "",
                        free_end_time=end_t,
                    ).on_conflict_ignore().execute()
                    written += 1
                if written:
                    # 这里数的是「走了补记这条路的种子」，不是「真的新插入了多少行」：
                    # 冲突被忽略的那些本来就有映射，日志别报成新写入
                    logger.info(f"已补记 {written} 颗种子的 hash 映射（已有的行保留原值，不覆盖）")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"补记种子 hash 映射失败: {e}")
        self._scan_cache = (now_sec, result, unmatched)
        if unmatched:
            logger.debug(f"分类 {self.category} 里有 {len(unmatched)} 颗种子认不出站点归属（见「未识别」）")
        return result, unmatched



    def _create_category(self, category):
        """
        分类不存在就按配置路径创建。

        分类已存在时**不再修改它的保存路径**：qB 4.3.9 会把部分分类路径在几秒内自动回退
        （例如把 /var/lib/qbittorrent/downloads 回退成旧的 /home/admin/Downloads），
        反复 editCategory 只会得到 409 “无法编辑分类”并每分钟刷日志。
        现在加种一律显式传 save_path 且关闭 AutoTMM，分类路径是否陈旧不影响种子落盘。
        """
        try:
            save_path = self.default_save_path or str(Path(self.qb.app_default_save_path()) / "_ptbrush")
        except Exception as e:
            logger.warning(f"读取 qB 默认保存路径失败，分类路径交给 qB 自己决定：{e}")
            save_path = self.default_save_path
        if not save_path:
            return

        try:
            self.qb.torrents_create_category(name=category, save_path=save_path)
            return
        except qbittorrentapi.exceptions.Conflict409Error:
            pass
        except Exception as e:  # noqa: BLE001
            logger.warning(f"创建 qB 分类 {category} 失败：{e}")
            return

        # 分类已存在：只核对，不修改，避免 qB 回退后无限重试
        try:
            current = (self.qb.torrents_categories().get(category) or {}).get("savePath", "")
        except Exception:
            current = ""
        if str(current).rstrip("/") == str(save_path).rstrip("/"):
            return

        key = (self.qb_url, category, str(save_path).rstrip("/"))
        if key not in type(self)._category_mismatch_warned:
            type(self)._category_mismatch_warned.add(key)
            logger.warning(
                f"qB 分类 {category} 的保存路径是 {current or '默认目录'}，与配置 {save_path} 不一致；"
                f"qB 会回退分类路径，PTBrush 加种时会显式指定保存路径，不影响下载目录"
            )

    def _ensure_tag(self, tag: str) -> None:
        """标签不存在就建一个（qB 2.x 的 createTags；老版本没有这个接口时忽略）。"""
        try:
            self.qb.torrents_create_tags(tags=tag)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"创建 qB 标签 {tag} 失败（可能已存在或不支持，忽略）: {e}")

    def download_torrent_url(
        self,
        torrent_content: bytes,
        torrent_name: str,
        save_path: str = "",
        upload_limit: Optional[float] = None,
        site_tag: str = "",
    ) -> bool:
        """
        加种。保存路径优先级：站点级 save_path > 下载器默认 save_path > 跟随分类路径。

        只要有一个明确路径，就一定显式传给 qB 并关闭 AutoTMM；不能依赖分类路径，
        因为 qB 4.3.9 会把分类保存路径自动回退到旧目录，种子就会落到错误位置并报错。

        rename 不传：种子名保持 .torrent 里的原名，不再改成 "原名__meta.站点.id.endTime.时间"。
        注意 qB 的 rename 是「新名字」字符串参数（qbittorrentapi 签名 rename: str），
        传 False 会被当成字符串 "False" 直接改名（1.1.8 踩过这个坑），所以这里必须完全省略。
        站点、免费截止时间改为加种后按 infohash 记进数据库，转种到其他站点时文件名不会被污染。

        upload_limit：单种上传限速，单位 MiB/s。加种请求里直接带 upLimit（bytes/s），
        这样种子一进队列就有限速，不用等 infohash 查得到再补写 —— 大种子 qB 解析慢，
        之前靠加种后 setUploadLimit 会漏（查不到 hash 就整个跳过）。

        site_tag：站点名写进 qB 标签，仪表盘做种数/做种量就按这个标签核对口径统计。
        """
        limit_bytes = None
        try:
            if upload_limit is not None and float(upload_limit) > 0:
                limit_bytes = int(float(upload_limit) * 1024 * 1024)
        except (TypeError, ValueError):
            limit_bytes = None
        extra = {"upload_limit": limit_bytes} if limit_bytes else {}
        tag = (site_tag or "").strip()
        if tag:
            extra["tags"] = tag
            self._ensure_tag(tag)

        target = (save_path or "").strip() or (self.default_save_path or "").strip()
        try:
            if target:
                res = self.qb.torrents_add(
                    torrent_files=torrent_content,
                    category=self.category,
                    save_path=target,
                    use_auto_torrent_management=False,
                    **extra,
                )
            else:
                res = self.qb.torrents_add(
                    torrent_files=torrent_content,
                    category=self.category,
                    use_auto_torrent_management=True,
                    **extra,
                )
        except Exception as e:  # noqa: BLE001
            # qB 对重复种子、内容哈希冲突、保存路径不可写等情况直接回 409/400：
            # 这是「这一颗加不进去」，不是「整轮刷流失败」，绝不能往上抛把整轮打断。
            logger.warning(
                "qB 拒绝加种（可能是重复种子或保存路径异常）: %s -> %s"
                % ((torrent_name or "")[:40], e)
            )
            return False
        if limit_bytes:
            logger.info(
                "加种时带上上传限速: %s -> %.1f MiB/s"
                % ((torrent_name or "")[:40], limit_bytes / 1024 / 1024)
            )
        return _is_torrents_add_success(res)

    def set_upload_limit(self, torrent_hash: str, mib_per_sec: float) -> bool:
        """
        给单个种子写上传限速（qB 的 torrents/setUploadLimit）。
        mib_per_sec 单位 MiB/s；0 或负数表示不单独限速，对应 qB 的 -1（跟随全局上传限速）。
        返回是否写入成功，失败只记日志，不影响加种结果。
        """
        target = (torrent_hash or "").strip()
        if not target:
            return False
        try:
            limit = -1 if (not mib_per_sec or float(mib_per_sec) <= 0) else int(float(mib_per_sec) * 1024 * 1024)
        except (TypeError, ValueError):
            limit = -1
        try:
            self.qb.torrents_set_upload_limit(limit=limit, torrent_hashes=target)
            logger.info(
                "已设置上传限速: %s -> %s"
                % (target[:12], "跟随全局" if limit < 0 else "%.1f MiB/s" % (limit / 1024 / 1024))
            )
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"设置上传限速失败（{target[:12]}，limit={limit}）: {e}")
            return False

    def delete_torrent(self, torrent_hash: str) -> bool:
        """删单个种子，走统一入口，保证连数据文件一起删。"""
        return self.delete_torrents([torrent_hash])

    def delete_torrents(self, hashes: List[str]) -> bool:
        """
        批量删除种子，**一定连已下载的数据文件一起删**（delete_files=True）。
        删完向 qB 反查这些 hash 是否真的不在了；还在就再删一次，两次都不行记 error 并返回 False，
        绝不假装成功。
        """
        return self.delete_torrents_detail(hashes)[0]

    def delete_torrents_detail(self, hashes: List[str]):
        """同 `delete_torrents`，另外把「到底删掉了哪些」一起返回。

        返回 `(是否全部删掉, 已确认删掉的 hash, 仍存在的 hash)`。

        为什么需要它：qB 会删掉一批里的一部分（某个种被别的任务占着、文件删不掉），
        原来只有布尔返回值，调用方拿到 False 就把**整批**算成「没删成」——已删掉的那批
        既不写删种记录、也计入「下一轮再删」，而下一轮它们已经不在列表里、任何规则都不再
        命中，删种历史和日报里就永久少了这几条。分批删除的规则（条件删种、保种总量）
        用这个返回值按「真删掉的」记账、按「还留着的」顺延。

        反查失败（`_still_present` 返回 None，判断不了）时按「已删」返回，与原
        `delete_torrents` 返回 True 的口径一致，只是 seedmeta 映射照旧保留不清。
        """
        targets = [h for h in (hashes or []) if h]
        if not targets:
            return True, [], []
        all_targets = list(targets)
        gone: List[str] = []

        contents = self._content_paths(targets)

        for attempt in (1, 2):
            req_error = ""
            try:
                self.qb.torrents_delete(delete_files=True, torrent_hashes=list(targets))
            except Exception as e:
                req_error = str(e)
                logger.warning(f"删除种子失败（第 {attempt} 次）: {e}")

            left = self._still_present(targets)
            # 删过一次就把 5 秒的种子列表缓存作废：同一轮检查里后面还有
            # 「无上传 / 低速 / 条件删种 / 保种总量」等规则，它们拿到的若是删种前的旧列表，
            # 会把已经删掉的种子再删一遍（日志谎报「删除未成功」），更糟的是保种总量按旧值
            # 算偏大，会多删几颗本来能留的种子。作废缓存后每条规则都按当下真实列表判。
            self._scan_cache = None
            if req_error and left is None:
                # 请求报错、反查也失败：判断不了到底删没删。按「没删成」返回，
                # 下一轮规则再试一次（种子真没了也不会再命中，不会误删别的）。
                if attempt == 2:
                    return False, gone, list(targets)
                continue
            if left is None:
                # 删除请求本身没报错，但反查 qB 失败：不确定种子到底有没有真删掉。
                # 以前这里把「查不动」当成「已经不在了」，顺手把 seedmeta 映射删了；
                # 万一删除其实没生效，种子还在盘上却再没有归属，就成了永久「未识别」。
                # 现在映射先留着、只记一条 WARNING：多留一行废记录没有成本，丢归属不可逆。
                logger.warning(
                    "删除种子已发出请求，但反查 qB 失败（无法确认是否真删掉）；hash 映射先保留，请稍后到下载器确认"
                )
                return True, list(all_targets), []
            if not left:
                if req_error:
                    # 请求抛了异常（qB 返回 500、连接被重置、读超时）但反查确认种子已经不在了：
                    # 这次删除其实生效了。以前只看异常就直接 return False，调用方不写删种记录，
                    # 下一轮这颗已经不在列表里、任何规则都不再命中 —— 删种历史和日报里就永久少这几条。
                    logger.info(f"删除请求报错（{req_error[:80]}），但反查确认种子已不存在，按删除成功记账")
                gone.extend(targets)
                logger.info(
                    f"已删除 {len(targets)} 个种子及其下载文件"
                    + (f"（{', '.join(contents[:5])}{' 等' if len(contents) > 5 else ''}）" if contents else "")
                )
                # 种子没了，对应的 hash 映射也没用了，顺手清掉，别让 seedmeta 无限长大；
                # 按三种大小写形态一起删：只按原值精确匹配会漏掉大小写不同的那批，
                # 那些行留下来就成了永远对不上的废记录（还会被当成「qB 未收录」长期留驻）。
                try:
                    SeedMeta.delete().where(SeedMeta.hash.in_(hash_variants(all_targets))).execute()
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"清理种子 hash 映射失败: {e}")
                # 种子确认删掉了，但文件不一定跟着没了：qB 的 delete_files 是尽力而为。
                # 这里按删除前记下的 content_path 复查一遍，没删干净的当场补删。
                # 单独兜异常：补删失败不能把「种子已经删掉」这个结果改写掉。
                try:
                    self.cleanup_leftover_files(contents)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"删除后补删残留文件失败（请稍后用孤儿文件检测复查）: {e}")
                return True, gone, []

            logger.warning(f"删除后仍有 {len(left)} 个种子存在，重试一次: {left[:5]}")
            left_keys = {h.lower() for h in left}
            gone.extend(h for h in targets if h.lower() not in left_keys)
            targets = left

        logger.error(f"种子里仍有 {len(targets)} 个删不掉，请到下载器手动处理: {targets[:5]}")
        return False, gone, list(targets)

    def _content_paths(self, hashes: List[str]) -> List[str]:
        """删除前记下这些种子落盘的位置，方便事后在日志里核对文件有没有一起删掉。"""
        try:
            infos = self.qb.torrents_info(torrent_hashes=list(hashes))
        except Exception as e:
            logger.debug(f"删除前读取种子信息失败（忽略）: {e}")
            return []
        out = []
        for t in (infos or []):
            p = t.get("content_path") if isinstance(t, dict) else None
            if p:
                out.append(p)
        return out

    def _still_present(self, hashes: List[str]) -> Optional[List[str]]:
        """反查 qB，返回仍然存在的 hash；查询本身失败时返回 None（= 判断不了）。

        以前查询失败返回空列表，等于告诉调用方「这些种子都删干净了」，调用方据此清掉
        hash 映射 —— 判断不了和确认删干净必须分开，否则一次网络抖动就会让还在盘上的
        种子失去归属（既不计做种体积，也不会被自动删种）。
        """
        try:
            infos = self.qb.torrents_info(torrent_hashes=list(hashes))
            present = set()
            for t in (infos or []):
                h = t.get("hash") if isinstance(t, dict) else getattr(t, "hash", None)
                if h:
                    present.add(h.lower())
            return [h for h in hashes if h.lower() in present]
        except Exception as e:
            logger.debug(f"删除后反查种子失败（判断不了）: {e}")
            return None

    def reannounce(self, hashes: List[str]) -> bool:
        """
        删除前先重新汇报一次：让站点尽快记下这一轮的做种数据，
        避免刚做够时长/分享率就删、站点那边还没统计到。
        """
        if not hashes:
            return True
        try:
            self.qb.torrents_reannounce(torrent_hashes=list(hashes))
            return True
        except Exception as e:
            logger.warning(f"种子重新汇报失败（不影响删除）: {e}")
            return False

    # ------------------------------------------------ 孤儿文件（qB 里没条目、盘上还留着）

    # 这些文件名一律不当孤儿：qB 自己的临时文件（`xxx.mkv.!qB`）、系统说明文件。
    # 少了这一层，把 `.!qB` 当成孤儿删掉，正在下的那个种当场毁掉。
    # 「绝不是本程序下载产生」的文件系统/系统杂物：扫到就当没看见，不列、不删
    _ORPHAN_SKIP_NAMES = {".DS_Store", "desktop.ini", "Thumbs.db", "@eaDir", "lost+found"}

    @staticmethod
    def _norm_path(path) -> str:
        """统一成「无尾斜杠的绝对路径」，用来比对 qB 的 content_path 与磁盘条目。"""
        p = str(path or "").strip().replace("\\", "/")
        while p.endswith("/") and len(p) > 1:
            p = p[:-1]
        return p

    def _torrent_dicts(self) -> List[dict]:
        """这台下载器上的全部种子（原始 dict），读不到就抛异常让调用方判「查不全」。"""
        return [t for t in (self.qb.torrents_info() or []) if isinstance(t, dict)]

    def _save_roots(self, infos: Optional[List[dict]] = None) -> List[str]:
        """这台下载器实际落盘用到的目录：配置的保存路径 + 种子自报的 save_path。

        只用「配置里的保存路径 + 本程序在用的分类种子自报的目录」：别的应用（下载机、
        影音库）的目录不进来，避免把不相干的文件当孤儿删了。
        """
        infos = infos if infos is not None else self._torrent_dicts()
        roots: List[str] = []
        if self.default_save_path:
            roots.append(self.default_save_path)
        for t in infos:
            if str(t.get("category") or "") != self.category:
                continue
            sp = self._norm_path(t.get("save_path"))
            if sp:
                roots.append(sp)
        out: List[str] = []
        for r in roots:
            r = self._norm_path(r)
            if r and r not in out:
                out.append(r)
        # 长的在前：同一棵树下不会重复扫（下面按「是别的 root 的子目录就跳过」处理）
        out.sort(key=len, reverse=True)
        return out

    def _protected_dirs(self, infos: List[dict]) -> set:
        """扫描时跳过的目录：qB 各分类的保存目录、qB 自己的默认下载目录。

        分类目录（例如刷流目录下的 `ptbrush/` 子目录）本身不是任何种子的 content_path，
        不挡掉的话第一轮就会被当成孤儿整目录删掉。
        """
        out = set()
        try:
            for name, cat in (self.qb.torrents_categories() or {}).items():
                sp = self._norm_path((cat or {}).get("savePath"))
                if sp:
                    out.add(sp)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"读取 qB 分类目录失败（跳过分类目录的保护）: {e}")
        try:
            out.add(self._norm_path(self.qb.app_default_save_path()))
        except Exception:  # noqa: BLE001
            pass
        for t in infos:
            sp = self._norm_path(t.get("save_path"))
            if sp:
                out.add(sp)
        return {p for p in out if p}

    @staticmethod
    def _dir_size(path: str) -> int:
        total = 0
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        return total

    def _referenced(self, path: str, refs) -> bool:
        """这个路径是否还挂在某个种子上。

        双向都算：路径本身等于种子落盘点；路径**里面**还套着别的种子的落盘点
        （一部剧的合集目录里还有分集种子）；或者路径在某个种子目录里面。
        """
        key = self._norm_path(path)
        for ref in refs:
            if not ref:
                continue
            if key == ref:
                return True
            if ref.startswith(key + "/"):
                return True
            if key.startswith(ref + "/"):
                return True
        return False

    def orphan_files(self, min_age_seconds: int = 600, progress=None) -> dict:
        """扫这台下载器的保存目录，找出「qB 里已经没有条目、盘上还留着」的数据。

        返回 `{"alias","roots","items":[{path,name,size,is_dir,mtime,fresh,root}],
        "count","size","error","unreadable"}`。`error` 非空表示这一台**查不全**
        （种子列表读不到），调用方必须据此拒绝删除：查不全时扫出来的都不是孤儿。

        `fresh` 表示这条是刚刚（`min_age_seconds` 内）落盘的：加种后 qB 建目录、
        写 torrent 记录有两三秒的窗口，这期间它当然还没有对应条目，不能当孤儿删。

        `progress` 是可选回调 `(phase, done, total, name)`：界面要靠它显示进度条和
        「正在对比哪个文件」。统计体积要递归走目录树，一个 800 GiB 的刷流目录扫一遍
        要几秒到十几秒，没有进度就只能干等。
        """
        alias = getattr(self, "alias", "") or getattr(self, "qb_url", "") or ""

        def report(phase: str, done: int, total: int, name: str = "") -> None:
            if progress is None:
                return
            try:
                progress(phase, done, total, name)
            except Exception:  # noqa: BLE001
                # 进度回调只是给界面看的，它自己出问题不能影响扫描
                pass

        out = {
            "alias": alias, "roots": [], "items": [], "count": 0, "size": 0,
            "error": "", "unreadable": [],
        }
        report("读取下载器条目", 0, 1)
        try:
            infos = self._torrent_dicts()
        except Exception as e:  # noqa: BLE001
            out["error"] = f"读取下载器种子列表失败：{e}"
            return out
        report("读取下载器条目", 1, 1)

        refs = set()
        for t in infos:
            cp = self._norm_path(t.get("content_path"))
            if cp:
                refs.add(cp)
            sp = self._norm_path(t.get("save_path"))
            nm = str(t.get("name") or "").strip()
            if sp and nm:
                refs.add(sp + "/" + nm)
        protected = self._protected_dirs(infos)
        roots = self._save_roots(infos)
        # 别的 root 是当前 root 的子目录时不再单独扫
        roots = [
            r for r in roots
            if not any(r != o and r.startswith(o + "/") for o in roots)
        ]
        out["roots"] = roots
        if not roots:
            out["error"] = "这台下载器没有可扫描的保存目录（没设保存路径，qB 里也没有本程序的种子）"
            return out

        # 先把每个目录下的条目列出来（只读目录，不递归），这样进度条的总数一开始就是准的
        report("列出保存目录", 0, len(roots))
        pending = []  # [(root, name, full)]
        for root in roots:
            if not os.path.isdir(root):
                out["unreadable"].append({"root": root, "reason": "目录不存在或不是目录"})
                continue
            try:
                entries = sorted(os.listdir(root))
            except OSError as e:
                out["unreadable"].append({"root": root, "reason": str(e)[:160]})
                continue
            for name in entries:
                pending.append((root, name))
        total = len(pending)
        report("列出保存目录", len(roots), len(roots))

        now = time.time()
        for idx, (root, name) in enumerate(pending, start=1):
            if name.startswith(".") or name in self._ORPHAN_SKIP_NAMES:
                report("对比条目与文件", idx, total, name)
                continue
            if name.endswith(".!qB") or name.endswith(".parts"):
                # qB 的未完成临时文件：它的种子一定还在，不是孤儿
                report("对比条目与文件", idx, total, name)
                continue
            report("对比条目与文件", idx, total, name)
            full = os.path.join(root, name)
            full_key = self._norm_path(full)
            if full_key in protected:
                continue
            if self._referenced(full_key, refs):
                continue
            try:
                st = os.stat(full, follow_symlinks=False)
            except OSError:
                continue
            is_dir = os.path.isdir(full) and not os.path.islink(full)
            try:
                size = self._dir_size(full) if is_dir else int(st.st_size)
            except OSError:
                size = 0
            out["items"].append({
                "path": full_key,
                "name": name,
                "size": size,
                "is_dir": is_dir,
                "mtime": int(st.st_mtime),
                "fresh": (now - st.st_mtime) < min_age_seconds,
                "root": root,
            })
        out["items"].sort(key=lambda x: x["size"], reverse=True)
        out["count"] = len(out["items"])
        out["size"] = sum(int(x["size"] or 0) for x in out["items"])
        # 收尾这一下别有名字：界面会把空名字当成「还没开始」，得留着最后一个真实文件名
        report("对比条目与文件", total, total, pending[-1][1] if pending else "")
        return out

    @staticmethod
    def _remove_path(path: str) -> None:
        if os.path.islink(path) or os.path.isfile(path):
            os.remove(path)
        elif os.path.isdir(path):
            shutil.rmtree(path)
        else:
            raise FileNotFoundError(path)

    def delete_orphan_files(self, paths: List[str], min_age_seconds: int = 600) -> dict:
        """删指定的孤儿文件/目录，**删前按当下磁盘与 qB 列表重新确认一次**。

        前端拿到的列表可能是几十秒前的：这期间那颗种子可能刚加进 qB（目录已经有主），
        所以这里不认前端传的结论，只认「刚刚重新扫出来、且不是 fresh」的那批。
        返回 `{"deleted","freed","size","skipped","failed","error"}`。
        """
        scan = self.orphan_files(min_age_seconds=min_age_seconds)
        res = {"alias": scan.get("alias", ""), "deleted": 0, "freed": 0, "size": 0,
               "skipped": 0, "failed": [], "error": scan.get("error", ""), "details": []}
        if res["error"]:
            return res
        wanted = {self._norm_path(p) for p in (paths or []) if p}
        allowed = {it["path"]: it for it in scan["items"] if not it["fresh"]}
        for key, item in allowed.items():
            if key not in wanted:
                continue
            try:
                self._remove_path(key)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"删除孤儿数据失败: {item['name']}（{key}）: {e}")
                res["failed"].append({"path": key, "reason": str(e)[:160]})
                continue
            res["deleted"] += 1
            res["freed"] += 1
            res["size"] += int(item["size"] or 0)
            res["details"].append({"name": item["name"], "size": int(item["size"] or 0)})
            logger.info(
                f"已删除孤儿数据（qB 里没有对应条目）: {item['name']}，"
                f"{item['size'] / 1024 ** 3:.2f} GiB"
            )
        res["skipped"] = max(0, len(wanted) - len(allowed.keys() & wanted))
        return res

    def cleanup_leftover_files(self, contents: List[str]) -> int:
        """种子已经删掉、但文件还留在盘上时，把它们补删掉，返回补删的条数。

        qB 的 `delete_files=True` 是「尽力而为」：种子的文件正被别的进程占用（校验、
        硬链接正在写、影音库正在刮削）时，qB 会删掉条目却留下文件。条目没了、文件还在，
        文件就再也没人管——既不算任何种子、也不会被任何删种规则命中，只能永久占盘。
        这里在确认「种子确实不在了」之后按 content_path 复查一次，没删干净的补删。

        三条保险：只动本程序保存目录里的路径；其它种子还挂着的路径不动（合集目录、
        硬链接复用）；读不到剩余种子列表时**不删**（判断不了就宁可留着）。
        """
        paths = [self._norm_path(p) for p in (contents or []) if p]
        existing = [p for p in paths if p and os.path.exists(p)]
        if not existing:
            return 0
        try:
            infos = self._torrent_dicts()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"删除后复查残留文件：读不到种子列表，先不补删: {e}")
            return 0
        refs = set()
        for t in infos:
            cp = self._norm_path(t.get("content_path"))
            if cp:
                refs.add(cp)
            sp = self._norm_path(t.get("save_path"))
            nm = str(t.get("name") or "").strip()
            if sp and nm:
                refs.add(sp + "/" + nm)
        roots = self._save_roots(infos)
        removed = 0
        for p in existing:
            if not any(p == r or p.startswith(r + "/") for r in roots):
                logger.info(f"种子已删，残留文件不在本程序保存目录内，不动: {p}")
                continue
            if self._referenced(p, refs):
                logger.debug(f"种子已删，但这份数据还被别的种子引用，保留: {p}")
                continue
            try:
                self._remove_path(p)
                removed += 1
                logger.warning(f"种子已从下载器删除，但文件仍在盘上，已补删: {p}")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"补删残留文件失败（请手动处理）: {p}: {e}")
        return removed



        # self.qb.torrents_delete(delete_files=True, torrent_hashes=[torrent_hash])
    
   

    def get_torrent_files(self, hash: str) -> List[dict]:
        """
        检索单个种子的所有文件
        """
        files = self.qb.torrents_files(torrent_hash=hash)
        return files

    def set_no_download_files(self, hash: str, file_ids: List[int]) -> bool:
        """
        设置种子的某个文件不下载
        """
        self.qb.torrents_file_priority(hash, file_ids=file_ids, priority=0)
        return True
