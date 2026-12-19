# Solari Similar-Ticket Assistant

When a new support ticket comes in, an agent sees the **3 most similar past tickets with how they were resolved**. Each result comes with:
- A **strong / possible / no close match** label.
- The words it matched on.
- A one-line suggested next step.

Every new ticket also gets an **urgency colour**: :red_circle: **high** (charged wrongly, locked out, security, outage), :yellow_circle: **medium** (something broken or slow), :green_circle: **low** (cosmetic or a question). The open queue shows the most urgent first. A `priority` sent with the ticket overrides the rules.

When the agent resolves the ticket, it is added to the history, so the next similar ticket finds it.

- **Keyword matching is the core** (no AI needed): synonyms, word stems and TF-IDF. Search takes ~1 ms.
- **Optional AI check (Groq):** confirms "same root cause?" and writes the one-liner. It never replaces the real past resolution, and any failure falls back to keywords.

> **Live demo:** `http://<EC2-PUBLIC-IP>:8501` *(placeholder, fill in after deploy)*

**Docs:**
- [SOLUTION_DESIGN.md](SOLUTION_DESIGN.md): problem, assumptions, approach, trade-offs, future work
- [docs/hld.md](docs/hld.md): architecture, data model, flows, failure handling
- [docs/lld.md](docs/lld.md): modules, schemas, code flows, tests

## How a ticket is handled

```
new ticket ─► 1. schema check (Pydantic) ─► 2. ticket-ID check ─► 3. keyword search (top 3)
                 422 + field name              known past ID → show it       │
                                               re-submit → saved result       ▼
                                               same ID, other text → 409   4. optional AI check
                                                                              │ (fallback: keywords)
                                                                              ▼
              7. resolution joins history ◄─ 6. agent resolves ◄─ 5. label + matches + suggestion
```

## Results on the provided data

| Ticket | Top match | Score | Keywords only | With AI check |
|---|---|---|---|---|
| NT-3 "Getting charged twice" | T-1303 | 79% | strong | strong (confirmed) |
| NT-2 "Chart shows nothing for revenue" | T-1201 | 58% | possible | **strong** |
| NT-1 "Password reset email never arrives" | T-1001 | 63% | possible | possible, **fix not suggested** (AI: different root cause) |
| NT-4 "Snowflake integration failing" | T-1105 | 36% | no close match | no close match |

**Golden set** (18 cases, `evals/`):

| Metric | Keywords only | With live AI |
|---|---|---|
| Wrong "strong" labels | **0** | **0** |
| Right ticket in the top 3 | 15/15 | 15/15 |
| Genuine repeats labelled strong | 8/15 | **15/15** |
| p95 latency | ~1 ms | ~1 s |

## Run locally (uv)

Requires [uv](https://docs.astral.sh/uv/). It installs Python 3.12 itself.

```bash
uv sync
cp .env.example .env           # set API_KEY (≥16 chars) and ADMIN_PASSWORD (≥8); GROQ_API_KEY optional

uv run hcltech-hackathon                               # terminal 1: API on http://127.0.0.1:8000
uv run streamlit run src/hcltech_hackathon/ui.py       # terminal 2: agent page on http://localhost:8501
```

In the agent page, click **Load the 4 example tickets**, or type one in **New ticket**. Then open **Open tickets** (red first; filter by urgency), pick the past ticket that helped, and click **Resolve and save to history**.

**No server needed:** run the full flow on the example file from the command line:
```bash
uv run python -m hcltech_hackathon.cli data/new_tickets_example.json          # keywords only
uv run python -m hcltech_hackathon.cli data/new_tickets_example.json --ai     # + Groq check
```

**API docs:** http://127.0.0.1:8000/docs (when `APP_ENV=dev`). Example call:
```bash
curl -X POST http://127.0.0.1:8000/api/tickets -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"ticket_id":"NT-3","subject":"Getting charged twice this month","description":"Card statement shows two charges for one monthly payment."}'
```

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Status, history size, AI on/off (no key needed) |
| POST | `/api/tickets` | Validate (ticket ID first) and analyse a new ticket: 201 new · 200 known/re-submit · 409 ID reused · 422 invalid |
| GET | `/api/tickets?status=open\|resolved&urgency=high\|medium\|low` | List analysed tickets (open: most urgent first) |
| GET | `/api/tickets/{id}` | One analysis |
| POST | `/api/tickets/{id}/resolve` | `{resolution_notes, used_ticket_id?}`: resolve and add to the history |
| POST | `/api/search` | Search without saving |
| GET | `/api/history/{id}` | A past ticket |
| GET | `/api/stats` | Counts, including open tickets per urgency |

## Tests and evals

```bash
uv run pytest                                  # 131 offline tests (no network, no Groq)
uv run ruff check .                            # lint incl. security rules
uv run python -m evals.run_evals               # golden set, keywords only (gates: 0 wrong strong, recall@3 ≥ 0.9)
uv run python -m evals.run_evals --ai          # same with live Groq (~18 requests, paced 8 s apart)
```

The tests cover:
- Matching, and the 4 example tickets.
- Ticket-ID validation (format, re-submit, known ID, conflicts).
- Schema limits.
- PII redaction.
- The learning loop.
- Urgency rules, given priority, open-queue order and filter, old-DB migration.
- API status codes and auth; CORS; config validation.
- Every AI failure mode falling back to keywords.
- The eval gates.
- The CLI.

## Deploy to AWS EC2 (uv + systemd, no Docker)

| Service | Listens on | Role |
|---|---|---|
| `support-api` | `127.0.0.1:8000` | FastAPI. Localhost only |
| `support-ui` | `0.0.0.0:8501` | Streamlit agent page |

1. **Launch the instance:** Ubuntu 24.04 (t3.small). In the security group, open ports 22 and 8501 **to your IP only**.
2. **Install and configure** (as the `ubuntu` user):
   ```bash
   sudo apt-get update && sudo apt-get install -y git curl
   curl -LsSf https://astral.sh/uv/install.sh | sh && source ~/.local/bin/env
   git clone <your-repo-url> ~/HCLTech_hackathon && cd ~/HCLTech_hackathon
   uv sync --frozen --no-dev
   nano .env && chmod 600 .env          # same values as local; never commit it
   ```
3. **Start the services:**
   ```bash
   sudo cp deploy/support-api.service deploy/support-ui.service /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl enable --now support-api support-ui
   curl http://127.0.0.1:8000/health
   ```
4. **Logs:** `journalctl -u support-api -f` (JSON, one line per request or ticket, never ticket text).
5. **Update:** `git pull && uv sync --frozen --no-dev && sudo systemctl restart support-api support-ui`.

The service files assume the user `ubuntu` and the path `/home/ubuntu/HCLTech_hackathon`. Edit them if yours differ.

## Not handled yet / known limitations

- **No helpdesk integration.** Agents paste tickets into the page or a system calls `POST /api/tickets`. A Zendesk/Freshdesk sidebar is the next step.
- **Thresholds (70% / 45%) were tuned on 18 cases.** Re-check them with real data: `run_evals`, plus the "which ticket helped" counts on the page.
- **Keyword limits:** heavy paraphrases with no shared words score low without the AI check. Multi-word synonyms only match in order.
- **Groq free tier is ~100 requests/day and 8k tokens/min.** That's too little for 150 tickets/day, so production needs a paid Groq tier. When the limit is hit, tickets fall back to keyword results (`ai.status = rate_limited`).
- **AI calls add ~0.5–1 s** per new ticket. Re-submits and searches below a 15% score skip the AI.
- **One shared password and API key, and no HTTPS.** Add SSO and TLS (Caddy/nginx) before real customer data.
- **SQLite with one API process** is fine at 10× volume. Use Postgres for multiple workers.
- **Urgency is keyword rules**, so unusual wording can be under-rated. Send the helpdesk `priority` when there is one.
- English only. No attachments.
- `pytest` shows one harmless Starlette deprecation warning (httpx TestClient).
