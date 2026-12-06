from __future__ import annotations

import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from job_application_agents.plugins.notion.client import NotionAPIError, NotionClient
from job_application_agents.plugins.notion.models import NotionCardPayload


def authored(block_id, kind, value, author="bot"):
    return {
        "id": block_id, "type": kind, kind: value,
        "created_by": {"id": author}, "last_edited_by": {"id": author},
    }


def text_block(block_id, kind, text, author="bot"):
    return authored(block_id, kind, {"rich_text": [{"plain_text": text}]}, author)


class DocumentRefreshTests(unittest.TestCase):
    def setUp(self):
        self.client = NotionClient("test-token")
        self.blocks = [
            text_block("heading", "heading_2", "Current Documents"),
            text_block("old-label", "paragraph", "Current resume — v001"),
            authored("old-resume", "pdf", {"type": "file"}),
            text_block("letter-label", "paragraph", "Current motivation letter — v001"),
            authored("old-letter", "pdf", {"type": "file"}),
            text_block("note", "paragraph", "Bring printed copies", "user"),
            authored("personal-pdf", "pdf", {"type": "file"}, "user"),
            text_block("other-heading", "heading_2", "Interview", "user"),
            text_block("other-note", "paragraph", "Current resume — v001"),
            authored("other-pdf", "pdf", {"type": "file"}),
        ]
        self.edited = authored("edited", "pdf", {"type": "file", "caption": [{"plain_text": "Current resume — v001"}]})
        self.edited["last_edited_by"] = {"id": "user"}
        self.blocks.insert(5, self.edited)
        self.client._request = Mock(side_effect=self.handle_request)
        self.append_count = 0
        self.fail_delete = False
        self.confirm_append = True

    def handle_request(self, method, path, data=None):
        if method == "GET":
            # Keep document pairs on different pages.
            offset = int(parse_qs(urlsplit(path).query).get("start_cursor", ["0"])[0])
            return {
                "results": self.blocks[offset:offset + 2],
                "has_more": offset + 2 < len(self.blocks),
                "next_cursor": str(offset + 2),
            }
        if method == "PATCH":
            results = []
            for block in data["children"]:
                self.append_count += 1
                kind = block["type"]
                results.append(authored(f"new-{self.append_count}", kind, block[kind]))
            index = next((i + 1 for i, b in enumerate(self.blocks) if b["id"] == data.get("after")), len(self.blocks))
            self.blocks[index:index] = results
            return {"results": results if self.confirm_append else []}
        self.assertEqual(method, "DELETE")
        if self.fail_delete:
            self.fail_delete = False
            raise NotionAPIError("temporary error")
        block_id = path.split("/")[-1]
        self.blocks.remove(next(b for b in self.blocks if b["id"] == block_id))
        return {"archived": True}

    def refresh(self):
        return self.client.update_card_documents("page", "v002", resume_file_id="resume-upload")

    def test_refresh_replaces_only_the_requested_owned_documents(self):
        self.refresh()
        self.assertEqual([b["id"] for b in self.blocks], [
            "heading", "new-1", "letter-label", "old-letter", "edited", "note",
            "personal-pdf", "other-heading", "other-note", "other-pdf",
        ])
        self.assertGreater(sum(c.args[0] == "GET" for c in self.client._request.call_args_list), 1)
        self.assertEqual(self.blocks[1]["pdf"]["file_upload"]["id"], "resume-upload")

    def test_unconfirmed_append_preserves_old_files_and_retry_converges(self):
        self.confirm_append = False
        with self.assertRaises(NotionAPIError):
            self.refresh()
        self.assertIn("old-resume", [b["id"] for b in self.blocks])
        self.assertFalse(any(c.args[0] == "DELETE" for c in self.client._request.call_args_list))
        self.confirm_append = True
        self.refresh()
        self.assertEqual(self.blocks[1]["id"], "new-2")
        self.assertFalse({"old-label", "old-resume", "new-1"} & {b["id"] for b in self.blocks})

    def test_retry_after_interrupted_cleanup_keeps_new_files(self):
        self.fail_delete = True
        with self.assertRaises(NotionAPIError):
            self.refresh()
        self.assertIn("new-1", [b["id"] for b in self.blocks])
        self.refresh()
        self.assertEqual(self.blocks[1]["id"], "new-2")
        self.assertFalse({"old-label", "old-resume", "new-1"} & {b["id"] for b in self.blocks})

    def test_no_uploads_leave_documents_untouched(self):
        self.client.update_card_documents("page", "v002")
        self.client._request.assert_not_called()

    def test_refresh_preserves_manual_workflow_properties_including_cleared_values(self):
        self.client._request = Mock(return_value={"id": "page"})
        payload = NotionCardPayload(application_title="Clerk", company="School", role="Clerk",
                                    status="TO_APPLY", applied_at="2026-02-01", notes="Old note")
        self.client.update_card_properties("page", payload, preserve_workflow=True)
        properties = self.client._request.call_args.kwargs["data"]["properties"]
        self.assertIn("Role", properties)
        self.assertTrue({"Status", "Next Action At", "Applied At", "Notes"}.isdisjoint(properties))
