# LinkeeMem contributor instructions

LinkeeMem is a Python MCP server (package `linkeemem` under `src/`, entry points `scripts/run_mcp.py` and `scripts/run_http.py`). Use Python 3.11+ (`.python-version` names 3.12), manage the environment with uv and the committed `uv.lock`, and keep Node.js out of the runtime.

## Before submitting

- Install with `uv sync --locked` and run `uv run --locked python -m unittest discover -s tests -v`. The tests use local fake model and embedding services and must not call a real model. A change to recall must keep `tests/test_recall_regression.py` green unless the user-visible result is meant to change.
- Read `.env.example`, not a real `.env`. Never commit `.env`, `integrations/mcp.json`, keys, tokens or data under `data/`. Tests must not depend on a developer's `.env`.
- Follow [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

## Conventions

- **Tools.** Product-layer tools are declared in `TOOLS` in `src/linkeemem/server.py` as plain JSON-schema dicts (`additionalProperties: false`; every tool accepts `profile`) and dispatched by name in `Server._local`. A new tool needs its definition, its dispatch branch, the role scopes in `src/linkeemem/auth.py`, a line in `skills/linkeemem/SKILL.md` and in the tool table of `docs/开发者同步说明.md`, and a test through `app.call_tool`.
- **Parameters.** Never fail a call because a count or switch is out of range or of the wrong type: bring it into range, fall back to the default, and say so in the returned `note` (see `_top_k` in `server.py`). Error messages are written for the agent that has to fix the problem: say what to do next, and name the tool or setting to use.
- **Concurrency.** Tool calls may overlap: the limiter in `src/linkeemem/mcp_adapter.py` lets up to 32 run at once. Code inside a tool must be safe when two calls overlap: open stores per operation, avoid module-level mutable state, and never hold a process-wide lock while waiting on a model.
- **Background work.** Anything that takes minutes, such as a build or a model call, belongs on a daemon thread whose progress the agent can poll; the experience thread `linkeemem-dream` in `evolution/pipeline.py` is the pattern. A `close()` method must stay safe while that thread is mid-statement: stop the thread first, then close the store, with both sides taking the same lock.
- **Storage.** Memory entries and experiences live in SQLite under `data/memory`, documents in Chroma, tables in SQLite, the graph in JSON, experiences' bookkeeping in `data/evolution`. Preserve ids, ownership, `person`/`layer` visibility and persisted history; add forward migrations only, and old stores must keep working on first start.
- **Third-party code.** `src/linkeemem/engine/` contains code derived from DataMind under Apache-2.0. Keep `src/linkeemem/engine/LICENSE` and the root `NOTICE` accurate whenever code is added from elsewhere, and keep the licence and notice files of anything vendored.
- **Docs.** README.md is English, README.zh-CN.md is Chinese; keep both in step, with identical section ids. Other documents under `docs/` are Chinese. Describe behaviour as implemented: check the names of tools, settings and scripts against the code before writing them down.
- **Style.** Match the surrounding code: Chinese docstrings and comments in the product layer, English in the engine; type hints; `# noqa` only with a reason.

## Local quirks on Windows

- Working-tree files use CRLF. Vendored third-party trees keep their own line endings. Do not reformat files to normalise endings.
- When `.env` configures a model, `build_app()` starts the experience thread. Tests and scripts that call `build_app()` must end with `app.evolution.close()` in a `finally` block.
