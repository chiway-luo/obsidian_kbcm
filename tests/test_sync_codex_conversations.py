from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
import sync_codex_conversations as sync_module

SCRIPT = ROOT / "tools" / "sync_codex_conversations.py"
VALIDATOR = ROOT / "tools" / "validate_archive.py"
THREAD_ID = "019f9000-1111-7222-8333-444455556666"


class CodexSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.archive = self.root / "vault" / "archive"
        self.archive.mkdir(parents=True)
        (self.archive / "00_首页.md").write_text("# Archive\n", encoding="utf-8")
        self.codex_home = self.root / "codex-home"
        self.sessions = self.codex_home / "sessions"
        self.memories = self.codex_home / "memories"
        self.images = self.codex_home / "generated_images"
        self.sessions.mkdir(parents=True)
        self.memories.mkdir()
        (self.images / THREAD_ID).mkdir(parents=True)
        (self.images / THREAD_ID / "preview.png").write_bytes(b"PNG")
        self.local_image = self.root / "private.png"
        self.local_image.write_bytes(b"private")
        self.session = self.sessions / "main.jsonl"
        self.guardian = self.sessions / "guardian.jsonl"
        self.write_session(include_final=False)
        self.write_guardian()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def environment(self) -> dict[str, str]:
        return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}

    def write_session(
        self,
        *,
        include_final: bool,
        include_followup: bool = False,
    ) -> None:
        rows: list[dict[str, object]] = [
            {
                "timestamp": "2026-07-13T01:00:00Z",
                "type": "session_meta",
                "payload": {
                    "id": THREAD_ID,
                    "timestamp": "2026-07-13T01:00:00Z",
                    "source": "codex",
                },
            },
            {
                "timestamp": "2026-07-13T01:01:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "user_message",
                    "message": "sync this turn",
                    "local_images": [str(self.local_image)],
                },
            },
            {
                "timestamp": "2026-07-13T01:01:01Z",
                "type": "event_msg",
                "payload": {
                    "type": "user_message",
                    "message": "<environment_context>hidden environment</environment_context>",
                },
            },
            {
                "timestamp": "2026-07-13T01:01:02Z",
                "type": "event_msg",
                "payload": {
                    "type": "user_message",
                    "message": "# AGENTS.md instructions\n<INSTRUCTIONS>hidden agents</INSTRUCTIONS>",
                },
            },
            {
                "timestamp": "2026-07-13T01:02:00Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{"type": "output_text", "text": "syncing"}],
                },
            },
            {
                "timestamp": "2026-07-13T01:02:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "analysis",
                    "content": [{"type": "output_text", "text": "hidden analysis"}],
                },
            },
        ]
        if include_final:
            rows.append(
                {
                    "timestamp": "2026-07-13T01:03:00Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "phase": "final_answer",
                        "content": [{"type": "output_text", "text": "sync complete"}],
                    },
                }
            )
        if include_followup:
            rows.extend(
                [
                    {
                        "timestamp": "2026-07-13T01:04:00Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "user_message",
                            "message": "follow-up in the same task",
                        },
                    },
                    {
                        "timestamp": "2026-07-13T01:04:30Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "phase": "final_answer",
                            "content": [
                                {"type": "output_text", "text": "same note updated"}
                            ],
                        },
                    },
                ]
            )
        self.session.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
            encoding="utf-8",
        )

    def write_guardian(self) -> None:
        rows = [
            {
                "timestamp": "2026-07-13T01:00:00Z",
                "type": "session_meta",
                "payload": {
                    "id": "guardian-thread",
                    "timestamp": "2026-07-13T01:00:00Z",
                    "source": {"kind": "guardian"},
                },
            },
            {
                "timestamp": "2026-07-13T01:01:00Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "guardian duplicate"},
            },
        ]
        self.guardian.write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )

    def command(self, *extra: str) -> list[str]:
        return [
            sys.executable,
            str(SCRIPT),
            "--archive-root",
            str(self.archive),
            "--codex-home",
            str(self.codex_home),
            *extra,
        ]

    def run_sync(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.command(*extra),
            capture_output=True,
            text=True,
            check=False,
            env=self.environment(),
        )

    def note(self) -> Path:
        return next((self.archive / "未整理对话/主任务").rglob("*.md"))

    def test_incremental_sync_is_safe_idempotent_and_guardian_aware(self) -> None:
        first = self.run_sync()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("updated 1", first.stdout)
        note = self.note()
        text = note.read_text(encoding="utf-8")
        self.assertIn("sync this turn", text)
        self.assertIn("syncing", text)
        self.assertNotIn("hidden environment", text)
        self.assertNotIn("hidden agents", text)
        self.assertNotIn("hidden analysis", text)
        self.assertNotIn(str(self.local_image), text)
        self.assertTrue(
            list((self.archive / "未整理对话/40_附件/CodexGeneratedImages").rglob("*.png"))
        )
        self.assertFalse((self.archive / "40_附件").exists())
        self.assertFalse((self.archive / "未整理对话/子代理").exists())

        manifest_text = (
            self.archive / "未整理对话/90_同步管理/manifest.jsonl"
        ).read_text(encoding="utf-8")
        state_text = (
            self.archive / "未整理对话/90_同步管理/codex_sync_state.json"
        ).read_text(encoding="utf-8")
        self.assertNotIn(str(self.sessions), manifest_text)
        self.assertNotIn(str(self.sessions), state_text)
        report = json.loads(
            (self.archive / "未整理对话/90_同步管理/sync_report.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(report["guardian_threads_excluded"], 1)

        second = self.run_sync()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("updated 0", second.stdout)
        self.assertEqual(len(list((self.archive / "未整理对话/主任务").rglob("*.md"))), 1)

        self.write_session(include_final=True)
        third = self.run_sync()
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertIn("sync complete", self.note().read_text(encoding="utf-8"))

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

    def test_manual_rename_and_followup_reuse_same_note(self) -> None:
        first = self.run_sync()
        self.assertEqual(first.returncode, 0, first.stderr)
        original = self.note()
        renamed = original.with_name("manually-renamed.md")
        original.rename(renamed)

        reconcile = self.run_sync()
        self.assertEqual(reconcile.returncode, 0, reconcile.stderr)
        self.assertEqual(list((self.archive / "未整理对话/主任务").rglob("*.md")), [renamed])
        state = json.loads(
            (self.archive / "未整理对话/90_同步管理/codex_sync_state.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            state["threads"][THREAD_ID]["output_path"],
            renamed.relative_to(self.archive).as_posix(),
        )

        self.write_session(include_final=True, include_followup=True)
        followup = self.run_sync()
        self.assertEqual(followup.returncode, 0, followup.stderr)
        self.assertEqual(list((self.archive / "未整理对话/主任务").rglob("*.md")), [renamed])
        text = renamed.read_text(encoding="utf-8")
        self.assertIn("follow-up in the same task", text)
        self.assertIn("same note updated", text)

    def test_hook_rejects_transcript_outside_sessions_root(self) -> None:
        payload = {
            "hook_event_name": "Stop",
            "session_id": THREAD_ID,
            "transcript_path": str(self.root / "outside.jsonl"),
        }
        result = subprocess.run(
            self.command("--hook"),
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
            env=self.environment(),
        )
        self.assertEqual(result.returncode, 0)
        response = json.loads(result.stdout)
        self.assertIn("systemMessage", response)
        self.assertIn("Codex will continue", response["systemMessage"])
        self.assertIn("pause archive-dependent work", response["systemMessage"])
        self.assertNotIn(str(self.root), response["systemMessage"])

    def test_subagent_stop_classifies_without_state_database(self) -> None:
        subagent_id = "subagent-without-state-db"
        subagent = self.sessions / "subagent.jsonl"
        rows = [
            {
                "timestamp": "2026-07-13T02:00:00Z",
                "type": "session_meta",
                "payload": {
                    "id": subagent_id,
                    "timestamp": "2026-07-13T02:00:00Z",
                    "source": "codex",
                },
            },
            {
                "timestamp": "2026-07-13T02:01:00Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "subagent task"},
            },
        ]
        subagent.write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        payload = {
            "hook_event_name": "SubagentStop",
            "agent_transcript_path": str(subagent),
        }
        result = subprocess.run(
            self.command("--hook"),
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
            env=self.environment(),
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "{}")
        notes = list((self.archive / "未整理对话/子代理").rglob("*.md"))
        self.assertEqual(len(notes), 1)
        self.assertFalse((self.archive / "未整理对话/主任务").exists())
        self.assertIn("is_subagent: true", notes[0].read_text(encoding="utf-8"))

    def test_subagent_classification_survives_changed_source_retry(self) -> None:
        first = SimpleNamespace(changed_during_import=True)
        second = SimpleNamespace(
            changed_during_import=False,
            warnings=[],
            is_guardian=False,
            is_subagent=False,
            output_path=Path("30_Codex会话/主任务/2026/07/note.md"),
        )

        class FakeBuilder:
            def __init__(self) -> None:
                self.results = [first, second]
                self.calls = 0

            def parse_session(self, _source: Path):
                result = self.results[self.calls]
                self.calls += 1
                return result

        builder = FakeBuilder()
        result = sync_module.parse_session_for_sync(
            builder, self.session, hook_is_subagent=True
        )
        self.assertEqual(builder.calls, 2)
        self.assertIs(result, second)
        self.assertTrue(result.is_subagent)
        self.assertEqual(result.output_path.parts[1], "子代理")

    def test_local_attachment_allowlist_writes_only_inside_inbox(self) -> None:
        result = self.run_sync("--allowed-attachment-root", str(self.root))
        self.assertEqual(result.returncode, 0, result.stderr)
        copied = list(
            (self.archive / "未整理对话/40_附件/UserLocalAttachments").rglob("*.png")
        )
        self.assertEqual(len(copied), 1)
        copied[0].resolve().relative_to(self.archive.resolve())
        self.assertFalse((self.archive / "40_附件").exists())

    def test_corrupt_state_manifest_duplicate_note_and_key_tamper_fail_closed(self) -> None:
        first = self.run_sync()
        self.assertEqual(first.returncode, 0, first.stderr)
        state_path = self.archive / "未整理对话/90_同步管理/codex_sync_state.json"
        state_original = state_path.read_text(encoding="utf-8")
        state_path.write_text("{bad json\n", encoding="utf-8")
        corrupt_state = self.run_sync()
        self.assertNotEqual(corrupt_state.returncode, 0)
        self.assertIn("Sync stopped safely", corrupt_state.stderr)
        state_path.write_text(state_original, encoding="utf-8")

        state_data = json.loads(state_original)
        duplicate_state_item = dict(state_data["threads"][THREAD_ID])
        duplicate_state_item["archive_key"] = "codex-" + hashlib.sha256(
            b"other-thread"
        ).hexdigest()[:16]
        state_data["threads"]["other-thread"] = duplicate_state_item
        state_path.write_text(json.dumps(state_data), encoding="utf-8")
        duplicate_state = self.run_sync()
        self.assertNotEqual(duplicate_state.returncode, 0)
        self.assertIn("Sync stopped safely", duplicate_state.stderr)
        state_path.write_text(state_original, encoding="utf-8")

        manifest_path = self.archive / "未整理对话/90_同步管理/manifest.jsonl"
        manifest_original = manifest_path.read_text(encoding="utf-8")
        manifest_path.write_text("{bad json\n", encoding="utf-8")
        corrupt_manifest = self.run_sync()
        self.assertNotEqual(corrupt_manifest.returncode, 0)
        self.assertIn("Sync stopped safely", corrupt_manifest.stderr)
        manifest_path.write_text(manifest_original, encoding="utf-8")

        record = json.loads(manifest_original.strip())
        manifest_path.write_text(
            json.dumps(record) + "\n" + json.dumps(record) + "\n",
            encoding="utf-8",
        )
        duplicate_manifest = self.run_sync()
        self.assertNotEqual(duplicate_manifest.returncode, 0)
        self.assertIn("Sync stopped safely", duplicate_manifest.stderr)
        manifest_path.write_text(manifest_original, encoding="utf-8")

        unsafe_record = json.loads(manifest_original.strip())
        unsafe_record["output_path"] = "未整理对话/00_索引/not-a-conversation.md"
        manifest_path.write_text(json.dumps(unsafe_record) + "\n", encoding="utf-8")
        unsafe_manifest = self.run_sync()
        self.assertNotEqual(unsafe_manifest.returncode, 0)
        self.assertIn("Sync stopped safely", unsafe_manifest.stderr)
        manifest_path.write_text(manifest_original, encoding="utf-8")

        note = self.note()
        duplicate = note.with_name("duplicate.md")
        duplicate.write_bytes(note.read_bytes())
        duplicate_result = self.run_sync()
        self.assertNotEqual(duplicate_result.returncode, 0)
        self.assertIn("Sync stopped safely", duplicate_result.stderr)
        duplicate.unlink()

        text = note.read_text(encoding="utf-8")
        note.write_text(text.replace("codex-", "tampered-", 1), encoding="utf-8")
        tampered = self.run_sync()
        self.assertNotEqual(tampered.returncode, 0)
        self.assertIn("Sync stopped safely", tampered.stderr)

    def test_mid_sync_failure_rolls_back_and_retry_succeeds(self) -> None:
        class FailingTransaction(sync_module.ArchiveTransaction):
            def __init__(self, root, management_root, **kwargs):
                super().__init__(
                    root,
                    management_root,
                    fail_after_writes=1,
                    **kwargs,
                )

        args = sync_module.parse_args(
            [
                "--archive-root",
                str(self.archive),
                "--codex-home",
                str(self.codex_home),
            ]
        )
        with mock.patch.object(
            sync_module, "ArchiveTransaction", FailingTransaction
        ):
            with self.assertRaises(RuntimeError):
                sync_module.run(args)

        self.assertFalse(list((self.archive / "未整理对话/主任务").rglob("*.md")))
        self.assertFalse(
            (self.archive / "未整理对话/90_同步管理/manifest.jsonl").exists()
        )
        self.assertFalse(
            (
                self.archive
                / "未整理对话/90_同步管理/.sync-transaction/active-transaction.json"
            ).exists()
        )
        retry = self.run_sync()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertIn("sync this turn", self.note().read_text(encoding="utf-8"))

    def test_duplicate_frontmatter_and_lock_symlink_fail_without_disclosure(self) -> None:
        first = self.run_sync()
        self.assertEqual(first.returncode, 0, first.stderr)
        note = self.note()
        text = note.read_text(encoding="utf-8")
        note.write_text(
            text.replace(
                f'source_id: "{THREAD_ID}"',
                f'source_id: "{THREAD_ID}"\nsource_id : "other"',
                1,
            ),
            encoding="utf-8",
        )
        duplicate = self.run_sync()
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertIn("Sync stopped safely", duplicate.stderr)
        self.assertNotIn(THREAD_ID, duplicate.stderr)
        self.assertNotIn(str(self.root), duplicate.stderr)

        note.write_text(text, encoding="utf-8")
        management = self.archive / "未整理对话/90_同步管理"
        target = management / "empty-target"
        target.write_bytes(b"")
        lock = management / "codex_sync.lock"
        lock.unlink()
        lock.symlink_to(target)
        failed_lock = self.run_sync()
        self.assertNotEqual(failed_lock.returncode, 0)
        self.assertEqual(target.read_bytes(), b"")

    def test_transaction_recovers_interruption_and_rejects_tampered_metadata(self) -> None:
        transaction_root = self.archive / "transaction-test"
        transaction_root.mkdir()
        (transaction_root / "managed").mkdir()
        original = transaction_root / "managed/existing.md"
        original.write_text("old", encoding="utf-8")
        allowed_roots = (Path("managed"),)
        allowed_files: tuple[Path, ...] = ()
        management = Path("control/.transaction")

        interrupted = sync_module.ArchiveTransaction(
            transaction_root,
            management,
            allowed_roots=allowed_roots,
            allowed_files=allowed_files,
        )
        interrupted.write_text(Path("managed/existing.md"), "new")
        interrupted.write_text(Path("managed/created.md"), "created")
        recovered = sync_module.ArchiveTransaction.recover(
            transaction_root,
            management,
            allowed_roots=allowed_roots,
            allowed_files=allowed_files,
        )
        self.assertTrue(recovered)
        self.assertEqual(original.read_text(encoding="utf-8"), "old")
        self.assertFalse((transaction_root / "managed/created.md").exists())

        interrupted_finalize = sync_module.ArchiveTransaction(
            transaction_root,
            management,
            allowed_roots=allowed_roots,
            allowed_files=allowed_files,
        )
        interrupted_finalize.write_text(Path("managed/existing.md"), "committed")
        interrupted_finalize._persist("committed")
        shutil.rmtree(
            transaction_root / interrupted_finalize.transaction_relative
        )
        sync_module.ArchiveTransaction.recover(
            transaction_root,
            management,
            allowed_roots=allowed_roots,
            allowed_files=allowed_files,
        )
        self.assertEqual(original.read_text(encoding="utf-8"), "committed")
        self.assertFalse(
            (transaction_root / management / "active-transaction.json").exists()
        )

        tampered = sync_module.ArchiveTransaction(
            transaction_root,
            management,
            allowed_roots=allowed_roots,
            allowed_files=allowed_files,
        )
        tampered.write_text(Path("managed/created.md"), "created")
        journal = transaction_root / management / "active-transaction.json"
        original_journal = journal.read_text(encoding="utf-8")
        data = json.loads(original_journal)
        data["entries"][0]["target"] = "00_首页.md"
        journal.write_text(json.dumps(data), encoding="utf-8")
        sentinel = transaction_root / "00_首页.md"
        sentinel.write_text("keep", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            sync_module.ArchiveTransaction.recover(
                transaction_root,
                management,
                allowed_roots=allowed_roots,
                allowed_files=allowed_files,
            )
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
        self.assertTrue(journal.exists())
        journal.write_text(original_journal, encoding="utf-8")
        sync_module.ArchiveTransaction.recover(
            transaction_root,
            management,
            allowed_roots=allowed_roots,
            allowed_files=allowed_files,
        )

        duplicate_key = sync_module.ArchiveTransaction(
            transaction_root,
            management,
            allowed_roots=allowed_roots,
            allowed_files=allowed_files,
        )
        journal = transaction_root / management / "active-transaction.json"
        clean_journal = journal.read_text(encoding="utf-8")
        journal.write_text(
            clean_journal.replace(
                '"version": 1', '"version": 1,\n  "version": 1', 1
            ),
            encoding="utf-8",
        )
        with self.assertRaises(RuntimeError):
            sync_module.ArchiveTransaction.recover(
                transaction_root,
                management,
                allowed_roots=allowed_roots,
                allowed_files=allowed_files,
            )
        self.assertTrue(journal.exists())
        journal.write_text(clean_journal, encoding="utf-8")
        sync_module.ArchiveTransaction.recover(
            transaction_root,
            management,
            allowed_roots=allowed_roots,
            allowed_files=allowed_files,
        )

        cleanup_boundary = sync_module.ArchiveTransaction(
            transaction_root,
            management,
            allowed_roots=allowed_roots,
            allowed_files=allowed_files,
        )
        live_transaction_root = transaction_root / cleanup_boundary.transaction_relative
        saved_transaction_root = live_transaction_root.with_name(
            live_transaction_root.name + "-saved"
        )
        outside = self.root / "transaction-outside"
        outside.mkdir()
        live_transaction_root.rename(saved_transaction_root)
        live_transaction_root.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(RuntimeError):
            sync_module.ArchiveTransaction.recover(
                transaction_root,
                management,
                allowed_roots=allowed_roots,
                allowed_files=allowed_files,
            )
        self.assertTrue(
            (transaction_root / management / "active-transaction.json").exists()
        )
        live_transaction_root.unlink()
        saved_transaction_root.rename(live_transaction_root)
        sync_module.ArchiveTransaction.recover(
            transaction_root,
            management,
            allowed_roots=allowed_roots,
            allowed_files=allowed_files,
        )

        duplicate = sync_module.ArchiveTransaction(
            transaction_root,
            management,
            allowed_roots=allowed_roots,
            allowed_files=allowed_files,
        )
        try:
            duplicate.write_text(Path("managed/Case.md"), "one")
            with self.assertRaises(RuntimeError):
                duplicate.write_text(Path("managed/case.md"), "two")
        finally:
            duplicate.rollback()

    def test_baseline_skips_history_then_syncs_later_change(self) -> None:
        baseline = self.run_sync("--initialize-baseline")
        self.assertEqual(baseline.returncode, 0, baseline.stderr)
        self.assertIn("baseline 1", baseline.stdout)
        self.assertFalse((self.archive / "未整理对话/主任务").exists())
        state = json.loads(
            (self.archive / "未整理对话/90_同步管理/codex_sync_state.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertTrue(state["threads"][THREAD_ID]["archive_key"].startswith("codex-"))

        self.write_session(include_final=True)
        changed = self.run_sync()
        self.assertEqual(changed.returncode, 0, changed.stderr)
        self.assertIn("sync complete", self.note().read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
