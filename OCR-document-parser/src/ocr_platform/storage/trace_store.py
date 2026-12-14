"""Atomic local outbox and private artifacts. No document text in PostgreSQL events."""
from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import threading
import time
import zlib
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import delete, select

from ocr_platform.config.settings import get_settings
from ocr_platform.observability.logging import get_logger
from ocr_platform.observability.metrics import TRACE_BACKLOG, TRACE_WRITES
from ocr_platform.storage import repository
from ocr_platform.storage.models import PipelineEvent, PipelineRun

log = get_logger(__name__)
_lock = threading.Lock()
_thread: threading.Thread | None = None
_wakeup = threading.Event()


def valid_run(run_id: str) -> bool:
    try:
        return isinstance(run_id, str) and str(UUID(run_id)) == run_id
    except ValueError:
        return False


def _folder(path: Path) -> Path:
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Invalid trace directory")
    if os.name == "posix" and path.stat().st_mode & 0o077:
        path.chmod(0o700)
    return path


def _write(path: Path, data: bytes, *, exclusive: bool = False) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            # Concurrent first starts publish a fully-written key exactly once.
            try:
                os.link(name, path)
            except FileExistsError:
                pass
        else:
            os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _key(*, create: bool) -> AESGCM:
    cfg = get_settings()
    if not cfg.trace_key_dir or Path(cfg.trace_key_dir).resolve() == Path(cfg.trace_dir).resolve():
        raise ValueError("A separate trace key volume is required")
    root = _folder(Path(cfg.trace_key_dir))
    path = root / "archive.key"
    if create and not path.exists():
        _write(path, AESGCM.generate_key(bit_length=256), exclusive=True)
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode) or (os.name == "posix" and mode & 0o077):
        raise PermissionError("Unsafe trace key permissions")
    return AESGCM(path.read_bytes())


def _aad(run_id: str, event_id: str) -> bytes:
    return f"ocr-v1:{run_id}:{event_id}".encode()


def _artifact(root: Path, event_id: str) -> Path:
    uid = UUID(event_id).hex
    return root / "archive" / uid[:2] / uid


def read_private(run_id: str, event_id: str, action: str) -> dict:
    """Only for the operator CLI. Audit must succeed before any decryption."""
    root = Path(get_settings().trace_dir)
    audit = _folder(root / "audit")
    from uuid import uuid4

    _write(audit / uuid4().hex, json.dumps({
        "utc": datetime.utcnow().isoformat(), "action": action,
        "run_id": run_id, "event": event_id, "operator": os.getenv("OCR_TRACE_OPERATOR"),
    }).encode())
    path = _artifact(root, event_id)
    if path.stat().st_mtime < time.time() - _ttl():
        raise FileNotFoundError("Trace expired")
    data = path.read_bytes()
    plain = _key(create=False).decrypt(data[:12], data[12:], _aad(run_id, event_id))
    return json.loads(zlib.decompress(plain))


def _ttl() -> int:
    return max(1, get_settings().trace_retention_days) * 86400


def append(record: dict, private: bytes | None) -> None:
    cfg = get_settings()
    root = _folder(Path(cfg.trace_dir))
    pending = _folder(root / "pending")
    available = shutil.disk_usage(root).free
    if available < 64 * 1024**2:
        raise OSError("Trace volume is full")
    if private is not None:
        payload = record["payload"]
        try:
            if available < cfg.trace_min_free_mb * 1024**2 + len(private):
                raise OSError("Trace reserve reached")
            uid = payload["event_id"]
            path = _artifact(root, uid)
            _folder(path.parent)
            nonce = os.urandom(12)
            cipher = _key(create=True).encrypt(nonce, zlib.compress(private, 1),
                                               _aad(record["pipeline_run_id"], uid))
            _write(path, nonce + cipher)
            payload["artifact"] = "sealed"
        except Exception as exc:
            payload["artifact"] = "lost"
            failure("artifact", exc, record["pipeline_run_id"])
    _write(pending / record["payload"]["event_id"], json.dumps(record).encode())
    TRACE_WRITES.labels("queued").inc()
    start()
    _wakeup.set()


def failure(kind: str, exc: Exception, run_id: str | None = None) -> None:
    TRACE_WRITES.labels(kind + "_error").inc()
    log.warning("trace_storage_failed", pipeline_run_id=run_id, operation=kind, error_type=type(exc).__name__)


def deliver(root: Path) -> int:
    """Retry after restart. Negative deterministic IDs cannot advance the normal sequence."""
    pending = [f for f in (root / "pending").glob("[0-9a-f]*") if len(f.name) == 32]
    TRACE_BACKLOG.set(len(pending))
    records = []
    for path in pending[:256]:
        try:
            if path.stat().st_mtime < time.time() - _ttl():
                path.unlink(missing_ok=True)
                TRACE_WRITES.labels("expired_pending").inc()
                continue
            row = json.loads(path.read_bytes())
            if not valid_run(row["pipeline_run_id"]):
                TRACE_WRITES.labels("invalid_run").inc()
                path.unlink(missing_ok=True)
                continue
            if row["payload"]["event_id"] != path.name:
                raise ValueError("Mismatched outbox record")
            row["created_at"] = datetime.fromisoformat(row["created_at"])
            records.append((path, row))
        except FileNotFoundError:
            continue
        except Exception as exc:
            failure("decode", exc)
            path.replace(path.with_suffix(".corrupt"))
    if not records:
        return 0
    with repository.get_session() as session:
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        # Missing/deleted runs must not block other deliveries via a foreign key error.
        runs = set(session.scalars(select(PipelineRun.id).where(
            PipelineRun.id.in_({row["pipeline_run_id"] for _, row in records})
        )))
        for path, row in records:
            if row["pipeline_run_id"] not in runs:
                TRACE_WRITES.labels("missing_run").inc()
                continue
            # The existing table uses a 32-bit Integer. Probe collisions under the
            # primary key constraint, including concurrent exporters and redelivery.
            key = UUID(path.name).int
            for offset in range(32):
                pk = -1 - ((key + offset) % 2147483647)
                result = session.execute(insert(PipelineEvent).values(id=pk, **row)
                                         .on_conflict_do_nothing(index_elements=["id"]))
                if result.rowcount == 1:
                    break
                old = session.get(PipelineEvent, pk)
                if old and (old.payload or {}).get("event_id") == path.name:
                    break
            else:
                raise RuntimeError("Event ID collision")
        session.commit()
    for path, row in records:
        if row["pipeline_run_id"] not in runs:
            _artifact(root, path.name).unlink(missing_ok=True)
        path.unlink(missing_ok=True)
    TRACE_WRITES.labels("delivered").inc(len(records))
    return len(records)


def purge(root: Path) -> None:
    cutoff = time.time() - _ttl()
    for directory in ("archive", "audit", "pending"):
        for path in (root / directory).rglob("*"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
    with repository.get_session() as session:
        session.execute(delete(PipelineEvent).where(
            PipelineEvent.id < 0, PipelineEvent.created_at < datetime.utcnow() - timedelta(seconds=_ttl())
        ))
        session.commit()


def _loop(root: Path) -> None:
    # A single elected exporter per shared volume. On process exit flock is released.
    from contextlib import ExitStack

    next_purge = 0.0
    while True:
        try:
            with ExitStack() as stack:
                if os.name == "posix":
                    import fcntl

                    handle = stack.enter_context((_folder(root) / ".export").open("a"))
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        time.sleep(5)
                        continue
                while True:
                    if time.monotonic() >= next_purge:
                        purge(root)
                        next_purge = time.monotonic() + 3600
                    if deliver(root) < 256:
                        _wakeup.wait(1)
                        _wakeup.clear()
        except Exception as exc:
            failure("delivery", exc)
            time.sleep(5)


def start() -> None:
    global _thread
    directory = getattr(get_settings(), "trace_dir", "")
    if not directory:
        return
    with _lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_loop, args=(Path(directory),), daemon=True, name="trace-export")
            _thread.start()
