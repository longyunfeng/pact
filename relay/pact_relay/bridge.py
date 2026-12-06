"""校验桥：直接复用 pact_validate.Checker，不另写一套规则。

中继每收到一条消息，就把该会话已存档的消息加上这一条交给 Checker，
取最后一条结论。复杂度随会话长度线性增长，v0 接受这个代价。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import jsonschema
from pact_validate import Checker, Verdict, load_schemas


def _describe(error: jsonschema.ValidationError) -> str:
    path = "/".join(str(p) for p in error.path) or "(根)"
    return f"{path}: {error.message}"


class Bridge:
    """把消息与会话状态翻译成 Checker 的输入。"""

    def __init__(self, schema_dir: str | Path) -> None:
        self.schemas = load_schemas(Path(schema_dir))
        self.message_validator = jsonschema.Draft202012Validator(self.schemas["message"])

    def verdict_for(
        self,
        msg: dict[str, Any],
        session: dict[str, Any] | None,
        mandates: dict[str, dict[str, Any]],
        history: list[dict[str, Any]],
        trust: list[dict[str, Any]] | None,
    ) -> Verdict:
        """history 是不含本条的历史消息，按到达顺序。"""
        if session is None:
            return self._verdict_without_session(msg)
        checker = Checker(session, mandates, [*history, msg], trust)
        verdicts = checker.run(self.message_validator)
        return verdicts[-1]

    def _verdict_without_session(self, msg: dict[str, Any]) -> Verdict:
        """会话外的消息：只查 schema 与自主度上限（SPEC 第 5 节，最高 L1）。"""
        verdict = Verdict(message_id=str(msg.get("id", "?")), msg_type=str(msg.get("type", "?")))
        errors = sorted(self.message_validator.iter_errors(msg), key=lambda e: list(e.path))
        if errors:
            verdict.reject("格式不合规：" + "；".join(_describe(e) for e in errors[:3]))
            return verdict
        if msg.get("autonomy") not in {"L0", "L1"}:
            verdict.reject(
                f"会话外消息的自主度不得高于 L1，声明为 {msg.get('autonomy')}"
            )
        return verdict
