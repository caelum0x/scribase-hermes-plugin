"""Tests for the 1.4.0 fixes asked for in the Hermes plugin-catalog review:
id validation before any URL is built, approval for billable and destructive
calls, discard limited to preview branches, no forced merges, and a memory
table policy scoped to service_role.

Standard library only: `python -m unittest discover -s tests`. No network:
every HTTP call goes through a fake `_request`.
"""

from __future__ import annotations

import importlib.util
import pathlib
import re
import sys
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
PKG = "scribase_plugin_under_test"


def _load_plugin():
    # `__init__.py` imports Hermes's secret scope; stub it so the package
    # imports outside Hermes.
    agent = sys.modules.setdefault("agent", types.ModuleType("agent"))
    scope = types.ModuleType("agent.secret_scope")
    scope.get_secret = lambda name: "test-key"
    sys.modules["agent.secret_scope"] = scope
    agent.secret_scope = scope
    spec = importlib.util.spec_from_file_location(
        PKG, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[PKG] = module
    spec.loader.exec_module(module)
    return module


plugin = _load_plugin()
tools = sys.modules[f"{PKG}.tools"]

API = "https://api.example.test"
BAD_IDS = [
    "", "production/database/execute", "prod?x=1", "prod#frag", "prod\n",
    "-prod", "_prod", "pro d", "prod%2Fx", "../prod", "prod.", "a" * 64,
]
GOOD_IDS = ["production", "a", "A1", "agent-ab12cd34", "my_env-2", "a" * 63]


class FakeApi:
    """Records every request and answers from a queue of (status, body)."""

    def __init__(self, *responses):
        self.calls = []
        self.responses = list(responses)

    def __call__(self, method, url, api_key, body=None, extra_headers=None):
        self.calls.append((method, url, body))
        if self.responses:
            return self.responses.pop(0)
        return 200, {}


def run(fn, args, api):
    with mock.patch.object(tools, "_request", api), mock.patch.object(tools.time, "sleep", lambda s: None):
        return fn(args, api_key="k", api_base=API)


class IdValidationTests(unittest.TestCase):
    def test_pattern(self):
        for good in GOOD_IDS:
            self.assertIsNone(tools.validate_ids(x=good), good)
        for bad in BAD_IDS:
            self.assertIsNotNone(tools.validate_ids(x=bad), repr(bad))

    def _assert_rejected_without_request(self, fn, base_args, field):
        # The tools strip surrounding whitespace first (so "prod\n" is just
        # "prod"); every value still invalid after that must be refused.
        for bad in [b for b in BAD_IDS if b.strip() and tools.validate_ids(x=b.strip())]:
            api = FakeApi()
            result = run(fn, {**base_args, field: bad}, api)
            self.assertIn("error", result, (field, bad))
            self.assertEqual(api.calls, [], (field, bad))

    def test_every_tool_checks_every_id(self):
        base = {"organization_id": "acme", "project_id": "store", "environment_id": "production"}
        cases = [
            (tools.create_project, base, ["organization_id", "project_id", "environment_id"]),
            (tools.lint_migration, {**base, "up": "select 1"}, ["organization_id", "project_id", "environment_id"]),
            (tools.run_query, {**base, "query": "select 1"}, ["organization_id", "project_id", "environment_id"]),
            (tools.memory_task, {**base, "action": "recall"}, ["organization_id", "project_id", "environment_id"]),
            (tools.branch_task, {**base, "action": "create", "environment_id": "agent-1"},
             ["organization_id", "project_id", "environment_id", "base_environment_id"]),
            (tools.branch_task, {**base, "action": "promote", "environment_id": "agent-1"},
             ["organization_id", "project_id", "environment_id", "base_environment_id"]),
            (tools.branch_task, {**base, "action": "discard", "environment_id": "agent-1"},
             ["organization_id", "project_id", "environment_id"]),
        ]
        for fn, args, fields in cases:
            for field in fields:
                with self.subTest(fn=fn.__name__, action=args.get("action"), field=field):
                    self._assert_rejected_without_request(fn, args, field)

    def test_query_cannot_reach_execute_route(self):
        api = FakeApi()
        result = run(tools.run_query, {
            "organization_id": "acme", "project_id": "store",
            "environment_id": "production/database/execute?",
            "query": "drop table users",
        }, api)
        self.assertIn("error", result)
        self.assertEqual(api.calls, [])

    def test_valid_query_uses_read_only_route(self):
        api = FakeApi((200, {"rows": []}))
        run(tools.run_query, {"organization_id": "acme", "project_id": "store",
                              "environment_id": "production", "query": "select 1"}, api)
        self.assertEqual(api.calls[0][1],
                         f"{API}/v1/organizations/acme/projects/store/environments/production/database/query")

    def test_operation_id_is_one_path_segment(self):
        api = FakeApi((200, {"state": "succeeded"}))
        with mock.patch.object(tools, "_request", api), mock.patch.object(tools.time, "sleep", lambda s: None):
            tools._poll_operation("op/../x?y", "acme", api_key="k", api_base=API)
        self.assertEqual(api.calls[0][1], f"{API}/v1/operations/op%2F..%2Fx%3Fy")


class PromoteTests(unittest.TestCase):
    base = {"action": "promote", "organization_id": "acme", "project_id": "store",
            "environment_id": "agent-1"}

    def test_force_is_never_sent(self):
        api = FakeApi((200, {"applied": False, "conflicts": [{"object": "t"}]}))
        result = run(tools.branch_task, {**self.base, "force": True}, api)
        self.assertIs(api.calls[0][2]["force"], False)
        self.assertEqual(result["status"], "blocked_by_conflicts")

    def test_force_not_in_schema(self):
        props = plugin.schemas.SCRIBASE_BRANCH_TASK["parameters"]["properties"]
        self.assertNotIn("force", props)

    def test_dry_run_flag(self):
        for value, expected in [(True, True), ("true", True), (False, False), ("false", False),
                                (None, False), (1, False), ("yes", False)]:
            api = FakeApi((200, {"applied": False}))
            run(tools.branch_task, {**self.base, "dry_run": value}, api)
            self.assertIs(api.calls[0][2]["dry_run"], expected, value)


class DiscardTests(unittest.TestCase):
    args = {"action": "discard", "organization_id": "acme", "project_id": "store",
            "environment_id": "agent-1"}

    def test_refuses_non_preview(self):
        for kind in ("production", "staging", None, "branch"):
            api = FakeApi((200, {"kind": kind}))
            result = run(tools.branch_task, self.args, api)
            self.assertIn("error", result, kind)
            self.assertEqual([c[0] for c in api.calls], ["GET"], kind)

    def test_refuses_when_record_unreadable(self):
        for status in (404, 403, 500):
            api = FakeApi((status, {"error": "x"}))
            result = run(tools.branch_task, self.args, api)
            self.assertIn("error", result)
            self.assertEqual([c[0] for c in api.calls], ["GET"])

    def test_deletes_preview(self):
        api = FakeApi((200, {"kind": "preview"}), (202, {"id": "op-1"}), (200, {"state": "succeeded"}))
        result = run(tools.branch_task, self.args, api)
        self.assertEqual(result["status"], "discarded")
        self.assertEqual([c[0] for c in api.calls], ["GET", "DELETE", "GET"])
        self.assertTrue(api.calls[1][1].endswith("/environments/agent-1"))


class MemoryPolicyTests(unittest.TestCase):
    def _ddl(self):
        api = FakeApi((200, {}), (200, {"statements": [{"rows": [{"id": "x"}]}]}))
        run(tools.memory_task, {"action": "store", "organization_id": "acme", "project_id": "store",
                                "content": "hi"}, api)
        return api.calls[0][2]["query"].lower()

    def test_no_role_less_policy(self):
        ddl = self._ddl()
        for stmt in re.findall(r"create policy[^;]*", ddl):
            self.assertIn("to service_role", stmt)

    def test_drops_the_1_3_0_policy(self):
        self.assertIn("drop policy if exists hermes_agent_memories_service_all", self._ddl())

    def test_rls_stays_on(self):
        self.assertIn("enable row level security", self._ddl())


class ApprovalTests(unittest.TestCase):
    ids = {"organization_id": "acme", "project_id": "store"}

    def ask(self, tool, **args):
        return tools.approval_request(tool, {**self.ids, **args})

    def test_asks(self):
        self.assertIsNotNone(self.ask("scribase_create_project"))
        self.assertIsNotNone(self.ask("scribase_branch_task", action="create"))
        self.assertIsNotNone(self.ask("scribase_branch_task", action=" Discard ", environment_id="b"))
        self.assertIsNotNone(self.ask("scribase_branch_task", action="promote", environment_id="b"))
        self.assertIsNotNone(self.ask("scribase_branch_task", action="promote", environment_id="b", dry_run="false"))
        self.assertIsNotNone(self.ask("scribase_branch_task", action="promote", environment_id="b", dry_run=1))
        self.assertIsNotNone(self.ask("scribase_branch_task", action="something-else"))
        self.assertIsNotNone(self.ask("scribase_branch_task"))

    def test_does_not_ask(self):
        self.assertIsNone(self.ask("scribase_branch_task", action="promote", environment_id="b", dry_run=True))
        self.assertIsNone(self.ask("scribase_query", query="select 1"))
        self.assertIsNone(self.ask("scribase_lint_migration", up="select 1"))
        for action in ("store", "recall", "search", "forget"):
            self.assertIsNone(self.ask("scribase_memory_task", action=action))
        self.assertIsNone(self.ask("terminal"))

    def test_rule_keys_split_by_action(self):
        keys = {self.ask("scribase_branch_task", action=a, environment_id="b")[1]
                for a in ("create", "promote", "discard")}
        self.assertEqual(len(keys), 3)

    def test_message_names_target(self):
        message, _ = self.ask("scribase_branch_task", action="discard", environment_id="agent-9")
        self.assertIn("acme/store/agent-9", message)


class RegistrationTests(unittest.TestCase):
    def _register(self):
        ctx = mock.Mock()
        ctx.get_config.return_value = None
        plugin.register(ctx)
        hooks = [c.args for c in ctx.register_hook.call_args_list]
        tool_names = [c.kwargs["name"] for c in ctx.register_tool.call_args_list]
        return hooks, tool_names

    def test_registers_hook_and_tools(self):
        hooks, names = self._register()
        self.assertEqual([h[0] for h in hooks], ["pre_tool_call"])
        self.assertEqual(len(names), 5)

    def test_hook_directive(self):
        hooks, _ = self._register()
        hook = hooks[0][1]
        directive = hook(tool_name="scribase_create_project",
                         args={"organization_id": "acme", "project_id": "new"}, task_id="t")
        self.assertEqual(directive["action"], "approve")
        self.assertTrue(directive["message"])
        self.assertIsNone(hook(tool_name="terminal", args={"command": "ls"}, task_id="t"))
        self.assertIsNone(hook(tool_name="scribase_query", args={}, task_id="t"))

    def test_hook_asks_if_describing_fails(self):
        hooks, _ = self._register()
        with mock.patch.object(tools, "approval_request", side_effect=RuntimeError("boom")), \
                self.assertLogs(level="ERROR"):
            directive = hooks[0][1](tool_name="scribase_branch_task", args={}, task_id="t")
        self.assertEqual(directive["action"], "approve")

    def test_manifest_matches_registration(self):
        manifest = (ROOT / "plugin.yaml").read_text()
        hooks, names = self._register()
        for name in names:
            self.assertIn(f"  - {name}\n", manifest)
        self.assertIn("provides_hooks:\n  - pre_tool_call\n", manifest)


class VersionTests(unittest.TestCase):
    def test_user_agent_matches_manifest(self):
        manifest = (ROOT / "plugin.yaml").read_text()
        version = re.search(r'^version: "([^"]+)"', manifest, re.M).group(1)
        self.assertEqual(tools.PLUGIN_VERSION, version)
        seen = {}

        class Resp:
            status = 200
            def read(self): return b"{}"
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_urlopen(req, timeout):
            seen["ua"] = req.get_header("User-agent")
            return Resp()

        with mock.patch.object(tools.urllib.request, "urlopen", fake_urlopen):
            tools._request("GET", f"{API}/v1/x", "k")
        self.assertIn(f"scribase-hermes-plugin/{version} ", seen["ua"])


if __name__ == "__main__":
    unittest.main()
