"""The audit log's hash chain shows any change to what it recorded (D-115)."""

import threading

import pytest
from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.exc import ProgrammingError

from firebreak.api.cli import main
from firebreak.domain.remediation import ProposedAction
from firebreak.harness import audit, db, ledger, scheduler, tenancy, tokens
from tests.unit.durable import alert

pytestmark = pytest.mark.db

E = db.audit_events.c


def _append(engine: Engine, n: int) -> None:
    for i in range(n):
        with engine.begin() as conn:
            audit.append(
                conn, actor="alice", action="test.event", subject=f"s{i}", payload={"i": i}
            )


def _verify(engine: Engine) -> audit.Checked:
    with engine.connect() as conn:
        return audit.verify(conn)


def test_a_clean_chain_verifies(queue: Engine) -> None:
    _append(queue, 5)
    assert _verify(queue) == audit.Checked(5)


@pytest.mark.parametrize(
    "tamper",
    [
        update(db.audit_events).where(E.seq == 3).values(payload='{"i":99}'),
        update(db.audit_events).where(E.seq == 3).values(actor="mallory"),
        delete(db.audit_events).where(E.seq == 3),
        # Rewriting an event and its own hash still breaks the link from the next one
        update(db.audit_events).where(E.seq == 3).values(actor="mallory", hash="f" * 64),
    ],
    ids=["edited-payload", "edited-actor", "deleted", "rehashed"],
)
def test_any_change_is_caught_at_the_first_event_it_breaks(queue: Engine, tamper: object) -> None:
    _append(queue, 5)
    with queue.begin() as conn:
        conn.execute(tamper)  # type: ignore[call-overload]
    checked = _verify(queue)
    assert checked.broken_at in (3, 4)
    assert checked.why


def test_swapping_two_events_is_caught(queue: Engine) -> None:
    _append(queue, 4)
    with queue.begin() as conn:
        conn.execute(update(db.audit_events).where(E.seq == 2).values(seq=-2))
        conn.execute(update(db.audit_events).where(E.seq == 3).values(seq=2))
        conn.execute(update(db.audit_events).where(E.seq == -2).values(seq=3))
    assert _verify(queue).broken_at == 2


def test_writers_at_the_same_time_keep_one_chain(queue: Engine) -> None:
    threads = [threading.Thread(target=_append, args=(queue, 10)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert _verify(queue) == audit.Checked(40)


def test_a_decision_and_its_audit_event_land_together(queue: Engine) -> None:
    run_id = scheduler.enqueue(queue, alert("single-agent"), "single-agent")
    action = ProposedAction.create("restart_service", "payment", {}, "up == 0")
    ledger.propose(queue, run_id, action)
    approval = ledger.request_approval(queue, run_id, action.id)
    with pytest.raises(ledger.ActionChanged):
        ledger.decide(queue, approval, approve=True, by="alice", action_key="not-it")
    with queue.connect() as conn:
        assert conn.scalar(select(db.audit_events.c.seq)) is None  # refused: nothing recorded
    ledger.decide(queue, approval, approve=False, by="alice", reason="wrong service")
    with queue.connect() as conn:
        row = conn.execute(select(db.audit_events)).one()
    assert (row.actor, row.action, row.subject) == ("alice", "approval.rejected", approval)
    assert '"reason":"wrong service"' in row.payload


def test_token_changes_are_audited(queue: Engine) -> None:
    made = tokens.create(queue, user="bob", role="viewer", by="admin-1")
    tokens.revoke(queue, made.id, by="admin-1")
    with queue.connect() as conn:
        rows = conn.execute(select(E.action, E.subject).order_by(E.seq)).all()
    assert [tuple(r) for r in rows] == [("token.created", made.id), ("token.revoked", made.id)]
    assert made.secret not in str(rows)


def test_the_apps_role_can_add_events_but_not_change_or_remove_them(queue: Engine) -> None:
    _append(queue, 1)
    app = tenancy.scoped(queue, "default")
    with app.begin() as conn:
        audit.append(conn, actor="api", action="test.event", subject="s")
    for statement in (
        update(db.audit_events).values(actor="mallory"),
        delete(db.audit_events),
        text("TRUNCATE audit_events"),
    ):
        with pytest.raises(ProgrammingError), app.begin() as conn:
            conn.execute(statement)
    assert _verify(queue) == audit.Checked(2)


def test_the_cli_reports_the_break(
    queue: Engine, pg_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FIREBREAK_DB_URL", pg_url)
    _append(queue, 3)
    assert main(["audit", "verify"]) == 0
    assert "ok: 3 events" in capsys.readouterr().out
    with queue.begin() as conn:
        conn.execute(update(db.audit_events).where(E.seq == 2).values(subject="other"))
    assert main(["audit", "verify"]) == 1
    assert "broken at event 2" in capsys.readouterr().out
