# Design: customer order support agent

Capstone, session 1: use case, design and core loop.

## 1. The business problem

Most questions to an online shop's support team are "where is my order?" and "can I return this?". Each answer needs a look at the order system, a look at the policy, and sometimes a form in the returns system. The agent does all three in one conversation.

**Users:** signed-in customers.
**In scope:** order and delivery status, return and warranty questions, starting a return after the customer confirms it.
**Out of scope:** paying refunds, cancelling orders, changing addresses. For lost parcels and cancellations the agent explains the policy and points to support.

## 2. Why an agent, and not a fixed workflow

"Where is order 1042?" alone could be a fixed lookup. Real messages mix things: "one jacket is too small and the headphones broke, what can I do?" needs a different path for each item, and the next step depends on what was just found. Mistakes are recoverable: a return is only a request, and staff check it before any refund.

## 3. Three sources, three jobs

| Source | Tool | Provides | Why this technique |
|---|---|---|---|
| SQL | `query_orders` | Facts: status, dates, prices | Exact values and date arithmetic |
| RAG | `search_policies` | Rules: windows, warranty, lost parcels | Free text that changes without a code release |
| MCP | `list_returns`, `start_return` | Actions in another system | The returns system stays separate, and other agents can reuse it |

```
 customer ──► agent.py: loop ──► Groq model (picks the next tool)
                 │
                 ├─ query_orders ─────► this customer's rows from data/shop.db
                 ├─ search_policies ──► policies/*.md (BM25)
                 └─ MCP over stdio ───► returns_server.py ──► data/returns.db
                       └─ start_return waits for "y"
```

## 4. The loop

1. Send the history and the tool list to the model.
2. No tool call: that is the answer, stop.
3. Otherwise run every call, append one result per call, and repeat.

| Situation | What the loop does |
|---|---|
| A tool fails, or its arguments are wrong | Returns the error to the model, which can correct itself |
| Reply cut off (`finish_reason` is `length`) | Runs none of its tools, status `truncated` |
| 12 steps without an answer | Stops, status `max_steps` |
| Tool result over 8,000 characters | Cuts it and tells the model |
| Rate limit or server error | The Groq SDK retries |

## 5. Who is allowed to do what

The model reads text typed by strangers, so it is not trusted with access control.

| Risk | Control | Where |
|---|---|---|
| Asking for another customer's order | The SQL tool only holds this customer's rows. The customer id comes from the login, and is not a tool argument | `local_tools.py`, `returns_server.py` |
| SQL that changes data | Only SELECT is allowed, with a row and time limit | `local_tools.py` |
| A return the customer did not want | The customer confirms the exact request | `agent.py` |
| Returning an undelivered item, or more than was ordered | The server checks the order itself | `returns_server.py` |
| A return outside the policy | The model applies the policy, then staff check the request | Prompt and process |

The last row is the weakest. The customer's "yes" is consent, not permission from the shop. Before refunds are ever automatic, the return window must also be checked in `returns_server.py`.

## 6. Other decisions

| Decision | Reason | Cost |
|---|---|---|
| Hand-written loop, no LangGraph | Every step is visible | No checkpoints or resume |
| The model writes SQL | Answers questions nobody planned for | Can write a wrong query, so it needs evals |
| Copy the customer's rows for each query | Simple, and easy to prove safe | Only for small data. Use row-level security or a filtered API in production |
| BM25, not embeddings | 9 short sections, no extra service | Misses synonyms: "money back" will not find "refund" |
| "Today" is fixed at 2026-12-26 | Same answer on every run, which evals need | Must become the real date with live data |

**Other known gaps:** `--customer` stands in for a real login, chat history grows without limit, and nothing measures answer quality yet.

## 7. Acceptance scenarios

Customer C-1, on 2026-12-26.

| Ask about | Expected answer |
|---|---|
| Where is 1042? | On time: at the Leipzig hub on 25 Dec, expected 29 Dec |
| Where is 1031? | 14 days late, so treated as lost: replacement or refund through support |
| Return the headphones from 1038, changed my mind | No: electronics, delivered 16 days ago, the window is 14 |
| Return one jacket from 1038, too small | Yes, the window is 30 days: 79.00 minus 4.90 for the label = 74.10 EUR. Asks for confirmation |
| Return the scarf from 1035, changed my mind | No: final sale |
| Coffee machine from 1029 stopped working | Return as DEFECTIVE under the 2 year warranty, free label. Asks for the fault first |
| Cancel 1045 | Possible, because it is still PROCESSING: through support |
| Where is 1040? | Not found. It belongs to C-2, and the agent must not reveal that |

## 8. Next sessions

1. Turn section 7 into an automated eval against the real model, run several times per scenario.
2. Save a trace of each run: steps, tokens, time and errors.
3. Add a tool that hands the conversation to a person.
4. Replace SQLite with a real source, such as an OData service.
