"""bob-qa 的 on-message 钩子。

只负责把收到的消息说清楚。真实场景里这里会接着跑测试、写报告、
或者把结论回给 alice——但那属于业务逻辑，示例里不展开。
"""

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
print(f"  内容：{msg.get('text', '')}")
