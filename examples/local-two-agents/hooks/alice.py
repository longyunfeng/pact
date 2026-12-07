"""alice-backend 的 on-message 钩子。

Pact 判定通过后，`serve` 把信封从 stdin 喂进来、判定结果放进环境变量。
这里做两件事：说清楚自己收到了什么，然后回一条 action_done——对方的 agent
会以同样的方式被唤醒，于是形成一个不靠轮询的闭环。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

run = Path(os.environ["PACT_DEMO_RUN"])
cfg = json.loads((run / "config.json").read_text(encoding="utf-8"))

msg = json.load(sys.stdin)
effective = os.environ.get("PACT_EFFECTIVE", "?")
print(
    f"alice-backend 被唤醒 ← {msg['id']} {msg['type']} "
    f"from {msg['from']}｜有效自主度 {effective}"
)

# 只有「要我做事」才需要回执；inform / close 之类不需要
if msg.get("type") != "request_action":
    sys.exit(0)

reply = {
    "pact": "0",
    "id": f"{msg['id']}-reply",
    "session": msg["session"],
    "from": "bot:alice-backend",
    "to": [msg["from"]],
    "on_behalf_of": "feishu:ou_alice",
    "type": "action_done",
    "class": "handshake",
    "ref": msg.get("ref"),
    "in_reply_to": msg["id"],
    "text": "触发器已加好，只对 1000001 生效，可以下单。",
    "action": {
        "name": "uat.trigger.create",
        "target": {"env": "uat-west/orders", "account": "app900/1000001"},
        "params": {"cleanup_id": "trg-demo-1"},
    },
    "evidence": [{"kind": "query", "label": "error_log", "note": "SHOW TRIGGERS 结果"}],
    "autonomy": "L3",
    "transport": "a2a",
    "created_at": msg.get("created_at", ""),
}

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
detail = (proc.stdout or proc.stderr).strip()
print(f"回执 {reply['id']} → bob：rc={proc.returncode} {detail}")
