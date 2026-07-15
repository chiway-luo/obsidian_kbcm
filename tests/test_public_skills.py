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
from unittest import mock


sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
READER_PATH = (
    ROOT
    / "skills"
    / "obsidian-ai-memory-reader"
    / "scripts"
    / "read_memory.py"
)
ORGANIZER_PATH = (
    ROOT
    / "skills"
    / "obsidian-ai-memory-organizer"
    / "scripts"
    / "audit_archive.py"
)


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


reader = load_module("kbcm_reader", READER_PATH)
organizer = load_module("kbcm_organizer", ORGANIZER_PATH)


def create_minimal_archive(root: Path) -> tuple[Path, Path]:
    archive = root / "archive"
    live = root / "live-memory"
    required = [
        "00_索引",
        "10_ChatGPT账户记忆",
        "20_Codex记忆",
        "30_Codex会话",
        "35_ChatGPT云端会话",
        "40_附件",
        "90_导入管理",
        "未整理对话/00_索引",
        "未整理对话/主任务",
        "未整理对话/子代理",
        "未整理对话/90_同步管理",
    ]
    for relative in required:
        (archive / relative).mkdir(parents=True, exist_ok=True)
    live.mkdir(parents=True)
    (archive / "00_首页.md").write_text("# Archive\n", encoding="utf-8")
    (archive / "未整理对话/00_首页.md").write_text(
        "# Inbox\n", encoding="utf-8"
    )
    (archive / "90_导入管理/manifest.jsonl").write_text("", encoding="utf-8")
    (archive / "90_导入管理/chatgpt_manifest.jsonl").write_text(
        "", encoding="utf-8"
    )
    (archive / "未整理对话/90_同步管理/manifest.jsonl").write_text(
        "", encoding="utf-8"
    )
    (archive / "未整理对话/90_同步管理/codex_sync_state.json").write_text(
        json.dumps({"threads": {}}), encoding="utf-8"
    )
    return archive, live


def write_chatgpt_note(
    archive: Path,
    *,
    conversation_id: str = "conversation-example",
    relative: str = "35_ChatGPT云端会话/2026/07/example.md",
    title: str = "OFFICIAL_EXPORT_PROBE",
    body: str = "OFFICIAL_EXPORT_PROBE verified passage.",
) -> tuple[Path, dict[str, object]]:
    archive_key = reader.chatgpt_archive_key(conversation_id)
    note = archive.joinpath(*relative.split("/"))
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(
        "\n".join(
            [
                "---",
                "archive_type: conversation",
                "source: chatgpt_official_export",
                f'source_id: "{conversation_id}"',
                f'conversation_id: "{conversation_id}"',
                f'archive_key: "{archive_key}"',
                f'title: "{title}"',
                "---",
                "",
                f"# {title}",
                "",
                body,
                "",
            ]
        ),
        encoding="utf-8",
    )
    record: dict[str, object] = {
        "source": "chatgpt_official_export",
        "source_id": conversation_id,
        "archive_key": archive_key,
        "title": title,
        "output_path": relative,
        "output_sha256": hashlib.sha256(note.read_bytes()).hexdigest(),
    }
    return note, record


def write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )


def run_reader_json(
    archive: Path,
    live: Path,
    query: str,
    extra_args: list[str] | None = None,
) -> dict[str, object]:
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        arguments = [
            "--query",
            query,
            "--archive-root",
            str(archive),
            "--live-memory-root",
            str(live),
            "--json",
        ]
        arguments.extend(extra_args or [])
        code = reader.main(arguments)
    if code != 0:
        raise AssertionError(f"reader exited with {code}: {stdout.getvalue()}")
    return json.loads(stdout.getvalue())


def codex_key(source_id: str) -> str:
    return "codex-" + hashlib.sha256(source_id.encode("utf-8")).hexdigest()[:16]


def write_codex_layer_note(
    archive: Path,
    *,
    layer: str,
    source_id: str = "codex-test-001",
    title: str = "CODEX_INTEGRITY_PROBE",
    body: str = "CODEX_INTEGRITY_PROBE verified body.",
    strict: bool = True,
) -> tuple[Path, dict[str, object]]:
    root = "未整理对话" if layer == "pending" else "30_Codex会话"
    relative = f"{root}/主任务/2026/07/example.md"
    note = archive.joinpath(*relative.split("/"))
    note.parent.mkdir(parents=True, exist_ok=True)
    key = codex_key(source_id)
    frontmatter = ["---", "source: codex", f'source_id: "{source_id}"']
    if strict:
        frontmatter.extend(
            [
                f'conversation_id: "{source_id}"',
                f'archive_key: "{key}"',
            ]
        )
    frontmatter.extend([f'title: "{title}"', "---", "", f"# {title}", "", body, ""])
    note.write_text("\n".join(frontmatter), encoding="utf-8")
    record: dict[str, object] = {
        "source": "codex_session",
        "source_id": source_id,
        "title": title,
        "output_path": relative,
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
    return note, record


def install_codex_manifest(
    archive: Path, *, layer: str, records: list[dict[str, object]]
) -> Path:
    relative = (
        "未整理对话/90_同步管理/manifest.jsonl"
        if layer == "pending"
        else "90_导入管理/manifest.jsonl"
    )
    path = archive.joinpath(*relative.split("/"))
    write_jsonl(path, records)
    return path


def install_pending_state(
    archive: Path, record: dict[str, object]
) -> Path:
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


def tree_snapshot(root: Path) -> dict[str, tuple[int, int, bytes]]:
    result: dict[str, tuple[int, int, bytes]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            result[path.relative_to(root).as_posix()] = (
                stat.st_size,
                stat.st_mtime_ns,
                path.read_bytes(),
            )
    return result


class PublicSkillTests(unittest.TestCase):
    def test_portable_shebangs(self) -> None:
        self.assertEqual(
            READER_PATH.read_text(encoding="utf-8").splitlines()[0],
            "#!/usr/bin/env python3",
        )
        self.assertEqual(
            ORGANIZER_PATH.read_text(encoding="utf-8").splitlines()[0],
            "#!/usr/bin/env python3",
        )

    def test_reader_requires_archive_without_environment_default(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "OBSIDIAN_KBCM_ARCHIVE_ROOT": "",
                "OBSIDIAN_KBCM_LIVE_MEMORY_ROOT": "",
            },
            clear=False,
        ):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    reader.parse_args(["--query", "example"])
        self.assertEqual(raised.exception.code, 2)

    def test_reader_redacts_common_private_values(self) -> None:
        windows_home = "C:" + "\\Users\\" + "ExampleUser\\Private\\note.md"
        unix_home = "/" + "home" + "/example/private/note.md"
        email = "person" + "@" + "example.invalid"
        phone = "+86 " + "138" + "0000" + "0000"
        credential_url = "https://" + "user:password" + "@example.invalid"
        sample = (
            f"{windows_home} {unix_home} {email} {phone} {credential_url}"
        )
        redacted = reader.redact(sample)
        for value in (
            "ExampleUser",
            unix_home.rsplit("/", 2)[0],
            email,
            phone.replace("+86 ", ""),
            "user:password",
        ):
            self.assertNotIn(value, redacted)

    def test_missing_reader_archive_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = reader.main(
                    [
                        "--query",
                        "example",
                        "--archive-root",
                        str(Path(directory) / "missing"),
                    ]
                )
        self.assertEqual(code, 2)

    def test_audit_is_read_only_and_hides_root_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive, live = create_minimal_archive(root)
            before = tree_snapshot(root)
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
            after = tree_snapshot(root)
            report = json.loads(stdout.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(before, after)
        self.assertEqual(report["archive"], "<archive-root>")
        self.assertEqual(report["live_memory"], "<live-memory-root>")

    def test_sensitive_scan_never_echoes_matched_value(self) -> None:
        marker = "sk-" + "A" * 32
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive, live = create_minimal_archive(root)
            note = archive / "30_Codex会话/example.md"
            note.write_text(f"---\nsecret: {marker}\n---\n", encoding="utf-8")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                organizer.main(
                    [
                        "--archive-root",
                        str(archive),
                        "--live-memory-root",
                        str(live),
                        "--scan-sensitive",
                        "--json",
                    ]
                )
            output = stdout.getvalue()
        self.assertNotIn(marker, output)
        self.assertIn("openai_credential", output)

    def test_reader_accepts_verified_codex_v2_and_pending_layers(self) -> None:
        query = "CODEX_INTEGRITY_PROBE"
        for layer in ("formal", "pending"):
            with self.subTest(layer=layer), tempfile.TemporaryDirectory() as directory:
                archive, live = create_minimal_archive(Path(directory))
                _note, record = write_codex_layer_note(
                    archive, layer=layer, title=query, body=query
                )
                install_codex_manifest(archive, layer=layer, records=[record])
                if layer == "pending":
                    install_pending_state(archive, record)
                payload = run_reader_json(archive, live, query)

            if layer == "pending":
                self.assertTrue(payload["routing"]["pending_manifest_valid"])
                self.assertTrue(payload["routing"]["pending_state_valid"])
                expected_category = "pending_main"
            else:
                self.assertTrue(payload["routing"]["formal_manifest_valid"])
                self.assertEqual(payload["routing"]["formal_verified_records"], 1)
                expected_category = "formal_main"
            self.assertTrue(
                any(
                    result["category"] == expected_category
                    and result["trust"]
                    == "verified_provenance_untrusted_content"
                    for result in payload["results"]
                )
            )

    def test_reader_codex_manifest_integrity_failures_isolate_layer(self) -> None:
        query = "CODEX_FAIL_CLOSED_PROBE"
        scenarios = (
            "duplicate_json_key",
            "wrong_source",
            "wrong_archive_key",
            "wrong_root",
            "output_hash",
            "source_hash",
            "duplicate_frontmatter_key",
        )
        for scenario in scenarios:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                archive, live = create_minimal_archive(Path(directory))
                (live / "MEMORY.md").write_text(
                    f"{query}\nSAFE_OTHER_LAYER\n", encoding="utf-8"
                )
                note, record = write_codex_layer_note(
                    archive,
                    layer="formal",
                    title=query,
                    body=f"{query}\nFORMAL_LAYER_MUST_NOT_LEAK",
                )
                manifest = install_codex_manifest(
                    archive, layer="formal", records=[record]
                )
                if scenario == "duplicate_json_key":
                    line = json.dumps(record, ensure_ascii=False)
                    manifest.write_text(
                        '{"source":"codex_session",' + line[1:] + "\n",
                        encoding="utf-8",
                    )
                elif scenario == "wrong_source":
                    record["source"] = "unverified_source"
                    write_jsonl(manifest, [record])
                elif scenario == "wrong_archive_key":
                    record["archive_key"] = "codex-wrong"
                    write_jsonl(manifest, [record])
                elif scenario == "wrong_root":
                    record["output_path"] = "未整理对话/主任务/2026/07/example.md"
                    write_jsonl(manifest, [record])
                elif scenario == "output_hash":
                    record["output_sha256"] = "0" * 64
                    write_jsonl(manifest, [record])
                elif scenario == "source_hash":
                    record["source_sha256"] = "invalid"
                    write_jsonl(manifest, [record])
                elif scenario == "duplicate_frontmatter_key":
                    text = note.read_text(encoding="utf-8").replace(
                        "source: codex", "source: codex\nsource: codex"
                    )
                    note.write_text(text, encoding="utf-8")
                    record["output_sha256"] = hashlib.sha256(
                        note.read_bytes()
                    ).hexdigest()
                    write_jsonl(manifest, [record])

                payload = run_reader_json(archive, live, query)

            self.assertFalse(payload["routing"]["formal_manifest_valid"])
            self.assertTrue(
                any(
                    result["source"] == "live-memory/MEMORY.md"
                    for result in payload["results"]
                )
            )
            combined = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn("FORMAL_LAYER_MUST_NOT_LEAK", combined)

    def test_reader_pending_state_rejects_duplicate_key_key_path_and_hash(self) -> None:
        query = "PENDING_STATE_PROBE"
        for scenario in ("duplicate_json_key", "archive_key", "path", "hash"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                archive, live = create_minimal_archive(Path(directory))
                (live / "MEMORY.md").write_text(query, encoding="utf-8")
                _note, record = write_codex_layer_note(
                    archive, layer="pending", title=query, body=query
                )
                install_codex_manifest(archive, layer="pending", records=[record])
                state_path = install_pending_state(archive, record)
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
                    elif scenario == "hash":
                        item["source_sha256"] = "0" * 64
                    state_path.write_text(
                        json.dumps(state, ensure_ascii=False), encoding="utf-8"
                    )
                payload = run_reader_json(archive, live, query)

            self.assertTrue(payload["routing"]["pending_manifest_valid"])
            self.assertFalse(payload["routing"]["pending_state_valid"])
            self.assertFalse(payload["routing"]["pending_layer_valid"])
            self.assertFalse(
                any(
                    result["source"].startswith("未整理对话/")
                    for result in payload["results"]
                )
            )

    def test_reader_formal_v1_requires_explicit_unverified_opt_in(self) -> None:
        query = "LEGACY_V1_PROBE"
        with tempfile.TemporaryDirectory() as directory:
            archive, live = create_minimal_archive(Path(directory))
            _note, record = write_codex_layer_note(
                archive,
                layer="formal",
                title=query,
                body=query,
                strict=False,
            )
            install_codex_manifest(archive, layer="formal", records=[record])
            default_payload = run_reader_json(archive, live, query)
            opted_in = run_reader_json(
                archive, live, query, ["--include-unverified-v1"]
            )

        self.assertTrue(default_payload["routing"]["formal_manifest_valid"])
        self.assertEqual(
            default_payload["routing"]["formal_unverified_v1_records"], 1
        )
        self.assertFalse(
            any(
                result["source"].startswith("30_Codex会话/")
                for result in default_payload["results"]
            )
        )
        legacy_results = [
            result
            for result in opted_in["results"]
            if "legacy_unverified" in result["category"]
        ]
        self.assertTrue(legacy_results)
        self.assertTrue(
            all(result["trust"] == "unverified_legacy_v1" for result in legacy_results)
        )

    @unittest.skipIf(os.name == "nt", "Symlink creation may require elevation")
    def test_reader_rejects_codex_manifest_symlink_output(self) -> None:
        query = "CODEX_SYMLINK_INTEGRITY_PROBE"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive, live = create_minimal_archive(root)
            (live / "MEMORY.md").write_text(query, encoding="utf-8")
            note, record = write_codex_layer_note(
                archive, layer="formal", title=query, body=query
            )
            outside = root / "outside-codex.md"
            outside.write_text("CODEX_SYMLINK_TARGET_MUST_NOT_LEAK", encoding="utf-8")
            note.unlink()
            note.symlink_to(outside)
            record["output_sha256"] = hashlib.sha256(outside.read_bytes()).hexdigest()
            install_codex_manifest(archive, layer="formal", records=[record])
            payload = run_reader_json(archive, live, query)

        self.assertFalse(payload["routing"]["formal_manifest_valid"])
        self.assertNotIn(
            "CODEX_SYMLINK_TARGET_MUST_NOT_LEAK",
            json.dumps(payload, ensure_ascii=False),
        )

    def test_reader_reads_only_verified_chatgpt_official_export_notes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive, live = create_minimal_archive(Path(directory))
            _, record = write_chatgpt_note(archive)
            write_jsonl(
                archive / "90_导入管理/chatgpt_manifest.jsonl", [record]
            )
            payload = run_reader_json(archive, live, "OFFICIAL_EXPORT_PROBE")

        routing = payload["routing"]
        self.assertTrue(routing["chatgpt_manifest_valid"])
        self.assertEqual(routing["chatgpt_manifest_records"], 1)
        self.assertEqual(routing["chatgpt_sources_read"], 1)
        official = [
            result
            for result in payload["results"]
            if result["category"].startswith("chatgpt_official")
        ]
        self.assertTrue(official)
        self.assertTrue(
            all(
                result["source"].startswith("35_ChatGPT云端会话/")
                for result in official
            )
        )

    def test_reader_discovers_importer_named_chatgpt_official_memory(self) -> None:
        query = "OFFICIAL_MEMORY_DISCOVERY_PROBE"
        with tempfile.TemporaryDirectory() as directory:
            archive, live = create_minimal_archive(Path(directory))
            source_hash = hashlib.sha256(b"official-memory-source").hexdigest()
            note = (
                archive
                / "10_ChatGPT账户记忆"
                / "official-export-memory--0123456789ab.md"
            )
            note.write_text(
                "\n".join(
                    [
                        "---",
                        "archive_type: chatgpt_export_memory",
                        'source_member: "memories.json"',
                        f'source_sha256: "{source_hash}"',
                        'import_version: "public-v1"',
                        "---",
                        "",
                        "# ChatGPT official export memory",
                        "",
                        "````json",
                        json.dumps({"memory": query}),
                        "````",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            payload = run_reader_json(archive, live, query)

        matches = [
            result
            for result in payload["results"]
            if result["category"] == "chatgpt_official_memory"
        ]
        self.assertTrue(matches)
        self.assertEqual(
            matches[0]["source"],
            "10_ChatGPT账户记忆/official-export-memory--0123456789ab.md",
        )

    def test_reader_rejects_invalid_chatgpt_layer_without_blocking_live_memory(
        self,
    ) -> None:
        query = "ISOLATION_PROBE_TOKEN"
        scenarios = (
            "damaged_manifest",
            "missing_manifest",
            "unregistered_note",
            "duplicate_record",
            "path_escape",
            "hash_mismatch",
            "source_mismatch",
            "archive_key_mismatch",
            "frontmatter_identity_mismatch",
            "frontmatter_duplicate_key",
        )
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                with tempfile.TemporaryDirectory() as directory:
                    archive, live = create_minimal_archive(Path(directory))
                    (live / "MEMORY.md").write_text(
                        f"{query}\nSAFE_LIVE_MEMORY_EVIDENCE\n",
                        encoding="utf-8",
                    )
                    note, record = write_chatgpt_note(
                        archive,
                        title=query,
                        body=f"{query}\nCHATGPT_LAYER_MUST_NOT_LEAK",
                    )
                    manifest = archive / "90_导入管理/chatgpt_manifest.jsonl"
                    write_jsonl(manifest, [record])

                    if scenario == "damaged_manifest":
                        manifest.write_text("{not-json\n", encoding="utf-8")
                    elif scenario == "missing_manifest":
                        manifest.unlink()
                    elif scenario == "unregistered_note":
                        write_chatgpt_note(
                            archive,
                            conversation_id="unregistered-conversation",
                            relative=(
                                "35_ChatGPT云端会话/2026/07/"
                                "unregistered.md"
                            ),
                            title=query,
                            body=query,
                        )
                    elif scenario == "duplicate_record":
                        write_jsonl(manifest, [record, record])
                    elif scenario == "path_escape":
                        record["output_path"] = "../outside.md"
                        write_jsonl(manifest, [record])
                    elif scenario == "hash_mismatch":
                        record["output_sha256"] = "0" * 64
                        write_jsonl(manifest, [record])
                    elif scenario == "source_mismatch":
                        record["source"] = "unverified_export"
                        write_jsonl(manifest, [record])
                    elif scenario == "archive_key_mismatch":
                        record["archive_key"] = "chatgpt-wrong"
                        write_jsonl(manifest, [record])
                    elif scenario == "frontmatter_identity_mismatch":
                        text = note.read_text(encoding="utf-8").replace(
                            'conversation_id: "conversation-example"',
                            'conversation_id: "different-conversation"',
                        )
                        note.write_text(text, encoding="utf-8")
                        record["output_sha256"] = hashlib.sha256(
                            note.read_bytes()
                        ).hexdigest()
                        write_jsonl(manifest, [record])
                    elif scenario == "frontmatter_duplicate_key":
                        text = note.read_text(encoding="utf-8").replace(
                            "source: chatgpt_official_export",
                            "source: chatgpt_official_export\n"
                            "source: chatgpt_official_export",
                        )
                        note.write_text(text, encoding="utf-8")
                        record["output_sha256"] = hashlib.sha256(
                            note.read_bytes()
                        ).hexdigest()
                        write_jsonl(manifest, [record])

                    payload = run_reader_json(archive, live, query)

                self.assertFalse(payload["routing"]["chatgpt_manifest_valid"])
                sources = [result["source"] for result in payload["results"]]
                self.assertTrue(
                    any(source == "live-memory/MEMORY.md" for source in sources)
                )
                self.assertFalse(
                    any(
                        source.startswith("35_ChatGPT云端会话/")
                        for source in sources
                    )
                )
                combined = json.dumps(payload, ensure_ascii=False)
                self.assertNotIn("CHATGPT_LAYER_MUST_NOT_LEAK", combined)

    @unittest.skipIf(os.name == "nt", "Symlink creation may require elevation")
    def test_reader_rejects_chatgpt_layer_symlink_without_reading_target(
        self,
    ) -> None:
        query = "CHATGPT_SYMLINK_PROBE"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive, live = create_minimal_archive(root)
            (live / "MEMORY.md").write_text(query, encoding="utf-8")
            note, record = write_chatgpt_note(
                archive, title=query, body=query
            )
            outside = root / "outside-chatgpt.md"
            outside.write_text(
                "---\nsource: chatgpt_official_export\n---\n"
                "SYMLINK_TARGET_MUST_NOT_LEAK\n",
                encoding="utf-8",
            )
            note.unlink()
            note.symlink_to(outside)
            record["output_sha256"] = hashlib.sha256(
                outside.read_bytes()
            ).hexdigest()
            write_jsonl(
                archive / "90_导入管理/chatgpt_manifest.jsonl", [record]
            )
            payload = run_reader_json(archive, live, query)

        self.assertFalse(payload["routing"]["chatgpt_manifest_valid"])
        combined = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("SYMLINK_TARGET_MUST_NOT_LEAK", combined)
        self.assertTrue(
            any(
                result["source"] == "live-memory/MEMORY.md"
                for result in payload["results"]
            )
        )

    @unittest.skipIf(os.name == "nt", "Symlink creation may require elevation")
    def test_reader_rejects_direct_source_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive, live = create_minimal_archive(root)
            outside = root / "outside.md"
            outside.write_text(
                "SYMLINK_PROBE_TOKEN\nLEAKED_OUTSIDE_PAYLOAD",
                encoding="utf-8",
            )
            link = archive / "20_Codex记忆/MEMORY.md"
            link.symlink_to(outside)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = reader.main(
                    [
                        "--query",
                        "SYMLINK_PROBE_TOKEN",
                        "--archive-root",
                        str(archive),
                        "--live-memory-root",
                        str(live),
                    ]
                )
            output = stdout.getvalue()
        self.assertEqual(code, 0)
        self.assertNotIn("LEAKED_OUTSIDE_PAYLOAD", output)
        self.assertIn("路径越出配置根目录", output)


if __name__ == "__main__":
    unittest.main()
