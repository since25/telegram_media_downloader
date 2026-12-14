#!/usr/bin/env bash
# 把当前工作区（含未提交改动）同步到远程测试机，在那里跑 pytest，只把结果摘要带回本机。
#
# 用法：
#   scripts/remote-test.sh                  # 全量：pytest tests -q -n 16（并行）
#   scripts/remote-test.sh [pytest 参数...]  # 参数原样传给 pytest
#
# 测试机由 pick-test-host 选（优先 ubuntu-wg，不可用回退 spark）；本机找不到这个工具时用 ubuntu-wg。
# 环境变量 REMOTE_TEST_HOST 指定主机；TEST_HOST_CANDIDATES 改候选顺序（pick-test-host 读取）。
#
# Spark 上开跑前用 pick-test-host --lock 占用整机（退出码 6 别人占着、7 内存不够，都是没开跑），
# 整趟（含装依赖）放进 systemd scope 限内存 MEM_G GiB（实测全量加装依赖峰值约 0.8 GiB）。
#
# 全量默认并行（pytest-xdist，只装在远程测试环境）；传了参数就按参数跑，要并行自己加 -n。
# 新测试要写文件时用各自的临时目录，不能写仓库目录里的固定文件名。
#
# 只同步 git 跟踪和未忽略的文件，密钥、session、本地配置、数据和下载目录不传。
# 远程目录 ~/ci/telegram_media_downloader/<工作区目录名>/{src,venv,logs}，同一工作区一次只跑一趟。
set -euo pipefail

LOCAL_DIR="$(git rev-parse --show-toplevel)"
ROOT='~/ci/telegram_media_downloader'
REMOTE_DIR="$ROOT/$(basename "$LOCAL_DIR")"
MEM_G=4

# 选机。先取输出、判断退出码，再 eval（直接 eval "$(…)" 会吞掉退出码）
PICK="$(command -v pick-test-host || echo "$HOME/.local/bin/pick-test-host")"
if [ -x "$PICK" ]; then
  PICKED="$("$PICK" --env)" || {
    rc=$?
    echo "没有可用的测试机（pick-test-host 退出码 ${rc}，原因见上），本次不跑。" >&2
    exit "$rc"
  }
  eval "$PICKED"
else
  TEST_HOST="${REMOTE_TEST_HOST:-ubuntu-wg}"
  TEST_TMP_BASE=""
  [ "$TEST_HOST" = ubuntu-wg ] && TEST_TMP_BASE=/dev/shm
  echo "找不到 pick-test-host，使用 $TEST_HOST" >&2
fi
HOST="$TEST_HOST"

# 占用测试机（只有 Spark 会真的加锁，其他机器 token 为空）。任何方式退出都先停远端进程，再放锁
TEST_LOCK_TOKEN=""; SSH_PID=""
UNIT="tgmd-test-$$-$(date +%s).scope"
finish() {
  trap '' HUP INT TERM
  [ -n "$SSH_PID" ] && kill "$SSH_PID" 2>/dev/null
  [ -n "$TEST_LOCK_TOKEN" ] || return 0
  if ssh -o ConnectTimeout=10 "$HOST" "systemctl --user stop $UNIT 2>/dev/null; ! systemctl --user is-active -q $UNIT"; then
    "$PICK" --unlock "$HOST" "$TEST_LOCK_TOKEN" || echo "放锁失败（超过 3 小时会自动清掉）" >&2
  else
    echo "没能确认 $HOST 上的测试已停，锁保留（超过 3 小时会自动清掉）" >&2
  fi
}
trap finish EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
if [ -x "$PICK" ]; then
  LOCKED="$("$PICK" --lock "$HOST" downloader "$MEM_G")" || exit $?
  eval "$LOCKED"
fi

# 同步：远程 src 每趟清空重放，和本机保持一致。忽略规则之外再挡一层凭证和数据。
cd "$LOCAL_DIR"
git ls-files -z --cached --others --exclude-standard |
  while IFS= read -r -d '' f; do
    case "/$f" in
      /.omx/*|/.claude/*|/sessions/*|/rclone/*|/state/*|/backups/*|/downloads/*|/temp/*|/log/*) continue ;;
      */.env*|*.env|*.session|*.session-journal|*.sqlite3*|*/.web_auth.json|/config.yaml|/data.yaml) continue ;;
    esac
    # 本机已删但还没提交的文件不传
    if [ -e "$f" ]; then printf '%s\0' "$f"; fi
  done |
  COPYFILE_DISABLE=1 tar --no-xattrs --null -T - -czf - |
  ssh "$HOST" "rm -rf $REMOTE_DIR/src && mkdir -p $REMOTE_DIR/src && tar -xzf - -C $REMOTE_DIR/src"

# 额外参数逐个转义后传给远程
EXTRA=""
for arg in "$@"; do EXTRA+=" $(printf '%q' "$arg")"; done

RUNNER="bash -s --"; CAPPED=0
if [ -n "$TEST_LOCK_TOKEN" ]; then
  CAPPED=1
  RUNNER="systemd-run --user --scope -q --unit=$UNIT -p MemoryMax=${MEM_G}G -p MemorySwapMax=0 -p OOMPolicy=continue -p TimeoutStopSec=10 $RUNNER"
fi

# 空值经 ssh 传参会丢，临时目录为空时用 - 占位。ssh 放后台再 wait，收到 TERM 能立刻处理
ssh "$HOST" "$RUNNER $REMOTE_DIR $CAPPED ${TEST_TMP_BASE:--}$EXTRA" <<'REMOTE' &
set -uo pipefail
DIR="$1"; CAPPED="$2"; TMP_BASE="$3"; shift 3
mkdir -p "$DIR/logs"
LOG="$DIR/logs/$(date +%Y%m%d-%H%M%S).log"

# Python 3.11 用 micromamba 装在共享目录：ubuntu-wg 系统自带的 SQLite 太旧，缺 unixepoch()
prepare() {
  local py_dir="$DIR/../.python-3.11"
  if [ ! -x "$py_dir/bin/python" ]; then
    echo "[远程] 准备 Python 3.11…"
    "$HOME/.local/bin/micromamba" create -y -q -p "$py_dir" -c conda-forge python=3.11 || return 1
  fi
  cd "$DIR/src" || return 1
  # 依赖文件变化时才重装；pytest-xdist 只装在远程测试环境，不进项目依赖
  # PyTgCrypto 1.2.6 没有 ARM 安装包，Spark 上换成 1.2.12（只改远程的临时副本）
  if [ "$(uname -m)" = aarch64 ]; then
    sed 's/^PyTgCrypto==1\.2\.6$/PyTgCrypto==1.2.12/' requirements.txt >../requirements.txt
  else
    cp requirements.txt ../requirements.txt
  fi
  local sum; sum="$(cat ../requirements.txt dev-requirements.txt mcp-requirements.txt | sha256sum | cut -d' ' -f1)"
  if [ "$(cat ../venv/.deps.sha 2>/dev/null)" != "$sum" ]; then
    echo "[远程] 安装依赖…"
    rm -rf ../venv
    "$py_dir/bin/python" -m venv ../venv &&
      CC=gcc ../venv/bin/pip install -q -r ../requirements.txt -r dev-requirements.txt -r mcp-requirements.txt pytest-xdist &&
      echo "$sum" > ../venv/.deps.sha || return 1
  fi
}
# 限了内存时，报实测峰值和被 OOM 杀掉的进程数
mem_report() {
  [ "$CAPPED" = 1 ] || return 0
  local cg; cg="/sys/fs/cgroup$(sed -n 's/^0:://p' /proc/self/cgroup)"
  echo "内存上限 $(($(cat "$cg/memory.max") / 1048576))MiB，峰值 $(($(cat "$cg/memory.peak") / 1048576))MiB，oom_kill=$(awk '$1=="oom_kill"{print $2}' "$cg/memory.events")" | tee -a "$LOG"
}
prepare >>"$LOG" 2>&1 || { mem_report; tail -20 "$LOG"; echo "[远程] 环境准备失败，日志：$(hostname):$LOG"; exit 1; }
cd "$DIR/src"

# 临时文件放内存盘时（TMP_BASE 非空），每趟一个独立子目录，结束、失败、中断、断线都删掉
RUN_TMP=""; WORK=""; WATCH=""
cleanup() {
  trap '' HUP INT TERM PIPE
  [ -n "$WATCH" ] && kill "$WATCH" 2>/dev/null
  # 测试进程整组结束后再删目录，否则还在跑的进程会往里写
  if [ -n "$WORK" ] && kill -TERM -- "-$WORK" 2>/dev/null; then
    sleep 2; kill -KILL -- "-$WORK" 2>/dev/null
  fi
  [ -n "$RUN_TMP" ] && rm -rf "$RUN_TMP"
}
trap cleanup EXIT
trap 'exit 129' HUP PIPE
trap 'exit 130' INT
trap 'exit 143' TERM
if [ "$TMP_BASE" != - ]; then
  RUN_TMP="$(mktemp -d "$TMP_BASE/tgmd-test.XXXXXX")" || { echo "[远程] 无法在 $TMP_BASE 建临时目录"; exit 1; }
  export TMPDIR="$RUN_TMP"
fi

[ $# -eq 0 ] && set -- tests -q -n 16
echo "=== pytest $*（TMPDIR=${TMPDIR:-默认}）" >>"$LOG"
# 测试放进单独的进程组（set -m），好在中断时整组结束
set -m
../venv/bin/python -m pytest -p no:cacheprovider "$@" </dev/null >>"$LOG" 2>&1 &
WORK=$!
# 本机中断或断线时远端收不到信号，只能看 sshd 父进程还在不在
( while kill -0 "$PPID" 2>/dev/null; do sleep 2; done; kill -HUP $$ ) </dev/null >/dev/null 2>&1 &
WATCH=$!
set +m
wait "$WORK"; STATUS=$?
WORK=""
grep -E '^(FAILED|ERROR) ' "$LOG" | head -30
grep -E '[0-9]+ (passed|failed|errors?|skipped)|no tests ran' "$LOG" | tail -1
mem_report
echo "pytest 退出码=$STATUS，完整日志：$(hostname):$LOG"
exit $STATUS
REMOTE
SSH_PID=$!
STATUS=0
wait "$SSH_PID" || STATUS=$?
SSH_PID=""
exit $STATUS
