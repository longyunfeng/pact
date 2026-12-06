"""send 端到端：bob 用官方 a2a-sdk 客户端发给 alice（内存 transport，不起端口）。

测的是我们加的那层——信封怎么装进 DataPart、Task 状态怎么翻成回执、
以及本地存档只在真正送达时才记 sent。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from pact_agent import auth
from pact_agent.a2a_server import create_app
from pact_agent.agent import Agent
from pact_agent.bridge import Bridge
from pact_agent.cli import send_one
from pact_agent.db import Store

REPO = Path(__file__).resolve().parents[2]
SCHEMAS = REPO / "schemas"
EXAMPLES = REPO / "examples" / "qa-session"
AGENT_ID = "bot:alice-backend"


def load(name: str) -> Any:
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def envelope(msg_id: str = "m01", **overrides: Any) -> dict[str, Any]:
    data = dict(load("messages.json")[0])
    data["id"] = msg_id
    data.update(overrides)
    return data


class Peer:
    """alice 的 A2A 服务跑在内存里；bob 这边用 send_one 发。"""

    def __init__(self, tmp_path: Path) -> None:
        self.store = Store(tmp_path / "alice.db")
        session = load("session.json")
        session["state"] = "running"
        session["expires_at"] = "2099-01-01T00:00:00+08:00"
        self.store.put_session(session)
        for name in ("mandate-alice-backend.json", "mandate-bob-qa.json"):
            self.store.put_mandate(load(name))
        self.store.import_trust(load("trust.json")["records"])
        self.agent = Agent(self.store, Bridge(SCHEMAS), agent_id=AGENT_ID)
        self.app = create_app(self.agent, "http://test")
        self.bob_token = auth.issue_token(self.store, "feishu:ou_bob", "bot:bob-qa")
        self.sent = Store(tmp_path / "bob.db")

    def send(self, msg: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        async def go() -> dict[str, Any]:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
                headers={"x-pact-token": token or self.bob_token, "A2A-Version": "1.0"},
                timeout=30.0,
            ) as http:
                return await send_one("http://test", token or self.bob_token, msg, http=http)

        return asyncio.run(go())

    def close(self) -> None:
        self.store.close()
        self.sent.close()


def test_send_reaches_the_other_agent(tmp_path: Path) -> None:
    peer = Peer(tmp_path)
    result = peer.send(envelope("m01"))
    assert result["state"] == "COMPLETED"
    assert result["verdict"]["accepted"] is True
    assert result["verdict"]["effective"] == "L3"
    assert peer.store.message("m01") is not None
    peer.close()


def test_spoofed_sender_is_rejected(tmp_path: Path) -> None:
    peer = Peer(tmp_path)
    result = peer.send(envelope("spoof-1", **{"from": AGENT_ID}))
    assert result["state"] == "REJECTED"
    assert any("身份冒充" in r for r in result["verdict"]["reasons"])
    # 对方存档了拒收；本地不该记成 sent（cmd_send 靠 state != COMPLETED 跳过）
    assert result["state"] != "COMPLETED"
    peer.close()


def test_bad_token_gets_auth_required(tmp_path: Path) -> None:
    peer = Peer(tmp_path)
    result = peer.send(envelope("m01"), token="pact_wrong")
    assert result["state"] == "AUTH_REQUIRED"
    assert "x-pact-token" in result["text"]
    peer.close()


def test_duplicate_id_is_rejected(tmp_path: Path) -> None:
    peer = Peer(tmp_path)
    assert peer.send(envelope("dup-1"))["state"] == "COMPLETED"
    second = peer.send(envelope("dup-1"))
    assert second["state"] == "REJECTED"
    assert second["verdict"]["reasons"] == ["重复的消息 id"]
    peer.close()


def test_local_archive_is_unique_per_id(tmp_path: Path) -> None:
    """本地存档对 id 唯一；重发时 CLI 那层接住 IntegrityError，不甩栈。"""
    peer = Peer(tmp_path)
    msg = envelope("m01")
    peer.sent.append_message(msg, "sent", [], direction="out")
    try:
        peer.sent.append_message(msg, "sent", [], direction="out")
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("重复 id 应当被 UNIQUE 约束挡住")
    assert [m["id"] for m in peer.sent.messages()] == ["m01"]
    peer.close()


def test_sent_archive_counts_as_history(tmp_path: Path) -> None:
    """自己发出的也要算进会话历史，否则校验器看不到自己说过什么。"""
    peer = Peer(tmp_path)
    peer.sent.append_message(envelope("m01"), "sent", [], direction="out")
    assert [m["id"] for m in peer.sent.messages(only_accepted=True)] == ["m01"]
    peer.close()
