"""bob-qa 的 on-message 钩子：打印对方回执里的真实执行结果。"""

from __future__ import annotations

import json
import os
import sys

msg = json.load(sys.stdin)
effective = os.environ.get("PACT_EFFECTIVE", "?")
print(
    f"bob-qa 被唤醒 ← {msg['id']} {msg['type']} "
    f"from {msg['from']}｜有效自主度 {effective}"
)
print(f"  {msg.get('text', '')}")
