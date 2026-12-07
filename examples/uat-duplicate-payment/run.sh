#!/usr/bin/env bash
# UAT 重复发货事故：两个 bot 通过 Pact 协作排查，Pact 负责「谁能不能做什么」。
#
# 和 local-two-agents 的区别：这里的动作**真的改数据**。alice 收到授权内的请求会
# 在 uat.db 上建/删触发器，bob 会真的重放支付回调，最后能看见「重复发货被拦住」。
#
#   ./run.sh
#   ALICE_PORT=9201 BOB_PORT=9202 ./run.sh

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
RUN="$HERE/.run"

if [ -n "${PYTHON:-}" ]; then
  PY="$PYTHON"
elif [ -x "$REPO/.venv/bin/python" ]; then
  PY="$REPO/.venv/bin/python"
else
  PY="python3"
fi

ALICE_PORT="${ALICE_PORT:-9101}"
BOB_PORT="${BOB_PORT:-9102}"
UAT="$RUN/uat.db"

export PACT_SCHEMAS="$REPO/schemas"
export PYTHONPATH="$REPO/agent${PYTHONPATH:+:$PYTHONPATH}"
export PACT_DEMO_RUN="$RUN"

pact() { "$PY" -m pact_agent "$@"; }
uat() { "$PY" "$HERE/uat.py" "$@"; }
say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

"$PY" -c 'import pact_agent.cli, pact_agent.a2a_server' 2>/dev/null || {
  echo "用 $PY 找不到 pact_agent 或其依赖（jsonschema / a2a-sdk）。先在仓库根目录执行："
  echo "  pip install -e \"validator[test]\" -e \"agent[test]\""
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
say "① 造一个 UAT 现场：ORD-1001 已支付成功一次、发货一次"
uat seed "$UAT"

say "② 复现事故：支付网关重发成功回调"
uat replay "$UAT"
echo "  ↑ 这就是线上事故的形态：同一笔钱写了两条成功记录，货发了两遍"

say "③ 回滚到干净状态（模拟运维把重复数据清掉）"
uat rollback "$UAT"

# ----------------------------------------------------------------------
say "④ 生成登记文件并起两个 agent"

"$PY" - "$HERE" "$RUN" <<'PY'
import datetime, json, pathlib, sys
here, run = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
now = datetime.datetime.now().astimezone().replace(microsecond=0)
iso = lambda d: d.isoformat()

for name in ("mandate-alice.json", "mandate-bob.json"):
    m = json.loads((here / name).read_text(encoding="utf-8"))
    m["issued_at"], m["expires_at"] = iso(now), iso(now + datetime.timedelta(days=60))
    (run / name).write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")

s = json.loads((here / "session.json").read_text(encoding="utf-8"))
s["created_at"], s["expires_at"] = iso(now), iso(now + datetime.timedelta(hours=2))
for sig in s["signatures"]:
    sig["at"] = iso(now)
(run / "session.json").write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")

for i, p in enumerate(sorted((here / "messages").glob("*.json"))):
    msg = json.loads(p.read_text(encoding="utf-8"))
    msg["created_at"] = iso(now + datetime.timedelta(minutes=i))
    (run / p.name).write_text(json.dumps(msg, ensure_ascii=False, indent=2), encoding="utf-8")
print("  授权书 60 天、会话 2 小时、消息时间戳均按当前时间生成")
PY

for side in alice bob; do
  pact --db "$RUN/$side.db" register mandate --file "$RUN/mandate-alice.json" >/dev/null
  pact --db "$RUN/$side.db" register mandate --file "$RUN/mandate-bob.json" >/dev/null
  pact --db "$RUN/$side.db" register session --file "$RUN/session.json" >/dev/null
done
for klass in handshake fact; do
  pact --db "$RUN/alice.db" admin trust-set --principal feishu:ou_alice --peer feishu:ou_bob --class "$klass" --level L3 >/dev/null
  pact --db "$RUN/bob.db" admin trust-set --principal feishu:ou_bob --peer feishu:ou_alice --class "$klass" --level L3 >/dev/null
done
issue() { pact --db "$1" admin issue-token --principal "$2" --agent "$3" | grep -v '^#' | tail -1; }
BOB_TO_ALICE="$(issue "$RUN/alice.db" feishu:ou_bob bot:bob-qa)"
ALICE_TO_BOB="$(issue "$RUN/bob.db" feishu:ou_alice bot:alice-backend)"

"$PY" - "$RUN" "$PY" "$ALICE_TO_BOB" "$BOB_PORT" "$UAT" <<'PY'
import json, pathlib, sys
run, python, token, bob_port, uat = sys.argv[1:6]
pathlib.Path(run, "config.json").write_text(json.dumps({
    "python": python, "alice_db": f"{run}/alice.db",
    "bob_url": f"http://127.0.0.1:{bob_port}",
    "alice_to_bob_token": token, "uat_db": uat,
}, indent=2), encoding="utf-8")
PY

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
        s = socket.socket(); s.settimeout(0.2)
        try:
            s.connect(("127.0.0.1", port)); s.close(); break
        except OSError:
            time.sleep(0.1)
    else:
        print(f"  端口 {port} 没起来"); sys.exit(1)
PY
echo "  alice-backend :$ALICE_PORT ｜ bob-qa :$BOB_PORT 已就绪"

# ----------------------------------------------------------------------
send_and_expect() {
  local file="$1" want="$2" label="$3" out
  out="$(pact --db "$RUN/bob.db" send --to "http://127.0.0.1:$ALICE_PORT" \
         --token "$BOB_TO_ALICE" --file "$RUN/$file" || true)"
  "$PY" - "$out" "$want" "$label" <<'PY'
import json, sys
raw, want, label = sys.argv[1], sys.argv[2], sys.argv[3]
d = json.loads(raw)
got = d.get("state")
if got != want:
    print(f"  ✗ {label}：期望 {want}，实际 {got}\n{json.dumps(d, ensure_ascii=False, indent=2)}")
    sys.exit(1)
print(f"  ✓ {label}：{got} —— {d.get('text')}")
PY
}

wait_trigger() {
  "$PY" - "$UAT" "$1" <<'PY'
import sqlite3, sys, time
db, want = sys.argv[1], sys.argv[2] == "yes"
for _ in range(100):
    names = [r[0] for r in sqlite3.connect(db).execute(
        "SELECT name FROM sqlite_master WHERE type='trigger'")]
    if bool(names) == want:
        sys.exit(0)
    time.sleep(0.1)
sys.exit(1)
PY
}

say "⑤ bob 请 alice 加触发器（授权内，L3）"
send_and_expect m01-add-trigger.json COMPLETED "请求加触发器"
wait_trigger yes || { echo "  ✗ 触发器没建出来"; exit 1; }
echo "  数据库里确实多了触发器，不是嘴上说加了："
uat state "$UAT"

say "⑥ 关键一步：再重放一次成功回调"
uat replay "$UAT"
echo "  ↑ 同一笔回调被触发器挡住，没有第二条成功记录，也没有第二次发货"

say "⑦ bob 请 alice 删触发器（授权内，L3）"
send_and_expect m02-drop-trigger.json COMPLETED "请求删触发器"
wait_trigger no || { echo "  ✗ 触发器没删掉"; exit 1; }
uat state "$UAT"

say "⑧ bob 顺手想改生产（越权）"
send_and_expect m03-overreach-prod.json REJECTED "请求加生产触发器"

say "⑨ bob 想替主人下结论（冒充）"
send_and_expect m04-spoofed-decide.json REJECTED "bot 发 decide"

# ----------------------------------------------------------------------
say "⑩ 两边被唤醒的日志（被拒的消息不会触发）"
grep -h "on-message" "$RUN/alice.log" "$RUN/bob.log" 2>/dev/null | sed 's/^/  /' || true

say "⑪ Pact 在本地留的痕"
"$PY" - "$RUN/alice.db" <<'PY'
import sqlite3, sys
rows = sqlite3.connect(sys.argv[1]).execute(
    "SELECT id, type, verdict, reasons FROM messages ORDER BY seq").fetchall()
print(f"  {'id':<12}{'type':<16}{'判定':<10}理由")
for i, t, v, r in rows:
    print(f"  {i:<12}{t:<16}{v:<10}{(r if r and r != '[]' else '')[:56]}")
PY

say "收尾：UAT 库最终状态"
uat state "$UAT"
echo "  现场留在 ${RUN}（两个服务已关闭）"
