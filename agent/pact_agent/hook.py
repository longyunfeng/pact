"""把判定通过的消息交给本地 agent。

A2A 收消息是请求/响应：对方 POST 过来，本地 `serve` 判定、写库、回 Task 状态。到这里为止
本地 agent 一无所知——它得自己读 `inbox` 才知道有消息。这个模块补上最后一步：判定通过后
直接执行一条本地命令，信封从 stdin 传进去，agent 完全不用轮询。

三条设计约束：

- **不用 shell。** 消息内容永远不参与命令拼接，命令本身由本机运维者给，所以不存在
  「对方发一条消息就能在你的机器上执行代码」的路子。
- **串行。** agent 处理消息有先后依赖（先看到请求，再看到动作结果），所以一条一条跑，
  不并发。代价是一条卡住会拖住后面的，所以有超时。
- **不阻塞回执。** 入队即返回，对方的 Task 状态不等本地 agent 干完活。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
from typing import Any

log = logging.getLogger("pact_agent.hook")

DEFAULT_TIMEOUT = 300.0

# 回显钩子输出时的上限：够看清它做了什么，又不至于把日志淹掉
ECHO_MAX_LINES = 20
ECHO_MAX_CHARS = 2000


def _echo(msg: dict[str, Any], out: bytes) -> None:
    text = out.decode("utf-8", "replace").strip()
    if not text:
        return
    if len(text) > ECHO_MAX_CHARS:
        text = text[:ECHO_MAX_CHARS] + "…（已截断）"
    for line in text.splitlines()[-ECHO_MAX_LINES:]:
        log.info("on-message[%s] %s", msg.get("id"), line)


class HookRunner:
    """一条串行的本地命令队列。"""

    def __init__(self, command: str | list[str], timeout: float = DEFAULT_TIMEOUT) -> None:
        self.command = shlex.split(command) if isinstance(command, str) else list(command)
        if not self.command:
            raise ValueError("on-message 命令不能为空")
        self.timeout = timeout
        self.queue: asyncio.Queue[tuple[dict[str, Any], str | None]] = asyncio.Queue()
        self.task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        self.task = None

    # ------------------------------------------------------------------
    # 投递
    # ------------------------------------------------------------------
    def submit(self, msg: dict[str, Any], effective: str | None = None) -> None:
        """入队即返回，不阻塞 A2A 的回执。"""
        self.queue.put_nowait((msg, effective))

    async def drain(self) -> None:
        """等队列里已入队的全部处理完（测试与优雅停机用）。"""
        await self.queue.join()

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    async def _worker(self) -> None:
        while True:
            msg, effective = await self.queue.get()
            try:
                await self._run(msg, effective)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 钩子出错不能让服务退出
                log.warning("on-message 执行失败（%s）：%s", msg.get("id"), exc)
            finally:
                self.queue.task_done()

    async def _run(self, msg: dict[str, Any], effective: str | None) -> None:
        # 信封走 stdin，判定结果走环境变量：stdin 保持是纯协议消息，agent 好解析
        env = dict(os.environ)
        env.update(
            {
                "PACT_MESSAGE_ID": str(msg.get("id", "")),
                "PACT_SESSION": str(msg.get("session") or ""),
                "PACT_FROM": str(msg.get("from", "")),
                "PACT_TYPE": str(msg.get("type", "")),
                "PACT_EFFECTIVE": str(effective or ""),
            }
        )
        proc = await asyncio.create_subprocess_exec(
            *self.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        payload = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        try:
            out, err = await asyncio.wait_for(proc.communicate(payload), self.timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            log.warning("on-message 超时（%s 秒）已终止：%s", self.timeout, msg.get("id"))
            return
        # 钩子的 stdout 是它自己要说的话（做了什么、判了什么），吞掉的话运维这边
        # 就只剩「已交给本地 agent」，出问题时无从查起。截断后按行回显。
        _echo(msg, out)
        if proc.returncode != 0:
            detail = err.decode("utf-8", "replace").strip()[:400]
            log.warning(
                "on-message 退出码 %s（%s）：%s", proc.returncode, msg.get("id"), detail
            )
        else:
            log.info("on-message 已交给本地 agent：%s", msg.get("id"))
