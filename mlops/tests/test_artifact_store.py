import json

import pytest

from mlops.artifact_store import publish_artifact, restore_artifact, verify_artifact


def test_publish_verify_and_restore_small_artifact_without_overwrite(tmp_path):
    source = tmp_path / "source"
    (source / "tokenizer").mkdir(parents=True)
    (source / "config.json").write_text('{"kind":"test-only"}', encoding="utf-8")
    (source / "tokenizer" / "vocab.txt").write_text("harmless test artifact\n", encoding="utf-8")
    cloud = publish_artifact(source, tmp_path / "drive-mount", artifact_id="query-model-test-v1",
        metadata={"model_name": "test-only", "artifact_type": "workflow-test", "dataset_version": None})
    manifest = verify_artifact(cloud)
    assert manifest["status"] == "COMPLETE"
    assert len(manifest["files"]) == 2

    local = restore_artifact(cloud, tmp_path / "windows-backup", artifact_id="query-model-test-v1")
    assert verify_artifact(local) == manifest
    with pytest.raises(FileExistsError):
        restore_artifact(cloud, tmp_path / "windows-backup", artifact_id="query-model-test-v1")
    with pytest.raises(FileExistsError):
        publish_artifact(source, tmp_path / "drive-mount", artifact_id="query-model-test-v1", metadata={})


def test_verification_detects_corrupt_artifact(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "weights.bin").write_bytes(b"not a model")
    artifact = publish_artifact(source, tmp_path / "store", artifact_id="corruptible-v1", metadata={})
    (artifact / "weights.bin").write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum mismatch"):
        verify_artifact(artifact)


def test_verification_rejects_manifest_path_traversal(tmp_path):
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    (artifact / "safe.txt").write_text("safe", encoding="utf-8")
    (artifact / "manifest.json").write_text(json.dumps({
        "schema_version": "cinesense-artifact-v1", "status": "COMPLETE", "artifact_id": "safe-v1",
        "files": [{"path": "../outside", "size_bytes": 0, "sha256": "0" * 64}],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="unsafe"):
        verify_artifact(artifact)


def test_manifest_rejects_windows_paths_and_credential_fields(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "weights.bin").write_bytes(b"test payload")
    with pytest.raises(ValueError, match="secret or credential"):
        publish_artifact(source, tmp_path / "store", artifact_id="bad-metadata-v1",
                         metadata={"api_key": "redacted-test-only"})
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    (artifact / "manifest.json").write_text(json.dumps({
        "schema_version": "cinesense-artifact-v1", "status": "COMPLETE", "artifact_id": "safe-v1",
        "files": [{"path": r"C:\Windows\outside", "size_bytes": 0, "sha256": "0" * 64}],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="unsafe"):
        verify_artifact(artifact)
