"""The two tools that run inside the agent process: SQL (facts) and RAG (rules)."""

import json
import math
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from setup_data import SCHEMA, SHOP_DB

POLICY_DIR = Path(__file__).parent / "policies"
MAX_ROWS = 50
SQL_TIMEOUT_SECONDS = 2.0

# ---------------------------------------------------------------------------
# SQL data access. The model writes the SQL, so the database must enforce the
# limits; asking for "SELECT only, your own orders only" in the prompt would
# not be a safeguard.
# ---------------------------------------------------------------------------
_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE,
}


def _customer_copy(customer_id: str, db_path: Path) -> sqlite3.Connection:
    """An in-memory database with only this customer's rows, plus the product list.

    Whatever SQL the model writes, other customers' data is not there to be found.
    With a real database, use row-level security or an API that filters by customer.
    """
    mine = "WHERE order_id IN (SELECT order_id FROM shop.orders WHERE customer_id = :id)"
    db = sqlite3.connect(":memory:", uri=True)
    db.executescript(SCHEMA)
    db.execute("ATTACH ? AS shop", (f"{db_path.resolve().as_uri()}?mode=ro",))
    for table, where in {
        "customers": "WHERE customer_id = :id", "products": "", "orders": "WHERE customer_id = :id",
        "order_items": mine, "shipments": mine,
    }.items():
        db.execute(f"INSERT INTO main.{table} SELECT * FROM shop.{table} {where}",
                   {"id": customer_id} if where else {})
    db.commit()
    db.execute("DETACH shop")
    return db


def query_orders(sql: str, customer_id: str, db_path: Path = SHOP_DB) -> str:
    with closing(_customer_copy(customer_id, db_path)) as db:
        db.set_authorizer(
            lambda action, *_: sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS else sqlite3.SQLITE_DENY
        )
        deadline = time.monotonic() + SQL_TIMEOUT_SECONDS
        db.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
        cursor = db.execute(sql)
        columns = [c[0] for c in cursor.description or []]
        rows = cursor.fetchmany(MAX_ROWS + 1)
    result = {"columns": columns, "rows": rows[:MAX_ROWS]}
    if len(rows) > MAX_ROWS:
        result["note"] = f"Only the first {MAX_ROWS} rows are shown. Filter or aggregate."
    return json.dumps(result, ensure_ascii=False)


# ---------------------------------------------------------------------------
# RAG over the policy files: one chunk per "## " section, ranked with BM25.
# BM25 matches words, not meaning. To move to embeddings, replace search();
# the tool, the prompt and the loop stay the same.
# ---------------------------------------------------------------------------
_STOPWORDS = set("a an and are be by can do for from how if in is it of on or the to what when who why with".split())


def _words(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower().replace("_", " "))
    # Crude plural handling, so "returns" matches "return".
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words if w not in _STOPWORDS]


class PolicyIndex:
    def __init__(self, folder: Path = POLICY_DIR) -> None:
        self.chunks: list[dict[str, str]] = []
        for path in sorted(folder.glob("*.md")):
            for section in path.read_text(encoding="utf-8").split("\n## ")[1:]:
                heading, _, body = section.partition("\n")
                self.chunks.append({"source": f"{path.name}#{heading.strip()}", "text": body.strip()})
        self._counts = [Counter(_words(c["source"] + " " + c["text"])) for c in self.chunks]
        self._doc_freq = Counter(word for counts in self._counts for word in counts)
        self._avg_len = sum(c.total() for c in self._counts) / max(len(self._counts), 1)

    def search(self, query: str, top_k: int = 3) -> list[dict[str, str]]:
        k1, b, n = 1.5, 0.75, len(self.chunks)
        scored = []
        for chunk, counts in zip(self.chunks, self._counts):
            score = 0.0
            for word in set(_words(query)):
                tf, df = counts[word], self._doc_freq[word]
                idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
                score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * counts.total() / self._avg_len))
            if score > 0:
                scored.append((score, chunk))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [chunk for _, chunk in scored[:top_k]]


_index = PolicyIndex()


def search_policies(query: str) -> str:
    hits = _index.search(query)
    return json.dumps(hits, ensure_ascii=False) if hits else "No matching policy section. Try other words."


# ---------------------------------------------------------------------------
# What the model sees
# ---------------------------------------------------------------------------
def tool_schema(name: str, description: str, parameters: dict) -> dict:
    return {"type": "function",
            "function": {"name": name, "description": description, "parameters": parameters}}


def _one_string(name: str, description: str) -> dict:
    return {"type": "object", "properties": {name: {"type": "string", "description": description}},
            "required": [name]}


def local_tools(customer_id: str, db_path: Path = SHOP_DB) -> dict:
    """The tools for one signed-in customer. The model never sees or sets customer_id."""
    return {"query_orders": lambda sql: query_orders(sql, customer_id, db_path), "search_policies": search_policies}


LOCAL_SCHEMAS = [
    tool_schema(
        "query_orders",
        "Run one read-only SQLite SELECT on the signed-in customer's own orders. Use it for every fact "
        "about orders, items, prices and shipments. For date arithmetic use today's date from your "
        f"instructions, not 'now'. Returns at most {MAX_ROWS} rows. Schema:\n{SCHEMA}",
        _one_string("sql", "A single SELECT statement"),
    ),
    tool_schema(
        "search_policies",
        "Search the shop's policy documents. Use it for every rule: return windows, final sale, warranty, "
        "refunds, late or lost parcels, cancellation. Returns up to 3 sections with their source.",
        _one_string("query", "Keywords, for example 'return window electronics'"),
    ),
]
