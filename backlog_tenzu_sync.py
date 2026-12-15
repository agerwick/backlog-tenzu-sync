#!/usr/bin/env python3
"""Two-way sync between a Backlog.md project and one Tenzu kanban board.

Why this exists: Backlog.md is where the work is planned; the Tenzu board is a
read-mostly view for people who rarely look at it. The sync keeps the two in step
without making Tenzu a second source of truth.

How it works:
- The script is meant to be symlinked into a project folder. It uses the folder
  containing the *symlink* (not the resolved script) as the project folder, reads
  `tenzu-sync.toml` there and drives the `backlog` CLI in that folder. It never
  edits Backlog.md files directly.
- Links between tasks and stories, plus the last synced title/status/description,
  are cached in `.tenzu-sync-state.json` next to the config. The Backlog task also
  gets the story URL as a reference, so the link is visible to people.
- Title and status: a field changed only on one side is copied to the other; if
  both changed since the last sync, Backlog wins.
- Description: Backlog -> Tenzu only. Tenzu's REST API does not return description
  text, so a Tenzu-side edit is only detected (via descriptionUpdatedAt) and noted
  as a Backlog comment that links to the story.
- Comments: new comments on either side are copied to the other once.
- Attachments: both ways, between a linked story and `backlog-attachments/<TASK-ID>/`
  (Backlog.md has no attachments). Story attachments are downloaded once and new
  local files are uploaded once; the pairing is recorded so nothing bounces back.
  Existing files are never overwritten (a name clash gets a " (2)" suffix), nothing
  is deleted on either side, and edited files are not re-sent.
- Unlinked tasks become stories and unlinked stories become tasks. Items with
  identical titles (ignoring case) are linked instead of duplicated.
- Nothing is ever deleted. Missing counterparts are reported.

What it does NOT protect against: two sync runs at the same time, or the config
file being readable by other users (a warning is printed if it is).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import stat
import subprocess  # nosec B404 - runs the configured backlog CLI without a shell
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    sys.exit("backlog-tenzu-sync needs Python 3.11 or newer (tomllib).")

CONFIG_FILE_NAME = "tenzu-sync.toml"
STATE_FILE_NAME = ".tenzu-sync-state.json"
STATE_VERSION = 1
PAGE_SIZE = 100
HTTP_TIMEOUT_SECONDS = 30
SYNC_COMMENT_AUTHOR = "@tenzu-sync"
BOARD_URL_PATTERN = re.compile(
    r"^(?P<base>https?://[^/]+)/workspace/(?P<workspace>[^/]+)/project/(?P<project>[^/]+)"
    r"/kanban/(?P<workflow>[^/?#]+)/?$"
)
DEFAULT_STORY_URL_TEMPLATE = "{base}/workspace/{workspace}/project/{project}/story/{ref}"
DEFAULT_ATTACHMENTS_DIR = "backlog-attachments"
DOWNLOAD_CHUNK_BYTES = 1024 * 1024
MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # Tenzu's documented limit for one attachment
UPLOAD_TIMEOUT_SECONDS = 300
UNSAFE_FILENAME_CHARACTERS = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


# --------------------------------------------------------------------------- pure logic


def merge_field(backlog_value: Any, tenzu_value: Any, cached_value: Any) -> tuple[str, Any]:
    """Decide how to reconcile one field using the value cached at the last sync.

    Returns ("none" | "push" | "pull", final_value). "push" writes to Tenzu,
    "pull" writes to Backlog. When both sides changed (or nothing is cached), Backlog wins.
    """
    if backlog_value == tenzu_value:
        return "none", backlog_value
    backlog_changed = backlog_value != cached_value
    tenzu_changed = tenzu_value != cached_value
    if tenzu_changed and not backlog_changed:
        return "pull", tenzu_value
    return "push", backlog_value


def normalize_text(text: str) -> str:
    return " ".join((text or "").split())


def text_hash(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def backlog_comment_safe(text: str) -> str:
    """Backlog.md reserves standalone '---' lines in comments as separators."""
    return "\n".join("- - -" if line.strip() == "---" else line for line in text.splitlines())


def encode_tenzu_comment(text: str) -> str:
    """Serialize plain text as the BlockNote document expected by Tenzu's editor."""
    return json.dumps(
        [
            {
                "id": str(uuid.uuid4()),
                "type": "paragraph",
                "props": {
                    "backgroundColor": "default",
                    "textColor": "default",
                    "textAlignment": "left",
                },
                "content": [{"type": "text", "text": line, "styles": {}}] if line else [],
                "children": [],
            }
            for line in text.split("\n")
        ],
        ensure_ascii=False,
    )


def decode_tenzu_comment(text: str) -> str:
    """Extract readable text from BlockNote JSON; retain legacy plain-text comments."""
    try:
        blocks = json.loads(text)
    except json.JSONDecodeError:
        return text
    if not isinstance(blocks, list) or not all(
        isinstance(block, dict) and "type" in block for block in blocks
    ):
        return text

    def inline_text(content: Any) -> str:
        if not isinstance(content, list):
            raise RuntimeError("Unsupported Tenzu comment content; comment was not synced")
        result = []
        for item in content:
            if not isinstance(item, dict):
                raise RuntimeError("Invalid Tenzu comment inline item; comment was not synced")
            if isinstance(item.get("text"), str):
                result.append(item["text"])
            elif item.get("type") == "link" and isinstance(item.get("href"), str):
                label = inline_text(item["content"])
                result.append(f"[{label}]({item['href']})")
            else:
                raise RuntimeError(
                    f"Unsupported Tenzu comment inline type {item.get('type')!r}; "
                    "comment was not synced"
                )
        return "".join(result)

    def block_text(block: dict[str, Any]) -> str:
        content = block.get("content", [])
        if isinstance(content, dict) and content.get("type") == "tableContent":
            value = "\n".join(
                " | ".join(inline_text(cell) for cell in row["cells"])
                for row in content["rows"]
            )
        else:
            value = inline_text(content)
        if block["type"] in ("bulletListItem", "numberedListItem"):
            value = ("- " if block["type"] == "bulletListItem" else "1. ") + value
        elif block["type"] == "checkListItem":
            value = ("- [x] " if block.get("props", {}).get("checked") else "- [ ] ") + value
        if block["type"] in ("image", "file", "video", "audio"):
            props = block.get("props", {})
            value = f"{props.get('caption') or props.get('name') or block['type']}: {props.get('url', '')}"
        children = block.get("children", [])
        if children:
            value += "\n" + "\n".join(
                "  " + line for child in children for line in block_text(child).splitlines()
            )
        return value

    return "\n".join(block_text(block) for block in blocks).strip()


def comment_text(comment: Any) -> str:
    """Return a Backlog comment's text; tolerant because the JSON shape is not documented."""
    if isinstance(comment, str):
        return comment
    if isinstance(comment, dict):
        for key in ("body", "text", "content", "comment", "message"):
            if isinstance(comment.get(key), str):
                return comment[key]
    return ""


def comment_author(comment: Any) -> str:
    if isinstance(comment, dict):
        for key in ("author", "by", "createdBy"):
            if isinstance(comment.get(key), str) and comment[key]:
                return comment[key]
    return "unknown"


def parse_board_url(board_url: str) -> dict[str, str]:
    match = BOARD_URL_PATTERN.match(board_url.strip())
    if not match:
        raise SystemExit(
            "board_url must look like https://host/workspace/<id>/project/<id>/kanban/<workflow-slug>"
        )
    return match.groupdict()


def safe_attachment_name(name: str, attachment_id: str) -> str:
    """Return a file name that cannot leave the task folder or hide as a dotfile.

    Tenzu stores the uploader's original name, which may contain path separators,
    control characters or characters Windows refuses.
    """
    cleaned = UNSAFE_FILENAME_CHARACTERS.sub("_", name.replace("\\", "/").rsplit("/", 1)[-1]).strip()
    cleaned = cleaned.lstrip(".").strip()
    return cleaned[:200] or f"attachment-{attachment_id}"


def multipart_file_body(file_name: str, data: bytes) -> tuple[bytes, str]:
    """Build a multipart/form-data body with one `file` field; returns (body, content type)."""
    boundary = f"tenzu-sync-{uuid.uuid4().hex}"
    quoted_name = re.sub(r'["\\\r\n]', "_", file_name)
    file_type = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{quoted_name}"\r\n'
        f"Content-Type: {file_type}\r\n\r\n"
    ).encode("utf-8")
    return head + data + f"\r\n--{boundary}--\r\n".encode("ascii"), f"multipart/form-data; boundary={boundary}"


def local_attachment_files(folder: Path) -> list[Path]:
    """Regular files directly in `folder`, sorted; hidden files and sub-folders are ignored."""
    if not folder.is_dir():
        return []
    return sorted(path for path in folder.iterdir() if path.is_file() and not path.name.startswith("."))


def free_attachment_path(folder: Path, name: str) -> Path:
    """Return `folder/name`, or `folder/stem (2).ext` etc. if that name is taken."""
    candidate = folder / name
    stem, suffix = Path(name).stem, Path(name).suffix
    counter = 2
    while candidate.exists():
        candidate = folder / f"{stem} ({counter}){suffix}"
        counter += 1
    return candidate


class _DropAuthorizationOnForeignRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never send the Tenzu token to another host (e.g. object storage)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_request is not None and (
            urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc
        ):
            new_request.remove_header("Authorization")
        return new_request


# --------------------------------------------------------------------------- config / state


@dataclass
class Config:
    project_dir: Path
    board: dict[str, str]
    username: str
    password: str
    backlog_command: str = "backlog"
    push_descriptions: bool = True
    story_url_template: str = DEFAULT_STORY_URL_TEMPLATE
    download_attachments: bool = True
    upload_attachments: bool = True
    # Relative to the project folder; one sub-folder per Backlog task id.
    attachments_dir: str = DEFAULT_ATTACHMENTS_DIR
    # Backlog status -> Tenzu column names; the first is used when pushing.
    status_map: dict[str, list[str]] = field(default_factory=dict)
    # Statuses from backlog/config.yml, used to restore their exact spelling.
    backlog_statuses: list[str] = field(default_factory=list)

    def story_url(self, ref: int) -> str:
        return self.story_url_template.format(ref=ref, **self.board)

    def attachment_folder(self, task_id: str) -> Path:
        return self.project_dir / self.attachments_dir / task_id

    def tenzu_status_name(self, backlog_status: str) -> str:
        columns = self.status_map.get(backlog_status)
        return columns[0] if columns else backlog_status

    def backlog_status_name(self, tenzu_status: str) -> str:
        for backlog_status, columns in self.status_map.items():
            if tenzu_status.lower() in (column.lower() for column in columns):
                return backlog_status
        # Unmapped columns match a Backlog status ignoring case ("In progress" -> "In Progress").
        for backlog_status in self.backlog_statuses:
            if backlog_status.lower() == tenzu_status.lower():
                return backlog_status
        return tenzu_status


def read_backlog_statuses(project_dir: Path) -> list[str]:
    """Return the `statuses: [...]` list from backlog/config.yml, or [] if it is absent."""
    path = project_dir / "backlog" / "config.yml"
    if not path.is_file():
        return []
    match = re.search(r"^statuses:\s*\[(.*)\]\s*$", path.read_text(encoding="utf-8"), re.MULTILINE)
    if not match:
        return []
    return [item.strip().strip("\"'") for item in match.group(1).split(",") if item.strip()]


def normalize_status_map(raw: dict[str, Any]) -> dict[str, list[str]]:
    """Accept `"To Do" = "New"` or `"To Do" = ["New", "Ready"]`; refuse ambiguous columns.

    Several columns may map to one Backlog status, but one column may not map to two
    statuses, because pulling it into Backlog would then be ambiguous.
    """
    result: dict[str, list[str]] = {}
    owner: dict[str, str] = {}
    for backlog_status, value in raw.items():
        columns = [value] if isinstance(value, str) else list(value)
        if not columns or not all(isinstance(column, str) and column for column in columns):
            raise SystemExit(f"status_map[{backlog_status!r}] must be a column name or a non-empty list")
        for column in columns:
            previous = owner.setdefault(column.lower(), backlog_status)
            if previous != backlog_status:
                raise SystemExit(
                    f"status_map: Tenzu column {column!r} is mapped to both {previous!r} and {backlog_status!r}"
                )
        result[backlog_status] = columns
    return result


def load_config(project_dir: Path) -> Config:
    path = project_dir / CONFIG_FILE_NAME
    if not path.is_file():
        raise SystemExit(f"Missing {path}. Copy tenzu-sync.sample.toml there and fill it in.")
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        print(f"WARNING: {path} contains a password and is readable by others; chmod 600 it.")
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    missing = [key for key in ("board_url", "username", "password") if not raw.get(key)]
    if missing:
        raise SystemExit(f"{path} is missing: {', '.join(missing)}")
    return Config(
        project_dir=project_dir,
        board=parse_board_url(raw["board_url"]),
        username=raw["username"],
        password=raw["password"],
        backlog_command=raw.get("backlog_command", "backlog"),
        push_descriptions=bool(raw.get("push_descriptions", True)),
        story_url_template=raw.get("story_url_template", DEFAULT_STORY_URL_TEMPLATE),
        download_attachments=bool(raw.get("download_attachments", True)),
        upload_attachments=bool(raw.get("upload_attachments", True)),
        attachments_dir=raw.get("attachments_dir", DEFAULT_ATTACHMENTS_DIR),
        status_map=normalize_status_map(raw.get("status_map", {})),
        backlog_statuses=read_backlog_statuses(project_dir),
    )


def empty_link_state(ref: int) -> dict[str, Any]:
    return {
        "ref": ref,
        "title": None,
        "status": None,
        "description_hash": None,
        "tenzu_description_updated_at": None,
        "seen_backlog_comments": [],
        "seen_tenzu_comments": [],
        # Tenzu attachment id -> file name in the task's attachment folder (downloaded or uploaded).
        "attachments": {},
    }


def load_state(project_dir: Path, board_key: str) -> dict[str, Any]:
    path = project_dir / STATE_FILE_NAME
    if not path.is_file():
        return {"version": STATE_VERSION, "board": board_key, "links": {}}
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("board") != board_key:
        raise SystemExit(
            f"{path} belongs to board {state.get('board')!r}, not {board_key!r}. "
            "Move it away if the board really changed."
        )
    return state


def save_state(project_dir: Path, state: dict[str, Any]) -> None:
    path = project_dir / STATE_FILE_NAME
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


# --------------------------------------------------------------------------- Tenzu API


class TenzuError(RuntimeError):
    pass


class TenzuClient:
    def __init__(self, config: Config):
        self.base = config.board["base"]
        self.username = config.username
        self._password = config.password
        self._access: str | None = None

    def login(self) -> None:
        data = self._request(
            "POST", "/api/v1/auth/token",
            {"username": self.username, "password": self._password}, auth=False,
        )
        self._access = data["access"]
        self.username = data.get("username", self.username)

    def _request(self, method: str, path: str, body: Any = None, auth: bool = True,
                 retry_login: bool = True, raw: bytes | None = None, content_type: str | None = None,
                 timeout: int = HTTP_TIMEOUT_SECONDS) -> Any:
        """Send JSON `body`, or `raw` bytes with `content_type` (used for multipart uploads)."""
        payload = raw if raw is not None else (None if body is None else json.dumps(body).encode("utf-8"))
        request = urllib.request.Request(self.base + path, data=payload, method=method)
        request.add_header("Accept", "application/json")
        if payload is not None:
            request.add_header("Content-Type", content_type or "application/json")
        if auth:
            request.add_header("Authorization", f"Bearer {self._access}")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310 - URL from config
                text = response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            if error.code == 401 and auth and retry_login:
                self.login()  # access tokens are short-lived; log in again once
                return self._request(method, path, body, auth, retry_login=False, raw=raw,
                                     content_type=content_type, timeout=timeout)
            detail = error.read().decode("utf-8", "replace")[:500]
            raise TenzuError(f"{method} {path} -> HTTP {error.code}: {detail}") from None
        if not text:
            return None
        decoded = json.loads(text)
        return decoded.get("data", decoded) if isinstance(decoded, dict) else decoded

    def _paged(self, path: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = self._request("GET", f"{path}?offset={offset}&limit={PAGE_SIZE}") or []
            items.extend(page)
            if len(page) < PAGE_SIZE:
                return items
            offset += PAGE_SIZE

    def workflow(self, project_id: str, slug: str) -> dict[str, Any]:
        return self._request(
            "GET", f"/api/v1/projects/{project_id}/workflows/by_slug/{urllib.parse.quote(slug)}"
        )

    def stories(self, workflow_id: str) -> list[dict[str, Any]]:
        return self._paged(f"/api/v1/workflows/{workflow_id}/stories")

    def story(self, project_id: str, ref: int) -> dict[str, Any] | None:
        try:
            return self._request("GET", f"/api/v1/projects/{project_id}/stories/{ref}")
        except TenzuError as error:
            if "HTTP 404" in str(error):
                return None
            raise

    def create_story(self, workflow_id: str, title: str, description: str | None,
                     status_id: str) -> dict[str, Any]:
        body: dict[str, Any] = {"title": title, "statusId": status_id}
        if description is not None:
            body["description"] = description
        return self._request("POST", f"/api/v1/workflows/{workflow_id}/stories", body)

    def update_story(self, project_id: str, ref: int, version: int,
                     changes: dict[str, Any]) -> dict[str, Any]:
        path = f"/api/v1/projects/{project_id}/stories/{ref}"
        try:
            return self._request("PATCH", path, {"version": version, **changes})
        except TenzuError:
            # Someone saved the story since we read it. Backlog wins, so retry once on the new version.
            current = self.story(project_id, ref)
            if current is None:
                raise
            return self._request("PATCH", path, {"version": current["version"], **changes})

    def comments(self, project_id: str, ref: int) -> list[dict[str, Any]]:
        return self._paged(f"/api/v1/projects/{project_id}/stories/{ref}/comments")

    def add_comment(self, project_id: str, ref: int, text: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/projects/{project_id}/stories/{ref}/comments",
            {"text": encode_tenzu_comment(text)}
        )

    def attachments(self, project_id: str, ref: int) -> list[dict[str, Any]]:
        return self._request("GET", f"/api/v1/projects/{project_id}/stories/{ref}/attachments") or []

    def upload_attachment(self, project_id: str, ref: int, source: Path) -> dict[str, Any]:
        """Upload one local file as a story attachment; returns Tenzu's attachment record."""
        body, content_type = multipart_file_body(source.name, source.read_bytes())
        return self._request(
            "POST", f"/api/v1/projects/{project_id}/stories/{ref}/attachments",
            raw=body, content_type=content_type, timeout=UPLOAD_TIMEOUT_SECONDS,
        )

    def download_attachment(self, attachment_id: str, target: Path, retry_login: bool = True) -> None:
        """Stream one attachment into `target` (a new file); a partial download is removed."""
        path = f"/api/v1/stories/attachments/{urllib.parse.quote(str(attachment_id))}"
        request = urllib.request.Request(self.base + path, method="GET")
        request.add_header("Authorization", f"Bearer {self._access}")
        opener = urllib.request.build_opener(_DropAuthorizationOnForeignRedirect())
        try:
            response = opener.open(request, timeout=HTTP_TIMEOUT_SECONDS)  # nosec B310 - URL from config
        except urllib.error.HTTPError as error:
            if error.code == 401 and retry_login:
                self.login()
                return self.download_attachment(attachment_id, target, retry_login=False)
            raise TenzuError(f"GET {path} -> HTTP {error.code}") from None
        with response, target.open("xb") as handle:  # "x": never replace an existing file
            try:
                while chunk := response.read(DOWNLOAD_CHUNK_BYTES):
                    handle.write(chunk)
            except BaseException:
                handle.close()
                target.unlink(missing_ok=True)
                raise


# --------------------------------------------------------------------------- Backlog CLI


class BacklogClient:
    def __init__(self, config: Config):
        self.command = config.backlog_command
        self.cwd = config.project_dir

    def _run(self, *args: str) -> str:
        result = subprocess.run(  # nosec B603 - configured executable, argument list, no shell
            [self.command, *args], cwd=self.cwd, capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            raise RuntimeError(f"backlog {' '.join(args[:3])} failed: {result.stderr.strip()[:500]}")
        return result.stdout

    def task_ids(self) -> list[str]:
        listing = json.loads(self._run("task", "list", "--json"))
        return [task["id"] for task in listing.get("tasks", [])]

    def task(self, task_id: str) -> dict[str, Any]:
        return json.loads(self._run("task", "view", task_id, "--json"))["task"]

    def create(self, title: str, *args: str) -> str:
        # The created ID is found by comparing listings, so no output text is parsed.
        before = set(self.task_ids())
        self._run("task", "create", title, *args)
        created = [task_id for task_id in self.task_ids() if task_id not in before]
        if len(created) != 1:
            raise RuntimeError(f"Could not identify the task created for {title!r}")
        return created[0]

    def edit(self, task_id: str, *args: str) -> None:
        self._run("task", "edit", task_id, *args)

    def comment(self, task_id: str, text: str, author: str) -> None:
        self.edit(task_id, "--comment", backlog_comment_safe(text), "--comment-author", author)


# --------------------------------------------------------------------------- sync


class Sync:
    def __init__(self, config: Config, dry_run: bool):
        self.config = config
        self.dry_run = dry_run
        self.tenzu = TenzuClient(config)
        self.backlog = BacklogClient(config)
        self.project_id = config.board["project"]
        self.board_key = (
            f"{config.board['base']}/project/{config.board['project']}"
            f"/kanban/{config.board['workflow']}"
        )
        self.state = load_state(config.project_dir, self.board_key)
        self.changes = 0
        self.warnings = 0

    # -- helpers

    def act(self, message: str) -> bool:
        """Log an action; return True when it should actually be performed."""
        self.changes += 1
        print(("[dry-run] " if self.dry_run else "") + message, flush=True)
        return not self.dry_run

    def warn(self, message: str) -> None:
        self.warnings += 1
        print(f"WARNING: {message}", flush=True)

    def tenzu_status_name(self, backlog_status: str) -> str:
        return self.config.tenzu_status_name(backlog_status)

    def backlog_status_name(self, tenzu_status: str) -> str:
        # Statuses are compared as Backlog names, so moving New -> Ready is not a change.
        return self.config.backlog_status_name(tenzu_status)

    def status_id(self, backlog_status: str) -> str | None:
        return self.status_ids.get(self.tenzu_status_name(backlog_status).lower())

    def linked_refs(self) -> set[int]:
        return {link["ref"] for link in self.state["links"].values()}

    # -- entry point

    def run(self) -> int:
        self.tenzu.login()
        workflow = self.tenzu.workflow(self.project_id, self.config.board["workflow"])
        self.workflow_id = workflow["id"]
        self.status_ids = {status["name"].lower(): status["id"] for status in workflow["statuses"]}
        self.status_names = {status["id"]: status["name"] for status in workflow["statuses"]}
        print(f"Syncing {self.config.project_dir} with {self.board_key} as {self.tenzu.username}",
              flush=True)

        tasks = {task_id: self.backlog.task(task_id) for task_id in self.backlog.task_ids()}
        stories = {story["ref"]: story for story in self.tenzu.stories(self.workflow_id)}
        links: dict[str, dict[str, Any]] = self.state["links"]

        self.recover_links_from_references(tasks, stories, links)
        self.link_matching_titles(tasks, stories, links)

        for task_id, link in list(links.items()):
            task = tasks.get(task_id)
            if task is None:
                self.warn(f"{task_id} is linked to story #{link['ref']} but is no longer listed in Backlog")
                continue
            story = self.tenzu.story(self.project_id, link["ref"]) if link["ref"] in stories else None
            if story is None:
                self.warn(f"{task_id} is linked to story #{link['ref']}, which is not on the board")
                continue
            self.sync_pair(task, story, link)

        for task_id, task in tasks.items():
            if task_id not in links:
                self.create_story_for(task, links)
        for ref, story in stories.items():
            if ref not in self.linked_refs():
                self.create_task_for(story, links)

        if not self.dry_run:
            save_state(self.config.project_dir, self.state)
        print(f"Done: {self.changes} change(s), {self.warnings} warning(s)"
              + (" (dry run, nothing written)" if self.dry_run else ""), flush=True)
        return 1 if self.warnings else 0

    # -- linking

    def recover_links_from_references(self, tasks, stories, links) -> None:
        """Rebuild links from story URLs in task references, e.g. if the state file was lost."""
        prefix = self.config.story_url(0)[:-1]
        pattern = re.compile(re.escape(prefix) + r"(\d+)$")
        for task_id, task in tasks.items():
            if task_id in links:
                continue
            for reference in task.get("references") or []:
                match = pattern.match(reference)
                if match and int(match.group(1)) in stories:
                    links[task_id] = empty_link_state(int(match.group(1)))
                    print(f"Recovered link {task_id} <-> story #{match.group(1)} from its reference")
                    break

    def link_matching_titles(self, tasks, stories, links) -> None:
        linked = self.linked_refs()
        by_title: dict[str, list[int]] = {}
        for ref, story in stories.items():
            if ref not in linked:
                by_title.setdefault(story["title"].strip().lower(), []).append(ref)
        for task_id, task in tasks.items():
            candidates = by_title.get(task["title"].strip().lower(), [])
            if task_id in links or len(candidates) != 1:
                continue
            ref = candidates.pop()
            # Also linked in memory during a dry run, so the follow-up field sync is shown.
            links[task_id] = empty_link_state(ref)
            if self.act(f"Link {task_id} to existing story #{ref} with the same title"):
                self.backlog.edit(task_id, "--add-ref", self.config.story_url(ref))

    # -- creation

    def create_story_for(self, task: dict[str, Any], links) -> None:
        status_id = self.status_id(task["status"])
        if status_id is None:
            self.warn(
                f"No story created; Backlog task remains unchanged and unlinked. "
                f"No Tenzu column is mapped for "
                f"Backlog:{task['status']}:{task['id']}:{task['title']}"
            )
            return
        tenzu_status = self.status_names[status_id]
        if not self.act(
            f"Create story in Tenzu:{tenzu_status} for "
            f"Backlog:{task['status']}:{task['id']} {json.dumps(task['title'], ensure_ascii=False)}"
        ):
            return
        description = task.get("description") or ""
        story = self.tenzu.create_story(
            self.workflow_id, f"[{task['id']}] {task['title']}",
            description if self.config.push_descriptions else None, status_id,
        )
        link = empty_link_state(story["ref"])
        link.update(origin="backlog", title=task["title"], status=task["status"],
                    description_hash=text_hash(description),
                    tenzu_description_updated_at=story.get("descriptionUpdatedAt"))
        links[task["id"]] = link
        self.backlog.edit(task["id"], "--add-ref", self.config.story_url(story["ref"]))
        self.sync_comments(task, story, link)
        self.sync_attachments(task["id"], story["ref"], link)
        print(f"  -> story #{story['ref']} {self.config.story_url(story['ref'])}", flush=True)

    def create_task_for(self, story: dict[str, Any], links) -> None:
        tenzu_status = self.status_names.get(story["statusId"], "")
        status = self.backlog_status_name(tenzu_status)
        if not self.act(
            f"Create task in Backlog:{status} for "
            f"Tenzu:{tenzu_status}:#{story['ref']} {json.dumps(story['title'], ensure_ascii=False)}"
        ):
            return
        url = self.config.story_url(story["ref"])
        description = f"Imported from Tenzu story #{story['ref']}: {url}"
        task_id = self.backlog.create(
            f"[Tz#{story['ref']}] {story['title']}", "-s", status, "-d", description, "--ref", url
        )
        detail = self.tenzu.story(self.project_id, story["ref"]) or story
        link = empty_link_state(story["ref"])
        # Caching the placeholder's hash stops it from overwriting the Tenzu description.
        link.update(origin="tenzu", title=story["title"], status=status, description_hash=text_hash(description),
                    tenzu_description_updated_at=detail.get("descriptionUpdatedAt"))
        links[task_id] = link
        self.sync_comments(self.backlog.task(task_id), detail, link)
        self.sync_attachments(task_id, story["ref"], link)
        print(f"  -> {task_id}", flush=True)

    # -- field sync

    def sync_pair(self, task: dict[str, Any], story: dict[str, Any], link: dict[str, Any]) -> None:
        ref, task_id = story["ref"], task["id"]
        story_changes: dict[str, Any] = {}

        origin = link.get("origin")
        backlog_prefix = f"[Tz#{ref}] " if origin == "tenzu" else ""
        tenzu_prefix = f"[{task_id}] " if origin == "backlog" else ""
        backlog_title = task["title"].removeprefix(backlog_prefix)
        tenzu_title = story["title"].removeprefix(tenzu_prefix)
        _, title = merge_field(backlog_title, tenzu_title, link["title"])
        desired_backlog_title = backlog_prefix + title
        desired_tenzu_title = tenzu_prefix + title
        title_applied = True
        if task["title"] != desired_backlog_title:
            if self.act(f"#{ref} -> {task_id}: title {desired_backlog_title!r}"):
                self.backlog.edit(task_id, "-t", desired_backlog_title)
            else:
                title_applied = False
        if story["title"] != desired_tenzu_title:
            if self.act(f"{task_id} -> #{ref}: title {desired_tenzu_title!r}"):
                story_changes["title"] = desired_tenzu_title
            else:
                title_applied = False
        if title_applied:
            link["title"] = title

        tenzu_status = self.backlog_status_name(story["status"]["name"])
        action, status = merge_field(task["status"], tenzu_status, link["status"])
        if action == "none":
            link["status"] = status
        elif action == "push":
            status_id = self.status_id(status)
            if status_id is None:
                self.warn(
                    f"No status change for Backlog:{task['status']}:{task_id}:{task['title']}: "
                    f"no Tenzu column mapped for {status!r}"
                )
            elif self.act(
                f"Move story in Tenzu:{self.status_names[status_id]} for "
                f"Backlog:{status}:{task_id} {json.dumps(task['title'], ensure_ascii=False)}"
            ):
                story_changes["statusId"] = status_id
                link["status"] = status
        elif action == "pull" and self.act(
            f"Move task in Backlog:{status} for "
            f"Tenzu:{story['status']['name']}:#{ref} {json.dumps(story['title'], ensure_ascii=False)}"
        ):
            self.backlog.edit(task_id, "-s", status)
            link["status"] = status

        description = task.get("description") or ""
        if self.config.push_descriptions and text_hash(description) != link["description_hash"]:
            if self.act(f"{task_id} -> #{ref}: description"):
                story_changes["description"] = description
                link["description_hash"] = text_hash(description)

        if story_changes and not self.dry_run:
            story = self.tenzu.update_story(self.project_id, ref, story["version"], story_changes)
            if "description" in story_changes:
                link["tenzu_description_updated_at"] = story.get("descriptionUpdatedAt")

        self.note_tenzu_description_edit(task_id, story, link)
        self.sync_comments(task, story, link)
        self.sync_attachments(task_id, ref, link)

    def sync_attachments(self, task_id: str, ref: int, link) -> None:
        """Download new story attachments, then upload new files from the task's attachment folder.

        Each pairing of Tenzu attachment and local file is recorded once, so a downloaded
        file is not uploaded back and an uploaded file is not downloaded again.
        """
        config = self.config
        if not (config.download_attachments or config.upload_attachments):
            return
        # "downloaded_attachments" was this record's name before uploads existed.
        synced: dict[str, str] = link.setdefault("attachments", link.pop("downloaded_attachments", {}))
        folder = config.attachment_folder(task_id)
        if config.download_attachments:
            self.download_new_attachments(ref, synced, folder)
        if config.upload_attachments:
            self.upload_new_attachments(task_id, ref, synced, folder)

    def download_new_attachments(self, ref: int, synced: dict[str, str], folder: Path) -> None:
        for attachment in self.tenzu.attachments(self.project_id, ref):
            attachment_id = str(attachment["id"])
            if attachment_id in synced:
                continue
            name = safe_attachment_name(attachment.get("name") or "", attachment_id)
            target = free_attachment_path(folder, name)
            relative = target.relative_to(self.config.project_dir)
            if not self.act(
                f"Download attachment from Tenzu:#{ref} {json.dumps(attachment.get('name'), ensure_ascii=False)}"
                f" to {relative} ({attachment.get('size', '?')} bytes)"
            ):
                continue
            try:
                folder.mkdir(parents=True, exist_ok=True)
                self.tenzu.download_attachment(attachment_id, target)
            except (TenzuError, OSError) as error:
                self.warn(f"Attachment {name!r} of story #{ref} not downloaded: {error}")
                continue
            synced[attachment_id] = target.name

    def upload_new_attachments(self, task_id: str, ref: int, synced: dict[str, str], folder: Path) -> None:
        known_names = set(synced.values())
        for source in local_attachment_files(folder):
            if source.name in known_names:
                continue
            size = source.stat().st_size
            relative = source.relative_to(self.config.project_dir)
            if size > MAX_UPLOAD_BYTES:
                self.warn(f"{relative} not uploaded to story #{ref}: {size} bytes is over Tenzu's limit")
                continue
            if not self.act(
                f"Upload attachment to Tenzu:#{ref} for Backlog:{task_id} "
                f"{json.dumps(source.name, ensure_ascii=False)} ({size} bytes)"
            ):
                continue
            try:
                created = self.tenzu.upload_attachment(self.project_id, ref, source)
            except (TenzuError, OSError) as error:
                self.warn(f"{relative} not uploaded to story #{ref}: {error}")
                continue
            synced[str(created["id"])] = source.name

    def note_tenzu_description_edit(self, task_id: str, story: dict[str, Any], link) -> None:
        updated_at = story.get("descriptionUpdatedAt")
        editor = story.get("descriptionUpdatedBy") or {}
        if not updated_at or updated_at == link["tenzu_description_updated_at"]:
            return
        if editor.get("username") == self.tenzu.username:
            link["tenzu_description_updated_at"] = updated_at
            return
        name = editor.get("fullName") or editor.get("username") or "someone"
        text = (f"The description was edited in Tenzu by {name} at {updated_at}: "
                f"{self.config.story_url(story['ref'])}. Tenzu descriptions are not synced back; "
                "copy any changes into this task manually.")
        if self.act(f"#{story['ref']} -> {task_id}: note Tenzu description edit by {name}"):
            self.backlog.comment(task_id, text, SYNC_COMMENT_AUTHOR)
            link["seen_backlog_comments"].append(text_hash(backlog_comment_safe(text)))
            link["tenzu_description_updated_at"] = updated_at

    def sync_comments(self, task: dict[str, Any], story: dict[str, Any], link) -> None:
        ref, task_id = story["ref"], task["id"]
        seen_tenzu = set(link["seen_tenzu_comments"])
        seen_backlog = set(link["seen_backlog_comments"])

        tenzu_comments = self.tenzu.comments(self.project_id, ref) if story.get("totalComments", 1) else []
        for comment in tenzu_comments:
            if comment["id"] in seen_tenzu or comment.get("deletedAt"):
                continue
            author = (comment.get("createdBy") or {}).get("username") or "tenzu"
            text = (
                f"{decode_tenzu_comment(comment['text'])}\n\n"
                f"(From Tenzu story #{ref}, {comment['createdAt']})"
            )
            if self.act(f"#{ref} -> {task_id}: comment by {author}"):
                self.backlog.comment(task_id, text, f"@{author}")
                link["seen_tenzu_comments"].append(comment["id"])
                link["seen_backlog_comments"].append(text_hash(backlog_comment_safe(text)))

        for comment in task.get("comments") or []:
            text = comment_text(comment)
            if not text.strip() or text_hash(text) in seen_backlog:
                continue
            author = comment_author(comment)
            if self.act(f"{task_id} -> #{ref}: comment by {author}"):
                created = self.tenzu.add_comment(
                    self.project_id, ref, f"{author} (Backlog {task_id}):\n\n{text}"
                )
                link["seen_backlog_comments"].append(text_hash(text))
                link["seen_tenzu_comments"].append(created["id"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Two-way sync between Backlog.md and a Tenzu board.")
    parser.add_argument("--dry-run", action="store_true", help="show what would change; write nothing")
    parser.add_argument("--project-dir", type=Path,
                        help="project folder (default: the folder containing the invoked symlink)")
    args = parser.parse_args(argv)
    # abspath, not resolve(): the symlink's folder is the project, not this tool's folder.
    project_dir = (args.project_dir or Path(os.path.abspath(sys.argv[0])).parent).absolute()
    if not (project_dir / "backlog").is_dir():
        raise SystemExit(f"{project_dir} has no backlog/ folder; pass --project-dir or run the symlink.")
    try:
        return Sync(load_config(project_dir), dry_run=args.dry_run).run()
    except (TenzuError, RuntimeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
