"""Night Watch HTTP service: GET /health, POST /decide."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response


def _load_dotenv():
    p = Path(__file__).resolve().parent.parent / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

from .compiler import Compiler  # noqa: E402
from .engine import Engine  # noqa: E402
from .validate import ValidationError, validate_event  # noqa: E402

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nightwatch")


class _Ring(logging.Handler):
    """Last log records in memory, readable at GET /debug/log (no secrets are logged)."""

    def __init__(self, size=200):
        super().__init__(logging.INFO)
        from collections import deque
        self.buf = deque(maxlen=size)

    def emit(self, record):
        if record.levelno >= logging.WARNING or record.name == "nightwatch.compiler":
            self.buf.append(f"{self.format(record)}"[:600])


ring = _Ring()
ring.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
logging.getLogger("nightwatch").addHandler(ring)

compiler = Compiler()
engine = Engine(compiler)


async def _gc_loop():
    while True:
        await asyncio.sleep(600)
        try:
            engine.gc()
        except Exception:
            log.exception("gc failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_gc_loop())
    asyncio.create_task(compiler.warmup())
    yield
    task.cancel()


app = FastAPI(title="Night Watch", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def _json(status: int, body: dict) -> Response:
    return Response(content=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
                    status_code=status, media_type="application/json")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/")
async def root():
    return {"service": "night-watch", "status": "ok",
            "sessions": len(engine.sessions), "compiled_rules_cached": len(compiler.cache),
            "providers": [p.name for p in compiler.providers]}


@app.get("/debug/log")
async def debug_log():
    return {"records": list(ring.buf)[-100:]}


@app.post("/decide")
async def decide(request: Request):
    arrived = time.monotonic()
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except Exception:
        return _json(400, {"error": "MALFORMED_JSON"})
    try:
        ts = validate_event(ev)
        status, body = await engine.handle(ev, ts, arrived)
    except ValidationError as e:
        return _json(e.status, {"error": e.code})
    except Exception:
        log.exception("unexpected error")
        return _json(200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
    return _json(status, body)
