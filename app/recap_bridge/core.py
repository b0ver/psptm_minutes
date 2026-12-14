"""Offline Recap→Minutes contract. No HTTP, Telegram, credentials or application DB access."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Callable, Protocol
from uuid import UUID, uuid5

MAX_BYTES = 20 * 1024 * 1024
MEDIA = {".wav", ".mp3", ".m4a", ".mp4", ".ogg", ".flac", ".webm"}
PROCESSING = {"queued", "processing", "ready", "failed"}
TOKEN_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


class Rejected(Exception):
    """Safe, stable code only."""


@dataclass(frozen=True)
class Principal:
    """From a verified transport; never decoded from a payload or compiler flag."""
    channel: str
    owner: str
    private: bool
    verified: bool


@dataclass(frozen=True)
class Gate:
    both_recorders_clear: bool
    gpu_stt_clear: bool
    conflicting_windows_clear: bool
    first_bot_isolation_proven: bool


@dataclass(frozen=True)
class Upload:
    import_session: str
    title: str
    suffix: str
    recording: bytes
    analysis_types: tuple[str, ...]

    def fields(self) -> dict[str, str]:
        return {
            "title": self.title, "analysis_types": json.dumps(self.analysis_types),
            "import_session": self.import_session, "recording_complete": "true",
        }


@dataclass(frozen=True)
class Receipt:
    meeting_id: str
    status: str


@dataclass(frozen=True)
class Report:
    status: str
    content: str | None = None


class MinutesPort(Protocol):
    """Synthetic contract only; a deployed transport would authenticate to a narrow ingress."""

    def upload(self, request: Upload) -> Receipt: ...
    def report(self, meeting_id: str, report_type: str) -> Report: ...


class Bridge:
    def __init__(self, directory: Path, namespace: UUID, owner: str, report_type: str,
                 authenticate: Callable[[object], Principal], gate: Callable[[], Gate],
                 backend: MinutesPort):
        self.db = directory / "registry.sqlite"
        self.lock = directory / "registry.lock"
        self.namespace, self.owner, self.report_type = namespace, owner, report_type
        self.authenticate, self.gate, self.backend = authenticate, gate, backend
        if directory.stat().st_mode & 0o077:
            raise Rejected("private_registry_required")
        fd = os.open(self.db, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with self._registry() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS uploads (
                import_id TEXT PRIMARY KEY, owner TEXT NOT NULL, fingerprint TEXT NOT NULL,
                meeting_id TEXT UNIQUE, terminal INTEGER NOT NULL DEFAULT 0)""")

    @contextmanager
    def _registry(self):
        fd = os.open(self.lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Rejected("in_flight") from None
            with closing(sqlite3.connect(self.db, isolation_level=None)) as con:
                con.row_factory = sqlite3.Row
                yield con
        finally:
            os.close(fd)

    def _authorize(self, assertion: object) -> None:
        try:
            p = self.authenticate(assertion)
        except Exception:
            raise Rejected("not_allowed") from None
        if (type(p) is not Principal or p.channel != "recap" or p.owner != self.owner
                or p.verified is not True or p.private is not True):
            raise Rejected("not_allowed")

    def _uuid(self, media_key: str) -> str:
        if not isinstance(media_key, str) or not TOKEN_ID.fullmatch(media_key):
            raise Rejected("invalid_media_key")
        return str(uuid5(self.namespace, json.dumps(["recap", self.owner, media_key])))

    def _admit(self):
        try:
            g = self.gate()
        except Exception:
            raise Rejected("admission_not_proven") from None
        if type(g) is not Gate or not all(x is True for x in (
            g.both_recorders_clear, g.gpu_stt_clear, g.conflicting_windows_clear,
            g.first_bot_isolation_proven,
        )):
            raise Rejected("admission_not_proven")

    def submit(self, assertion: object, media_key: str, suffix: str, data: bytes,
               *, on_register: Callable[[sqlite3.Connection], None] | None = None) -> Receipt:
        self._authorize(assertion)
        if (type(data) is not bytes or not 0 < len(data) <= MAX_BYTES or type(suffix) is not str or suffix not in MEDIA):
            raise Rejected("invalid_media")
        import_id = self._uuid(media_key)
        request = Upload(import_id, "ReCap: uploaded recording", suffix, data, (self.report_type,))
        fingerprint = hashlib.sha256(json.dumps([request.fields(), suffix],
                                                sort_keys=True).encode() + b"\0" + data).hexdigest()
        with self._registry() as con:
            row = con.execute("SELECT * FROM uploads WHERE import_id=?", (import_id,)).fetchone()
            if row is not None and (row["owner"] != self.owner or row["fingerprint"] != fingerprint):
                raise Rejected("payload_conflict")
            if row is not None and row["meeting_id"]:
                return Receipt(row["meeting_id"], "accepted")
            if con.execute("SELECT 1 FROM uploads WHERE terminal=0 AND import_id!=?",
                           (import_id,)).fetchone():
                raise Rejected("in_flight")
            self._admit()
            if row is None:
                con.execute("BEGIN")
                con.execute("INSERT INTO uploads(import_id,owner,fingerprint) VALUES (?,?,?)",
                            (import_id, self.owner, fingerprint))
                if on_register:
                    on_register(con)
                con.commit()
            # The row is durable before the side effect. No media or report content is persisted.
            # A lost reply is replayed only with the exact same UUID and fingerprint.
            try:
                receipt = self.backend.upload(request)
                if (type(receipt) is not Receipt or receipt.status not in PROCESSING
                        or str(UUID(receipt.meeting_id)) != receipt.meeting_id):
                    raise ValueError()
            except Exception:
                raise Rejected("submission_uncertain") from None
            con.execute("UPDATE uploads SET meeting_id=? WHERE import_id=?",
                        (receipt.meeting_id, import_id))
            return Receipt(receipt.meeting_id, "accepted")

    def result(self, assertion: object, media_key: str) -> Report:
        self._authorize(assertion)
        return self._result(self._uuid(media_key), self.report_type)

    def _result(self, import_id: str, report_type: str) -> Report:
        """Only for authorized requests and processing the local owner's outbox."""
        with self._registry() as con:
            row = con.execute("SELECT * FROM uploads WHERE import_id=?", (import_id,)).fetchone()
            if row is None or row["owner"] != self.owner:
                raise Rejected("unknown_upload")
            if not row["meeting_id"]:
                return Report("submission_uncertain")
            try:
                result = self.backend.report(row["meeting_id"], report_type)
            except Exception:
                raise Rejected("report_unavailable") from None
            if type(result) is not Report or result.status not in PROCESSING:
                raise Rejected("report_unavailable")
            if result.status == "ready":
                if not isinstance(result.content, str) or not result.content.strip():
                    raise Rejected("empty_report")
                if report_type == self.report_type:
                    con.execute("UPDATE uploads SET terminal=1 WHERE import_id=?", (import_id,))
                return result
            if result.status == "failed" and report_type == self.report_type:
                con.execute("UPDATE uploads SET terminal=1 WHERE import_id=?", (import_id,))
            # Never deliver unaccepted partial content.
            return Report(result.status)
