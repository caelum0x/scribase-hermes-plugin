# Scribase plugin for Hermes Agent

**Gives a [Hermes Agent](https://github.com/NousResearch/hermes-agent) a real hosted Postgres backend — provision a project, lint a migration before it runs, query the data, and spin up a disposable copy-on-write branch for one task — all against the live [Scribase](https://scribase.com) API, no human leaving the chat.**

Scribase is Postgres-as-a-service with a Supabase-API-compatible REST/Auth/
Storage/Realtime/Functions surface. This plugin is a thin, zero-dependency
client (the Python standard library plus Hermes's own helpers) that calls only
`api.scribase.com`.

▶️ **Demo video:** a 29s code-rendered terminal recreation of real captured
output (validator run, real lint-engine findings, two live production
`curl` calls) — see [`HACKATHON-SUBMISSION-2026-11-05.md`](./HACKATHON-SUBMISSION-2026-11-05.md)
in this repo for the full, honest breakdown of what's real-captured vs. what
a login-gated full agent loop couldn't show, and where the posted video will
be linked from once it's live on X.

## What it does

Registers five tools and one `pre_tool_call` hook (it asks you before the
billable and destructive calls listed under "Approval" below), no
middleware, no CLI/slash commands:

### `scribase_create_project`

1. Creates (or confirms) a project inside an existing Scribase organization.
2. Creates the project's first environment (`production` by default).
3. Polls until the environment finishes provisioning (bounded: it returns a
   `"status": "provisioning"` result with the operation id instead of
   hanging forever if it isn't ready yet — see "Disclosure" below).
4. Saves the new environment's Postgres connection URI and its API keys
   (`anon_key`, `service_role_key`, `publishable_key`, `secret_key`) to a
   private file, and returns only the file's path and the `api_url`. See
   "Where credentials go" below.

**Example call:**
```json
{"organization_id": "acme", "project_id": "store"}
```
**Example response:**
```json
{
  "organization_id": "acme", "project_id": "store", "environment_id": "production",
  "region": "eu-frankfurt", "status": "ready",
  "api_url": "https://store.api.scribase.com",
  "credentials_file": "/home/you/.hermes/plugin-data/scribase/credentials/acme/store/production.json",
  "credentials_saved": ["anon_key", "connection_uri", "publishable_key", "secret_key", "service_role_key"],
  "credentials_note": "The API keys and database URL are in credentials_file, ..."
}
```

#### Where credentials go

A tool result is sent to your model provider and stays in the chat history,
so this plugin never puts an API key or a database URL in one. For each
environment it creates, they are written to

```
<hermes home>/plugin-data/scribase/credentials/<organization>/<project>/<environment>.json
```

with file mode `0600` in folders with mode `0700` (on Windows, the folder's
own permissions apply). Open the file yourself, or point your app at it. If
the folder can't be written, the call stops before anything is created on
Scribase. If the credentials can't be read or saved afterwards, the result
says so; the keys are also on the environment's **API keys** page in the
Scribase console. A `discard` that finishes removes the branch's file; a
branch that expires by TTL leaves its file behind, holding credentials for a
database that no longer exists. Deleting any of these files is safe.

### `scribase_lint_migration`

Submits a migration's `up` SQL to Scribase's real migration-safety linter —
the same engine the control plane's migration runner enforces, not a
generic prompt pattern-matching on text. It parses the SQL into a schema
model and checks it against real rules: a table created without row level
security, a `GRANT` to `PUBLIC`, a policy using `USING (true)`, a write
policy with no `WITH CHECK`, and a `SECURITY DEFINER` function are all
**block** findings; a foreign key with no supporting index is a **warn**
finding. The request always sends `"apply": false` — hardcoded in this
plugin, not read from the model's arguments — so this tool can never run
the migration, only check it.

**Example call:**
```json
{
  "organization_id": "acme", "project_id": "store", "environment_id": "production",
  "up": "create table public.payments (id uuid primary key, amount numeric not null);"
}
```
**Example response:**
```json
{
  "status": "blocked", "safe_to_apply": false,
  "blocking_findings": [
    {"rule": "missing_rls", "severity": "BLOCK", "subject": "public.payments",
     "line": 1, "message": "table has no row level security policy"}
  ],
  "warning_findings": [], "plan": {"steps": ["create table public.payments (...);"]}
}
```

### `scribase_query`

Runs a single read-only statement (`SELECT`/`WITH`/`TABLE`/`VALUES`/`SHOW`/
`EXPLAIN`) against a project's database and returns the rows (capped at
1000, default 100, with the true `row_count` reported so truncation is
visible). The control plane enforces read-only in two independent layers —
a static keyword check, then a Postgres `READ ONLY` transaction with a
bounded statement timeout — so a write or DDL statement, or a
data-modifying CTE, is rejected by the server itself, not by a check this
plugin invented.

**Example call:**
```json
{
  "organization_id": "acme", "project_id": "store", "environment_id": "production",
  "query": "select count(*) from public.payments", "limit": 10
}
```
**Example response:**
```json
{
  "kind": "rows", "row_count": 1, "returned": 1, "applied_limit": 10,
  "truncated": false, "rows": [{"count": 1842}]
}
```

### `scribase_branch_task`

Gives an agent a real, throwaway, **copy-on-write** Postgres branch for one
task — the kind of workflow a prompt or skill genuinely cannot do on its
own, because it needs real infrastructure (an actual forked database, a
real merge-base diff, a real teardown), not just careful instructions.
One tool, three actions:

- **`create`** — forks a new environment from an existing one (default
  `production`) in seconds. Use it before a risky migration, an
  exploratory query session, or anything you don't want touching the real
  database. The branch always carries a bounded TTL (1-24h, default 4h) so
  it self-deletes even if nothing ever calls `discard`, and lands in
  Scribase's own agent-branch slot pool instead of competing with a human's
  preview environments.
- **`promote`** — three-way merges the branch's schema changes back into
  its parent. The control plane itself refuses the merge if there are
  unresolved conflicts, and this tool never forces one: `force` is always
  sent as `false` and is not a tool argument. A conflicting merge comes back
  as `"status": "blocked_by_conflicts"` for a person to resolve. Pass
  `dry_run: true` to see the plan without applying anything.
- **`discard`** — deletes the branch immediately instead of waiting for
  its TTL. Permanent, matching the real endpoint's own contract. Before
  deleting, the tool reads the environment record and refuses unless its
  `kind` is `preview`, so it can never delete a `production` or `staging`
  environment (or one whose record it can't read).

**Example call (create):**
```json
{
  "action": "create", "organization_id": "acme", "project_id": "store",
  "base_environment_id": "production", "ttl_hours": 2
}
```
**Example response:**
```json
{
  "organization_id": "acme", "project_id": "store", "environment_id": "agent-7f3a9c21",
  "base_environment_id": "production", "data_mode": "snapshot", "ttl_hours": 2,
  "region": "eu-frankfurt", "status": "ready", "api_url": "...",
  "credentials_file": "/home/you/.hermes/plugin-data/scribase/credentials/acme/store/agent-7f3a9c21.json",
  "credentials_saved": ["anon_key", "connection_uri", "publishable_key", "secret_key", "service_role_key"],
  "credentials_note": "The API keys and database URL are in credentials_file, ...",
  "next_step": "When the task is done, call this tool again with action='promote' to merge this branch's schema back into 'production', or action='discard' to delete it immediately. Otherwise it self-deletes in 2h."
}
```
**Example call (promote, after the branch's migration ran clean):**
```json
{"action": "promote", "organization_id": "acme", "project_id": "store", "environment_id": "agent-7f3a9c21"}
```
**Example response:**
```json
{
  "status": "merged", "base_environment_id": "production", "environment_id": "agent-7f3a9c21",
  "applied": true, "dry_run": false, "clean": true,
  "changes": [{"object": "public.payments", "action": "added", "statement": "create table public.payments (...);"}],
  "conflicts": [], "statements": ["create table public.payments (...);"],
  "fork_base_trusted": true, "fork_base_origin": "fork"
}
```

### `scribase_memory_task`

Real, persistent memory for the agent — backed by a Postgres table in the
user's own Scribase project, not the model's own context window. One tool,
four actions: `store`, `recall`, `search`, `forget`. The backing table
(`public.hermes_agent_memories`, row-level security enabled) is created
automatically the first time `store` is called in a project; nothing needs
to be set up by hand first. Its only policy is scoped `to service_role`, so
a client holding the project's anon/publishable key can neither read nor
write it. (1.3.0 created a policy with no role, which applied to every role;
since 1.5.1 the next `store` in a project that has it narrows it to
`service_role`.) An optional `scope` namespaces memories (one
scope per end user or per conversation) so more than one can share a
project without reading each other's.

`store`/`forget` are the only two actions that write, and both go through
`POST .../database/execute` — the real write-mode SQL route the Scribase
Studio SQL editor itself uses in "write mode" (confirmed against the
compiled control plane's source, `adapters/sql_execute.rs`), not the
read-only `database/query` route `scribase_query` and `recall`/`search`
use. Every value this tool interpolates into SQL — `content`, `metadata`,
`scope`, `memory_id` — is encoded as a hex-decoded expression
(`convert_from(decode('<hex>','hex'),'UTF8')`) before it is ever placed in
a statement, not a quoted-and-escaped literal: a hex literal can only ever
contain `0-9a-f`, so it can never contain a quote, backslash, or comment
sequence, which is both injection-safe and avoids a real bug the original
doubled-single-quote escape had (it tripped the control plane's own
backslash guard on ordinary non-adversarial content, like metadata with a
non-ASCII character). Independently re-verified 2026-11-06 with a live
adversarial payload battery against a real temporary Scribase project —
no injection found; the model never gets to pass raw SQL through this tool
(that is what `scribase_query` is for, and it is read-only).

**Example call (store):**
```json
{
  "action": "store", "organization_id": "acme", "project_id": "store",
  "scope": "user-42", "content": "prefers dark mode and terse replies",
  "metadata": {"kind": "preference"}
}
```
**Example response:**
```json
{"status": "stored", "scope": "user-42", "memory_id": "4a2c5a00-5f0a-43d9-9337-edd894ca4293", "created_at": "2026-11-06T15:08:53.273144+00:00"}
```
**Example call (search):**
```json
{"action": "search", "organization_id": "acme", "project_id": "store", "scope": "user-42", "query": "dark mode"}
```
**Example response:**
```json
{"status": "ok", "scope": "user-42", "memories": [{"id": "4a2c5a00-...", "content": "prefers dark mode and terse replies", "metadata": {"kind": "preference"}, "created_at": "2026-11-06T15:08:53.273144+00:00"}], "row_count": 1, "truncated": false}
```

Verified live end to end against a real, temporary, no-login Scribase
project on production `api.scribase.com` on 2026-11-06 — store (x2),
recall, search, scope isolation (a second, never-used scope correctly
returns zero rows), and forget (deletes exactly the one memory, leaves the
other) — see `HACKATHON-SUBMISSION-2026-11-05.md`'s 2026-11-06 section for
the full real request/response transcript.

## Setup

1. Have a Scribase account and organization (`scribase.com`).
2. Create an organization API key: console → **Organization → API tokens**,
   or `POST /v1/organizations/{org}/api-keys` against the [Scribase Control
   API](https://docs.scribase.com/docs/api).
3. Install the plugin and set `SCRIBASE_API_KEY` when Hermes prompts for it
   (or add it to your Hermes profile's `.env`).

```bash
hermes plugins install scribase
```

### Optional: Enterprise dedicated deployment

Scribase's paid Enterprise plan can provision a dedicated deployment on
your own cloud (talk to sales: `scribase.com/contact?topic=enterprise`). If
your organization is on that plan, set the plugin's `api_base_url` config
key to your dedicated gateway's base URL (e.g.
`https://api.your-domain.com`) instead of the shared `api.scribase.com`.
This is a plain URL, not a secret. It must start with `https://`; plain
`http://` is accepted only for `localhost` or a loopback address, so your API
key is never sent unencrypted.

## Disclosure (Hermes plugin-catalog rule 13)

- **Hermes surfaces used:** `ctx.register_tool` and one `pre_tool_call`
  hook. The hook only returns an `approve` directive for the calls listed
  under "Approval" below, which sends them to Hermes's own approval gate;
  it never auto-approves, never blocks or rewrites another tool, and returns
  nothing for every other call. No middleware, no CLI/slash commands, no
  runtime overrides of Hermes internals.
- **Approval:** Hermes asks you before each of these runs:
  `scribase_create_project`; `scribase_branch_task` with `action="create"`,
  `action="discard"`, or `action="promote"` unless `dry_run` is `true`.
  A denied or timed-out approval blocks the call, and an unattended run
  (cron, messaging gateway) with nobody to ask is blocked too.
- **Input validation:** every `organization_id`, `project_id`,
  `environment_id` and `base_environment_id` must match
  `^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$` before any URL is built from it, so
  an id can never change which API route a call reaches.
- **Network calls:** only to the Scribase management API
  (`https://api.scribase.com` by default, or the operator's own
  `api_base_url` for an Enterprise dedicated deployment), over `https://`
  unless `api_base_url` points at this computer. The plugin never follows a
  redirect, so your API key can't be carried to another host. No other host
  is contacted and no telemetry is sent anywhere.
- **Credentials:** it reads `SCRIBASE_API_KEY` exclusively through Hermes's
  secret scope (`agent.secret_scope.get_secret`), never from `os.environ`
  directly, a `.env` file, or any other local store, and never writes that key
  anywhere. **Stored credentials:** the API keys and database URL of each
  environment it creates are saved to a private file in the plugin's data
  folder (see "Where credentials go" above) and are never returned into the
  conversation.
- **Side effects:**
  - `scribase_create_project` creates real, billable resources in the
    user's Scribase organization (a project and a Postgres environment),
    after the user approves it, and writes that environment's credentials
    file. It does not delete, suspend, or modify anything that already
    exists on Scribase.
  - `scribase_lint_migration` has no side effects: `apply` is always sent
    as `false`, so the control plane only ever parses and lints the
    submitted SQL — it never opens a session against the tenant database.
  - `scribase_query` only ever runs inside a Postgres `READ ONLY`
    transaction the server opens; the server also statically rejects any
    write/DDL keyword before the statement is sent. Neither layer is
    something this plugin implements — both are enforced by the control
    plane itself.
  - `scribase_branch_task` with `action="create"` creates another real,
    billable environment (a copy-on-write branch), same disclosure as
    `scribase_create_project`, including the credentials file it writes.
    `action="promote"` is the only action in this plugin that can change an
    *existing* environment (the parent): after the user approves it, it
    applies a real schema merge, but only when the control plane's own three-way merge plan is
    conflict-free; it never forces a merge. `action="discard"` permanently
    deletes the branch and its data, after the user approves it, and only
    if the environment's `kind` is `preview`; it also removes that branch's
    local credentials file.
  - `scribase_memory_task` with `action="store"` creates a new table
    (`hermes_agent_memories`) in the project the first time it is called
    there (RLS on, one policy scoped `to service_role`; it also narrows the
    role-less policy 1.3.0 created to `service_role`, if present), and inserts one row per
    call thereafter. `action="forget"`
    deletes exactly one row by id. `action="recall"`/`action="search"` only
    read. No action in this tool can touch any table other than
    `hermes_agent_memories`, and `forget` can only ever delete the single
    row whose id is passed in — there is no action that deletes an entire
    scope or table.
- **Long-running behavior:** `scribase_create_project` and
  `scribase_branch_task` (`create`/`discard`) block for up to roughly 24-30
  seconds while polling the underlying operation. If it is not done by
  then, they return a `"status": "provisioning"`/`"discarding"` result
  with the operation id instead of blocking indefinitely, so neither can
  hang an unattended run (cron, messaging gateway).
- **No UI:** this is a pure tool-call plugin. No screens, no Desktop
  surface.
- **No self-updating code:** the plugin does not fetch or replace its own
  files. Updates reach users only through a new pinned commit in the
  Hermes plugin catalog.

## Dependencies

No third-party packages: the Python standard library, plus Hermes's documented
plugin helpers (`agent.secret_scope`, `plugins.plugin_storage`,
`utils.atomic_json_write`). Needs Hermes 0.22.0 or newer.

## Tests

```bash
python3 -m unittest discover -s tests
```

Standard library only. The Scribase API is faked and the redirect tests use
local servers, so the tests need no internet and no Scribase account. Run from
a Hermes checkout's environment (`PYTHONPATH=/path/to/hermes-agent`), they use
Hermes's real helpers; without Hermes, small stand-ins are used.

## License

MIT — see [LICENSE](./LICENSE).
