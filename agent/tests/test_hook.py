"""on-message 钩子：消息判定通过后直接交给本地 agent，不用轮询 inbox。

重点测四件事：只对通过的消息触发、串行保序、钩子失败不影响服务、超时会被终止。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

from pact_agent import auth
from pact_agent.agent import Agent
from pact_agent.bridge import Bridge
from pact_agent.db import Store
from pact_agent.hook import HookRunner

REPO = Path(__file__).resolve().parents[2]
SCHEMAS = REPO / "schemas"
EXAMPLES = REPO / "examples" / "qa-session"
SESSION_ID = "sess-acme-attempt-qa-6-7"


def load(name: str) -> Any:
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def envelope(msg_id: str = "m01", **overrides: Any) -> dict[str, Any]:
    data = dict(load("messages.json")[0])
    data["id"] = msg_id
    data.update(overrides)
    return data


class Rig:
    """一份库 + 一个 agent + 一条钩子。"""

    def __init__(self, tmp_path: Path, script: str, timeout: float = 30.0) -> None:
        self.tmp = tmp_path
        self.store = Store(tmp_path / "agent.db")
        session = load("session.json")
        session["state"] = "running"
        session["expires_at"] = "2099-01-01T00:00:00+08:00"
        self.store.put_session(session)
        for name in ("mandate-alice-backend.json", "mandate-bob-qa.json"):
            self.store.put_mandate(load(name))
        self.store.import_trust(load("trust.json")["records"])
        self.log = tmp_path / "hook.log"
        self.hook = HookRunner([sys.executable, "-c", script], timeout=timeout)
        self.agent = Agent(
            self.store, Bridge(SCHEMAS), agent_id="bot:alice-backend", hook=self.hook
        )
        self.bob = auth.verify(
            self.store, auth.issue_token(self.store, "feishu:ou_bob", "bot:bob-qa")
        )

    def run(self, *messages: dict[str, Any]) -> list[dict[str, Any]]:
        """跑完这些消息并等钩子处理干净。"""

        async def go() -> list[dict[str, Any]]:
            self.agent.start_background()
            results = [await self.agent.accept(m, self.bob) for m in messages]
            await self.hook.drain()
            await self.agent.shutdown()
            return results

        return asyncio.run(go())

    def lines(self) -> list[dict[str, Any]]:
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines() if x]


# 钩子脚本：把 stdin 的信封和环境变量追加到日志文件
RECORD = (
    "import json,os,sys;"
    "msg=json.load(sys.stdin);"
    "open(os.environ['HOOK_LOG'],'a',encoding='utf-8').write(json.dumps({"
    "'id':msg.get('id'),'type':msg.get('type'),"
    "'env_id':os.environ.get('PACT_MESSAGE_ID'),"
    "'env_type':os.environ.get('PACT_TYPE'),"
    "'env_effective':os.environ.get('PACT_EFFECTIVE')},ensure_ascii=False)+'\\n')"
)


def test_accepted_message_reaches_the_hook(tmp_path: Path) -> None:
    rig = Rig(tmp_path, RECORD)
    os.environ["HOOK_LOG"] = str(rig.log)
    try:
        results = rig.run(envelope("m01"))
    finally:
        os.environ.pop("HOOK_LOG", None)
    assert results[0]["accepted"] is True
    rows = rig.lines()
    assert len(rows) == 1
    assert rows[0]["id"] == "m01"
    # 信封走 stdin，判定结果走环境变量
    assert rows[0]["env_id"] == "m01"
    assert rows[0]["env_type"] == "request_action"
    assert rows[0]["env_effective"] == "L3"
    rig.store.close()


def test_rejected_message_does_not_reach_the_hook(tmp_path: Path) -> None:
    rig = Rig(tmp_path, RECORD)
    os.environ["HOOK_LOG"] = str(rig.log)
    try:
        results = rig.run(envelope("spoof-1", **{"from": "bot:alice-backend"}))
    finally:
        os.environ.pop("HOOK_LOG", None)
    assert results[0]["accepted"] is False
    # 被拒的消息不能让本地 agent 动起来
    assert rig.lines() == []
    rig.store.close()


def test_hook_runs_in_arrival_order(tmp_path: Path) -> None:
    rig = Rig(tmp_path, RECORD)
    os.environ["HOOK_LOG"] = str(rig.log)
    try:
        rig.run(envelope("a1"), envelope("a2"), envelope("a3"))
    finally:
        os.environ.pop("HOOK_LOG", None)
    assert [r["id"] for r in rig.lines()] == ["a1", "a2", "a3"]
    rig.store.close()


def test_hook_failure_does_not_break_the_service(tmp_path: Path) -> None:
    """钩子退出码非 0：只记日志，后面的消息照常交给钩子。"""
    script = RECORD + ";sys.exit(3)"
    rig = Rig(tmp_path, script)
    os.environ["HOOK_LOG"] = str(rig.log)
    try:
        results = rig.run(envelope("f1"), envelope("f2"))
    finally:
        os.environ.pop("HOOK_LOG", None)
    assert all(r["accepted"] for r in results)
    # 两条都跑了：第一条失败没有把队列卡死
    assert [r["id"] for r in rig.lines()] == ["f1", "f2"]
    rig.store.close()


def test_hook_timeout_is_killed(tmp_path: Path) -> None:
    """卡住的钩子会被终止，不拖住服务：sleep 30 但 0.4 秒就该结束。"""
    rig = Rig(tmp_path, "import time; time.sleep(30)", timeout=0.4)
    os.environ["HOOK_LOG"] = str(rig.log)
    started = time.monotonic()
    try:
        results = rig.run(envelope("slow-1"))
    finally:
        os.environ.pop("HOOK_LOG", None)
    elapsed = time.monotonic() - started
    assert results[0]["accepted"] is True
    assert elapsed < 10, f"超时的钩子没被终止，耗时 {elapsed:.1f}s"
    rig.store.close()


def test_hook_output_is_echoed_to_the_log(tmp_path: Path, caplog: Any) -> None:
    """钩子说了什么要能在 serve 的日志里看到，否则出问题无从查起。"""
    rig = Rig(tmp_path, "import sys; sys.stdin.read(); print('干完了 m01', flush=True)")
    with caplog.at_level(logging.INFO, logger="pact_agent.hook"):
        results = rig.run(envelope("m01"))
    assert results[0]["accepted"] is True
    assert any("干完了 m01" in r.getMessage() for r in caplog.records)
    rig.store.close()


def test_empty_command_is_rejected() -> None:
    try:
        HookRunner("   ")
    except ValueError as exc:
        assert "不能为空" in str(exc)
    else:
        raise AssertionError("空命令应当被拒绝")


def test_command_is_not_run_through_a_shell() -> None:
    """消息内容不能影响命令本身：命令按 argv 拆分，不走 shell。"""
    rig = HookRunner("python3 -c 'print(1)'")
    assert rig.command == ["python3", "-c", "print(1)"]
