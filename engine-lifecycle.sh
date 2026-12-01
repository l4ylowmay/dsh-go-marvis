#!/bin/sh
# engine-lifecycle.sh —— 让一个后台服务和 dsh 引擎同生共死
#
# 解决的问题：手机上没有一个靠谱的 init（没有 systemd，cron 也不一定在），
# 而 proot 里的进程会随着引擎退出而消失。你希望本地服务（反代、小 API、
# 代理……）在 dsh 起来时自动可用、dsh 不在时也不要空转耗电。
#
# 做法只有两步：
#   1. 在 dsh 的启动入口前面插一层 wrapper：引擎启动时顺手把「守护」拉起来；
#   2. 守护每隔 INTERVAL 秒确认引擎还活着：活着就确保服务在跑、挂了就拉起；
#      引擎消失连续几次（默认 4 次，约 1 分钟）就停掉服务并自己退出。
#
# 所有改动都可撤销：install 会先把原入口备份成 <path>.dshgw-orig，
# uninstall 逐字节还原。
#
# 用法：
#   sh engine-lifecycle.sh install \
#       --start 'sh /path/to/run.sh start' \
#       --stop  'sh /path/to/run.sh stop' \
#       --match 'serve.py' \
#       [--shim /usr/local/bin/dsh] [--interval 15] [--fails 3]
#
#   sh engine-lifecycle.sh status
#   sh engine-lifecycle.sh uninstall
#   sh engine-lifecycle.sh supervisor     # 内部用：前台跑守护循环

set -u

CONF_DIR="${DSHGW_CONF_DIR:-$HOME/.dsh-go-gateway}"
CONF="$CONF_DIR/lifecycle.conf"
SUP_PID="$CONF_DIR/supervisor.pid"
SUP_LOG="$CONF_DIR/supervisor.log"

log() {
  printf '%s %s\n' "$(date '+%F %T')" "$*" >> "$SUP_LOG" 2>/dev/null || \
    printf '%s %s\n' "$(date '+%F %T')" "$*" >&2
}

# ---------------------------------------------------------------- 守护循环

engine_alive() {
  # 扫 /proc 找引擎，不信 pid 文件（会丢、会被复用）
  for d in /proc/[0-9]*; do
    [ -r "$d/cmdline" ] || continue
    if tr '\0' ' ' < "$d/cmdline" 2>/dev/null | grep -q "dsh/lib/bin.js web"; then
      return 0
    fi
  done
  return 1
}

service_alive() {
  [ -n "${SERVICE_MATCH:-}" ] || return 1
  for d in /proc/[0-9]*; do
    [ -r "$d/cmdline" ] || continue
    if tr '\0' ' ' < "$d/cmdline" 2>/dev/null | grep -q "$SERVICE_MATCH"; then
      return 0
    fi
  done
  return 1
}

run_supervisor() {
  # shellcheck disable=SC1090
  [ -f "$CONF" ] || { echo "缺少 $CONF，先 install" >&2; exit 1; }
  . "$CONF"

  mkdir -p "$CONF_DIR" 2>/dev/null
  echo $$ > "$SUP_PID"
  trap 'log "守护收到信号，退出"; rm -f "$SUP_PID"; exit 0' INT TERM

  DEAD=0
  FAILS=0
  log "守护启动 pid=$$ 间隔=${INTERVAL}s"

  while :; do
    if ! engine_alive; then
      DEAD=$((DEAD + 1))
      log "引擎不在（第 ${DEAD} 次）"
      if [ "$DEAD" -ge 4 ]; then
        log "引擎已退出 → 停止服务并退出守护"
        sh -c "$SERVICE_STOP" >> "$SUP_LOG" 2>&1
        rm -f "$SUP_PID"
        exit 0
      fi
      sleep "$INTERVAL"
      continue
    fi
    DEAD=0

    if service_alive; then
      FAILS=0
    else
      FAILS=$((FAILS + 1))
      log "服务未运行（第 ${FAILS}/${FAILS_LIMIT} 次）→ 拉起"
      sh -c "$SERVICE_START" >> "$SUP_LOG" 2>&1
      if [ "$FAILS" -ge "$FAILS_LIMIT" ]; then
        log "连续 ${FAILS} 次拉起失败，稍后再试"
        FAILS=0
      fi
    fi
    sleep "$INTERVAL"
  done
}

supervisor_running() {
  for d in /proc/[0-9]*; do
    [ -r "$d/cmdline" ] || continue
    if tr '\0' ' ' < "$d/cmdline" 2>/dev/null | grep -q "engine-lifecycle.sh supervisor"; then
      echo "${d#/proc/}"
      return 0
    fi
  done
  return 1
}

start_supervisor() {
  if PID=$(supervisor_running); then
    echo "守护已在运行 pid=$PID"
    return 0
  fi
  [ -f "$CONF" ] || { echo "缺少 $CONF，先 install" >&2; return 1; }
  mkdir -p "$CONF_DIR" 2>/dev/null
  SELF=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")
  setsid nohup sh "$SELF" supervisor >> "$SUP_LOG" 2>&1 &
  sleep 1
  if PID=$(supervisor_running); then
    echo "守护已启动 pid=$PID"
  else
    echo "守护启动失败，见 $SUP_LOG" >&2
    return 1
  fi
}

stop_supervisor() {
  if PID=$(supervisor_running); then
    kill "$PID" 2>/dev/null
    i=0
    while [ $i -lt 10 ] && kill -0 "$PID" 2>/dev/null; do i=$((i+1)); sleep 0.5; done
    kill -9 "$PID" 2>/dev/null
    rm -f "$SUP_PID"
    echo "守护已停止"
  else
    echo "守护未在运行"
  fi
}

# ---------------------------------------------------------------- install

cmd_install() {
  START=""; STOP=""; MATCH=""; SHIM="/usr/local/bin/dsh"; INTERVAL=15; FAILS=3

  while [ $# -gt 0 ]; do
    case "$1" in
      --start)    START=$2; shift 2 ;;
      --stop)     STOP=$2; shift 2 ;;
      --match)    MATCH=$2; shift 2 ;;
      --shim)     SHIM=$2; shift 2 ;;
      --interval) INTERVAL=$2; shift 2 ;;
      --fails)    FAILS=$2; shift 2 ;;
      *) echo "未知参数 $1" >&2; return 2 ;;
    esac
  done

  [ -n "$START" ] || { echo "必须给 --start" >&2; return 2; }
  [ -n "$STOP" ]  || { echo "必须给 --stop" >&2;  return 2; }
  [ -n "$MATCH" ] || { echo "必须给 --match（用来判断服务是否在跑的命令行特征）" >&2; return 2; }
  [ -f "$SHIM" ]  || { echo "找不到 dsh 入口：$SHIM" >&2; return 2; }

  mkdir -p "$CONF_DIR" || { echo "建不了 $CONF_DIR" >&2; return 1; }
  SELF=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")

  cat > "$CONF" <<EOF
# engine-lifecycle.sh 生成于 $(date '+%F %T')
# 改完执行 sh engine-lifecycle.sh restart
SERVICE_START='$START'
SERVICE_STOP='$STOP'
SERVICE_MATCH='$MATCH'
INTERVAL=$INTERVAL
FAILS_LIMIT=$FAILS
SELF='$SELF'
EOF
  chmod 600 "$CONF"

  # 备份原入口
  if [ ! -f "$SHIM.dshgw-orig" ]; then
    cp -p "$SHIM" "$SHIM.dshgw-orig" || { echo "备份 $SHIM 失败" >&2; return 1; }
    echo "已备份原入口 → $SHIM.dshgw-orig"
  fi

  # 写 wrapper：命中 web 子命令时先拉起守护，再 exec 原始入口
  cat > "$SHIM" <<EOF
#!/bin/sh
# engine-lifecycle.sh wrapper —— 原入口在 $SHIM.dshgw-orig
# 卸载：sh engine-lifecycle.sh uninstall
if [ "\${1:-}" = "web" ]; then
  [ -f "$CONF" ] && ( setsid sh '$SELF' start >> '$SUP_LOG' 2>&1 & ) >/dev/null 2>&1
fi
exec '$SHIM.dshgw-orig' "\$@"
EOF
  chmod 755 "$SHIM"

  echo "已安装：引擎启动时会拉起守护"
  echo "  配置 : $CONF"
  echo "  入口 : $SHIM（原文件 $SHIM.dshgw-orig）"
  start_supervisor
}

cmd_uninstall() {
  for shim in /usr/local/bin/dsh /usr/bin/dsh; do
    if [ -f "$shim.dshgw-orig" ]; then
      cp -p "$shim.dshgw-orig" "$shim"
      rm -f "$shim.dshgw-orig"
      echo "已还原 $shim"
    fi
  done
  stop_supervisor
  echo "（配置与日志保留在 $CONF_DIR，需要可自行删除）"
}

cmd_status() {
  if PID=$(supervisor_running); then
    echo "守护：运行中 pid=$PID"
  else
    echo "守护：未运行"
  fi
  if [ -f "$CONF" ]; then
    # shellcheck disable=SC1090
    . "$CONF"
    echo "服务特征：$SERVICE_MATCH"
    echo "启动命令：$SERVICE_START"
    echo "停止命令：$SERVICE_STOP"
  else
    echo "配置：$CONF 不存在"
  fi
  if engine_alive_now=$(engine_alive && echo yes || echo no); [ "$engine_alive_now" = yes ]; then
    echo "引擎：在运行"
  else
    echo "引擎：未发现"
  fi
  [ -f "$SUP_LOG" ] && { echo "--- 最近日志 ---"; tail -5 "$SUP_LOG"; }
}

case "${1:-}" in
  install)    shift; cmd_install "$@" ;;
  uninstall)  cmd_uninstall ;;
  status)     cmd_status ;;
  start)      start_supervisor ;;
  stop)       stop_supervisor ;;
  restart)    stop_supervisor; start_supervisor ;;
  supervisor) run_supervisor ;;
  *)
    sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
