"""Network faults on a single gym edge, through Toxiproxy's control API."""

from typing import Any, Literal

import httpx

type ToxicType = Literal["latency", "timeout", "reset_peer", "bandwidth", "slow_close"]


class ToxiproxyClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8474",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(base_url=base_url, timeout=5.0, transport=transport)

    def proxies(self) -> dict[str, Any]:
        resp = self._http.get("/proxies")
        resp.raise_for_status()
        return resp.json()

    def add_toxic(
        self,
        proxy: str,
        kind: ToxicType,
        attributes: dict[str, int],
        *,
        name: str | None = None,
        stream: Literal["downstream", "upstream"] = "downstream",
        toxicity: float = 1.0,
    ) -> str:
        toxic_name = name or f"{kind}_{stream}"
        resp = self._http.post(
            f"/proxies/{proxy}/toxics",
            json={
                "name": toxic_name,
                "type": kind,
                "stream": stream,
                "toxicity": toxicity,
                "attributes": attributes,
            },
        )
        resp.raise_for_status()
        return toxic_name

    def remove_toxic(self, proxy: str, name: str) -> None:
        self._http.delete(f"/proxies/{proxy}/toxics/{name}").raise_for_status()

    def set_enabled(self, proxy: str, enabled: bool) -> None:
        """A disabled proxy refuses new connections and drops open ones: the store is down."""
        self._http.post(f"/proxies/{proxy}", json={"enabled": enabled}).raise_for_status()

    def reset(self) -> None:
        """Re-enables every proxy and removes every toxic."""
        self._http.post("/reset").raise_for_status()

    def close(self) -> None:
        self._http.close()
