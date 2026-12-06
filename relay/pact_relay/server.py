"""中继服务端：一条 WebSocket 长连接，Agent 主动连出。

连接协议是逐行 JSON：

  客户端 -> 中继
    {"op":"hello","token":"..."}          认证，绑定 Agent 与主人
    {"op":"send","message":{...}}         发一条 Pact 消息，等 ack
    {"op":"ack","id":"<消息 id>"}         收件方确认收到
    {"op":"pull"}                         主动要一次离线补发

  中继 -> 客户端
    {"op":"hello_ok","principal":..,"agent":..,"pending":N}
    {"op":"message","message":{...}}      推来的消息，收件方要回 ack
    {"op":"ack","id":..,"accepted":bool,"reasons":[..],"delivered_to":[..]}
    {"op":"error","reason":"..."}

校验位置在中继：不通过的消息只存档、不转发。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

from websockets.asyncio.server import serve

from . import auth
from .bridge import Bridge
from .db import Store, parse_moment
from .notify import notify_escalation, notify_text

log = logging.getLogger("pact_relay.server")

# 单条消息上限。中继在内网，但一条误发的巨型消息会拖住所有人，先挡住。
MAX_MESSAGE_BYTES = 256 * 1024


class Relay:
    """中继的全部运行时状态与消息处理。"""

    def __init__(
        self,
        store: Store,
        bridge: Bridge,
        webhook_url: str | None = None,
        webhook_format: str = "json",
        webhook_secret: str | None = None,
        sweep_interval: float = 10.0,
    ) -> None:
        self.store = store
        self.bridge = bridge
        self.webhook_url = webhook_url
        self.webhook_format = webhook_format
        self.webhook_secret = webhook_secret
        self.sweep_interval = sweep_interval
        self.connections: dict[str, set[Any]] = {}
        self._lock = asyncio.Lock()
        self.sweeper_task: asyncio.Task[None] | None = None

    def stop(self) -> None:
        """停掉定时扫描（服务本身由调用方关闭）。"""
        if self.sweeper_task and not self.sweeper_task.done():
            self.sweeper_task.cancel()
        self.sweeper_task = None

    # ------------------------------------------------------------------
    # 连接
    # ------------------------------------------------------------------
    async def handler(self, websocket: Any, *_legacy_path: Any) -> None:
        identity: auth.Identity | None = None
        try:
            async for raw in websocket:
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    await self._send(websocket, {"op": "error", "reason": "不是合法 JSON"})
                    continue
                op = data.get("op")

                if op == "hello":
                    identity = await self._hello(websocket, data)
                    continue

                if identity is None:
                    await self._send(websocket, {"op": "error", "reason": "先发 hello 完成认证"})
                    continue

                if op == "send":
                    await self._handle_send(websocket, identity, data)
                elif op == "ack":
                    await self._handle_ack(websocket, identity, data)
                elif op == "pull":
                    await self._flush_pending(websocket, identity)
                elif op == "ping":
                    await self._send(websocket, {"op": "pong"})
                else:
                    await self._send(websocket, {"op": "error", "reason": f"不认识的 op：{op}"})
        except Exception as exc:  # 连接异常只影响这一条连接
            log.info("连接断开：%s", exc)
        finally:
            if identity and identity.agent:
                self._unregister(identity.agent, websocket)

    async def _hello(self, websocket: Any, data: dict[str, Any]) -> auth.Identity | None:
        identity = auth.verify(self.store, data.get("token", ""))
        if identity is None:
            await self._send(websocket, {"op": "error", "reason": "令牌无效或已吊销"})
            return None
        if identity.agent:
            self._register(identity.agent, websocket)
        pending = len(self.store.pending_for(identity.agent)) if identity.agent else 0
        await self._send(
            websocket,
            {
                "op": "hello_ok",
                "principal": identity.principal,
                "agent": identity.agent,
                "pending": pending,
            },
        )
        if identity.agent:
            await self._flush_pending(websocket, identity)
        return identity

    def _register(self, agent: str, websocket: Any) -> None:
        self.connections.setdefault(agent, set()).add(websocket)

    def _unregister(self, agent: str, websocket: Any) -> None:
        conns = self.connections.get(agent)
        if not conns:
            return
        conns.discard(websocket)
        if not conns:
            self.connections.pop(agent, None)

    async def _send(self, websocket: Any, payload: dict[str, Any]) -> None:
        try:
            await websocket.send(json.dumps(payload, ensure_ascii=False))
        except Exception:
            pass

    async def _push(self, agent: str, payload: dict[str, Any]) -> bool:
        """推给某个 Agent 的所有在线连接。返回是否有连接收到了。"""
        conns = list(self.connections.get(agent, ()))
        delivered = False
        for ws in conns:
            try:
                await ws.send(json.dumps(payload, ensure_ascii=False))
                delivered = True
            except Exception:
                self._unregister(agent, ws)
        return delivered

    async def _flush_pending(self, websocket: Any, identity: auth.Identity) -> None:
        if not identity.agent:
            return
        for msg in self.store.pending_for(identity.agent):
            await self._send(websocket, {"op": "message", "message": msg})
            self.store.mark_delivered(msg["id"], identity.agent)
        # 补发完再取一次，避免同一批里 ack 落在中间
        count = len(self.store.pending_for(identity.agent))
        if count:
            log.info("补发后仍有 %s 条未确认：%s", count, identity.agent)

    # ------------------------------------------------------------------
    # 发消息
    # ------------------------------------------------------------------
    async def _handle_send(
        self, websocket: Any, identity: auth.Identity, data: dict[str, Any]
    ) -> None:
        msg = data.get("message")
        if not isinstance(msg, dict):
            await self._send(websocket, {"op": "error", "reason": "message 必须是对象"})
            return

        msg_id = str(msg.get("id", ""))
        if not msg_id:
            await self._send(websocket, {"op": "error", "reason": "消息缺 id"})
            return

        size = len(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
        if size > MAX_MESSAGE_BYTES:
            reasons = [f"消息 {size} 字节，超过上限 {MAX_MESSAGE_BYTES} 字节"]
            self.store.append_message(msg, "rejected", reasons)
            await self._send(
                websocket,
                {"op": "ack", "id": msg_id, "accepted": False, "reasons": reasons, "delivered_to": []},
            )
            return

        if self.store.message_exists(msg_id):
            await self._send(
                websocket,
                {"op": "ack", "id": msg_id, "accepted": False, "reasons": ["重复的消息 id"], "delivered_to": []},
            )
            return

        reasons = auth.identity_reasons(msg, identity, self.store)
        if reasons:
            self.store.append_message(msg, "rejected", reasons)
            await self._send(
                websocket,
                {"op": "ack", "id": msg_id, "accepted": False, "reasons": reasons, "delivered_to": []},
            )
            return

        session_id = msg.get("session")
        session = self.store.session(session_id) if session_id else None
        if session_id and session is None:
            reasons = [f"会话未登记：{session_id}，先用 register session 登记"]
            self.store.append_message(msg, "rejected", reasons)
            await self._send(
                websocket,
                {"op": "ack", "id": msg_id, "accepted": False, "reasons": reasons, "delivered_to": []},
            )
            return

        if session is not None:
            reasons = self._membership_reasons(msg, session)
            if reasons:
                self.store.append_message(msg, "rejected", reasons)
                await self._send(
                    websocket,
                    {"op": "ack", "id": msg_id, "accepted": False, "reasons": reasons, "delivered_to": []},
                )
                return

        history = self.store.messages(session_id, only_accepted=True) if session_id else []
        mandates = self.store.mandate_map(session) if session else {}
        # 始终把信任记录交给校验器：没有记录时按 SPEC 第 8 节的保守默认 L1，
        # 而不是跳过信任检查，否则同一套规则会时松时紧。
        trust = self.store.trust_records()
        verdict = self.bridge.verdict_for(msg, session, mandates, history, trust)

        if not verdict.accepted:
            self.store.append_message(msg, "rejected", verdict.reasons)
            log.info("拒收 %s：%s", msg_id, "；".join(verdict.reasons))
            await self._send(
                websocket,
                {"op": "ack", "id": msg_id, "accepted": False, "reasons": verdict.reasons, "delivered_to": []},
            )
            return

        self.store.append_message(msg, "accepted", [])
        delivered_to = await self._fanout(msg)
        await self._after_accept(msg, identity)
        await self._send(
            websocket,
            {
                "op": "ack",
                "id": msg_id,
                "accepted": True,
                "reasons": [],
                "effective": verdict.effective,
                "delivered_to": delivered_to,
            },
        )

    def _membership_reasons(self, msg: dict[str, Any], session: dict[str, Any]) -> list[str]:
        """中继额外检查：收发双方都必须是会话参与者，且会话未关闭。"""
        reasons: list[str] = []
        participants = {p.get("agent") for p in session.get("participants", [])}
        if msg.get("from") not in participants:
            reasons.append(f"发送方 {msg.get('from')} 不在会话参与者里")
        for recipient in msg.get("to", []):
            if recipient not in participants:
                reasons.append(f"收件人 {recipient} 不在会话参与者里")
        state = session.get("state")
        if state == "closed" and msg.get("type") != "close":
            reasons.append("会话已关闭，不再接受新消息")
        return reasons

    async def _fanout(self, msg: dict[str, Any]) -> list[str]:
        delivered_to: list[str] = []
        for recipient in msg.get("to", []):
            self.store.enqueue(msg["id"], recipient)
            ok = await self._push(recipient, {"op": "message", "message": msg})
            if ok:
                self.store.mark_delivered(msg["id"], recipient)
                delivered_to.append(recipient)
        return delivered_to

    async def _after_accept(self, msg: dict[str, Any], identity: auth.Identity) -> None:
        msg_type = msg.get("type")
        session_id = msg.get("session")

        if msg_type == "escalate":
            self.store.open_escalation(
                msg["id"], session_id or "", msg.get("from", ""), msg.get("deadline")
            )
            asyncio.create_task(
                notify_escalation(
                    self.webhook_url, msg, self.webhook_format, self.webhook_secret
                )
            )
        elif msg_type == "decide":
            replied = msg.get("in_reply_to")
            if replied:
                self.store.close_escalation(replied, identity.principal)
        elif msg_type == "action_done" and session_id:
            # 回滚动作通过后，把对应的临时改动标为已清理；清理完会话才能收口
            cleanup_id = ((msg.get("action") or {}).get("params") or {}).get("cleanup_id")
            if cleanup_id:
                self.store.mark_cleanup_done(session_id, cleanup_id)
        elif msg_type == "close" and session_id:
            await self._close_session(session_id)

    async def _close_session(self, session_id: str) -> None:
        self.store.set_session_state(session_id, "closed")
        summary = self.store.session_summary(session_id)
        body = (
            f"消息 {summary['message_count']} 条（{summary['by_type']}）\n"
            f"已清理：{'、'.join(summary['cleanup_done']) or '无'}\n"
            f"未清理：{'、'.join(summary['cleanup_pending']) or '无'}\n"
            f"未决升级：{'、'.join(summary['open_escalations']) or '无'}\n"
            f"证据标签：{'、'.join(summary['evidence_labels']) or '无'}"
        )
        log.info("会话关闭：%s", session_id)
        await notify_text(
            self.webhook_url,
            f"Pact 会话已关闭：{session_id}",
            body,
            self.webhook_format,
            self.webhook_secret,
        )

    # ------------------------------------------------------------------
    # 定时扫描：会话 TTL、清理收口、升级到期
    # ------------------------------------------------------------------
    async def sweeper(self) -> None:
        while True:
            await asyncio.sleep(self.sweep_interval)
            try:
                await self.sweep()
            except Exception as exc:  # 扫描失败不能让中继退出
                log.warning("定时扫描失败：%s", exc)

    async def sweep(self, moment: datetime | None = None) -> dict[str, list[str]]:
        """推一次会话与升级的时间状态。返回本次处理了哪些对象，便于测试。"""
        now_moment = moment or datetime.now(timezone.utc).astimezone()
        moved: dict[str, list[str]] = {"closing": [], "closed": [], "expired": []}

        for session in self.store.sessions_past_ttl(now_moment):
            session_id = session["id"]
            self.store.set_session_state(session_id, "closing")
            moved["closing"].append(session_id)
            pending = self.store.pending_cleanup(session_id)
            log.info("会话超时进入 closing：%s（未清理 %s）", session_id, pending)
            await notify_text(
                self.webhook_url,
                f"Pact 会话已超时：{session_id}",
                f"已进入 closing，不再接受动作。\n未清理的临时改动：{'、'.join(pending) or '无'}",
                self.webhook_format,
                self.webhook_secret,
            )

        for session in self.store.sessions_closing():
            if self.store.pending_cleanup(session["id"]):
                continue
            await self._close_session(session["id"])
            moved["closed"].append(session["id"])

        for escalation in self.store.escalations_past_deadline(now_moment):
            if self.store.mark_escalation_expired(escalation["msg_id"]):
                moved["expired"].append(escalation["msg_id"])
                log.info("升级已过截止时间：%s", escalation["msg_id"])
                await notify_text(
                    self.webhook_url,
                    f"Pact 升级已过期：{escalation['msg_id']}",
                    f"会话 {escalation['session']}，截止 {escalation['deadline']}，仍未裁决。",
                    self.webhook_format,
                    self.webhook_secret,
                )
        return moved

    # ------------------------------------------------------------------
    # 收件方 ack
    # ------------------------------------------------------------------
    async def _handle_ack(
        self, websocket: Any, identity: auth.Identity, data: dict[str, Any]
    ) -> None:
        msg_id = str(data.get("id", ""))
        if not identity.agent:
            await self._send(websocket, {"op": "error", "reason": "只有 Agent 令牌能确认送达"})
            return
        if not self.store.mark_acked(msg_id, identity.agent):
            await self._send(
                websocket, {"op": "error", "reason": f"没有待确认的投递：{msg_id} -> {identity.agent}"}
            )
            return

        msg = self.store.message(msg_id)
        suggestion = None
        if msg:
            peer = msg.get("on_behalf_of", "")
            suggestion = self.store.bump_trust(
                identity.principal, peer, msg.get("class", "handshake"), kind="sent"
            )
        payload: dict[str, Any] = {"op": "ack_ok", "id": msg_id}
        if suggestion:
            payload["trust_suggestion"] = suggestion
        await self._send(websocket, payload)


async def start(
    relay: Relay,
    host: str = "127.0.0.1",
    port: int = 8787,
    sweep: bool = True,
    **kwargs: Any,
) -> Any:
    """起一个中继。返回 websockets 的 Server，可用 async with 关闭。"""
    server = await serve(relay.handler, host, port, **kwargs)
    if sweep:
        relay.sweeper_task = asyncio.create_task(relay.sweeper())
    return server
