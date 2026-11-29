import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from backend import agent, database
from backend.evaluation import run_evaluation_suite
from backend.agent import SessionCoordinator, tool_signature
from backend import main
from backend.main import app
from backend.schemas import ActionResultEvent, AuthEvent
from backend.settings import Settings
from backend.security import redact_for_llm, redact_url_for_llm, is_allowed_websocket_origin, validate_element_navigation, validate_navigation_url
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

# API unit tests intentionally exercise an in-process unauthenticated test app.
main.settings.auth_required = False


class AgentCoreTests(unittest.TestCase):
    def test_action_result_accepts_screenshot_pair(self):
        event = ActionResultEvent.model_validate({
            "type": "action_result",
            "status": "success",
            "screenshot_before": "data:image/jpeg;base64,before",
            "screenshot_after": "data:image/jpeg;base64,after",
        })

        self.assertEqual(event.screenshot_before, "data:image/jpeg;base64,before")
        self.assertEqual(event.screenshot_after, "data:image/jpeg;base64,after")

    def test_format_dom_includes_rich_metadata(self):
        coordinator = SessionCoordinator(websocket=None)
        text = coordinator.format_dom_for_llm([
            {
                "id": 1,
                "tagName": "INPUT",
                "label": "Email",
                "ariaLabel": "Account email",
                "type": "email",
                "selector": "[data-agent-id=\"1\"]",
                "fingerprint": "abc123",
                "inViewport": True,
            }
        ])

        self.assertIn("label: \"Email\"", text)
        self.assertIn("aria-label: \"Account email\"", text)
        self.assertIn("fingerprint: abc123", text)

    def test_ask_every_time_requires_approval_for_sensitive_action(self):
        coordinator = SessionCoordinator(websocket=None, approval_mode="ask_every_time")
        coordinator.current_dom = [
            {
                "selector": "[data-agent-id=\"2\"]",
                "text": "Delete account",
                "tagName": "BUTTON",
            }
        ]

        reason = coordinator.get_approval_reason("click", "[data-agent-id=\"2\"]")

        self.assertIn("HIGH risk browser action", reason)

    def test_full_access_executes_without_approval(self):
        coordinator = SessionCoordinator(websocket=None, approval_mode="full_access")

        self.assertEqual(coordinator.get_approval_reason("navigate", value="https://example.com"), "")
        self.assertEqual(coordinator.get_approval_reason("click", selector="[data-agent-id=\"1\"]"), "")

    def test_ask_every_time_requires_approval_for_all_risk_levels(self):
        coordinator = SessionCoordinator(websocket=None, approval_mode="ask_every_time")
        coordinator.current_dom = [{"selector": "[data-agent-id=\"1\"]", "text": "Search", "tagName": "BUTTON"}]

        self.assertIn("READ_ONLY risk", coordinator.get_approval_reason("get_text"))
        self.assertIn("LOW risk", coordinator.get_approval_reason("click", "[data-agent-id=\"1\"]"))
        self.assertIn("HIGH risk", coordinator.get_approval_reason("navigate", value="https://example.com"))

    def test_risk_classification_marks_payment_as_critical(self):
        coordinator = SessionCoordinator(websocket=None)
        coordinator.current_dom = [
            {
                "selector": "[data-agent-id=\"4\"]",
                "text": "Checkout and pay",
                "tagName": "BUTTON",
            }
        ]

        risk = coordinator.classify_action_risk("click", "[data-agent-id=\"4\"]")

        self.assertEqual(risk["risk_level"], "critical")
        self.assertIn("Checkout", risk["target_summary"])

    def test_navigation_requires_approval(self):
        coordinator = SessionCoordinator(websocket=None)

        risk = coordinator.classify_action_risk("navigate", value="https://example.com")

        self.assertEqual(risk["risk_level"], "high")

    def test_sensitive_paste_value_is_redacted_for_history(self):
        coordinator = SessionCoordinator(websocket=None)
        coordinator.current_dom = [
            {
                "selector": "[data-agent-id=\"5\"]",
                "tagName": "INPUT",
                "name": "api_token",
            }
        ]

        value = coordinator.redact_action_value("paste_clipboard", "[data-agent-id=\"5\"]", "secret-token")

        self.assertEqual(value, "[redacted]")

    def test_sensitive_input_value_is_redacted_for_history(self):
        coordinator = SessionCoordinator(websocket=None)
        coordinator.current_dom = [
            {
                "selector": "[data-agent-id=\"3\"]",
                "tagName": "INPUT",
                "type": "password",
                "label": "Password",
            }
        ]

        value = coordinator.redact_action_value("input", "[data-agent-id=\"3\"]", "super-secret")

        self.assertEqual(value, "[redacted]")

    def test_rank_dom_prioritizes_goal_terms(self):
        coordinator = SessionCoordinator(websocket=None)
        coordinator.current_goal = "search account settings"

        ranked = coordinator.rank_dom_for_goal([
            {"text": "Home", "selector": "a"},
            {"text": "Account settings", "selector": "b"},
        ])

        self.assertEqual(ranked[0]["selector"], "b")

    def test_tool_signature_is_stable_for_arg_order(self):
        first = tool_signature("click_element", {"selector": "a", "value": "b"})
        second = tool_signature("click_element", {"value": "b", "selector": "a"})

        self.assertEqual(first, second)

    def test_execute_action_ignores_stale_action_result(self):
        coordinator = SessionCoordinator(websocket=None)
        coordinator.current_run_id = "run-current"
        coordinator.current_dom = [{"selector": "a", "text": "Go"}]

        sent_packets = []

        class FakeWebSocket:
            async def send_json(self, payload):
                sent_packets.append(payload)

        async def fake_log_action(action, selector, value, status, detail=""):
            return None

        async def fake_log_run_step(*args, **kwargs):
            return None

        coordinator.websocket = FakeWebSocket()
        coordinator.history.log_action = fake_log_action
        coordinator.log_run_step = fake_log_run_step

        async def run():
            async def feed_results():
                while not sent_packets:
                    await asyncio.sleep(0)
                action_id = sent_packets[0]["action_id"]
                capability_token = sent_packets[0]["capability_token"]
                await coordinator.response_queue.put({
                    "status": "success",
                    "run_id": "run-current",
                    "action_id": "stale-action",
                    "capability_token": "stale-capability",
                    "dom_tree": [{"selector": "stale"}],
                })
                await coordinator.response_queue.put({
                    "status": "success",
                    "run_id": "run-current",
                    "action_id": action_id,
                    "capability_token": capability_token,
                    "dom_tree": [{"selector": "fresh"}],
                })

            feeder = asyncio.create_task(feed_results())
            result = await coordinator.execute_action("click", selector="a")
            await feeder
            return result

        result = asyncio.run(run())

        self.assertIn("Success: Action executed", result)
        self.assertEqual(coordinator.current_dom, [{"selector": "fresh"}])
        self.assertEqual(sent_packets[0]["type"], "agent_execute")

    def test_approval_requires_matching_action_and_capability(self):
        coordinator = SessionCoordinator(websocket=None)
        coordinator.current_run_id = "run-current"

        async def run():
            await coordinator.approval_queue.put({
                "run_id": "run-current",
                "action_id": "wrong-action",
                "capability_token": "capability",
                "approved": True,
            })
            await coordinator.approval_queue.put({
                "run_id": "run-current",
                "action_id": "action-1",
                "capability_token": "capability",
                "approved": True,
            })
            return await coordinator.wait_for_approval("action-1", "capability")

        self.assertTrue(asyncio.run(run()))

    def test_final_response_without_tool_call_does_not_hit_step_limit(self):
        coordinator = SessionCoordinator(websocket=None)
        statuses = []

        async def fake_status(message):
            statuses.append(message)

        async def fake_log_message(role, content):
            return None

        async def fake_log_action(action, selector, value, status, detail=""):
            return None

        coordinator.send_status = fake_status
        coordinator.history.log_message = fake_log_message
        coordinator.history.log_action = fake_log_action

        class FakeLLM:
            def bind_tools(self, tools):
                return self

            async def ainvoke(self, messages):
                return AIMessage(content="SUCCESS: Task completed immediately.")

        async def run():
            with patch.object(agent, "get_llm", return_value=FakeLLM()), \
                patch.object(agent, "DEFAULT_MAX_AGENT_STEPS", 1), \
                patch.object(agent, "create_run", return_value={}), \
                patch.object(agent, "add_run_step", return_value={}), \
                patch.object(agent, "update_run_status", return_value=True):
                await agent.run_browser_agent(coordinator, "done", [])

        asyncio.run(run())
        self.assertIn("SUCCESS: Task completed immediately.", statuses)
        self.assertNotIn("ERROR: Reached maximum execution limit of 1 steps without completion.", statuses)

    def test_multiple_tool_calls_consume_step_budget_per_execution(self):
        coordinator = SessionCoordinator(websocket=None)
        statuses = []
        action_calls = []

        async def fake_status(message):
            statuses.append(message)

        async def fake_execute_action(action_name, selector=None, value=None):
            action_calls.append((action_name, selector, value))
            return "Success: Action executed. Current webpage interactive elements:\n[Empty page or no interactive elements found]"

        async def fake_log_message(role, content):
            return None

        async def fake_log_action(action, selector, value, status, detail=""):
            return None

        coordinator.send_status = fake_status
        coordinator.execute_action = fake_execute_action
        coordinator.history.log_message = fake_log_message
        coordinator.history.log_action = fake_log_action

        first_response = AIMessage(
            content="",
            additional_kwargs={
                "tool_calls": [
                    {"id": "call-1", "function": {"name": "go_back", "arguments": "{}"}, "type": "function"},
                    {"id": "call-2", "function": {"name": "go_forward", "arguments": "{}"}, "type": "function"},
                ]
            },
        )
        final_response = AIMessage(content="SUCCESS: Done after two actions.")

        class FakeLLM:
            def __init__(self):
                self.responses = [first_response, final_response]

            def bind_tools(self, tools):
                return self

            async def ainvoke(self, messages):
                return self.responses.pop(0)

        async def run():
            with patch.object(agent, "get_llm", return_value=FakeLLM()), \
                patch.object(agent, "DEFAULT_MAX_AGENT_STEPS", 2), \
                patch.object(agent, "create_run", return_value={}), \
                patch.object(agent, "add_run_step", return_value={}), \
                patch.object(agent, "update_run_status", return_value=True):
                await agent.run_browser_agent(coordinator, "two actions", [])

        asyncio.run(run())
        self.assertEqual(action_calls, [("back", None, None), ("forward", None, None)])
        self.assertIn("PLAN: Step 1/2: go_back with {}. Verifying after execution.", statuses)
        self.assertIn("PLAN: Step 2/2: go_forward with {}. Verifying after execution.", statuses)
        self.assertIn("SUCCESS: Done after two actions.", statuses)

    def test_limit_message_uses_configured_step_budget(self):
        coordinator = SessionCoordinator(websocket=None)
        statuses = []

        async def fake_status(message):
            statuses.append(message)

        async def fake_log_message(role, content):
            return None

        async def fake_log_action(action, selector, value, status, detail=""):
            return None

        coordinator.send_status = fake_status
        coordinator.history.log_message = fake_log_message
        coordinator.history.log_action = fake_log_action

        repeated_tool_response = AIMessage(
            content="",
            additional_kwargs={
                "tool_calls": [
                    {"id": "call-1", "function": {"name": "go_back", "arguments": "{}"}, "type": "function"},
                    {"id": "call-2", "function": {"name": "go_forward", "arguments": "{}"}, "type": "function"},
                ]
            },
        )

        class FakeLLM:
            def bind_tools(self, tools):
                return self

            async def ainvoke(self, messages):
                return repeated_tool_response

        async def run():
            with patch.object(agent, "get_llm", return_value=FakeLLM()), \
                patch.object(agent, "DEFAULT_MAX_AGENT_STEPS", 1), \
                patch.object(agent, "create_run", return_value={}), \
                patch.object(agent, "add_run_step", return_value={}), \
                patch.object(agent, "update_run_status", return_value=True):
                await agent.run_browser_agent(coordinator, "limit", [])

        asyncio.run(run())
        self.assertIn("PLAN: Step 1/1: go_back with {}. Verifying after execution.", statuses)
        self.assertIn("ERROR: Reached maximum execution limit of 1 steps without completion.", statuses)


class DatabaseTests(unittest.TestCase):
    def test_history_store_persists_session_message_and_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()
            store = database.HistoryStore()

            async def run_history_flow():
                await store.start_session()
                await store.log_message("user", "hello")
                await store.log_action("click", "[data-agent-id=\"1\"]", None, "success")
                await store.end_session()

            asyncio.run(run_history_flow())
            history = database.get_session_history(store.session_id)

            self.assertEqual(history["messages"][0]["content"], "hello")
            self.assertEqual(history["actions"][0]["action"], "click")

    def test_list_sessions_supports_limit_and_offset(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()

            async def seed_sessions():
                for _ in range(3):
                    store = database.HistoryStore()
                    await store.start_session()
                    await store.end_session()

            asyncio.run(seed_sessions())
            page = database.list_sessions(limit=1, offset=1)

            self.assertEqual(len(page), 1)
            self.assertEqual(database.count_sessions(), 3)

    def test_get_session_history_includes_session_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()
            store = database.HistoryStore()

            async def seed_history():
                await store.start_session()
                await store.log_message("user", "hello")
                await store.end_session()

            asyncio.run(seed_history())
            history = database.get_session_history(store.session_id)

            self.assertEqual(history["session_id"], store.session_id)

    def test_delete_session_removes_messages_and_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()
            store = database.HistoryStore()

            async def seed_history():
                await store.start_session()
                await store.log_message("user", "hello")
                await store.log_action("click", "a", None, "success")
                await store.end_session()

            asyncio.run(seed_history())

            self.assertTrue(database.delete_session(store.session_id))
            history = database.get_session_history(store.session_id)
            self.assertEqual(history["messages"], [])
            self.assertEqual(history["actions"], [])

    def test_clear_sessions_returns_deleted_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()

            async def seed_sessions():
                for _ in range(2):
                    store = database.HistoryStore()
                    await store.start_session()
                    await store.end_session()

            asyncio.run(seed_sessions())

            self.assertEqual(database.clear_sessions(), 2)
            self.assertEqual(database.count_sessions(), 0)

    def test_prune_history_removes_expired_session_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()
            store = database.HistoryStore()

            async def seed_history():
                await store.start_session()
                await store.log_message("user", "old message")

            asyncio.run(seed_history())
            conn = sqlite3.connect(database.DB_PATH)
            conn.execute("UPDATE sessions SET started_at = ? WHERE id = ?", ("2000-01-01T00:00:00+00:00", store.session_id))
            conn.commit()
            conn.close()

            self.assertEqual(database.prune_history(7), 1)
            self.assertEqual(database.count_sessions(), 0)

    def test_run_steps_round_trip_with_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()

            database.create_run("run-1", "do the thing", status="running", plan="1. inspect")
            database.add_run_step(
                "run-1",
                event_type="ACTION",
                title="Click search",
                detail="Clicked the visible search button.",
                action="click",
                selector="[data-agent-id=\"1\"]",
                url="https://example.com",
                metadata={"risk_level": "low"},
            )
            database.update_run_status("run-1", "success")

            run = database.get_run("run-1")

            self.assertEqual(run["prompt"], "do the thing")
            self.assertEqual(run["status"], "success")
            self.assertEqual(run["steps"][0]["metadata"], {"risk_level": "low"})

    def test_workflow_crud_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()

            workflow = database.create_workflow(
                "Search flow",
                "Search for {{query}}",
                [{"event_type": "ACTION", "title": "Open search"}],
                source_run_id=None,
            )

            self.assertEqual(database.list_workflows()[0]["id"], workflow["id"])
            self.assertTrue(database.delete_workflow(workflow["id"]))
            self.assertEqual(database.list_workflows(), [])


class SettingsTests(unittest.TestCase):
    def test_auth_handshake_accepts_known_approval_modes_and_rejects_unknown(self):
        self.assertEqual(
            AuthEvent.model_validate({"type": "auth", "approval_mode": "ask_every_time"}).approval_mode,
            "ask_every_time",
        )
        with self.assertRaises(Exception):
            AuthEvent.model_validate({"type": "auth", "approval_mode": "always_allow"})

    def test_local_startup_defaults_do_not_require_token_or_extension_origin(self):
        settings = Settings()
        self.assertFalse(settings.auth_required)
        self.assertEqual(settings.websocket_origins, [])

    def test_explicit_auth_mode_remains_fail_closed(self):
        original_auth_required = main.settings.auth_required
        original_origins = main.settings.ws_allowed_origins
        original_token = main.AUTH_TOKEN
        try:
            main.settings.auth_required = True
            main.settings.ws_allowed_origins = ""
            main.AUTH_TOKEN = ""
            with self.assertRaises(RuntimeError):
                main.validate_startup_security()

            main.settings.ws_allowed_origins = "chrome-extension://example"
            main.AUTH_TOKEN = "test-token"
            main.validate_startup_security()
        finally:
            main.settings.auth_required = original_auth_required
            main.settings.ws_allowed_origins = original_origins
            main.AUTH_TOKEN = original_token

    def test_settings_split_cors_origins(self):
        settings = Settings(CORS_ALLOWED_ORIGINS="http://localhost:3000, https://example.com")

        self.assertEqual(
            settings.cors_origins,
            ["http://localhost:3000", "https://example.com"],
        )
        self.assertFalse(settings.capture_screenshots)

    def test_navigation_policy_blocks_private_and_credential_urls(self):
        self.assertTrue(validate_navigation_url("http://127.0.0.1:8000" )[0])
        self.assertFalse(validate_navigation_url("https://user:pass@example.com" )[0])
        self.assertFalse(validate_navigation_url("javascript:alert(1)" )[0])
        self.assertTrue(validate_navigation_url("https://example.com" )[0])

    def test_websocket_origin_policy_is_explicit(self):
        self.assertTrue(is_allowed_websocket_origin("chrome-extension://abc", ["chrome-extension://*"]))
        self.assertFalse(is_allowed_websocket_origin("https://evil.example", ["chrome-extension://*"]))
        self.assertFalse(is_allowed_websocket_origin(None, ["chrome-extension://*"]))

    def test_element_navigation_policy_blocks_dangerous_links(self):
        self.assertFalse(validate_element_navigation({"href": "javascript:alert(1)"}, "https://example.com")[0])
        self.assertTrue(validate_element_navigation({"href": "http://127.0.0.1:8000"}, "https://example.com")[0])
        self.assertTrue(validate_element_navigation({"href": "/account"}, "https://example.com")[0])

    def test_llm_redaction_removes_common_pii_and_tokens(self):
        value = redact_for_llm("email alice@example.com card 4242 4242 4242 4242 sk-abcdefghijklmnopqrstuv")
        self.assertNotIn("alice@example.com", value)
        self.assertNotIn("4242 4242", value)
        self.assertNotIn("sk-abcdefghijklmnopqrstuv", value)
        self.assertEqual(redact_url_for_llm("https://example.com/?token=secret"), "https://example.com/")


class EvaluationTests(unittest.TestCase):
    def test_local_mock_evaluation_suite_passes(self):
        summary = run_evaluation_suite()

        self.assertEqual(summary["failed"], 0)
        self.assertGreaterEqual(summary["total"], 3)
        self.assertIn("WebAgent Evaluation Summary", summary["markdown"])


class HistoryApiTests(unittest.TestCase):
    def test_sessions_endpoints_list_and_delete_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()
            store = database.HistoryStore()

            async def seed_history():
                await store.start_session()
                await store.log_message("user", "hello")
                await store.end_session()

            asyncio.run(seed_history())

            with TestClient(app) as client:
                response = client.get("/sessions")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["total"], 1)

                delete_response = client.delete(f"/sessions/{store.session_id}")
                self.assertEqual(delete_response.status_code, 200)
                self.assertEqual(delete_response.json(), {"deleted": 1})

                response = client.get("/sessions")
                self.assertEqual(response.json()["total"], 0)

    def test_delete_missing_session_returns_404(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()

            with TestClient(app) as client:
                response = client.delete("/sessions/missing")

            self.assertEqual(response.status_code, 404)

    def test_run_endpoints_and_markdown_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()
            database.create_run("run-api", "browse demo", status="success", plan="Plan text")
            database.add_run_step(
                "run-api",
                "PLAN",
                "Planned task",
                detail="Plan text",
                screenshot_after="data:image/jpeg;base64,demo",
            )

            with TestClient(app) as client:
                list_response = client.get("/runs")
                self.assertEqual(list_response.status_code, 200)
                self.assertEqual(list_response.json()["total"], 1)

                detail_response = client.get("/runs/run-api")
                self.assertEqual(detail_response.status_code, 200)
                self.assertEqual(detail_response.json()["steps"][0]["event_type"], "PLAN")

                export_response = client.get("/runs/run-api/export?format=markdown")
                self.assertEqual(export_response.status_code, 200)
                self.assertIn("# WebAgent Replay: run-api", export_response.text)

                html_export = client.get("/runs/run-api/export?format=html")
                self.assertEqual(html_export.status_code, 200)
                self.assertIn("data:image/jpeg;base64,demo", html_export.text)

    def test_workflow_endpoints_create_list_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()

            with TestClient(app) as client:
                create_response = client.post(
                    "/workflows",
                    json={
                        "name": "Demo workflow",
                        "prompt_template": "Do {{task}}",
                        "steps": [{"title": "First"}],
                    },
                )
                self.assertEqual(create_response.status_code, 200)
                workflow_id = create_response.json()["id"]

                list_response = client.get("/workflows")
                self.assertEqual(len(list_response.json()["workflows"]), 1)

                run_response = client.post(f"/workflows/{workflow_id}/run")
                self.assertEqual(run_response.status_code, 200)
                self.assertEqual(run_response.json()["prompt"], "Do {{task}}")

                delete_response = client.delete(f"/workflows/{workflow_id}")
                self.assertEqual(delete_response.status_code, 200)
                self.assertEqual(delete_response.json(), {"deleted": 1})

    def test_workflow_run_substitutes_variables(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()
            workflow = database.create_workflow(
                "Search flow",
                "Search for {{query}} on {{site}}",
                [],
            )

            with TestClient(app) as client:
                response = client.post(
                    f"/workflows/{workflow['id']}/run",
                    json={"variables": {"query": "WebAgent", "site": "example.com"}},
                )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["prompt"], "Search for WebAgent on example.com")

    def test_workflow_run_rejects_missing_variables(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()
            workflow = database.create_workflow("Search flow", "Search for {{query}}", [])

            with TestClient(app) as client:
                response = client.post(f"/workflows/{workflow['id']}/run", json={"variables": {}})

            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()["detail"]["missing_variables"], ["query"])

    def test_eval_endpoints_run_and_list_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            database.DB_PATH = os.path.join(tmp, "history.db")
            database.init_db()

            with TestClient(app) as client:
                run_response = client.post("/evals/run")
                self.assertEqual(run_response.status_code, 200)
                self.assertEqual(run_response.json()["status"], "pass")

                list_response = client.get("/evals")
                self.assertEqual(list_response.status_code, 200)
                self.assertEqual(len(list_response.json()["evals"]), 1)


if __name__ == "__main__":
    unittest.main()
