"""Durable, context-scoped catalog for locally published model bundles."""
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile

from . import SCHEMA_VERSION
from .registry import REGISTRY_VERSION

VERSION_PATTERN = re.compile(r"[a-f0-9]{32}")
REQUIRED_FILES = {"audit.json", "data/blocks_with_services.gpkg", "data/services.gpkg"}
ALLOWED_FILES = REQUIRED_FILES | {"data/acc_mx.pickle"}


def digest(path):
    checksum = sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def catalog_scope(data_dir, scenario_id=None, project_id=None):
    identity = {"data_dir": str(Path(data_dir).resolve()), "scenario_id": scenario_id, "project_id": project_id}
    return sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _version(value):
    if not isinstance(value, str) or not VERSION_PATTERN.fullmatch(value):
        raise ValueError("model_version must be a 32-character lowercase hexadecimal ID")
    return value


def _catalog(root, scope):
    if not re.fullmatch(r"[a-f0-9]{64}", scope):
        raise ValueError("invalid model catalog scope")
    return Path(root) / "catalog" / scope


def _bundle(root, version):
    root = Path(root).resolve()
    path = root / _version(version)
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise ValueError("model bundle must be inside the model store")
    return path


def read_metadata(root, version, expected_digest=None, verify_files=True):
    path = _bundle(root, version)
    metadata_path = path / "metadata.json"
    if metadata_path.is_symlink():
        raise ValueError("model metadata cannot be a symlink")
    if expected_digest is not None and digest(metadata_path) != expected_digest:
        raise ValueError("published model metadata checksum mismatch")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if metadata.get("schema_version") != SCHEMA_VERSION or metadata.get("registry_version") != REGISTRY_VERSION:
        raise ValueError("unsupported model schema or registry version")
    files = metadata.get("files", {})
    if (metadata.get("model_version") != version or not isinstance(files, dict)
            or not REQUIRED_FILES <= files.keys() or not files.keys() <= ALLOWED_FILES):
        raise ValueError("invalid published model manifest")
    for relative, checksum in files.items():
        file = path / relative
        if (not isinstance(checksum, str) or not re.fullmatch(r"[a-f0-9]{64}", checksum)
                or file.is_symlink() or not file.resolve().is_relative_to(path.resolve())):
            raise ValueError("invalid published model file")
        if verify_files and digest(file) != checksum:
            raise ValueError("published model checksum mismatch")
    return path, metadata


def register_model(root, scope, version):
    """Publish the catalog record last, atomically; it also pins metadata bytes."""
    path, metadata = read_metadata(root, version)
    directory = _catalog(root, scope)
    directory.mkdir(parents=True, exist_ok=True)
    record = {"catalog_version": 1, "model_version": version, "scope": scope,
              "metadata_sha256": digest(path / "metadata.json")}
    destination = directory / (version + ".json")
    if destination.exists():
        previous = json.loads(destination.read_text(encoding="utf-8"))
        if previous != record:
            raise ValueError("published catalog record conflicts with existing version")
        return metadata
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(record, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return metadata


def resolve_model(root, scope, version, verify_files=True):
    version = _version(version)
    record_path = _catalog(root, scope) / (version + ".json")
    if not record_path.is_file() or record_path.is_symlink():
        raise ValueError("model version is unavailable in this data/scenario/project context")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    if record.get("scope") != scope or record.get("model_version") != version or record.get("catalog_version") != 1:
        raise ValueError("invalid model catalog record")
    if not isinstance(record.get("metadata_sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", record["metadata_sha256"]):
        raise ValueError("invalid model metadata checksum in catalog")
    return read_metadata(root, version, record["metadata_sha256"], verify_files)


def effective_readiness(metadata):
    """Stored readiness describes the build date; expired proofs require rebuild."""
    expired = date.today().isoformat() > metadata["valid_until"]
    return {key: {**item, "provision_ready": bool(item["provision_ready"] and not expired),
                  "reasons": list(dict.fromkeys(item["reasons"] + (["evidence_expired"] if expired else [])))}
            for key, item in metadata["services"].items()}


def list_models(root, scope, offset=0, limit=100):
    if offset < 0 or not 1 <= limit <= 100:
        raise ValueError("offset must be non-negative and limit 1..100")
    directory = _catalog(root, scope)
    names = sorted(path.stem for path in directory.glob("*.json") if VERSION_PATTERN.fullmatch(path.stem))
    items = []
    for version in names[offset:offset + limit]:
        try:
            _, metadata = resolve_model(root, scope, version, verify_files=False)
            items.append({"model_version": version, "status": metadata["status"], "as_of": metadata["as_of"],
                          "valid_until": metadata["valid_until"], "profile": metadata["profile"],
                          "ready_services": [key for key, value in effective_readiness(metadata).items() if value["provision_ready"]]})
        except (ValueError, OSError, KeyError, TypeError) as exc:
            items.append({"model_version": version, "status": "corrupt", "error": str(exc)})
    return {"items": items, "total": len(names), "next_offset": offset + limit if offset + limit < len(names) else None,
            "integrity": "metadata_checked; all bundle checksums are checked on open"}
