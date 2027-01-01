"""Web server for the support agent: the API, and the page from streamlit_app.py.

The loop, the tools and the rules are the ones in agent.py.

    python web_app.py                then open http://127.0.0.1:8000
    python web_app.py --port 9000

A question is answered as a stream of JSON lines, one event per line:
    tool_start, tool_end    a tool call and its result
    approval                the agent wants to act; it waits for POST .../approve
    answer or error         the end of the turn
An empty line is sent every second in between, so both sides notice when the other is gone.

Customers sign in with an email and a password from setup_data.py. With JWKS_URL, JWT_AUDIENCE and
JWT_ISSUER set, a token from your login provider is needed instead.
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import sys
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import dataclass, field
from pathlib import Path

import jwt
import streamlit
from dotenv import load_dotenv
from groq import APIError
from langfuse import get_client, propagate_attributes
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from agent import HERE, SYSTEM, ModelFn, Toolbox, groq_model, run_agent
from local_tools import query_orders
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from setup_data import DEMO_PASSWORDS, DEMO_TODAY, SHOP_DB, build

log = logging.getLogger("web_app")
MAX_QUESTION_CHARS = 2000
MAX_QUESTIONS_PER_MINUTE = 10  # for each customer
MAX_SIGN_INS_PER_MINUTE = 5  # for each email address
SIGN_IN_COOKIE, SIGN_IN_SECONDS = "sign_in", 12 * 60 * 60
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
LOGIN_SETTINGS = ("JWKS_URL", "JWT_AUDIENCE", "JWT_ISSUER")

LoginFn = Callable[[Request], str]  # returns the customer id, or raises a 401

ORDERS_SQL = """
SELECT o.order_id, o.order_date, o.status, s.estimated_date, s.delivered_date,
       i.line, i.quantity, i.unit_price, p.name
FROM orders o JOIN order_items i USING (order_id) JOIN products p USING (product_id)
LEFT JOIN shipments s USING (order_id)
ORDER BY o.order_date DESC, o.order_id DESC, i.line
"""


@dataclass
class Session:
    """One chat. The messages are also saved in chats.db, so the chat survives a restart."""
    customer_id: str
    messages: list[dict]
    id: str = field(default_factory=lambda: f"web-{uuid.uuid4()}")
    task: asyncio.Task | None = None  # the turn being worked on
    approval: tuple[str, asyncio.Future] | None = None  # (id, the customer's answer)

    @property
    def busy(self) -> bool:
        return self.task is not None and not self.task.done()


# ---------------------------------------------------------------------------
# Saved chats
# ---------------------------------------------------------------------------
def open_chats(app: Starlette) -> sqlite3.Connection:
    db = sqlite3.connect(app.state.chats_db)
    db.execute("CREATE TABLE IF NOT EXISTS chats (id TEXT PRIMARY KEY, customer_id TEXT, messages TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS sign_ins (token_hash TEXT PRIMARY KEY, customer_id TEXT, expires REAL)")
    return db


def save_chat(app: Starlette, session: Session) -> None:
    with closing(open_chats(app)) as db, db:
        db.execute("INSERT INTO chats VALUES (?, ?, ?) ON CONFLICT (id) DO UPDATE SET messages = excluded.messages",
                   (session.id, session.customer_id, json.dumps(session.messages)))


def load_chat(app: Starlette, session_id: str) -> Session | None:
    with closing(open_chats(app)) as db:
        row = db.execute("SELECT customer_id, messages FROM chats WHERE id = ?", (session_id,)).fetchone()
    return Session(row[0], json.loads(row[1]), id=session_id) if row else None


def list_chats(app: Starlette, customer_id: str) -> list[dict]:
    """The customer's saved chats, newest first. The title is the first question: message 0 is the system prompt."""
    with closing(open_chats(app)) as db:
        rows = db.execute("SELECT id, json_extract(messages, '$[1].content') FROM chats"
                          " WHERE customer_id = ? ORDER BY rowid DESC LIMIT 50", (customer_id,)).fetchall()
    return [{"id": chat_id, "title": title[:80]} for chat_id, title in rows]


def chat_turns(messages: list[dict]) -> list[dict]:
    """A saved chat as questions with the same events ask() streams, so the page draws both the same way."""
    turns: list[dict] = []
    for m in messages[1:]:
        if m["role"] == "user":
            turns.append({"question": m["content"], "events": []})
        elif m["role"] == "tool":
            turns[-1]["events"].append({"type": "tool_end", "id": m["tool_call_id"], "result": m["content"],
                                        "is_error": m["content"].startswith("ERROR ")})
        elif calls := m.get("tool_calls"):
            turns[-1]["events"] += [{"type": "tool_start", "id": c["id"], "name": c["function"]["name"],
                                     "args": c["function"]["arguments"]} for c in calls]
        else:
            turns[-1]["events"].append({"type": "answer", "status": "done", "text": m["content"]})
    return turns


# ---------------------------------------------------------------------------
# Login and limits
# ---------------------------------------------------------------------------
def token_login(jwks_url: str, audience: str, issuer: str) -> LoginFn:
    """Reads the customer id from a signed token, so the page cannot choose someone else."""
    keys = jwt.PyJWKClient(jwks_url)

    def login(request: Request) -> str:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(401, "Please sign in")
        try:
            claims = jwt.decode(token, keys.get_signing_key_from_jwt(token).key, algorithms=["RS256"],
                                audience=audience, issuer=issuer, options={"require": ["exp", "customer_id"]})
        except jwt.PyJWKClientConnectionError:
            raise HTTPException(503, "The login service cannot be reached") from None
        except jwt.PyJWTError:
            raise HTTPException(401, "Please sign in again") from None
        return str(claims["customer_id"])
    return login


def hash_token(token: str) -> str:
    """Only the hash is stored, so a copy of chats.db cannot be used to sign in."""
    return hashlib.sha256(token.encode()).hexdigest()


def find_sign_in(app: Starlette, token: str) -> str:
    """The customer a sign-in token belongs to."""
    with closing(open_chats(app)) as db:
        row = db.execute("SELECT customer_id FROM sign_ins WHERE token_hash = ? AND expires > ?",
                         (hash_token(token), time.time())).fetchone()
    if row is None:
        raise HTTPException(401, "Please sign in")
    return row[0]


def cookie_login(request: Request) -> str:
    """Reads the customer id from the cookie that sign_in() gave out."""
    return find_sign_in(request.app, request.cookies.get(SIGN_IN_COOKIE, ""))


def with_cookie(request: Request, token: str) -> Response:
    response = JSONResponse({"ok": True})
    # httponly: scripts cannot read it. samesite: other websites cannot use it.
    response.set_cookie(SIGN_IN_COOKIE, token, max_age=SIGN_IN_SECONDS, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https")
    return response


def login_from_settings() -> LoginFn | None:
    """The login provider from the settings, or None for the demo passwords."""
    settings = [os.environ.get(name) for name in LOGIN_SETTINGS]
    if any(settings) and not all(settings):  # never fall back to the demo passwords because of a typing mistake
        raise ValueError(f"Set all of {', '.join(LOGIN_SETTINGS)}, or none of them.")
    return token_login(*settings) if all(settings) else None


async def signed_in_customer(request: Request) -> str:
    return await asyncio.to_thread(request.app.state.login or cookie_login, request)  # may fetch the login keys


def check_rate(app: Starlette, who: str, limit: int, what: str) -> None:
    now, times = time.monotonic(), app.state.recent[who]
    while times and now - times[0] >= 60:
        times.popleft()
    if len(times) >= limit:
        raise HTTPException(429, f"Too many {what}. Please wait a minute.")
    times.append(now)


class WebToolbox(Toolbox):
    """The same tools as the command line, but each call is also reported to the page."""

    def __init__(self, *args, emit) -> None:
        super().__init__(*args)
        self.emit = emit

    async def run(self, name: str, raw_args: str) -> tuple[str, dict, bool]:
        call_id = uuid.uuid4().hex
        self.emit({"type": "tool_start", "id": call_id, "name": name, "args": raw_args})
        text, args, is_error = await super().run(name, raw_args)
        self.emit({"type": "tool_end", "id": call_id, "result": text, "is_error": is_error})
        return text, args, is_error


async def run_turn(app: Starlette, session: Session, question: str, events: asyncio.Queue) -> None:
    """Answer one question. Puts events on the queue, then None when the turn is over."""
    async def approve(name: str, args: dict) -> bool:
        approval_id, answer = uuid.uuid4().hex, asyncio.get_running_loop().create_future()
        session.approval = (approval_id, answer)
        events.put_nowait({"type": "approval", "id": approval_id, "name": name, "args": args})
        try:
            return await answer
        finally:
            session.approval = None

    try:
        mcp, mcp_tools = app.state.mcp[session.customer_id]
        toolbox = WebToolbox(mcp, mcp_tools, session.customer_id, approve, emit=events.put_nowait)
        # Work on a copy: a turn that fails or is stopped can leave a tool call without
        # a result, and the model API rejects a history like that.
        messages = [*session.messages, {"role": "user", "content": question}]
        with (
            propagate_attributes(user_id=session.customer_id, session_id=session.id),
            get_client().start_as_current_observation(as_type="span", name="support-question") as root,
        ):
            root.update(input=question)
            result = await run_agent(messages, toolbox, app.state.call_model, log=log.debug)
            root.update(output=result.answer, metadata={"status": result.status})
        session.messages = messages
        try:
            save_chat(app, session)
        except sqlite3.Error:  # the customer should still get the answer
            log.exception("chat could not be saved")
        events.put_nowait({"type": "answer", "status": result.status, "text": result.answer})
    except APIError as exc:
        log.warning("model call failed: %s", exc)
        events.put_nowait({"type": "error", "text": f"The model could not be reached: {exc}"})
    except Exception:
        log.exception("turn failed")
        events.put_nowait({"type": "error", "text": "Something went wrong. The server window has the details."})
    finally:
        events.put_nowait(None)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
async def read_json(request: Request) -> dict:
    # Insisting on this header stops other websites from posting here: browsers only
    # send it across sites after asking the server, and this one never agrees.
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "Send application/json")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "Invalid JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "Send a JSON object")
    return body


async def get_session(request: Request) -> Session:
    customer_id = await signed_in_customer(request)
    sessions, session_id = request.app.state.sessions, request.path_params["session_id"]
    session = sessions.get(session_id) or load_chat(request.app, session_id)
    # Same answer for "does not exist" and "belongs to someone else".
    if session is None or session.customer_id != customer_id:
        raise HTTPException(404, "This chat has ended. Start a new one.")
    sessions[session_id] = session
    return session


async def me(request: Request) -> Response:
    """Who is signed in, or null. The page asks this first, to choose between the sign-in form and the chat."""
    try:
        customer_id = await signed_in_customer(request)
        customer = {"id": customer_id, "name": request.app.state.customers.get(customer_id, customer_id)}
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        customer = None
    return JSONResponse({"customer": customer, "password_login": request.app.state.login is None})


async def sign_in(request: Request) -> Response:
    body, app = await read_json(request), request.app
    if app.state.login:
        raise HTTPException(404, "Sign in with your login provider")
    email, password = str(body.get("email", "")).strip().lower(), str(body.get("password", ""))
    check_rate(app, f"sign-in {email}", MAX_SIGN_INS_PER_MINUTE, "attempts")
    customer_id = app.state.emails.get(email)
    expected = DEMO_PASSWORDS.get(customer_id, "")
    # The same message for both mistakes, so nobody can find out who is a customer.
    if not hmac.compare_digest(password.encode(), expected.encode()) or not expected:
        raise HTTPException(403, "Wrong email or password")
    token = secrets.token_urlsafe(32)
    with closing(open_chats(app)) as db, db:
        db.execute("DELETE FROM sign_ins WHERE expires <= ?", (time.time(),))
        db.execute("INSERT INTO sign_ins VALUES (?, ?, ?)",
                   (hash_token(token), customer_id, time.time() + SIGN_IN_SECONDS))
    return with_cookie(request, token)


async def keep_sign_in(request: Request) -> Response:
    """Streamlit signs in on the server, so the browser calls this to get the cookie itself."""
    token = str((await read_json(request)).get("token", ""))
    find_sign_in(request.app, token)
    return with_cookie(request, token)


async def sign_out(request: Request) -> Response:
    await read_json(request)
    with closing(open_chats(request.app)) as db, db:
        db.execute("DELETE FROM sign_ins WHERE token_hash = ?",
                   (hash_token(request.cookies.get(SIGN_IN_COOKIE, "")),))
    response = JSONResponse({"ok": True})
    response.delete_cookie(SIGN_IN_COOKIE, httponly=True, samesite="strict")
    return response


async def new_session(request: Request) -> Response:
    await read_json(request)
    customer_id = await signed_in_customer(request)
    if customer_id not in request.app.state.customers:
        raise HTTPException(400, "Unknown customer")
    session = Session(customer_id, [{"role": "system", "content": SYSTEM.format(today=DEMO_TODAY)}])
    request.app.state.sessions[session.id] = session
    return JSONResponse({"session_id": session.id, "today": DEMO_TODAY})


async def chats(request: Request) -> Response:
    return JSONResponse(list_chats(request.app, await signed_in_customer(request)))


async def open_chat(request: Request) -> Response:
    session = await get_session(request)
    return JSONResponse({"session_id": session.id, "today": DEMO_TODAY, "turns": chat_turns(session.messages)})


async def account(request: Request) -> Response:
    """The orders and returns shown beside the chat. Does not involve the model."""
    customer_id = (await get_session(request)).customer_id
    table = json.loads(await asyncio.to_thread(query_orders, ORDERS_SQL, customer_id))
    orders: dict[int, dict] = {}
    for values in table["rows"]:
        row = dict(zip(table["columns"], values))
        item = {k: row.pop(k) for k in ("line", "quantity", "unit_price", "name")}
        orders.setdefault(row["order_id"], {**row, "items": []})["items"].append(item)
    returns = await request.app.state.mcp[customer_id][0].call_tool("list_returns", {})
    if returns.is_error:
        raise HTTPException(502, "The returns system did not answer")
    return JSONResponse({"orders": list(orders.values()), "returns": returns.structured_content["result"]})


async def ask(request: Request) -> Response:
    session = await get_session(request)
    question = (await read_json(request)).get("question")
    if not isinstance(question, str) or not question.strip():
        raise HTTPException(400, "Ask a question")
    if len(question) > MAX_QUESTION_CHARS:
        raise HTTPException(400, f"Keep the question under {MAX_QUESTION_CHARS} characters")
    if session.busy:
        raise HTTPException(409, "Still working on the previous question")
    check_rate(request.app, session.customer_id, MAX_QUESTIONS_PER_MINUTE, "questions")
    events: asyncio.Queue = asyncio.Queue()
    task = session.task = asyncio.create_task(run_turn(request.app, session, question.strip(), events))

    async def stream():
        try:
            while True:
                try:
                    event = await asyncio.wait_for(events.get(), timeout=1)
                except TimeoutError:
                    if task.done() or await request.is_disconnected():
                        return
                    yield "\n"
                    continue
                if event is None:
                    return
                yield json.dumps(event, ensure_ascii=False) + "\n"
        finally:
            task.cancel()  # page closed: do not leave an approval waiting. No effect on a finished turn.

    return StreamingResponse(stream(), media_type="application/x-ndjson")


async def approve(request: Request) -> Response:
    session, body = await get_session(request), await read_json(request)
    if session.approval is None or session.approval[0] != body.get("approval_id") or session.approval[1].done():
        raise HTTPException(409, "This request is no longer waiting for an answer")
    session.approval[1].set_result(body.get("allow") is True)
    return JSONResponse({"ok": True})


async def stop(request: Request) -> Response:
    session = await get_session(request)
    await read_json(request)
    if session.busy:
        session.task.cancel()
        await asyncio.wait([session.task])
    return JSONResponse({"ok": True})


async def on_error(_: Request, exc: HTTPException) -> Response:
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


# ---------------------------------------------------------------------------
# Start-up
# ---------------------------------------------------------------------------
def create_app(call_model: ModelFn, returns_db: Path = SHOP_DB.parent / "returns.db",
               login: LoginFn | None = None) -> Starlette:
    @asynccontextmanager
    async def lifespan(app: Starlette):
        if not SHOP_DB.exists():
            build()
        with closing(sqlite3.connect(SHOP_DB)) as db:
            app.state.customers = dict(db.execute("SELECT customer_id, name FROM customers ORDER BY customer_id"))
            app.state.emails = dict(db.execute("SELECT lower(email), customer_id FROM customers"))
        app.state.call_model, app.state.sessions, app.state.mcp = call_model, {}, {}
        app.state.login, app.state.recent = login, defaultdict(deque)
        app.state.chats_db = returns_db.with_name("chats.db")
        async with AsyncExitStack() as stack:
            # One returns server per customer, because its customer id is fixed when it starts.
            for customer_id in app.state.customers:
                client = await stack.enter_async_context(Client(StdioServerParameters(
                    command=sys.executable,
                    args=[str(HERE / "returns_server.py"), customer_id, str(SHOP_DB), str(returns_db)])))
                app.state.mcp[customer_id] = (client, (await client.list_tools()).tools)
            yield

    return Starlette(
        lifespan=lifespan,
        routes=[
            Route("/api/me", me),
            Route("/api/sign-in", sign_in, methods=["POST"]),
            Route("/api/keep-sign-in", keep_sign_in, methods=["POST"]),
            Route("/api/sign-out", sign_out, methods=["POST"]),
            Route("/api/sessions", chats, methods=["GET"]),
            Route("/api/sessions", new_session, methods=["POST"]),
            Route("/api/sessions/{session_id}", open_chat),
            Route("/api/sessions/{session_id}/account", account),
            Route("/api/sessions/{session_id}/ask", ask, methods=["POST"]),
            Route("/api/sessions/{session_id}/approve", approve, methods=["POST"]),
            Route("/api/sessions/{session_id}/stop", stop, methods=["POST"]),
        ],
        middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)],
        exception_handlers={HTTPException: on_error},
    )


def with_page(api: Starlette) -> streamlit.App:
    """Streamlit serves the page and passes everything under /api on to the API, so one command starts both."""
    return streamlit.App(
        HERE / "streamlit_app.py",
        lifespan=lambda _: api.router.lifespan_context(api),
        routes=[Route("/api/{path:path}", api)],
        middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Web page for the support agent")
    parser.add_argument("--port", type=int, default=8000)
    port = parser.parse_args().port
    load_dotenv(HERE.parent / ".env")
    if not os.environ.get("GROQ_API_KEY"):
        sys.exit("GROQ_API_KEY is not set. Put it in the .env file of the parent folder.")
    try:
        login = login_from_settings()
    except ValueError as exc:
        sys.exit(str(exc))
    os.environ["SUPPORT_API"] = f"http://127.0.0.1:{port}"  # read by streamlit_app.py
    try:
        # Only this computer, unless you say otherwise: anyone can read the demo passwords in the source code.
        address = os.environ.get("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
        with_page(create_app(groq_model(), login=login)).run(config={"server.port": port, "server.address": address})
    finally:
        get_client().flush()
