# swarm

An adaptive multi-agent **swarm CLI** written in [Blood](https://github.com/anomalyco/blood),
running on **OpenAI-compatible APIs**. [Adaption Labs](https://adaptionlabs.ai) is the
first supported provider.

You give `swarm` a task in plain language. A strong **planner model** breaks the task
into specialized worker prompts, the workers run **in parallel** on cheap, fast models,
and a **synthesizer** merges their outputs into a single final answer — with an optional
critical-review round on top. Everything is logged to an append-only event log so each
run can be inspected and replayed afterwards.

```mermaid
flowchart TD
    T["Task"] --> PL["Planner (strong model)"]
    PL --> Q{"simple task?"}
    Q -->|"yes"| W1["1 worker"]
    Q -->|"no"| WN["N workers in parallel (capped by --max-workers, per-worker timeout and retries)"]
    W1 --> SY["Synthesizer"]
    WN --> SY
    SY --> R{"review enabled?"}
    R -->|"yes"| RV["Critical review"]
    R -->|"no"| FA["Final answer"]
    RV --> FA

    PL -. "writes events" .-> LG["events.jsonl and run logs (runs/timestamp/)"]
    W1 -.-> LG
    WN -.-> LG
    SY -.-> LG
    RV -.-> LG

    PL -. "every LLM call" .-> PX["Local proxy (127.0.0.1:8787, TLS 1.2 pinned)"]
    PX --> API["Adaption Labs API (OpenAI-compatible, TLS 1.2 only)"]
```

## How it works

1. **Planner** (default model `glm-5.2`, 8,000 max tokens) analyses the task and returns
   a JSON plan: `complexity`, a list of `workers` (`role`, `prompt`, `model`) and whether
   a `review` pass is warranted. The planner assigns each worker a fast, cheap model from
   `deepseek-v4.1-flash-1017` and `qwen4-35b-a3b`. The parser is deliberately tolerant —
   it extracts the first `{...}` block, strips ```` ```json ```` fences and trailing
   commas — and then normalizes the result: unknown or missing models fall back to
   `deepseek-v4.1-flash-1017`, as does `glm-5.3-flash` when picked by the planner (it was
   removed from the defaults after hitting the 180 s worker timeout in the test run, and
   remains available via `--worker-model glm-5.3-flash`), missing roles become `worker-N`,
   missing prompts fall back to the original task, and the worker count is capped at
   `--max-workers`. If the planner's JSON is unrecoverable (or the planner itself fails
   after retries), a **fallback plan** with a single worker carrying the original task is
   used, flagged as such in the plan and the event log.
2. **Workers** run concurrently under structured concurrency (`std.tasks.for_n_bounded`),
   each with its own timeout (default 180 s), 16,000 max tokens, and exponential-backoff
   retries (4 attempts) on HTTP 429, 5xx, timeouts and transport errors. One worker
   failing or timing out never takes the others down; if *all* workers fail, the command
   exits with a clear error. Reasoning-style models that return `content: null` with the
   text in `reasoning_content` are handled transparently.
3. **Synthesizer** (default model `glm-5.2`) combines the successful worker outputs into
   one answer, written in the language of the task. With a single worker and `review:
   false`, the worker's output passes through unchanged to save tokens (the
   `synthesis_finished` event is recorded with `passthrough: true`).
4. **Critical review** (optional, when the plan says `review: true`) runs a second pass
   that points out gaps and produces the revised final answer.

Once at least one worker has succeeded, its work is not thrown away. If synthesis still
fails after retries, the answer is the successful worker outputs concatenated (the review
is skipped); if only the review fails, the answer is the synthesis draft. Either way the
answer starts with a warning, `final.md` and `usage.json` are written, `events.jsonl`
records `synthesis_failed` or `review_failed`, `run_finished` has status `degraded`, the
`--json` report carries a `warning` field, and the exit code is 0.

Each completion may take up to 310 s to start answering (the proxy gives up at 300 s),
and no new retry starts once a stage has already spent 600 s. Workers are also bounded by
`--worker-timeout`.

## Why Blood?

[Blood](https://github.com/anomalyco/blood) is a new systems language, and it fits this
tool unusually well:

- **Structured concurrency.** Worker fan-out uses bounded task groups with per-task
  timeouts — a hung worker is cut off by its timeout and fan-out is capped at compile
  time, so runaway behaviour shows up as an ordinary error instead of a production
  incident.
- **Effects and capabilities.** The engine declares what it needs (`needs {
  swarm.Provider }`, `std.sys.Fs`, `http.Client`, ...); the CLI wires real or fake
  implementations at the composition root, and `package.blood` grants capabilities
  explicitly. Swapping the network provider for the offline `FakeProvider` in tests is a
  one-line change at the top level.
- **Static typing with derived JSON codecs.** `Plan`, `WorkerSpec`, `CompletionRequest`,
  `Usage`, `Event` are plain structs with `@derive(std.Json)` — the wire format and the
  event log are typed end to end.
- **Built-in tests.** `test "..." { }` blocks run with `blood test`, no extra harness.
- **Native binaries.** The CLI compiles through LLVM/clang to a single native executable
  — one binary to build and ship, with no interpreter or VM to install.

Honest caveat: **Blood is pre-alpha** (this project targets 0.0.28). The language and its
standard library are still evolving, so expect occasional breakage when upgrading the
toolchain.

## Acknowledgements

The design takes several ideas from [t3code](https://github.com/pingdotgg/t3code), the
TypeScript coding agent by [ping.gg](https://ping.gg):

- a **pluggable provider** service (`swarm.Provider`, with an HTTP implementation for
  Adaption Labs and an in-memory `Fake` for offline tests), in the spirit of t3code's
  provider host and adapters;
- **typed contracts** for everything that crosses a boundary, similar to t3code's
  `packages/contracts`;
- an **append-only event log per run** (`events.jsonl`), like t3code's event-sink design,
  with durable projections in `plan.json`, `final.md` and `usage.json`;
- **propagated session identifiers** — every event carries `session_id`, `thread_id` and
  `run_id`, analogous to t3code's thread IDs;
- a scripted **fake provider** so the whole flow runs in tests without network access.

No code was copied from t3code; these are architectural ideas re-implemented in Blood.
Many thanks to both the t3code and the Blood teams.

## Requirements

- **Blood 0.0.28** — install with the official installer (puts `blood` in `~/.blood/bin`):

  ```sh
  curl -fsSL https://blood-lang.org/install.sh | sh
  export PATH="$HOME/.blood/bin:$PATH"
  ```

- **clang** (16 or newer) — Blood lowers to LLVM and uses clang as the system linker.
- **python3** — only for the local TLS proxy (standard library only, no pip packages).

## Building and installing

The package lock (`package.lock`) is committed, so dependencies resolve reproducibly:

```sh
git clone https://github.com/flaviomartil/swarm.git
cd swarm
blood pkg lock   # only needed if package.lock is missing or you changed package.blood
blood check      # types / ownership checks
blood test       # 57 offline tests, no network required
./install.sh     # builds the release binary and installs the proxy
```

`install.sh` is a POSIX script that:

- runs `blood build --release swarm.main -o ~/.local/bin/swarm`;
- copies `proxy/adaption_proxy.py` and `proxy/swarm-proxy.service` to
  `~/.local/share/swarm/proxy/` — the location the binary looks for the proxy;
- prints the remaining setup steps (PATH and API key).

Make sure `~/.local/bin` is on your `PATH`, then authenticate (see below) and run
`swarm --help`.

## Usage

```
swarm "your task"                run a task (quote it)
swarm -f task.md                 read the task from a file (also --task-file, --file)
swarm -f -                       read the task from stdin
swarm proxy start                start the local proxy (127.0.0.1:8787)
swarm proxy stop                 stop the local proxy
swarm proxy status               check the proxy (exit 1 when stopped)
swarm -h | --help                show usage
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `-f`, `--task-file F` | — | Read the task from file `F`, or from stdin when `F` is `-` |
| `--context F` | — | Attach file `F` as context (repeatable, also `--context-file`) |
| `--max-workers N` | `6` | Maximum number of parallel workers |
| `--worker-timeout N` | `180` | Per-worker timeout in seconds |
| `--planner-model M` | `glm-5.2` | Model used by the planner |
| `--worker-model M` | — | Force this model on every worker (only way to run workers on `glm-5.3-flash`) |
| `--synth-model M` | `glm-5.2` | Model used by the synthesizer |
| `--dry-run` | off | Run only the planner and print the plan |
| `--json` | off | Print only JSON on stdout (plan, answer, usage, ids, log dir) |

Examples:

```sh
# A full run: plan, 3 parallel workers, synthesis
swarm "compare 3 cache approaches for a Node API and recommend one"

# Same, but the task comes from a file, with tighter limits
swarm -f task.md --max-workers 4 --worker-timeout 240

# Large inputs: task from stdin, one context file per area
cat task.md | swarm -f - --context home.txt --context login.txt

# Inspect what the planner would do, without spending worker tokens
swarm --dry-run "propose a schema for this REST API"

# Machine-readable output: plan, answer, usage and ids as JSON on stdout
swarm --json "compare 3 cache approaches for a Node API" > report.json

# Force every worker onto one model, ignoring the planner's picks
swarm --worker-model deepseek-v4.1-flash-1017 "propose a schema for this REST API"
```

### Context files

`--context` keeps large material (page captures, logs, source files) out of the command
line and out of the final stages:

| Stage | What it receives |
| --- | --- |
| Planner | the task, plus each file's name, size and first 400 bytes |
| Workers | the task and the full content of **every** file |
| Synthesizer and review | the task and the file names only |

Only the file name (no directories) is sent to the API; repeated names get `#2`, `#3`. Text pasted into the task itself
(positional or `-f`) is sent to every stage, so put bulky material in `--context`.
`--context` does not accept `-`: stdin is reserved for the task.

## Configuration

Everything is configured through environment variables; there is no config file for the
CLI itself.

| Variable | Purpose |
| --- | --- |
| `ADAPTION_API_KEY` | API key sent as `Authorization: Bearer ...`. If unset or empty, the key is read (and trimmed) from `~/.config/adaption/api_key`. Never printed, logged or written anywhere. |
| `SWARM_BASE_URL` | Base URL of the OpenAI-compatible API. Defaults to `http://127.0.0.1:8787/api/v1` (the local proxy). Set it to `https://api.prod.adaptionlabs.ai/api/v1` to talk to Adaption directly (see below). |
| `SWARM_PROXY_PORT` | Port the local proxy listens on. Defaults to `8787`. Only used when the proxy is started manually or via the systemd unit; the CLI itself talks to `SWARM_BASE_URL`. |

Without a key, any task command fails fast with a clear message and a non-zero exit code.

## The local TLS proxy (and how to remove it)

The Adaption Labs API currently accepts **only TLS 1.2** connections, while Blood's HTTP
client (`pkg/http` + `pkg/tls` via `tls.awslc`) speaks **only TLS 1.3**. The handshake
simply cannot happen without a middleman — this is tracked upstream as
[anomalyco/blood#177 — TLS 1.2 client support](https://github.com/anomalyco/blood/issues/177).

`proxy/adaption_proxy.py` is that middleman, in dependency-free Python 3 stdlib:

- listens **only on `127.0.0.1`** (port `8787`, or `--port` / `SWARM_PROXY_PORT`);
- forwards everything to `https://api.prod.adaptionlabs.ai` with **TLS 1.2 pinned**
  (`ssl.create_default_context()` + `http.client.HTTPSConnection`);
- rewrites the `Host` header, passes `Authorization` through untouched, streams response
  bodies (chunked or by length), and applies 15 s connect / 300 s read timeouts;
- answers `GET /__health` with `{"status":"ok",...}` without touching the upstream;
- logs only method, path, status and latency to `proxy/proxy.log` — **never** the
  `Authorization` header or your API key.

The CLI manages the proxy automatically: when `SWARM_BASE_URL` points at the local
proxy, `swarm` pings `/__health` before a run and, if needed, spawns
`~/.local/share/swarm/proxy/adaption_proxy.py` in the background (pidfile at
`~/.local/share/swarm/proxy.pid`), waiting up to 5 s for the health check. `swarm proxy
start|stop|status` give you manual control, and `proxy/swarm-proxy.service` is an
optional `systemctl --user` unit — but none of it is required for day-to-day use.

**Removing the proxy.** As soon as Adaption Labs enables TLS 1.3, or Blood gains a TLS
1.2 client, the proxy becomes unnecessary. Point the CLI straight at the API:

```sh
export SWARM_BASE_URL=https://api.prod.adaptionlabs.ai/api/v1
```

When the base URL is not the local proxy, `swarm` skips the auto-start and health checks
entirely.

## Run logs and events

Every run creates a directory under `~/.local/share/swarm/runs/<YYYYMMDD-HHMMSS>[-N]/`:

```
runs/20261230-143012/
├── plan.json            # the validated plan (with its fallback flag)
├── events.jsonl         # append-only event log, one JSON event per line
├── workers/
│   ├── 01-cache-researcher.md
│   ├── 02-redis-analyst.md
│   └── 03-ops-reviewer.md
├── final.md             # the final answer
└── usage.json           # per-call usage and totals
```

`events.jsonl` records `run_started`, `plan_created`, `worker_started`,
`worker_finished` / `worker_failed`, `synthesis_started`, `synthesis_finished` /
`synthesis_failed`, `review_started`, `review_finished` / `review_failed` /
`review_skipped` and `run_finished`. Every event carries the run's
`session_id`, `thread_id` and `run_id` plus an RFC 3339 timestamp, which makes a run easy
to trace, diff or replay.

`usage.json` breaks usage down per call — stage, model, prompt/completion/total tokens,
attempts and duration — and totals it up. `cost` is always `null`: the API does not
report per-call cost. A one-line summary (workers ok/total, elapsed time, tokens, cost
n/a, log directory) is printed to stderr; the final answer goes to stdout in plain text,
or as part of the JSON report with `--json`. `--dry-run` writes `plan.json`,
`events.jsonl` and `usage.json` without running any worker.

## A real run

Task: *"compare 3 abordagens de cache para uma API Node e recomende uma"* (compare 3
cache approaches for a Node API and recommend one).

The planner judged it a task of **medium** complexity and spawned **3 workers in parallel**:
`glm-5.3-flash`, `qwen4-35b-a3b` and `deepseek-v4.1-flash-1017`. The run finished in
**273 s** using **18,681 tokens** (cost not reported by the API). One worker —
`glm-5.3-flash` — hit the 180 s worker timeout, but the run carried on: the synthesizer
combined the two successful outputs and the final answer recommended a **distributed
cache backed by Redis**. This is the resilience model in action: partial worker failure
degrades the answer, it doesn't kill the run.

> **Note:** this run predates a defaults change — the `glm-5.3-flash` worker above hit
> the 180 s worker timeout, so `glm-5.3-flash` was removed from the default worker
> models and the planner now recommends only `deepseek-v4.1-flash-1017` and
> `qwen4-35b-a3b`. It remains available for workers via `--worker-model glm-5.3-flash`.

## Limitations

- **No token streaming.** Response bodies are read whole per call; the proxy streams to
  the client, but `swarm` waits for the complete response before synthesizing.
- **No cost data.** `cost` is always `null` — the API does not return it.
- **`swarm proxy stop`** sends `SIGTERM` to the PID recorded in the pidfile. If the proxy
  was started by another manager (e.g. the systemd user unit), stop it with that manager
  instead.
- **Worker count is planner-driven.** The effective number of workers comes from the
  planner and is only capped by `--max-workers`; Blood's own `for_n_bounded` ceiling
  (64) also applies.
- **Prompts are in Brazilian Portuguese.** The planner/worker/synthesizer system prompts
  are written in PT-BR; final answers follow the language of your task.

## Testing

```sh
blood test
```

**57/57 tests pass, fully offline**: planner JSON parsing and repair, worker-model
normalization (`glm-5.3-flash` from the planner falls back to the default; explicit
`--worker-model` overrides win, including in dry-run), the
`content` → `reasoning_content` fallback (via an HTTP stub), worker capping, complete
engine flows with the `FakeProvider` (simple, multi-worker, review, retries, failures,
context separation, synthesis and review fallbacks,
dry-run), `events.jsonl` verification, CLI parsing and the log/proxy utilities.

## License

[MIT](LICENSE) — Copyright (c) 2026 Flavio Martil.

---

## Resumo em português (PT-BR)

O **swarm** é um CLI de orquestração multi-agente escrito em
[Blood](https://github.com/anomalyco/blood) sobre APIs compatíveis com OpenAI — a
[Adaption Labs](https://adaptionlabs.ai) é o primeiro provider suportado. Um modelo
planejador (forte) divide a tarefa em workers especializados que rodam em paralelo com
timeout e retries; um sintetizador junta as saídas numa resposta final, com revisão
crítica opcional. Tudo é gravado num log de eventos append-only por execução
(`~/.local/share/swarm/runs/<timestamp>/`), com IDs de sessão/thread/execução.

O proxy local existe porque a API da Adaption aceita apenas **TLS 1.2** e o TLS do Blood
fala apenas **TLS 1.3** (ver [blood#177](https://github.com/anomalyco/blood/issues/177)).
O proxy (Python 3 stdlib, só em `127.0.0.1:8787`) encadeia os dois; se a incompatibilidade
sumir, basta apontar `SWARM_BASE_URL` para `https://api.prod.adaptionlabs.ai/api/v1`.

Para compilar e instalar: instale o Blood 0.0.28
(`curl -fsSL https://blood-lang.org/install.sh | sh`), depois `blood check`, `blood test`
(57/57, offline) e `./install.sh`, que compila com
`blood build --release swarm.main -o ~/.local/bin/swarm` e instala o proxy em
`~/.local/share/swarm/proxy/`. Autenticação via `ADAPTION_API_KEY` ou
`~/.config/adaption/api_key`. Licença MIT.
