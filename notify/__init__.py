"""PTBrush 消息通知的对外入口。

调度侧只需要 `from notify import notify_event`，不关心下面用的是哪家渠道：
- 渠道实现：notify/channels.py（每个平台一个 sender，纯 HTTP）
- 队列、合并窗口、限流、静默时段、发送历史：notify/core.py
"""

from notify.core import (  # noqa: F401
    NotifyMessage,
    clear_history,
    history,
    notify_event,
    send_sample,
    send_test,
    status,
)

__all__ = [
    "NotifyMessage",
    "clear_history",
    "history",
    "notify_event",
    "send_sample",
    "send_test",
    "status",
]
