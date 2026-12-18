#!/bin/sh
set -eu

echo "Waiting for database..."
python - <<'PY'
import asyncio, os
import asyncpg
from urllib.parse import urlparse, unquote

raw = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
u = urlparse(raw)

async def wait() -> None:
    last = None
    for _ in range(40):
        try:
            conn = await asyncpg.connect(
                host=u.hostname,
                port=u.port or 5432,
                user=unquote(u.username or ""),
                password=unquote(u.password or ""),
                database=(u.path or "/leopar_stock_sync").lstrip("/"),
            )
            await conn.close()
            return
        except Exception as exc:
            last = exc
            await asyncio.sleep(1)
    raise SystemExit(f"database not ready: {last}")

asyncio.run(wait())
print("database is ready")
PY

echo "Running database migrations..."
alembic upgrade head

echo "Starting Leopar POS on 0.0.0.0:8000"
exec uvicorn app.main:app --host 0.0.0.0 --port 8000
