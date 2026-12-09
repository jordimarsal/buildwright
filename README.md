# buildwright

*The craftsman who builds per the spec* — one model per agent: mechanical steps
go to the **local** model (cheap, fast), important decisions to the **remote**
one (strong). The role→model mapping is configuration, not code — switching
models touches zero lines of pipeline.

## Install

```bash
uv tool install buildwright      # once published to PyPI
# or for development:
uv sync
```

## Division of roles (one tool, one job)

| Piece | Role | Where it lives |
|---|---|---|
| **LangGraph** | the ORDER of the steps (graph, state, retries) | `graph.py` |
| **PydanticAI** | EACH STEP (agent with structured output) | `agents.py` |
| **LiteLLM** | WHO serves the model (optional proxy, fallbacks) | `litellm/config.yaml` |
| **Langfuse** | WHETHER IT WORKED (traces, scores) | `observability.py` |

## The pipeline

```
START → plan (local)  →  execute (remote)  →  review (local)  →  END
        Plan struct.      final answer        Review struct.
```

Each node is a PydanticAI agent; the model is decided by the **role** in
`Settings` (`BW_ROLE_*`), resolved against the `models.yaml` registry.

The implementer's **request budget** is `BW_REQUEST_LIMIT` (default 150
requests per agent run): every tool call the implementer makes costs one
request, so tool-heavy batches with local models need headroom. Exceeding it
fails the run with `request_limit exceeded` — resume with `run` to continue
from the checkpoint, or raise the limit in `.env`. `0` disables the limit
(runaway tool-call loops become unbounded).

## Quickstart

```bash
uv sync
cp .env.example .env          # adjust BW_ROLE_* and keys

uv run buildwright models     # list local and remote models
uv run buildwright roles      # role -> model mapping
uv run buildwright ask "write a snake game in python with pygame"
```

With no endpoints available, `ask` fails naming the exact model and the missing
env var.

## Close the loop (debrief → roles apply)

[debrief-mcp](https://github.com/jordimarsal/debrief-mcp) reads the ggufbench
catalog and buildwright run logs, and proposes role changes **as text** — it
never writes (its ADR-0001). This CLI is the write side, gated by you:

```bash
buildwright roles apply proposal.txt        # debrief's routing.propose output
debrief ... | buildwright roles apply -     # or pipe it straight in
buildwright roles set worker=remote/zai-glm-flash   # direct form, no proposal
```

`apply` consumes debrief's output verbatim: only the `+ BW_ROLE_<ROLE>=<model>`
lines are candidates (a `-` line can never un-apply), the role and model id are
validated against the registry, and the `why run` / `why bench` evidence is
shown **before** the confirmation prompt. On approval it rewrites `.env`
line-preserving and atomic. Unknown model ids are refused with the known ones —
add them to `models.yaml` first. Re-applying an applied proposal is a no-op;
declining writes nothing; refusals exit 2, declines exit 0.

## Local and remote models

The whole registry speaks **OpenAI-compatible** (`models.yaml`):

- **local/qwen3** → Ollama at `localhost:11434/v1`
- **local/llamacpp** → `llama-server` at `localhost:8080/v1` (your GGUF)
- **remote/gpt-4o-mini, gpt-4o** → OpenAI (key via `OPENAI_API_KEY`)
- **remote/claude-sonnet** → Anthropic's OpenAI-compat layer
- **remote/zai-glm-flash** → Z.ai / Zhipu GLM (key via `ZAI_API_KEY`) — small and
  cheap; a *coding plan* key needs the `/api/coding/paas/v4` base_url, otherwise
  inference fails with error 1113 while `/models` still lists fine
- **litellm/*** → via the LiteLLM proxy (see `docker-compose.yml`)

Registry resolution: `BW_MODELS_FILE` > project-local `./models.yaml` > the
`models.yaml` bundled with the package. Adding a model = adding 5 lines.
Reassigning one to an agent = changing a `BW_ROLE_*` in `.env`.

## Optional full stack (LiteLLM + Langfuse + Ollama)

With Docker, `docker compose up -d` brings up LiteLLM (routing/fallbacks),
Langfuse (traces) and Ollama. Langfuse keys show up in its admin UI; copy them
to `.env` and tracing turns itself on (without keys, the tracer is a no-op).

## Publishing to PyPI

Trusted publishing — no API tokens:

1. Create `github.com/jordimarsal/buildwright` and push `main`.
2. On pypi.org: *Add a pending publisher* → owner `jordimarsal`, repo
   `buildwright`, workflow `release.yml`, environment `pypi`.
3. `git tag v0.1.0 && git push --tags` → the workflow runs `uv build` and
   publishes.

## Harness runtime

In a project initialized with [harness](https://github.com/jordimarsal/harness):

```bash
buildwright harness status                          # board + planned routing (read-only)
buildwright harness run                             # the feature queue (see below)
buildwright harness run --feature f3_dashboard      # specific feature
buildwright harness run --features 3                # up to 3 features this invocation
buildwright harness run --auto                      # unattended: auto-approve spec/completion gates,
                                                   # cover all runnable features; stop only at parks
buildwright harness approve "lgtm"                  # resume a parked gate: approve
buildwright harness reject  "add tests for R1"      # resume a parked gate: reject
```

- `status` parses and schema-validates `harness/feature_list.json` (protocol v1)
  and shows the board plus which model each role would use.
- `run` is **the feature queue** (phase 3) — the graph *is* the leader. A
  `pending` feature gets its spec authored first (spec-author writes
  `harness/specs/<name>/{requirements,design,tasks}.md`, board flips to
  `spec_ready`) and stops at a **spec gate**: you read the trio and
  `approve` (→ `in_progress`, implementation starts) or `reject` with comments
  (→ the spec-author reworks; two rejections in a row park the feature). An
  `in_progress` feature skips straight to implementation. After `finalize` the
  queue picks the next `pending` feature — up to `--features N` per invocation,
  one `in_progress` at a time. One feature runs batch after batch inside an
  isolated **git worktree**
  (`.buildwright/`, locally excluded), each batch being the next pending slice of
  `tasks.md` (capped at 4, harness discipline):

  ```
  spec_phase → spec_gate ⏈ → implement_batch → verify → init_gate → advance_batch
              → reviewer → traceability_gate → audit_gate → completion_gate ⏈ → finalize
  ```

  - **verify** re-reads `tasks.md` and diffs the worktree — a chat claim is not
    evidence. Nothing written = a **stall**: the same batch is re-dispatched with
    `Nothing was written: …`; two stalls in a row start a **fresh** agent
    session; a batch that makes no progress across 4 dispatches is **parked**.
  - **hard gates** run the scripts this protocol already has (`init.sh` must end
    `[OK]`, `check-traceability.py`, and `audit-security.sh` / `bench.sh` for
    standard/strict). A failing gate feeds its log back to the implementer and
    loops back; 3 consecutive failures park the feature.
  - **gauntlet** (module installed): G1 runs `harness/tools/gauntlet.sh`
    mechanically; G2 (adversarial) + G3 (maintainability) are one reviewer-model
    pass with a structured verdict; G4 writes
    `harness/progress/gauntlet_<name>.md` with the four PASS lines. A reject
    feeds the findings back to the implementer and the gauntlet re-runs from G1.
    Without the module the node is skipped.
  - the **reviewer** issues a structured `APPROVED` / `CHANGES_REQUESTED` verdict
    written to `harness/progress/review_<name>.md`; two rejections in a row park.

  All cycle counters (`max_batch_attempts`, `max_gate_cycles`,
  `max_review_rounds`) count **consecutive** failures and reset on any progress
  (a completed batch resets the batch/gate counters, an `APPROVED` verdict resets
  `review_rounds`). So a human `reject` at the completion gate that sends the
  feature back to the implementer can loop as many times as you ask it to — it
  never trips a cap that was counting an earlier, unrelated streak.
  - **completion_gate** is a human gate: the loop `interrupt()`s and parks, with
    state persisted in a sqlite checkpointer (`.buildwright/checkpoints.sqlite`)
    so it survives restarts. `approve` **merges to main**, writes
    `harness/specs/<name>/APPROVAL`, flips status to `done`, and appends the
    `retro:` line to `history.md`; `reject` turns the feature back to the
    implementer with your comments. On approval the feature's worktree is
    removed and its merged branch deleted — a re-run starts fresh off `main`.
  - **cost feedback (phase 4)**: when your `models.yaml` declares
    `input_price` / `output_price` (USD per million tokens), every agent call
    is priced and the finalize retro line reports the feature's spend:
    `retro: 1 dispatches · 0 stalls · 0 restarts · $0.0123`. Unpriced models
    never report cost.
- Command allowlist defaults are built in; extend or retime via an optional
  project-owned `harness/runtime.yaml` (also `max_batch_attempts`,
  `max_gate_cycles`, `max_review_rounds`):

```yaml
extra_allowed_commands:
  - terraform plan
command_timeout_s: 300
max_gate_cycles: 3
```

The unattended multi-phase design lives in
`docs/specs/2026-10-27-harness-runtime-design.md`.

## Agent economics (who burned the tokens)

The run already records everything; nobody totals it. `bw economics` aggregates a
run's Langfuse observations per **feature × role × model** — tokens in/out, cost in
$, wall time — and joins the completion-gate verdict from the episode logs.

```bash
bw economics --run <run-id>              # human table to stdout
bw economics --run <run-id> --json       # machine artifact → central debrief tree
bw economics --run <run-id> --feature auth --json /tmp/auth.json
```

Exit codes: `0` report written · `1` no observations for the run · `65` Langfuse not
configured (keys absent — nothing to read, never a fake report).

Rules the report keeps (spec `2026-11-15-agent-economics-design.md`):

- **Prices come from LiteLLM's table**, never a home-made one. A model missing from
  the table → cost cell `?` — a number without provenance is worse than a gap.
- **Cost is per-call summed, never extrapolated**: retries, failed calls and the
  gate's review passes all count. An episode that died costs what it burned.
- **The artifact carries a receipt header** — tool version, host, price source, run
  id, timestamp — so a future reader can cite it (the same reason debrief's evidence
  packs exist). Example: [`docs/examples/economics-artifact.json`](docs/examples/economics-artifact.json).
- **No budget enforcement, no auto-switching.** v1 reports only. Deciding to switch
  routing on cost is a gate policy decision (harness), not a reporting one.

Debrief citation: the artifact lands in the central debrief tree, so a future
`routing.propose` enrichment could read it as evidence ("this role's reviewer pass
cost $0.006 on model X") — it is written, not yet read by that tool.

## Tests

```bash
uv run pytest        # offline: pydantic-ai's TestModel, zero network
```

## Anti-mess rules

1. Everything speaks OpenAI protocol; PydanticAI never imports litellm.
2. One agent = one node = one job. No agents inside agents.
3. Tracing registered exactly once (`observability.py`); never scattered.
4. Offline evals in CI rule; Langfuse is production monitoring.
5. Each piece joins when it has a real trigger (fallbacks→LiteLLM,
   non-linear flow→LangGraph is already in).

## Changelog

Release history lives in [CHANGELOG.md](CHANGELOG.md).
