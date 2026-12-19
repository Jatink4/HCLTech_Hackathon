# High-Level Design: Similar-Ticket Assistant

> What and why. Problem, assumptions and trade-offs: [../SOLUTION_DESIGN.md](../SOLUTION_DESIGN.md). Modules and code: [lld.md](lld.md).

## 1. Scope

| In v1 | Out of v1 (future work) |
|---|---|
| Validate a new ticket against the ticket schema, **checking its ticket ID first** | Helpdesk plug-in (Zendesk / Freshdesk sidebar) |
| Top-3 similar past tickets with score, shared words and resolution | Embedding / vector search |
| Match label: strong / possible / no close match | Auto-replies to customers |
| Optional AI check: same root cause? + a one-line suggested fix | Attachments, non-English tickets |
| Agent resolves the ticket → it joins the searchable history immediately | SSO, HTTPS, multi-server high availability |
| Agent page (Streamlit), REST API (FastAPI), CLI for batch files, eval script | Analytics dashboard |

## 2. Requirements

**Functional:**

| ID | Requirement |
|---|---|
| FR-1 | Accept a new ticket (`ticket_id`, `subject`, `description`, optional `category`/`tags`/`created_at`) and validate it |
| FR-2 | Ticket-ID check before any search: format; known past ticket; already analysed |
| FR-3 | Return the top-k (default 3) most similar resolved tickets, tolerant of word order, word forms, common synonyms and small typos |
| FR-4 | Label the result strong / possible / none and explain the match with the shared words |
| FR-5 | Optionally ask an LLM whether the best candidate is the same root cause, plus a one-line suggestion; fall back to keywords on any failure |
| FR-6 | Let the agent resolve the ticket (resolution + "which past ticket helped") and add it to the history |
| FR-7 | Search past tickets ad hoc, without saving anything |
| FR-8 | Rate each new ticket's urgency high / medium / low (given `priority`, else text rules), with reasons; list open tickets most urgent first, then longest waiting |

| Non-functional | Target |
|---|---|
| Latency | p95 < 50 ms keywords only (measured ~1 ms); ~1 s with the AI check (measured p95 1.0 s; timeout 8 s) |
| Quality | 0 wrong "strong" labels on the golden set; correct ticket in the top 3 ≥ 90% (measured 15/15) |
| Reliability | AI or network failures never block results; a re-submitted ticket never creates duplicates |
| Privacy | No ticket text in logs; PII redacted before the LLM and before a ticket joins the history |
| Scale | 10× growth (1,500 tickets/day, ~100k history) on one small instance |

## 3. Numbers

**Load and cost:**
- **Today:** 150 tickets/day is about 1 request every 3 minutes. Even 10× is ~1 request a minute, which is trivial.
- **History:** 40 sample tickets. Plan for ~100k (2 years at 150/day). A TF-IDF matrix over 100k short tickets is ~50 MB in RAM and a search takes ~20–50 ms.
- **AI cost:** about 1 small call per new ticket (~800 tokens). At 1,500/day that's about $1/day on a paid Groq tier, and zero when AI is off.
- **AI rate limits:** the free tier is ~100 requests/day and 8k tokens/min, below 150 tickets/day. Over the limit, tickets fall back to keyword results (`ai_status=rate_limited`), so production needs a paid tier.

**Measured on the provided data:**

| Case | Score |
|---|---|
| Exact or jumbled repeats | 100% |
| Rephrasings | 52–85% |
| Wrong-but-similar (the NT-1 trap) | 63% |
| Novel (NT-4) | 36% |

Thresholds: **strong ≥ 0.70** (above every wrong match) and **possible ≥ 0.45**.

## 4. Architecture

```mermaid
flowchart LR
    AG(["Support agent"]) --> UI["Agent page<br/>Streamlit :8501"]
    UI -->|"X-API-Key, HTTP"| API
    HD(["Helpdesk / scripts<br/>(future)"]) -.->|POST /api/tickets| API
    subgraph EC2["EC2 instance (systemd)"]
        UI
        subgraph APIS["support-api 127.0.0.1:8000"]
            API["FastAPI<br/>validation · auth · logs"]
            SVC["TicketService<br/>ID check → search → label"]
            M["Matcher<br/>synonyms + stems + TF-IDF"]
            AI["AIService (optional)"]
        end
        DB[("SQLite<br/>var/tickets.db")]
    end
    API --> SVC --> M
    SVC --> AI
    AI -.->|"redacted text, HTTPS"| GQ[("Groq API")]
    SVC --> DB
    SEED[["data/tickets.json"]] -->|seed on first start| DB
```

- **One process does the work.** The API holds the search index in memory and rebuilds it when a ticket is resolved.
- **The agent page is a thin client** of the API, so a helpdesk plug-in could replace it without backend changes.
- **The only outside call is Groq**, and only if `GROQ_API_KEY` is set.

## 5. Data model

```sql
-- The searchable history: seed tickets + tickets resolved through this tool
CREATE TABLE kb_tickets (
  ticket_id TEXT PRIMARY KEY,            -- 'T-1303' (seed) or 'NT-5' (resolved here)
  category TEXT NOT NULL, subject TEXT NOT NULL, description TEXT NOT NULL,
  resolution_notes TEXT NOT NULL, tags_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL, source TEXT NOT NULL CHECK (source IN ('seed','agent'))
);

-- Every new ticket analysed, with what we showed and what the agent did
CREATE TABLE new_tickets (
  ticket_id TEXT PRIMARY KEY,            -- validated ID; also the dedupe key
  subject TEXT NOT NULL, description TEXT NOT NULL, category TEXT, tags_json TEXT NOT NULL,
  content_hash TEXT NOT NULL,            -- sha256(subject+description): same ID + different text → 409
  status TEXT NOT NULL CHECK (status IN ('open','resolved')),
  match_level TEXT NOT NULL,             -- strong | possible | none
  recommended_ticket_id TEXT, top_score REAL NOT NULL,
  decided_by TEXT NOT NULL,              -- keywords | ai
  ai_status TEXT, ai_confidence INTEGER, ai_reason TEXT, suggestion TEXT,
  urgency TEXT NOT NULL DEFAULT 'medium' CHECK (urgency IN ('high','medium','low')),
  urgency_source TEXT,                   -- given | rules
  urgency_reasons_json TEXT,             -- e.g. ["money: customer charged wrongly"]
  matches_json TEXT NOT NULL,            -- top-k as shown to the agent (an audit of what we showed)
  resolution_notes TEXT, used_ticket_id TEXT,   -- the agent's answer + "which past ticket helped"
  received_at TEXT NOT NULL, resolved_at TEXT
);
```

- **Urgency:** set once when the ticket is analysed. Open tickets are listed `high → medium → low`, then oldest `received_at` first. An existing database without these columns is migrated and back-filled at start-up.
- **Why two tables:** `kb_tickets` is the clean, resolved knowledge that gets searched. `new_tickets` is the workflow and audit log, including open tickets that have no answer yet. Open tickets are **not** searchable, because they have no resolution to reuse.
- **On first start**, `data/tickets.json` is validated and loaded: all 40 records, all resolved, IDs unique.

## 6. Core flow

```mermaid
sequenceDiagram
    autonumber
    actor A as Agent
    participant API as FastAPI
    participant S as TicketService
    participant M as Matcher
    participant AI as AIService (optional)
    participant DB as SQLite
    A->>API: POST /api/tickets {ticket_id, subject, description, ...}
    API->>API: schema validation (422 on bad field)
    API->>S: analyze(ticket)
    S->>DB: ticket_id in kb_tickets / new_tickets?
    alt known past ticket
        S-->>A: outcome=known_ticket + stored resolution
    else already analysed
        S-->>A: same text → saved analysis (outcome=already_analyzed) / different text → 409
    else new ID
        S->>M: search(subject, description, k=3)
        M-->>S: top-3 + scores + shared words
        opt AI enabled and top score ≥ 0.15
            S->>AI: redacted ticket + 3 candidates
            AI-->>S: {best_ticket_id, same_issue, confidence, reason, suggestion} or fallback
        end
        S->>DB: insert new_tickets (status=open)
        S-->>A: outcome=analyzed, match_level, matches, suggestion
    end
    A->>API: POST /api/tickets/{id}/resolve {resolution_notes, used_ticket_id}
    API->>S: resolve
    S->>DB: status=resolved + insert kb_tickets (redacted)
    S->>M: rebuild index (ms)
```

**Ticket-ID check (step 2):**

| Situation | Response |
|---|---|
| ID doesn't match `^[A-Z]{1,5}-\d{1,8}$` (after trimming and upper-casing) | **422** `ticket_id: invalid format` |
| ID is a past resolved ticket and the subject matches | **200** `outcome=known_ticket`: the stored ticket and resolution, no search |
| ID is a past ticket but the text is different | **409**: ID already used by another ticket |
| ID was already analysed, same text | **200** `outcome=already_analyzed`: the saved result (idempotent re-submit) |
| ID was already analysed, different text | **409**: use a new ID |
| New ID | Search → **201** `outcome=analyzed` |

**Labels:**
- **strong:** keyword score ≥ 0.70, or the AI says same issue with confidence ≥ 85.
- **possible:** keyword score ≥ 0.45. Also used when the keyword score is ≥ 0.70 but the AI is ≥ 85% sure it's a different issue (a downgrade).
- **none:** everything else.

**Suggested next step:**
- The AI's one-liner when it confirms the same issue.
- Otherwise the last sentence of the recommended ticket's resolution ("what we did").
- **None** when the AI says it's a different root cause, or the label is none.

## 7. Failure handling

| Failure | Behaviour |
|---|---|
| Invalid ticket (bad ID, empty description, unknown field, > 4,000 chars) | 422 listing field names only; the input is never echoed |
| No Groq key | AI off; keyword results; `/health` shows `ai: disabled` |
| Groq timeout / 429 / 5xx / 401 / malformed JSON / invented ticket ID | That ticket gets keyword results with `ai_status=<reason>`; logged; no retry storm |
| Same ticket submitted twice (double click, retry) | Returns the saved analysis; no duplicate row |
| Resolve an unknown or already resolved ticket | 404 / 409 |
| Seed file missing or invalid at startup | Refuses to start with a clear error. `/health` returns 503 if the history is empty |
| Bad config (API key < 16 chars, `CORS_ORIGINS=*`, thresholds out of order) | Refuses to start |
| Process crash | systemd restarts it in 5 s. SQLite in WAL mode keeps committed data |

## 8. Scaling and security

**Scaling path:**

| Volume | Change |
|---|---|
| 10× (≤ 100k history) | Current design: one process, in-memory TF-IDF, SQLite |
| Several API workers or many agents writing | Postgres; incremental index |
| ≥ 1M tickets or heavy paraphrase misses | Hybrid search: TF-IDF + sentence embeddings in pgvector or OpenSearch |

**Security:**

| Area | Measure |
|---|---|
| API | `X-API-Key` compared in constant time; CORS allowlist; strict Pydantic schemas (`extra=forbid`, length caps, NFKC, control characters stripped) |
| Network | The API listens on 127.0.0.1 only; the agent page has a password and the EC2 security group allows only the office IP |
| Secrets | `.env` only (git-ignored, `chmod 600`) |
| Logs | Contain IDs, scores and latencies, never ticket text |
| LLM | Input is PII-redacted and wrapped in untrusted-data tags (forged tags stripped). The output must pass a strict schema and name one of the 3 candidates. The LLM never decides what resolution is shown |
| Not yet | HTTPS and SSO, so no real customer data before they're added |
