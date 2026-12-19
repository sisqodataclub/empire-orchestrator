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

    columns_to_add = [
        ("account_label", "VARCHAR"),
        ("ceo_name", "VARCHAR"),
    ]
    with engine.begin() as conn:
        existing_cols = {
            row[1]
            for row in conn.execute(text("PRAGMA table_info(organizations)")).fetchall()
        }
        if not existing_cols:
            return
        for col, col_type in columns_to_add:
            if col not in existing_cols:
                stmt = f"ALTER TABLE organizations ADD COLUMN {col} {col_type}"
                try:
                    conn.execute(text(stmt))
                except Exception as exc:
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
