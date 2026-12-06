"""CLI 收消息的测试：pull 一轮、ack 之后不再重复。

agent 每轮调的是 `pact-relay pull`，所以这里只测它依赖的 pull_once：
连上之后拉一轮就返回，收到就 ack，第二轮回 0 条。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from pact_relay import auth
from pact_relay.cli import pull_once

from test_relay import Harness, make_relay, messages, run


def test_pull_returns_queued_then_empty(tmp_path: Path) -> None:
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
            await sender.close()

            ws = await h.client(alice)
            got = await pull_once(ws, wait=1.0)
            assert [m["id"] for m in got] == [msg["id"]]

            # 已经 ack，第二轮什么都没有
            assert await pull_once(ws, wait=0.2) == []
            await ws.close()

    run(scenario())
    assert relay.store.delivery_state(msg["id"])[0]["state"] == "acked"


def test_pull_without_ack_leaves_message_pending(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)
    alice = auth.issue_token(relay.store, "feishu:ou_alice", "bot:alice-backend")
    bob = auth.issue_token(relay.store, "feishu:ou_bob", "bot:bob-qa")
    msg = messages()[0]

    async def scenario() -> None:
        async with Harness(relay) as h:
            sender = await h.client(bob)
            await sender.send(json.dumps({"op": "send", "message": msg}, ensure_ascii=False))
            await sender.recv()
            await sender.close()

            ws = await h.client(alice)
            got = await pull_once(ws, wait=1.0, ack=False)
            assert [m["id"] for m in got] == [msg["id"]]
            await ws.close()

    run(scenario())
    # 没 ack，下次连上还会补发
    assert relay.store.delivery_state(msg["id"])[0]["state"] == "delivered"


def test_pull_times_out_quietly_when_empty(tmp_path: Path) -> None:
    relay = make_relay(tmp_path)
    alice = auth.issue_token(relay.store, "feishu:ou_alice", "bot:alice-backend")

    async def scenario() -> None:
        async with Harness(relay) as h:
            ws = await h.client(alice)
            assert await pull_once(ws, wait=0.2) == []
            await ws.close()

    run(scenario())


def test_pull_once_is_a_coroutine_not_a_loop() -> None:
    """pull_once 必须能在已有事件循环里 await——CLI 之外的调用方要用它。"""
    assert asyncio.iscoroutinefunction(pull_once)
