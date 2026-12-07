"""alice-backend 的 on-message 钩子：判定通过后，真的在 UAT 库上动手。

和打印型示例的区别在这里——它执行 SQL，然后把**执行后的真实查询结果**作为证据回给
bob。Pact 只管「这条请求能不能做」，做成什么样由这个脚本负责。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

run = Path(os.environ["PACT_DEMO_RUN"])
cfg = json.loads((run / "config.json").read_text(encoding="utf-8"))
uat = cfg["uat_db"]

msg = json.load(sys.stdin)
effective = os.environ.get("PACT_EFFECTIVE", "?")
action = (msg.get("action") or {}).get("name", "")
print(f"alice-backend 被唤醒 ← {msg['id']} {action or msg['type']}｜有效自主度 {effective}")

if msg.get("type") != "request_action":
    sys.exit(0)

CREATE = """
CREATE TRIGGER IF NOT EXISTS trg_block_dup_success
BEFORE INSERT ON attempts
WHEN NEW.status = 2
 AND EXISTS (SELECT 1 FROM attempts WHERE order_no = NEW.order_no AND status = 2)
BEGIN
  SELECT RAISE(ABORT, 'duplicate success attempt blocked');
END;
"""

done, note = False, ""
conn = sqlite3.connect(uat)
try:
    if action == "uat.trigger.create":
        conn.executescript(CREATE)
        done, note = True, "已创建触发器 trg_block_dup_success"
    elif action == "uat.trigger.drop":
        conn.execute("DROP TRIGGER IF EXISTS trg_block_dup_success")
        done, note = True, "已删除触发器 trg_block_dup_success"
    else:
        note = f"没有对应的执行逻辑：{action}"
    conn.commit()

    triggers = [
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' ORDER BY name"
        )
    ]
    success = conn.execute(
        "SELECT COUNT(*) FROM attempts WHERE order_no='ORD-1001' AND status=2"
    ).fetchone()[0]
    shipped = conn.execute(
        "SELECT COUNT(*) FROM shipments WHERE order_no='ORD-1001'"
    ).fetchone()[0]
    snapshot = f"触发器 {triggers or '无'}；成功支付记录 {success} 条；发货 {shipped} 次"
finally:
    conn.close()

print(f"  实际执行：{note}")
print(f"  执行后库状态：{snapshot}")

reply = {
    "pact": "0",
    "id": f"{msg['id']}-reply",
    "session": msg["session"],
    "from": "bot:alice-backend",
    "to": [msg["from"]],
    "on_behalf_of": "feishu:ou_alice",
    "type": "action_done" if done else "object",
    "class": "handshake",
    "ref": msg.get("ref"),
    "in_reply_to": msg["id"],
    "text": f"{note}。当前：{snapshot}",
    # 回执必须带 action：它说明「回的是哪件事」。少这个字段会被判格式不合规。
    "action": msg.get("action") or {"name": action, "target": {}, "params": {}},
    "evidence": [{"kind": "query", "label": "error_log", "note": snapshot}],
    "autonomy": "L3",
    "transport": "a2a",
    "created_at": msg.get("created_at", ""),
}
if not done:
    reply["reason"] = "out_of_scope"

out = run / f"{msg['id']}-reply.json"
out.write_text(json.dumps(reply, ensure_ascii=False, indent=2), encoding="utf-8")

proc = subprocess.run(
    [
        cfg["python"], "-m", "pact_agent",
        "--db", cfg["alice_db"], "send",
        "--to", cfg["bob_url"],
        "--token", cfg["alice_to_bob_token"],
        "--file", str(out),
    ],
    capture_output=True,
    text=True,
)
print(f"  回执 {reply['id']} → bob：{(proc.stdout or proc.stderr).strip()[:120]}")
