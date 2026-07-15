from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest


sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
ORGANIZER_PATH = (
    ROOT
    / "skills"
    / "obsidian-ai-memory-organizer"
    / "scripts"
    / "audit_archive.py"
)


def load_organizer():
    spec = importlib.util.spec_from_file_location(
        "kbcm_chatgpt_organizer", ORGANIZER_PATH
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {ORGANIZER_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


organizer = load_organizer()


def create_archive(root: Path) -> tuple[Path, Path]:
    archive = root / "archive"
    live = root / "live-memory"
    for relative in (
        "00_索引",
        "10_ChatGPT账户记忆",
        "20_Codex记忆",
        "30_Codex会话",
        "40_附件",
        "90_导入管理",
        "未整理对话/00_索引",
        "未整理对话/主任务",
        "未整理对话/子代理",
        "未整理对话/90_同步管理",
    ):
        (archive / relative).mkdir(parents=True, exist_ok=True)
    live.mkdir(parents=True)
    (archive / "00_首页.md").write_text("# Archive\n", encoding="utf-8")
    (archive / "未整理对话/00_首页.md").write_text(
        "# Inbox\n", encoding="utf-8"
    )
    (archive / "90_导入管理/manifest.jsonl").write_text(
        "", encoding="utf-8"
    )
    (archive / "未整理对话/90_同步管理/manifest.jsonl").write_text(
        "", encoding="utf-8"
    )
    (archive / "未整理对话/90_同步管理/codex_sync_state.json").write_text(
        json.dumps({"threads": {}}), encoding="utf-8"
    )
    return archive, live


def file_snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def chatgpt_key(source_id: str) -> str:
    return "chatgpt-" + hashlib.sha256(source_id.encode("utf-8")).hexdigest()[:16]


def codex_key(source_id: str) -> str:
    return "codex-" + hashlib.sha256(source_id.encode("utf-8")).hexdigest()[:16]


def install_valid_codex_layer(
    archive: Path,
    *,
    layer: str,
    source_id: str = "codex-audit-001",
    strict: bool = True,
) -> tuple[Path, dict[str, object]]:
    root = "未整理对话" if layer == "pending" else "30_Codex会话"
    relative = Path(root) / "主任务/2026/07/example.md"
    note = archive / relative
    note.parent.mkdir(parents=True, exist_ok=True)
    key = codex_key(source_id)
    lines = ["---", "source: codex", f'source_id: "{source_id}"']
    if strict:
        lines.extend(
            [
                f'conversation_id: "{source_id}"',
                f'archive_key: "{key}"',
            ]
        )
    lines.extend(["---", "", "# Codex audit", ""])
    note.write_text("\n".join(lines), encoding="utf-8")
    record: dict[str, object] = {
        "source": "codex_session",
        "source_id": source_id,
        "output_path": relative.as_posix(),
        "import_version": 3 if layer == "pending" else (2 if strict else 1),
    }
    if strict:
        record.update(
            {
                "archive_key": key,
                "source_sha256": hashlib.sha256(
                    f"source:{source_id}".encode("utf-8")
                ).hexdigest(),
                "output_sha256": hashlib.sha256(note.read_bytes()).hexdigest(),
            }
        )
    manifest = (
        archive / "未整理对话/90_同步管理/manifest.jsonl"
        if layer == "pending"
        else archive / "90_导入管理/manifest.jsonl"
    )
    manifest.write_text(
        json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    if layer == "pending":
        install_codex_state(archive, record)
    return note, record


def install_codex_state(archive: Path, record: dict[str, object]) -> Path:
    source_id = str(record["source_id"])
    state = {
        "sync_version": 3,
        "threads": {
            source_id: {
                "archive_key": codex_key(source_id),
                "source_sha256": record["source_sha256"],
                "output_path": record["output_path"],
            }
        },
    }
    path = archive / "未整理对话/90_同步管理/codex_sync_state.json"
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return path


def write_codex_record(
    archive: Path, *, layer: str, record: dict[str, object]
) -> Path:
    path = (
        archive / "未整理对话/90_同步管理/manifest.jsonl"
        if layer == "pending"
        else archive / "90_导入管理/manifest.jsonl"
    )
    path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def install_valid_chatgpt_layer(
    archive: Path, *, source_id: str = "chatgpt-test-001"
) -> tuple[Path, dict[str, object]]:
    relative = Path("35_ChatGPT云端会话/2026/07/example.md")
    note = archive / relative
    note.parent.mkdir(parents=True, exist_ok=True)
    archive_key = chatgpt_key(source_id)
    note.write_text(
        "\n".join(
            (
                "---",
                "source: chatgpt_official_export",
                f'source_id: "{source_id}"',
                f'conversation_id: "{source_id}"',
                f'archive_key: "{archive_key}"',
                "---",
                "",
                "# Example",
                "",
            )
        ),
        encoding="utf-8",
    )
    record: dict[str, object] = {
        "source": "chatgpt_official_export",
        "source_id": source_id,
        "archive_key": archive_key,
        "output_path": relative.as_posix(),
        "output_sha256": hashlib.sha256(note.read_bytes()).hexdigest(),
        "import_version": 2,
    }
    write_manifest(archive, [record])
    return note, record


def write_manifest(archive: Path, records: list[dict[str, object]]) -> None:
    text = "\n".join(json.dumps(item, ensure_ascii=False) for item in records)
    (archive / "90_导入管理/chatgpt_manifest.jsonl").write_text(
        text + ("\n" if text else ""), encoding="utf-8"
    )


def run_audit(archive: Path, live: Path) -> tuple[int, str, dict[str, object]]:
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        code = organizer.main(
            [
                "--archive-root",
                str(archive),
                "--live-memory-root",
                str(live),
                "--json",
            ]
        )
    output = stdout.getvalue()
    return code, output, json.loads(output)


class ChatGPTOrganizerAuditTests(unittest.TestCase):
    def test_optional_layer_may_be_entirely_absent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive, live = create_archive(Path(directory))
            code, _output, report = run_audit(archive, live)
        self.assertEqual(code, 0)
        summary = report["manifests"]["chatgpt"]
        self.assertFalse(summary["manifest_present"])
        self.assertFalse(summary["layer_present"])

    def test_valid_layer_is_fully_verified_without_writes_or_root_disclosure(self) -> None:
        secret_id = "conversation-private-marker"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive, live = create_archive(root)
            install_valid_chatgpt_layer(archive, source_id=secret_id)
            before = file_snapshot(root)
            code, output, report = run_audit(archive, live)
            after = file_snapshot(root)
        self.assertEqual(code, 0)
        self.assertEqual(before, after)
        self.assertNotIn(str(root), output)
        self.assertNotIn(secret_id, output)
        summary = report["manifests"]["chatgpt"]
        self.assertEqual(summary["entries"], 1)
        self.assertEqual(summary["hash_checked"], 1)
        self.assertEqual(summary["frontmatter_checked"], 1)

    def test_manifest_and_layer_presence_must_match(self) -> None:
        for mode in ("manifest_only", "layer_only"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                archive, live = create_archive(Path(directory))
                if mode == "manifest_only":
                    write_manifest(archive, [])
                else:
                    (archive / "35_ChatGPT云端会话").mkdir()
                code, _output, report = run_audit(archive, live)
                codes = {item["code"] for item in report["issues"]}
                self.assertEqual(code, 1)
                self.assertIn("chatgpt_manifest_layer_inconsistent", codes)

    def test_source_identity_hash_path_and_frontmatter_are_strict(self) -> None:
        cases = (
            ("source", "private-source-value", "chatgpt_manifest_source_invalid"),
            (
                "archive_key",
                "private-archive-key-value",
                "chatgpt_manifest_archive_key_not_stable",
            ),
            (
                "output_path",
                "/private/absolute-output.md",
                "chatgpt_manifest_output_outside_layer",
            ),
            (
                "output_sha256",
                "0" * 64,
                "chatgpt_manifest_output_hash_mismatch",
            ),
        )
        for field, bad_value, expected_code in cases:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                archive, live = create_archive(root)
                _note, record = install_valid_chatgpt_layer(archive)
                record[field] = bad_value
                write_manifest(archive, [record])
                code, output, report = run_audit(archive, live)
                codes = {item["code"] for item in report["issues"]}
                self.assertEqual(code, 1)
                self.assertIn(expected_code, codes)
                self.assertNotIn(str(root), output)
                self.assertNotIn(bad_value, output)

        with tempfile.TemporaryDirectory() as directory:
            archive, live = create_archive(Path(directory))
            note, record = install_valid_chatgpt_layer(archive)
            note.write_text(
                note.read_text(encoding="utf-8").replace(
                    "source: chatgpt_official_export", "source: incorrect_owner"
                ),
                encoding="utf-8",
            )
            record["output_sha256"] = hashlib.sha256(note.read_bytes()).hexdigest()
            write_manifest(archive, [record])
            code, _output, report = run_audit(archive, live)
        codes = {item["code"] for item in report["issues"]}
        self.assertEqual(code, 1)
        self.assertIn("chatgpt_frontmatter_source_mismatch", codes)

    def test_duplicate_identity_and_output_paths_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive, live = create_archive(Path(directory))
            _note, record = install_valid_chatgpt_layer(archive)
            write_manifest(archive, [record, dict(record)])
            code, _output, report = run_audit(archive, live)
        self.assertEqual(code, 1)
        duplicates = report["manifests"]["chatgpt"]["duplicates"]
        self.assertEqual(duplicates["source_id"], 1)
        self.assertEqual(duplicates["archive_key"], 1)
        self.assertEqual(duplicates["output_path"], 1)

    def test_missing_and_unregistered_outputs_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive, live = create_archive(Path(directory))
            _note, record = install_valid_chatgpt_layer(archive)
            record["output_path"] = "35_ChatGPT云端会话/2026/07/missing.md"
            write_manifest(archive, [record])
            code, _output, report = run_audit(archive, live)
        summary = report["manifests"]["chatgpt"]
        self.assertEqual(code, 1)
        self.assertEqual(summary["missing_outputs"], 1)
        self.assertEqual(summary["unregistered_outputs"], 1)

    @unittest.skipIf(os.name == "nt", "Symlink creation may require elevation")
    def test_symlink_output_is_rejected_without_disclosing_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive, live = create_archive(root)
            outside = root / "private-target.md"
            outside.write_text("private payload\n", encoding="utf-8")
            layer = archive / "35_ChatGPT云端会话/2026/07"
            layer.mkdir(parents=True)
            link = layer / "linked.md"
            link.symlink_to(outside)
            source_id = "chatgpt-test-link"
            write_manifest(
                archive,
                [
                    {
                        "source": "chatgpt_official_export",
                        "source_id": source_id,
                        "archive_key": chatgpt_key(source_id),
                        "output_path": link.relative_to(archive).as_posix(),
                        "output_sha256": hashlib.sha256(outside.read_bytes()).hexdigest(),
                    }
                ],
            )
            code, output, report = run_audit(archive, live)
        self.assertEqual(code, 1)
        self.assertGreaterEqual(
            report["manifests"]["chatgpt"]["symlink_outputs"], 1
        )
        self.assertNotIn(str(outside), output)
        self.assertNotIn("private payload", output)

    def test_chatgpt_duplicate_manifest_and_frontmatter_keys_fail_closed(self) -> None:
        for scenario in ("manifest", "frontmatter"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                archive, live = create_archive(Path(directory))
                note, record = install_valid_chatgpt_layer(archive)
                if scenario == "manifest":
                    line = json.dumps(record, ensure_ascii=False)
                    (archive / "90_导入管理/chatgpt_manifest.jsonl").write_text(
                        '{"source":"chatgpt_official_export",' + line[1:] + "\n",
                        encoding="utf-8",
                    )
                    expected = "chatgpt_manifest_invalid_json"
                else:
                    note.write_text(
                        note.read_text(encoding="utf-8").replace(
                            "source: chatgpt_official_export",
                            "source: chatgpt_official_export\n"
                            "source: chatgpt_official_export",
                        ),
                        encoding="utf-8",
                    )
                    record["output_sha256"] = hashlib.sha256(
                        note.read_bytes()
                    ).hexdigest()
                    write_manifest(archive, [record])
                    expected = "chatgpt_frontmatter_unreadable"
                code, _output, report = run_audit(archive, live)
            self.assertEqual(code, 1)
            self.assertIn(expected, {item["code"] for item in report["issues"]})


class CodexOrganizerIntegrityTests(unittest.TestCase):
    def test_valid_v2_formal_and_pending_layers_are_verified(self) -> None:
        for layer in ("formal", "pending"):
            with self.subTest(layer=layer), tempfile.TemporaryDirectory() as directory:
                archive, live = create_archive(Path(directory))
                install_valid_codex_layer(archive, layer=layer)
                code, _output, report = run_audit(archive, live)
            self.assertEqual(code, 0)
            summary = report["manifests"][layer]
            self.assertEqual(summary["entries"], 1)
            self.assertEqual(summary["hash_checked"], 1)
            self.assertEqual(summary["frontmatter_issues"], 0)
            if layer == "pending":
                self.assertEqual(report["pending_state"]["inconsistent"], 0)

    def test_codex_manifests_reject_duplicate_source_hash_key_root_and_frontmatter(
        self,
    ) -> None:
        scenarios = (
            ("duplicate_json_key", "manifest_invalid_json"),
            ("source", "manifest_source_invalid"),
            ("source_hash", "manifest_source_sha256_invalid"),
            ("output_hash", "manifest_output_hash_mismatch"),
            ("archive_key", "manifest_archive_key_not_stable"),
            ("wrong_root", "manifest_unsafe_output_path"),
            ("frontmatter_duplicate", "frontmatter_unreadable"),
        )
        for scenario, expected in scenarios:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                archive, live = create_archive(Path(directory))
                note, record = install_valid_codex_layer(archive, layer="formal")
                manifest = archive / "90_导入管理/manifest.jsonl"
                if scenario == "duplicate_json_key":
                    line = json.dumps(record, ensure_ascii=False)
                    manifest.write_text(
                        '{"source":"codex_session",' + line[1:] + "\n",
                        encoding="utf-8",
                    )
                elif scenario == "source":
                    record["source"] = "unverified"
                    write_codex_record(archive, layer="formal", record=record)
                elif scenario == "source_hash":
                    record["source_sha256"] = "invalid"
                    write_codex_record(archive, layer="formal", record=record)
                elif scenario == "output_hash":
                    record["output_sha256"] = "0" * 64
                    write_codex_record(archive, layer="formal", record=record)
                elif scenario == "archive_key":
                    record["archive_key"] = "codex-wrong"
                    write_codex_record(archive, layer="formal", record=record)
                elif scenario == "wrong_root":
                    record["output_path"] = "未整理对话/主任务/2026/07/example.md"
                    write_codex_record(archive, layer="formal", record=record)
                elif scenario == "frontmatter_duplicate":
                    note.write_text(
                        note.read_text(encoding="utf-8").replace(
                            "source: codex", "source: codex\nsource: codex"
                        ),
                        encoding="utf-8",
                    )
                    record["output_sha256"] = hashlib.sha256(
                        note.read_bytes()
                    ).hexdigest()
                    write_codex_record(archive, layer="formal", record=record)
                code, output, report = run_audit(archive, live)
            self.assertEqual(code, 1)
            self.assertIn(expected, {item["code"] for item in report["issues"]})
            self.assertNotIn(str(archive), output)

    def test_pending_state_rejects_duplicate_key_and_key_path_hash_relations(
        self,
    ) -> None:
        scenarios = (
            ("duplicate_json_key", "pending_state_unreadable"),
            ("archive_key", "pending_state_archive_key_mismatch"),
            ("path", "pending_state_output_mismatch"),
            ("root", "pending_state_output_unsafe"),
            ("hash", "pending_state_source_hash_mismatch"),
        )
        for scenario, expected in scenarios:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                archive, live = create_archive(Path(directory))
                _note, record = install_valid_codex_layer(archive, layer="pending")
                state_path = archive / "未整理对话/90_同步管理/codex_sync_state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                item = state["threads"][record["source_id"]]
                if scenario == "duplicate_json_key":
                    state_path.write_text(
                        '{"sync_version":3,"threads":{},"threads":{}}',
                        encoding="utf-8",
                    )
                else:
                    if scenario == "archive_key":
                        item["archive_key"] = "codex-wrong"
                    elif scenario == "path":
                        item["output_path"] = (
                            "未整理对话/主任务/2026/07/different.md"
                        )
                    elif scenario == "root":
                        item["output_path"] = (
                            "30_Codex会话/主任务/2026/07/example.md"
                        )
                    elif scenario == "hash":
                        item["source_sha256"] = "0" * 64
                    state_path.write_text(
                        json.dumps(state, ensure_ascii=False), encoding="utf-8"
                    )
                code, _output, report = run_audit(archive, live)
            self.assertEqual(code, 1)
            self.assertIn(expected, {item["code"] for item in report["issues"]})

    def test_formal_v1_is_reported_as_unverified_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive, live = create_archive(Path(directory))
            install_valid_codex_layer(
                archive, layer="formal", strict=False
            )
            code, _output, report = run_audit(archive, live)
        self.assertEqual(code, 0)
        summary = report["manifests"]["formal"]
        self.assertEqual(summary["unverified_v1_entries"], 1)
        self.assertIn(
            "formal_v1_unverified",
            {item["code"] for item in report["issues"]},
        )

    @unittest.skipIf(os.name == "nt", "Symlink creation may require elevation")
    def test_codex_manifest_symlink_output_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive, live = create_archive(root)
            note, record = install_valid_codex_layer(archive, layer="formal")
            outside = root / "outside-codex.md"
            outside.write_text("private symlink payload", encoding="utf-8")
            note.unlink()
            note.symlink_to(outside)
            record["output_sha256"] = hashlib.sha256(outside.read_bytes()).hexdigest()
            write_codex_record(archive, layer="formal", record=record)
            code, output, report = run_audit(archive, live)
        self.assertEqual(code, 1)
        self.assertIn(
            "manifest_output_symlink_or_escape",
            {item["code"] for item in report["issues"]},
        )
        self.assertNotIn("private symlink payload", output)


if __name__ == "__main__":
    unittest.main()
