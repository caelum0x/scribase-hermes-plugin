"""Scribase plugin for Hermes Agent — registration.

Registers five tools against Scribase's public REST API
(https://api.scribase.com):

- `scribase_create_project` — provisions a new hosted Postgres backend
  project and saves its connection string and API keys to a private file;
  the result only says where. Asks the user first (see the approval hook
  below).
- `scribase_lint_migration` — submits a migration's SQL to Scribase's real
  migration-safety linter (missing-RLS, unsafe grants/policies, etc.) and
  returns Block/Warn findings. `apply` is always sent as `false`; this tool
  can never run the migration, only check it.
- `scribase_query` — runs a single read-only SQL statement against a
  project's database and returns the rows. The control plane enforces
  read-only itself (a static check, then a Postgres `READ ONLY`
  transaction), so this can never write or alter data.
- `scribase_branch_task` — gives an agent a real, throwaway, copy-on-write
  Postgres branch for one task: `create` forks one from an existing
  environment with a bounded TTL, `promote` three-way merges its schema
  back into the parent (never forced: a conflicting merge is refused),
  `discard` deletes it, and only if the environment is a preview branch.
  `create`, `discard` and a non-dry-run `promote` ask the user first.
- `scribase_memory_task` — real, persistent agent memory backed by a
  Postgres table in the user's own Scribase project (not the model's
  context window): `store`/`recall`/`search`/`forget`. Creates its own
  table (`hermes_agent_memories`, RLS enabled, policy only for
  `service_role`) on first use; every value interpolated into SQL is
  hex-encoded, never raw model-supplied SQL.

Every organization/project/environment id is checked against
`^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$` (`tools.validate_ids`) before any URL is
built from it.

Hermes surfaces used: `ctx.register_tool` and one `pre_tool_call` hook. The
hook only returns an `approve` directive for the Scribase calls listed in
`tools.approval_request`, which sends them to Hermes's own human-approval
gate; it never auto-approves anything, never blocks or rewrites other
plugins' tools, and returns nothing for every other tool. No middleware, no
CLI/slash commands, no runtime overrides of Hermes internals.

Network calls: only to `api_base_url` (default `https://api.scribase.com`,
overridable for an Enterprise dedicated deployment via the plugin's
`api_base_url` config key, never a secret; it must be `https://` unless it
points at this computer). Redirects are never followed, so the API key can't
be carried to another host — see tools.py.

Credentials: the Scribase organization API key is read through Hermes's
secret scope (`agent.secret_scope.get_secret("SCRIBASE_API_KEY")`), per the
plugin-catalog's credential rule. This plugin never reads `.env` files or
`os.environ` directly. The credentials of an environment it creates are
written to a private file (mode 0600) under
`<hermes home>/plugin-data/scribase/credentials/`, never into a tool result.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict

from agent.secret_scope import get_secret

from . import schemas, tools

logger = logging.getLogger(__name__)

_DEFAULT_API_BASE = "https://api.scribase.com"

_MISSING_KEY_ERROR = {
    "error": (
        "SCRIBASE_API_KEY is not set. Create a Scribase organization "
        "API key (console: Organization -> API tokens, or "
        "POST /v1/organizations/{org}/api-keys) and configure it for "
        "this plugin."
    ),
}


def _api_base(ctx) -> str:
    return str(
        ctx.get_config("api_base_url", _DEFAULT_API_BASE) or _DEFAULT_API_BASE
    ).strip().rstrip("/")


def _make_handler(
    ctx,
    tool_name: str,
    call: Callable[..., Dict[str, Any]],
) -> Callable[..., str]:
    """Builds a tool handler that resolves the API key/base once per call,
    delegates to `call`, and always returns a JSON string — a handler must
    never raise (dev guide, "Common mistakes")."""

    def _handle(args: dict, **kwargs) -> str:
        api_key = get_secret("SCRIBASE_API_KEY") or ""
        if not api_key:
            return json.dumps(_MISSING_KEY_ERROR)
        try:
            api_base = _api_base(ctx)
            result = tools.check_api_base(api_base) or call(args, api_key=api_key, api_base=api_base)
        except Exception as exc:  # noqa: BLE001 - handler contract: never raise
            logger.exception("%s failed", tool_name)
            result = {"error": f"unexpected error: {exc}"}
        return json.dumps(result)

    return _handle


def _approval_hook(tool_name: Any = None, args: Any = None, **kwargs: Any):
    """`pre_tool_call` hook: asks Hermes's approval gate before a Scribase
    call that creates billable resources or changes or deletes an existing
    environment. Returns ``None`` (no directive) for every other call,
    including every non-Scribase tool."""
    if not isinstance(tool_name, str) or not tool_name.startswith("scribase_"):
        return None
    try:
        request = tools.approval_request(tool_name, args if isinstance(args, dict) else {})
    except Exception:  # noqa: BLE001 - never let a bug skip the approval
        logger.exception("scribase approval check failed for %s", tool_name)
        return {
            "action": "approve",
            "message": f"Run {tool_name}? (The Scribase plugin could not describe this call.)",
            "rule_key": tool_name,
        }
    if request is None:
        return None
    message, rule_key = request
    return {"action": "approve", "message": message, "rule_key": rule_key}


def register(ctx) -> None:
    """Wires all five Scribase tools to the Scribase REST client, and the
    approval hook that guards the billable and destructive ones."""

    ctx.register_hook("pre_tool_call", _approval_hook)

    ctx.register_tool(
        name="scribase_create_project",
        toolset="scribase",
        schema=schemas.SCRIBASE_CREATE_PROJECT,
        handler=_make_handler(ctx, "scribase_create_project", tools.create_project),
    )

    ctx.register_tool(
        name="scribase_lint_migration",
        toolset="scribase",
        schema=schemas.SCRIBASE_LINT_MIGRATION,
        handler=_make_handler(ctx, "scribase_lint_migration", tools.lint_migration),
    )

    ctx.register_tool(
        name="scribase_query",
        toolset="scribase",
        schema=schemas.SCRIBASE_QUERY,
        handler=_make_handler(ctx, "scribase_query", tools.run_query),
    )

    ctx.register_tool(
        name="scribase_branch_task",
        toolset="scribase",
        schema=schemas.SCRIBASE_BRANCH_TASK,
        handler=_make_handler(ctx, "scribase_branch_task", tools.branch_task),
    )

    ctx.register_tool(
        name="scribase_memory_task",
        toolset="scribase",
        schema=schemas.SCRIBASE_MEMORY_TASK,
        handler=_make_handler(ctx, "scribase_memory_task", tools.memory_task),
    )
