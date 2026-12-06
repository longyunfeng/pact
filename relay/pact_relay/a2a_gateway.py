"""Pact agent 的 A2A 服务端。

每个 agent 自己跑一份：它就是一个标准 A2A agent，内网里别人按 Agent Card 找到它、
直接 `SendMessage` 过来。传输、JSON-RPC、Agent Card、任务状态全部由官方 `a2a-sdk` 提供，
我们只做 A2A 没有的两件事：

1. 从 A2A 消息里取出 Pact 信封（DataPart，media_type 为 PACT_MEDIA_TYPE）；
2. 交给 `pact_validate` 判定——授权书、自主度、信任记录。

消息以 A2A 请求到达即视为送达，不需要中继、不需要收件箱轮询：Task 状态就是回执。
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.common import ServerCallContextBuilder
from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types import a2a_pb2
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.struct_pb2 import Struct, Value
from starlette.requests import Request

from . import auth
from .db import Store
from .server import Relay

# SPEC 第 10.3 节：Pact 消息作为 A2A Message 的一个 DataPart
PACT_MEDIA_TYPE = "application/vnd.pact.message+json"
# 结果同样用一个 DataPart 回，客户端按 media_type 区分
PACT_VERDICT_MEDIA_TYPE = "application/vnd.pact.verdict+json"
# Agent Card 的 x-pact 扩展
PACT_EXT_URI = "https://github.com/longyunfeng/pact/spec/x-pact/v0"
TOKEN_HEADER = "x-pact-token"

_STATE = a2a_pb2


class TokenContextBuilder(ServerCallContextBuilder):
    """从 HTTP 头里取中继令牌，把身份放进调用上下文。

    令牌模型与 WebSocket 入口完全一致：同一枚令牌，两种接入方式。
    """

    def __init__(self, store: Store) -> None:
        self.store = store

    def build(self, request: Request) -> ServerCallContext:
        token = request.headers.get(TOKEN_HEADER, "")
        identity = auth.verify(self.store, token)
        # SDK 的版本校验从 state["headers"] 里读 A2A-Version，自定义构造器必须把请求头带上，
        # 否则会被当成 0.3 而拒掉 1.0 的调用。
        headers = {k.lower(): v for k, v in request.headers.items()}
        state: dict[str, Any] = {"headers": headers}
        if identity is not None:
            state["principal"] = identity.principal
            state["agent"] = identity.agent
        return ServerCallContext(state=state)


def extract_envelope(message: a2a_pb2.Message) -> dict[str, Any] | None:
    """从 A2A 消息里取出 Pact 信封。

    优先找 media_type 为 PACT_MEDIA_TYPE 的 DataPart；也接受纯文本里的一段 JSON，
    方便用 curl 或简单客户端试。取不到就返回 None，由调用方给出可读的拒收原因。
    """
    for part in message.parts:
        if part.media_type == PACT_MEDIA_TYPE and part.HasField("data"):
            data = part.data
            if data.WhichOneof("kind") == "struct_value":
                return MessageToDict(data.struct_value)
        if part.HasField("text"):
            try:
                data = json.loads(part.text)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(data, dict) and "pact" in data:
                return data
    return None


def _value(data: dict[str, Any]) -> Value:
    """Part.data 是 google.protobuf.Value，装对象时要走 struct_value。"""
    struct = Struct()
    ParseDict(data, struct)
    value = Value()
    value.struct_value.CopyFrom(struct)
    return value


class PactExecutor(AgentExecutor):
    """把 A2A 的 message/send 转成中继的一次处理。"""

    def __init__(self, relay: Relay) -> None:
        self.relay = relay

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id or str(uuid.uuid4())
        context_id = context.context_id or str(uuid.uuid4())
        state = context.call_context.state or {}
        principal = state.get("principal")

        if not principal:
            await self._finish(
                event_queue,
                task_id,
                context_id,
                a2a_pb2.TASK_STATE_AUTH_REQUIRED,
                f"缺少或无效的 {TOKEN_HEADER} 请求头，先用 admin issue-token 领一枚令牌",
            )
            return

        envelope = extract_envelope(context.message)
        if envelope is None:
            await self._finish(
                event_queue,
                task_id,
                context_id,
                a2a_pb2.TASK_STATE_REJECTED,
                f"消息里没有 Pact 信封：需要一个 media_type 为 {PACT_MEDIA_TYPE} 的 DataPart",
            )
            return

        identity = auth.Identity(principal=principal, agent=state.get("agent"))
        result = await self.relay.process(envelope, identity)

        if "error" in result:
            await self._finish(
                event_queue,
                task_id,
                context_id,
                a2a_pb2.TASK_STATE_REJECTED,
                result["error"],
            )
            return

        accepted = bool(result.get("accepted"))
        if accepted:
            text = f"通过，有效自主度 {result.get('effective')}"
        else:
            text = "拒收：" + "；".join(result.get("reasons") or [])
        await self._finish(
            event_queue,
            task_id,
            context_id,
            a2a_pb2.TASK_STATE_COMPLETED if accepted else a2a_pb2.TASK_STATE_REJECTED,
            text,
            {"verdict": {k: result.get(k) for k in ("id", "accepted", "reasons", "effective")}},
        )

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("Pact 消息一经发出不可撤回，只能发 revoke 消息")

    async def _finish(
        self,
        event_queue: EventQueue,
        task_id: str,
        context_id: str,
        state: int,
        text: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        parts = [a2a_pb2.Part(text=text)]
        if data is not None:
            parts.append(
                a2a_pb2.Part(data=_value(data), media_type=PACT_VERDICT_MEDIA_TYPE)
            )
        reply = a2a_pb2.Message(
            message_id=str(uuid.uuid4()),
            role=a2a_pb2.ROLE_AGENT,
            parts=parts,
            context_id=context_id,
            task_id=task_id,
        )
        status = a2a_pb2.TaskStatus(state=state)
        status.message.CopyFrom(reply)
        # SDK 要求先入队 Task，再发状态更新事件，否则任务没有载体
        await event_queue.enqueue_event(
            a2a_pb2.Task(id=task_id, context_id=context_id)
        )
        await event_queue.enqueue_event(
            a2a_pb2.TaskStatusUpdateEvent(
                task_id=task_id, context_id=context_id, status=status
            )
        )


def build_agent_card(
    public_url: str, version: str = "0.1.0", agent: str | None = None
) -> a2a_pb2.AgentCard:
    """自己的 Agent Card。x-pact 扩展说明它接受什么、判什么。"""
    extension = a2a_pb2.AgentExtension(
        uri=PACT_EXT_URI,
        description="接收 Pact 信封，按授权书、自主度与信任记录判定",
        required=False,
    )
    ParseDict(
        {
            "version": "0",
            "validator": "pact-validate",
            "message_media_type": PACT_MEDIA_TYPE,
        },
        extension.params,
    )
    name = agent or "pact-agent"
    return a2a_pb2.AgentCard(
        name=name,
        description=f"{name}：用 A2A 收发 Pact 消息，按授权书、自主度与信任记录判定",
        version=version,
        supported_interfaces=[
            a2a_pb2.AgentInterface(
                url=public_url, protocol_binding="JSONRPC", protocol_version="1.0"
            )
        ],
        capabilities=a2a_pb2.AgentCapabilities(
            streaming=False,
            push_notifications=False,
            extensions=[extension],
        ),
        default_input_modes=[PACT_MEDIA_TYPE, "text/plain"],
        default_output_modes=[PACT_MEDIA_TYPE, "text/plain"],
        skills=[
            a2a_pb2.AgentSkill(
                id="pact-message",
                name="提交 Pact 消息",
                description="把一条 Pact 消息交给中继校验并路由给对方 Agent",
                tags=["pact", "authorization", "trust"],
            )
        ],
    )


def create_app(
    relay: Relay,
    public_url: str = "http://127.0.0.1:8788",
    card: a2a_pb2.AgentCard | None = None,
    agent: str | None = None,
) -> Any:
    """组装一个标准 A2A agent 应用（FastAPI + JSON-RPC）。"""
    import asyncio
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    @asynccontextmanager
    async def lifespan(_app: Any) -> Any:
        # 会话 TTL 与升级到期的扫描：收消息时不判定时间状态，得有人定时推
        task = asyncio.create_task(relay.sweeper())
        try:
            yield
        finally:
            task.cancel()

    agent_card = card or build_agent_card(public_url, agent=agent)
    handler = DefaultRequestHandler(
        agent_executor=PactExecutor(relay),
        task_store=InMemoryTaskStore(),
        agent_card=agent_card,
    )
    app = FastAPI(title=agent or "pact-agent", version="0.1.0", lifespan=lifespan)
    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(agent_card),
        jsonrpc_routes=create_jsonrpc_routes(
            handler, rpc_url="/", context_builder=TokenContextBuilder(relay.store)
        ),
    )
    return app
