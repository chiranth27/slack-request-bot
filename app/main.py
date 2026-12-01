"""FastAPI entrypoint.

Endpoints:
    POST /slack/commands      <- the /request slash command
    POST /slack/interactions  <- Approve / Reject button clicks
    GET  /health              <- liveness + DB check

Both Slack endpoints are guarded by `verified_body`, which checks the HMAC
signature, the timestamp window, and rejects replayed signatures.
"""

import json
import logging
import os
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Annotated
from urllib.parse import parse_qsl

from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from slack_sdk import WebClient

from app import db, workflow
from app.logging_conf import setup_logging
from app.security import MAX_AGE_SECONDS, SignatureError, verify_slack_signature

load_dotenv()
setup_logging(os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    missing = [
        k
        for k in ("SLACK_BOT_TOKEN", "SLACK_SIGNING_SECRET", "APPROVER_CHANNEL")
        if not os.getenv(k)
    ]
    if missing:
        log.warning("missing_config", extra={"missing": missing})
    log.info("startup", extra={"db_path": db.db_path()})
    yield


app = FastAPI(title="Slack Request-Approval Bot", lifespan=lifespan)


@lru_cache
def get_slack_client() -> WebClient:
    return WebClient(token=os.getenv("SLACK_BOT_TOKEN"))


SlackClient = Annotated[WebClient, Depends(get_slack_client)]


@app.middleware("http")
async def access_log(request: Request, call_next):
    trace_id = uuid.uuid4().hex[:12]
    start = time.perf_counter()
    response = await call_next(request)
    log.info(
        "http_request",
        extra={
            "trace_id": trace_id,
            "method": request.method,
            "path": request.url.path,
            "status": response.status_code,
            "duration_ms": round((time.perf_counter() - start) * 1000, 1),
        },
    )
    response.headers["X-Request-ID"] = trace_id
    return response


async def verified_body(request: Request) -> bytes:
    """Return the raw body only if the request is authentically from Slack."""
    body = await request.body()
    signature = request.headers.get("X-Slack-Signature", "")
    try:
        verify_slack_signature(
            signing_secret=os.getenv("SLACK_SIGNING_SECRET", ""),
            timestamp=request.headers.get("X-Slack-Request-Timestamp", ""),
            signature=signature,
            body=body,
        )
    except SignatureError as exc:
        log.warning("signature_rejected", extra={"reason": str(exc), "path": request.url.path})
        raise HTTPException(status_code=401, detail="invalid signature") from exc

    if not db.remember_signature(signature, MAX_AGE_SECONDS):
        log.warning("replay_rejected", extra={"path": request.url.path})
        raise HTTPException(status_code=401, detail="replayed request")
    return body


VerifiedBody = Annotated[bytes, Depends(verified_body)]


def _form(body: bytes) -> dict[str, str]:
    return dict(parse_qsl(body.decode(), keep_blank_values=True))


def _ephemeral(text: str) -> dict:
    return {"response_type": "ephemeral", "text": text}


@app.post("/slack/commands")
def slash_command(body: VerifiedBody, background: BackgroundTasks, client: SlackClient):
    form = _form(body)
    user_id = form.get("user_id", "")
    try:
        item, reason = workflow.parse_request_text(form.get("text", ""))
    except ValueError:
        return _ephemeral(workflow.USAGE)

    req = db.create_request(user_id, item, reason)
    log.info("request_created", extra={"request_id": req["id"], "requester": user_id})

    # Ack now; talk to Slack after the response is sent.
    background.add_task(workflow.post_request, client, req, os.getenv("APPROVER_CHANNEL", ""))
    return _ephemeral(
        f"Request #{req['id']} for *{item}* submitted. You'll get a DM once it's decided."
    )


@app.post("/slack/interactions")
def interaction(body: VerifiedBody, background: BackgroundTasks, client: SlackClient):
    try:
        payload = json.loads(_form(body).get("payload", ""))
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="bad payload") from exc

    if payload.get("type") != "block_actions":
        return Response(status_code=200)

    approver = payload.get("user", {}).get("id", "")
    for action in payload.get("actions", []):
        status = workflow.ACTIONS.get(action.get("action_id"))
        if status is None:
            continue
        try:
            request_id = int(action.get("value", ""))
        except ValueError:
            continue

        req = db.decide(request_id, status, approver)
        if req is None:
            # Already decided (double-click, second approver, Slack retry): no-op.
            log.info(
                "decision_ignored",
                extra={"request_id": request_id, "attempted": status, "approver": approver},
            )
            continue

        log.info(
            "request_decided",
            extra={"request_id": request_id, "status": status, "approver": approver},
        )
        background.add_task(workflow.notify_decision, client, req)

    return Response(status_code=200)


@app.get("/health")
def health():
    try:
        db.ping()
    except sqlite3.Error:
        log.exception("health_db_failed")
        return JSONResponse({"status": "error", "db": "unavailable"}, status_code=503)
    return {"status": "ok"}
