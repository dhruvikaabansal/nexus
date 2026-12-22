"""
LLM factory and scaffolding shared by the reviewer and the writing steps.

Two things live here that used to be copy-pasted into every agent file:

  1. get_llm()          — one place that knows which model we run.
  2. build_agent()      — constructs a *tool-calling* agent. Only the PR
                          reviewer is one: it decides which files to open.
  3. write()            — one model call, for steps that need no decisions.

Why tool-calling and not ReAct?
-------------------------------
ReAct agents serialise a tool call as a single free-text "Action Input"
string. Every tool in Nexus needs at least two arguments
(`repo_full_name` AND `pr_number`), which ReAct simply cannot express — the
parser hands the tool one string and the call fails. Native tool calling
passes a real JSON object, so multi-argument tools work, and the model no
longer has to be coaxed into emitting a fragile text format.
"""

from __future__ import annotations

from collections.abc import Awaitable, Sequence
from typing import Any, TypeVar

from langchain.agents import AgentExecutor, create_tool_calling_agent
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.tools import BaseTool
from langchain_groq import ChatGroq
from pydantic import BaseModel

from config import get_settings
from utils import events, run_context
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

Schema = TypeVar("Schema", bound=BaseModel)

_llms: dict[str, ChatGroq] = {}


def get_llm(model: str | None = None) -> ChatGroq:
    """
    Shared Groq client, one per model.

    Cached because instantiating a client per agent run leaks connections
    under load, and every agent uses identical settings.
    """
    model = model or settings.groq_model
    if model not in _llms:
        if not settings.groq_api_key:
            raise RuntimeError(
                "GROQ_API_KEY is not set. Copy .env.example to .env and fill it in."
            )
        extra = (
            {"reasoning_effort": settings.reasoning_effort}
            if settings.reasoning_effort
            else {}
        )
        _llms[model] = ChatGroq(
            model=model,
            api_key=settings.groq_api_key,
            temperature=settings.llm_temperature,
            max_tokens=settings.llm_max_tokens,
            max_retries=settings.llm_max_retries,
            model_kwargs=extra,
        )
    return _llms[model]


async def extract(schema: type[Schema], prompt: str) -> Schema:
    """
    Turn finished prose into a validated `schema` instance.

    Runs on the smaller model: the judgement has been made, this only reshapes
    it. One extra attempt covers a malformed reply. After that it raises, so
    the job is retried. Inventing a middling score here once hid a rate limit
    and swallowed a risk alert.
    """
    structured = get_llm(settings.groq_fast_model).with_structured_output(schema)
    for attempt in (1, 2):
        try:
            result = await structured.ainvoke(prompt)
            return result if isinstance(result, schema) else schema(**result)
        except Exception as e:
            logger.warning(
                "extraction_failed", schema=schema.__name__, attempt=attempt, error=str(e)
            )
            if attempt == 2:
                raise
    raise AssertionError("unreachable")


async def fetch(step: str, tool: str, work: Awaitable[str]) -> str:
    """Wait for some evidence and show it on the dashboard as a tool call."""
    await events.publish(events.TOOL_CALL, agent=step, tool=tool, args="")
    text = await work
    await events.publish(events.TOOL_RESULT, agent=step, preview=text[:400])
    return text


async def write(step: str, system_prompt: str, material: str) -> str:
    """
    One model call that turns material the code has gathered into text.

    An empty answer raises, for the same reason as in run_agent().
    """
    reply = await get_llm().ainvoke([("system", system_prompt), ("human", material)])
    text = str(reply.content).strip()
    await events.publish(events.AGENT_OUTPUT, agent=step, tool_calls=0, output=text[:4000])
    logger.info("text_written", step=step, characters=len(text))
    if not text:
        raise RuntimeError(f"{step} finished without writing an answer")
    return text


class SequentialToolCalling:
    """
    Wraps a chat model so that binding tools also disables parallel tool calls.

    Why a wrapper rather than `llm.bind(parallel_tool_calls=False)`:
    `create_tool_calling_agent` calls `llm.bind_tools(tools)` on whatever it is
    given. On an already-bound model that call proxies through to the
    underlying model and returns a *fresh* binding carrying only the tools —
    silently dropping any kwargs bound earlier. The setting looks applied and
    isn't. Overriding `bind_tools` puts the kwarg on the same binding as the
    tools, where it survives.

    Everything else proxies to the wrapped model, so this stays a drop-in.
    """

    def __init__(self, inner: BaseChatModel):
        self._inner = inner

    def bind_tools(self, tools, **kwargs):
        kwargs.setdefault("parallel_tool_calls", False)
        return self._inner.bind_tools(tools, **kwargs)

    def __getattr__(self, item):
        return getattr(self._inner, item)


def get_agent_llm():
    """
    The model used inside an agent loop.

    Parallel tool calling is off. Left on, the model emits every tool call it
    can think of in one batch — fetch metadata, fetch the diff, read two
    files, post the review, post to Slack — before seeing a single result. It
    then receives six results at once, fails to recognise the work as
    finished, and emits the identical batch again. Observed live: the same
    review posted to the same PR four times in three seconds.

    Sequential calling means each result arrives before the next decision,
    which is what the prompts already assume when they say "work in this
    order". It costs a few extra round trips.
    """
    if not settings.sequential_tool_calls:
        return get_llm()
    return SequentialToolCalling(get_llm())



class NexusTraceCallback(AsyncCallbackHandler):
    """
    Streams the agent's tool usage onto the Nexus event bus.

    LangSmith already captures traces for offline inspection; this handler
    exists so the *live dashboard* can show tool calls as they happen, which
    is what makes the demo legible to a viewer.
    """

    def __init__(self, agent_name: str):
        self.agent_name = agent_name

    async def on_tool_start(self, serialized: dict, input_str: str, **kwargs: Any) -> None:
        await events.publish(
            events.TOOL_CALL,
            agent=self.agent_name,
            tool=(serialized or {}).get("name", "unknown"),
            args=str(input_str)[:400],
        )

    async def on_tool_end(self, output: Any, **kwargs: Any) -> None:
        await events.publish(
            events.TOOL_RESULT,
            agent=self.agent_name,
            preview=str(output)[:400],
        )

    async def on_tool_error(self, error: BaseException, **kwargs: Any) -> None:
        await events.publish(
            events.TOOL_RESULT,
            agent=self.agent_name,
            preview=f"ERROR: {error}",
            error=True,
        )


def build_agent(
    *,
    name: str,
    system_prompt: str,
    tools: Sequence[BaseTool],
    max_iterations: int | None = None,
) -> AgentExecutor:
    """
    Build a tool-calling AgentExecutor.

    `system_prompt` may contain `{placeholders}`; they get filled from the
    dict passed to `executor.ainvoke(...)`.
    """
    prompt = ChatPromptTemplate.from_messages(
        [
            ("system", system_prompt),
            ("human", "{input}"),
            MessagesPlaceholder(variable_name="agent_scratchpad"),
        ]
    )

    agent = create_tool_calling_agent(
        llm=get_agent_llm(), tools=list(tools), prompt=prompt
    )

    executor = AgentExecutor(
        agent=agent,
        tools=list(tools),
        verbose=settings.app_env == "development",
        max_iterations=max_iterations or settings.agent_max_iterations,
        handle_parsing_errors=True,
        return_intermediate_steps=True,
    )
    # Stashed rather than passed to the constructor — see run_agent().
    executor.metadata = {"nexus_agent": name}
    return executor


async def run_agent(executor: AgentExecutor, agent_name: str, payload: dict) -> str:
    """
    Invoke an agent and publish its activity to the event bus.

    The trace callback is passed through the invocation *config*, not the
    AgentExecutor constructor. Constructor callbacks are treated as `local`
    by LangChain's callback manager, which means they fire for the chain
    itself but are never inherited by child runs — so tool calls, the most
    interesting thing an agent does, would go unrecorded and the dashboard
    would show nothing between "started" and "finished".

    Returns the agent's text output. Raises if there is none: every agent here
    is asked for a written answer, so an empty one is a failure to be retried,
    not a result to be passed on.
    """
    token = run_context.begin_run()
    try:
        result = await executor.ainvoke(
            payload, config={"callbacks": [NexusTraceCallback(agent_name)]}
        )
    finally:
        run_context.end_run(token)
    output = result.get("output", "")
    if isinstance(output, list):
        # Some providers return content blocks rather than a plain string.
        output = "\n".join(
            block.get("text", "") if isinstance(block, dict) else str(block)
            for block in output
        )
    steps = len(result.get("intermediate_steps", []))
    await events.publish(
        events.AGENT_OUTPUT,
        agent=agent_name,
        tool_calls=steps,
        output=str(output)[:4000],
    )
    logger.info("agent_finished", agent=agent_name, tool_calls=steps)
    if not str(output).strip():
        raise RuntimeError(f"{agent_name} finished without writing an answer")
    return str(output)
