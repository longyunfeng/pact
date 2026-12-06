"""pact-relay 命令行。

  pact-relay serve                     起中继（WebSocket，agent 主动连出）
  pact-relay a2a                       起中继的 A2A 入口（JSON-RPC over HTTP）
  pact-relay admin issue-token         签发令牌
  pact-relay admin trust-set           主人确认后调整信任等级
  pact-relay register card|mandate|session
  pact-relay send                      发一条或多条消息
  pact-relay pull                      拉一次未读就退出（agent 每轮调这个）
  pact-relay listen                    常驻收消息（断线重连，逐行输出 JSON）
  pact-relay trust                     看信任记录
  pact-relay export                    按 SPEC 10.2 导出会话目录
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

from . import auth
from .bridge import Bridge
from .db import Store
from .server import Relay, start

log = logging.getLogger("pact_relay")


# ----------------------------------------------------------------------
# 公共
# ----------------------------------------------------------------------
def resolve_schemas(explicit: str | None) -> Path:
    """找 schemas 目录：显式参数 > PACT_SCHEMAS > 当前目录 > 上一级。"""
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    if os.environ.get("PACT_SCHEMAS"):
        candidates.append(Path(os.environ["PACT_SCHEMAS"]))
    candidates += [Path("schemas"), Path("../schemas"), Path("../../schemas")]
    for path in candidates:
        if (path / "message.schema.json").is_file():
            return path
    raise SystemExit(
        "找不到 schemas 目录。用 --schemas 指定，或在仓库根目录执行，或设置 PACT_SCHEMAS。"
    )


def read_json(path: str) -> Any:
    if path == "-":
        return json.load(sys.stdin)
    return json.loads(Path(path).read_text(encoding="utf-8"))


def open_store(args: argparse.Namespace) -> Store:
    return Store(args.db)


# ----------------------------------------------------------------------
# serve
# ----------------------------------------------------------------------
def cmd_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    store = open_store(args)
    bridge = Bridge(resolve_schemas(args.schemas))
    relay = Relay(
        store,
        bridge,
        webhook_url=args.webhook,
        webhook_format=args.webhook_format,
        webhook_secret=args.webhook_secret,
        sweep_interval=args.sweep_interval,
    )

    async def main() -> None:
        async with await start(relay, args.host, args.port) as server:
            sockets = ", ".join(str(s.getsockname()) for s in server.sockets)
            log.info("pact-relay 已启动：ws://%s（库：%s）", sockets, store.path)
            await asyncio.Future()

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("中继已停止")
    finally:
        store.close()
    return 0


def cmd_a2a(args: argparse.Namespace) -> int:
    """起本 agent 的 A2A 服务：内网里别人按 Agent Card 找到它，直接 SendMessage。"""
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    from .a2a_gateway import create_app

    store = open_store(args)
    bridge = Bridge(resolve_schemas(args.schemas))
    relay = Relay(
        store,
        bridge,
        webhook_url=args.webhook,
        webhook_format=args.webhook_format,
        webhook_secret=args.webhook_secret,
        sweep_interval=args.sweep_interval,
    )
    app = create_app(
        relay,
        args.public_url or f"http://{args.host}:{args.port}",
        agent=args.agent,
    )
    try:
        import uvicorn
    except ImportError as exc:
        raise SystemExit(
            'A2A 服务需要额外依赖：pip install "a2a-sdk[http-server]" fastapi uvicorn'
        ) from exc
    log.info(
        "%s 已启动：http://%s:%s（Agent Card: /.well-known/agent-card.json）",
        args.agent,
        args.host,
        args.port,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


# ----------------------------------------------------------------------
# admin
# ----------------------------------------------------------------------
def cmd_issue_token(args: argparse.Namespace) -> int:
    store = open_store(args)
    raw = auth.issue_token(store, args.principal, args.agent, args.note)
    store.close()
    print(raw)
    print(
        f"# 已签发给 principal={args.principal} agent={args.agent or '(纯主人令牌)'}，"
        "服务端只存了哈希，明文请立刻保存",
        file=sys.stderr,
    )
    return 0


def cmd_revoke_token(args: argparse.Namespace) -> int:
    store = open_store(args)
    ok = store.revoke_token(auth.hash_token(args.token))
    store.close()
    print("已吊销" if ok else "没有这枚令牌")
    return 0 if ok else 1


def cmd_trust_set(args: argparse.Namespace) -> int:
    store = open_store(args)
    store.set_trust(args.principal, args.peer, args.klass, args.level)
    store.close()
    print(f"{args.principal} -> {args.peer} / {args.klass} 设为 {args.level}")
    return 0


def cmd_trust(args: argparse.Namespace) -> int:
    store = open_store(args)
    records = store.trust_records(args.principal)
    store.close()
    print(json.dumps({"records": records}, ensure_ascii=False, indent=2))
    return 0


def cmd_list_tokens(args: argparse.Namespace) -> int:
    store = open_store(args)
    rows = store.tokens()
    store.close()
    if not rows:
        print("还没有签发过令牌")
        return 0
    for row in rows:
        state = "已吊销" if row["revoked"] else "有效"
        print(
            f"{state}  {row['token_hash'][:12]}…  "
            f"principal={row['principal']}  agent={row['agent'] or '(纯主人)'}  "
            f"note={row['note'] or '-'}  签发于 {row['created_at']}"
        )
    return 0


def cmd_escalations(args: argparse.Namespace) -> int:
    store = open_store(args)
    rows = store.escalations(args.state)
    store.close()
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0


# ----------------------------------------------------------------------
# register
# ----------------------------------------------------------------------
def cmd_register(args: argparse.Namespace) -> int:
    store = open_store(args)
    data = read_json(args.file)
    kind = args.kind
    if kind == "card":
        store.put_card(data)
        print(f"已登记名片：{data['agent']}")
    elif kind == "mandate":
        store.put_mandate(data)
        print(f"已登记授权书：{data['id']}（{data['agent']} / {data['principal']}）")
    elif kind == "session":
        store.put_session(data)
        print(f"已登记会话：{data['id']}（state={data.get('state')}）")
    elif kind == "trust":
        records = data.get("records", data) if isinstance(data, dict) else data
        count = store.import_trust(records)
        print(f"已导入 {count} 条信任记录")
    store.close()
    return 0


# ----------------------------------------------------------------------
# export
# ----------------------------------------------------------------------
def cmd_export(args: argparse.Namespace) -> int:
    store = open_store(args)
    root = store.export_session(args.session, args.out)
    store.close()
    files = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())
    print(f"已导出到 {root}")
    for name in files:
        print(f"  {name}")
    return 0


# ----------------------------------------------------------------------
# 客户端：send / pull / listen
# ----------------------------------------------------------------------
def _client_connect(url: str, token: str) -> Any:
    from websockets.asyncio.client import connect

    return connect(url, additional_headers={"Authorization": f"Bearer {token}"})


async def _hello(ws: Any, token: str) -> dict[str, Any]:
    await ws.send(json.dumps({"op": "hello", "token": token}))
    reply = json.loads(await ws.recv())
    if reply.get("op") != "hello_ok":
        raise SystemExit(f"认证失败：{reply.get('reason')}")
    return reply


@contextlib.asynccontextmanager
async def _connect(url: str, token: str) -> Any:
    """连上并握手。连不上就给一句人话，不甩栈——agent 每轮都调，栈太吵。"""
    from websockets.exceptions import WebSocketException

    try:
        async with _client_connect(url, token) as ws:
            hello = await _hello(ws, token)
            print(
                f"# 已连接，身份 {hello['principal']} / {hello.get('agent')}，待补发 {hello['pending']} 条",
                file=sys.stderr,
            )
            yield ws
    except (OSError, asyncio.TimeoutError, WebSocketException) as exc:
        raise SystemExit(f"中继连接失败（{url}）：{exc}") from None


def cmd_send(args: argparse.Namespace) -> int:
    payload = read_json(args.file)
    messages = payload if isinstance(payload, list) else payload.get("messages", [payload])
    if isinstance(payload, dict) and "message" in payload:
        messages = [payload["message"]]

    async def main() -> int:
        exit_code = 0
        async with _connect(args.url, args.token) as ws:
            for msg in messages:
                await ws.send(json.dumps({"op": "send", "message": msg}, ensure_ascii=False))
                while True:
                    reply = json.loads(await ws.recv())
                    if reply.get("op") == "ack" and reply.get("id") == msg.get("id"):
                        break
                    if reply.get("op") == "error":
                        print(json.dumps(reply, ensure_ascii=False))
                        return 1
                print(json.dumps(reply, ensure_ascii=False))
                if not reply.get("accepted"):
                    exit_code = 1
        return exit_code

    return asyncio.run(main())


async def pull_once(ws: Any, wait: float, ack: bool = True) -> list[dict[str, Any]]:
    """在一条已握手的连接上拉一轮，最多等 wait 秒，收到就 ack。"""
    received: list[dict[str, Any]] = []
    deadline = time.monotonic() + wait
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        except asyncio.TimeoutError:
            break
        data = json.loads(raw)
        if data.get("op") == "message":
            message = data["message"]
            received.append(message)
            if ack:
                await ws.send(json.dumps({"op": "ack", "id": message["id"]}))
        elif data.get("op") == "error":
            print(f"# 错误：{data.get('reason')}", file=sys.stderr)
    return received


def cmd_pull(args: argparse.Namespace) -> int:
    """拉一次未读消息就退出，适合 agent 每轮调一次，不用常驻 listen。"""

    async def main() -> int:
        async with _connect(args.url, args.token) as ws:
            received = await pull_once(ws, args.wait, ack=not args.no_ack)
        print(json.dumps({"count": len(received), "messages": received}, ensure_ascii=False))
        return 0

    return asyncio.run(main())


def cmd_listen(args: argparse.Namespace) -> int:
    async def once() -> None:
        async with _client_connect(args.url, args.token) as ws:
            hello = await _hello(ws, args.token)
            print(
                f"# 已连接，身份 {hello['principal']} / {hello.get('agent')}，补发 {hello['pending']} 条",
                file=sys.stderr,
                flush=True,
            )
            async for raw in ws:
                data = json.loads(raw)
                if data.get("op") == "message":
                    print(json.dumps(data["message"], ensure_ascii=False), flush=True)
                    if not args.no_ack:
                        await ws.send(
                            json.dumps({"op": "ack", "id": data["message"]["id"]})
                        )
                elif data.get("op") == "ack_ok":
                    if data.get("trust_suggestion"):
                        print(f"# {data['trust_suggestion']}", file=sys.stderr, flush=True)
                elif data.get("op") == "error":
                    print(f"# 错误：{data.get('reason')}", file=sys.stderr, flush=True)

    async def main() -> int:
        while True:
            try:
                await once()
            except KeyboardInterrupt:
                return 0
            except Exception as exc:
                print(f"# 连接断开：{exc}，2 秒后重连", file=sys.stderr, flush=True)
                await asyncio.sleep(2)

    return asyncio.run(main())


# ----------------------------------------------------------------------
# 参数
# ----------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pact-relay", description="Pact 中继")
    parser.add_argument("--db", default="pact-relay.db", help="SQLite 文件路径")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="起中继")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8787)
    serve.add_argument("--schemas", default=None)
    serve.add_argument("--webhook", default=None, help="escalate 通知地址")
    serve.add_argument("--webhook-format", choices=["json", "feishu"], default="json")
    serve.add_argument("--webhook-secret", default=None, help="飞书机器人加签密钥")
    serve.add_argument(
        "--sweep-interval", type=float, default=10.0, help="扫描会话 TTL 与升级到期的间隔（秒）"
    )
    serve.add_argument("--log-level", default="info")
    serve.set_defaults(func=cmd_serve)

    a2a = sub.add_parser("a2a", help="起本 agent 的 A2A 服务（内网直连，不需要中继）")
    a2a.add_argument("--agent", default="bot:me", help="本 agent 的 ID，写进 Agent Card")
    a2a.add_argument("--host", default="0.0.0.0", help="默认监听所有网卡，内网才连得到")
    a2a.add_argument("--port", type=int, default=8788)
    a2a.add_argument("--public-url", default=None, help="写进 Agent Card 的对外地址")
    a2a.add_argument("--schemas", default=None)
    a2a.add_argument("--webhook", default=None)
    a2a.add_argument("--webhook-format", choices=["json", "feishu"], default="json")
    a2a.add_argument("--webhook-secret", default=None)
    a2a.add_argument("--sweep-interval", type=float, default=10.0)
    a2a.add_argument("--log-level", default="info")
    a2a.set_defaults(func=cmd_a2a)

    admin = sub.add_parser("admin", help="运维命令")
    admin_sub = admin.add_subparsers(dest="admin_command", required=True)
    issue = admin_sub.add_parser("issue-token", help="签发令牌")
    issue.add_argument("--principal", required=True)
    issue.add_argument("--agent", default=None)
    issue.add_argument("--note", default="")
    issue.set_defaults(func=cmd_issue_token)
    revoke = admin_sub.add_parser("revoke-token", help="吊销令牌")
    revoke.add_argument("--token", required=True)
    revoke.set_defaults(func=cmd_revoke_token)
    trust_set = admin_sub.add_parser("trust-set", help="设置信任等级")
    trust_set.add_argument("--principal", required=True)
    trust_set.add_argument("--peer", required=True)
    trust_set.add_argument("--class", dest="klass", required=True)
    trust_set.add_argument("--level", required=True, choices=["L0", "L1", "L2", "L3"])
    trust_set.set_defaults(func=cmd_trust_set)
    list_tokens = admin_sub.add_parser("list-tokens", help="列出已签发的令牌（只显示哈希前缀）")
    list_tokens.set_defaults(func=cmd_list_tokens)
    escalations = admin_sub.add_parser("escalations", help="看待决与已过期的升级")
    escalations.add_argument("--state", default=None, choices=["open", "expired", "decided"])
    escalations.set_defaults(func=cmd_escalations)

    register = sub.add_parser("register", help="登记名片 / 授权书 / 会话 / 信任记录")
    register.add_argument("kind", choices=["card", "mandate", "session", "trust"])
    register.add_argument("--file", required=True)
    register.set_defaults(func=cmd_register)

    trust = sub.add_parser("trust", help="看信任记录")
    trust.add_argument("--principal", default=None)
    trust.set_defaults(func=cmd_trust)

    export = sub.add_parser("export", help="按 SPEC 10.2 导出会话")
    export.add_argument("--session", required=True)
    export.add_argument("--out", default="export")
    export.set_defaults(func=cmd_export)

    send = sub.add_parser("send", help="发消息")
    send.add_argument("--url", default="ws://127.0.0.1:8787")
    send.add_argument("--token", required=True)
    send.add_argument("--file", default="-", help="消息 JSON 文件，- 表示标准输入")
    send.set_defaults(func=cmd_send)

    pull = sub.add_parser("pull", help="拉一次未读就退出（agent 每轮调一次用这个）")
    pull.add_argument("--url", default="ws://127.0.0.1:8787")
    pull.add_argument("--token", required=True)
    pull.add_argument("--wait", type=float, default=0.5, help="最多再等多久（秒）")
    pull.add_argument("--no-ack", action="store_true", help="只打印不确认")
    pull.set_defaults(func=cmd_pull)

    listen = sub.add_parser("listen", help="常驻收消息")
    listen.add_argument("--url", default="ws://127.0.0.1:8787")
    listen.add_argument("--token", required=True)
    listen.add_argument("--no-ack", action="store_true", help="只打印不确认")
    listen.set_defaults(func=cmd_listen)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
