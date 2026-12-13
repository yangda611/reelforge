"""Project-scoped, immutable novel upload identities."""

import hashlib
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from novelvideo.utils.upload_safety import stream_to_file_with_limit


def _frozen_root(project_dir: Path) -> Path:
    root = project_dir / "uploads" / ".frozen"
    if root.resolve() != project_dir.resolve() / "uploads" / ".frozen":
        raise ValueError("Novel upload storage must remain in the project")
    return root


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def freeze_novel_upload(project_dir: Path, source: Path, filename: str, *, max_bytes: int) -> tuple[str, str, Path]:
    root = _frozen_root(project_dir)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root, prefix=".staged-") as temp:
        staging = Path(temp) / "source"
        staging.mkdir()
        staged = staging / filename
        with source.open("rb") as stream:
            stream_to_file_with_limit(stream, staged, max_bytes=max_bytes)
        digest = _digest(staged)
        upload_id = hashlib.sha256(f"{filename}\0{digest}".encode()).hexdigest()
        destination = root / upload_id
        try:
            os.rename(staging, destination)
        except OSError:
            # Another importer may have already published these same bytes.
            if not destination.is_dir() or not any(destination.iterdir()):
                raise
        result, _ = resolve_novel_upload(project_dir, upload_id, expected_digest=digest)
        return upload_id, digest, result


def resolve_novel_upload(
    project_dir: Path, upload_id: str, *, expected_digest: str | None = None,
) -> tuple[Path, str]:
    if not re.fullmatch(r"[0-9a-f]{64}", upload_id):
        raise ValueError("Invalid novel upload ID")
    root = _frozen_root(project_dir)
    directory = root / upload_id
    if directory.resolve() != root.resolve() / upload_id:
        raise ValueError("Invalid novel upload directory")
    entries = list(directory.iterdir())
    if len(entries) != 1 or not entries[0].is_file() or entries[0].is_symlink():
        raise ValueError("Invalid novel upload file")
    path = entries[0]
    digest = _digest(path)
    actual_id = hashlib.sha256(f"{path.name}\0{digest}".encode()).hexdigest()
    if actual_id != upload_id or (expected_digest is not None and digest != expected_digest):
        raise ValueError("Novel upload content changed")
    return path, digest
