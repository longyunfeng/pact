#!/usr/bin/env bash
# 本地双 agent 端到端示例。
#
# 起两个真的 A2A 服务，互相发消息，看 Pact 判定、唤醒本地 agent、以及越权被拦。
# 全程不碰网络外部资源，只在本机 127.0.0.1 上跑。
#
#   ./run.sh              # 默认 9101 / 9102
#   ALICE_PORT=9201 BOB_PORT=9202 ./run.sh
#
# 退出码非 0 表示某一环不符合预期（可以直接挂到 CI 上）。

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
RUN="$HERE/.run"

# 解释器优先级：显式 PYTHON > 仓库自带的 .venv > PATH 里的 python3。
# 不认 venv 的话，没激活环境的用户会拿到系统 Python，然后卡在缺依赖上。
if [ -n "${PYTHON:-}" ]; then
  PY="$PYTHON"
elif [ -x "$REPO/.venv/bin/python" ]; then
  PY="$REPO/.venv/bin/python"
else
  PY="python3"
fi

ALICE_PORT="${ALICE_PORT:-9101}"
BOB_PORT="${BOB_PORT:-9102}"

export PACT_SCHEMAS="$REPO/schemas"
export PYTHONPATH="$REPO/agent${PYTHONPATH:+:$PYTHONPATH}"
export PACT_DEMO_RUN="$RUN"

pact() { "$PY" -m pact_agent "$@"; }
say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

# ----------------------------------------------------------------------
# 0. 前置检查
# ----------------------------------------------------------------------
# 连 a2a_server 一起导入：serve 才会用到它，缺了要到起服务时才炸，
# 报出来却是「端口没起来」，看不出是依赖问题。
"$PY" -c 'import pact_agent.cli, pact_agent.a2a_server' 2>/dev/null || {
  echo "用 $PY 找不到 pact_agent 或其依赖（jsonschema / a2a-sdk）。先在仓库根目录执行："
  echo "  pip install -e \"validator[test]\" -e \"agent[test]\""
  echo "依赖装在别处的话，用 PYTHON=/path/to/venv/bin/python ./run.sh"
  exit 1
}

"$PY" - "$ALICE_PORT" "$BOB_PORT" <<'PY' || exit 1
import socket, sys
for port in map(int, sys.argv[1:]):
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", port))
    except OSError:
        print(f"端口 {port} 已被占用，用 ALICE_PORT / BOB_PORT 换一个")
        sys.exit(1)
    finally:
        sock.close()
PY

rm -rf "$RUN"
mkdir -p "$RUN"

# ----------------------------------------------------------------------
# 1. 生成登记文件
#
# 授权书有效期不能超过 90 天、会话到期就不收消息——所以日期必须在运行时算，
# 不能写死在 JSON 里，否则这份示例过一阵子自己就失效了。
# ----------------------------------------------------------------------
say "① 生成登记文件（授权书 60 天、会话 2 小时，按当前时间算）"

"$PY" - "$HERE" "$RUN" <<'PY'
import datetime, json, pathlib, sys

here, run = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
now = datetime.datetime.now().astimezone().replace(microsecond=0)
iso = lambda d: d.isoformat()

for name in ("mandate-alice.json", "mandate-bob.json"):
    mandate = json.loads((here / name).read_text(encoding="utf-8"))
    mandate["issued_at"] = iso(now)
    mandate["expires_at"] = iso(now + datetime.timedelta(days=60))
    (run / name).write_text(json.dumps(mandate, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  {name}：{mandate['id']} 有效至 {mandate['expires_at'][:10]}")

session = json.loads((here / "session.json").read_text(encoding="utf-8"))
session["created_at"] = iso(now)
session["expires_at"] = iso(now + datetime.timedelta(hours=2))
for sig in session["signatures"]:
    sig["at"] = iso(now)
(run / "session.json").write_text(json.dumps(session, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"  session.json：{session['id']} 有效至 {session['expires_at'][:16]}")

# 消息时间也必须落在授权书有效期内，否则会被判「消息时间不在有效期内」
for index, path in enumerate(sorted((here / "messages").glob("*.json"))):
    msg = json.loads(path.read_text(encoding="utf-8"))
    msg["created_at"] = iso(now + datetime.timedelta(minutes=index))
    (run / path.name).write_text(json.dumps(msg, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"  messages/：{len(list((here / 'messages').glob('*.json')))} 条消息，时间戳按当前时间生成")
PY

# ----------------------------------------------------------------------
# 2. 双方各自登记会话与授权书
#
# 注意：每个 agent 都要在本机持有**全部参与者**的授权书，不只是自己的。
# 只登记自己那份，对方发来的消息会被判「发送方没有授权书」。
# ----------------------------------------------------------------------
say "② 双方各自登记会话与全部授权书"

for side in alice bob; do
  pact --db "$RUN/$side.db" register mandate --file "$RUN/mandate-alice.json" >/dev/null
  pact --db "$RUN/$side.db" register mandate --file "$RUN/mandate-bob.json" >/dev/null
  pact --db "$RUN/$side.db" register session --file "$RUN/session.json" >/dev/null
  echo "  $side.db：2 份授权书 + 1 个会话"
done

# ----------------------------------------------------------------------
# 3. 互设信任
#
# 没有信任记录时按缺省 L1 算，而示例里的消息都声明 L3——不设就全被拒。
# 这里直接设成 L3，相当于「这两家已经合作过 20 次以上」。
# 记录方向是「我方主人 -> 对端主人」，所以两边各设一份。
# ----------------------------------------------------------------------
say "③ 互设信任等级 L3（模拟已长期合作）"

for klass in handshake fact; do
  pact --db "$RUN/alice.db" admin trust-set \
    --principal feishu:ou_alice --peer feishu:ou_bob --class "$klass" --level L3 >/dev/null
  pact --db "$RUN/bob.db" admin trust-set \
    --principal feishu:ou_bob --peer feishu:ou_alice --class "$klass" --level L3 >/dev/null
done
echo "  alice -> bob / bob -> alice：handshake、fact 均为 L3"

# ----------------------------------------------------------------------
# 4. 互签令牌
# ----------------------------------------------------------------------
say "④ 互签令牌（服务端只存哈希）"

issue() { pact --db "$1" admin issue-token --principal "$2" --agent "$3" | grep -v '^#' | tail -1; }
BOB_TO_ALICE="$(issue "$RUN/alice.db" feishu:ou_bob bot:bob-qa)"
ALICE_TO_BOB="$(issue "$RUN/bob.db" feishu:ou_alice bot:alice-backend)"
echo "  bob -> alice：${BOB_TO_ALICE:0:16}…"
echo "  alice -> bob：${ALICE_TO_BOB:0:16}…"

# 钩子要用的配置，落在 .run 里，不写进命令行
"$PY" - "$RUN" "$PY" "$ALICE_TO_BOB" "$BOB_PORT" <<'PY'
import json, pathlib, sys
run, python, token, bob_port = sys.argv[1:5]
cfg = {
    "python": python,
    "alice_db": f"{run}/alice.db",
    "bob_url": f"http://127.0.0.1:{bob_port}",
    "alice_to_bob_token": token,
}
pathlib.Path(run, "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
PY

# ----------------------------------------------------------------------
# 5. 起两个服务
# ----------------------------------------------------------------------
say "⑤ 起两个 A2A 服务：alice-backend :$ALICE_PORT / bob-qa :$BOB_PORT"

pact --db "$RUN/alice.db" serve --agent bot:alice-backend \
  --host 127.0.0.1 --port "$ALICE_PORT" --public-url "http://127.0.0.1:$ALICE_PORT" \
  --on-message "$PY $HERE/hooks/alice.py" --log-level info > "$RUN/alice.log" 2>&1 &
ALICE_PID=$!
pact --db "$RUN/bob.db" serve --agent bot:bob-qa \
  --host 127.0.0.1 --port "$BOB_PORT" --public-url "http://127.0.0.1:$BOB_PORT" \
  --on-message "$PY $HERE/hooks/bob.py" --log-level info > "$RUN/bob.log" 2>&1 &
BOB_PID=$!
trap 'kill $ALICE_PID $BOB_PID 2>/dev/null || true' EXIT

"$PY" - "$ALICE_PORT" "$BOB_PORT" <<'PY' || { echo "服务没起来，看 $RUN/*.log"; exit 1; }
import socket, sys, time
for port in map(int, sys.argv[1:]):
    for _ in range(100):
        sock = socket.socket()
        sock.settimeout(0.2)
        try:
            sock.connect(("127.0.0.1", port))
            sock.close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        print(f"  端口 {port} 没起来")
        sys.exit(1)
PY
echo "  两个服务已就绪"

# ----------------------------------------------------------------------
# 6. 发消息，逐条核对判定
# ----------------------------------------------------------------------
send_and_expect() {
  local file="$1" want="$2" label="$3" out
  # send 在对方拒收时退出码为 1（方便脚本判断），这里由下面的断言负责判定，所以先容错
  out="$(pact --db "$RUN/bob.db" send --to "http://127.0.0.1:$ALICE_PORT" \
         --token "$BOB_TO_ALICE" --file "$RUN/$file" || true)"
  "$PY" - "$out" "$want" "$label" <<'PY'
import json, sys
raw, want, label = sys.argv[1], sys.argv[2], sys.argv[3]
data = json.loads(raw)
got = data.get("state")
if got != want:
    print(f"  ✗ {label}：期望 {want}，实际 {got}")
    print(json.dumps(data, ensure_ascii=False, indent=2))
    sys.exit(1)
print(f"  ✓ {label}：{got} —— {data.get('text')}")
PY
}

say "⑥ bob 发三条消息，看 Pact 怎么判"
send_and_expect m01-request-action.json COMPLETED "授权内的动作（声明 L3）"
send_and_expect m02-overreach.json REJECTED "越权动作 prod.deploy"
send_and_expect m03-spoofed-decide.json REJECTED "bot 冒充主人下结论"

say "⑦ 等钩子跑完，看两边被唤醒的日志"
sleep 3
grep -h "on-message" "$RUN/alice.log" "$RUN/bob.log" 2>/dev/null | sed 's/^/  /' || true

say "⑧ alice 本地留痕：每条消息判成什么、为什么"
"$PY" - "$RUN/alice.db" <<'PY'
import sqlite3, sys
rows = sqlite3.connect(sys.argv[1]).execute(
    "SELECT id, type, verdict, reasons FROM messages ORDER BY seq"
).fetchall()
print(f"  {'id':<12}{'type':<18}{'判定':<10}理由")
for msg_id, msg_type, verdict, reasons in rows:
    reason = reasons if reasons and reasons != "[]" else ""
    print(f"  {msg_id:<12}{msg_type:<18}{verdict:<10}{reason[:52]}")
PY

say "完成"
echo "  现场留在 ${RUN}（两个服务已关闭），日志：alice.log / bob.log"
