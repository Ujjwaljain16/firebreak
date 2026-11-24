import pytest
from fastapi.testclient import TestClient
from gymkit import BaseFaults, FaultSwitch, create_app

TOKEN = "unit-test-token"


class DemoFaults(BaseFaults):
    slow_ms: int = 0


@pytest.fixture
def switch(monkeypatch: pytest.MonkeyPatch) -> FaultSwitch[DemoFaults]:
    monkeypatch.setenv("GYM_FAULT_TOKEN", TOKEN)
    return FaultSwitch(DemoFaults)


@pytest.fixture
def client(switch: FaultSwitch[DemoFaults]) -> TestClient:
    return TestClient(create_app("demo", switch))


def test_faults_start_cleared(switch: FaultSwitch[DemoFaults]) -> None:
    assert switch.current == DemoFaults()
    assert not any(switch.should_fail() for _ in range(1000))


def test_error_rate_one_always_fails(switch: FaultSwitch[DemoFaults]) -> None:
    switch.current = DemoFaults(error_rate=1.0)
    assert all(switch.should_fail() for _ in range(1000))


@pytest.mark.parametrize("headers", [{}, {"X-Gym-Fault-Token": "wrong"}])
def test_fault_endpoint_rejects_missing_or_wrong_token(
    client: TestClient, switch: FaultSwitch[DemoFaults], headers: dict[str, str]
) -> None:
    assert client.get("/_faults", headers=headers).status_code == 403
    assert client.put("/_faults", json={"error_rate": 1.0}, headers=headers).status_code == 403
    assert switch.current == DemoFaults()


def test_put_replaces_all_flags_with_validated_values(
    client: TestClient, switch: FaultSwitch[DemoFaults]
) -> None:
    auth = {"X-Gym-Fault-Token": TOKEN}
    resp = client.put("/_faults", json={"error_rate": 0.25, "slow_ms": 300}, headers=auth)
    assert resp.status_code == 200
    assert switch.current == DemoFaults(error_rate=0.25, slow_ms=300)

    # An empty body resets every flag; the runner relies on this to clean up
    assert client.put("/_faults", json={}, headers=auth).json() == {"error_rate": 0.0, "slow_ms": 0}


@pytest.mark.parametrize("body", [{"error_rate": 1.5}, {"error_rate": -0.1}, {"slow_ms": "x"}])
def test_invalid_flags_are_rejected_and_leave_state_unchanged(
    client: TestClient, switch: FaultSwitch[DemoFaults], body: dict[str, object]
) -> None:
    switch.current = DemoFaults(error_rate=0.5)
    resp = client.put("/_faults", json=body, headers={"X-Gym-Fault-Token": TOKEN})
    assert resp.status_code == 422
    assert switch.current == DemoFaults(error_rate=0.5)
