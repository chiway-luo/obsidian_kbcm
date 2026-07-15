#!/usr/bin/env python3
"""Run a strictly read-only audit of the local Obsidian conversation archive.

The script only opens archive, manifest, state, and memory files for reading or
metadata inspection.  It never creates, rewrites, locks, repairs, or deletes an
archive file.  Sensitive scanning reports only a category, relative path, and
line number; matched text is never retained in the result.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import io
import json
import os
import re
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterable


ARCHIVE_ROOT_ENV = "OBSIDIAN_KBCM_ARCHIVE_ROOT"
LIVE_MEMORY_ROOT_ENV = "OBSIDIAN_KBCM_LIVE_MEMORY_ROOT"


def configured_path(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    return Path(raw).expanduser() if raw else None


def default_live_memory_root() -> Path:
    configured = configured_path(LIVE_MEMORY_ROOT_ENV)
    if configured is not None:
        return configured
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    root = Path(codex_home).expanduser() if codex_home else Path.home() / ".codex"
    return root / "memories"

REQUIRED_DIRECTORIES = (
    "00_索引",
    "10_ChatGPT账户记忆",
    "20_Codex记忆",
    "30_Codex会话",
    "40_附件",
    "90_导入管理",
    "未整理对话",
    "未整理对话/00_索引",
    "未整理对话/主任务",
    "未整理对话/子代理",
    "未整理对话/90_同步管理",
)
REQUIRED_HOMEPAGES = (
    "00_首页.md",
    "未整理对话/00_首页.md",
)
FORMAL_MANIFEST = Path("90_导入管理/manifest.jsonl")
CHATGPT_MANIFEST = Path("90_导入管理/chatgpt_manifest.jsonl")
CHATGPT_LAYER = Path("35_ChatGPT云端会话")
PENDING_MANIFEST = Path("未整理对话/90_同步管理/manifest.jsonl")
PENDING_STATE = Path(
    "未整理对话/90_同步管理/codex_sync_state.json"
)
SNAPSHOT_MEMORY = Path("20_Codex记忆")

FRONTMATTER_KEYS = {"source", "conversation_id", "source_id", "archive_key"}
SCALAR_PATTERN = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):\s*(.*?)\s*$")
SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")

# These patterns are intentionally conservative.  A finding is a review lead,
# not proof that the matched value is live.  Never include match.group() in any
# output or diagnostic message.
SENSITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "openai_credential",
        re.compile(
            r"(?i)(?:\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{16,}\b|"
            r"\bOPENAI[_-]?(?:API[_-]?)?KEY\b\s*[:=]\s*"
            r"(?:[\"'][^\"'\r\n]{8,}[\"']|[A-Za-z0-9_./+=-]{8,}))"
        ),
    ),
    (
        "github_credential",
        re.compile(
            r"(?i)(?:\bgh[pousr]_[A-Za-z0-9]{20,}\b|"
            r"\bgithub_pat_[A-Za-z0-9_]{20,}\b|"
            r"\bGITHUB[_-]?(?:TOKEN|PAT)\b\s*[:=]\s*"
            r"(?:[\"'][^\"'\r\n]{8,}[\"']|[A-Za-z0-9_./+=-]{8,}))"
        ),
    ),
    (
        "aws_credential",
        re.compile(
            r"(?i)(?:\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|"
            r"\bAWS[_-]?(?:SECRET[_-]?ACCESS[_-]?KEY|SESSION[_-]?TOKEN)\b"
            r"\s*[:=]\s*(?:[\"'][^\"'\r\n]{8,}[\"']|"
            r"[A-Za-z0-9_./+=-]{8,}))"
        ),
    ),
    (
        "google_api_key",
        re.compile(
            r"(?i)(?:\bAIza[0-9A-Za-z_-]{30,}\b|"
            r"\bGOOGLE[_-]?(?:API[_-]?)?KEY\b\s*[:=]\s*"
            r"(?:[\"'][^\"'\r\n]{8,}[\"']|[A-Za-z0-9_./+=-]{8,}))"
        ),
    ),
    (
        "bearer_token",
        re.compile(
            r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/-]{8,}={0,2}"
        ),
    ),
    (
        "cookie",
        re.compile(
            r"(?i)\b(?:Cookie|Set-Cookie)\s*:\s*"
            r"[A-Za-z0-9_.-]+=[^\s;,]{4,}"
        ),
    ),
    (
        "private_key",
        re.compile(
            r"-----BEGIN (?:ENCRYPTED |RSA |EC |DSA |OPENSSH |PGP )?"
            r"PRIVATE KEY-----"
        ),
    ),
    (
        "secret_assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|access[_-]?key|client[_-]?secret|"
            r"password|passwd|secret|token)\b\s*[:=]\s*"
            r"(?:[\"'][^\"'\r\n]{8,}[\"']|[A-Za-z0-9_./+=-]{8,})"
        ),
    ),
    (
        "credential_in_url",
        re.compile(
            r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@"
        ),
    ),
    (
        "email_address",
        re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b"),
    ),
    (
        "phone_number",
        re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)"),
    ),
)


class AuditReport:
    """Collect structured audit results without retaining archive contents."""

    def __init__(
        self, archive: Path, live_memory: Path, *, show_absolute_paths: bool
    ) -> None:
        self.data: dict[str, Any] = {
            "audit": "obsidian_codex_archive",
            "read_only": True,
            "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "archive": str(archive) if show_absolute_paths else "<archive-root>",
            "live_memory": (
                str(live_memory)
                if show_absolute_paths
                else "<live-memory-root>"
            ),
            "structure": {},
            "manifests": {},
            "cross_manifest": {},
            "pending_state": {},
            "memory_snapshot": {},
            "sensitive_scan": {"enabled": False, "files_scanned": 0, "findings": []},
            "issues": [],
            "summary": {},
        }

    def issue(
        self, severity: str, code: str, location: str, message: str
    ) -> None:
        self.data["issues"].append(
            {
                "severity": severity,
                "code": code,
                "location": location,
                "message": message,
            }
        )

    def finalize(self) -> dict[str, Any]:
        errors = sum(
            item["severity"] == "error" for item in self.data["issues"]
        )
        warnings = sum(
            item["severity"] == "warning" for item in self.data["issues"]
        )
        self.data["summary"] = {
            "ok": errors == 0,
            "errors": errors,
            "warnings": warnings,
        }
        return self.data


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    archive_default = configured_path(ARCHIVE_ROOT_ENV)
    parser = argparse.ArgumentParser(
        description=(
            "只读审计 Obsidian 中的 Codex 会话归档、同步状态与记忆快照。"
        )
    )
    parser.add_argument(
        "--archive-root",
        "--archive",
        dest="archive",
        type=Path,
        default=archive_default,
        required=archive_default is None,
        help="归档根目录；也可通过 OBSIDIAN_KBCM_ARCHIVE_ROOT 配置",
    )
    parser.add_argument(
        "--live-memory-root",
        "--live-memory",
        dest="live_memory",
        type=Path,
        default=default_live_memory_root(),
        help=(
            "Codex 实时记忆目录；默认依次使用 "
            "OBSIDIAN_KBCM_LIVE_MEMORY_ROOT、CODEX_HOME/memories、"
            "~/.codex/memories"
        ),
    )
    parser.add_argument(
        "--scan-sensitive",
        action="store_true",
        help="扫描 Markdown 文本（含 frontmatter）中的常见敏感特征；不输出匹配文本",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="输出机器可读 JSON",
    )
    parser.add_argument(
        "--show-absolute-paths",
        action="store_true",
        help="在报告中显示根目录绝对路径；默认使用占位符以减少隐私泄露",
    )
    return parser.parse_args(argv)


def expanded_absolute(path: Path) -> Path:
    """Expand a user path without requiring the target to exist."""
    return path.expanduser().absolute()


def path_within(candidate: Path, root: Path) -> bool:
    try:
        candidate.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def audit_structure(archive: Path, report: AuditReport) -> None:
    summary: dict[str, Any] = {
        "required_directories": len(REQUIRED_DIRECTORIES),
        "required_homepages": len(REQUIRED_HOMEPAGES),
        "missing_directories": [],
        "missing_homepages": [],
    }
    if not archive.exists():
        report.issue(
            "error",
            "archive_missing",
            report.data["archive"],
            "归档根目录不存在。",
        )
    elif not archive.is_dir():
        report.issue(
            "error",
            "archive_not_directory",
            report.data["archive"],
            "归档路径不是目录。",
        )

    for relative in REQUIRED_DIRECTORIES:
        target = archive / relative
        if not target.is_dir():
            summary["missing_directories"].append(relative)
            report.issue(
                "error",
                "required_directory_missing",
                relative,
                "必需目录不存在或不是目录。",
            )
    for relative in REQUIRED_HOMEPAGES:
        target = archive / relative
        if not target.is_file():
            summary["missing_homepages"].append(relative)
            report.issue(
                "error",
                "required_homepage_missing",
                relative,
                "必需首页不存在或不是文件。",
            )
    summary["ok"] = not (
        summary["missing_directories"] or summary["missing_homepages"]
    )
    report.data["structure"] = summary


def parse_yaml_scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            parsed = json.loads(value)
            return str(parsed)
        except (json.JSONDecodeError, TypeError):
            return value[1:-1]
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value


def read_identity_frontmatter(path: Path) -> tuple[dict[str, str], str | None]:
    """Read only identity scalars from the initial YAML-like frontmatter."""
    metadata: dict[str, str] = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            first = handle.readline()
            if first.lstrip("\ufeff").strip() != "---":
                return metadata, "missing_opening_delimiter"
            for line_number in range(2, 258):
                line = handle.readline()
                if line == "":
                    return metadata, "unterminated_frontmatter"
                if line.strip() == "---":
                    return metadata, None
                match = SCALAR_PATTERN.match(line.rstrip("\r\n"))
                if not match:
                    continue
                key, value = match.groups()
                if key in FRONTMATTER_KEYS:
                    if key in metadata:
                        return metadata, f"duplicate_identity_key:{key}"
                    metadata[key] = parse_yaml_scalar(value)
    except OSError as exc:
        return metadata, f"read_error:{exc.__class__.__name__}"
    return metadata, "frontmatter_too_long"


def stable_archive_key(source_id: str) -> str:
    digest = hashlib.sha256(source_id.encode("utf-8")).hexdigest()[:16]
    return f"codex-{digest}"


def stable_chatgpt_archive_key(source_id: str) -> str:
    digest = hashlib.sha256(source_id.encode("utf-8")).hexdigest()[:16]
    return f"chatgpt-{digest}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def reject_duplicate_json_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key: {key}")
        value[key] = item
    return value


def canonical_codex_output_path(
    raw: object, *, label: str
) -> PurePosixPath | None:
    """Return a canonical managed Codex Markdown path for one layer."""
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        return None
    if "\\" in raw or "\x00" in raw:
        return None
    raw_parts = raw.split("/")
    if any(part in {"", ".", ".."} for part in raw_parts):
        return None
    pure = PurePosixPath(raw)
    expected_root = "未整理对话" if label == "pending" else "30_Codex会话"
    if (
        pure.is_absolute()
        or len(pure.parts) < 3
        or pure.parts[0] != expected_root
        or pure.parts[1] not in {"主任务", "子代理"}
        or pure.suffix.lower() != ".md"
        or pure.as_posix() != raw
    ):
        return None
    return pure


def duplicate_count(values: dict[str, int], value: str, line_number: int) -> int:
    previous = values.get(value)
    if previous is None:
        values[value] = line_number
        return 0
    return 1


def audit_manifest(
    archive: Path,
    label: str,
    relative_path: Path,
    report: AuditReport,
) -> tuple[dict[str, Any], dict[str, dict[str, str]], dict[str, set[str]]]:
    """Audit one JSONL manifest and its materialized Markdown outputs."""
    manifest_path = archive / relative_path
    summary: dict[str, Any] = {
        "path": relative_path.as_posix(),
        "entries": 0,
        "invalid_json_lines": 0,
        "legacy_entries_without_archive_key": 0,
        "legacy_entries_without_output_sha256": 0,
        "legacy_entries_with_invalid_output_sha256": 0,
        "unverified_v1_entries": 0,
        "source_errors": 0,
        "source_hash_issues": 0,
        "missing_outputs": 0,
        "unsafe_output_paths": 0,
        "symlink_outputs": 0,
        "unregistered_outputs": 0,
        "hash_checked": 0,
        "hash_mismatches": 0,
        "hash_read_errors": 0,
        "frontmatter_checked": 0,
        "frontmatter_issues": 0,
        "duplicates": {"source_id": 0, "archive_key": 0, "output_path": 0},
    }
    record_outputs: dict[str, dict[str, str]] = {}
    value_sets: dict[str, set[str]] = {
        "source_id": set(),
        "archive_key": set(),
        "output_path": set(),
    }
    seen: dict[str, dict[str, int]] = {
        "source_id": {},
        "archive_key": {},
        "output_path": {},
    }

    if (
        path_has_symlink_component(manifest_path, archive)
        or not manifest_path.is_file()
        or not path_within(manifest_path, archive)
    ):
        report.issue(
            "error",
            "manifest_missing",
            relative_path.as_posix(),
            "清单文件不存在、不是普通文件或是符号链接。",
        )
        return summary, record_outputs, value_sets

    try:
        handle = io.StringIO(
            manifest_path.read_text(encoding="utf-8", errors="strict")
        )
    except (OSError, UnicodeError) as exc:
        report.issue(
            "error",
            "manifest_unreadable",
            relative_path.as_posix(),
            f"清单无法读取：{exc.__class__.__name__}。",
        )
        return summary, record_outputs, value_sets

    with handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            location = f"{relative_path.as_posix()}:{line_number}"
            try:
                record = json.loads(
                    line, object_pairs_hook=reject_duplicate_json_keys
                )
            except (json.JSONDecodeError, ValueError, UnicodeError) as exc:
                summary["invalid_json_lines"] += 1
                report.issue(
                    "error",
                    "manifest_invalid_json",
                    location,
                    f"JSON 无效或含重复键（{exc.__class__.__name__}）。",
                )
                continue
            if not isinstance(record, dict):
                summary["invalid_json_lines"] += 1
                report.issue(
                    "error",
                    "manifest_record_not_object",
                    location,
                    "清单记录不是 JSON 对象。",
                )
                continue

            summary["entries"] += 1
            source_id = record.get("source_id")
            output_path = record.get("output_path")
            archive_key = record.get("archive_key")
            raw_output_sha256 = record.get("output_sha256")
            import_version = record.get("import_version")
            strict_identity = label == "pending" or (
                isinstance(import_version, int)
                and not isinstance(import_version, bool)
                and import_version >= 2
            )
            if label == "formal" and not strict_identity:
                summary["unverified_v1_entries"] += 1
                report.issue(
                    "warning",
                    "formal_v1_unverified",
                    location,
                    "旧版 v1 条目仅作显式兼容，不能视为 fully verified evidence。",
                )

            if record.get("source") != "codex_session":
                summary["source_errors"] += 1
                report.issue(
                    "error",
                    "manifest_source_invalid",
                    location,
                    "source 必须是 codex_session。",
                )

            if (
                not isinstance(source_id, str)
                or not source_id
                or source_id != source_id.strip()
            ):
                report.issue(
                    "error",
                    "manifest_source_id_missing",
                    location,
                    "source_id 缺失或不是字符串。",
                )
                source_id = ""
            else:
                value_sets["source_id"].add(source_id)
                if duplicate_count(seen["source_id"], source_id, line_number):
                    summary["duplicates"]["source_id"] += 1
                    report.issue(
                        "error",
                        "manifest_duplicate_source_id",
                        location,
                        "source_id 在同一清单中重复。",
                    )

            raw_source_sha256 = record.get("source_sha256")
            source_sha256 = ""
            if strict_identity:
                if (
                    not isinstance(raw_source_sha256, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", raw_source_sha256)
                ):
                    summary["source_hash_issues"] += 1
                    report.issue(
                        "error",
                        "manifest_source_sha256_invalid",
                        location,
                        "v2/pending 的 source_sha256 必须是小写 64 位 SHA-256。",
                    )
                else:
                    source_sha256 = raw_source_sha256
            elif isinstance(raw_source_sha256, str) and re.fullmatch(
                r"[0-9a-f]{64}", raw_source_sha256
            ):
                source_sha256 = raw_source_sha256

            output_sha256 = ""
            if not isinstance(raw_output_sha256, str) or not raw_output_sha256:
                if strict_identity:
                    report.issue(
                        "error",
                        "manifest_output_sha256_missing",
                        location,
                        "output_sha256 缺失或不是字符串。",
                    )
                else:
                    summary["legacy_entries_without_output_sha256"] += 1
            elif not re.fullmatch(r"[0-9a-f]{64}", raw_output_sha256):
                if strict_identity:
                    report.issue(
                        "error",
                        "manifest_output_sha256_invalid",
                        location,
                        "output_sha256 不是 64 位十六进制 SHA-256。",
                    )
                else:
                    summary["legacy_entries_with_invalid_output_sha256"] += 1
            else:
                output_sha256 = raw_output_sha256
            if not isinstance(archive_key, str) or not archive_key:
                if strict_identity:
                    report.issue(
                        "error",
                        "manifest_archive_key_missing",
                        location,
                        "archive_key 缺失或不是字符串。",
                    )
                else:
                    summary["legacy_entries_without_archive_key"] += 1
                archive_key = ""
            else:
                value_sets["archive_key"].add(archive_key)
                if duplicate_count(seen["archive_key"], archive_key, line_number):
                    summary["duplicates"]["archive_key"] += 1
                    report.issue(
                        "error",
                        "manifest_duplicate_archive_key",
                        location,
                        "archive_key 在同一清单中重复。",
                    )
                if source_id and archive_key != stable_archive_key(source_id):
                    report.issue(
                        "error",
                        "manifest_archive_key_not_stable",
                        location,
                        "archive_key 与 source_id 的稳定哈希规则不一致。",
                    )

            output_pure = canonical_codex_output_path(output_path, label=label)
            if output_pure is None:
                summary["unsafe_output_paths"] += 1
                report.issue(
                    "error",
                    "manifest_unsafe_output_path",
                    location,
                    "output_path 必须是对应层、使用 / 的 canonical 相对 Markdown 路径。",
                )
                continue
            normalized_output = output_pure.as_posix()
            value_sets["output_path"].add(normalized_output)
            if duplicate_count(
                seen["output_path"], normalized_output.casefold(), line_number
            ):
                summary["duplicates"]["output_path"] += 1
                report.issue(
                    "error",
                    "manifest_duplicate_output_path",
                    location,
                    "output_path 在同一清单中重复。",
                )

            output_file = archive.joinpath(*output_pure.parts)
            layer_root = archive.joinpath(*output_pure.parts[:2])
            if (
                not path_within(output_file, layer_root)
                or path_has_symlink_component(output_file, archive)
            ):
                summary["unsafe_output_paths"] += 1
                summary["symlink_outputs"] += 1
                report.issue(
                    "error",
                    "manifest_output_symlink_or_escape",
                    location,
                    "output_path 不能经过符号链接或解析到对应会话层之外。",
                )
                continue
            if not output_file.is_file():
                summary["missing_outputs"] += 1
                report.issue(
                    "error",
                    "manifest_output_missing",
                    location,
                    "清单指向的输出文件不存在。",
                )
                continue
            if output_sha256:
                try:
                    actual_output_sha256 = sha256_file(output_file)
                except OSError as exc:
                    summary["hash_read_errors"] += 1
                    report.issue(
                        "error",
                        "manifest_output_hash_unreadable",
                        location,
                        f"输出文件无法计算 SHA-256：{exc.__class__.__name__}。",
                    )
                else:
                    summary["hash_checked"] += 1
                    if actual_output_sha256 != output_sha256:
                        summary["hash_mismatches"] += 1
                        report.issue(
                            "error",
                            "manifest_output_hash_mismatch",
                            location,
                            "输出文件 SHA-256 与清单中的 output_sha256 不一致。",
                        )
            summary["frontmatter_checked"] += 1
            metadata, frontmatter_error = read_identity_frontmatter(output_file)
            if frontmatter_error:
                summary["frontmatter_issues"] += 1
                report.issue(
                    "error",
                    "frontmatter_unreadable",
                    location,
                    f"无法解析文件头：{frontmatter_error}。",
                )
                continue

            expected: dict[str, str] = {"source_id": source_id}
            required_fields = ["source_id"]
            if strict_identity:
                expected["source"] = "codex"
                expected["conversation_id"] = source_id
                expected["archive_key"] = stable_archive_key(source_id)
                required_fields.extend(
                    ("source", "conversation_id", "archive_key")
                )
            else:
                # Legacy v1 is explicitly unverified. Any backfilled identity
                # field must still be internally consistent.
                if "source" in metadata:
                    expected["source"] = "codex"
                    required_fields.append("source")
                if "conversation_id" in metadata:
                    expected["conversation_id"] = source_id
                    required_fields.append("conversation_id")
                if "archive_key" in metadata and archive_key:
                    expected["archive_key"] = stable_archive_key(source_id)
                    required_fields.append("archive_key")

            for field in required_fields:
                actual = metadata.get(field)
                if actual is None or actual == "":
                    summary["frontmatter_issues"] += 1
                    report.issue(
                        "error",
                        f"frontmatter_{field}_missing",
                        location,
                        f"文件头缺少 {field}。",
                    )
                elif actual != expected.get(field, ""):
                    summary["frontmatter_issues"] += 1
                    report.issue(
                        "error",
                        f"frontmatter_{field}_mismatch",
                        location,
                        f"文件头中的 {field} 与清单不一致。",
                    )

            if source_id and source_id not in record_outputs:
                record_outputs[source_id] = {
                    "output_path": normalized_output,
                    "archive_key": stable_archive_key(source_id),
                    "source_sha256": source_sha256,
                    "output_sha256": output_sha256,
                    "verification": "verified" if strict_identity else "unverified_v1",
                }

    registered_outputs = set(value_sets["output_path"])
    actual_outputs: set[str] = set()
    expected_root = archive / (
        "未整理对话" if label == "pending" else "30_Codex会话"
    )
    if expected_root.is_symlink():
        summary["symlink_outputs"] += 1
        report.issue(
            "error",
            "manifest_layer_root_symlink",
            expected_root.relative_to(archive).as_posix(),
            "托管会话层根目录不能是符号链接。",
        )
    for kind in ("主任务", "子代理"):
        root = expected_root / kind
        if root.is_symlink():
            summary["symlink_outputs"] += 1
            report.issue(
                "error",
                "manifest_layer_root_symlink",
                f"{expected_root.relative_to(archive).as_posix()}/{kind}",
                "托管会话层目录不能是符号链接。",
            )
            continue
        if not root.is_dir():
            continue
        try:
            candidates = root.rglob("*")
            for candidate in candidates:
                if candidate.is_symlink():
                    summary["symlink_outputs"] += 1
                    report.issue(
                        "error",
                        "manifest_layer_contains_symlink",
                        f"{expected_root.relative_to(archive).as_posix()}/{kind}",
                        "托管会话层包含符号链接。",
                    )
                    continue
                if candidate.is_file() and candidate.suffix.lower() == ".md":
                    if path_within(candidate, root):
                        actual_outputs.add(candidate.relative_to(archive).as_posix())
        except OSError as exc:
            report.issue(
                "error",
                "manifest_layer_unreadable",
                f"{expected_root.relative_to(archive).as_posix()}/{kind}",
                f"托管会话层无法枚举：{exc.__class__.__name__}。",
            )
    unregistered = actual_outputs - registered_outputs
    summary["unregistered_outputs"] = len(unregistered)
    if unregistered:
        report.issue(
            "error",
            "manifest_layer_unregistered_outputs",
            expected_root.relative_to(archive).as_posix(),
            f"托管会话层有 {len(unregistered)} 个 Markdown 文件未在清单登记。",
        )

    return summary, record_outputs, value_sets


def path_has_symlink_component(candidate: Path, root: Path) -> bool:
    """Return True when candidate or a descendant component under root is a link."""
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        return True
    current = root
    for part in relative.parts:
        current = current / part
        try:
            if current.is_symlink():
                return True
        except OSError:
            return True
    return False


def audit_chatgpt_export(archive: Path, report: AuditReport) -> dict[str, Any]:
    """Audit the optional, importer-owned ChatGPT official-export layer."""
    manifest_path = archive / CHATGPT_MANIFEST
    layer_path = archive / CHATGPT_LAYER
    manifest_present = manifest_path.exists() or manifest_path.is_symlink()
    layer_present = layer_path.exists() or layer_path.is_symlink()
    summary: dict[str, Any] = {
        "path": CHATGPT_MANIFEST.as_posix(),
        "layer": CHATGPT_LAYER.as_posix(),
        "manifest_present": manifest_present,
        "layer_present": layer_present,
        "entries": 0,
        "invalid_json_lines": 0,
        "source_errors": 0,
        "missing_outputs": 0,
        "symlink_outputs": 0,
        "unsafe_output_paths": 0,
        "unregistered_outputs": 0,
        "hash_checked": 0,
        "hash_mismatches": 0,
        "hash_read_errors": 0,
        "frontmatter_checked": 0,
        "frontmatter_issues": 0,
        "duplicates": {"source_id": 0, "archive_key": 0, "output_path": 0},
    }

    if not manifest_present and not layer_present:
        return summary
    if manifest_present != layer_present:
        missing_location = (
            CHATGPT_LAYER.as_posix()
            if manifest_present
            else CHATGPT_MANIFEST.as_posix()
        )
        report.issue(
            "error",
            "chatgpt_manifest_layer_inconsistent",
            missing_location,
            "ChatGPT 官方导出清单与会话层必须同时存在或同时不存在。",
        )
        return summary

    if (
        path_has_symlink_component(manifest_path, archive)
        or not manifest_path.is_file()
    ):
        report.issue(
            "error",
            "chatgpt_manifest_not_regular_file",
            CHATGPT_MANIFEST.as_posix(),
            "ChatGPT 清单必须是归档内的普通文件，不能是符号链接。",
        )
        return summary
    if (
        layer_path.is_symlink()
        or not layer_path.is_dir()
        or not path_within(layer_path, archive)
    ):
        report.issue(
            "error",
            "chatgpt_layer_not_regular_directory",
            CHATGPT_LAYER.as_posix(),
            "ChatGPT 会话层必须是归档内的普通目录，不能是符号链接。",
        )
        return summary

    seen: dict[str, dict[str, int]] = {
        "source_id": {},
        "archive_key": {},
        "output_path": {},
    }
    registered_outputs: set[str] = set()
    try:
        handle = io.StringIO(
            manifest_path.read_text(encoding="utf-8", errors="strict")
        )
    except (OSError, UnicodeError) as exc:
        report.issue(
            "error",
            "chatgpt_manifest_unreadable",
            CHATGPT_MANIFEST.as_posix(),
            f"ChatGPT 清单无法读取：{exc.__class__.__name__}。",
        )
        return summary

    with handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            location = f"{CHATGPT_MANIFEST.as_posix()}:{line_number}"
            try:
                record = json.loads(
                    line, object_pairs_hook=reject_duplicate_json_keys
                )
            except (json.JSONDecodeError, ValueError, UnicodeError) as exc:
                summary["invalid_json_lines"] += 1
                report.issue(
                    "error",
                    "chatgpt_manifest_invalid_json",
                    location,
                    f"JSON 无效或含重复键（{exc.__class__.__name__}）。",
                )
                continue
            if not isinstance(record, dict):
                summary["invalid_json_lines"] += 1
                report.issue(
                    "error",
                    "chatgpt_manifest_record_not_object",
                    location,
                    "ChatGPT 清单记录不是 JSON 对象。",
                )
                continue

            summary["entries"] += 1
            if record.get("source") != "chatgpt_official_export":
                summary["source_errors"] += 1
                report.issue(
                    "error",
                    "chatgpt_manifest_source_invalid",
                    location,
                    "source 必须标识为 ChatGPT 官方导出。",
                )

            identities: dict[str, str] = {}
            for field in ("source_id", "archive_key"):
                raw_value = record.get(field)
                if not isinstance(raw_value, str) or not raw_value.strip():
                    report.issue(
                        "error",
                        f"chatgpt_manifest_{field}_missing",
                        location,
                        f"{field} 缺失或不是字符串。",
                    )
                    continue
                value = raw_value.strip()
                identities[field] = value
                if duplicate_count(seen[field], value, line_number):
                    summary["duplicates"][field] += 1
                    report.issue(
                        "error",
                        f"chatgpt_manifest_duplicate_{field}",
                        location,
                        f"{field} 在 ChatGPT 清单中重复。",
                    )

            source_id = identities.get("source_id", "")
            archive_key = identities.get("archive_key", "")
            if (
                source_id
                and archive_key
                and archive_key != stable_chatgpt_archive_key(source_id)
            ):
                report.issue(
                    "error",
                    "chatgpt_manifest_archive_key_not_stable",
                    location,
                    "archive_key 与 source_id 的 ChatGPT 稳定哈希规则不一致。",
                )

            raw_output = record.get("output_path")
            if (
                not isinstance(raw_output, str)
                or not raw_output
                or raw_output != raw_output.strip()
            ):
                report.issue(
                    "error",
                    "chatgpt_manifest_output_path_missing",
                    location,
                    "output_path 缺失或不是字符串。",
                )
                continue
            output_value = raw_output
            output_pure = PurePosixPath(output_value)
            normalized_output = output_pure.as_posix()
            if duplicate_count(
                seen["output_path"], normalized_output, line_number
            ):
                summary["duplicates"]["output_path"] += 1
                report.issue(
                    "error",
                    "chatgpt_manifest_duplicate_output_path",
                    location,
                    "output_path 在 ChatGPT 清单中重复。",
                )

            if (
                "\\" in output_value
                or "\x00" in output_value
                or output_pure.is_absolute()
                or ".." in output_pure.parts
                or any(part in {"", ".", ".."} for part in output_value.split("/"))
                or not output_pure.parts
                or output_pure.parts[0] != CHATGPT_LAYER.as_posix()
                or normalized_output != output_value
            ):
                summary["unsafe_output_paths"] += 1
                report.issue(
                    "error",
                    "chatgpt_manifest_output_outside_layer",
                    location,
                    "output_path 必须是 35_ChatGPT云端会话 内的安全相对路径。",
                )
                continue
            if output_pure.suffix.lower() != ".md":
                summary["unsafe_output_paths"] += 1
                report.issue(
                    "error",
                    "chatgpt_manifest_output_not_markdown",
                    location,
                    "ChatGPT 会话输出必须是 Markdown 文件。",
                )
                continue

            output_file = archive.joinpath(*output_pure.parts)
            registered_outputs.add(normalized_output)
            if (
                not path_within(output_file, layer_path)
                or path_has_symlink_component(output_file, archive)
            ):
                summary["symlink_outputs"] += 1
                report.issue(
                    "error",
                    "chatgpt_manifest_output_symlink_or_escape",
                    location,
                    "ChatGPT 输出不能通过符号链接或解析到会话层之外。",
                )
                continue
            if not output_file.is_file():
                summary["missing_outputs"] += 1
                report.issue(
                    "error",
                    "chatgpt_manifest_output_missing",
                    location,
                    "ChatGPT 清单指向的输出文件不存在。",
                )
                continue

            raw_sha256 = record.get("output_sha256")
            expected_sha256 = ""
            if not isinstance(raw_sha256, str) or not raw_sha256.strip():
                report.issue(
                    "error",
                    "chatgpt_manifest_output_sha256_missing",
                    location,
                    "output_sha256 缺失或不是字符串。",
                )
            elif not SHA256_PATTERN.fullmatch(raw_sha256.strip()):
                report.issue(
                    "error",
                    "chatgpt_manifest_output_sha256_invalid",
                    location,
                    "output_sha256 不是 64 位十六进制 SHA-256。",
                )
            else:
                expected_sha256 = raw_sha256.strip().lower()
            if expected_sha256:
                try:
                    actual_sha256 = sha256_file(output_file)
                except OSError as exc:
                    summary["hash_read_errors"] += 1
                    report.issue(
                        "error",
                        "chatgpt_manifest_output_hash_unreadable",
                        location,
                        f"输出文件无法计算 SHA-256：{exc.__class__.__name__}。",
                    )
                else:
                    summary["hash_checked"] += 1
                    if actual_sha256 != expected_sha256:
                        summary["hash_mismatches"] += 1
                        report.issue(
                            "error",
                            "chatgpt_manifest_output_hash_mismatch",
                            location,
                            "输出文件 SHA-256 与 ChatGPT 清单不一致。",
                        )

            summary["frontmatter_checked"] += 1
            metadata, frontmatter_error = read_identity_frontmatter(output_file)
            if frontmatter_error:
                summary["frontmatter_issues"] += 1
                report.issue(
                    "error",
                    "chatgpt_frontmatter_unreadable",
                    location,
                    f"无法解析文件头：{frontmatter_error}。",
                )
                continue
            expected_frontmatter = {
                "source": "chatgpt_official_export",
                "source_id": source_id,
                "conversation_id": source_id,
                "archive_key": archive_key,
            }
            for field, expected in expected_frontmatter.items():
                actual = metadata.get(field)
                if actual is None or actual == "":
                    summary["frontmatter_issues"] += 1
                    report.issue(
                        "error",
                        f"chatgpt_frontmatter_{field}_missing",
                        location,
                        f"文件头缺少 {field}。",
                    )
                elif actual != expected:
                    summary["frontmatter_issues"] += 1
                    report.issue(
                        "error",
                        f"chatgpt_frontmatter_{field}_mismatch",
                        location,
                        f"文件头中的 {field} 与清单不一致。",
                    )

    actual_outputs: set[str] = set()
    try:
        candidates = sorted(layer_path.rglob("*.md"), key=lambda item: item.as_posix())
    except OSError as exc:
        report.issue(
            "error",
            "chatgpt_layer_unreadable",
            CHATGPT_LAYER.as_posix(),
            f"ChatGPT 会话层无法枚举：{exc.__class__.__name__}。",
        )
        return summary
    for candidate in candidates:
        if path_has_symlink_component(candidate, archive):
            report.issue(
                "error",
                "chatgpt_layer_contains_symlink",
                CHATGPT_LAYER.as_posix(),
                "ChatGPT 会话层包含不允许的 Markdown 符号链接。",
            )
            continue
        if candidate.is_file() and path_within(candidate, layer_path):
            actual_outputs.add(candidate.relative_to(archive).as_posix())
    unregistered = actual_outputs - registered_outputs
    summary["unregistered_outputs"] = len(unregistered)
    if unregistered:
        report.issue(
            "error",
            "chatgpt_layer_unregistered_outputs",
            CHATGPT_LAYER.as_posix(),
            f"ChatGPT 会话层有 {len(unregistered)} 个 Markdown 文件未在清单中登记。",
        )
    return summary


def audit_cross_manifest(
    formal_values: dict[str, set[str]],
    pending_values: dict[str, set[str]],
    report: AuditReport,
) -> None:
    # A source_id may legitimately exist once in the immutable formal archive
    # and once in the continuation inbox.  Report the overlap count, but enforce
    # uniqueness independently inside each manifest.
    report.data["cross_manifest"] = {
        field: len(formal_values[field] & pending_values[field])
        for field in ("source_id", "archive_key", "output_path")
    }


def audit_pending_state(
    archive: Path,
    pending_records: dict[str, dict[str, str]],
    report: AuditReport,
) -> None:
    state_path = archive / PENDING_STATE
    summary: dict[str, Any] = {
        "path": PENDING_STATE.as_posix(),
        "threads": 0,
        "baseline_only": 0,
        "materialized": 0,
        "inconsistent": 0,
        "key_mismatches": 0,
        "path_mismatches": 0,
        "hash_mismatches": 0,
    }
    if (
        path_has_symlink_component(state_path, archive)
        or not state_path.is_file()
        or not path_within(state_path, archive)
    ):
        report.issue(
            "error",
            "pending_state_missing",
            PENDING_STATE.as_posix(),
            "未整理对话同步状态文件不存在。",
        )
        report.data["pending_state"] = summary
        return
    try:
        state = json.loads(
            state_path.read_text(encoding="utf-8", errors="strict"),
            object_pairs_hook=reject_duplicate_json_keys,
        )
    except (OSError, json.JSONDecodeError, ValueError, UnicodeError) as exc:
        report.issue(
            "error",
            "pending_state_unreadable",
            PENDING_STATE.as_posix(),
            f"未整理对话同步状态无法解析：{exc.__class__.__name__}。",
        )
        report.data["pending_state"] = summary
        return
    threads = state.get("threads") if isinstance(state, dict) else None
    if not isinstance(threads, dict):
        report.issue(
            "error",
            "pending_state_threads_invalid",
            PENDING_STATE.as_posix(),
            "同步状态中的 threads 不是对象。",
        )
        report.data["pending_state"] = summary
        return

    sync_version = state.get("sync_version")
    if threads and (
        not isinstance(sync_version, int)
        or isinstance(sync_version, bool)
        or sync_version < 2
    ):
        summary["inconsistent"] += 1
        report.issue(
            "error",
            "pending_state_version_invalid",
            PENDING_STATE.as_posix(),
            "存在同步记录时 sync_version 必须是 2 或更高版本。",
        )

    materialized_ids: set[str] = set()
    summary["threads"] = len(threads)
    for thread_id, value in threads.items():
        if (
            not isinstance(thread_id, str)
            or not thread_id
            or thread_id != thread_id.strip()
            or not isinstance(value, dict)
        ):
            summary["inconsistent"] += 1
            report.issue(
                "error",
                "pending_state_record_invalid",
                PENDING_STATE.as_posix(),
                "同步状态包含非对象的线程记录。",
            )
            continue
        expected_key = stable_archive_key(thread_id)
        if value.get("archive_key") != expected_key:
            summary["inconsistent"] += 1
            summary["key_mismatches"] += 1
            report.issue(
                "error",
                "pending_state_archive_key_mismatch",
                PENDING_STATE.as_posix(),
                "同步状态 archive_key 与线程 ID 的稳定哈希不一致。",
            )
        baseline = value.get("baseline_only")
        output = value.get("output_path")
        has_output = isinstance(output, str) and bool(output)
        if baseline is True and not has_output:
            summary["baseline_only"] += 1
            if thread_id in pending_records:
                summary["inconsistent"] += 1
                report.issue(
                    "error",
                    "pending_state_baseline_has_manifest_record",
                    PENDING_STATE.as_posix(),
                    "baseline_only 状态不应同时拥有已落盘清单记录。",
                )
            continue
        if baseline is not True and has_output:
            summary["materialized"] += 1
            materialized_ids.add(thread_id)
            output_pure = canonical_codex_output_path(output, label="pending")
            if output_pure is None:
                summary["inconsistent"] += 1
                summary["path_mismatches"] += 1
                report.issue(
                    "error",
                    "pending_state_output_unsafe",
                    PENDING_STATE.as_posix(),
                    "已落盘状态 output_path 不是 canonical 未整理对话路径。",
                )
                continue
            expected_record = pending_records.get(thread_id)
            if expected_record is None:
                summary["inconsistent"] += 1
                report.issue(
                    "error",
                    "pending_state_missing_manifest_record",
                    PENDING_STATE.as_posix(),
                    "已落盘状态在未整理清单中没有对应记录。",
                )
            elif output != expected_record.get("output_path"):
                summary["inconsistent"] += 1
                summary["path_mismatches"] += 1
                report.issue(
                    "error",
                    "pending_state_output_mismatch",
                    PENDING_STATE.as_posix(),
                    "已落盘状态的 output_path 与未整理清单不一致。",
                )
            state_source_hash = value.get("source_sha256")
            manifest_source_hash = (
                expected_record.get("source_sha256")
                if expected_record is not None
                else ""
            )
            if (
                not isinstance(state_source_hash, str)
                or not re.fullmatch(r"[0-9a-f]{64}", state_source_hash)
                or state_source_hash != manifest_source_hash
            ):
                summary["inconsistent"] += 1
                summary["hash_mismatches"] += 1
                report.issue(
                    "error",
                    "pending_state_source_hash_mismatch",
                    PENDING_STATE.as_posix(),
                    "同步状态 source_sha256 缺失、无效或与清单不一致。",
                )
            state_output_hash = value.get("output_sha256")
            if state_output_hash is not None and (
                not isinstance(state_output_hash, str)
                or not re.fullmatch(r"[0-9a-f]{64}", state_output_hash)
                or expected_record is None
                or state_output_hash != expected_record.get("output_sha256")
            ):
                summary["inconsistent"] += 1
                summary["hash_mismatches"] += 1
                report.issue(
                    "error",
                    "pending_state_output_hash_mismatch",
                    PENDING_STATE.as_posix(),
                    "状态中的可选 output_sha256 与清单不一致。",
                )
            continue
        summary["inconsistent"] += 1
        report.issue(
            "error",
            "pending_state_record_inconsistent",
            PENDING_STATE.as_posix(),
            "同步状态记录既不是 baseline_only，也不是有效落盘记录。",
        )

    missing_state = set(pending_records) - materialized_ids
    if missing_state:
        summary["inconsistent"] += len(missing_state)
        report.issue(
            "error",
            "pending_manifest_missing_state_records",
            PENDING_STATE.as_posix(),
            f"未整理清单有 {len(missing_state)} 条记录未在同步状态中标记为已落盘。",
        )
    report.data["pending_state"] = summary


def inventory_files(root: Path) -> tuple[dict[str, int], list[str]]:
    files: dict[str, int] = {}
    errors: list[str] = []
    try:
        candidates: Iterable[Path] = root.rglob("*")
        for path in candidates:
            try:
                if path.is_file():
                    files[path.relative_to(root).as_posix()] = path.stat().st_mtime_ns
            except OSError:
                errors.append(path.relative_to(root).as_posix())
    except OSError:
        errors.append(".")
    return files, errors


def format_mtime(mtime_ns: int | None) -> str | None:
    if not mtime_ns:
        return None
    return datetime.fromtimestamp(mtime_ns / 1_000_000_000).astimezone().isoformat(
        timespec="seconds"
    )


def audit_memory_snapshot(
    archive: Path, live_memory: Path, report: AuditReport
) -> None:
    snapshot = archive / SNAPSHOT_MEMORY
    summary: dict[str, Any] = {
        "snapshot_path": SNAPSHOT_MEMORY.as_posix(),
        "live_files": 0,
        "snapshot_files": 0,
        "common_files": 0,
        "live_only_files": 0,
        "snapshot_only_files": 0,
        "live_newer_common_files": 0,
        "snapshot_newer_common_files": 0,
        "live_latest_mtime": None,
        "snapshot_latest_mtime": None,
        "stale": None,
        "stale_reasons": [],
    }
    missing = False
    if not live_memory.is_dir():
        missing = True
        report.issue(
            "error",
            "live_memory_missing",
            report.data["live_memory"],
            "Codex 实时记忆目录不存在或不是目录。",
        )
    if not snapshot.is_dir():
        missing = True
        report.issue(
            "error",
            "memory_snapshot_missing",
            SNAPSHOT_MEMORY.as_posix(),
            "Obsidian 中的 Codex 记忆快照目录不存在。",
        )
    if missing:
        report.data["memory_snapshot"] = summary
        return

    live_files, live_errors = inventory_files(live_memory)
    snapshot_files, snapshot_errors = inventory_files(snapshot)
    if live_errors:
        report.issue(
            "warning",
            "live_memory_stat_errors",
            report.data["live_memory"],
            f"有 {len(live_errors)} 个实时记忆路径无法取得元数据。",
        )
    if snapshot_errors:
        report.issue(
            "warning",
            "memory_snapshot_stat_errors",
            SNAPSHOT_MEMORY.as_posix(),
            f"有 {len(snapshot_errors)} 个快照路径无法取得元数据。",
        )

    live_names = set(live_files)
    snapshot_names = set(snapshot_files)
    common = live_names & snapshot_names
    live_only = live_names - snapshot_names
    snapshot_only = snapshot_names - live_names
    live_newer = {
        name for name in common if live_files[name] > snapshot_files[name]
    }
    snapshot_newer = {
        name for name in common if snapshot_files[name] > live_files[name]
    }
    live_latest_ns = max(live_files.values(), default=0)
    snapshot_latest_ns = max(snapshot_files.values(), default=0)

    summary.update(
        {
            "live_files": len(live_files),
            "snapshot_files": len(snapshot_files),
            "common_files": len(common),
            "live_only_files": len(live_only),
            "snapshot_only_files": len(snapshot_only),
            "live_newer_common_files": len(live_newer),
            "snapshot_newer_common_files": len(snapshot_newer),
            "live_latest_mtime": format_mtime(live_latest_ns),
            "snapshot_latest_mtime": format_mtime(snapshot_latest_ns),
        }
    )
    reasons: list[str] = []
    if len(live_files) != len(snapshot_files):
        reasons.append("file_count_differs")
    if live_only:
        reasons.append("live_files_missing_from_snapshot")
    if live_newer:
        reasons.append("live_common_files_are_newer")
    if live_latest_ns > snapshot_latest_ns:
        reasons.append("live_latest_mtime_is_newer")
    summary["stale_reasons"] = reasons
    summary["stale"] = bool(reasons)
    if reasons:
        report.issue(
            "warning",
            "memory_snapshot_stale",
            SNAPSHOT_MEMORY.as_posix(),
            (
                "Codex 记忆快照可能陈旧："
                f"实时 {len(live_files)} 个文件，快照 {len(snapshot_files)} 个，"
                f"实时目录独有 {len(live_only)} 个，"
                f"同名且实时较新 {len(live_newer)} 个。"
            ),
        )
    report.data["memory_snapshot"] = summary


def scan_line_categories(line: str) -> list[str]:
    return [
        category
        for category, pattern in SENSITIVE_PATTERNS
        if pattern.search(line) is not None
    ]


def scan_markdown_body(
    path: Path, archive: Path
) -> tuple[list[dict[str, Any]], str | None]:
    """Return redacted findings; never return source lines or matched values."""
    findings: list[dict[str, Any]] = []
    relative = path.relative_to(archive).as_posix()
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            first = handle.readline()
            for category in scan_line_categories(first):
                findings.append(
                    {"category": category, "file": relative, "line": 1}
                )
            for line_number, line in enumerate(handle, 2):
                for category in scan_line_categories(line):
                    findings.append(
                        {
                            "category": category,
                            "file": relative,
                            "line": line_number,
                        }
                    )
    except OSError as exc:
        return findings, exc.__class__.__name__
    return findings, None


def audit_sensitive_scan(archive: Path, report: AuditReport) -> None:
    result: dict[str, Any] = {
        "enabled": True,
        "files_scanned": 0,
        "findings": [],
        "finding_count": 0,
        "category_counts": {},
        "scan_errors": 0,
        "disclosure_policy": "category_relative_file_line_only",
    }
    if not archive.is_dir():
        report.data["sensitive_scan"] = result
        return
    try:
        paths = sorted(archive.rglob("*.md"), key=lambda item: item.as_posix())
    except OSError as exc:
        report.issue(
            "warning",
            "sensitive_scan_walk_failed",
            report.data["archive"],
            f"Markdown 扫描无法枚举文件：{exc.__class__.__name__}。",
        )
        report.data["sensitive_scan"] = result
        return

    category_counts: dict[str, int] = {}
    for path in paths:
        if not path.is_file():
            continue
        if not path_within(path, archive):
            result["scan_errors"] += 1
            report.issue(
                "warning",
                "sensitive_scan_path_outside_archive",
                path.relative_to(archive).as_posix(),
                "跳过解析到归档根目录外的 Markdown 路径。",
            )
            continue
        result["files_scanned"] += 1
        findings, error = scan_markdown_body(path, archive)
        if error:
            result["scan_errors"] += 1
            report.issue(
                "warning",
                "sensitive_scan_file_unreadable",
                path.relative_to(archive).as_posix(),
                f"Markdown 文件无法扫描：{error}。",
            )
        for finding in findings:
            result["findings"].append(finding)
            category = finding["category"]
            category_counts[category] = category_counts.get(category, 0) + 1
    result["finding_count"] = len(result["findings"])
    result["category_counts"] = category_counts
    if result["findings"]:
        report.issue(
            "warning",
            "sensitive_patterns_found",
            ".",
            (
                f"Markdown 文本发现 {len(result['findings'])} 个待人工复核的"
                "敏感特征；报告未包含匹配值。"
            ),
        )
    report.data["sensitive_scan"] = result


def print_human(data: dict[str, Any]) -> None:
    summary = data["summary"]
    print("Obsidian Codex 归档只读审计")
    print(
        f"结论：{'PASS' if summary['ok'] else 'FAIL'} "
        f"(errors={summary['errors']}, warnings={summary['warnings']})"
    )
    structure = data["structure"]
    print(
        "结构："
        f"{structure.get('required_directories', 0)} 个必需目录，"
        f"{structure.get('required_homepages', 0)} 个必需首页，"
        f"状态={'正常' if structure.get('ok') else '异常'}"
    )
    for label, display in (("formal", "正式清单"), ("pending", "未整理清单")):
        manifest = data["manifests"].get(label, {})
        duplicates = manifest.get("duplicates", {})
        print(
            f"{display}：{manifest.get('entries', 0)} 条，"
            f"缺失输出 {manifest.get('missing_outputs', 0)}，"
            f"哈希已核对/不匹配 "
            f"{manifest.get('hash_checked', 0)}/"
            f"{manifest.get('hash_mismatches', 0)}，"
            f"文件头问题 {manifest.get('frontmatter_issues', 0)}，"
            "重复 "
            f"source_id/archive_key/output_path="
            f"{duplicates.get('source_id', 0)}/"
            f"{duplicates.get('archive_key', 0)}/"
            f"{duplicates.get('output_path', 0)}"
        )
        legacy = manifest.get("legacy_entries_without_archive_key", 0)
        if legacy:
            print(f"  旧版 v1 无 archive_key：{legacy} 条（兼容统计）")
        unverified_v1 = manifest.get("unverified_v1_entries", 0)
        if unverified_v1:
            print(
                f"  旧版 v1 unverified：{unverified_v1} 条"
                "（不得视为 fully verified evidence）"
            )
        legacy_hash_missing = manifest.get(
            "legacy_entries_without_output_sha256", 0
        )
        legacy_hash_invalid = manifest.get(
            "legacy_entries_with_invalid_output_sha256", 0
        )
        if legacy_hash_missing or legacy_hash_invalid:
            print(
                "  旧版 v1 无/无效 output_sha256："
                f"{legacy_hash_missing}/{legacy_hash_invalid} 条（兼容统计）"
            )
    chatgpt = data["manifests"].get("chatgpt", {})
    if chatgpt.get("manifest_present") or chatgpt.get("layer_present"):
        duplicates = chatgpt.get("duplicates", {})
        print(
            "ChatGPT 官方导出清单："
            f"{chatgpt.get('entries', 0)} 条，"
            f"缺失输出 {chatgpt.get('missing_outputs', 0)}，"
            f"未登记输出 {chatgpt.get('unregistered_outputs', 0)}，"
            f"哈希已核对/不匹配 "
            f"{chatgpt.get('hash_checked', 0)}/"
            f"{chatgpt.get('hash_mismatches', 0)}，"
            f"文件头问题 {chatgpt.get('frontmatter_issues', 0)}，"
            "重复 source_id/archive_key/output_path="
            f"{duplicates.get('source_id', 0)}/"
            f"{duplicates.get('archive_key', 0)}/"
            f"{duplicates.get('output_path', 0)}"
        )
    else:
        print("ChatGPT 官方导出清单：未检测到可选导入层")
    cross = data.get("cross_manifest", {})
    print(
        "跨清单重合（仅统计）："
        f"source_id/archive_key/output_path="
        f"{cross.get('source_id', 0)}/"
        f"{cross.get('archive_key', 0)}/"
        f"{cross.get('output_path', 0)}"
    )
    state = data["pending_state"]
    print(
        "同步状态："
        f"threads={state.get('threads', 0)}, "
        f"baseline_only={state.get('baseline_only', 0)}, "
        f"materialized={state.get('materialized', 0)}, "
        f"inconsistent={state.get('inconsistent', 0)}"
    )
    memory = data["memory_snapshot"]
    stale = memory.get("stale")
    stale_text = "陈旧" if stale else ("同步" if stale is False else "未知")
    print(
        "Codex 记忆快照："
        f"live={memory.get('live_files', 0)}, "
        f"snapshot={memory.get('snapshot_files', 0)}, "
        f"状态={stale_text}"
    )
    print(
        "  最新 mtime："
        f"live={memory.get('live_latest_mtime')}, "
        f"snapshot={memory.get('snapshot_latest_mtime')}"
    )
    sensitive = data["sensitive_scan"]
    if sensitive.get("enabled"):
        print(
            "敏感扫描："
            f"files={sensitive.get('files_scanned', 0)}, "
            f"findings={sensitive.get('finding_count', 0)}"
        )
        for finding in sensitive.get("findings", []):
            print(
                f"  - {finding['category']}: "
                f"{finding['file']}:{finding['line']}"
            )
    else:
        print("敏感扫描：未启用（使用 --scan-sensitive 启用）")
    if data["issues"]:
        print("问题：")
        for issue in data["issues"]:
            print(
                f"  - [{issue['severity'].upper()}] {issue['code']} "
                f"@ {issue['location']}: {issue['message']}"
            )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    archive = expanded_absolute(args.archive)
    live_memory = expanded_absolute(args.live_memory)
    report = AuditReport(
        archive,
        live_memory,
        show_absolute_paths=args.show_absolute_paths,
    )

    audit_structure(archive, report)
    formal_summary, _formal_records, formal_values = audit_manifest(
        archive, "formal", FORMAL_MANIFEST, report
    )
    pending_summary, pending_records, pending_values = audit_manifest(
        archive, "pending", PENDING_MANIFEST, report
    )
    chatgpt_summary = audit_chatgpt_export(archive, report)
    report.data["manifests"] = {
        "formal": formal_summary,
        "pending": pending_summary,
        "chatgpt": chatgpt_summary,
    }
    audit_cross_manifest(formal_values, pending_values, report)
    audit_pending_state(archive, pending_records, report)
    audit_memory_snapshot(archive, live_memory, report)
    if args.scan_sensitive:
        audit_sensitive_scan(archive, report)

    data = report.finalize()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print_human(data)
    return 0 if data["summary"]["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
