"""The adapter seam: an in-memory file tree, the Adapter protocol, a registry.

An adapter turns a `Model` into a `GeneratedProject` (a `path -> contents` map);
the CLI writes it under `<out>/<slug>/`. Mirrors the sibling generators'
`GeneratedProject` / `Adapter` / `AdapterRegistry` trio.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from .model import Model


# what the last generation wrote here, one path per line
LIST_PATH = ".generated-files"


class GeneratedProject:
    def __init__(self) -> None:
        self._files: dict[str, str] = {}

    def add(self, relative_path: str, contents: str) -> None:
        self._files[relative_path.lstrip("/")] = contents

    def files(self) -> dict[str, str]:
        return dict(self._files)

    def write_to(self, directory: str | Path) -> list[str]:
        """Writes the tree, and removes what the last generation wrote there and this one does not."""
        root = Path(directory)
        for path in self._last_written(root):
            if path not in self._files:
                (root / path).unlink(missing_ok=True)
        self.add(LIST_PATH, "".join(f"{path}\n" for path in sorted(self._files) if path != LIST_PATH))
        written: list[str] = []
        for relative_path, contents in self._files.items():
            target = root / relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents)
            written.append(str(target))
        return written

    @staticmethod
    def _last_written(root: Path) -> list[str]:
        """By the list of the last generation; a line that leads out of the folder is none of its files."""
        try:
            lines = (root / LIST_PATH).read_text().splitlines()
        except FileNotFoundError:
            return []
        home = root.resolve()
        return [line for line in lines if line and "\0" not in line and (root / line).parent.resolve().is_relative_to(home)
                and not (root / line).is_dir()]


@runtime_checkable
class Adapter(Protocol):
    def name(self) -> str: ...
    def description(self) -> str: ...
    def slug(self) -> str: ...
    def generate(self, model: Model, options: dict) -> GeneratedProject: ...


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, Adapter] = {}

    def register(self, adapter: Adapter) -> "AdapterRegistry":
        self._adapters[adapter.name()] = adapter
        return self

    def get(self, name: str) -> Adapter:
        if name not in self._adapters:
            known = ", ".join(sorted(self._adapters)) or "(none)"
            raise KeyError(f"unknown target {name!r}; registered: {known}")
        return self._adapters[name]

    def all(self) -> list[Adapter]:
        return list(self._adapters.values())

    @staticmethod
    def with_defaults() -> "AdapterRegistry":
        from .adapters.django import DjangoEventSourcingAdapter, DjangoEventSourcingDbAdapter

        return (
            AdapterRegistry()
            .register(DjangoEventSourcingAdapter())
            .register(DjangoEventSourcingDbAdapter())
        )
