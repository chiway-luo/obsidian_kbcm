#!/usr/bin/env python3
"""Create an Obsidian archive from locally readable Codex data.

The source tree is treated as read-only.  Output paths are derived from validated
relative paths, local attachments are denied unless their parent directory is
explicitly allow-listed, and machine-local source paths are omitted by default.

Python 3.10+ is required.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator


UTC = timezone.utc
IMPORT_VERSION = 2
DEFAULT_MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024
INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
SAFE_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
DATA_URI = re.compile(r"^data:([^;,]+);base64,(.*)$", re.DOTALL)
INTERNAL_USER_PREFIXES = (
    "<codex_internal_context",
    "<environment_context>",
    "<permissions instructions>",
    "<app-context>",
    "<skills_instructions>",
    "<apps_instructions>",
    "<plugins_instructions>",
    "<INSTRUCTIONS>",
    "# AGENTS.md instructions",
)
WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


def yaml_string(value: Any) -> str:
    return json.dumps("" if value is None else str(value), ensure_ascii=False)


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def iso_utc(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        if isinstance(value, (int, float)):
            moment = datetime.fromtimestamp(float(value), tz=UTC)
        else:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
        return moment.astimezone(UTC).isoformat(timespec="seconds")
    except (ValueError, TypeError, OSError):
        return str(value)


def display_time(value: Any) -> str:
    converted = iso_utc(value)
    if not converted:
        return "time unknown"
    try:
        return datetime.fromisoformat(converted).strftime("%Y-%m-%d %H:%M:%S UTC")
    except ValueError:
        return converted


def normalize_title(value: str, limit: int = 80) -> str:
    normalized = unicodedata.normalize("NFKC", value or "")
    normalized = INVALID_FILENAME.sub("_", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip(" ._")
    normalized = (normalized or "Untitled")[:limit].rstrip(" ._") or "Untitled"
    if normalized.split(".", 1)[0].upper() in WINDOWS_RESERVED:
        normalized = "_" + normalized
    return normalized


def safe_identifier(value: str, prefix: str = "id") -> str:
    """Return a cross-platform path component without losing the full stored ID."""
    value = str(value or "")
    if (
        SAFE_IDENTIFIER.fullmatch(value)
        and value not in {".", ".."}
        and value.split(".", 1)[0].upper() not in WINDOWS_RESERVED
    ):
        return value
    digest = hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:24]
    return f"{prefix}-{digest}"


def stable_archive_key(thread_id: str) -> str:
    digest = hashlib.sha256(thread_id.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"codex-{digest}"


def relative_target(root: Path, relative: Path | str) -> Path:
    """Resolve a relative output path and prove that it remains under *root*."""
    root = root.expanduser().resolve()
    relative = Path(relative)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError(f"unsafe relative output path: {relative}")
    target = (root / relative).resolve(strict=False)
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"output path escapes archive root: {relative}") from exc
    return target


def relative_source(root: Path, candidate: Path) -> Path:
    """Resolve a source and prove that it remains under an allowed source root."""
    root = root.expanduser().resolve()
    candidate = candidate.expanduser().resolve()
    try:
        return candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("source path is outside its declared root") from exc


def atomic_write_bytes(root: Path, relative: Path | str, payload: bytes) -> Path:
    target = relative_target(root, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def atomic_write_text(root: Path, relative: Path | str, text: str) -> Path:
    return atomic_write_bytes(root, relative, text.encode("utf-8"))


def copy_file_atomic(
    source: Path,
    root: Path,
    relative: Path | str,
    *,
    max_bytes: int | None = None,
) -> Path:
    source = source.expanduser()
    if source.is_symlink() or not source.is_file():
        raise ValueError("source is not a regular non-symlink file")
    size = source.stat().st_size
    if max_bytes is not None and size > max_bytes:
        raise ValueError(f"source file exceeds limit ({size} > {max_bytes})")
    target = relative_target(root, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with source.open("rb") as source_handle, tempfile.NamedTemporaryFile(
            dir=target.parent, delete=False
        ) as target_handle:
            temporary = Path(target_handle.name)
            shutil.copyfileobj(source_handle, target_handle, length=1024 * 1024)
            target_handle.flush()
            os.fsync(target_handle.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def markdown_wikilink(path: Path | str, alias: str | None = None, embed: bool = False) -> str:
    target = str(path).replace("\\", "/")
    if target.lower().endswith(".md"):
        target = target[:-3]
    prefix = "!" if embed else ""
    if alias:
        alias = alias.replace("|", "｜").replace("]", "］")
        return f"{prefix}[[{target}|{alias}]]"
    return f"{prefix}[[{target}]]"


def is_internal_user_message(text: str) -> bool:
    stripped = text.lstrip()
    return any(stripped.startswith(prefix) for prefix in INTERNAL_USER_PREFIXES)


def extract_text_parts(content: Any) -> tuple[str, Counter[str]]:
    parts: list[str] = []
    shapes: Counter[str] = Counter()
    if not isinstance(content, list):
        return "", shapes
    for item in content:
        if not isinstance(item, dict):
            shapes[type(item).__name__] += 1
            continue
        item_type = str(item.get("type") or "unknown")
        shapes[item_type] += 1
        text = item.get("text")
        if item_type in {"output_text", "text"} and isinstance(text, str) and text.strip():
            parts.append(text)
    return "\n\n".join(parts).strip(), shapes


def extension_for_mime(mime: str) -> str:
    known = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "image/heic": ".heic",
        "image/tiff": ".tiff",
    }
    extension = known.get(mime.lower()) or mimetypes.guess_extension(mime) or ".bin"
    return extension if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", extension) else ".bin"


def read_frontmatter(path: Path) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            if handle.readline().lstrip("\ufeff").strip() != "---":
                return metadata
            closed = False
            for _ in range(100):
                line = handle.readline()
                if line and line.strip() == "---":
                    closed = True
                    break
                if not line:
                    break
                key, separator, value = line.partition(":")
                if not separator:
                    continue
                key = key.strip()
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", key):
                    raise ValueError("invalid frontmatter key")
                if key in metadata:
                    raise ValueError("duplicate frontmatter key")
                value = value.strip()
                try:
                    metadata[key] = json.loads(value)
                except json.JSONDecodeError:
                    metadata[key] = value
            if not closed:
                raise ValueError("incomplete frontmatter")
    except OSError:
        return {}
    return metadata


def fallback_thread_id(source: Path) -> str:
    return "session-" + hashlib.sha256(
        str(source.resolve()).encode("utf-8", errors="replace")
    ).hexdigest()[:24]


def peek_session_identity(source: Path) -> tuple[str, bool]:
    identity = ""
    guardian = False
    try:
        with source.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if item.get("type") != "session_meta":
                    continue
                payload = item.get("payload") or {}
                if not isinstance(payload, dict):
                    continue
                identity = identity or str(payload.get("id") or "")
                guardian = guardian or "guardian" in json.dumps(
                    payload.get("source"), ensure_ascii=False, default=str
                ).lower()
    except OSError:
        pass
    return identity, guardian


@dataclass
class Message:
    role: str
    timestamp: str
    text: str
    phase: str = ""
    attachments: list[str] = field(default_factory=list)


@dataclass
class SessionResult:
    thread_id: str
    title: str
    source_path: Path
    output_path: Path
    created_at: str
    updated_at: str
    is_subagent: bool
    messages: list[Message]
    source_size_start: int
    source_size_after: int
    source_mtime_start_ns: int
    source_mtime_after_ns: int
    source_sha256: str
    incomplete_json_lines: int
    generated_images: list[Path]
    attachment_count: int
    warnings: list[str]
    excluded: Counter[str]
    is_guardian: bool = False

    @property
    def changed_during_import(self) -> bool:
        return (
            self.source_size_start != self.source_size_after
            or self.source_mtime_start_ns != self.source_mtime_after_ns
        )


class ArchiveBuilder:
    """Parse Codex sessions and render them under a caller-selected archive root."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.output_input = Path(args.output).expanduser()
        self.output = self.output_input.resolve()
        self.sessions_root = Path(args.sessions_root).expanduser().resolve()
        self.memories_root = Path(args.memories_root).expanduser().resolve()
        self.generated_images_root = Path(args.generated_images_root).expanduser().resolve()
        self.state_db = Path(args.state_db).expanduser().resolve()
        self.session_index = Path(args.session_index).expanduser().resolve()
        self.include_source_paths = bool(getattr(args, "include_source_paths", False))
        self.allowed_attachment_roots = [
            Path(path).expanduser().resolve()
            for path in getattr(args, "allowed_attachment_root", [])
        ]
        self.max_attachment_bytes = int(
            getattr(args, "max_attachment_bytes", DEFAULT_MAX_ATTACHMENT_BYTES)
        )
        self.memory_extensions = {
            str(extension).lower()
            for extension in getattr(args, "memory_extension", [".md"])
        }
        self.attachment_base = Path(getattr(args, "attachment_base", "40_附件"))
        self.session_base = Path(getattr(args, "session_base", "30_Codex会话"))
        self.imported_at = utc_now()
        self.thread_metadata: dict[str, dict[str, Any]] = {}
        self.thread_metadata_by_path: dict[str, dict[str, Any]] = {}
        self.results: list[SessionResult] = []
        self.global_excluded: Counter[str] = Counter()
        self.memory_files: list[Path] = []
        self.warnings: list[str] = []
        self.guardian_threads_excluded = 0
        self.generated_image_count = 0
        self.local_attachment_count = 0
        self.inline_attachment_count = 0

    def validate_initial_output(self) -> None:
        if not self.sessions_root.is_dir():
            raise FileNotFoundError(f"Codex sessions directory not found: {self.sessions_root}")
        if self.output_input.is_symlink():
            raise ValueError("output directory must not be a symbolic link")
        if self.output.exists() and any(self.output.iterdir()):
            raise FileExistsError("output directory must not exist or must be empty")
        self.output.mkdir(parents=True, exist_ok=True)
        self.initialize_layout()

    def initialize_layout(self) -> None:
        directories = (
            Path("00_索引"),
            Path("10_ChatGPT账户记忆"),
            Path("20_Codex记忆"),
            Path("30_Codex会话/主任务"),
            Path("30_Codex会话/子代理"),
            Path("40_附件"),
            Path("90_导入管理"),
            Path("未整理对话/00_索引"),
            Path("未整理对话/主任务"),
            Path("未整理对话/子代理"),
            Path("未整理对话/40_附件"),
            Path("未整理对话/90_同步管理"),
        )
        for relative in directories:
            relative_target(self.output, relative).mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            self.output,
            Path("未整理对话/90_同步管理/manifest.jsonl"),
            "",
        )
        atomic_write_text(
            self.output,
            Path("未整理对话/90_同步管理/codex_sync_state.json"),
            json.dumps(
                {"sync_version": 3, "threads": {}},
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
        )
        atomic_write_text(
            self.output,
            Path("未整理对话/00_索引/会话索引.md"),
            "# Inbox conversation index\n\nConversations: 0\n",
        )
        atomic_write_text(
            self.output,
            Path("未整理对话/00_首页.md"),
            "# 未整理对话\n\n> Managed by Codex Stop and SubagentStop hooks.\n",
        )

    def load_thread_metadata(self) -> None:
        if self.state_db.is_file():
            uri = self.state_db.as_uri() + "?mode=ro"
            try:
                with sqlite3.connect(uri, uri=True) as connection:
                    connection.row_factory = sqlite3.Row
                    connection.execute("PRAGMA query_only = ON")
                    table = connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'"
                    ).fetchone()
                    if table:
                        available = {
                            str(row[1])
                            for row in connection.execute("PRAGMA table_info(threads)").fetchall()
                        }
                        desired = [
                            "id",
                            "rollout_path",
                            "created_at",
                            "updated_at",
                            "source",
                            "cwd",
                            "title",
                            "archived",
                            "first_user_message",
                            "agent_path",
                        ]
                        selected = [column for column in desired if column in available]
                        if "id" in selected:
                            rows = connection.execute(
                                "SELECT " + ", ".join(selected) + " FROM threads"
                            ).fetchall()
                            for row in rows:
                                item = dict(row)
                                thread_id = str(item.get("id") or "")
                                if not thread_id:
                                    continue
                                self.thread_metadata[thread_id] = item
                                rollout = item.get("rollout_path")
                                if rollout:
                                    path = str(Path(str(rollout)).expanduser().resolve())
                                    self.thread_metadata_by_path[path] = item
            except (sqlite3.Error, OSError) as exc:
                self.warnings.append(
                    "state database metadata was skipped "
                    f"({type(exc).__name__})"
                )
        if self.session_index.is_file():
            try:
                with self.session_index.open("r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        try:
                            item = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        thread_id = str(item.get("id") or "")
                        thread_name = str(item.get("thread_name") or "").strip()
                        if thread_id in self.thread_metadata and thread_name:
                            self.thread_metadata[thread_id]["index_title"] = thread_name
            except OSError as exc:
                self.warnings.append(
                    "session index metadata was skipped "
                    f"({type(exc).__name__})"
                )

    @staticmethod
    def is_guardian_metadata(metadata: dict[str, Any]) -> bool:
        return "guardian" in str(metadata.get("source") or "").lower()

    def copy_memories(self) -> None:
        if not self.memories_root.is_dir():
            return
        for source in sorted(self.memories_root.rglob("*")):
            if (
                not source.is_file()
                or source.is_symlink()
                or ".git" in source.parts
                or "__pycache__" in source.parts
                or source.suffix.lower() not in self.memory_extensions
            ):
                continue
            try:
                relative = source.resolve().relative_to(self.memories_root)
            except ValueError:
                self.warnings.append("a memory file outside the declared root was skipped")
                continue
            target_relative = Path("20_Codex记忆") / relative
            try:
                copy_file_atomic(
                    source,
                    self.output,
                    target_relative,
                    max_bytes=self.max_attachment_bytes,
                )
            except (OSError, ValueError) as exc:
                self.warnings.append(
                    f"memory file skipped: {relative.as_posix()} "
                    f"({type(exc).__name__})"
                )
                continue
            self.memory_files.append(target_relative)

    def _allowed_local_attachment(self, source: Path) -> bool:
        if not self.allowed_attachment_roots or source.is_symlink():
            return False
        try:
            resolved = source.expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            return False
        for root in self.allowed_attachment_roots:
            try:
                resolved.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def save_inline_attachment(
        self,
        thread_id: str,
        timestamp: str,
        index: int,
        data_uri: str,
        warnings: list[str],
    ) -> str | None:
        match = DATA_URI.match(data_uri)
        if not match:
            return None
        mime, encoded = match.groups()
        estimated = (len(encoded) * 3) // 4
        if estimated > self.max_attachment_bytes:
            warnings.append("inline attachment skipped because it exceeds the size limit")
            return None
        try:
            payload = base64.b64decode(encoded, validate=False)
        except (ValueError, binascii.Error):
            warnings.append("inline attachment could not be decoded")
            return None
        if len(payload) > self.max_attachment_bytes:
            warnings.append("inline attachment skipped because it exceeds the size limit")
            return None
        stamp = re.sub(r"[^0-9]", "", timestamp)[:14] or "unknown"
        digest = hashlib.sha256(payload).hexdigest()[:12]
        relative = (
            self.attachment_base
            / "UserInlineAttachments"
            / safe_identifier(thread_id, "thread")
            / f"{stamp}-{index:03d}-{digest}{extension_for_mime(mime)}"
        )
        target = relative_target(self.output, relative)
        if not target.exists():
            atomic_write_bytes(self.output, relative, payload)
            self.inline_attachment_count += 1
        return markdown_wikilink(relative, embed=True)

    def copy_local_attachment(
        self,
        thread_id: str,
        source_text: str,
        warnings: list[str],
    ) -> str | None:
        source = Path(source_text).expanduser()
        if not self._allowed_local_attachment(source):
            warnings.append("local attachment skipped; its parent is not allow-listed")
            return None
        resolved = source.resolve(strict=True)
        if not resolved.is_file():
            warnings.append("local attachment skipped because it is not a regular file")
            return None
        size = resolved.stat().st_size
        if size > self.max_attachment_bytes:
            warnings.append("local attachment skipped because it exceeds the size limit")
            return None
        digest = sha256_file(resolved)[:12]
        filename = f"{digest}-{normalize_title(resolved.stem, 60)}{resolved.suffix.lower()}"
        relative = (
            self.attachment_base
            / "UserLocalAttachments"
            / safe_identifier(thread_id, "thread")
            / filename
        )
        target = relative_target(self.output, relative)
        if not target.exists():
            copy_file_atomic(
                resolved,
                self.output,
                relative,
                max_bytes=self.max_attachment_bytes,
            )
            self.local_attachment_count += 1
        embed = resolved.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}
        return markdown_wikilink(relative, embed=embed)

    def parse_user_attachments(
        self,
        payload: dict[str, Any],
        thread_id: str,
        timestamp: str,
        warnings: list[str],
    ) -> tuple[list[str], str]:
        attachments: list[str] = []
        images = payload.get("images") or []
        if isinstance(images, list):
            for index, item in enumerate(images, start=1):
                if not isinstance(item, str):
                    warnings.append("an unsupported inline attachment entry was skipped")
                    continue
                embedded = self.save_inline_attachment(
                    thread_id, timestamp, index, item, warnings
                )
                if embedded:
                    attachments.append(embedded)
                elif item.startswith(("https://", "http://")):
                    attachments.append("Remote attachment was not downloaded.")
        local_images = payload.get("local_images") or []
        if isinstance(local_images, list):
            for item in local_images:
                if not isinstance(item, str):
                    warnings.append("an unsupported local attachment entry was skipped")
                    continue
                copied = self.copy_local_attachment(thread_id, item, warnings)
                if copied:
                    attachments.append(copied)
        extra_texts: list[str] = []
        text_elements = payload.get("text_elements") or []
        if isinstance(text_elements, list):
            for item in text_elements:
                if isinstance(item, str) and item.strip():
                    extra_texts.append(item.strip())
                elif isinstance(item, dict):
                    for key in ("text", "content"):
                        value = item.get(key)
                        if isinstance(value, str) and value.strip():
                            extra_texts.append(value.strip())
                            break
        extra = "\n\n### Additional text\n\n" + "\n\n".join(extra_texts) if extra_texts else ""
        return attachments, extra

    def copy_generated_images(self, thread_id: str) -> list[Path]:
        if not self.generated_images_root.is_dir():
            return []
        raw = self.generated_images_root / thread_id
        try:
            source_root = raw.resolve(strict=True)
            source_root.relative_to(self.generated_images_root)
        except (OSError, RuntimeError, ValueError):
            return []
        if not source_root.is_dir() or raw.is_symlink():
            return []
        outputs: list[Path] = []
        for source in sorted(source_root.rglob("*")):
            if not source.is_file() or source.is_symlink() or source.name == ".DS_Store":
                continue
            try:
                source.resolve().relative_to(source_root)
            except ValueError:
                continue
            if source.stat().st_size > self.max_attachment_bytes:
                self.warnings.append("a generated image exceeded the size limit and was skipped")
                continue
            digest = sha256_file(source)[:12]
            filename = f"{digest}-{normalize_title(source.stem, 60)}{source.suffix.lower()}"
            relative = (
                self.attachment_base
                / "CodexGeneratedImages"
                / safe_identifier(thread_id, "thread")
                / filename
            )
            target = relative_target(self.output, relative)
            if not target.exists():
                copy_file_atomic(
                    source,
                    self.output,
                    relative,
                    max_bytes=self.max_attachment_bytes,
                )
                self.generated_image_count += 1
            outputs.append(relative)
        return outputs

    def parse_session(self, source: Path) -> SessionResult:
        source = source.expanduser().resolve()
        relative_source(self.sessions_root, source)
        if source.is_symlink() or not source.is_file():
            raise ValueError("session source must be a regular non-symlink file")
        before = source.stat()
        metadata = self.thread_metadata_by_path.get(str(source), {})
        preflight_id, preflight_guardian = peek_session_identity(source)
        thread_id = str(metadata.get("id") or preflight_id or "")
        fallback_id = fallback_thread_id(source)
        session_meta: dict[str, Any] = {}
        session_is_guardian = preflight_guardian or self.is_guardian_metadata(metadata)
        messages: list[Message] = []
        warnings: list[str] = []
        excluded: Counter[str] = Counter()
        incomplete_json_lines = 0
        source_hash = hashlib.sha256()
        bytes_remaining = before.st_size
        with source.open("rb") as handle:
            while bytes_remaining > 0:
                raw = handle.readline(bytes_remaining)
                if not raw:
                    break
                bytes_remaining -= len(raw)
                source_hash.update(raw)
                try:
                    item = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    incomplete_json_lines += 1
                    continue
                top_type = str(item.get("type") or "unknown")
                payload = item.get("payload") or {}
                payload_type = str(payload.get("type") or "") if isinstance(payload, dict) else ""
                timestamp = str(item.get("timestamp") or "")
                if top_type == "session_meta" and isinstance(payload, dict):
                    session_meta = payload
                    session_is_guardian = session_is_guardian or "guardian" in json.dumps(
                        payload.get("source"), ensure_ascii=False, default=str
                    ).lower()
                    if not thread_id:
                        thread_id = str(payload.get("id") or "")
                    continue
                if session_is_guardian:
                    excluded["guardian_session_item"] += 1
                    continue
                effective_id = thread_id or fallback_id
                if top_type == "event_msg" and payload_type == "user_message" and isinstance(payload, dict):
                    text = str(payload.get("message") or "").strip()
                    if is_internal_user_message(text):
                        excluded["internal_user_context"] += 1
                        continue
                    attachments, extra = self.parse_user_attachments(
                        payload, effective_id, timestamp, warnings
                    )
                    if text or attachments or extra:
                        messages.append(
                            Message("user", timestamp, text + extra, attachments=attachments)
                        )
                    continue
                if top_type == "response_item" and payload_type == "message" and isinstance(payload, dict):
                    role = str(payload.get("role") or "")
                    if role == "assistant":
                        phase = str(payload.get("phase") or "")
                        if phase == "analysis":
                            excluded["assistant_analysis_message"] += 1
                            continue
                        text, shapes = extract_text_parts(payload.get("content"))
                        for shape, count in shapes.items():
                            if shape not in {"output_text", "text"}:
                                excluded[f"assistant_content:{shape}"] += count
                        if text:
                            messages.append(Message("assistant", timestamp, text, phase=phase))
                    else:
                        excluded[f"response_message_role:{role or 'unknown'}"] += 1
                    continue
                if top_type == "response_item":
                    excluded[f"response_item:{payload_type or 'unknown'}"] += 1
                elif top_type == "event_msg":
                    excluded[f"event_msg:{payload_type or 'unknown'}"] += 1
                else:
                    excluded[f"top:{top_type}"] += 1
        after = source.stat()
        thread_id = thread_id or str(session_meta.get("id") or fallback_id)
        metadata = self.thread_metadata.get(thread_id, metadata)
        if not any(message.role == "user" for message in messages):
            fallback = str(metadata.get("first_user_message") or "").strip()
            if fallback and not is_internal_user_message(fallback):
                messages.insert(
                    0,
                    Message(
                        "user_fallback",
                        str(metadata.get("created_at") or ""),
                        fallback,
                    ),
                )
                warnings.append("user message restored from the local thread index")
        title = normalize_title(str(metadata.get("index_title") or metadata.get("title") or ""))
        if title == "Untitled":
            first_user = next(
                (message.text for message in messages if message.role.startswith("user") and message.text),
                "Untitled",
            )
            title = normalize_title(first_user.splitlines()[0])
        created_at = iso_utc(metadata.get("created_at") or session_meta.get("timestamp"))
        updated_at = iso_utc(metadata.get("updated_at") or after.st_mtime)
        created_date = created_at[:10] if re.match(r"\d{4}-\d{2}-\d{2}", created_at) else "unknown-date"
        agent_path = str(metadata.get("agent_path") or "")
        is_subagent = bool(agent_path and agent_path not in {"/root", "root"})
        category = "子代理" if is_subagent else "主任务"
        year, month = (
            created_date.split("-")[:2]
            if created_date != "unknown-date"
            else ["unknown", "unknown"]
        )
        filename = (
            f"{created_date}--{safe_identifier(thread_id, 'thread')}--{title}.md"
        )
        output_path = self.session_base / category / year / month / filename
        generated_images = (
            [] if session_is_guardian else self.copy_generated_images(thread_id)
        )
        attachment_count = sum(len(message.attachments) for message in messages) + len(generated_images)
        return SessionResult(
            thread_id=thread_id,
            title=title,
            source_path=source,
            output_path=output_path,
            created_at=created_at,
            updated_at=updated_at,
            is_subagent=is_subagent,
            messages=messages,
            source_size_start=before.st_size,
            source_size_after=after.st_size,
            source_mtime_start_ns=before.st_mtime_ns,
            source_mtime_after_ns=after.st_mtime_ns,
            source_sha256=source_hash.hexdigest(),
            incomplete_json_lines=incomplete_json_lines,
            generated_images=generated_images,
            attachment_count=attachment_count,
            warnings=warnings,
            excluded=excluded,
            is_guardian=session_is_guardian,
        )

    def render_session(self, result: SessionResult) -> str:
        metadata = self.thread_metadata.get(result.thread_id, {})
        user_count = sum(message.role.startswith("user") for message in result.messages)
        assistant_count = sum(message.role == "assistant" for message in result.messages)
        lines = [
            "---",
            "archive_type: conversation",
            "source: codex",
            f"source_id: {yaml_string(result.thread_id)}",
            f"conversation_id: {yaml_string(result.thread_id)}",
            f"archive_key: {yaml_string(stable_archive_key(result.thread_id))}",
            f"title: {yaml_string(result.title)}",
            f"created_at: {yaml_string(result.created_at)}",
            f"updated_at: {yaml_string(result.updated_at)}",
            f"is_subagent: {'true' if result.is_subagent else 'false'}",
            f"user_message_count: {user_count}",
            f"assistant_message_count: {assistant_count}",
            f"attachment_count: {result.attachment_count}",
            f"source_sha256: {yaml_string(result.source_sha256)}",
            f"source_changed_during_import: {'true' if result.changed_during_import else 'false'}",
            f"imported_at: {yaml_string(self.imported_at)}",
            f"import_version: {IMPORT_VERSION}",
        ]
        if self.include_source_paths:
            lines.extend(
                [
                    f"source_locator: {yaml_string(str(result.source_path))}",
                    f"cwd: {yaml_string(metadata.get('cwd', ''))}",
                    f"agent_path: {yaml_string(metadata.get('agent_path', ''))}",
                ]
            )
        lines.extend(
            [
                "tags:",
                "  - archive/conversation",
                "  - source/codex",
                f"  - {'thread/subagent' if result.is_subagent else 'thread/main'}",
                "---",
                "",
                f"# {result.title}",
                "",
                "> [!info] Stable identity",
                f"> - Conversation ID: `{result.thread_id}`",
                f"> - Archive key: `{stable_archive_key(result.thread_id)}`",
                "",
            ]
        )
        if result.warnings:
            lines.extend(
                [
                    "> [!warning] Import notes",
                    *[f"> - {warning}" for warning in result.warnings],
                    "",
                ]
            )
        for message in result.messages:
            if message.role == "user":
                label = "User"
            elif message.role == "user_fallback":
                label = "User (index fallback)"
            else:
                label = "Codex"
            lines.extend(
                [
                    f"## {display_time(message.timestamp)} · {label}",
                    "",
                    message.text or "(no text)",
                    "",
                ]
            )
            if message.attachments:
                lines.extend(["### Attachments", "", *message.attachments, ""])
        if result.generated_images:
            lines.extend(["## Codex generated images", ""])
            lines.extend(markdown_wikilink(path, embed=True) for path in result.generated_images)
            lines.append("")
        return "\n".join(lines)

    def write_session(self, result: SessionResult) -> None:
        atomic_write_text(self.output, result.output_path, self.render_session(result))

    def import_sessions(self, sources: Iterable[Path] | None = None) -> None:
        session_files = (
            sorted(sources)
            if sources is not None
            else sorted(self.sessions_root.rglob("*.jsonl"))
        )
        prepared: list[Path] = []
        preflight_ids: dict[str, Path] = {}
        for source in session_files:
            resolved = source.expanduser().resolve()
            relative_source(self.sessions_root, resolved)
            metadata = self.thread_metadata_by_path.get(str(resolved), {})
            if self.is_guardian_metadata(metadata):
                self.guardian_threads_excluded += 1
                continue
            session_id, session_guardian = peek_session_identity(resolved)
            if session_guardian:
                self.guardian_threads_excluded += 1
                continue
            thread_id = str(metadata.get("id") or session_id or fallback_thread_id(resolved))
            if thread_id in preflight_ids:
                raise RuntimeError(
                    "multiple session files resolve to the same conversation ID: "
                    f"{thread_id}"
                )
            preflight_ids[thread_id] = resolved
            prepared.append(resolved)

        parsed: list[SessionResult] = []
        output_paths: set[str] = set()
        archive_keys: set[str] = set()
        result_ids: set[str] = set()
        for resolved in prepared:
            result = self.parse_session(resolved)
            if result.is_guardian:
                self.guardian_threads_excluded += 1
                continue
            output_key = str(result.output_path).casefold()
            archive_key = stable_archive_key(result.thread_id)
            if result.thread_id in result_ids:
                raise RuntimeError(
                    f"duplicate parsed conversation ID: {result.thread_id}"
                )
            if output_key in output_paths:
                raise RuntimeError(
                    f"multiple conversations resolve to the same output path: {result.output_path}"
                )
            if archive_key in archive_keys:
                raise RuntimeError(f"duplicate stable archive key: {archive_key}")
            result_ids.add(result.thread_id)
            output_paths.add(output_key)
            archive_keys.add(archive_key)
            parsed.append(result)

        for result in parsed:
            self.write_session(result)
            self.results.append(result)
            self.global_excluded.update(result.excluded)

    def write_indexes(self) -> None:
        ordered = sorted(
            self.results,
            key=lambda item: (item.created_at, item.thread_id),
            reverse=True,
        )
        monthly: dict[str, list[SessionResult]] = defaultdict(list)
        for result in ordered:
            month = result.created_at[:7] if re.match(r"\d{4}-\d{2}", result.created_at) else "unknown"
            monthly[month].append(result)
        index_lines = [
            "# Codex conversation index",
            "",
            f"Conversations: {len(ordered)}",
            "",
        ]
        for month in sorted(monthly, reverse=True):
            month_relative = Path("00_索引") / "by-month" / f"{month}.md"
            month_lines = [f"# {month}", ""]
            for result in monthly[month]:
                kind = "subagent" if result.is_subagent else "main"
                month_lines.append(
                    f"- {result.created_at[:10]} · {kind} · "
                    f"{markdown_wikilink(result.output_path, result.title)} · "
                    f"`{result.thread_id}` · `{stable_archive_key(result.thread_id)}`"
                )
            atomic_write_text(self.output, month_relative, "\n".join(month_lines) + "\n")
            index_lines.append(
                f"- {markdown_wikilink(month_relative, month)} ({len(monthly[month])})"
            )
        atomic_write_text(
            self.output,
            Path("00_索引") / "Codex会话索引.md",
            "\n".join(index_lines) + "\n",
        )
        memory_lines = ["# Codex memory index", ""]
        for relative in sorted(self.memory_files, key=str):
            if relative.suffix.lower() == ".md":
                memory_lines.append(markdown_wikilink(relative, relative.stem))
        atomic_write_text(
            self.output,
            Path("00_索引") / "Codex记忆索引.md",
            "\n".join(memory_lines) + "\n",
        )

    def write_manifest_and_report(self) -> None:
        manifest_lines: list[str] = []
        for result in sorted(self.results, key=lambda item: item.thread_id):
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
                "output_sha256": sha256_file(relative_target(self.output, result.output_path)),
                "message_count": len(result.messages),
                "user_message_count": sum(
                    message.role.startswith("user") for message in result.messages
                ),
                "assistant_message_count": sum(
                    message.role == "assistant" for message in result.messages
                ),
                "attachment_count": result.attachment_count,
                "changed_during_import": result.changed_during_import,
                "incomplete_json_lines": result.incomplete_json_lines,
                "warnings": result.warnings,
                "title": result.title,
                "created_at": result.created_at,
                "updated_at": result.updated_at,
                "is_subagent": result.is_subagent,
                "imported_at": self.imported_at,
                "import_version": IMPORT_VERSION,
            }
            if self.include_source_paths:
                record["source_path"] = str(result.source_path)
            manifest_lines.append(json.dumps(record, ensure_ascii=False, sort_keys=True))
        atomic_write_text(
            self.output,
            Path("90_导入管理") / "manifest.jsonl",
            "\n".join(manifest_lines) + ("\n" if manifest_lines else ""),
        )
        report = {
            "imported_at": self.imported_at,
            "sessions_total": len(self.results),
            "main_threads": sum(not result.is_subagent for result in self.results),
            "subagent_threads": sum(result.is_subagent for result in self.results),
            "user_messages": sum(
                sum(message.role.startswith("user") for message in result.messages)
                for result in self.results
            ),
            "assistant_messages": sum(
                sum(message.role == "assistant" for message in result.messages)
                for result in self.results
            ),
            "memory_files_copied": len(self.memory_files),
            "generated_images_copied": self.generated_image_count,
            "local_attachments_copied": self.local_attachment_count,
            "inline_attachments_copied": self.inline_attachment_count,
            "guardian_threads_excluded": self.guardian_threads_excluded,
            "excluded_counts": dict(self.global_excluded),
            "warnings": self.warnings,
            "source_paths_included": self.include_source_paths,
            "import_version": IMPORT_VERSION,
        }
        atomic_write_text(
            self.output,
            Path("90_导入管理") / "import_report.json",
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )

    def write_home(self) -> None:
        lines = [
            "---",
            "archive_type: archive_home",
            f"created_at: {yaml_string(self.imported_at)}",
            "---",
            "",
            "# ChatGPT and Codex archive",
            "",
            f"- {markdown_wikilink(Path('00_索引/Codex会话索引.md'), 'Codex conversations')}",
            f"- {markdown_wikilink(Path('00_索引/Codex记忆索引.md'), 'Codex memories')}",
            "",
            "> Source data remains unchanged. This directory is a generated Markdown archive.",
            "",
        ]
        atomic_write_text(self.output, "00_首页.md", "\n".join(lines))

    def run_initial(self) -> None:
        self.validate_initial_output()
        self.load_thread_metadata()
        self.copy_memories()
        self.import_sessions()
        self.write_indexes()
        self.write_home()
        self.write_manifest_and_report()


def default_codex_home() -> Path:
    raw = os.environ.get("CODEX_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".codex"


def add_codex_source_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--codex-home",
        type=Path,
        help="Codex data directory; defaults to CODEX_HOME or ~/.codex",
    )
    parser.add_argument("--sessions-root", type=Path)
    parser.add_argument("--memories-root", type=Path)
    parser.add_argument("--generated-images-root", type=Path)
    parser.add_argument("--state-db", type=Path)
    parser.add_argument("--session-index", type=Path)
    parser.add_argument(
        "--allowed-attachment-root",
        type=Path,
        action="append",
        default=[],
        help="Allow local attachments only from this directory; repeat as needed",
    )
    parser.add_argument(
        "--max-attachment-bytes",
        type=int,
        default=DEFAULT_MAX_ATTACHMENT_BYTES,
    )
    parser.add_argument(
        "--include-source-paths",
        action="store_true",
        help="Include machine-local source paths in notes and manifests",
    )
    parser.add_argument(
        "--memory-extension",
        action="append",
        choices=(".md", ".txt", ".json", ".jsonl"),
        help="Text memory extension to copy; repeat as needed (default: .md only)",
    )


def finalize_codex_paths(args: argparse.Namespace) -> argparse.Namespace:
    codex_home = Path(args.codex_home or default_codex_home()).expanduser()
    args.codex_home = codex_home
    args.sessions_root = args.sessions_root or codex_home / "sessions"
    args.memories_root = args.memories_root or codex_home / "memories"
    args.generated_images_root = (
        args.generated_images_root or codex_home / "generated_images"
    )
    args.state_db = args.state_db or codex_home / "state_5.sqlite"
    args.session_index = args.session_index or codex_home / "session_index.jsonl"
    args.memory_extension = args.memory_extension or [".md"]
    if args.max_attachment_bytes <= 0:
        raise ValueError("--max-attachment-bytes must be positive")
    return args


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create an Obsidian archive from local Codex conversations"
    )
    parser.add_argument(
        "--archive-root",
        "--output",
        dest="output",
        type=Path,
        required=True,
        help="New or empty archive directory",
    )
    add_codex_source_arguments(parser)
    return finalize_codex_paths(parser.parse_args(argv))


def main() -> int:
    try:
        args = parse_args()
        ArchiveBuilder(args).run_initial()
    except Exception as exc:
        print(
            "Import stopped safely; inspect the staging archive and source "
            f"configuration ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 1
    print(f"Import complete: {Path(args.output).expanduser().resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
