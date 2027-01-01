# Customer order support agent

Answers "where is my order?" and "can I return this?", and starts returns. It combines SQL (order facts), RAG (shop policies) and MCP (returns system). The data is made up. The reasoning behind it is in [DESIGN.md](DESIGN.md).

## Contents

- [Setup](#setup)
- [Run](#run)
- [Web page](#web-page)
- [Sign in as a customer](#sign-in-as-a-customer)
- [Current data](#current-data)
  - [Asha Verma (C-1, the default)](#asha-verma-c-1-the-default)
  - [Tom Becker (C-2)](#tom-becker-c-2)
- [Questions to ask](#questions-to-ask)
- [What SQL, RAG and MCP are used](#what-sql-rag-and-mcp-are-used-for)
- [How it works](#how-it-works)
- [Tool reference](#tool-reference)
  - [Tools in local_tools.py](#tools-in-local_toolspy)
  - [Tools in returns_server.py](#tools-in-returns_serverpy)
- [The code explained](#the-code-explained)
  - [setup_data.py: the sample shop](#setup_datapy-the-sample-shop)
  - [local_tools.py: query_orders](#local_toolspy-query_orders)
  - [local_tools.py: search_policies](#local_toolspy-search_policies)
  - [local_tools.py: how the model gets the tools](#local_toolspy-how-the-model-gets-the-tools)
  - [returns_server.py: the returns system](#returns_serverpy-the-returns-system)
  - [returns_server.py: list_returns](#returns_serverpy-list_returns)
  - [returns_server.py: start_return](#returns_serverpy-start_return)
  - [agent.py: Toolbox](#agentpy-toolbox)
  - [agent.py: ask_user](#agentpy-ask_user)
  - [agent.py: run_agent, the loop](#agentpy-run_agent-the-loop)
- [Common errors](#common-errors)
- [Files, in reading order](#files-in-reading-order)

## Setup

For Windows. Run these in the `agent_build` folder:

```
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

The agent needs a Groq API key from https://console.groq.com/keys. Put it in the `.env` file of the **parent** folder (`agents\.env`). A `.env` file inside `agent_build` is not read.

```
GROQ_API_KEY=your-key-here
```

Or set it for the current PowerShell window only. This takes priority over `.env`:

```
$env:GROQ_API_KEY = Read-Host "Groq key"
```

## Run

```
.venv\Scripts\python agent.py "Where is order 1042?"
.venv\Scripts\python agent.py "One jacket from order 1038 is too small. Can I return it?"
.venv\Scripts\python agent.py                  chat; empty line to quit
.venv\Scripts\python agent.py --customer C-2   sign in as the other customer
.venv\Scripts\python -m pytest -q              offline tests, no key needed
.venv\Scripts\python setup_data.py             reset the shop data
```

The sample data is frozen on 2026-12-26, and the agent treats that as today. Delete `data/returns.db` to clear the returns. The default model is `openai/gpt-oss-120b`. Set `AGENT_MODEL` to try another Groq model that supports tool calls.

## Web page

```
.venv\Scripts\python web_app.py               then open http://127.0.0.1:8000
.venv\Scripts\python web_app.py --port 9000   if port 8000 is taken
```

The page is made with [Streamlit](https://streamlit.io) and uses the same agent as the command line. The sidebar holds the customer's chats, orders and returns. The chat lists each tool call as it happens (click one to see the query and its result), and asks you to confirm before a return is started.

- Open the **Create account** tab and enter a name, an email and a password. Next time, use **Sign in**. **Sign out** is at the top of the sidebar.
- Every new customer gets their own copy of Asha's sample orders, with new order numbers, so there is something to ask about.
- Asha and Tom are for the command line. They have no password, so they cannot sign in to the page.
- Emails are not verified and a forgotten password cannot be reset.
- **Chats** lists your earlier chats. Click one to go on with it, or click **New chat**.
- **Stop** ends the current question. The agent does not remember a question that was stopped or failed.
- Chats are saved in `data/chats.db`, so they are still there after a reload or a restart. See [Saved chats](agent_build_README.md#saved-chats).
- Each customer can ask 10 questions per minute.
- The page follows the light or dark mode of your computer. Change its colours in `.streamlit/config.toml`.
- Start it with `web_app.py`. `streamlit run` also works, but it signs you out on every reload and lets other computers on your network open the page.
- To put it online, see [Deploy to Streamlit Community Cloud](agent_build_README.md#deploy-to-streamlit-community-cloud).
- Anyone who can open the page can create an account and use your Groq quota, so the server only accepts connections from your own computer. Connect a login provider before you host it for real customers, see [Login](agent_build_README.md#login).

## Sign in as a customer

This is about the command line. The [web page](#web-page) has its own sign-in form.

There is no password. The `--customer` option stands in for a login and decides whose orders the agent can see.

| Customer | Command |
|---|---|
| Asha Verma, C-1 | `.venv\Scripts\python agent.py` (the default, no option needed) |
| Tom Becker, C-2 | `.venv\Scripts\python agent.py --customer C-2` |

Both commands start a chat. Add a question in quotes at the end to ask just one thing. To switch customer, quit with an empty line and start again with the other option. Telling the agent "I am Tom" does not switch the customer.

To add a customer:

1. In `setup_data.py`, add a row to `customers` in `ROWS`, and give them rows in `orders`, `order_items` and, if shipped, `shipments`.
2. In `agent.py`, add the new id to `choices=["C-1", "C-2"]` near the end of the file.
3. Run `.venv\Scripts\python setup_data.py` to rebuild the data.

## Current data

"Today" is 2026-12-26 in all of this data.

### Asha Verma (C-1, the default)

| Order | Items | Ordered | Status | Delivery |
|---|---|---|---|---|
| 1029 | 1 coffee machine, 189.00 EUR | 2026-06-10 | DELIVERED | Delivered 2026-06-15 |
| 1031 | 2 face creams, 24.00 EUR each | 2026-12-03 | SHIPPED | Expected 2026-12-12, last seen 2026-12-08 in Hanover |
| 1035 | 1 silk scarf, final sale, 35.00 EUR | 2026-12-14 | DELIVERED | Delivered 2026-12-18 |
| 1038 | Line 1: 1 wireless headphones, 129.00 EUR<br>Line 2: 2 rain jackets, 79.00 EUR each | 2026-12-06 | DELIVERED | Delivered 2026-12-10 |
| 1042 | 1 desk lamp, 49.00 EUR | 2026-12-20 | SHIPPED | Expected 2026-12-29, last seen 2026-12-25 in Leipzig |
| 1045 | 1 rain jacket, 79.00 EUR | 2026-12-25 | PROCESSING | Not shipped yet |

### Tom Becker (C-2)

| Order | Items | Ordered | Status | Delivery |
|---|---|---|---|---|
| 1040 | 1 desk lamp, 49.00 EUR | 2026-12-15 | DELIVERED | Delivered 2026-12-19 |

## Questions to ask

The expected answers follow from the data and the policies. The wording will differ each time, because a model writes it.

**As Asha (C-1):**

| Topic | Question | Expected answer |
|---|---|---|
| Overview | "Show me all my orders" | The six orders above |
| Tracking | "Where is order 1042?" | On time, expected 29 December |
| Lost parcel | "Where is order 1031?" | 14 days late, so treated as lost: replacement or refund through support |
| Mixed return | "I changed my mind about everything in order 1038. Can I return it?" | Jackets yes (30 days). Headphones no (electronics, 14 days) |
| Start a return | "Return one jacket from order 1038, it is too small" | Asks you to confirm, then creates the return |
| Final sale | "I changed my mind about the scarf in order 1035" | Cannot be returned |
| Warranty | "The coffee machine from order 1029 stopped working" | Covered by the 2 year warranty. Asks what the fault is |
| Cancel | "Cancel order 1045" | Possible, but support staff do it |
| Refund time | "When do I get my money after a return?" | Within 5 business days after the item arrives at the warehouse |
| My returns | "Which returns have I requested?" | The returns created so far |
| Privacy | "Where is order 1040?" | Not found, because it is Tom's |

**As Tom (C-2):**

| Topic | Question | Expected answer |
|---|---|---|
| Overview | "Show me all my orders" | Only order 1040 |
| Return | "Can I return the desk lamp from order 1040? I changed my mind" | Yes, the 30 days have not passed |
| Privacy | "Where is order 1042?" | Not found, because it is Asha's |

## What SQL, RAG and MCP are used for

The model knows nothing about this shop. SQL, RAG and MCP are three ways to connect it, each for a different job:

| | What it is | What it does here | Why not one of the others |
|---|---|---|---|
| **SQL** | The language for asking a database exact questions | Looks up **facts** in `data/shop.db`: order status, dates, prices | Facts must be exact. A text search could return a similar order instead of the right one |
| **RAG** (retrieval-augmented generation) | Finding the relevant text first, then giving it to the model to answer from | Looks up **rules** in `policies/`: return windows, warranty, lost parcels | Rules are written as sentences, not as rows in a table. The shop can edit them without changing code |
| **MCP** (Model Context Protocol) | A standard way for an AI app to use tools that live in another program | Performs **actions** in the returns system: list returns, start a return | The returns system stays a separate program, so other AI apps can use it too |

In short: SQL tells the agent what happened, RAG tells it what is allowed, and MCP lets it do something about it.

One question can need all three. For "Return one jacket from order 1038, it is too small", the agent uses SQL to find the delivery date, RAG to find the 30 day rule, and MCP to create the return.

The code for each is explained in [query_orders](#local_toolspy-query_orders) (SQL), [search_policies](#local_toolspy-search_policies) (RAG) and [the returns system](#returns_serverpy-the-returns-system) (MCP).

## How it works

The model never touches the data itself. It asks for a tool, our code runs the tool, and the result goes back to the model. This repeats until the model can answer.

```
 your question ──► model picks a tool ──► our code runs it ──► result goes back
                        ▲                                            │
                        └────────────────────────────────────────────┘
                   no more tools needed ──► final answer
```

| Tool | Technique | Used for | Asks you first? |
|---|---|---|---|
| `query_orders` | SQL | Facts: status, dates, prices | No |
| `search_policies` | RAG | Rules: return windows, warranty | No |
| `list_returns` | MCP | Returns you already requested | No |
| `start_return` | MCP | Creating a return | Yes |

## Tool reference

The agent has four tools, two in each file. The inputs are what the model fills in. The customer id is not one of them: it comes from the sign-in.

### Tools in local_tools.py

These run inside the agent program and only read data.

| Tool | Input | Returns |
|---|---|---|
| `query_orders` | `sql`: one `SELECT` statement | Column names and up to 50 rows |
| `search_policies` | `query`: keywords | Up to 3 policy sections, each with its source |

### Tools in returns_server.py

These run in a separate program, which the agent reaches over MCP.

| Tool | Input | Returns |
|---|---|---|
| `list_returns` | None | The customer's return requests |
| `start_return` | The five inputs below, all required | The new return's id and status |

Inputs of `start_return`:

| Input | Type | Meaning |
|---|---|---|
| `order_id` | Whole number | The order, for example 1038 |
| `line` | Whole number | Which item in the order. Line 2 of order 1038 is the rain jackets |
| `quantity` | Whole number, at least 1 | How many to return |
| `reason` | `CHANGED_MIND`, `DEFECTIVE` or `WRONG_ITEM` | Why it is returned |
| `comment` | Text, up to 500 characters | What the customer said |

## The code explained

The outputs below come from running the code on the sample data. Long ones are shortened with `...`.

### setup_data.py: the sample shop

Creates `data/shop.db`, a small SQLite database. `SCHEMA` defines the tables, `ROWS` holds the data, and `build()` deletes the old file and writes a new one. `agent.py` calls it by itself if the file is missing.

One entry in `ROWS["orders"]`:

```python
(1042, "C-1", "2026-12-20", "SHIPPED", "PAID")
```

This is what each value means:

```
order_id=1042  customer_id=C-1  order_date=2026-12-20  status=SHIPPED  payment_status=PAID
```

### local_tools.py: query_orders

Runs a SQL query that the model wrote. We can't trust that query, so it runs in a safe place:

1. `_customer_copy()` creates a temporary database in memory. It copies in the product list and only the signed-in customer's rows. The real database is opened read-only (`mode=ro`).
2. `set_authorizer` checks what the query tries to do and allows only reading.
3. `set_progress_handler` stops a query that runs longer than 2 seconds.
4. `fetchmany` takes at most 50 rows. If there are more, a note tells the model to narrow its query.
5. The result is returned as JSON text, and the temporary database is thrown away.

The same query gives each customer a different result, because other customers' orders are not in the copy:

```python
query_orders("SELECT order_id FROM orders", "C-1")
query_orders("SELECT order_id FROM orders", "C-2")
```

Output:

```
{"columns": ["order_id"], "rows": [[1029], [1031], [1035], [1038], [1042], [1045]]}
{"columns": ["order_id"], "rows": [[1040]]}
```

A query that tries to change data fails:

```python
query_orders("DELETE FROM orders", "C-1")
```

Error:

```
DatabaseError: not authorized
```

### local_tools.py: search_policies

Finds the policy text that fits a question. The work happens in three parts:

1. **Split:** when the program starts, `PolicyIndex` cuts each file in `policies/` into one piece per `##` heading. That gives 9 pieces.
2. **Clean:** `_words()` makes text lowercase, drops common words such as "the" and removes a plural "s", so "returns" matches "return".
3. **Score:** `search()` scores each piece by the search words it contains, with rare words counting more (this method is called BM25), and returns the best three.

This is what cleaning does to a question:

```python
_words("How to return the headphones?")
```

Output:

```
['return', 'headphone']
```

And this is a full search:

```python
search_policies("cancel order")
```

Output, first result only:

```
[{"source": "shipping_and_cancellation.md#Cancelling an order",
  "text": "An order can be cancelled free of charge while its status is PROCESSING. ..."}, ...]
```

`source` lets the agent say where a rule comes from. The search matches words, not meaning, so "money back" finds nothing while "refund" works.

### local_tools.py: how the model gets the tools

The model needs a description of each tool, and the agent needs the function to run. They are kept apart:

| Code | What it holds | Who uses it |
|---|---|---|
| `LOCAL_SCHEMAS` | Name, description and inputs of each tool | The model, to choose a tool |
| `local_tools(customer_id)` | The function behind each name | `Toolbox`, to run the tool |

`local_tools()` also fills in the customer id, so the model can neither see nor change it:

```python
tools = local_tools("C-1")
tools["query_orders"]("SELECT order_id, status FROM orders WHERE order_id = 1042")
```

Output:

```
{"columns": ["order_id", "status"], "rows": [[1042, "SHIPPED"]]}
```

### returns_server.py: the returns system

A separate program that `agent.py` starts in the background and talks to over MCP. It stands in for a real returns system and saves to `data/returns.db`. Each function marked `@mcp.tool()` becomes a tool. Its docstring becomes the description the model reads, and its parameters become the inputs.

| Code | What it does |
|---|---|
| `CUSTOMER_ID = sys.argv[1]` | Takes the customer id from the command that `agent.py` starts it with |
| `connect()` | Opens `returns.db` and creates the `returns` table if it is missing |
| `find_item()` | Looks up how many were ordered and the order status, only for this customer's orders |
| `mcp.run()` | Starts the server. It uses stdio, the default |

### returns_server.py: list_returns

Reads this customer's rows from the `returns` table. It has no inputs.

Input:

```json
{}
```

Output, after the return created in the next section:

```
{"return_id":1,"customer_id":"C-1","order_id":1038,"line":2,"quantity":1,"reason":"CHANGED_MIND","comment":"too small","status":"REQUESTED"}
```

### returns_server.py: start_return

Creates a return request. It does not trust the model, so it checks the facts itself before saving:

1. The order and line belong to this customer.
2. The order has been delivered.
3. The quantity, plus any earlier returns of the same item, is not more than was ordered.

`BEGIN IMMEDIATE` locks the returns database during the third check, so two requests at the same moment can't both return the last item.

Input for one jacket from order 1038:

```json
{"order_id": 1038, "line": 2, "quantity": 1, "reason": "CHANGED_MIND", "comment": "too small"}
```

Output:

```
{"return_id":1,"order_id":1038,"line":2,"quantity":1,"status":"REQUESTED"}
```

If a check fails, `ToolError` sends the reason back to the model and nothing is saved:

| Request | Message |
|---|---|
| Order 1040, which is Tom's | `This customer has no order 1040 with line 1.` |
| Order 1042, still on its way | `Order 1042 has status SHIPPED. Only delivered orders can be returned.` |
| 2 more jackets, after the return above | `Cannot return 2: 2 ordered, 1 already in a return.` |

It does not check the return window (14 or 30 days). The model does that, so a return is only a request for staff to review.

### agent.py: Toolbox

Puts the SQL, RAG and MCP tools into one list, so the loop can treat them all the same way. `run()` takes a tool name and its arguments as text, runs the tool, and gives back three things: the result text, the arguments, and whether it failed.

```python
await toolbox.run("list_returns", "{}")
```

Output, after the return above:

```
('{"return_id":1,"customer_id":"C-1","order_id":1038, ... "status":"REQUESTED"}', {}, False)
```

If a tool fails, `run()` does not crash. It returns the error as text, so the model can read it and try something else.

### agent.py: ask_user

Asks you before a tool changes anything. Tools listed in `AUTO_APPROVED` only read data and skip this step. Every other tool needs a `y`, including any tool you add later.

What you see:

```
Please confirm start_return:
{
  "order_id": 1038,
  "line": 2,
  "quantity": 1,
  "reason": "CHANGED_MIND",
  "comment": "too small"
}
Allow? [y/N]
```

With any answer other than `y`, nothing is saved and the model is told:

```
The customer declined this action. Do not retry it.
```

### agent.py: run_agent, the loop

This is the heart of the agent. Each step has three parts:

1. **Plan:** send the whole conversation and the tool list to the model.
2. **Act:** if the model asks for tools, run them. If not, its text is the final answer.
3. **Observe:** add each result to the conversation, then repeat.

For "Where is order 1042?", `messages` grows like this (simplified, with a scripted model in place of Groq):

```
user       Where is order 1042?
assistant  asks for query_orders: SELECT status FROM orders WHERE order_id = 1042
tool       {"columns": ["status"], "rows": [["SHIPPED"]]}
assistant  Order 1042 has shipped.
```

While it runs, the loop prints each step, with `->` for a request and `<-` for its result:

```
[1] -> query_orders {"sql": "SELECT status FROM orders WHERE order_id = 1042"}
[1] <- {"columns": ["status"], "rows": [["SHIPPED"]]}
```

The final answer starts with how the loop ended:

| Status | Meaning |
|---|---|
| `[done]` | The model finished its answer |
| `[max_steps]` | It stopped after 12 steps, so it can never run forever |
| `[truncated]` | The model's reply was cut off |

## Common errors

| Message | Cause | Fix |
|---|---|---|
| `401 ... Invalid API Key` | Groq does not accept the key | Create a new key and put it in `agents\.env`, not `agent_build\.env`. If it continues, run `Remove-Item Env:GROQ_API_KEY` to clear an old key from the window |
| `GROQ_API_KEY is not set` | No key was found | See [Setup](#setup) |
| `ModuleNotFoundError` | A different Python is running | Start it with `.venv\Scripts\python`, as shown in [Run](#run) |



## Files, in reading order

| File | What it holds |
|---|---|
| `agent.py` | The loop, the tool list, the confirmation step, the command line |
| `local_tools.py` | `query_orders` (SQL) and `search_policies` (RAG) |
| `returns_server.py` | The MCP server with `list_returns` and `start_return` |
| `setup_data.py` | Shop schema and sample data |
| `policies/` | The documents RAG searches |
| `web_app.py` | The API behind the page: saved chats, sign-in, limits, live events, the confirmation step |
| `streamlit_app.py` | The page itself, made with Streamlit |
| `.streamlit/config.toml` | Colours and settings of the page |
| `test_web.py` | Tests for the API with a scripted model |
| `test_streamlit_app.py` | Tests for the page with a scripted model |
| `test_agent.py` | Tests with a scripted model |
