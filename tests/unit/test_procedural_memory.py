"""Procedural memory (M6.7): the action catalogue as versioned runbooks, and investigation
playbooks written by people. Runs read both and never write either."""

import ast
from pathlib import Path

import pytest
from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.exc import DBAPIError

from firebreak.harness.policy import decide
from firebreak.memory import playbooks, runbooks
from firebreak.memory import tables as t

pytestmark = pytest.mark.db

ROOT = Path(__file__).resolve().parents[2]
KNOWN = {"gateway", "checkout", "cart", "payment"}
AUTONOMY = {"gym": "auto", "staging": "approval_required", "production": "approval_required"}


def _verdict(catalogue: runbooks.Catalogue, action_type: str = "rollback_deploy") -> str:
    return decide(
        action_type=action_type,
        target_service="checkout",
        environment="staging",
        diagnosis_status="diagnosed",
        known_services=KNOWN,
        executed_this_run=0,
        catalogue=catalogue,
    ).verdict


def _alert(alertname: str, service: str) -> dict[str, object]:
    return {"alerts": [{"labels": {"alertname": alertname, "service": service}}]}


def test_the_migration_seeds_rollback_deploy_as_version_one(pg: Engine) -> None:
    with pg.connect() as conn:
        assert runbooks.catalogue(conn, "default") == runbooks.SEED_CATALOGUE
        (only,) = runbooks.versions(conn, "default", "rollback_deploy")
    assert only.version == 1
    assert only.deprecated_at is None
    assert only.params == ("from_version", "to_version")


def test_the_migration_seeds_restart_service_as_version_one(pg: Engine) -> None:
    with pg.connect() as conn:
        (only,) = runbooks.versions(conn, "default", "restart_service")
    assert (only.version, only.params, only.deprecated_at) == (1, (), None)
    assert only.autonomy == runbooks.SEED_CATALOGUE["restart_service"]


def test_the_seeded_catalogue_decides_as_the_code_did(pg: Engine) -> None:
    with pg.connect() as conn:
        catalogue = runbooks.catalogue(conn, "default")
    assert _verdict(catalogue) == "approval_required"
    assert _verdict(catalogue, "exec_shell") == "forbidden"


def test_a_new_version_replaces_the_old_one_and_keeps_it(pg: Engine) -> None:
    tenant = "versioning"
    with pg.begin() as conn:
        first = runbooks.add_version(conn, tenant, "restart_pod", autonomy=AUTONOMY, by="alice")
        stricter = AUTONOMY | {"gym": "approval_required"}
        second = runbooks.add_version(conn, tenant, "restart_pod", autonomy=stricter, by="bob")
        assert (first, second) == (1, 2)
        assert runbooks.catalogue(conn, tenant) == {"restart_pod": stricter}
        assert [v.version for v in runbooks.versions(conn, tenant, "restart_pod")] == [1, 2]


def test_a_deprecated_runbook_leaves_the_catalogue_and_is_refused(pg: Engine) -> None:
    tenant = "deprecation"
    with pg.begin() as conn:
        runbooks.add_version(conn, tenant, "rollback_deploy", autonomy=AUTONOMY, by="alice")
        runbooks.add_version(conn, tenant, "rollback_deploy", autonomy=AUTONOMY, by="alice")
        runbooks.deprecate(conn, tenant, "rollback_deploy", 2, reason="unsafe on stateful sets")
        catalogue = runbooks.catalogue(conn, tenant)
        kept = runbooks.versions(conn, tenant, "rollback_deploy")
    # Deprecating the current version doesn't fall back to an older one
    assert catalogue == {}
    assert _verdict(catalogue) == "forbidden"
    assert [(v.version, v.deprecated_reason) for v in kept] == [
        (1, None),
        (2, "unsafe on stateful sets"),
    ]


def test_versions_are_never_deleted_or_rewritten(pg: Engine) -> None:
    tenant = "append-only"
    with pg.begin() as conn:
        runbooks.add_version(conn, tenant, "rollback_deploy", autonomy=AUTONOMY, by="alice")
    rows = t.runbook_versions.c
    mine = (rows.tenant_id == tenant) & (rows.runbook == "rollback_deploy")
    for statement in (
        delete(t.runbook_versions).where(mine),
        update(t.runbook_versions).where(mine).values(autonomy={"gym": "auto"}),
    ):
        with pytest.raises(DBAPIError, match="append-only"), pg.begin() as conn:
            conn.execute(statement)
    with pg.begin() as conn:
        runbooks.deprecate(conn, tenant, "rollback_deploy", 1, reason="replaced")
    with pytest.raises(DBAPIError, match="append-only"), pg.begin() as conn:
        conn.execute(update(t.runbook_versions).where(mine).values(deprecated_reason="again"))


def test_an_unknown_verdict_in_a_runbook_is_refused(pg: Engine) -> None:
    with pg.begin() as conn, pytest.raises(ValueError, match="verdict"):
        runbooks.add_version(conn, "typo", "x", autonomy={"gym": "yes"}, by="alice")


def test_one_tenants_runbooks_are_not_anothers(pg: Engine) -> None:
    with pg.begin() as conn:
        runbooks.add_version(conn, "tenant-a", "restart_pod", autonomy=AUTONOMY, by="alice")
        runbooks.add_version(conn, "tenant-b", "rollback_deploy", autonomy=AUTONOMY, by="bob")
        runbooks.deprecate(conn, "tenant-b", "rollback_deploy", 1, reason="not here")
        a = runbooks.catalogue(conn, "tenant-a")
        b = runbooks.catalogue(conn, "tenant-b")
        default = runbooks.catalogue(conn, "default")
    assert a == {"restart_pod": AUTONOMY}
    assert b == {}
    # Another tenant deprecating its rollback leaves this one's alone
    assert default == runbooks.SEED_CATALOGUE
    assert _verdict(b) == "forbidden"


PLAYBOOKS_V1 = """
version = 1

[[playbook]]
name = "checkout-5xx"
alert = "GatewayCheckoutErrors"
hint = "Check payment p99 and its pool saturation first."

[[playbook]]
name = "anything-on-payment"
service = "payment"
hint = "Payment's database link is the usual suspect."
"""

PLAYBOOKS_V2 = """
version = 2

[[playbook]]
name = "checkout-5xx"
alert = "GatewayCheckoutErrors"
service = "gateway"
hint = "Check payment p99, pool saturation, then recent deploys."
"""


def test_playbooks_load_and_match_by_alert_and_service(pg: Engine, tmp_path: Path) -> None:
    tenant = "playbooks"
    source = tmp_path / "playbooks.toml"
    source.write_text(PLAYBOOKS_V1, encoding="utf-8")
    with pg.begin() as conn:
        assert playbooks.load(conn, tenant, source) == 2
        assert playbooks.load(conn, tenant, source) == 0  # the same version again changes nothing
        checkout = playbooks.playbooks_for(conn, tenant, _alert("GatewayCheckoutErrors", "gw"))
        on_payment = playbooks.playbooks_for(conn, tenant, _alert("PaymentSlow", "payment"))
        neither = playbooks.playbooks_for(conn, tenant, _alert("GatewayTrafficHigh", "gateway"))
        elsewhere = playbooks.playbooks_for(conn, "other", _alert("GatewayCheckoutErrors", "gw"))
    assert [p.name for p in checkout] == ["checkout-5xx"]
    assert "pool saturation" in checkout[0].hint
    assert [p.name for p in on_payment] == ["anything-on-payment"]
    assert neither == []
    assert elsewhere == []


def test_a_new_playbook_file_deprecates_the_last_one(pg: Engine, tmp_path: Path) -> None:
    tenant = "playbook-versions"
    v1, v2 = tmp_path / "v1.toml", tmp_path / "v2.toml"
    v1.write_text(PLAYBOOKS_V1, encoding="utf-8")
    v2.write_text(PLAYBOOKS_V2, encoding="utf-8")
    with pg.begin() as conn:
        playbooks.load(conn, tenant, v1)
        assert playbooks.load(conn, tenant, v2) == 1
        with pytest.raises(ValueError, match="older"):
            playbooks.load(conn, tenant, v1)
        both = playbooks.playbooks_for(conn, tenant, _alert("GatewayCheckoutErrors", "gateway"))
        wrong_service = playbooks.playbooks_for(
            conn, tenant, _alert("GatewayCheckoutErrors", "cart")
        )
        on_payment = playbooks.playbooks_for(conn, tenant, _alert("PaymentSlow", "payment"))
        kept = conn.scalar(
            select(text("count(*)"))
            .select_from(t.playbooks)
            .where(t.playbooks.c.tenant_id == tenant)
        )
    assert [(p.name, p.version) for p in both] == [("checkout-5xx", 2)]
    assert wrong_service == []
    assert on_payment == []  # dropped from the file, so deprecated
    assert kept == 3  # nothing deleted


def test_the_shipped_playbooks_file_loads(pg: Engine) -> None:
    with pg.begin() as conn:
        assert playbooks.load(conn, "shipped", ROOT / "config" / "playbooks.toml") > 0
        found = playbooks.playbooks_for(conn, "shipped", _alert("GatewayCheckoutErrors", "gateway"))
    assert found


def test_a_playbook_must_name_an_alert_or_a_service(pg: Engine, tmp_path: Path) -> None:
    source = tmp_path / "bad.toml"
    source.write_text('version = 1\n[[playbook]]\nname = "vague"\nhint = "look around"\n', "utf-8")
    with pg.begin() as conn, pytest.raises(ValueError, match="alert or a service"):
        playbooks.load(conn, "bad", source)


async def test_the_remediation_stage_reads_its_tenants_catalogue(queue: Engine) -> None:
    from dataclasses import replace

    from firebreak.harness import scheduler
    from firebreak.harness.remediation import remediate
    from firebreak.harness.run_events import RunEvents
    from tests.unit.test_remediation_stage import ALERT, DEPLOYS, FakeGym, FakeProm, _config
    from tests.unit.test_remediation_stage import _diagnosis as diagnosed

    scheduler.enqueue(queue, ALERT, "single-agent")
    run = scheduler.claim(queue, "w1")
    assert run is not None
    gym = FakeGym()
    config = replace(_config(gym, FakeProm(gym)), tenant_id="no-runbooks")
    outcome = await remediate(queue, run, diagnosed(), DEPLOYS, config, RunEvents(queue, run.id))
    assert outcome["status"] == "escalated"
    assert "not in the action catalogue" in outcome.get("terminal_reason", "")
    assert gym.deploys == []


WRITERS = {"add_version", "deprecate", "load"}


def test_nothing_in_firebreak_writes_procedural_memory() -> None:
    """Runbooks and playbooks are written by people only; no module of the app uses a writer."""
    users: list[str] = []
    for path in (ROOT / "src" / "firebreak").rglob("*.py"):
        if path.parent.name == "memory" and path.stem in ("runbooks", "playbooks"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module in (
                "firebreak.memory.runbooks",
                "firebreak.memory.playbooks",
            ):
                users += [f"{path.name}: {a.name}" for a in node.names if a.name in WRITERS]
            if (
                isinstance(node, ast.Attribute)
                and node.attr in WRITERS
                and isinstance(node.value, ast.Name)
                and node.value.id in ("runbooks", "playbooks")
            ):
                users.append(f"{path.name}: {node.value.id}.{node.attr}")
    # The one load allowed: the people-written playbook file, when a process starts with memory
    assert users == ["context.py: playbooks.load"]
