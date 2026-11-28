"""HTTP API. Thin layer: parse request, open a pooled connection, call service."""
from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager

from fastapi import Body, FastAPI, Request, Response
from fastapi.responses import JSONResponse

from app import service
from app.engine.rules import RuleError
from app.store.db import close_pool, get_pool, init_schema
from app.store.versions import NoActiveVersion

REPLICA = os.environ.get("REPLICA_ID", "local")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Run the blocking DB wait in a thread so the event loop stays responsive
    # (uvicorn's supervisor restarts workers whose loop stops answering).
    await asyncio.to_thread(init_schema)
    yield
    await asyncio.to_thread(close_pool)


app = FastAPI(title="Aptos P3 pricing engine", lifespan=lifespan)


@app.middleware("http")
async def replica_header(request: Request, call_next):
    # Server-Timing lets a client separate time spent in the app from
    # time spent queuing in the network, load balancer or client itself.
    t0 = time.perf_counter()
    response = await call_next(request)
    response.headers["X-Replica"] = REPLICA
    response.headers["Server-Timing"] = f"app;dur={(time.perf_counter() - t0) * 1000:.1f}"
    return response


@app.exception_handler(RuleError)
async def _rule_error(_req, exc: RuleError):
    return JSONResponse(status_code=422, content={"error": "INVALID_INPUT", "message": str(exc)})


@app.exception_handler(NoActiveVersion)
async def _no_version(_req, exc: NoActiveVersion):
    return JSONResponse(status_code=409, content={"error": "NO_ACTIVE_RULE_SET", "message": str(exc)})


@app.exception_handler(service.ServiceError)
async def _service_error(_req, exc: service.ServiceError):
    return JSONResponse(status_code=exc.status, content={"error": exc.code, "message": exc.message})


def _run(fn, *args):
    service.price_ms.set(0.0)
    with get_pool().connection() as conn:
        out = fn(conn, *args)
    return out, service.price_ms.get()


def _timed(result_and_price, response: Response):
    out, price = result_and_price
    response.headers["X-Price-Ms"] = f"{price:.1f}"
    return out


# Sync handlers run in FastAPI's thread pool, so a DB wait never blocks the event loop.

@app.get("/health")
def health():
    _run(lambda conn: conn.execute("SELECT 1"))
    return {"status": "ok", "replica": REPLICA}


@app.post("/rulesets", status_code=201)
def publish_rule_set(rules: list[dict] = Body(..., embed=True)):
    return _run(service.publish_rule_set, rules)[0]


@app.get("/rulesets/active")
def active_rule_set():
    return _run(service.get_active_version)[0]


@app.post("/quotes", status_code=201)
def create_quote(response: Response, body: dict = Body(...)):
    return _timed(_run(service.create_quote, body), response)


@app.get("/quotes/{quote_id}")
def get_quote(quote_id: str):
    return _run(service.get_quote, quote_id)[0]


@app.get("/quotes/{quote_id}/replay")
def replay_quote(quote_id: str):
    return _run(service.replay_quote, quote_id)[0]


@app.post("/orders", status_code=201)
def place_order(quote_id: str = Body(..., embed=True)):
    return _run(service.place_order, quote_id)[0]


@app.post("/orders/{order_id}/confirm")
def confirm_order(order_id: str):
    return _run(service.confirm_order, order_id)[0]


@app.post("/orders/{order_id}/cancel")
def cancel_order(order_id: str):
    return _run(service.cancel_order, order_id)[0]