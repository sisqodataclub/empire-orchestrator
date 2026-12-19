# app/main.py
import sys
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.db.session import engine, Base


def _run_startup_migrations():
    """Idempotent schema migrations for existing databases.

    create_all() only creates missing tables; it never adds columns to
    tables that already exist. New columns added to models therefore
    need an explicit, repeatable ALTER TABLE here. This MUST run before
    any code path queries the affected columns.
    """
    from sqlalchemy import text

    migrations = [
        # organizations.account_label (cookie/session account tagging)
        "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS account_label VARCHAR",
    ]
    with engine.begin() as conn:
        for stmt in migrations:
            try:
                conn.execute(text(stmt))
            except Exception as exc:
                # Log loudly to stderr so failures are visible in container logs.
                print(f"[startup-migration] FAILED ({stmt}): {exc}", file=sys.stderr, flush=True)
                raise


# Run migrations immediately after engine creation, BEFORE create_all or any session use.
_run_startup_migrations()

# Create tables if they don't exist
Base.metadata.create_all(bind=engine)

from app.routers import missions, dashboard, auth, chat

app = FastAPI(title="Empire Orchestrator - Multi-Tenant")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(auth.router)                     # login/logout at root paths
app.include_router(dashboard.router, prefix="/api/v1")
app.include_router(missions.router, prefix="/api/v1")
app.include_router(chat.router, prefix="/api/v1")

@app.get("/health")
async def health():
    return {"status": "ok"}
