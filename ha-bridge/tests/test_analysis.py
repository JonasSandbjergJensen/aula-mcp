"""Synthetic tests for the durable analysis queue; no live family data."""
import asyncio
import copy
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest

for name in ("homeassistant", "homeassistant.helpers", "homeassistant.helpers.storage",
             "homeassistant.helpers.event", "homeassistant.exceptions"):
    sys.modules.setdefault(name, types.ModuleType(name))


class FakeStore:
    def __init__(self, *args):
        self.saved = None

    async def async_load(self):
        return copy.deepcopy(self.saved)

    async def async_save(self, data):
        self.saved = copy.deepcopy(data)


sys.modules["homeassistant.helpers.storage"].Store = FakeStore
sys.modules["homeassistant.helpers.event"].async_track_time_interval = lambda *args: lambda: None
sys.modules["homeassistant.exceptions"].HomeAssistantError = type("HomeAssistantError", (Exception,), {})
spec = importlib.util.spec_from_file_location("analysis", Path(__file__).parent.parent / "custom_components/aula_bridge/analysis.py")
analysis = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analysis)


def result(source_id="aula-post-1", **changes):
    value = {"status": "ok", "relevance": "action", "title": "Husk en taske",
             "notification": "Medbring en taske i morgen.", "summary": "Kilden beder om en taske.",
             "actions": [{"text": "Medbring en taske", "deadline": None}],
             "uncertainties": [], "source_ids": [source_id]}
    value.update(changes)
    return value


TEST_PHONES = ("mobile_app_test_a", "mobile_app_test_b")
TEST_CONFIG = {"child_name":"Testbarn", "class_label":"1.A", "year_label":"1. årgang", "school_name":"Testskolen", "school_year":"2026/27", "institution_code":"123", "phone_services":list(TEST_PHONES), "guardian_ids":[1234]}


class FakeApi:
    def __init__(self):
        self.calls = []
        self.posts = [{"id": 1, "title": "Taske", "date": analysis.now_iso(),
                       "institution": "Testskolen", "content": "Medbring en taske i morgen."}]
        self.thread = {"messages": [{"id": "m1", "sendDateTime": analysis.now_iso(),
                                     "text": {"html": "<p>Husk en taske</p>"}, "attachments": []}]}
        self.fail = False

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        if self.fail:
            raise RuntimeError("offline")
        if name == "aula.posts.list":
            return {"posts": copy.deepcopy(self.posts), "moreMessagesExist": False}
        if name == "aula.messages.list_threads":
            return {"threads": [], "hasMorePages": False}
        if name == "aula.messages.get_thread":
            return self.thread if arguments.get("page", 0) == 0 else {"messages": []}
        if name.endswith("get_attachment"):
            return {"attachment_id": "id"}
        if name == "aula.utils.extract_pdf_text":
            return {"ok": True, "text": "PDF-tekst"}
        raise AssertionError(name)


class FakeBus:
    def __init__(self):
        self.listeners = {}

    def async_listen(self, name, callback):
        self.listeners[name] = callback
        return lambda: self.listeners.pop(name, None)


class FakeServices:
    def __init__(self, hass):
        self.hass = hass
        self.calls = []
        self.response = result()
        self.error_phone = None

    async def async_call(self, domain, service, data, blocking):
        self.calls.append((domain, service, copy.deepcopy(data)))
        if domain == "openclaw":
            raw = self.response if isinstance(self.response, str) else json.dumps(self.response)
            await self.hass.bus.listeners["openclaw_message_received"](types.SimpleNamespace(data={
                "session_id": data["session_id"], "message": raw}))
        if service == self.error_phone:
            raise RuntimeError("phone offline")


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = types.SimpleNamespace(bus=FakeBus(), async_create_task=asyncio.create_task)
        self.hass.services = FakeServices(self.hass)
        self.api = FakeApi()
        self.manager = analysis.AulaAnalysis(self.hass, types.SimpleNamespace(api=self.api), "test")
        await self.manager.start()
        self.manager.data["since"] = "2020-01-01T00:00:00+00:00"
        await self.manager.control(True, copy.deepcopy(TEST_CONFIG))

    def calls(self, domain):
        return [c for c in self.hass.services.calls if c[0] == domain]

    def make_retry_due(self):
        record = next(iter(self.manager.data["records"].values()))
        record["retry_after"] = "2020-01-01T00:00:00+00:00"
        return record

    async def test_railway_502_is_retried_after_restart_without_early_push(self):
        self.hass.services.response = 'OpenClaw error: Chat error 502: {"message":"Application failed to respond"}'
        await self.manager.scan()
        await self.manager.scan()
        self.assertEqual(len(self.calls("openclaw")), 1)
        self.assertFalse(self.calls("notify"))
        self.assertFalse(self.manager.inbox("parent")["items"])
        record = self.make_retry_due()
        self.assertEqual(record["state"], "retry_pending")
        await self.manager.save()
        await self.manager.stop()
        await self.manager.start()

        self.hass.services.response = result()
        await self.manager.scan()
        await self.manager.scan()
        self.assertEqual(len(self.calls("openclaw")), 2)
        self.assertEqual(len(self.calls("notify")), 2)
        self.assertNotEqual(self.calls("openclaw")[0][2]["session_id"], self.calls("openclaw")[1][2]["session_id"])
        self.assertEqual(len(self.manager.data["records"]), 1)
        self.assertEqual(self.manager.inbox("parent")["items"][0]["state"], "ok")

    async def test_due_retry_runs_before_regular_scan(self):
        self.hass.services.response = "OpenClaw error: Chat error 502: cold start"
        await self.manager.scan()
        now = analysis.datetime.now(analysis.UTC)
        self.manager.next_scan = now + analysis.SCAN_INTERVAL
        await self.manager.tick(now)
        self.assertIsNone(self.manager.task)

        self.make_retry_due()
        self.hass.services.response = result()
        await self.manager.tick(now)
        await self.manager.task
        self.assertEqual(len(self.calls("openclaw")), 2)
        self.assertEqual(self.manager.inbox("parent")["items"][0]["state"], "ok")

    async def test_openclaw_outage_reports_once_after_three_attempts(self):
        self.hass.services.response = "OpenClaw error: Chat error 503: Service Unavailable"
        await self.manager.scan()
        self.make_retry_due()
        await self.manager.scan()
        self.make_retry_due()
        self.assertFalse(self.calls("notify"))
        await self.manager.scan()
        await self.manager.scan()
        self.assertEqual(len(self.calls("openclaw")), 3)
        self.assertEqual(len(self.calls("notify")), 2)
        self.assertIn("OpenClaw svarede ikke", self.calls("notify")[0][2]["message"])
        self.assertEqual(next(iter(self.manager.data["records"].values()))["state"], "needs_review")

    async def test_review_push_groups_sources_and_skips_later_revisions(self):
        first = self.api.posts[0]
        self.api.posts.append(dict(first, id=2))
        self.hass.services.response = "{}"
        await self.manager.scan()
        self.assertEqual(len(self.calls("notify")), 2)
        self.assertIn("2 Aula-kilder", self.calls("notify")[0][2]["message"])
        self.assertEqual(len(self.manager.inbox("parent")["items"]), 2)

        first["title"] += " (opdateret)"
        await self.manager.scan()
        self.assertEqual(len(self.calls("openclaw")), 3)
        self.assertEqual(len(self.calls("notify")), 2)

    async def test_explicit_retry_updates_legacy_failure_and_uses_same_push_tag(self):
        self.hass.services.response = "{}"
        await self.manager.scan()
        self.hass.services.response = result()
        await self.manager.test_source("post", 1, retry=True)
        self.assertEqual(len(self.manager.data["records"]), 1)
        self.assertEqual(self.manager.inbox("parent")["items"][0]["state"], "ok")
        notifications = self.calls("notify")
        self.assertEqual(len(notifications), 4)
        self.assertEqual(notifications[0][2]["data"]["tag"], notifications[2][2]["data"]["tag"])
        with self.assertRaises(analysis.HomeAssistantError):
            await self.manager.test_source("post", 1, retry=True)

    async def test_valid_result_and_duplicate_do_not_repeat_model_or_push(self):
        await self.manager.scan()
        await self.manager.scan()
        self.assertEqual(len(self.calls("openclaw")), 1)
        self.assertEqual(len(self.calls("notify")), 2)
        self.assertEqual(len(self.manager.data["records"]), 1)

    async def test_revision_is_processed_but_expiring_url_is_ignored(self):
        item = self.api.posts[0]
        item["attachments"] = [{"name": "brev.pdf", "url": "https://example.test/a?expires=1"}]
        await self.manager.scan()
        item["attachments"][0]["url"] = "https://example.test/a?expires=2"
        await self.manager.scan()
        self.assertEqual(len(self.calls("openclaw")), 1)
        item["content"] = "Medbring to tasker"
        await self.manager.scan()
        self.assertEqual(len(self.calls("openclaw")), 2)

    async def test_response_before_service_returns_is_captured(self):
        await self.manager.scan()
        record = next(iter(self.manager.data["records"].values()))
        self.assertEqual(record["state"], "ok")
        self.assertFalse(self.manager.waiters)

    async def test_invalid_json_only_sends_generic_review_notice(self):
        self.hass.services.response = "Det skal I huske!"
        await self.manager.scan()
        self.assertFalse(self.calls("notify"))
        self.make_retry_due()
        await self.manager.scan()
        self.assertEqual(next(iter(self.manager.data["records"].values()))["state"], "needs_review")
        self.assertEqual(len(self.calls("notify")), 2)
        self.assertNotIn("taske", self.calls("notify")[0][2]["message"])

    async def test_wrong_source_only_sends_generic_review_notice(self):
        self.hass.services.response = result(source_id="aula-post-999")
        await self.manager.scan()
        self.assertEqual(len(self.calls("notify")), 2)
        self.assertNotIn("taske", self.calls("notify")[0][2]["message"])

    async def test_unsupported_attachment_forces_review(self):
        self.api.posts[0]["attachments"] = [{"name": "brev.docx", "url": "https://example.test/secret"}]
        await self.manager.scan()
        self.assertEqual(len(self.calls("notify")), 2)
        self.assertNotIn("taske", self.calls("notify")[0][2]["message"])
        record = next(iter(self.manager.data["records"].values()))
        self.assertEqual(record["state"], "needs_review")
        self.assertNotIn("https://example.test/secret", self.calls("openclaw")[0][2]["message"])

    async def test_pdf_is_extracted_before_model_call(self):
        self.api.posts[0]["attachments"] = [{"name": "brev.pdf", "url": "https://example.test/secret"}]
        await self.manager.scan()
        sent = self.calls("openclaw")[0][2]["message"]
        self.assertIn("PDF-tekst", sent)
        self.assertNotIn("https://example.test/secret", sent)

    async def test_test_source_never_sends_phone_push(self):
        await self.manager.test_source("post", 1)
        self.assertFalse(self.calls("notify"))
        self.assertEqual(len(self.calls("openclaw")), 1)

    async def test_model_auth_failure_waits_for_explicit_retry(self):
        self.hass.services.response = "OpenClaw error: Chat error 401: sign in"
        first = await self.manager.scan()
        self.assertEqual(first["records"][0]["error"], "OpenClawAuthenticationError")
        await self.manager.scan()
        self.assertEqual(len(self.calls("openclaw")), 1)
        self.hass.services.response = result()
        recovered = await self.manager.test_source("post", 1, retry=True)
        self.assertEqual(recovered["records"][0]["state"], "ok")

    async def test_source_error_is_visible(self):
        self.api.fail = True
        status = await self.manager.scan()
        self.assertEqual(status["error"], "RuntimeError")
        self.assertFalse(self.calls("notify"))
        self.assertTrue(self.calls("persistent_notification"))

    async def test_failed_feed_does_not_block_other_feed_or_repeat_notice(self):
        normal_call = self.api.call

        async def broken_threads(name, args):
            if name == "aula.messages.list_threads":
                raise RuntimeError("private source content")
            return await normal_call(name, args)

        self.api.call = broken_threads
        first = await self.manager.scan()
        self.assertEqual(first["records"][0]["state"], "ok")
        self.assertIsNone(first["last_scan"])
        self.assertEqual(first["scan_errors"], {"aula.messages.list_threads · side 1": "RuntimeError"})
        await self.manager.scan()
        warnings = [c for c in self.calls("persistent_notification") if c[1] == "create"]
        self.assertEqual(len(warnings), 1)
        self.assertNotIn("private source content", warnings[0][2]["message"])

        self.api.call = normal_call
        recovered = await self.manager.scan()
        self.assertTrue(recovered["last_scan"])
        self.assertEqual(recovered["scan_errors"], {})
        self.assertIsNone(recovered["error"])
        self.assertEqual(self.calls("persistent_notification")[-1][1], "dismiss")
        self.assertEqual(len(self.calls("openclaw")), 1)

    async def test_sensitive_thread_has_generic_push(self):
        self.hass.services.response = result(source_id="aula-thread-2", title="Privat detalje", notification="Privat indhold")
        await self.manager.process("thread", {"id": 2, "sensitive": True, "extraRecipientsCount": 2, "subject": "Kontaktbog", "latestMessage": {"id": "m1"}})
        self.assertEqual(len(self.calls("notify")), len(TEST_PHONES))
        for _, _, data in self.calls("notify"):
            self.assertNotIn("Privat indhold", data["message"])
            self.assertIn("personlig besked", data["message"])

    async def test_ordinary_private_thread_push_has_short_analysis(self):
        self.hass.services.response = result(source_id="aula-thread-2", title="Husk støvler",
                                             notification="Tag støvler med på fredag.", relevance="information")
        await self.manager.process("thread", {"id": 2, "sensitive": False,
                                   "extraRecipientsCount": 0, "subject": "Kontaktbog",
                                   "latestMessage": {"id": "m1"}})
        self.assertEqual(len(self.calls("notify")), len(TEST_PHONES))
        for _, _, data in self.calls("notify"):
            self.assertEqual(data["message"], "Tag støvler med på fredag.")
            self.assertEqual(data["data"]["url"], "/dashboard-aula")

    async def test_restart_marks_interrupted_job_and_preserves_disable(self):
        self.manager.data["records"]["interrupted"] = {"source_id": "aula-post-99", "state": "processing", "test": False}
        await self.manager.control(False)
        await self.manager.start()
        self.assertFalse(self.manager.data["enabled"])
        self.assertEqual(self.manager.data["records"]["interrupted"]["state"], "needs_review")

    async def test_one_failed_phone_does_not_block_other(self):
        self.hass.services.error_phone = TEST_PHONES[0]
        await self.manager.scan()
        self.assertEqual(len(self.calls("notify")), 2)
        record = next(iter(self.manager.data["records"].values()))
        self.assertEqual(record["delivery_errors"], [TEST_PHONES[0]])

    async def test_none_is_silent(self):
        self.hass.services.response = result(relevance="none", actions=[], notification="")
        await self.manager.scan()
        self.assertFalse(self.calls("notify"))
        self.assertFalse(self.calls("persistent_notification"))

    async def test_disabled_processing_does_not_push(self):
        await self.manager.control(False)
        await self.manager.process("post", self.api.posts[0])
        self.assertFalse(self.calls("notify"))

    async def test_identical_result_of_new_revision_does_not_repeat_push(self):
        await self.manager.scan()
        self.api.posts[0]["content"] += " Tak."
        await self.manager.scan()
        self.assertEqual(len(self.calls("openclaw")), 2)
        self.assertEqual(len(self.calls("notify")), 2)

    async def test_system_messages_with_null_attachments_are_ignored(self):
        self.api.thread["messages"].insert(0, {"id": "system", "text": None, "attachments": None})
        source = await self.manager.source("thread", {"id": 2, "subject": "Test"})
        self.assertEqual(len(source["messages"]), 1)
        pages = [args["page"] for name, args in self.api.calls if name.endswith("get_thread")]
        self.assertEqual(pages, [0, 1])


class ResultTests(unittest.TestCase):
    def test_validation_rejects_missing_action_or_long_push(self):
        for changes in ({"actions": []}, {"notification": "x" * 351}, {"deadline": "bad"}):
            if "deadline" in changes:
                changes = {"actions": [{"text": "task", "deadline": "bad"}]}
            with self.assertRaises(ValueError):
                analysis.validate_result(json.dumps(result(**changes)), "aula-post-1")


if __name__ == "__main__":
    unittest.main()

