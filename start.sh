#!/bin/bash
# 一键启动：调试浏览器（CDP）+ 工单监控
# 用法: bash start.sh | bash start.sh -at | bash start.sh -at all
#       bash start.sh --diagnose   只读完整诊断（不启动监控、不干预活跃实例/浏览器）
set -u
cd "$(dirname "$0")" || exit 1
# 已部署的项目优先用自身 venv，避免裸 bash start.sh 落到缺 websocket 的系统 Python。
if [ -x "$PWD/.venv/bin/python3" ]; then
    export PATH="$PWD/.venv/bin:$PATH"
fi

AT_MODE=""
CLI_AT=0
WATCH_ARGS=()
DIAGNOSE=0
PREV=""
for arg in "$@"; do
    case "$arg" in
        --diagnose) DIAGNOSE=1 ;;
        -at) AT_MODE="human"; CLI_AT=1; PREV="-at" ;;
        all)
            if [ "${PREV:-}" = "-at" ]; then
                AT_MODE="all"; CLI_AT=1
            else
                printf '[错误] 孤立参数 all；用法：-at all\n'; exit 2
            fi
            PREV="" ;;
        -h|--help)
            printf '%s\n' '用法：bash start.sh          提醒模式取本机配置/env/默认' \
                '      bash start.sh -at      CLI 覆盖为仅人工工单：机器人 @ + 电话加急' \
                '      bash start.sh -at all  @本人的所有工单（含告警）：机器人 @ + 电话加急' \
                '      bash start.sh --diagnose  只读完整诊断，不启动监控、不干预活跃实例' \
                '需要 Glata 授权时另开临时窗口；确认并复查工单后自动关闭授权窗口，保留监控浏览器。'
            exit 0 ;;
        *) printf '[错误] 不支持的参数：%s；用 bash start.sh --help 查看用法\n' "$arg"; exit 2 ;;
    esac
done

# 未显式 -at 时，提醒模式由中央 getter 解析 env > JSON > 默认；getter 失败非零退出。
if [ "${CLI_AT}" = "0" ]; then
    AT_MODE=$(python3 -c 'import project_config as c; print(c.get_notify_mode())') || exit $?
else
    WATCH_ARGS=(--notify-mode "${AT_MODE}")
fi

# 只读诊断：已有 monitor/活跃 AI 也不短路、不中断；不启动监控、不切换浏览器模式。
if [ "${DIAGNOSE}" = "1" ]; then
    exec python3 startup_diag.py --diagnose ${WATCH_ARGS[@]+"${WATCH_ARGS[@]}"}
fi

# 提醒模式先检查本机配置；错误时不拉浏览器、不起监控。退出码透传，不统一吞成 4。
if [ "${AT_MODE}" != "off" ]; then
    python3 ticket_notify.py --check || exit $?
fi

PID_FILE=".watch.pid"
mkdir -p logs

# 0. 配置只存在本机忽略文件；统一校验避免缺配置静默空转。退出码透传。
python3 project_config.py --check --quiet || exit $?
# 后台标记由中央 getter 统一解析 env > JSON > 默认，shell 不再维护第二份默认。
BG_MODE=$(python3 -c 'import project_config as c; print("1" if c.get_background_mode() else "0")')

# 1. 已经在跑就不重复启；PID 必须确实属于本监控，不能只检查进程存活。
if [ -f "$PID_FILE" ] && ps -p "$(cat "$PID_FILE")" >/dev/null 2>&1; then
    CMD="$(ps -p "$(cat "$PID_FILE")" -o command= 2>/dev/null || true)"
    case "${CMD}" in
        *watch_and_run.py*) ;;
        *) CMD="" ;;
    esac
    if [ -n "${CMD}" ]; then
    RUNNING_MODE="off"
    case "${CMD}" in
        *--notify-mode\ all*|*-at\ all*) RUNNING_MODE="all" ;;
        *--notify-mode\ human*|*-at*) RUNNING_MODE="human" ;;
    esac
    if [ "${RUNNING_MODE}" != "${AT_MODE}" ]; then
        printf '[错误] 监控已在运行，当前提醒模式=%s，本次要求=%s；参数未生效。先 bash stop.sh，再按新参数启动。\n' "${RUNNING_MODE}" "${AT_MODE}"
        exit 2
    fi
    # 活跃实例不抢占浏览器，但不能把「进程存在」当作「网页已授权」。
    python3 startup_diag.py --check-running-web || exit $?
    echo "监控已在运行 (pid $(cat "$PID_FILE"))，提醒模式=${RUNNING_MODE}，无需重复启动。"
    exit 0
    fi
fi

# 2. 预检在同一专用 profile 中重新打开本人近期卡片的详情；若飞书要求 Authorize，
#    交互终端打开可见授权窗口。本人完成后保留同一 Chrome 进程，复查同一目标，失败不启动监控。
python3 startup_diag.py --preflight --auth-on-failure --recover-on-login ${WATCH_ARGS[@]+"${WATCH_ARGS[@]}"} || exit $?

# 3. 预检后的浏览器只检查在线，不允许换成一个未经授权复检的新进程。
python3 cdp_client.py --require-browser || exit $?

# 4. 监控主流程；轮询间隔 / workers / 超时 / 提醒模式由中央配置 JSON/env/默认解析，CLI 显式参数优先。
nohup python3 watch_and_run.py ${WATCH_ARGS[@]+"${WATCH_ARGS[@]}"} >> "logs/console-$(date +%F).log" 2>&1 &
echo $! > "$PID_FILE"
sleep 1
if ps -p "$(cat "$PID_FILE")" >/dev/null 2>&1; then
    echo "监控已启动 (pid $(cat "$PID_FILE"))"
    echo "  日志: logs/watch-$(date +%F).log"
    echo "  工单增强提示: ${AT_MODE}（off=关闭，human=仅人工，all=含告警）"
    echo "  停止: bash stop.sh"
    echo ""
    if [ "${BG_MODE}" = "1" ]; then
        echo "  （后台模式，不进入控制台）"
        exit 0
    fi
    # 5. 前台实时控制台：只打关键事件，Ctrl+C 只退出控制台，监控继续
    exec python3 console.py
else
    echo "[错误] 监控启动失败，查看 logs/console-$(date +%F).log"
    rm -f "$PID_FILE"
    exit 1
fi
