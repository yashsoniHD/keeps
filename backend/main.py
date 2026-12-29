import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from config import settings
from services.logging_setup import setup_logging
from services.mcp_server import build_mcp_app
from services.rate_limit import RateLimitMiddleware

setup_logging()
log = logging.getLogger("keeps.app")

os.makedirs(settings.TEMP_DOWNLOAD_DIR, exist_ok=True)

mcp_app = build_mcp_app()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # A mounted app's own lifespan never runs, so start the MCP session manager here.
    async with mcp_app.router.lifespan_context(mcp_app):
        yield


app = FastAPI(title=settings.PROJECT_NAME, version=settings.VERSION, lifespan=lifespan)

# Order matters: add the rate limiter BEFORE CORS so CORS stays the outermost middleware and
# wraps the limiter's 429 with CORS headers (otherwise the browser can't read the response).
app.add_middleware(RateLimitMiddleware, limit_per_min=settings.RATE_LIMIT_PER_MIN)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://localhost:3001",
        "http://localhost:5173",
        f"https://{settings.GOOGLE_CLOUD_PROJECT}.web.app",
        f"https://{settings.GOOGLE_CLOUD_PROJECT}.firebaseapp.com",
        # Dedicated hosting site (firebase.json "site": "keeps").
        "https://keeps.web.app",
        "https://keeps.firebaseapp.com",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    log.error("unhandled exception on %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": "Something went wrong on our side. Please try again."})


@app.get("/health")
def health():
    return {"status": "healthy", "version": settings.VERSION}


_client_log = logging.getLogger("keeps.client")


@app.post("/api/client-errors")
async def client_errors(request: Request):
    """Frontend error sink: window.onerror/unhandledrejection report here so browser
    failures show up in Cloud Logging instead of dying in users' consoles.
    Unauthenticated by design (errors often happen before sign-in); body is capped."""
    body = (await request.body())[:2048].decode("utf-8", errors="ignore")
    _client_log.error("client error: %s", body, extra={"source": "frontend"})
    return {"status": "logged"}


from routers.ingest import router as ingest_router      # noqa: E402
from routers.process import router as process_router    # noqa: E402
from routers.notes import router as notes_router        # noqa: E402
from routers.tokens import router as tokens_router      # noqa: E402
from routers.search import router as search_router      # noqa: E402
from routers.categories import router as categories_router  # noqa: E402
from routers.connections import router as connections_router  # noqa: E402

app.include_router(ingest_router, prefix="/api")
app.include_router(process_router, prefix="/api")
app.include_router(notes_router, prefix="/api")
app.include_router(tokens_router, prefix="/api")
app.include_router(search_router, prefix="/api")
app.include_router(categories_router, prefix="/api")
app.include_router(connections_router, prefix="/api")

# Claude connector: /mcp plus its OAuth endpoints (/authorize, /token, /register, /revoke,
# /.well-known/oauth-*). Those live at the origin's root, so this catch-all mount must stay last.
app.mount("/", mcp_app)
