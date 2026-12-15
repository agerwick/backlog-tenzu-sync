# backlog-tenzu-sync

Sync a [Backlog.md](https://github.com/MrLesk/Backlog.md) project with a Tenzu kanban board. You need the `backlog` CLI on your PATH, Python 3.11 or newer, and access to a Tenzu 3.2 board over HTTPS, including its collaboration WebSocket.

## Install and run

Use [uv](https://docs.astral.sh/uv/getting-started/installation/) to install the Python dependencies. One installation can serve several projects:

```bash
tool="$HOME/wrk/tools/backlog-tenzu-sync"  # tool checkout
project="$HOME/wrk/test"  # project containing backlog/
uv sync --project "$tool"
ln -s "$tool/backlog_tenzu_sync.py" "$project/tenzu-sync"
install -m 600 "$tool/tenzu-sync.sample.toml" "$project/tenzu-sync.toml"  # first setup only
```

Set `board_url`, `username`, and `password` in the project config (`tenzu-sync.toml`). Keep it and `.tenzu-sync-state.json` out of Git. The state pairs task IDs with story numbers and records which changes have been copied. Keep a backup and run only one sync at a time.

```bash
cd "$project"
./tenzu-sync --dry-run
./tenzu-sync
```

The symlink uses the tool checkout's `.venv` and selects the project containing the symlink, even when invoked from another directory. No environment activation is needed. Alternatively, from the tool checkout, run `uv run python backlog_tenzu_sync.py --project-dir "$project"`. A dry run previews changes without editing either system or saving state. Exit codes: `0` success, `1` finished with warnings, `2` error.

## Sync conflicts

A title, description, or status conflicts when both sides change that field to different values since they last agreed. Without a shared baseline, different values also conflict, except that an empty description is filled from the other side. One-sided edits, including clearing a previously synced description, propagate automatically. Statuses are compared after applying the column mapping.

Conflicting fields are left unchanged unless you select a `--source-of-truth` for that run. The same choice applies to all three fields. Set a board-wide default (`backlog` or `tenzu`), choose for individual tasks, or combine them:

```bash
./tenzu-sync --dry-run --source-of-truth backlog --source-of-truth TASK-005=tenzu
```

In this example Backlog wins conflicts except for `TASK-005`, where Tenzu wins. Remove `--dry-run` to apply the changes. Comments and attachments are copied as new items and don't use this conflict rule.

## Descriptions

New tasks and stories copy the source description. Tenzu descriptions are read from the editor as plain text; outgoing text is written as paragraphs, saved, and re-read over a fresh connection. Set `push_descriptions = false` to prevent writes to Tenzu descriptions while still allowing imports.

If Backlog stores different text after an import or update, the sync warns and records what each side actually contains. It doesn't retry or repeat the warning while both copies are unchanged.

Reading rich text does not change it in Tenzu. If a push would replace formatting, lists, embeds, or other rich content, the sync warns and skips that description. To allow replacement for one task, add `--replace-rich-description TASK-005`; to allow it for all tasks, add `--replace-rich-descriptions`. This permits destructive replacement only when a description would otherwise be pushed; it does not resolve conflicts or override `push_descriptions = false`. Preview with `--dry-run` first.

## Other sync rules

| What | Behavior |
|---|---|
| Links and titles | New copies have a `[TASK-004]`[*] or `[Tz#6]`[**] prefix; originals keep their titles. A task's story URL is stored as a reference. Unlinked items with a unique matching story title (case-insensitive) link instead of creating a copy. Missing counterparts warn; nothing is deleted. |
| Status mapping | Status and column names match case-insensitively. Under `[status_map]`, `"To Do" = ["New", "Ready"]` reads either column as To Do and pushes to New. Tasks with no matching column are not exported. |
| Comments | New comments copy once in either direction as readable text. Rich styling is not copied. |
| Attachments | Every run checks `backlog-attachments/<TASK-ID>/` and the linked story for new files. Name collisions on download get a numbered suffix. Uploads skip subdirectories and hidden files and are limited to 100 MiB. Edits and deletions do not propagate. A rename counts as a new file. |

[*] `TASK` is replaced with what you chose as task prefix for your Backlog.md project

[**] `Tz` is just an abbreviation for Tenzu, and is not configurable

See [the sample config](tenzu-sync.sample.toml) for attachment settings and status mapping. Ignore the attachments folder in Git unless you intend to commit its contents.

Run the offline tests from the tool checkout:

```bash
./run_tests.sh
```
