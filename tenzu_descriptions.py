"""Read and replace Tenzu 3.2 BlockNote documents via the collaboration WebSocket."""

import json
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from pycrdt import (
    Doc, XmlElement, XmlFragment, XmlText, YMessageType, YSyncMessageType,
    create_sync_message, create_update_message, handle_sync_message,
)
from websockets.exceptions import WebSocketException
from websockets.sync.client import ClientConnection, connect

DOCUMENT_ROOT = "document-store"
TIMEOUT = 15


class DescriptionError(RuntimeError):
    pass


@dataclass(frozen=True)
class Description:
    text: str
    rich: bool
    revision: bytes


def canonical(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def receive_document(socket: ClientConnection) -> Doc:
    doc = Doc()
    socket.send(create_sync_message(doc))
    deadline = monotonic() + TIMEOUT
    while (remaining := deadline - monotonic()) > 0:
        message = socket.recv(timeout=remaining)
        if not isinstance(message, bytes) or len(message) < 2 or message[0] != YMessageType.SYNC:
            continue
        if message[1] in (YSyncMessageType.SYNC_STEP2, YSyncMessageType.SYNC_UPDATE):
            handle_sync_message(message[1:], doc)
        if message[1] == YSyncMessageType.SYNC_STEP2:
            return doc
    raise TimeoutError


def snapshot(doc: Doc) -> Description:
    rich = False

    def render(node, parent: str) -> str:
        nonlocal rich
        if isinstance(node, XmlText):
            rich |= bool(len(node.attributes))
            chunks = []
            for value, marks in node.diff():
                rich |= bool(marks) or not isinstance(value, str) or parent != "paragraph"
                chunks.append(value if isinstance(value, str) else "[embedded content]")
            return "".join(chunks)
        if not isinstance(node, XmlElement):
            rich = True
            return "\n".join(render(child, "fragment") for child in node.children)
        tag = node.tag
        attrs = dict(node.attributes)
        safe_attrs = {
            "textColor": "default", "backgroundColor": "default", "textAlignment": "left",
        }
        rich |= any(not (tag == "blockContainer" and k == "id") and
                    (k not in safe_attrs or v != safe_attrs[k]) for k, v in attrs.items())
        rich |= (parent, tag) not in {
            ("root", "blockGroup"), ("blockGroup", "blockContainer"),
            ("blockContainer", "paragraph"), ("paragraph", "hardBreak"),
        }
        parts = [render(child, tag) for child in node.children]
        if tag in {"blockGroup", "blockContainer", "table", "tableRow", "tableCell"}:
            return "\n".join(parts)
        if tag == "hardBreak":
            return "\n"
        if tag not in {"paragraph", "heading"} and not any(parts):
            return str(attrs.get("url") or attrs.get("name") or f"[{tag}]")
        return "".join(parts)

    if DOCUMENT_ROOT not in doc.keys() and list(doc.keys()):
        raise DescriptionError("Unrecognized collaboration document root; description left unchanged.")
    root = doc.get(DOCUMENT_ROOT, type=XmlFragment)
    text = canonical("\n".join(render(child, "root") for child in root.children))
    return Description(text, rich, doc.get_update())


def replace_update(doc: Doc, text: str) -> bytes:
    root = doc.get(DOCUMENT_ROOT, type=XmlFragment)
    before = doc.get_state()
    blocks = [
        XmlElement("blockContainer", attributes={"id": str(uuid.uuid4())},
                   contents=[XmlElement("paragraph", contents=[XmlText(line)] if line else [])])
        for line in canonical(text).split("\n")
    ]
    with doc.transaction():
        group = root.children[0] if len(root.children) == 1 else None
        if isinstance(group, XmlElement) and group.tag == "blockGroup":
            del group.children[:]
            for block in blocks:
                group.children.append(block)
        else:
            del root.children[:]
            root.children.append(XmlElement("blockGroup", contents=blocks))
    return create_update_message(doc.get_update(before))


def wait_for_save(socket: ClientConnection) -> None:
    deadline = monotonic() + TIMEOUT
    while (remaining := deadline - monotonic()) > 0:
        message = socket.recv(timeout=remaining)
        if isinstance(message, str):
            data = json.loads(message)
            if data.get("type") == "save_status":
                if data.get("status") == "saved":
                    return
                if data.get("status") == "error":
                    raise DescriptionError("Tenzu reported a description save error.")
    raise TimeoutError


@contextmanager
def connection(origin: str, project: str, ref: int, token: str):
    board = urlsplit(origin)
    if board.scheme != "https" or not board.hostname or board.username is not None:
        raise DescriptionError("Description sync requires an HTTPS board URL without credentials.")
    uri = urlunsplit(("wss", board.netloc, f"/collaboration/{quote(project, safe='')}/{ref}",
                      urlencode({"token": token}), ""))
    try:
        with connect(uri, origin=origin, open_timeout=TIMEOUT, proxy=None) as socket:
            yield socket
    except (WebSocketException, OSError, ValueError) as error:
        # Handshake exceptions may include the URL containing the access token.
        raise DescriptionError(f"Tz#{ref}: collaboration sync failed ({type(error).__name__}).") from None


def read(origin: str, project: str, ref: int, token: str) -> Description:
    with connection(origin, project, ref, token) as socket:
        return snapshot(receive_document(socket))


def write(origin: str, project: str, ref: int, token: str, expected: Description, text: str) -> None:
    with connection(origin, project, ref, token) as socket:
        doc = receive_document(socket)
        if snapshot(doc).revision != expected.revision:
            raise DescriptionError(f"Tz#{ref}: description changed during sync; retry.")
        socket.send(replace_update(doc, text))
        socket.send(json.dumps({"command": "save_now"}))
        wait_for_save(socket)
    if read(origin, project, ref, token).text != canonical(text):
        raise DescriptionError(f"Tz#{ref}: saved description could not be verified; retry.")
