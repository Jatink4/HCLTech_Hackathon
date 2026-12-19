from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hcltech_hackathon.api import create_app
from hcltech_hackathon.config import Settings
from hcltech_hackathon.schemas import NewTicket
from hcltech_hackathon.service import TicketService, build_service

ROOT = Path(__file__).resolve().parent.parent
API_KEY = "test-key-0123456789abcdef"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]  # ignore any developer .env
        app_env="test",
        api_key=API_KEY,
        db_path=tmp_path / "tickets.db",
        seed_path=ROOT / "data" / "tickets.json",
        cors_origins=["http://allowed.example"],
        groq_api_key=None,  # never call a real LLM from the offline suite
    )


@pytest.fixture
def service(settings: Settings) -> TicketService:
    return build_service(settings)


@pytest.fixture
def client(settings: Settings):
    with TestClient(create_app(settings)) as c:
        c.headers.update({"X-API-Key": API_KEY})
        yield c


# The four example tickets from data/new_tickets_example.json: (subject, description)
NT1 = ("Can't log in, password reset email never arrives",
       "A customer requested a password reset an hour ago and says the email still hasn't shown "
       "up, even after checking spam.")
NT2 = ("Chart shows nothing for the revenue tab",
       "The revenue tab on the main dashboard is completely empty for this customer, no bars, no "
       "error message, just white space.")
NT3 = ("Getting charged twice this month",
       "Customer's card statement shows two charges for what should be a single monthly "
       "subscription payment.")
NT4 = ("Our data warehouse integration with Snowflake is failing",
       "Customer set up a new integration to sync data into their Snowflake warehouse and it's "
       "failing with an unclear connection error.")

# Differently-worded repeat of T-1303: keywords alone score ~48% ("possible").
PARAPHRASE = ("Money taken from my card two times",
              "This month the subscription fee came out of my account twice")


def ticket(tid: str, subject_desc: tuple[str, str], **kw: object) -> NewTicket:
    return NewTicket(ticket_id=tid, subject=subject_desc[0], description=subject_desc[1], **kw)


def body(tid: str, subject_desc: tuple[str, str], **kw: object) -> dict:
    return {"ticket_id": tid, "subject": subject_desc[0], "description": subject_desc[1], **kw}
