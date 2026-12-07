"""模拟一个 UAT 订单库：造现场、重放回调、回滚、看状态。

真接系统时这些动作会打到 UAT 的 MySQL；示例里用 SQLite 顶替，
好让「有没有真的改到数据」肉眼可验。
"""

from __future__ import annotations

import sqlite3
import sys

SCHEMA = """
DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS attempts;
DROP TABLE IF EXISTS shipments;
CREATE TABLE orders(order_no TEXT PRIMARY KEY, amount INTEGER, status TEXT);
CREATE TABLE attempts(id INTEGER PRIMARY KEY AUTOINCREMENT, order_no TEXT, status INTEGER);
CREATE TABLE shipments(id INTEGER PRIMARY KEY AUTOINCREMENT, order_no TEXT);
"""

# 支付网关的成功回调：写一条成功尝试，然后触发发货
CALLBACK = """
INSERT INTO attempts(order_no, status) VALUES('ORD-1001', 2);
INSERT INTO shipments(order_no) VALUES('ORD-1001');
"""


def state(conn: sqlite3.Connection) -> str:
    success = conn.execute(
        "SELECT COUNT(*) FROM attempts WHERE order_no='ORD-1001' AND status=2"
    ).fetchone()[0]
    shipped = conn.execute(
        "SELECT COUNT(*) FROM shipments WHERE order_no='ORD-1001'"
    ).fetchone()[0]
    triggers = [
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' ORDER BY name"
        )
    ]
    return f"成功支付记录 {success} 条 ｜ 发货 {shipped} 次 ｜ 触发器 {triggers or '无'}"


def main() -> int:
    cmd, path = sys.argv[1], sys.argv[2]
    conn = sqlite3.connect(path)

    if cmd == "seed":
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO orders VALUES('ORD-1001', 19900, 'paid')")
        conn.execute("INSERT INTO attempts(order_no, status) VALUES('ORD-1001', 2)")
        conn.execute("INSERT INTO shipments(order_no) VALUES('ORD-1001')")
        conn.commit()
        print(f"  现场就绪：{state(conn)}")
        return 0

    if cmd == "replay":
        # 支付网关重发成功回调。一条事务，attempts 被拦就整体回滚，不会多发一次货。
        try:
            conn.executescript("BEGIN;" + CALLBACK + "COMMIT;")
            print(f"  回调重放成功（缺陷复现）：{state(conn)}")
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            print(f"  回调被拦截：{exc} → 未发货")
            print(f"  当前状态：{state(conn)}")
        return 0

    if cmd == "rollback":
        conn.execute(
            "DELETE FROM shipments WHERE id = (SELECT MAX(id) FROM shipments WHERE order_no='ORD-1001')"
        )
        conn.execute(
            "DELETE FROM attempts WHERE id = (SELECT MAX(id) FROM attempts WHERE order_no='ORD-1001' AND status=2)"
        )
        conn.commit()
        print(f"  已回滚到干净状态：{state(conn)}")
        return 0

    if cmd == "state":
        print(f"  {state(conn)}")
        return 0

    raise SystemExit(f"未知命令 {cmd}")


if __name__ == "__main__":
    sys.exit(main())
