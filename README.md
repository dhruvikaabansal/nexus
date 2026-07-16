# Nexus 🤖

> **Autonomous Engineering Intelligence Platform** — a multi-agent AI system that acts as a virtual senior engineer for your dev team.

[![Python](https://img.shields.io/badge/Python-3.12-blue)](https://python.org)
[![LangGraph](https://img.shields.io/badge/LangGraph-0.2-green)](https://github.com/langchain-ai/langgraph)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688)](https://fastapi.tiangolo.com)
[![Redis](https://img.shields.io/badge/Redis-7-red)](https://redis.io)
[![License](https://img.shields.io/badge/License-MIT-yellow)](LICENSE)

---

## What is Nexus?

Nexus watches your GitHub repository 24/7 and autonomously:

- **Reviews every PR** with context-aware feedback (bugs, security, architecture)
- **Analyzes sprint risk** after each PR event and alerts when delivery is at risk
- **Writes daily standups** automatically from commit + PR history
- **Generates docs** whenever a PR is merged

No config files. No predefined rules. The agents *reason* about your code.

---

## Architecture

```
GitHub Webhook
      │
      ▼
┌─────────────────┐      ┌──────────────────────────────────────┐
│   FastAPI        │      │           Redis                      │
│  Webhook Server  │─────▶│  Main Queue ──▶ Processing Queue     │
│  (Port 8000)     │      │  Dead Letter Queue  │  Agent Memory  │
└─────────────────┘      └──────────────────────────────────────┘
                                        │
                                        ▼
                          ┌─────────────────────────┐
                          │   LangGraph Orchestrator  │
                          └────────────┬────────────┘
                                       │
              ┌────────────────────────┼──────────────────────┐
              ▼                        ▼                       ▼
    ┌──────────────────┐   ┌────────────────────┐  ┌────────────────────┐
    │  PR Review Agent │   │ Risk Analyzer Agent │  │  Standup Agent     │
    │  (ReAct + Tools) │   │  (ReAct + Tools)   │  │  (ReAct + Tools)   │
    └──────────────────┘   └────────────────────┘  └────────────────────┘
              │                        │                       │
              └────────────────────────┴───────────────────────┘
                                       │
                                  Slack Channel
```

---

## Tech Stack

| Layer | Technology | Why |
|---|---|---|
| **Agent Framework** | LangChain + LangGraph | Multi-agent state machine with conditional routing |
| **LLM** | Claude 3.5 Sonnet (Anthropic) | Best-in-class reasoning for code review |
| **Tool Protocol** | MCP (Model Context Protocol) | Standardized tool access for GitHub, Slack |
| **Queue** | Redis (RPOPLPUSH pattern) | At-least-once delivery with crash recovery |
| **API** | FastAPI | Async webhook receiver with HMAC verification |
| **Observability** | LangSmith | Full agent trace — every thought, every tool call |
| **Containers** | Docker Compose | One command to run everything |

---

## Agent Details

### PR Review Agent
- **Trigger**: GitHub `pull_request` → `opened` webhook
- **Tools**: `get_pr_diff`, `get_pr_metadata`, `get_repo_file`, `post_pr_review_comment`
- **Memory**: Redis — recalls past reviews for the same developer for pattern detection
- **Output**: Structured review on GitHub + Slack summary

### Risk Analyzer Agent
- **Trigger**: After every PR review
- **Tools**: `get_open_prs`, `get_recent_commits`, `post_risk_alert_to_slack`
- **Output**: Risk score (1-10) + Slack alert if score ≥ 7

### Standup Writer Agent
- **Trigger**: Scheduled (daily at 9am via cron or `/trigger/standup`)
- **Tools**: `get_recent_commits`, `get_open_prs`
- **Output**: Yesterday / Today / Blockers summary posted to Slack

### Doc Generator Agent
- **Trigger**: GitHub `pull_request` → `closed` + `merged` webhook
- **Tools**: `get_pr_diff`, `get_pr_metadata`, `get_repo_file`
- **Output**: CHANGELOG entry + documentation update

---

## Reliability Architecture

```
Normal flow:       MAIN QUEUE → [agent picks up] → success → DONE
Crash mid-job:     MAIN QUEUE → PROCESSING QUEUE → [crash] → Watchdog detects →
                   PROCESSING QUEUE → MAIN QUEUE → retry
Max retries hit:   MAIN QUEUE → DEAD LETTER QUEUE → Slack alert → manual review
Duplicate event:   Idempotency check → skip (keyed by job_id in Redis)
```

**Guarantees:**
- At-least-once delivery (RPOPLPUSH + watchdog recovery)
- Idempotent processing (no duplicate reviews on retry)
- Exponential backoff (60s → 120s → 240s)
- Dead Letter Queue after 3 failures

---

## Quick Start

### Prerequisites
- Docker & Docker Compose
- GitHub account + repo
- Anthropic API key
- Slack workspace with a bot token

### 1. Clone and configure
```bash
git clone https://github.com/yourusername/nexus.git
cd nexus
cp .env.example .env
# Fill in your API keys in .env
```

### 2. Start everything
```bash
docker-compose up --build
```

This starts:
- `nexus-api` — FastAPI server on port 8000
- `nexus-worker` — Queue consumer (agent runner)
- `nexus-watchdog` — Failure recovery process
- `redis` — Queue + memory store

### 3. Expose webhook with ngrok (development)
```bash
ngrok http 8000
# Copy the HTTPS URL
```

### 4. Configure GitHub webhook
1. Go to your repo → Settings → Webhooks → Add webhook
2. **Payload URL**: `https://your-ngrok-url/webhook/github`
3. **Content type**: `application/json`
4. **Secret**: same as `GITHUB_WEBHOOK_SECRET` in `.env`
5. **Events**: Pull requests

### 5. Open a PR and watch Nexus work
```bash
# Watch the agent logs live
docker-compose logs -f nexus-worker
```

### 6. View LangSmith traces
Go to [smith.langchain.com](https://smith.langchain.com) → Project: `nexus`

You'll see every agent's reasoning chain, tool calls, and outputs.

---

## API Endpoints

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/` | Service info |
| `GET` | `/health` | Health check (Redis + API) |
| `POST` | `/webhook/github` | GitHub webhook receiver |
| `POST` | `/trigger/standup?repo=org/repo` | Manually trigger standup |
| `GET` | `/docs` | Swagger UI |

---

## Project Structure

```
nexus/
├── main.py                  # FastAPI app + lifecycle
├── config.py                # Pydantic settings
├── docker-compose.yml
├── Dockerfile
├── requirements.txt
│
├── api/
│   └── webhooks.py          # GitHub webhook handler
│
├── graph/
│   ├── state.py             # Shared LangGraph state (TypedDict)
│   └── nexus_graph.py       # Multi-agent graph definition
│
├── agents/
│   ├── pr_reviewer.py       # PR Review Agent (ReAct)
│   ├── risk_analyzer.py     # Risk Analyzer Agent (ReAct)
│   ├── standup_writer.py    # Standup Writer Agent (ReAct)
│   └── doc_generator.py     # Doc Generator Agent (ReAct)
│
├── tools/
│   ├── github_tools.py      # GitHub LangChain tools
│   └── slack_tools.py       # Slack LangChain tools
│
├── queue/
│   ├── producer.py          # Enqueue events to Redis
│   ├── consumer.py          # Worker: picks up + processes jobs
│   └── watchdog.py          # Recovery: requeues stuck jobs
│
└── memory/
    └── redis_store.py       # Agent long-term memory layer
```

---

## Key Design Decisions

**Why LangGraph over plain LangChain agents?**
LangGraph lets us define a proper state machine with conditional routing. The risk score from the PR Review Agent directly determines whether the Risk Analyzer fires a Slack alert — this kind of branching is clean in LangGraph but messy in a monolithic agent.

**Why RPOPLPUSH instead of simple LPOP?**
Simple pop deletes the message immediately. If the agent crashes mid-processing, the job is lost forever. RPOPLPUSH moves the job to a "processing" list atomically — the watchdog can detect stuck jobs and requeue them.

**Why MCP for tools?**
MCP (Model Context Protocol) is the emerging standard for connecting AI agents to external tools. Using it future-proofs the codebase — swap the underlying tool implementation without changing agent code.

**Why separate consumer and watchdog processes?**
Single responsibility. The consumer focuses on processing jobs fast. The watchdog focuses on detecting and recovering failures. Running them separately means a watchdog bug can't kill the consumer.

---

## License

MIT



   <!-- test -->



