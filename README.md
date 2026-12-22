# Nexus

> A multi-agent system that reviews pull requests, scores sprint delivery risk, writes standups, and keeps documentation current — built as a LangGraph state machine on a crash-recoverable Redis queue.

[![CI](https://github.com/dhruvikaabansal/nexus/actions/workflows/ci.yml/badge.svg)](https://github.com/dhruvikaabansal/nexus/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue)](https://python.org)
[![LangGraph](https://img.shields.io/badge/LangGraph-0.2-green)](https://github.com/langchain-ai/langgraph)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688)](https://fastapi.tiangolo.com)
[![License](https://img.shields.io/badge/License-MIT-yellow)](LICENSE)

---

## Try it in two minutes

No GitHub App, no Slack workspace, no ngrok tunnel. Demo mode runs the real
agents against a fixture repository and captures every outbound message to a
live dashboard.

```bash
git clone https://github.com/dhruvikaabansal/nexus.git
cd nexus
cp .env.example .env          # add a free Groq key from console.groq.com
docker compose up --build
```

Open **http://localhost:8000/dashboard** and press *Simulate PR opened*.

You will watch four agents pick up the job, call GitHub tools, reason about a
pull request that introduces a SQL injection, post a review, and escalate to a
Slack alert once sprint risk crosses the threshold.

Prefer the terminal?

```bash
python demo.py --scenario all
```

---

## What it does

Nexus watches a repository and reacts to what happens in it.

| Trigger | Agent | Output |
|---|---|---|
| PR opened | **PR Reviewer** | Reads the diff, surrounding files and project conventions, and writes a review that is posted to GitHub and summarised in Slack |
| After every review | **Risk Analyzer** | Scores sprint delivery risk 1–10 from the PR backlog and commit velocity |
| Risk ≥ 7 | **Risk Alert** | Pages the team in Slack with specific blockers and recommended actions |
| PR merged | **Doc Generator** | Writes a changelog entry and the documentation delta |
| Daily, 09:00 | **Standup Writer** | Summarises what shipped, what's in flight, and what's blocked |

The schedule is owned by the watchdog rather than an external cron: it checks
the clock each cycle and enqueues one standup per repo per day, with the
"already ran today" marker in Redis so a restart doesn't double-post. Off by
default — set `STANDUP_ENABLED=true` and `STANDUP_REPOS`.

The PR Reviewer keeps long-term memory per developer in Redis, so a repeated
mistake is flagged as a pattern rather than reported fresh each time.

---

## Architecture

```
   GitHub webhook (HMAC-SHA256 verified)
             │
             ▼
      ┌──────────────┐        ┌────────────────────────────────────┐
      │   FastAPI    │───────▶│              Redis                  │
      │  :8000       │        │  main → processing → done           │
      │  + dashboard │◀───────│  delayed (retry)   dead letter      │
      └──────────────┘        │  agent memory      event stream     │
                              └───────────────┬────────────────────┘
                                              │
                        ┌─────────────────────┴──────────────────┐
                        │  Worker              Watchdog           │
                        │  runs the graph      recovers failures  │
                        └─────────────────────┬──────────────────┘
                                              ▼
                                    LangGraph state machine
```

### The graph

```
START
  │
  ▼
orchestrator ──[unknown event]──────────────────────────┐
  │                                                      │
  ├──[pr_opened]──▶ pr_review ──[failed]─────────────────┤
  │                     │                                │
  │                 [ok] ▼                               │
  │                 risk_analyzer                        │
  │                     │                                │
  │          ┌──────────┴──────────┐                     │
  │     [score ≥ 7]           [score < 7]                │
  │          │                     │                     │
  │          ▼                     │                     │
  │      risk_alert ───────────────┤                     │
  │                                │                     │
  ├──[pr_merged]──▶ doc_generator ─┤                     │
  │                                │                     │
  └──[standup]────▶ standup ───────┤                     │
                                   ▼                     ▼
                                 complete ─────────────▶ END
```

The branch after `risk_analyzer` is the point of the design: **one agent's
output decides whether another node runs.** That decision lives on a graph
edge, not inside a prompt — so the threshold at which Nexus interrupts a human
is deterministic, greppable, and unit-tested rather than something the model
may or may not choose to do.

---

## Tech stack

| Layer | Choice | Why |
|---|---|---|
| Orchestration | LangGraph | Conditional routing between agents as a real state machine |
| Agents | LangChain tool-calling agents | Native multi-argument tool calls (see the note below) |
| LLM | Groq — `openai/gpt-oss-120b` | Fast enough that a full review finishes inside a webhook's patience, and free to run |
| Structured output | Pydantic + `with_structured_output` | Risk scores are validated integers, not parsed prose |
| Queue | Redis `BRPOPLPUSH` | At-least-once delivery with crash recovery |
| API | FastAPI | Async webhook receiver with HMAC verification |
| Observability | Custom event bus + LangSmith | Live dashboard for humans, full traces for debugging |
| Tests | pytest + fakeredis | 178 tests, no service containers required |

---

## Reliability

The queue is the part of this system that has to be right, so here is exactly
what it guarantees.

```
Normal:          main → processing → agents run → done
Worker crashes:  main → processing → [worker dies] → watchdog requeues after timeout
Job fails:       main → processing → delayed (60s → 120s → 240s) → main
Keeps failing:   → dead letter queue → Slack alert → manual review
Redelivery:      idempotency key hit → skipped, no duplicate review
```

**Guarantees**

- **At-least-once delivery.** `BRPOPLPUSH` moves a job to the processing queue
  atomically, so a job is never in flight without also being recorded.
- **Crash recovery.** The watchdog measures how long a job has been *held by a
  worker* and requeues anything past the timeout.
- **One delivery per job.** Each outbound message is claimed in Redis with
  `SET NX` before it is sent, and a finished review is kept under its job ID.
  A job that fails late can be retried without paying for the review again or
  posting it twice.
- **Idempotency.** Job IDs derive from GitHub's delivery ID, so a redelivered
  webhook is recognised as the same work and skipped.
- **Non-blocking backoff.** Failed jobs go into a Redis sorted set scored by
  ready-at time. The worker moves straight on to the next job.
- **Dead letter queue.** After three attempts a job is parked and the team is
  told, rather than retried forever in silence.

---

## Notable engineering decisions

**Tool-calling agents, not ReAct.**
ReAct serialises a tool invocation as a single free-text `Action Input`
string. Every GitHub tool here needs at least two arguments —
`repo_full_name` *and* `pr_number` — which ReAct cannot express. Native tool
calling passes a real JSON object, so multi-argument tools work and the model
is no longer coaxed into emitting a fragile text format.

**Risk scores come from structured output, not keyword counting.**
An earlier version derived the score by counting occurrences of "critical" and
"security" in the review text. That scored the sentence *"no critical security
issues found"* as 8/10 and paged the team about a clean PR. Binding a Pydantic
schema to the model makes the score a validated judgement.

**Agents write, code delivers.**
The reviewer used to post its own review through a tool. When the model stopped
early, the job was marked complete with nothing posted. Agents now only hold
read tools. The graph node posts what they wrote, and an empty answer fails the
job so that it is retried.

**A failed score is an error, not a default.**
When the scorer was rate limited it returned a neutral 5, which quietly
swallowed an alert the analysis had called for. It now raises, and the retry
picks up from the finished review.

**Two models, two budgets.**
Groq limits tokens per minute for each model. The agents use `GROQ_MODEL`, and
turning prose into a validated score runs on the smaller `GROQ_FAST_MODEL`.

**Files read from GitHub are cached.**
Every review reads the README for conventions. `get_repo_file` is cache-aside in
Redis with a five-minute TTL, and carries on without the cache if Redis is down.

**GitHub calls are offloaded to a thread.**
PyGithub is synchronous and socket-blocking. Called directly from an async
agent it stalls the event loop — the API stops answering health checks while a
review runs. Every call goes through `asyncio.to_thread`.

**The watchdog measures pickup time, not enqueue time.**
Comparing against enqueue time meant a job that had merely *waited* behind a
busy queue was declared stuck the instant a worker claimed it, and requeued
while it was actively being processed. Duplicate reviews, under exactly the
load where duplication hurts most.

**Retries do not sleep in the worker.**
An inline `asyncio.sleep(60 * 2**n)` parks the whole consumer for up to four
minutes over one bad job while healthy jobs queue behind it. The delayed set
plus watchdog promotion decouples backoff from throughput.

**Trace callbacks go through the invocation config.**
LangChain treats callbacks passed to a chain's constructor as *local* — they
fire for the chain but are never inherited by child runs. Passing them in the
config is what makes tool calls visible to the dashboard.

---

## Running it for real

### 1. Configure

```bash
cp .env.example .env
```

| Variable | Required | Notes |
|---|---|---|
| `GROQ_API_KEY` | always | Free at [console.groq.com](https://console.groq.com) |
| `DEMO_MODE` | — | `true` for fixtures, `false` for live |
| `GITHUB_TOKEN` | live only | PAT with `repo` scope |
| `GITHUB_WEBHOOK_SECRET` | for webhooks | `openssl rand -hex 32` |
| `NEXUS_API_KEY` | live only | Sent as `X-API-Key` to `/trigger/*` and `/api/demo/*`. Without it they are disabled in live mode |
| `SLACK_BOT_TOKEN` | optional | Bot token with `chat:write`. Without it, messages appear on the dashboard but are not delivered |
| `SLACK_CHANNEL_ID` | with Slack | Target channel |
| `LANGCHAIN_API_KEY` | optional | Enables LangSmith traces |

### 2. Start

```bash
docker compose up --build
```

Brings up `redis`, `nexus-api` (:8000), `nexus-worker`, and `nexus-watchdog`.

### 3. Point GitHub at it

```bash
ngrok http 8000
```

Repo → Settings → Webhooks → Add webhook:

- **Payload URL** `https://<your-ngrok-url>/webhook/github`
- **Content type** `application/json`
- **Secret** same as `GITHUB_WEBHOOK_SECRET`
- **Events** Pull requests

### 4. Watch

```bash
docker compose logs -f nexus-worker
```

Or open the dashboard at `/dashboard`. With LangSmith configured, full agent
traces appear at [smith.langchain.com](https://smith.langchain.com) under the
project `nexus`.

---

## API

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/dashboard` | Live agent console |
| `GET` | `/health` | Redis status and queue depths |
| `POST` | `/webhook/github` | GitHub webhook receiver |
| `POST` | `/trigger/review?repo=&pr_number=` | Review a specific PR on demand |
| `POST` | `/trigger/standup?repo=` | Run the standup now |
| `GET` | `/api/state` | Events, queues, and outbox as JSON |
| `GET` | `/api/stream` | Server-sent event stream |
| `GET` | `/api/graph` | Mermaid source for the compiled graph |
| `POST` | `/api/demo/trigger` | Fire a pipeline run from the dashboard |
| `POST` | `/api/demo/reset` | Clear the event log and outbox |
| `GET` | `/info` | Name, model, and mode |
| `GET` | `/docs` | Swagger UI |

---

## Conventions

Nexus reads this section when reviewing pull requests against this repository,
so it is enforced rather than aspirational.

- **All SQL must use parameterised queries.** No string concatenation or
  f-strings in a query, ever.
- **Secrets come from the environment**, never the source tree.
- **Every endpoint that mutates data requires an auth dependency.**
- **Every tool exposed to an agent needs a docstring** describing its purpose
  and each argument — the docstring is the only description the model gets.
- **Bug fixes ship with a regression test** named after the bug.

---

## Does it actually find bugs?

Running is not the same as working. `evals/` holds ten pull requests — eight
with deliberately planted defects across security, correctness, and
performance, and two clean ones — and scores what the reviewer catches.

```bash
docker compose run --rm tools python -m evals.run_eval
```

```
  Recall   8/8 defects found (100%)
  Noise    0/2 clean PRs wrongly flagged as critical

  By evidence
    visible in diff        7/7
    needs project context  1/1
```

One run on `openai/gpt-oss-120b`. Ten small cases is a smoke test, not proof
that every bug will be caught, and a model's answers vary between runs. The
first run flagged both clean PRs. One cause was in the cases: they left out
their imports, and the reviewer was right to say so. The other was in the
scorer, which read "no security issues" as an alarm. Both are fixed, and only
the two clean PRs were run again.

Three things make the numbers mean something:

- **Clean pull requests are scored too.** Recall on its own is gamed by
  flagging every line; an agent nobody trusts because it cries wolf is worse
  than no agent. The noise figure is what catches that.
- **Scoring is deterministic**, not a second model grading the first. It is
  also conservative — a review that finds a defect in unexpected words counts
  as a miss, so the numbers are a floor.
- **Defects are split by whether the diff alone is enough.** Spotting
  concatenated SQL just needs the diff. Spotting a *missing* auth dependency
  needs the project's conventions and the ability to notice an absence. That
  second column is the honest measure of whether this is reviewing code or
  pattern-matching on it.

---

## Understanding the code

- [`RUNBOOK.md`](RUNBOOK.md) — getting it running, including against your own
  repository.

---

## Development

Everything runs in a container, so nothing needs installing on your machine —
and the Python version you happen to have doesn't matter.

```bash
docker compose run --rm tools pytest              # 178 tests
docker compose run --rm tools python doctor.py    # check every credential
docker compose run --rm tools ruff check .        # lint
docker compose run --rm tools pytest --cov=.      # with coverage
```

The suite runs entirely on `fakeredis` and a scripted chat model, so it needs
no network, no Redis, and no API key. Integration tests drive the real
`AgentExecutor` and the real tools, substituting only the model — the wiring
between agent, prompt, and tool signature is exactly where the interesting
bugs live.

---

## Project structure

```
nexus/
├── main.py                   FastAPI app and lifecycle
├── config.py                 Pydantic settings
├── demo.py                   One-command demo runner
│
├── api/
│   ├── webhooks.py           GitHub receiver + HMAC verification
│   ├── dashboard.py          Dashboard API and SSE stream
│   └── static/dashboard.html Live agent console
│
├── graph/
│   ├── state.py              Shared pipeline state
│   └── nexus_graph.py        Nodes, routing, compiled graph
│
├── agents/
│   ├── llm.py                Model factory + agent scaffolding
│   ├── schemas.py            Structured outputs
│   ├── pr_reviewer.py
│   ├── risk_analyzer.py
│   ├── standup_writer.py
│   └── doc_generator.py
│
├── tools/
│   ├── github_tools.py       Async, thread-offloaded GitHub tools
│   ├── slack_tools.py
│   └── fixtures.py           Demo repository snapshot
│
├── workers/
│   ├── producer.py           Enqueue + job identity
│   ├── consumer.py           Worker loop
│   └── watchdog.py           Recovery + delayed retry promotion
│
├── memory/redis_store.py     Agent long-term memory
├── utils/events.py           Event bus feeding the dashboard
└── tests/                    178 tests
```

---

## License

MIT — see [LICENSE](LICENSE).
