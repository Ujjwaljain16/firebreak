"""Append-only JSONL stores beside a run's records (decisions.md D-045)."""

from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel

# The graph step and task the caller is running in, or (None, None) outside a graph
type Tag = Callable[[], tuple[int | None, str | None]]


def untagged() -> tuple[int | None, str | None]:
    return None, None


class JsonlSink[T: BaseModel]:
    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, record: T) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(record.model_dump_json() + "\n")

    def read(self, model: type[T]) -> list[T]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [model.model_validate_json(line) for line in lines if line.strip()]
