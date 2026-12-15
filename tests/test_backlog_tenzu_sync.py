"""Exercise Backlog.md <-> Tenzu sync and its initial and subsequent conflict rules."""

import email.policy
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from email.parser import BytesParser
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backlog_tenzu_sync import (  # noqa: E402
    Config,
    Sync,
    TenzuClient,
    TenzuError,
    backlog_comment_safe,
    comment_text,
    decode_tenzu_comment,
    empty_link_state,
    encode_tenzu_comment,
    main,
    merge_field,
    multipart_file_body,
    normalize_status_map,
    parse_board_url,
    safe_attachment_name,
    text_hash,
    _DropAuthorizationOnForeignRedirect,
)


import tenzu_descriptions as descriptions


class SymlinkLaunchTests(unittest.TestCase):
    def test_launch_from_outside_project_uses_tool_environment_and_keeps_arguments(self):
        tool = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(dir=tool) as directory:
            root = Path(directory)
            project = root / "project with spaces"
            (project / "backlog").mkdir(parents=True)
            launcher = project / "tenzu-sync"
            launcher.symlink_to(tool / "backlog_tenzu_sync.py")
            # Start the shebang with the base Python rather than the activated virtualenv.
            (root / "python3").symlink_to(Path(sys.executable).resolve())
            env = {**os.environ, "PATH": str(root), "PYTHONNOUSERSITE": "1"}
            env.pop("PYTHONPATH", None)
            result = subprocess.run([str(launcher), "--dry-run"], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=10)
            self.assertIn(f"Missing {project / 'tenzu-sync.toml'}", result.stderr)
            help_result = subprocess.run(["./tenzu-sync", "--help"], cwd=project, env=env,
                                         capture_output=True, text=True, timeout=10)
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            self.assertIn("--dry-run", help_result.stdout)


class DescriptionSyncTests(unittest.TestCase):
    def setUp(self):
        self.sync = object.__new__(Sync)
        self.sync.project_id = "P"
        self.sync.config = Mock(push_descriptions=True)
        self.sync.backlog = Mock()
        self.sync.tenzu = Mock()
        self.sync.warn = Mock()
        self.sync.changes = 0
        self.sync.sources_of_truth = {}
        self.sync.default_source = None
        self.sync.replace_rich = set()
        self.sync.replace_all_rich = False
        self.sync.dry_run = False
        self.link = {"description_hash": text_hash("local")}

    def reconcile(self, local, remote, rich=False, *, saved=None):
        self.sync.tenzu.read_description.return_value = descriptions.Description(remote, rich, b"rev")
        self.sync.backlog.task.return_value = {"id": "T", "description": remote if saved is None else saved}
        self.sync.sync_description({"id": "T", "description": local}, 15, self.link)

    def test_normalized_pull_warns_once_and_later_tenzu_edit_still_syncs(self):
        self.reconcile("original", "original")
        self.reconcile("original", "edited\n", rich=True, saved="edited")
        self.sync.warn.assert_called_once_with("Tz#15 -> T: Backlog did not retain the exact description")
        self.sync.backlog.edit.assert_called_once_with("T", "-d", "edited\n")

        self.reconcile("edited", "edited\n", rich=True)
        self.sync.backlog.edit.assert_called_once()
        self.sync.warn.assert_called_once()
        self.sync.tenzu.write_description.assert_not_called()

        self.reconcile("edited", "new text", rich=True)
        self.sync.backlog.edit.assert_called_with("T", "-d", "new text")

    def test_changes_to_both_normalized_copies_still_conflict(self):
        self.reconcile("", "original\n", rich=True, saved="original")
        self.sync.backlog.edit.reset_mock()
        self.reconcile("Backlog edit", "Tenzu edit", rich=True)
        self.assertIn("both sides changed since last sync", self.sync.warn.call_args.args[0])
        self.sync.backlog.edit.assert_not_called()
        self.sync.tenzu.write_description.assert_not_called()

    def test_normalized_pull_is_quiet_after_reloading_state_and_local_edits_still_sync(self):
        board = {"base": "https://example.test", "workspace": "W", "project": "P", "workflow": "main"}
        task = {"id": "TP-15", "title": "Test", "status": "Done", "description": ""}
        story = {"ref": 15, "title": "Test", "status": {"name": "Done"}, "totalComments": 0}
        backlog = self.sync.backlog
        backlog.task_ids.return_value = ["TP-15"]
        backlog.task.return_value = task
        backlog.edit.side_effect = lambda task_id, option, text: task.update(description=text.rstrip())
        tenzu = self.sync.tenzu
        tenzu.workflow.return_value = {"id": "workflow", "statuses": [{"name": "Done", "id": "done"}]}
        tenzu.stories.return_value = [story]
        tenzu.story.return_value = story
        remote = descriptions.Description("From Tenzu\n", True, b"rev")
        tenzu.read_description.return_value = remote

        with tempfile.TemporaryDirectory() as directory:
            config = Config(Path(directory), board, "u", "p", download_attachments=False, upload_attachments=False)
            first = Sync(config, dry_run=False)
            first.state["links"]["TP-15"] = empty_link_state(15)
            first.backlog, first.tenzu = backlog, tenzu
            self.assertEqual(first.run(), 1)
            backlog.edit.assert_called_once_with("TP-15", "-d", remote.text)

            second = Sync(config, dry_run=False, replace_all_rich=True)
            second.backlog, second.tenzu = backlog, tenzu
            self.assertEqual(second.run(), 0)
            self.assertEqual(second.changes, 0)
            backlog.edit.assert_called_once()
            tenzu.write_description.assert_not_called()

            task["description"] = "Backlog edit"
            third = Sync(config, dry_run=False, replace_all_rich=True)
            third.backlog, third.tenzu = backlog, tenzu
            self.assertEqual(third.run(), 0)
            tenzu.write_description.assert_called_once_with("P", 15, remote, "Backlog edit")

    def test_first_disagreement_needs_choice_and_rich_replacement_needs_separate_consent(self):
        self.reconcile("local", "remote", True)
        self.assertIn("--source-of-truth T=tenzu", self.sync.warn.call_args.args[0])
        self.sync.sources_of_truth["T"] = "backlog"
        self.reconcile("local", "remote", True)
        self.assertIn("--replace-rich-description T", self.sync.warn.call_args.args[0])
        self.assertIn("--replace-rich-descriptions for all tasks", self.sync.warn.call_args.args[0])
        self.assertNotIn("synced_description_hash", self.link)
        self.sync.tenzu.write_description.assert_not_called()
        self.sync.replace_rich.add("T")
        self.reconcile("local", "remote", True)
        self.sync.tenzu.write_description.assert_called_once()

    def test_board_wide_override_permits_pushes_for_multiple_tasks_but_not_dry_run_writes(self):
        self.sync.default_source = "backlog"
        self.sync.replace_all_rich = True
        self.sync.tenzu.read_description.return_value = descriptions.Description("remote", True, b"rev")
        for dry_run in (True, False):
            self.sync.dry_run = dry_run
            for task_id in ("T", "U"):
                self.sync.sync_description({"id": task_id, "description": "local"}, 15, {})
            self.assertEqual(self.sync.tenzu.write_description.call_count, 0 if dry_run else 2)
        self.sync.warn.assert_not_called()

    def test_board_wide_override_does_not_resolve_conflicts_or_enable_disabled_pushes(self):
        self.sync.replace_all_rich = True
        self.reconcile("local", "remote", True)
        self.assertIn("description conflict", self.sync.warn.call_args.args[0])
        self.sync.default_source = "backlog"
        self.sync.config.push_descriptions = False
        self.reconcile("local", "remote", True)
        self.assertIn("push_descriptions=false", self.sync.warn.call_args.args[0])
        self.sync.tenzu.write_description.assert_not_called()

    def test_select_tenzu_then_propagate_one_sided_clear_even_when_backlog_is_preferred(self):
        self.sync.default_source = "tenzu"
        self.reconcile("local", "remote", True)
        self.sync.backlog.edit.assert_called_with("T", "-d", "remote")
        self.sync.default_source = "backlog"
        self.reconcile("remote", "")
        self.sync.backlog.edit.assert_called_with("T", "-d", "")

    def test_later_description_conflict_waits_for_a_choice_even_if_one_side_clears(self):
        self.reconcile("common", "common")
        before = self.link.copy()

        self.reconcile("Backlog edit", "")

        self.assertIn("description conflict (both sides changed since last sync)",
                      self.sync.warn.call_args.args[0])
        self.sync.backlog.edit.assert_not_called()
        self.sync.tenzu.write_description.assert_not_called()
        self.assertEqual(self.link, before)

        self.sync.sources_of_truth["T"] = "tenzu"
        self.sync.dry_run = True
        self.reconcile("Backlog edit", "")
        self.sync.backlog.edit.assert_not_called()
        self.assertEqual(self.link, before)

        self.sync.dry_run = False
        self.reconcile("Backlog edit", "")
        self.sync.backlog.edit.assert_called_once_with("T", "-d", "")
        self.assertNotEqual(self.link, before)

    def test_failed_or_previewed_write_never_advances_baseline(self):
        self.reconcile("a b", "a b", True)
        before = self.link.copy()
        self.sync.dry_run = True
        self.reconcile("a\nb", "a b")
        self.sync.tenzu.write_description.assert_not_called()
        self.sync.dry_run = False
        self.sync.tenzu.write_description.side_effect = descriptions.DescriptionError("readback failed")
        self.reconcile("a\nb", "a b")
        self.sync.tenzu.write_description.assert_called_once()
        self.assertEqual(self.link, before)

    def test_binary_replace_roundtrip_from_empty_through_multiline_and_clear(self):
        from pycrdt import Doc, handle_sync_message
        server = Doc()
        for value in ("one\n\ntwo\n", "replacement", ""):
            client = Doc()
            client.apply_update(server.get_update())
            update = descriptions.replace_update(client, value)
            handle_sync_message(update[1:], server)
            saved = descriptions.snapshot(server)
            self.assertEqual(saved.text, value)
            self.assertFalse(saved.rich)

    def test_write_waits_for_save_and_reopens_document_to_verify(self):
        from contextlib import contextmanager
        from pycrdt import Doc, handle_sync_message

        server = Doc()
        sessions = []

        @contextmanager
        def connect(*args):
            replies = []
            socket = Mock()
            sessions.append(socket)

            def send(message):
                if isinstance(message, bytes):
                    response = handle_sync_message(message[1:], server)
                    if response is not None:
                        replies.append(response)
                else:
                    self.assertEqual(json.loads(message), {"command": "save_now"})
                    replies.append('{"type":"save_status","status":"saved"}')

            socket.send.side_effect = send
            socket.recv.side_effect = lambda timeout: replies.pop(0)
            yield socket

        with patch.object(descriptions, "connection", connect):
            descriptions.write("https://example.test", "P", 1, "token",
                               descriptions.snapshot(server), "a\n\nb")
        self.assertEqual([s.send.call_count for s in sessions], [3, 1])
        self.assertEqual(descriptions.snapshot(server).text, "a\n\nb")

    def test_marked_text_is_readable_but_protected_from_replacement(self):
        from pycrdt import Doc, XmlFragment
        doc = Doc()
        descriptions.replace_update(doc, "plain")
        group = doc.get(descriptions.DOCUMENT_ROOT, type=XmlFragment).children[0]
        text = group.children[0].children[0].children[0]
        text.insert(5, " bold", {"bold": {}})
        result = descriptions.snapshot(doc)
        self.assertEqual(result.text, "plain bold")
        self.assertTrue(result.rich)


class DescriptionProtocolTests(unittest.TestCase):
    def test_reads_binary_description_without_sending_updates(self):
        from pycrdt import Doc, XmlElement, XmlFragment, XmlText, create_sync_message, handle_sync_message

        from tenzu_descriptions import DOCUMENT_ROOT, snapshot, receive_document

        def block(text):
            return XmlElement("blockContainer", contents=[
                XmlElement("paragraph", contents=[XmlText(text)]),
            ])

        server = Doc({DOCUMENT_ROOT: XmlFragment([
            XmlElement("blockGroup", contents=[block("First line"), block("Café & tea")]),
        ])})
        request = create_sync_message(Doc())
        socket = Mock()
        socket.recv.side_effect = [create_sync_message(server), handle_sync_message(request[1:], server)]

        document = receive_document(socket)

        self.assertEqual(snapshot(document).text,
                         "First line\nCafé & tea")
        socket.send.assert_called_once_with(request)


class AttachmentTests(unittest.TestCase):
    """Attachments move between a story and backlog-attachments/<task id>/ once, without bouncing back."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name)
        self.sync = object.__new__(Sync)
        self.sync.config = Config(self.project, {"base": "https://example.test"}, "u", "p")
        self.sync.project_id = "P"
        self.sync.dry_run = False
        self.sync.changes = 0
        self.sync.warnings = 0
        self.sync.tenzu = Mock()
        self.sync.tenzu.attachments.return_value = [
            {"id": "a1", "name": "wiring.pdf", "size": 3},
        ]
        self.sync.tenzu.download_attachment.side_effect = (
            lambda attachment_id, target: target.write_bytes(b"new")
        )
        self.sync.tenzu.upload_attachment.return_value = {"id": "u1"}
        self.folder = self.project / "backlog-attachments" / "TASK-005"

    def tearDown(self):
        self.temp.cleanup()

    def add_local_file(self, name, data=b"local"):
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / name).write_bytes(data)

    def test_attachment_is_downloaded_once_and_not_uploaded_back(self):
        link = empty_link_state(6)
        self.sync.sync_attachments("TASK-005", 6, link)
        self.sync.sync_attachments("TASK-005", 6, link)
        self.assertEqual((self.folder / "wiring.pdf").read_bytes(), b"new")
        self.assertEqual(link["attachments"], {"a1": "wiring.pdf"})
        self.sync.tenzu.download_attachment.assert_called_once()
        self.sync.tenzu.upload_attachment.assert_not_called()

    def test_new_local_file_is_uploaded_once_and_not_downloaded_back(self):
        self.sync.tenzu.attachments.return_value = []
        self.add_local_file("photo.jpg")
        link = empty_link_state(6)
        self.sync.sync_attachments("TASK-005", 6, link)
        self.sync.tenzu.attachments.return_value = [{"id": "u1", "name": "photo.jpg", "size": 5}]
        self.sync.sync_attachments("TASK-005", 6, link)
        self.sync.tenzu.upload_attachment.assert_called_once_with("P", 6, self.folder / "photo.jpg")
        self.sync.tenzu.download_attachment.assert_not_called()
        self.assertEqual(link["attachments"], {"u1": "photo.jpg"})

    def test_hidden_files_sub_folders_and_oversized_files_are_not_uploaded(self):
        self.sync.tenzu.attachments.return_value = []
        self.add_local_file(".notes.swp")
        (self.folder / "drafts").mkdir()
        self.add_local_file("huge.bin", b"12345")
        link = empty_link_state(6)
        with patch("backlog_tenzu_sync.MAX_UPLOAD_BYTES", 4):
            self.sync.sync_attachments("TASK-005", 6, link)
        self.sync.tenzu.upload_attachment.assert_not_called()
        self.assertEqual(self.sync.warnings, 1)

    def test_existing_local_file_is_kept_and_download_gets_a_suffix(self):
        self.add_local_file("wiring.pdf")
        link = empty_link_state(6)
        self.sync.sync_attachments("TASK-005", 6, link)
        self.assertEqual((self.folder / "wiring.pdf").read_bytes(), b"local")
        self.assertEqual((self.folder / "wiring (2).pdf").read_bytes(), b"new")
        self.assertEqual(link["attachments"], {"a1": "wiring (2).pdf", "u1": "wiring.pdf"})

    def test_dry_run_transfers_nothing(self):
        self.sync.dry_run = True
        self.add_local_file("photo.jpg")
        link = empty_link_state(6)
        self.sync.sync_attachments("TASK-005", 6, link)
        self.assertFalse((self.folder / "wiring.pdf").exists())
        self.sync.tenzu.upload_attachment.assert_not_called()
        self.assertEqual(link["attachments"], {})
        self.assertEqual(self.sync.changes, 2)

    def test_failed_transfers_warn_and_are_retried_next_time(self):
        self.sync.tenzu.download_attachment.side_effect = TenzuError("HTTP 500")
        self.sync.tenzu.upload_attachment.side_effect = TenzuError("HTTP 413")
        self.add_local_file("photo.jpg")
        link = empty_link_state(6)
        self.sync.sync_attachments("TASK-005", 6, link)
        self.assertEqual(self.sync.warnings, 2)
        self.assertEqual(link["attachments"], {})

    def test_earlier_download_record_is_kept_so_files_are_not_uploaded_back(self):
        self.add_local_file("wiring.pdf", b"new")
        link = empty_link_state(6)
        del link["attachments"]
        link["downloaded_attachments"] = {"a1": "wiring.pdf"}
        self.sync.sync_attachments("TASK-005", 6, link)
        self.assertEqual(link["attachments"], {"a1": "wiring.pdf"})
        self.assertNotIn("downloaded_attachments", link)
        self.sync.tenzu.download_attachment.assert_not_called()
        self.sync.tenzu.upload_attachment.assert_not_called()

    def test_disabled_attachments_do_not_call_tenzu(self):
        self.sync.config.download_attachments = False
        self.sync.config.upload_attachments = False
        self.add_local_file("photo.jpg")
        self.sync.sync_attachments("TASK-005", 6, empty_link_state(6))
        self.sync.tenzu.attachments.assert_not_called()
        self.sync.tenzu.upload_attachment.assert_not_called()

    def test_upload_body_is_multipart_with_the_file_field(self):
        body, content_type = multipart_file_body('wir"ing.pdf', b"%PDF\r\n--x")
        message = BytesParser(policy=email.policy.HTTP).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + body
        )
        (part,) = message.iter_parts()
        self.assertEqual(part.get_param("name", header="content-disposition"), "file")
        self.assertEqual(part.get_filename(), "wir_ing.pdf")
        self.assertEqual(part.get_content_type(), "application/pdf")
        self.assertEqual(part.get_payload(decode=True), b"%PDF\r\n--x")

    def test_attachment_names_cannot_escape_the_task_folder(self):
        self.assertEqual(safe_attachment_name("../../etc/passwd", "a1"), "passwd")
        self.assertEqual(safe_attachment_name("..\\evil.bat", "a1"), "evil.bat")
        self.assertEqual(safe_attachment_name(".bashrc", "a1"), "bashrc")
        self.assertEqual(safe_attachment_name("..", "a1"), "attachment-a1")
        self.assertEqual(safe_attachment_name("a:b?.txt", "a1"), "a_b_.txt")

    def test_token_is_dropped_only_when_redirected_to_another_host(self):
        handler = _DropAuthorizationOnForeignRedirect()
        request = urllib.request.Request("https://tenzu.test/api/v1/stories/attachments/a1")
        request.add_header("Authorization", "Bearer secret")
        same = handler.redirect_request(request, None, 302, "Found", {}, "https://tenzu.test/media/f")
        other = handler.redirect_request(request, None, 302, "Found", {}, "https://storage.test/f")
        self.assertEqual(same.get_header("Authorization"), "Bearer secret")
        self.assertIsNone(other.get_header("Authorization"))

    def test_download_follows_redirect_and_streams_the_file(self):
        seen_authorization = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen_authorization.append(self.headers.get("Authorization"))
                if self.path.startswith("/api/"):
                    self.send_response(302)
                    self.send_header("Location", "/media/wiring.pdf")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"%PDF-data")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = TenzuClient(Config(self.project, {"base": f"http://127.0.0.1:{server.server_port}"},
                                        "u", "p"))
            client._access = "token"
            target = self.project / "wiring.pdf"
            client.download_attachment("a1", target)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(target.read_bytes(), b"%PDF-data")
        self.assertEqual(seen_authorization, ["Bearer token", "Bearer token"])


class TitlePrefixTests(unittest.TestCase):
    def setUp(self):
        self.sync = object.__new__(Sync)
        self.sync.config = Config(
            Path("."), {"base": "https://example.test", "workspace": "W",
                        "project": "P", "workflow": "main"}, "u", "p",
            push_descriptions=False,
        )
        self.sync.project_id = "P"
        self.sync.workflow_id = "workflow"
        self.sync.status_ids = {"done": "done-id"}
        self.sync.status_names = {"done-id": "Done"}
        self.sync.dry_run = False
        self.sync.changes = 0
        self.sync.backlog = Mock()
        self.sync.tenzu = Mock()
        self.sync.sync_comments = Mock()
        self.sync.sync_attachments = Mock()
        self.sync.tenzu.read_description.return_value = descriptions.Description("", False, b"")
        self.sync.sources_of_truth = {}
        self.sync.default_source = None
        self.sync.warnings = 0
        self.sync.has_unresolved_conflicts = False

    def test_new_backlog_task_creates_prefixed_story_and_preserves_original(self):
        self.sync.tenzu.create_story.return_value = {"ref": 6}
        task = {"id": "TASK-004", "title": "Task from backlog", "status": "Done"}
        links = {}
        self.sync.create_story_for(task, links)
        self.sync.tenzu.create_story.assert_called_once_with(
            "workflow", "[TASK-004] Task from backlog", "done-id"
        )
        self.assertEqual(links["TASK-004"]["origin"], "backlog")
        self.assertEqual(links["TASK-004"]["title"], "Task from backlog")
        self.sync.backlog.edit.assert_called_once_with(
            "TASK-004", "--add-ref", "https://example.test/workspace/W/project/P/story/6"
        )

    def test_new_tenzu_story_creates_prefixed_task_and_preserves_original(self):
        self.sync.backlog.create.return_value = "TASK-004"
        self.sync.tenzu.story.return_value = {"ref": 6}
        story = {"ref": 6, "title": "Story from Tenzu", "statusId": "done-id"}
        links = {}
        self.sync.tenzu.read_description.return_value = descriptions.Description("from editor", True, b"")
        self.sync.backlog.task.return_value = {"description": "from editor"}
        self.sync.create_task_for(story, links)
        self.assertIn("from editor", self.sync.backlog.create.call_args.args)
        self.assertEqual(self.sync.backlog.create.call_args.args[0], "[Tz#6] Story from Tenzu")
        self.sync.tenzu.update_story.assert_not_called()
        self.assertEqual(links["TASK-004"]["origin"], "tenzu")
        self.assertEqual(links["TASK-004"]["title"], "Story from Tenzu")

    def test_imported_story_has_reference_but_no_placeholder_description(self):
        self.sync.backlog.create.return_value = "TASK-004"
        self.sync.backlog.task.return_value = {}
        self.sync.tenzu.story.return_value = {"ref": 6}
        story = {"ref": 6, "title": "Story from Tenzu", "statusId": "done-id"}
        links = {}

        self.sync.create_task_for(story, links)

        self.sync.backlog.create.assert_called_once_with(
            "[Tz#6] Story from Tenzu", "-s", "Done", "--ref",
            "https://example.test/workspace/W/project/P/story/6",
        )
        self.sync.config.push_descriptions = True
        self.sync.sync_pair(
            {"id": "TASK-004", "title": "[Tz#6] Story from Tenzu", "status": "Done"},
            {"ref": 6, "title": "Story from Tenzu", "status": {"name": "Done"}, "version": 1},
            links["TASK-004"],
        )
        self.sync.tenzu.update_story.assert_not_called()

    def sync_titles(self, origin, backlog_title, tenzu_title, cached="Old", dry_run=False,
                    description=""):
        self.sync.dry_run = dry_run
        link = empty_link_state(6)
        link.update(title=cached, status="Done")
        if origin is not None:
            link["origin"] = origin
        task = {"id": "TASK-004", "title": backlog_title, "status": "Done", "description": description}
        story = {"ref": 6, "title": tenzu_title, "status": {"name": "Done"}, "version": 1}
        self.sync.tenzu.update_story.return_value = story
        self.sync.sync_pair(task, story, link)
        return link

    def test_existing_links_without_origin_do_not_gain_prefixes(self):
        self.sync_titles(None, "Old", "Old")
        self.sync.backlog.edit.assert_not_called()
        self.sync.tenzu.update_story.assert_not_called()

    def test_backlog_copy_updates_tenzu_without_adding_extra_prefixes(self):
        link = self.sync_titles("backlog", "New", "[TASK-004] Old")
        self.sync.tenzu.update_story.assert_called_once_with(
            "P", 6, 1, {"title": "[TASK-004] New"}
        )
        self.assertEqual(link["title"], "New")

    def test_tenzu_copy_edit_updates_original_backlog_without_prefix(self):
        self.sync_titles("backlog", "Old", "[TASK-004] New")
        self.sync.backlog.edit.assert_called_once_with("TASK-004", "-t", "New")
        self.sync.tenzu.update_story.assert_not_called()

    def test_board_default_resolves_later_title_conflict_and_keeps_origin_prefix(self):
        self.sync.default_source = "backlog"
        link = self.sync_titles("tenzu", "[Tz#6] Backlog edit", "Tenzu edit")
        self.sync.tenzu.update_story.assert_called_once_with(
            "P", 6, 1, {"title": "Backlog edit"}
        )
        self.sync.backlog.edit.assert_not_called()
        self.assertEqual(link["title"], "Backlog edit")

    def test_unresolved_title_conflict_leaves_both_titles_and_baseline_untouched(self):
        for baseline in (None, "Old"):
            with self.subTest(baseline=baseline), patch.object(self.sync, "warn") as warn:
                link = self.sync_titles(None, "Backlog title", "Tenzu title", cached=baseline)
                self.assertIn("--source-of-truth TASK-004=tenzu", warn.call_args.args[0])
                self.assertTrue(self.sync.has_unresolved_conflicts)
                self.assertEqual(link["title"], baseline)
                self.sync.backlog.edit.assert_not_called()
                self.sync.tenzu.update_story.assert_not_called()

    def test_story_update_failure_is_not_retried_on_an_unreviewed_story_version(self):
        client = TenzuClient(self.sync.config)
        for changes in ({"title": "New"}, {"statusId": "done-id"}):
            with self.subTest(changes=changes):
                with patch.object(client, "_request", side_effect=TenzuError("PATCH failed")) as request:
                    with self.assertRaisesRegex(TenzuError, "PATCH failed"):
                        client.update_story("P", 6, 1, changes)
                request.assert_called_once_with("PATCH", "/api/v1/projects/P/stories/6", {"version": 1, **changes})

    def test_per_task_choice_overrides_board_default_for_both_fields(self):
        self.sync.default_source = "backlog"
        self.sync.sources_of_truth["TASK-004"] = "tenzu"
        self.sync.tenzu.read_description.return_value = descriptions.Description("Tenzu body", False, b"")
        self.sync.backlog.task.return_value = {"description": "Tenzu body"}
        link = self.sync_titles("tenzu", "[Tz#6] Local", "Remote", cached=None, description="Backlog body")
        self.assertEqual(self.sync.backlog.edit.call_args_list, [
            unittest.mock.call("TASK-004", "-t", "[Tz#6] Remote"),
            unittest.mock.call("TASK-004", "-d", "Tenzu body"),
        ])
        self.assertEqual(link["title"], "Remote")
        self.sync.tenzu.update_story.assert_not_called()
        self.sync.tenzu.write_description.assert_not_called()

    def test_board_default_resolves_initial_titles(self):
        self.sync.default_source = "backlog"
        self.sync_titles("backlog", "Local", "[TASK-004] Remote", cached=None)
        self.sync.tenzu.update_story.assert_called_once_with("P", 6, 1, {"title": "[TASK-004] Local"})

    def test_tenzu_origin_edit_updates_backlog_copy_with_prefix(self):
        self.sync_titles("tenzu", "[Tz#6] Old", "New")
        self.sync.backlog.edit.assert_called_once_with("TASK-004", "-t", "[Tz#6] New")
        self.sync.tenzu.update_story.assert_not_called()

    def test_unchanged_prefixed_pairs_are_not_rewritten(self):
        for origin, backlog_title, tenzu_title in (
            ("backlog", "Old", "[TASK-004] Old"),
            ("tenzu", "[Tz#6] Old", "Old"),
        ):
            with self.subTest(origin=origin):
                self.sync_titles(origin, backlog_title, tenzu_title)
                self.sync.backlog.edit.assert_not_called()
                self.sync.tenzu.update_story.assert_not_called()

    def test_missing_copy_prefix_is_restored_without_changing_original(self):
        self.sync_titles("tenzu", "Old", "Old")
        self.sync.backlog.edit.assert_called_once_with("TASK-004", "-t", "[Tz#6] Old")
        self.sync.tenzu.update_story.assert_not_called()

    def test_dry_run_does_not_change_title_or_cached_value(self):
        link = self.sync_titles("backlog", "New", "[TASK-004] Old", dry_run=True)
        self.sync.tenzu.update_story.assert_not_called()
        self.assertEqual(link["title"], "Old")

    def test_prefix_like_text_in_original_is_not_stripped(self):
        self.sync_titles("backlog", "[TASK-004] Old", "[TASK-004] [TASK-004] Old",
                         cached="[TASK-004] Old")
        self.sync.tenzu.update_story.assert_not_called()
        self.sync.backlog.edit.assert_not_called()


class SourceOfTruthCliTests(unittest.TestCase):
    def test_board_and_task_options_can_be_combined(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "backlog").mkdir()
            with patch("backlog_tenzu_sync.load_config"), patch("backlog_tenzu_sync.Sync") as sync:
                sync.return_value.run.return_value = 0
                result = main(["--project-dir", directory, "--dry-run",
                               "--source-of-truth", "TASK-005=tenzu", "--source-of-truth", "backlog"])
        self.assertEqual(result, 0)
        self.assertEqual(sync.call_args.args[2:], ({"TASK-005": "tenzu"}, set(), "backlog"))
        self.assertFalse(sync.call_args.kwargs["replace_all_rich"])

    def test_rich_replacement_flags_can_be_used_together(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "backlog").mkdir()
            with patch("backlog_tenzu_sync.load_config"), patch("backlog_tenzu_sync.Sync") as sync:
                sync.return_value.run.return_value = 0
                result = main(["--project-dir", directory, "--dry-run",
                               "--replace-rich-descriptions", "--replace-rich-description", "TASK-005"])
        self.assertEqual(result, 0)
        self.assertEqual(sync.call_args.args[3], {"TASK-005"})
        self.assertTrue(sync.call_args.kwargs["replace_all_rich"])


class CommentFormatTests(unittest.TestCase):
    def test_tenzu_editor_comment_is_readable_without_serialized_blocks(self):
        document = [
            {"id": "p1", "type": "paragraph", "props": {},
             "content": [{"type": "text", "text": "Comment for #2", "styles": {}}],
             "children": []},
            {"id": "p2", "type": "paragraph", "content": [], "children": []},
        ]
        self.assertEqual(decode_tenzu_comment(json.dumps(document)), "Comment for #2")

    def test_plain_text_and_json_that_is_not_an_editor_document_are_retained(self):
        for text in ("Legacy comment", '{"text": "literal JSON"}', "[1, 2]"):
            self.assertEqual(decode_tenzu_comment(text), text)

    def test_outgoing_comment_has_editor_blocks_and_preserves_lines(self):
        text = 'raw (Backlog TP-1):\n\nA "test" comment\nNext line'
        document = json.loads(encode_tenzu_comment(text))
        self.assertEqual([block["type"] for block in document], ["paragraph"] * 4)
        self.assertEqual(document[1]["content"], [])
        self.assertEqual(document[2]["content"][0]["text"], 'A "test" comment')
        self.assertEqual(decode_tenzu_comment(json.dumps(document)), text)

    def test_comment_api_sends_serialized_editor_document_not_plain_text(self):
        client = TenzuClient(Config(Path("."), {"base": "https://example.test"}, "u", "p"))
        client._request = Mock(return_value={"id": "created"})
        client.add_comment("project", 2, "test comment")
        method, path, body = client._request.call_args.args
        self.assertEqual((method, path), ("POST", "/api/v1/projects/project/stories/2/comments"))
        self.assertEqual(json.loads(body["text"])[0]["content"][0]["text"], "test comment")

    def test_nested_blocks_and_links_keep_their_text(self):
        document = [{"type": "bulletListItem", "content": [
            {"type": "link", "href": "https://example.test", "content": [
                {"type": "text", "text": "Link", "styles": {"bold": True}}]}],
            "children": [{"type": "paragraph", "content": [
                {"type": "text", "text": "Nested", "styles": {}}]}]}]
        self.assertEqual(
            decode_tenzu_comment(json.dumps(document)), "- [Link](https://example.test)\n  Nested"
        )

    def test_unsupported_inline_content_is_not_silently_discarded(self):
        with self.assertRaisesRegex(RuntimeError, "not synced"):
            decode_tenzu_comment('[{"type":"paragraph","content":[{"type":"unknown"}]}]')

    def test_incoming_comment_is_decoded_and_not_echoed_back_on_next_sync(self):
        sync = object.__new__(Sync)
        sync.project_id = "project"
        sync.dry_run = False
        sync.changes = 0
        sync.backlog = Mock()
        sync.tenzu = Mock()
        sync.tenzu.comments.return_value = [{
            "id": "c1", "text": encode_tenzu_comment("Comment for #2"),
            "createdAt": "2026-12-13", "createdBy": {"username": "raw"},
        }]
        link = empty_link_state(2)
        task = {"id": "TP-2", "comments": []}
        story = {"ref": 2}
        sync.sync_comments(task, story, link)
        expected = "Comment for #2\n\n(From Tenzu story #2, 2026-12-13)"
        sync.backlog.comment.assert_called_once_with("TP-2", expected, "@raw")
        task["comments"] = [{"text": expected}]
        sync.sync_comments(task, story, link)
        sync.backlog.comment.assert_called_once()
        sync.tenzu.add_comment.assert_not_called()


def config_with(status_map, backlog_statuses=("To Do", "In Progress", "Done")):
    return Config(project_dir=Path("."), board={}, username="u", password="p",
                  status_map=normalize_status_map(status_map),
                  backlog_statuses=list(backlog_statuses))


class StatusMapTests(unittest.TestCase):
    def test_several_columns_read_back_as_one_backlog_status(self):
        config = config_with({"To Do": ["New", "Ready"]})
        self.assertEqual(config.backlog_status_name("New"), "To Do")
        self.assertEqual(config.backlog_status_name("ready"), "To Do")

    def test_first_listed_column_is_used_when_pushing(self):
        self.assertEqual(config_with({"To Do": ["New", "Ready"]}).tenzu_status_name("To Do"), "New")

    def test_moving_between_columns_of_one_status_is_not_a_change(self):
        config = config_with({"To Do": ["New", "Ready"]})
        self.assertEqual(merge_field("To Do", config.backlog_status_name("Ready"), "To Do"),
                         ("none", "To Do"))

    def test_a_single_column_name_is_still_accepted(self):
        self.assertEqual(config_with({"To Do": "Todo"}).tenzu_status_name("To Do"), "Todo")

    def test_a_column_mapped_to_two_statuses_is_refused(self):
        with self.assertRaises(SystemExit):
            normalize_status_map({"To Do": ["New"], "Backlog": ["new"]})

    def test_unmapped_column_takes_the_backlog_spelling(self):
        self.assertEqual(config_with({}).backlog_status_name("In progress"), "In Progress")


class StatusSyncTests(unittest.TestCase):
    def run_sync(self, baseline, *, default_source=None, task_source=None):
        config = config_with({"To Do": ["New", "Ready"]})
        config.board = {"base": "https://example.test", "workspace": "W", "project": "P", "workflow": "main"}
        config.upload_attachments = config.download_attachments = False
        link = empty_link_state(9)
        link.update(title="Same title", status=baseline)
        with patch("backlog_tenzu_sync.load_state", return_value={"links": {"TASK-005": link}}):
            sync = Sync(config, dry_run=False, default_source=default_source,
                        sources_of_truth={"TASK-005": task_source} if task_source else None)
        task = {"id": "TASK-005", "title": "Same title", "status": "To Do"}
        story = {"ref": 9, "title": "Same title", "version": 1, "status": {"name": "Done"}, "totalComments": 0}
        sync.backlog = Mock()
        sync.backlog.task_ids.return_value = [task["id"]]
        sync.backlog.task.return_value = task
        sync.tenzu = Mock(username="sync-user")
        sync.tenzu.workflow.return_value = {
            "id": "workflow", "statuses": [{"id": name.lower(), "name": name} for name in ("New", "Ready", "Done")],
        }
        sync.tenzu.stories.return_value = [story]
        sync.tenzu.story.return_value = story
        sync.tenzu.update_story.return_value = story
        sync.tenzu.read_description.return_value = descriptions.Description("", False, b"")
        output = StringIO()
        with redirect_stdout(output), patch("backlog_tenzu_sync.save_state"):
            result = sync.run()
        return result, output.getvalue(), link, sync

    def test_unresolved_status_conflicts_show_story_reference_and_source_choices(self):
        for baseline, reason in ((None, "no common baseline"), ("In Progress", "both sides changed since last sync")):
            with self.subTest(baseline=baseline):
                result, output, link, sync = self.run_sync(baseline)
                self.assertEqual(result, 1)
                self.assertIn(f"TASK-005 / Tz#9: status conflict ({reason})", output)
                self.assertIn("--source-of-truth TASK-005=backlog or --source-of-truth TASK-005=tenzu", output)
                self.assertIn("--source-of-truth backlog or --source-of-truth tenzu", output)
                self.assertEqual(link["status"], baseline)
                sync.tenzu.update_story.assert_not_called()
                sync.backlog.edit.assert_not_called()

    def test_board_wide_backlog_choice_uses_first_mapped_column(self):
        result, output, link, sync = self.run_sync("In Progress", default_source="backlog")
        self.assertEqual(result, 0)
        self.assertIn("Move Tz#9 to Tenzu:New", output)
        sync.tenzu.update_story.assert_called_once_with("P", 9, 1, {"statusId": "new"})
        self.assertEqual(link["status"], "To Do")

    def test_per_task_tenzu_choice_overrides_board_default_for_status(self):
        result, output, link, sync = self.run_sync("In Progress", default_source="backlog", task_source="tenzu")
        self.assertEqual(result, 0)
        self.assertIn("Tenzu:Done:Tz#9", output)
        sync.backlog.edit.assert_called_once_with("TASK-005", "-s", "Done")
        sync.tenzu.update_story.assert_not_called()
        self.assertEqual(link["status"], "Done")

    def test_one_sided_status_edit_syncs_even_when_other_side_is_preferred(self):
        result, _, link, sync = self.run_sync("Done", default_source="tenzu")
        self.assertEqual(result, 0)
        sync.tenzu.update_story.assert_called_once_with("P", 9, 1, {"statusId": "new"})
        self.assertEqual(link["status"], "To Do")


class MergeFieldTests(unittest.TestCase):
    def test_equal_values_need_no_action(self):
        self.assertEqual(merge_field("A", "A", "old"), ("none", "A"))

    def test_change_only_in_tenzu_is_pulled_into_backlog(self):
        self.assertEqual(merge_field("old", "new", "old"), ("pull", "new"))

    def test_change_only_in_backlog_is_pushed_to_tenzu(self):
        self.assertEqual(merge_field("new", "old", "old"), ("push", "new"))


class HelperTests(unittest.TestCase):
    def test_board_url_parts_are_extracted(self):
        board = parse_board_url("https://t.example/workspace/W1/project/P1/kanban/main")
        self.assertEqual(board, {"base": "https://t.example", "workspace": "W1",
                                 "project": "P1", "workflow": "main"})

    def test_non_board_url_is_rejected(self):
        with self.assertRaises(SystemExit):
            parse_board_url("https://t.example/workspace/W1/project/P1/story/3")

    def test_text_hash_ignores_whitespace_differences(self):
        self.assertEqual(text_hash("a  b\n\nc "), text_hash("a b c"))

    def test_separator_lines_are_made_safe_for_backlog_comments(self):
        self.assertEqual(backlog_comment_safe("a\n---\nb"), "a\n- - -\nb")

    def test_comment_text_accepts_several_shapes(self):
        self.assertEqual(comment_text({"body": "x"}), "x")
        self.assertEqual(comment_text({"text": "y"}), "y")
        self.assertEqual(comment_text("z"), "z")
        self.assertEqual(comment_text({"id": 1}), "")


if __name__ == "__main__":
    unittest.main()
