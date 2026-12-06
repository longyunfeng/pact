"""中继的端到端测试：起真实 WebSocket 服务，用两个客户端跑示例会话。

这些测试覆盖中继自己的职责（认证、身份绑定、路由、离线补发、ack、存档），
协议规则本身的判定交给 pact_validate 的测试。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.client import connect

from pact_relay import auth
from pact_relay.bridge import Bridge
from pact_relay.db import Store
from pact_relay.server import Relay, start

REPO = Path(__file__).resolve().parents[2]
SCHEMAS = REPO / "schemas"
EXAMPLES = REPO / "examples" / "qa-session"
SESSION_ID = "sess-adyen-attempt-qa-6-7"


def load(name: str) -> Any:
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def seed(store: Store) -> None:
    """把示例会话改成 running 后登记，并导入示例信任记录，供中继测试使用。"""
    session = load("session.json")
    session["state"] = "running"
    store.put_session(session)
    for name in ("mandate-alice-backend.json", "mandate-bob-qa.json"):
        store.put_mandate(load(name))
    store.import_trust(load("trust.json")["records"])


def make_relay(tmp_path: Path) -> Relay:
    store = Store(tmp_path / "relay.db")
    seed(store)
    return Relay(store, Bridge(SCHEMAS))


def messages() -> list[dict[str, Any]]:
    return load("messages.json")


class Harness:
    """起服务、连两个客户端、发消息、断言。"""

    def __init__(self, relay: Relay) -> None:
        self.relay = relay
        self.url = ""

    async def __aenter__(self) -> "Harness":
        self.server = await start(self.relay, "127.0.0.1", 0, sweep=False)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.server.close()
        await self.server.wait_closed()
        # 库连接留给测试断言用，pytest 的 tmp_path 会回收文件

    async def client(self, token: str) -> Any:
        ws = await connect(self.url)
        await ws.send(json.dumps({"op": "hello", "token": token}))
        reply = json.loads(await ws.recv())
        assert reply["op"] == "hello_ok", reply
        return ws


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ----------------------------------------------------------------------
# 令牌
# ----------------------------------------------------------------------
def test_token_is_stored_hashed_only(tmp_path: Path) -> None:
    store = Store(tmp_path / "relay.db")
    raw = auth.issue_token(store, "feishu:ou_alice", "bot:alice-backend")
    dump = (tmp_path / "relay.db").read_bytes()
    assert raw.encode() not in dump
    identity = auth.verify(store, raw)
    assert identity is not None and identity.agent == "bot:alice-backend"
    assert auth.verify(store, raw + "x") is None
    store.revoke_token(auth.hash_token(raw))
    assert auth.verify(store, raw) is None
    store.close()


# ----------------------------------------------------------------------
# 身份
# ----------------------------------------------------------------------
def test_identity_spoof_is_rejected_and_not_forwarded(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)
    bob_token = auth.issue_token(relay.store, "feishu:ou_bob", "bot:bob-qa")
    spoof = dict(messages()[0])
    spoof["id"] = "spoof-1"
    spoof["from"] = "bot:alice-backend"  # 冒充 alice
    spoof["on_behalf_of"] = "feishu:ou_bob"

    async def scenario() -> None:
        async with Harness(relay) as h:
            bob = await h.client(bob_token)
            await bob.send(json.dumps({"op": "send", "message": spoof}, ensure_ascii=False))
            reply = json.loads(await bob.recv())
            assert reply["op"] == "ack" and reply["accepted"] is False
            assert any("身份冒充" in r for r in reply["reasons"])
            await bob.close()

    run(scenario())
    assert any(item["id"] == "spoof-1" for item in relay.store.rejected_messages())
    assert relay.store.message("spoof-1") is not None


# ----------------------------------------------------------------------
# 路由与离线补发
# ----------------------------------------------------------------------
def test_offline_delivery_then_ack(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)
    alice = auth.issue_token(relay.store, "feishu:ou_alice", "bot:alice-backend")
    bob = auth.issue_token(relay.store, "feishu:ou_bob", "bot:bob-qa")
    msg = messages()[0]  # bob -> alice

    async def scenario() -> None:
        async with Harness(relay) as h:
            sender = await h.client(bob)
            await sender.send(json.dumps({"op": "send", "message": msg}, ensure_ascii=False))
            reply = json.loads(await sender.recv())
            assert reply["accepted"] is True, reply
            assert reply["delivered_to"] == []  # alice 不在线
            await sender.close()

            # alice 上线，hello 之后应立刻收到补发
            alice_ws = await h.client(alice)
            pushed = json.loads(await alice_ws.recv())
            assert pushed["op"] == "message"
            assert pushed["message"]["id"] == msg["id"]
            assert relay.store.delivery_state(msg["id"])[0]["state"] == "delivered"

            await alice_ws.send(json.dumps({"op": "ack", "id": msg["id"]}))
            ack = json.loads(await alice_ws.recv())
            assert ack["op"] == "ack_ok"
            assert relay.store.delivery_state(msg["id"])[0]["state"] == "acked"
            await alice_ws.close()

    run(scenario())


def test_rejected_message_is_archived_but_not_forwarded(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)
    alice = auth.issue_token(relay.store, "feishu:ou_alice", "bot:alice-backend")
    bob = auth.issue_token(relay.store, "feishu:ou_bob", "bot:bob-qa")
    bad = dict(messages()[0])
    bad["id"] = "bad-1"
    bad["autonomy"] = "L0"  # 与 request_action 的 handshake 类别不冲突，但会低于会话范围
    bad["ref"] = "not-a-contract-ref"

    async def scenario() -> None:
        async with Harness(relay) as h:
            alice_ws = await h.client(alice)
            bob_ws = await h.client(bob)
            await bob_ws.send(json.dumps({"op": "send", "message": bad}, ensure_ascii=False))
            reply = json.loads(await bob_ws.recv())
            assert reply["accepted"] is False
            assert reply["reasons"]
            assert relay.store.message_exists("bad-1")

            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(alice_ws.recv(), timeout=0.4)
            await bob_ws.close()
            await alice_ws.close()

    run(scenario())


def test_duplicate_message_id_is_rejected(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)
    bob = auth.issue_token(relay.store, "feishu:ou_bob", "bot:bob-qa")
    msg = messages()[0]

    async def scenario() -> None:
        async with Harness(relay) as h:
            ws = await h.client(bob)
            for _ in range(2):
                await ws.send(json.dumps({"op": "send", "message": msg}, ensure_ascii=False))
                reply = json.loads(await ws.recv())
            assert reply["accepted"] is False
            assert reply["reasons"] == ["重复的消息 id"]
            await ws.close()

    run(scenario())


def test_unregistered_session_is_rejected(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)
    bob = auth.issue_token(relay.store, "feishu:ou_bob", "bot:bob-qa")
    msg = dict(messages()[0])
    msg["id"] = "nosess-1"
    msg["session"] = "sess-does-not-exist"

    async def scenario() -> None:
        async with Harness(relay) as h:
            ws = await h.client(bob)
            await ws.send(json.dumps({"op": "send", "message": msg}, ensure_ascii=False))
            reply = json.loads(await ws.recv())
            assert reply["accepted"] is False
            assert any("未登记" in r for r in reply["reasons"])
            await ws.close()

    run(scenario())


# ----------------------------------------------------------------------
# 存档与导出
# ----------------------------------------------------------------------
def test_export_matches_spec_layout(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)
    msg = messages()[0]
    relay.store.append_message(msg, "accepted", [])
    root = relay.store.export_session(SESSION_ID, tmp_path / "out")
    assert (root / "session.json").is_file()
    assert (root / "cleanup.json").is_file()
    assert (root / "trust.json").is_file()
    logs = sorted((root / "log").iterdir())
    assert len(logs) == 1
    assert logs[0].name.endswith("-request_action.json")
    assert (root / "contracts").is_dir()
    relay.store.close()


# ----------------------------------------------------------------------
# 会话状态机：TTL、清理收口、升级到期
# ----------------------------------------------------------------------
def test_session_past_ttl_moves_to_closing(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)  # 示例会话 expires_at 已过期，state 为 running
    session = relay.store.session(SESSION_ID)
    for item in session["cleanup"]:  # 留一条未清理，才停在 closing
        item["done"] = False
    relay.store.put_session(session)

    moved = run(relay.sweep())
    assert moved["closing"] == [SESSION_ID]
    assert moved["closed"] == []
    assert relay.store.session_state(SESSION_ID) == "closing"


def test_session_with_cleanup_done_closes_in_same_sweep(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)  # 示例会话的 cleanup 已全部完成
    moved = run(relay.sweep())
    assert moved["closing"] == [SESSION_ID]
    assert moved["closed"] == [SESSION_ID]
    assert relay.store.session_state(SESSION_ID) == "closed"


def test_rollback_after_ttl_is_accepted_and_closes_session(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)
    session = relay.store.session(SESSION_ID)
    session["state"] = "closing"
    for item in session["cleanup"]:
        item["done"] = False
    relay.store.put_session(session)

    alice = auth.issue_token(relay.store, "feishu:ou_alice", "bot:alice-backend")
    rollback = dict(messages()[1])  # m02：alice 的 action_done
    rollback["id"] = "m02-rollback"
    rollback["created_at"] = "2026-12-02T18:50:00+08:00"  # 超过会话 expires_at
    rollback["action"] = {
        "name": "uat.trigger.drop",
        "target": {"env": "uat-west/orders", "account": "app900/1000001"},
        "params": {"cleanup_id": "trg-pmx-attempt-1to2"},
    }

    async def scenario() -> None:
        async with Harness(relay) as h:
            ws = await h.client(alice)
            await ws.send(json.dumps({"op": "send", "message": rollback}, ensure_ascii=False))
            reply = json.loads(await ws.recv())
            assert reply["accepted"] is True, reply["reasons"]
            await ws.close()

    run(scenario())
    # 回滚通过后，对应的临时改动被标记完成
    assert "trg-pmx-attempt-1to2" not in relay.store.pending_cleanup(SESSION_ID)

    # 还剩一条未清理，会话不能收口
    assert run(relay.sweep())["closed"] == []
    assert relay.store.session_state(SESSION_ID) == "closing"

    relay.store.mark_cleanup_done(SESSION_ID, "trg-stripe-third-order-id")
    assert run(relay.sweep())["closed"] == [SESSION_ID]
    assert relay.store.session_state(SESSION_ID) == "closed"
    summary = relay.store.session_summary(SESSION_ID)
    assert summary["message_count"] == 1
    assert summary["cleanup_pending"] == []


def test_escalation_past_deadline_is_marked_expired(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)
    relay.store.open_escalation(
        "esc-1", SESSION_ID, "bot:bob-qa", "2026-12-01T00:00:00+08:00"
    )
    moved = run(relay.sweep())
    assert moved["expired"] == ["esc-1"]
    assert relay.store.escalations("expired")[0]["msg_id"] == "esc-1"


def test_escalation_without_deadline_is_never_expired(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)
    relay.store.open_escalation("esc-2", SESSION_ID, "bot:bob-qa", None)
    assert run(relay.sweep())["expired"] == []
    assert relay.store.escalations("open")[0]["msg_id"] == "esc-2"


def test_oversize_message_is_rejected(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)
    bob = auth.issue_token(relay.store, "feishu:ou_bob", "bot:bob-qa")
    big = dict(messages()[0])
    big["id"] = "big-1"
    big["text"] = "x" * (256 * 1024 + 10)

    async def scenario() -> None:
        async with Harness(relay) as h:
            ws = await h.client(bob)
            await ws.send(json.dumps({"op": "send", "message": big}, ensure_ascii=False))
            reply = json.loads(await ws.recv())
            assert reply["accepted"] is False
            assert any("超过上限" in r for r in reply["reasons"])
            await ws.close()

    run(scenario())


def test_feishu_signature_is_stable() -> None:
    import base64
    import hashlib
    import hmac

    from pact_relay.notify import feishu_sign

    secret, timestamp = "test-secret", "1700000000"
    expected = base64.b64encode(
        hmac.new(f"{timestamp}\n{secret}".encode(), b"", hashlib.sha256).digest()
    ).decode()
    assert feishu_sign(secret, timestamp) == expected


def test_notice_payload_shape() -> None:
    from pact_relay.notify import build_text_payload

    generic = build_text_payload("标题", "正文", "json", None)
    assert generic["event"] == "pact.notice"
    feishu = build_text_payload("标题", "正文", "feishu", "s")
    assert feishu["msg_type"] == "text"
    assert feishu["sign"] and feishu["timestamp"]
