"""一个 agent 的 Pact 运行时。

这里只有「收到一条消息怎么办」和「时间到了怎么办」两件事，不含任何传输：
消息怎么进来由 A2A 那一层负责（a2a_server.py），怎么出去由调用方决定（CLI 的 send）。

判定完全复用 `pact_validate`——这一层不新增规则，只补协议外必须有的三件事：
收发双方必须是会话参与者、会话关闭后不再收新消息、同一消息 id 不能重复。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

from . import auth
from .bridge import Bridge
from .db import Store
from .notify import notify_escalation, notify_text

log = logging.getLogger("pact_agent")

# 单条消息上限。内网也不该让一条误发的巨型消息拖住对方。
MAX_MESSAGE_BYTES = 256 * 1024


class Agent:
    """本 agent 的运行时状态与消息处理。"""

    def __init__(
        self,
        store: Store,
        bridge: Bridge,
        agent_id: str = "bot:me",
        webhook_url: str | None = None,
        webhook_format: str = "json",
        webhook_secret: str | None = None,
        sweep_interval: float = 10.0,
        hook: Any | None = None,
    ) -> None:
        self.store = store
        self.bridge = bridge
        self.agent_id = agent_id
        self.webhook_url = webhook_url
        self.webhook_format = webhook_format
        self.webhook_secret = webhook_secret
        self.sweep_interval = sweep_interval
        # 判定通过后把信封交给本地 agent 的钩子（hook.HookRunner）。不设就只写库，
        # 由 agent 自己读 inbox。
        self.hook = hook
        self.sweeper_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    # 收一条消息
    # ------------------------------------------------------------------
    async def accept(self, msg: dict[str, Any], identity: auth.Identity) -> dict[str, Any]:
        """一条进来的消息的全部判定与记录。

        返回回执：`accepted` 表示是否通过，`effective` 是算出来的有效自主度，
        `reasons` 是拒收原因。调用方（A2A 层）把它翻成 Task 状态。
        """
        msg_id = str(msg.get("id", ""))
        if not msg_id:
            return {"error": "消息缺 id"}

        size = len(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
        if size > MAX_MESSAGE_BYTES:
            reasons = [f"消息 {size} 字节，超过上限 {MAX_MESSAGE_BYTES} 字节"]
            self.store.append_message(msg, "rejected", reasons, direction="in")
            return self._rejected(msg_id, reasons)

        if self.store.message_exists(msg_id):
            return self._rejected(msg_id, ["重复的消息 id"])

        reasons = auth.identity_reasons(msg, identity, self.store)
        if reasons:
            self.store.append_message(msg, "rejected", reasons, direction="in")
            return self._rejected(msg_id, reasons)

        session_id = msg.get("session")
        session = self.store.session(session_id) if session_id else None
        if session_id and session is None:
            reasons = [f"会话未登记：{session_id}，先用 register session 登记"]
            self.store.append_message(msg, "rejected", reasons, direction="in")
            return self._rejected(msg_id, reasons)

        if session is not None:
            reasons = self._membership_reasons(msg, session)
            if reasons:
                self.store.append_message(msg, "rejected", reasons, direction="in")
                return self._rejected(msg_id, reasons)

        history = self.store.messages(session_id, only_accepted=True) if session_id else []
        mandates = self.store.mandate_map(session) if session else {}
        # 始终把信任记录交给校验器：没有记录时按 SPEC 第 8 节的保守默认 L1，
        # 而不是跳过信任检查，否则同一套规则会时松时紧。
        trust = self.store.trust_records()
        verdict = self.bridge.verdict_for(msg, session, mandates, history, trust)

        if not verdict.accepted:
            self.store.append_message(msg, "rejected", verdict.reasons, direction="in")
            log.info("拒收 %s：%s", msg_id, "；".join(verdict.reasons))
            return self._rejected(msg_id, verdict.reasons)

        self.store.append_message(msg, "accepted", [], direction="in")
        # 信任记在「我方主人 -> 对端主人 -> 消息类别」上：对方发来的这条原样通过了
        mine = self.store.principal_of_agent(self.agent_id)
        if mine:
            self.store.bump_trust(
                mine, msg.get("on_behalf_of", ""), msg.get("class", "handshake"), kind="sent"
            )
        await self._after_accept(msg, identity)
        # 对方等的是「收没收到、判没判过」，不是「你的 agent 干完活了」，所以只入队不等待
        if self.hook is not None:
            self.hook.submit(msg, verdict.effective)
        return {
            "id": msg_id,
            "accepted": True,
            "reasons": [],
            "effective": verdict.effective,
        }

    @staticmethod
    def _rejected(msg_id: str, reasons: list[str]) -> dict[str, Any]:
        return {"id": msg_id, "accepted": False, "reasons": reasons}

    def _membership_reasons(self, msg: dict[str, Any], session: dict[str, Any]) -> list[str]:
        """协议外检查：收发双方都必须是会话参与者，且会话未关闭。

        收件人可以是 agent（`bot:xxx`）也可以直接是主人（`principal:feishu:ou_xxx`）——
        升级给主人时本来就要写主人，所以两样都认。
        """
        reasons: list[str] = []
        agents = {p.get("agent") for p in session.get("participants", [])}
        principals = {f"principal:{p.get('principal')}" for p in session.get("participants", [])}
        participants = agents | principals
        if msg.get("from") not in participants:
            reasons.append(f"发送方 {msg.get('from')} 不在会话参与者里")
        for recipient in msg.get("to", []):
            if recipient not in participants:
                reasons.append(f"收件人 {recipient} 不在会话参与者里")
        state = session.get("state")
        if state == "closed" and msg.get("type") != "close":
            reasons.append("会话已关闭，不再接受新消息")
        return reasons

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
            except Exception as exc:  # 扫描失败不能让服务退出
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

    def stop(self) -> None:
        """停掉定时扫描（服务本身由调用方关闭）。"""
        if self.sweeper_task and not self.sweeper_task.done():
            self.sweeper_task.cancel()
        self.sweeper_task = None

    def start_background(self) -> None:
        """起后台任务：定时扫描 + 钩子队列。"""
        if self.sweeper_task is None or self.sweeper_task.done():
            self.sweeper_task = asyncio.create_task(self.sweeper())
        if self.hook is not None:
            self.hook.start()

    async def shutdown(self) -> None:
        """优雅停机：停扫描，等钩子把已入队的消息处理完。"""
        self.stop()
        if self.hook is not None:
            await self.hook.drain()
            await self.hook.stop()
