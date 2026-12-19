# Low-Level Design: Similar-Ticket Assistant

> How it's coded. Why: [hld.md](hld.md), [../SOLUTION_DESIGN.md](../SOLUTION_DESIGN.md). Run: [../README.md](../README.md).

## 1. Module map

```
src/hcltech_hackathon/
  __init__.py       main(): validate settings, run uvicorn on 127.0.0.1:8000   (uv run hcltech-hackathon)
  config.py         Settings (API) / UISettings (agent page); pydantic-settings, SecretStr, validators
  logging_utils.py  JSON log formatter + request_id ContextVar
  schemas.py        Ticket schema: NewTicket, KBTicket; API DTOs (TicketAnalysis, MatchOut, ...)
  textnorm.py       SYNONYMS, STOPWORDS, normalize(), surface_terms() for "shared words"
  matcher.py        TfidfIndex (immutable) + Matcher (thread-safe rebuild), level()
  ai.py             AIService adapter → GroqProvider (httpx); Verdict schema; prompt builder
  guardrails.py     redact() (email, Luhn card, phone, API keys); fix_line() = last sentence of a resolution
  db.py             Repository: schema, kb_tickets + new_tickets, all SQL
  seed.py           data/tickets.json → validated KBTicket list
  service.py        decide() + TicketService (analyze, search, resolve, get); build_service()
  api.py            FastAPI app factory: middleware, auth, routes, error handlers
  urgency.py        Urgency rules: high / medium / low + reasons (given priority wins)
  cli.py            uv run python -m hcltech_hackathon.cli data/new_tickets_example.json [--ai]
  ui.py             Streamlit agent page (calls the API over httpx)
evals/golden_dataset.json + run_evals.py      18 labelled cases, gates
deploy/support-api.service, support-ui.service  systemd units for EC2
tests/                                        pytest, offline
```

## 2. Dependencies

```bash
uv add fastapi "uvicorn[standard]" httpx pydantic pydantic-settings scikit-learn snowballstemmer streamlit
uv add --dev pytest ruff
```
There's no LLM SDK: Groq is called through its OpenAI-compatible REST endpoint with `httpx`. The DB uses the stdlib `sqlite3`.

## 3. Ticket schema (`schemas.py`)

```python
TICKET_ID_PATTERN = r"^[A-Z]{1,5}-\d{1,8}$"          # T-1001, NT-1

class NewTicket(StrictModel):                        # extra="forbid"
    ticket_id:   TicketId                            # strip + upper-case, then pattern; 422 if bad
    subject:     CleanStr  (3..200 chars)            # CleanStr: NFKC, control chars removed, not blank
    description: CleanStr  (10..4000 chars)
    category:    Category | None = None              # auth|sync|render|billing|export|perm|perf|api|general
    tags:        list[Tag] = []  (≤ 10, each ^[a-z0-9-]{1,40}$)
    created_at:  date | None = None
    priority:    Literal["high","medium","low"] | None = None   # overrides the urgency rules

class KBTicket(BaseModel):                           # a row of data/tickets.json (+ source)
    ticket_id, category, subject, description, resolution_notes, tags, created_at,
    status: Literal["resolved"], source: Literal["seed", "agent"]

class ResolveRequest(StrictModel):
    resolution_notes: CleanStr (10..4000);  used_ticket_id: TicketId | None = None
class SearchRequest(StrictModel):  subject, description (same limits);  k: int = 3 (1..10)
```

**Responses:**
- `MatchOut` {ticket_id, subject, category, created_at, score, shared_terms[], resolution_notes, ai_pick}
- `AICheck` {status, confidence, reason}
- `SearchResult` / `TicketAnalysis` also carry {urgency, urgency_source (given|rules), urgency_reasons[]}
- `TicketAnalysis` {ticket_id, outcome (analyzed|already_analyzed|known_ticket), status (open|resolved), match_level, recommended_ticket_id, decided_by, top_score, suggestion, ai, matches[], known_ticket, resolution_notes, used_ticket_id, received_at, resolved_at}
- `StatsOut` (includes open_high / open_medium / open_low)

## 4. Key flows

### 4.1 Normalisation (`textnorm.py`), applied to the history *and* new tickets

1. Lowercase.
2. Apply phrase synonyms, longest phrase first: `double charged`→`charged twice`, `sign in`→`login`, `blank|nothing|white space`→`empty`, `otp|mfa`→`2fa`, `download`→`export`, `spinner`→`loading`, `read-only`→`viewer`, …
3. Tokenise with `[a-z0-9]+`.
4. Drop stopwords (sklearn's list plus support filler like customer, please, issue).
5. Snowball-stem each word.

Word order is ignored (unigrams), so jumbled text gives the same tokens. `surface_terms(text)` maps each stem back to the first readable word, so the agent sees "charged, twice" rather than "charg".

### 4.2 Matching (`matcher.py`)

```python
class TfidfIndex:     # immutable snapshot; indexes subject + description (not the resolution: new tickets describe symptoms)
    vec = TfidfVectorizer(ngram_range=(1, 1), sublinear_tf=True, token_pattern=r"\S+", lowercase=False)
    def search(subject, description, k) -> MatchResult:
        scores = X @ q.T                               # rows are L2-normalised → cosine
        order by (-score, ticket_id); keep score > 0; top k
        shared_terms = stems in both query and ticket, sorted by idf (rarest first), max 6

class Matcher:        # holds the current index; rebuild() builds a new one and swaps it under a lock
    def level(score) -> "strong" if ≥ STRONG_MATCH_MIN (0.70) else "possible" if ≥ POSSIBLE_MATCH_MIN (0.45) else "none"
```

### 4.3 Decision (`service.decide`), shared by the API, CLI and evals

```python
def decide(matcher, ai, subject, description, *, k, ai_min_score, ai_min_confidence) -> Decision:
    r = matcher.match(subject, description, k);  level = matcher.level(r.top_score)
    d = Decision(result=r, level=level, recommended=r.best if level != "none" else None, decided_by="keywords")
    if not ai.enabled:                          d.ai_status = "disabled"
    elif r.top_score < ai_min_score:            d.ai_status = "not_needed"   # nothing related to check
    else:
        out = ai.check(subject, description, top 3 candidates)
        if not out.used:  d.ai_status = out.fallback_reason        # deterministic fallback: keep keywords
        elif v.same_issue and v.confidence >= ai_min_confidence:
            d.level, d.decided_by = "strong", "ai";  d.recommended = candidate(v.best_ticket_id)
            d.suggestion = v.suggestion
        elif not v.same_issue:
            ai_rejected = True                                     # don't push the old fix
            if v.confidence >= ai_min_confidence and level == "strong":
                d.level, d.decided_by = "possible", "ai"           # confident disagreement → downgrade
    if d.suggestion is None and d.recommended and not ai_rejected:
        d.suggestion = fix_line(d.recommended.ticket.resolution_notes)   # rule-based one-liner
    return d   # matches trimmed to k (plus the AI pick if it was beyond k)
```

### 4.4 Ticket-ID check and analysis (`TicketService.analyze`)

```python
def analyze(t: NewTicket) -> tuple[TicketAnalysis, created: bool]:
    h = sha256(normalize_ws(subject) + "\n" + normalize_ws(description))
    if (row := repo.new_get(t.ticket_id)):                       # already analysed
        if row.content_hash != h: raise ConflictError("ticket_id already used with different content")
        return row.as_analysis(outcome="already_analyzed"), False
    if (kb := repo.kb_get(t.ticket_id)):                         # a past resolved ticket
        if casefold(kb.subject) != casefold(t.subject): raise ConflictError("ticket_id belongs to past ticket ...")
        return TicketAnalysis(outcome="known_ticket", known_ticket=kb, match_level="strong", ...), False
    d = decide(...)
    repo.new_insert(t, h, d)              # INSERT; a concurrent duplicate → IntegrityError → re-read → as above
    log.info("ticket_analyzed", ticket_id, level, top_ticket, top_score, decided_by, ai_status, ms)  # no text
    return analysis, True
```

### 4.5 Resolve: the learning loop (`TicketService.resolve`)

1. Look up the ticket: 404 if unknown, 409 if already resolved.
2. If `used_ticket_id` is given, it must exist in the history (else 422-style 409).
3. Set `new_tickets` to status `resolved`, with resolution_notes, used_ticket_id and resolved_at.
4. Insert into `kb_tickets`: same `ticket_id`, **redacted** subject, description and resolution, category = the ticket's category or the recommended ticket's category or `general`, `source='agent'`.
5. Run `matcher.rebuild(repo.kb_all())`, about 5 ms at 40 rows and ~1 s at 100k. Future: incremental rebuild.

### 4.6 AI adapter (`ai.py`)

| Piece | Detail |
|---|---|
| Protocol | `AIProvider.complete_json(system, user) -> str`. Implementation `GroqProvider`: POST `{GROQ_BASE_URL}/chat/completions`, model `GROQ_MODEL` (default `openai/gpt-oss-120b`), `temperature=0`, `response_format=json_object`, `max_tokens=800`, `reasoning_effort=low` for GPT-OSS models, timeout `AI_TIMEOUT_S` |
| Prompt | The system prompt says text in `<new_ticket>`/`<past_ticket>` is untrusted data; "same issue" means the same root cause (the NT-1 trap is given as an example). Output: `{best_ticket_id, same_issue, confidence 0-100 = how sure it is of its same_issue answer, reason ≤25 words, suggestion ≤30 words based ONLY on that ticket's resolution}` |
| Input guard | `redact()`; forged tags stripped; lengths capped (ticket 2,000 chars, each candidate field 600) |
| Output guard | Pydantic `Verdict` (ID pattern, bool, 0–100, length caps). `best_ticket_id` must be one of the candidates. It may be null only when `same_issue=false` |
| Errors | `timeout`, `rate_limited` (429), `auth_error` (401/403), `provider_error` (5xx/network), `bad_output`, `unknown_ticket` become `AIOutcome(used=False, fallback_reason)` |

### 4.7 API (`api.py`)

| Method | Path | Body → Response | Codes |
|---|---|---|---|
| GET | `/health` | → db, history size, ai, version, status | 200 / 503; no auth |
| POST | `/api/tickets` | `NewTicket` → `TicketAnalysis` | 201 analysed, 200 known or already analysed, 409, 422 |
| GET | `/api/tickets?status=open\|resolved&urgency=high\|medium\|low&limit=` | → `TicketAnalysis[]` | 200 |
| GET | `/api/tickets/{ticket_id}` | → `TicketAnalysis` | 200 / 404 / 422 |
| POST | `/api/tickets/{ticket_id}/resolve` | `ResolveRequest` → `TicketAnalysis` | 200 / 404 / 409 / 422 |
| POST | `/api/search` | `SearchRequest` → `SearchResult` (nothing saved) | 200 / 422 |
| GET | `/api/history/{ticket_id}` | → `KBTicket` | 200 / 404 |
| GET | `/api/stats` | → `StatsOut` | 200 |

**Middleware and errors:**
- A request-ID middleware sets a UUID, echoes it in `X-Request-ID`, and writes one JSON access log line per request.
- `X-API-Key` is checked with `hmac.compare_digest`.
- 422 responses list field and message only, never the submitted values.
- `/docs` is hidden when `APP_ENV=prod`.

### 4.7a Urgency (`urgency.py`)

`assess(subject, description, given=None) -> (level, source, reasons)`:
1. If `given` (the ticket's `priority`) is set → `(given, "given", ["set by the requester"])`.
2. Otherwise lowercase the text, remove apostrophes and run the regex rules:

| Level | Rule (reason shown) | Example triggers |
|---|---|---|
| high | money: customer charged wrongly | charged twice, double charge, refund |
| high | access blocked: customer can't get in | can't log in, locked out, SSO blank page, 2FA code never arrives |
| high | security: possible unauthorised access | security, breach, former employee, old key still works |
| high | outage: many users or production affected | outage, all users, production |
| medium | broken: a feature fails or shows wrong data | fail, error, missing, blank, wrong |
| medium | slow: performance problem | slow, times out, spinning, delay |
| low | no urgency signals | (no rule hit) |

The level is the highest rule hit; the reasons are the labels at that level. History spread: 8 high / 29 medium / 3 low.

### 4.8 Agent page (`ui.py`, Streamlit)

**Login:** a password gate checked against `ADMIN_PASSWORD` with `compare_digest`.

**Header metrics:** history size, open, urgent open (red), resolved, % strong, % where a suggestion helped.

| Tab | Contents |
|---|---|
| **New ticket** | Form (ticket ID, subject, description, optional category, priority Auto/High/Medium/Low) → analysis card. A button loads the 4 example tickets from `data/new_tickets_example.json` |
| **Open tickets** | Most urgent first, urgency filter (pills). One expander per open ticket, labelled with a red/yellow/green urgency badge: analysis, plus a resolve form ("Use this resolution as a draft" button and a "Which past ticket helped?" select) |
| **Resolved** | Table of resolved tickets: ID, urgency, level, recommended, used, resolved at |
| **Search history** | Ad hoc search (nothing saved) and lookup by ticket ID |

**Analysis card:**
- The urgency badge and why (auto reasons or "set by the requester").
- A coloured label: green strong, orange possible, grey none.
- The suggestion.
- The AI check line.
- The top-3 matches, each with score, "matched on: …" and the resolution.

## 5. Guardrails summary

| Where | Guard |
|---|---|
| Input | Pydantic schema (ID pattern, length caps, `extra=forbid`, NFKC, control characters stripped, enum category) |
| Duplicates | `ticket_id` primary key + content hash → idempotent or 409 |
| Privacy | `redact()` before the LLM and before history inserts. Logs contain IDs, scores and timings only |
| LLM | Delimited untrusted input, strict output schema, candidate-ID check, the human always decides, deterministic fallback |
| Safety of labels | "strong" requires ≥ 0.70 or an AI confirmation at ≥ 85, and the AI can downgrade a keyword match. Gate: 0 wrong strong labels on the eval set |

## 6. Evaluation (`evals/`)

`golden_dataset.json`: 18 cases, each with `expected_ticket` (or `null` when no past fix applies) and `expected_level` (keywords only).

| Ids | Kind |
|---|---|
| G01–G03 | Exact or jumbled |
| G04–G12 | Rephrased, including typos (NT-2 and NT-3 included) |
| G13 | The NT-1 trap |
| G14–G15 | Novel (NT-4, invoice) |
| G16–G18 | Hard paraphrases |

`uv run python -m evals.run_evals [--ai]` prints a table and writes `evals/reports/<mode>-latest.json`.

| Metric | Gate |
|---|---|
| **Wrong strong labels** (strong, but the recommended ticket isn't the expected one, or no ticket should match) | **= 0** |
| Top-1 correct on standard cases | ≥ 11 / 12 |
| Recall@3 on all cases that have a correct ticket | ≥ 0.90 |
| p95 search latency | < 50 ms (keyword mode) |
| Level matches expected, AI upgrades and downgrades, AI fallbacks | reported |

## 7. Testing (`uv run pytest`, offline, temp SQLite, fake AI providers, mocked Groq HTTP)

| File | Covers |
|---|---|
| `test_matching.py` | Normalisation and synonyms; exact and jumbled repeats; NT-1..NT-4 levels; shared terms are readable; ties by ID; rebuild picks up new tickets |
| `test_schema.py` | Ticket-ID format (lower-case accepted and upper-cased; bad IDs rejected); length limits; unknown fields; control characters; category enum; redaction; `fix_line` |
| `test_service.py` | ID check: known past ticket, already analysed (idempotent), same ID with different text → 409; resolve adds to history and the next similar ticket becomes strong; double resolve → 409; redaction on resolve; logs contain no ticket text |
| `test_api.py` | Health; 401 without key; 201/200/409/422 paths; 422 never echoes input; request ID; CORS; config validation |
| `test_ai.py` | AI upgrade (including picking keyword #2); low confidence; downgrade of a strong keyword match; "not same issue" hides the old fix; fallback for timeout, 429, 401, 5xx, bad JSON, invented ID; no key → disabled; prompt redacts PII and strips forged tags; Groq request shape |
| `test_evals.py` | Keyword golden run meets the gates; an oracle AI fixes G16–G18 with 0 wrong strong labels |
| `test_urgency.py` | Rules on NT-1..NT-4, security, outage, slow, cosmetic, question; given priority wins; open queue order and urgency filter; stats; search/known ticket carry urgency; old DB migrated and back-filled |
| `test_cli.py` | The CLI on `data/new_tickets_example.json` prints the 4 tickets with the expected top matches |
