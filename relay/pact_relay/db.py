"""SQLite 存档与状态。

中继是单进程、单文件：令牌、名片、授权书、会话、消息、投递状态、信任记录、
升级待办都放在同一个库里。消息只追加，判定结果与拒收原因一起存档，
便于事后核对“谁在什么时候说了什么、为什么被拦下”。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
  token_hash TEXT PRIMARY KEY,
  principal  TEXT NOT NULL,
  agent      TEXT,
  note       TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  revoked    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS cards (
  agent      TEXT PRIMARY KEY,
  json       TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mandates (
  id         TEXT PRIMARY KEY,
  agent      TEXT NOT NULL,
  principal  TEXT NOT NULL,
  json       TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  id         TEXT PRIMARY KEY,
  json       TEXT NOT NULL,
  state      TEXT NOT NULL DEFAULT 'draft',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
  seq         INTEGER PRIMARY KEY AUTOINCREMENT,
  id          TEXT NOT NULL UNIQUE,
  session     TEXT,
  sender      TEXT NOT NULL,
  principal   TEXT NOT NULL,
  type        TEXT NOT NULL,
  ref         TEXT,
  json        TEXT NOT NULL,
  verdict     TEXT NOT NULL,
  reasons     TEXT NOT NULL DEFAULT '[]',
  created_at  TEXT NOT NULL,
  received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
  msg_id        TEXT NOT NULL,
  recipient     TEXT NOT NULL,
  state         TEXT NOT NULL DEFAULT 'pending',
  attempts      INTEGER NOT NULL DEFAULT 0,
  first_sent_at TEXT,
  acked_at      TEXT,
  PRIMARY KEY (msg_id, recipient)
);

CREATE TABLE IF NOT EXISTS trust (
  principal      TEXT NOT NULL,
  peer_principal TEXT NOT NULL,
  class          TEXT NOT NULL,
  level          TEXT NOT NULL DEFAULT 'L1',
  streak         INTEGER NOT NULL DEFAULT 0,
  sent           INTEGER NOT NULL DEFAULT 0,
  edited         INTEGER NOT NULL DEFAULT 0,
  revoked        INTEGER NOT NULL DEFAULT 0,
  updated_at     TEXT NOT NULL,
  PRIMARY KEY (principal, peer_principal, class)
);

CREATE TABLE IF NOT EXISTS escalations (
  msg_id     TEXT PRIMARY KEY,
  session    TEXT NOT NULL,
  from_agent TEXT NOT NULL,
  state      TEXT NOT NULL DEFAULT 'open',
  decided_by TEXT,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session, seq);
CREATE INDEX IF NOT EXISTS idx_deliveries_recipient ON deliveries(recipient, state);
"""

# SPEC 第 8 节：同类消息连续原样放行 20 次，建议升一级
UPGRADE_STREAK = 20


def now() -> str:
    """本地时区的 RFC 3339 时间，与示例数据保持同一种写法。"""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_moment(value: str) -> datetime:
    """解析 RFC 3339 时间，兼容结尾的 Z。"""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


class Store:
    """中继的全部持久化状态。"""

    def __init__(self, path: str | Path = "pact-relay.db") -> None:
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """给早先建好的库补列，避免升级后必须重建。"""
        columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(escalations)")}
        if "deadline" not in columns:
            self.conn.execute("ALTER TABLE escalations ADD COLUMN deadline TEXT")

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------
    # 令牌：只存哈希
    # ------------------------------------------------------------------
    def add_token(self, token_hash: str, principal: str, agent: str | None, note: str = "") -> None:
        self.conn.execute(
            "INSERT INTO tokens(token_hash, principal, agent, note, created_at) VALUES(?,?,?,?,?)",
            (token_hash, principal, agent, note, now()),
        )

    def token(self, token_hash: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM tokens WHERE token_hash = ? AND revoked = 0", (token_hash,)
        ).fetchone()
        return dict(row) if row else None

    def revoke_token(self, token_hash: str) -> bool:
        cur = self.conn.execute("UPDATE tokens SET revoked = 1 WHERE token_hash = ?", (token_hash,))
        return cur.rowcount > 0

    def tokens(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM tokens ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # 登记：名片、授权书、会话
    # ------------------------------------------------------------------
    def put_card(self, card: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO cards(agent, json, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(agent) DO UPDATE SET json=excluded.json, updated_at=excluded.updated_at",
            (card["agent"], json.dumps(card, ensure_ascii=False, sort_keys=True), now()),
        )

    def put_mandate(self, mandate: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO mandates(id, agent, principal, json, updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET json=excluded.json, updated_at=excluded.updated_at",
            (
                mandate["id"],
                mandate["agent"],
                mandate["principal"],
                json.dumps(mandate, ensure_ascii=False, sort_keys=True),
                now(),
            ),
        )

    def put_session(self, session: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO sessions(id, json, state, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET json=excluded.json, state=excluded.state, updated_at=excluded.updated_at",
            (
                session["id"],
                json.dumps(session, ensure_ascii=False, sort_keys=True),
                session.get("state", "draft"),
                now(),
            ),
        )

    def session(self, session_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT json FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return json.loads(row["json"]) if row else None

    def session_state(self, session_id: str) -> str | None:
        row = self.conn.execute("SELECT state FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return row["state"] if row else None

    def set_session_state(self, session_id: str, state: str) -> None:
        row = self.conn.execute("SELECT json FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if not row:
            return
        data = json.loads(row["json"])
        data["state"] = state
        self.put_session(data)

    def mandate_map(self, session: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
        """返回 {mandate_id: mandate}。给了会话时只取会话参与者的授权书。"""
        rows = self.conn.execute("SELECT id, json FROM mandates").fetchall()
        mandates = {r["id"]: json.loads(r["json"]) for r in rows}
        if session is None:
            return mandates
        wanted = {p.get("mandate") for p in session.get("participants", [])}
        return {k: v for k, v in mandates.items() if k in wanted}

    def principal_of_agent(self, agent: str) -> str | None:
        row = self.conn.execute(
            "SELECT principal FROM mandates WHERE agent = ? ORDER BY updated_at DESC LIMIT 1", (agent,)
        ).fetchone()
        return row["principal"] if row else None

    # ------------------------------------------------------------------
    # 消息
    # ------------------------------------------------------------------
    def append_message(
        self, msg: dict[str, Any], verdict: str, reasons: list[str]
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO messages(id, session, sender, principal, type, ref, json, verdict, reasons, created_at, received_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                msg["id"],
                msg.get("session"),
                msg.get("from", ""),
                msg.get("on_behalf_of", ""),
                msg.get("type", ""),
                msg.get("ref"),
                json.dumps(msg, ensure_ascii=False, sort_keys=True),
                verdict,
                json.dumps(reasons, ensure_ascii=False),
                msg.get("created_at", now()),
                now(),
            ),
        )
        return int(cur.lastrowid or 0)

    def messages(self, session_id: str | None = None, only_accepted: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT json FROM messages"
        params: tuple[Any, ...] = ()
        clauses = []
        if session_id is not None:
            clauses.append("session = ?")
            params += (session_id,)
        if only_accepted:
            clauses.append("verdict = 'accepted'")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY seq"
        return [json.loads(r["json"]) for r in self.conn.execute(sql, params).fetchall()]

    def message(self, msg_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT json FROM messages WHERE id = ?", (msg_id,)).fetchone()
        return json.loads(row["json"]) if row else None

    def message_exists(self, msg_id: str) -> bool:
        row = self.conn.execute("SELECT 1 FROM messages WHERE id = ?", (msg_id,)).fetchone()
        return row is not None

    def rejected_messages(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT id, sender, type, reasons, received_at FROM messages WHERE verdict = 'rejected' ORDER BY seq"
        ).fetchall()
        return [
            {
                "id": r["id"],
                "from": r["sender"],
                "type": r["type"],
                "reasons": json.loads(r["reasons"]),
                "received_at": r["received_at"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 投递：收件方 ack 后才算送达
    # ------------------------------------------------------------------
    def enqueue(self, msg_id: str, recipient: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO deliveries(msg_id, recipient) VALUES(?,?)", (msg_id, recipient)
        )

    def pending_for(self, recipient: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT m.json FROM deliveries d JOIN messages m ON m.id = d.msg_id "
            "WHERE d.recipient = ? AND d.state != 'acked' ORDER BY m.seq",
            (recipient,),
        ).fetchall()
        return [json.loads(r["json"]) for r in rows]

    def mark_delivered(self, msg_id: str, recipient: str) -> None:
        self.conn.execute(
            "UPDATE deliveries SET state = 'delivered', attempts = attempts + 1, "
            "first_sent_at = COALESCE(first_sent_at, ?) WHERE msg_id = ? AND recipient = ? AND state != 'acked'",
            (now(), msg_id, recipient),
        )

    def mark_acked(self, msg_id: str, recipient: str) -> bool:
        cur = self.conn.execute(
            "UPDATE deliveries SET state = 'acked', acked_at = ? WHERE msg_id = ? AND recipient = ? AND state != 'acked'",
            (now(), msg_id, recipient),
        )
        return cur.rowcount > 0

    def delivery_state(self, msg_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT recipient, state, attempts, acked_at FROM deliveries WHERE msg_id = ? ORDER BY recipient",
            (msg_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # 信任：按“我方主人、对端主人、消息类别”计数
    # ------------------------------------------------------------------
    def trust_records(self, principal: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM trust"
        params: tuple[Any, ...] = ()
        if principal:
            sql += " WHERE principal = ?"
            params = (principal,)
        rows = self.conn.execute(sql, params).fetchall()
        return [
            {
                "principal": r["principal"],
                "peer": r["peer_principal"],
                "class": r["class"],
                "level": r["level"],
                "streak": r["streak"],
                "sent": r["sent"],
                "edited": r["edited"],
                "revoked": r["revoked"],
            }
            for r in rows
        ]

    def get_trust(self, principal: str, peer: str, klass: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM trust WHERE principal=? AND peer_principal=? AND class=?",
            (principal, peer, klass),
        ).fetchone()
        if row:
            return dict(row)
        return {
            "principal": principal,
            "peer_principal": peer,
            "class": klass,
            "level": "L1",
            "streak": 0,
            "sent": 0,
            "edited": 0,
            "revoked": 0,
        }

    def set_trust(self, principal: str, peer: str, klass: str, level: str) -> None:
        self.conn.execute(
            "INSERT INTO trust(principal, peer_principal, class, level, updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(principal, peer_principal, class) DO UPDATE SET level=excluded.level, updated_at=excluded.updated_at",
            (principal, peer, klass, level, now()),
        )

    def import_trust(self, records: list[dict[str, Any]]) -> int:
        """导入历史信任记录（换中继、从旧存档迁移时用）。"""
        count = 0
        for r in records:
            self.conn.execute(
                "INSERT INTO trust(principal, peer_principal, class, level, streak, sent, edited, revoked, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(principal, peer_principal, class) DO UPDATE SET "
                "level=excluded.level, streak=excluded.streak, sent=excluded.sent, "
                "edited=excluded.edited, revoked=excluded.revoked, updated_at=excluded.updated_at",
                (
                    r["principal"],
                    r["peer"],
                    r["class"],
                    r.get("level", "L1"),
                    int(r.get("streak", 0)),
                    int(r.get("sent", 0)),
                    int(r.get("edited", 0)),
                    int(r.get("revoked", 0)),
                    now(),
                ),
            )
            count += 1
        return count

    def bump_trust(self, principal: str, peer: str, klass: str, kind: str = "sent") -> str | None:
        """记一次放行。返回升级建议文案（够 20 次才给），否则 None。"""
        current = self.get_trust(principal, peer, klass)
        streak = current["streak"] + 1
        sent = current["sent"] + (1 if kind == "sent" else 0)
        edited = current["edited"] + (1 if kind == "edited" else 0)
        revoked = current["revoked"] + (1 if kind == "revoked" else 0)
        if kind in {"edited", "revoked"}:
            streak = 0
        self.conn.execute(
            "INSERT INTO trust(principal, peer_principal, class, level, streak, sent, edited, revoked, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(principal, peer_principal, class) DO UPDATE SET "
            "streak=excluded.streak, sent=excluded.sent, edited=excluded.edited, "
            "revoked=excluded.revoked, updated_at=excluded.updated_at",
            (
                principal,
                peer,
                klass,
                current["level"],
                streak,
                sent,
                edited,
                revoked,
                now(),
            ),
        )
        if streak >= UPGRADE_STREAK:
            return (
                f"信任建议：{principal} 对 {peer} 的 {klass} 类已连续原样放行 {streak} 次，"
                "可考虑升一级（需主人确认后执行 admin trust-set）"
            )
        return None

    # ------------------------------------------------------------------
    # 升级待办
    # ------------------------------------------------------------------
    def open_escalation(
        self, msg_id: str, session: str, from_agent: str, deadline: str | None = None
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO escalations(msg_id, session, from_agent, state, deadline, created_at) "
            "VALUES(?,?,?,'open',?,?)",
            (msg_id, session, from_agent, deadline, now()),
        )

    def close_escalation(self, msg_id: str, decided_by: str) -> bool:
        cur = self.conn.execute(
            "UPDATE escalations SET state='decided', decided_by=? WHERE msg_id=? AND state='open'",
            (decided_by, msg_id),
        )
        return cur.rowcount > 0

    def mark_escalation_expired(self, msg_id: str) -> bool:
        cur = self.conn.execute(
            "UPDATE escalations SET state='expired' WHERE msg_id=? AND state='open'", (msg_id,)
        )
        return cur.rowcount > 0

    def open_escalations(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM escalations WHERE state IN ('open','expired') ORDER BY created_at"
        ).fetchall()
        return [dict(r) for r in rows]

    def escalations(self, state: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM escalations"
        params: tuple[Any, ...] = ()
        if state:
            sql += " WHERE state = ?"
            params = (state,)
        sql += " ORDER BY created_at"
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------------
    # 会话状态机：TTL 到期、清理完成、汇总
    # ------------------------------------------------------------------
    def all_sessions(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT json FROM sessions ORDER BY updated_at").fetchall()
        return [json.loads(r["json"]) for r in rows]

    def sessions_past_ttl(self, moment: datetime) -> list[dict[str, Any]]:
        """处于 running 但已过 expires_at 的会话。"""
        due = []
        for session in self.all_sessions():
            if session.get("state") != "running":
                continue
            expires = session.get("expires_at")
            if not expires:
                continue
            if parse_moment(expires) <= moment:
                due.append(session)
        return due

    def sessions_closing(self) -> list[dict[str, Any]]:
        return [s for s in self.all_sessions() if s.get("state") == "closing"]

    def escalations_past_deadline(self, moment: datetime) -> list[dict[str, Any]]:
        due = []
        for row in self.conn.execute(
            "SELECT * FROM escalations WHERE state = 'open' AND deadline IS NOT NULL"
        ).fetchall():
            try:
                if parse_moment(row["deadline"]) <= moment:
                    due.append(dict(row))
            except ValueError:
                continue
        return due

    def mark_cleanup_done(self, session_id: str, cleanup_id: str) -> bool:
        """回滚动作通过后，把会话里对应的临时改动标为已清理。"""
        session = self.session(session_id)
        if session is None:
            return False
        changed = False
        for item in session.get("cleanup", []):
            if item.get("id") == cleanup_id and not item.get("done"):
                item["done"] = True
                changed = True
        if changed:
            self.put_session(session)
        return changed

    def pending_cleanup(self, session_id: str) -> list[str]:
        session = self.session(session_id) or {}
        return [c["id"] for c in session.get("cleanup", []) if not c.get("done")]

    def session_summary(self, session_id: str) -> dict[str, Any]:
        """会话关闭时给主人的汇总（SPEC 第 6 节）。"""
        session = self.session(session_id) or {}
        messages = self.messages(session_id)
        by_type: dict[str, int] = {}
        evidence: set[str] = set()
        for msg in messages:
            by_type[msg.get("type", "?")] = by_type.get(msg.get("type", "?"), 0) + 1
            for item in msg.get("evidence", []) or []:
                if isinstance(item, dict) and item.get("label"):
                    evidence.add(item["label"])
        cleanup = session.get("cleanup", [])
        return {
            "session": session_id,
            "state": session.get("state"),
            "message_count": len(messages),
            "by_type": by_type,
            "evidence_labels": sorted(evidence),
            "cleanup_done": [c["id"] for c in cleanup if c.get("done")],
            "cleanup_pending": [c["id"] for c in cleanup if not c.get("done")],
            "open_escalations": [
                e["msg_id"]
                for e in self.escalations()
                if e["session"] == session_id and e["state"] in {"open", "expired"}
            ],
            "rejected_count": self.conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE session = ? AND verdict = 'rejected'",
                (session_id,),
            ).fetchone()["c"],
        }

    # ------------------------------------------------------------------
    # 导出：SPEC 10.2 节的目录结构（v0 用 .json 代替 .yaml，见 README）
    # ------------------------------------------------------------------
    def export_session(self, session_id: str, out_dir: str | Path) -> Path:
        session = self.session(session_id)
        if session is None:
            raise KeyError(f"没有登记过的会话：{session_id}")
        root = Path(out_dir) / session_id
        (root / "log").mkdir(parents=True, exist_ok=True)
        (root / "contracts").mkdir(exist_ok=True)
        (root / "evidence").mkdir(exist_ok=True)

        (root / "session.json").write_text(
            json.dumps(session, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        for mandate in self.mandate_map(session).values():
            (root / f"mandate-{mandate['id']}.json").write_text(
                json.dumps(mandate, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        for contract in session.get("contracts", []):
            (root / "contracts" / f"{contract}.json").write_text(
                json.dumps({"id": contract, "note": "中继只记录引用，正文由契约仓库持有"}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        (root / "cleanup.json").write_text(
            json.dumps(session.get("cleanup", []), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        for index, msg in enumerate(self.messages(session_id), start=1):
            safe_from = msg.get("from", "unknown").replace(":", "_")
            name = f"{index:04d}-{safe_from}-{msg.get('type', 'unknown')}.json"
            (root / "log" / name).write_text(
                json.dumps(msg, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        principals = sorted({p.get("principal", "") for p in session.get("participants", [])})
        records: list[dict[str, Any]] = []
        for principal in principals:
            records.extend(self.trust_records(principal))
        (root / "trust.json").write_text(
            json.dumps({"records": records}, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (root / "rejected.json").write_text(
            json.dumps(self.rejected_messages(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return root
