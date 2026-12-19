"""Streamlit agent page. Talks to the FastAPI backend only (never to the DB directly).

Run: uv run streamlit run src/hcltech_hackathon/ui.py
"""

from __future__ import annotations

import hmac
import json
from typing import Any

import httpx
import streamlit as st

from hcltech_hackathon.config import UISettings
from hcltech_hackathon.schemas import CATEGORIES

st.set_page_config(page_title="Solari similar tickets", page_icon=":material/support_agent:",
                   layout="wide")

LEVEL = {
    "strong": ("Strong match: very likely the same problem", st.success, ":material/verified:"),
    "possible": ("Possible match: check the root cause before reusing the fix", st.warning,
                 ":material/help:"),
    "none": ("No close match: this looks new. Closest tickets shown for context", st.info,
             ":material/fiber_new:"),
}
# Urgency colours: red = pick up first, yellow = today, green = when there is time.
URGENCY = {
    "high": ("red", "High", ":material/priority_high:"),
    "medium": ("yellow", "Medium", ":material/schedule:"),
    "low": ("green", "Low", ":material/low_priority:"),
}
OUTCOME = {
    "already_analyzed": "This ticket ID was already analysed; showing the saved result.",
    "known_ticket": "This ticket ID is a past resolved ticket; showing it directly.",
}


@st.cache_resource
def get_ui_settings() -> UISettings:
    return UISettings()  # type: ignore[call-arg]  # values come from env


@st.cache_resource
def get_client() -> httpx.Client:
    s = get_ui_settings()
    return httpx.Client(base_url=s.api_base_url, timeout=20.0,
                        headers={"X-API-Key": s.api_key.get_secret_value()})


# ------------------------------------------------------------------ session state (one place)
st.session_state.setdefault("authed", False)
st.session_state.setdefault("flash", None)          # (kind, message) shown once
st.session_state.setdefault("last_analysis", None)  # result of the New ticket form


def api(method: str, path: str, **kwargs: Any) -> Any:
    """Call the API. Raises RuntimeError with a readable message on failure."""
    try:
        r = get_client().request(method, path, **kwargs)
    except httpx.HTTPError as e:
        raise RuntimeError(f"Backend unavailable ({type(e).__name__}). Is the API running?") from e
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = r.text[:200]
        if isinstance(detail, list):  # validation errors: [{"field", "msg"}]
            detail = "; ".join(f"{d.get('field')}: {d.get('msg')}" for d in detail)
        raise RuntimeError(f"{r.status_code}: {detail}")
    return r.json()


def flash(kind: str, message: str) -> None:
    st.session_state.flash = (kind, message)


# ------------------------------------------------------------------ callbacks
def resolve_cb(ticket_id: str) -> None:
    notes = st.session_state.get(f"res_{ticket_id}", "")
    used = st.session_state.get(f"used_{ticket_id}")
    payload = {"resolution_notes": notes,
               "used_ticket_id": None if used in (None, "None of these") else used}
    try:
        api("POST", f"/api/tickets/{ticket_id}/resolve", json=payload)
    except RuntimeError as e:
        flash("error", str(e))
        return
    flash("success", f"{ticket_id} resolved and added to the history. "
                     "Similar tickets will now find it.")
    last = st.session_state.last_analysis
    if last and last["ticket_id"] == ticket_id:
        st.session_state.last_analysis = None


def use_draft_cb(ticket_id: str, text: str) -> None:
    st.session_state[f"res_{ticket_id}"] = text


def load_examples_cb() -> None:
    try:
        path = get_ui_settings().examples_path
        records = json.loads(path.read_text(encoding="utf-8")).get("new_tickets", [])
    except (OSError, ValueError) as e:
        flash("error", f"Could not read the examples file: {e}")
        return
    done, failed = [], []
    for rec in records:
        try:
            res = api("POST", "/api/tickets", json=rec)
            done.append(f"{res['ticket_id']} → {res['match_level']}")
        except RuntimeError as e:  # e.g. 409: that ID was already used for other text
            failed.append(f"{rec.get('ticket_id')} ({e})")
    if failed:
        flash("error", "Loaded: " + (", ".join(done) or "none") + ". Skipped: "
              + "; ".join(failed))
    else:
        flash("success", "Loaded example tickets: " + ", ".join(done)
              + ". See the Open tickets tab.")


# ------------------------------------------------------------------ rendering helpers
def urgency_badge(urgency: str) -> str:
    color, label, icon = URGENCY[urgency]
    return f":{color}-badge[{icon} {label}]"


def render_result(a: dict[str, Any]) -> None:
    """Urgency, level banner, suggestion, AI line and the top matches."""
    if a["urgency_source"] == "given":
        why = "set by the requester"
    else:
        why = "auto: " + "; ".join(a["urgency_reasons"])
    st.markdown(f"**Urgency** {urgency_badge(a['urgency'])} :small[{why}]")
    text, box, icon = LEVEL[a["match_level"]]
    box(f"**{text}** · top score {a['top_score']:.0%}", icon=icon)
    if a.get("outcome") in OUTCOME:
        st.caption(OUTCOME[a["outcome"]])
    if a["suggestion"] and a["match_level"] != "none":
        src = a["recommended_ticket_id"]
        st.markdown(f"**Suggested next step** (from {src}): {a['suggestion']}")
    ai = a["ai"]
    if ai["status"] == "used":
        st.caption(f":material/smart_toy: AI check ({ai['confidence']}% sure): {ai['reason']}"
                   + (" · decided the label" if a["decided_by"] == "ai" else ""))
    elif ai["status"] not in ("disabled", "not_needed"):
        st.caption(f":material/smart_toy: AI check unavailable ({ai['status']}); "
                   "keyword result shown.")

    if not a["matches"]:
        st.info("No past ticket shares any meaningful words with this one.",
                icon=":material/search_off:")
    for m in a["matches"]:
        star = ":material/star: " if m["ticket_id"] == a["recommended_ticket_id"] else ""
        with st.container(border=True):
            st.markdown(f"{star}**{m['ticket_id']}** · {m['score']:.0%} · {m['subject']}")
            terms = ", ".join(m["shared_terms"]) or "-"
            st.caption(f"{m['category']} · {m['created_at']} · matched on: {terms}"
                       + (" · AI pick" if m["ai_pick"] else ""))
            st.markdown(f"**Resolution:** {m['resolution_notes']}")


def render_resolve(a: dict[str, Any]) -> None:
    tid = a["ticket_id"]
    if a["status"] != "open":
        if a.get("resolution_notes"):
            st.markdown(f"**Resolved** {a.get('resolved_at') or ''} · helped by: "
                        f"{a.get('used_ticket_id') or 'none'}")
            st.text(a["resolution_notes"])
        return
    st.markdown("**Resolve this ticket**")
    options = ["None of these", *[m["ticket_id"] for m in a["matches"]]]
    rec = a["recommended_ticket_id"]
    st.selectbox("Which past ticket helped?", options, key=f"used_{tid}",
                 index=options.index(rec) if rec in options else 0)
    if rec:
        rec_text = next((m["resolution_notes"] for m in a["matches"]
                         if m["ticket_id"] == rec), None)
        if rec_text:
            st.button(f"Use {rec}'s resolution as a draft", icon=":material/content_copy:",
                      key=f"draft_{tid}", on_click=use_draft_cb, args=(tid, rec_text))
    st.text_area("Resolution notes", key=f"res_{tid}",
                 placeholder="What fixed it? This is saved to the history for next time.")
    st.button("Resolve and save to history", icon=":material/task_alt:", type="primary",
              key=f"resolve_{tid}", on_click=resolve_cb, args=(tid,))


# ------------------------------------------------------------------ password gate
if not st.session_state.authed:
    st.title("Solari similar tickets")
    with st.form("login"):
        pw = st.text_input("Password", type="password", key="password")
        if st.form_submit_button("Sign in", icon=":material/login:", type="primary",
                                 key="login_submit"):
            expected = get_ui_settings().admin_password.get_secret_value()
            if hmac.compare_digest(pw.encode(), expected.encode()):
                st.session_state.authed = True
                st.rerun()
            st.error("Wrong password.")
    st.stop()

# ------------------------------------------------------------------ header
with st.container(horizontal=True, vertical_alignment="center"):
    st.title("Solari similar tickets")
    st.button("Refresh", icon=":material/refresh:", key="refresh")

if st.session_state.flash:
    kind, msg = st.session_state.flash
    (st.success if kind == "success" else st.error)(msg)
    st.session_state.flash = None

try:
    stats = api("GET", "/api/stats")
except RuntimeError as e:
    st.error(str(e), icon=":material/cloud_off:")
    st.stop()

with st.grid(6):
    st.metric("Past tickets searchable", stats["history_size"], border=True)
    st.metric("Open", stats["open"], border=True)
    st.metric(":red[:material/priority_high: Urgent open]", stats["open_high"], border=True)
    st.metric("Resolved", stats["resolved"], border=True)
    st.metric("Strong matches", stats["strong"], border=True)
    st.metric("Resolved with a past ticket", stats["suggestion_used"], border=True)

new_tab, open_tab, resolved_tab, search_tab = st.tabs(
    ["New ticket", "Open tickets", "Resolved", "Search history"], key="view", on_change="rerun",
)

# ------------------------------------------------------------------ new ticket
if new_tab.open:
    with new_tab:
        st.caption("Enter a new ticket. Its ticket ID is checked first, then similar past "
                   "tickets are shown.")
        with st.form("new_ticket"):
            c1, c2, c3 = st.columns([1, 1, 1])
            ticket_id = c1.text_input("Ticket ID", placeholder="NT-5", key="nt_id")
            category = c2.selectbox("Category (optional)", ["(unknown)", *CATEGORIES],
                                    key="nt_category")
            priority = c3.selectbox("Priority", ["Auto (from text)", "High", "Medium", "Low"],
                                    key="nt_priority",
                                    help="Leave on Auto to infer urgency from the ticket text.")
            subject = st.text_input("Subject", key="nt_subject")
            description = st.text_area("Description", key="nt_description")
            submitted = st.form_submit_button("Find similar tickets", icon=":material/search:",
                                              type="primary", key="nt_submit")
        st.button("Load the 4 example tickets (NT-1 to NT-4)", icon=":material/upload_file:",
                  key="load_examples", on_click=load_examples_cb)
        if submitted:
            payload: dict[str, Any] = {"ticket_id": ticket_id, "subject": subject,
                                       "description": description}
            if category != "(unknown)":
                payload["category"] = category
            if priority != "Auto (from text)":
                payload["priority"] = priority.lower()
            try:
                st.session_state.last_analysis = api("POST", "/api/tickets", json=payload)
            except RuntimeError as err:
                st.session_state.last_analysis = None
                st.error(str(err))
        a = st.session_state.last_analysis
        if a:
            st.subheader(f"{a['ticket_id']} · {a['subject']}")
            render_result(a)
            render_resolve(a)

# ------------------------------------------------------------------ open tickets
if open_tab.open:
    with open_tab:
        st.caption("Most urgent first, then the ones waiting longest.")
        show = st.pills("Urgency", ["High", "Medium", "Low"], selection_mode="multi",
                        default=["High", "Medium", "Low"], key="urgency_filter")
        tickets = [a for a in api("GET", "/api/tickets", params={"status": "open"})
                   if a["urgency"].capitalize() in show]
        if not tickets:
            st.info("No open tickets here. Add one in the New ticket tab.",
                    icon=":material/done_all:")
        label = {"strong": "Strong match", "possible": "Possible match", "none": "No match"}
        for a in tickets:
            with st.expander(f"{urgency_badge(a['urgency'])} **{a['ticket_id']}** · "
                             f"{a['subject']} · :gray[{label[a['match_level']]}]"):
                st.text(a["description"])
                render_result(a)
                render_resolve(a)

# ------------------------------------------------------------------ resolved
if resolved_tab.open:
    with resolved_tab:
        tickets = api("GET", "/api/tickets", params={"status": "resolved"})
        if not tickets:
            st.info("Nothing resolved yet.", icon=":material/inbox:")
        else:
            st.dataframe(
                [{"ticket": a["ticket_id"], "urgency": a["urgency"], "subject": a["subject"],
                  "match": a["match_level"],
                  "recommended": a["recommended_ticket_id"], "helped": a["used_ticket_id"],
                  "resolved at": a["resolved_at"]} for a in tickets],
                hide_index=True, alt="Resolved tickets and which past ticket helped",
            )

# ------------------------------------------------------------------ search history
if search_tab.open:
    with search_tab:
        left, right = st.columns([2, 1])
        with left:
            st.caption("Search past tickets by text. Nothing is saved.")
            with st.form("search"):
                s_subject = st.text_input("Subject", key="s_subject")
                s_description = st.text_area("Description", key="s_description")
                s_go = st.form_submit_button("Search", icon=":material/search:",
                                             type="primary", key="s_submit")
            if s_go:
                try:
                    render_result(api("POST", "/api/search", json={
                        "subject": s_subject, "description": s_description}))
                except RuntimeError as err:
                    st.error(str(err))
        with right:
            st.caption("Look up a past ticket by ID.")
            with st.form("lookup"):
                lookup_id = st.text_input("Ticket ID", placeholder="T-1303", key="lookup_id")
                l_go = st.form_submit_button("Look up", icon=":material/manage_search:",
                                             key="lookup_submit")
            if l_go and not lookup_id.strip():
                st.error("Enter a ticket ID, e.g. T-1303.")
            elif l_go:
                try:
                    t = api("GET", f"/api/history/{lookup_id.strip()}")
                except RuntimeError as err:
                    st.error(str(err))
                else:
                    with st.container(border=True):
                        st.markdown(f"**{t['ticket_id']}** · {t['subject']}")
                        st.caption(f"{t['category']} · {t['created_at']} · {t['source']}")
                        st.text(t["description"])
                        st.markdown(f"**Resolution:** {t['resolution_notes']}")
