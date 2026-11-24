from importlib.metadata import version

import firebreak


def test_version_matches_installed_metadata() -> None:
    assert firebreak.__version__ == version("firebreak")
