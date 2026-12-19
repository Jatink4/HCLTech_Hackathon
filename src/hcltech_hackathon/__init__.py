"""Solari support similar-ticket assistant."""

__version__ = "0.2.0"


def main() -> None:
    """Console entry point: run the API server (`uv run hcltech-hackathon`).

    Binds to localhost only; the agent page and any reverse proxy run on the same host.
    """
    import uvicorn

    from .config import get_settings

    get_settings()  # fail fast on bad config before binding the port
    uvicorn.run("hcltech_hackathon.api:app", host="127.0.0.1", port=8000)
