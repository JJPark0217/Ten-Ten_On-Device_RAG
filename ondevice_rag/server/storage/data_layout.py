"""Create the server's runtime data-root directory layout (checklist T-07)."""
from __future__ import annotations

import os
from pathlib import Path

DATA_DIRECTORIES = (
    "db",
    "chroma",
    "originals/1",
    "originals/2",
    "originals/3",
    "rules",
    "logs",
    "logs/app",
    "uploads_tmp",
)


def ensure_data_layout(data_root: str | Path) -> tuple[Path, ...]:
    """Create required directories; restrict POSIX data access to the service owner."""
    root = Path(data_root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []
    for relative in DATA_DIRECTORIES:
        folder = root / relative
        folder.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            folder.chmod(0o700)
        created.append(folder)
    if os.name == "posix":
        root.chmod(0o700)
    return tuple(created)
