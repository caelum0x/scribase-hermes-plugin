"""HTTP client for Scribase's public /v1 management API.

Every function here takes an already-resolved `api_key`/`api_base` and
returns a plain dict — never raises. The caller (`__init__.py`'s tool
handler) is responsible for the handler contract (always return a JSON
string, success or error alike). This module makes network calls only to
`api_base` (default `https://api.scribase.com`, overridable via the
plugin's optional `api_base_url` config key for self-hosted Scribase
clusters) and uses only the Python standard library and Hermes's own
helpers — no third-party dependencies.

No request follows a redirect (`_open`): urllib would repeat the
`Authorization` header to wherever the redirect points, another host included.

A new environment's API keys and database URL are never part of a tool
result: `_save_environment_access()` writes them to a private file (0600) in
the plugin's data folder and the result only says where that file is.

Every organization/project/environment id is checked by `validate_ids()`
before it goes into a URL. `approval_request()` says which calls the
plugin's `pre_tool_call` hook sends to Hermes's approval gate.

Five tools:

- `create_project` — `PUT .../projects/{id}` + `POST /v1/environments`,
  provisions real billable resources.
- `lint_migration` — `POST .../migrations` with `"apply": false` always
  hardcoded here, so it only ever runs the control plane's migration
  linter (missing-RLS, unsafe-grant, lock-unsafe-DDL style rules) and never
  touches the tenant database.
- `run_query` — `POST .../database/query`, a statement the control plane
  itself runs inside a Postgres `READ ONLY` transaction; this client does
  not add its own write guard because the server enforces it twice
  (lexically, then transactionally).
- `branch_task` — `POST /v1/environments` (`kind: "preview"`), `POST
  .../branches/merge`, and `DELETE .../environments/{env}`: a real
  copy-on-write Postgres branch an agent can create for one task, then
  either promote (merge its schema back) or discard (delete it), never
  touching the parent environment except through an explicit, auditable
  merge.
- `memory_task` — `POST .../database/execute` (write-mode SQL, confirmed
  live against a real throwaway project: this is the write-capable sibling
  of `database/query` the Scribase Studio SQL editor uses in "write mode",
  gated to writer-scoped callers, see `crates/control-api/src/http/
  database_editor.rs` and `adapters/sql_execute.rs`) for `store`/`forget`,
  and `POST .../database/query` (the same read-only route `run_query`
  calls) for `recall`/`search`: gives a Hermes agent a real, persistent,
  Postgres-backed memory store — not a prompt's own context window, a real
  table in the user's own Scribase project that survives across sessions.
  All SQL this function sends is built by this module, never passed
  through from the model's arguments as raw SQL (that's what `run_query`
  is for) — only `content`/`metadata`/`scope`/`memory_id` string values are
  interpolated, and every one goes through `_sql_literal()` first (hex-
  encoded as `convert_from(decode('<hex>', 'hex'), 'UTF8')`, not a quoted-
  and-escaped literal — see `_sql_literal()`'s docstring for why: live
  re-verification found that the classic doubled-single-quote escape,
  while not itself SQL-injectable, tripped the control plane's own
  backslash guard on ordinary non-adversarial content such as non-ASCII
  metadata) before it is ever placed in a statement.
"""

from __future__ import annotations

import ipaddress
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from plugins.plugin_storage import plugin_data_dir
from utils import atomic_json_write

# Kept in step with plugin.yaml's `version`; sent in the User-Agent.
PLUGIN_VERSION = "1.5.0"

_PLUGIN_NAME = "scribase"  # names the data folder: <hermes home>/plugin-data/scribase/

_TIMEOUT = 20  # seconds per HTTP call
_POLL_ATTEMPTS = 8
_POLL_INTERVAL = 3  # seconds
_DEFAULT_REGION = "eu-frankfurt"
_DEFAULT_POSTGRES_MAJOR = 17
_DEFAULT_ENVIRONMENT_ID = "production"
_TERMINAL_STATES = ("succeeded", "failed", "cancelled")

# A branch with a TTL of this many hours or less lands in Scribase's own
# "agent branch" slot pool instead of competing with human preview
# environments for the project's regular preview quota (confirmed against
# `control-api/src/adapters/usage.rs::AGENT_BRANCH_MAX_TTL_HOURS = 24` and
# `is_agent_branch()`). `scribase_branch_task` always sends a TTL in this
# range so an agent's branches never starve a human's preview slots, and so
# a branch nobody discards still self-deletes instead of running forever.
_AGENT_BRANCH_MAX_TTL_HOURS = 24
_DEFAULT_BRANCH_TTL_HOURS = 4
_VALID_DATA_MODES = ("snapshot", "sanitized", "schema_only")


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Never follows a redirect; the 3xx answer surfaces as an ``HTTPError``."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open(req: urllib.request.Request):
    """Opens a request that carries the API key, without following redirects.

    ``http://`` is only ever this computer (``check_api_base``), so it also
    skips any configured proxy, which would otherwise see the key in clear."""
    handlers = [_RefuseRedirects()]
    if req.type == "http":
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers).open(req, timeout=_TIMEOUT)


def _request(
    method: str, url: str, api_key: str,
    body: Optional[Dict[str, Any]] = None,
    extra_headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Any]:
    """One HTTP call against the Scribase management API.

    Returns ``(status, parsed_body)``. ``status`` is 0 when the request
    could not be sent at all (DNS/connection failure); callers treat that
    as a terminal error, never a retryable one, to avoid hanging an
    unattended run (plugin-catalog rule 12).
    """
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        # Required, not cosmetic: api.scribase.com sits behind Cloudflare, and a
        # bare CPython urllib request (the literal "Python-urllib/3.x" default
        # User-Agent, with no header set at all otherwise) is hard-blocked by
        # Cloudflare's WAF with a 403 "browser_signature_banned" before it ever
        # reaches the control plane — reproduced live against production while
        # building the 2026-11-06 real-session demo. Any non-default string
        # clears it; this one just also identifies the client honestly.
        "User-Agent": f"scribase-hermes-plugin/{PLUGIN_VERSION} (+https://github.com/caelum0x/scribase-hermes-plugin)",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with _open(req) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            exc.close()
            return exc.code, {
                "error": "the Scribase API answered with a redirect, which this plugin never follows; check api_base_url"
            }
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    except urllib.error.URLError as exc:
        return 0, {"error": f"could not reach the Scribase API: {exc.reason}"}
    if not raw:
        return status, {}
    try:
        return status, json.loads(raw)
    except json.JSONDecodeError:
        return status, {"error": raw[:500]}


def check_api_base(api_base: str) -> Optional[Dict[str, Any]]:
    """Refuses an ``api_base_url`` that would send the API key unencrypted.

    ``https://`` is accepted for any host, ``http://`` only for this computer
    (``localhost`` or a loopback address). Returns an error dict or ``None``.
    """
    try:
        parts = urllib.parse.urlsplit(api_base)
        host = parts.hostname or ""
    except ValueError:
        parts, host = None, ""
    if parts is not None and host:
        if parts.scheme == "https":
            return None
        if parts.scheme == "http":
            if host == "localhost":
                return None
            try:
                if ipaddress.ip_address(host).is_loopback:
                    return None
            except ValueError:
                pass
    return {
        "error": (
            "api_base_url must be an https:// URL (http:// is accepted only for localhost), "
            "so the Scribase API key is never sent unencrypted. Nothing was sent."
        ),
    }


def _idempotency_key() -> str:
    return str(uuid.uuid4())


# --- id validation -----------------------------------------------------------
#
# Every organization/project/environment id this plugin puts into a URL comes
# from the model. Each one is checked here, in one place, before any URL is
# built: an id containing `/`, `?`, `#`, `%`, `.` or whitespace could otherwise
# change the route (e.g. send `scribase_query`'s SQL to the write-mode
# `.../database/execute` route instead of the read-only `.../database/query`).
# `fullmatch` (not `match` with `$`) so a trailing newline is rejected too.

_ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}"
_ID_RE = re.compile(_ID_PATTERN)


def validate_ids(**ids: Optional[str]) -> Optional[Dict[str, Any]]:
    """Checks each named id against ``^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$``.

    Returns ``None`` when every id is valid, otherwise an error dict naming
    the first invalid field. Callers check that required ids are present
    first; every id that reaches here must be a non-empty valid id.
    """
    for field, value in ids.items():
        if not isinstance(value, str) or not _ID_RE.fullmatch(value):
            return {
                "error": (
                    f"{field} is not a valid id: it must be 1-63 characters, start with a "
                    "letter or digit, and contain only letters, digits, '-' or '_'."
                ),
            }
    return None


def _path_segment(value: Any) -> str:
    """Percent-encodes a server-supplied value (an operation id) before it is
    put into a URL path, so it can only ever be one path segment."""
    return urllib.parse.quote(str(value), safe="")


def _flag(value: Any) -> bool:
    """Reads a boolean tool argument the same way everywhere (the approval
    hook and the handlers): only JSON ``true`` or the string ``"true"``
    count as true. Anything else, including a missing value, is false."""
    if value is True:
        return True
    return isinstance(value, str) and value.strip().lower() == "true"


def _poll_operation(
    operation_id: str, organization_id: str, *, api_key: str, api_base: str
) -> Tuple[Optional[str], Dict[str, Any]]:
    """Polls `GET /v1/operations/{id}` until it leaves pending/running, bounded
    so an unattended run (cron, gateway) can never hang on one tool call
    (plugin-catalog rule 12). Returns ``(final_state, last_operation_body)``;
    ``final_state`` is ``None`` if every poll attempt was spent without the
    operation reaching a terminal state.
    """
    final_state: Optional[str] = None
    last_body: Dict[str, Any] = {}
    for _ in range(_POLL_ATTEMPTS):
        time.sleep(_POLL_INTERVAL)
        status, body = _request(
            "GET", f"{api_base}/v1/operations/{_path_segment(operation_id)}", api_key,
            extra_headers={"X-Scribase-Organization-ID": organization_id},
        )
        if status == 200:
            last_body = body
            final_state = body.get("state")
            if final_state in _TERMINAL_STATES:
                break
    return final_state, last_body


# --- credentials --------------------------------------------------------------
#
# A tool result goes to the model provider and stays in the session history, so
# no key or database URL may ever be in one. They are written to
# <hermes home>/plugin-data/scribase/credentials/<org>/<project>/<env>.json
# (file 0600, folders 0700) and the result carries only that path.

_CREDENTIAL_FIELDS = ("anon_key", "publishable_key", "service_role_key", "secret_key")


def _credentials_path(org: str, project: str, environment: str) -> Path:
    """Where one environment's credentials are kept. The ids have already
    passed `validate_ids`, so none can hold a path separator or a dot."""
    return plugin_data_dir(_PLUGIN_NAME) / "credentials" / org / project / f"{environment}.json"


def _prepare_credentials_dir(org: str, project: str, environment: str) -> Optional[Dict[str, Any]]:
    """Creates the private folder before anything billable is created, so a
    data folder that can't be written stops the call instead of leaving a new
    environment whose credentials could not be saved. Returns an error dict or
    ``None``."""
    try:
        folder = _credentials_path(org, project, environment).parent
        folder.mkdir(parents=True, exist_ok=True)
        for path in (folder, folder.parent, folder.parent.parent):
            path.chmod(0o700)
    except OSError as exc:
        return {
            "error": (
                "could not prepare the plugin's private credentials folder, so nothing was "
                f"created on Scribase: {exc.strerror or type(exc).__name__}"
            ),
        }
    return None


def _forget_credentials(org: str, project: str, environment: str) -> None:
    """Removes a deleted branch's saved credentials, if there are any."""
    try:
        _credentials_path(org, project, environment).unlink(missing_ok=True)
    except OSError:
        pass  # the branch is gone, so the file no longer opens anything


def _save_environment_access(
    organization_id: str, project_id: str, environment_id: str, *, api_key: str, api_base: str
) -> Dict[str, Any]:
    """Reads a ready environment's API keys and Postgres connection URI and
    saves them to a private file.

    Returns only ``status``, ``api_url``, ``credentials_file``, the names of
    the saved fields and a note, or a ``warning`` when something could not be
    read or saved. Neither the credentials nor the API's response bodies (which
    could hold them) are ever put in the result.
    """
    env_url = (
        f"{api_base}/v1/organizations/{organization_id}/projects/{project_id}"
        f"/environments/{environment_id}"
    )
    status, keys = _request("GET", f"{env_url}/api-keys", api_key)
    if status != 200 or not isinstance(keys, dict):
        return {
            "status": "ready",
            "warning": (
                "environment is ready, but its API keys could not be read, so no credentials "
                "were saved. The keys are on the environment's API keys page in the Scribase console."
            ),
            "http_status": status,
        }
    credentials = {field: keys[field] for field in _CREDENTIAL_FIELDS if keys.get(field)}

    status, conn = _request("GET", f"{env_url}/connection", api_key)
    if status == 200 and isinstance(conn, dict) and conn.get("connection_uri"):
        credentials["connection_uri"] = conn["connection_uri"]

    try:
        path = _credentials_path(organization_id, project_id, environment_id)
        atomic_json_write(
            path,
            {
                "organization_id": organization_id,
                "project_id": project_id,
                "environment_id": environment_id,
                "api_url": keys.get("api_url"),
                **credentials,
            },
            mode=0o600,
        )
    except OSError as exc:
        return {
            "status": "ready",
            "api_url": keys.get("api_url"),
            "warning": (
                "environment is ready, but its credentials could not be saved "
                f"({exc.strerror or type(exc).__name__}). The keys are on the environment's API keys "
                "page in the Scribase console."
            ),
        }

    result = {
        "status": "ready",
        "api_url": keys.get("api_url"),
        "credentials_file": str(path),
        "credentials_saved": sorted(credentials),
        "credentials_note": (
            "The API keys and database URL are in credentials_file, readable only by the user "
            "who runs Hermes. Tell the user where the file is. Do not print or read its contents "
            "into the conversation; have the app load the values from the file."
        ),
    }
    if "connection_uri" not in credentials:
        result["warning"] = "the database URL could not be read, so it is not in credentials_file."
    return result


def create_project(args: Dict[str, Any], *, api_key: str, api_base: str) -> Dict[str, Any]:
    """Create a Scribase project and its first environment, and save its credentials
    to a private file (the result says where, never what).

    Required args: ``organization_id``, ``project_id``. Optional:
    ``environment_id`` (default "production"), ``region`` (default
    "eu-frankfurt", hosted Scribase's region), ``postgres_major`` (default
    17, the only currently supported version).
    """
    org = str(args.get("organization_id") or "").strip()
    project = str(args.get("project_id") or "").strip()
    environment = str(args.get("environment_id") or "").strip() or _DEFAULT_ENVIRONMENT_ID
    region = str(args.get("region") or "").strip() or _DEFAULT_REGION
    try:
        postgres_major = int(args.get("postgres_major") or _DEFAULT_POSTGRES_MAJOR)
    except (TypeError, ValueError):
        return {"error": "postgres_major must be an integer (only 17 is currently supported)."}

    if not org:
        return {"error": "organization_id is required (the existing Scribase org this project belongs to)."}
    if not project:
        return {"error": "project_id is required."}
    id_error = validate_ids(organization_id=org, project_id=project, environment_id=environment)
    if id_error:
        return id_error
    folder_error = _prepare_credentials_dir(org, project, environment)
    if folder_error:
        return folder_error

    # 1. Create (or confirm) the project — idempotent PUT.
    status, body = _request(
        "PUT", f"{api_base}/v1/organizations/{org}/projects/{project}", api_key,
        body={"region": region, "postgres_major": postgres_major},
        extra_headers={"Idempotency-Key": _idempotency_key()},
    )
    if status == 0:
        return body
    if status not in (200, 201):
        return {"error": "failed to create project", "status": status, "detail": body}

    # 2. Create its first environment — async; returns an operation to poll.
    #    `ttl_hours` is omitted entirely rather than sent as a literal JSON
    #    `null` — a production environment has no TTL, and the control
    #    plane's request-schema validator rejects an explicit null for this
    #    optional field with `400 invalid_json` ("request JSON does not
    #    match the operation schema"), confirmed live against production
    #    while building the 2026-11-06 real-session demo (A/B: omitting the
    #    key succeeds — a real `409 conflict` on an already-provisioned
    #    environment, or a real `202` on a genuinely new one; sending
    #    `"ttl_hours": null` 400s every time).
    status, body = _request(
        "POST", f"{api_base}/v1/environments", api_key,
        body={
            "organization_id": org, "project_id": project, "environment_id": environment,
            "kind": "production", "data_mode": "schema_only",
            "region": region, "postgres_major": postgres_major,
        },
        extra_headers={"Idempotency-Key": _idempotency_key()},
    )
    if status == 0:
        return body
    if status != 202:
        return {"error": "failed to create environment", "status": status, "detail": body}
    operation_id = body.get("id") if isinstance(body, dict) else None
    if not operation_id:
        return {"error": "environment create accepted but no operation id was returned", "detail": body}

    # 3. Poll the operation until it leaves pending/running/waiting_retry, bounded so an
    #    unattended run (cron, gateway) can never hang on this tool call (rule 12).
    final_state, last_op_body = _poll_operation(operation_id, org, api_key=api_key, api_base=api_base)

    if final_state != "succeeded":
        still_going = final_state not in ("failed", "cancelled")
        return {
            "status": "provisioning" if still_going else "failed",
            "organization_id": org, "project_id": project, "environment_id": environment,
            "operation_id": operation_id,
            "message": (
                f"Environment is still provisioning (state={final_state!r}). Call this tool "
                f"again shortly, or poll GET /v1/operations/{operation_id} directly."
                if still_going else
                f"Environment provisioning failed (state={final_state!r})."
            ),
            "operation": last_op_body,
        }

    # 4. Save the new environment's API keys and connection string.
    access = _save_environment_access(org, project, environment, api_key=api_key, api_base=api_base)
    return {
        "organization_id": org,
        "project_id": project,
        "environment_id": environment,
        "region": region,
        **access,
    }


def lint_migration(args: Dict[str, Any], *, api_key: str, api_base: str) -> Dict[str, Any]:
    """Lint one migration's SQL against Scribase's real migration-safety rules.

    Calls ``POST .../migrations`` with a single ``migration`` entry and
    ``"apply": false`` (hardcoded here, never read from ``args``) — this is
    the control plane's own dry-run path: the migration is parsed into a
    schema model and run through the blocking rules (missing RLS, GRANT to
    PUBLIC, a permissive `USING (true)` policy, a write policy with no `WITH
    CHECK`, a `SECURITY DEFINER` function) and the one advisory rule (a
    foreign key with no supporting index), but nothing ever touches the
    tenant database — the control plane only opens a database session when
    ``apply`` is true and the lint is clean, which this call can never
    request.
    """
    org = str(args.get("organization_id") or "").strip()
    project = str(args.get("project_id") or "").strip()
    environment = str(args.get("environment_id") or "").strip()
    up = str(args.get("up") or "").strip()
    down = args.get("down")
    name = str(args.get("migration_name") or "").strip() or "hermes_lint_check"

    if not org:
        return {"error": "organization_id is required."}
    if not project:
        return {"error": "project_id is required."}
    if not environment:
        return {"error": "environment_id is required."}
    if not up:
        return {"error": "up is required (the migration's forward SQL to lint)."}
    id_error = validate_ids(organization_id=org, project_id=project, environment_id=environment)
    if id_error:
        return id_error

    migration: Dict[str, Any] = {
        "version": time.strftime("%Y%m%d%H%M%S", time.gmtime()),
        "name": name,
        "up": up,
    }
    if down:
        migration["down"] = str(down)

    status, body = _request(
        "POST",
        f"{api_base}/v1/organizations/{org}/projects/{project}/environments/{environment}/migrations",
        api_key,
        # "apply" is always False here — this tool only ever lints.
        body={"migration": migration, "apply": False},
    )
    if status == 0:
        return body
    if status != 200:
        return {"error": "migration lint request failed", "status": status, "detail": body}

    findings = body.get("lintFindings", []) if isinstance(body, dict) else []
    blocking = [f for f in findings if isinstance(f, dict) and f.get("severity") == "BLOCK"]
    warnings = [f for f in findings if isinstance(f, dict) and f.get("severity") == "WARN"]

    return {
        "status": "blocked" if blocking else ("warnings" if warnings else "clean"),
        "safe_to_apply": not blocking,
        "blocking_findings": blocking,
        "warning_findings": warnings,
        "plan": body.get("plan") if isinstance(body, dict) else None,
    }


def run_query(args: Dict[str, Any], *, api_key: str, api_base: str) -> Dict[str, Any]:
    """Run one read-only statement via ``POST .../database/query``.

    The control plane itself enforces read-only in two independent layers
    (a static keyword check, then a Postgres `READ ONLY` transaction with a
    bounded statement timeout), so this client adds no SQL-shape validation
    of its own — any write/DDL statement is rejected by the server, not
    silently reinterpreted here.
    """
    org = str(args.get("organization_id") or "").strip()
    project = str(args.get("project_id") or "").strip()
    environment = str(args.get("environment_id") or "").strip()
    query = str(args.get("query") or "").strip()

    if not org:
        return {"error": "organization_id is required."}
    if not project:
        return {"error": "project_id is required."}
    if not environment:
        return {"error": "environment_id is required."}
    if not query:
        return {"error": "query is required (a single read-only SQL statement)."}
    id_error = validate_ids(organization_id=org, project_id=project, environment_id=environment)
    if id_error:
        return id_error

    body: Dict[str, Any] = {"query": query}
    limit = args.get("limit")
    if limit is not None:
        try:
            body["limit"] = int(limit)
        except (TypeError, ValueError):
            return {"error": "limit must be an integer between 1 and 1000."}

    status, result = _request(
        "POST",
        f"{api_base}/v1/organizations/{org}/projects/{project}/environments/{environment}/database/query",
        api_key,
        body=body,
    )
    if status == 0:
        return result
    if status != 200:
        return {"error": "query failed", "status": status, "detail": result}
    return result


def branch_task(args: Dict[str, Any], *, api_key: str, api_base: str) -> Dict[str, Any]:
    """Dispatches one of three real, agent-native lifecycle actions on a
    throwaway, real copy-on-write Postgres branch:

    - ``"create"`` — cuts a new branch environment from a parent (default
      ``"production"``), with a bounded TTL that keeps it in Scribase's
      dedicated agent-branch slot pool, then saves its connection string
      and API keys to a private file, same shape as `create_project`.
    - ``"promote"`` — three-way merges the branch's schema back into its
      parent via ``POST .../branches/merge``. The server applies the merge
      only when it is conflict-free; this client always sends
      ``force: false``.
    - ``"discard"`` — deletes the branch outright via ``DELETE
      .../environments/{env}``, instead of waiting for its TTL, and only
      when the environment's ``kind`` is ``"preview"``.

    ``create``, ``discard`` and a non-dry-run ``promote`` reach this
    function only after the user approves them (``approval_request``).

    No action ever touches the parent environment except an applied
    promote, and even that is a schema-only three-way merge the control
    plane itself plans and can refuse on conflict.
    """
    action = str(args.get("action") or "").strip().lower()
    org = str(args.get("organization_id") or "").strip()
    project = str(args.get("project_id") or "").strip()

    if not org:
        return {"error": "organization_id is required."}
    if not project:
        return {"error": "project_id is required."}
    id_error = validate_ids(organization_id=org, project_id=project)
    if id_error:
        return id_error

    if action == "create":
        return _branch_create(args, org, project, api_key=api_key, api_base=api_base)
    if action == "promote":
        return _branch_promote(args, org, project, api_key=api_key, api_base=api_base)
    if action == "discard":
        return _branch_discard(args, org, project, api_key=api_key, api_base=api_base)
    return {"error": "action must be one of: create, promote, discard."}


def _branch_create(
    args: Dict[str, Any], org: str, project: str, *, api_key: str, api_base: str
) -> Dict[str, Any]:
    """``create``: cuts a new ``kind: "preview"`` environment forked from
    ``base_environment_id`` (default ``"production"``). The control plane
    captures the parent's schema as the branch's merge base automatically on
    creation — no separate `POST .../branches` call is needed (confirmed by
    reading `control-api/src/http/previews.rs::provision_environment()`,
    which calls `branch::record_fork_point` itself whenever a preview is cut
    from an explicit or implicit base). If that capture fails, the server
    reports it as a top-level `branch_lineage_error` on this same response;
    this client surfaces it as `branch_lineage_warning` rather than dropping
    it, since a branch with no recorded merge base cannot later be promoted.
    """
    base = str(args.get("base_environment_id") or "").strip() or _DEFAULT_ENVIRONMENT_ID
    branch_id = str(args.get("environment_id") or "").strip() or f"agent-{uuid.uuid4().hex[:8]}"
    data_mode = str(args.get("data_mode") or "").strip() or "snapshot"
    region = str(args.get("region") or "").strip() or _DEFAULT_REGION
    try:
        postgres_major = int(args.get("postgres_major") or _DEFAULT_POSTGRES_MAJOR)
    except (TypeError, ValueError):
        return {"error": "postgres_major must be an integer (only 17 is currently supported)."}
    try:
        ttl_hours = int(args.get("ttl_hours") or _DEFAULT_BRANCH_TTL_HOURS)
    except (TypeError, ValueError):
        return {"error": "ttl_hours must be an integer."}

    id_error = validate_ids(environment_id=branch_id, base_environment_id=base)
    if id_error:
        return id_error
    if branch_id == base:
        return {"error": "a branch cannot be its own base environment."}
    if data_mode not in _VALID_DATA_MODES:
        return {"error": f"data_mode must be one of: {', '.join(_VALID_DATA_MODES)}."}
    if not 1 <= ttl_hours <= _AGENT_BRANCH_MAX_TTL_HOURS:
        return {
            "error": (
                f"ttl_hours must be between 1 and {_AGENT_BRANCH_MAX_TTL_HOURS} — a branch "
                "this tool creates always stays in Scribase's agent-branch slot pool, never "
                "the human preview pool, and this is its allowed TTL range."
            )
        }
    folder_error = _prepare_credentials_dir(org, project, branch_id)
    if folder_error:
        return folder_error

    status, body = _request(
        "POST", f"{api_base}/v1/environments", api_key,
        body={
            "organization_id": org, "project_id": project, "environment_id": branch_id,
            "kind": "preview", "data_mode": data_mode, "region": region,
            "postgres_major": postgres_major, "ttl_hours": ttl_hours,
            "base_environment_id": base,
        },
        extra_headers={"Idempotency-Key": _idempotency_key()},
    )
    if status == 0:
        return body
    if status not in (200, 202):
        return {"error": "failed to create branch", "status": status, "detail": body}
    lineage_warning = body.get("branch_lineage_error") if isinstance(body, dict) else None
    operation_id = body.get("id") if isinstance(body, dict) else None
    if not operation_id:
        return {"error": "branch create accepted but no operation id was returned", "detail": body}

    final_state, last_op_body = _poll_operation(operation_id, org, api_key=api_key, api_base=api_base)
    if final_state != "succeeded":
        still_going = final_state not in ("failed", "cancelled")
        result = {
            "status": "provisioning" if still_going else "failed",
            "organization_id": org, "project_id": project,
            "environment_id": branch_id, "base_environment_id": base,
            "operation_id": operation_id,
            "message": (
                f"Branch is still provisioning (state={final_state!r}). Call this tool again "
                f"shortly with action='create' and the same environment_id, or poll "
                f"GET /v1/operations/{operation_id} directly."
                if still_going else
                f"Branch provisioning failed (state={final_state!r})."
            ),
            "operation": last_op_body,
        }
        if lineage_warning:
            result["branch_lineage_warning"] = lineage_warning
        return result

    access = _save_environment_access(org, project, branch_id, api_key=api_key, api_base=api_base)
    result = {
        "organization_id": org,
        "project_id": project,
        "environment_id": branch_id,
        "base_environment_id": base,
        "data_mode": data_mode,
        "ttl_hours": ttl_hours,
        "region": region,
        **access,
        "next_step": (
            "When the task is done, call this tool again with action='promote' to merge "
            "this branch's schema back into "
            f"{base!r}, or action='discard' to delete it immediately. Otherwise it "
            f"self-deletes in {ttl_hours}h."
        ),
    }
    if lineage_warning:
        result["branch_lineage_warning"] = lineage_warning
    return result


def _branch_promote(
    args: Dict[str, Any], org: str, project: str, *, api_key: str, api_base: str
) -> Dict[str, Any]:
    """``promote``: three-way merges ``environment_id`` (the branch, "head")
    into ``base_environment_id`` (default ``"production"``) via ``POST
    .../branches/merge``. Reads the real response fields the control plane
    renders (`merge_to_json` in `control-api/src/adapters/branch.rs`) —
    ``applied``/``clean``/``changes``/``conflicts``/``statements`` — rather
    than the simplified ``merged`` field the docs page's example shows,
    since the compiled server is what actually answers.

    ``force`` is always sent as ``false``: the model cannot ask for a merge
    that overrides conflicts. A conflicting merge comes back as
    ``blocked_by_conflicts`` for a person to resolve. A non-dry-run promote
    only runs after the user approves it (see ``approval_request``).
    """
    head = str(args.get("environment_id") or "").strip()
    base = str(args.get("base_environment_id") or "").strip() or _DEFAULT_ENVIRONMENT_ID
    dry_run = _flag(args.get("dry_run"))

    if not head:
        return {"error": "environment_id is required (the branch to promote)."}
    id_error = validate_ids(environment_id=head, base_environment_id=base)
    if id_error:
        return id_error
    if head == base:
        return {"error": "a branch cannot be promoted into itself."}

    status, body = _request(
        "POST",
        f"{api_base}/v1/organizations/{org}/projects/{project}/branches/merge",
        api_key,
        # "force" is always False here — never read from args.
        body={"base": base, "head": head, "force": False, "dry_run": dry_run},
    )
    if status == 0:
        return body
    if status != 200 or not isinstance(body, dict):
        # Real, common failures here: 409 branch_not_registered / merge_base_mismatch,
        # 403 mfa_required (a forced merge on an MFA-protected organization), 422
        # merge_rejected, 429 rate_limited. The server's detail explains which.
        return {"error": "promote (merge) failed", "status": status, "detail": body}

    applied = bool(body.get("applied"))
    clean = bool(body.get("clean"))
    conflicts = body.get("conflicts") or []
    changes = body.get("changes") or []
    if applied:
        branch_status = "merged"
    elif conflicts:
        branch_status = "blocked_by_conflicts"
    elif dry_run:
        branch_status = "dry_run_clean"
    else:
        branch_status = "no_changes"

    result = {
        "status": branch_status,
        "base_environment_id": base,
        "environment_id": head,
        "applied": applied,
        "dry_run": dry_run,
        "clean": clean,
        "changes": changes,
        "conflicts": conflicts,
        "statements": body.get("statements") or [],
        "fork_base_trusted": body.get("fork_base_trusted"),
        "fork_base_origin": body.get("fork_base_origin"),
    }
    if body.get("warnings"):
        result["warnings"] = body["warnings"]
    return result


def _branch_discard(
    args: Dict[str, Any], org: str, project: str, *, api_key: str, api_base: str
) -> Dict[str, Any]:
    """``discard``: deletes ``environment_id`` via ``DELETE
    .../environments/{env}`` instead of waiting for its TTL. Deletion is
    permanent ("Deletion is permanent.", per
    `docs.scribase.com/docs/api/environments`), so two guards come first:

    - the user approves the call (``approval_request`` asks Hermes for it
      in the ``pre_tool_call`` hook), and
    - this function reads the environment record (``GET
      .../environments/{env}``) and refuses unless its ``kind`` is
      ``"preview"``. A ``production`` or ``staging`` environment, or one
      whose record can't be read, is never deleted by this tool.
    """
    branch_id = str(args.get("environment_id") or "").strip()
    if not branch_id:
        return {"error": "environment_id is required (the branch to discard)."}
    id_error = validate_ids(environment_id=branch_id)
    if id_error:
        return id_error

    status, record = _request(
        "GET",
        f"{api_base}/v1/organizations/{org}/projects/{project}/environments/{branch_id}",
        api_key,
    )
    if status == 0:
        return record
    if status != 200 or not isinstance(record, dict):
        return {
            "error": "could not read the environment to confirm it is a preview branch; nothing was deleted",
            "status": status, "detail": record,
        }
    kind = record.get("kind")
    if kind != "preview":
        return {
            "error": (
                f"refusing to discard {branch_id!r}: its kind is {kind!r}, and this tool only "
                "deletes preview branches. Nothing was deleted."
            ),
            "environment_id": branch_id,
            "kind": kind,
        }

    status, body = _request(
        "DELETE",
        f"{api_base}/v1/organizations/{org}/projects/{project}/environments/{branch_id}",
        api_key,
        extra_headers={"Idempotency-Key": _idempotency_key()},
    )
    if status == 0:
        return body
    if status != 202:
        return {"error": "failed to discard branch", "status": status, "detail": body}
    operation_id = body.get("id") if isinstance(body, dict) else None
    if not operation_id:
        return {"error": "branch discard accepted but no operation id was returned", "detail": body}

    final_state, last_op_body = _poll_operation(operation_id, org, api_key=api_key, api_base=api_base)
    if final_state == "succeeded":
        _forget_credentials(org, project, branch_id)
        return {"status": "discarded", "organization_id": org, "project_id": project, "environment_id": branch_id}
    still_going = final_state not in ("failed", "cancelled")
    return {
        "status": "discarding" if still_going else "failed",
        "organization_id": org,
        "project_id": project,
        "environment_id": branch_id,
        "operation_id": operation_id,
        "message": (
            f"Branch is still being discarded (state={final_state!r}). It will finish shortly."
            if still_going else
            f"Branch discard failed (state={final_state!r})."
        ),
        "operation": last_op_body,
    }


# --- memory_task -----------------------------------------------------------
#
# Backs a Hermes agent's persistent memory with one dedicated table per
# project, `public.hermes_agent_memories`, created on first use and reused
# after that (the setup only sends what is still missing). `scope` lets more than one agent/user share a project
# without reading each other's memories (e.g. one scope per end user or per
# conversation); it defaults to `"default"` for a single-agent setup.

_MEMORY_TABLE = "public.hermes_agent_memories"
_MEMORY_SCOPE_MAX_LEN = 128
_MEMORY_CONTENT_MAX_LEN = 8192
_VALID_MEMORY_ACTIONS = ("store", "recall", "search", "forget")
# A Postgres UUID's canonical textual form — validated before any `forget`
# call builds a `WHERE id = <memory_id>::uuid` clause from it.
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _sql_literal(value: str) -> str:
    """Encodes ``value`` as a Postgres text expression via a hex-encoded
    ``decode(..., 'hex')``, instead of a classically single-quoted-and-
    escaped string literal.

    This plugin used to double every embedded single quote (the textbook
    Postgres string-literal escape) and rely on the server always running
    these statements with `standard_conforming_strings = on` so a trailing
    backslash could never swallow the closing quote. That assumption does
    hold (`control-api/src/adapters/psql.rs` forces it on for every session
    before any statement runs) — but live re-verification against a real
    temporary Scribase project (2026-11-06) found a *different*, real,
    reproducible bug the quote-doubling approach was not defending against
    at all: the control plane's own client-syntax guard
    (`client_command_forbidden`, "it has a backslash outside an E'...'
    string or a dollar-quoted body") rejects the entire statement outright
    whenever the built literal contains a literal backslash character —
    which it will for *any* ordinary, non-adversarial content: `content`
    with a literal backslash (a Windows path, a regex), or any `metadata`
    value with a non-ASCII character (Python's json.dumps default
    ensure_ascii escapes those as a backslash-u-XXXX sequence) or an
    embedded double quote (escaped as a backslash-double-quote pair).
    Confirmed live: a `store` call with a metadata value containing
    non-English text (accented Latin, Turkish, Japanese) 400'd every
    time under the old quote-doubling helper — a real reliability gap
    for ordinary non-English content, not just an adversarial one.

    A hex-encoded `decode()` call sidesteps the whole class of problem: the
    literal it builds can only ever contain the ASCII digits/letters
    `0-9a-f` inside a plain single-quoted string with no embedded quote,
    backslash, or comment sequence possible, so it can never trip the
    backslash guard and never depends on `standard_conforming_strings`
    either way. NUL bytes are stripped first (Postgres `text` can never
    store one).
    """
    cleaned = value.replace("\x00", "")
    hex_value = cleaned.encode("utf-8").hex()
    return f"convert_from(decode('{hex_value}', 'hex'), 'UTF8')"


_MEMORY_STATE_QUERY = (
    f"select to_regclass('{_MEMORY_TABLE}') is not null as has_table, "
    "coalesce((select relrowsecurity from pg_class "
    f"where oid = to_regclass('{_MEMORY_TABLE}')), false) as has_rls, "
    "exists (select 1 from pg_policies where schemaname = 'public' "
    "and tablename = 'hermes_agent_memories' "
    "and policyname = 'hermes_agent_memories_service_role') as has_policy, "
    "exists (select 1 from pg_policies where schemaname = 'public' "
    "and tablename = 'hermes_agent_memories' "
    "and policyname = 'hermes_agent_memories_service_all' "
    "and 'public' = any (roles)) as has_open_policy;"
)


def _memory_setup_sql(state: Dict[str, Any]) -> str:
    """The statements a project in ``state`` still needs, or ``""``.

    Three rules of the control plane's execute route shape this:

    - its migration lint refuses a script that creates a ``public`` table
      without a policy it can see, and it doesn't look inside a ``do`` block,
      so ``create policy`` has to be a statement of its own;
    - the same lint refuses ``using (true)``, whatever role the policy is for,
      so the predicate names the role again;
    - a ``DROP`` is answered with ``confirmation_required`` and nothing in the
      script runs. The role-less 1.3.0 policy is therefore narrowed to
      ``service_role`` with ``alter policy`` instead of being dropped.

    ``create policy`` has no ``if not exists``, hence the state check first.
    """
    statements = []
    if not state.get("has_table"):
        statements += [
            f"create table if not exists {_MEMORY_TABLE} ("
            "id uuid primary key default gen_random_uuid(), "
            "scope text not null default 'default', "
            "content text not null, "
            "metadata jsonb not null default '{}'::jsonb, "
            "created_at timestamptz not null default now()"
            ")",
            f"create index if not exists hermes_agent_memories_scope_idx "
            f"on {_MEMORY_TABLE} (scope, created_at desc)",
        ]
    if not state.get("has_rls"):
        statements.append(f"alter table {_MEMORY_TABLE} enable row level security")
    if state.get("has_open_policy"):
        statements.append(
            f"alter policy hermes_agent_memories_service_all on {_MEMORY_TABLE} to service_role"
        )
    if not state.get("has_policy"):
        statements.append(
            f"create policy hermes_agent_memories_service_role on {_MEMORY_TABLE} "
            "for all to service_role "
            "using (current_user = 'service_role') with check (current_user = 'service_role')"
        )
    return "".join(f"{statement}; " for statement in statements).strip()


def _ensure_memory_table(organization_id: str, project_id: str, environment_id: str, *, api_key: str, api_base: str):
    """Creates the memory table, its scope index and its policy where they are
    missing; returns an error dict, or ``None`` when the table is ready.

    The only policy is scoped ``to service_role``. With RLS on and no policy
    for them, ``anon``/``authenticated`` callers — anyone holding the
    project's publishable/anon key — can read or write nothing. Version 1.3.0
    created ``hermes_agent_memories_service_all`` for every role, anon
    included; a project that still has it gets it narrowed here.

    Reads the current state first, so a project that is already set up gets
    one read and no DDL.
    """
    base = (
        f"{api_base}/v1/organizations/{organization_id}/projects/{project_id}"
        f"/environments/{environment_id}/database"
    )
    failure = None
    # Twice: when another call sets the table up at the same moment, this
    # one's DDL fails, and the second look finds nothing left to do.
    for _ in range(2):
        status, body = _request("POST", f"{base}/query", api_key,
                                body={"query": _MEMORY_STATE_QUERY, "limit": 1})
        if status == 0:
            return body
        rows = body.get("rows") if status == 200 and isinstance(body, dict) else None
        if not rows:
            return {"error": "failed to check the memory table", "status": status, "detail": body}
        ddl = _memory_setup_sql(rows[0])
        if not ddl:
            return None
        status, body = _request("POST", f"{base}/execute", api_key, body={"query": ddl})
        if status == 0:
            return body
        if status == 200 and isinstance(body, dict) and body.get("status") == "committed":
            return None
        failure = {"error": "failed to prepare the memory table", "status": status, "detail": body}
    return failure


def _memory_table_missing(status: int, body: Any) -> bool:
    """Whether a call failed only because nothing was ever stored in this
    project, so the memory table doesn't exist (SQLSTATE 42P01)."""
    return (
        status == 400 and isinstance(body, dict)
        and (body.get("code") in ("relation_does_not_exist", "undefined_table")
             or "(SQLSTATE 42P01)" in str(body.get("detail") or ""))
    )


def memory_task(args: Dict[str, Any], *, api_key: str, api_base: str) -> Dict[str, Any]:
    """Dispatches one of four real, persistent-memory actions, all backed by
    a real table (`hermes_agent_memories`) in the project's own Postgres
    database — not anything held in the agent's own context window:

    - ``"store"`` — inserts one memory (`content`, optional `metadata`
      object, optional `scope`) via the write-mode `database/execute` route
      and returns its id.
    - ``"recall"`` — lists the most recent memories in a scope (optional
      `limit`, default 20, max 200) via the read-only `database/query`
      route, newest first.
    - ``"search"`` — same as `recall`, filtered to memories whose content
      contains `query` (case-insensitive substring match, `ILIKE`).
    - ``"forget"`` — deletes one memory by `memory_id` (a UUID returned by
      a prior `store`) via `database/execute`. Deleting by id only — there
      is no "forget everything in this scope" action, so a single bad call
      can never wipe a whole scope's memory.
    """
    action = str(args.get("action") or "").strip().lower()
    org = str(args.get("organization_id") or "").strip()
    project = str(args.get("project_id") or "").strip()
    environment = str(args.get("environment_id") or "").strip() or _DEFAULT_ENVIRONMENT_ID

    if action not in _VALID_MEMORY_ACTIONS:
        return {"error": f"action must be one of: {', '.join(_VALID_MEMORY_ACTIONS)}."}
    if not org:
        return {"error": "organization_id is required."}
    if not project:
        return {"error": "project_id is required."}
    id_error = validate_ids(organization_id=org, project_id=project, environment_id=environment)
    if id_error:
        return id_error

    scope = str(args.get("scope") or "default").strip() or "default"
    if len(scope) > _MEMORY_SCOPE_MAX_LEN:
        return {"error": f"scope must be at most {_MEMORY_SCOPE_MAX_LEN} characters."}

    if action == "store":
        content = str(args.get("content") or "").strip()
        if not content:
            return {"error": "content is required for action='store'."}
        if len(content) > _MEMORY_CONTENT_MAX_LEN:
            return {"error": f"content must be at most {_MEMORY_CONTENT_MAX_LEN} characters."}
        metadata = args.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            return {"error": "metadata must be a JSON object if provided."}
        prep_error = _ensure_memory_table(org, project, environment, api_key=api_key, api_base=api_base)
        if prep_error is not None:
            return prep_error
        metadata_json = json.dumps(metadata or {})
        query = (
            f"insert into {_MEMORY_TABLE} (scope, content, metadata) values ("
            f"{_sql_literal(scope)}, {_sql_literal(content)}, "
            f"{_sql_literal(metadata_json)}::jsonb"
            ") returning id, created_at;"
        )
        status, body = _request(
            "POST",
            f"{api_base}/v1/organizations/{org}/projects/{project}/environments/{environment}/database/execute",
            api_key,
            body={"query": query},
        )
        if status == 0:
            return body
        if status != 200 or not isinstance(body, dict):
            return {"error": "failed to store memory", "status": status, "detail": body}
        statements = body.get("statements") or []
        rows = statements[0].get("rows") if statements and isinstance(statements[0], dict) else None
        if not rows:
            return {"error": "failed to store memory", "status": status, "detail": body}
        row = rows[0]
        return {
            "status": "stored",
            "scope": scope,
            "memory_id": row.get("id"),
            "created_at": row.get("created_at"),
        }

    if action == "forget":
        memory_id = str(args.get("memory_id") or "").strip()
        if not memory_id:
            return {"error": "memory_id is required for action='forget' (the id a prior store returned)."}
        if not _UUID_RE.match(memory_id):
            return {"error": "memory_id must be a UUID, as returned by a prior action='store' call."}
        # The cast is required: `id` is a uuid column and `_sql_literal()` builds
        # a text expression, and Postgres has no `uuid = text` operator (42883).
        query = (
            f"delete from {_MEMORY_TABLE} where id = {_sql_literal(memory_id)}::uuid "
            f"and scope = {_sql_literal(scope)} returning id;"
        )
        status, body = _request(
            "POST",
            f"{api_base}/v1/organizations/{org}/projects/{project}/environments/{environment}/database/execute",
            api_key,
            body={"query": query},
        )
        if status == 0:
            return body
        if _memory_table_missing(status, body):
            return {"status": "not_found", "scope": scope, "memory_id": memory_id}
        if status != 200 or not isinstance(body, dict):
            return {"error": "failed to forget memory", "status": status, "detail": body}
        statements = body.get("statements") or []
        affected = statements[0].get("affected_rows") if statements and isinstance(statements[0], dict) else None
        rows = statements[0].get("rows") if statements and isinstance(statements[0], dict) else None
        found = bool(rows) or (isinstance(affected, int) and affected > 0)
        return {
            "status": "forgotten" if found else "not_found",
            "scope": scope,
            "memory_id": memory_id,
        }

    # action in ("recall", "search")
    try:
        limit = int(args.get("limit") or 20)
    except (TypeError, ValueError):
        return {"error": "limit must be an integer between 1 and 200."}
    limit = max(1, min(limit, 200))

    where = f"scope = {_sql_literal(scope)}"
    if action == "search":
        search_text = str(args.get("query") or "").strip()
        if not search_text:
            return {"error": "query is required for action='search' (substring to match, case-insensitive)."}
        where += f" and content ilike {_sql_literal('%' + search_text + '%')}"

    query = (
        f"select id, content, metadata, created_at from {_MEMORY_TABLE} "
        f"where {where} order by created_at desc limit {limit};"
    )
    status, body = _request(
        "POST",
        f"{api_base}/v1/organizations/{org}/projects/{project}/environments/{environment}/database/query",
        api_key,
        body={"query": query, "limit": limit},
    )
    if status == 0:
        return body
    if _memory_table_missing(status, body):
        # No memory has ever been stored in this project yet — the table
        # from `_ensure_memory_table` doesn't exist. Not an error: there is
        # nothing to recall.
        return {"status": "ok", "scope": scope, "memories": [], "note": "no memories stored yet"}
    if status != 200 or not isinstance(body, dict):
        return {"error": f"failed to {action} memories", "status": status, "detail": body}
    return {
        "status": "ok",
        "scope": scope,
        "memories": body.get("rows") or [],
        "row_count": body.get("row_count"),
        "truncated": body.get("truncated"),
    }


# --- approval ---------------------------------------------------------------
#
# Used by the plugin's `pre_tool_call` hook (see `__init__.py`). Returns the
# approval prompt for each call that creates billable resources or changes or
# deletes an existing environment, so Hermes asks the user before the handler
# runs. Hermes fails closed: a denied, timed-out or failed approval blocks the
# call, and an unattended run (cron, gateway) with nobody to ask is blocked.
# The arguments are read with the same rules the handlers use (`_flag` for
# booleans, `.strip().lower()` for `action`), so what the user approves is
# what runs.


def _describe_target(args: Dict[str, Any], env_key: str = "environment_id", default_env: str = "") -> str:
    org = str(args.get("organization_id") or "").strip() or "?"
    project = str(args.get("project_id") or "").strip() or "?"
    env = str(args.get(env_key) or "").strip() or default_env
    target = f"{org}/{project}"
    return f"{target}/{env}" if env else target


def approval_request(tool_name: str, args: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """Returns ``(message, rule_key)`` when ``tool_name`` called with ``args``
    needs the user's approval, else ``None``.

    Needs approval:

    - ``scribase_create_project`` (always: creates billable resources and
      saves the new environment's keys on this computer),
    - ``scribase_branch_task`` with ``action="create"`` (a billable
      environment), ``action="discard"`` (permanent delete) or a
      ``action="promote"`` that is not a dry run (changes the parent's
      schema).

    An unknown or missing ``action`` on ``scribase_branch_task`` also asks,
    so a malformed call never slips past (the handler rejects it anyway).
    Read-only tools, lint, dry-run promotes and memory calls never ask.
    """
    if not isinstance(args, dict):
        args = {}

    if tool_name == "scribase_create_project":
        target = _describe_target(args, default_env=_DEFAULT_ENVIRONMENT_ID)
        return (
            f"Create a new Scribase project and environment at {target}? This provisions "
            "billable resources in your Scribase organization. The new environment's "
            "connection string and API keys are saved to a private file in the plugin's "
            "data folder and are not shown in this conversation.",
            "scribase_create_project",
        )

    if tool_name != "scribase_branch_task":
        return None

    action = str(args.get("action") or "").strip().lower()
    base = str(args.get("base_environment_id") or "").strip() or _DEFAULT_ENVIRONMENT_ID

    if action == "create":
        target = _describe_target(args, default_env="(auto-named branch)")
        return (
            f"Create a Scribase branch {target} from {base!r}? This provisions a billable "
            "environment (it self-deletes after its TTL). Its connection string and API keys "
            "are saved to a private file in the plugin's data folder and are not shown in "
            "this conversation.",
            "scribase_branch_task:create",
        )
    if action == "discard":
        target = _describe_target(args)
        return (
            f"Permanently delete the Scribase branch {target} and its data? The tool only "
            "deletes preview branches and refuses anything else.",
            "scribase_branch_task:discard",
        )
    if action == "promote":
        if _flag(args.get("dry_run")):
            return None
        target = _describe_target(args)
        return (
            f"Merge the schema of Scribase branch {target} into {base!r}? This changes the "
            f"schema of {base!r}. Conflicts are never overridden: a conflicting merge is "
            "refused and nothing is applied.",
            "scribase_branch_task:promote",
        )
    return (
        f"Run scribase_branch_task with action={action!r}?",
        "scribase_branch_task",
    )
