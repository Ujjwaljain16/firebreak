"""BARO and N-Sigma over a case's metrics, and the AC@k / Avg@5 they're scored on."""

import numpy as np
import pytest

from firebreak.baselines import classical
from firebreak.evals import rcaeval

STEADY = [1.0, 1.2, 0.9, 1.1, 1.0, 0.8]


def _windows(after: dict[str, list[float]]) -> tuple[classical.Frame, classical.Frame]:
    normal = {name: np.asarray(STEADY) for name in after}
    return normal, {name: np.asarray(v) for name, v in after.items()}


@pytest.mark.parametrize("method", ["baro", "nsigma"])
def test_the_metric_that_jumps_ranks_first(method: classical.Method) -> None:
    normal, anomal = _windows(
        {
            "frontend_latency": [1.0, 1.1, 1.3, 1.2],
            "cartservice_cpu": [1.0, 9.0, 9.5, 9.2],
            "adservice_mem": [1.1, 0.9, 1.0, 1.2],
        }
    )
    ranked = classical.rank(normal, anomal, method)
    assert ranked[0] == "cartservice_cpu"
    assert classical.services(ranked)[0] == "cartservice"


def test_baro_resists_an_outlier_in_the_normal_period_that_nsigma_doesnt() -> None:
    normal = {
        "a_cpu": np.asarray([1.0, 1.1, 0.9, 1.0, 1.1, 0.9, 1.0, 50.0]),
        "b_cpu": np.asarray([1.0, 1.1, 0.9, 1.0, 1.1, 0.9, 1.0, 1.0]),
    }
    anomal = {"a_cpu": np.asarray([6.0, 5.9]), "b_cpu": np.asarray([2.5, 2.4])}
    # a's spike in the normal period inflates its standard deviation, not its IQR
    assert classical.rank(normal, anomal, "baro")[0] == "a_cpu"
    assert classical.rank(normal, anomal, "nsigma")[0] == "b_cpu"


def test_constant_columns_are_dropped_and_a_flat_case_doesnt_crash() -> None:
    normal = {"a_cpu": np.ones(5), "b_cpu": np.ones(5)}
    anomal = {"a_cpu": np.ones(3), "b_cpu": np.ones(3)}
    assert classical.rank(normal, anomal, "baro") == []
    assert classical.services([]) == []


def test_ties_keep_the_datasets_column_order() -> None:
    # RCAEval sorts stably, so equal scores stay in column order; matching it keeps
    # our numbers comparable with the paper's
    normal = {"z_cpu": np.asarray(STEADY), "a_cpu": np.asarray(STEADY)}
    anomal = {"z_cpu": np.asarray([5.0, 1.0]), "a_cpu": np.asarray([5.0, 1.0])}
    assert classical.rank(normal, anomal, "baro") == ["z_cpu", "a_cpu"]


def test_services_fold_databases_and_keep_first_occurrence() -> None:
    ranked = ["carts-db_cpu", "orders_mem", "carts_latency", "orders_cpu", "user_cpu"]
    assert classical.services(ranked) == ["carts", "orders", "user"]


def test_the_random_floor_is_the_same_for_the_same_seed() -> None:
    normal, anomal = _windows({f"s{i}_cpu": [float(i), 2.0, 3.0, 1.0] for i in range(8)})
    first = classical.rank(normal, anomal, "random", seed=7)
    assert first == classical.rank(normal, anomal, "random", seed=7)
    assert sorted(first) == sorted(normal)


def test_ac_at_k_and_avg_at_5_by_hand() -> None:
    hits = [
        ["a", "b", "c"],  # right at 1
        ["b", "a", "c"],  # right at 2
        ["b", "c", "d", "e", "f"],  # never
        ["c", "d", "a"],  # right at 3
    ]
    answers = ["a", "a", "a", "a"]
    ranks = [rcaeval.hit_rank(r, a) for r, a in zip(hits, answers, strict=True)]
    assert ranks == [1, 2, None, 3]
    assert rcaeval.ac_at(1, ranks) == pytest.approx(0.25)
    assert rcaeval.ac_at(3, ranks) == pytest.approx(0.75)
    # AC@1..5 = .25, .5, .75, .75, .75
    assert rcaeval.avg_at_5(ranks) == pytest.approx(0.6)


def test_windows_match_rcaeval_main() -> None:
    time = np.arange(100, 120, dtype=np.float64)
    metrics = {
        "x_cpu": np.arange(20, dtype=np.float64),
        "x_latency-50": np.zeros(20),
        "x_latency-90": np.full(20, np.inf),
        "x_mem": np.full(20, 3e6),
    }
    info = rcaeval.CaseInfo("c", "RE2-OB", "ob", "x", "cpu", inject_time=110)
    normal, anomal = rcaeval.windows(rcaeval.Case(info, time, metrics), length_rows=4)
    assert normal["x_cpu"].tolist() == [6.0, 7.0, 8.0, 9.0]
    assert anomal["x_cpu"].tolist() == [10.0, 11.0, 12.0, 13.0]
    assert "x_latency-50" not in normal
    # inf -> nan -> forward-filled -> 0 where nothing came before, as RCAEval does
    assert normal["x_latency"].tolist() == [0.0, 0.0, 0.0, 0.0]
    assert normal["x_mem"].tolist() == [3.0] * 4


def test_the_report_cites_the_published_numbers_beside_ours() -> None:
    from firebreak.evals import rcaeval_report

    info = rcaeval.CaseInfo("re2tt_ts-a_cpu_1", "RE2-TT", "tt", "ts-a", "cpu", inject_time=0)
    results = [rcaeval_report.Result(info, "baro", 1), rcaeval_report.Result(info, "nsigma", None)]
    text = rcaeval_report.render("RE2", results, "abc1234", seed=0)
    assert "| Train Ticket | baro | 1 | 1.00 [1.00, 1.00]" in text
    assert "| Train Ticket | nsigma | 1 | 0.00 [0.00, 0.00]" in text
    assert (
        "| Train Ticket | baro, RCAEval README | 0.72 | 0.99 | 1.00 | 0.83 | 0.63 | 0.64 |" in text
    )
