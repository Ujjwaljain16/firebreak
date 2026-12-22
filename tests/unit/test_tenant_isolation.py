"""One tenant never sees another's memory, through any read path (M6.8).

Row-level security comes with M9; until then every query filters on `tenant_id`, and these
tests hold that line. Each writes the same content to two tenants, so a missing filter shows up
as the other tenant's row coming back.
"""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, delete, select

from firebreak.api import inspector
from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.harness.policy import decide
from firebreak.memory import playbooks, runbooks
from firebreak.memory import tables as t
from firebreak.memory.embeddings import HashingEmbedder
from firebreak.memory.episodes import Outcome, remember
from firebreak.memory.retrieve import candidates, retrieve, text_ranking, vector_ranking
from firebreak.memory.signature import signature
from firebreak.memory.topology import apply_manifest, edges_at, neighbours, observe

pytestmark = pytest.mark.db

NOW = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
EMBEDDER = HashingEmbedder()
ALERT = {"alerts": [{"labels": {"alertname": "GatewayCheckoutSlow", "service": "gateway"}}]}
EVIDENCE = [
    {
        "id": "ev-1",
        "tool": "query_metrics",
        "args": {"promql": "histogram_quantile(0.95, ...)"},
        "summary": {
            "query": "histogram_quantile(0.95, x_bucket)",
            "series": [{"service_name": "payment", "change": {"relative": 9.0}}],
        },
    },
]
AUTONOMY = {"gym": "auto", "staging": "approval_required", "production": "approval_required"}


def _outcome(run_id: str, service: str = "payment", fault: str = "dependency_latency") -> Outcome:
    diagnosis = Diagnosis(
        agent="single-agent",
        status="diagnosed",
        hypotheses=(
            Hypothesis(service=service, fault_class=fault, confidence=0.8, evidence_ids=("ev-1",)),  # type: ignore[arg-type]
        ),
    )
    return Outcome(
        run_id=run_id, alert=ALERT, evidence=EVIDENCE, diagnosis=diagnosis, verdict="verified"
    )


@pytest.fixture
def tenants(pg: Engine) -> Iterator[tuple[str, str]]:
    suffix = uuid.uuid4().hex[:8]
    pair = (f"iso-a-{suffix}", f"iso-b-{suffix}")
    yield pair
    # Runbooks and playbooks are append-only; the session database is thrown away anyway
    with pg.begin() as conn:
        for table in (
            t.memory_episode_runs,
            t.memory_episodes,
            t.topology_edges,
            t.topology_nodes,
        ):
            conn.execute(delete(table).where(table.c.tenant_id.in_(pair)))


def test_retrieval_finds_only_the_tenants_own_episodes(
    pg: Engine, tenants: tuple[str, str]
) -> None:
    a, b = tenants
    sig = signature(ALERT, EVIDENCE)
    (vector,) = EMBEDDER.embed([sig.text()])
    assert vector is not None
    with pg.begin() as conn:
        mine = remember(conn, a, _outcome("run-1"), EMBEDDER, NOW).episode_id
        theirs = remember(conn, b, _outcome("run-1"), EMBEDDER, NOW).episode_id
        found = retrieve(conn, a, sig, EMBEDDER, NOW, include_unverified=True)
        by_text = text_ranking(conn, a, sig.text(), include_unverified=True, limit=None)
        by_vector = vector_ranking(
            conn, a, vector, EMBEDDER.name, include_unverified=True, limit=None
        )
        named = candidates(conn, a, [mine, theirs])
    assert mine != theirs
    assert [f.episode.id for f in found] == [mine]
    assert by_text == [mine]
    assert by_vector == [mine]
    assert set(named) == {mine}


def test_the_write_path_dedups_and_supersedes_within_a_tenant_only(
    pg: Engine, tenants: tuple[str, str]
) -> None:
    a, b = tenants
    with pg.begin() as conn:
        mine = remember(conn, a, _outcome("run-1"), EMBEDDER, NOW)
        # The same run id in another tenant is not "already remembered"
        theirs = remember(conn, b, _outcome("run-1"), EMBEDDER, NOW)
        # The same incident again recurs onto that tenant's own episode
        again = remember(conn, b, _outcome("run-2"), EMBEDDER, NOW)
        # A verified contradiction supersedes only that tenant's episode
        newer = remember(conn, b, _outcome("run-3", "cart", "deploy_regression"), EMBEDDER, NOW)
        e = t.memory_episodes.c
        row = conn.execute(
            select(e.occurrences, e.superseded_by).where(e.id == mine.episode_id)
        ).one()
        links = conn.scalars(
            select(t.memory_episode_runs.c.run_id).where(t.memory_episode_runs.c.tenant_id == a)
        ).all()
    assert (mine.kind, theirs.kind) == ("new", "new")
    assert (again.kind, again.episode_id) == ("recurrence", theirs.episode_id)
    assert newer.kind == "superseding"
    assert (row.occurrences, row.superseded_by) == (1, None)
    assert links == ["run-1"]


def test_the_service_map_is_the_tenants_own(pg: Engine, tenants: tuple[str, str]) -> None:
    a, b = tenants
    mine = {("gateway", "checkout"), ("checkout", "payment")}
    # One call in common, so a filter missing anywhere mixes the two maps
    theirs = {("gateway", "checkout"), ("gateway", "cart")}
    later = NOW + timedelta(hours=1)
    n = t.topology_nodes.c
    with pg.begin() as conn:
        observe(conn, a, mine, NOW)
        observe(conn, b, theirs, NOW)
        around = neighbours(conn, a, "gateway", hops=3, at=NOW)
        nothing = neighbours(conn, a, "cart", hops=3, at=NOW)
        their_edges = edges_at(conn, b, NOW)
        apply_manifest(conn, b, {"gateway": {"owner": "bob"}})
        owner = conn.scalar(select(n.owner).where(n.tenant_id == a, n.service == "gateway"))
        # Another tenant's calls going quiet closes only its own edges
        observe(conn, b, set(), later)
        still_mine = edges_at(conn, a, later)
    assert {(edge.caller, edge.callee) for edge in around} == mine
    assert nothing == []
    assert their_edges == theirs
    assert owner is None
    assert still_mine == mine


def test_the_runbook_catalogue_policy_reads_is_the_tenants_own(
    pg: Engine, tenants: tuple[str, str]
) -> None:
    a, b = tenants
    forbidden = dict.fromkeys(AUTONOMY, "forbidden")
    with pg.begin() as conn:
        runbooks.add_version(conn, a, "restart_pod", autonomy=AUTONOMY, by="alice")
        runbooks.add_version(conn, a, "restart_pod", autonomy=AUTONOMY, by="alice")
        # A newer version elsewhere doesn't hide this tenant's newest
        for _ in range(3):
            runbooks.add_version(conn, b, "restart_pod", autonomy=forbidden, by="bob")
        # Deprecating its version 2 leaves this tenant's version 2 alone
        runbooks.deprecate(conn, b, "restart_pod", 2, reason="not here")
        # Deprecated here, live there: it stays out of this catalogue
        runbooks.add_version(conn, a, "scale_up", autonomy=AUTONOMY, by="alice")
        runbooks.deprecate(conn, a, "scale_up", 1, reason="not here")
        runbooks.add_version(conn, b, "scale_up", autonomy=forbidden, by="bob")
        mine = runbooks.catalogue(conn, a)
        theirs = runbooks.catalogue(conn, b)
        history = runbooks.versions(conn, a, "restart_pod")
        # A tenant with no runbooks gets an empty catalogue, not someone else's
        stranger = runbooks.catalogue(conn, f"{a}-none")
    assert mine == {"restart_pod": AUTONOMY}
    assert theirs == {"restart_pod": forbidden, "scale_up": forbidden}
    assert stranger == {}
    assert [(v.version, v.created_by) for v in history] == [(1, "alice"), (2, "alice")]
    verdict = decide(
        action_type="restart_pod",
        target_service="checkout",
        environment="staging",
        diagnosis_status="diagnosed",
        known_services={"checkout"},
        executed_this_run=0,
        catalogue=mine,
    ).verdict
    assert verdict == "approval_required"


def test_playbooks_are_the_tenants_own(
    pg: Engine, tenants: tuple[str, str], tmp_path: Path
) -> None:
    a, b = tenants
    for version, hint in [(1, "mine"), (2, "theirs")]:
        (tmp_path / f"v{version}.toml").write_text(
            f'version = {version}\n\n[[playbook]]\nname = "checkout-slow"\n'
            f'alert = "GatewayCheckoutSlow"\nhint = "{hint}"\n',
            encoding="utf-8",
        )
    with pg.begin() as conn:
        playbooks.load(conn, b, tmp_path / "v2.toml")
        # Another tenant's newer file neither blocks this older one nor is deprecated by it
        playbooks.load(conn, a, tmp_path / "v1.toml")
        mine = playbooks.playbooks_for(conn, a, ALERT)
        theirs = playbooks.playbooks_for(conn, b, ALERT)
        stranger = playbooks.playbooks_for(conn, f"{a}-none", ALERT)
    assert [(p.version, p.hint) for p in mine] == [(1, "mine")]
    assert [(p.version, p.hint) for p in theirs] == [(2, "theirs")]
    assert stranger == []


def test_the_inspector_joins_only_the_tenants_own_episodes(
    pg: Engine, tenants: tuple[str, str]
) -> None:
    a, b = tenants
    with pg.begin() as conn:
        mine = remember(conn, a, _outcome("run-1"), EMBEDDER, NOW).episode_id
        theirs = remember(conn, b, _outcome("run-1"), EMBEDDER, NOW).episode_id
        joined = inspector.current(conn, a, [mine, theirs])
    assert set(joined) == {mine}
