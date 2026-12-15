"""Read and replace Tenzu 3.2 BlockNote documents via the collaboration WebSocket.

The story REST API doesn't contain the description shown by Tenzu's editor. This
module speaks the editor's Yjs collaboration protocol, projects documents to
plain text for syncing, and verifies that replacements were actually saved.
"""

# Tenzu uses JSON for control messages and Yjs binary messages for document data.
import json
# BlockNote requires each created text block to have its own stable identifier.
import uuid
# Ensure sockets close on success or error, and describe the returned document.
from contextlib import contextmanager
from dataclasses import dataclass
# Bound how long we wait for the collaboration server to reply or save.
from time import monotonic
# Construct a WebSocket URL safely, including a URL-encoded project id and token.
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

# pycrdt provides Yjs-compatible document types and message handling.
from pycrdt import (
    Doc, XmlElement, XmlFragment, XmlText, YMessageType, YSyncMessageType,
    create_sync_message, create_update_message, handle_sync_message,
)
# websockets supplies the synchronous client used by this command-line sync tool.
from websockets.exceptions import WebSocketException
from websockets.sync.client import ClientConnection, connect

# This is the named XML fragment used by Tenzu's BlockNote editor.
DOCUMENT_ROOT = "document-store"
# Avoid hanging a sync indefinitely if the server doesn't respond.
TIMEOUT = 15


class DescriptionError(RuntimeError):
    """A collaboration document could not be read, safely changed, or verified."""

    pass


@dataclass(frozen=True)
class Description:
    text: str      # Readable text projection used to compare and sync descriptions.
    rich: bool     # True when replacing this document could lose formatting or structure.
    revision: bytes  # Full Yjs state used to detect edits between reading and writing.


def canonical(text: str) -> str:
    """Normalize Windows and old Mac line endings without collapsing meaningful lines."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def receive_document(socket: ClientConnection) -> Doc:
    """Request the current Yjs document and wait for the server's initial full state."""
    doc = Doc()
    # An empty document sends its state vector; the server replies with changes we lack.
    socket.send(create_sync_message(doc))
    deadline = monotonic() + TIMEOUT
    while (remaining := deadline - monotonic()) > 0:
        message = socket.recv(timeout=remaining)
        # Collaboration sockets can also carry JSON/control data; only Yjs binary
        # sync messages contribute to the document we are building.
        if not isinstance(message, bytes) or len(message) < 2 or message[0] != YMessageType.SYNC:
            continue
        # Apply the server's initial document and any updates received while syncing.
        if message[1] in (YSyncMessageType.SYNC_STEP2, YSyncMessageType.SYNC_UPDATE):
            handle_sync_message(message[1:], doc)
        # Step 2 completes the initial state exchange, so this snapshot is ready to use.
        if message[1] == YSyncMessageType.SYNC_STEP2:
            return doc
    # Do not silently treat an incomplete document as an empty description.
    raise TimeoutError


def snapshot(doc: Doc) -> Description:
    """Flatten the editor XML into text while flagging content a plain-text write may lose."""
    rich = False

    def render(node, parent: str) -> str:
        # The nested renderer updates this flag as it visits nodes at any depth.
        nonlocal rich
        if isinstance(node, XmlText):
            # Yjs text can carry formatting attributes, such as bold or links.
            rich |= bool(len(node.attributes))
            chunks = []
            for value, marks in node.diff():
                # Marks and non-string values aren't represented by plain paragraphs.
                # Text outside a normal paragraph may also have special editor meaning.
                rich |= bool(marks) or not isinstance(value, str) or parent != "paragraph"
                # Keep a visible placeholder for embeds rather than silently dropping them.
                chunks.append(value if isinstance(value, str) else "[embedded content]")
            return "".join(chunks)
        if not isinstance(node, XmlElement):
            # Unexpected fragment types are preserved in the text projection, but
            # replacement must be treated as potentially destructive.
            rich = True
            return "\n".join(render(child, "fragment") for child in node.children)
        tag = node.tag
        attrs = dict(node.attributes)
        # These are BlockNote's ordinary defaults; non-default properties indicate
        # editor structure or formatting that plain text cannot round-trip.
        safe_attrs = {
            "textColor": "default", "backgroundColor": "default", "textAlignment": "left",
        }
        # Block container ids are implementation metadata, not user-authored richness.
        rich |= any(not (tag == "blockContainer" and k == "id") and
                    (k not in safe_attrs or v != safe_attrs[k]) for k, v in attrs.items())
        # Only the standard document -> group -> block -> paragraph path is plain text.
        # Other block types (lists, headings, tables, etc.) need protection on replace.
        rich |= (parent, tag) not in {
            ("root", "blockGroup"), ("blockGroup", "blockContainer"),
            ("blockContainer", "paragraph"), ("paragraph", "hardBreak"),
        }
        # Render children first so the parent can join them according to its layout.
        parts = [render(child, tag) for child in node.children]
        # Block-level containers separate their children into readable lines.
        if tag in {"blockGroup", "blockContainer", "table", "tableRow", "tableCell"}:
            return "\n".join(parts)
        # An explicit line break within a paragraph becomes a newline in plain text.
        if tag == "hardBreak":
            return "\n"
        # Empty non-paragraph nodes (for example an embed) still need a visible marker.
        if tag not in {"paragraph", "heading"} and not any(parts):
            return str(attrs.get("url") or attrs.get("name") or f"[{tag}]")
        return "".join(parts)

    # A completely new doc is valid and means an empty description. Other roots
    # indicate an unexpected server document; refusing avoids replacing the wrong data.
    if DOCUMENT_ROOT not in doc.keys() and list(doc.keys()):
        raise DescriptionError("Unrecognized collaboration document root; description left unchanged.")
    # Declaring the named fragment returns its existing CRDT content when present.
    root = doc.get(DOCUMENT_ROOT, type=XmlFragment)
    # The outer newline separates top-level editor blocks; canonical() handles line endings.
    text = canonical("\n".join(render(child, "root") for child in root.children))
    # Include the complete Yjs update so the writer can compare the exact document revision.
    return Description(text, rich, doc.get_update())


def replace_update(doc: Doc, text: str) -> bytes:
    """Replace the document with plain paragraphs and return only the resulting Yjs update."""
    root = doc.get(DOCUMENT_ROOT, type=XmlFragment)
    # Yjs updates are computed relative to the pre-edit state so we send only our changes.
    before = doc.get_state()
    # Backlog plain text has no formatting, so make one paragraph for each line,
    # including empty paragraphs where blank lines should remain visible.
    blocks = [
        XmlElement(
            "blockContainer", 
            attributes={"id": str(uuid.uuid4())},
            contents=[XmlElement("paragraph", contents=[XmlText(line)] if line else [])]
        )
        for line in canonical(text).split("\n")
    ]
    # Grouping all edits in one transaction keeps the CRDT change together.
    with doc.transaction():
        # Reuse the usual BlockNote group when possible. This is recognized by the
        # editor as its existing document structure.
        group = root.children[0] if len(root.children) == 1 else None
        if isinstance(group, XmlElement) and group.tag == "blockGroup":
            # Remove old blocks, then insert the replacement paragraphs in order.
            del group.children[:]
            for block in blocks:
                group.children.append(block)
        else:
            # Empty/new documents may not have a group yet; create the expected root.
            del root.children[:]
            root.children.append(XmlElement("blockGroup", contents=blocks))
    # Wrap the document diff as a Yjs sync message for the collaboration socket.
    return create_update_message(doc.get_update(before))


def wait_for_save(socket: ClientConnection) -> None:
    """Wait for Tenzu's JSON acknowledgement; a sent update alone isn't proof of saving."""
    deadline = monotonic() + TIMEOUT
    while (remaining := deadline - monotonic()) > 0:
        message = socket.recv(timeout=remaining)
        # Save status is a JSON control message, separate from binary Yjs updates.
        if isinstance(message, str):
            data = json.loads(message)
            if data.get("type") == "save_status":
                if data.get("status") == "saved":
                    return
                if data.get("status") == "error":
                    raise DescriptionError("Tenzu reported a description save error.")
    # A timeout is ambiguous: the server might have saved even if its acknowledgement
    # was lost, so callers should check the story before retrying a write.
    raise TimeoutError


@contextmanager
def connection(origin: str, project: str, ref: int, token: str):
    """Open and always close the authenticated collaboration WebSocket for one story."""
    board = urlsplit(origin)
    # The access token is sent to the server in the WebSocket query string, so only
    # permit HTTPS boards and reject credentials embedded in the configured origin.
    if board.scheme != "https" or not board.hostname or board.username is not None:
        raise DescriptionError("Description sync requires an HTTPS board URL without credentials.")
    # Tenzu's collaboration route identifies a project and story; token grants access.
    uri = urlunsplit((
        "wss", 
        board.netloc, 
        f"/collaboration/{quote(project, safe='')}/{ref}",
        urlencode({"token": token}),
        ""
    ))
    try:
        # The browser Origin is required by Tenzu. Disable ambient proxy discovery so
        # credentials and collaboration traffic go directly to the configured board.
        with connect(uri, origin=origin, open_timeout=TIMEOUT, proxy=None) as socket:
            yield socket
    except (WebSocketException, OSError, ValueError) as error:
        # Handshake exceptions may include the URL containing the access token.
        # Report only the error type so the token-bearing URL cannot leak to output.
        raise DescriptionError(f"Tz#{ref}: collaboration sync failed ({type(error).__name__}).") from None


def read(origin: str, project: str, ref: int, token: str) -> Description:
    """Open a socket, fetch the current document state, then return its text projection."""
    with connection(origin, project, ref, token) as socket:
        return snapshot(receive_document(socket))


def write(origin: str, project: str, ref: int, token: str, expected: Description, text: str) -> None:
    """Replace, save, and independently re-read a description to verify persistence."""
    with connection(origin, project, ref, token) as socket:
        doc = receive_document(socket)
        # Another editor may have changed the story since sync_description read it.
        # Avoid overwriting that newer edit; let the next sync compare both versions.
        if snapshot(doc).revision != expected.revision:
            raise DescriptionError(f"Tz#{ref}: description changed during sync; retry.")
        # Send the document mutation first, then ask Tenzu to persist its current state.
        socket.send(replace_update(doc, text))
        socket.send(json.dumps({"command": "save_now"}))
        wait_for_save(socket)
    # A "saved" response confirms the request was handled, so verify the persisted
    # document on a fresh connection rather than trusting the original socket state.
    if read(origin, project, ref, token).text != canonical(text):
        raise DescriptionError(f"Tz#{ref}: saved description could not be verified; retry.")
