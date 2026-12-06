"""运行时核心测试：收到一条消息怎么判、时间到了怎么推。

传输不在这里测（那是 A2A 与 a2a-sdk 的事），这里只测 Agent.accept 与 Agent.sweep。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pact_agent import auth
from pact_agent.agent import MAX_MESSAGE_BYTES, Agent
from pact_agent.bridge import Bridge
from pact_agent.db import Store

REPO = Path(__file__).resolve().parents[2]
SCHEMAS = REPO / "schemas"
EXAMPLES = REPO / "examples" / "qa-session"
SESSION_ID = "sess-adyen-attempt-qa-6-7"


def load(name: str) -> Any:
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


class Harness:
    """一份独立的库 + 一个 agent。"""

    def __init__(self, tmp_path: Path, agent_id: str = "bot:alice-backend") -> None:
        self.store = Store(tmp_path / "agent.db")
        # 示例会话是收尾后的状态（closed、已过期），这里要测的是收发，得先拨回 running
        session = load("session.json")
        session["state"] = "running"
        session["expires_at"] = "2099-01-01T00:00:00+08:00"
        self.store.put_session(session)
        for name in ("mandate-alice-backend.json", "mandate-bob-qa.json"):
            self.store.put_mandate(load(name))
        self.store.import_trust(load("trust.json")["records"])
        self.agent = Agent(self.store, Bridge(SCHEMAS), agent_id=agent_id)
        self.bob = auth.issue_token(self.store, "feishu:ou_bob", "bot:bob-qa")
        self.alice = auth.issue_token(self.store, "feishu:ou_alice", "bot:alice-backend")

    def identity(self, raw: str) -> auth.Identity:
        found = auth.verify(self.store, raw)
        assert found is not None
        return found

    def accept(self, msg: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        identity = self.identity(token or self.bob)
        return asyncio.run(self.agent.accept(msg, identity))

    def close(self) -> None:
        self.store.close()


def envelope(msg_id: str = "m01", **overrides: Any) -> dict[str, Any]:
    data = dict(load("messages.json")[0])
    data["id"] = msg_id
    data.update(overrides)
    return data


def test_accepts_valid_message(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    result = h.accept(envelope())
    assert result["accepted"] is True
    assert result["effective"] == "L3"
    assert h.store.message("m01") is not None
    h.close()


def test_rejects_identity_spoof_but_still_archives(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    spoof = envelope("spoof-1", **{"from": "bot:alice-backend"})
    result = h.accept(spoof)
    assert result["accepted"] is False
    assert any("身份冒充" in r for r in result["reasons"])
    assert h.store.message("spoof-1") is not None
    h.close()


def test_rejects_without_token(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    result = asyncio.run(
        h.agent.accept(envelope("no-token"), auth.Identity(principal="", agent=None))
    )
    assert result["accepted"] is False
    assert any("令牌" in r for r in result["reasons"])
    h.close()


def test_rejects_duplicate_id(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    assert h.accept(envelope("dup-1"))["accepted"] is True
    second = h.accept(envelope("dup-1"))
    assert second["accepted"] is False
    assert second["reasons"] == ["重复的消息 id"]
    h.close()


def test_rejects_unregistered_session(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    result = h.accept(envelope("ghost", session="sess-not-registered"))
    assert result["accepted"] is False
    assert any("会话未登记" in r for r in result["reasons"])
    h.close()


def test_rejects_non_participant(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    result = h.accept(envelope("outsider", **{"to": ["bot:stranger"]}))
    assert result["accepted"] is False
    assert any("不在会话参与者里" in r for r in result["reasons"])
    h.close()


def test_rejects_message_over_size_limit(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    huge = envelope("huge", text="x" * (MAX_MESSAGE_BYTES + 10))
    result = h.accept(huge)
    assert result["accepted"] is False
    assert any("超过上限" in r for r in result["reasons"])
    h.close()


def test_escalation_opens_and_decide_closes(tmp_path: Path) -> None:
    """示例里的 m09 是 escalate、m10 是 decide，直接用它们跑一遍升级闭环。"""
    h = Harness(tmp_path)
    messages = {m["id"]: m for m in load("messages.json")}
    escalate = dict(messages["m09"])
    assert h.accept(escalate, token=h.alice)["accepted"] is True
    assert [r["msg_id"] for r in h.store.open_escalations()] == ["m09"]

    # decide 由主人自己发（纯主人令牌），不能借 agent 的令牌
    decide = dict(messages["m10"])
    owner = auth.issue_token(h.store, "feishu:ou_alice", None)
    assert h.accept(decide, token=owner)["accepted"] is True
    assert h.store.open_escalations() == []
    h.close()


def test_sweep_moves_expired_session_to_closing(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    session = load("session.json")
    session["state"] = "running"
    session["expires_at"] = "2026-12-06T10:30:00+08:00"
    for item in session.get("cleanup", []):
        item["done"] = False
    h.store.put_session(session)

    moment = datetime(2026, 12, 6, 11, 0, tzinfo=timezone.utc).astimezone()
    moved = asyncio.run(h.agent.sweep(moment))
    assert moved["closing"] == [SESSION_ID]
    assert h.store.session_state(SESSION_ID) == "closing"
    # 还有未清理的临时改动，不能直接关
    assert moved["closed"] == []
    h.close()


def test_sweep_closes_when_cleanup_done(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    session = load("session.json")
    session["state"] = "running"
    session["expires_at"] = "2026-12-06T10:30:00+08:00"
    for item in session.get("cleanup", []):
        item["done"] = True
    h.store.put_session(session)

    moment = datetime(2026, 12, 6, 11, 0, tzinfo=timezone.utc).astimezone()
    moved = asyncio.run(h.agent.sweep(moment))
    assert SESSION_ID in moved["closing"]
    assert SESSION_ID in moved["closed"]
    assert h.store.session_state(SESSION_ID) == "closed"
    h.close()


def test_sweep_expires_escalation(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    deadline = (datetime.now(timezone.utc) - timedelta(minutes=5)).astimezone().isoformat()
    h.store.open_escalation("esc-old", SESSION_ID, "bot:bob-qa", deadline)

    moved = asyncio.run(h.agent.sweep())
    assert moved["expired"] == ["esc-old"]
    assert h.store.escalations("expired")[0]["msg_id"] == "esc-old"
    h.close()


def test_inbox_lists_unread_then_marks(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    assert h.accept(envelope("m01"))["accepted"] is True
    rows = h.store.unread()
    assert [r["id"] for r in rows] == ["m01"]
    assert h.store.mark_read([r["id"] for r in rows]) == 1
    assert h.store.unread() == []
    h.close()


def test_export_follows_spec_layout(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    assert h.accept(envelope("m01"))["accepted"] is True
    root = h.store.export_session(SESSION_ID, tmp_path / "out")
    assert (root / "session.json").is_file()
    assert (root / "trust.json").is_file()
    assert (root / "rejected.json").is_file()
    assert (root / "cleanup.json").is_file()
    log = sorted((root / "log").glob("*.json"))
    assert len(log) == 1
    assert log[0].name.startswith("0001-bot_bob-qa")
    h.close()
