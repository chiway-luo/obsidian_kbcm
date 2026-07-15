#!/usr/bin/env python3
"""Validate Codex, ChatGPT, and live-inbox managed archive layers.

Validation is read-only and fail-closed for malformed manifests, duplicate IDs,
duplicate paths, changed hashes, invalid stable keys, missing managed notes, unsafe
paths, symlinks, and leaked machine-local metadata fields.

Python 3.10+ is required.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

try:
    from import_codex_archive import (
        read_frontmatter,
        relative_target,
        sha256_file,
        stable_archive_key as codex_archive_key,
    )
    from import_chatgpt_export import stable_archive_key as chatgpt_archive_key
except ImportError:  # pragma: no cover - supports package-style execution
    from .import_codex_archive import (
        read_frontmatter,
        relative_target,
        sha256_file,
        stable_archive_key as codex_archive_key,
    )
    from .import_chatgpt_export import stable_archive_key as chatgpt_archive_key


WIKILINK = re.compile(r"!?\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
FORBIDDEN_MARKERS = (
    "<codex_internal_context",
    "<environment_context>",
    "<permissions instructions>",
    "<app-context>",
    "<skills_instructions>",
    "# AGENTS.md instructions",
)
LOCAL_METADATA_FIELDS = {"source_locator", "cwd", "agent_path"}


def reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key: {key}")
        value[key] = item
    return value


def load_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(
            path.read_text(encoding="utf-8", errors="strict"),
            object_pairs_hook=reject_duplicate_json_keys,
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"{label} is unreadable or invalid JSON") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"{label} must contain a JSON object")
    return value


def load_manifest(path: Path, label: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="strict") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    item = json.loads(
                        line, object_pairs_hook=reject_duplicate_json_keys
                    )
                except (json.JSONDecodeError, ValueError) as exc:
                    raise RuntimeError(
                        f"{label} has invalid JSON on line {line_number}"
                    ) from exc
                if not isinstance(item, dict):
                    raise RuntimeError(
                        f"{label} has a non-object record on line {line_number}"
                    )
                records.append(item)
    except OSError as exc:
        raise RuntimeError(f"{label} cannot be read") from exc
    return records


@dataclass(frozen=True)
class LayerSpec:
    label: str
    manifest: Path
    source: str
    roots: tuple[Path, ...]
    key_function: Callable[[str], str]
    require_stable_source: bool = False


class ArchiveValidator:
    def __init__(self, args: argparse.Namespace) -> None:
        self.archive_input = Path(args.archive).expanduser()
        self.archive = self.archive_input.resolve()
        self.allow_source_paths = bool(args.allow_source_paths)
        self.sessions_root = (
            Path(args.sessions_root).expanduser().resolve()
            if args.sessions_root
            else None
        )
        self.generated_images_root = (
            Path(args.generated_images_root).expanduser().resolve()
            if args.generated_images_root
            else None
        )
        self.errors: list[str] = []
        self.layer_counts: dict[str, int] = {}
        self.manifest_records: dict[str, dict[str, dict[str, Any]]] = {}
        self.generated_link_files: set[Path] = set()

    def error(self, message: str) -> None:
        self.errors.append(message)

    def validate_root(self) -> None:
        if self.archive_input.is_symlink():
            self.error("archive root is a symbolic link")
            return
        if not self.archive.is_dir():
            self.error("archive root does not exist")
            return
        home = relative_target(self.archive, "00_首页.md")
        if not home.is_file():
            self.error("archive root does not contain 00_首页.md")
        else:
            self.generated_link_files.add(home)
        for path in self.archive.rglob("*"):
            if path.is_symlink():
                self.error(f"symbolic link found in archive: {path.relative_to(self.archive)}")

    @staticmethod
    def path_under_roots(relative: Path, roots: tuple[Path, ...]) -> bool:
        for root in roots:
            try:
                relative.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def validate_layer(self, spec: LayerSpec) -> None:
        manifest_path = relative_target(self.archive, spec.manifest)
        managed_roots = [relative_target(self.archive, root) for root in spec.roots]
        has_notes = any(root.is_dir() and any(root.rglob("*.md")) for root in managed_roots)
        if not manifest_path.is_file():
            if has_notes:
                self.error(f"{spec.label} notes exist without a manifest")
            self.layer_counts[spec.label] = 0
            self.manifest_records[spec.label] = {}
            return
        try:
            records = load_manifest(manifest_path, spec.label + " manifest")
        except RuntimeError as exc:
            self.error(str(exc))
            self.layer_counts[spec.label] = 0
            self.manifest_records[spec.label] = {}
            return
        ids: set[str] = set()
        keys: set[str] = set()
        paths: set[str] = set()
        registered: set[Path] = set()
        by_id: dict[str, dict[str, Any]] = {}
        for index, record in enumerate(records, start=1):
            if record.get("source") != spec.source:
                self.error(f"{spec.label} record {index} has an unexpected source")
                continue
            source_id = str(record.get("source_id") or "")
            output_raw = record.get("output_path")
            if not source_id or not isinstance(output_raw, str) or not output_raw:
                self.error(f"{spec.label} record {index} has incomplete identity fields")
                continue
            if spec.require_stable_source:
                if record.get("changed_during_import") is not False:
                    self.error(
                        f"{spec.label} record {index} source changed during import"
                    )
                incomplete = record.get("incomplete_json_lines")
                if not isinstance(incomplete, int) or isinstance(incomplete, bool):
                    self.error(
                        f"{spec.label} record {index} has invalid incomplete_json_lines"
                    )
                elif incomplete != 0:
                    self.error(
                        f"{spec.label} record {index} contains incomplete JSONL records"
                    )
            expected_key = spec.key_function(source_id)
            archive_key = str(record.get("archive_key") or "")
            if archive_key != expected_key:
                self.error(f"{spec.label} record {index} has an archive key mismatch")
            if source_id in ids:
                self.error(f"{spec.label} record {index} has a duplicate source ID")
            if archive_key in keys:
                self.error(f"{spec.label} duplicate archive key: {archive_key}")
            ids.add(source_id)
            keys.add(archive_key)
            relative = Path(output_raw)
            normalized = str(relative).replace("\\", "/").casefold()
            if normalized in paths:
                self.error(f"{spec.label} duplicate output path: {output_raw}")
            paths.add(normalized)
            if (
                relative.is_absolute()
                or ".." in relative.parts
                or not self.path_under_roots(relative, spec.roots)
            ):
                self.error(f"{spec.label} unsafe output path: {output_raw}")
                continue
            try:
                output = relative_target(self.archive, relative)
            except ValueError:
                self.error(f"{spec.label} output escapes archive root: {output_raw}")
                continue
            registered.add(output)
            if not output.is_file() or output.is_symlink():
                self.error(f"{spec.label} missing managed note: {output_raw}")
                continue
            expected_hash = str(record.get("output_sha256") or "")
            if not expected_hash or sha256_file(output) != expected_hash:
                self.error(f"{spec.label} output hash mismatch: {output_raw}")
            metadata = read_frontmatter(output)
            note_source_id = str(metadata.get("source_id") or "")
            note_conversation_id = str(metadata.get("conversation_id") or "")
            if (
                metadata.get("source") != spec.source.replace("_session", "")
                and not (
                    spec.source == "chatgpt_official_export"
                    and metadata.get("source") == spec.source
                )
            ):
                self.error(f"{spec.label} note source mismatch: {output_raw}")
            if note_source_id != source_id or note_conversation_id != source_id:
                self.error(f"{spec.label} note ID mismatch: {output_raw}")
            if str(metadata.get("archive_key") or "") != expected_key:
                self.error(f"{spec.label} note archive key mismatch: {output_raw}")
            if not self.allow_source_paths:
                if "source_path" in record:
                    self.error(f"{spec.label} manifest contains source_path: {output_raw}")
                present = LOCAL_METADATA_FIELDS.intersection(metadata)
                if present:
                    self.error(
                        f"{spec.label} note contains local metadata {sorted(present)}: {output_raw}"
                    )
            text = output.read_text(encoding="utf-8", errors="replace")
            if not text.startswith("---\n") or text.find("\n---\n", 4) < 0:
                self.error(f"{spec.label} frontmatter is incomplete: {output_raw}")
            for marker in FORBIDDEN_MARKERS:
                if marker in text:
                    self.error(f"{spec.label} contains an internal marker: {output_raw}")
            by_id[source_id] = record

        actual: set[Path] = set()
        for root in managed_roots:
            if root.is_dir():
                actual.update(
                    path.resolve()
                    for path in root.rglob("*.md")
                    if path.is_file() and not path.is_symlink()
                )
        if actual - registered:
            self.error(
                f"{spec.label} has unregistered managed notes: {len(actual - registered)}"
            )
        if registered - actual:
            self.error(
                f"{spec.label} manifest references notes outside its managed roots: {len(registered - actual)}"
            )
        self.layer_counts[spec.label] = len(records)
        self.manifest_records[spec.label] = by_id

    def validate_reports(self) -> None:
        checks = (
            (
                "Codex initial",
                Path("90_导入管理/import_report.json"),
                "sessions_total",
            ),
            (
                "ChatGPT",
                Path("90_导入管理/chatgpt_import_report.json"),
                "conversation_count",
            ),
            (
                "Codex inbox",
                Path("未整理对话/90_同步管理/sync_report.json"),
                "sessions_total",
            ),
        )
        for label, relative, count_key in checks:
            report_path = relative_target(self.archive, relative)
            manifest_count = self.layer_counts.get(label, 0)
            if not report_path.is_file():
                if manifest_count:
                    self.error(f"{label} report is missing")
                continue
            try:
                report = load_json(report_path, label + " report")
            except RuntimeError as exc:
                self.error(str(exc))
                continue
            try:
                report_count = int(report[count_key])
            except (KeyError, TypeError, ValueError):
                self.error(f"{label} report has no valid {count_key}")
                continue
            if report_count != manifest_count:
                self.error(
                    f"{label} report count {report_count} != manifest count {manifest_count}"
                )
            if not self.allow_source_paths and report.get("source_paths_included"):
                self.error(f"{label} report says source paths were included")
            if not self.allow_source_paths and "zip_path" in report:
                self.error(f"{label} report contains a machine-local ZIP path")

    def validate_inbox_state(self) -> None:
        records = self.manifest_records.get("Codex inbox", {})
        state_path = relative_target(
            self.archive, "未整理对话/90_同步管理/codex_sync_state.json"
        )
        if not state_path.is_file():
            if records:
                self.error("Codex inbox state file is missing")
            return
        try:
            state = load_json(state_path, "Codex inbox state")
        except RuntimeError as exc:
            self.error(str(exc))
            return
        threads = state.get("threads")
        if not isinstance(threads, dict):
            self.error("Codex inbox state has no threads object")
            return
        seen_paths: set[str] = set()
        for index, (thread_id, item) in enumerate(threads.items(), start=1):
            if not isinstance(thread_id, str) or not isinstance(item, dict):
                self.error(f"Codex inbox state record {index} is invalid")
                continue
            expected_key = codex_archive_key(thread_id)
            if str(item.get("archive_key") or "") != expected_key:
                self.error(f"Codex inbox state record {index} has an archive key mismatch")
            if not self.allow_source_paths and "source_path" in item:
                self.error(f"Codex inbox state record {index} contains source_path")
            output_raw = item.get("output_path")
            if output_raw in (None, ""):
                if not item.get("baseline_only"):
                    self.error(
                        f"Codex inbox state record {index} has an empty non-baseline path"
                    )
                continue
            if thread_id not in records:
                self.error(
                    f"Codex inbox state record {index} references an unmanifested note"
                )
                continue
            normalized = str(output_raw).replace("\\", "/").casefold()
            if normalized in seen_paths:
                self.error(f"Codex inbox state reuses an output path: {output_raw}")
            seen_paths.add(normalized)
            if str(records[thread_id].get("output_path")) != str(output_raw):
                self.error(
                    f"Codex inbox state record {index} has a manifest path mismatch"
                )

    def validate_generated_links(self) -> None:
        for index_root in (
            relative_target(self.archive, "00_索引"),
            relative_target(self.archive, "未整理对话/00_索引"),
        ):
            if index_root.is_dir():
                self.generated_link_files.update(index_root.rglob("*.md"))
        pending_home = relative_target(self.archive, "未整理对话/00_首页.md")
        if pending_home.is_file():
            self.generated_link_files.add(pending_home)
        for path in sorted(self.generated_link_files):
            text = path.read_text(encoding="utf-8", errors="replace")
            for target_text in WIKILINK.findall(text):
                relative = Path(target_text.strip())
                if relative.is_absolute() or ".." in relative.parts:
                    self.error(
                        f"unsafe generated wikilink in {path.relative_to(self.archive)}: {target_text}"
                    )
                    continue
                candidate = relative_target(self.archive, relative)
                markdown = relative_target(
                    self.archive, Path(str(relative) + ".md")
                )
                if not candidate.exists() and not markdown.exists():
                    self.error(
                        f"broken generated wikilink in {path.relative_to(self.archive)}: {target_text}"
                    )

    def validate_optional_sources(self) -> None:
        report_path = relative_target(self.archive, "90_导入管理/import_report.json")
        if not report_path.is_file():
            return
        try:
            report = load_json(report_path, "Codex initial report")
        except RuntimeError:
            return
        if self.sessions_root is not None:
            if not self.sessions_root.is_dir():
                self.error("--sessions-root does not exist")
            else:
                count = sum(
                    1
                    for path in self.sessions_root.rglob("*.jsonl")
                    if path.is_file() and not path.is_symlink()
                )
                accounted = int(report.get("sessions_total") or 0) + int(
                    report.get("guardian_threads_excluded") or 0
                )
                if count != accounted:
                    self.error(
                        f"current Codex session count {count} != imported count {accounted}"
                    )
        if self.generated_images_root is not None:
            if not self.generated_images_root.is_dir():
                self.error("--generated-images-root does not exist")
            else:
                count = sum(
                    1
                    for path in self.generated_images_root.rglob("*")
                    if path.is_file() and not path.is_symlink() and path.name != ".DS_Store"
                )
                expected = int(report.get("generated_images_copied") or 0)
                if count != expected:
                    self.error(
                        f"current generated-image count {count} != imported count {expected}"
                    )

    def run(self) -> list[str]:
        self.validate_root()
        if self.errors and not self.archive.is_dir():
            return self.errors
        specs = (
            LayerSpec(
                label="Codex initial",
                manifest=Path("90_导入管理/manifest.jsonl"),
                source="codex_session",
                roots=(Path("30_Codex会话/主任务"), Path("30_Codex会话/子代理")),
                key_function=codex_archive_key,
                require_stable_source=True,
            ),
            LayerSpec(
                label="ChatGPT",
                manifest=Path("90_导入管理/chatgpt_manifest.jsonl"),
                source="chatgpt_official_export",
                roots=(Path("35_ChatGPT云端会话"),),
                key_function=chatgpt_archive_key,
            ),
            LayerSpec(
                label="Codex inbox",
                manifest=Path("未整理对话/90_同步管理/manifest.jsonl"),
                source="codex_session",
                roots=(Path("未整理对话/主任务"), Path("未整理对话/子代理")),
                key_function=codex_archive_key,
            ),
        )
        for spec in specs:
            self.validate_layer(spec)
        if not any(self.layer_counts.values()):
            self.error("archive has no managed conversation records")
        self.validate_reports()
        self.validate_inbox_state()
        self.validate_generated_links()
        self.validate_optional_sources()
        return self.errors


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate all managed archive layers")
    parser.add_argument(
        "--archive-root",
        "--archive",
        dest="archive",
        type=Path,
        required=True,
    )
    parser.add_argument("--sessions-root", type=Path)
    parser.add_argument("--generated-images-root", type=Path)
    parser.add_argument(
        "--allow-source-paths",
        action="store_true",
        help="Accept archives intentionally generated with local path metadata",
    )
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args()
    validator = ArchiveValidator(args)
    try:
        errors = validator.run()
    except Exception as exc:
        print(f"Validation failed: {exc}", file=sys.stderr)
        return 1
    if errors:
        print("Validation failed:")
        for error in errors:
            print(f"- {error}")
        return 1
    total = sum(validator.layer_counts.values())
    print(
        f"Validation passed: {total} managed conversations across "
        f"{sum(bool(count) for count in validator.layer_counts.values())} layer(s)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
