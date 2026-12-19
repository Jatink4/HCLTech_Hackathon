# Solari Support Email Auto-Responder — Solution Overview & Runbook

> **One line:** A customer emails support. If we have already solved the same problem, they get the stored answer by email within about a minute. If not, they get "our team will get back to you", the ticket is saved, and once an agent answers it, that answer is reused automatically next time.
>
> **Doc map:** this file covers the pitch, walkthrough and runbook. [docs/hld.md](docs/hld.md) covers what & why. [docs/lld.md](docs/lld.md) covers how to code it.

## 1. End-to-End Walkthrough

### 1.1 One email, traced

1. Customer emails **`SUPPORT_EMAIL`** (a Gmail `+support` alias, e.g. `yourname+support@gmail.com`) with the subject "Getting charged twice this month".
2. The **poller** (runs every 60 s) logs in to Gmail over IMAP and fetches *unread* mail sent to the `+support` alias. It skips auto-replies, our own mail and replies to existing threads (those go to a human).
3. The email is saved in SQLite as `status='processing'`. `Message-ID` is unique, so the same email is never handled twice.
4. **Find candidates:** TF-IDF keyword search over past resolved tickets → top 3 (T-1303 = 0.51).
5. **Check the match:** one Groq call: "Does this past resolution solve the new ticket? Give `match_score` 0–100." The email text is PII-redacted first.
6. **Decide:**
   - `match_score ≥ 85` → **auto-reply** with T-1303's resolution, rewritten as a short friendly email. Status becomes `auto_replied`.
   - otherwise → **holding reply** ("Thanks, our team will respond within 1 business day"). Status becomes `open`, and the ticket appears in the agent page.
7. **Agent page** (Streamlit): agent opens the ticket, types the answer, clicks **Send & save**. The customer gets the email, and the ticket is saved as `resolved` and added to the search index, so the next similar email is answered automatically.

### 1.2 Three test cases (from `data/`)

| Case | Email | Expected | Why |
|---|---|---|---|
| **Happy path** | NT-3 "Getting charged twice this month" | Top candidate T-1303. Groq score ≥ 85 → auto-reply with the duplicate-charge resolution. | Core flow. |
| **Tricky edge** | NT-1 "Can't log in, password reset email never arrives" | Keyword search says T-1001 (0.61, highest of all!), but T-1001 is about a *rejected* password, not a missing email. Groq scores it < 85 → **holding reply**, then a human answers. | Shows why a keyword score alone must not auto-send answers. |
| **Failure / fallback** | NT-2 while Groq is down (timeout / 429 / bad key) | No auto-reply. **Holding reply** is sent and the ticket goes to the human queue. Logged `fallback_reason=llm_timeout`. | When unsure, never guess to a customer. |
| *Learning loop* | NT-4 "Snowflake integration failing" | No candidate is close → holding reply. Agent answers → saved. A second Snowflake email is then auto-answered. | "Store it for next time." |

### 1.3 Worked examples: what actually happens inside

**How the search works (plain words):** every past ticket is turned into a list of word weights. Rare, meaningful words like "charged", "twice" and "snowflake" count a lot; common words like "the" and "customer" count almost nothing. A new email is turned into the same kind of list, and we measure how much the two lists overlap: 0.0 means nothing in common, 1.0 means identical. That is the **TF-IDF score**. It only *shortlists* 3 candidates. Groq then gives the **match score (0–100)** that decides send or hold.

> TF-IDF scores below are **measured** on `data/`. Groq scores and reply texts are **expected/illustrative**; the eval run confirms them.

#### Example 1: Repeat problem → auto-reply

```
EMAIL IN   From: customer@shop.com   To: you+support@gmail.com
           Subject: Getting charged twice this month
           Body: My card statement shows two charges for what should be a single monthly payment.

STEP 1  Filters        to +support alias ✓, not auto-reply ✓, not a reply to us ✓  → process
STEP 2  TF-IDF top 3   T-1303 "Charged twice for the same billing cycle"   0.51
                       T-1302 "Unable to update credit card on file"       0.10
                       T-1304 "Downgrade request not reflected..."         0.09
STEP 3  0.51 ≥ 0.15 → ask Groq (email text redacted first)
STEP 4  Groq JSON      {"best_ticket_id":"T-1303","match_score":93,"needs_human_action":true,
                        "reason":"same symptom: duplicate charge for one billing cycle",
                        "reply":"Hi, sorry about the double charge. This happens when a payment retry
                                 runs after the original payment already went through. We'll refund
                                 the duplicate charge..."}
STEP 5  93 ≥ 85 → AUTO-REPLY sent. Status auto_replied. Because a refund needs a person to act,
        needs_human_action=true → it also appears under "Action needed" on the agent page.
```

#### Example 2: Looks similar but isn't → holding reply

```
EMAIL IN   Subject: Can't log in, password reset email never arrives
           Body: I requested a password reset an hour ago and the email still hasn't shown up, even in spam.

STEP 2  TF-IDF top 3   T-1001 "Unable to log in after password reset"      0.61  ← highest score of ALL examples
                       T-1403 "Scheduled weekly report email stopped..."   0.11
                       T-1003 "2FA code not being received via SMS"        0.07
STEP 4  Groq JSON      {"best_ticket_id":"T-1001","match_score":35,
                        "reason":"T-1001: password was REJECTED; here the reset email never ARRIVES – different cause"}
STEP 5  35 < 85 → HOLDING REPLY: "Thanks for reaching out — our team will get back to you within 1 business day."
        Status open → shows on the agent page.
```

A keyword-only "≥ 80–90%" rule would never catch this: the keyword score is high, but the answer would be wrong.

#### Example 3: New problem → human answers → next time automatic

```
EMAIL IN (day 1)  Subject: Our data warehouse integration with Snowflake is failing
                  Body: The new Snowflake sync fails with an unclear connection error.

STEP 2  TF-IDF top 3   T-1105 "Integration with HubSpot throwing auth error"  0.26
                       T-1102 "Sync job stuck at 'in progress'..."            0.19
                       T-1101 "Salesforce data not syncing..."                0.18
STEP 4  Groq           match_score 20 ("different integration, no Snowflake precedent")
STEP 5  HOLDING REPLY sent, status open.

AGENT (agent page)     Types: "Snowflake needs our egress IPs on its network policy allow-list.
                        Add 203.0.113.0/24 under Admin → Security → Network policies, then re-run the sync."
                       Clicks Send & save → customer gets the answer; saved as KB ticket E-41; index rebuilt.

EMAIL IN (day 5, another customer)  Subject: Snowflake sync connection error
STEP 2  TF-IDF top 1   E-41 "Our data warehouse integration with Snowflake is failing"  high (shares snowflake/sync/connection/error)
STEP 4  Groq           match_score 90 → AUTO-REPLY with the agent's day-1 answer. Nobody had to touch it.
```

### 1.4 Why not Pinecone (or another vector database)?

Pinecone stores **AI embeddings** and searches them by similarity. It's a good tool, but the wrong size for this job today:

| | Our choice: TF-IDF in memory | Pinecone |
|---|---|---|
| Data size it suits | Up to ~100k tickets (we have **40**) | Millions of vectors |
| Extra pieces needed | None | Pinecone account + API key, **plus an embeddings API** (Groq has none, so OpenAI etc.), plus a sync job to keep both stores consistent |
| Speed | < 10 ms, no network | Network round-trip per search |
| Privacy | Ticket text stays on our server | Every ticket is sent to 2 more vendors (embeddings + Pinecone) |
| Cost | Free | Paid tiers as data grows |
| Accuracy here | Finds the right candidate for every example in `data/` | Better with synonyms ("sign in" vs "login"), but **would not fix Example 2**: "password reset" emails still look alike. Groq's check is what fixes that |

**When we'd switch:** once the KB passes ~100k tickets, or once synonym misses show up in the logs (top candidate wrong). The swap touches only `matcher.py`: replace "TF-IDF top 3" with "embedding top 3". A simpler first step would be **pgvector** in Postgres (same database, no extra vendor) before Pinecone.

### 1.5 What each person sees

| Who | Where | What they see |
|---|---|---|
| **Customer** | Their normal email inbox only. **No website, no login** | One of three emails (below) |
| **Support agent / lead** | Agent page (Streamlit), `http://<ec2-ip>:8501`, password-protected | Open tickets to answer, actions to do, what the bot sent, a test box |

#### Customer view: emails only

**A) Auto-reply (match found, score ≥ 85), arrives within ~1–2 min:**
```
From:    Solari Support <you+support@gmail.com>
Subject: Re: Getting charged twice this month

Hi,

Thanks for contacting Solari Support. We've seen this before: when a payment retry runs
after the original payment already succeeded, the card can be charged twice. We'll refund
the duplicate charge, and you'll see it back on your card in 5–10 business days.

—
This is an automated answer based on a similar solved case (ref T-1303).
If it doesn't solve your problem, just reply to this email and a team member will take over.
```

**B) Holding reply (no confident match):**
```
Subject: Re: Our data warehouse integration with Snowflake is failing

Hi,

Thanks for reaching out — we've received your request (ref #41).
A member of our support team will get back to you within 1 business day.
```

**C) Agent's answer (later, same email thread):** the text the agent typed on the agent page, sent from the same support address.

#### Agent view: the website (Streamlit)

```
┌───────────────────────────────────────────────────────────────────────────────┐
│  Solari Support Assistant                                       [Log out]     │
│  Today:  12 emails  ·  7 auto-replied  ·  4 waiting for you  ·  1 action needed  ·  0 errors │
├───────────────────────────────────────────────────────────────────────────────┤
│ [ Open tickets (4) ] [ Action needed (1) ] [ Auto-replied (7) ] [ Try a ticket ] │
├───────────────────────────────────────────────────────────────────────────────┤
│ OPEN TICKETS — customer got the holding reply, waiting for a human            │
│                                                                               │
│ #41  Our data warehouse integration with Snowflake is failing   10:42  [Open] │
│ #38  Can't log in, password reset email never arrives           09:15  [Open] │
│ ...                                                                           │
│ ── #41 opened ──────────────────────────────────────────────────────────────  │
│ From: customer@shop.com                                                       │
│ "The new Snowflake sync fails with an unclear connection error..."            │
│ Why not auto-answered: best match T-1105 scored 20/100                        │
│   ("different integration, no Snowflake precedent")                           │
│ Closest past tickets: T-1105 HubSpot auth error · T-1102 Sync job stuck       │
│                                                                               │
│ Your answer:                                                                  │
│ ┌───────────────────────────────────────────────────────────────────────────┐ │
│ │ Snowflake needs our egress IPs on its network policy allow-list...        │ │
│ └───────────────────────────────────────────────────────────────────────────┘ │
│                     [ Send & save to knowledge base ]                         │
└───────────────────────────────────────────────────────────────────────────────┘
```

| Tab | Shows | Agent does |
|---|---|---|
| **Open tickets** | Emails that got the holding reply, with why no auto-answer + closest past tickets as hints | Types the answer → **Send & save**: emailed to the customer + saved for next time |
| **Action needed** | Auto-replied emails where a person must still act (refund, unlock account) | Does the action → **Mark done** |
| **Auto-replied** | Everything the bot sent: email, matched ticket, score, the exact reply | Spot-checks the bot; flags a bad reply → ticket moves to Open |
| **Try a ticket** | Paste any subject + body → shows top 3 matches, Groq score and the reply it *would* send. **Sends nothing** | Demo and testing without Gmail |

## 2. Layer Diagram

```mermaid
flowchart TB
    subgraph L1["UI"]
        MAIL["Customer's email client"]
        ADMIN["Streamlit agent page: open tickets, answer, try-a-ticket box"]
    end
    subgraph L2["Entry"]
        POLL["poller.py: IMAP fetch every 60 s, SMTP send"]
    end
    subgraph L3["Logic / AI"]
        MATCH["matcher.py: TF-IDF top 3, then Groq match_score 0-100"]
    end
    subgraph L4["Guardrails"]
        GR["email filters · PII redaction · JSON schema check · score ≥ 85 rule"]
    end
    subgraph L5["Data"]
        DB[("SQLite: kb_tickets, emails")]
    end
    subgraph L6["Observability"]
        LOG["JSON logs to journald, one line per email"]
    end
    MAIL --> POLL --> GR --> MATCH --> DB
    ADMIN --> DB
    ADMIN --> POLL
    POLL -.-> LOG
```

## 3. Stack Rationale

| Choice | Why | Skipped |
|---|---|---|
| Python 3.12 + `uv` | Already set up; `uv sync --frozen` on EC2 | — |
| **Gmail IMAP/SMTP via stdlib** (`imaplib`, `smtplib`, `email`) | No extra dependency; works with a Gmail **App Password** | Gmail API/OAuth: more setup; webhooks need a public HTTPS endpoint |
| **SQLite** | One file, zero setup | Postgres: overkill for 150/day |
| **scikit-learn TF-IDF** | Finds candidates in milliseconds, for free | Pinecone / embeddings: see §1.4 |
| **Groq via `openai` SDK** | Fast, cheap yes/no-style judgement; one client also works for OpenAI/Gemini | LangChain / LangGraph / agents: there is only one LLM call |
| **Streamlit** | Agent page in ~80 lines | FastAPI + React: not needed, no external API consumers |

## 4. Human-in-the-Loop

- **Auto-send only when sure:** `match_score ≥ 85` *and* the answer comes from a stored resolution (the LLM only rewords it, so it can't invent fixes).
- **Everything else goes to a human:** no match, Groq down, a customer replying to the thread ("still broken"), or anything odd.
- **Every auto-reply ends with:** "This is an automated answer based on a similar solved case. If it doesn't help, just reply and a person will take over." Any reply routes to a human.
- **The knowledge base only grows through humans:** only agent-written answers are saved as new resolutions.

## 5. Observability & Failure Handling

- One JSON log line per email: `email_id, decision (auto_replied|open|ignored), top_ticket, tfidf_score, match_score, llm_ms, total_ms, fallback_reason`. No email body is logged.
- Agent page header: counts of today's auto-replied / open / failed emails.
- Any error falls back to the holding reply + human queue. The poller survives a single bad email (per-email `try/except`); systemd restarts it on a crash.
- Full table: [HLD §7](docs/hld.md#7-failure-handling).

## 6. Guardrails & Evaluation

Email filters (alias only, no auto-replies, no loops), PII redaction before Groq, JSON schema check on Groq output, and the 85 threshold. A golden set of 8 cases from `data/` checks the auto-reply vs hold decision. Specs: [LLD §5](docs/lld.md#5-guardrails) and [LLD §6](docs/lld.md#6-provider-switching--evaluation).

## 7. Configuration (`.env`, never committed)

| Variable | Purpose | Default | Req? |
|---|---|---|---|
| `SUPPORT_EMAIL` | Gmail `+support` alias customers write to | — | **Required** |
| `GMAIL_USER` | Gmail login (the base address) | — | **Required** |
| `GMAIL_APP_PASSWORD` | Gmail App Password (needs 2-Step Verification) | — | **Required** |
| `POLL_INTERVAL_S` | Inbox check interval | `60` | Optional |
| `GROQ_API_KEY` | Groq key. Missing → every email gets the holding reply | — | Required for auto-replies |
| `LLM_PROVIDER` | `groq` \| `openai` \| `gemini` | `groq` | Optional |
| `GROQ_MODEL` | Model ID (verify it is still in the Groq console) | `llama-3.3-70b-versatile` | Optional |
| `OPENAI_API_KEY` / `GEMINI_API_KEY` | Only if switching provider | — | Optional |
| `AUTO_REPLY_THRESHOLD` | Minimum `match_score` to auto-send | `85` | Optional |
| `CANDIDATE_MIN_TFIDF` | Below this, no LLM call → straight to hold | `0.15` | Optional |
| `LLM_TIMEOUT_S` | Groq timeout | `8` | Optional |
| `DB_PATH` | SQLite file | `data/app.db` | Optional |
| `ADMIN_PASSWORD` | Agent page password | — | **Required** |
| `LOG_LEVEL` | Log level | `INFO` | Optional |

## 8. Runbook

**Build order (2.5 h):** seed DB + matcher (40 min) → Groq check + tests (30 min) → poller IMAP/SMTP (30 min) → agent page (25 min) → evals + EC2 deploy (25 min). If behind, cut the agent page's stats header first.

**Gmail setup (once):** enable 2-Step Verification → Google Account → Security → App passwords → create one → put it in `.env`. Mail to `you+support@gmail.com` lands in the same inbox, and the poller only touches those emails.

```bash
uv sync && cp .env.example .env    # fill values, chmod 600 .env
uv run python scripts/seed_db.py   # loads data/tickets.json
uv run pytest -q                   # offline, no Gmail/Groq needed
uv run python -m hcltech_hackathon.poller          # start inbox worker
uv run streamlit run src/hcltech_hackathon/admin.py # agent page
```

**EC2:** `git clone` → `uv sync --frozen` → `.env` → seed → `sudo systemctl enable --now support-poller support-admin`. Security group: only 8501 (agent page) from your IP, plus 22. Logs: `journalctl -u support-poller -f`.

**Demo:** send NT-3 text from another email account to `you+support@gmail.com` → auto-reply in about 60 s. Send NT-4 → holding reply → answer it on the agent page → send NT-4 again → auto-reply.
