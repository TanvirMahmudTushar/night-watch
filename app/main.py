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
