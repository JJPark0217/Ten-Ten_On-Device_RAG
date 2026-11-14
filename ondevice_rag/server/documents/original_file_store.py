"""Safe, atomic storage for uploaded original PDF files."""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path

_FILENAME = re.compile(r"^(.+)_v(\d+(?:\.\d+)*)\.pdf$", re.IGNORECASE)


class OriginalFileStore:
    def __init__(self, data_root: str | Path) -> None:
        self.root = Path(data_root)
        self.originals = self.root / "originals"
        self.temp = self.root / "uploads_tmp"
        self.originals.mkdir(parents=True, exist_ok=True)
        self.temp.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def parse_filename(filename: str) -> tuple[str, str]:
        name = Path(filename).name
        if name != filename or "/" in filename or "\\" in filename or "\x00" in filename:
            raise ValueError("파일명에 경로 문자를 사용할 수 없습니다.")
        match = _FILENAME.fullmatch(name)
        if not match:
            raise ValueError("파일명은 '문서명_v버전.pdf' 형식이어야 합니다.")
        doc_name, version = match.group(1).strip(), match.group(2)
        if not doc_name:
            raise ValueError("문서명이 비어 있습니다.")
        return doc_name, version

    def save_original(self, filename: str, content: bytes, access_level: int) -> tuple[Path, str]:
        if access_level not in (1, 2, 3):
            raise ValueError("권한 등급은 1, 2, 3 중 하나여야 합니다.")
        self.parse_filename(filename)
        if not content:
            raise ValueError("빈 파일은 등록할 수 없습니다.")
        digest = hashlib.sha256(content).hexdigest()
        target_dir = self.originals / str(access_level)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / Path(filename).name
        fd, temp_path = tempfile.mkstemp(prefix="upload_", suffix=".part", dir=self.temp)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, target)
        except Exception:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass
            raise
        return target, digest

    def remove_original(self, path: str | Path) -> None:
        candidate = Path(path).resolve()
        root = self.originals.resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError("원본 파일 경로가 저장소 범위를 벗어났습니다.")
        candidate.unlink(missing_ok=True)

    def find_orphans(self, known_paths: set[str]) -> list[Path]:
        known = {str(Path(p).resolve()) for p in known_paths}
        return [p for p in self.originals.rglob("*.pdf") if str(p.resolve()) not in known]
