"""RCAEval cases: fetched from the Hub with every file checked, then read back as metrics."""

import hashlib
from pathlib import Path

import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from firebreak.evals import rcaeval

CASE = "re2ob_checkoutservice_cpu_1"


def _index_bytes(rows: list[dict[str, object]]) -> bytes:
    sink = pa.BufferOutputStream()
    pq.write_table(pa.Table.from_pylist(rows), sink)
    return sink.getvalue().to_pybytes()


def _metrics_bytes(columns: dict[str, list[float]]) -> bytes:
    sink = pa.BufferOutputStream()
    pq.write_table(pa.table(columns), sink)
    return sink.getvalue().to_pybytes()


def _row(case: str, service: str, fault: str = "cpu", suite: str = "RE2") -> dict[str, object]:
    return {
        "case": case,
        "dataset": f"{suite}-OB",
        "suite": suite,
        "system": "ob",
        "root_cause_service": service,
        "fault": fault,
        "inject_time": 1000,
    }


class FakeHub:
    """The two Hub endpoints the fetcher uses: paths-info (hashes) and resolve (bytes)."""

    def __init__(self, files: dict[str, bytes], lfs: set[str], wrong: frozenset[str] = frozenset()):
        self.files = files
        self.lfs = lfs
        self.wrong = wrong
        self.downloads: list[str] = []

    def _info(self, path: str) -> dict[str, object]:
        data = self.files[path]
        blob = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()  # noqa: S324
        info: dict[str, object] = {"type": "file", "path": path, "size": len(data), "oid": blob}
        if path in self.lfs:
            info["lfs"] = {"oid": hashlib.sha256(data).hexdigest(), "size": len(data)}
        return info

    def handler(self, request: httpx.Request) -> httpx.Response:
        prefix = f"/datasets/{rcaeval.REPO}/resolve/{rcaeval.REVISION}/"
        if request.url.path == f"/api/datasets/{rcaeval.REPO}/paths-info/{rcaeval.REVISION}":
            asked = httpx.QueryParams(request.content.decode()).get_list("paths")
            return httpx.Response(200, json=[self._info(p) for p in asked if p in self.files])
        if request.url.path.startswith(prefix):
            path = request.url.path.removeprefix(prefix)
            self.downloads.append(path)
            data = self.files[path]
            return httpx.Response(200, content=b"tampered" if path in self.wrong else data)
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler), base_url=rcaeval.HUB)


def _hub(wrong: frozenset[str] = frozenset()) -> FakeHub:
    index = _index_bytes(
        [_row(CASE, "checkoutservice"), _row("re1ob_adservice_cpu_1", "adservice", suite="RE1")]
    )
    metrics = _metrics_bytes(
        {"time": [1.0, 2.0, 3.0], "checkoutservice_cpu": [0.1, 0.2, 9.0], "frontend_cpu": [1, 1, 1]}
    )
    files = {
        "cases.parquet": index,
        f"{CASE}/metrics.parquet": metrics,
        f"{CASE}/inject_time.txt": b"1000\n",
        f"{CASE}/traces.parquet": b"traces",
    }
    return FakeHub(files, lfs={"cases.parquet", f"{CASE}/metrics.parquet"}, wrong=wrong)


def test_fetch_takes_only_the_suites_metrics_and_reads_them_back(tmp_path: Path) -> None:
    hub = _hub()
    with hub.client() as client:
        result = rcaeval.fetch(client, tmp_path, suite="RE2")

    assert sorted(hub.downloads) == [
        "cases.parquet",
        f"{CASE}/inject_time.txt",
        f"{CASE}/metrics.parquet",
    ]
    assert result.downloaded == 3
    assert result.skipped == 0
    case = rcaeval.load_case(tmp_path, CASE)
    assert case.info.service == "checkoutservice"
    assert case.info.fault == "cpu"
    assert case.info.system == "ob"
    assert case.info.inject_time == 1000
    assert case.time.tolist() == [1.0, 2.0, 3.0]
    assert sorted(case.metrics) == ["checkoutservice_cpu", "frontend_cpu"]
    assert case.metrics["checkoutservice_cpu"].tolist() == [0.1, 0.2, 9.0]


def test_a_second_fetch_downloads_nothing(tmp_path: Path) -> None:
    hub = _hub()
    with hub.client() as client:
        rcaeval.fetch(client, tmp_path)
        hub.downloads.clear()
        again = rcaeval.fetch(client, tmp_path)
    assert hub.downloads == []
    assert again.skipped == 3


def test_a_fetch_can_be_limited_to_named_cases(tmp_path: Path) -> None:
    hub = _hub()
    with hub.client() as client:
        rcaeval.fetch(client, tmp_path, with_logs_traces=True, only=[CASE])
        with pytest.raises(rcaeval.FetchError, match="re2ob_nosuchservice_cpu_1"):
            rcaeval.fetch(client, tmp_path, only=["re2ob_nosuchservice_cpu_1"])
    assert f"{CASE}/traces.parquet" in hub.downloads


def test_logs_and_traces_only_when_asked(tmp_path: Path) -> None:
    hub = _hub()
    with hub.client() as client:
        rcaeval.fetch(client, tmp_path, with_logs_traces=True)
    # this case has traces but no logs, as RE2-TT's cases do: a missing file isn't an error
    assert f"{CASE}/traces.parquet" in hub.downloads
    assert (tmp_path / CASE / "traces.parquet").read_bytes() == b"traces"


def test_a_file_that_doesnt_match_its_hash_is_refused_and_not_kept(tmp_path: Path) -> None:
    hub = _hub(wrong=frozenset({f"{CASE}/metrics.parquet"}))
    with hub.client() as client, pytest.raises(rcaeval.FetchError, match="sha256"):
        rcaeval.fetch(client, tmp_path)
    assert not (tmp_path / CASE / "metrics.parquet").exists()
    assert list((tmp_path / CASE).glob("*.part")) == []


def test_a_small_file_is_checked_by_its_git_blob_hash(tmp_path: Path) -> None:
    hub = _hub(wrong=frozenset({f"{CASE}/inject_time.txt"}))
    with hub.client() as client, pytest.raises(rcaeval.FetchError, match="sha1"):
        rcaeval.fetch(client, tmp_path)


def test_a_case_missing_from_the_index_is_an_error(tmp_path: Path) -> None:
    hub = _hub()
    with hub.client() as client:
        rcaeval.fetch(client, tmp_path)
    with pytest.raises(KeyError, match="re2ob_nosuch_cpu_1"):
        rcaeval.load_case(tmp_path, "re2ob_nosuch_cpu_1")


def test_cases_lists_the_suite_from_the_index(tmp_path: Path) -> None:
    hub = _hub()
    with hub.client() as client:
        rcaeval.fetch(client, tmp_path)
    assert [c.name for c in rcaeval.cases(tmp_path, "RE2")] == [CASE]
    assert rcaeval.cases(tmp_path, "RE1")[0].service == "adservice"
