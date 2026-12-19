# High-Level Design — Support Email Auto-Responder

> What & why. How it's coded: [lld.md](lld.md). Walkthrough and runbook: [../Solution.md](../Solution.md).

## 1. Problem & Scope

Solari gets ~150 tickets/day, many already solved before. Agents waste time re-solving them and sometimes give different answers. **Goal:** answer repeat questions automatically and consistently with the stored resolution. Route new problems to a human, and remember the human's answer for next time.

| In scope (MVP) | Out of scope |
|---|---|
| Tickets arrive by email (Gmail `+support` alias) | Zendesk/Freshdesk integration |
| Auto-reply when a past ticket clearly matches (score ≥ 85) | Attachments, images, non-English email |
| Holding reply + save as `open` when there's no match | SLA timers, escalation rules, assignment to specific agents |
| Agent page to answer open tickets; the answer is emailed and saved to the KB | Multi-turn conversations (any customer reply goes to a human) |
| PII redaction before the LLM, logs, tests, eval set | SSO, HTTPS on the agent page, HA |

## 2. Requirements

**Functional:** FR-1 read new support emails · FR-2 find similar resolved tickets · FR-3 auto-reply only if `match_score ≥ 85` · FR-4 otherwise send a holding reply and store the ticket as `open` · FR-5 agent answers open tickets; the answer is emailed and saved as a resolved KB ticket · FR-6 never handle the same email twice.

**Non-functional:**

| | Target |
|---|---|
| Reply time | Within ~2 min of the email arriving (60 s poll + ≤ 10 s processing) |
| Accuracy | Wrong auto-replies are worse than slow ones, so the threshold is conservative and anything uncertain goes to a human |
| Reliability | One bad email or a Groq outage never stops the poller |
| Privacy | Email bodies are not logged; PII is redacted before Groq; secrets only in `.env` |

## 3. Numbers & Assumptions

| Missing in brief | Assumption |
|---|---|
| How tickets arrive | Email. Using a Gmail `+support` alias for the demo; a real deployment would use Solari's support mailbox |
| History size | 40 tickets provided (8 categories × 5); real history is probably tens of thousands |
| Volume growth | 10× → 1,500 emails/day ≈ 1 per minute, still fine for one poller |
| What "match" means | The **same fix** applies, not just similar words |
| Response time | Customers accept ~minutes for email; a holding reply is immediate |

**Why the threshold is an LLM score, not a keyword score (measured on `data/`):** keyword similarity for *correct* matches is only 0.47–0.51 (NT-2→T-1201, NT-3→T-1303). The *wrong* match NT-1→T-1001 scores **0.61**, higher than both. No keyword threshold can separate them, so keyword search only picks candidates, and a Groq judgement ("does this fix apply? 0–100") makes the send/hold decision.

**Load/tokens:** 150 emails/day; ~1 Groq call per email × ~800 input + 150 output tokens ≈ 0.15M tokens/day, so cost is negligible. Emails with no keyword candidate (< 0.15) skip Groq entirely.

## 4. Architecture

```mermaid
flowchart LR
    C(["Customer"]) -->|email| G[("Gmail inbox<br/>+support alias")]
    subgraph EC2
        P["poller.py<br/>every 60 s"]
        M["matcher.py<br/>TF-IDF + Groq check"]
        A["admin.py<br/>Streamlit agent page"]
        DB[("SQLite")]
    end
    P -->|IMAP read| G
    P --> M
    M -->|redacted text| GQ["Groq API"]
    M --> DB
    P -->|SMTP reply| C
    AG(["Support agent"]) --> A
    A --> DB
    A -->|SMTP reply| C
```

Three small pieces: **poller** (email in/out), **matcher** (decision), **admin** (human answers). They share one SQLite file.

## 5. Datastore

```sql
CREATE TABLE kb_tickets (            -- the knowledge base (seeded from data/tickets.json)
  ticket_id TEXT PRIMARY KEY,        -- 'T-1303' or 'E-<email id>' for agent-answered emails
  category TEXT, subject TEXT NOT NULL, description TEXT NOT NULL,
  resolution_notes TEXT NOT NULL, tags_json TEXT DEFAULT '[]',
  created_at TEXT NOT NULL, source TEXT NOT NULL          -- 'seed' | 'agent'
);

CREATE TABLE emails (                -- every support email we handled
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id TEXT UNIQUE NOT NULL,   -- dedupe: never process twice
  from_addr TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('processing','auto_replied','open','answered','ignored','error')),
  matched_ticket_id TEXT, tfidf_score REAL, match_score INTEGER, fallback_reason TEXT,
  needs_action INTEGER NOT NULL DEFAULT 0,  -- auto-replied but a person must still act (e.g. refund)
  reply_text TEXT, received_at TEXT NOT NULL, replied_at TEXT
);
CREATE INDEX ix_emails_status ON emails(status);
```

Data notes: all 40 seed tickets are complete and `resolved`. The file isn't in date order. New tickets have no category/tags. No PII exists in the seed data, but real emails will contain it.

## 6. Core Flows

```mermaid
sequenceDiagram
    autonumber
    actor C as Customer
    participant P as Poller
    participant M as Matcher
    participant G as Groq
    participant DB as SQLite
    actor A as Agent
    C->>P: email (picked up within 60 s)
    P->>DB: insert status=processing (unique message_id)
    P->>M: decide(subject, body)
    M->>M: TF-IDF top 3
    alt best tfidf at least 0.15
        M->>G: redacted ticket + 3 candidates, ask match_score
        G-->>M: JSON with best_ticket_id, match_score, reply
    end
    alt match_score at least 85
        P->>C: auto-reply with stored resolution
        P->>DB: status=auto_replied
    else no match or Groq failed
        P->>C: holding reply
        P->>DB: status=open
        A->>DB: read open ticket on agent page
        A->>C: answer email (Send and save)
        A->>DB: status=answered + new kb_ticket
    end
```

## 7. Failure Handling

| Failure | What happens |
|---|---|
| Groq timeout / 429 / 5xx / bad key | Holding reply, ticket `open`, `fallback_reason` logged. No retry loop (the email is not urgent at second level) |
| Groq returns bad JSON or an unknown ticket ID | Treated as no match → holding reply |
| Gmail login/IMAP fails | Log error, try again next cycle; emails stay unread so nothing is lost |
| SMTP send fails | Status `error`; shown on the agent page for a manual resend |
| Crash between "send" and "save" | On restart, rows stuck in `processing` > 5 min go to `open` (human checks). **We never auto-resend**, so there are no duplicate emails |
| Same email seen twice | `message_id UNIQUE` → skipped |
| Mail loop / auto-reply / newsletter | Ignored: not to the `+support` alias, `Auto-Submitted` header, `noreply` sender, or from ourselves |
| Customer replies to our email | Always `open` for a human, never auto-replied again |
| Empty / huge email | Body < 10 chars → holding reply; body is cut to 4,000 chars |

## 8. Scaling & Security

**10× (1,500/day):** still about 1 email/min, so one poller is fine. What changes: use the real support mailbox through the Gmail API push or helpdesk webhooks instead of polling; Postgres instead of SQLite when several agents write at once; embeddings for better candidates as the KB grows.

**Security:** Gmail App Password and Groq key only in `.env` (git-ignored, `chmod 600`); AWS Secrets Manager later. Agent page behind a password and a security group limited to your IP (no HTTPS in the MVP, so no real customer data until TLS is added). PII (emails, phones, card numbers) is redacted before Groq. Email bodies are stored in SQLite but never written to logs. Sender addresses are only used to reply.

## 9. Trade-offs

1. **LLM decides send/hold, keyword search only finds candidates.** Keyword scores can't separate right from wrong (NT-1 case). Cost: one Groq call per email, and if Groq is down nothing is auto-answered (the safe direction).
2. **Polling instead of push.** IMAP every 60 s is 20 lines with stdlib and needs no public endpoint. Cost: up to 60 s delay.
3. **Customer replies always go to a human.** Avoids loops and arguing bots. Cost: more human work on follow-ups.
4. **The stored resolution is the answer; the LLM only rewords it.** This keeps answers consistent (Jamie's main complaint) and stops invented fixes. Cost: replies sound a bit templated.
