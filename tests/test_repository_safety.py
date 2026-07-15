from __future__ import annotations

from pathlib import Path
import re
import sys
import unittest


sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
TEXT_SUFFIXES = {
    ".example",
    ".json",
    ".md",
    ".py",
    ".toml",
    ".txt",
    ".yaml",
    ".yml",
}

PRIVATE_PATTERNS = {
    "macOS home path": re.compile(r"/Users/[A-Za-z0-9._-]+/"),
    "Linux home path": re.compile(r"/home/[A-Za-z0-9._-]+/"),
    "Windows home path": re.compile(
        r"(?i)\b[A-Z]:\\Users\\[A-Za-z0-9._-]+\\"
    ),
    "fixed Homebrew shebang": re.compile(r"^#!/opt/homebrew/", re.MULTILINE),
    "OpenAI-style credential": re.compile(
        r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}\b"
    ),
    "GitHub-style credential": re.compile(
        r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|"
        r"github_pat_[A-Za-z0-9_]{20,})\b"
    ),
    "AWS access key": re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "email address": re.compile(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
    ),
    "Chinese mobile number": re.compile(r"(?:\+?86[ -]?)?1[3-9][0-9]{9}"),
    "internal Codex thread URI": re.compile(r"\bthread://[A-Za-z0-9-]+"),
    "bearer credential": re.compile(r"\bBearer [A-Za-z0-9._~+/-]{16,}={0,2}\b"),
    "basic credential": re.compile(r"\bBasic [A-Za-z0-9+/]{16,}={0,2}\b"),
    "private key block": re.compile(
        r"-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
    ),
    "credential in URL": re.compile(
        r"(?i)https?://[^\s/:@]+:[^\s/@]+@[^\s/]+"
    ),
}


def repository_text_files() -> list[Path]:
    result: list[Path] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or ".git" in path.parts:
            continue
        if "__pycache__" in path.parts:
            continue
        if path.name == ".gitignore" or path.suffix.lower() in TEXT_SUFFIXES:
            result.append(path)
    return sorted(result)


class RepositorySafetyTests(unittest.TestCase):
    def test_no_private_paths_or_live_credentials(self) -> None:
        problems: list[str] = []
        for path in repository_text_files():
            text = path.read_text(encoding="utf-8", errors="replace")
            for label, pattern in PRIVATE_PATTERNS.items():
                if pattern.search(text):
                    problems.append(
                        f"{path.relative_to(ROOT).as_posix()}: {label}"
                    )
        self.assertEqual(problems, [], "\n".join(problems))

    def test_private_artifact_names_are_absent(self) -> None:
        forbidden_names = {
            "conversations.json",
            "codex_sync_state.json",
            "manifest.jsonl",
            "sync_report.json",
        }
        found = [
            path.relative_to(ROOT).as_posix()
            for path in ROOT.rglob("*")
            if path.is_file()
            and ".git" not in path.parts
            and "__pycache__" not in path.parts
            and path.name in forbidden_names
        ]
        self.assertEqual(found, [])

    def test_archive_outputs_are_ignored_by_default(self) -> None:
        rules = {
            line.strip()
            for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        required = {
            "*.zip",
            "*.jsonl",
            "*.json",
            "chat.html",
            "conversations.json",
            "30_Codex会话/",
            "35_ChatGPT云端会话/",
            "40_附件/",
            "90_导入管理/",
            "未整理对话/",
        }
        self.assertTrue(required.issubset(rules), sorted(required - rules))


if __name__ == "__main__":
    unittest.main()
