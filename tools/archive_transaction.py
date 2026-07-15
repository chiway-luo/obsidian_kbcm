#!/usr/bin/env python3
"""Small recoverable file transaction for managed archive writers.

Every target is journaled before replacement.  An active journal is rolled back
on the next run, while a committed journal is only cleaned up.  Transaction
metadata lives below a caller-owned management directory inside the archive.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key in transaction journal")
        value[key] = item
    return value


def _relative(value: Path | str) -> Path:
    raw = str(value).replace("\\", "/")
    candidate = Path(raw)
    if (
        not raw
        or raw == "."
        or candidate.is_absolute()
        or ".." in candidate.parts
        or candidate.as_posix() != raw
    ):
        raise ValueError("transaction path must be a canonical safe relative path")
    return candidate


def _target(root: Path, relative: Path | str) -> Path:
    candidate = _relative(relative)
    resolved = (root / candidate).resolve(strict=False)
    resolved.relative_to(root)
    return resolved


def _reject_symlink_components(root: Path, relative: Path) -> None:
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise RuntimeError("transaction path contains a symbolic link")


def _atomic_bytes(root: Path, relative: Path | str, payload: bytes) -> Path:
    target = _target(root, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return target


def _remove_empty_parents(path: Path, stop: Path) -> None:
    parent = path.parent
    while parent != stop:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


@contextmanager
def archive_lock(root: Path, relative: Path | str) -> Iterator[None]:
    """Hold an advisory one-byte lock on Unix and Windows."""
    relative_path = _relative(relative)
    _reject_symlink_components(root, relative_path)
    lock_path = _target(root, relative_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.exists() and (lock_path.is_symlink() or not lock_path.is_file()):
        raise RuntimeError("archive lock is not a regular file")
    with lock_path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
            os.fsync(handle.fileno())
        handle.seek(0)
        if os.name == "nt":  # pragma: no cover - exercised on Windows CI
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class ArchiveTransaction:
    """Journaled replacements constrained to one archive root."""

    def __init__(
        self,
        root: Path,
        management_root: Path | str,
        *,
        allowed_roots: tuple[Path, ...],
        allowed_files: tuple[Path, ...],
        fail_after_writes: int | None = None,
    ) -> None:
        self.root = root.resolve()
        self.management_root = _relative(management_root)
        self.allowed_roots = tuple(_relative(path) for path in allowed_roots)
        self.allowed_files = tuple(_relative(path) for path in allowed_files)
        self.journal_relative = self.management_root / "active-transaction.json"
        self.transaction_id = uuid.uuid4().hex
        self.transaction_relative = (
            self.management_root / "transactions" / self.transaction_id
        )
        self.backup_relative = self.transaction_relative / "backups"
        self.staging_relative = self.transaction_relative / "staging"
        self.entries: list[dict[str, object]] = []
        self._registered: dict[str, Path] = {}
        self._finished = False
        self._write_count = 0
        self._fail_after_writes = fail_after_writes
        _reject_symlink_components(self.root, self.management_root)
        if _target(self.root, self.journal_relative).exists():
            raise RuntimeError("an archive transaction is already active")
        _target(self.root, self.staging_relative).mkdir(parents=True, exist_ok=True)
        self._persist("active")

    @property
    def staging_root(self) -> Path:
        return _target(self.root, self.staging_relative)

    @staticmethod
    def recover(
        root: Path,
        management_root: Path | str,
        *,
        allowed_roots: tuple[Path, ...],
        allowed_files: tuple[Path, ...],
    ) -> bool:
        root = root.resolve()
        management = _relative(management_root)
        normalized_roots = tuple(_relative(path) for path in allowed_roots)
        normalized_files = tuple(_relative(path) for path in allowed_files)
        journal_relative = management / "active-transaction.json"
        _reject_symlink_components(root, journal_relative)
        journal = _target(root, journal_relative)
        if not journal.is_file():
            return False
        try:
            data = json.loads(
                journal.read_text(encoding="utf-8", errors="strict"),
                object_pairs_hook=_reject_duplicate_json_keys,
            )
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            raise RuntimeError("transaction journal is unreadable") from exc
        if not isinstance(data, dict) or data.get("version") != 1:
            raise RuntimeError("transaction journal has an unsupported format")
        transaction_relative = _relative(str(data.get("transaction_root") or ""))
        expected_parent = management / "transactions"
        if (
            transaction_relative.parent != expected_parent
            or not re.fullmatch(r"[0-9a-f]{32}", transaction_relative.name)
        ):
            raise RuntimeError("transaction journal contains an unsafe transaction root")
        entries = data.get("entries")
        if not isinstance(entries, list):
            raise RuntimeError("transaction journal has no entries list")
        status = data.get("status")
        if status not in {"active", "committed", "rolled_back"}:
            raise RuntimeError("transaction journal has an invalid status")
        validated = ArchiveTransaction._validate_entries(
            root,
            transaction_relative,
            entries,
            normalized_roots,
            normalized_files,
            mode=str(status),
        )
        if status == "active":
            ArchiveTransaction._restore_entries(root, validated)
            data["status"] = "rolled_back"
            ArchiveTransaction._write_journal(root, journal_relative, data)
        ArchiveTransaction._cleanup(
            root, journal_relative, transaction_relative, management
        )
        return True

    @staticmethod
    def _is_allowed(
        relative: Path,
        allowed_roots: tuple[Path, ...],
        allowed_files: tuple[Path, ...],
    ) -> bool:
        if relative in allowed_files:
            return True
        for allowed_root in allowed_roots:
            try:
                relative.relative_to(allowed_root)
                return relative != allowed_root
            except ValueError:
                continue
        return False

    @staticmethod
    def _validate_entries(
        root: Path,
        transaction_relative: Path,
        entries: list[object],
        allowed_roots: tuple[Path, ...],
        allowed_files: tuple[Path, ...],
        *,
        mode: str,
    ) -> list[dict[str, Any]]:
        if mode not in {"active", "committed", "rolled_back"}:
            raise RuntimeError("transaction journal has an invalid status")
        validated: list[dict[str, Any]] = []
        seen: dict[str, Path] = {}
        for index, raw in enumerate(entries):
            if not isinstance(raw, dict):
                raise RuntimeError("transaction journal contains an invalid entry")
            try:
                relative = _relative(str(raw.get("target") or ""))
            except ValueError as exc:
                raise RuntimeError("transaction journal contains an unsafe target") from exc
            if not ArchiveTransaction._is_allowed(
                relative, allowed_roots, allowed_files
            ):
                raise RuntimeError("transaction journal target is outside the writer policy")
            key = relative.as_posix().casefold()
            if key in seen:
                raise RuntimeError("transaction journal contains duplicate target paths")
            seen[key] = relative
            if not isinstance(raw.get("existed"), bool):
                raise RuntimeError("transaction journal has an invalid existed flag")
            replacements = raw.get("replacement_sha256")
            if (
                not isinstance(replacements, list)
                or not replacements
                or any(
                    not isinstance(value, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", value)
                    for value in replacements
                )
            ):
                raise RuntimeError("transaction journal has invalid replacement hashes")
            _reject_symlink_components(root, relative)
            target = _target(root, relative)
            if target.exists() and (target.is_symlink() or not target.is_file()):
                raise RuntimeError("transaction target is not a regular file")
            item: dict[str, Any] = {
                "target": relative,
                "existed": raw["existed"],
                "replacement_sha256": list(replacements),
            }
            allowed_current = set(replacements)
            if raw["existed"]:
                expected_backup = (
                    transaction_relative / "backups" / f"{index:08d}.bak"
                )
                try:
                    backup_relative = _relative(str(raw.get("backup") or ""))
                except ValueError as exc:
                    raise RuntimeError("transaction journal has an unsafe backup") from exc
                if backup_relative != expected_backup:
                    raise RuntimeError("transaction journal backup path is invalid")
                _reject_symlink_components(root, backup_relative)
                backup = _target(root, backup_relative)
                backup_hash = str(raw.get("backup_sha256") or "")
                if not re.fullmatch(r"[0-9a-f]{64}", backup_hash):
                    raise RuntimeError("transaction backup hash is invalid")
                payload: bytes | None = None
                if backup.exists():
                    if not backup.is_file() or backup.is_symlink():
                        raise RuntimeError("transaction backup is not a regular file")
                    payload = backup.read_bytes()
                    if hashlib.sha256(payload).hexdigest() != backup_hash:
                        raise RuntimeError("transaction backup hash mismatch")
                elif mode == "active":
                    raise RuntimeError("transaction backup is missing")
                allowed_current.add(backup_hash)
                item["backup"] = backup_relative
                if payload is not None:
                    item["backup_payload"] = payload
            elif "backup" in raw or "backup_sha256" in raw:
                raise RuntimeError("transaction journal has an unexpected backup")
            current_hash = (
                hashlib.sha256(target.read_bytes()).hexdigest()
                if target.is_file()
                else None
            )
            if mode == "active":
                if current_hash is not None and current_hash not in allowed_current:
                    raise RuntimeError(
                        "transaction target changed outside the transaction"
                    )
                if raw["existed"] and current_hash is None:
                    raise RuntimeError("transaction original target is missing")
            elif mode == "committed":
                if current_hash != replacements[-1]:
                    raise RuntimeError("committed transaction target hash mismatch")
            elif raw["existed"]:
                if current_hash != str(raw.get("backup_sha256") or ""):
                    raise RuntimeError("rolled-back transaction target hash mismatch")
            elif current_hash is not None:
                raise RuntimeError("rolled-back transaction retained a new target")
            validated.append(item)
        return validated

    @staticmethod
    def _restore_entries(root: Path, entries: list[dict[str, Any]]) -> None:
        for item in reversed(entries):
            relative = item["target"]
            target = _target(root, relative)
            if item["existed"]:
                _atomic_bytes(root, relative, item["backup_payload"])
            elif target.exists():
                target.unlink()
                _remove_empty_parents(target, root)

    @staticmethod
    def _cleanup(
        root: Path,
        journal_relative: Path,
        transaction_relative: Path,
        management_relative: Path,
    ) -> None:
        lexical_transaction_root = root / transaction_relative
        if lexical_transaction_root.is_symlink():
            raise RuntimeError("transaction cleanup boundary check failed")
        try:
            transaction_root = _target(root, transaction_relative)
        except ValueError as exc:
            raise RuntimeError("transaction cleanup boundary check failed") from exc
        management_root = _target(root, management_relative)
        expected_parent = _target(root, management_relative / "transactions")
        if (
            transaction_relative.parent != management_relative / "transactions"
            or not re.fullmatch(r"[0-9a-f]{32}", transaction_relative.name)
            or transaction_root.is_symlink()
            or (transaction_root.exists() and not transaction_root.is_dir())
            or transaction_root.resolve(strict=False).parent
            != expected_parent.resolve(strict=False)
            or transaction_root == management_root
        ):
            raise RuntimeError("transaction cleanup boundary check failed")
        if transaction_root.exists():
            shutil.rmtree(transaction_root)
        journal = _target(root, journal_relative)
        if journal.exists():
            if journal.is_symlink() or not journal.is_file():
                raise RuntimeError("transaction journal is not a regular file")
            journal.unlink()
        transactions = transaction_root.parent
        try:
            transactions.rmdir()
        except OSError:
            pass

    @staticmethod
    def _write_journal(
        root: Path,
        journal_relative: Path,
        payload: dict[str, Any],
    ) -> None:
        _atomic_bytes(
            root,
            journal_relative,
            (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
                "utf-8"
            ),
        )

    def _persist(self, status: str) -> None:
        payload: dict[str, Any] = {
            "version": 1,
            "status": status,
            "transaction_root": str(self.transaction_relative).replace("\\", "/"),
            "entries": self.entries,
        }
        self._write_journal(self.root, self.journal_relative, payload)

    def _register(self, relative: Path, replacement_hash: str) -> None:
        if not self._is_allowed(relative, self.allowed_roots, self.allowed_files):
            raise RuntimeError("transaction target is outside the writer policy")
        key = relative.as_posix().casefold()
        if key in self._registered:
            if self._registered[key].as_posix() != relative.as_posix():
                raise RuntimeError("transaction target has a case-colliding path")
            entry = next(
                item
                for item in self.entries
                if str(item["target"]).casefold() == key
            )
            replacements = entry["replacement_sha256"]
            assert isinstance(replacements, list)
            if not replacements or replacements[-1] != replacement_hash:
                if replacement_hash in replacements:
                    replacements.remove(replacement_hash)
                replacements.append(replacement_hash)
                self._persist("active")
            return
        _reject_symlink_components(self.root, relative)
        target = _target(self.root, relative)
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise RuntimeError("transaction target is not a regular file")
        entry: dict[str, object] = {
            "target": str(relative).replace("\\", "/"),
            "existed": target.is_file(),
            "replacement_sha256": [replacement_hash],
        }
        if target.is_file():
            payload = target.read_bytes()
            backup_relative = self.backup_relative / f"{len(self.entries):08d}.bak"
            _atomic_bytes(self.root, backup_relative, payload)
            entry["backup"] = str(backup_relative).replace("\\", "/")
            entry["backup_sha256"] = hashlib.sha256(payload).hexdigest()
        self.entries.append(entry)
        self._registered[key] = relative
        self._persist("active")

    def write_bytes(self, relative: Path | str, payload: bytes) -> Path:
        relative_path = _relative(relative)
        if relative_path == self.journal_relative or self.management_root / "transactions" in relative_path.parents:
            raise ValueError("managed output overlaps transaction metadata")
        replacement_hash = hashlib.sha256(payload).hexdigest()
        self._register(relative_path, replacement_hash)
        target = _target(self.root, relative_path)
        if target.is_file() and target.read_bytes() == payload:
            return target
        written = _atomic_bytes(self.root, relative_path, payload)
        self._write_count += 1
        if (
            self._fail_after_writes is not None
            and self._write_count >= self._fail_after_writes
        ):
            raise RuntimeError("injected transaction failure")
        return written

    def write_text(self, relative: Path | str, text: str) -> Path:
        return self.write_bytes(relative, text.encode("utf-8"))

    def commit(self) -> None:
        if self._finished:
            return
        self._validate_entries(
            self.root,
            self.transaction_relative,
            list(self.entries),
            self.allowed_roots,
            self.allowed_files,
            mode="committed",
        )
        self._persist("committed")
        self._cleanup(
            self.root,
            self.journal_relative,
            self.transaction_relative,
            self.management_root,
        )
        self._finished = True

    def rollback(self) -> None:
        if self._finished:
            return
        validated = self._validate_entries(
            self.root,
            self.transaction_relative,
            list(self.entries),
            self.allowed_roots,
            self.allowed_files,
            mode="active",
        )
        self._restore_entries(self.root, validated)
        self._persist("rolled_back")
        self._cleanup(
            self.root,
            self.journal_relative,
            self.transaction_relative,
            self.management_root,
        )
        self._finished = True

    def __enter__(self) -> "ArchiveTransaction":
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        if not self._finished:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        return False
