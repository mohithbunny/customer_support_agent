"""The support page, made with Streamlit. Start it with:  python web_app.py
Streamlit Community Cloud runs this file directly, and then start_api() starts the API.

It only draws. Everything else (sign-in, chats, the agent) is done by the API in web_app.py.
Streamlit runs this file again from top to bottom after every click, so whatever must be
remembered between clicks is kept in st.session_state.
"""

import json
import os
import re
import threading
import time
from datetime import date

import httpx
import streamlit as st
from streamlit.runtime import get_instance
from streamlit.runtime.scriptrunner import get_script_run_ctx


@st.cache_resource(show_spinner="Starting…")
def start_api() -> str:
    """Start the API inside this process, once for all visitors. Returns its address."""
    import uvicorn
    from dotenv import load_dotenv

    from agent import HERE, groq_model
    from web_app import create_app, login_from_settings

    load_dotenv(HERE.parent / ".env")
    if not os.environ.get("GROQ_API_KEY"):  # in the cloud there is no .env, the settings are in the app's secrets
        for name, value in st.secrets.items():
            if isinstance(value, str):
                os.environ.setdefault(name, value)
    api = create_app(groq_model(), login=login_from_settings())
    server = uvicorn.Server(uvicorn.Config(api, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        if not thread.is_alive():
            raise RuntimeError("The API did not start, see the log")
        time.sleep(0.1)
    return f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"


API = os.environ.get("SUPPORT_API") or start_api()  # web_app.py sets SUPPORT_API
state = st.session_state

TOOLS = {  # while it runs, when it is done, icon
    "query_orders": ("Looking up your orders", "Looked up your orders", ":material/package_2:"),
    "search_policies": ("Reading the shop policies", "Read the shop policies", ":material/menu_book:"),
    "list_returns": ("Checking your returns", "Checked your returns", ":material/assignment_return:"),
    "start_return": ("Starting the return", "Started the return", ":material/assignment_return:"),
}
IDEAS = ["Show me all my orders", "Where is my latest order?", "When do I get my money after a return?"]

# The few things the theme in .streamlit/config.toml cannot do.
STYLE = """<style>
  .stMainBlockContainer { padding-top: 4.25rem; }  /* below the bar at the top */
  [data-testid="stSidebarHeader"] { height: 2.75rem; margin-bottom: 0; }
  /* The customer's questions: a bubble on the right. currentColor follows light and dark mode. */
  [data-testid="stLayoutWrapper"]:has(> [class*="st-key-mine_"]) { max-width: 85%; }
  [class*="st-key-mine_"] { max-width: none; padding: 9px 16px; border-radius: 14px;
                            background: color-mix(in srgb, currentColor 8%, transparent); }
  /* Chat titles start at the left, selected or not. */
  [class*="st-key-chat_"] button { padding: .4rem .75rem; }
  [class*="st-key-chat_"] button[kind="tertiary"] { border: 1px solid transparent; }
  [class*="st-key-chat_"] button * { justify-content: flex-start; text-align: left; }
  /* Order cards: the same space above and below. */
  [class*="st-key-order_"] { gap: .35rem; }
  [class*="st-key-order_"] button { min-height: 0; height: auto; }
</style>"""


# ---------------------------------------------------------------------------
# Talking to the API
# ---------------------------------------------------------------------------
class ApiError(Exception):
    pass


def headers() -> dict[str, str]:
    """Pass on who is signed in: our own cookie, or the token a login proxy added."""
    found = {"Cookie": f"sign_in={state.token}"} if state.token else {}
    if token := st.context.headers.get("Authorization"):
        found["Authorization"] = token
    return found


def error_text(response: httpx.Response) -> str:
    try:
        return response.json()["error"]
    except (ValueError, KeyError, TypeError):
        return f"The server answered {response.status_code}"


def send(method: str, path: str, body: dict | None = None) -> httpx.Response:
    try:
        response = httpx.request(method, f"{API}/api/{path}", json=body, headers=headers(), timeout=20)
    except httpx.HTTPError:
        raise ApiError("The server is not reachable. Please try again.") from None
    if response.is_error:
        raise ApiError(error_text(response))
    return response


def get(path: str):
    return send("GET", path).json()


# ---------------------------------------------------------------------------
# Text that is safe to show
# ---------------------------------------------------------------------------
def safe(text: str) -> str:
    """Markdown without images, hidden links, formulas or Streamlit's own [...] commands.

    A fooled model could write an image link that carries customer data to another website,
    and the browser would load it without a click. Bold text, lists and tables still work.
    """
    text = re.sub(r"\\*([\[\]$])", r"\\\1", text)
    # [returns.md#Return window] becomes a small label
    return re.sub(r"\\\[([\w-]+)\.md#([^\[\]\\]+)\\\]", r":gray-badge[:material/menu_book: \1: \2]", text)


def words(code: str) -> str:
    return code.replace("_", " ").capitalize()


def day(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.day} {d:%b %Y}"


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
class Turn:
    """A question being answered. A thread collects the events, so the page stays usable meanwhile."""

    def __init__(self, chat_id: str, question: str) -> None:
        self.question, self.events, self.done = question, [], False
        runtime, page_id = get_instance(), get_script_run_ctx().session_id
        page_is_open = lambda: runtime.is_active_session(page_id)  # noqa: E731
        threading.Thread(target=self.listen, args=(chat_id, headers(), page_is_open), daemon=True).start()

    def listen(self, chat_id: str, who: dict, page_is_open) -> None:
        try:
            with httpx.stream("POST", f"{API}/api/sessions/{chat_id}/ask", json={"question": self.question},
                              headers=who, timeout=30) as response:
                if response.is_error:
                    response.read()
                    self.events.append({"type": "error", "text": error_text(response)})
                    return
                away = 0
                for line in response.iter_lines():
                    if line:
                        self.events.append(json.loads(line))
                    # An empty line comes every second while the agent is busy. Hang up when the page
                    # is closed: the server then stops, and no approval is left waiting.
                    away = 0 if page_is_open() else away + 1
                    if away > 5:
                        return
        except httpx.HTTPError:
            self.events.append({"type": "error", "text": "The connection to the server was lost."})
        finally:
            self.done = True


def show_chat(data: dict) -> None:
    state.chat = {"id": data["session_id"], "today": data["today"], "turns": data.get("turns", [])}
    st.query_params["chat"] = data["session_id"]  # so reloading the page opens the same chat


def new_chat() -> None:
    show_chat(send("POST", "sessions", {}).json())


def open_chat(chat_id: str) -> None:
    show_chat(get(f"sessions/{chat_id}"))


def ask(question: str) -> None:
    if question.strip() and not state.turn:
        state.turn = Turn(state.chat["id"], question.strip())


def decide(event: dict, allow: bool) -> None:
    try:
        send("POST", f"sessions/{state.chat['id']}/approve", {"approval_id": event["id"], "allow": allow})
        event["answered"] = True
    except ApiError as exc:
        st.toast(str(exc), icon=":material/error:")


def act(action, *args) -> None:
    """For buttons: run the action, and show a message if the server refuses."""
    try:
        action(*args)
    except ApiError as exc:
        st.toast(str(exc), icon=":material/error:")


def sign_out() -> None:
    send("POST", "sign-out", {})
    state.pop("chat", None)
    state.turn = None
    state.token = ""  # the browser still has the old cookie, but it no longer works
    st.query_params.clear()


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------
def enter(path: str, details: dict) -> None:
    """Sign in or sign up, then draw the page again as this customer."""
    try:
        response = send("POST", path, details)
    except ApiError as exc:
        st.error(safe(str(exc)), icon=":material/error:")
        return
    state.token = response.cookies["sign_in"]
    state.keep_sign_in = True
    st.rerun()


def draw_sign_in(password_login: bool) -> None:
    st.space("large")
    with st.container(horizontal_alignment="center"):
        with st.container(width=400):
            st.title(":material/support_agent: Order support", anchor=False)
            if not password_login:
                st.info("Please sign in with your login provider, then reload this page.")
                return
            st.caption("Sign in to ask about your orders, deliveries and returns.")
            existing, new = st.tabs(["Sign in", "Create account"])
            with existing, st.form("sign_in"):
                email = st.text_input("Email", autocomplete="username")
                password = st.text_input("Password", type="password", autocomplete="current-password")
                if st.form_submit_button("Sign in", type="primary", width="stretch"):
                    enter("sign-in", {"email": email, "password": password})
            with new, st.form("sign_up"):
                name = st.text_input("Name", max_chars=80, autocomplete="name")
                email = st.text_input("Email", autocomplete="username", key="new_email")
                password = st.text_input("Password", type="password", autocomplete="new-password", key="new_password",
                                         help="At least 8 characters. It cannot be reset, so keep it somewhere safe.")
                repeated = st.text_input("Repeat password", type="password", autocomplete="new-password")
                if st.form_submit_button("Create account", type="primary", width="stretch"):
                    if password != repeated:
                        st.error("The passwords are not the same", icon=":material/error:")
                    else:
                        enter("sign-up", {"name": name, "email": email, "password": password})


def keep_sign_in() -> None:
    """Streamlit cannot set a cookie, so the browser asks the API for one. It keeps you signed in after a reload."""
    st.html("<script>fetch('/api/keep-sign-in', {method: 'POST', headers: {'Content-Type': 'application/json'},"
            f" body: JSON.stringify({{token: {json.dumps(state.token)}}})}})</script>", unsafe_allow_javascript=True)


def draw_order(order: dict, today: str, busy: bool) -> None:
    if order["status"] == "DELIVERED":
        label, color = f"Delivered {day(order['delivered_date'])}", "green"
    elif order["status"] != "SHIPPED":
        label, color = "Not shipped yet", "gray"
    elif order["estimated_date"] < today:
        label, color = f"Late, expected {day(order['estimated_date'])}", "orange"
    else:
        label, color = f"Expected {day(order['estimated_date'])}", "blue"
    total = sum(i["quantity"] * i["unit_price"] for i in order["items"])
    with st.container(border=True, key=f"order_{order['order_id']}"):
        with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
            st.markdown(f"**{order['order_id']}**", width="content")
            st.markdown(f"{total:.2f} EUR", width="content")
        st.markdown("  \n".join(f"{i['quantity']} × {safe(i['name'])}" for i in order["items"]))
        with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
            st.badge(label, color=color)
            st.button("Ask", key=f"ask_{order['order_id']}", icon=":material/chat:", type="tertiary", disabled=busy,
                      help="Ask about this order", on_click=ask, args=(f"What is the status of order {order['order_id']}?",))


def item_name(orders: list[dict], order_id, line) -> str:
    return next((i["name"] for o in orders if o["order_id"] == order_id for i in o["items"] if i["line"] == line),
                f"line {line}")


def draw_sidebar(customer: dict, password_login: bool, account: dict) -> None:
    busy = state.turn is not None
    with st.sidebar:
        st.subheader(":material/support_agent: Order support", anchor=False)
        with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
            st.markdown(f"**{safe(customer['name'])}**", width="content")
            if password_login:  # a login provider has its own sign-out
                st.button("Sign out", icon=":material/logout:", type="tertiary", disabled=busy,
                          on_click=act, args=(sign_out,))
        st.button("New chat", icon=":material/add:", type="primary", width="stretch", disabled=busy,
                  on_click=act, args=(new_chat,))
        chats, orders, returns = st.tabs(["Chats", "Orders", "Returns"])
        with chats:
            saved = get("sessions")
            if not saved:
                st.caption("No chats yet. Your questions will be listed here.")
            with st.container(gap="xxsmall"):
                for c in saved:
                    title = c["title"] if len(c["title"]) <= 34 else c["title"][:33].rstrip() + "…"
                    st.button(safe(title), key=f"chat_{c['id']}", width="stretch", disabled=busy,
                              type="secondary" if c["id"] == state.chat["id"] else "tertiary",
                              on_click=act, args=(open_chat, c["id"]))
        with orders:
            for order in account["orders"]:
                draw_order(order, state.chat["today"], busy)
        with returns:
            if not account["returns"]:
                st.caption("No returns yet.")
            for r in account["returns"]:
                with st.container(border=True, key=f"order_return_{r['return_id']}"):
                    st.markdown(f"**{r['quantity']} × {safe(item_name(account['orders'], r['order_id'], r['line']))}**")
                    with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
                        st.caption(f"Order {r['order_id']}", width="content")
                        st.badge(words(r["status"]), color="blue")


def draw_step(start: dict, end: dict | None) -> None:
    doing, done, icon = TOOLS.get(start["name"], (f"Running {start['name']}", f"Ran {start['name']}", ":material/build:"))
    if end is None:
        label = f"{doing}…"
    elif end["is_error"]:
        label = "You declined this action" if "The customer declined" in end["result"] else f"{doing}: did not work"
        icon = ":material/block:"
    else:
        label = done
    with st.expander(safe(label), icon=icon, type="compact"):
        try:
            args = json.loads(start["args"])
            sql = args.get("sql") if isinstance(args, dict) else None
            st.code(sql or json.dumps(args, indent=2, ensure_ascii=False), language="sql" if sql else "json", wrap_lines=True)
        except ValueError:
            st.code(start["args"], language=None, wrap_lines=True)
        if end:
            try:
                st.code(json.dumps(json.loads(end["result"]), indent=2, ensure_ascii=False), language="json",
                        wrap_lines=True, height=220)
            except ValueError:
                st.code(end["result"], language=None, wrap_lines=True)


def draw_approval(event: dict, orders: list[dict]) -> None:
    a, is_return = event["args"], event["name"] == "start_return"
    if is_return:
        rows = {"Item": item_name(orders, a.get("order_id"), a.get("line")), "Order": a.get("order_id"),
                "Quantity": a.get("quantity"), "Reason": words(str(a.get("reason"))), "Comment": a.get("comment")}
    else:
        rows = a
    with st.container(border=True, gap="xsmall", key=f"approval_{event['id']}"):
        st.markdown("**Start this return?**" if is_return else f"**Allow {safe(event['name'])}?**")
        for name, value in rows.items():
            if value not in (None, ""):
                left, right = st.columns([1, 4])
                left.markdown(f":gray[{safe(str(name))}]")
                right.markdown(safe(str(value)))
        st.space("xxsmall")
        with st.container(horizontal=True):
            st.button("Start return" if is_return else "Allow", key=f"yes_{event['id']}", type="primary",
                      on_click=decide, args=(event, True))
            st.button("Don't return" if is_return else "Don't allow", key=f"no_{event['id']}",
                      on_click=decide, args=(event, False))


def draw_turn(number: int, question: str, events: list[dict], orders: list[dict], live: bool = False) -> None:
    with st.container(horizontal_alignment="right"):
        with st.container(key=f"mine_{number}", width="content"):
            st.text(question)
    ends = {e["id"]: e for e in events if e["type"] == "tool_end"}
    steps = [e for e in events if e["type"] == "tool_start"]
    if steps:
        with st.container(gap="xxsmall"):
            for e in steps:
                draw_step(e, ends.get(e["id"]))
    for e in events:
        if e["type"] == "approval" and live and not e.get("answered"):
            draw_approval(e, orders)
        elif e["type"] == "answer":
            st.markdown(safe(e["text"] or "The agent gave no answer. Try asking again."))
            if e["status"] == "truncated":
                st.caption("This answer was cut off.")
        elif e["type"] == "error":
            st.error(safe(e["text"]), icon=":material/error:")
    if not live and not any(e["type"] in ("answer", "error") for e in events):
        st.caption("Stopped. The agent will not remember this question.")


@st.fragment(run_every=0.5)
def draw_live_turn(number: int, orders: list[dict]) -> None:
    """Only this part is drawn again twice a second while the agent works."""
    turn = state.turn
    if turn is None:
        return
    done, events = turn.done, list(turn.events)
    if done:
        state.chat["turns"].append({"question": turn.question, "events": events})
        state.turn = None
        st.rerun()
    draw_turn(number, turn.question, events, orders, live=True)
    waiting = any(e["type"] == "approval" and not e.get("answered") for e in events)
    with st.container(horizontal=True, vertical_alignment="center"):
        st.caption("Waiting for your answer" if waiting else ":material/hourglass_top: Thinking…", width="content")
        st.button("Stop", icon=":material/stop_circle:", type="tertiary", key="stop",
                  on_click=act, args=(send, "POST", f"sessions/{state.chat['id']}/stop", {}))


def draw_welcome(name: str) -> None:
    st.space("large")
    st.title(f"Hello {safe(name.split()[0])}, what do you need help with?", anchor=False)
    st.caption("Ask in your own words, or start with one of these:")
    with st.container(horizontal=True):
        for idea in IDEAS:
            st.button(idea, on_click=ask, args=(idea,))


def main() -> None:
    st.set_page_config(page_title="Order support", page_icon="📦", layout="centered")
    st.html(STYLE)
    state.setdefault("token", st.context.cookies.get("sign_in", ""))
    state.setdefault("turn", None)
    me = get("me")
    if not me["customer"]:
        state.pop("chat", None)
        draw_sign_in(me["password_login"])
        return
    if state.pop("keep_sign_in", False):
        keep_sign_in()
    if "chat" not in state:
        try:
            open_chat(st.query_params["chat"])
        except (KeyError, ApiError):  # no chat in the address, or not this customer's
            new_chat()

    account = get(f"sessions/{state.chat['id']}/account")
    draw_sidebar(me["customer"], me["password_login"], account)
    turns = state.chat["turns"]
    if not turns and not state.turn:
        draw_welcome(me["customer"]["name"])
    for number, turn in enumerate(turns):
        draw_turn(number, turn["question"], turn["events"], account["orders"])
    if state.turn:
        draw_live_turn(len(turns), account["orders"])
    with st.bottom:
        st.chat_input("Ask about an order, a delivery or a return", key="question", max_chars=2000,
                      disabled=state.turn is not None, on_submit=lambda: ask(state.question or ""))
        st.caption(f"Sample shop, set on {day(state.chat['today'])}", text_alignment="center")


try:
    main()
except ApiError as exc:
    st.error(safe(str(exc)), icon=":material/error:")
