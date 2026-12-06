"""令牌：接收方签发，服务端只存哈希。

令牌绑定“Agent ID + 主人 ID”，也可以只绑主人（纯主人令牌，用于以人的身份
发 decide、跑 admin 命令）。明文只在签发那一刻出现一次。
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from typing import Any

from .db import Store

TOKEN_PREFIX = "pact_"


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def issue_token(
    store: Store, principal: str, agent: str | None = None, note: str = ""
) -> str:
    """签发一枚令牌，返回明文。库中只有哈希。"""
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    store.add_token(hash_token(raw), principal, agent, note)
    return raw


@dataclass
class Identity:
    """一次连接认证通过后的身份。"""

    principal: str
    agent: str | None = None

    @property
    def is_agent(self) -> bool:
        return bool(self.agent)


def verify(store: Store, raw: str) -> Identity | None:
    """校验令牌。未登记或已吊销都返回 None。"""
    if not raw:
        return None
    row = store.token(hash_token(raw))
    if row is None:
        return None
    return Identity(principal=row["principal"], agent=row["agent"])


def identity_reasons(msg: dict[str, Any], identity: Identity, store: Store) -> list[str]:
    """消息的 from / on_behalf_of 必须与令牌一致，否则算身份冒充。"""
    reasons: list[str] = []
    claimed_principal = msg.get("on_behalf_of")
    claimed_agent = msg.get("from")

    if claimed_principal != identity.principal:
        reasons.append(
            f"身份冒充：令牌属于 {identity.principal}，消息声明的 on_behalf_of 是 {claimed_principal}"
        )
        return reasons

    if identity.agent:
        if claimed_agent != identity.agent:
            reasons.append(
                f"身份冒充：令牌绑定 Agent {identity.agent}，消息声明的 from 是 {claimed_agent}"
            )
        return reasons

    # 纯主人令牌：只能代表自己名下已登记授权书的 Agent 发言，或者以主人本人身份发言
    claimed = claimed_agent or ""
    if claimed == f"principal:{identity.principal}":
        return reasons
    owner = store.principal_of_agent(claimed)
    if owner != identity.principal:
        reasons.append(
            f"身份冒充：{claimed} 不在 {identity.principal} 名下，纯主人令牌不能代其发言"
        )
    return reasons
