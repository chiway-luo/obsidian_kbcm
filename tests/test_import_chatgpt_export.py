from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
import import_chatgpt_export as chat_module

SCRIPT = ROOT / "tools" / "import_chatgpt_export.py"
VALIDATOR = ROOT / "tools" / "validate_archive.py"


class ChatGPTExportImporterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.archive = self.root / "vault" / "archive"
        self.archive.mkdir(parents=True)
        (self.archive / "00_首页.md").write_text("# Archive\n", encoding="utf-8")
        self.export_zip = self.root / "export.zip"

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def environment(self) -> dict[str, str]:
        return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}

    @staticmethod
    def conversation(conversation_id: str = "conv-1") -> dict[str, object]:
        return {
            "id": conversation_id,
            "title": "Test / conversation",
            "create_time": 1783820000,
            "update_time": 1783820100,
            "current_node": "a-main",
            "mapping": {
                "root": {"parent": None, "children": ["u1"], "message": None},
                "u1": {
                    "parent": "root",
                    "children": ["a-main", "a-alt"],
                    "message": {
                        "author": {"role": "user"},
                        "create_time": 1783820001,
                        "content": {
                            "parts": [
                                "hello",
                                {"asset_pointer": "file-service://file-test"},
                            ]
                        },
                    },
                },
                "a-main": {
                    "parent": "u1",
                    "children": [],
                    "message": {
                        "author": {"role": "assistant"},
                        "create_time": 1783820002,
                        "content": {"parts": ["main reply"]},
                    },
                },
                "a-alt": {
                    "parent": "u1",
                    "children": [],
                    "message": {
                        "author": {"role": "assistant"},
                        "create_time": 1783820003,
                        "content": {"parts": ["alternate reply"]},
                    },
                },
            },
        }

    def write_export(
        self,
        conversations: list[dict[str, object]],
        *,
        unsafe_member: str | None = None,
    ) -> None:
        with zipfile.ZipFile(self.export_zip, "w") as archive:
            archive.writestr(
                "conversations.json",
                json.dumps(conversations, ensure_ascii=False),
            )
            archive.writestr("memory.json", json.dumps([{"memory": "test"}]))
            archive.writestr("assets/file-test-image.png", b"fake-png")
            if unsafe_member:
                archive.writestr(unsafe_member, "x")

    def run_import(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--zip",
                str(self.export_zip),
                "--archive-root",
                str(self.archive),
                *extra,
            ],
            capture_output=True,
            text=True,
            check=False,
            env=self.environment(),
        )

    def manifest_record(self) -> dict[str, object]:
        manifest = self.archive / "90_导入管理" / "chatgpt_manifest.jsonl"
        return json.loads(manifest.read_text(encoding="utf-8").strip())

    def test_imports_branches_assets_memory_and_validates(self) -> None:
        self.write_export([self.conversation()])
        result = self.run_import()
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.manifest_record()
        note = self.archive / str(record["output_path"])
        text = note.read_text(encoding="utf-8")
        self.assertIn("main reply", text)
        self.assertIn("Alternate branches", text)
        self.assertIn("alternate reply", text)
        expected_key = "chatgpt-" + hashlib.sha256(b"conv-1").hexdigest()[:16]
        self.assertEqual(record["archive_key"], expected_key)
        self.assertIn(f'archive_key: "{expected_key}"', text)
        report = json.loads(
            (self.archive / "90_导入管理/chatgpt_import_report.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertNotIn("zip_path", report)
        self.assertTrue(
            (self.archive / "10_ChatGPT账户记忆").is_dir()
        )
        validation = subprocess.run(
            [
                sys.executable,
                str(VALIDATOR),
                "--archive-root",
                str(self.archive),
            ],
            capture_output=True,
            text=True,
            check=False,
            env=self.environment(),
        )
        self.assertEqual(validation.returncode, 0, validation.stdout + validation.stderr)

    def test_reimport_is_idempotent_and_renamed_note_is_reused(self) -> None:
        self.write_export([self.conversation()])
        first = self.run_import()
        self.assertEqual(first.returncode, 0, first.stderr)
        first_record = self.manifest_record()
        original = self.archive / str(first_record["output_path"])
        original_bytes = original.read_bytes()

        second = self.run_import()
        self.assertEqual(second.returncode, 0, second.stderr)
        notes = list((self.archive / "35_ChatGPT云端会话").rglob("*.md"))
        self.assertEqual(notes, [original])
        self.assertEqual(original.read_bytes(), original_bytes)

        renamed = original.with_name("manually-renamed.md")
        original.rename(renamed)
        third = self.run_import()
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertEqual(
            list((self.archive / "35_ChatGPT云端会话").rglob("*.md")),
            [renamed],
        )
        self.assertEqual(
            self.manifest_record()["output_path"],
            renamed.relative_to(self.archive).as_posix(),
        )

    def test_duplicate_export_id_and_duplicate_managed_note_fail_closed(self) -> None:
        conversation = self.conversation()
        self.write_export([conversation, conversation])
        duplicate_export = self.run_import()
        self.assertNotEqual(duplicate_export.returncode, 0)
        self.assertFalse((self.archive / "35_ChatGPT云端会话").exists())

        self.write_export([conversation])
        first = self.run_import()
        self.assertEqual(first.returncode, 0, first.stderr)
        record = self.manifest_record()
        note = self.archive / str(record["output_path"])
        duplicate = note.with_name("duplicate.md")
        duplicate.write_bytes(note.read_bytes())
        failed = self.run_import()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Import stopped safely", failed.stderr)

    def test_corrupt_or_missing_managed_identity_fails_without_replacement(self) -> None:
        self.write_export([self.conversation()])
        first = self.run_import()
        self.assertEqual(first.returncode, 0, first.stderr)
        record = self.manifest_record()
        note = self.archive / str(record["output_path"])
        note.unlink()
        missing = self.run_import()
        self.assertNotEqual(missing.returncode, 0)
        self.assertFalse(list((self.archive / "35_ChatGPT云端会话").rglob("*.md")))

        manifest = self.archive / "90_导入管理/chatgpt_manifest.jsonl"
        manifest.write_text("{bad json\n", encoding="utf-8")
        corrupt = self.run_import()
        self.assertNotEqual(corrupt.returncode, 0)
        self.assertIn("Import stopped safely", corrupt.stderr)

    def test_manifest_duplicate_ids_paths_and_unsafe_fields_fail_closed(self) -> None:
        self.write_export([self.conversation()])
        first = self.run_import()
        self.assertEqual(first.returncode, 0, first.stderr)
        manifest = self.archive / "90_导入管理/chatgpt_manifest.jsonl"
        record = self.manifest_record()
        serialized = json.dumps(record, sort_keys=True)

        manifest.write_text(serialized + "\n" + serialized + "\n", encoding="utf-8")
        duplicate_id = self.run_import()
        self.assertNotEqual(duplicate_id.returncode, 0)
        self.assertIn("Import stopped safely", duplicate_id.stderr)

        second = dict(record)
        second["source_id"] = "conv-2"
        second["archive_key"] = "chatgpt-" + hashlib.sha256(b"conv-2").hexdigest()[:16]
        manifest.write_text(
            serialized + "\n" + json.dumps(second, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        duplicate_path = self.run_import()
        self.assertNotEqual(duplicate_path.returncode, 0)
        self.assertIn("Import stopped safely", duplicate_path.stderr)

        unsafe = dict(record)
        unsafe["output_path"] = "../escape.md"
        manifest.write_text(json.dumps(unsafe) + "\n", encoding="utf-8")
        unsafe_result = self.run_import()
        self.assertNotEqual(unsafe_result.returncode, 0)
        self.assertIn("Import stopped safely", unsafe_result.stderr)

    def test_rejects_unsafe_zip_and_oversized_json(self) -> None:
        self.write_export([self.conversation()], unsafe_member="../escape.txt")
        unsafe = self.run_import()
        self.assertNotEqual(unsafe.returncode, 0)
        self.assertIn("Import stopped safely", unsafe.stderr)

        self.write_export([self.conversation()])
        oversized = self.run_import("--max-json-bytes", "10")
        self.assertNotEqual(oversized.returncode, 0)
        self.assertIn("Import stopped safely", oversized.stderr)

    def test_rejects_duplicate_zip_member_names(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(self.export_zip, "w") as archive:
                payload = json.dumps([self.conversation()])
                archive.writestr("conversations.json", payload)
                archive.writestr("conversations.json", payload)
        result = self.run_import()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Import stopped safely", result.stderr)

    def test_mid_import_failure_rolls_back_and_next_run_recovers(self) -> None:
        self.write_export([self.conversation()])

        class FailingTransaction(chat_module.ArchiveTransaction):
            def __init__(self, root, management_root, **kwargs):
                super().__init__(
                    root,
                    management_root,
                    fail_after_writes=1,
                    **kwargs,
                )

        args = chat_module.parse_args(
            [
                "--zip",
                str(self.export_zip),
                "--archive-root",
                str(self.archive),
            ]
        )
        with mock.patch.object(
            chat_module, "ArchiveTransaction", FailingTransaction
        ):
            with self.assertRaises(RuntimeError):
                chat_module.ExportImporter(args).run()

        self.assertEqual(
            (self.archive / "00_首页.md").read_text(encoding="utf-8"),
            "# Archive\n",
        )
        self.assertFalse(list((self.archive / "35_ChatGPT云端会话").rglob("*.md")))
        self.assertFalse(
            (self.archive / "90_导入管理/chatgpt_manifest.jsonl").exists()
        )
        self.assertFalse(
            (self.archive / "90_导入管理/.chatgpt-transaction/active-transaction.json").exists()
        )

        retry = self.run_import()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue(
            (self.archive / str(self.manifest_record()["output_path"])).is_file()
        )

    def test_duplicate_frontmatter_key_fails_without_identity_disclosure(self) -> None:
        self.write_export([self.conversation("private-conversation-id")])
        first = self.run_import()
        self.assertEqual(first.returncode, 0, first.stderr)
        note = self.archive / str(self.manifest_record()["output_path"])
        text = note.read_text(encoding="utf-8")
        note.write_text(
            text.replace(
                'source_id: "private-conversation-id"',
                'source_id: "private-conversation-id"\nsource_id : "other"',
                1,
            ),
            encoding="utf-8",
        )
        failed = self.run_import()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Import stopped safely", failed.stderr)
        self.assertNotIn("private-conversation-id", failed.stderr)
        self.assertNotIn(str(self.root), failed.stderr)

    def test_lock_symlink_cannot_modify_its_target(self) -> None:
        self.write_export([self.conversation()])
        management = self.archive / "90_导入管理"
        management.mkdir()
        target = management / "empty-target"
        target.write_bytes(b"")
        (management / "chatgpt_import.lock").symlink_to(target)
        failed = self.run_import()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Import stopped safely", failed.stderr)
        self.assertEqual(target.read_bytes(), b"")

    def test_asset_id_prefix_does_not_copy_unrelated_asset(self) -> None:
        with zipfile.ZipFile(self.export_zip, "w") as archive:
            archive.writestr(
                "conversations.json", json.dumps([self.conversation()])
            )
            archive.writestr("assets/file-test-extra.png", b"unrelated")
        result = self.run_import()
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.manifest_record()
        self.assertEqual(record["copied_asset_count"], 0)
        self.assertFalse((self.archive / "40_附件/ChatGPTOfficialExport").exists())

    def test_malicious_conversation_id_never_controls_output_path(self) -> None:
        malicious_id = "/../../../../outside"
        self.write_export([self.conversation(malicious_id)])
        result = self.run_import()
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.manifest_record()
        output = (self.archive / str(record["output_path"])).resolve()
        output.relative_to(self.archive.resolve())
        self.assertNotIn("..", Path(str(record["output_path"])).parts)
        self.assertFalse((self.root / "outside").exists())


if __name__ == "__main__":
    unittest.main()
