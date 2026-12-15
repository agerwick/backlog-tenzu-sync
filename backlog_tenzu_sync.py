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
- Title, description and status: one-sided edits are copied. Conflicting edits
  require a source of truth. Descriptions use the story's collaborative editor document.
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

# Postponed annotations let type hints refer to classes declared later in this file.
from __future__ import annotations

# Parse command-line options and describe usage errors consistently.
import argparse
# Hash descriptions and comments so the sync can compare/cache content without storing it.
import hashlib
# Read/write Tenzu JSON and the local state file.
import json
# Choose a MIME type when uploading an attachment.
import mimetypes
# Inspect the invoked symlink and check whether its tool environment is executable.
import os
# Parse board URLs and sanitize request parameters and file names.
import re
# Warn if the config file containing the password is accessible to other users.
import stat
# Run the Backlog CLI without a shell so user-provided values remain separate arguments.
import subprocess  # nosec B404 - runs the configured backlog CLI without a shell
# Read argv, report errors, and return a command-line exit status.
import sys
# Distinguish HTTP failures from other URL errors and handle redirects safely.
import urllib.error
import urllib.parse
import urllib.request
# Give new attachment records/files unique multipart boundaries and block ids.
import uuid
# Define the sync configuration and track whether optional mappings were supplied.
from dataclasses import dataclass, field
# Represent filesystem paths without manually joining path separators.
from pathlib import Path
# Type annotations for API/CLI data whose external shapes vary.
from typing import Any

if __name__ == "__main__" and Path(sys.argv[0]).is_symlink():
    # A symlink invocation identifies the user's project, but its normal shebang
    # may select a Python that doesn't have this tool's dependencies installed.
    # Re-run under the tool checkout's venv while preserving argv[0] as the symlink.
    tool_dir = Path(__file__).resolve().parent
    python = tool_dir / ".venv" / "bin" / "python"
    if not python.is_file() or not os.access(python, os.X_OK):
        sys.exit(f"Missing tool environment. Run `uv sync` in {tool_dir}.")
    if Path(sys.executable) != python:
        os.execv(python, [str(python), *sys.argv])

# This adapter handles the editor's Yjs collaboration protocol for story descriptions.
import tenzu_descriptions as descriptions

try:
    # tomllib ships with Python 3.11+, which is the minimum supported version.
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    sys.exit("backlog-tenzu-sync needs Python 3.11 or newer (tomllib).")

# Per-project credentials/config and persistent pairings between tasks and stories.
CONFIG_FILE_NAME = "tenzu-sync.toml"
STATE_FILE_NAME = ".tenzu-sync-state.json"
STATE_VERSION = 1
# Keep API listing requests bounded and avoid waiting forever on network requests.
PAGE_SIZE = 100
HTTP_TIMEOUT_SECONDS = 30
# The board URL provides the API host and identifiers used to form story links.
BOARD_URL_PATTERN = re.compile(
    r"^(?P<base>https?://[^/]+)/workspace/(?P<workspace>[^/]+)/project/(?P<project>[^/]+)"
    r"/kanban/(?P<workflow>[^/?#]+)/?$"
)
DEFAULT_STORY_URL_TEMPLATE = "{base}/workspace/{workspace}/project/{project}/story/{ref}"
# Attachments are stored under one directory per Backlog task.
DEFAULT_ATTACHMENTS_DIR = "backlog-attachments"
# Stream downloads in chunks so large files don't have to fit in memory.
DOWNLOAD_CHUNK_BYTES = 1024 * 1024
MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # Tenzu's documented limit for one attachment
UPLOAD_TIMEOUT_SECONDS = 300
# Remove characters that could make an attachment name unsafe on common filesystems.
UNSAFE_FILENAME_CHARACTERS = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


# --------------------------------------------------------------------------- pure logic


def merge_field(backlog_value: str, tenzu_value: str, cached_value: str | None,
                *, cached_backlog_value: str | None = None) -> tuple[str, str] | None:
    """Compare each side with its last synced value, defaulting to a shared baseline.

    Returns ("none" | "push" | "pull", final_value), or None for a conflict.
    """
    if backlog_value == tenzu_value:
        return "none", backlog_value
    if cached_backlog_value is None:
        # Older state records have one shared baseline; newer description state
        # also records Backlog's actual stored value after any text conversion.
        cached_backlog_value = cached_value
    backlog_unchanged = backlog_value == cached_backlog_value
    if backlog_unchanged and tenzu_value == cached_value:
        return "none", backlog_value
    if backlog_unchanged:
        return "pull", tenzu_value
    if tenzu_value == cached_value:
        return "push", backlog_value
    return None


def normalize_text(text: str) -> str:
    # Comments are deduplicated by content, so whitespace-only changes aren't new comments.
    return " ".join((text or "").split())


def text_hash(text: str) -> str:
    # Store a fixed-size fingerprint instead of copying comment text into sync state.
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def backlog_comment_safe(text: str) -> str:
    """Backlog.md reserves standalone '---' lines in comments as separators."""
    return "\n".join("- - -" if line.strip() == "---" else line for line in text.splitlines())


def encode_tenzu_comment(text: str) -> str:
    """Serialize plain text as the BlockNote document expected by Tenzu's editor."""
    # Tenzu expects a list of BlockNote blocks, not a plain string. Keep each
    # input line as a paragraph so blank lines and line breaks remain readable.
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
        # Older Tenzu comments may already be plain text.
        return text
    if not isinstance(blocks, list) or not all(
        isinstance(block, dict) and "type" in block for block in blocks
    ):
        # Valid JSON that isn't a BlockNote document may also be a legacy comment.
        return text

    def inline_text(content: Any) -> str:
        # Inline content is stricter than block content: unsupported elements
        # could contain user text, so refuse to sync rather than omit it.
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
            # Tables store cells in rows rather than the usual inline content list.
            value = "\n".join(
                " | ".join(inline_text(cell) for cell in row["cells"])
                for row in content["rows"]
            )
        else:
            value = inline_text(content)
        # Add simple Markdown markers so lists remain understandable in Backlog.
        if block["type"] in ("bulletListItem", "numberedListItem"):
            value = ("- " if block["type"] == "bulletListItem" else "1. ") + value
        elif block["type"] == "checkListItem":
            value = ("- [x] " if block.get("props", {}).get("checked") else "- [ ] ") + value
        if block["type"] in ("image", "file", "video", "audio"):
            # Media blocks don't have inline text; expose their caption/name and URL.
            props = block.get("props", {})
            value = f"{props.get('caption') or props.get('name') or block['type']}: {props.get('url', '')}"
        children = block.get("children", [])
        if children:
            # Indent nested blocks so their relationship to the parent is visible.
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
    # Treat both slash styles as path separators, then keep only the final component.
    cleaned = UNSAFE_FILENAME_CHARACTERS.sub("_", name.replace("\\", "/").rsplit("/", 1)[-1]).strip()
    # Don't allow a hidden/dot-only name, and cap length for filesystem compatibility.
    cleaned = cleaned.lstrip(".").strip()
    return cleaned[:200] or f"attachment-{attachment_id}"


def multipart_file_body(file_name: str, data: bytes) -> tuple[bytes, str]:
    """Build a multipart/form-data body with one `file` field; returns (body, content type)."""
    # Multipart boundaries separate headers and file bytes; a random value avoids
    # colliding with content that happens to be inside the uploaded file.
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
    # Never overwrite an existing local file; choose the next unused numbered name.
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
            # Attachments may redirect to object storage; never forward the board's
            # bearer token to a different host.
            new_request.remove_header("Authorization")
        return new_request


# --------------------------------------------------------------------------- config / state


@dataclass
class Config:
    """Validated per-project settings shared by the API, CLI and sync workflow."""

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
        # A configurable template supports installations whose public story URL differs.
        return self.story_url_template.format(ref=ref, **self.board)

    def attachment_folder(self, task_id: str) -> Path:
        return self.project_dir / self.attachments_dir / task_id

    def tenzu_status_name(self, backlog_status: str) -> str:
        # When multiple Tenzu columns represent one Backlog status, use the first
        # configured column for writes.
        columns = self.status_map.get(backlog_status)
        return columns[0] if columns else backlog_status

    def backlog_status_name(self, tenzu_status: str) -> str:
        # Reverse the configured many-to-one mapping when reading a Tenzu column.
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
    # Backlog's config currently represents statuses as a single inline YAML list.
    # Return [] for other shapes; normal case-insensitive matching still works.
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
        # Accept either one Tenzu column or a list of columns for the same status.
        columns = [value] if isinstance(value, str) else list(value)
        if not columns or not all(isinstance(column, str) and column for column in columns):
            raise SystemExit(f"status_map[{backlog_status!r}] must be a column name or a non-empty list")
        for column in columns:
            # Reverse mapping must be unambiguous: a Tenzu column can map to only
            # one Backlog status, even though several columns can map to one status.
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
        # The file contains a password; warn rather than silently accepting broad access.
        print(f"WARNING: {path} contains a password and is readable by others; chmod 600 it.")
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    missing = [key for key in ("board_url", "username", "password") if not raw.get(key)]
    if missing:
        raise SystemExit(f"{path} is missing: {', '.join(missing)}")
    # Parse and validate values once here so sync logic can rely on Config's shape.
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
    """Return all per-pair bookkeeping fields in their initial, unsynced state."""
    return {
        "ref": ref,
        "title": None,
        "status": None,
        "synced_description_hash": None,
        "synced_backlog_description_hash": None,
        "seen_backlog_comments": [],
        "seen_tenzu_comments": [],
        # Tenzu attachment id -> file name in the task's attachment folder (downloaded or uploaded).
        "attachments": {},
    }


def load_state(project_dir: Path, board_key: str) -> dict[str, Any]:
    path = project_dir / STATE_FILE_NAME
    if not path.is_file():
        # A new state file is scoped to this board so it can't be reused accidentally.
        return {"version": STATE_VERSION, "board": board_key, "links": {}}
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("board") != board_key:
        # A state file contains IDs and sync baselines specific to one board.
        raise SystemExit(
            f"{path} belongs to board {state.get('board')!r}, not {board_key!r}. "
            "Move it away if the board really changed."
        )
    return state


def save_state(project_dir: Path, state: dict[str, Any]) -> None:
    path = project_dir / STATE_FILE_NAME
    # Write then rename so an interrupted process doesn't leave half-written JSON.
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


# --------------------------------------------------------------------------- Tenzu API


class TenzuError(RuntimeError):
    """An API request to Tenzu failed or returned an unusable response."""

    pass


class TenzuClient:
    """Small HTTP/WebSocket-facing adapter for the Tenzu board API."""

    def __init__(self, config: Config):
        self.base = config.board["base"]
        self.username = config.username
        self._password = config.password
        self._access: str | None = None

    def login(self) -> None:
        # Obtain a short-lived access token using the credentials from project config.
        data = self._request(
            "POST", "/api/v1/auth/token",
            {"username": self.username, "password": self._password}, auth=False,
        )
        self._access = data["access"]
        self.username = data.get("username", self.username)

    def read_description(self, project: str, ref: int) -> descriptions.Description:
        if not self._access:
            raise TenzuError("Not logged in")
        # Description text lives in the editor's collaboration document, not the REST story.
        return descriptions.read(self.base, project, ref, self._access)

    def write_description(
            self, 
            project: str, 
            ref: int, 
            expected: descriptions.Description,
            text: str
        ) -> None:
        if not self._access:
            raise TenzuError("Not logged in")
        # The collaboration module checks the observed revision and verifies persistence.
        descriptions.write(self.base, project, ref, self._access, expected, text)

    def _request(
        self, 
        method: str, 
        path: str, 
        body: Any = None,
        auth: bool = True,
        retry_login: bool = True, 
        raw: bytes | None = None, 
        content_type: str | None = None,
        timeout: int = HTTP_TIMEOUT_SECONDS
    ) -> Any:
        """Send JSON `body`, or `raw` bytes with `content_type` (used for multipart uploads)."""
        # Most endpoints send JSON; attachment uploads pass already-built multipart bytes.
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
                # Access tokens expire; refresh once, then let a second 401 surface.
                self.login()  # access tokens are short-lived; log in again once
                return self._request(
                    method, 
                    path, 
                    body, 
                    auth, 
                    retry_login=False, 
                    raw=raw,
                    content_type=content_type, 
                    timeout=timeout
                )
            # Bound response details so an API error can't produce unbounded output.
            detail = error.read().decode("utf-8", "replace")[:500]
            raise TenzuError(f"{method} {path} -> HTTP {error.code}: {detail}") from None
        if not text:
            return None
        decoded = json.loads(text)
        # Tenzu wraps many API responses in {"data": ...}; keep unwrapped responses too.
        return decoded.get("data", decoded) if isinstance(decoded, dict) else decoded

    def _paged(self, path: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        offset = 0
        while True:
            # Fetch fixed-size pages until the server returns a short final page.
            page = self._request("GET", f"{path}?offset={offset}&limit={PAGE_SIZE}") or []
            items.extend(page)
            if len(page) < PAGE_SIZE:
                return items
            offset += PAGE_SIZE

    def workflow(self, project_id: str, slug: str) -> dict[str, Any]:
        # The workflow response supplies both the canonical workflow ID and its columns.
        return self._request(
            "GET", f"/api/v1/projects/{project_id}/workflows/by_slug/{urllib.parse.quote(slug)}"
        )

    def stories(self, workflow_id: str) -> list[dict[str, Any]]:
        # The board listing is paged; each story includes its current status and version.
        return self._paged(f"/api/v1/workflows/{workflow_id}/stories")

    def story(self, project_id: str, ref: int) -> dict[str, Any] | None:
        # Fetch the full record when the list response lacks fields needed by syncing.
        try:
            return self._request("GET", f"/api/v1/projects/{project_id}/stories/{ref}")
        except TenzuError as error:
            # A missing story is normal during sync; other API errors must remain visible.
            if "HTTP 404" in str(error):
                return None
            raise

    def create_story(self, workflow_id: str, title: str, status_id: str) -> dict[str, Any]:
        # New stories need the chosen workflow column's ID, not just its display name.
        body: dict[str, Any] = {"title": title, "statusId": status_id}
        return self._request("POST", f"/api/v1/workflows/{workflow_id}/stories", body)

    def update_story(
        self, 
        project_id: str, 
        ref: int, 
        version: int,
        changes: dict[str, Any]
    ) -> dict[str, Any]:
        path = f"/api/v1/projects/{project_id}/stories/{ref}"
        # Tenzu uses optimistic versioning. If another user edited the story after
        # our read, don't blindly retry: a later sync must compare those changes
        # against the cached baseline and resolve any conflict.
        return self._request("PATCH", path, {"version": version, **changes})

    def comments(self, project_id: str, ref: int) -> list[dict[str, Any]]:
        # Comments are read as a separate collection and copied once by comment ID.
        return self._paged(f"/api/v1/projects/{project_id}/stories/{ref}/comments")

    def add_comment(self, project_id: str, ref: int, text: str) -> dict[str, Any]:
        # Comments use BlockNote JSON, unlike descriptions which use the live Yjs document.
        return self._request(
            "POST", f"/api/v1/projects/{project_id}/stories/{ref}/comments",
            {"text": encode_tenzu_comment(text)}
        )

    def attachments(self, project_id: str, ref: int) -> list[dict[str, Any]]:
        # Attachment metadata is separate from story details; bytes use dedicated endpoints.
        return self._request("GET", f"/api/v1/projects/{project_id}/stories/{ref}/attachments") or []

    def upload_attachment(self, project_id: str, ref: int, source: Path) -> dict[str, Any]:
        """Upload one local file as a story attachment; returns Tenzu's attachment record."""
        # The API requires multipart form data, so read the file and supply its MIME type.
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
                # Refresh once in case the attachment request used an expired token.
                self.login()
                return self.download_attachment(attachment_id, target, retry_login=False)
            raise TenzuError(f"GET {path} -> HTTP {error.code}") from None
        # Exclusive creation guarantees an existing user file is never overwritten.
        with response, target.open("xb") as handle:
            try:
                # Stream bounded chunks to disk rather than buffering the whole download.
                while chunk := response.read(DOWNLOAD_CHUNK_BYTES):
                    handle.write(chunk)
            except BaseException:
                # A partial file must not look like a completed download next time.
                handle.close()
                target.unlink(missing_ok=True)
                raise


# --------------------------------------------------------------------------- Backlog CLI


class BacklogClient:
    """Run the Backlog CLI in the target project instead of editing its files directly."""

    def __init__(self, config: Config):
        self.command = config.backlog_command
        self.cwd = config.project_dir

    def _run(self, *args: str) -> str:
        # Passing an argument list (not a shell string) preserves boundaries for task
        # titles, descriptions, comments, and attachment names containing spaces.
        result = subprocess.run(  # nosec B603 - configured executable, argument list, no shell
            [self.command, *args], cwd=self.cwd, capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            raise RuntimeError(f"backlog {' '.join(args[:3])} failed: {result.stderr.strip()[:500]}")
        return result.stdout

    def task_ids(self) -> list[str]:
        # JSON output provides stable IDs without parsing the human-readable list.
        listing = json.loads(self._run("task", "list", "--json"))
        return [task["id"] for task in listing.get("tasks", [])]

    def task(self, task_id: str) -> dict[str, Any]:
        # Hydrate one task because the list output is only used to discover stable IDs.
        return json.loads(self._run("task", "view", task_id, "--json"))["task"]

    def create(self, title: str, *args: str) -> str:
        # The CLI doesn't provide a machine-readable created ID, so compare task IDs
        # before and after the command. Refuse to guess if zero/multiple appeared.
        before = set(self.task_ids())
        self._run("task", "create", title, *args)
        created = [task_id for task_id in self.task_ids() if task_id not in before]
        if len(created) != 1:
            raise RuntimeError(f"Could not identify the task created for {title!r}")
        return created[0]

    def edit(self, task_id: str, *args: str) -> None:
        # Keep all task mutations behind Backlog's CLI, which owns its file format.
        self._run("task", "edit", task_id, *args)

    def comment(self, task_id: str, text: str, author: str) -> None:
        # The helper escapes a separator Backlog interprets specially in comments.
        self.edit(task_id, "--comment", backlog_comment_safe(text), "--comment-author", author)


# --------------------------------------------------------------------------- sync


class Sync:
    """Coordinate reads, conflict decisions, writes, and persistent sync bookkeeping."""

    def __init__(
        self, 
        config: Config, 
        dry_run: bool, 
        sources_of_truth: dict[str, str] | None = None,
        replace_rich: set[str] | None = None, 
        default_source: str | None = None,
        replace_all_rich: bool = False
    ):
        self.config = config
        self.dry_run = dry_run
        self.tenzu = TenzuClient(config)
        self.backlog = BacklogClient(config)
        self.project_id = config.board["project"]
        # Board identity prevents a saved state file from being accidentally reused
        # for another workflow with overlapping story numbers.
        self.board_key = (
            f"{config.board['base']}/project/{config.board['project']}"
            f"/kanban/{config.board['workflow']}"
        )
        self.state = load_state(config.project_dir, self.board_key)
        self.changes = 0
        self.warnings = 0
        self.sources_of_truth = sources_of_truth or {}
        # A task-specific choice is checked before this board-wide default.
        self.default_source = default_source
        self.has_unresolved_conflicts = False
        self.replace_rich = replace_rich or set()
        self.replace_all_rich = replace_all_rich

    # -- helpers

    def act(self, message: str) -> bool:
        """Log an action; return True when it should actually be performed."""
        # Count previewed actions too, so dry-run output summarizes proposed work.
        self.changes += 1
        print(("[dry-run] " if self.dry_run else "") + message, flush=True)
        return not self.dry_run

    def warn(self, message: str) -> None:
        # Warnings affect the final exit code so unattended runs can detect issues.
        self.warnings += 1
        print(f"WARNING: {message}", flush=True)

    def reconcile_field(
        self, task_id: str, ref: int, field: str, backlog_value: str, tenzu_value: str,
        baseline: str | None, *, backlog_baseline: str | None = None,
    ) -> tuple[str, str] | None:
        merged = merge_field(backlog_value, tenzu_value, baseline, cached_backlog_value=backlog_baseline)
        if merged is not None:
            return merged

        source = self.sources_of_truth.get(task_id, self.default_source)
        if source == "backlog":
            return "push", backlog_value
        if source == "tenzu":
            return "pull", tenzu_value

        # Leave both remote data and the cached baseline intact until the owner
        # chooses a side; otherwise a later run could mistake the conflict as resolved.
        self.has_unresolved_conflicts = True
        reason = "no common baseline" if baseline is None else "both sides changed since last sync"
        self.warn(
            f"{task_id} / Tz#{ref}: {field} conflict ({reason}); "
            f"use --source-of-truth {task_id}=backlog or --source-of-truth {task_id}=tenzu"
        )
        return None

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
        # Load the board's workflow columns before translating any task statuses.
        self.tenzu.login()
        workflow = self.tenzu.workflow(self.project_id, self.config.board["workflow"])
        self.workflow_id = workflow["id"]
        self.status_ids = {status["name"].lower(): status["id"] for status in workflow["statuses"]}
        self.status_names = {status["id"]: status["name"] for status in workflow["statuses"]}
        print(f"Syncing {self.config.project_dir} with {self.board_key} as {self.tenzu.username}", flush=True)

        # Take one inventory from each service, then hydrate each Backlog task.
        tasks = {task_id: self.backlog.task(task_id) for task_id in self.backlog.task_ids()}
        stories = {story["ref"]: story for story in self.tenzu.stories(self.workflow_id)}
        links: dict[str, dict[str, Any]] = self.state["links"]

        self.recover_links_from_references(tasks, stories, links)
        self.link_matching_titles(tasks, stories, links)

        # Existing pairs are reconciled first. Missing records are warned about,
        # not automatically recreated or deleted.
        for task_id, link in list(links.items()):
            task = tasks.get(task_id)
            if task is None:
                self.warn(f"{task_id} is linked to Tz#{link['ref']} but is no longer listed in Backlog")
                continue
            story = self.tenzu.story(self.project_id, link["ref"]) if link["ref"] in stories else None
            if story is None:
                self.warn(f"{task_id} is linked to Tz#{link['ref']}, which is not on the board")
                continue
            self.sync_pair(task, story, link)

        # Create counterparts only for records not paired by state, reference, or title.
        for task_id, task in tasks.items():
            if task_id not in links:
                self.create_story_for(task, links)
        for ref, story in stories.items():
            if ref not in self.linked_refs():
                self.create_task_for(story, links)

        # A dry run may build an in-memory plan, but never persists links or baselines.
        if not self.dry_run:
            save_state(self.config.project_dir, self.state)
        print(
            f"Done: {self.changes} change(s), {self.warnings} warning(s)"
            + (" (dry run, nothing written)" if self.dry_run else ""), flush=True
        )
        if self.has_unresolved_conflicts:
            print(
                "To use the same source of truth for all title, description and status conflicts, "
                "use --source-of-truth backlog or --source-of-truth tenzu.", flush=True
            )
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
                # Only trust references matching this configured board's story URL,
                # and only recover a link if that story is present in the workflow.
                match = pattern.match(reference)
                if match and int(match.group(1)) in stories:
                    links[task_id] = empty_link_state(int(match.group(1)))
                    print(f"Recovered link {task_id} <-> Tz#{match.group(1)} from its reference")
                    break

    def link_matching_titles(self, tasks, stories, links) -> None:
        # A title is only a safe linking key when exactly one unlinked story matches.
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
            # Record the tentative pair in memory even in dry-run mode so subsequent
            # steps can preview title/status/description changes for this pair.
            links[task_id] = empty_link_state(ref)
            if self.act(f"Link {task_id} to existing story Tz#{ref} with the same title"):
                self.backlog.edit(task_id, "--add-ref", self.config.story_url(ref))

    # -- creation

    def create_story_for(self, task: dict[str, Any], links) -> None:
        # Do not create a story that cannot represent the task's current status.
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
        story = self.tenzu.create_story(
            self.workflow_id, f"[{task['id']}] {task['title']}", status_id,
        )
        link = empty_link_state(story["ref"])
        # "origin" controls which copy gets a title prefix; retain original titles separately.
        link.update(origin="backlog", title=task["title"], status=task["status"])
        links[task["id"]] = link
        self.backlog.edit(task["id"], "--add-ref", self.config.story_url(story["ref"]))
        self.sync_description(task, story["ref"], link)
        self.sync_comments(task, story, link)
        self.sync_attachments(task["id"], story["ref"], link)
        print(f"  -> Tz#{story['ref']} {self.config.story_url(story['ref'])}", flush=True)

    def create_task_for(self, story: dict[str, Any], links) -> None:
        # Map the source column before creating the Backlog task.
        tenzu_status = self.status_names.get(story["statusId"], "")
        status = self.backlog_status_name(tenzu_status)
        if not self.act(
            f"Create task in Backlog:{status} for "
            f"Tenzu:{tenzu_status}:Tz#{story['ref']} {json.dumps(story['title'], ensure_ascii=False)}"
        ):
            return
        url = self.config.story_url(story["ref"])
        try:
            # The story-list REST response omits description text, so read the editor
            # document before creating the task.
            remote = self.tenzu.read_description(self.project_id, story["ref"])
        except descriptions.DescriptionError as error:
            self.warn(f"Tz#{story['ref']} not imported: {error}")
            return
        task_id = self.backlog.create(
            f"[Tz#{story['ref']}] {story['title']}", "-s", status,
            *(("-d", remote.text) if remote.text else ()), "--ref", url
        )
        detail = self.tenzu.story(self.project_id, story["ref"]) or story
        link = empty_link_state(story["ref"])
        link.update(origin="tenzu", title=story["title"], status=status)
        links[task_id] = link
        task = self.backlog.task(task_id)
        # Backlog may normalize text on create; remember both its stored form and
        # Tenzu's form so the difference isn't misread as a new edit next run.
        self.record_description_pull(task, story["ref"], remote.text, link)
        self.sync_comments(task, detail, link)
        self.sync_attachments(task_id, story["ref"], link)
        print(f"  -> {task_id}", flush=True)

    # -- field sync

    def sync_pair(self, task: dict[str, Any], story: dict[str, Any], link: dict[str, Any]) -> None:
        ref, task_id = story["ref"], task["id"]
        story_changes: dict[str, Any] = {}

        origin = link.get("origin")
        # Prefixes identify which service originally created the record. Strip only
        # that generated prefix before comparing the user-editable title text.
        backlog_prefix = f"[Tz#{ref}] " if origin == "tenzu" else ""
        tenzu_prefix = f"[{task_id}] " if origin == "backlog" else ""
        backlog_title = task["title"].removeprefix(backlog_prefix)
        tenzu_title = story["title"].removeprefix(tenzu_prefix)
        title_merge = self.reconcile_field(task_id, ref, "title", backlog_title, tenzu_title, link["title"])
        if title_merge is not None:
            _, title = title_merge
            # Keep generated prefixes on both sides while synchronizing the title.
            desired_backlog_title = backlog_prefix + title
            desired_tenzu_title = tenzu_prefix + title
            if task["title"] != desired_backlog_title:
                if self.act(f"Tz#{ref} -> {task_id}: title {desired_backlog_title!r}"):
                    self.backlog.edit(task_id, "-t", desired_backlog_title)
            if story["title"] != desired_tenzu_title:
                if self.act(f"{task_id} -> Tz#{ref}: title {desired_tenzu_title!r}"):
                    story_changes["title"] = desired_tenzu_title
            if not self.dry_run:
                link["title"] = title

        tenzu_status = self.backlog_status_name(story["status"]["name"])
        # Compare normalized Backlog status names because multiple Tenzu columns
        # can intentionally map to the same Backlog status.
        status_merge = self.reconcile_field(task_id, ref, "status", task["status"], tenzu_status, link["status"])
        if status_merge is not None:
            action, status = status_merge
            # Even with no remote write needed, record the agreed status as the baseline.
            if action == "none":
                if not self.dry_run:
                    link["status"] = status
            elif action == "push":
                status_id = self.status_id(status)
                if status_id is None:
                    self.warn(
                        f"No status change for Backlog:{status}:{task_id}:{task['title']} / Tz#{ref}: "
                        f"no Tenzu column mapped for {status!r}"
                    )
                elif self.act(
                    f"Move Tz#{ref} to Tenzu:{self.status_names[status_id]} for "
                    f"Backlog:{status}:{task_id} {json.dumps(task['title'], ensure_ascii=False)}"
                ):
                    story_changes["statusId"] = status_id
                    link["status"] = status
            elif action == "pull" and self.act(
                f"Move task in Backlog:{status} for "
                f"Tenzu:{story['status']['name']}:Tz#{ref} {json.dumps(story['title'], ensure_ascii=False)}"
            ):
                self.backlog.edit(task_id, "-s", status)
                link["status"] = status

        if story_changes and not self.dry_run:
            # Title and status are sent together with the version we originally read.
            # Tenzu rejects stale versions rather than overwriting another editor's work.
            story = self.tenzu.update_story(self.project_id, ref, story["version"], story_changes)

        # Descriptions use their own collaborative document API; comments are append-only;
        # attachments are tracked by ID/name to prevent syncing the same file repeatedly.
        self.sync_description(task, ref, link)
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
        # Each task gets a dedicated folder, keeping attachments separated by task ID.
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
            # Keep both the service-provided name and local collision handling safe;
            # target paths never escape the configured attachment folder.
            target = free_attachment_path(folder, name)
            relative = target.relative_to(self.config.project_dir)
            if not self.act(
                f"Download attachment from Tz#{ref} {json.dumps(attachment.get('name'), ensure_ascii=False)}"
                f" to {relative} ({attachment.get('size', '?')} bytes)"
            ):
                continue
            try:
                # Create the folder only when a new download is actually going to happen.
                folder.mkdir(parents=True, exist_ok=True)
                self.tenzu.download_attachment(attachment_id, target)
            except (TenzuError, OSError) as error:
                self.warn(f"Attachment {name!r} of Tz#{ref} not downloaded: {error}")
                continue
            synced[attachment_id] = target.name

    def upload_new_attachments(self, task_id: str, ref: int, synced: dict[str, str], folder: Path) -> None:
        # Names recorded as already synced include both downloaded and uploaded files.
        known_names = set(synced.values())
        for source in local_attachment_files(folder):
            if source.name in known_names:
                continue
            size = source.stat().st_size
            relative = source.relative_to(self.config.project_dir)
            if size > MAX_UPLOAD_BYTES:
                self.warn(f"{relative} not uploaded to Tz#{ref}: {size} bytes is over Tenzu's limit")
                continue
            if not self.act(
                f"Upload attachment to Tz#{ref} for Backlog:{task_id} "
                f"{json.dumps(source.name, ensure_ascii=False)} ({size} bytes)"
            ):
                continue
            try:
                # Record the returned Tenzu ID, not just the filename; later downloads
                # can then recognize that this exact attachment originated locally.
                created = self.tenzu.upload_attachment(self.project_id, ref, source)
            except (TenzuError, OSError) as error:
                self.warn(f"{relative} not uploaded to Tz#{ref}: {error}")
                continue
            synced[str(created["id"])] = source.name

    def record_description_pull(self, task: dict[str, Any], ref: int, text: str, link: dict[str, Any]) -> None:
        """Remember both representations so a Backlog conversion isn't mistaken for an edit."""
        saved = descriptions.canonical(task.get("description") or "")
        # Backlog may convert formatting or normalize whitespace. Keep hashes for
        # both values so that expected conversion is not reported as a new edit.
        if saved != text:
            self.warn(f"Tz#{ref} -> {task['id']}: Backlog did not retain the exact description")
        link["synced_description_hash"] = hashlib.sha256(text.encode()).hexdigest()
        link["synced_backlog_description_hash"] = hashlib.sha256(saved.encode()).hexdigest()

    def sync_description(self, task: dict[str, Any], ref: int, link: dict[str, Any]) -> None:
        task_id = task["id"]
        local = descriptions.canonical(task.get("description") or "")
        try:
            # The REST story endpoint doesn't contain the editor's actual description;
            # read it from the collaborative document before making any decision.
            remote = self.tenzu.read_description(self.project_id, ref)
            local_hash = hashlib.sha256(local.encode()).hexdigest()
            remote_hash = hashlib.sha256(remote.text.encode()).hexdigest()
            baseline = link.get("synced_description_hash")
            # On the first sync, infer direction from which side has content. Do not
            # overwrite a rich-only document with an empty plain-text projection.
            if baseline is None and local and not (remote.text or remote.rich):
                action = "push"
            elif baseline is None and not local and remote.text:
                action = "pull"
            else:
                merged = self.reconcile_field(
                    task_id, ref, "description", local_hash, remote_hash, baseline,
                    backlog_baseline=link.get("synced_backlog_description_hash"),
                )
                if merged is None:
                    return
                action, _ = merged
            if action == "push":
                if not self.config.push_descriptions:
                    self.warn(f"{task_id} -> Tz#{ref}: description not pushed (push_descriptions=false)")
                    return
                if remote.rich and not self.replace_all_rich and task_id not in self.replace_rich:
                    self.warn(
                        f"{task_id} -> Tz#{ref}: replacement would discard rich content; "
                        f"use --replace-rich-description {task_id} for this task or "
                        "--replace-rich-descriptions for all tasks"
                    )
                    return
                if not self.act(f"{task_id} -> Tz#{ref}: description"):
                    return
                # Pass the exact read snapshot so the writer can reject concurrent edits.
                self.tenzu.write_description(self.project_id, ref, remote, local)
                remote_hash = local_hash
            elif action == "pull":
                if not self.act(f"Tz#{ref} -> {task_id}: description"):
                    return
                # Backlog's CLI is the supported write path for task descriptions.
                self.backlog.edit(task_id, "-d", remote.text)
                self.record_description_pull(self.backlog.task(task_id), ref, remote.text, link)
                return
            if not self.dry_run:
                # Save the common baseline only after an action is complete; it is what
                # lets the next run tell a one-sided change from a two-sided conflict.
                link["synced_description_hash"] = remote_hash
                link["synced_backlog_description_hash"] = local_hash
        except descriptions.DescriptionError as error:
            self.warn(f"{task_id} / Tz#{ref}: {error}")

    def sync_comments(self, task: dict[str, Any], story: dict[str, Any], link) -> None:
        ref, task_id = story["ref"], task["id"]
        # Comments are append-only: remember service IDs and content hashes so each
        # existing comment is copied once, while later comments are still discovered.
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
            # Preserve the source username and add a marker so copied comments remain
            # understandable when viewed later in Backlog.
            if self.act(f"Tz#{ref} -> {task_id}: comment by {author}"):
                self.backlog.comment(task_id, text, f"@{author}")
                link["seen_tenzu_comments"].append(comment["id"])
                link["seen_backlog_comments"].append(text_hash(backlog_comment_safe(text)))

        for comment in task.get("comments") or []:
            text = comment_text(comment)
            if not text.strip() or text_hash(text) in seen_backlog:
                continue
            author = comment_author(comment)
            if self.act(f"{task_id} -> Tz#{ref}: comment by {author}"):
                # Prefix copied text with its Backlog author; Tenzu records the
                # synchronizing account as the actual comment creator.
                created = self.tenzu.add_comment(
                    self.project_id, ref, f"{author} (Backlog {task_id}):\n\n{text}"
                )
                link["seen_backlog_comments"].append(text_hash(text))
                link["seen_tenzu_comments"].append(created["id"])


def main(argv: list[str] | None = None) -> int:
    """Parse command-line policy and run one project's synchronization."""
    parser = argparse.ArgumentParser(description="Two-way sync between Backlog.md and a Tenzu board.")
    parser.add_argument("--dry-run", action="store_true", help="show what would change; write nothing")
    parser.add_argument("--source-of-truth", action="append", default=[], metavar="[TASK=]SIDE",
                        help="resolve title, description and status conflicts (backlog or tenzu), board-wide or for a specific task; task choices take precedence")
    parser.add_argument("--replace-rich-description", action="append", default=[], metavar="TASK",
                        help="permit replacing this task's rich Tenzu description; repeatable")
    parser.add_argument("--replace-rich-descriptions", action="store_true",
                        help="permit replacing rich Tenzu descriptions for all tasks")
    parser.add_argument("--project-dir", type=Path,
                        help="project folder (default: the folder containing the invoked symlink)")
    args = parser.parse_args(argv)
    sources: dict[str, str] = {}
    default_source = None
    for choice in args.source_of_truth:
        # A bare side sets the default for every conflict; TASK=SIDE is a targeted
        # exception. Reject duplicate or malformed choices instead of guessing.
        task_id, separator, side = choice.partition("=")
        if not separator and choice in ("backlog", "tenzu") and default_source is None:
            default_source = choice
            continue
        if not task_id or side not in ("backlog", "tenzu") or task_id in sources:
            parser.error("--source-of-truth requires backlog or tenzu once board-wide, and at most one TASK=SIDE choice per task")
        sources[task_id] = side
    # abspath, not resolve(): when launched through a project symlink, its parent
    # identifies the project even though the script itself resolves to the tool checkout.
    project_dir = (args.project_dir or Path(os.path.abspath(sys.argv[0])).parent).absolute()
    if not (project_dir / "backlog").is_dir():
        raise SystemExit(f"{project_dir} has no backlog/ folder; pass --project-dir or run the symlink.")
    try:
        # Build validated config once, then let Sync own all API and CLI operations.
        return Sync(load_config(project_dir), args.dry_run, sources, set(args.replace_rich_description),
                    default_source, replace_all_rich=args.replace_rich_descriptions).run()
    except (TenzuError, RuntimeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
