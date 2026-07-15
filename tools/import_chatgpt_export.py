#!/usr/bin/env python3
"""Import an official ChatGPT export ZIP into an existing archive.

The importer validates every ZIP member before reading data, enforces configurable
resource limits, writes only beneath the selected archive root, and keeps one
stable Markdown file per conversation ID.  Re-importing the same ZIP is
idempotent; a changed conversation updates its canonical note after preserving a
backup of the previous generated note.

Python 3.10+ is required.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import stat
import sys
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

try:
    from import_codex_archive import (
        atomic_write_bytes as _raw_atomic_write_bytes,
        atomic_write_text as _raw_atomic_write_text,
        display_time,
        markdown_wikilink,
        normalize_title,
        read_frontmatter,
        relative_target,
        safe_identifier,
        sha256_file,
        yaml_string,
    )
    from archive_transaction import ArchiveTransaction, archive_lock
except ImportError:  # pragma: no cover - supports package-style execution
    from .import_codex_archive import (
        atomic_write_bytes as _raw_atomic_write_bytes,
        atomic_write_text as _raw_atomic_write_text,
        display_time,
        markdown_wikilink,
        normalize_title,
        read_frontmatter,
        relative_target,
        safe_identifier,
        sha256_file,
        yaml_string,
    )
    from .archive_transaction import ArchiveTransaction, archive_lock


UTC = timezone.utc
IMPORT_VERSION = 2
ASSET_POINTER = re.compile(r"(?:file-service://)?(file-[A-Za-z0-9_-]+)")
DEFAULT_MAX_MEMBERS = 50_000
DEFAULT_MAX_MEMBER_BYTES = 128 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
DEFAULT_MAX_JSON_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_COMPRESSION_RATIO = 200.0
CHATGPT_MANAGEMENT = Path("90_导入管理") / ".chatgpt-transaction"
CHATGPT_LOCK = Path("90_导入管理") / "chatgpt_import.lock"
CHATGPT_ALLOWED_ROOTS = (
    Path("35_ChatGPT云端会话"),
    Path("40_附件/ChatGPTOfficialExport"),
    Path("10_ChatGPT账户记忆"),
    Path("90_导入管理/备份"),
)
CHATGPT_ALLOWED_FILES = (
    Path("00_首页.md"),
    Path("00_索引/ChatGPT会话索引.md"),
    Path("90_导入管理/chatgpt_manifest.jsonl"),
    Path("90_导入管理/chatgpt_import_report.json"),
)
_ACTIVE_TRANSACTION: ArchiveTransaction | None = None


def atomic_write_bytes(root: Path, relative: Path, payload: bytes) -> Path:
    transaction = _ACTIVE_TRANSACTION
    if transaction is not None and Path(root).resolve() == transaction.root:
        return transaction.write_bytes(relative, payload)
    return _raw_atomic_write_bytes(root, relative, payload)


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


@dataclass(frozen=True)
class ZipLimits:
    max_members: int
    max_member_bytes: int
    max_total_bytes: int
    max_json_bytes: int
    max_compression_ratio: float


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def reject_symlink_components(root: Path, relative: Path) -> None:
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise RuntimeError("managed ChatGPT path contains a symbolic link")


def stable_archive_key(conversation_id: str) -> str:
    digest = hashlib.sha256(
        conversation_id.encode("utf-8", errors="replace")
    ).hexdigest()[:16]
    return f"chatgpt-{digest}"


def local_iso(value: Any) -> str:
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


def validate_members(infos: list[zipfile.ZipInfo], limits: ZipLimits) -> None:
    if len(infos) > limits.max_members:
        raise ValueError(
            f"ZIP member count exceeds limit ({len(infos)} > {limits.max_members})"
        )
    total = 0
    seen_names: set[str] = set()
    for info in infos:
        name = PurePosixPath(info.filename)
        if name.is_absolute() or ".." in name.parts:
            raise ValueError(f"ZIP contains an unsafe path: {info.filename}")
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise ValueError(f"ZIP contains a symbolic link: {info.filename}")
        if info.flag_bits & 0x1:
            raise ValueError(f"encrypted ZIP members are not supported: {info.filename}")
        if info.is_dir():
            continue
        normalized_name = name.as_posix().casefold()
        if normalized_name in seen_names:
            raise ValueError(f"ZIP contains a duplicate member name: {info.filename}")
        seen_names.add(normalized_name)
        if info.file_size < 0 or info.file_size > limits.max_member_bytes:
            raise ValueError(
                f"ZIP member exceeds size limit: {info.filename} ({info.file_size})"
            )
        total += info.file_size
        if total > limits.max_total_bytes:
            raise ValueError(
                f"ZIP uncompressed total exceeds limit ({total} > {limits.max_total_bytes})"
            )
        if info.file_size and info.compress_size == 0:
            raise ValueError(f"ZIP member has an invalid compression size: {info.filename}")
        if info.compress_size:
            ratio = info.file_size / info.compress_size
            if ratio > limits.max_compression_ratio:
                raise ValueError(
                    f"ZIP member compression ratio exceeds limit: {info.filename} ({ratio:.1f})"
                )


def find_member(infos: list[zipfile.ZipInfo], basename: str) -> zipfile.ZipInfo | None:
    wanted = basename.lower()
    matches = [
        info
        for info in infos
        if not info.is_dir() and PurePosixPath(info.filename).name.lower() == wanted
    ]
    if not matches:
        return None
    if len(matches) > 1:
        raise ValueError(f"ZIP contains multiple {basename} members")
    return matches[0]


def flatten_text(value: Any, assets: set[str]) -> list[str]:
    texts: list[str] = []
    if isinstance(value, str):
        texts.append(value)
        assets.update(ASSET_POINTER.findall(value))
    elif isinstance(value, list):
        for item in value:
            texts.extend(flatten_text(item, assets))
    elif isinstance(value, dict):
        pointer = value.get("asset_pointer") or value.get("file_id")
        if isinstance(pointer, str):
            matches = ASSET_POINTER.findall(pointer)
            assets.update(matches)
            texts.append(f"[Attachment: {matches[0] if matches else 'unresolved'}]")
        for key in ("text", "content", "parts", "result", "caption"):
            if key in value:
                texts.extend(flatten_text(value[key], assets))
                break
    return texts


def message_data(
    node_id: str,
    node: dict[str, Any],
    assets: set[str],
) -> dict[str, Any] | None:
    message = node.get("message")
    if not isinstance(message, dict):
        return None
    author = message.get("author") or {}
    role = str(author.get("role") or "")
    if role not in {"user", "assistant"}:
        return None
    content = message.get("content") or {}
    parts = content.get("parts") if isinstance(content, dict) else content
    text_parts = [
        part.strip()
        for part in flatten_text(parts, assets)
        if isinstance(part, str) and part.strip()
    ]
    if not text_parts:
        return None
    return {
        "node_id": node_id,
        "role": role,
        "timestamp": message.get("create_time"),
        "text": "\n\n".join(text_parts),
    }


def path_to_root(mapping: dict[str, Any], node_id: str | None) -> list[str]:
    path: list[str] = []
    seen: set[str] = set()
    while node_id and node_id in mapping and node_id not in seen:
        seen.add(node_id)
        path.append(node_id)
        node = mapping.get(node_id) or {}
        parent = node.get("parent") if isinstance(node, dict) else None
        node_id = str(parent) if parent else None
    path.reverse()
    return path


def leaf_nodes(mapping: dict[str, Any]) -> list[str]:
    leaves: list[str] = []
    for node_id, node in mapping.items():
        if isinstance(node, dict) and not (node.get("children") or []):
            leaves.append(str(node_id))
    return leaves


def conversation_id_for(conversation: dict[str, Any]) -> str:
    conversation_id = str(
        conversation.get("id") or conversation.get("conversation_id") or ""
    )
    if conversation_id:
        return conversation_id
    encoded = json.dumps(
        conversation,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "generated-" + hashlib.sha256(encoded).hexdigest()[:32]


class ExportImporter:
    def __init__(self, args: argparse.Namespace) -> None:
        self.zip_path = Path(args.zip).expanduser().resolve()
        self.archive_input = Path(args.archive).expanduser()
        self.archive = self.archive_input.resolve()
        self.include_source_paths = bool(args.include_source_paths)
        self.limits = ZipLimits(
            max_members=int(args.max_members),
            max_member_bytes=int(args.max_member_bytes),
            max_total_bytes=int(args.max_total_bytes),
            max_json_bytes=int(args.max_json_bytes),
            max_compression_ratio=float(args.max_compression_ratio),
        )
        self.zip_sha256 = ""
        self.asset_map: dict[str, list[zipfile.ZipInfo]] = defaultdict(list)
        self.asset_infos: list[zipfile.ZipInfo] = []
        self.records: dict[str, dict[str, Any]] = {}
        self.current_ids: set[str] = set()
        self.memory_member_names: list[str] = []
        self.created = 0
        self.updated = 0
        self.unchanged = 0

    def validate(self) -> None:
        if self.archive_input.is_symlink():
            raise ValueError("archive root must not be a symbolic link")
        if not self.zip_path.is_file() or self.zip_path.is_symlink():
            raise FileNotFoundError("official export ZIP was not found or is a symlink")
        if not relative_target(self.archive, "00_首页.md").is_file():
            raise FileNotFoundError("archive root does not contain 00_首页.md")
        for value in (
            self.limits.max_members,
            self.limits.max_member_bytes,
            self.limits.max_total_bytes,
            self.limits.max_json_bytes,
        ):
            if value <= 0:
                raise ValueError("ZIP resource limits must be positive")
        if self.limits.max_compression_ratio <= 0:
            raise ValueError("ZIP compression ratio limit must be positive")
        self.zip_sha256 = sha256_file(self.zip_path)

    def load_existing_records(self) -> None:
        manifest_relative = Path("90_导入管理/chatgpt_manifest.jsonl")
        reject_symlink_components(self.archive, manifest_relative)
        manifest_lexical = self.archive / manifest_relative
        if manifest_lexical.is_symlink():
            raise RuntimeError("ChatGPT manifest must not be a symbolic link")
        manifest = relative_target(self.archive, manifest_relative)
        seen_paths: dict[str, str] = {}
        if manifest.is_file():
            with manifest.open("r", encoding="utf-8", errors="strict") as handle:
                for line_number, line in enumerate(handle, start=1):
                    if not line.strip():
                        continue
                    try:
                        item = json.loads(
                            line, object_pairs_hook=reject_duplicate_json_keys
                        )
                    except (json.JSONDecodeError, ValueError) as exc:
                        raise RuntimeError(
                            f"invalid ChatGPT manifest JSON on line {line_number}"
                        ) from exc
                    if not isinstance(item, dict):
                        raise RuntimeError(
                            f"invalid ChatGPT manifest record on line {line_number}"
                        )
                    if item.get("source") != "chatgpt_official_export":
                        raise RuntimeError(
                            f"unexpected manifest source on line {line_number}"
                        )
                    if item.get("import_version") != IMPORT_VERSION:
                        raise RuntimeError(
                            f"unsupported ChatGPT manifest version on line {line_number}"
                        )
                    conversation_id = str(item.get("source_id") or "")
                    output_raw = item.get("output_path")
                    if not conversation_id or not isinstance(output_raw, str) or not output_raw:
                        raise RuntimeError(
                            f"manifest identity fields are incomplete on line {line_number}"
                        )
                    if conversation_id in self.records:
                        raise RuntimeError(
                            f"duplicate conversation ID in ChatGPT manifest: {conversation_id}"
                        )
                    relative = Path(output_raw)
                    if (
                        relative.is_absolute()
                        or ".." in relative.parts
                        or not relative.parts
                        or relative.parts[0] != "35_ChatGPT云端会话"
                    ):
                        raise RuntimeError(
                            f"unsafe output path in ChatGPT manifest: {output_raw}"
                        )
                    path_key = str(relative).replace("\\", "/").casefold()
                    if path_key in seen_paths:
                        raise RuntimeError(
                            "duplicate output path in ChatGPT manifest: " + output_raw
                        )
                    output = relative_target(self.archive, relative)
                    expected_key = stable_archive_key(conversation_id)
                    if str(item.get("archive_key") or "") != expected_key:
                        raise RuntimeError(
                            f"registered ChatGPT archive key mismatch: {output_raw}"
                        )
                    if not is_sha256(item.get("output_sha256")) or not is_sha256(
                        item.get("source_export_sha256")
                    ):
                        raise RuntimeError(
                            f"registered ChatGPT hashes are incomplete: {output_raw}"
                        )
                    if output.exists():
                        if output.is_symlink() or not output.is_file():
                            raise RuntimeError(
                                f"registered ChatGPT output is not a regular file: {output_raw}"
                            )
                        metadata = read_frontmatter(output)
                        if (
                            metadata.get("source") != "chatgpt_official_export"
                            or str(metadata.get("source_id") or "")
                            != conversation_id
                            or str(metadata.get("conversation_id") or "")
                            != conversation_id
                            or str(metadata.get("archive_key") or "") != expected_key
                        ):
                            raise RuntimeError(
                                f"registered ChatGPT note identity mismatch: {output_raw}"
                            )
                    item["archive_key"] = expected_key
                    item["output_path"] = str(relative).replace("\\", "/")
                    self.records[conversation_id] = item
                    seen_paths[path_key] = conversation_id

        managed_relative = Path("35_ChatGPT云端会话")
        reject_symlink_components(self.archive, managed_relative)
        managed_lexical = self.archive / managed_relative
        if managed_lexical.is_symlink():
            raise RuntimeError("managed ChatGPT layer must not be a symbolic link")
        managed_root = relative_target(self.archive, "35_ChatGPT云端会话")
        managed_notes: dict[str, Path] = {}
        if managed_root.is_dir():
            for path in managed_root.rglob("*"):
                if path.is_symlink():
                    raise RuntimeError(f"symlink in managed ChatGPT layer: {path}")
                if not path.is_file() or path.suffix.lower() != ".md":
                    continue
                metadata = read_frontmatter(path)
                if metadata.get("source") != "chatgpt_official_export":
                    raise RuntimeError(f"unowned note in managed ChatGPT layer: {path}")
                source_id = str(metadata.get("source_id") or "")
                conversation_id = str(metadata.get("conversation_id") or "")
                if not source_id or not conversation_id:
                    raise RuntimeError(f"managed ChatGPT note has no ID: {path}")
                if source_id != conversation_id:
                    raise RuntimeError(
                        f"managed ChatGPT note identity mismatch: {path}"
                    )
                expected_key = stable_archive_key(conversation_id)
                if str(metadata.get("archive_key") or "") != expected_key:
                    raise RuntimeError(
                        f"managed ChatGPT note archive key mismatch: {path}"
                    )
                if conversation_id in managed_notes:
                    raise RuntimeError(
                        f"conversation ID maps to multiple ChatGPT notes: {conversation_id}"
                    )
                managed_notes[conversation_id] = path.resolve()
        if set(managed_notes) != set(self.records):
            missing_manifest = sorted(set(managed_notes) - set(self.records))
            missing_notes = sorted(set(self.records) - set(managed_notes))
            details = []
            if missing_manifest:
                details.append("unregistered notes: " + ", ".join(missing_manifest))
            if missing_notes:
                details.append("missing notes: " + ", ".join(missing_notes))
            raise RuntimeError("ChatGPT managed layer mismatch: " + "; ".join(details))
        for conversation_id, item in self.records.items():
            note = managed_notes[conversation_id]
            if sha256_file(note) != str(item.get("output_sha256") or ""):
                raise RuntimeError(
                    "registered ChatGPT note hash mismatch"
                )
            recorded = relative_target(self.archive, Path(str(item["output_path"])))
            if recorded.is_file() and recorded.resolve() != note:
                raise RuntimeError(
                    f"registered ChatGPT path conflicts with recovered identity: {conversation_id}"
                )
            if recorded.resolve(strict=False) != note:
                item["output_path"] = str(note.relative_to(self.archive)).replace(
                    "\\", "/"
                )
                item["output_sha256"] = sha256_file(note)

    def index_assets(self, infos: list[zipfile.ZipInfo]) -> None:
        self.asset_infos = [info for info in infos if not info.is_dir()]
        for info in self.asset_infos:
            for file_id in ASSET_POINTER.findall(info.filename):
                self.asset_map[file_id].append(info)

    def read_member(self, zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
        if info.file_size > self.limits.max_member_bytes:
            raise ValueError(f"ZIP member exceeds size limit: {info.filename}")
        payload = zf.read(info)
        if len(payload) != info.file_size:
            raise ValueError(f"ZIP member size changed while reading: {info.filename}")
        return payload

    def read_json_member(self, zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> Any:
        if info.file_size > self.limits.max_json_bytes:
            raise ValueError(
                f"JSON metadata exceeds limit: {info.filename} ({info.file_size})"
            )
        return json.loads(
            self.read_member(zf, info),
            object_pairs_hook=reject_duplicate_json_keys,
        )

    def copy_referenced_assets(
        self,
        zf: zipfile.ZipFile,
        asset_ids: set[str],
    ) -> list[Path]:
        outputs: list[Path] = []
        for asset_id in sorted(asset_ids):
            matches = self.asset_map.get(asset_id, [])
            for index, info in enumerate(matches, start=1):
                payload = self.read_member(zf, info)
                original = PurePosixPath(info.filename).name
                stem = normalize_title(Path(original).stem, 70)
                suffix = Path(original).suffix.lower()
                if not re.fullmatch(r"\.[A-Za-z0-9]{1,10}", suffix):
                    suffix = ".bin"
                digest = hash_bytes(payload)[:12]
                relative = (
                    Path("40_附件")
                    / "ChatGPTOfficialExport"
                    / safe_identifier(asset_id, "asset")
                    / f"{index:03d}-{digest}-{stem}{suffix}"
                )
                target = relative_target(self.archive, relative)
                if not target.exists():
                    atomic_write_bytes(self.archive, relative, payload)
                elif sha256_file(target) != hash_bytes(payload):
                    raise RuntimeError(f"existing attachment hash mismatch: {relative}")
                outputs.append(relative)
        return outputs

    def existing_path_for(self, conversation_id: str) -> Path | None:
        record = self.records.get(conversation_id)
        if record is not None:
            # load_existing_records already validated ownership and existence.
            return Path(str(record["output_path"]))
        matches: list[Path] = []
        root = relative_target(self.archive, "35_ChatGPT云端会话")
        if root.is_dir():
            for path in root.rglob("*.md"):
                if path.is_symlink():
                    continue
                metadata = read_frontmatter(path)
                if (
                    metadata.get("source") == "chatgpt_official_export"
                    and str(metadata.get("source_id") or "") == conversation_id
                    and str(metadata.get("conversation_id") or "")
                    == conversation_id
                ):
                    resolved = path.resolve()
                    resolved.relative_to(self.archive)
                    matches.append(resolved)
        unique = sorted(set(matches))
        if len(unique) > 1:
            raise RuntimeError(
                f"conversation ID maps to multiple archive notes: {conversation_id}"
            )
        return unique[0].relative_to(self.archive) if unique else None

    def backup_generated_note(self, relative: Path, payload: bytes) -> None:
        digest = hash_bytes(payload)[:12]
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
        backup_relative = (
            Path("90_导入管理")
            / "备份"
            / "ChatGPT"
            / f"{stamp}-{digest}-{normalize_title(relative.stem, 60)}.md"
        )
        atomic_write_bytes(self.archive, backup_relative, payload)

    def render_conversation(
        self,
        conversation: dict[str, Any],
        conversation_id: str,
        zf: zipfile.ZipFile,
    ) -> dict[str, Any]:
        title = normalize_title(str(conversation.get("title") or "Untitled"))
        created_at = local_iso(conversation.get("create_time"))
        updated_at = local_iso(conversation.get("update_time"))
        mapping = conversation.get("mapping") or {}
        if not isinstance(mapping, dict):
            mapping = {}
        main_ids = path_to_root(mapping, conversation.get("current_node"))
        asset_ids: set[str] = set()
        main_messages = [
            message
            for node_id in main_ids
            if (
                message := message_data(
                    node_id,
                    mapping.get(node_id) if isinstance(mapping.get(node_id), dict) else {},
                    asset_ids,
                )
            )
            is not None
        ]
        main_set = set(main_ids)
        branch_paths: list[list[dict[str, Any]]] = []
        seen_signatures: set[tuple[str, ...]] = set()
        for leaf in leaf_nodes(mapping):
            path = path_to_root(mapping, leaf)
            if set(path).issubset(main_set):
                continue
            divergence = 0
            while (
                divergence < min(len(path), len(main_ids))
                and path[divergence] == main_ids[divergence]
            ):
                divergence += 1
            branch_ids = path[divergence:]
            signature = tuple(branch_ids)
            if not branch_ids or signature in seen_signatures:
                continue
            seen_signatures.add(signature)
            branch = [
                message
                for node_id in branch_ids
                if (
                    message := message_data(
                        node_id,
                        mapping.get(node_id)
                        if isinstance(mapping.get(node_id), dict)
                        else {},
                        asset_ids,
                    )
                )
                is not None
            ]
            if branch:
                branch_paths.append(branch)
        copied_assets = self.copy_referenced_assets(zf, asset_ids)
        date = (
            created_at[:10]
            if re.match(r"\d{4}-\d{2}-\d{2}", created_at)
            else "unknown-date"
        )
        year, month = (
            date.split("-")[:2]
            if date != "unknown-date"
            else ["unknown", "unknown"]
        )
        generated_relative = (
            Path("35_ChatGPT云端会话")
            / year
            / month
            / f"{date}--{safe_identifier(conversation_id, 'conversation')}--{title}.md"
        )
        relative = self.existing_path_for(conversation_id) or generated_relative
        target = relative_target(self.archive, relative)
        lines = [
            "---",
            "archive_type: conversation",
            "source: chatgpt_official_export",
            f"source_id: {yaml_string(conversation_id)}",
            f"conversation_id: {yaml_string(conversation_id)}",
            f"archive_key: {yaml_string(stable_archive_key(conversation_id))}",
            f"title: {yaml_string(title)}",
            f"created_at: {yaml_string(created_at)}",
            f"updated_at: {yaml_string(updated_at)}",
            f"main_message_count: {len(main_messages)}",
            f"alternate_branch_count: {len(branch_paths)}",
            f"referenced_asset_count: {len(copied_assets)}",
            f"import_version: {IMPORT_VERSION}",
            "tags:",
            "  - archive/conversation",
            "  - source/chatgpt",
            "---",
            "",
            f"# {title}",
            "",
        ]
        for message in main_messages:
            label = "User" if message["role"] == "user" else "ChatGPT"
            lines.extend(
                [
                    f"## {display_time(message['timestamp'])} · {label}",
                    "",
                    message["text"],
                    "",
                ]
            )
        if branch_paths:
            lines.extend(
                [
                    "# Alternate branches",
                    "",
                    "> These messages came from edited or regenerated branches.",
                    "",
                ]
            )
            for index, branch in enumerate(branch_paths, start=1):
                lines.extend([f"## Branch {index}", ""])
                for message in branch:
                    label = "User" if message["role"] == "user" else "ChatGPT"
                    lines.extend(
                        [
                            f"### {display_time(message['timestamp'])} · {label}",
                            "",
                            message["text"],
                            "",
                        ]
                    )
        if copied_assets:
            lines.extend(["# Referenced attachments", ""])
            for asset in copied_assets:
                embed = asset.suffix.lower() in {
                    ".png",
                    ".jpg",
                    ".jpeg",
                    ".webp",
                    ".gif",
                }
                lines.append(markdown_wikilink(asset, embed=embed))
            lines.append("")
        rendered = "\n".join(lines).encode("utf-8")
        if not target.exists():
            atomic_write_bytes(self.archive, relative, rendered)
            status = "created"
            self.created += 1
        else:
            existing = target.read_bytes()
            if existing == rendered:
                status = "unchanged"
                self.unchanged += 1
            else:
                metadata = read_frontmatter(target)
                if (
                    metadata.get("source") != "chatgpt_official_export"
                    or str(metadata.get("source_id") or "") != conversation_id
                    or str(metadata.get("conversation_id") or "")
                    != conversation_id
                ):
                    raise RuntimeError(
                        f"refusing to replace a note with different ownership: {relative}"
                    )
                self.backup_generated_note(relative, existing)
                atomic_write_bytes(self.archive, relative, rendered)
                status = "updated"
                self.updated += 1
        return {
            "source": "chatgpt_official_export",
            "source_id": conversation_id,
            "archive_key": stable_archive_key(conversation_id),
            "title": title,
            "created_at": created_at,
            "updated_at": updated_at,
            "output_path": str(relative).replace("\\", "/"),
            "main_message_count": len(main_messages),
            "alternate_branch_count": len(branch_paths),
            "asset_ids": sorted(asset_ids),
            "copied_asset_count": len(copied_assets),
            "output_sha256": sha256_file(target),
            "status": status,
            "source_export_sha256": self.zip_sha256,
            "import_version": IMPORT_VERSION,
        }

    def import_memory_json(
        self,
        zf: zipfile.ZipFile,
        infos: list[zipfile.ZipInfo],
    ) -> None:
        candidates = [
            info
            for info in infos
            if PurePosixPath(info.filename).name.lower()
            in {"memories.json", "memory.json"}
        ]
        for info in candidates:
            self.memory_member_names.append(info.filename)
            payload = self.read_member(zf, info)
            if info.file_size > self.limits.max_json_bytes:
                raise ValueError(
                    f"memory JSON exceeds limit: {info.filename} ({info.file_size})"
                )
            data = json.loads(
                payload, object_pairs_hook=reject_duplicate_json_keys
            )
            member_key = hashlib.sha256(info.filename.encode("utf-8")).hexdigest()[:12]
            relative = (
                Path("10_ChatGPT账户记忆")
                / f"official-export-memory--{member_key}.md"
            )
            lines = [
                "---",
                "archive_type: chatgpt_export_memory",
                f"source_member: {yaml_string(PurePosixPath(info.filename).name)}",
                f"source_sha256: {yaml_string(hash_bytes(payload))}",
                f"import_version: {IMPORT_VERSION}",
                "---",
                "",
                "# ChatGPT official export memory",
                "",
                "````json",
                json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True),
                "````",
                "",
            ]
            rendered = "\n".join(lines).encode("utf-8")
            target = relative_target(self.archive, relative)
            if target.exists() and target.read_bytes() != rendered:
                self.backup_generated_note(relative, target.read_bytes())
            if not target.exists() or target.read_bytes() != rendered:
                atomic_write_bytes(self.archive, relative, rendered)

    def update_indexes(self) -> None:
        monthly: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in sorted(
            self.records.values(),
            key=lambda item: (str(item.get("created_at") or ""), str(item.get("source_id") or "")),
            reverse=True,
        ):
            created_at = str(record.get("created_at") or "")
            month = created_at[:7] if re.match(r"\d{4}-\d{2}", created_at) else "unknown"
            monthly[month].append(record)
        lines = [
            "# ChatGPT conversation index",
            "",
            f"Conversations: {len(self.records)}",
            "",
        ]
        for month in sorted(monthly, reverse=True):
            lines.extend([f"## {month}", ""])
            for record in monthly[month]:
                lines.append(
                    f"- {str(record.get('created_at') or '')[:10]} · "
                    f"{markdown_wikilink(Path(str(record['output_path'])), str(record.get('title') or 'Untitled'))} · "
                    f"`{record['source_id']}` · `{record.get('archive_key') or stable_archive_key(str(record['source_id']))}`"
                )
            lines.append("")
        atomic_write_text(
            self.archive,
            Path("00_索引") / "ChatGPT会话索引.md",
            "\n".join(lines),
        )
        home_relative = Path("00_首页.md")
        home = relative_target(self.archive, home_relative)
        home_text = home.read_text(encoding="utf-8")
        marker = "[[00_索引/ChatGPT会话索引|ChatGPT conversations]]"
        if marker not in home_text:
            backup_relative = (
                Path("90_导入管理")
                / "备份"
                / f"00_首页-{sha256_file(home)[:12]}.md"
            )
            if not relative_target(self.archive, backup_relative).exists():
                atomic_write_bytes(self.archive, backup_relative, home.read_bytes())
            atomic_write_text(
                self.archive,
                home_relative,
                home_text.rstrip() + f"\n- {marker}\n",
            )

    def write_manifest_report(self) -> None:
        lines = [
            json.dumps(record, ensure_ascii=False, sort_keys=True)
            for _, record in sorted(self.records.items())
        ]
        atomic_write_text(
            self.archive,
            Path("90_导入管理") / "chatgpt_manifest.jsonl",
            "\n".join(lines) + ("\n" if lines else ""),
        )
        report: dict[str, Any] = {
            "zip_sha256": self.zip_sha256,
            "conversation_count": len(self.records),
            "current_export_conversation_count": len(self.current_ids),
            "created": self.created,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "memory_members": [PurePosixPath(name).name for name in self.memory_member_names],
            "limits": {
                "max_members": self.limits.max_members,
                "max_member_bytes": self.limits.max_member_bytes,
                "max_total_bytes": self.limits.max_total_bytes,
                "max_json_bytes": self.limits.max_json_bytes,
                "max_compression_ratio": self.limits.max_compression_ratio,
            },
            "source_paths_included": self.include_source_paths,
            "import_version": IMPORT_VERSION,
        }
        if self.include_source_paths:
            report["zip_path"] = str(self.zip_path)
        atomic_write_text(
            self.archive,
            Path("90_导入管理") / "chatgpt_import_report.json",
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )

    def _run_transaction(self) -> None:
        self.load_existing_records()
        with zipfile.ZipFile(self.zip_path) as zf:
            infos = zf.infolist()
            validate_members(infos, self.limits)
            conversations_member = find_member(infos, "conversations.json")
            if conversations_member is None:
                raise FileNotFoundError("conversations.json was not found in the export ZIP")
            self.index_assets(infos)
            conversations = self.read_json_member(zf, conversations_member)
            if not isinstance(conversations, list):
                raise ValueError("conversations.json must contain a top-level array")
            prepared: list[tuple[dict[str, Any], str]] = []
            seen: set[str] = set()
            for conversation in conversations:
                if not isinstance(conversation, dict):
                    continue
                conversation_id = conversation_id_for(conversation)
                if conversation_id in seen:
                    raise ValueError(
                        f"duplicate conversation ID in export: {conversation_id}"
                    )
                seen.add(conversation_id)
                prepared.append((conversation, conversation_id))
            self.current_ids = seen
            for conversation, conversation_id in prepared:
                self.records[conversation_id] = self.render_conversation(
                    conversation, conversation_id, zf
                )
            self.import_memory_json(zf, infos)
        self.update_indexes()
        self.write_manifest_report()

    def run(self) -> None:
        self.validate()
        global _ACTIVE_TRANSACTION
        with archive_lock(self.archive, CHATGPT_LOCK):
            ArchiveTransaction.recover(
                self.archive,
                CHATGPT_MANAGEMENT,
                allowed_roots=CHATGPT_ALLOWED_ROOTS,
                allowed_files=CHATGPT_ALLOWED_FILES,
            )
            with ArchiveTransaction(
                self.archive,
                CHATGPT_MANAGEMENT,
                allowed_roots=CHATGPT_ALLOWED_ROOTS,
                allowed_files=CHATGPT_ALLOWED_FILES,
            ) as transaction:
                _ACTIVE_TRANSACTION = transaction
                try:
                    self._run_transaction()
                finally:
                    _ACTIVE_TRANSACTION = None


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Import an official ChatGPT export ZIP into an Obsidian archive"
    )
    parser.add_argument("--zip", type=Path, required=True)
    parser.add_argument(
        "--archive-root",
        "--archive",
        dest="archive",
        type=Path,
        required=True,
    )
    parser.add_argument("--max-members", type=int, default=DEFAULT_MAX_MEMBERS)
    parser.add_argument(
        "--max-member-bytes", type=int, default=DEFAULT_MAX_MEMBER_BYTES
    )
    parser.add_argument(
        "--max-total-bytes", type=int, default=DEFAULT_MAX_TOTAL_BYTES
    )
    parser.add_argument(
        "--max-json-bytes", type=int, default=DEFAULT_MAX_JSON_BYTES
    )
    parser.add_argument(
        "--max-compression-ratio",
        type=float,
        default=DEFAULT_MAX_COMPRESSION_RATIO,
    )
    parser.add_argument(
        "--include-source-paths",
        action="store_true",
        help="Include the machine-local ZIP path in the import report",
    )
    return parser.parse_args(argv)


def main() -> int:
    try:
        args = parse_args()
        ExportImporter(args).run()
    except Exception as exc:
        print(
            "Import stopped safely; no partial managed update was kept "
            f"({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 1
    print(f"ChatGPT export imported into: {Path(args.archive).expanduser().resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
