"""升级通知：把 escalate 推到 webhook，支持通用 JSON 与飞书自定义机器人。

通知失败只记日志，不影响消息本身的投递——升级消息已经存档并送达对端，
通知只是提醒主人。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
import urllib.request
from typing import Any

log = logging.getLogger("pact_relay.notify")


def feishu_sign(secret: str, timestamp: str) -> str:
    """飞书自定义机器人加签：以 timestamp + "\\n" + secret 为密钥，对空串做 HMAC-SHA256。"""
    key = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(key, b"", digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def build_payload(msg: dict[str, Any], fmt: str, secret: str | None) -> dict[str, Any]:
    options = "、".join(o.get("label", "?") for o in msg.get("options", [])) or "（未给选项）"
    text = (
        f"Pact 升级待决\n"
        f"会话：{msg.get('session')}\n"
        f"来自：{msg.get('from')}（主人 {msg.get('on_behalf_of')}）\n"
        f"契约：{msg.get('ref')}\n"
        f"问题：{msg.get('text')}\n"
        f"选项：{options}\n"
        f"截止：{msg.get('deadline', '未给')}\n"
        f"消息：{msg.get('id')}"
    )
    if fmt == "feishu":
        payload: dict[str, Any] = {"msg_type": "text", "content": {"text": text}}
        if secret:
            timestamp = str(int(time.time()))
            payload["timestamp"] = timestamp
            payload["sign"] = feishu_sign(secret, timestamp)
        return payload
    return {"event": "pact.escalate", "message": msg, "text": text}


def _post(url: str, payload: dict[str, Any], timeout: float = 5.0) -> int:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status


async def notify_escalation(
    url: str | None, msg: dict[str, Any], fmt: str = "json", secret: str | None = None
) -> None:
    """异步发通知，不阻塞路由。"""
    if not url:
        return
    payload = build_payload(msg, fmt, secret)
    loop = asyncio.get_running_loop()
    try:
        status = await loop.run_in_executor(None, _post, url, payload)
        log.info("升级通知已发出：%s -> HTTP %s", msg.get("id"), status)
    except Exception as exc:  # 通知失败不影响投递
        log.warning("升级通知失败：%s -> %s", msg.get("id"), exc)
