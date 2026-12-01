#!/bin/sh
# bootstrap.sh —— 在新设备上一键复刻整套环境
#
# 场景：你在新设备上装好了 dsh-go 和你的 OpenAI 兼容网关，想让 Agent 复用。
# 这套东西分三层，本脚本按顺序把它们装好：
#
#   1) 网关本体（一个本地服务，暴露 OpenAI 兼容的 /v1 接口）
#   2) 接进 dsh-go 的模型面板（用 dshgw.py 写 patch 层）
#   3) 随引擎自启自停（用 engine-lifecycle.sh 绑到 dsh web）
#
# 有两样东西**每台设备都不同，必须从新设备现场取**，不能从旧设备拷贝：
#
#   · 设备标识（若网关需要）—— 跟着设备走，用旧设备的值可能被上游拒绝。
#                              用 --fingerprint / --fingerprint-cmd 现场提供。
#   · 账号登录态            —— 要你在新设备的浏览器里授权一次（脚本打印链接）。
#
# 也就是说：拷贝的只是「代码和接线」，设备标识和登录在新机现场生成。
#
# 用法（在 proot / Termux 的 sh 里）：
#
#   sh bootstrap.sh --proxy-dir /path/to/your-gateway
#
# 前提：
#   - 新机已装 dsh-go（提供 /usr/local/bin/dsh）
#   - 你的网关本体已就位（config.json / run.sh）
#   - Python 3.8+、curl
#
# 详见 README.md「换设备迁移」一节。

set -u

HERE=$(cd "$(dirname "$0")" && pwd)
PROXY_DIR=""
DSH_HOME="${DSH_HOME:-$HOME/.dsh}"
SKIP_BOOTSTRAP=0
QUIET=0

while [ $# -gt 0 ]; do
  case "$1" in
    --proxy-dir)  PROXY_DIR=$2; shift 2 ;;
    --dsh-home)   DSH_HOME=$2; shift 2 ;;
    --fingerprint)     FINGERPRINT=$2; shift 2 ;;
    --fingerprint-cmd) FINGERPRINT_CMD=$2; shift 2 ;;
    --config-key)      CFG_KEY=$2; shift 2 ;;
    --skip-account) SKIP_BOOTSTRAP=1; shift ;;   # 只接线，不重新加号
    --quiet)      QUIET=1; shift ;;
    -h|--help)    sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

say() { [ "$QUIET" = 1 ] || echo "$@"; }
fail() { echo "bootstrap: $*" >&2; exit 1; }

# ---------------------------------------------------------------- 前置检查

[ -n "$PROXY_DIR" ] || fail "必须给 --proxy-dir（指向反代本体目录）"
[ -d "$PROXY_DIR" ] || fail "找不到反代目录：$PROXY_DIR"
[ -f "$PROXY_DIR/run.sh" ] || fail "$PROXY_DIR 里没有 run.sh，这不像反代本体"

command -v python3 >/dev/null 2>&1 || fail "需要 python3"
command -v curl >/dev/null 2>&1 || fail "需要 curl（apt-get install -y curl）"

# 反代只监听 127.0.0.1，端口从它的 config.json 读
PORT=$(python3 -c "import json;print(json.load(open('$PROXY_DIR/config.json')).get('port',8088))" 2>/dev/null || echo 8088)
BASE="http://127.0.0.1:$PORT"

say "==> 前置检查通过"
say "    反代目录: $PROXY_DIR"
say "    端口    : $PORT"
say "    DSH_HOME: $DSH_HOME"

# ---------------------------------------------------------------- 设备标识

# 有些本地网关要求一个「本机设备标识」：它跟设备绑定，换机器必须重新取，
# 从旧设备拷过去会被上游当异常请求拒掉。
#
# 这个标识从哪儿来**因服务而异**，所以这里不写死任何具体 App。三种给法：
#
#   --fingerprint '值'          直接给
#   --fingerprint-cmd '命令'    给一条能打印出该值的命令
#   都不给                      沿用 config.json 里已有的值；没有则交互询问
#
# 写到 config.json 的哪个键用 --config-key 指定。
CFG_KEY="${CFG_KEY:-device_id}"
FP=""

if [ -n "${FINGERPRINT:-}" ]; then
  FP="$FINGERPRINT"
elif [ -n "${FINGERPRINT_CMD:-}" ]; then
  say "==> 执行设备标识命令"
  FP=$(sh -c "$FINGERPRINT_CMD" 2>/dev/null | tr -d ' \r\n' | head -1)
  [ -n "$FP" ] || echo "  警告：命令没有输出任何东西"
fi

if [ -z "$FP" ]; then
  OLD=$(python3 - "$PROXY_DIR/config.json" "$CFG_KEY" <<'FPEOF'
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    d = {}
print(d.get(sys.argv[2]) or "")
FPEOF
)
  if [ -n "$OLD" ]; then
    echo "  未指定新标识，沿用 config.json 里现有的 $CFG_KEY"
    echo "  !! 如果这不是本机的值，请求可能被上游拒绝"
  else
    printf '  请输入本机设备标识（回车跳过）：'
    read -r FP 2>/dev/null || FP=""
    FP=$(echo "$FP" | tr -d ' \r\n')
  fi
fi

if [ -n "$FP" ]; then
  python3 - "$PROXY_DIR/config.json" "$CFG_KEY" "$FP" <<'FPEOF'
import json, sys
path, key, val = sys.argv[1], sys.argv[2], sys.argv[3]
d = json.load(open(path, encoding="utf-8"))
d[key] = val
json.dump(d, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("  已写入 %s" % key)
FPEOF
else
  echo "  跳过设备标识（网关若不需要它，保持为空即可）"
fi

# ---------------------------------------------------------------- 启动反代

say "==> 启动反代"
( cd "$PROXY_DIR" && sh run.sh start ) || fail "反代启动失败，看 $PROXY_DIR/logs/serve.log"

# 等健康
i=0
while [ $i -lt 30 ]; do
  curl -s -m 2 "$BASE/health" 2>/dev/null | grep -q '"ok"' && break
  i=$((i+1)); sleep 1
done
curl -s -m 2 "$BASE/health" 2>/dev/null | grep -q '"ok"' || fail "反代健康检查失败"

# ---------------------------------------------------------------- 加号

if [ "$SKIP_BOOTSTRAP" = 1 ]; then
  say "==> 跳过加号（--skip-account）"
else
  say "==> 加号（登录网关账号）"
  echo
  echo "  这一步需要你在浏览器里授权一次。执行下面这条命令，"
  echo "  它会打印一个链接，用浏览器打开、登录授权，然后复制落地页的整段内容："
  echo
  echo "      cd $PROXY_DIR && python3 tools/admin.py login start --type QC"
  echo
  echo "  授权后把落地页内容贴回来："
  echo
  echo "      python3 tools/admin.py login exchange --text '<刚复制的内容>'"
  echo
  echo "  成功后账号 id=1 入库。弄好后按回车继续接线；直接回车也可以先接好线，"
  echo "  因为模型面板不依赖账号，只是发消息时才需要号。"
  printf '  （按回车继续）'
  read -r _ 2>/dev/null || true
  echo
fi

# ---------------------------------------------------------------- 接线

say "==> 接进 dsh-go 模型面板"
# 生成一把接入 key：dsh-go 用它向反代请求，反代库里也登记同一把。
# 前缀 mkx_ 只是标记「接线专用」，反代认的是库里的 sha256。
KEY=$(python3 -c 'import secrets;print("mkx_"+secrets.token_hex(24))')
# 把 key 真真切切记进反代的库，否则 dsh-go 拿它请求会 401
python3 - "$PROXY_DIR" "$KEY" <<'PY'
import sys, os, sqlite3, hashlib, time
root, key = sys.argv[1], sys.argv[2]
db = os.path.join(root, "data", "gateway.db")
if not os.path.exists(db):
    print("  警告: 库还没有初始化，跳过写 key"); raise SystemExit(0)
c = sqlite3.connect(db)
h = hashlib.sha256(key.encode()).hexdigest()
try:
    c.execute("INSERT OR IGNORE INTO client_keys"
              "(key,note,enabled,created_at,kind,plain,prefix,last_used_at,uses) "
              "VALUES(?,?,?,?,?,?,?,?,?)",
              (h, "bootstrap 自动发放", 1, time.time(), "wire", key,
               key[:10], 0.0, 0))
    c.commit()
    print("  已登记接入 key:", key[:10] + "…")
except Exception as e:
    print("  警告: 写 key 失败:", e)
PY

MODEL_ARGS=""
# 从反代的 models.json 取全部模型名
for m in $(python3 - "$PROXY_DIR" <<'PY'
import json, sys
d = json.load(open(sys.argv[1] + "/models.json", encoding="utf-8"))
for a in d.get("aliases", []):
    print(a.get("name", ""))
PY
); do
  MODEL_ARGS="$MODEL_ARGS --model $m"
done
[ -n "$MODEL_ARGS" ] || MODEL_ARGS="--model deepseek-v4-1-flash-261017"

# shellcheck disable=SC2086
DSH_HOME="$DSH_HOME" python3 "$HERE/dshgw.py" add \
  --route local-gateway \
  --display "Local Gateway" \
  --base-url "$BASE/v1" \
  --key-env GATEWAY_API_KEY \
  --key "$KEY" \
  $MODEL_ARGS \
  --reasoning full \
  --default || fail "接线失败"

# ---------------------------------------------------------------- 生命周期

say "==> 绑定引擎生命周期"
if [ -x "$(command -v dsh 2>/dev/null)" ] && [ -f /usr/local/bin/dsh ]; then
  sh "$HERE/engine-lifecycle.sh" install \
    --start "sh $PROXY_DIR/run.sh start" \
    --stop  "sh $PROXY_DIR/run.sh stop" \
    --match "serve.py" || echo "  警告: 生命周期绑定失败，可手动拉起反代"
else
  echo "  跳过：找不到 /usr/local/bin/dsh（不是 dsh-go 环境？）"
fi

# ---------------------------------------------------------------- 完成

echo
echo "============================================================"
echo " 完成"
echo "============================================================"
echo "  1. 反代      : $BASE  (health: $(curl -s -m 2 $BASE/health | grep -o '"ok":[^,]*'))"
echo "  2. 模型面板  : 打开「设置 › 模型 › 选择模型」，应看到 Local Gateway"
echo "  3. 若还没加号: 按上面两条 login 命令授权一次"
echo "  4. 重启 App 后反代会自动起来（已绑引擎生命周期）"
echo
echo "  排障："
echo "    sh $PROXY_DIR/run.sh status"
echo "    tail -50 $PROXY_DIR/logs/serve.log"
echo "    DSH_HOME=$DSH_HOME python3 $HERE/dshgw.py status"
echo "============================================================"
