"""版本更新提示。

打开软件时弹一次「这一版改了什么」，用户勾选「不再显示」后按版本号记住，
升级到下一个版本会重新弹一次。

为什么不直接读线上 changelog.html：
- 容器 / 便携版经常跑在内网或没外网的机器上，拉不到就永远弹不出来；
- 弹窗只需要几句话，读整个 HTML 还得解析，得不偿失。
所以内容写死在这里，发版时和 site/changelog.html 一起改。

「已读过哪个版本」写 data/ui_state.json，跟 ptbrush.db 同一个数据目录，
备份 / 迁移时一起带走，重装不丢。
"""

import json
from typing import Any, Dict, List, Optional

from loguru import logger
from paths import data_dir
from version import get_version

# ---------------------------------------------------------------- 更新内容
# kind: new 新增 / fix 修复 / opt 优化 / note 提示
# hot:  只在本机热更、还没打进正式安装包，界面上标一个「热更」小标签
CHANGELOG: List[Dict[str, Any]] = [
    {
        "version": "1.4.2",
        "date": "2026-12-14",
        "title": "广场入口换成 133132131.xyz，站点库首次启动自动同步",
        "lead": "1.4.1 把广场入口换成了 share.zta.cc.cd，但这个域名挂在 cc.cd 下，不少地区仍然打不开，广场照旧报连接失败。这一版把默认入口挪到同一套 Worker 的另一个域名 share.133132131.xyz（照样在 Cloudflare 上，同一份 D1 数据）。另外，新装的机器第一次启动时会自动同步一次站点库，不用等到周一凌晨才有站点图标和适配信息。",
        "items": [
            {
                "kind": "fix",
                "text": "广场默认接口从 share.zta.cc.cd 改为 share.133132131.xyz，还是同一个 Cloudflare Worker、同一份分享数据，之前分享出去的参数都在。",
            },
            {
                "kind": "new",
                "text": "站点库（pre-dessert-sites）第一次启动时自动更新一次：新装或换了数据目录的机器，启动约 1 分钟后就会同步图标与适配快照，之后恢复成每周一 04:10。",
            },
            {
                "kind": "note",
                "text": "旧地址 share.zta.cc.cd 与 api.zta.cc.cd 仍然可用；想指到自己的接口，照旧用环境变量 PTBRUSH_SHARE_API，优先级最高。",
            },
        ],
        "foot": "升级方式不变：Docker 拉 latest 重建容器，data 目录原样保留；Windows 与 Linux 覆盖升级，data 一起带走。广场打不开时先看提示里的地址能不能直接访问 https://share.133132131.xyz/api/share/sites。",
    },
    {
        "version": "1.4.1",
        "date": "2026-12-14",
        "title": "参数广场换了入口：不再依赖 workers.dev",
        "lead": "1.4.0 的广场默认走 Cloudflare 的 workers.dev 域名，这个域名在国内大量网络里被解析污染，表现是打开广场就报「连不上参数广场（ConnectionError）」，站点卡片后面全是「暂无」。这一版把默认入口换成自己的域名，解析和证书都由 Cloudflare 正常下发，跟刷流本体的网络环境无关。功能、数据、页面都没变。",
        "items": [
            {
                "kind": "fix",
                "text": "广场默认接口从 ptbrush-share.scyink.workers.dev 改为 share.zta.cc.cd，仍然指向同一个 Cloudflare Worker 与同一份 D1 数据，分享记录不会丢。装好即用，不用再手动配环境变量。",
            },
            {
                "kind": "note",
                "text": "仍支持用环境变量 PTBRUSH_SHARE_API 指到自建接口，优先级高于默认值；容器部署沿用原来的写法即可。",
            },
            {
                "kind": "note",
                "text": "广场连不上时，提示里会带上当前使用的接口地址（例如 https://share.zta.cc.cd），先确认这个地址能不能打开，再判断是不是本地网络的问题。",
            },
        ],
        "foot": "升级方式不变：Docker 拉 latest 重建容器，data 目录原样保留；Windows 与 Linux 覆盖升级，data 一起带走。升级后打开广场如果仍显示暂无数据，先点「刷新」；确认网络能打开 https://share.zta.cc.cd 即可。",
    },
    {
        "version": "1.4.0",
        "date": "2026-12-13",
        "title": "参数广场：调好的刷流参数，能分享了",
        "lead": "这一版加了一个公开的参数广场。刷流参数难调，每个人手里其实都有一套「自己觉得好用」的数，以前只能靠截图和口口相传。现在可以把自己的参数打包分享出去，别人看到差异、一键套用；不想分享也能只挑别人的用。上传的只有刷流参数本身，站点、Cookie、密钥、路径一概不上传。",
        "items": [
            {
                "kind": "new",
                "text": "按站点逛的广场（顶部导航）：第一页是 PT 站点列表，把站点库收录的站全部铺出来（196 个，按站名排序、本机已配置的排前面），同一个站的备用域名会合并成一条，点进某个站才看这个站被分享的参数卡片；不绑定站点的放在单独的「通用参数」里。站点库没配到本机的站也照样显示，图标直接取自站点库。",
            },
            {
                "kind": "new",
                "text": "卡片信息给全：名称、一句话说明、参数项数、被套用次数、分享时间，分享者 IP 默认打码成 1.2.3.x。站点页内可以按「最新 / 最热」排序、按名称或说明搜索，首页也能按站名或域名筛站。",
            },
            {
                "kind": "new",
                "text": "套用前先看差异：详情弹窗逐项列出「这套参数和你现在的配置差在哪」，确认后可以一键套用到当前配置（立即生效，调度和检查间隔一并重载），也可以只存进自定义位 1-3，以后在快速开始里随时切换。",
            },
            {
                "kind": "new",
                "text": "分享自己的参数：「分享哪套」按你自己的套餐命名列出——当前配置会标出匹配到哪一套，自定义位显示你起的名字，空位标「（空位）」并置灰；名称和一句话说明（24 / 60 字）会跟着所选套餐和站点自动填好，改一句就能发。公开发布时还能自己决定要不要公开完整 IP。",
            },
            {
                "kind": "new",
                "text": "只上传刷流参数：提交时按 38 项白名单逐项校验，站点列表、Cookie、API Key、下载器地址、保存目录、qB 分类名等一律剔除；值越界或字段不认识直接拒收，避免把坏参数塞到别人机器上。",
            },
            {
                "kind": "new",
                "text": "能撤回，也有节制：发布成功的机器会记下删除令牌，「我的分享」里随时可以撤掉；同一 IP 每天最多发 3 条。",
            },
            {
                "kind": "note",
                "text": "参数广场走公网接口（Cloudflare Worker + D1），连不上时只影响这一页并给出提示，不影响刷流本身；需要走代理的机器沿用系统设置里的全局代理。",
            },
        ],
        "foot": "升级方式不变：Docker 拉 latest 重建容器，data 目录原样保留；Windows 与 Linux 覆盖升级，data 一起带走。广场里的分享是公开内容，套用前建议先看清差异，尤其是排除 H&R 和站点体积配额两项——前者关掉会带来考核风险，后者设成 0 表示不限额。",
    },
    {
        "version": "1.3.7",
        "date": "2026-12-12",
        "title": "站点体积配额：给保种一个额度",
        "lead": "这一版加了一道「总量」闸门。以前的规则都在管「下哪个、下几个、什么时候删」，管不了「这个站总共允许多大」，保种场景一路保下去必然把盘吃满。现在可以给单个站点设一个体积上限，额度内不删，到量就不再往里加。",
        "items": [
            {
                "kind": "new",
                "text": "站点体积配额：在刷流配置的调度区填一个 GiB 数（0 表示不限制），加种前会算「该站已占用 + 这颗种子体积」，超过上限就跳过这一颗。占用按 qB 的站点标签统计，已完成和下载中一起算，走手工同步或自动打标签的种子都能算进去。",
            },
            {
                "kind": "new",
                "text": "配额被挡不是故障：本轮没加种时，诊断报告会写「站点体积配额已满（站点名），本轮没有加种」，并列出被挡的种子、体积和当时的占用，仪表盘的诊断卡也会多一行「站点配额」。",
            },
            {
                "kind": "fix",
                "text": "修掉一个会让整轮刷流中断的老问题：qB 返回 409（重复种子、保存路径异常等）时，异常会一路抛到最外层，整轮刷流直接失败；现在只当作「这一颗加不进去」，记一条日志后继续处理下一颗。",
            },
            {
                "kind": "opt",
                "text": "被配额挡下的候选不会标记成「已处理」，腾出空间后还能被重新挑中，不用手工干预。",
            },
        ],
    },
    {
        "version": "1.3.6",
        "date": "2026-12-12",
        "title": "删种、抓种、加种各加一道闸",
        "lead": "这一版把删种从「单条件单次判断」补成「组合条件 + 持续时间」，并给抓种和加种各加了两道闸：该停的时候能停住，不至于一次涌入把下载位和带宽一起压垮。全部默认关闭或保持原行为，不配置就等于没升级。",
        "items": [
            {
                "kind": "new",
                "text": "黑车规则：下载速度高、上传速度却极低的种子，两个条件同时连续满足 N 分钟就删。这类种子占满下行、占着下载位，上传接近 0，是刷流里最亏的形态，以前的「低速下载」完全识别不到。",
            },
            {
                "kind": "new",
                "text": "慢车规则：下载和上传双低，两个条件同时连续满足 N 分钟才删。比单看下载速度更准，抢手种在切换 peer 的瞬间速度抖一下不会被误删。",
            },
            {
                "kind": "new",
                "text": "添加超时：加入下载器超过 N 小时还没下完就删，不看状态和速度，专门兜住「速度不为 0 但永远下不完」「反复重连 tracker」的种子。",
            },
            {
                "kind": "new",
                "text": "保护标签 / 分类：qB 里带这些标签或属于这些分类的种子，不参与任何自动删种（含免费到期和促销失效），保种目录终于能安心放在同一个下载器里。",
            },
            {
                "kind": "new",
                "text": "删种时间窗：只在设定的时段执行条件类删种，比如 8-22，深夜不删。免费到期、促销失效两条止损规则不受约束，否则会白烧下载量。",
            },
            {
                "kind": "new",
                "text": "分享率口径可切换：除了「上传/下载」，新增「上传/种子体积」，更贴近站点保种考核的口径。",
            },
            {
                "kind": "new",
                "text": "最长休眠：上次成功抓种距今超过 N 分钟，本轮抓到的种子全部丢弃、只更新时间戳。断网或站点挂了几小时再恢复时，RSS 里堆着的全部新种会一次涌入，这条能直接拦住。",
            },
            {
                "kind": "new",
                "text": "每小时加种上限：最近一小时加到量就停手。并发位管的是「同时下几个」，管不了「一小时塞了多少」，站点风控看的正是后者。",
            },
            {
                "kind": "new",
                "text": "单站抓种周期：站点配置里可以给单个站填抓种间隔（分钟），0 表示跟随全局。对抓取敏感的站（M-Team 有流控、CHD 不支持并发）可以单独放慢。",
            },
            {
                "kind": "new",
                "text": "新种自动汇报：加种后的前 N 分钟每分钟 reannounce 一次，更快拿到刚发布那批下游。默认开启、持续 5 分钟，只作用于本轮新加的种子。",
            },
            {
                "kind": "new",
                "text": "下载器速度闸：qB 整体下行或上行达到阈值就本轮不加种。线已经跑满时再塞新种只会把带宽摊薄，盒子被限速时这条最有用。",
            },
            {
                "kind": "opt",
                "text": "仪表盘诊断补齐新状态：被速度闸或每小时上限拦下时显示「已用 / 上限」和恢复条件；抓种被最长休眠整轮丢弃时直接写出原因，不再只是「本轮 0 个」。",
            },
            {
                "kind": "opt",
                "text": "快速开始的三套内置套餐同步补齐新参数：通用刷流开黑车/慢车各 10 分钟、添加超时 48 小时、每小时最多 10 个；保种优先黑车放宽到 8/0.2 MiB/s 20 分钟、添加超时 72 小时、每小时 4 个；大硬盘盒子黑车慢车都收到 5 分钟、添加超时 24 小时、每小时 20 个。三套都开了「最长休眠」和「新种自动汇报」，应用前会逐项列出差异。",
            },
            {
                "kind": "note",
                "text": "以上全部默认关闭（自动汇报默认开启，与现有行为一致），不配置就没有任何行为变化；配置项集中在「刷流配置」页的删种条件、刷流调度、运行三张卡片里。",
            },
        ],
        "foot": "升级方式不变：Docker 拉 latest 重建容器，data 目录原样保留；Windows 与 Linux 覆盖升级，data 一起带走。想先试水，建议只开「保护标签」和「最长休眠」两条，观察一轮再逐步打开黑车、慢车和速度闸。",
    },
    {
        "version": "1.3.5",
        "date": "2026-12-12",
        "title": "手工种子能识别了，更新说明也能自己弹出来",
        "lead": "这一版把前几天在测试环境验证过的两件事正式发出来：qB 里手工加的种子不再被当成陌生人，打开软件也能一眼看到这一版改了什么。",
        "items": [
            {
                "kind": "new",
                "text": "站点配置新增「同步 qB 种子」：扫描 qB 分类里手工加进来的种子，从 .torrent 的 comment / tracker 反推站点与种子 ID，再用站内搜索 + 体积校验兜底，补齐促销、免费截止、H&R 和体积。补齐之后这些种子才会计入下载位、参与删种和统计——以前它们既不占下载位也不被统计，管理种子数和实际数量永远对不上。",
            },
            {
                "kind": "new",
                "text": "打开软件弹出「这一版改了什么」：每次升级只弹一次，底部可勾「不再显示更新提示」，勾过之后这个版本不再打扰，升到下一个版本会重新弹。弹窗里的「更新日志」按钮直接打开官网更新页，顶部版本号也能随时把这份说明调出来。",
            },
            {
                "kind": "opt",
                "text": "同步结果看得见：抽屉里先列出分类内总数、已认识、本次识别、待处理和耗时，逐条标出站点、种子 ID、识别来源、促销、体积、免费剩余与 H&R，确认无误再点「写入种子库」。识别不出来的会写明卡在哪一步，方便单独处理。",
            },
            {
                "kind": "note",
                "text": "三端版本统一 1.3.5：Docker latest、Windows 便携包、Linux 原生安装包的 /api/version 与包内 VERSION 一致，各处分发页面与包内说明同步更新。",
            },
        ],
        "foot": "Docker 用户拉 xinya585/ptbrush:latest 后重建容器（docker compose pull && docker compose up -d），data 目录原样保留；Windows 与 Linux 直接覆盖升级，data 一起带走。升级后第一次打开会弹这一页说明，不想每次看到，就在弹窗里勾「不再显示更新提示」，下个版本会重新提示。",
    },
    {
        "version": "1.3.4",
        "date": "2026-12-12",
        "title": "修好镜像里漏带的文件，顺带补上手工种子的识别",
        "lead": "1.3.3 的 Docker 镜像少带了几处已经改好的代码，最严重的一处会让程序读不到 qB 里的种子，表现成「只加种、不删种」。这一版补齐文件，采集和本机记录恢复正常。",
        "items": [
            {
                "kind": "fix",
                "text": "修复 qB 种子采集崩溃：本地库没有 hash 记录时旧逻辑会读一个不存在的字段，抛 AttributeError，日志每 15 秒一条报错，下载位判断、做种统计、删种规则全部失效。现在不再读它，采集恢复正常。",
            },
            {
                "kind": "fix",
                "text": "「今日下载（计费）」口径修正：之前按本机记录的免费量又减了一遍，会把真实计费减成 0，现在直接取站点增量。",
            },
            {
                "kind": "opt",
                "text": "站点账号与 qB 标签改为 5 分钟刷新一次，和刷流诊断节奏对齐，仪表盘数字不再明显滞后。",
            },
            {
                "kind": "opt",
                "text": "CookieCloud 卡片重排：「自动触发条件」与「检查间隔」并成一行，保存按钮移到右侧。",
            },
            {
                "kind": "note",
                "text": "三端版本统一 1.3.4：Docker latest、Windows 便携包、Linux 原生安装包的 /api/version 与包内 VERSION 一致，Windows 压缩包里的《使用说明》同步更新。",
            },
        ],
        "foot": "Docker 用户务必升级：1.3.3 镜像里的 qbittorrent.py 是旧版，库里只要出现没有 hash 记录的种子就会触发上面的崩溃。Windows 与 Linux 的 1.3.3 包是从完整源码构建的，本来已含这些修复，升到 1.3.4 只是版本号对齐。",
    },
]


# ---------------------------------------------------------------- 状态读写
_STATE_FILE = "ui_state.json"
_KEY = "whatsnew_seen"


def _state_path():
    return data_dir() / _STATE_FILE


def _load_state() -> Dict[str, Any]:
    try:
        with open(_state_path(), "r", encoding="utf-8") as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取界面状态失败（忽略）: {e}")
        return {}


def _save_state(state: Dict[str, Any]) -> None:
    path = _state_path()
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(state, fp, ensure_ascii=False, indent=2)
    tmp.replace(path)


def _entry_for(version: str) -> Optional[Dict[str, Any]]:
    for entry in CHANGELOG:
        if str(entry.get("version")) == version:
            return entry
    return None


def state() -> Dict[str, Any]:
    """给前端的弹窗数据：show 为 True 时才弹。"""
    current = get_version()
    seen = str(_load_state().get(_KEY) or "")
    entry = _entry_for(current)
    if not entry:
        # 版本号还没写进 CHANGELOG（比如自己改版本号试水），不弹，避免显示旧内容
        return {"version": current, "show": False, "seen": seen, "items": []}
    payload = dict(entry)
    payload["show"] = seen != current
    payload["seen"] = seen
    payload["current"] = current
    return payload


def dismiss(version: str = "") -> Dict[str, Any]:
    """记住「这个版本不再弹」。"""
    target = (version or get_version()).strip()
    state_data = _load_state()
    state_data[_KEY] = target
    try:
        _save_state(state_data)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"保存更新提示状态失败: {e}")
        return {"ok": False, "error": str(e)}
    return {"ok": True, "seen": target}