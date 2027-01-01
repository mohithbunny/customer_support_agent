"""Web server for the support agent: the API, and the page from streamlit_app.py.

The loop, the tools and the rules are the ones in agent.py.

    python web_app.py                then open http://127.0.0.1:8000
    python web_app.py --port 9000

A question is answered as a stream of JSON lines, one event per line:
    tool_start, tool_end    a tool call and its result
    approval                the agent wants to act; it waits for POST .../approve
    answer or error         the end of the turn
An empty line is sent every second in between, so both sides notice when the other is gone.

Customers create an account with an email and a password. With JWKS_URL, JWT_AUDIENCE and JWT_ISSUER
set, a token from your login provider is needed instead.
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Callable
from contextlib import asynccontextmanager, closing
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
from setup_data import DEMO_TODAY, SHOP_DB, add_customer, build

log = logging.getLogger("web_app")
MAX_QUESTION_CHARS = 2000
MAX_QUESTIONS_PER_MINUTE = 10  # for each customer
MAX_SIGN_INS_PER_MINUTE = 5  # for each email address
MAX_SIGN_UPS_PER_MINUTE = 10  # for everyone together
MIN_PASSWORD_CHARS, MAX_PASSWORD_CHARS = 8, 200
MAX_RETURNS_SERVERS = 10  # idle ones above this number are closed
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
    # Not in shop.db, so the model's SQL cannot reach the password hashes.
    db.execute("CREATE TABLE IF NOT EXISTS accounts"
               " (customer_id TEXT PRIMARY KEY, email TEXT UNIQUE, name TEXT, password_hash TEXT)")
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


def start_sign_in(app: Starlette, customer_id: str) -> str:
    """Returns a new sign-in token."""
    token = secrets.token_urlsafe(32)
    with closing(open_chats(app)) as db, db:
        db.execute("DELETE FROM sign_ins WHERE expires <= ?", (time.time(),))
        db.execute("INSERT INTO sign_ins VALUES (?, ?, ?)",
                   (hash_token(token), customer_id, time.time() + SIGN_IN_SECONDS))
    return token


def hash_password(password: str, salt: bytes | None = None) -> str:
    """scrypt is slow on purpose: someone with a copy of the file can only try a few guesses per second."""
    salt = salt or secrets.token_bytes(16)
    return f"{salt.hex()}:{hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=5).hex()}"


def check_password(password: str, stored: str) -> bool:
    return hmac.compare_digest(hash_password(password, bytes.fromhex(stored.partition(":")[0])), stored)


NO_ACCOUNT = hash_password(secrets.token_hex())  # matches nothing


def find_account(app: Starlette, email: str, password: str) -> str | None:
    """The customer id, or None if the email or the password is wrong."""
    with closing(open_chats(app)) as db:
        row = db.execute("SELECT customer_id, password_hash FROM accounts WHERE email = ?", (email,)).fetchone()
    # Always check something, so an unknown email does not answer faster than a wrong password.
    customer_id, stored = row or (None, NO_ACCOUNT)
    return customer_id if check_password(password, stored) else None


def add_account(app: Starlette, email: str, name: str, password: str) -> str:
    """Returns the id of the new customer."""
    customer_id, password_hash = f"C-{secrets.token_hex(6)}", hash_password(password)
    with closing(sqlite3.connect(app.state.shop_db)) as shop:
        # Nothing proves who owns an email, so nobody may sign up as a customer the shop already has.
        taken = shop.execute("SELECT 1 FROM customers WHERE lower(email) = ?", (email,)).fetchone()
    try:
        if taken:
            raise sqlite3.IntegrityError
        with closing(open_chats(app)) as db, db:
            db.execute("INSERT INTO accounts VALUES (?, ?, ?, ?)", (customer_id, email, name, password_hash))
            add_customer(customer_id, name, email, app.state.shop_db)  # if this fails, the account is undone
    except sqlite3.IntegrityError:
        raise HTTPException(409, "There is already an account with this email") from None
    return customer_id


def login_from_settings() -> LoginFn | None:
    """The login provider from the settings, or None for our own accounts."""
    settings = [os.environ.get(name) for name in LOGIN_SETTINGS]
    if any(settings) and not all(settings):  # never fall back to open sign-up because of a typing mistake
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


# ---------------------------------------------------------------------------
# Returns servers
# ---------------------------------------------------------------------------
@dataclass
class ReturnsServer:
    ready: asyncio.Future  # (client, tools)
    close: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    users: int = 0


class ReturnsServers:
    """One returns server per customer, because its customer id is fixed when it starts.

    Each is a process, so it is started when first needed, and the one unused the longest is closed
    when there are too many.
    """

    def __init__(self, shop_db: Path, returns_db: Path) -> None:
        self.files = [str(shop_db), str(returns_db)]
        self.running: dict[str, ReturnsServer] = {}  # the last used is at the end

    async def _run(self, customer_id: str, server: ReturnsServer) -> None:
        # A client must be opened and closed by the same task, so each server gets its own.
        try:
            async with Client(StdioServerParameters(
                    command=sys.executable,
                    args=[str(HERE / "returns_server.py"), customer_id, *self.files])) as client:
                server.ready.set_result((client, (await client.list_tools()).tools))
                await server.close.wait()
        except Exception as exc:
            log.exception("returns server failed")
            if not server.ready.done():
                server.ready.set_exception(exc)
        finally:
            if self.running.get(customer_id) is server:
                del self.running[customer_id]

    @asynccontextmanager
    async def use(self, customer_id: str):
        server = self.running.pop(customer_id, None)
        if server is None:
            server = ReturnsServer(asyncio.get_running_loop().create_future())
            server.task = asyncio.create_task(self._run(customer_id, server))
        self.running[customer_id] = server
        server.users += 1
        try:
            yield await asyncio.shield(server.ready)  # shield: others may be waiting for it too
        finally:
            server.users -= 1
            idle = [c for c, s in self.running.items() if s.users == 0]
            for old in idle[:max(0, len(self.running) - MAX_RETURNS_SERVERS)]:
                self.running.pop(old).close.set()

    async def close(self) -> None:
        servers = list(self.running.values())
        for server in servers:
            server.close.set()
        await asyncio.gather(*(s.task for s in servers), return_exceptions=True)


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
        # Work on a copy: a turn that fails or is stopped can leave a tool call without
        # a result, and the model API rejects a history like that.
        messages = [*session.messages, {"role": "user", "content": question}]
        async with app.state.returns_servers.use(session.customer_id) as (mcp, mcp_tools):
            toolbox = WebToolbox(mcp, mcp_tools, session.customer_id, approve, app.state.shop_db,
                                 emit=events.put_nowait)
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
    customer_id = None
    if len(password) <= MAX_PASSWORD_CHARS:
        customer_id = await asyncio.to_thread(find_account, app, email, password)
    if customer_id is None:
        raise HTTPException(403, "Wrong email or password")
    return with_cookie(request, start_sign_in(app, customer_id))


async def sign_up(request: Request) -> Response:
    """Create an account and sign in. The email is not verified: nothing is ever sent to it."""
    body, app = await read_json(request), request.app
    if app.state.login:
        raise HTTPException(404, "Sign up with your login provider")
    name, email, password = (body.get(key) for key in ("name", "email", "password"))
    if not all(isinstance(value, str) for value in (name, email, password)):
        raise HTTPException(400, "Enter your name, email and a password")
    name, email = " ".join(name.split()), email.strip().lower()
    if not 1 <= len(name) <= 80:
        raise HTTPException(400, "Enter your name, up to 80 characters")
    if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(400, "Enter a valid email address")
    if not MIN_PASSWORD_CHARS <= len(password) <= MAX_PASSWORD_CHARS:
        raise HTTPException(400, f"Choose a password with {MIN_PASSWORD_CHARS} to {MAX_PASSWORD_CHARS} characters")
    check_rate(app, "sign-ups", MAX_SIGN_UPS_PER_MINUTE, "new accounts")
    customer_id = await asyncio.to_thread(add_account, app, email, name, password)
    app.state.customers[customer_id] = name
    return with_cookie(request, start_sign_in(app, customer_id))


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
    table = json.loads(await asyncio.to_thread(query_orders, ORDERS_SQL, customer_id, request.app.state.shop_db))
    orders: dict[int, dict] = {}
    for values in table["rows"]:
        row = dict(zip(table["columns"], values))
        item = {k: row.pop(k) for k in ("line", "quantity", "unit_price", "name")}
        orders.setdefault(row["order_id"], {**row, "items": []})["items"].append(item)
    async with request.app.state.returns_servers.use(customer_id) as (client, _):
        returns = await client.call_tool("list_returns", {})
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
               login: LoginFn | None = None, shop_db: Path = SHOP_DB) -> Starlette:
    @asynccontextmanager
    async def lifespan(app: Starlette):
        if not shop_db.exists():
            build(shop_db)
        app.state.call_model, app.state.sessions, app.state.shop_db = call_model, {}, shop_db
        app.state.login, app.state.recent = login, defaultdict(deque)
        app.state.chats_db = returns_db.with_name("chats.db")
        with closing(open_chats(app)) as db:
            # Put accounts back that setup_data.py removed. In the same order, so their order numbers stay the same.
            for account in db.execute("SELECT customer_id, name, email FROM accounts ORDER BY rowid").fetchall():
                add_customer(*account, shop_db)
        with closing(sqlite3.connect(shop_db)) as db:
            app.state.customers = dict(db.execute("SELECT customer_id, name FROM customers"))
        app.state.returns_servers = ReturnsServers(shop_db, returns_db)
        try:
            yield
        finally:
            await app.state.returns_servers.close()

    return Starlette(
        lifespan=lifespan,
        routes=[
            Route("/api/me", me),
            Route("/api/sign-in", sign_in, methods=["POST"]),
            Route("/api/sign-up", sign_up, methods=["POST"]),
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
        # Only this computer, unless you say otherwise: anyone who can open the page can create an account.
        address = os.environ.get("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
        with_page(create_app(groq_model(), login=login)).run(config={"server.port": port, "server.address": address})
    finally:
        get_client().flush()
