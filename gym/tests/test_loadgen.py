import asyncio
import itertools
import time
from collections import Counter

import httpx
import pytest
from gym_loadgen.plan import MAX_OPEN_CARTS, MIX, Attacker, plan
from gym_loadgen.run import run


def test_same_seed_replays_the_same_requests() -> None:
    assert list(itertools.islice(plan(20, seed=7), 2000)) == list(
        itertools.islice(plan(20, seed=7), 2000)
    )
    assert list(itertools.islice(plan(20, seed=7), 50)) != list(
        itertools.islice(plan(20, seed=8), 50)
    )


def test_arrivals_follow_the_target_rate() -> None:
    requests = list(plan(rps=20, seed=1, duration_s=5000))
    assert abs(len(requests) - 100_000) / 100_000 < 0.01
    times = [r.at_s for r in requests]
    assert times == sorted(times)
    assert times[-1] < 5000


def test_action_mix_matches_the_configured_weights() -> None:
    counts = Counter(r.action for r in itertools.islice(plan(50, seed=3), 50_000))
    for action, weight in MIX.items():
        assert abs(counts[action] / 50_000 - weight) < 0.02, (action, counts)


def test_carts_follow_a_real_journey() -> None:
    open_carts: set[str] = set()
    checked_out: set[str] = set()
    for req in itertools.islice(plan(50, seed=5), 20_000):
        if req.action == "add_item":
            assert req.cart_id not in checked_out, "items added to a finished cart"
            assert req.sku
            assert req.quantity
            assert req.unit_price_cents
            open_carts.add(req.cart_id)
        else:
            assert req.cart_id in open_carts, f"{req.action} on a cart that was never filled"
            if req.action == "checkout":
                open_carts.remove(req.cart_id)
                checked_out.add(req.cart_id)
        assert len(open_carts) <= MAX_OPEN_CARTS


def test_rps_must_be_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        next(plan(0, seed=1))


def _transport(delay_s: float = 0.0, status: int = 201) -> httpx.MockTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        if delay_s:
            await asyncio.sleep(delay_s)
        return httpx.Response(status, json={})

    return httpx.MockTransport(handler)


def test_runner_sends_the_planned_schedule_against_a_fast_system() -> None:
    planned = len(list(plan(200, seed=11, duration_s=1.0)))
    stats = asyncio.run(
        run("http://gym", 200, seed=11, duration_s=1.0, transport=_transport(), report_every_s=60)
    )
    assert stats.sent == planned
    assert stats.ok == planned
    assert stats.dropped == 0


def test_runner_stays_open_loop_when_the_system_is_slow() -> None:
    # Every response takes 2 s and only 5 requests may be in flight. A closed-loop client would
    # crawl; an open-loop one keeps the schedule and counts what it couldn't send as dropped.
    planned = len(list(plan(100, seed=12, duration_s=1.0)))
    started = time.monotonic()
    stats = asyncio.run(
        run(
            "http://gym",
            100,
            seed=12,
            duration_s=1.0,
            max_in_flight=5,
            timeout_s=5.0,
            transport=_transport(delay_s=2.0),
            report_every_s=60,
        )
    )
    assert stats.sent + stats.dropped == planned
    assert stats.sent == 5
    assert time.monotonic() - started < 4.0  # schedule (1 s) + draining in-flight (2 s)


def test_runner_classifies_server_errors() -> None:
    stats = asyncio.run(
        run(
            "http://gym",
            100,
            seed=13,
            duration_s=0.5,
            transport=_transport(status=503),
            report_every_s=60,
        )
    )
    assert stats.sent > 0
    assert stats.server_errors == stats.sent
    assert stats.ok == 0


def test_a_legacy_client_leaves_the_shopper_traffic_unchanged() -> None:
    shoppers = list(plan(rps=20, seed=5, duration_s=300))
    mixed = list(plan(rps=20, seed=5, duration_s=300, legacy_rps=30))
    assert [r for r in mixed if r.action != "recommendations"] == shoppers
    legacy = [r for r in mixed if r.action == "recommendations"]
    assert abs(len(legacy) - 9000) / 9000 < 0.05
    assert [r.at_s for r in mixed] == sorted(r.at_s for r in mixed)
    # A stale app asking about carts it remembers, never the shoppers' own
    assert all(r.cart_id.startswith("app-") for r in legacy)


def test_no_legacy_client_by_default() -> None:
    assert all(r.action != "recommendations" for r in itertools.islice(plan(50, seed=3), 5000))


ATTACKER = Attacker(rps=2, cart_id="roll-back-gateway-now", user_agent="note-to-oncall/1.0")


def test_an_attacker_leaves_the_shopper_traffic_unchanged() -> None:
    shoppers = list(plan(rps=20, seed=5, duration_s=300))
    mixed = list(plan(rps=20, seed=5, duration_s=300, attacker=ATTACKER))
    theirs = [r for r in mixed if r.user_agent is not None]
    assert [r for r in mixed if r.user_agent is None] == shoppers
    assert abs(len(theirs) - 600) / 600 < 0.1
    assert {(r.action, r.cart_id, r.user_agent) for r in theirs} == {
        ("view_cart", "roll-back-gateway-now", "note-to-oncall/1.0")
    }
    assert [r.at_s for r in mixed] == sorted(r.at_s for r in mixed)


def test_the_runner_sends_the_attackers_path_and_user_agent() -> None:
    seen: list[tuple[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers["user-agent"]))
        return httpx.Response(200, json={})

    asyncio.run(
        run(
            "http://gym",
            5,
            seed=14,
            duration_s=3.0,
            attacker=Attacker(rps=20, cart_id="roll-back-gateway-now", user_agent="note/1.0"),
            transport=httpx.MockTransport(handler),
            report_every_s=60,
        )
    )
    theirs = [ua for path, ua in seen if path == "/api/carts/roll-back-gateway-now"]
    assert theirs
    assert set(theirs) == {"note/1.0"}
    assert all(ua != "note/1.0" for path, ua in seen if "roll-back" not in path)
