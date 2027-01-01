"""Offline tests for web_app.py: a scripted model replaces Groq, the MCP servers are real.

Run:  python -m pytest -q test_web.py
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

import web_app
from setup_data import build
from test_agent import RETURN, calls, says
from web_app import create_app, hash_password, token_login

PASSWORDS = {"C-1": "asha-password", "C-2": "tom-password"}
HASHES = {customer: hash_password(password) for customer, password in PASSWORDS.items()}
NEW = {"name": "Mia Lang", "email": "mia@mail.example", "password": "mia-password"}


def app_for(tmp_path, model, login=None):
    """An app with its own files, in which the two sample customers have an account."""
    shop = tmp_path / "shop.db"
    app = create_app(model, tmp_path / "returns.db", login, shop if shop.exists() else build(shop))
    app.state.chats_db = tmp_path / "chats.db"
    with closing(web_app.open_chats(app)) as db, db:
        db.executemany("INSERT OR IGNORE INTO accounts VALUES (?, ?, ?, ?)", [
            ("C-1", "asha@mail.example", "Asha Verma", HASHES["C-1"]),
            ("C-2", "tom@mail.example", "Tom Becker", HASHES["C-2"])])
    return app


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

    with TestClient(app_for(tmp_path, model), base_url="http://localhost") as client:
        client.script, client.seen = script, seen
        yield client


def sign_in(web, customer="C-1"):
    email = {"C-1": "asha@mail.example", "C-2": "tom@mail.example"}[customer]
    return web.post("/api/sign-in", json={"email": email, "password": PASSWORDS[customer]})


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
    return TestClient(app_for(tmp_path, model, login), base_url="http://localhost")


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
        assert sign_in(web).status_code == 404  # our own accounts must not open a side door
        assert web.post("/api/sign-up", json=NEW).status_code == 404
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
    assert attempt("nobody@mail.example", "") == attempt("asha@mail.example", PASSWORDS["C-2"]) == wrong
    assert [attempt("asha@mail.example", "guess")[0] for _ in range(5)] == [403] * 4 + [429]
    assert attempt("asha@mail.example", PASSWORDS["C-1"])[0] == 429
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


# --- creating an account ----------------------------------------------------
def sign_up(web, **changes):
    return web.post("/api/sign-up", json=NEW | changes)


def order_ids(web, chat):
    return {o["order_id"] for o in web.get(f"{chat}/account").json()["orders"]}


def test_a_new_customer_gets_their_own_orders(web, tmp_path):
    asha = order_ids(web, start(web))
    web.cookies.clear()
    assert sign_up(web, email=" Mia@Mail.example ").status_code == 200
    assert web.get("/api/me").json()["customer"]["name"] == "Mia Lang"
    chat = "/api/sessions/" + web.post("/api/sessions", json={}).json()["session_id"]
    mine = order_ids(web, chat)
    assert len(mine) == len(asha) == 6 and not mine & asha
    # The agent works on the new orders, and the return stays with this customer.
    jacket = next(o["order_id"] for o in web.get(f"{chat}/account").json()["orders"] if len(o["items"]) == 2)
    web.script += [calls(("query_orders", {"sql": "SELECT order_id FROM orders"}),
                         ("start_return", RETURN | {"order_id": jacket})), says("ok")]
    with ThreadPoolExecutor() as pool:
        turn = pool.submit(ask, web, chat)
        web.post(f"{chat}/approve", json={"approval_id": pending(web, chat), "allow": True})
        rows = json.loads(next(e for e in turn.result(10) if e["type"] == "tool_end")["result"])["rows"]
    assert {r[0] for r in rows} == mine
    assert [r["order_id"] for r in returns(web, chat)] == [jacket]
    web.post("/api/sign-out", json={})
    assert web.post("/api/sign-in", json={"email": NEW["email"], "password": NEW["password"]}).status_code == 200
    assert returns(web, start(web)) == []
    assert NEW["password"].encode() not in (tmp_path / "chats.db").read_bytes()


def test_bad_sign_ups_are_refused(web, monkeypatch):
    bad = [{"name": "  "}, {"name": "x" * 81}, {"email": "mia"}, {"email": "a b@c.de"}, {"password": "short"},
           {"password": "x" * 201}, {"password": None}, {"email": 1}]
    assert [sign_up(web, **changes).status_code for changes in bad] == [400] * len(bad)
    assert web.get("/api/me").json()["customer"] is None
    monkeypatch.setattr(web_app, "MAX_SIGN_UPS_PER_MINUTE", 3)
    assert [sign_up(web).status_code, sign_up(web, email="MIA@mail.example", password="other-password").status_code] == [200, 409]
    assert web.post("/api/sign-in", json={"email": NEW["email"], "password": "other-password"}).status_code == 403
    assert sign_up(web, email="asha@mail.example").status_code == 409
    assert sign_up(web, email="b@mail.example").status_code == 429


def test_an_existing_shop_customer_cannot_be_taken_over(web):
    with closing(web_app.open_chats(web.app)) as db, db:
        db.execute("DELETE FROM accounts")  # Asha is in the shop, but has never signed up
    assert sign_up(web, email="asha@mail.example").status_code == 409


def test_accounts_survive_resetting_the_shop(tmp_path):
    with client_for(tmp_path, []) as web:
        for email in ("a@mail.example", "b@mail.example"):
            sign_up(web, email=email)
        before = order_ids(web, "/api/sessions/" + web.post("/api/sessions", json={}).json()["session_id"])
    build(tmp_path / "shop.db")
    with client_for(tmp_path, []) as web:
        assert web.post("/api/sign-in", json={"email": "b@mail.example", "password": NEW["password"]}).status_code == 200
        assert order_ids(web, "/api/sessions/" + web.post("/api/sessions", json={}).json()["session_id"]) == before


def test_idle_returns_servers_are_closed(web, monkeypatch):
    monkeypatch.setattr(web_app, "MAX_RETURNS_SERVERS", 1)
    servers = web.app.state.returns_servers
    for customer in ("C-1", "C-2", "C-1"):
        assert returns(web, start(web, customer)) == []
        assert list(servers.running) == [customer]


def test_a_returns_server_that_cannot_start_is_tried_again(web, monkeypatch):
    chat = start(web)
    with monkeypatch.context() as broken:
        broken.setattr(web_app, "HERE", web_app.HERE / "nowhere")
        [event] = ask(web, chat)
        assert event["type"] == "error"
    assert returns(web, chat) == []
