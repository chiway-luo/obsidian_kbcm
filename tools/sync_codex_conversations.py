#!/usr/bin/env python3
"""Incrementally synchronize Codex conversations into an Obsidian inbox.

The same conversation ID always maps to the same Markdown note.  The synchronizer
uses a standard-library cross-platform file lock, accepts only transcripts beneath
the configured Codex sessions directory, and writes notes, attachments, indexes,
state, and manifests only below ``未整理对话``.

Python 3.10+ is required.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

try:
    from import_codex_archive import (
        ArchiveBuilder,
        SessionResult,
        add_codex_source_arguments,
        atomic_write_text as _raw_atomic_write_text,
        finalize_codex_paths,
        markdown_wikilink,
        read_frontmatter,
        relative_source,
        relative_target,
        sha256_file,
        stable_archive_key,
    )
    from archive_transaction import ArchiveTransaction
except ImportError:  # pragma: no cover - supports package-style execution
    from .import_codex_archive import (
        ArchiveBuilder,
        SessionResult,
        add_codex_source_arguments,
        atomic_write_text as _raw_atomic_write_text,
        finalize_codex_paths,
        markdown_wikilink,
        read_frontmatter,
        relative_source,
        relative_target,
        sha256_file,
        stable_archive_key,
    )
    from .archive_transaction import ArchiveTransaction


SYNC_VERSION = 3
PENDING = Path("未整理对话")
PENDING_MAIN = PENDING / "主任务"
PENDING_SUBAGENTS = PENDING / "子代理"
STATE = PENDING / "90_同步管理" / "codex_sync_state.json"
MANIFEST = PENDING / "90_同步管理" / "manifest.jsonl"
LOCK = PENDING / "90_同步管理" / "codex_sync.lock"
TRANSACTION_MANAGEMENT = PENDING / "90_同步管理" / ".sync-transaction"
CODEX_TRANSACTION_ROOTS = (
    PENDING_MAIN,
    PENDING_SUBAGENTS,
    PENDING / "40_附件",
    PENDING / "00_索引",
)
CODEX_TRANSACTION_FILES = (
    PENDING / "00_首页.md",
    STATE,
    MANIFEST,
    PENDING / "90_同步管理" / "sync_report.json",
)
CODEX_STAGED_ROOTS = (
    PENDING_MAIN,
    PENDING_SUBAGENTS,
    PENDING / "40_附件",
)
_ACTIVE_TRANSACTION: ArchiveTransaction | None = None
FORBIDDEN_MARKERS = (
    "<codex_internal_context",
    "<environment_context>",
    "<permissions instructions>",
    "<app-context>",
    "<skills_instructions>",
    "# AGENTS.md instructions",
)


def atomic_write_text(root: Path, relative: Path, text: str) -> Path:
    transaction = _ACTIVE_TRANSACTION
    if transaction is not None and Path(root).resolve() == transaction.root:
        return transaction.write_text(relative, text)
    return _raw_atomic_write_text(root, relative, text)


def reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key: {key}")
        value[key] = item
    return value


@contextmanager
def archive_lock(archive: Path) -> Iterator[None]:
    """Hold an advisory one-byte lock on Unix and Windows."""
    current = archive
    for part in LOCK.parts:
        current = current / part
        if current.is_symlink():
            raise RuntimeError("archive lock path contains a symbolic link")
    lock_path = relative_target(archive, LOCK)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.exists() and not lock_path.is_file():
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


def safe_pending_relative(value: Any) -> Path | None:
    if not isinstance(value, str) or not value.strip():
        return None
    if "\\" in value or "\x00" in value:
        return None
    candidate = Path(value)
    if (
        candidate.is_absolute()
        or ".." in candidate.parts
        or len(candidate.parts) < 3
        or candidate.parts[0] != str(PENDING)
        or candidate.parts[1] not in {"主任务", "子代理"}
        or candidate.suffix.lower() != ".md"
        or candidate.as_posix() != value
    ):
        return None
    return candidate


def is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def peek_session_id(source: Path) -> tuple[str, bool]:
    """Read only enough JSONL to find the stable ID and guardian marker."""
    try:
        with source.open("r", encoding="utf-8", errors="replace") as handle:
            for _ in range(100):
                line = handle.readline()
                if not line:
                    break
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if item.get("type") != "session_meta":
                    continue
                payload = item.get("payload") or {}
                if not isinstance(payload, dict):
                    continue
                thread_id = str(payload.get("id") or "")
                guardian = "guardian" in json.dumps(
                    payload.get("source"), ensure_ascii=False, default=str
                ).lower()
                return thread_id, guardian
    except OSError:
        pass
    fallback = "session-" + hashlib.sha256(
        str(source.resolve()).encode("utf-8", errors="replace")
    ).hexdigest()[:24]
    return fallback, False


def load_state(archive: Path) -> dict[str, Any]:
    default = {"sync_version": SYNC_VERSION, "threads": {}}
    path = relative_target(archive, STATE)
    if path.is_symlink():
        raise RuntimeError("Codex sync state must not be a symbolic link")
    if not path.is_file():
        return default
    try:
        state = json.loads(
            path.read_text(encoding="utf-8", errors="strict"),
            object_pairs_hook=reject_duplicate_json_keys,
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError("Codex sync state is unreadable or invalid JSON") from exc
    if not isinstance(state, dict) or not isinstance(state.get("threads"), dict):
        raise RuntimeError("Codex sync state has an invalid structure")
    if state.get("sync_version") != SYNC_VERSION:
        raise RuntimeError("Codex sync state has an unsupported version")
    seen_paths: dict[str, str] = {}
    for thread_id, item in state["threads"].items():
        if not isinstance(thread_id, str) or not thread_id or not isinstance(item, dict):
            raise RuntimeError("Codex sync state contains an invalid thread record")
        if str(item.get("archive_key") or "") != stable_archive_key(thread_id):
            raise RuntimeError(f"Codex sync state archive key mismatch for {thread_id}")
        raw = item.get("output_path")
        if raw in (None, ""):
            if item.get("baseline_only") is not True:
                raise RuntimeError("Codex sync state has an invalid baseline record")
            continue
        if (
            item.get("baseline_only") is True
            or not is_sha256(item.get("source_sha256"))
            or not is_sha256(item.get("output_sha256"))
        ):
            raise RuntimeError("Codex sync state has incomplete integrity metadata")
        relative = safe_pending_relative(raw)
        if relative is None:
            raise RuntimeError(f"Codex sync state contains an unsafe path for {thread_id}")
        key = str(relative).replace("\\", "/").casefold()
        if key in seen_paths:
            raise RuntimeError(
                f"Codex sync state reuses one output path for {seen_paths[key]} and {thread_id}"
            )
        seen_paths[key] = thread_id
    return state


def load_manifest(archive: Path) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    path = relative_target(archive, MANIFEST)
    if path.is_symlink():
        raise RuntimeError("Codex manifest must not be a symbolic link")
    if not path.is_file():
        return records
    seen_paths: dict[str, str] = {}
    with path.open("r", encoding="utf-8", errors="strict") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line, object_pairs_hook=reject_duplicate_json_keys)
            except (json.JSONDecodeError, ValueError) as exc:
                raise RuntimeError(
                    f"invalid Codex manifest JSON on line {line_number}"
                ) from exc
            if not isinstance(item, dict):
                raise RuntimeError(
                    f"invalid Codex manifest record on line {line_number}"
                )
            if item.get("source") != "codex_session":
                raise RuntimeError(
                    f"unexpected Codex manifest source on line {line_number}"
                )
            if item.get("import_version") != SYNC_VERSION:
                raise RuntimeError(
                    f"unsupported Codex manifest version on line {line_number}"
                )
            thread_id = str(item.get("source_id") or "")
            relative = safe_pending_relative(item.get("output_path"))
            if not thread_id or relative is None:
                raise RuntimeError(
                    f"incomplete or unsafe Codex manifest identity on line {line_number}"
                )
            if str(item.get("archive_key") or "") != stable_archive_key(thread_id):
                raise RuntimeError(
                    f"Codex manifest archive key mismatch for {thread_id}"
                )
            if not is_sha256(item.get("source_sha256")) or not is_sha256(
                item.get("output_sha256")
            ):
                raise RuntimeError(
                    f"incomplete Codex manifest hashes on line {line_number}"
                )
            if thread_id in records:
                raise RuntimeError(f"duplicate Codex manifest ID: {thread_id}")
            key = str(relative).replace("\\", "/").casefold()
            if key in seen_paths:
                raise RuntimeError(
                    f"duplicate Codex manifest output path: {relative}"
                )
            item["output_path"] = str(relative).replace("\\", "/")
            records[thread_id] = item
            seen_paths[key] = thread_id
    return records


def reconcile_managed_identity(
    archive: Path,
    state_threads: dict[str, dict[str, Any]],
    manifest_records: dict[str, dict[str, Any]],
) -> bool:
    """Heal a manual rename by ID, but fail on missing or ambiguous ownership."""
    notes: dict[str, Path] = {}
    for path in conversation_note_paths(archive):
        metadata = read_frontmatter(path)
        if metadata.get("source") != "codex":
            raise RuntimeError(f"unowned Markdown file in managed inbox: {path}")
        source_id = str(metadata.get("source_id") or "")
        thread_id = str(metadata.get("conversation_id") or "")
        if not source_id or not thread_id:
            raise RuntimeError(f"managed inbox note has no conversation ID: {path}")
        if source_id != thread_id:
            raise RuntimeError(f"managed inbox note identity mismatch: {path}")
        if str(metadata.get("archive_key") or "") != stable_archive_key(thread_id):
            raise RuntimeError(
                f"managed inbox note archive key mismatch: {path}"
            )
        if thread_id in notes:
            raise RuntimeError(
                f"conversation ID maps to multiple inbox notes: {thread_id}"
            )
        notes[thread_id] = path

    unregistered = sorted(set(notes) - set(manifest_records))
    if unregistered:
        raise RuntimeError(
            "unregistered managed inbox notes: " + ", ".join(unregistered)
        )
    state_only = sorted(
        thread_id
        for thread_id, item in state_threads.items()
        if item.get("output_path") and thread_id not in manifest_records
    )
    if state_only:
        raise RuntimeError(
            "state references conversations absent from manifest: "
            + ", ".join(state_only)
        )

    changed = False
    for thread_id, record in manifest_records.items():
        note = notes.get(thread_id)
        if note is None:
            raise RuntimeError(f"registered Codex note is missing: {thread_id}")
        actual_relative = note.relative_to(archive)
        recorded_relative = safe_pending_relative(record.get("output_path"))
        if recorded_relative is None:
            raise RuntimeError(f"unsafe Codex manifest path: {thread_id}")
        recorded_target = relative_target(archive, recorded_relative)
        if recorded_target.is_file() and recorded_target != note:
            raise RuntimeError(
                f"registered Codex path belongs to another note: {recorded_relative}"
            )
        if recorded_target != note:
            record["output_path"] = str(actual_relative).replace("\\", "/")
            record["output_sha256"] = sha256_file(note)
            changed = True
        state_item = state_threads.setdefault(thread_id, {})
        state_relative = safe_pending_relative(state_item.get("output_path"))
        if state_relative is not None:
            state_target = relative_target(archive, state_relative)
            if state_target.is_file() and state_target != note:
                raise RuntimeError(
                    f"registered Codex state path belongs to another note: {state_relative}"
                )
        if state_relative is None or relative_target(archive, state_relative) != note:
            state_item["output_path"] = str(actual_relative).replace("\\", "/")
            changed = True
    return changed


def validate_state_manifest_consistency(
    state_threads: dict[str, dict[str, Any]],
    manifest_records: dict[str, dict[str, Any]],
) -> None:
    for thread_id, record in manifest_records.items():
        state_item = state_threads.get(thread_id)
        if not isinstance(state_item, dict):
            raise RuntimeError("Codex manifest record is absent from sync state")
        for field in ("output_path", "source_sha256", "output_sha256"):
            if str(state_item.get(field) or "") != str(record.get(field) or ""):
                raise RuntimeError("Codex state and manifest integrity metadata differ")
    for thread_id, state_item in state_threads.items():
        if state_item.get("output_path") and thread_id not in manifest_records:
            raise RuntimeError("Codex sync state references an unmanifested note")


def write_manifest(archive: Path, records: dict[str, dict[str, Any]]) -> None:
    lines = [
        json.dumps(records[key], ensure_ascii=False, sort_keys=True)
        for key in sorted(records)
    ]
    atomic_write_text(
        archive,
        MANIFEST,
        "\n".join(lines) + ("\n" if lines else ""),
    )


def conversation_note_paths(archive: Path) -> Iterator[Path]:
    for relative_root in (PENDING_MAIN, PENDING_SUBAGENTS):
        root = relative_target(archive, relative_root)
        if root.is_symlink():
            raise RuntimeError("managed inbox tree contains a symbolic link")
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if path.is_symlink():
                raise RuntimeError("managed inbox tree contains a symbolic link")
            if path.is_file() and path.suffix.lower() == ".md":
                yield path.resolve()


def find_stable_output_path(
    archive: Path,
    result: SessionResult,
    state_threads: dict[str, dict[str, Any]],
) -> Path:
    previous_raw = (state_threads.get(result.thread_id) or {}).get("output_path")
    previous = safe_pending_relative(previous_raw)
    if previous is not None:
        target = relative_target(archive, previous)
        if not target.is_file():
            raise FileNotFoundError(
                f"registered note is missing for conversation {result.thread_id}"
            )
        metadata = read_frontmatter(target)
        if (
            metadata.get("source") == "codex"
            and str(metadata.get("source_id") or "") == result.thread_id
            and str(metadata.get("conversation_id") or "") == result.thread_id
        ):
            return previous
        raise RuntimeError(
            f"registered note belongs to another conversation: {previous}"
        )
    if previous_raw:
        raise RuntimeError("state contains an unsafe output path")

    matches: list[Path] = []
    for path in conversation_note_paths(archive):
        metadata = read_frontmatter(path)
        if (
            metadata.get("source") == "codex"
            and str(metadata.get("source_id") or "") == result.thread_id
            and str(metadata.get("conversation_id") or "") == result.thread_id
        ):
            matches.append(path)
    unique = sorted(set(matches))
    if len(unique) > 1:
        raise RuntimeError(
            f"conversation ID maps to multiple inbox notes: {result.thread_id}"
        )
    if unique:
        return unique[0].relative_to(archive)

    generated = result.output_path
    if not generated.parts or generated.parts[0] != "30_Codex会话":
        raise RuntimeError("session renderer returned an unexpected output path")
    pending = PENDING / Path(*generated.parts[1:])
    relative_target(archive, pending)
    return pending


def collect_conversations(
    archive: Path,
    state_threads: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    duplicates: set[str] = set()
    for path in conversation_note_paths(archive):
        metadata = read_frontmatter(path)
        if metadata.get("source") != "codex":
            continue
        source_id = str(metadata.get("source_id") or "")
        thread_id = str(metadata.get("conversation_id") or "")
        if not source_id or not thread_id or source_id != thread_id:
            raise RuntimeError(f"managed inbox note identity mismatch: {path}")
        record = {
            "thread_id": thread_id,
            "archive_key": str(
                metadata.get("archive_key") or stable_archive_key(thread_id)
            ),
            "title": str(metadata.get("title") or path.stem),
            "created_at": str(metadata.get("created_at") or ""),
            "updated_at": str(metadata.get("updated_at") or ""),
            "is_subagent": bool(metadata.get("is_subagent")),
            "user_message_count": int(metadata.get("user_message_count") or 0),
            "assistant_message_count": int(
                metadata.get("assistant_message_count") or 0
            ),
            "path": path,
        }
        if thread_id not in by_id:
            by_id[thread_id] = record
            continue
        duplicates.add(thread_id)
    if duplicates:
        raise RuntimeError(
            "duplicate conversation notes detected: " + ", ".join(sorted(duplicates))
        )
    return sorted(
        by_id.values(),
        key=lambda item: (item["created_at"], item["thread_id"]),
        reverse=True,
    )


def rebuild_indexes(
    archive: Path,
    state_threads: dict[str, dict[str, Any]],
) -> None:
    records = collect_conversations(archive, state_threads)
    monthly: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        created_at = record["created_at"]
        month = created_at[:7] if re.match(r"\d{4}-\d{2}", created_at) else "unknown"
        monthly[month].append(record)
    index_lines = [
        "# Inbox conversation index",
        "",
        f"Conversations: {len(records)}",
        "",
    ]
    for month in sorted(monthly, reverse=True):
        month_relative = PENDING / "00_索引" / "by-month" / f"{month}.md"
        month_lines = [f"# {month}", ""]
        for record in monthly[month]:
            kind = "subagent" if record["is_subagent"] else "main"
            relative = record["path"].relative_to(archive)
            month_lines.append(
                f"- {record['created_at'][:10]} · {kind} · "
                f"{markdown_wikilink(relative, record['title'])} · "
                f"`{record['thread_id']}` · `{record['archive_key']}`"
            )
        atomic_write_text(archive, month_relative, "\n".join(month_lines) + "\n")
        index_lines.append(
            f"- {markdown_wikilink(month_relative, month)} ({len(monthly[month])})"
        )
    atomic_write_text(
        archive,
        PENDING / "00_索引" / "会话索引.md",
        "\n".join(index_lines) + "\n",
    )


def parse_session_for_sync(
    builder: ArchiveBuilder,
    source: Path,
    *,
    hook_is_subagent: bool,
) -> SessionResult:
    """Parse the latest stable snapshot, then apply Hook-only classification."""
    result = builder.parse_session(source)
    if result.changed_during_import:
        result = builder.parse_session(source)
        if result.changed_during_import:
            result.warnings.append(
                "source changed during sync; the next hook will complete it"
            )
    if hook_is_subagent and not result.is_guardian:
        result.is_subagent = True
        parts = result.output_path.parts
        if (
            len(parts) >= 2
            and parts[0] == "30_Codex会话"
            and parts[1] in {"主任务", "子代理"}
        ):
            result.output_path = Path(parts[0], "子代理", *parts[2:])
    return result


def promote_codex_staging(transaction: ArchiveTransaction) -> None:
    for source in sorted(transaction.staging_root.rglob("*")):
        if source.is_symlink():
            raise RuntimeError("Codex sync staging contains a symbolic link")
        if not source.is_file():
            continue
        relative = source.relative_to(transaction.staging_root)
        if not any(
            relative != root and root in relative.parents
            for root in CODEX_STAGED_ROOTS
        ):
            raise RuntimeError("Codex sync staging contains an unexpected target")
        transaction.write_bytes(relative, source.read_bytes())


def update_sync_report(
    archive: Path,
    builder: ArchiveBuilder,
    manifest_records: dict[str, dict[str, Any]],
    state_threads: dict[str, dict[str, Any]],
) -> None:
    conversations = collect_conversations(archive, state_threads)
    by_id = {item["thread_id"]: item for item in conversations}
    report = {
        "sessions_total": len(manifest_records),
        "main_threads": sum(
            not bool((by_id.get(thread_id) or {}).get("is_subagent"))
            for thread_id in manifest_records
        ),
        "subagent_threads": sum(
            bool((by_id.get(thread_id) or {}).get("is_subagent"))
            for thread_id in manifest_records
        ),
        "user_messages": sum(
            int((by_id.get(thread_id) or {}).get("user_message_count") or 0)
            for thread_id in manifest_records
        ),
        "assistant_messages": sum(
            int((by_id.get(thread_id) or {}).get("assistant_message_count") or 0)
            for thread_id in manifest_records
        ),
        "guardian_threads_excluded": builder.guardian_threads_excluded,
        "last_sync_at": builder.imported_at,
        "sync_version": SYNC_VERSION,
        "source_paths_included": builder.include_source_paths,
        "identity_rule": "one Codex thread ID maps to one inbox note",
    }
    atomic_write_text(
        archive,
        PENDING / "90_同步管理" / "sync_report.json",
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )
    summary = [
        "# Inbox sync status",
        "",
        f"- Last sync: {builder.imported_at}",
        f"- Conversations: {len(manifest_records)}",
        "- The same conversation ID is always updated in place.",
        "",
    ]
    atomic_write_text(
        archive,
        PENDING / "00_索引" / "同步状态.md",
        "\n".join(summary),
    )
    home = [
        "---",
        "archive_type: pending_conversation_home",
        f"updated_at: {json.dumps(builder.imported_at)}",
        "---",
        "",
        "# 未整理对话",
        "",
        f"- {markdown_wikilink(PENDING / '00_索引/会话索引.md', 'Conversation index')}",
        f"- {markdown_wikilink(PENDING / '00_索引/同步状态.md', 'Sync status')}",
        "",
        "> Codex Stop and SubagentStop hooks update this temporary inbox.",
        "",
    ]
    atomic_write_text(archive, PENDING / "00_首页.md", "\n".join(home))


def verify_pending(
    archive: Path,
    manifest_records: dict[str, dict[str, Any]],
) -> None:
    errors: list[str] = []
    registered: set[Path] = set()
    for thread_id, record in manifest_records.items():
        relative = safe_pending_relative(record.get("output_path"))
        if relative is None:
            errors.append(f"unsafe output path for {thread_id}")
            continue
        try:
            output = relative_target(archive, relative)
        except ValueError:
            errors.append(f"output path escapes archive root for {thread_id}")
            continue
        registered.add(output)
        if not output.is_file():
            errors.append(f"missing note: {relative}")
            continue
        expected_hash = str(record.get("output_sha256") or "")
        if not is_sha256(expected_hash):
            errors.append(f"missing or invalid note hash: {relative}")
        elif sha256_file(output) != expected_hash:
            errors.append(f"note hash mismatch: {relative}")
        metadata = read_frontmatter(output)
        if (
            metadata.get("source") != "codex"
            or str(metadata.get("source_id") or "") != thread_id
            or str(metadata.get("conversation_id") or "") != thread_id
            or str(metadata.get("archive_key") or "")
            != stable_archive_key(thread_id)
            or str(record.get("archive_key") or "")
            != stable_archive_key(thread_id)
        ):
            errors.append(f"note ownership mismatch: {relative}")
        text = output.read_text(encoding="utf-8", errors="replace")
        for marker in FORBIDDEN_MARKERS:
            if marker in text:
                errors.append(f"internal context marker found: {relative}")
    actual = set(conversation_note_paths(archive))
    if actual - registered:
        errors.append(f"unregistered inbox conversation notes: {len(actual - registered)}")
    if registered - actual:
        errors.append(f"manifest paths outside inbox trees: {len(registered - actual)}")
    if errors:
        raise RuntimeError("inbox validation failed: " + "; ".join(errors[:10]))


def source_list(args: argparse.Namespace) -> list[Path]:
    sessions_root = Path(args.sessions_root).expanduser().resolve()
    if args.source_path:
        selected: list[Path] = []
        for raw in args.source_path:
            source_input = Path(raw).expanduser()
            if source_input.is_symlink():
                raise ValueError("transcript symlinks are not accepted")
            source = source_input.resolve()
            relative_source(sessions_root, source)
            if not source.is_file():
                raise FileNotFoundError("transcript was not found")
            selected.append(source)
        return sorted(set(selected))
    return sorted(
        path.resolve()
        for path in sessions_root.rglob("*.jsonl")
        if path.is_file() and not path.is_symlink()
    )


def classify_sources(
    builder: ArchiveBuilder,
    sources: Iterable[Path],
) -> tuple[list[tuple[Path, str]], int]:
    prepared: list[tuple[Path, str]] = []
    seen: dict[str, Path] = {}
    guardians = 0
    for source in sources:
        metadata = builder.thread_metadata_by_path.get(str(source), {})
        metadata_id = str(metadata.get("id") or "")
        peek_id, session_guardian = peek_session_id(source)
        thread_id = metadata_id or peek_id
        if builder.is_guardian_metadata(metadata) or session_guardian:
            guardians += 1
            continue
        if thread_id in seen:
            raise RuntimeError(
                "multiple transcript files resolve to the same conversation ID: "
                f"{thread_id}"
            )
        seen[thread_id] = source
        prepared.append((source, thread_id))
    return prepared, guardians


def _run_transaction(
    args: argparse.Namespace,
    transaction: ArchiveTransaction,
) -> dict[str, int]:
    archive_input = Path(args.archive).expanduser()
    if archive_input.is_symlink():
        raise ValueError("archive root must not be a symbolic link")
    archive = archive_input.resolve()
    if not relative_target(archive, "00_首页.md").is_file():
        raise FileNotFoundError("archive root does not contain 00_首页.md")
    sessions_root = Path(args.sessions_root).expanduser().resolve()
    if not sessions_root.is_dir():
        raise FileNotFoundError("Codex sessions directory was not found")

    args.archive = archive
    args.output = transaction.staging_root
    args.sessions_root = sessions_root
    args.attachment_base = PENDING / "40_附件"
    args.session_base = Path("30_Codex会话")
    builder = ArchiveBuilder(args)
    builder.load_thread_metadata()
    state = load_state(archive)
    state_threads: dict[str, dict[str, Any]] = state["threads"]
    manifest_records = load_manifest(archive)
    reconciled = reconcile_managed_identity(
        archive, state_threads, manifest_records
    )
    validate_state_manifest_consistency(state_threads, manifest_records)
    sources = source_list(args)
    prepared_sources, guardian_count = classify_sources(builder, sources)

    if args.initialize_baseline:
        initialized = 0
        for source, thread_id in prepared_sources:
            stat_result = source.stat()
            previous = state_threads.get(thread_id) or {}
            item: dict[str, Any] = {
                **previous,
                "archive_key": stable_archive_key(thread_id),
                "source_size_after": stat_result.st_size,
                "source_mtime_after_ns": stat_result.st_mtime_ns,
                "output_path": str(previous.get("output_path") or ""),
                "baseline_only": not bool(previous.get("output_path")),
                "synced_at": builder.imported_at,
            }
            if builder.include_source_paths:
                item["source_path"] = str(source)
            state_threads[thread_id] = item
            initialized += 1
        state["sync_version"] = SYNC_VERSION
        state["baseline_initialized_at"] = builder.imported_at
        if reconciled:
            write_manifest(archive, manifest_records)
            rebuild_indexes(archive, state_threads)
        atomic_write_text(
            archive,
            STATE,
            json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
        return {
            "changed": 0,
            "skipped": 0,
            "guardian_excluded": guardian_count,
            "baseline_initialized": initialized,
        }

    requested = set(args.thread_id)
    changed = 0
    skipped = 0
    guardian = guardian_count
    seen_requested: set[str] = set()
    for source, candidate_id in prepared_sources:
        if requested and candidate_id not in requested:
            continue
        if requested:
            seen_requested.add(candidate_id)
        previous = state_threads.get(candidate_id) or {}
        source_stat = source.stat()
        metadata_unchanged = (
            not args.force
            and previous
            and source_stat.st_size == int(previous.get("source_size_after") or -1)
            and source_stat.st_mtime_ns
            == int(previous.get("source_mtime_after_ns") or -1)
        )
        if metadata_unchanged and (
            previous.get("baseline_only") is True
            or sha256_file(source) == str(previous.get("source_sha256") or "")
        ):
            skipped += 1
            continue
        result = parse_session_for_sync(
            builder,
            source,
            hook_is_subagent=bool(getattr(args, "hook_is_subagent", False)),
        )
        if result.is_guardian:
            guardian += 1
            continue
        if requested and result.thread_id not in requested:
            continue
        seen_requested.add(result.thread_id)
        result.output_path = find_stable_output_path(
            archive, result, state_threads
        )
        builder.write_session(result)
        user_count = sum(
            message.role.startswith("user") for message in result.messages
        )
        assistant_count = sum(
            message.role == "assistant" for message in result.messages
        )
        record: dict[str, Any] = {
            "source": "codex_session",
            "source_id": result.thread_id,
            "archive_key": stable_archive_key(result.thread_id),
            "source_size_start": result.source_size_start,
            "source_size_after": result.source_size_after,
            "source_mtime_start_ns": result.source_mtime_start_ns,
            "source_mtime_after_ns": result.source_mtime_after_ns,
            "source_sha256": result.source_sha256,
            "output_path": str(result.output_path).replace("\\", "/"),
            "output_sha256": sha256_file(
                relative_target(transaction.staging_root, result.output_path)
            ),
            "message_count": len(result.messages),
            "user_message_count": user_count,
            "assistant_message_count": assistant_count,
            "attachment_count": result.attachment_count,
            "changed_during_import": result.changed_during_import,
            "incomplete_json_lines": result.incomplete_json_lines,
            "warnings": result.warnings,
            "title": result.title,
            "created_at": result.created_at,
            "updated_at": result.updated_at,
            "is_subagent": result.is_subagent,
            "imported_at": builder.imported_at,
            "import_version": SYNC_VERSION,
        }
        state_item: dict[str, Any] = {
            "archive_key": stable_archive_key(result.thread_id),
            "source_size_after": result.source_size_after,
            "source_mtime_after_ns": result.source_mtime_after_ns,
            "source_sha256": result.source_sha256,
            "output_sha256": record["output_sha256"],
            "output_path": str(result.output_path).replace("\\", "/"),
            "message_count": len(result.messages),
            "synced_at": builder.imported_at,
        }
        if builder.include_source_paths:
            record["source_path"] = str(result.source_path)
            state_item["source_path"] = str(result.source_path)
        manifest_records[result.thread_id] = record
        state_threads[result.thread_id] = state_item
        changed += 1

    missing = sorted(requested - seen_requested)
    if missing:
        raise LookupError("requested thread IDs were not found: " + ", ".join(missing))
    if changed:
        promote_codex_staging(transaction)
    builder.guardian_threads_excluded = guardian
    if changed or reconciled:
        rebuild_indexes(archive, state_threads)
        write_manifest(archive, manifest_records)
        update_sync_report(archive, builder, manifest_records, state_threads)
    verify_pending(archive, manifest_records)
    state["sync_version"] = SYNC_VERSION
    state["last_synced_at"] = builder.imported_at
    atomic_write_text(
        archive,
        STATE,
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )
    return {
        "changed": changed,
        "skipped": skipped,
        "guardian_excluded": guardian,
        "baseline_initialized": 0,
    }


def _run_locked(args: argparse.Namespace) -> dict[str, int]:
    archive = Path(args.archive).expanduser().resolve()
    ArchiveTransaction.recover(
        archive,
        TRANSACTION_MANAGEMENT,
        allowed_roots=CODEX_TRANSACTION_ROOTS,
        allowed_files=CODEX_TRANSACTION_FILES,
    )
    global _ACTIVE_TRANSACTION
    with ArchiveTransaction(
        archive,
        TRANSACTION_MANAGEMENT,
        allowed_roots=CODEX_TRANSACTION_ROOTS,
        allowed_files=CODEX_TRANSACTION_FILES,
    ) as transaction:
        _ACTIVE_TRANSACTION = transaction
        try:
            return _run_transaction(args, transaction)
        finally:
            _ACTIVE_TRANSACTION = None


def run(args: argparse.Namespace) -> dict[str, int]:
    archive = Path(args.archive).expanduser().resolve()
    if not relative_target(archive, "00_首页.md").is_file():
        raise FileNotFoundError("archive root does not contain 00_首页.md")
    with archive_lock(archive):
        return _run_locked(args)


def run_hook(args: argparse.Namespace) -> dict[str, int]:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        raise ValueError("hook stdin is not valid JSON") from exc
    event = str(payload.get("hook_event_name") or "")
    if event == "Stop":
        transcript = payload.get("transcript_path")
        args.hook_is_subagent = False
    elif event == "SubagentStop":
        transcript = payload.get("agent_transcript_path") or payload.get(
            "transcript_path"
        )
        args.hook_is_subagent = True
    else:
        raise ValueError(f"unsupported hook event: {event or 'unknown'}")
    if not isinstance(transcript, str) or not transcript.strip():
        raise ValueError(f"{event} did not provide a transcript path")
    args.source_path = [Path(transcript)]
    return run(args)


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Incrementally sync Codex conversations into Obsidian"
    )
    parser.add_argument(
        "--archive-root",
        "--archive",
        dest="archive",
        type=Path,
        required=True,
    )
    add_codex_source_arguments(parser)
    parser.add_argument("--thread-id", action="append", default=[])
    parser.add_argument("--source-path", type=Path, action="append", default=[])
    parser.add_argument(
        "--hook",
        action="store_true",
        help="Read a Codex Stop/SubagentStop payload from stdin",
    )
    parser.add_argument(
        "--initialize-baseline",
        action="store_true",
        help="Record existing sessions without creating conversation notes",
    )
    parser.add_argument("--force", action="store_true")
    return finalize_codex_paths(parser.parse_args(argv))


def main() -> int:
    args = parse_args()
    if args.hook:
        try:
            run_hook(args)
        except Exception as exc:
            print(
                json.dumps(
                    {
                        "continue": True,
                        "systemMessage": (
                            "Obsidian sync stopped for this turn "
                            f"({type(exc).__name__}). Codex will continue, but pause "
                            "archive-dependent work and repair the managed archive or "
                            "configuration before retrying. A partial managed update "
                            "was rolled back or will be recovered on the next run."
                        ),
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        print("{}")
        return 0
    try:
        report = run(args)
    except Exception as exc:
        print(
            "Sync stopped safely; no partial managed update was kept "
            f"({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 1
    print(
        "Sync complete: "
        f"baseline {report['baseline_initialized']}, "
        f"updated {report['changed']}, "
        f"skipped {report['skipped']}, "
        f"guardian excluded {report['guardian_excluded']}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
