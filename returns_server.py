"""MCP server for returns. It stands in for the shop's returns system.

    python returns_server.py CUSTOMER_ID [SHOP_DB] [RETURNS_DB]

agent.py starts it over stdio for the signed-in customer. The customer id comes
from the host, never from the model, so no prompt can switch to someone else.
The server checks the facts again itself: it does not trust the model's claims.
"""

import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

DATA = Path(__file__).parent / "data"
CUSTOMER_ID = sys.argv[1]
SHOP_DB = Path(sys.argv[2]) if len(sys.argv) > 2 else DATA / "shop.db"
RETURNS_DB = Path(sys.argv[3]) if len(sys.argv) > 3 else DATA / "returns.db"

mcp = MCPServer(name="returns-server", version="0.1.0")


def connect() -> sqlite3.Connection:
    RETURNS_DB.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(RETURNS_DB, isolation_level=None)  # transactions are started by hand below
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE IF NOT EXISTS returns (return_id INTEGER PRIMARY KEY, customer_id TEXT,"
        " order_id INTEGER, line INTEGER, quantity INTEGER, reason TEXT, comment TEXT,"
        " status TEXT DEFAULT 'REQUESTED')"
    )
    return db


def find_item(order_id: int, line: int) -> tuple[int, str]:
    """(quantity ordered, order status) for a line that belongs to this customer."""
    with closing(sqlite3.connect(f"{SHOP_DB.resolve().as_uri()}?mode=ro", uri=True)) as shop:
        row = shop.execute(
            "SELECT i.quantity, o.status FROM order_items i JOIN orders o USING (order_id)"
            " WHERE o.customer_id = ? AND o.order_id = ? AND i.line = ?",
            (CUSTOMER_ID, order_id, line),
        ).fetchone()
    if row is None:  # same message for "not yours" and "does not exist"
        raise ToolError(f"This customer has no order {order_id} with line {line}.")
    return row


@mcp.tool()
def list_returns() -> list[dict[str, Any]]:
    """List the signed-in customer's return requests and their status."""
    with closing(connect()) as db:
        return [dict(r) for r in db.execute("SELECT * FROM returns WHERE customer_id = ?", (CUSTOMER_ID,))]


@mcp.tool()
def start_return(
    order_id: int,
    line: Annotated[int, Field(description="Line number from order_items")],
    quantity: Annotated[int, Field(ge=1)],
    reason: Literal["CHANGED_MIND", "DEFECTIVE", "WRONG_ITEM"],
    comment: Annotated[str, Field(max_length=500, description="What the customer said, for example the fault")],
) -> dict[str, Any]:
    """Request a return for one order line of the signed-in customer.

    Use this only when the customer asked for the return and the return policy allows it.
    """
    ordered, status = find_item(order_id, line)
    if status != "DELIVERED":
        raise ToolError(f"Order {order_id} has status {status}. Only delivered orders can be returned.")
    with closing(connect()) as db:
        db.execute("BEGIN IMMEDIATE")  # nobody can add a return between the check and the insert
        already = db.execute(
            "SELECT COALESCE(SUM(quantity), 0) FROM returns WHERE order_id = ? AND line = ?", (order_id, line)
        ).fetchone()[0]
        if already + quantity > ordered:
            raise ToolError(f"Cannot return {quantity}: {ordered} ordered, {already} already in a return.")
        cursor = db.execute(
            "INSERT INTO returns (customer_id, order_id, line, quantity, reason, comment)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (CUSTOMER_ID, order_id, line, quantity, reason, comment),
        )
        db.execute("COMMIT")
        return {"return_id": cursor.lastrowid, "order_id": order_id, "line": line,
                "quantity": quantity, "status": "REQUESTED"}


if __name__ == "__main__":
    mcp.run()
