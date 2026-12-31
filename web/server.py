#!/usr/bin/env python
# -*- encoding: utf-8 -*-
'''
@File    :   server.py
@Time    :   2025/03/07 17:05:28
@Version :   1.0
'''

# here put the import lib

from web import create_app
import threading
import time

from loguru import logger

# 端口刚被释放前会有旧进程还在退出的窗口（容器重建时尤其常见），
# 这里最多等这么久，每 2 秒试一次。
PORT_RETRY_SECONDS = 60
PORT_RETRY_INTERVAL = 2


def run_web_server(host='0.0.0.0', port=8000, debug=False):
    """在单独的线程中运行 web 服务器。

    端口被占用时不再静默退出：以前这个守护线程死掉、主进程照常跑定时任务，
    表现是容器 Up 但页面打不开。现在按间隔重试，等旧进程让出端口后接管；
    超过时限才放弃并写明确错误。

    注意异常类型：`app.run` → `werkzeug.run_simple` 里的 `make_server` 是裸调用，
    端口占用抛的是 **OSError**（Linux `[Errno 98] Address already in use`、
    Windows `[WinError 10048]`），不是 SystemExit。以前只 catch SystemExit，
    等于这段重试在真实场景下从来没生效过：线程直接带着 traceback 死掉。
    """
    app = create_app()
    deadline = time.monotonic() + PORT_RETRY_SECONDS
    attempt = 0

    while True:
        attempt += 1
        try:
            # threaded=True 明确写出来：孤儿文件检测这类要边跑边查进度的功能，
            # 靠的就是「一个请求在后台跑、另一个请求随时能进来拿进度」。
            # Flask 默认也是 True，但这里不赌默认值。
            app.run(host=host, port=port, debug=debug, use_reloader=False, threaded=True)
            return
        except SystemExit as e:
            if e.code in (0, None):
                return
            # 实测（Werkzeug 3.x）：`server_bind` 抛 OSError 时 Werkzeug 自己抓掉、
            # 往进程 stderr 打一行原因，然后 `sys.exit(1)`。所以「端口被占用」在这里
            # 表现为退出码 1，原因只在 stderr（写日志文件看不到），日志必须自己说清。
            reason = f"Werkzeug 端口绑定失败后以退出码 {e.code} 退出（端口被占用或权限不足，原因见进程 stderr）"
        except OSError as e:
            # 兜底：别的 Werkzeug 版本 / 走已有 fd 的路径可能让 OSError 直接冒泡
            errno = getattr(e, "errno", None)
            if errno not in (98, 10048):
                # 权限不足（<1024 端口非 root）、地址不可用等：重试也没用，直接说明
                logger.error(f"Web 端口 {port} 启动失败：{e}")
                return
            reason = str(e) or "Address already in use"

        if time.monotonic() >= deadline:
            logger.error(
                f"Web 端口 {port} 等待 {PORT_RETRY_SECONDS} 秒仍被占用，放弃启动"
                f"（共尝试 {attempt} 次，最后一次：{reason}）。请检查是否有另一个实例占用该端口。"
            )
            return
        logger.warning(
            f"Web 端口 {port} 被占用（{reason}），{PORT_RETRY_INTERVAL} 秒后重试"
            f"（第 {attempt} 次，最多等 {PORT_RETRY_SECONDS} 秒）"
        )
        time.sleep(PORT_RETRY_INTERVAL)


def start_web_server_thread(host='0.0.0.0', port=8000):
    """在后台线程中启动 web 服务器"""
    web_thread = threading.Thread(
        target=run_web_server,
        args=(host, port, False),
        daemon=True
    )
    web_thread.start()
    return web_thread
