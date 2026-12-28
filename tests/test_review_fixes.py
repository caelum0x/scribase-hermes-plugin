"""Tests for the fixes asked for in the Hermes plugin-catalog reviews.

1.4.0: id validation before any URL is built, approval for billable and
destructive calls, discard limited to preview branches, no forced merges, and
a memory table policy scoped to service_role.
1.5.0: a request carrying the API key never follows a redirect, new credentials
go to a private file and never into a tool result, and `api_base_url` must be
https except on this computer.

Standard library only: `python -m unittest discover -s tests`. No internet:
HTTP calls go through a fake `_request` or to local test servers. With a Hermes
checkout on PYTHONPATH the plugin runs on Hermes's real helpers; without one,
small stand-ins are used.
"""

from __future__ import annotations

import contextlib
import http.server
import importlib.util
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
PKG = "scribase_plugin_under_test"


try:
    import agent.secret_scope  # noqa: F401
    import plugins.plugin_storage  # noqa: F401
    import utils  # noqa: F401
    REAL_HERMES = True
except ImportError:
    REAL_HERMES = False


def _stub_hermes():
    """Stand-ins for the Hermes helpers the plugin imports."""
    def module(name, **attrs):
        mod = types.ModuleType(name)
        vars(mod).update(attrs)
        sys.modules[name] = mod
        parent, _, child = name.rpartition(".")
        if parent:
            setattr(sys.modules[parent], child, mod)

    def plugin_data_dir(name):
        path = pathlib.Path(os.environ["HERMES_HOME"]) / "plugin-data" / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def atomic_json_write(path, data, *, mode=None):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode or 0o666)
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle)

    module("agent")
    module("agent.secret_scope", get_secret=lambda name: "test-key")
    module("plugins")
    module("plugins.plugin_storage", plugin_data_dir=plugin_data_dir)
    module("utils", atomic_json_write=atomic_json_write)


def _load_plugin():
    if not REAL_HERMES:
        _stub_hermes()
    spec = importlib.util.spec_from_file_location(
        PKG, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[PKG] = module
    spec.loader.exec_module(module)
    return module


_home = tempfile.TemporaryDirectory()  # never the user's real Hermes home
os.environ["HERMES_HOME"] = _home.name
unittest.addModuleCleanup(_home.cleanup)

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


READY = {"has_table": True, "has_rls": True, "has_policy": True, "has_open_policy": False}
NEW = {"has_table": False, "has_rls": False, "has_policy": False, "has_open_policy": False}
FROM_1_3_0 = {"has_table": True, "has_rls": True, "has_policy": False, "has_open_policy": True}


class MemorySetupTests(unittest.TestCase):
    args = {"action": "store", "organization_id": "acme", "project_id": "store", "content": "hi"}

    def _store(self, *responses):
        api = FakeApi(*responses)
        return run(tools.memory_task, self.args, api), api

    def test_policies_are_for_service_role_only(self):
        for state in (NEW, FROM_1_3_0):
            sql = tools._memory_setup_sql(state)
            policies = re.findall(r"(?:create|alter) policy[^;]*", sql)
            self.assertTrue(policies)
            for stmt in policies:
                self.assertIn("to service_role", stmt)

    def test_new_table_has_rls_and_a_policy_the_lint_can_see(self):
        sql = tools._memory_setup_sql(NEW)
        self.assertIn("enable row level security;", sql)
        self.assertRegex(sql, r"; create policy ")
        self.assertNotIn("$", sql)  # nothing hidden in a do block
        self.assertNotIn("(true)", sql)  # the lint refuses it for any role

    def test_setup_never_needs_confirmation(self):
        for state in (NEW, FROM_1_3_0):
            self.assertNotRegex(tools._memory_setup_sql(state), r"\b(drop|truncate|delete)\b")

    def test_ready_project_gets_no_ddl(self):
        result, api = self._store((200, {"rows": [READY]}), (200, {"statements": [{"rows": [{"id": "x"}]}]}))
        self.assertEqual(result["status"], "stored")
        self.assertEqual([c[1].rsplit("/", 1)[1] for c in api.calls], ["query", "execute"])
        self.assertTrue(api.calls[1][2]["query"].startswith("insert into "))

    def test_unconfirmed_setup_is_an_error(self):
        waiting = (200, {"status": "confirmation_required", "destructive": [{}]})
        result, api = self._store((200, {"rows": [NEW]}), waiting, (200, {"rows": [NEW]}), waiting)
        self.assertIn("error", result)
        self.assertFalse(any("insert into" in c[2]["query"] for c in api.calls))

    def test_setup_lost_to_a_parallel_call(self):
        result, _ = self._store((200, {"rows": [NEW]}), (400, {"code": "statement_failed"}),
                                (200, {"rows": [READY]}), (200, {"statements": [{"rows": [{"id": "x"}]}]}))
        self.assertEqual(result["status"], "stored")

    def test_store_without_a_returned_row_is_an_error(self):
        result, _ = self._store((200, {"rows": [READY]}), (200, {"statements": []}))
        self.assertIn("error", result)

    def test_nothing_stored_yet_is_not_an_error(self):
        missing = (400, {"code": "query_failed", "detail": "relation does not exist\n(SQLSTATE 42P01)"})
        result = run(tools.memory_task, {**self.args, "action": "recall"}, FakeApi(missing))
        self.assertEqual((result["status"], result["memories"]), ("ok", []))
        result = run(tools.memory_task, {**self.args, "action": "forget", "memory_id": MEMORY_ID}, FakeApi(missing))
        self.assertEqual(result["status"], "not_found")


MEMORY_ID = "4a2c5a00-5f0a-43d9-9337-edd894ca4293"


class ForgetTests(unittest.TestCase):
    args = {"action": "forget", "organization_id": "acme", "project_id": "store",
            "scope": "user-42", "memory_id": MEMORY_ID}

    def test_id_is_compared_as_uuid(self):
        api = FakeApi((200, {"statements": [{"rows": [{"id": MEMORY_ID}]}]}))
        result = run(tools.memory_task, self.args, api)
        self.assertEqual(result["status"], "forgotten")
        self.assertRegex(api.calls[0][2]["query"], r"where id = convert_from\([^;]*'UTF8'\)::uuid and scope = ")

    def test_bad_id_never_reaches_the_api(self):
        for bad in ("", "42", MEMORY_ID + "0", MEMORY_ID + "' or true --"):
            api = FakeApi()
            self.assertIn("error", run(tools.memory_task, {**self.args, "memory_id": bad}, api), bad)
            self.assertEqual(api.calls, [], bad)


@unittest.skipUnless(os.environ.get("SCRIBASE_TEST_DATABASE_URL"),
                     "set SCRIBASE_TEST_DATABASE_URL to an empty throwaway Postgres database")
class MemoryPostgresTests(unittest.TestCase):
    """The SQL the memory tool sends, run by a real Postgres through `psql`.

    Everything happens in one transaction per call against a throwaway
    database; the memory table is dropped before and after.
    """

    args = {"organization_id": "acme", "project_id": "store", "scope": "user-42"}

    def _psql(self, sql):
        return subprocess.run(
            ["psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose",
             os.environ["SCRIBASE_TEST_DATABASE_URL"], "-c", sql],
            capture_output=True, text=True, check=False)

    def _api(self, method, url, api_key, body=None, extra_headers=None):
        sql = body["query"]
        returns_rows = sql.startswith("select") or " returning " in sql
        if returns_rows:
            sql = f"with r as ({sql.rstrip(';')}) select coalesce(json_agg(r), '[]') from r"
        done = self._psql(sql)
        if done.returncode:
            return 400, {"code": "query_failed", "detail": done.stderr}
        rows = json.loads(done.stdout) if returns_rows else []
        if url.endswith("/database/query"):
            return 200, {"rows": rows, "row_count": len(rows), "truncated": False}
        return 200, {"status": "committed", "statements": [{"rows": rows}]}

    def setUp(self):
        self._psql(f"drop table if exists {tools._MEMORY_TABLE}")
        self.addCleanup(self._psql, f"drop table if exists {tools._MEMORY_TABLE}")
        self._psql("create role service_role")  # already there is fine

    def _call(self, action, **args):
        return run(tools.memory_task, {**self.args, "action": action, **args}, self._api)

    def test_forget_deletes_exactly_one_memory(self):
        first = self._call("store", content="prefers dark mode")
        self._call("store", content="prefers terse replies")
        self.assertEqual(first["status"], "stored", first)
        target = {"memory_id": first["memory_id"]}
        self.assertEqual(self._call("forget", scope="someone-else", **target).get("status"), "not_found")
        self.assertEqual(self._call("forget", **target).get("status"), "forgotten")
        self.assertEqual(self._call("forget", **target).get("status"), "not_found")
        self.assertEqual([m["content"] for m in self._call("recall")["memories"]], ["prefers terse replies"])

    def test_only_service_role_reads_the_table(self):
        self._call("store", content="private")
        self._psql("create role anon")
        self._psql(f"grant select on {tools._MEMORY_TABLE} to anon, service_role")
        for role, count in (("anon", "0"), ("service_role", "1")):
            seen = self._psql(f"set role {role}; select count(*) from {tools._MEMORY_TABLE}")
            self.assertEqual(seen.stdout.strip(), count, role)

    def test_policy_from_1_3_0_is_narrowed(self):
        self._call("store", content="kept")
        self._psql(f"drop policy hermes_agent_memories_service_role on {tools._MEMORY_TABLE}; "
                   f"create policy hermes_agent_memories_service_all on {tools._MEMORY_TABLE} "
                   "for all using (true) with check (true)")
        self.assertEqual(self._call("store", content="new")["status"], "stored")
        roles = self._psql("select distinct roles from pg_policies where tablename = 'hermes_agent_memories'")
        self.assertEqual(roles.stdout.strip(), "{service_role}")
        self.assertEqual(len(self._call("recall")["memories"]), 2)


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

    def test_messages_say_where_credentials_go(self):
        for message, _ in (self.ask("scribase_create_project"),
                           self.ask("scribase_branch_task", action="create")):
            self.assertIn("private file", message)
            self.assertIn("not shown in this conversation", message)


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


SECRETS = {
    "anon_key": "sb_anon_AAA", "publishable_key": "sb_publishable_BBB",
    "service_role_key": "sb_secret_CCC", "secret_key": "sb_secret_DDD",
}
DB_URL = "postgresql://postgres:EEE@db.store.example.test:5432/postgres"


class CredentialTests(unittest.TestCase):
    """The new environment's keys and database URL only ever reach the file."""

    project_args = {"organization_id": "acme", "project_id": "store"}
    branch_args = {**project_args, "action": "create", "environment_id": "agent-1"}

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        patcher = mock.patch.dict(os.environ, {"HERMES_HOME": home.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.home = pathlib.Path(home.name)
        # A common umask, so the modes checked below come from the plugin.
        self.addCleanup(os.umask, os.umask(0o022))

    def api(self, *access, project):
        first = [(201, {})] if project else []
        return FakeApi(*first, (202, {"id": "op-1"}), (200, {"state": "succeeded"}), *access)

    def good(self, project):
        return self.api((200, {"api_url": "https://store.example.test", **SECRETS}),
                        (200, {"connection_uri": DB_URL}), project=project)

    def assert_no_secret(self, result):
        text = json.dumps(result)
        for secret in (*SECRETS.values(), DB_URL, "EEE"):
            self.assertNotIn(secret, text)

    def test_saved_to_private_file_only(self):
        for fn, args, env in ((tools.create_project, self.project_args, "production"),
                              (tools.branch_task, self.branch_args, "agent-1")):
            with self.subTest(fn=fn.__name__):
                result = run(fn, args, self.good(fn is tools.create_project))
                self.assertEqual(result["status"], "ready")
                self.assertNotIn("warning", result)
                self.assertEqual(result["api_url"], "https://store.example.test")
                self.assert_no_secret(result)
                path = pathlib.Path(result["credentials_file"])
                self.assertEqual(path, self.home / "plugin-data/scribase/credentials/acme/store" / f"{env}.json")
                saved = json.loads(path.read_text())
                self.assertEqual({k: saved[k] for k in SECRETS}, SECRETS)
                self.assertEqual(saved["connection_uri"], DB_URL)
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                    for folder in list(path.parents)[:3]:
                        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700, folder)

    def test_unreadable_keys_or_url_do_not_leak(self):
        result = run(tools.create_project, self.project_args,
                     self.api((500, {"error": "x", **SECRETS}), project=True))
        self.assertIn("warning", result)
        self.assertNotIn("credentials_file", result)
        self.assert_no_secret(result)
        result = run(tools.create_project, self.project_args,
                     self.api((200, SECRETS), (500, {"connection_uri": DB_URL}), project=True))
        self.assertIn("database URL", result["warning"])
        self.assertNotIn("connection_uri", result["credentials_saved"])
        self.assert_no_secret(result)

    def test_failed_save_does_not_leak(self):
        with mock.patch.object(tools, "atomic_json_write", side_effect=OSError(28, "No space left on device")):
            result = run(tools.create_project, self.project_args, self.good(True))
        self.assertIn("could not be saved", result["warning"])
        self.assertNotIn("credentials_file", result)
        self.assert_no_secret(result)

    def test_nothing_created_when_folder_is_unwritable(self):
        for fn, args in ((tools.create_project, self.project_args), (tools.branch_task, self.branch_args)):
            api = FakeApi()
            with mock.patch.object(tools, "plugin_data_dir", side_effect=PermissionError(13, "Permission denied")):
                result = run(fn, args, api)
            self.assertIn("nothing was created", result["error"])
            self.assertEqual(api.calls, [])

    def test_discard_removes_the_file(self):
        path = pathlib.Path(run(tools.branch_task, self.branch_args, self.good(False))["credentials_file"])
        self.assertTrue(path.exists())
        run(tools.branch_task, {**self.branch_args, "action": "discard"},
            FakeApi((200, {"kind": "preview"}), (202, {"id": "op-2"}), (200, {"state": "succeeded"})))
        self.assertFalse(path.exists())


class ApiBaseTests(unittest.TestCase):
    def test_https_or_this_computer(self):
        for good in ("https://api.scribase.com", "https://api.your-domain.com:8443/x", "http://localhost:8080",
                     "http://127.0.0.1", "http://127.8.0.1:1", "http://[::1]:9000"):
            self.assertIsNone(tools.check_api_base(good), good)
        for bad in ("http://api.scribase.com", "http://10.0.0.5", "http://localhost.evil.test",
                    "http://localhost@evil.test", "http://127.0.0.1.evil.test", "ftp://localhost",
                    "api.scribase.com", "https://", "", "http://[::1"):
            self.assertIsNotNone(tools.check_api_base(bad), bad)

    def test_handler_sends_nothing_to_a_refused_base(self):
        ctx = mock.Mock()
        ctx.get_config.return_value = "http://api.example.test"
        api = FakeApi()
        handler = plugin._make_handler(ctx, "scribase_query", tools.run_query)
        with mock.patch.object(tools, "_request", api), mock.patch.object(plugin, "get_secret", lambda name: "k"):
            result = json.loads(handler({"organization_id": "acme", "project_id": "store",
                                         "environment_id": "production", "query": "select 1"}))
        self.assertIn("https://", result["error"])
        self.assertEqual(api.calls, [])


@contextlib.contextmanager
def _server(answer):
    """A local HTTP server; yields (base URL, list of Authorization headers seen)."""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            status, headers, body = answer(self.path)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.do_GET()

        do_DELETE = do_GET

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()


class RedirectTests(unittest.TestCase):
    """Real requests to local servers that really redirect."""

    def test_redirect_is_never_followed(self):
        for method, body in (("GET", None), ("POST", {"query": "select 1"}), ("DELETE", None)):
            for code in (301, 302, 303, 307, 308):
                with self.subTest(method=method, code=code), \
                        _server(lambda path: (200, {}, b"{}")) as (other, other_seen), \
                        _server(lambda path: (code, {"Location": f"{other}/x"}, b"")) as (api, api_seen):
                    status, result = tools._request(method, f"{api}/v1/x", "org-key", body)
                    self.assertEqual(status, code)
                    self.assertIn("redirect", result["error"])
                    self.assertEqual(api_seen, ["Bearer org-key"])
                    self.assertEqual(other_seen, [])

    def test_local_http_skips_the_proxy(self):
        with _server(lambda path: (200, {}, b"{}")) as (proxy, proxy_seen), \
                _server(lambda path: (200, {}, b'{"ok": true}')) as (api, api_seen), \
                mock.patch.dict(os.environ, {"http_proxy": proxy, "no_proxy": ""}):
            self.assertEqual(tools._request("GET", f"{api}/v1/x", "org-key"), (200, {"ok": True}))
        self.assertEqual((proxy_seen, api_seen), ([], ["Bearer org-key"]))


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

        def fake_open(req):
            seen["ua"] = req.get_header("User-agent")
            return Resp()

        with mock.patch.object(tools, "_open", fake_open):
            tools._request("GET", f"{API}/v1/x", "k")
        self.assertIn(f"scribase-hermes-plugin/{version} ", seen["ua"])


if __name__ == "__main__":
    unittest.main()
