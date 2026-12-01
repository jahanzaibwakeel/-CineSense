"""Versioned, checksum-verified artifact directories for mounted storage.

This module only manages files. It does not download models, mount Google Drive,
or embed credentials. Point root at a Drive mount or a Windows backup path.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

_ARTIFACT_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,119}$")
_MANIFEST = "manifest.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _inventory(folder: Path) -> list[dict[str, Any]]:
    files = []
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            raise ValueError("artifact directories cannot contain symbolic links")
        relative = path.relative_to(folder).as_posix()
        if path.is_file() and relative != _MANIFEST:
            files.append({"path": relative,
                          "size_bytes": path.stat().st_size, "sha256": _sha256(path)})
    if not files:
        raise ValueError("artifact must contain at least one payload file")
    return files


def publish_artifact(source: str | Path, root: str | Path, *, artifact_id: str,
                     metadata: dict[str, Any]) -> Path:
    """Stage, inventory, verify, then publish a new immutable artifact version."""
    if not _ARTIFACT_ID.fullmatch(artifact_id):
        raise ValueError("artifact_id contains unsupported characters")
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be an object")
    def inspect_keys(value: Any) -> None:
        if isinstance(value, dict):
            for key, nested in value.items():
                if any(marker in str(key).casefold() for marker in ("password", "token", "secret", "credential", "api_key", "private_key")):
                    raise ValueError("manifest metadata must not contain secret or credential fields")
                inspect_keys(nested)
        elif isinstance(value, list):
            for nested in value:
                inspect_keys(nested)
    inspect_keys(metadata)
    source_path, root_path = Path(source).resolve(), Path(root).resolve()
    if not source_path.is_dir() or source_path.is_symlink():
        raise ValueError("source must be a real directory")
    root_path.mkdir(parents=True, exist_ok=True)
    target = root_path / artifact_id
    if target.exists():
        raise FileExistsError("artifact version already exists; versions are immutable")
    stage = Path(tempfile.mkdtemp(prefix=".incomplete-", dir=root_path))
    try:
        for path in source_path.rglob("*"):
            relative = path.relative_to(source_path)
            if path.is_symlink():
                raise ValueError("artifact directories cannot contain symbolic links")
            destination = stage / relative
            if path.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            elif path.is_file() and relative.as_posix() != _MANIFEST:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)
        files = _inventory(stage)
        manifest = {"schema_version": "cinesense-artifact-v1", "artifact_id": artifact_id,
                    "created_at": datetime.now(timezone.utc).isoformat(), "status": "COMPLETE",
                    "metadata": metadata, "files": files}
        temporary_manifest = stage / "manifest.tmp"
        temporary_manifest.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary_manifest, stage / _MANIFEST)
        verify_artifact(stage)
        os.replace(stage, target)
        return target
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def verify_artifact(path: str | Path) -> dict[str, Any]:
    folder = Path(path).resolve()
    manifest = json.loads((folder / _MANIFEST).read_text(encoding="utf-8"))
    if manifest.get("schema_version") != "cinesense-artifact-v1" or manifest.get("status") != "COMPLETE":
        raise ValueError("artifact manifest is not a supported completed manifest")
    seen = set()
    for entry in manifest.get("files", []):
        raw_path = entry.get("path", "")
        relative = PurePosixPath(raw_path)
        if (not isinstance(raw_path, str) or not raw_path or not relative.parts or relative.is_absolute()
                or ".." in relative.parts or "\\" in raw_path or ":" in relative.parts[0]
                or str(relative) in seen):
            raise ValueError("manifest contains an unsafe or duplicate path")
        seen.add(str(relative))
        file_path = folder.joinpath(*relative.parts)
        if not file_path.is_file() or file_path.is_symlink():
            raise ValueError(f"artifact file is missing: {relative}")
        if file_path.stat().st_size != entry.get("size_bytes") or _sha256(file_path) != entry.get("sha256"):
            raise ValueError(f"artifact checksum mismatch: {relative}")
    actual = {item["path"] for item in _inventory(folder)}
    if actual != seen or not seen:
        raise ValueError("artifact inventory does not match its manifest")
    return manifest


def restore_artifact(source: str | Path, destination_root: str | Path, *, artifact_id: str) -> Path:
    """Verify an artifact before restoring to a new, non-overwriting directory."""
    if not _ARTIFACT_ID.fullmatch(artifact_id):
        raise ValueError("artifact_id contains unsupported characters")
    source_path = Path(source).resolve()
    manifest = verify_artifact(source_path)
    if manifest["artifact_id"] != artifact_id:
        raise ValueError("requested artifact ID does not match its manifest")
    root = Path(destination_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    target = root / artifact_id
    if target.exists():
        raise FileExistsError("restore target already exists; existing backups are never overwritten")
    stage = Path(tempfile.mkdtemp(prefix=".restore-", dir=root))
    try:
        for entry in manifest["files"]:
            relative = PurePosixPath(entry["path"])
            destination = stage.joinpath(*relative.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path.joinpath(*relative.parts), destination)
        shutil.copy2(source_path / _MANIFEST, stage / _MANIFEST)
        verify_artifact(stage)
        os.replace(stage, target)
        return target
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
