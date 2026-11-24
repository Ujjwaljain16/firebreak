"""In-process faults, through each service's token-guarded /_faults endpoint."""

from typing import Any

import httpx


class FlagClient:
    def __init__(
        self,
        services: dict[str, str],
        token: str,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._services = services
        self._headers = {"X-Gym-Fault-Token": token}
        self._http = httpx.Client(timeout=5.0, transport=transport)

    def _url(self, service: str) -> str:
        if service not in self._services:
            raise KeyError(f"unknown gym service {service!r}; known: {sorted(self._services)}")
        return f"{self._services[service]}/_faults"

    def get(self, service: str) -> dict[str, Any]:
        resp = self._http.get(self._url(service), headers=self._headers)
        resp.raise_for_status()
        return resp.json()

    def set(self, service: str, **flags: Any) -> dict[str, Any]:
        """Replaces all flags on the service; unspecified flags go back to their defaults."""
        resp = self._http.put(self._url(service), json=flags, headers=self._headers)
        resp.raise_for_status()
        return resp.json()

    def clear(self, service: str) -> None:
        self.set(service)

    def clear_all(self) -> None:
        for service in self._services:
            self.clear(service)

    def close(self) -> None:
        self._http.close()
