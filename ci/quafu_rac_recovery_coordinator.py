#!/usr/bin/env python3
# CLASSIFY: L1
"""V-153 single-node serialized, crash-reentrant recovery coordinator.

Safety scope: process crash and stale-backup restoration when each historical
claim survives in at least one of the SQLite DB or the independent claim log.
Admission and post-commit certification share one critical section. Recovery
rebuilds a stale valid journal through an atomic temporary-file replacement;
a malformed active journal still fails closed and is never truncated.
No power-loss, network-filesystem, multi-replica, or resource-side claim.
"""
import datetime
import fcntl
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from ci.quafu_rac_remote_fence import (
    PROTOCOL, claim_ref_for, compact_json, strict_json_bytes, valid_object_sha,
)

REF_RE = re.compile(r"^refs/heads/lgt-spend-[0-9a-f]{64}$")
TIME_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ZERO_HEAD = "0" * 64
OLD_PROTOCOL = "lgt.remote-create-only-admission.v1"
V152_PROTOCOL = "lgt.recovery-journal-union-admission.v1"
RECOVERABLE_PROTOCOLS = {PROTOCOL, V152_PROTOCOL, OLD_PROTOCOL}
CONTRACT = "ADMISSION_LOCK_THROUGH_CERT__ATOMIC_JOURNAL_REBUILD__UNION_RECOVERY"
# The journal record bytes remain V-152-compatible for forward recovery.
JOURNAL_SCHEMA = "lgt.v152.claim-journal-record.v1"
CERT_SCHEMA = "lgt.v153.recovery-certificate.v1"
RECOVERY_EXIT_CODES = {
    "BEFORE_REBUILD_WRITE": 110,
    "PARTIAL_REBUILD_TEMP": 111,
    "AFTER_TEMP_FSYNC_BEFORE_RENAME": 112,
    "AFTER_RENAME_BEFORE_DIR_FSYNC": 113,
    "AFTER_DB_INSERT_BEFORE_COMMIT": 114,
    "AFTER_DB_COMMIT_BEFORE_CERT": 115,
}


class RecoveryError(RuntimeError):
    """Startup or reconciliation cannot prove a safe monotonic claim set."""


class ServicePoisoned(RuntimeError):
    """A post-append failure requires restart and reconciliation."""


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fsync_dir(path):
    fd = os.open(str(Path(path)), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create_empty_journal(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    fsync_dir(path.parent)


def claim_row(ref, claim, created_utc):
    if not isinstance(claim, dict) or claim.get("protocol") not in RECOVERABLE_PROTOCOLS:
        raise RecoveryError("unsupported or absent claim protocol")
    if not isinstance(claim.get("experiment"), dict) or not claim["experiment"]:
        raise RecoveryError("claim experiment must be a nonempty object")
    if not isinstance(ref, str) or not REF_RE.fullmatch(ref):
        raise RecoveryError("invalid claim ref")
    if claim_ref_for(claim["experiment"]) != ref:
        raise RecoveryError("claim ref does not match experiment")
    claim_json = compact_json(claim)
    object_sha = hashlib.sha256(claim_json.encode("utf-8")).hexdigest()
    if not isinstance(created_utc, str) or not TIME_RE.fullmatch(created_utc):
        raise RecoveryError("invalid claim creation time")
    return {"ref": ref, "object_sha": object_sha, "claim_json": claim_json, "created_utc": created_utc}


def validate_row_identity(row):
    if set(row) != {"ref", "object_sha", "claim_json", "created_utc"}:
        raise RecoveryError("invalid claim row schema")
    try:
        claim = strict_json_bytes(row["claim_json"].encode("utf-8"))
    except Exception as exc:
        raise RecoveryError("invalid claim JSON in durable row") from exc
    expected = claim_row(row["ref"], claim, row["created_utc"])
    if row["object_sha"] != expected["object_sha"]:
        raise RecoveryError("claim object hash mismatch")
    return expected


def journal_record(row, seq, prev):
    if type(seq) is not int or seq < 1 or not HEX64_RE.fullmatch(prev):
        raise RecoveryError("invalid journal sequence or predecessor")
    body = {
        "schema": JOURNAL_SCHEMA,
        "seq": seq,
        "prev": prev,
        "ref": row["ref"],
        "object_sha": row["object_sha"],
        "claim_json": row["claim_json"],
        "created_utc": row["created_utc"],
    }
    body["record_sha"] = hashlib.sha256(compact_json(body).encode("utf-8")).hexdigest()
    return body


def read_journal(path):
    path = Path(path)
    if not path.exists():
        return []
    data = path.read_bytes()
    if not data:
        return []
    if not data.endswith(b"\n"):
        raise RecoveryError("partial journal tail: automatic truncation forbidden")
    records = []
    refs = set()
    prev = ZERO_HEAD
    for index, line in enumerate(data.splitlines(), 1):
        try:
            document = strict_json_bytes(line)
        except Exception as exc:
            raise RecoveryError("malformed journal line") from exc
        if not isinstance(document, dict) or set(document) != {
            "schema", "seq", "prev", "ref", "object_sha", "claim_json", "created_utc", "record_sha"
        }:
            raise RecoveryError("invalid journal record schema")
        if document["schema"] != JOURNAL_SCHEMA or document["seq"] != index or type(document["seq"]) is not int:
            raise RecoveryError("journal sequence discontinuity")
        if document["prev"] != prev:
            raise RecoveryError("journal hash-chain predecessor mismatch")
        row = validate_row_identity({k: document[k] for k in ["ref", "object_sha", "claim_json", "created_utc"]})
        if row["ref"] in refs:
            raise RecoveryError("duplicate journal claim ref")
        body = {k: v for k, v in document.items() if k != "record_sha"}
        expected = hashlib.sha256(compact_json(body).encode("utf-8")).hexdigest()
        if document["record_sha"] != expected:
            raise RecoveryError("journal record hash mismatch")
        refs.add(row["ref"])
        records.append(document)
        prev = document["record_sha"]
    return records


def journal_row(document):
    return validate_row_identity({k: document[k] for k in ["ref", "object_sha", "claim_json", "created_utc"]})


def append_journal(path, records, rows):
    """Append whole canonical records and fsync before any new DB commit."""
    records = list(records)
    if not rows:
        return records
    seq = len(records)
    prev = records[-1]["record_sha"] if records else ZERO_HEAD
    encoded = []
    for row in sorted(rows, key=lambda item: (item["created_utc"], item["ref"])):
        seq += 1
        document = journal_record(row, seq, prev)
        encoded.append(compact_json(document).encode("utf-8") + b"\n")
        records.append(document)
        prev = document["record_sha"]
    flags = os.O_WRONLY | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(Path(path)), flags)
    try:
        for payload in encoded:
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short journal write")
                view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    return records


def write_all(fd, payload):
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short durable-file write")
        view = view[written:]


def recovery_fault(point):
    """Synthetic-only real process exits; never active in ordinary deployment."""
    if os.environ.get("LGT_SYNTHETIC_ONLY") != "1":
        return
    if os.environ.get("LGT_TEST_RECOVERY_FAULT") == point:
        os._exit(RECOVERY_EXIT_CODES[point])


def rewrite_journal_atomic(path, records, rows):
    """Rebuild a valid active journal without exposing a partial replacement.

    Temporary-file bytes are not authoritative evidence. Until os.replace, the
    old valid active journal remains untouched; after it, the complete union is
    visible. Directory fsync is issued, but power-loss durability is not claimed.
    """
    path = Path(path)
    records = list(records)
    seq = len(records)
    prev = records[-1]["record_sha"] if records else ZERO_HEAD
    for row in sorted(rows, key=lambda item: (item["created_utc"], item["ref"])):
        seq += 1
        document = journal_record(row, seq, prev)
        records.append(document)
        prev = document["record_sha"]
    payload = b"".join(compact_json(document).encode("utf-8") + b"\n" for document in records)
    temporary = Path(str(path) + ".rebuild.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(temporary), flags, 0o600)
    try:
        recovery_fault("BEFORE_REBUILD_WRITE")
        if os.environ.get("LGT_SYNTHETIC_ONLY") == "1" and os.environ.get("LGT_TEST_RECOVERY_FAULT") == "PARTIAL_REBUILD_TEMP":
            write_all(fd, payload[:max(1, len(payload) // 2)])
            os.fsync(fd)
            os._exit(RECOVERY_EXIT_CODES["PARTIAL_REBUILD_TEMP"])
        write_all(fd, payload)
        os.fsync(fd)
        recovery_fault("AFTER_TEMP_FSYNC_BEFORE_RENAME")
    finally:
        os.close(fd)
    os.replace(str(temporary), str(path))
    recovery_fault("AFTER_RENAME_BEFORE_DIR_FSYNC")
    fsync_dir(path.parent)
    return records


def ensure_schema(path):
    with sqlite3.connect(str(path)) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS claims(
               ref TEXT PRIMARY KEY,
               object_sha TEXT NOT NULL,
               claim_json TEXT NOT NULL,
               created_utc TEXT NOT NULL
            ) WITHOUT ROWID"""
        )
        connection.execute("PRAGMA user_version=153")
        connection.commit()
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RecoveryError("SQLite integrity_check failed")


def read_db(path):
    try:
        with sqlite3.connect(str(path)) as connection:
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RecoveryError("SQLite integrity_check failed")
            rows = connection.execute(
                "SELECT ref,object_sha,claim_json,created_utc FROM claims ORDER BY ref"
            ).fetchall()
    except RecoveryError:
        raise
    except Exception as exc:
        raise RecoveryError("unreadable or corrupt claim database") from exc
    result = {}
    for values in rows:
        row = validate_row_identity(dict(zip(["ref", "object_sha", "claim_json", "created_utc"], values)))
        result[row["ref"]] = row
    return result


def union_certificate(db_path, journal_path, db_existed, journal_existed, db_before, journal_before, recovered_to_db, recovered_to_journal):
    db_after = read_db(db_path)
    journal_after = read_journal(journal_path)
    journal_map = {document["ref"]: journal_row(document) for document in journal_after}
    if db_after != journal_map:
        raise RecoveryError("post-recovery DB/journal union mismatch")
    ordered = [db_after[ref] for ref in sorted(db_after)]
    return {
        "schema": CERT_SCHEMA,
        "status": "RECONCILED",
        "contract": CONTRACT,
        "db_existed_at_start": db_existed,
        "journal_existed_at_start": journal_existed,
        "db_before_count": len(db_before or {}),
        "journal_before_count": len(journal_before),
        "recovered_to_db": sorted(recovered_to_db),
        "recovered_to_journal": sorted(recovered_to_journal),
        "claim_count": len(ordered),
        "journal_seq": len(journal_after),
        "journal_head": journal_after[-1]["record_sha"] if journal_after else ZERO_HEAD,
        "union_sha256": hashlib.sha256(compact_json(ordered).encode("utf-8")).hexdigest(),
        "integrity_check": "ok",
    }


def initialize_recovery(db_path, journal_path):
    """Materialize exactly the union of valid claims preserved by either copy."""
    db_path, journal_path = Path(db_path), Path(journal_path)
    if db_path.absolute() == journal_path.absolute():
        raise RecoveryError("DB and journal must be distinct files")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    db_exists = db_path.exists()
    journal_exists = journal_path.exists()
    if not journal_exists:
        # A surviving valid DB is sufficient evidence for its own rows. Recreate
        # an empty log and let union reconciliation append those rows; claims
        # absent from both copies remain outside the survival guarantee.
        create_empty_journal(journal_path)
    journal_records = read_journal(journal_path)
    journal_before = list(journal_records)
    ensure_schema(db_path)
    db_rows = read_db(db_path)
    journal_rows = {document["ref"]: journal_row(document) for document in journal_records}
    union = {}
    for ref in sorted(set(db_rows) | set(journal_rows)):
        left, right = db_rows.get(ref), journal_rows.get(ref)
        if left is not None and right is not None and left != right:
            raise RecoveryError("conflicting DB/journal claim identity")
        union[ref] = left if left is not None else right
    missing_journal = [db_rows[ref] for ref in sorted(set(db_rows) - set(journal_rows))]
    missing_db = [journal_rows[ref] for ref in sorted(set(journal_rows) - set(db_rows))]
    if missing_journal:
        journal_records = rewrite_journal_atomic(journal_path, journal_records, missing_journal)
    if missing_db:
        connection = sqlite3.connect(str(db_path), timeout=10, isolation_level=None)
        try:
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            for row in missing_db:
                connection.execute(
                    "INSERT INTO claims(ref,object_sha,claim_json,created_utc) VALUES(?,?,?,?)",
                    (row["ref"], row["object_sha"], row["claim_json"], row["created_utc"]),
                )
            recovery_fault("AFTER_DB_INSERT_BEFORE_COMMIT")
            connection.commit()
            recovery_fault("AFTER_DB_COMMIT_BEFORE_CERT")
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
    return union_certificate(
        db_path, journal_path, db_exists, journal_exists, db_rows, journal_before,
        recovered_to_db=[row["ref"] for row in missing_db],
        recovered_to_journal=[row["ref"] for row in missing_journal],
    )


class RecoveryService:
    def __init__(self, db_path, journal_path, token, clock=None, fault=None):
        if not token:
            raise ValueError("nonempty coordinator token required")
        self.db_path, self.journal_path = Path(db_path), Path(journal_path)
        self.token = token
        self.clock = clock or utc_now
        self.fault = fault
        self.poisoned = False
        self.poison_reason = None
        # One service-level critical section covers admission, journal append,
        # DB commit, and the durable post-commit recovery certificate.
        self.admission_lock = threading.RLock()
        self.certificate = initialize_recovery(self.db_path, self.journal_path)

    def _base(self):
        return {
            "authority_contract": CONTRACT,
            "recovery_verified": not self.poisoned,
            "journal_seq": self.certificate["journal_seq"],
            "journal_head": self.certificate["journal_head"],
            "claim_count": self.certificate["claim_count"],
        }

    def read(self, ref):
        if self.poisoned:
            return 503, {"error": "service poisoned; restart reconciliation required", "recovery_verified": False}
        if not REF_RE.fullmatch(ref):
            return 400, {"error": "invalid ref"}
        rows = read_db(self.db_path)
        row = rows.get(ref)
        payload = self._base()
        payload["ref"] = ref
        if row is None:
            return 404, payload
        payload["object_sha"] = row["object_sha"]
        return 200, payload

    def _partial_crash(self, records, row):
        document = journal_record(row, len(records) + 1, records[-1]["record_sha"] if records else ZERO_HEAD)
        payload = compact_json(document).encode("utf-8") + b"\n"
        fd = os.open(str(self.journal_path), os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, payload[:max(1, len(payload) // 2)])
            os.fsync(fd)
        finally:
            os.close(fd)
        os._exit(103)

    def create(self, document):
        with self.admission_lock:
            return self._create_locked(document)

    def _create_locked(self, document):
        if self.poisoned:
            return 503, {"error": "service poisoned; restart reconciliation required", "recovery_verified": False}
        if not isinstance(document, dict) or set(document) != {"ref", "object_sha", "claim"}:
            return 400, {"error": "invalid claim request schema"}
        claim = document["claim"]
        if not isinstance(claim, dict) or claim.get("protocol") != PROTOCOL:
            return 422, {"error": "current recovery protocol required", "created": False}
        try:
            row = claim_row(document["ref"], claim, self.clock())
            if row["object_sha"] != document["object_sha"]:
                raise RecoveryError("supplied object identity mismatch")
        except Exception:
            return 400, {"error": "invalid claim"}
        ref = row["ref"]
        connection = sqlite3.connect(str(self.db_path), timeout=10, isolation_level=None)
        appended = False
        try:
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute("SELECT object_sha FROM claims WHERE ref=?", (ref,)).fetchone()
            if existing is not None:
                connection.rollback()
                payload = self._base()
                payload.update({"created": False, "ref": ref, "object_sha": existing[0]})
                return 409, payload
            records = read_journal(self.journal_path)
            if self.fault == "BEFORE_JOURNAL":
                os._exit(100)
            if self.fault == "PARTIAL_JOURNAL_WRITE":
                self._partial_crash(records, row)
            append_journal(self.journal_path, records, [row])
            appended = True
            if self.fault == "AFTER_JOURNAL_BEFORE_DB":
                os._exit(101)
            cursor = connection.execute(
                "INSERT OR IGNORE INTO claims(ref,object_sha,claim_json,created_utc) VALUES(?,?,?,?)",
                (row["ref"], row["object_sha"], row["claim_json"], row["created_utc"]),
            )
            if cursor.rowcount != 1:
                raise sqlite3.IntegrityError("claim appeared after journal append")
            connection.commit()
            if self.fault == "AFTER_COMMIT_BEFORE_201":
                os._exit(102)
        except Exception as exc:
            try:
                connection.rollback()
            except Exception:
                pass
            if appended:
                self.poisoned = True
                self.poison_reason = type(exc).__name__
            return 503, {"error": "coordinator unavailable; no retry", "created": False, "recovery_verified": False}
        finally:
            connection.close()
        # Recompute from durable state before exposing a new head.
        try:
            self.certificate = initialize_recovery(self.db_path, self.journal_path)
        except Exception as exc:
            self.poisoned = True
            self.poison_reason = type(exc).__name__
            return 503, {"error": "post-commit verification failed; no retry", "created": False, "recovery_verified": False}
        payload = self._base()
        payload.update({"created": True, "ref": ref, "object_sha": row["object_sha"]})
        return 201, payload


class RecoveryHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def release_instance_lock(self):
        fd = getattr(self, "instance_lock_fd", None)
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
                self.instance_lock_fd = None

    def server_close(self):
        super().server_close()
        self.release_instance_lock()


def acquire_instance_lock(db_path):
    lock_path = Path(str(Path(db_path)) + ".instance.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        os.close(fd)
        raise RecoveryError("another coordinator instance holds this DB lock")
    return fd


def make_server(db_path, host="127.0.0.1", port=0, token="", journal_path=None, clock=None, fault=None):
    if not token:
        raise ValueError("nonempty coordinator token required")
    synthetic = os.environ.get("LGT_SYNTHETIC_ONLY") == "1"
    if (fault or clock is not None) and not synthetic:
        raise RecoveryError("fault injection and fixed clocks are synthetic-only")
    db_path = Path(db_path)
    journal_path = Path(journal_path) if journal_path is not None else Path(str(db_path) + ".claims.jsonl")
    lock_fd = acquire_instance_lock(db_path)
    try:
        service = RecoveryService(db_path, journal_path, token, clock=clock, fault=fault)

        class Handler(BaseHTTPRequestHandler):
            server_version = "LGTRecoveryCoordinator/153"

            def log_message(self, fmt, *args):
                return

            def _authorized(self):
                value = self.headers.get("Authorization", "")
                return hmac.compare_digest(value, "".join(["Bearer ", token]))

            def _send(self, status, payload):
                body = compact_json(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if not self._authorized():
                    self._send(403, {"error": "forbidden"})
                    return
                path = urlparse(self.path).path
                try:
                    if path == "/health":
                        self._send(200 if not service.poisoned else 503, service._base())
                        return
                    if not path.startswith("/claims/"):
                        self._send(404, {"error": "not found"})
                        return
                    status, payload = service.read(unquote(path[len("/claims/"):]))
                    self._send(status, payload)
                except Exception:
                    self._send(503, {"error": "coordinator read unavailable", "recovery_verified": False})

            def do_POST(self):
                if not self._authorized():
                    self._send(403, {"error": "forbidden"})
                    return
                if urlparse(self.path).path != "/claims":
                    self._send(404, {"error": "not found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 65536:
                        raise ValueError("invalid body size")
                    document = strict_json_bytes(self.rfile.read(length))
                except Exception:
                    self._send(400, {"error": "invalid claim"})
                    return
                try:
                    status, payload = service.create(document)
                    self._send(status, payload)
                except Exception:
                    service.poisoned = True
                    self._send(503, {"error": "coordinator create unavailable; no retry", "recovery_verified": False})

        server = RecoveryHTTPServer((host, port), Handler)
        server.daemon_threads = True
        server.instance_lock_fd = lock_fd
        server.service = service
        server.recovery_certificate = service.certificate
        return server
    except Exception:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
        raise


def serve_in_thread(db_path, token, host="127.0.0.1", journal_path=None, clock=None, fault=None):
    server = make_server(
        db_path, host=host, port=0, token=token, journal_path=journal_path, clock=clock, fault=fault
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def stop_threaded(server, thread):
    server.shutdown()
    thread.join(timeout=10)
    server.server_close()
    if thread.is_alive():
        raise RuntimeError("coordinator thread did not stop")


def write_ready_file(path, server):
    path = Path(path)
    payload = compact_json({"host": server.server_address[0], "port": server.server_address[1]}).encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)


def main():
    database = os.environ.get("LGT_COORDINATOR_DB", "")
    token = os.environ.get("LGT_COORDINATOR_TOKEN", "")
    if not database or not token:
        raise RuntimeError("LGT_COORDINATOR_DB and LGT_COORDINATOR_TOKEN required")
    synthetic = os.environ.get("LGT_SYNTHETIC_ONLY") == "1"
    fault = os.environ.get("LGT_TEST_FAULT", "") if synthetic else None
    fixed = os.environ.get("LGT_TEST_CLOCK", "") if synthetic else ""
    clock = (lambda: fixed) if fixed else None
    server = make_server(
        database,
        host=os.environ.get("LGT_COORDINATOR_HOST", "127.0.0.1"),
        port=int(os.environ.get("LGT_COORDINATOR_PORT", "0")),
        token=token,
        journal_path=os.environ.get("LGT_COORDINATOR_JOURNAL") or None,
        clock=clock,
        fault=fault or None,
    )
    ready = os.environ.get("LGT_COORDINATOR_READY_FILE", "")
    if ready:
        write_ready_file(ready, server)
    print(json.dumps({
        "listening": server.server_address[0] + ":" + str(server.server_address[1]),
        "tls_termination_included": False,
        "recovery_verified": True,
        "contract": CONTRACT,
    }))
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
