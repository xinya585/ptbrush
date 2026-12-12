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