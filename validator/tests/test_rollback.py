"""超时后的回滚豁免（SPEC 第 6 节）。

TTL 到期要求“必须回滚”，而“超时后不得再执行动作”会把回滚本身拦掉。
这里固定两条边界：未完成清理项的回滚放行，其它动作照拦。
"""

from __future__ import annotations

from pact_validate import is_pending_rollback

TTL = "2026-12-02T18:15:00+08:00"
AFTER = "2026-12-02T18:50:00+08:00"


def prepare(case, done: bool) -> None:
    case.session["state"] = "running"
    case.session["expires_at"] = TTL
    for item in case.session["cleanup"]:
        item["done"] = done


def rollback_message(case, cleanup_id: str, name: str = "uat.trigger.drop") -> dict:
    """把示例的 m02 改成一次回滚动作。"""
    msg = dict(case.message("m02"))
    msg["id"] = "m02-rollback"
    msg["created_at"] = AFTER
    msg["action"] = {
        "name": name,
        "target": {"env": "uat-west/orders", "account": "app900/1000001"},
        "params": {"cleanup_id": cleanup_id},
    }
    return msg


def test_rollback_of_pending_cleanup_is_allowed_after_ttl(case):
    prepare(case, done=False)
    case.messages = [rollback_message(case, "trg-nimbus-attempt-1to2")]
    verdict = case.run()[0]
    assert verdict.accepted, verdict.reasons


def test_other_action_after_ttl_is_still_rejected(case):
    prepare(case, done=False)
    case.messages = [rollback_message(case, "trg-nimbus-attempt-1to2", name="uat.trigger.create")]
    verdict = case.run()[0]
    assert not verdict.accepted
    assert any("超过时限" in r for r in verdict.reasons)


def test_rollback_of_finished_cleanup_is_rejected(case):
    prepare(case, done=True)
    case.messages = [rollback_message(case, "trg-nimbus-attempt-1to2")]
    verdict = case.run()[0]
    assert not verdict.accepted
    assert any("超过时限" in r for r in verdict.reasons)


def test_rollback_without_cleanup_id_is_rejected(case):
    prepare(case, done=False)
    msg = rollback_message(case, "trg-nimbus-attempt-1to2")
    msg["action"]["params"] = {}
    case.messages = [msg]
    verdict = case.run()[0]
    assert not verdict.accepted


def test_is_pending_rollback_matches_undo_only(case):
    prepare(case, done=False)
    msg = rollback_message(case, "trg-nimbus-attempt-1to2")
    assert is_pending_rollback(msg, case.session)
    # 动作名不是该清理项的 undo
    assert not is_pending_rollback(
        rollback_message(case, "trg-nimbus-attempt-1to2", name="uat.trigger.create"), case.session
    )
    # 清理项已完成
    for item in case.session["cleanup"]:
        item["done"] = True
    assert not is_pending_rollback(msg, case.session)
    # 没有 action
    assert not is_pending_rollback({"id": "x"}, case.session)
