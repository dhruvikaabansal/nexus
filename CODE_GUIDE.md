# Understanding Nexus

There are 23 modules but only **six** carry the real ideas. Read them in this
order. Everything else is plumbing you can skim once you understand these.

Each section ends with the questions someone would actually ask you about that
file. If you can answer them without looking, you know the code.

---

## The one-sentence version

> A GitHub webhook lands on a FastAPI endpoint, which drops a job on a Redis
> queue; a separate worker picks it up and runs a LangGraph state machine
> where each node is an LLM agent with tools, and one agent's output decides
> which node runs next.

Everything below is a detail of that sentence.

**Why the queue at all?** GitHub gives a webhook 10 seconds to respond before
marking it failed. A code review takes 30–60. So the endpoint's only job is to
say "got it" and write the work down somewhere durable. That "somewhere
durable" is the entire reason the reliability layer exists.

---

## 1. `graph/nexus_graph.py` — start here

**Read: the module docstring, then `route_by_risk_score`, then `build_nexus_graph`.**

This is the spine. A LangGraph `StateGraph` is a directed graph where nodes are
functions that take state and return state, and edges decide what runs next.

Two kinds of edge:

```python
graph.add_edge("risk_alert", "complete")           # always
graph.add_conditional_edges(                        # depends on state
    "risk_analyzer",
    route_by_risk_score,                            # a function returning a name
    {"risk_alert": "risk_alert", "complete": "complete"},
)
```

`route_by_risk_score` is nine lines and is the most important function in the
project:

```python
def route_by_risk_score(state):
    if state.get("error"):
        return "complete"
    score = state.get("sprint_risk_score") or 0
    if score >= ALERT_THRESHOLD:
        return "risk_alert"
    return "complete"
```

**Why this matters.** You could get the same behaviour by writing "alert the
team if risk is 7 or higher" in the agent's prompt. The difference is that a
prompt is a *request* — the model complies most of the time. This is a branch.
It runs identically every time, you can grep for it, and `test_graph.py` pins
it at exactly 7 with a boundary test.

The rule of thumb: **let the model judge, let code decide.** The agent decides
*how risky* the sprint is, which needs judgement. Code decides *whether that
warrants interrupting a human*, which doesn't.

`traced_node` is a decorator wrapping every node. It publishes start/end events
for the dashboard and catches exceptions, recording which node failed in state
rather than letting the whole graph die with an unhelpful traceback.

> **Q: Why LangGraph instead of just calling the agents in sequence?**
> Because the sequence isn't fixed. Three different event types take three
> different paths, and the PR path itself branches on a value computed halfway
> through. Expressed as if-statements this becomes a tangle; as a graph the
> control flow is declared in one place and testable as pure functions.
>
> **Q: What happens if the reviewer agent throws?**
> `traced_node` catches it and writes it to `state["error"]`.
> `route_after_pr_review` sees the error and skips risk analysis — scoring a
> sprint from a review that never happened is noise, and running the second
> agent would bury the original error. `run_nexus_pipeline` then re-raises so
> the consumer's retry logic engages.

---

## 2. `agents/llm.py` — how an agent is actually built

**Read: `build_agent` and the docstring above it.**

Every agent is the same three parts: a prompt, a list of tools, and a loop.

```python
prompt = ChatPromptTemplate.from_messages([
    ("system", system_prompt),
    ("human", "{input}"),
    MessagesPlaceholder(variable_name="agent_scratchpad"),
])
agent = create_tool_calling_agent(llm=get_llm(), tools=tools, prompt=prompt)
executor = AgentExecutor(agent=agent, tools=tools, max_iterations=10, ...)
```

`agent_scratchpad` is where the loop accumulates. Each pass: the model either
returns tool calls, or it returns text and stops. When it returns tool calls,
`AgentExecutor` runs the tools, appends the results to the scratchpad, and
calls the model again. `max_iterations` caps this so a confused model can't
loop forever burning tokens.

**The thing to understand here is why it's tool-calling and not ReAct.**

ReAct makes the model emit text in a fixed format:

```
Thought: I should look at the diff
Action: get_pr_diff
Action Input: acme/payments-api
```

A parser reads that and calls the tool with one string. But `get_pr_diff`
needs two things — `repo_full_name` *and* `pr_number`. There is no way to
express that in `Action Input`. The original version of this project used
ReAct, so no tool call could ever succeed.

Tool calling is a native model capability. The model emits structured JSON:

```json
{"name": "get_pr_diff", "args": {"repo_full_name": "acme/payments-api", "pr_number": 482}}
```

Multiple arguments, correct types, no parser to break.

> **Q: What does the model know about a tool?**
> Only its name, its docstring, and its argument names and types. LangChain
> generates a JSON schema from the function signature and sends the docstring
> as the description. That's why `test_agents.py` asserts every tool has a
> docstring over 40 characters — an undocumented tool is one the model will
> misuse.
>
> **Q: Why are callbacks passed to `ainvoke` instead of the constructor?**
> LangChain treats constructor callbacks as *local*: they fire for that chain
> but are never inherited by child runs. Tool calls are child runs. Passed in
> the constructor, the dashboard would show "agent started" and "agent
> finished" with nothing in between. This cost me a debugging session and
> there's a comment about it in the code.

### The duplicate-review bug

Worth reading `SequentialToolCalling` in the same file, because the bug it
fixes is the most instructive one in the project.

By default the model may emit every tool call it wants in a single parallel
batch. The reviewer did exactly that: fetch metadata, fetch the diff, read two
files, post the review, post to Slack — all before seeing a single result. Six
results then arrived at once, the model failed to recognise the work as
finished, and it emitted the identical batch again. Live, that posted the same
review to the same PR four times in three seconds.

Two defences, and the pairing is the point:

1. **Sequential tool calls** — each result reaches the model before it picks
   the next tool. Stops the loop.
2. **A per-run guard** (`utils/run_context.py`) — if it loops anyway, the
   second `post_pr_review_comment` returns "already posted, you are finished"
   instead of posting.

Same shape as the queue's idempotency key: prevent the bad thing, *and* make
it harmless when prevention fails. You cannot fully control a model, so you
constrain the blast radius of its mistakes.

The first attempt at fix #1 was `llm.bind(parallel_tool_calls=False)`. That
looks correct and does nothing — `create_tool_calling_agent` then calls
`.bind_tools(tools)`, which returns a fresh binding and silently drops the
earlier kwarg. There is a test that fails against that version.

### Who sends the message

Notice that `standup_writer` and `doc_generator` have **read tools only**. They
write text; the graph node sends it.

They used to own a `post_*_to_slack` tool. That means pushing a multi-line
Markdown document through a JSON function-call argument, which smaller models
get wrong — `llama-3.1-8b-instant` handled both read tools and then had the
provider reject the send outright with "Failed to call a function".

Writing the standup needs judgement. Sending it does not. Splitting them made
those agents work on weak models, and it is the same principle as the risk
alert: **judgement to the model, side effects to code.**

The reviewer keeps its posting tools because posting *is* the action it is
reasoning about, and the per-run guard already makes that safe.

---

## 3. `tools/github_tools.py` — what an agent can touch

**Read: any one tool, then compare it to the `_fetch_*` function it calls.**

Each tool is two pieces:

```python
def _fetch_pr_diff(repo_full_name, pr_number, max_chars=24_000):
    ...  # blocking PyGithub calls

@tool
async def get_pr_diff(repo_full_name: str, pr_number: int) -> str:
    """Fetch the unified diff of a pull request.
    ...
    """
    if settings.demo_mode:
        return fixtures.PR_DIFF
    return await asyncio.to_thread(_fetch_pr_diff, repo_full_name, pr_number)
```

Three deliberate things:

**`asyncio.to_thread`.** PyGithub is synchronous and blocks on sockets. Called
directly from async code it blocks the *entire event loop* — while a review is
running, the API stops answering health checks and every other coroutine
freezes. `to_thread` moves it to a thread pool so the loop stays free.

**Lazy client construction.** `get_github()` builds the client on first use,
not at import. Building it at import meant the package couldn't be imported
without a token, which broke tests and demo mode.

**The `max_chars` budget.** A large PR's diff can exceed the context window.
The tool truncates and says so, rather than failing with an opaque token-limit
error.

> **Q: Why not use the GitHub MCP server?**
> The original README claimed MCP; the code used PyGithub. I removed the claim
> rather than the code. MCP would be a reasonable swap — the tool interface
> wouldn't change — but claiming it while not doing it is worse than not doing
> it.
>
> **Q: How does demo mode not leak into production?**
> Writes check `settings.demo_mode` and record to the outbox instead of
> calling the API. Reads return fixtures. The agent's view is identical either
> way, which is the point — the same code path is exercised in both modes.

---

## 4. `agents/schemas.py` + `assess_review` — getting structure out of prose

**Read: `ReviewAssessment`, then `assess_review` in `pr_reviewer.py`.**

An agent produces prose. The graph needs a number. Bridging that gap is where
the original code had its worst bug:

```python
# The old approach
score = 1
if "critical" in text.lower(): score += 4
if "security" in text.lower(): score += 3
```

A review saying *"no critical security issues found"* scored 8/10 and paged
the team about a clean pull request. The keywords were present; the meaning
was the opposite.

The fix binds a Pydantic model to the LLM:

```python
class ReviewAssessment(BaseModel):
    risk_score: int = Field(ge=1, le=10, description="...")
    summary: str
    findings: list[Finding]
    blocking: bool = False

structured = get_llm().with_structured_output(ReviewAssessment)
result = await structured.ainvoke(ASSESS_PROMPT.format(review=review_text))
```

`with_structured_output` converts the model into a JSON schema, tells the LLM
to conform to it, and validates the response. `ge=1, le=10` is enforced by
Pydantic — a score of 47 raises rather than propagating.

Note the `try/except` returning a neutral 5. A scoring failure must not take
down the pipeline; degrading to "moderate risk, no alert" is the safe default.

> **Q: Why a second LLM call instead of asking the first agent for JSON?**
> Separation of concerns, and reliability. The reviewing agent is busy calling
> tools and writing prose; adding "and also emit valid JSON" makes both worse.
> The second call does one small thing and is cheap. It's also independently
> testable — `test_agents.py` feeds it the exact "no critical security issues"
> sentence that broke the old version.

---

## 5. `workers/consumer.py` + `workers/watchdog.py` — not losing work

**Read: `handle_one`, then `recover_stuck_jobs`.**

Four Redis structures:

| Key | Type | Holds |
|---|---|---|
| `nexus:queue:main` | list | Waiting to be processed |
| `nexus:queue:processing` | list | Currently held by a worker |
| `nexus:queue:delayed` | sorted set | Failed, waiting out a backoff |
| `nexus:queue:dead_letter` | list | Gave up, needs a human |

The core move:

```python
raw = await client.brpoplpush(QUEUE_MAIN, QUEUE_PROCESSING, timeout=5)
```

`BRPOPLPUSH` pops from one list and pushes to another **atomically**. Compare
with a plain `LPOP`: pop the job, worker dies, job is gone — nobody knows a PR
was never reviewed. With `BRPOPLPUSH` a dying worker leaves the job sitting in
`processing`, where the watchdog finds it.

**The bug worth understanding.** The watchdog decides a job is stuck by
comparing its timestamp against a 300-second timeout. The original code
compared against `enqueued_at` — when the job entered the *main* queue. So a
job that had simply *waited* six minutes behind a busy queue was declared stuck
the instant a worker picked it up, and requeued while actively being
processed. Duplicate reviews posted to the PR, under exactly the load where
duplication is worst.

The fix is one line in `handle_one`:

```python
job["picked_up_at"] = time.time()
await client.lset(QUEUE_PROCESSING, 0, json.dumps(job))
```

Stamp the pickup time on the in-flight copy. (`BRPOPLPUSH` pushes to the head,
so index 0 is this job.) The watchdog then measures what it claims to measure.
There's a test named `test_job_that_only_waited_in_queue_is_not_declared_stuck`.

**Backoff without blocking.** The original retry path did
`await asyncio.sleep(60 * 2**n)` inline — parking the whole worker for up to
four minutes over one bad job while healthy jobs queued behind it. Now the job
goes into a sorted set scored by its ready-at time and the worker moves on;
the watchdog promotes it when due.

**Idempotency.** `build_job_id` derives the ID from GitHub's delivery ID.
GitHub retries deliveries it thinks failed, reusing that ID, so the retry is
recognised as the same work. The original included `int(time.time())`, making
every retry look like new work.

> **Q: At-least-once or exactly-once?**
> At-least-once. Exactly-once isn't achievable here — a worker could finish a
> review and die before marking it done. The idempotency key makes the
> duplicate *harmless* rather than impossible, which is the realistic target.
>
> **Q: Why is the watchdog a separate process?**
> Single responsibility, and blast radius. A bug in recovery logic can't take
> down job processing. It also means you can restart one without the other.

---

## 6. `api/webhooks.py` — the only public surface

**Read: `verify_github_signature`.**

```python
expected = hmac.new(secret.encode(), payload_body, hashlib.sha256).hexdigest()
received = signature_header.removeprefix("sha256=")
return hmac.compare_digest(expected, received)
```

GitHub signs every webhook body with a shared secret. Without verification,
anyone who learns the URL can make your agents run against any repository they
name.

`compare_digest` rather than `==` because `==` short-circuits on the first
differing byte. That timing difference is measurable over enough requests and
lets an attacker discover the correct signature one byte at a time. Constant
time comparison removes the signal.

Note that verification happens on the **raw bytes**, before parsing. Parse and
re-serialise first and the bytes change, so the signature won't match — there's
a test for exactly that (`test_signature_is_bound_to_the_exact_bytes`).

> **Q: Why return 200 for events you ignore?**
> A 4xx makes GitHub mark the endpoint as failing and eventually disable the
> webhook. "I received this and chose not to act" is a success.

---

## Everything else, in one line each

| File | What it does |
|---|---|
| `main.py` | FastAPI app, lifespan hooks, health check |
| `config.py` | All settings, one place, loaded from env |
| `graph/state.py` | The TypedDict passed between nodes |
| `agents/pr_reviewer.py` | Prompt + memory lookup + the assess step |
| `agents/risk_analyzer.py` | Prompt + previous-score recall |
| `agents/standup_writer.py` | Prompt. That's genuinely all it is |
| `agents/doc_generator.py` | Prompt |
| `tools/slack_tools.py` | Same shape as GitHub tools |
| `tools/fixtures.py` | Synthetic repo snapshot for demo mode |
| `memory/redis_store.py` | `save`/`recall` + a capped history list |
| `utils/events.py` | Event bus the dashboard reads |
| `utils/run_context.py` | Per-run guard that stops duplicate posts |
| `doctor.py` | Preflight check for every credential |
| `utils/logger.py` | structlog setup |
| `api/dashboard.py` | Serves the console + an SSE stream |
| `workers/producer.py` | Job identity and enqueue |

The four agent files are nearly identical — that's intentional. Once you
understand one you understand all four, and the differences between them are
prompts, not machinery.

---

## Suggested first exercises

Things that will teach you more than reading will.

1. **Change the alert threshold** in `agents/risk_analyzer.py` from 7 to 3 and
   run the demo. Watch the graph take the `risk_alert` branch. Then run
   `pytest tests/test_graph.py` and see the boundary test fail. Put it back.

2. **Break a tool docstring.** Delete the body of `get_pr_diff`'s docstring and
   run the demo against a real PR. Observe the agent get confused about when to
   call it. This is the fastest way to internalise that docstrings are prompt.

3. **Kill the worker mid-review.** Ctrl-C the worker while a review is running,
   then start it plus the watchdog. Watch the job come back after the timeout.
   Set `PROCESSING_TIMEOUT_SECONDS=15` first so you don't wait five minutes.

4. **Add a fifth agent.** A "test coverage checker" that runs on `pr_opened`.
   You'll touch: a new file in `agents/`, a node and an edge in
   `nexus_graph.py`, and a routing test. If that takes under an hour, you
   understand the architecture.

---

## The honest caveats

Things to know before someone else finds them.

- **Demo mode data is synthetic.** `tools/fixtures.py` is a made-up repository.
  It's clearly labelled and it's a reasonable way to make the project runnable
  by strangers, but don't imply the demo is a real codebase.
- **The eval corpus is small.** Ten pull requests and eight defects is enough
  to catch a reviewer that has stopped working, not enough to claim a
  meaningful accuracy figure. Scoring is also keyword-based and deliberately
  conservative, so real recall is somewhat higher than reported. Growing the
  corpus and adding a second scorer would be the next work.
- **The dashboard is presentation, not engineering.** It's genuinely useful for
  seeing agent behaviour, but don't lead with it.
- **The risk analyzer's inputs are thin.** It sees open PRs and recent commits.
  Real sprint risk would want issue tracker data, story points, and the sprint
  end date.
- **Single worker by default.** Nothing prevents running several — the queue is
  built for it — but it hasn't been load tested.
