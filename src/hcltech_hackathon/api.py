"""FastAPI application: health, ticket analysis, resolve (learning loop), search, stats.

No `from __future__ import annotations` here: FastAPI must resolve the dependency aliases
defined inside create_app() at import time.
"""

import hmac
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import __version__
from .config import Settings, get_settings
from .logging_utils import configure_logging, get_logger, request_id_var
from .schemas import (
    KBTicket,
    NewTicket,
    ResolveRequest,
    SearchRequest,
    SearchResult,
    StatsOut,
    TicketAnalysis,
)
from .service import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    TicketService,
    build_service,
)

log = get_logger(__name__)


def _upper(v: str) -> str:
    return v.strip().upper()


# Path IDs are accepted in any case and upper-cased, like the body schema does.
TicketIdPath = Annotated[str, Path(pattern=r"^[A-Za-z]{1,5}-\d{1,8}$", max_length=20)]


def create_app(settings: Settings | None = None, ai_provider: object | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        service = build_service(settings, ai_provider)
        app.state.service = service
        log.info("startup_complete", extra={"history_size": service.matcher.size,
                                            "ai": service.ai.name, "env": settings.app_env})
        yield

    app = FastAPI(title="Solari Similar-Ticket Assistant", version=__version__,
                  lifespan=lifespan, redoc_url=None,
                  docs_url="/docs" if settings.app_env != "prod" else None)

    if settings.cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins,
                           allow_methods=["GET", "POST"],
                           allow_headers=["Content-Type", "X-API-Key", "X-Request-ID"])

    # ------------------------------------------------------------------ middleware
    @app.middleware("http")
    async def request_context(request: Request, call_next):  # type: ignore[no-untyped-def]
        incoming = request.headers.get("x-request-id", "")
        try:
            rid = str(uuid.UUID(incoming))
        except ValueError:
            rid = str(uuid.uuid4())
        token = request_id_var.set(rid)
        t0 = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            log.exception("unhandled_error", extra={"path": request.url.path})
            response = JSONResponse({"error": "internal_error", "request_id": rid},
                                    status_code=500)
        latency = round((time.perf_counter() - t0) * 1000, 1)
        response.headers["X-Request-ID"] = rid
        log.info("http_request", extra={"method": request.method, "path": request.url.path,
                                        "status": response.status_code, "latency_ms": latency})
        request_id_var.reset(token)
        return response

    # ------------------------------------------------------------------ errors
    def _error(status: int, error: str, detail: object) -> JSONResponse:
        return JSONResponse({"error": error, "detail": detail,
                             "request_id": request_id_var.get()}, status_code=status)

    @app.exception_handler(RequestValidationError)
    async def on_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Field names and messages only - never echo submitted values (they may contain PII).
        details = [{"field": ".".join(str(p) for p in e["loc"][1:]) or "body", "msg": e["msg"]}
                   for e in exc.errors()]
        return _error(422, "validation_error", details)

    @app.exception_handler(InvalidRequestError)
    async def on_invalid(request: Request, exc: InvalidRequestError) -> JSONResponse:
        return _error(422, "validation_error", str(exc))

    @app.exception_handler(NotFoundError)
    async def on_not_found(request: Request, exc: NotFoundError) -> JSONResponse:
        return _error(404, "not_found", str(exc))

    @app.exception_handler(ConflictError)
    async def on_conflict(request: Request, exc: ConflictError) -> JSONResponse:
        return _error(409, "conflict", str(exc))

    # ------------------------------------------------------------------ deps
    def require_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
        expected = settings.api_key.get_secret_value()
        if not x_api_key or not hmac.compare_digest(x_api_key.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="missing or invalid X-API-Key")

    def svc(request: Request) -> TicketService:
        return request.app.state.service

    Auth = Depends(require_key)
    Svc = Annotated[TicketService, Depends(svc)]

    # ------------------------------------------------------------------ routes
    @app.get("/health")
    def health(request: Request) -> JSONResponse:
        service: TicketService = request.app.state.service
        checks: dict[str, object] = {"history_size": service.matcher.size,
                                     "ai": service.ai.name, "version": __version__}
        try:
            checks["db"] = "ok" if service.repo.ping() else "fail"
        except Exception:
            checks["db"] = "fail"
        healthy = checks["db"] == "ok" and service.matcher.size > 0
        checks["status"] = "ok" if healthy else "degraded"
        return JSONResponse(checks, status_code=200 if healthy else 503)

    @app.post("/api/tickets", dependencies=[Auth], status_code=201)
    def analyze_ticket(ticket: NewTicket, service: Svc, response: Response) -> TicketAnalysis:
        """Validate a new ticket (ticket ID first), then return similar past tickets.

        201 = analysed now; 200 = known past ticket or already analysed (same text);
        409 = ticket_id reused with different text; 422 = schema violation.
        """
        analysis, created = service.analyze(ticket)
        if not created:
            response.status_code = 200
        return analysis

    @app.get("/api/tickets", dependencies=[Auth])
    def list_tickets(
        service: Svc,
        status: Literal["open", "resolved"] | None = None,
        urgency: Literal["high", "medium", "low"] | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[TicketAnalysis]:
        """status=open is sorted most urgent first, then longest waiting."""
        return service.list(status, urgency, limit)

    @app.get("/api/tickets/{ticket_id}", dependencies=[Auth])
    def get_ticket(ticket_id: TicketIdPath, service: Svc) -> TicketAnalysis:
        return service.get(_upper(ticket_id))

    @app.post("/api/tickets/{ticket_id}/resolve", dependencies=[Auth])
    def resolve_ticket(ticket_id: TicketIdPath, req: ResolveRequest,
                       service: Svc) -> TicketAnalysis:
        """Record the agent's resolution; the ticket becomes searchable immediately."""
        return service.resolve(_upper(ticket_id), req)

    @app.post("/api/search", dependencies=[Auth])
    def search(req: SearchRequest, service: Svc) -> SearchResult:
        """Ad hoc search of the history. Nothing is saved."""
        return service.search(req.subject, req.description, req.k)

    @app.get("/api/history/{ticket_id}", dependencies=[Auth])
    def history_ticket(ticket_id: TicketIdPath, service: Svc) -> KBTicket:
        return service.history_get(_upper(ticket_id))

    @app.get("/api/stats", dependencies=[Auth])
    def stats(service: Svc) -> StatsOut:
        return StatsOut(**service.repo.stats(), history_size=service.matcher.size)

    return app


def __getattr__(name: str) -> FastAPI:
    # `uvicorn hcltech_hackathon.api:app` - built lazily so importing this module (e.g. in
    # tests) does not require a configured environment.
    if name == "app":
        return create_app()
    raise AttributeError(name)
