# backlog-tenzu-sync

Two-way sync between a [Backlog.md](https://github.com/MrLesk/Backlog.md) project and one Tenzu kanban board. Python 3.11+, standard library only.

You can find Tenzu here:

- https://github.com/BIRU-Scop/tenzu-back
- https://github.com/BIRU-Scop/tenzu-front

## Setup per project

```bash
ln -s ~/path/to/backlog-tenzu-sync/backlog_tenzu_sync.py <project>/tenzu-sync
cp ~/path/to/backlog-tenzu-sync/tenzu-sync.sample.toml <project>/tenzu-sync.toml
chmod 600 <project>/tenzu-sync.toml   # then fill in board_url, username, password
<project>/tenzu-sync --dry-run
<project>/tenzu-sync
```

The project folder is the folder containing the symlink (or `--project-dir`); it must contain `backlog/`. Link state is kept in `.tenzu-sync-state.json` there. Keep both files out of version control.

## Rules

| What | Direction | Conflict |
|---|---|---|
| Title, status | both ways | Backlog wins if both changed since the last sync |
| Description | both ways | Not functional yet |
| Comments | both ways, copied once | — |
| Attachments | both ways between the story and `backlog-attachments/<task-id>/`, each file once | Local files are never overwritten; a clash gets a ` (2)` suffix |
| New items | unlinked tasks become stories, unlinked stories become tasks | Same title (ignoring case, one candidate) links instead |

Backlog.md has no attachments, so `backlog-attachments/<task-id>/` (e.g. `backlog-attachments/TASK-005/`) is the standard place for a task's files, including for tasks with no story. Every run checks each linked story: new story attachments are downloaded and new files in the folder (not hidden files or sub-folders; at most 100 MiB) are uploaded. The sync records which Tenzu attachment matches which local file, so nothing is sent back, including for links made before attachments were supported. Nothing is deleted on either side, and a deleted downloaded file is not fetched again. An edited file is not re-uploaded, and a renamed one counts as new. Set `download_attachments` / `upload_attachments = false` or change `attachments_dir` in `tenzu-sync.toml`. Add the folder to `.gitignore` unless you want the files committed.

New copies identify their origin in the title: a Tenzu story created from `TASK-004` starts with `[TASK-004]`, while a Backlog task created from Tenzu story 6 starts with `[Tz#6]`. Original titles and existing links are unchanged. Title edits sync without duplicating prefixes; removing a copy's prefix causes it to be restored. Origin is stored in the sync state, so keep that file when recovering links.

Status names must match the Tenzu column names (ignoring case) unless mapped in `[status_map]`. A status may map to several columns, e.g. `"To Do" = ["New", "Ready"]`: both columns read back as To Do, moving a story between them is not a change, and tasks pushed to Tenzu go to the first column. A column may belong to only one status. Nothing is ever deleted; missing counterparts are reported as warnings. Each task gets the story URL as a reference, so links can be rebuilt if the state file is lost.

An unmapped Backlog status is not created in Tenzu: the task remains unchanged and unlinked, with a warning on each run until its status is mapped. Action logs show the destination first and identify the source as `Backlog:<status>:<task-id> "<title>"` or `Tenzu:<status>:#<ref> "<title>"`.

Exit codes: 0 OK, 1 finished with warnings, 2 error.

## Limits

- Tenzu's REST API does not return description text, so Tenzu-side description edits cannot be copied back.
- Tenzu's REST API accepts updates to the description, but does not update the description displayed in Tenzu
- Comments use Tenzu's BlockNote JSON format on the wire. The sync extracts readable text for Backlog and wraps outgoing text in editor paragraphs; rich-text styling is not preserved. Unsupported inline content stops the sync rather than silently dropping it.
- Comments already recorded as synced are not replayed after a format fix. Repair old JSON/blank comments manually; do not delete the sync state, which could duplicate comments and other items.
- The attachment list is fetched for every linked story on each run. A file added by hand with the same name as a story attachment that has not been downloaded yet is not matched: the story copy is downloaded as ` (2)` and the local file is uploaded.
- Do not run two syncs at the same time.

## Tests

```bash
python3 -m unittest discover -s tests
```
