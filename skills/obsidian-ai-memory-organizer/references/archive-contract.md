# Archive contract

Read this file completely before an Organizer operation that may write, import, repair, or restructure archive content.

## Runtime roots and integrations

- `archive_root`: required through `--archive-root` or `OBSIDIAN_KBCM_ARCHIVE_ROOT`.
- `live_memory_root`: optional through `--live-memory-root`, `OBSIDIAN_KBCM_LIVE_MEMORY_ROOT`, `CODEX_HOME/memories`, or `~/.codex/memories`.
- `sessions_root`: optional input for an external Codex importer or synchronizer.
- ChatGPT official export ZIP: optional user-supplied input that must contain `conversations.json`.
- The public repository's `tools/` directory can provide reference implementations for the Codex builder, ChatGPT importer, synchronizer, and validator. Treat any missing tool as an optional external integration; never invent its command or assume that an older copy has the same interface.

Never guess an integration path or command from an old conversation. Inspect the configured tool's current help, source, and tests before use.

## Default archive layout

This method uses the following profile. It is not a universal Obsidian layout.

| Path | Role | Owner | Organizer access |
|---|---|---|---|
| `00_索引` | Navigation and formal import report | Formal importer | Read-only unless its owner performs an approved update |
| `10_ChatGPT账户记忆` | ChatGPT account-memory snapshot | Formal importer | Read-only source |
| `20_Codex记忆` | Codex memory snapshot | Formal importer | Read-only source |
| `30_Codex会话` | Formal Codex conversation snapshot | Formal importer | Never rewrite in place |
| `35_ChatGPT云端会话` | Verified ChatGPT official-export conversations | ChatGPT importer | Read-only except through the verified importer |
| `40_附件` | Archived binary attachments | Importer/synchronizer | Open one referenced item only; never bulk copy during review |
| `90_导入管理` | Formal import manifest/report | Formal importer | Audit only |
| `未整理对话` | Incremental Codex inbox | Optional hook synchronizer | Never hand-edit when managed |

Detect optional ChatGPT-cloud layers at runtime. Their presence alone does not prove that an official export was imported successfully; require a verified manifest/report.

## ChatGPT official-export audit invariants

`35_ChatGPT云端会话` and `90_导入管理/chatgpt_manifest.jsonl` are one importer-owned unit:

- If both are absent, the optional cloud-conversation layer is simply not installed.
- If exactly one exists, stop with an integrity error.
- Every manifest record must have `source: chatgpt_official_export` and unique non-empty `source_id`, `archive_key`, and `output_path` values.
- `archive_key` must equal `"chatgpt-" + sha256(source_id)[:16]`.
- `output_path` must be a forward-slash relative Markdown path below `35_ChatGPT云端会话`; absolute paths, parent traversal, backslashes, path escape, and symbolic-link components are invalid.
- The registered output must exist as a regular non-symlink file. Every Markdown file in the layer must have exactly one manifest registration.
- Note frontmatter must repeat `source`, `source_id`, `conversation_id == source_id`, and `archive_key` exactly.
- `output_sha256` must be a valid 64-digit SHA-256 and match the current note bytes.

The Organizer performs these checks read-only. Its report contains counts, issue categories, manifest-relative locations, and exception class names only; it must not print identity values, matched sensitive text, or absolute roots unless the user explicitly requests absolute roots for the general report.

Counts change as imports and hooks run. Never hard-code conversation, note, or state counts.

## Optional hook-managed inbox

When a compatible synchronizer is configured, it owns:

- `未整理对话/主任务/YYYY/MM/*.md`
- `未整理对话/子代理/YYYY/MM/*.md`
- `未整理对话/40_附件/**`
- `未整理对话/00_索引/会话索引.md`
- `未整理对话/00_索引/同步状态.md`
- `未整理对话/90_同步管理/manifest.jsonl`
- `未整理对话/90_同步管理/codex_sync_state.json`
- `未整理对话/90_同步管理/sync_report.json`
- `未整理对话/90_同步管理/codex_sync.lock`

A compatible hook atomically rebuilds an existing note when a thread changes, never creates a second note for a later turn, and can recover a user-renamed note by metadata.

Stop within a managed layer on duplicate `conversation_id`/`source_id`, duplicate `archive_key`, duplicate output path, missing registered output, frontmatter/manifest mismatch, unconfirmed filename-only identity, permission error, or lock error. Do not delete the lock or manufacture a replacement note.

Codex manifests and pending state use strict JSON parsing: duplicate object keys are errors. Manifest `source` is always `codex_session`; paths are canonical `/`-separated relative Markdown paths below the correct formal or pending `{主任务,子代理}` root; and neither a manifest, state file, managed directory, nor output may be a symlink. Duplicate identity keys in note frontmatter invalidate that note and therefore its managed layer.

Formal import version 2 or newer and every pending record require lowercase `source_sha256` and `output_sha256`, a matching output-file hash, a recomputed stable `archive_key`, and frontmatter `source: codex` with matching `source_id`, `conversation_id`, and `archive_key`. Pending state must independently agree with the manifest on thread ID, archive key, canonical output path, and source hash. Formal v1 is retained only as explicitly identified `unverified_v1` compatibility evidence; its presence must never be reported as fully verified provenance.

The same identity may appear once in `30_Codex会话` and once in `未整理对话`. This can represent an older formal snapshot plus a newer incremental note. Compare provenance and `updated_at` across layers.

## Conversation identity and schema

For Codex notes:

- `conversation_id == source_id == thread_id`
- `archive_key == "codex-" + sha256(thread_id)[:16]`
- manifest paths use `/` as the separator on every platform

For ChatGPT official-export notes:

- `conversation_id == source_id == exported conversation ID`
- `archive_key == "chatgpt-" + sha256(conversation_id)[:16]`
- a renamed note may be recovered only by one unique metadata identity; missing or duplicate identities stop the import

If short-key collisions occur, stop and use the full identity; never overwrite.

Common note frontmatter:

```text
archive_type, source, source_id, conversation_id, archive_key, title,
created_at, updated_at, source_locator, cwd, agent_path, is_subagent,
archived, user_message_count, assistant_message_count, attachment_count,
source_sha256, source_changed_during_import, imported_at, import_version, tags
```

Use metadata identity rather than filenames. Preserve the full conversation ID and short archive key in derived provenance.

## Consolidation destination

Do not create a parallel knowledge-card hierarchy by default. Use live Codex `memory_summary.md` and `MEMORY.md` as the compact retrieval layer and treat Obsidian copies as snapshots.

For persistent-memory changes, use only a host-authorized update mechanism. Otherwise prepare a reviewable candidate. Before adding a semantic layer, show its schema, migration plan, ownership, rollback path, and final effect, then wait for approval.

## Sensitive-data boundary

Do not assume any importer or synchronizer filters all sensitive visible messages. Before deriving knowledge, scan at least for common API/token formats, bearer/basic authorization, cookie headers, private-key blocks, credentials embedded in URLs, secret assignments, email addresses, and phone numbers.

The included audit scan is heuristic and reviews Markdown text only. It can miss secrets in binary attachments, unusual encodings, unsupported file types, or novel formats. Report category, relative path, and line only; never print the matched value.

## Import boundaries

- Do not use application cache blobs as ChatGPT conversations.
- Import only an explicitly supplied official ChatGPT ZIP whose verified importer locates `conversations.json`.
- Keep raw imported evidence separate from consolidated memory and indexes.
- Preserve source provenance and hashes.
- Run first-time imports into a new empty staging directory, validate it, and show the adoption effect before using it as an active archive.
- Never point a formal builder at an active archive or automatically replace an active archive.
- Do not run a manual synchronizer merely to refresh an otherwise healthy hook-managed inbox.
- Treat memory snapshots as snapshots; freshness differences are not automatically corruption.
