import io
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error

from integrations.models import IngestedJob, NormalizedJobPosting
from integrations.pipeline.destinations import NotionBoardDestination
from job_application_agents.plugins.notion import NotionClient, NotionPlugin
from job_application_agents.plugins.notion.client import NotionAPIError
from job_application_agents.plugins.notion.models import NotionSyncJob
from job_application_agents.plugins.notion.worker import NotionWorker
from scripts import publish_jobs


def matches_filter(page, condition):
    if "or" in condition:
        return any(matches_filter(page, part) for part in condition["or"])
    if "and" in condition:
        return all(matches_filter(page, part) for part in condition["and"])
    prop = page["properties"].get(condition["property"], {})
    if "url" in condition:
        return (prop.get("url") or "").startswith(condition["url"]["starts_with"])
    value = "".join(part["text"]["content"] for part in prop.get("rich_text", []))
    return value == condition["rich_text"]["equals"]


class Board(NotionClient):
    """Implement just the REST requests used by the publisher, in memory."""

    def __init__(self):
        super().__init__("test")
        self.pages = {}
        self.lose_response = False

    def _request(self, method, path, data=None, headers=None):
        if (method, path) == ("POST", "databases/board/query"):
            pages = [p for p in self.pages.values() if matches_filter(p, data["filter"])]
            return {"results": pages, "has_more": False}
        if (method, path) == ("POST", "pages"):
            page_id = str(len(self.pages) + 1)
            page = {**data, "id": page_id, "url": f"https://notion.test/{page_id}"}
            self.pages[page_id] = page
            if self.lose_response:
                self.lose_response = False
                raise TimeoutError("response lost after creation")
            return page
        if method == "GET" and path.startswith("pages/"):
            return self.pages[path.split("/")[1]]
        raise AssertionError((method, path))


class PublishJobsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        home = mock.patch.object(Path, "home", return_value=self.root)
        home.start()
        self.addCleanup(home.stop)
        self.board = Board()
        self.plugin = NotionPlugin(token="test", database_id="board", client=self.board)

    def opening(self, ref="R1", **changes):
        return {
            "company": "Université A",
            "role": "Gestionnaire",
            "extraction_status": "complete",
            "canonical_url": f"https://jobs.test/{ref}",
            "source_job_id": ref,
            **changes,
        }

    def run_batch(self, *args):
        output = io.StringIO()
        with mock.patch.object(publish_jobs, "NotionPlugin", return_value=self.plugin), redirect_stdout(output):
            status = publish_jobs.main(list(args))
        return status, json.loads(output.getvalue())

    def test_six_openings_twice_via_cli(self):
        staging = self.root / "staging_job"
        for i in range(6):
            directory = staging / str(i)
            directory.mkdir(parents=True)
            (directory / "job.json").write_text(json.dumps(self.opening(str(i))))
        args = ("--all", "--data-root", str(self.root))
        status, first = self.run_batch(*args)
        self.assertEqual(status, 0)
        self.assertEqual([r["action"] for r in first], ["created"] * 6)
        status, second = self.run_batch(*args)
        self.assertEqual(status, 0)
        self.assertEqual([r["action"] for r in second], ["existing"] * 6)
        self.assertEqual(len(self.board.pages), 6)
        for before, after in zip(first, second):
            self.assertEqual(after["notion_page_id"], before["notion_page_id"])
            self.assertEqual(after["notion_page_url"], self.board.pages[before["notion_page_id"]]["url"])

    def test_reference_url_and_lost_response_retries(self):
        self.board.lose_response = True
        with self.assertRaises(TimeoutError):
            self.plugin.publish_opening(self.opening())
        changed_url = self.opening(canonical_url="https://employer.test/expanded")
        self.assertEqual(self.plugin.publish_opening(changed_url)["action"], "existing")
        url_only = self.opening(source_job_id=None, canonical_url="https://jobs.test/R1/")
        self.assertEqual(self.plugin.publish_opening(url_only)["action"], "existing")
        self.assertEqual(len(self.board.pages), 1)
        other = self.opening(company="Université B", canonical_url="https://other.test/R1")
        self.assertEqual(self.plugin.publish_opening(other)["action"], "created")
        with self.assertRaisesRegex(NotionAPIError, "Multiple"):
            self.plugin.publish_opening(self.opening(canonical_url="https://other.test/R1"))

    def test_partial_batch_reports_successes_and_fails_unconfirmed_rows(self):
        selected = self.root / "good.json"
        selected.write_text(json.dumps(self.opening()))
        malformed = self.root / "malformed.json"
        malformed.write_text(json.dumps(self.opening(application_instructions=[{}])))
        status, results = self.run_batch(str(selected), str(malformed), str(self.root / "missing.json"))
        self.assertEqual(status, 1)
        self.assertEqual([r["action"] for r in results], ["created", "failed", "failed"])
        with mock.patch.object(self.board, "retrieve_page", return_value={"id": "1", "url": "https://notion.test/1"}):
            status, results = self.run_batch(str(selected))
        self.assertEqual(status, 1)
        self.assertEqual(results[0]["action"], "failed")

    def test_concurrent_local_publishes_return_same_page(self):
        start = threading.Barrier(2)
        def publish():
            start.wait(timeout=5)
            return self.plugin.publish_opening(self.opening())
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(publish) for _ in range(2)]
            receipts = [f.result(timeout=5) for f in futures]
        self.assertEqual({r["action"] for r in receipts}, {"created", "existing"})
        self.assertEqual(len({r["notion_page_id"] for r in receipts}), 1)

    def test_tracking_parameters_are_ignored_and_job_parameters_are_preserved(self):
        def publish(ref, campaign):
            url = f"https://jobs.test/view?job={ref}&utm_campaign={campaign}"
            return self.plugin.publish_opening(self.opening(source_job_id=None, canonical_url=url))
        first = publish("A", "spring")
        self.assertEqual(publish("A", "winter")["notion_page_id"], first["notion_page_id"])
        self.assertNotEqual(publish("B", "spring")["notion_page_id"], first["notion_page_id"])

    def test_retry_after_is_honored_only_for_explicit_rate_limit(self):
        def rejection(code):
            return urllib.error.HTTPError("https://notion.test", code, "", {"Retry-After": "2"}, io.BytesIO(b""))
        client = NotionClient("test")
        with (
            mock.patch("urllib.request.urlopen", side_effect=[rejection(429), io.BytesIO(b'{"id":"ok"}')]) as send,
            mock.patch("job_application_agents.plugins.notion.client.time.sleep") as sleep,
        ):
            self.assertEqual(client._request("POST", "pages", {}), {"id": "ok"})
            sleep.assert_called_once_with(2)
            self.assertEqual(send.call_count, 2)
        with mock.patch("urllib.request.urlopen", side_effect=rejection(503)) as send:
            with self.assertRaises(NotionAPIError):
                client._request("POST", "pages", {})
            self.assertEqual(send.call_count, 1)

    def test_worker_loads_versioned_documents_and_fails_if_expected_file_is_missing(self):
        version_dir = self.root / "v002"
        version_dir.mkdir()
        (version_dir / "resume.pdf").write_bytes(b"new")
        (self.root / "resume.pdf").write_bytes(b"obsolete")
        queue, sync, plugin = mock.Mock(), mock.Mock(), mock.Mock()
        sync.get_user_notion_config.return_value = {}
        sync.fetch_application.return_value.to_dict.return_value = {"local_path": str(self.root)}
        sync.fetch_application_version.return_value.to_dict.return_value = {
            "version": "v002", "local_path": str(version_dir), "artifacts": {"resume.pdf": {}},
        }
        plugin.on_application_saved.return_value = mock.Mock(status="OK", details={
            "notion_page_id": "1", "notion_page_url": "https://notion.test/1",
        })
        job = NotionSyncJob(id="job", user_id="u", application_id="a", action="CREATE_OR_UPDATE",
                            payload={"current_version": "v002"})
        worker = NotionWorker(queue, sync, plugin)
        worker.process(job)
        self.assertEqual(plugin.on_application_saved.call_args.kwargs["files"], {"resume.pdf": b"new"})
        queue.succeed.assert_called_once()
        (version_dir / "resume.pdf").unlink()
        worker.process(job)
        queue.fail.assert_called_once()
        self.assertEqual(plugin.on_application_saved.call_count, 1)
        version_dir.rmdir()
        worker.process(job)
        self.assertFalse(plugin.on_application_saved.call_args.kwargs["sync_documents"])
        self.assertEqual(queue.succeed.call_count, 2)

    def test_staged_destination_returns_receipt_only_after_verification(self):
        with mock.patch("job_application_agents.plugins.notion.NotionPlugin", return_value=self.plugin):
            destination = NotionBoardDestination()
        job = IngestedJob(job_id="1", job_data=NormalizedJobPosting.from_dict(self.opening()))
        self.assertTrue(destination.stage_job(job))
        self.assertEqual(job.notion_page_url, "https://notion.test/1")
        with mock.patch.object(self.board, "retrieve_page", side_effect=TimeoutError), self.assertLogs(level="ERROR"):
            self.assertFalse(destination.stage_job(job))

    def test_application_projection_uses_snapshot_fields_and_recovers_by_application_id(self):
        app = {"company": "Université A", "role": "Gestionnaire", "canonical_url": "https://jobs.test/old"}
        version = {"version": "v002", "job": {"source_job_id": "R1", "location": "Paris"}, "match_score": 0}
        # Existing boards have the lifecycle schema and attachments are managed separately.
        self.board._prepared_databases.add("board")
        first = self.plugin.on_application_saved("user", "application-1", app, version)
        page = self.board.pages[first.details["notion_page_id"]]
        props = page["properties"]
        self.assertEqual(props["Role"]["rich_text"][0]["text"]["content"], "Gestionnaire")
        self.assertEqual(props["Location"]["rich_text"][0]["text"]["content"], "Paris")
        self.assertEqual(props["Job URL"]["url"], app["canonical_url"])
        self.assertEqual(props["Match Score"]["number"], 0)
        app["canonical_url"] = "https://jobs.test/new"
        version["job"]["source_job_id"] = "new-ref"
        with (
            mock.patch.object(self.board, "update_card_properties", return_value=page) as update,
            mock.patch.object(self.board, "update_card_documents"),
        ):
            second = self.plugin.on_application_saved("user", "application-1", app, version)
        self.assertTrue(update.call_args.kwargs["preserve_workflow"])
        self.assertEqual(first.details["notion_page_id"], second.details["notion_page_id"])
        self.assertEqual(len(self.board.pages), 1)
