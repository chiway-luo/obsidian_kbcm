from __future__ import annotations

import json
import os
import base64
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "import_codex_archive.py"
VALIDATOR = ROOT / "tools" / "validate_archive.py"
ORGANIZER = (
    ROOT
    / "skills"
    / "obsidian-ai-memory-organizer"
    / "scripts"
    / "audit_archive.py"
)


class CodexInitialImporterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.codex_home = self.root / "codex-home"
        self.sessions = self.codex_home / "sessions"
        self.memories = self.codex_home / "memories"
        self.images = self.codex_home / "generated_images"
        self.sessions.mkdir(parents=True)
        self.memories.mkdir()
        self.images.mkdir()
        self.local_image = self.root / "private-image.png"
        self.local_image.write_bytes(b"private-image")

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def environment(self) -> dict[str, str]:
        return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}

    def write_session(
        self,
        path: Path,
        thread_id: str,
        *,
        guardian: bool = False,
    ) -> None:
        rows = [
            {
                "timestamp": "2026-07-15T00:00:00Z",
                "type": "session_meta",
                "payload": {
                    "id": thread_id,
                    "timestamp": "2026-07-15T00:00:00Z",
                    "source": {"kind": "guardian"} if guardian else "codex",
                },
            },
            {
                "timestamp": "2026-07-15T00:01:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "user_message",
                    "message": "archive this conversation",
                    "local_images": [str(self.local_image)],
                },
            },
            {
                "timestamp": "2026-07-15T00:01:01Z",
                "type": "event_msg",
                "payload": {
                    "type": "user_message",
                    "message": "# AGENTS.md instructions\n<INSTRUCTIONS>hidden wrapper</INSTRUCTIONS>",
                },
            },
            {
                "timestamp": "2026-07-15T00:02:00Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "analysis",
                    "content": [{"type": "output_text", "text": "hidden analysis"}],
                },
            },
            {
                "timestamp": "2026-07-15T00:03:00Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": "visible reply"}],
                },
            },
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
            encoding="utf-8",
        )

    def run_import(
        self,
        archive: Path,
        *extra: str,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--archive-root",
                str(archive),
                "--codex-home",
                str(self.codex_home),
                *extra,
            ],
            capture_output=True,
            text=True,
            check=False,
            env=self.environment(),
        )

    def test_safe_initial_import_memory_filter_and_validator(self) -> None:
        malicious_id = "/../../../../outside"
        self.write_session(self.sessions / "main.jsonl", malicious_id)
        self.write_session(
            self.sessions / "guardian.jsonl", "guardian-thread", guardian=True
        )
        (self.memories / "safe.md").write_text("# memory\n", encoding="utf-8")
        (self.memories / "not-public.sqlite").write_bytes(b"sqlite")
        archive = self.root / "archive"
        result = self.run_import(archive)
        self.assertEqual(result.returncode, 0, result.stderr)

        notes = list((archive / "30_Codex会话" / "主任务").rglob("*.md"))
        self.assertEqual(len(notes), 1)
        self.assertTrue((archive / "30_Codex会话" / "子代理").is_dir())
        text = notes[0].read_text(encoding="utf-8")
        self.assertIn("visible reply", text)
        self.assertNotIn("hidden analysis", text)
        self.assertNotIn("hidden wrapper", text)
        self.assertNotIn(str(self.local_image), text)
        self.assertIn("local attachment skipped", text)
        self.assertTrue((archive / "20_Codex记忆/safe.md").is_file())
        self.assertFalse((archive / "20_Codex记忆/not-public.sqlite").exists())
        self.assertFalse((self.root / "outside").exists())

        manifest = (
            archive / "90_导入管理/manifest.jsonl"
        ).read_text(encoding="utf-8")
        self.assertNotIn(str(self.sessions), manifest)
        report = json.loads(
            (archive / "90_导入管理/import_report.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(report["guardian_threads_excluded"], 1)
        validation = subprocess.run(
            [
                sys.executable,
                str(VALIDATOR),
                "--archive-root",
                str(archive),
                "--sessions-root",
                str(self.sessions),
            ],
            capture_output=True,
            text=True,
            check=False,
            env=self.environment(),
        )
        self.assertEqual(validation.returncode, 0, validation.stdout + validation.stderr)
        organizer = subprocess.run(
            [
                sys.executable,
                str(ORGANIZER),
                "--archive-root",
                str(archive),
                "--live-memory-root",
                str(self.memories),
                "--scan-sensitive",
            ],
            capture_output=True,
            text=True,
            check=False,
            env=self.environment(),
        )
        self.assertEqual(organizer.returncode, 0, organizer.stdout + organizer.stderr)

    def test_local_attachment_requires_explicit_allowlist(self) -> None:
        self.write_session(self.sessions / "main.jsonl", "thread-allowed")
        archive = self.root / "archive-allowed"
        result = self.run_import(
            archive,
            "--allowed-attachment-root",
            str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        copied = list((archive / "40_附件/UserLocalAttachments").rglob("*.png"))
        self.assertEqual(len(copied), 1)
        copied[0].resolve().relative_to(archive.resolve())

    def test_duplicate_thread_id_fails_before_writing_conversation_notes(self) -> None:
        self.write_session(self.sessions / "one.jsonl", "same-thread")
        self.write_session(self.sessions / "two.jsonl", "same-thread")
        archive = self.root / "archive-duplicate"
        result = self.run_import(archive)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Import stopped safely", result.stderr)
        self.assertNotIn("same-thread", result.stderr)
        self.assertFalse(list((archive / "30_Codex会话").rglob("*.md")))

    def test_validator_rejects_unstable_or_incomplete_initial_sources(self) -> None:
        self.write_session(self.sessions / "main.jsonl", "thread-unstable")
        archive = self.root / "archive-unstable"
        result = self.run_import(archive)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest_path = archive / "90_导入管理/manifest.jsonl"
        original = json.loads(manifest_path.read_text(encoding="utf-8"))

        for field, value, expected in (
            ("changed_during_import", True, "source changed during import"),
            ("incomplete_json_lines", 1, "contains incomplete JSONL records"),
        ):
            with self.subTest(field=field):
                record = dict(original)
                record[field] = value
                manifest_path.write_text(
                    json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                validation = subprocess.run(
                    [
                        sys.executable,
                        str(VALIDATOR),
                        "--archive-root",
                        str(archive),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    env=self.environment(),
                )
                self.assertNotEqual(validation.returncode, 0)
                output = validation.stdout + validation.stderr
                self.assertIn(expected, output)
                self.assertNotIn("thread-unstable", output)

    def test_late_guardian_metadata_never_writes_any_attachment(self) -> None:
        thread_id = "late-guardian-thread"
        generated = self.images / thread_id
        generated.mkdir()
        (generated / "generated.png").write_bytes(b"generated-private")
        rows: list[dict[str, object]] = [
            {
                "timestamp": "2026-07-15T00:00:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "user_message",
                    "message": "guardian payload",
                    "images": [
                        "data:image/png;base64,"
                        + base64.b64encode(b"inline-private").decode("ascii")
                    ],
                    "local_images": [str(self.local_image)],
                },
            }
        ]
        rows.extend(
            {
                "timestamp": "2026-07-15T00:00:01Z",
                "type": "event_msg",
                "payload": {"type": "token_count", "value": index},
            }
            for index in range(105)
        )
        rows.append(
            {
                "timestamp": "2026-07-15T00:01:00Z",
                "type": "session_meta",
                "payload": {
                    "id": thread_id,
                    "timestamp": "2026-07-15T00:00:00Z",
                    "source": {"kind": "guardian"},
                },
            }
        )
        self.session = self.sessions / "late-guardian.jsonl"
        self.session.write_text(
            "".join(json.dumps(row) + "\n" for row in rows),
            encoding="utf-8",
        )
        archive = self.root / "archive-late-guardian"
        result = self.run_import(
            archive,
            "--allowed-attachment-root",
            str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(list((archive / "30_Codex会话").rglob("*.md")))
        self.assertFalse(list((archive / "40_附件").rglob("*")))
        report = json.loads(
            (archive / "90_导入管理/import_report.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(report["guardian_threads_excluded"], 1)
        self.assertEqual(report["generated_images_copied"], 0)
        self.assertEqual(report["local_attachments_copied"], 0)
        self.assertEqual(report["inline_attachments_copied"], 0)

    def test_validator_rejects_whitespace_duplicate_frontmatter_key(self) -> None:
        self.write_session(self.sessions / "main.jsonl", "private-thread-id")
        archive = self.root / "archive-duplicate-frontmatter"
        result = self.run_import(archive)
        self.assertEqual(result.returncode, 0, result.stderr)
        note = next((archive / "30_Codex会话/主任务").rglob("*.md"))
        text = note.read_text(encoding="utf-8")
        note.write_text(
            text.replace(
                'source_id: "private-thread-id"',
                'source_id: "private-thread-id"\nsource_id : "other"',
                1,
            ),
            encoding="utf-8",
        )
        validation = subprocess.run(
            [sys.executable, str(VALIDATOR), "--archive-root", str(archive)],
            capture_output=True,
            text=True,
            check=False,
            env=self.environment(),
        )
        self.assertNotEqual(validation.returncode, 0)
        output = validation.stdout + validation.stderr
        self.assertIn("duplicate frontmatter key", output)
        self.assertNotIn("private-thread-id", output)


if __name__ == "__main__":
    unittest.main()
