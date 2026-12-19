# Solari Support: Similar-Ticket Assistant (Solution Design)

> **In one line:** when a new ticket comes in, the agent sees the 3 most similar past tickets with their resolutions, a clear "strong / possible / no match" label and a one-line suggested fix. Once the agent resolves the ticket, it becomes searchable for the next one.
> Architecture and data: [docs/hld.md](docs/hld.md). Modules and code flows: [docs/lld.md](docs/lld.md). How to run it: [README.md](README.md).

## 1. The problem, in my words

Solari's ~25 support agents handle ~150 tickets a day. Many tickets have already been solved, but the agent doesn't know it. That causes two problems:
1. **Wasted time:** the agent re-investigates a problem the team has already solved.
2. **Inconsistent answers:** two customers with the same problem get different fixes.

Jamie wants the right past ticket and its resolution in front of the agent **at the moment a new ticket is opened**. The tool must be trustworthy, fast, cheap to run, and able to cope with volume growing over the next year.

What this is **not**: a chatbot or an auto-responder. A human agent stays in charge of every reply. The tool only helps them find and reuse what the team already knows.

## 2. Assumptions

| # | Topic | Assumption | Why | If wrong |
|---|---|---|---|---|
| A1 | **Ticket schema** | A new ticket has `ticket_id`, `subject` and `description`, and optionally `category`, `tags` and `created_at`, as in `data/new_tickets_example.json`. Past tickets also have `resolution_notes` and `status` | That's the data we were given | The schema lives in one Pydantic model; add fields there |
| A2 | **Validate by ticket ID first** | Every request is first checked on its `ticket_id`: the format must look like `NT-1` or `T-1001`. A known past ID returns that ticket directly. An ID already analysed returns the saved result. The same ID with different text is rejected | Stops duplicates and typos from polluting the history; makes re-submits safe | The ID pattern can be changed in one place |
| A3 | **What "similar" means** | The **same underlying problem**, so the past fix probably applies. Sharing words is not enough (NT-1 vs T-1001 is the trap) | That's what saves the agent time | The label and the agent's "which ticket helped" feedback let us measure it |
| A4 | **History size** | The 40 tickets are a sample. The real history is about 150/day × 2 years ≈ **100k tickets** | The brief says 150/day | TF-IDF over 100k short tickets is still fast; an embedding index is the step after that (§5) |
| A5 | **Growth** | "A lot more volume" means up to **10×**: 1,500 tickets/day, ~1 per minute at peak | The most aggressive plausible reading | One small server handles it; Postgres is the next step |
| A6 | **Response time** | Results in **about 1 s or less** while the agent opens the ticket. Keyword search takes ~1 ms; the optional AI check adds ~0.5–1 s | Agents won't wait longer than they'd take to search themselves | AI can be turned off with one setting |
| A7 | **Who uses it** | Support agents only, behind a password. Customers never see it | Brief: "shows the agent" | SSO and per-agent logins before production |
| A8 | **Resolution notes** | Internal notes written by agents, shown to agents as-is | They are already in agent language | — |
| A9 | **"AI not required"** | The core is **keyword matching** (no AI). An **optional** LLM check confirms the root cause and writes a one-line suggestion. Everything works without it. Without AI, the suggestion is the "what we did" sentence of the past resolution | Jamie: "nothing fancy unless it's the right tool". The data showed keywords alone miss some heavy rewordings | Leave `GROQ_API_KEY` empty and AI is off. Groq's free tier (~100 requests/day) is below 150 tickets/day, so production needs a paid tier |
| A10 | **Privacy** | Tickets may contain customer emails, phone numbers and card numbers. They are redacted before text is sent to the LLM and before a ticket is added to the history. Logs never contain ticket text | Data minimisation | Confirm retention rules with Solari |
| A11 | **Language** | English only | All sample data is English | Non-English tickets get "no match" |
| A12 | **Hosting** | One EC2 instance with two services (API + agent page) and a SQLite file. No HTTPS in v1 | Fits the 3–4 h budget | Add TLS and Postgres before real customer data |
| A13 | **Urgency** | The data has no priority field, so urgency is **inferred from the text** with simple rules: **high (red)** = money taken wrongly, customer locked out, security risk or outage; **medium (yellow)** = something broken, missing or slow; **low (green)** = cosmetic, a question or a nice-to-have. If the ticket carries an optional `priority`, that wins. The open queue is sorted high → low, then longest waiting | Agents should pick the most damaging ticket first, and every reason is shown ("access blocked: customer can't get in") | Rules live in one file (`urgency.py`); a helpdesk priority field can simply be passed in |

## 3. Approach

```
 Agent pastes / opens new ticket
            │
   1. Validate ticket schema (Pydantic) ── bad ──► 422 with the field that is wrong
            │
   2. Check ticket ID ── known past ticket ─────► show it + its resolution
            │          └ already analysed ──────► return saved result (same text) / 409 (different text)
            │ new
   3. Keyword search: clean → synonyms → stems → TF-IDF cosine → top 3 past tickets (~1 ms)
            │
   4. Optional AI check (Groq): "same root cause as one of these 3?" + one-line suggestion
            │                    any failure → keyword result only
   5. Label: STRONG ≥ 70% · POSSIBLE 45–70% · NO CLOSE MATCH < 45%
            │
   6. Urgency: given priority, else rules → HIGH (red) · MEDIUM (yellow) · LOW (green)
            │
   7. Agent sees the open queue, most urgent first, with top 3 matches → resolves the ticket
            │
   8. Resolution saved (PII-redacted) → searchable immediately for the next ticket
```

**What the agent sees on each of the four example tickets** (measured, keywords only):

| New ticket | Top past ticket | Score | Label | Comment |
|---|---|---|---|---|
| NT-3 "Getting charged twice this month" | T-1303 Charged twice for the same billing cycle | 79% | **Strong** | Correct. Suggested next step: "Refunded the duplicate charge and added idempotency keys…" |
| NT-2 "Chart shows nothing for the revenue tab" | T-1201 Revenue chart shows blank instead of bars | 58% | **Possible** (AI: **strong**) | Correct. Matched on: chart, revenue, bars, empty (via synonyms "nothing"/"blank") |
| NT-1 "Password reset email never arrives" | T-1001 Unable to log in after password reset | 63% | **Possible** | **Trap:** same words, different cause. Labelled "possible", not strong. With the AI check on, the AI says "different root cause" and the old fix is *not* suggested. #2 is T-1403 (an email that stopped arriving), which is a useful hint |
| NT-4 "Snowflake integration failing" | T-1105 HubSpot integration auth error | 36% | **No close match** | Correct: a new kind of problem. The agent still sees the closest integration tickets; once resolved, NT-4 becomes the answer for the next Snowflake ticket |

**Golden set (18 cases, `evals/`):**

| Metric | Keywords only | + live AI check (Groq `openai/gpt-oss-120b`) |
|---|---|---|
| Wrong "strong" labels | **0** | **0** |
| Right ticket in the top 3 | 15/15 | 15/15 |
| Right ticket ranked first | 14/15 | 15/15 recommended (AI picked T-1001 from #2 on G18) |
| Genuine repeats labelled strong | 8/15 | **15/15** |
| Latency p95 | ~1 ms | ~1 s |

The three heavily reworded cases (e.g. "money taken from my card two times") score only 21–48% on keywords. The AI check turns them into correct strong matches.

## 4. Trade-offs: what I chose and why

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| Matching | **TF-IDF + stems + ~20 synonyms** | Embeddings (OpenAI, sentence-transformers) + vector DB | Free, ~1 ms, explainable ("matched on: revenue, chart, empty"), no data leaves the server, and good enough on the data: right ticket in top 3 for 15/15. Embeddings handle paraphrase better but add a model, a vendor or GPU, and are hard to explain. Worth it once the history is large and we have click data to prove the gain |
| AI | **Optional LLM *judge* + one-line summary**, never the source of truth | LLM writes the answer / RAG chatbot | The resolution shown is always a real past resolution. The LLM only confirms "same root cause?" and summarises. It can't invent a fix the team never gave |
| Output | **Top 3 + label**, a human decides | Auto-reply when the score is high | Agent-assist matches the brief and keeps a human on every answer. One wrong auto-answer costs more trust than it saves time |
| Thresholds | 70% / 45% from 18 golden cases | Learned thresholds | Too little data to learn from. The "which ticket helped" feedback provides it later |
| Ticket ID check first | Reject format errors, de-duplicate, answer known IDs directly | Search everything | Cheap, prevents duplicate history rows, and re-submitting is safe |
| Learning loop | Resolved tickets go straight into the search index | Nightly batch | Agents see today's fixes today. Index rebuild takes ms at this size |
| Store | SQLite | Postgres / Elasticsearch | Zero ops for v1. The repository layer keeps it swappable |
| Urgency | **Readable rules + optional given priority** | ML classifier / ask the LLM | No labelled priority data to train on; rules are instant, free, explainable and work with AI off. On the examples: NT-1 (locked out) and NT-3 (charged twice) are high, NT-2 and NT-4 medium |
| UI | Streamlit page over a FastAPI API | Plug-in inside Zendesk | Demo-able in hours. The API (`POST /api/tickets`) is what a Zendesk/Freshdesk sidebar app would call later |

## 5. With more time, data or budget

1. **Integrate where agents work:** a Zendesk/Freshdesk sidebar calling `POST /api/tickets` when a ticket opens, instead of a separate page.
2. **Measure, then tune:** use "which ticket helped" clicks to track precision@3 per week and re-tune the 70/45 thresholds.
3. **Hybrid search at scale (≥ 50k tickets or many paraphrase misses):** add sentence embeddings (e.g. `bge-small`, self-hosted) next to TF-IDF and merge the rankings. Use pgvector in Postgres, since a separate vector DB isn't needed below a few million rows.
4. **Better history quality:** de-duplicate near-identical past tickets, mark "canonical" resolutions, and flag outdated fixes after product releases.
5. **Production hardening:** SSO with per-agent audit, HTTPS, Postgres, and backups.
6. **Richer signals:** boost by category or product area and by recency once real ticket metadata is available.
