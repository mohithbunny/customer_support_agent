"""Offline tests: a scripted model replaces Groq; SQL, RAG and the MCP server are real.

Run:  python -m pytest -q
"""

import asyncio
import json
import sys
from types import SimpleNamespace as NS

import pytest

import agent
import local_tools
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from setup_data import build

RETURN = {"order_id": 1038, "line": 2, "quantity": 1, "reason": "CHANGED_MIND", "comment": "too small"}


@pytest.fixture(scope="session")
def shop(tmp_path_factory):
    return build(tmp_path_factory.mktemp("shop") / "shop.db")


def calls(*tools, finish="tool_calls"):
    return NS(finish_reason=finish, message=NS(content=None, tool_calls=[
        NS(id=f"c{i}", function=NS(name=n, arguments=a if isinstance(a, str) else json.dumps(a)))
        for i, (n, a) in enumerate(tools)]))


def says(text):
    return NS(finish_reason="stop", message=NS(content=text, tool_calls=None))


def play(tmp_path, shop, *script, approve=False, customer="C-1"):
    """Run the loop with scripted model replies. Returns (result, messages, approval requests)."""
    asked, messages, replies = [], [{"role": "user", "content": "go"}], iter(script)

    async def model(_messages, _tools):
        return next(replies)

    async def approver(name, args):
        asked.append(name)
        return approve

    async def go():
        server = StdioServerParameters(
            command=sys.executable, args=[
            str(agent.HERE / "returns_server.py"), customer, str(shop), str(tmp_path / "returns.db")])
        async with Client(server) as mcp:
            box = agent.Toolbox(mcp, (await mcp.list_tools()).tools, customer, approver)
            return await agent.run_agent(messages, box, model, log=lambda _: None)

    return asyncio.run(go()), messages, asked


# --- the loop ---------------------------------------------------------------
def test_parallel_calls_each_get_one_result(tmp_path, shop):
    result, messages, asked = play(
        tmp_path, shop, calls(("search_policies", {"query": "refund"}), ("list_returns", {})),
        says("ok"))
    assert (result.status, result.answer, asked) == ("done", "ok", [])
    assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == ["c0", "c1"]
    assert not any(is_error for *_, is_error in result.calls)


def test_bad_calls_become_error_results(tmp_path, shop):
    result, messages, _ = play(
        tmp_path, shop, calls(("nope", {}), ("query_orders", "{broken"), ("query_orders", {"wrong": 1}),
                        ("query_orders", {"sql": "SELECT nope"})), says("ok"))
    assert result.status == "done"
    assert [is_error for *_, is_error in result.calls] == [True] * 4
    assert all(m["content"].startswith("ERROR") for m in messages if m["role"] == "tool")


def test_step_limit(tmp_path, shop):
    result, *_ = play(tmp_path, shop, *[calls(("search_policies", {"query": "return"}))] * agent.MAX_STEPS)
    assert result.status == "max_steps" and len(result.calls) == agent.MAX_STEPS


def test_truncated_reply_runs_no_tools(tmp_path, shop):
    result, _, asked = play(tmp_path, shop, calls(("start_return", RETURN), finish="length"), approve=True)
    assert (result.status, result.calls, asked) == ("truncated", [], [])


# --- writes: approval, and the server's own checks --------------------------
def test_declined_return_does_not_happen(tmp_path, shop):
    _, messages, asked = play(tmp_path, shop, calls(("start_return", RETURN)),
                              calls(("list_returns", {})), says("ok"))
    assert asked == ["start_return"]
    assert "declined" in messages[2]["content"]
    assert "REQUESTED" not in messages[4]["content"]


def test_cannot_return_more_than_ordered(tmp_path, shop):
    result, messages, _ = play(tmp_path, shop, *[calls(("start_return", RETURN))] * 3, says("ok"), approve=True)
    assert [is_error for *_, is_error in result.calls] == [False, False, True]  # 2 were ordered
    assert "2 already in a return" in messages[6]["content"]


def test_server_refuses_other_customers_and_undelivered_orders(tmp_path, shop):
    result, messages, _ = play(
        tmp_path, shop, calls(("start_return", RETURN | {"order_id": 1040, "line": 1}),
                              ("start_return", RETURN | {"order_id": 1042, "line": 1})), says("ok"), approve=True)
    assert [is_error for *_, is_error in result.calls] == [True, True]
    assert "has no order 1040" in messages[2]["content"]
    assert "SHIPPED" in messages[3]["content"]


def test_returns_are_listed_per_customer(tmp_path, shop):
    play(tmp_path, shop, calls(("start_return", RETURN)), says("ok"), approve=True)
    seen = {}
    for customer in ("C-1", "C-2"):
        _, messages, _ = play(tmp_path, shop, calls(("list_returns", {})), says("ok"), customer=customer)
        seen[customer] = "1038" in messages[2]["content"]
    assert seen == {"C-1": True, "C-2": False}


# --- SQL --------------------------------------------------------------------
def test_sql_shows_only_the_customers_own_data(shop):
    def ids(table, customer):
        sql = f"SELECT order_id FROM {table} WHERE 1=1 OR customer_id='C-2'" if table == "orders" \
            else f"SELECT order_id FROM {table}"
        return {r[0] for r in json.loads(local_tools.query_orders(sql, customer, shop))["rows"]}
    for table in ("orders", "order_items", "shipments"):
        assert ids(table, "C-2") == {1040}
        assert 1038 in ids(table, "C-1") and 1040 not in ids(table, "C-1")
    names = json.loads(local_tools.query_orders("SELECT name FROM customers", "C-1", shop))["rows"]
    assert names == [["Asha Verma"]]


@pytest.mark.parametrize("sql", [
    "DELETE FROM orders", "UPDATE orders SET status = 'DELIVERED'", "DROP TABLE orders",
    "ATTACH DATABASE 'data/shop.db' AS o", "PRAGMA writable_schema = 1", "SELECT 1; DELETE FROM orders",
    "SELECT * FROM shop.orders",
])
def test_sql_blocks_everything_but_select(shop, sql):
    before = shop.read_bytes()
    with pytest.raises(Exception):
        local_tools.query_orders(sql, "C-1", shop)
    assert shop.read_bytes() == before


def test_sql_limits_rows_and_time(shop):
    endless = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT {} FROM n"
    out = json.loads(local_tools.query_orders(endless.format("i"), "C-1", shop))
    assert len(out["rows"]) == local_tools.MAX_ROWS and "note" in out
    with pytest.raises(Exception, match="interrupted"):
        local_tools.query_orders(endless.format("COUNT(*)"), "C-1", shop)


# --- RAG --------------------------------------------------------------------
@pytest.mark.parametrize("query, source", [
    ("return window electronics", "returns.md#Return window"),
    ("final sale return", "returns.md#Items that cannot be returned"),
    ("defective warranty", "warranty_and_refunds.md#Defective products"),
    ("when is the refund paid", "warranty_and_refunds.md#Refund timing"),
    ("parcel lost not delivered", "shipping_and_cancellation.md#Lost parcels"),
    ("cancel order", "shipping_and_cancellation.md#Cancelling an order"),
])
def test_retrieval_finds_the_right_section(query, source):
    assert source in [hit["source"] for hit in local_tools.PolicyIndex().search(query)]
