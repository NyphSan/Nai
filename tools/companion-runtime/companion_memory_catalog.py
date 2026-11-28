"""Thread-bound SQLite catalog for immutable, explicitly approved memory notes."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DATABASE_RELATIVE = Path("runtime-data/companion-memory/catalog.sqlite3")


class CatalogError(Exception):
    pass


def _qq_source_identity(event_id: str, occurred_at: str) -> tuple[str, datetime] | None:
    if not re.fullmatch(r"-?\d+", event_id):
        return None
    try:
        instant = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
        return (event_id, instant.astimezone(timezone.utc)) if instant.tzinfo is not None else None
    except (ValueError, TypeError, AttributeError):
        return None


def _owner_qq_sources(connection, thread_id: str, *, protected=False) -> set:
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('learning_scopes','experience_events')")}
    if tables != {"learning_scopes", "experience_events"}:
        return set()
    condition = """e.state='settled' AND (
            json_extract(e.event_json,'$.retention_kind') IN ('explicit_agreement','self_identity')
            OR json_type(e.event_json,'$.correction')='object')""" if protected else "e.state='forgotten'"
    rows = connection.execute(f"""SELECT substr(e.event_id,6),json_extract(e.event_json,'$.occurred_at')
        FROM experience_events e JOIN learning_scopes s ON e.scope_key=s.scope_key
        WHERE {condition} AND e.event_id LIKE 'chat:%'
        AND json_extract(s.scope_json,'$.sessionId')=? AND json_extract(s.scope_json,'$.kind')='private'
        AND json_extract(e.event_json,'$.actor_id')=json_extract(s.scope_json,'$.conversationId')""", (thread_id,))
    return {identity for event_id, occurred_at in rows
            if (identity := _qq_source_identity(event_id, occurred_at)) is not None}


def _forgotten_qq_sources(connection, thread_id: str) -> set:
    return _owner_qq_sources(connection, thread_id)


def matches_owner_qq_source(record: dict[str, Any], identities: set) -> bool:
    for ref in record.get("source_refs", ()):
        match = re.fullmatch(r"qq-message-id:(-?\d+);occurred_at:(.+)", ref)
        if match and _qq_source_identity(*match.groups()) in identities:
            return True
    return False


def _load_reader() -> Any:
    helper_path = Path(__file__).resolve().with_name("companion_recall.py")
    spec = importlib.util.spec_from_file_location("_companion_catalog_reader", helper_path)
    if spec is None or spec.loader is None:
        raise CatalogError("reader unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _database_path(root: Path, *, create: bool = False) -> Path:
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise CatalogError("runtime root unavailable")
    base = root / "runtime-data" / "companion-memory"
    if create:
        probe = root
        for part in ("runtime-data", "companion-memory"):
            probe = probe / part
            if probe.is_symlink():
                raise CatalogError("catalog path unavailable")
            probe.mkdir(exist_ok=True)
    else:
        for path in (root / "runtime-data", base):
            if path.is_symlink():
                raise CatalogError("catalog path unavailable")
    if base.is_symlink() or (base.exists() and not base.is_dir()):
        raise CatalogError("catalog path unavailable")
    return base / DATABASE_RELATIVE.name


def _connect_readwrite(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=10.0, isolation_level=None)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=10000")
    return connection


def _connect_readonly(path: Path) -> sqlite3.Connection:
    if path.is_symlink() or not path.is_file():
        raise CatalogError("catalog unavailable")
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5.0)
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


def _safe_source(path_value: str, allowed_root: Path) -> Path:
    reader = _load_reader()
    path = reader._safe_path(path_value, allowed_root)
    if path is None:
        raise CatalogError("source path rejected")
    return path


def _read_source(path: Path, thread_id: str) -> tuple[bytes, list[dict[str, Any]]]:
    reader = _load_reader()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CatalogError("source unavailable") from exc
    if len(raw) > reader.MAX_FILE_BYTES:
        raise CatalogError("source exceeds reader limit")
    try:
        text = raw.decode("utf-8")
        blocks = reader.JSON_FENCE.findall(text)
        if len(blocks) != 1:
            raise ValueError
        document = json.loads(blocks[0])
    except Exception as exc:
        raise CatalogError("source invalid") from exc
    if not isinstance(document, dict) or document.get("schema") != "companion-memory-update-v1":
        raise CatalogError("source invalid")
    raw_records = document.get("records")
    if not isinstance(raw_records, list) or len(raw_records) > reader.MAX_RECORDS_PER_FILE:
        raise CatalogError("source invalid")
    records = []
    for raw_record in raw_records:
        record, problem = reader._validate_record(raw_record, thread_id)
        if problem == "foreign scope":
            continue
        if problem or record is None:
            raise CatalogError("source record invalid")
        normalized = {key: value for key, value in record.items() if key != "_time"}
        records.append(normalized)
    return raw, records


def _record_digest(record: dict[str, Any]) -> str:
    encoded = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _initialize_schema(connection: sqlite3.Connection, thread_id: str) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute("CREATE TABLE IF NOT EXISTS sources (path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, size INTEGER NOT NULL, registered_at TEXT NOT NULL)")
        connection.execute("CREATE TABLE IF NOT EXISTS claims (record_id TEXT NOT NULL, source_path TEXT NOT NULL, record_sha256 TEXT NOT NULL, record_json TEXT NOT NULL, PRIMARY KEY(record_id, source_path), FOREIGN KEY(source_path) REFERENCES sources(path))")
        row = connection.execute("SELECT value FROM meta WHERE key='thread_id'").fetchone()
        if row is not None and row[0] != thread_id:
            raise CatalogError("catalog belongs to another thread")
        connection.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('thread_id',?)", (thread_id,))
        connection.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('schema_version','1')")
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise


def _register_source(connection: sqlite3.Connection, path: Path, raw: bytes,
                     records: list[dict[str, Any]], *, allow_conflicts: bool) -> set[str]:
    source = os.path.normcase(os.path.abspath(path))
    source_hash = hashlib.sha256(raw).hexdigest()
    connection.execute("BEGIN IMMEDIATE")
    try:
        existing_source = connection.execute("SELECT sha256,size FROM sources WHERE path=?", (source,)).fetchone()
        if existing_source and (existing_source[0] != source_hash or existing_source[1] != len(raw)):
            raise CatalogError("indexed source changed; use a new immutable note")
        if not existing_source:
            connection.execute("INSERT INTO sources(path,sha256,size,registered_at) VALUES(?,?,?,datetime('now'))",
                               (source, source_hash, len(raw)))
        conflicts: set[str] = set()
        for record in records:
            record_id = record["id"]
            digest = _record_digest(record)
            rows = connection.execute("SELECT record_sha256 FROM claims WHERE record_id=?", (record_id,)).fetchall()
            if any(row[0] != digest for row in rows):
                conflicts.add(record_id)
                if not allow_conflicts:
                    raise CatalogError("record id conflict")
            connection.execute("INSERT OR IGNORE INTO claims(record_id,source_path,record_sha256,record_json) VALUES(?,?,?,?)",
                               (record_id, source, digest,
                                json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))))
        # Recheck every ID after inserts so a legacy conflict remains explicit.
        for record in records:
            values = {row[0] for row in connection.execute(
                "SELECT record_sha256 FROM claims WHERE record_id=?", (record["id"],)).fetchall()}
            if len(values) > 1:
                conflicts.add(record["id"])
        connection.execute("COMMIT")
        return conflicts
    except Exception:
        connection.execute("ROLLBACK")
        raise


def initialize_catalog(root: str | Path, thread_id: str, source_paths: list[str], *,
                       allowed_root: str | Path) -> dict[str, Any]:
    """Explicitly initialize and adopt only the supplied/whitelisted notes."""
    runtime_root = Path(root).resolve(strict=True)
    if not isinstance(thread_id, str) or not thread_id:
        raise CatalogError("thread id invalid")
    allowed = Path(allowed_root).resolve(strict=True)
    if not allowed.is_dir():
        raise CatalogError("notes root unavailable")
    path = _database_path(runtime_root, create=True)
    connection = _connect_readwrite(path)
    try:
        _initialize_schema(connection, thread_id)
        conflicts: set[str] = set()
        imported = 0
        for value in source_paths:
            source = _safe_source(value, allowed)
            raw, records = _read_source(source, thread_id)
            conflicts.update(_register_source(connection, source, raw, records, allow_conflicts=True))
            imported += 1
        return {"status": "initialized", "source_count": imported, "conflict_count": len(conflicts)}
    finally:
        connection.close()


def adopt_note(root: str | Path, thread_id: str, source_path: str, *,
               allowed_root: str | Path) -> dict[str, Any]:
    runtime_root = Path(root).resolve(strict=True)
    if not isinstance(thread_id, str) or not thread_id:
        raise CatalogError("thread id invalid")
    allowed = Path(allowed_root).resolve(strict=True)
    source = _safe_source(source_path, allowed)
    raw, records = _read_source(source, thread_id)
    path = _database_path(runtime_root, create=False)
    connection = _connect_readwrite(path)
    try:
        row = connection.execute("SELECT value FROM meta WHERE key='thread_id'").fetchone()
        if row is None or row[0] != thread_id:
            raise CatalogError("catalog unavailable or foreign")
        forgotten = _forgotten_qq_sources(connection, thread_id)
        if any(matches_owner_qq_source(record, forgotten) for record in records):
            raise CatalogError("record source forgotten")
        conflicts = _register_source(connection, source, raw, records, allow_conflicts=True)
        return {"status": "adopted", "record_count": len(records), "conflict_count": len(conflicts)}
    finally:
        connection.close()


def preflight_records(root: str | Path, thread_id: str, records: list[dict[str, Any]]) -> None:
    path = _database_path(Path(root), create=False)
    connection = _connect_readonly(path)
    try:
        row = connection.execute("SELECT value FROM meta WHERE key='thread_id'").fetchone()
        if row is None or row[0] != thread_id:
            raise CatalogError("catalog unavailable or foreign")
        forgotten = _forgotten_qq_sources(connection, thread_id)
        for record in records:
            if matches_owner_qq_source(record, forgotten):
                raise CatalogError("record source forgotten")
            existing = connection.execute("SELECT record_sha256 FROM claims WHERE record_id=?", (record["id"],)).fetchall()
            digest = _record_digest(record)
            if any(row[0] != digest for row in existing):
                raise CatalogError("record id conflict")
    finally:
        connection.close()


def register_published_note(root: str | Path, thread_id: str, source_path: str, *,
                            allowed_root: str | Path, expected_hash: str | None = None) -> dict[str, Any]:
    runtime_root = Path(root).resolve(strict=True)
    allowed = Path(allowed_root).resolve(strict=True)
    source = _safe_source(source_path, allowed)
    raw, records = _read_source(source, thread_id)
    source_hash = hashlib.sha256(raw).hexdigest()
    if expected_hash is not None and source_hash != expected_hash:
        raise CatalogError("source differs from published input")
    path = _database_path(runtime_root, create=False)
    connection = _connect_readwrite(path)
    try:
        row = connection.execute("SELECT value FROM meta WHERE key='thread_id'").fetchone()
        if row is None or row[0] != thread_id:
            raise CatalogError("catalog unavailable or foreign")
        forgotten = _forgotten_qq_sources(connection, thread_id)
        if any(matches_owner_qq_source(record, forgotten) for record in records):
            raise CatalogError("record source forgotten")
        conflicts = _register_source(connection, source, raw, records, allow_conflicts=False)
        if conflicts:
            raise CatalogError("record id conflict")
        return {"source_hash": source_hash, "record_count": len(records)}
    finally:
        connection.close()


def verify_registered_source(root: str | Path, thread_id: str, source_path: str, expected_hash: str, *,
                             allowed_root: str | Path) -> bool:
    runtime_root = Path(root).resolve(strict=True)
    allowed = Path(allowed_root).resolve(strict=True)
    source = _safe_source(source_path, allowed)
    raw, records = _read_source(source, thread_id)
    actual_hash = hashlib.sha256(raw).hexdigest()
    if actual_hash != expected_hash:
        return False
    database = _database_path(runtime_root, create=False)
    connection = _connect_readonly(database)
    try:
        meta = dict(connection.execute("SELECT key,value FROM meta").fetchall())
        if meta.get("thread_id") != thread_id:
            return False
        key = os.path.normcase(os.path.abspath(source))
        row = connection.execute("SELECT sha256,size FROM sources WHERE path=?", (key,)).fetchone()
        if row is None or row[0] != actual_hash or row[1] != len(raw):
            return False
        stored = {(item[0], item[1]) for item in connection.execute(
            "SELECT record_id,record_sha256 FROM claims WHERE source_path=?", (key,)).fetchall()}
        expected = {(record["id"], _record_digest(record)) for record in records}
        return expected <= stored
    finally:
        connection.close()


def read_catalog(root: str | Path, thread_id: str, *, allowed_root: str | Path) -> dict[str, Any]:
    """Read verified sources and persistent blocker claims without creating or repairing state."""
    database = _database_path(Path(root), create=False)
    if not database.is_file():
        return {"status": "uninitialized", "records": [], "conflicts": set(),
                "declared_supersedes": set(), "retired_ids": set(), "errors": [], "known_paths": set(),
                "forgotten_qq_sources": set(), "protected_qq_sources": set()}
    allowed = Path(allowed_root).resolve(strict=True)
    connection = _connect_readonly(database)
    errors: list[str] = []
    verified_records: list[dict[str, Any]] = []
    try:
        meta = dict(connection.execute("SELECT key,value FROM meta").fetchall())
        if meta.get("thread_id") != thread_id or meta.get("schema_version") != "1":
            raise CatalogError("catalog thread or schema mismatch")
        claims = connection.execute("SELECT record_id,record_sha256,record_json FROM claims ORDER BY rowid").fetchall()
        claims_by_id: dict[str, set[str]] = {}
        declared_supersedes: set[str] = set()
        retired_ids: set[str] = set()
        for record_id, digest, payload in claims:
            claims_by_id.setdefault(record_id, set()).add(digest)
            try:
                record = json.loads(payload)
                declared_supersedes.update(record.get("supersedes", []))
                if record.get("status") == "retired":
                    retired_ids.add(record_id)
            except Exception:
                errors.append("catalog claim invalid")
        conflicts = {record_id for record_id, hashes in claims_by_id.items() if len(hashes) > 1}

        sources = connection.execute("SELECT path,sha256,size FROM sources ORDER BY path").fetchall()
        known_paths = {source[0] for source in sources}
        for source_index, (source_path, expected_hash, expected_size) in enumerate(sources):
            try:
                source = _safe_source(source_path, allowed)
                raw, records = _read_source(source, thread_id)
                if len(raw) != expected_size or hashlib.sha256(raw).hexdigest() != expected_hash:
                    raise CatalogError("indexed source changed")
                verified_records.extend(records)
            except Exception:
                errors.append(f"catalog source[{source_index}] unavailable or changed")
        return {"status": "ready", "records": verified_records, "conflicts": conflicts,
                "declared_supersedes": declared_supersedes, "retired_ids": retired_ids, "errors": errors,
                "known_paths": known_paths, "forgotten_qq_sources": _forgotten_qq_sources(connection, thread_id),
                "protected_qq_sources": _owner_qq_sources(connection, thread_id, protected=True)}
    finally:
        connection.close()
