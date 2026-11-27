"""Every release setting must reach its container.

A release sets configuration through compose variables (<SERVICE>_<KEY>). A key with no matching
variable in deploy/compose.yaml is silently dropped: the release deploys, but behaves like the
baseline. That's how checkout 1.6.0 first shipped without its bug.
"""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_every_release_setting_is_wired_into_compose() -> None:
    releases = tomllib.loads((ROOT / "gym" / "releases.toml").read_text(encoding="utf-8"))
    compose = (ROOT / "deploy" / "compose.yaml").read_text(encoding="utf-8")
    missing = sorted(
        f"{service}.{version}: {key}"
        for service, versions in releases.items()
        if isinstance(versions, dict)
        for version, settings in versions.items()
        for key in settings
        if f"${{{service.upper()}_{key}" not in compose
    )
    assert not missing, f"release settings compose never passes on: {missing}"
