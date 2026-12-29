<p align="center">
  <img src="docs/assets/logo.png" alt="LinkeeMem" width="150">
</p>

<h1 align="center">LinkeeMem</h1>

<p align="center">众忆 · The memory component of Linkee OS · A shared memory engine for multiple agents</p>

<p align="center">
  Companion admin platform: <a href="https://github.com/TongmingLAIC/LinkeeMemAdmin">LinkeeMemAdmin</a> · teams, members, access tokens and memory governance (for enterprise team use)
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <a href="#overview">What is LinkeeMem</a> · <a href="#architecture">Architecture</a> · <a href="#memory">What the memory holds</a> · <a href="#quick-start">Quick start</a> · <a href="#connect">Connect an agent</a> · <a href="#recall">Recall</a> · <a href="#cloud">Cloud and teams</a> · <a href="#operations">Operations</a> · <a href="#contributing">Contributing</a> · <a href="#contributors">Contributors</a> · <a href="#licensing">License</a> · <a href="#acknowledgements">Acknowledgements</a> · <a href="#about">About us</a>
</p>

<a id="overview"></a>

## What is LinkeeMem?

**LinkeeMem (Chinese name: 众忆) is the core memory component of [Linkee OS](https://linkee.tlaic.ac.cn/): a shared memory that multiple agents read and write together, provided as an MCP service.** WorkBuddy, OpenClaw, DSH, Codex and other agents that can connect to MCP talk to the same service and the same data. Operating systems and Linkee-native applications such as [KeeCo](https://github.com/TongmingLAIC/KeeCo) connect in the same way, as MCP clients.

The memory holds memory entries, documents, tables, a knowledge graph, and experiences distilled from tasks. An experience is still a SKILL.md and stays pending until it passes evaluation. Switching to another agent does not require explaining the background again.

- **One memory, several entry points.** Local stdio and cloud HTTP expose the same data and the same memory tools; the few tools that read server paths exist only on local stdio (see [Cloud and teams](#cloud)). Agents on one machine share one project directory; agents of one team share one server.
- **Works without a model.** Writing to and searching memory entries, documents, tables and the graph needs no model. Once a model is configured, the service turns conversations into experiences and extracts facts from newly written material while it is idle. Only material written as text or records takes that step; files uploaded from your machine leave an upload record, see [Cloud and teams](#cloud).
- **From memory to experience.** The conversation of a multi-step task can settle into a reusable experience and, once evaluated, become a skill. This capability was contributed by ZTE; see [Acknowledgements](#acknowledgements).
- **Team management has a companion admin platform.** Personal use needs only LinkeeMem; for enterprise teams, run the separate [LinkeeMemAdmin](https://github.com/TongmingLAIC/LinkeeMemAdmin) platform, which registers teams, members and clients, issues and revokes access tokens, isolates memories per person and per team, and reviews team proposals, experiences and member self-service views. It is a separate repository and works through LinkeeMem's `/admin` API, see [Cloud and teams](#cloud).

<a id="architecture"></a>

## Architecture

```text
 agents  (WorkBuddy, OpenClaw, DSH, Codex, operating systems, Linkee-native apps)
    |  MCP
    +-- local stdio   scripts/run_mcp.ps1 (Windows) or scripts/run_mcp.sh (macOS, Linux)
    +-- cloud HTTP    POST /mcp over HTTPS, bearer token, optional team tokens
                            |
                            v
 tools             server.py - auth.py - memory_port.py
                   memory, documents, tables, graph, experience and shortcut tools;
                   roles, per-person visibility, one store shared by every agent
                            |
          +-----------------+---------------------+
          v                 v                     v
 experience          storage engine        background jobs
 evolution/          engine/              evolution/pipeline.py
 summary, decision,  memory - kb - db -   experiences from conversations,
 experience,         graph - skills -     facts from new materials
 shortcuts           ingest - hooks
                            |
                            v
 data/               SQLite, Chroma and JSON files; one tree per profile
```

| Layer | Location | Responsibility |
| --- | --- | --- |
| Entry points | `scripts/run_mcp.*`, `scripts/run_http.*`, `http_transport.py`, `mcp_adapter.py` | Local stdio and cloud HTTP entry points, tokens, origins and sessions, MCP protocol adaptation |
| Tools | `server.py`, `auth.py`, `memory_port.py`, `paths.py` | The tools exposed to agents, team tokens, role scopes and per-person visibility; in-process access to one store |
| Experience | `evolution/` | Summary, decision, experience and shortcut generation; background settling while idle |
| Storage engine | `engine/` | Storage and retrieval for memory entries, documents, tables, the graph and skills; workspace revision governance. Part of the implementation comes from DataMind |
| Agent conventions | `skills/linkeemem/SKILL.md` | What a loaded agent does: search, save and settle experiences |

Developer references (in Chinese): [Developer guide](docs/开发者同步说明.md) · [Operating system integration](docs/操作系统对接说明.md) · [Development and troubleshooting](docs/开发与排查.md) · [Documentation index](docs/README.md)

<a id="memory"></a>

## What the memory holds

All five parts live in the same `data/memory` directory. The default profile is `shared`. With team tokens enabled, each team gets its own; replace `storage/shared/` in the table with `storage/<team id>/`.

| Content | Write | Search | Location |
| --- | --- | --- | --- |
| Memory entries: facts, preferences, decisions, workflows, summaries | `memory_save`, `memory_save_batch` | `memory_recall`; `memory_brief` for the latest preferences and decisions | `storage/shared/memory.db` |
| Experiences: a SKILL.md with `status=pending` | Written after `evolution_ingest` or `evolution_run` | `memory_recall` with `kind` `experience` | Same file |
| Documents | `kb_add_text`; `kb_add_file`, `kb_add_path` (local stdio only) | `kb_search` | `storage/shared/chroma` |
| Tables | `db_import_records`, `db_import_path` | `db_list_tables`, `db_describe_table`, `db_query_sql` | `storage/shared/demo.db` |
| Knowledge graph | `graph_upsert_triples`, `graph_replace_source` | `graph_search_entities`, then `graph_neighbors` or `graph_traverse` | `storage/shared/graph.json` |

Tools are grouped by prefix:

| Prefix | Purpose |
| --- | --- |
| `memory_*` | Memory entries and experiences: save, batch save, import conversations, read, recall, list the latest preferences and decisions, replace, forget, and roll several people's memories up into team memory |
| `evolution_*`, `dream_*`, `shortcut_*` | Experience settling: submit a conversation, generate immediately, hand the prompt back to the agent's own model, check status; settling schedule; shortcuts |
| `kb_*` | Write, search and manage documents |
| `db_*` | Import, query and delete tables |
| `graph_*` | Write, search and trace the knowledge graph |
| `skill_*` | Search and manage knowledge-type skills |
| `operation_*`, `workspace_*`, `build_*`, `raw_file_read` | Operation context; publishing, rolling back, retaining and cleaning up workspace revisions; builds; of these `raw_file_read`, `workspace_inspect`, `workspace_prepare`, `workspace_publish`, `build_start` and `build_export` exist on local stdio only |

A few conventions:

- `kind` of `memory_save` can be `fact`, `preference`, `decision`, `workflow`, `summary`, `experience` or `skill`. For team rollups, pass the returned `rollupId` to `memory_rollup_commit` and cite candidate labels in each item's `sources`. Only team entries and approved contributions qualify.
- A team memory can be addressed to certain people or groups: metadata `audience` holds `{"persons": [...], "groups": [...]}` and empty lists mean the whole team; the `groups` claim in a member token (filled by the admin platform from group membership) decides which group memories the member sees, while admins and `team_bot` see all of them. When one approved team memory reads differently but validly to different people, a member writes a perspective with `memory_perspective` (the text is untouched and the memory stays visible; recall results carry `perspectives`), and an admin merges it into the text or dismisses it; members confirm a memory that matches their experience with `memory_confirm`, and the number of confirming people (`confirmCount`) is shown to reviewers; `memory_flag` remains for content that is wrong or outdated.
- Preferences require a quote from the user by default (`LINKEE_DREAM_PREFERENCES=strict`). Use `legacy` to restore the old rule or `off` to disable extraction. New experiences require repeated tasks. Review pending experiences from the memory details in personal mode. See the [upgrade notes](docs/升级说明.md).
- PDF parsing stays local by default. Enable the hosted parser only with `LINKEE_MINERU=auto` or `on`. The optional team quota takes effect when saved in library settings. `memory_brief` accepts `sections` and `budget`, and `shortcut_invoke` returns a shortcut and records its use.
- By default settling starts after the same task (the same `sessionKey`) has been handed to `evolution_ingest` once and the service has been idle for 60 seconds; each call counts as one round, and `dream_configure` can raise the number of rounds to accumulate (the change survives a restart). With background settling switched off, `evolution_ingest` only stores the raw turns and says so. Without a configured model, `evolution_ingest` returns `needsModel` and a `prompt`; the agent answers with its own model and hands the result back through `evolution_continue`. Call `evolution_run` to generate immediately; it settles the turns queued so far together with the new ones. Until it passes evaluation, an experience is not yet a skill that can be used directly. Once it passes, it moves to the team layer and is written into the team's skill library, where `skill_search` finds it; the admin platform can skip that step. When the author revises an approved experience, the old version is archived and its skill withdrawn, and the new version is evaluated again. Background settling also tidies existing memories on its own, without a model: expired entries are archived by `validTo`, exact duplicates in the same group keep only the newest, and closely similar member-layer entries are merged into the newest one; archived rows keep their content and record `consolidatedInto`. Near-duplicate team entries, pending candidates and flagged team memories are never merged automatically. Toggle this with `consolidateEnabled` in `dream_configure`.
- Shortcuts are managed with `shortcut_list`, `shortcut_create`, `shortcut_update` and `shortcut_delete`, and stored separately in `data/evolution/evolution.sqlite`.
- Model errors never block reading or writing memory; only experiences and facts are temporarily not generated. Timeouts, rate limits and server errors go back into the queue for up to 3 retries; `lastModelError` in `evolution_status` records the time and reason of the latest failure.

<a id="quick-start"></a>

## Quick start

Python 3.11 or later is required; [uv](https://docs.astral.sh/uv/) is the recommended tool to manage it. The project does not need Node.js. With uv installed, run in the project directory:

```bash
uv sync --locked
cp .env.example .env          # Windows PowerShell: Copy-Item .env.example .env
uv run --locked python scripts/render_mcp_config.py
```

### Install uv

WSL, Linux or macOS:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
```

Windows PowerShell:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Open a new terminal afterwards so that the PATH configured by the installer takes effect.

### Install dependencies

```bash
uv sync --locked
uv pip check
```

uv prepares the Python version named in `.python-version` and the project's own `.venv/`. Without uv, create a virtual environment with Python 3.11 or later and run `pip install -e .`. In that case replace `uv run --locked python ...` below with the `python` inside `.venv`.

### Configure

Copy `.env.example` to `.env`. Both the HTTP and the stdio entry points load it at startup, regardless of the working directory. The real `.env` is ignored by Git; never commit secrets. Existing process environment variables take precedence over `.env`, including empty values; if the `env` block of an MCP configuration contains default or empty values with the same names, remove them so that `.env` applies. Restart the service after changing configuration.

The model used to generate experiences:

- `LINKEE_LLM_BASE_URL`
- `LINKEE_LLM_API_KEY`
- `LINKEE_LLM_MODEL`

When these are left empty, memory can still be read and written, and experience generation hands its prompt back to the calling agent. Once all three are set, the service requests the model itself and settles in the background while idle.

`LINKEE_LLM_EXTRA_BODY` adds the same fields to every model request; its value is a JSON object. Use it for anything your model service needs beyond the standard request. See `.env.example`.

Generate the MCP configuration for this machine:

```bash
uv run --locked python scripts/render_mcp_config.py
```

The first run creates `integrations/mcp.json` with absolute paths and the compact tool profile. Running the command again preserves the local file and refreshes the Windows, macOS and Linux templates in `integrations/`. If you move the checkout, update the paths in your client or back up and rename the local file before regenerating it. The templates use `__PROJECT_ROOT__`. Windows runs `scripts/run_mcp.ps1` in PowerShell. macOS and Linux run `scripts/run_mcp.sh` in Bash. `LINKEE_PROFILE` selects the library and defaults to `shared`.

<a id="core-preview"></a>

### Core engine

The core engine is the default (`LINKEE_CORE=core`, also used when the variable is unset). Restart and refresh the MCP tool list after upgrading. It supports 35 tools, subject to permissions and configuration. New configurations and the HTTP entry use the compact profile, which lists the 18 everyday tools; the others stay callable by name, and `tool_search` finds any available tool and its full schema by keyword. The write-only ingestor role gets its own compact import list.

- Import records with `records_ingest` and conversations with `memory_import_conversation` or `evolution_ingest`. Pass the returned segment IDs as `evidence` to `memory_save` or `memory_save_batch`. Use `memory_get` to inspect an ID and `memory_forget` to archive it.
- Call `memory_recall` with `{"query":"weekly report format","budget":1200}` to get conclusions, original segments and visible evidence. Use `records_search` to check just the original text.
- Records that carry an order, tracking, transaction or reservation number are grouped into one event. Call `event_read` with `{"key":"JD7701"}` to list what happened to that order in time order, or pass an event `id` or a time range in `between`. With `events` in `include`, `memory_recall` and `records_search` also return the related events, outside the `top_k` count.
- Call `term_lookup` with `{"text":"using WMS"}` to resolve an abbreviation or alias to its standard term and definition, or with `{"list":true}` to list the terms of the current project. The vocabulary lives in the core database and is maintained through the `/admin/terms` endpoints. Once a term is saved, existing memories and records are found by the standard term and by its aliases.
- Save progress with `session_checkpoint` and `{"session_key":"weekly","note":"Verify the new template"}`. Resume in the same project with `memory_brief` and `{"session_key":"weekly"}`. The brief includes team, member and session sections by default. Use `sections` to select a subset.

- Experience precipitation works in two ways. `evolution_ingest` saves a conversation's raw turns per `sessionKey`. When a model is configured, the server thread refines experiences in the background; otherwise the call returns `needsModel` with a prompt and schema, and the host model answers with `evolution_continue`. Pass `run=true` to `evolution_ingest` to refine a session now; `evolution_status` reports progress and the `dream` block. `dream_configure` sets the background model for personal instances.
- Use `conflict_list` and `conflict_resolve` to review and settle conflicts, `memory_forget_topic` to preview and archive a topic, and `memory_share` to propose a memory for the team. Background tidy runs on the server thread; admins manage proposals, shares and departures through `/admin/tidy`, `/admin/conflicts`, `/admin/shares` and `/admin/departures`.
- Team materials: add documents with `kb_add_text`, upload files with `kb_add_upload` (base64 content: text, Markdown, PDF, Word, Excel) or `kb_add_file` on local stdio, and search them with `kb_search`; `kb_list_documents` lists documents with the total `chunks`. Import rows with `db_import_records` or upload CSV/TSV/Excel with `db_import_upload`, list tables with `db_list_tables` (pass `table` for columns and row count) and query them with `db_query_sql`. Write relations with `graph_upsert_triples` and read them with `graph_schema`, `graph_search_entities` and `graph_walk` (pass `entity` with `direction` for neighbours, or `start` with `max_hops` to traverse). Legacy path-based tools such as `kb_add_path`, `workspace_*` and `build_*` return a `note` explaining they are not needed in the core engine; names merged into other tools (`kb_count`, `db_describe_table`, `dream_status`, `evolution_run`, `graph_neighbors`, `graph_traverse`, `shortcut_*`) also return a `note` pointing to the replacement.

The first write backs up an older database and upgrades it to `core.db` schema v7. The admin console supports the core engine: overview, memories, knowledge base, tables, graph, tidy, conflicts, departures, shares and settings are available; legacy experience, material, record and event admin endpoints return 400 and point to the corresponding tools. The legacy engine (`LINKEE_CORE=legacy`) is kept only to read old `memory.db` libraries. Migrate one library with `uv run --locked python scripts/migrate_core.py --library <name>`, which backs up the old database, maps memories, summary segments, document chunks and graph edges into `core.db`, and reconciles by id. After migration the old database is renamed `memory.db.migrated`. See the [upgrade notes](docs/升级说明.md).

### Start

The local stdio MCP server is started by the MCP client according to the configuration above and communicates over standard input and output; it does not need to be run by hand. On start it also opens a built-in page that listens on this machine only, by default at `http://127.0.0.1:8766/`; the address is in the start-up log. When started manually in a terminal, the process waits for protocol messages:

```bash
uv run --locked python scripts/run_mcp.py
```

The HTTP server is started from the project directory:

```bash
uv run --locked python scripts/run_http.py
```

The default MCP address is `http://127.0.0.1:8765/mcp`; that is the MCP endpoint. Opening `http://127.0.0.1:8765/` in a browser shows the built-in page. A token is generated on first start; see [Cloud and teams](#cloud) for authentication. Press `Ctrl+C` to stop the service.

### Built-in page

Both entries come with a page that needs no build step and shows what a library contains: memories by type, layer, person and time, plus shortcuts, the knowledge base, tables, the graph and skills. The graph page has a whole-graph view that can be folded away: click an entity to see what it connects to, scroll to zoom, drag to pan. Paste the token once after opening it; the token stays in that tab only. In personal mode use the shared token; in team mode use the admin token and pick a library.

Team mode also exposes a read-only `/member/*` API (`me`, `overview`, `memories`, `memory`) for the member sign-in view in the admin platform: it accepts team tokens only, filters by the token's `ws`, `sub` and `role`, and returns 404 in personal mode. Members see approved team memories, their own personal memories and colleagues' memories they are granted to read; an admin-role token sees all active memories in the workspace, a `team_bot` token sees team memory only, and an `ingestor` token gets 403. The member login page and its visualisations live in [LinkeeMemAdmin](https://github.com/TongmingLAIC/LinkeeMemAdmin).

| Entry | Page address |
|---|---|
| HTTP entry | `http://127.0.0.1:8765/` |
| Local stdio | `http://127.0.0.1:8766/`, trying the next 10 ports when it is taken |

When several agent clients each start a stdio process, they all open the same data, and only one process has to serve the page: the first one serves, the others reuse its address, and another process takes over when the one serving exits. The listener a stdio process opens offers only the page and the `/admin` endpoints (guarded by the shared token; editing, archiving, restoring and deleting from the page is what they are for), not `/mcp`. Set `LINKEE_LOCAL_CONSOLE=0` to turn it off and `LINKEE_LOCAL_CONSOLE_PORT` to change the first port.

On the page you can edit, archive and restore memories; permanent deletion is offered in personal mode only. In team mode, change the sedimentation timing from the admin platform.

The **Knowledge base** tab shows retrieval status and how many documents and chunks are indexed. Collapsed technical details show the search method, storage (keyword, Chroma or LanceDB), embedding interface type and model. It reads counts from the existing index without calling an embedding model or rebuilding data. If statistics cannot be read, the page reports an unknown state rather than claiming the index is missing.

The **Request records** (请求记录) tab shows MCP tool calls with start/end timestamps, server duration, caller and status. Open a record to inspect its internal tools and phase timeline. Timestamps are stored in UTC and displayed in your browser's local time. Server duration includes the MCP concurrency queue and response construction, but excludes network transit; nested and parallel durations must not be added together. Records contain metadata only, never arguments or memory content. Multiple stdio processes sharing a data root share the SQLite history at `LINKEE_DATA_ROOT/observability/requests.sqlite3`. Recording is enabled by default; set `LINKEE_REQUEST_TIMING=0` to disable it. Defaults are 7 days and 10,000 requests, configurable with `LINKEE_REQUEST_RETENTION_DAYS` and `LINKEE_REQUEST_MAX_RECORDS`; cleanup runs in bounded batches during writes. In-flight records are visible immediately, with internal spans saved on completion. A dead local process is shown as interrupted without inventing an end time; other hosts and uncertain process states are shown as unknown. Background work after a response is outside this request timeline.

Request details expand below the selected row. Numbered pages and a page input support direct navigation. The timeline includes recording initialization, request preparation, device handling, tool validation, hooks and major business steps across memory, knowledge, SQL, graph, skills and evolution tools. Use **Show all detailed phases** (显示全部细分阶段) for deeper storage, retrieval and model steps. Gray is the full request interval; dark bars show individual operations. Uncovered time is calculated after merging overlapping intervals. Initialization is included in server duration; the final write of performance records is excluded. Existing records retain only the phases captured when they ran; deeper timing starts with new calls after restarting the service.

<a id="connect"></a>

## Connect an agent

Merge the `linkeemem` section of `integrations/mcp.json` into the agent's MCP configuration, and place `skills/linkeemem/SKILL.md` in the agent's skills directory. With these conventions loaded, an agent searches before answering, saves what is worth keeping, and turns a finished multi-step task into a pending experience.

Document, table and graph tools need `operation_begin` first; pass the returned `operation_id` to the following calls and close it with `operation_close` when done. `SKILL.md` has the full convention.

- **WorkBuddy**: open "Connectors → Custom connector → Configure MCP" and add the `linkeemem` section to the `mcpServers` of `%USERPROFILE%\.workbuddy\mcp.json`. Save, quit and restart completely, then click "Trust" in the list. The file is `mcp.json`, not `.mcp.json`.
- **OpenClaw, DSH, Codex**: paste the same section into each one's own MCP configuration. Agents on the same machine point at the same start script.

### Several memory domains in one agent

One agent can connect to several LinkeeMem instances at once, for example a personal domain and an enterprise domain. Each instance holds its own memory, and the tool names are the same. Every instance therefore states its domain in the three places the model reads: the handshake instructions (what the domain is called and what it holds), a tag at the start of every tool description (for example "【个人域】"), and a `domain` field at the front of every tool result. The agent uses these to tell which set of tools reaches which memory.

When the agent should use one MCP connection, the local personal instance can act as a memory gateway. Its default configuration file is `data/gateway.json`; override it with `LINKEE_GATEWAY`. For example:

```json
{
  "upstreams": [{
    "name": "Enterprise A",
    "url": "https://mem.example.com/mcp",
    "token_file": "gateway/enterprise-a.token",
    "keywords": ["project name", "customer"]
  }],
  "bindings": [{
    "path": "D:/work/project/**",
    "domain": "Enterprise A",
    "team": "engineering",
    "project": "project name"
  }],
  "default_query": "personal"
}
```

The gateway reads `token_file` relative to the configuration directory. On POSIX, set its permissions to `0600`. On Windows, only the current user may have access. At the start of a work session, call `domains_list`, then use `domain_bind` to select the domain, team and project. In the default personal mode, unbound queries stay in the personal library even when they contain a work keyword. Bind the session or set the domain explicitly to query an enterprise. A work keyword in a write returns `needsDomain` and requires user confirmation. The gateway only runs in personal mode. An enterprise instance ignores the gateway configuration and reports that in `/health`.

| Setting | Default | Where it shows |
| --- | --- | --- |
| `LINKEE_DOMAIN_NAME` | “个人域” without a team public key, “企业域” with one | The tag and the `domain` field |
| `LINKEE_DOMAIN_DESCRIPTION` | “个人生活，例如健康、家人、爱好、个人偏好，以及和工作无关的个人安排” for a personal instance; “工作相关的内容，例如工作任务、日程和出差、会议、项目、客户、同事、团队决定和企业资料” for an enterprise instance | The handshake instructions: one sentence on what this domain holds, which is how the model decides where a piece of content belongs |
| `LINKEE_SERVER_NAME` | `linkeemem` for a personal instance, `linkeemem-enterprise` for an enterprise instance | The server name reported in the handshake |

The names a client gives the two connections stay the client's decision, and tool names do not change. When two instances run in the same mode (two personal libraries, say), give each its own `LINKEE_DOMAIN_NAME`. Only when several instances are connected does the handshake ask the model to route by ownership and to ask the user when unsure; an agent connected to a single instance works as before.

Memory can be read and written without any model or embedding configuration. For vector recall see [Recall](#recall).

### Tool list profile

Newly generated configurations and the HTTP server default to `compact`. The list includes `session_checkpoint`, `records_search` and `event_read` when permitted. Set `LINKEE_RECORDS=0` to hide the record and event tools. Set `LINKEE_TOOL_PROFILE=full` to list all available tools. An explicit profile in the client environment takes precedence over `.env`. Existing local configurations keep their original lists, including the earlier compact list. To adopt the new list, add `LINKEE_DEFAULT_TOOL_PROFILE=compact` to the client environment and remove any explicit `full` override. Restart the server after changes. Tools omitted from the list remain callable by name with the same input schemas and permissions.

The handshake instructions are a piece of text handed to the client at handshake, which clients usually put into the system prompt. With `LINKEE_BRIEF_IN_INSTRUCTIONS=1` the end of that text carries the latest 10 preferences and decisions, only those the caller may see. They are then in the system prompt on every turn: if something that should not be obeyed slips into memory, it affects every later answer, far more than with recall on demand, so this is off by default. Without it the agent calls `memory_brief` once at the start of a conversation, as `SKILL.md` says, and gets the same content at the cost of one more call. Restart the service after changing either setting.

<a id="recall"></a>

## Recall

`memory_recall` defaults to `include=["memory","segments","evidence"]`. `records` is an alias for `segments`. The `budget` is 4,000 characters by default and accepts 1–50,000. Reranking is on by default (`rerank=true`). Set `expand=1` for one additional local keyword search. The default is `0`. Use `between` with two ISO timestamps or epoch milliseconds to restrict the time range. When the query carries an order or tracking number, add `events` to `include` to get the related events as well: at most 5 events, 8 members each and 1,200 characters for the whole block.

The routes below are combined by the core engine:

- **Keywords**: SQLite FTS5. Chinese is not split on spaces but into adjacent character pairs, so "王五什么时候去健身" finds "王五每周三下午去健身房". A memory counts as a match when at least 20% of the query terms appear in it (`LINKEE_RECALL_MIN_COVERAGE`, default 0.2).
- **Vectors**: find content phrased differently, so "李四爱喝什么茶" finds "李四喜欢喝绿茶". A cosine similarity of 0.4 is required (`LINKEE_RECALL_MIN_SIMILARITY`, default 0.4; score distributions differ between models, adjust after switching).
- **Fusion**: each route ranks its own results, and the two rankings are combined by reciprocal rank fusion (RRF). Without an embedding model, or when the embedding request fails or times out, only keywords are used, exactly as without vectors. When neither route matches, the result is an empty list; nothing is padded.

A few conventions:

- **Count**: at most `top_k` memories are returned (default 8, range 1 to 100). `hasMore: true` means more matches exist. `top_k` never fails the call: out-of-range values are brought to the boundary, non-numbers fall back to the default, and a correction is explained in the `note` of the result.
- **Filters**: `person` and `layer` are applied in the database first; both routes search only the filtered memories. `person` takes effect together with `layer=member`.
- **Origin**: every result carries an `origin`. `agent` means an agent wrote it with `memory_save`; `model` means a model produced it, including the preferences and facts the background process draws from documents and conversations, experiences, and team summaries; `import` means an imported conversation turn or the user's own words. The server fills it in from the path that wrote the memory; no tool argument can change it, and `memory_get` returns it too. Pass `origin` to keep only some of them, one value or a list; it is applied in the database first as well. Values that are not origins are dropped and mentioned in the `note`; the call does not fail. Memories written before the upgrade get their origin filled in from what they already carry the first time the existing store is opened.
- **Latest preferences and decisions**: `memory_brief` needs no query. It lists memories newest first, within the same range the caller can see with `memory_recall`. By default it returns the `preference` and `decision` kinds, at most 20, with `limit` going up to 50; only `origin` `agent` and `import` are listed, and of experiences only the approved ones. Use `kinds` and `origin` for others. Each entry shows at most 160 characters; a longer one is cut and marked `truncated: true`, and `memory_get` returns the full text. One answer shows at most 4000 characters, and `hasMore` is `true` when older ones were left out.
- **Per-person access**: with team tokens enabled, what each person may see (team memories, their own, and those shared with them) is also filtered in the database first. What others write later does not push a person's own memories out of the results.
- **Time**  `createdAt` is the write time and `occurredAt` is the event time, both in UTC. Pass an ISO 8601 timestamp to `memory_save` to set `occurredAt`. It defaults to the write time. Use `occurredAt` to answer questions about when something happened. When accounts conflict, present both versions with their dates and ask the user to confirm.
- **Replace**: when `memory_save` is given the id of an older memory in `supersedes`, the new memory is written and the old one is marked replaced, no longer recalled but still readable with `memory_get`. Only an active memory of the same `person` and `layer` can be replaced; otherwise the call is refused and nothing is written.
- **Deduplication**: under the same `person`, `kind`, `scope` and `layer`, identical content (ignoring case, whitespace and trailing punctuation) is not written again; the existing `id` is returned with `deduplicated: true`. When `occurredAt` is given explicitly, the time must match too, so the same sentence said on different days is kept once per day. Set `LINKEE_MEMORY_DEDUP=0` to turn this off.
- **Import conversations**: `memory_import_conversation` writes an existing conversation turn by turn, one memory per turn, with the speaker prefixed and with `sessionKey` and `occurredAt`. Up to 100 turns per call; every turn is checked before anything is written, and one malformed turn means nothing is written. It does not trigger experience generation, and importing the same conversation again stores nothing extra.

Document search `kb_search` uses vector or hybrid retrieval when an embedding model is configured, and falls back to keyword (BM25) retrieval automatically when there is none.

### Configure an embedding model

The vector route is off by default. Configure it in `.env` and restart the service:

| Want | Configure | Characteristics |
| --- | --- | --- |
| No vectors (default) | Nothing | Keyword recall only, no extra cost |
| Embedding service | `LINKEE__EMBEDDING__API_BASE`, `API_KEY`, `MODEL` | Many models to choose from, no local CPU load; the service must be reachable and usually needs a key |
| Local model | `LINKEE__EMBEDDING__PROVIDER=local_onnx` and `LINKEE__EMBEDDING__MODEL=<model directory>` | Works offline without a key; the first call waits 1 to 3 seconds while the model loads, which then stays in memory |

- **Embedding service**: any service compatible with the OpenAI `/v1/embeddings` interface, for example OpenAI, SiliconFlow, Zhipu, or a self-hosted TEI or Ollama. `LINKEE__EMBEDDING__API_BASE` is the service address, `LINKEE__EMBEDDING__API_KEY` the key and `LINKEE__EMBEDDING__MODEL` the model name; for Chinese, `BAAI/bge-m3` or `BAAI/bge-large-zh-v1.5` are good choices.
- **Local model**: `LINKEE__EMBEDDING__MODEL` is a directory containing `model.onnx` (or `model_quantized.onnx`) and `tokenizer.json`, for example ONNX builds of BGE or MiniLM. The model must support Chinese. Keep the model directory outside the repository and do not commit it.

Memory vectors use only these settings and never borrow the address or key of `LINKEE_LLM_*`.

- A wrong setting does not break anything: the reason is logged (`memory_embedding_unavailable` or `memory_embedding_unknown_provider`) and recall stays keyword-based.
- Writes are not held up: a memory is saved first and embedded afterwards. When embedding fails or exceeds `LINKEE_MEMORY_EMBED_TIMEOUT` seconds (default 5), the memory is still saved and still found by keywords; it only lacks a vector for now.
- Backfill: when vectors are enabled for an existing store, the model changes, or the embedding service was down, run `uv run --locked python scripts/backfill_memory_vectors.py`. `--status` only reports how many memories still lack a vector.
- Scale: vectors are compared one by one in the database; 10,000 memories take about 0.2 seconds, suited to up to a few tens of thousands.

An existing store gains its columns, indexes and vector table automatically on first start; no manual migration is needed. When the SQLite build lacks FTS5, the keyword route falls back to comparing memories one by one with the same results, only slower as the store grows.

<a id="cloud"></a>

## Cloud and teams

The cloud entry point is the same process exposing HTTP, with the same data and memory tools as local stdio. Connected agents share this one `data/` directory and the in-memory experience rounds. Recalls of different teams run in parallel; writes are serialised by SQLite WAL and by the operation session each tool opens.

Install the dependencies on the server and start the service. When no token is set, a random token is generated on first start and saved to the project's `data/http/mcp_token`; later starts reuse it. By default the server listens on localhost only, and a reverse proxy provides HTTPS:

```bash
export LINKEE_HTTP_HOST=127.0.0.1
export LINKEE_HTTP_PORT=8765
export LINKEE_LLM_BASE_URL=https://example.com/v1
export LINKEE_LLM_API_KEY=
export LINKEE_LLM_MODEL=
bash scripts/run_http.sh
```

The start-up log shows the path of the token file and never the token itself. Read the file and put its content into the client's `Authorization: Bearer <token>`. `LINKEE_MCP_TOKEN_FILE` chooses where the token is saved; an explicit `LINKEE_MCP_TOKEN` environment variable (at least 16 characters) takes precedence and leaves the token file untouched. On Windows the entry point is `scripts/run_http.ps1`. Caddy example:

```text
mem.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

If browsers call the service from other sites, add those origins to `LINKEE_HTTP_ALLOWED_ORIGINS`, separated by commas. `localhost`, `127.0.0.1` and `::1` are allowed by default; local clients that send no Origin are not affected. Agents that support remote MCP use the section in `integrations/mcp.remote.example.json`, with the server's HTTPS address and the token the server actually uses. Keep the token in each developer's own MCP configuration and out of the repository. An agent that only accepts a local start command can run a small forwarder that bridges stdio to this HTTPS address.

This single token is the normal MCP access, for local stdio and cloud HTTP alike. **Team management is an enterprise add-on**: when memories must be isolated per person and per team, also set `LINKEE_AUTH_PUBLIC_KEY_FILE` and `LINKEE_ADMIN_TOKEN`. From then on the cloud `/mcp` endpoint accepts only tokens issued by the admin platform, and `/admin` accepts only the admin token, so do not expose it on a public host name. Local stdio ignores both settings. The admin platform is the separate [LinkeeMemAdmin](https://github.com/TongmingLAIC/LinkeeMemAdmin) repository; teams, members, token issuance and pending experiences are managed there. For a first setup, follow its step-by-step guide [docs/快速上手.md](https://github.com/TongmingLAIC/LinkeeMemAdmin/blob/master/docs/快速上手.md) (in Chinese); see its README for the rest.

`/admin` also carries a set of read-only summary endpoints, present in both modes and used by the built-in page and by the admin platform: `overview`, `memories`, `memory`, `shortcuts`, `kb`, `db`, `graph`, `skills`, `evolution`, `libraries` and `dream`. They read each library's files on disk directly, bypass the MCP tools and write nothing.

Two groups of write endpoints under `/admin` exist in team mode only, accept the admin token only, and are what the admin platform uses:

- **Experiences**: `/admin/experiences/approve` approves a pending experience. The optional `publishSkill` in the body defaults to `true`, which also writes the experience into the team's skill library; the returned `skill` is the skill name or the reason it was not written, and a failure there does not undo the approval. Revising and rejecting use `/admin/experiences/update` and `/admin/experiences/reject`.
- **Sedimentation materials**: `GET /admin/materials?workspace=<team>` lists the documents and tables handed to the background process, with how many memories each produced. `POST /admin/materials/withdraw` withdraws one; the body is `workspace` and `id`, with an optional `hard`. The memories the material produced are archived by default, deleted for good when `hard` is `true`; a material still waiting in the queue is dropped.

The cloud HTTP entry does not offer the tools that read server paths; calling one is rejected with a hint to import the text instead. These 15 tools are in the list on local stdio and absent on cloud HTTP: `kb_add_file`, `kb_add_path`, `kb_delete_file`, `raw_file_read`, `db_import_path`, `db_update_path`, `db_delete_path`, `build_start`, `build_export`, `graph_replace_source`, `graph_forget_source`, `graph_build_lineage`, `workspace_inspect`, `workspace_prepare`, `workspace_publish`. Upload content instead with `kb_add_upload`, `db_import_upload` or the text tools such as `kb_add_text`, `db_import_records`, `graph_upsert_triples`.

When these tools upload a file from your machine, its absolute path stays in the upload records: the ledger, the receipts, the audit log, and the source file of every row and every indexed chunk, which is how updates and deletes find the file again. The path does not enter sedimentation, and `kb_search` results carry only the in-library relative path or the file name. Graph queries (`graph_neighbors`, `graph_traverse`) follow the same rule: a source file appears by its file name, and the evidence copy the engine keeps for a relation is not located for the caller. The copies and the internal records stay in the data directory, so updates and retractions work as before. The audit log does not store bodies by default either; see [Operations](#operations).

<a id="operations"></a>

## Operations

`scripts/data_admin.py` handles the memory store (`LINKEE_DATA_ROOT`) and the experience store (`SKILL_EVOLUTION_DATA_DIR`) and leaves the tokens under `data/http` alone:

```bash
uv run --locked python scripts/data_admin.py backup --label before-demo   # back up to data/backups/<time>-before-demo
uv run --locked python scripts/data_admin.py list
uv run --locked python scripts/data_admin.py restore data/backups/<directory> --yes
uv run --locked python scripts/data_admin.py reset --yes                   # empty the stores
uv run --locked python scripts/data_admin.py reset --seed scripts/seed_example.json --yes   # empty, then load starting data
```

- `restore` and `reset` back up the current data first, so `restore` can undo them; without `--yes` they do nothing.
- Stop agents or the HTTP service before `restore` or `reset`. `backup` can run while the service is up; databases are copied with SQLite's online backup.
- The default backup directory is `data/backups`; `LINKEE_BACKUP_DIR` changes it.
- The audit log is `storage/<profile>/audit.jsonl`, one line per tool call with the session, time, tool, arguments and outcome. By default it does not store bodies: fields such as `content`, `text` and `items` are recorded as a length and a hash, and so is any other string of 512 characters or more and any string of 64 characters or more inside `metadata`; paths, ids and kinds are logged as before. Before a write the service looks the memory up by its whole text to see whether it already exists; the `query` of that internal recall is the memory itself and is recorded as a length and a hash too. Forgetting a memory therefore leaves no copy of it in the log. Set `LINKEE_AUDIT_CONTENT=full` to log bodies again; it applies to later records only.

When handing the project to someone else, package the whole directory without `.venv/`, `data/` and `.env`: `.env` holds model keys and tokens, `data/` holds the memories. The recipient follows [Quick start](#quick-start) on their own machine.

Load testing, diagnosing slowdowns and upgrading the MCP SDK are covered in [Development and troubleshooting](docs/开发与排查.md) (in Chinese).

<a id="contributing"></a>

## Contributing

The project welcomes contributions to code, documentation, translation, testing and usage feedback.

- **Issues and proposals**: submit requirements, problem reports or improvement proposals through [GitHub Issues](https://github.com/TongmingLAIC/LinkeeMem/issues).
- **Code and documentation**: follow [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md). Branch from the latest `master`, name the branch `<type>/<short-description>` with a type such as `feature/`, `fix/`, `docs/`, `test/` or `chore/`, and submit through a pull request. State what the change solves and how it was verified.
- **Check before submitting**: run `uv run --locked python -m unittest discover -s tests -v`. These tests do not call any model. `tests/test_recall_regression.py` is a fixed set of Chinese recall cases; when it fails after a change to recall, the results users see have changed.
- **Data and secrets**: keep real environment settings, keys, internal deployment notes and personal data out of Git. Public documentation contains general instructions and sanitised configuration examples only.
- **Security reports**: use the private reporting process in [SECURITY.md](SECURITY.md), and never post keys or private data in a public issue or pull request.

GitHub is the project's platform for contribution and review; [Gitee](https://gitee.com/tlaic/LinkeeMem) provides a mirror.

<a id="contributors"></a>

## Contributors

<!-- ALL-CONTRIBUTORS-BADGE:START - Do not remove or modify this section -->
[![All Contributors](https://img.shields.io/badge/all_contributors-4-orange.svg?style=flat-square)](#contributors)
<!-- ALL-CONTRIBUTORS-BADGE:END -->

LinkeeMem follows the [All Contributors specification](https://allcontributors.org/en/project/specification/requirements/) to record and recognize contributions of all types and scales, and thanks everyone who has taken part in developing, testing and maintaining the project.

Additions, nominations and attribution corrections can be submitted through a [contributor request](https://github.com/TongmingLAIC/LinkeeMem/issues). The process is described in the [contributing guide](CONTRIBUTING.md), with categories defined in the [contribution emoji key](https://allcontributors.org/en/project/specification/emoji-key/).

<!-- ALL-CONTRIBUTORS-LIST:START - Do not remove or modify this section -->
<!-- prettier-ignore-start -->
<!-- markdownlint-disable -->
<table>
  <tbody>
    <tr>
      <td align="center" valign="top" width="14.28%"><a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=near500"><img src="https://avatars.githubusercontent.com/u/154773143?v=4&size=80" width="80px" height="80px" alt="near500"/><br /><sub><b>near500</b></sub></a><br /><a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=near500" title="Code">💻</a> <a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=near500" title="Tests">⚠️</a> <a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=near500" title="Documentation">📖</a> <a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=near500" title="Tools">🔧</a></td>
      <td align="center" valign="top" width="14.28%"><a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=tcmdxc430-rgb"><img src="https://avatars.githubusercontent.com/u/253627334?v=4&size=80" width="80px" height="80px" alt="tcmdxc430-rgb"/><br /><sub><b>tcmdxc430-rgb</b></sub></a><br /><a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=tcmdxc430-rgb" title="Code">💻</a> <a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=tcmdxc430-rgb" title="Tests">⚠️</a> <a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=tcmdxc430-rgb" title="Documentation">📖</a></td>
      <td align="center" valign="top" width="14.28%"><a href="https://github.com/Cosica"><img src="https://avatars.githubusercontent.com/u/63365345?v=4&size=80" width="80px" height="80px" alt="Hanbo Zuo"/><br /><sub><b>Hanbo Zuo</b></sub></a><br /><a href="https://github.com/Cosica" title="Code">💻</a> <a href="https://github.com/Cosica" title="Tests">⚠️</a> <a href="https://github.com/Cosica" title="Documentation">📖</a> <a href="https://github.com/Cosica" title="Infrastructure (Hosting, Build-Tools, etc)">🚇</a></td>
      <td align="center" valign="top" width="14.28%"><a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=shengcheng%20qin"><img src="docs/assets/contributors/avatar.svg" width="80px" height="80px" alt="shengcheng qin"/><br /><sub><b>shengcheng qin</b></sub></a><br /><a href="https://github.com/TongmingLAIC/LinkeeMem/commits/master/?author=shengcheng%20qin" title="Code">💻</a></td>
    </tr>
  </tbody>
</table>

<!-- markdownlint-restore -->
<!-- prettier-ignore-end -->

<!-- ALL-CONTRIBUTORS-LIST:END -->

### AI development collaboration

LinkeeMem acknowledges the use of [Cursor](https://cursor.com/) and ZCode as the main assistants in development and documentation. Submitters and maintainers remain responsible for reviewing, validating and accepting the resulting changes.

<a id="licensing"></a>

## Open-source license and commercial licensing

**Original code in LinkeeMem is licensed under Apache-2.0. Commercial use, modification and distribution, including closed-source distribution, are permitted.** This is subject to the conditions of the license: include a copy of the license, keep copyright, trademark and attribution notices, state changes made to files, and include the NOTICE file. Files or components carrying their own license retain those terms; the storage implementation under `src/linkeemem/engine/` that comes from DataMind is Apache-2.0 as well. The license does not grant permission to use the project's names and trademarks; write to lierlu@tlaic.ac.cn when such permission is needed.

**Incorporated third-party code retains its own licenses and copyright.** LinkeeMem's open-source license does not replace those components' own terms; integration must still comply with the licenses governing the incorporated code and any combined work.

See [LICENSE](LICENSE) for the full terms, the [licensing guide](LICENSING.md) for third-party boundaries, commercial inquiries and contributor rights, and [NOTICE](NOTICE) for third-party notices.

<a id="acknowledgements"></a>

## Acknowledgements

The following projects and organisations provide important foundations for LinkeeMem. The project acknowledges their authors, maintainers and communities.

| Component | Role in LinkeeMem | Integration notes |
| --- | --- | --- |
| [DataMind](https://github.com/OpenDCAI/DataMind) | Storage and retrieval for memory entries, documents, tables and the knowledge graph. | Code in `src/linkeemem/engine/`, Apache-2.0; see [NOTICE](NOTICE) |
| [OS-Memory](https://github.com/TongmingLAIC/OS-Memory) | Event memory: groups timestamped records into events, has a model write titles, summaries, facts and long-term memories, searches by event, and browses a course of events by order number or time range. | The introduced capability lives on the experimental branch `feature/event-memory` and is not merged into `master` yet; Apache-2.0 |
| ZTE | Turning memory into experience: summarises conversations, decides whether to settle them, and writes experience bodies and shortcuts. | Code in [`src/linkeemem/evolution/`](src/linkeemem/evolution/), not released as open source on its own and contributed directly to this project by ZTE |

Third-party code retains its own licenses and copyright notices; see [NOTICE](NOTICE) and each component's license files.

<a id="about"></a>

## About us

**[Tongming Lake Center](https://tlaic.ac.cn/)** (北京通明湖信息技术应用创新中心) is a nonprofit research institution working on shared infrastructure for agent frameworks and an open operating-system ecosystem.

**[Linkee OS](https://linkee.tlaic.ac.cn/)** is an open-source agent operating-system framework led by the center, exploring infrastructure and software for collaboration among people, computing systems and connected things. As the memory component of Linkee OS, LinkeeMem provides shared memory for agents, collaborative workspaces and operating systems, so that the experience of individuals and teams can carry over and be reused.

The project welcomes collaboration with researchers, developers, operating-system vendors and users on integration, evaluation and development. Project discussions and contributions take place on [GitHub](https://github.com/TongmingLAIC/LinkeeMem). Institutional and ecosystem information is available from [Tongming Lake Center](https://tlaic.ac.cn/) and the [Linkee OS ecosystem portal](https://linkee.tlaic.ac.cn/).

### Records and evidence (0.4.0)

New clients and HTTP list `records_search` by default. The full profile also lists `records_ingest` when permitted. On older local deployments, set `LINKEE_RECORDS=1` and use the full profile to list both. Raw user turns use the records table by default. Pass `include=["memory","records","evidence"]` to recall memories with records and visible sources. A member can save a session checkpoint and submit a memory for sharing. Review pending shares in LinkeeMemAdmin.

For a large collection of embedded records, install the optional `linkeemem[ann]` extra with `uv sync --locked --extra ann`. Keep `--extra ann` on subsequent `uv run --locked --extra ann …` commands. The first eligible search builds an in-memory HNSW index. The service checks access on each request and recomputes cosine similarity for visible candidates. Small or narrowly filtered queries, a disabled plane cache, or an unavailable index use exhaustive search. To remove the extra, run `uv sync --locked` and restart. No database migration or re-embedding is needed.

### Events (0.5.0)

Records with a shared labeled order, transaction, tracking or reservation number form an event. Use `event_read` with its `key`, `id` or `between` interval. Add `events` to `memory_recall.include` or `records_search.include` to receive the visible timeline.

Use `memory_recall` for a decision you remember by topic and `memory_get` for a known memory ID. For the original text in the records layer, use `records_search` with a keyword and optional time or source filters. When two accounts conflict, show both to the user before acting.

If the answer depends on a connection between memories, try `memory_recall` with `{"query":"Where is the supplier for the Cedar project based?","expand":1}`. The service takes new names from up to three visible memories and runs one more local keyword search with the same filters. A supplier name from one note can lead to an address in another. This is optional. Omit `expand` or set it to `0` for the original search. Records and event timelines use the original query.

To pause a task, save the progress and next step with `session_checkpoint`. Resume in the same project with `memory_brief`, passing the same `session_key` and `sections=["session"]`. The [tool selection guide](skills/linkeemem/SKILL.md) covers more examples.

### Maintenance (0.6.0)

Use `conflict_list` to inspect competing memories and `conflict_resolve` to record a decision. `memory_forget_topic` previews your own records before a one-use confirmation archives a selection. Set `LINKEE_TIDY=1` to run maintenance automatically. The HTTP console shows review proposals and their decisions.
