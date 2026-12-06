"""A2A 服务端测试：用标准 JSON-RPC 调本 agent，测我们加的那几块。

这里不测传输（那是 a2a-sdk 的事），只测：取信封、令牌换身份、判定翻成 Task 状态。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from pact_agent import auth
from pact_agent.a2a_server import (
    PACT_MEDIA_TYPE,
    PACT_VERDICT_MEDIA_TYPE,
    create_app,
)
from pact_agent.agent import Agent
from pact_agent.bridge import Bridge
from pact_agent.db import Store

REPO = Path(__file__).resolve().parents[2]
SCHEMAS = REPO / "schemas"
EXAMPLES = REPO / "examples" / "qa-session"
AGENT_ID = "bot:alice-backend"


def load(name: str) -> Any:
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def build(tmp_path: Path) -> tuple[Agent, Any, str, str]:
    """返回 (agent, app, bob_token, alice_token)。"""
    store = Store(tmp_path / "agent.db")
    session = load("session.json")
    session["state"] = "running"
    session["expires_at"] = "2099-01-01T00:00:00+08:00"
    store.put_session(session)
    for name in ("mandate-alice-backend.json", "mandate-bob-qa.json"):
        store.put_mandate(load(name))
    store.import_trust(load("trust.json")["records"])
    agent = Agent(store, Bridge(SCHEMAS), agent_id=AGENT_ID)
    app = create_app(agent, "http://test")
    bob = auth.issue_token(store, "feishu:ou_bob", "bot:bob-qa")
    alice = auth.issue_token(store, "feishu:ou_alice", "bot:alice-backend")
    return agent, app, bob, alice


def envelope(msg_id: str = "m01", **overrides: Any) -> dict[str, Any]:
    data = dict(load("messages.json")[0])
    data["id"] = msg_id
    data.update(overrides)
    return data


def body(envelope_data: dict[str, Any] | None, message_id: str = "a2a-1") -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    if envelope_data is not None:
        parts.append({"data": envelope_data, "mediaType": PACT_MEDIA_TYPE})
    else:
        # A2A 要求至少一个 part；这里给一段普通文本，用来验证「没有信封」的拒收
        parts.append({"text": "这不是 Pact 消息"})
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": message_id,
                "role": "ROLE_USER",
                "contextId": "ctx-1",
                "parts": parts,
            }
        },
    }


def post(app: Any, payload: dict[str, Any], token: str | None) -> dict[str, Any]:
    headers = {"A2A-Version": "1.0"}
    if token:
        headers["X-Pact-Token"] = token

    async def go() -> dict[str, Any]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/", json=payload, headers=headers)
            return response.json()

    return asyncio.run(go())


def task_of(result: dict[str, Any]) -> dict[str, Any]:
    assert "result" in result, result
    return result["result"]["task"]


def verdict_of(task: dict[str, Any]) -> dict[str, Any]:
    for part in task["status"]["message"]["parts"]:
        if part.get("mediaType") == PACT_VERDICT_MEDIA_TYPE:
            return part["data"]["verdict"]
    raise AssertionError(f"回执里没有 verdict：{task}")


def test_agent_card_is_this_agent(tmp_path: Path) -> None:
    _, app, _, _ = build(tmp_path)

    async def go() -> dict[str, Any]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/.well-known/agent-card.json")
            assert response.status_code == 200
            return response.json()

    card = asyncio.run(go())
    assert card["name"] == AGENT_ID
    assert PACT_MEDIA_TYPE in card["defaultInputModes"]
    extensions = card["capabilities"]["extensions"]
    assert any(ext["uri"].endswith("/x-pact/v0") for ext in extensions)


def test_send_without_token_requires_auth(tmp_path: Path) -> None:
    _, app, _, _ = build(tmp_path)
    task = task_of(post(app, body(envelope()), None))
    assert task["status"]["state"] == "TASK_STATE_AUTH_REQUIRED"


def test_send_accepts_valid_envelope(tmp_path: Path) -> None:
    agent, app, bob, _ = build(tmp_path)
    task = task_of(post(app, body(envelope()), bob))
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    verdict = verdict_of(task)
    assert verdict["accepted"] is True
    assert verdict["effective"] == "L3"
    assert agent.store.message("m01") is not None


def test_send_rejects_identity_spoof(tmp_path: Path) -> None:
    agent, app, bob, _ = build(tmp_path)
    # 用 bob 的令牌，却声明自己是 alice
    spoof = envelope("spoof-1", **{"from": AGENT_ID})
    task = task_of(post(app, body(spoof), bob))
    assert task["status"]["state"] == "TASK_STATE_REJECTED"
    verdict = verdict_of(task)
    assert verdict["accepted"] is False
    assert any("身份冒充" in reason for reason in verdict["reasons"])
    assert agent.store.message("spoof-1") is not None  # 拒收也存档


def test_send_without_envelope_is_rejected(tmp_path: Path) -> None:
    _, app, bob, _ = build(tmp_path)
    task = task_of(post(app, body(None), bob))
    assert task["status"]["state"] == "TASK_STATE_REJECTED"
    text = task["status"]["message"]["parts"][0]["text"]
    assert "Pact 信封" in text


def test_same_message_id_twice_is_rejected(tmp_path: Path) -> None:
    _, app, bob, _ = build(tmp_path)
    first = verdict_of(task_of(post(app, body(envelope("dup-1"), "a2a-1"), bob)))
    assert first["accepted"] is True
    second = verdict_of(task_of(post(app, body(envelope("dup-1"), "a2a-2"), bob)))
    assert second["accepted"] is False
    assert second["reasons"] == ["重复的消息 id"]
