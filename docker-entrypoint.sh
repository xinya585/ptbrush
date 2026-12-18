#! /bin/bash
# 容器启动脚本：
# 1) 按 PUID / PGID 调整运行身份；改不动也不许让容器退出（旧版 set -e + usermod 失败会直接
#    杀掉 entrypoint，表现为容器反复重启、日志只有一行 "usermod: user app is currently used"）。
# 2) 把 data 与 /app 的属主对齐到 PUID:PGID。
# 3) 用 exec 交棒，信号能直达 python 进程。
set -e

if [ "$1" = 'start' ]; then
    USER=app
    : "${PUID:=0}"
    : "${PGID:=0}"

    cur_uid="$(id -u "$USER" 2>/dev/null || echo '')"
    cur_gid="$(id -g "$USER" 2>/dev/null || echo '')"

    if [ "$cur_uid" != "$PUID" ]; then
        if ! usermod -o -u "$PUID" "$USER" >/dev/null 2>&1; then
            echo "[entrypoint] app 用户的 UID 改成 $PUID 没成功，改用数字 UID:GID 直接切换运行身份"
        fi
    fi
    if [ "$cur_gid" != "$PGID" ]; then
        groupmod -o -g "$PGID" "$USER" >/dev/null 2>&1 || :
        usermod -g "$PGID" "$USER" >/dev/null 2>&1 || :
    fi

    mkdir -p /app/data
    chown -R "$PUID:$PGID" /app/data 2>/dev/null || :
    chown -R "$PUID:$PGID" /app 2>/dev/null || :

    echo "Starting..."
    cd /app
    exec gosu "$PUID:$PGID" python main.py
fi

exec "$@"
