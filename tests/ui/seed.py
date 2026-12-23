"""Runs for the browser tests: recorded investigations replayed by the real executor, and
remediation rows written the way the stage writes them."""

import asyncio
import copy
from concurrent.futures import ThreadPoolExecutor
from typing import cast

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import Engine, make_url

from firebreak.api.worker import RunExecutor, checkpoint_serde
from firebreak.domain.remediation import ProposedAction
from firebreak.harness import ledger, scheduler
from tests.unit.durable import alert, replay, start


def replayed(queue: Engine, pg_url: str, agent: str) -> str:
    """A recorded investigation run to its end; its events are all in the log."""

    async def go() -> str:
        url = make_url(pg_url).set(drivername="postgresql").render_as_string(hide_password=False)
        async with AsyncPostgresSaver.from_conn_string(url, serde=checkpoint_serde()) as saver:
            await saver.setup()
            run = await start(queue, agent)
            outcome = await RunExecutor(queue, saver, replay(agent))(run)
            # What the worker does next: settle the run with what the executor returned
            scheduler.finish(
                queue,
                run.id,
                "w1",
                cast(scheduler.Terminal, outcome["status"]),  # no remediation: never parks
                diagnosis=outcome.get("diagnosis"),
                terminal_reason=outcome.get("terminal_reason"),
            )
            return run.id

    # Playwright's sync API holds this thread's event loop
    with ThreadPoolExecutor(1) as pool:
        # psycopg's async mode needs a selector loop on Windows
        return pool.submit(asyncio.run, go(), loop_factory=asyncio.SelectorEventLoop).result()


def queued(queue: Engine, summary: str | None = None, agent: str = "single-agent") -> str:
    # Baselines have no recording of their own; any recorded alert will do
    raised = copy.deepcopy(
        alert(agent if agent in ("single-agent", "multi-agent") else "single-agent")
    )
    if summary is not None:
        raised["alerts"][0].setdefault("annotations", {})["summary"] = summary
    return scheduler.enqueue(queue, raised, agent)


def waiting(queue: Engine, service: str = "checkout") -> tuple[str, str]:
    """A run parked on a rollback that needs a person; (run id, approval id)."""
    run_id = queued(queue)
    action = ProposedAction.create(
        "rollback_deploy",
        service,
        {"from_version": "1.5.0", "to_version": "1.4.0"},
        'rate(http_errors_total{service="checkout"}[1m]) > 0.05',
        reason="rollback_deploy for checkout: deploy_regression after 1.5.0",
    )
    ledger.propose(queue, run_id, action)
    return run_id, ledger.request_approval(queue, run_id, action.id)
