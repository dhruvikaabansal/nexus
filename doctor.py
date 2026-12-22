"""
Preflight check.

    python doctor.py

Nexus needs four things to be simultaneously correct: a Groq key, a GitHub
token with the right permissions, Redis, and (optionally) a Slack bot that has
actually been invited to a channel. When one of them is wrong the symptom
usually shows up somewhere unhelpful — a 403 buried in a worker log forty
seconds into an agent run.

    python doctor.py --send-test   # also posts a real Slack message

This checks each one directly and says which is wrong and how to fix it.
Everything is read-only unless you pass --send-test, which is the only way to
prove Slack delivery works: permission to read channel metadata and permission
to post are different scopes, so a green preflight is not proof.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

GREEN, RED, AMBER, DIM, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[1m", "\033[0m"
)
if os.name == "nt" and not os.environ.get("WT_SESSION"):
    # Older Windows consoles render ANSI codes literally.
    try:
        import colorama  # type: ignore

        colorama.just_fix_windows_console()
    except Exception:
        GREEN = RED = AMBER = DIM = BOLD = RESET = ""

PASS, FAIL, WARN = f"{GREEN}PASS{RESET}", f"{RED}FAIL{RESET}", f"{AMBER}WARN{RESET}"

results: list[tuple[str, str, str]] = []


def record(status: str, name: str, detail: str = "") -> None:
    results.append((status, name, detail))
    print(f"  [{status}] {name}")
    if detail:
        for line in detail.splitlines():
            print(f"         {DIM}{line}{RESET}")


def header(text: str) -> None:
    print(f"\n{BOLD}{text}{RESET}")


# ─── Checks ───────────────────────────────────────────────────────────────────


def check_env_file() -> bool:
    header("Configuration")

    if not Path(".env").exists():
        stray = "\n".join(
            f"Found '{p.name}' — rename it to '.env'"
            for p in Path().glob(".env.*")
            if p.name not in (".env.example",)
        )
        record(
            FAIL,
            ".env exists",
            stray or "Run: copy .env.example .env",
        )
        return False

    record(PASS, ".env exists")
    return True


def check_settings():
    from config import get_settings

    settings = get_settings()
    record(PASS, f"Mode: {settings.mode_description()}")

    missing = settings.missing_credentials()
    if missing:
        record(FAIL, "Required credentials", "Not set: " + ", ".join(missing))
    else:
        record(PASS, "Required credentials present")

    # The single most common surprise: DEMO_MODE unset means live GitHub.
    if "DEMO_MODE" not in _env_keys():
        record(
            WARN,
            "DEMO_MODE is not set in .env",
            "Defaults to false, so the dashboard's 'Simulate PR opened' button\n"
            "will call the real GitHub API for a repo that doesn't exist.\n"
            "Add DEMO_MODE=true to smoke-test, DEMO_MODE=false to go live.",
        )

    if settings.redis_url.startswith("redis://redis:") and not _in_docker():
        record(
            WARN,
            "REDIS_URL points at the Docker hostname",
            "'redis://redis:6379' only resolves inside docker compose.\n"
            "Correct for `docker compose up`. If you run demo.py directly on\n"
            "Windows, use redis://localhost:6379 instead.",
        )

    return settings


def _env_keys() -> set[str]:
    if not Path(".env").exists():
        return set()
    return {
        line.split("=", 1)[0].strip()
        for line in Path(".env").read_text().splitlines()
        if "=" in line and not line.strip().startswith("#")
    }


def _in_docker() -> bool:
    return Path("/.dockerenv").exists()


async def check_redis(settings) -> None:
    header("Redis")
    try:
        from memory.redis_store import close_redis, get_redis

        client = await get_redis()
        await client.ping()
        record(PASS, f"Connected ({settings.redis_url})")
        await close_redis()
    except Exception as e:
        record(
            FAIL,
            "Cannot reach Redis",
            f"{e}\n"
            "Start it with: docker compose up -d redis\n"
            "If you're outside Docker, REDIS_URL should be redis://localhost:6379",
        )


def check_groq(settings) -> None:
    header("Groq (the model)")
    if not settings.groq_api_key:
        record(FAIL, "GROQ_API_KEY not set", "Get a free key at console.groq.com")
        return

    try:
        import httpx

        r = httpx.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {settings.groq_api_key}"},
            timeout=20,
        )
    except Exception as e:
        record(WARN, "Could not reach Groq", f"{type(e).__name__}: {e}")
        return

    if r.status_code == 401:
        record(FAIL, "Groq key rejected", "Regenerate at console.groq.com")
        return
    if r.status_code != 200:
        record(WARN, f"Groq returned {r.status_code}", r.text[:200])
        return

    record(PASS, "Groq key valid")

    ids = [m["id"] for m in r.json().get("data", [])]
    if settings.groq_model in ids:
        record(PASS, f"Model available: {settings.groq_model}")
    else:
        suggestions = [m for m in ids if "llama" in m][:5]
        record(
            FAIL,
            f"Model '{settings.groq_model}' is not available on your account",
            "Set GROQ_MODEL in .env to one of:\n  " + "\n  ".join(suggestions),
        )


def list_models(settings) -> None:
    """
    Print every model this Groq account can use.

    Rate limits are per model, so when one is exhausted another is usually
    still available. Model IDs change often enough that hardcoding a list in
    the docs goes stale — ask the API instead.
    """
    import httpx

    header("Available models")
    try:
        r = httpx.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {settings.groq_api_key}"},
            timeout=20,
        )
        r.raise_for_status()
    except Exception as e:
        record(FAIL, "Could not fetch the model list", str(e)[:200])
        return

    ids = sorted(m["id"] for m in r.json().get("data", []))
    for model_id in ids:
        marker = "  <- current" if model_id == settings.groq_model else ""
        print(f"    {model_id}{DIM}{marker}{RESET}")

    print()
    print(f"  {DIM}Nexus needs a model that supports tool calling. Not all of these do —{RESET}")
    print(f"  {DIM}Gemma and the plain text models generally do not. Llama and Qwen{RESET}")
    print(f"  {DIM}instruct models generally do. If a model fails with 'Failed to call{RESET}")
    print(f"  {DIM}a function', it does not support tools; pick another.{RESET}")


def check_github(settings) -> None:
    header("GitHub")
    if settings.demo_mode:
        record(WARN, "Skipped — DEMO_MODE=true uses fixtures, not real GitHub")
        return
    if not settings.github_token:
        record(FAIL, "GITHUB_TOKEN not set")
        return

    token_kind = (
        "fine-grained" if settings.github_token.startswith("github_pat_") else "classic"
    )
    record(PASS, f"Token present ({token_kind})")

    from github import Auth, Github, GithubException

    gh = Github(auth=Auth.Token(settings.github_token))
    try:
        login = gh.get_user().login
        record(PASS, f"Authenticated as {login}")
    except GithubException as e:
        # A GithubException means we reached GitHub and it said no.
        record(
            FAIL,
            "Token rejected by GitHub",
            f"{e.status}: {e.data}\nRegenerate at github.com/settings/tokens",
        )
        return
    except Exception as e:
        # Anything else is almost always the network, not the credential.
        # Telling someone to regenerate a working token wastes their time.
        record(
            WARN,
            "Could not reach api.github.com",
            f"{type(e).__name__}\n"
            "This is a network problem, not a bad token. Check your\n"
            "connection, VPN, or corporate proxy.",
        )
        return

    repo_name = _target_repo(settings, login)
    if not repo_name:
        record(WARN, "No repo to check", "Set STANDUP_REPOS to check permissions")
        return

    try:
        repo = gh.get_repo(repo_name)
        record(PASS, f"Can read {repo_name}")
    except GithubException as e:
        hint = (
            "Fine-grained tokens must explicitly list this repository under\n"
            "'Repository access'. Check github.com/settings/tokens"
            if token_kind == "fine-grained"
            else "Classic tokens need the 'repo' scope ticked."
        )
        record(FAIL, f"Cannot read {repo_name}", f"{e.status}: {e.data}\n{hint}")
        return

    # Write permission is the one that fails late and confusingly: reads work
    # fine, then the agent 403s at the very end when it posts the review.
    perms = getattr(repo, "permissions", None)
    if perms is not None and not perms.push:
        record(
            FAIL,
            "Token cannot write to this repo",
            "Posting the review will 403.\n"
            + (
                "Fine-grained: set 'Pull requests' to Read and write.\n"
                "Also needs 'Contents: Read' and 'Metadata: Read'."
                if token_kind == "fine-grained"
                else "Classic: tick the full 'repo' scope."
            ),
        )
    else:
        record(PASS, "Token can write (needed to post reviews)")

    open_prs = list(repo.get_pulls(state="open")[:5])
    if open_prs:
        listing = "\n".join(f"#{p.number}  {p.title}" for p in open_prs)
        record(PASS, f"{len(open_prs)} open PR(s) to review", listing)
    else:
        record(
            WARN,
            "No open pull requests",
            "Nothing to review yet. See examples/bad_pr/README.md to create one.",
        )


def _target_repo(settings, login: str) -> str:
    repos = settings.standup_repo_list
    if repos:
        return repos[0]
    return f"{login}/nexus"


def send_slack_test(settings) -> None:
    """
    Post a real message to the configured channel.

    Only runs with --send-test. Everything else in this script is read-only,
    but reading cannot answer the question that actually matters: does
    delivery work? Permission to *read* channel metadata and permission to
    *post* are different scopes, so a green preflight is not proof.
    """
    from slack_sdk import WebClient
    from slack_sdk.errors import SlackApiError

    try:
        response = WebClient(token=settings.slack_bot_token).chat_postMessage(
            channel=settings.slack_channel_id,
            text=":white_check_mark: Nexus preflight — delivery works.",
        )
        record(PASS, f"Test message delivered (ts {response['ts']})", "Check your channel.")
    except SlackApiError as e:
        error = e.response["error"]
        hints = {
            "not_in_channel": "The bot is not in that channel.\n"
                              "In Slack, open the channel and type: /invite @your-app-name",
            "channel_not_found": "SLACK_CHANNEL_ID does not match a channel this bot can see.",
            "invalid_auth": "The bot token is wrong or has been revoked.",
            "missing_scope": "The app needs the chat:write scope, then a reinstall.",
        }
        record(FAIL, f"Could not deliver: {error}", hints.get(error, str(e)))


def check_slack(settings) -> None:
    header("Slack (optional)")
    if not settings.slack_bot_token:
        record(
            WARN,
            "No Slack token — messages will show on the dashboard only",
            "This is a fine way to run. Nothing else is affected.",
        )
        return

    from slack_sdk import WebClient
    from slack_sdk.errors import SlackApiError

    client = WebClient(token=settings.slack_bot_token)
    try:
        auth = client.auth_test()
        record(PASS, f"Authenticated as {auth['user']} in {auth['team']}")
    except SlackApiError as e:
        record(
            FAIL,
            "Slack token rejected",
            f"{e.response['error']}\nRegenerate at api.slack.com/apps",
        )
        return
    except Exception as e:
        record(
            WARN,
            "Could not reach slack.com",
            f"{type(e).__name__}\nNetwork problem, not a bad token.",
        )
        return

    if not settings.slack_channel_id:
        record(FAIL, "SLACK_CHANNEL_ID not set")
        return

    try:
        info = client.conversations_info(channel=settings.slack_channel_id)
        channel = info["channel"]
        name = channel.get("name", settings.slack_channel_id)
        if channel.get("is_member"):
            record(PASS, f"Bot is a member of #{name}")
        else:
            record(
                FAIL,
                f"Bot is not in #{name}",
                "chat.postMessage will fail with 'not_in_channel'.\n"
                f"In Slack, go to #{name} and type: /invite @your-bot-name",
            )
    except SlackApiError as e:
        error = e.response["error"]
        if error == "missing_scope":
            # Reading channel metadata needs `channels:read`; posting needs only
            # `chat:write`. Lacking the read scope says nothing about whether
            # delivery works, so this is a gap in what we can check — not a fault.
            record(
                WARN,
                "Cannot verify the channel (app lacks channels:read)",
                "This does not mean Slack is broken — posting needs only\n"
                "chat:write, which you have. To check for real, run:\n"
                "  docker compose run --rm tools python doctor.py --send-test\n"
                "Or add the channels:read scope at api.slack.com/apps →\n"
                "OAuth & Permissions → Scopes, then reinstall the app.",
            )
        else:
            record(
                FAIL,
                "Cannot see that channel",
                f"{error}\nCheck SLACK_CHANNEL_ID is the right channel.",
            )


# ─── Main ─────────────────────────────────────────────────────────────────────


async def main() -> int:
    parser = argparse.ArgumentParser(description="Check every credential before running.")
    parser.add_argument(
        "--models",
        action="store_true",
        help="List every model this Groq account can use, then exit.",
    )
    parser.add_argument(
        "--send-test",
        action="store_true",
        help="Actually post a message to Slack. Everything else is read-only.",
    )
    args = parser.parse_args()

    print(f"\n{BOLD}Nexus preflight{RESET}")
    print(f"{DIM}Checking every credential before you waste time on a run.{RESET}")

    if args.models:
        from config import get_settings

        list_models(get_settings())
        print()
        return 0

    if not check_env_file():
        print(f"\n{RED}Stopped: no .env to check.{RESET}\n")
        return 1

    settings = check_settings()
    await check_redis(settings)
    check_groq(settings)
    check_github(settings)
    check_slack(settings)

    if args.send_test and settings.slack_bot_token:
        header("Slack delivery test")
        send_slack_test(settings)

    failures = [r for r in results if r[0] == FAIL]
    warnings = [r for r in results if r[0] == WARN]

    print(f"\n{BOLD}{'─' * 58}{RESET}")
    if failures:
        print(f"{RED}{BOLD}  {len(failures)} problem(s) to fix:{RESET}")
        for _, name, _ in failures:
            print(f"    - {name}")
        print(f"\n{DIM}  Details are above each failure.{RESET}\n")
        return 1

    if warnings:
        print(f"{AMBER}{BOLD}  Ready, with {len(warnings)} note(s) above.{RESET}\n")
    else:
        print(f"{GREEN}{BOLD}  Everything checks out.{RESET}\n")

    print(f"{DIM}  Next: docker compose up --build{RESET}")
    print(f"{DIM}  Then: http://localhost:8000/dashboard{RESET}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
