"""Budget ledger v1: reserve before a call, commit what it really used, refuse past the limit."""

from datetime import UTC, datetime

import pytest
from hypothesis import given
from hypothesis import strategies as st

from firebreak.domain.records import LlmCall
from firebreak.harness.budget import Budget, Limits
from firebreak.harness.model_gateway import BudgetExceeded
from tests.unit.messages_api import Sink


def _call(tokens: int) -> LlmCall:
    return LlmCall(
        at=datetime(2026, 11, 28, tzinfo=UTC),
        profile="p",
        tier="workhorse",
        model="m",
        role="r",
        request_hash="h",
        source="replayed",
        outcome="ok",
        stop_reason="end_turn",
        input_tokens=tokens,
        usage="estimated",
        billing="subscription",
        cost_usd=None,
        latency_ms=1,
    )


# Each step: reserve an estimate, then (if granted) commit the real usage or release unused
steps = st.lists(
    st.tuples(st.integers(1, 5_000), st.integers(0, 5_000), st.booleans()), max_size=40
)


@given(steps=steps, max_calls=st.integers(1, 10), max_tokens=st.integers(1, 20_000))
def test_reservations_never_let_in_flight_work_pass_the_limits(
    steps: list[tuple[int, int, bool]], max_calls: int, max_tokens: int
) -> None:
    budget = Budget(Sink(), Limits(max_calls=max_calls, max_tokens=max_tokens))
    held: list[int] = []
    committed = 0
    for estimate, used, finish_now in steps:
        try:
            budget.reserve(estimate)
        except BudgetExceeded:
            assert budget.calls + len(held) + 1 > max_calls or (
                budget.tokens + sum(held) + estimate > max_tokens
            )
        else:
            held.append(estimate)
            assert budget.calls + len(held) <= max_calls
            assert budget.tokens + sum(held) <= max_tokens
        if finish_now and held:
            estimate = held.pop(0)
            budget.append(_call(min(used, estimate)))  # commit the real usage...
            budget.release(estimate)  # ...and give back the reservation
            committed += 1
    assert budget.calls == committed


def test_a_refused_reservation_says_which_limit() -> None:
    budget = Budget(Sink(), Limits(max_calls=1, max_tokens=1_000))
    budget.reserve(500)
    with pytest.raises(BudgetExceeded, match="model-call budget spent"):
        budget.reserve(10)
    budget.release(500)
    with pytest.raises(BudgetExceeded, match="token budget spent"):
        budget.reserve(2_000)


def test_the_status_warns_when_the_budget_runs_low() -> None:
    budget = Budget(Sink(), Limits(max_calls=10))
    for _ in range(7):
        budget.append(_call(1))
    assert "low" not in budget.status()
    budget.append(_call(1))
    assert "budget low: converge or escalate" in budget.status()


def test_a_resumed_run_keeps_what_it_already_spent() -> None:
    budget = Budget(Sink(), Limits(max_calls=3), prior=[(_call(100), "t1"), (_call(50), "t2")])
    assert (budget.calls, budget.tokens) == (2, 150)
    budget.reserve(1)
    with pytest.raises(BudgetExceeded):
        budget.reserve(1)


def test_a_call_two_dead_attempts_both_sent_is_counted_once() -> None:
    # A live model answers the same request at a different length each time. The second attempt
    # went by the first one's count, so the third must too
    prior = [(_call(100), "t1"), (_call(70), "t1")]
    task = "t1"
    budget = Budget(Sink(), prior=prior, tag=lambda: (1, task))
    assert (budget.calls, budget.tokens) == (0, 0)  # not sent again yet
    budget.append(_call(80))
    assert (budget.calls, budget.tokens) == (1, 100)
    task = "t2"
    assert (budget.calls, budget.tokens) == (1, 100)


def test_a_resumed_run_does_not_get_its_time_back() -> None:
    budget = Budget(Sink(), Limits(max_seconds=100), spent_s=100)
    assert "time budget spent" in (budget.exhausted() or "")
    assert Budget(Sink(), Limits(max_seconds=100), spent_s=50).exhausted() is None


def test_tokens_the_cache_handled_count_towards_the_budget() -> None:
    cached = _call(10).model_copy(
        update={"cache_read_tokens": 700, "cache_write_tokens": 200, "output_tokens": 5}
    )
    budget = Budget(Sink(), Limits(max_tokens=1_000), prior=[(cached, None)])
    assert budget.tokens == 915
    budget.append(cached)
    assert budget.exhausted() == "token budget spent (1,830/1,000)"
