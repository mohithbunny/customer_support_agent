"""Offline tests for streamlit_app.py: the page talks to the real API, and a scripted model replaces Groq.

Run:  python -m pytest -q test_streamlit_app.py
"""

import threading
import time

import pytest
import uvicorn
from streamlit.testing.v1 import AppTest

from agent import HERE
from test_agent import RETURN, calls, says
from test_web import PASSWORDS, app_for


@pytest.fixture
def page(tmp_path, monkeypatch):
    """The page, with .script holding the model's next replies."""
    script = []

    async def model(_messages, _tools):
        return script.pop(0)

    server = uvicorn.Server(uvicorn.Config(app_for(tmp_path, model), port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        assert time.monotonic() < deadline, "the API did not start"
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    monkeypatch.setenv("SUPPORT_API", f"http://127.0.0.1:{port}")
    app = AppTest.from_file(str(HERE / "streamlit_app.py"), default_timeout=20).run()
    app.script = script
    yield app
    server.should_exit = True
    thread.join(10)


def sign_in(page, email="asha@mail.example", password=PASSWORDS["C-1"]):
    page.text_input[0].input(email)
    page.text_input[1].input(password)
    button(page, "Sign in").click().run()


def button(page, label):
    return next(b for b in page.button if b.label == label)


def labels(page):
    return [b.label for b in page.button]


def text(page):
    return "\n".join(str(e.value) for kind in (page.title, page.markdown, page.caption, page.text, page.error) for e in kind)


def run_until(page, ready):
    """Draw again, as the browser does twice a second, until something shows up."""
    deadline = time.monotonic() + 15
    while not ready():
        assert time.monotonic() < deadline, f"not shown, the page says: {text(page)}"
        time.sleep(0.1)
        page.run()
    assert not page.exception


def test_sign_in_and_out(page):
    assert labels(page) == ["Sign in", "Create account"]
    sign_in(page, password="guess")
    assert "Wrong email or password" in text(page)
    sign_in(page)
    assert "Hello Asha" in text(page) and not page.exception
    button(page, "Sign out").click().run()
    assert labels(page) == ["Sign in", "Create account"] and "Asha" not in text(page)


def test_create_an_account(page):
    def fill(repeated):
        for box, value in zip(page.text_input[2:], ("Mia Lang", "mia@mail.example", "mia-password", repeated)):
            box.input(value)
        button(page, "Create account").click().run()
    fill("something else")
    assert "The passwords are not the same" in text(page)
    fill("mia-password")
    assert "Hello Mia" in text(page) and not page.exception
    button(page, "Sign out").click().run()
    sign_in(page, "mia@mail.example", "mia-password")
    assert "Hello Mia" in text(page)


def test_question_history_and_new_chat(page):
    sign_in(page)
    page.script += [calls(("search_policies", {"query": "refund"})), says("Within **5 days**.")]
    page.chat_input[0].set_value("When is my refund?").run()
    run_until(page, lambda: "Within **5 days**." in text(page) and "Sign out" in labels(page) and "Stop" not in labels(page))
    assert "Read the shop policies" in [e.label for e in page.expander]
    button(page, "New chat").click().run()
    assert "Within" not in text(page)
    button(page, "When is my refund?").click().run()
    assert "Within **5 days**." in text(page)


@pytest.mark.parametrize("choice, step", [("Start return", "Started the return"), ("Don't return", "You declined this action")])
def test_a_return_waits_for_the_customer(page, choice, step):
    sign_in(page)
    page.script += [calls(("start_return", RETURN)), says("All done.")]
    page.chat_input[0].set_value("return a jacket").run()
    run_until(page, lambda: choice in labels(page))
    assert "All done." not in text(page)
    button(page, choice).click().run()
    run_until(page, lambda: "All done." in text(page) and "Stop" not in labels(page))
    assert step in [e.label for e in page.expander]
    assert ("No returns yet." in text(page)) == (choice == "Don't return")


def test_the_model_cannot_add_images_or_links(page):
    sign_in(page)
    page.script += [says(r"![a](http://evil.example/1) \![b](http://evil.example/2) !\[c](http://evil.example/3) costs $5 or $6")]
    page.chat_input[0].set_value("hi").run()
    run_until(page, lambda: "evil.example" in text(page) and "Stop" not in labels(page))
    shown = next(m.value for m in page.markdown if "evil.example" in m.value)
    for character in "[]$":
        assert shown.count(character) == shown.count("\\" + character)
    assert "\\\\" not in shown  # a doubled backslash would switch the protection off
