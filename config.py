"""
Nexus configuration.

All settings load from environment variables (or a .env file).
See .env.example for the full list.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ── LLM (Groq) ────────────────────────────────────────────────────────
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    # Smaller model for turning finished prose into a validated score. Groq
    # rate limits are per model, so splitting the work also doubles the budget.
    groq_fast_model: str = "openai/gpt-oss-20b"
    llm_temperature: float = 0.0

    # The gpt-oss models think before they answer, and the thinking is billed
    # against the same output limit as the answer. Unset, the provider default
    # let a review spend its whole allowance thinking and return an empty
    # string. Blank reasoning_effort for a model that rejects the parameter.
    reasoning_effort: str = "low"
    llm_max_tokens: int = 2500

    # The client waits for the time Groq asks for between attempts. Free-tier
    # limits are per minute, so a few patient retries ride out most of them.
    llm_max_retries: int = 6

    # Force one tool call at a time. Keeps the model from firing every tool at
    # once and then repeating the whole batch because it never saw the results.
    # Only turn this off if your provider rejects the parameter.
    sequential_tool_calls: bool = True

    # ── LangSmith (optional observability) ────────────────────────────────
    langchain_tracing_v2: str = "false"
    langchain_api_key: str = ""
    langchain_project: str = "nexus"

    # ── GitHub ────────────────────────────────────────────────────────────
    github_token: str = ""
    github_webhook_secret: str = ""

    # ── API access ────────────────────────────────────────────────────────
    # Required in the X-API-Key header on every endpoint that starts work or
    # clears state. May be left empty only in demo mode, see api/auth.py.
    nexus_api_key: str = ""

    # ── Slack ─────────────────────────────────────────────────────────────
    slack_bot_token: str = ""
    slack_channel_id: str = ""

    # ── Redis ─────────────────────────────────────────────────────────────
    redis_url: str = "redis://localhost:6379"

    # How long the worker blocks on BRPOPLPUSH waiting for a job.
    #
    # This is a cost dial, not a latency dial. Each blocking call counts as one
    # command no matter how long it waits, so a 5-second block is 518k commands
    # a month — more than a typical serverless Redis free tier allows on its
    # own. Raising it to 30 cuts that to 86k with no change in how quickly a
    # waiting job gets picked up: the block returns the instant work arrives.
    queue_block_timeout_seconds: int = 5

    # ── Process layout ────────────────────────────────────────────────────
    # Normally the API, worker, and watchdog are three processes (see
    # docker-compose.yml) so a slow review can't delay a webhook ack — GitHub
    # gives us ten seconds. Setting this true runs all three in one process,
    # which is convenient for a quick local run without Docker.
    run_embedded_worker: bool = False

    # ── Scheduled standups ────────────────────────────────────────────────
    # The watchdog checks the clock each cycle and enqueues a standup once per
    # day per repo. Keeping it in a process we already run avoids a cron
    # dependency, and the "have we run today" marker lives in Redis so a
    # restart doesn't cause a double post.
    standup_enabled: bool = False
    standup_hour: int = 9              # local hour, 0-23
    standup_repos: str = ""            # comma-separated "owner/name" list

    @property
    def standup_repo_list(self) -> list[str]:
        return [r.strip() for r in self.standup_repos.split(",") if r.strip()]

    # ── App ───────────────────────────────────────────────────────────────
    app_env: str = "development"
    log_level: str = "INFO"
    max_retries: int = 3

    # Characters of diff handed to the reviewer. Every tool result stays in the
    # agent's scratchpad and is re-sent on each subsequent turn, so this
    # multiplies across the whole run — it is the main lever on token cost.
    max_diff_chars: int = 12_000

    # How long a file read from GitHub may be reused. Every review re-reads the
    # README for conventions; five minutes of staleness is an acceptable price.
    file_cache_ttl_seconds: int = 300

    # ── Semgrep ───────────────────────────────────────────────────────────
    # Lives in its own virtual environment, see requirements-tools.txt. If it
    # is missing the review still runs and says nothing was scanned.
    semgrep_path: str = "/opt/tools/bin/semgrep"
    semgrep_timeout_seconds: int = 60
    max_scanned_files: int = 25
    watchdog_interval_seconds: int = 60
    processing_timeout_seconds: int = 300
    retry_base_delay_seconds: int = 60
    agent_max_iterations: int = 10

    # ── Demo mode ─────────────────────────────────────────────────────────
    # When true, GitHub reads come from local fixtures and every *write*
    # (GitHub comment, Slack message) is captured to Redis and surfaced on
    # the dashboard instead of hitting a real API. Safe to run anywhere.
    demo_mode: bool = False

    # ── Redis keys ────────────────────────────────────────────────────────
    QUEUE_MAIN: str = "nexus:queue:main"
    QUEUE_PROCESSING: str = "nexus:queue:processing"
    QUEUE_DELAYED: str = "nexus:queue:delayed"
    QUEUE_DEAD_LETTER: str = "nexus:queue:dead_letter"
    EVENT_STREAM: str = "nexus:events"
    OUTBOX: str = "nexus:outbox"

    @property
    def open_access(self) -> bool:
        """
        May the dashboard and the demo buttons be used without a key?

        Only on a laptop: demo mode, no key set, and not a production
        deployment. On a public server demo mode still spends our LLM quota.
        """
        return (
            self.demo_mode and not self.nexus_api_key and self.app_env != "production"
        )

    @property
    def slack_enabled(self) -> bool:
        """
        Slack delivery is opt-in, decided solely by whether a token exists.

        Note what this does *not* depend on: DEMO_MODE. The two switches are
        deliberately orthogonal —

          DEMO_MODE   controls where GitHub data comes from (fixtures vs API)
          SLACK_*     controls whether messages are delivered or just shown

        which makes fixtures-in, real-Slack-out a valid combination. That is
        the best configuration for a demo: repeatable input, a real message
        landing in a real channel, and zero risk of writing to a repository.

        Coupling them, as an earlier version did, meant setting up Slack and
        then finding demo mode silently refused to use it.
        """
        return bool(self.slack_bot_token)

    def missing_credentials(self) -> list[str]:
        """Credentials that are required but absent, given the current mode."""
        missing = []
        if not self.groq_api_key:
            missing.append("GROQ_API_KEY")
        if not self.demo_mode and not self.github_token:
            missing.append("GITHUB_TOKEN")
        if self.app_env == "production":
            if not self.nexus_api_key:
                missing.append("NEXUS_API_KEY")
            if not self.github_webhook_secret:
                missing.append("GITHUB_WEBHOOK_SECRET")
        return missing

    def mode_description(self) -> str:
        """One line describing how this process is configured. Logged at boot."""
        github = "fixtures" if self.demo_mode else "live GitHub API"
        slack = "delivering" if self.slack_enabled else "captured to dashboard"
        return f"github={github}, slack={slack}"


@lru_cache
def get_settings() -> Settings:
    return Settings()
