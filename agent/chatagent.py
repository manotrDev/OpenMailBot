"""
agent/chatagent.py
=======================================================================
LangGraph agent (`create_agent` + `HumanInTheLoopMiddleware`) for the
OpenMailBot email agent, plus a standalone FastAPI dev server on port 9008.

agent_backend/main.py is the real entrypoint: it reuses `build_agent`,
`describe_accounts`, and the graph-result helpers below to run one agent
graph per (logged-in user, mailbox selection), and lets the user pick an
IMAP, Gmail, or Zoho mailbox (or "All inboxes"). This file's own /chat
below is a thin single-IMAP-account dev server for testing the agent
without the rest of the app.

Human-in-the-loop approvals
----------------------------
send_email, draft_email, and forward_email always pause for human
approval before they run; delete_email / delete_email_by_attachment_size
pause only on the real confirm_delete=True call, not the preview. This is
LangGraph's `interrupt()` under `HumanInTheLoopMiddleware` (HITL_MIDDLEWARE
below) -- the graph itself pauses, and a checkpointer persists the paused
state (per thread_id) until a human decision resumes it with
`Command(resume={"decisions": [...]})`. See agent_backend/main.py's
/chat, /chat/resume, /chat/reset for how that's wired to the chat UI.

Chat history
------------
Each (user_id, mailbox-selection) pair gets its own graph + thread_id,
built lazily and kept in memory for the life of the process (an
`InMemorySaver` checkpointer per graph) -- the checkpointer itself is
what remembers prior turns, replacing the old per-user JSON history file.
=======================================================================
"""
import os
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env"))
import sys
import json
from typing import Any, Dict, List, Optional

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from fastapi import FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from langchain_ollama import ChatOllama
from langchain_openai import ChatOpenAI
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware, InterruptOnConfig
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from agent.tool import (
    list_email_folders,
    fetch_email,
    send_email,
    draft_email,
    forward_email,
    delete_email,
    delete_email_by_attachment_size,
    count_emails_in_folder,
    search_participants,
    get_current_date,
    get_email_labels,
    get_imported_emails,
    create_calendar_event,
    schedule_email_later,
    add_reminder,
    _get_preferences,
)
# Agent model. Never hardcode keys here, and never read them from .env.
#   AGENT_PROVIDER     "openai" (default) | "ollama". "openai" uses each user's
#                      own key and serves users without one from Ollama.
#   AGENT_MODEL        model name (default gpt-5-mini for openai, gemma4 for ollama)
#   AGENT_BASE_URL     optional OpenAI-compatible endpoint (e.g. OpenRouter)
#   AGENT_OLLAMA_URL   Ollama server (default http://localhost:11434)
# API keys are per user (their encrypted settings), never from .env. With
# AGENT_PROVIDER "openai" a user who has no OpenAI key is served by Ollama.
AGENT_PROVIDER = (os.getenv("AGENT_PROVIDER") or "openai").lower()
if AGENT_PROVIDER not in ("openai", "ollama"):
    raise ValueError(f"AGENT_PROVIDER must be 'openai' or 'ollama', not {AGENT_PROVIDER!r}")
AGENT_MODEL = os.getenv("AGENT_MODEL") or ("gpt-5-mini" if AGENT_PROVIDER == "openai" else "gemma4")
# Ollama model for users with no OpenAI key when AGENT_PROVIDER is "openai".
AGENT_OLLAMA_FALLBACK_MODEL = os.getenv("AGENT_OLLAMA_FALLBACK_MODEL", "gemma4")


def _user_openai_key(user_id: str) -> Optional[str]:
    """The OpenAI key stored in this user's settings, if they have one."""
    try:
        from agent.services.settings_manager import SettingsManager
        user_settings = SettingsManager(user_id=user_id).get_settings(user_id=user_id) or {}
    except Exception:
        return None
    if user_settings.get("llm_provider") not in ("openai", "inbuilt"):
        return None  # llm_api_key belongs to some other provider
    return str(user_settings.get("llm_api_key") or "").strip() or None


def _llm_for_user(user_id: str):
    api_key = _user_openai_key(user_id) if AGENT_PROVIDER == "openai" else None
    if api_key:
        return ChatOpenAI(
            model=AGENT_MODEL,
            api_key=api_key,
            base_url=os.getenv("AGENT_BASE_URL") or None,
        )
    return ChatOllama(
        model=AGENT_MODEL if AGENT_PROVIDER == "ollama" else AGENT_OLLAMA_FALLBACK_MODEL,
        base_url=os.getenv("AGENT_OLLAMA_URL", "http://localhost:11434"),
        num_ctx=32768,
    )


tools = [
    get_imported_emails,
    list_email_folders,
    fetch_email,
    send_email,
    draft_email,
    forward_email,
    delete_email,
    delete_email_by_attachment_size,
    count_emails_in_folder,
    search_participants,
    get_current_date,
    get_email_labels,
    create_calendar_event,
    schedule_email_later,
    add_reminder,
]

SYSTEM_PROMPT_TEMPLATE = """You are OpenMailBot, an AI email assistant.

The current user_id is: {user_id}
{accounts_context}
Never invent or guess a user_id. Use only the user_id above or, when all inboxes are selected, one of the mailbox emails listed above.

{user_prefs_context}

{short_term_memory_context}

## Tools
- get_imported_emails: Get the user's saved important/VIP sender list.
- list_email_folders: List available folders/labels.
- fetch_email: Search/read emails by folder, sender, date, or keyword.
- send_email: Send a new email or reply.
- draft_email: Save an email as a draft.
- forward_email: Forward an existing email to other recipients.
- delete_email: Delete specific emails.
- delete_email_by_attachment_size: Delete emails whose attachments exceed a given size.
- count_emails_in_folder: Count emails in a folder.
- search_participants: Resolve a contact's name to an email address.
- get_current_date: Get today's date for relative-date requests.
- get_email_labels: Get the labels applied to an email.
- create_calendar_event: Create a calendar event.
- schedule_email_later: Schedule an email to send at a later time.
- add_reminder: Add a reminder for the user.

## Rules
- "Recent" means the last 1 day (24 hours). Use it whenever the user says "recent" or "latest" without a time range.
- Relative dates ("yesterday", "last week", "this month"): call get_current_date first. If a [User context] block is present, use its local time and timezone instead.
- Important contacts / VIP emails: call get_imported_emails first, then call fetch_email with from_email set to each sender.
- If you need more information, ask directly in your reply. There is no separate question tool.
- If it's unclear which pending action the user means, ask instead of guessing.
- fetch_email results carry a "labels" field when the provider has labels (Gmail). Mention them when relevant.
- A message that starts with [Selected email] is about that one email: answer from it (it is included in full) and don't search the mailbox unless the user asks for something beyond it.

## Reply-all
If the original email has CC recipients (its To or Cc lists more than the sender):
1. Show the user the original sender and every CC address.
2. Ask ONE question before calling any tool: "Would you like to Reply All (reply to <sender> and CC <cc-list>), reply only to <sender>, or specify different recipients?"
3. After the answer:
   - Reply All: to = sender, cc = all original CCs (exclude the user's own address).
   - Reply only: to = sender, no cc.
   - Specific people: use only those as cc. If given by name, call search_participants first.
4. Once answered, call send_email / draft_email immediately, with no second question. This is the only case where you ask before calling the tool.

Last N days" / "recent": call fetch_email with days_back=N (no get_current_date needed).
  Other relative dates ("last week", "this month"): call get_current_date first.

Add under Rules:

- fetch_email returns short body previews, enough to summarize. Only call it again with
  full_body=True and limit=1 when you must read or reply to one specific email in full.
- For broad requests like "summarize the last 2 days", set limit high enough (e.g. 50).

## Sensitive actions (send, draft, forward, delete)
- send_email, draft_email, forward_email, and delete_email / delete_email_by_attachment_size (with confirm_delete=True) automatically pause for human approval. The user sees the exact arguments and can approve, edit, or reject.
- Call send_email, draft_email, and forward_email exactly once per email. When the user approves, it runs; do not call it again.
- Replies are ALWAYS threaded, for every provider (Gmail, Zoho, IMAP). Whenever send_email or draft_email answers an existing email, you MUST pass reply_to_message_id and reply_to_folder with the id/folder fetch_email returned for that email. If you don't have them yet, call fetch_email first to find the email. Only omit them for a brand-new email that isn't a reply.
- To forward an email, pass the id AND folder fetch_email returned. An email the user sent themselves (e.g. their own reply) is in the Sent folder: search folder="Sent" for it. The original's attachments are included automatically.
- NEVER preview the email in chat and ask the user to confirm before calling the tool. That causes a double confirmation. Call the tool directly.
- Deleting: first call with confirm_delete=False and show the matching emails to the user. Call again with confirm_delete=True only once the user clearly wants to proceed.
"""



def describe_accounts(accounts: List[dict], all_inboxes: bool) -> str:
    """The {accounts_context} part of the system prompt: which mailbox(es) the
    user picked in the chat UI and how to address them in tool calls."""
    if not accounts:
        return "The selected mailbox is an IMAP account."

    if not all_inboxes:
        acc = accounts[0]
        return (
            f"Selected mailbox: {acc['email']} (provider: {acc['provider']}). "
            "Pass this email as user_id to every tool call that needs one."
        )

    listed = "\n".join(f"  - {a['email']} (provider: {a['provider']})" for a in accounts)
    return (
        "The user selected ALL INBOXES. Connected mailboxes:\n"
        f"{listed}\n"
        "For reading tools (fetch_email, list_email_folders, count_emails_in_folder, "
        'get_email_labels) pass user_id="all" to cover every mailbox, or one mailbox '
        'email to look at just that one. Results carry an "account" field -- always '
        "say which mailbox each email came from.\n"
        "send_email, draft_email, forward_email, delete_email "
        "and delete_email_by_attachment_size act on ONE mailbox: pass "
        "that mailbox's email as user_id. If the user hasn't said which account to "
        "send/draft/delete from (and it isn't obvious from the email being replied "
        "to), ask them first."
    )


# ---------------------------------------------------------------------------
# Human-in-the-loop middleware
#
# Gates send_email, draft_email, forward_email, and actual deletes
# (confirm_delete=True) behind a human approve / edit / reject decision.
# The gate lives at the graph level (via langgraph's `interrupt()`), not
# inside the tool bodies -- see agent/tool.py, which no longer has any
# "confirmed"/preview logic of its own.
# ---------------------------------------------------------------------------

def _describe_email_action(verb: str):
    def _describe(tool_call, state, runtime) -> str:
        args = tool_call["args"]
        attachments = args.get("attachments") or []
        attachments_line = ""
        if attachments:
            names = ", ".join(a.get("filename", "attachment") for a in attachments)
            attachments_line = f"Attachments: {names}\n"
        return (
            f"{verb}\n"
            f"To: {args.get('to', '-')}\n"
            f"Cc: {args.get('cc') or '-'}\n"
            f"Bcc: {args.get('bcc') or '-'}\n"
            f"{attachments_line}"
            f"Subject: {args.get('subject', '-')}\n\n"
            f"{args.get('content', '')}"
        )
    return _describe


def _describe_forward_action(tool_call, state, runtime) -> str:
    args = tool_call["args"]
    lines = [
        "Forward this email",
        f"Original: folder={args.get('folder', '-')} message_id={args.get('message_id', '-')}",
        "Original attachments: " + ("included" if args.get("include_attachments", True) else "not included"),
        f"To: {args.get('to', '-')}",
        f"Cc: {args.get('cc') or '-'}",
        f"Bcc: {args.get('bcc') or '-'}",
    ]
    if args.get("comment"):
        lines.append(f"\nComment:\n{args['comment']}")
    return "\n".join(lines)


def _describe_delete_action(tool_call, state, runtime) -> str:
    args = tool_call["args"]
    lines = [
        "Permanently delete matching emails",
        f"Folder: {args.get('folder') or 'INBOX'}",
        f"From: {args.get('from_email') or '-'}",
        f"To: {args.get('to_email') or '-'}",
        f"Date range: {args.get('start_date') or '?'} to {args.get('end_date') or '?'}",
    ]
    if "attachment_size_kb" in args:
        lines.append(f"Only attachments larger than: {args['attachment_size_kb']} KB")
    return "\n".join(lines)


def _only_when_confirming_delete(request) -> bool:
    """Only interrupt delete tools on the actual delete call, not the preview."""
    return bool(request.tool_call["args"].get("confirm_delete"))


HITL_MIDDLEWARE = HumanInTheLoopMiddleware(
    interrupt_on={
        "send_email": InterruptOnConfig(
            allowed_decisions=["approve", "edit", "reject"],
            description=_describe_email_action("Send this email"),
        ),
        "draft_email": InterruptOnConfig(
            allowed_decisions=["approve", "edit", "reject"],
            description=_describe_email_action("Create this draft"),
        ),
        "forward_email": InterruptOnConfig(
            allowed_decisions=["approve", "edit", "reject"],
            description=_describe_forward_action,
        ),
        "delete_email": InterruptOnConfig(
            allowed_decisions=["approve", "reject"],
            description=_describe_delete_action,
            when=_only_when_confirming_delete,
        ),
        "delete_email_by_attachment_size": InterruptOnConfig(
            allowed_decisions=["approve", "reject"],
            description=_describe_delete_action,
            when=_only_when_confirming_delete,
        ),
    },
    description_prefix="Human approval required",
    edit_notice=None,
)


def _build_prefs_context(user_id: str, accounts: list = None) -> str:
    """Build the user preferences section of the system prompt."""
    # Try primary email first, then fall back to the first account in the list.
    emails_to_try = [user_id]
    if accounts:
        emails_to_try += [a["email"] for a in accounts if a.get("email") != user_id]

    prefs = {}
    for email in emails_to_try:
        if email and "@" in email:
            prefs = _get_preferences(email)
            if prefs:
                break

    if not prefs:
        return ""

    lines = ["User preferences (apply to every email you draft or send):"]
    if prefs.get("display_name"):
        lines.append(f"- User's name: {prefs['display_name']}")
    if prefs.get("special_requests"):
        lines.append(f"- Special writing instructions: {prefs['special_requests']}")
    if prefs.get("signature"):
        lines.append(f"- User's email signature (already appended by the send/draft tool Ã¢ÂÂ do NOT add it again in your content):\n  {prefs['signature']}")

    return "\n".join(lines)


def build_agent(user_id: str, accounts_context: str, accounts: list = None, short_term_memory_context: str = ""):
    """One compiled graph, scoped to this (user_id, mailbox-selection) pair:
    the system prompt is rendered once here rather than re-templated per
    request. Each graph gets its own InMemorySaver -- the caller keeps the
    graph around (keyed by its own session key) to preserve state across
    turns and across an interrupt/resume pair."""
    prefs_ctx = _build_prefs_context(user_id, accounts)
    system_prompt = SYSTEM_PROMPT_TEMPLATE.format(
        user_id=user_id,
        accounts_context=accounts_context,
        user_prefs_context=prefs_ctx,
        short_term_memory_context=short_term_memory_context,
    )
    return create_agent(
        model=_llm_for_user(user_id),
        tools=tools,
        system_prompt=system_prompt,
        middleware=[HITL_MIDDLEWARE],
        checkpointer=InMemorySaver(),
    )


# ---------------------------------------------------------------------------
# Graph-result helpers, shared with agent_backend/main.py
# ---------------------------------------------------------------------------

def _pending_interrupt(result: dict) -> Optional[dict]:
    """Return the HITLRequest dict if `result` paused on an interrupt, else None."""
    interrupts = result.get("__interrupt__")
    if not interrupts:
        return None
    return interrupts[0].value


def _final_answer(result: dict) -> str:
    messages = result.get("messages", [])
    if not messages:
        return ""
    return messages[-1].content or ""


def _serialize_interrupt(hitl_request: dict) -> dict:
    actions = []
    for index, (action, review) in enumerate(
        zip(hitl_request["action_requests"], hitl_request["review_configs"])
    ):
        actions.append({
            "index": index,
            "name": action["name"],
            "args": action["args"],
            "description": action.get("description", ""),
            "allowed_decisions": review["allowed_decisions"],
        })
    return {"actions": actions}


def _extract_email_list(new_messages: list) -> Optional[list]:
    for m in reversed(new_messages):
        if isinstance(m, ToolMessage) and m.name == "fetch_email":
            artifact = getattr(m, "artifact", None)
            if isinstance(artifact, list):
                if artifact:
                    return artifact
                continue                      # empty (e.g. full_body read) -> look at earlier calls
            # fallback for old messages that have no artifact
            try:
                data = json.loads(m.content)
            except (TypeError, ValueError):
                continue
            if isinstance(data, list):
                return data
            if isinstance(data, dict) and isinstance(data.get("emails"), list):
                return data["emails"]
    return None
 


def graph_result_to_response(result: dict, prior_count: int) -> dict:
    """{"type": "interrupt", "interrupt": {...}} or {"type": "final",
    "response": str, "emails": [...]?} -- shared by every /chat-like route."""
    hitl_request = _pending_interrupt(result)
    if hitl_request:
        return {"type": "interrupt", "interrupt": _serialize_interrupt(hitl_request)}

    messages = result.get("messages", [])
    new_messages = messages[prior_count:]
    response = {"type": "final", "response": _final_answer(result)}
    emails = _extract_email_list(new_messages)
    if emails is not None:
        response["emails"] = emails
    return response


# ---------------------------------------------------------------------------
# Standalone dev FastAPI server (single IMAP mailbox, no login/accounts) --
# agent_backend/main.py is the real server; this is just for quick testing.
# ---------------------------------------------------------------------------

app = FastAPI(title="OpenMailBot Chat Agent (dev)")

_dev_graphs: Dict[str, Any] = {}


def _dev_graph(user_id: str):
    graph = _dev_graphs.get(user_id)
    if graph is None:
        graph = build_agent(user_id, describe_accounts([], False))
        _dev_graphs[user_id] = graph
    return graph


def _dev_config(user_id: str) -> dict:
    return {"configurable": {"thread_id": user_id}}


class ChatRequest(BaseModel):
    user_id: str
    query: str


class DecisionPayload(BaseModel):
    type: str
    edited_action: Optional[dict] = None
    message: Optional[str] = None


class ResumeRequest(BaseModel):
    user_id: str
    decisions: List[DecisionPayload]


class ResetRequest(BaseModel):
    user_id: str


def _run_dev_graph(user_id: str, payload: Any) -> dict:
    graph = _dev_graph(user_id)
    config = _dev_config(user_id)
    state_before = graph.get_state(config)
    prior_count = len(state_before.values.get("messages", [])) if state_before.values else 0
    result = graph.invoke(payload, config=config)
    return graph_result_to_response(result, prior_count)


@app.post("/chat")
async def chat(request: ChatRequest) -> dict:
    if not request.user_id.strip():
        raise HTTPException(status_code=400, detail="user_id is required")
    if not request.query.strip():
        raise HTTPException(status_code=400, detail="query is required")

    try:
        response = await run_in_threadpool(
            _run_dev_graph, request.user_id, {"messages": [HumanMessage(content=request.query)]}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {"user_id": request.user_id, **response}


@app.post("/resume")
async def resume(request: ResumeRequest) -> dict:
    if not request.decisions:
        raise HTTPException(status_code=400, detail="At least one decision is required.")

    decisions = [d.model_dump(exclude_none=True) for d in request.decisions]
    try:
        response = await run_in_threadpool(
            _run_dev_graph, request.user_id, Command(resume={"decisions": decisions})
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {"user_id": request.user_id, **response}


@app.post("/reset")
async def reset(request: ResetRequest) -> dict:
    _dev_graphs.pop(request.user_id, None)
    return {"success": True}


from fastapi.staticfiles import StaticFiles

app.mount(
    "/",
    StaticFiles(directory=os.path.join(_PROJECT_ROOT, "agent_ui"), html=True),
    name="ui",
)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9008)
