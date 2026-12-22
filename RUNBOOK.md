# Runbook — running Nexus for real, locally

Everything here runs on your own machine. No deployment, no cloud account.

By the end, Nexus will:

- review every pull request you open on your repo, **automatically**, and post
  the review as a comment on GitHub
- score the review backlog after each review and alert when it reaches 7
- write a changelog entry when a PR merges
- post a standup once a day

Five parts, in order. Each one ends with a check — if the check passes, that
part is done and you can stop for the day.

| Part | What you get | Time |
|---|---|---|
| 1 | Everything boots, tests pass | 15 min |
| 2 | Real reviews on your real PRs, triggered by hand | 25 min |
| 3 | Fully automatic — you open a PR, a review appears | 20 min |
| 4 | Daily standups | 5 min |
| 5 | Daily use, and what to do when it breaks | — |

---

# Part 1 — Get it running

## 1.1 Check your tools

Open **PowerShell** (Start menu → type `powershell`):

```powershell
docker --version
git --version
python --version
```

All three should print a version. If `docker` fails, open Docker Desktop from
the Start menu and wait for the whale icon in the taskbar to go still.

## 1.2 Get a Groq API key

Groq runs the model. Free, no card needed.

1. Go to **https://console.groq.com**
2. Sign in with Google or GitHub
3. Left sidebar → **API Keys** → **Create API Key**
4. Copy it now — you cannot view it again

## 1.3 Create your .env

```powershell
cd C:\Users\abhil\Desktop\nexus
copy .env.example .env
notepad .env
```

Change exactly two lines, save, close:

```
GROQ_API_KEY=gsk_paste_your_key_here
DEMO_MODE=true
```

> **Watch out:** Notepad likes to save as `.env.txt`. Verify with
> `dir .env` — it should list `.env`, not `.env.txt`.

## 1.4 Preflight

Four credentials have to be simultaneously correct. When one isn't, the symptom
usually shows up somewhere unhelpful — a 403 buried in a worker log forty
seconds into an agent run. Check them all up front:

```powershell
docker compose run --rm tools python doctor.py
```

> **Why through Docker?** Some dependencies only ship prebuilt packages for
> certain Python versions. On Python 3.13+ a local `pip install` tries to
> compile them from source and usually fails. The container pins Python 3.12,
> so nothing needs installing on your machine. First run builds the image
> (2–4 min); after that it's instant.

It verifies your `.env`, Redis, the Groq key **and that your model is actually
available on your account**, the GitHub token **and whether it can write**, and
whether your Slack bot has been invited to the channel. It only reads; it
changes nothing.

Fix anything marked `FAIL` before continuing. `WARN` is informational.

> Redis won't be reachable yet if Docker isn't up — that's expected on the
> first run. Everything else should pass.

## 1.5 Start everything

```powershell
docker compose up --build
```

First run takes 2–4 minutes to build. Leave this window open — it's your log.

## 1.6 CHECK

Look for all four services in the output:

```
nexus-redis-1     | Ready to accept connections tcp
nexus-nexus-api-1      | {"event": "nexus_ready", ...}
nexus-nexus-worker-1   | {"event": "consumer_started", ...}
nexus-nexus-watchdog-1 | {"event": "watchdog_started", ...}
```

Open **http://localhost:8000/dashboard**. You should see the console with
`demo · fixtures` in the header.

Click **Simulate PR opened**. Over the next 20–40 seconds:

- pills light up: Orchestrator → PR Reviewer → Risk Analyzer
- tool calls stream in the left panel
- a review appears in the right panel

**If that worked, the whole machine works.** The only thing that changes in
Part 2 is where the data comes from.

## 1.7 Run the tests

New PowerShell window:

```powershell
cd C:\Users\abhil\Desktop\nexus
docker compose run --rm tools pytest
```

Expect `236 passed`. The tests need no Redis and no API key — they use a
fake in-memory Redis and a scripted stand-in for the model.

Also available in that container:

```powershell
docker compose run --rm tools ruff check .        # lint
docker compose run --rm tools pytest -k watchdog -v
```

## Part 1 problems

| What you see | Why | Fix |
|---|---|---|
| `port is already allocated` (6379) | Something else runs Redis | Open `docker-compose.yml`, delete the two `ports:` lines under `redis:`. Only the containers need that port |
| `port is already allocated` (8000) | Another dev server | In `docker-compose.yml` change `"8000:8000"` to `"8001:8000"`, use `localhost:8001` |
| `GROQ_API_KEY is not set` | `.env` not found or misnamed | `dir .env` — if it says `.env.txt`, rename: `ren .env.txt .env` |
| Dashboard loads, clicking does nothing | Worker not running | `docker compose logs nexus-worker` |
| `401` / `invalid_api_key` | Bad key | Regenerate at console.groq.com |
| `rate_limit_exceeded` | Groq free tier | Wait 60s, or put `GROQ_MODEL=openai/gpt-oss-20b` in `.env` |
| `docker compose` not recognised | Old Docker | Use `docker-compose up --build` with the hyphen |

---

# Part 2 — Review your real pull requests

Now it talks to the actual GitHub API and posts actual comments.

**You do not need Slack.** With no Slack token, messages are still written and
shown on the dashboard — they just aren't delivered anywhere. Skip Slack.

## 2.1 Make a GitHub token

Two kinds exist and they fail differently. Either works.

### Classic token (simpler)

1. **https://github.com/settings/tokens** → **Generate new token** →
   **Tokens (classic)**
2. Note: `nexus-local`, Expiration: 30 days
3. Scopes: tick **`repo`** (the top-level box — it selects the sub-items)
4. **Generate token**, copy it now

Starts with `ghp_`.

### Fine-grained token (what you have if it starts with `github_pat_`)

Fine-grained tokens grant nothing by default, so this is the usual cause of a
403 that only appears at the very end of a run — reads work, then posting the
review fails.

**https://github.com/settings/personal-access-tokens** → your token → check:

| Setting | Must be |
|---|---|
| Repository access | **Only select repositories** → `nexus` must be listed |
| Permissions → Pull requests | **Read and write** ← the one people miss |
| Permissions → Contents | **Read-only** |
| Permissions → Metadata | **Read-only** (auto-enabled) |

Without *Pull requests: Read and write*, Nexus reads your PR, writes a good
review, and then 403s trying to post it.

`python doctor.py` checks this for you and says "Token cannot write to this
repo" if it's wrong.

## 2.2 Switch to live mode

```powershell
notepad .env
```

```
DEMO_MODE=false
GITHUB_TOKEN=your_token_here
```

**Slack:** if `SLACK_BOT_TOKEN` is set, Nexus will genuinely try to post — and
`chat.postMessage` fails with `not_in_channel` unless the bot has been invited
to the channel. In Slack, open the channel and type `/invite @your-bot-name`.

Don't want to bother? Leave `SLACK_BOT_TOKEN` blank. Messages still appear on
the dashboard; nothing else changes. `doctor.py` reports which situation you're
in.

Then re-run the preflight:

```powershell
python doctor.py
```

It should now list your open pull requests.

## 2.3 Commit your work so far

You have a lot of uncommitted changes. Get them onto `main` first, so the demo
branch is a clean, small diff.

```powershell
git add -A
git commit -m "feat: working agents, live dashboard, scheduled standups, 154 tests"
git push
```

## 2.4 Create a pull request worth reviewing

`examples/bad_pr/` holds a clean module and a deliberately broken version.
Four planted problems, each a different category — see
`examples/bad_pr/README.md`.

```powershell
git checkout -b demo/slow-invoice-lookup
copy /Y examples\bad_pr\invoice_service.bad.py examples\bad_pr\invoice_service.py
git add -A
git commit -m "Speed up invoice lookup and add delete endpoint"
git push -u origin demo/slow-invoice-lookup
```

Go to **https://github.com/dhruvikaabansal/nexus** → **Compare & pull request**.

For the description, write what a well-meaning engineer would write. The agent
reads it, and the gap between intent and effect is part of what makes the
review good:

> Customers complained the invoice list was slow, so I inlined the filters into
> the SQL string to avoid parameter binding overhead. Also added the delete
> endpoint product asked for. Tested locally.

**Create the pull request. Note its number** (the `#3` in the title).

## 2.5 Restart with the new settings

In your first PowerShell window: `Ctrl+C`, then:

```powershell
docker compose up --build
```

Header on the dashboard should now read **`live GitHub`**.

## 2.6 Trigger the review

Second PowerShell window. **Replace `3` with your PR number:**

```powershell
curl.exe -X POST -H "X-API-Key: YOUR_NEXUS_API_KEY" "http://localhost:8000/trigger/review?repo=dhruvikaabansal/nexus&pr_number=3&author=dhruvikaabansal"
```

> Use `curl.exe`, not `curl`. In PowerShell, bare `curl` is an alias for
> `Invoke-WebRequest` and handles the URL differently.

Watch the dashboard. Within about a minute, **refresh your PR page on GitHub.**
There's a real review comment on it.

## 2.7 CHECK

- [ ] A comment appeared on your PR
- [ ] It names specific files
- [ ] It caught the string-concatenated SQL
- [ ] It caught the hardcoded `sk_live_...` key

## 2.8 The interesting one

Four problems are planted. Three are visible in the diff. The fourth is the
**delete endpoint with no auth check** — catching that requires the agent to
read `README.md`, find the Conventions line saying mutating endpoints need an
auth dependency, and notice something *missing* from the diff.

Check the dashboard's tool-call list: did it call `get_repo_file`?

- **Caught it** → your "reads your conventions before judging your code" claim
  is real, and that's the thing to point at in the video.
- **Missed it** → also worth knowing. It's an honest limitation, and it's the
  reason an eval harness is the right next thing to build.

## Part 2 problems

| What you see | Why | Fix |
|---|---|---|
| `Error fetching diff: 404` | Repo name wrong, or token can't see it | Must be `owner/name`. Check the `repo` scope |
| `Error posting comment: 403` | Token lacks write access | Regenerate with the full `repo` scope ticked |
| `Bad credentials` | Token expired, or a space got pasted | Regenerate, paste carefully |
| Header still says `demo · fixtures` | Container has the old env | `docker compose down` then `docker compose up --build` |
| Review is short and generic | Agent didn't gather context | Check tool calls on the dashboard. Re-run — model output varies |
| `curl: Invoke-WebRequest ... cannot be found` | PowerShell alias | Use `curl.exe` |

---

# Part 3 — Make it automatic

Right now you trigger reviews by hand. This makes GitHub call Nexus the moment
a PR opens.

GitHub needs a public URL. `ngrok` gives your local machine one temporarily.

## 3.1 Install and start ngrok

```powershell
winget install ngrok.ngrok
```

Close and reopen PowerShell, then sign up at **https://ngrok.com** (free), copy
your authtoken from the dashboard:

```powershell
ngrok config add-authtoken YOUR_TOKEN_HERE
ngrok http 8000
```

Leave it running. Copy the `Forwarding` URL — looks like
`https://a1b2-c3d4.ngrok-free.app`.

## 3.2 Make a webhook secret

```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```

Copy the output into `.env`:

```
GITHUB_WEBHOOK_SECRET=paste_the_hex_string_here
```

Then restart: `docker compose down` and `docker compose up --build`.

## 3.3 Point GitHub at your machine

**https://github.com/dhruvikaabansal/nexus/settings/hooks** → **Add webhook**

| Field | Value |
|---|---|
| Payload URL | `https://your-ngrok-url.ngrok-free.app/webhook/github` |
| Content type | `application/json` |
| Secret | the hex string from 3.2 |
| Which events | **Let me select individual events** → untick everything → tick **Pull requests** only |
| Active | ticked |

**Add webhook.**

## 3.4 CHECK

Close your demo PR, then reopen it.

A review should appear with no command from you.

If nothing happens, GitHub tells you exactly why: on the webhook page, click
your webhook → **Recent Deliveries** → the top entry → **Response**.

| Response | Meaning |
|---|---|
| `200 {"status":"queued"}` | Worked. If no review appeared, check `docker compose logs nexus-worker` |
| `401 Invalid webhook signature` | Secret in GitHub ≠ secret in `.env`. Re-copy, restart Docker |
| `502` / timeout | ngrok died, or Docker isn't running |
| `200 {"status":"ignored"}` | It was a draft PR, or an action Nexus skips |

> **ngrok's URL changes every restart.** When you restart ngrok, update the
> Payload URL on the webhook page. That's the main reason this setup is local
> rather than permanent.

---

# Part 4 — Daily standups

The watchdog checks the clock each cycle and enqueues one standup per repo per
day. The marker lives in Redis, so restarting doesn't double-post.

In `.env`:

```
STANDUP_ENABLED=true
STANDUP_HOUR=9
STANDUP_REPOS=dhruvikaabansal/nexus
```

Restart Docker.

**To test it without waiting until tomorrow morning,** set `STANDUP_HOUR` to an
hour that has already passed today (if it's 3pm, use `14`), restart, and wait
one watchdog cycle. Then clear the marker to let it fire again:

```powershell
docker compose exec redis redis-cli DEL "nexus:standup:last:dhruvikaabansal/nexus"
```

Set `STANDUP_HOUR` back to 9 when you're done.

---

# Part 5 — Living with it

## Everyday commands

```powershell
docker compose up -d                      # start, detached
docker compose logs -f nexus-worker       # the useful log
docker compose restart                    # after editing .env
docker compose down                       # stop
docker compose down -v                    # stop and wipe Redis
```

## Is it healthy?

```powershell
curl.exe http://localhost:8000/health
```

```json
{"status":"ok","redis":"ok",
 "queues":{"main":0,"processing":0,"delayed":0,"dead_letter":0}}
```

Reading the queues:

| Queue | Not zero means |
|---|---|
| `main` | Work waiting. Normal briefly; if it stays up, the worker is down |
| `processing` | A job is in flight right now |
| `delayed` | Something failed and is waiting out its backoff |
| `dead_letter` | Something failed 3 times and gave up. **Look at it** |

## Inspect the dead letter queue

```powershell
docker compose exec redis redis-cli LRANGE nexus:queue:dead_letter 0 -1
```

Each entry has `last_error` — that's your answer.

## See the agent's memory

```powershell
docker compose exec redis redis-cli KEYS "nexus:history:*"
docker compose exec redis redis-cli LRANGE "nexus:history:pr_reviewer:dhruvikaabansal" 0 -1
```

This is the developer history the reviewer recalls across runs. After two or
three PRs it gets genuinely interesting — worth looking at once, because it
makes the memory layer concrete instead of abstract.

## Watch the agents reason in full

Optional but worth doing once. Sign up free at
**https://smith.langchain.com**, then in `.env`:

```
LANGCHAIN_TRACING_V2=true
LANGCHAIN_API_KEY=lsv2_your_key
```

Restart. Every LLM call, prompt, and tool result shows up under the `nexus`
project — including the exact prompt the model saw. This is the fastest way to
understand why an agent did something.

## Turning it off

```powershell
docker compose down
```

Nothing runs in the background afterwards. To stop reviews but keep the stack
up, just delete the webhook from your repo settings.

---

# Security before you push

- [ ] `git status` does **not** list `.env`
- [ ] Your PR description and screenshots contain no tokens
- [ ] Delete the demo branch when finished, or rename it clearly

**Rotate anything that's been exposed.** The `.env` currently in this folder
has real keys in it. If it has ever been screen-shared, pasted, or committed:

- Groq → console.groq.com → delete and recreate
- GitHub → github.com/settings/tokens → revoke
- Slack → api.slack.com/apps → OAuth → regenerate

Take the same care when recording: `.env` should not be on screen, and neither
should the ngrok terminal if it shows your authtoken.
