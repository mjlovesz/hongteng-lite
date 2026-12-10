"""Durable file mailboxes with byte-offset cursors, tolerant reads and dead letters.

The transport validates only the common envelope. Payload strategies belong to
the consumer that understands the message type, so an older transport can carry
a newer interaction without loading its plugin.

Performance model: the cursor stores both a record position and a byte offset, so
reading unread messages seeks to the offset instead of re-parsing the whole
inbox. Waiting consumers compare the inbox size before taking the lock. Duplicate
detection uses a small bucketed index instead of scanning every stored message.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .messages import MessageEnvelope, ProtocolError, utc_now, validate_role_name
from .filelock import FileLock

DEFAULT_MAX_MESSAGE_BYTES = 1024 * 1024
CURSOR_VERSION = 2
OnInvalid = Literal["raise", "dead_letter"]


class MailboxError(RuntimeError):
    pass


class InvalidMessageError(MailboxError):
    """A stored inbox record violates the common envelope or is not JSON."""

    def __init__(self, role: str, record: dict[str, Any], reason: str) -> None:
        super().__init__(f"invalid message in {role}: {reason}")
        self.role = role
        self.record = record
        self.reason = reason
        self.message_id = record.get("message_id") if isinstance(record.get("message_id"), str) else None


@dataclass(slots=True)
class _Cursor:
    position: int
    offset: int
    acked: list[str]


@dataclass(slots=True)
class _Line:
    raw: str
    data: dict[str, Any] | None
    error: str | None
    end_offset: int

    @property
    def message_id(self) -> str | None:
        value = self.data.get("message_id") if self.data else None
        return value if isinstance(value, str) else None

    @property
    def run_id(self) -> str | None:
        value = self.data.get("run_id") if self.data else None
        return value if isinstance(value, str) else None


@dataclass(slots=True)
class _View:
    """All lines from the cursor offset plus the indices that are still unread."""

    cursor: _Cursor
    lines: list[_Line]
    unread: list[int]


@dataclass(slots=True)
class Claim:
    """One message taken for this process alone, and the lock that keeps it that way.

    The message stays in the mailbox (only an acknowledgement moves the cursor past it); the claim
    is what tells the other processes to leave it alone. The lock is an OS lock, so a process that
    dies releases it and the message becomes takeable again — there is no claim to expire.
    """

    message: MessageEnvelope
    attempt: int
    lock: FileLock

    def release(self) -> None:
        """Let go of the message (after acknowledging, rejecting, or leaving it to be retried)."""
        self.lock.__exit__(None, None, None)


class FileMailbox:
    """Append-only JSONL inbox, offset cursor, dedup index and dead-letter log per role."""

    def __init__(
        self,
        root: str | Path,
        *,
        namespace: str | None = None,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
    ) -> None:
        base = Path(root)
        if namespace is not None:
            try:
                validate_role_name(namespace, field="namespace")
            except ProtocolError as error:
                raise MailboxError(str(error)) from error
            base = base / namespace
        if max_message_bytes <= 0:
            raise MailboxError("max_message_bytes must be positive")
        self.base_root = Path(root)
        self.root = base
        self.max_message_bytes = max_message_bytes
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ paths

    def _role_dir(self, role: str) -> Path:
        try:
            validate_role_name(role, field="role")
        except ProtocolError as error:
            raise MailboxError(str(error)) from error
        return self.root / role

    def _inbox(self, role: str) -> Path:
        return self._role_dir(role) / "inbox.jsonl"

    def _cursor(self, role: str) -> Path:
        return self._role_dir(role) / "read_cursor.json"

    def _dead_letter(self, role: str) -> Path:
        return self._role_dir(role) / "dead_letter.jsonl"

    def _attempts(self, role: str) -> Path:
        return self._role_dir(role) / "attempts.json"

    def _claims(self, role: str) -> Path:
        return self._role_dir(role) / "claims.json"

    def _claim_lock(self, role: str, message_id: str) -> Path:
        """One lock file per message: held while that message is being processed."""
        digest = hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:32]
        return self._role_dir(role) / "claims" / f"{digest}.lock"

    def _index_dir(self, role: str) -> Path:
        return self._role_dir(role) / "index"

    def _bucket_path(self, role: str, message_id: str) -> Path:
        bucket = hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:2]
        return self._index_dir(role) / f"{bucket}.jsonl"

    # ------------------------------------------------------------------- send

    def send(self, message: MessageEnvelope) -> bool:
        """Append once; return True when newly persisted and False on exact duplicate."""
        message.validate_envelope()
        raw = message.to_json()
        if len(raw.encode("utf-8")) > self.max_message_bytes:
            raise MailboxError(
                f"message exceeds {self.max_message_bytes} bytes; store large data as an artifact reference"
            )
        role = message.recipient
        role_dir = self._role_dir(role)
        role_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        with FileLock(role_dir / ".mailbox.lock"):
            self._ensure_index(role)
            entries = self._index_entries(role, message.message_id)
            if entries is None:
                self._rebuild_index_unlocked(role)
                entries = self._index_entries(role, message.message_id)
            if entries is None:
                raise MailboxError(f"dedup index for {role} is unreadable; run rebuild_index")
            for entry in entries:
                if entry.get("message_id") != message.message_id:
                    continue
                if entry.get("sha256") != digest:
                    raise MailboxError(f"message_id already belongs to different content: {message.message_id}")
                return False
            with self._inbox(role).open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(raw + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            self._append_index(role, message.message_id, digest)
        return True

    def rebuild_index(self, role: str) -> int:
        """Rebuild the dedup index from the inbox; returns the indexed message count."""
        role_dir = self._role_dir(role)
        role_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(role_dir / ".mailbox.lock"):
            return self._rebuild_index_unlocked(role)

    # ------------------------------------------------------------------- read

    def peek(
        self,
        role: str,
        *,
        limit: int | None = None,
        wait: bool = False,
        timeout: float | None = None,
        poll_interval: float = 0.1,
        run_id: str | None = None,
        on_invalid: OnInvalid = "dead_letter",
    ) -> list[MessageEnvelope]:
        """Return unread messages without advancing past the messages it returns.

        Invalid records that appear before any returned message are still moved to
        the dead-letter log so a single bad record cannot block the mailbox.
        """
        return self._read(
            role,
            limit=limit,
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            advance=False,
            run_id=run_id,
            on_invalid=on_invalid,
        )

    def consume(
        self,
        role: str,
        *,
        limit: int | None = None,
        wait: bool = False,
        timeout: float | None = None,
        poll_interval: float = 0.1,
        run_id: str | None = None,
        on_invalid: OnInvalid = "dead_letter",
    ) -> list[MessageEnvelope]:
        """Return unread messages and mark exactly those messages as handled."""
        return self._read(
            role,
            limit=limit,
            wait=wait,
            timeout=timeout,
            poll_interval=poll_interval,
            advance=True,
            run_id=run_id,
            on_invalid=on_invalid,
        )

    def _read(
        self,
        role: str,
        *,
        limit: int | None,
        wait: bool,
        timeout: float | None,
        poll_interval: float,
        advance: bool,
        run_id: str | None,
        on_invalid: OnInvalid,
    ) -> list[MessageEnvelope]:
        if limit is not None and limit < 1:
            raise MailboxError("limit must be >= 1")
        if on_invalid not in ("raise", "dead_letter"):
            raise MailboxError("on_invalid must be 'raise' or 'dead_letter'")
        started = time.monotonic()
        idle_size: int | None = None
        while True:
            inbox = self._inbox(role)
            if wait and idle_size is not None:
                current = inbox.stat().st_size if inbox.exists() else 0
                if current == idle_size:
                    if timeout is not None and time.monotonic() - started >= timeout:
                        return []
                    time.sleep(poll_interval)
                    continue
            role_dir = self._role_dir(role)
            role_dir.mkdir(parents=True, exist_ok=True)
            evicted = False
            with FileLock(role_dir / ".mailbox.lock"):
                view = self._load(role)
                if not view.unread:
                    idle_size = inbox.stat().st_size if inbox.exists() else 0
                else:
                    messages: list[MessageEnvelope] = []
                    consumed: set[int] = set()
                    retained = False
                    for index in view.unread:
                        if limit is not None and len(messages) >= limit:
                            break
                        line = view.lines[index]
                        envelope, error = self._envelope(line)
                        if envelope is None:
                            if on_invalid == "raise":
                                raise InvalidMessageError(role, line.data or {"raw": line.raw}, error or "invalid record")
                            if not retained:
                                self._dead_letter_line(role, line, error or "invalid record")
                                consumed.add(index)
                                evicted = True
                            continue
                        if run_id is not None and envelope.run_id != run_id:
                            retained = True
                            continue
                        messages.append(envelope)
                        if advance:
                            consumed.add(index)
                        else:
                            retained = True
                    if consumed:
                        self._commit(role, view, consumed)
                    if messages:
                        return messages
                    if not evicted:
                        idle_size = inbox.stat().st_size if inbox.exists() else 0
            if evicted:
                continue
            if not wait or (timeout is not None and time.monotonic() - started >= timeout):
                return []
            time.sleep(poll_interval)

    def acknowledge(self, role: str, message_id: str, *, in_order: bool = True) -> None:
        """Mark one unread message as handled.

        Messages of the same run must be acknowledged in mailbox order — unless the mailbox is one
        whose messages are processed in parallel (`in_order=False`), where each sender's request is
        answered on its own and the order they finish in says nothing about the order they arrived.
        """
        role_dir = self._role_dir(role)
        role_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(role_dir / ".mailbox.lock"):
            view = self._load(role)
            try:
                index = self._locate(role, view, message_id)
            except MailboxError:
                # Re-acknowledging an already handled message stays a no-op.
                if self._already_handled(role, view.cursor, message_id):
                    return
                raise
            if in_order:
                self._require_order(role, view, index, message_id)
            self._commit(role, view, {index})
            self._remove_attempt(role, message_id)
            self._forget_claim(role, message_id)

    def claim_next(self, role: str) -> Claim | None:
        """Take the first unread message nobody is working on, for this process alone.

        A mailbox whose messages are processed in parallel has no queue turn to wait for: every
        process claims one message and starts on it at once. Order is still first come, first
        served — the first unread message that can be taken is taken — and a message whose claimer
        died is takeable again: its claim lock is an OS lock and went with that process.
        """
        role_dir = self._role_dir(role)
        role_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(role_dir / ".mailbox.lock"):
            view = self._load(role)
            claims = self._read_claims(role)
            evicted: set[int] = set()
            for index in view.unread:
                line = view.lines[index]
                envelope, error = self._envelope(line)
                if envelope is None:  # a broken record must not block the ones behind it
                    self._dead_letter_line(role, line, error or "invalid record")
                    evicted.add(index)
                    continue
                lock = FileLock(self._claim_lock(role, envelope.message_id), timeout=0.0)
                try:
                    lock.__enter__()
                except TimeoutError:
                    continue  # somebody is on it
                attempts = self._read_attempts(role)
                current = attempts.get(envelope.message_id, {"count": 0})
                current["count"] = int(current.get("count", 0)) + 1
                attempts[envelope.message_id] = current
                self._write_json(self._attempts(role), {"messages": attempts})
                claims[envelope.message_id] = {"pid": os.getpid(), "at": utc_now()}
                self._write_json(self._claims(role), {"claims": claims})
                if evicted:
                    self._commit(role, view, evicted)
                return Claim(envelope, int(current["count"]), lock)
            if evicted:
                self._commit(role, view, evicted)
            return None

    def release_claim(self, role: str, message_id: str) -> None:
        """Forget a claim that does not end in an acknowledgement (the message is left to be retried)."""
        role_dir = self._role_dir(role)
        with FileLock(role_dir / ".mailbox.lock"):
            self._forget_claim(role, message_id)

    def unclaimed(self, role: str) -> list[MessageEnvelope]:
        """Unread messages nobody is working on right now, oldest first.

        Asked by the patrol: mail waiting here with all its claims free means the processes that
        were on it are gone.
        """
        role_dir = self._role_dir(role)
        role_dir.mkdir(parents=True, exist_ok=True)
        found: list[MessageEnvelope] = []
        with FileLock(role_dir / ".mailbox.lock"):
            view = self._load(role)
            for index in view.unread:
                envelope, _ = self._envelope(view.lines[index])
                if envelope is None:
                    continue
                lock = FileLock(self._claim_lock(role, envelope.message_id), timeout=0.0)
                try:
                    lock.__enter__()
                except TimeoutError:
                    continue  # somebody is on it
                lock.__exit__(None, None, None)
                found.append(envelope)
        return found

    def record_attempt(self, role: str, message_id: str, *, error: str | None = None) -> int:
        """Persist and return the processing attempt count for one unread message."""
        role_dir = self._role_dir(role)
        role_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(role_dir / ".mailbox.lock"):
            view = self._load(role)
            self._locate(role, view, message_id)
            attempts = self._read_attempts(role)
            current = attempts.get(message_id, {"count": 0})
            current["count"] = int(current.get("count", 0)) + 1
            if error is not None:
                current["last_error"] = error
            attempts[message_id] = current
            self._write_json(self._attempts(role), {"messages": attempts})
            return int(current["count"])

    def record_error(self, role: str, message_id: str, error: str) -> None:
        role_dir = self._role_dir(role)
        role_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(role_dir / ".mailbox.lock"):
            view = self._load(role)
            self._locate(role, view, message_id)
            attempts = self._read_attempts(role)
            current = attempts.setdefault(message_id, {"count": 1})
            current["last_error"] = error
            self._write_json(self._attempts(role), {"messages": attempts})

    def reject(
        self,
        role: str,
        message_id: str | None,
        reason: str,
        *,
        handler: str | None = None,
        in_order: bool = True,
    ) -> dict[str, Any]:
        """Move one unread message to the durable dead-letter log."""
        if not isinstance(reason, str) or not reason:
            raise MailboxError("reject reason must be a non-empty string")
        role_dir = self._role_dir(role)
        role_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(role_dir / ".mailbox.lock"):
            view = self._load(role)
            if not view.unread:
                raise MailboxError(f"unknown unread message_id: {message_id}")
            index = view.unread[0] if message_id is None else self._locate(role, view, message_id)
            if in_order:
                self._require_order(role, view, index, message_id)
            attempts = self._read_attempts(role)
            attempt = int(attempts.get(message_id or "", {}).get("count", 1))
            entry = self._dead_letter_line(role, view.lines[index], reason, handler=handler, attempt=attempt)
            self._commit(role, view, {index})
            if message_id is not None:
                self._remove_attempt(role, message_id)
                self._forget_claim(role, message_id)
            return entry

    def dead_letters(self, role: str) -> list[dict[str, Any]]:
        role_dir = self._role_dir(role)
        role_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(role_dir / ".mailbox.lock"):
            return self._read_dead_letters(role)

    def dead_letter_path(self, role: str) -> Path:
        return self._dead_letter(role)

    def history(self, role: str) -> list[MessageEnvelope]:
        role_dir = self._role_dir(role)
        role_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(role_dir / ".mailbox.lock"):
            messages = []
            for line in self._scan(role, 0):
                envelope, error = self._envelope(line)
                if envelope is None:
                    raise InvalidMessageError(role, line.data or {"raw": line.raw}, error or "invalid record")
                messages.append(envelope)
            return messages

    def unread_count(self, role: str) -> int:
        role_dir = self._role_dir(role)
        role_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(role_dir / ".mailbox.lock"):
            return len(self._load(role).unread)

    # -------------------------------------------------------------- internals

    def _load(self, role: str) -> _View:
        """Return every line from the cursor offset and the unread indices."""
        cursor = self._read_cursor(role)
        lines = self._scan(role, cursor.offset)
        acked = set(cursor.acked)
        unread = [index for index, line in enumerate(lines) if line.message_id not in acked]
        return _View(cursor, lines, unread)

    def _commit(self, role: str, view: _View, consumed: set[int]) -> None:
        """Advance the contiguous head and record out-of-order acknowledgements.

        ``consumed`` holds indices into ``view.lines``. Pruning uses the full line
        list so an out-of-order acknowledgement is never dropped by a filtered view.
        """
        acked = set(view.cursor.acked)
        position = view.cursor.position
        offset = view.cursor.offset
        blocked = False
        for index, line in enumerate(view.lines):
            if index not in consumed:
                blocked = True
                continue
            if not blocked:
                position += 1
                offset = line.end_offset
            elif line.message_id is not None:
                acked.add(line.message_id)
        remaining = {line.message_id for line in view.lines if line.end_offset > offset}
        acked = {item for item in acked if item in remaining}
        self._write_cursor(role, _Cursor(position, offset, sorted(item for item in acked if item)))

    def _locate(self, role: str, view: _View, message_id: str) -> int:
        for index in view.unread:
            if view.lines[index].message_id == message_id:
                return index
        raise MailboxError(f"unknown unread message_id: {message_id}")

    def _already_handled(self, role: str, cursor: _Cursor, message_id: str) -> bool:
        if cursor.offset <= 0:
            return False
        for line in self._scan(role, 0):
            if line.end_offset > cursor.offset:
                break
            if line.message_id == message_id:
                return True
        return False

    def _require_order(self, role: str, view: _View, index: int, message_id: str | None) -> None:
        position = view.unread.index(index)
        if position == 0:
            return
        target = view.lines[index].run_id
        for earlier_index in view.unread[:position]:
            earlier_run = view.lines[earlier_index].run_id
            if earlier_run is None or target is None or earlier_run == target:
                raise MailboxError("messages of the same run must be processed in mailbox order")

    def _scan(self, role: str, offset: int) -> list[_Line]:
        path = self._inbox(role)
        if not path.exists():
            return []
        lines: list[_Line] = []
        with path.open("rb") as handle:
            handle.seek(offset)
            position = offset
            for chunk in handle:
                position += len(chunk)
                text = chunk.decode("utf-8", errors="replace")
                if not text.strip():
                    continue
                stripped = text.rstrip("\r\n")
                try:
                    data = json.loads(stripped)
                except json.JSONDecodeError as error:
                    lines.append(_Line(stripped, None, f"corrupt JSON: {error}", position))
                    continue
                if not isinstance(data, dict):
                    lines.append(_Line(stripped, None, "record must be a JSON object", position))
                    continue
                lines.append(_Line(stripped, data, None, position))
        return lines

    @staticmethod
    def _envelope(line: _Line) -> tuple[MessageEnvelope | None, str | None]:
        if line.data is None:
            return None, line.error or "record is not a JSON object"
        try:
            return MessageEnvelope.from_dict(line.data), None
        except (ProtocolError, TypeError, ValueError) as error:
            return None, str(error)

    def _read_cursor(self, role: str) -> _Cursor:
        path = self._cursor(role)
        if not path.exists():
            return _Cursor(0, 0, [])
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise MailboxError(f"invalid cursor file: {path}") from error
        position = value.get("position") if isinstance(value, dict) else None
        if not isinstance(position, int) or position < 0:
            raise MailboxError(f"invalid cursor file: {path}")
        offset = value.get("offset")
        acked = [item for item in value.get("acked", []) if isinstance(item, str)] if isinstance(value, dict) else []
        inbox = self._inbox(role)
        size = inbox.stat().st_size if inbox.exists() else 0
        if not isinstance(offset, int) or offset < 0 or offset > size or (offset == 0 and position > 0):
            offset = self._offset_for_position(role, position)
        return _Cursor(position, offset, acked)

    def _offset_for_position(self, role: str, position: int) -> int:
        if position == 0:
            return 0
        lines = self._scan(role, 0)
        if position > len(lines):
            raise MailboxError(f"invalid read cursor for {role}: {position}")
        return lines[position - 1].end_offset

    def _write_cursor(self, role: str, cursor: _Cursor) -> None:
        self._write_json(
            self._cursor(role),
            {"version": CURSOR_VERSION, "position": cursor.position, "offset": cursor.offset, "acked": cursor.acked},
        )

    def _dead_letter_line(
        self,
        role: str,
        line: _Line,
        reason: str,
        *,
        handler: str | None = None,
        attempt: int = 1,
    ) -> dict[str, Any]:
        entry = {
            "message": line.data,
            "raw": None if line.data is not None else line.raw,
            "reason": reason,
            "handler": handler,
            "attempt": attempt,
            "rejected_at": utc_now(),
        }
        existing = self._read_dead_letters(role)
        if not any(self._same_dead_letter(item, entry) for item in existing):
            with self._dead_letter(role).open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        return entry

    @staticmethod
    def _same_dead_letter(left: dict[str, Any], right: dict[str, Any]) -> bool:
        if left.get("message") is not None or right.get("message") is not None:
            return left.get("message") == right.get("message") and left.get("message") is not None
        return left.get("raw") == right.get("raw")

    def _read_dead_letters(self, role: str) -> list[dict[str, Any]]:
        path = self._dead_letter(role)
        if not path.exists():
            return []
        entries = []
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError as error:
                    raise MailboxError(f"corrupt JSONL {path} at line {line_number}") from error
                if not isinstance(entry, dict):
                    raise MailboxError(f"JSONL record must be an object: {path}:{line_number}")
                entries.append(entry)
        return entries

    def _read_attempts(self, role: str) -> dict[str, dict[str, Any]]:
        path = self._attempts(role)
        if not path.exists():
            return {}
        value = json.loads(path.read_text(encoding="utf-8"))
        messages = value.get("messages") if isinstance(value, dict) else None
        if not isinstance(messages, dict):
            raise MailboxError(f"invalid attempts file: {path}")
        return messages

    def _read_claims(self, role: str) -> dict[str, dict[str, Any]]:
        path = self._claims(role)
        if not path.exists():
            return {}
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise MailboxError(f"invalid claims file: {path}") from error
        claims = value.get("claims") if isinstance(value, dict) else None
        if not isinstance(claims, dict):
            raise MailboxError(f"invalid claims file: {path}")
        return {key: item for key, item in claims.items() if isinstance(key, str) and isinstance(item, dict)}

    def _forget_claim(self, role: str, message_id: str) -> None:
        claims = self._read_claims(role)
        if message_id in claims:
            del claims[message_id]
            self._write_json(self._claims(role), {"claims": claims})

    def _remove_attempt(self, role: str, message_id: str) -> None:
        attempts = self._read_attempts(role)
        if message_id in attempts:
            del attempts[message_id]
            self._write_json(self._attempts(role), {"messages": attempts})

    # ------------------------------------------------------------ dedup index

    def _ensure_index(self, role: str) -> None:
        if self._index_dir(role).exists():
            return
        if self._inbox(role).exists() and self._inbox(role).stat().st_size > 0:
            self._rebuild_index_unlocked(role)
        else:
            self._index_dir(role).mkdir(parents=True, exist_ok=True)

    def _index_entries(self, role: str, message_id: str) -> list[dict[str, Any]] | None:
        """Return bucket entries, or None when the bucket is missing or corrupt."""
        path = self._bucket_path(role, message_id)
        if not path.exists():
            return []
        entries: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                return None
            if isinstance(entry, dict):
                entries.append(entry)
        return entries

    def _append_index(self, role: str, message_id: str, digest: str) -> None:
        path = self._bucket_path(role, message_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps({"message_id": message_id, "sha256": digest}, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _rebuild_index_unlocked(self, role: str) -> int:
        index_dir = self._index_dir(role)
        index_dir.mkdir(parents=True, exist_ok=True)
        for path in index_dir.glob("*.jsonl"):
            path.unlink()
        count = 0
        for line in self._scan(role, 0):
            if line.data is None or line.message_id is None:
                continue
            try:
                canonical = MessageEnvelope.from_dict(line.data).to_json()
            except (ProtocolError, TypeError, ValueError):
                canonical = json.dumps(line.data, ensure_ascii=False, sort_keys=True)
            self._append_index(role, line.message_id, hashlib.sha256(canonical.encode("utf-8")).hexdigest())
            count += 1
        return count

    @staticmethod
    def _write_json(path: Path, value: dict[str, Any]) -> None:
        fd, temporary = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".json", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def direct_message(
    *,
    to: str,
    context: str,
    sender: str = "user",
    run_id: str = "global",
    extensions: dict[str, Any] | None = None,
) -> MessageEnvelope:
    if not isinstance(context, str) or not context:
        raise ProtocolError("context must be a non-empty string")
    return MessageEnvelope(
        kind="DIRECT",
        message_type="agent.message",
        run_id=run_id,
        actor=sender,
        recipient=to,
        payload={"context": context},
        extensions=extensions or {},
    )
