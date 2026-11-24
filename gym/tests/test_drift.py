from dataclasses import dataclass, field

import pytest
from gym_control import drift
from gym_control.drift import measure_drift


@dataclass
class FakeHost:
    t: float = 1_000.0

    def monotonic(self) -> float:
        return self.t

    def time(self) -> float:
        return self.t + 1_700_000_000

    def sleep(self, seconds: float) -> None:
        self.t += seconds


@dataclass
class FakeSession:
    host: FakeHost
    rate: float  # container seconds per host second
    delays: list[float]  # round-trip time of each ask, in order
    closed: bool = False
    asks: int = field(default=0)

    def ask(self) -> dict[str, float]:
        delay = self.delays[self.asks % len(self.delays)]
        self.asks += 1
        self.host.t += delay / 2  # request reaches the container
        reading = {"mono": self.host.t * self.rate, "real": self.host.t * self.rate}
        self.host.t += delay / 2  # answer travels back
        return reading

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> FakeHost:
    h = FakeHost()
    monkeypatch.setattr(drift.time, "monotonic", h.monotonic)
    monkeypatch.setattr(drift.time, "time", h.time)
    return h


def test_a_slow_container_clock_is_measured_precisely(host: FakeHost) -> None:
    session = FakeSession(host, rate=0.903, delays=[0.004])
    result = measure_drift("gw", 30, session, sleep=host.sleep)
    assert result.monotonic_drift_pct == pytest.approx(-9.7, abs=0.05)
    assert not result.acceptable
    assert session.closed


def test_slow_round_trips_do_not_look_like_drift(host: FakeHost) -> None:
    # A healthy clock, but each end has one sluggish answer (the cold start that once looked like
    # 1.5% drift). The fastest round trip per end, stamped at its midpoint, removes the bias.
    session = FakeSession(host, rate=1.0, delays=[0.6, 0.6, 0.005, 0.004, 0.4, 0.006, 0.005])
    result = measure_drift("gw", 30, session, sleep=host.sleep)
    assert abs(result.monotonic_drift_pct) < 0.05
    assert result.acceptable
    assert result.max_round_trip_ms < 10


def test_the_session_is_closed_even_when_the_probe_fails(host: FakeHost) -> None:
    class Broken(FakeSession):
        def ask(self) -> dict[str, float]:
            raise RuntimeError("clock probe exited")

    session = Broken(host, rate=1.0, delays=[0.001])
    with pytest.raises(RuntimeError, match="probe exited"):
        measure_drift("gw", 30, session, sleep=host.sleep)
    assert session.closed
