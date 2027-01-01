"""Offline tests for web_app.py: a scripted model replaces Groq, the MCP servers are real.

Run:  python -m pytest -q test_web.py
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

import web_app
from setup_data import DEMO_PASSWORDS
from test_agent import RETURN, calls, says
from web_app import create_app, token_login


@pytest.fixture
def web(tmp_path):
    """A client whose .script holds the model's next replies and .seen the histories it was sent."""
    script, seen = [], []

    async def model(messages, _tools):
        seen.append(list(messages))
        reply = script.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    with TestClient(create_app(model, tmp_path / "returns.db"), base_url="http://localhost") as client:
        client.script, client.seen = script, seen
        yield client


def sign_in(web, customer="C-1"):
    email = {"C-1": "asha@mail.example", "C-2": "tom@mail.example"}[customer]
    return web.post("/api/sign-in", json={"email": email, "password": DEMO_PASSWORDS[customer]})


def start(web, customer="C-1"):
    assert sign_in(web, customer).status_code == 200
    return "/api/sessions/" + web.post("/api/sessions", json={}).json()["session_id"]


def ask(web, chat, text="go"):
    response = web.post(f"{chat}/ask", json={"question": text})
    assert response.status_code == 200
    return [json.loads(line) for line in response.text.splitlines() if line]


def pending(web, chat):
    session = web.app.state.sessions[chat.rsplit("/", 1)[1]]
    deadline = time.monotonic() + 10
    while session.approval is None:
        assert time.monotonic() < deadline, "no approval was requested"
        time.sleep(0.01)
    return session.approval[0]


def returns(web, chat):
    return web.get(f"{chat}/account").json()["returns"]


def test_events_and_memory(web):
    chat = start(web)
    web.script += [calls(("search_policies", {"query": "refund"})), says("first"), says("second")]
    assert [e["type"] for e in ask(web, chat)] == ["tool_start", "tool_end", "answer"]
    assert ask(web, chat, "again")[-1]["text"] == "second"
    assert "first" in [m["content"] for m in web.seen[-1]]


@pytest.mark.parametrize("allow, expected", [(True, 1), (False, 0), ("yes", 0)])
def test_return_waits_for_the_customer(web, allow, expected):
    chat = start(web)
    web.script += [calls(("start_return", RETURN)), says("ok")]
    with ThreadPoolExecutor() as pool:
        turn = pool.submit(ask, web, chat)
        approval_id = pending(web, chat)
        assert returns(web, chat) == []
        assert web.post(f"{chat}/ask", json={"question": "hi"}).status_code == 409
        assert web.post(f"{chat}/approve", json={"approval_id": "wrong", "allow": True}).status_code == 409
        assert web.post(f"{chat}/approve", json={"approval_id": approval_id, "allow": allow}).status_code == 200
        assert turn.result(10)[-1]["type"] == "answer"
    assert len(returns(web, chat)) == expected


def test_stop_cancels_the_action_and_keeps_the_history_valid(web):
    chat = start(web)
    web.script += [calls(("start_return", RETURN)), says("fine")]
    with ThreadPoolExecutor() as pool:
        turn = pool.submit(ask, web, chat)
        pending(web, chat)
        assert web.post(f"{chat}/stop", json={}).status_code == 200
        assert turn.result(10)[-1]["type"] == "approval"
    assert returns(web, chat) == []
    assert ask(web, chat, "next")[-1]["text"] == "fine"
    assert [m["role"] for m in web.seen[-1]] == ["system", "user"]


def test_a_failed_turn_is_reported_and_the_chat_goes_on(web):
    chat = start(web)
    web.script += [RuntimeError("secret detail"), says("back")]
    [event] = ask(web, chat)
    assert event["type"] == "error" and "secret" not in event["text"]
    assert ask(web, chat)[-1]["text"] == "back"


def test_account_shows_only_the_customers_own_orders(web):
    orders = {c: {o["order_id"] for o in web.get(f"{start(web, c)}/account").json()["orders"]} for c in ("C-1", "C-2")}
    assert orders["C-2"] == {1040}
    assert 1038 in orders["C-1"] and 1040 not in orders["C-1"]


def test_bad_requests_are_refused(web):
    chat = start(web)
    assert web.post("/api/sessions/nope/ask", json={"question": "hi"}).status_code == 404
    assert web.post(f"{chat}/ask", json={"question": "  "}).status_code == 400
    # What another website could send without the browser asking first.
    assert web.post(f"{chat}/ask", content='{"question": "hi"}', headers={"Content-Type": "text/plain"}).status_code == 415
    assert web.get("/", headers={"Host": "evil.example"}).status_code == 400


# --- saved chats, limits and login ------------------------------------------
def client_for(tmp_path, seen, login=None):
    async def model(messages, _tools):
        seen.append(list(messages))
        return says("ok")
    return TestClient(create_app(model, tmp_path / "returns.db", login), base_url="http://localhost")


def test_a_chat_survives_a_restart(tmp_path):
    seen = []
    with client_for(tmp_path, seen) as web:
        chat = start(web)
        ask(web, chat, "first")
        cookies = dict(web.cookies)
    with client_for(tmp_path, seen) as web:
        web.cookies.update(cookies)  # the same browser: the sign-in survives too
        ask(web, chat, "second")
    assert [m["content"] for m in seen[-1]][1:] == ["first", "ok", "second"]


def test_too_many_questions_are_refused_per_customer(web, monkeypatch):
    monkeypatch.setattr(web_app, "MAX_QUESTIONS_PER_MINUTE", 2)
    monkeypatch.setattr(web_app, "MAX_SIGN_INS_PER_MINUTE", 100)
    asha = start(web)
    web.script += [says("ok")] * 3
    ask(web, asha), ask(web, asha)
    assert web.post(f"{asha}/ask", json={"question": "hi"}).status_code == 429
    assert web.post(f"{start(web)}/ask", json={"question": "hi"}).status_code == 429  # a new chat does not help
    assert ask(web, start(web, "C-2"))[-1]["text"] == "ok"


def test_login_decides_the_customer(tmp_path, monkeypatch):
    ours, theirs = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))
    monkeypatch.setattr(jwt.PyJWKClient, "get_signing_key_from_jwt", lambda *_: SimpleNamespace(key=ours.public_key()))

    def token(customer, key=ours, **changes):
        claims = {"customer_id": customer, "aud": "shop", "iss": "login", "exp": time.time() + 60} | changes
        return {"Authorization": "Bearer " + jwt.encode(claims, key, "RS256")}

    with client_for(tmp_path, [], token_login("https://login.example/keys", "shop", "login")) as web:
        asha, tom = token("C-1"), token("C-2")
        assert web.get("/api/me", headers=asha).json() == {
            "customer": {"id": "C-1", "name": "Asha Verma"}, "password_login": False}
        assert web.get("/api/me").json()["customer"] is None
        assert sign_in(web).status_code == 404  # the demo passwords must not open a side door
        # The page asks for Tom, but the token says Asha.
        made = web.post("/api/sessions", json={"customer_id": "C-2"}, headers=asha).json()
        chat = f"/api/sessions/{made['session_id']}"
        assert web.app.state.sessions[made["session_id"]].customer_id == "C-1"
        assert web.get(f"{chat}/account", headers=asha).status_code == 200
        assert web.get(f"{chat}/account", headers=tom).status_code == 404
        bad = [{}, token("C-1", theirs), token("C-1", exp=1), token("C-1", aud="other"), token("C-1", iss="other")]
        for path in ("/api/sessions", chat, f"{chat}/account"):
            assert [web.get(path, headers=h).status_code for h in bad] == [401] * 5
        for path in ("ask", "approve", "stop"):
            assert web.post(f"{chat}/{path}", json={"question": "hi"}).status_code == 401
        assert web.post("/api/sessions", json={"customer_id": "C-1"}).status_code == 401


# --- signing in and chat history --------------------------------------------
def test_sign_in_and_sign_out(web):
    chat = start(web)
    cookie = dict(web.cookies)
    assert web.get("/api/me").json()["customer"] == {"id": "C-1", "name": "Asha Verma"}
    assert web.post("/api/sign-out", json={}).status_code == 200
    web.cookies.update(cookie)  # a copied cookie must stop working too
    assert web.get("/api/me").json()["customer"] is None
    assert [web.get(path).status_code for path in ("/api/sessions", chat, f"{chat}/account")] == [401] * 3
    assert web.post(f"{chat}/ask", json={"question": "hi"}).status_code == 401


def test_sign_in_expires(web, monkeypatch):
    monkeypatch.setattr(web_app, "SIGN_IN_SECONDS", -1)
    sign_in(web)
    assert web.get("/api/me").json()["customer"] is None


def test_wrong_passwords_are_refused_and_limited(web):
    def attempt(email, password):
        response = web.post("/api/sign-in", json={"email": email, "password": password})
        return response.status_code, response.json().get("error")
    wrong = (403, "Wrong email or password")
    assert attempt("nobody@mail.example", "") == attempt("asha@mail.example", DEMO_PASSWORDS["C-2"]) == wrong
    assert [attempt("asha@mail.example", "guess")[0] for _ in range(5)] == [403] * 4 + [429]
    assert attempt("asha@mail.example", DEMO_PASSWORDS["C-1"])[0] == 429
    assert sign_in(web, "C-2").status_code == 200


def test_chat_history_is_private_and_can_be_reopened(web):
    first = start(web)
    web.script += [calls(("search_policies", {"query": "refund"}), ("nope", {})), says("one"), says("two")]
    live = ask(web, first, "first question")
    second = start(web)
    assert [c["title"] for c in web.get("/api/sessions").json()] == ["first question"]  # an empty chat is not listed
    ask(web, second, "second question")
    assert [c["title"] for c in web.get("/api/sessions").json()] == ["second question", "first question"]
    [turn] = web.get(first).json()["turns"]
    assert turn["question"] == "first question"

    def shown(events):  # the ids differ, and the live order is start, end, start, end
        return sorted(json.dumps({k: v for k, v in e.items() if k != "id"}, sort_keys=True) for e in events)
    assert shown(turn["events"]) == shown(live)
    sign_in(web, "C-2")
    assert web.get("/api/sessions").json() == [] and web.get(first).status_code == 404
