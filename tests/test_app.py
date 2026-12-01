import json
import time
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app, get_slack_client
from app.security import SignatureError, compute_signature, verify_slack_signature
from app.workflow import parse_request_text

SECRET = "test-signing-secret"
CHANNEL = "CAPPROVALS"
REQUESTER = "UREQUESTER"
APPROVER = "UAPPROVER"


class FakeSlack:
    """Stands in for slack_sdk.WebClient and records every call."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def chat_postMessage(self, **kwargs):
        self.calls.append(("chat_postMessage", kwargs))
        return {"ok": True, "channel": kwargs["channel"], "ts": "1700000000.000100"}

    def chat_update(self, **kwargs):
        self.calls.append(("chat_update", kwargs))
        return {"ok": True}

    def conversations_open(self, **kwargs):
        self.calls.append(("conversations_open", kwargs))
        return {"ok": True, "channel": {"id": "DREQUESTER"}}

    def named(self, name):
        return [kw for n, kw in self.calls if n == name]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("APPROVER_CHANNEL", CHANNEL)
    fake = FakeSlack()
    app.dependency_overrides[get_slack_client] = lambda: fake
    with TestClient(app) as c:
        c.slack = fake
        yield c
    app.dependency_overrides.clear()


def signed_post(c, path, body: str, ts: int | None = None, secret: str = SECRET):
    ts_str = str(int(time.time()) if ts is None else ts)
    return c.post(
        path,
        content=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": ts_str,
            "X-Slack-Signature": compute_signature(secret, ts_str, body.encode()),
        },
    )


def slash(c, text, user=REQUESTER):
    body = urlencode({"command": "/request", "text": text, "user_id": user})
    return signed_post(c, "/slack/commands", body)


_click_counter = 0


def click(c, request_id, action="approve", user=APPROVER):
    # A unique action_ts per click, like real Slack, so each click has its own signature.
    global _click_counter
    _click_counter += 1
    payload = {
        "type": "block_actions",
        "user": {"id": user},
        "actions": [
            {"action_id": action, "value": str(request_id), "action_ts": str(_click_counter)}
        ],
    }
    return signed_post(c, "/slack/interactions", urlencode({"payload": json.dumps(payload)}))


# --- health -------------------------------------------------------------------


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
    assert "X-Request-ID" in r.headers


# --- signature verification ---------------------------------------------------


def test_missing_signature_rejected(client):
    r = client.post("/slack/commands", content="text=laptop")
    assert r.status_code == 401


def test_wrong_secret_rejected(client):
    r = signed_post(client, "/slack/commands", "text=laptop", secret="not-the-secret")
    assert r.status_code == 401


def test_tampered_body_rejected(client):
    ts = str(int(time.time()))
    sig = compute_signature(SECRET, ts, b"text=laptop")
    r = client.post(
        "/slack/commands",
        content="text=yacht",
        headers={"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig},
    )
    assert r.status_code == 401


def test_stale_timestamp_rejected(client):
    r = signed_post(client, "/slack/commands", "text=laptop", ts=int(time.time()) - 600)
    assert r.status_code == 401


def test_replayed_request_rejected(client):
    ts = int(time.time())
    body = urlencode({"text": "laptop", "user_id": REQUESTER})
    assert signed_post(client, "/slack/commands", body, ts=ts).status_code == 200
    assert signed_post(client, "/slack/commands", body, ts=ts).status_code == 401


def test_verify_unit():
    body = b"a=1"
    sig = compute_signature(SECRET, "1000", body)
    verify_slack_signature(SECRET, "1000", sig, body, now=1000)  # no raise
    with pytest.raises(SignatureError, match="stale"):
        verify_slack_signature(SECRET, "1000", sig, body, now=1000 + 301)
    with pytest.raises(SignatureError, match="malformed"):
        verify_slack_signature(SECRET, "abc", sig, body, now=1000)


# --- slash command ------------------------------------------------------------


def test_parse_request_text():
    assert parse_request_text('laptop "need for new project"') == (
        "laptop",
        "need for new project",
    )
    assert parse_request_text("monitor") == ("monitor", "")
    assert parse_request_text('mouse "unbalanced') == ("mouse", '"unbalanced')
    with pytest.raises(ValueError):
        parse_request_text("   ")


def test_empty_command_returns_usage(client):
    r = slash(client, "")
    assert r.status_code == 200
    assert "Usage" in r.json()["text"]
    assert client.slack.calls == []


def test_command_creates_request_and_posts_buttons(client):
    r = slash(client, 'laptop "need for new project"')
    assert r.status_code == 200
    assert r.json()["response_type"] == "ephemeral"
    assert "#1" in r.json()["text"]

    req = db.get_request(1)
    assert req["status"] == "pending"
    assert req["item"] == "laptop"
    assert req["reason"] == "need for new project"
    assert req["message_ts"] == "1700000000.000100"

    (post,) = client.slack.named("chat_postMessage")
    assert post["channel"] == CHANNEL
    action_ids = [e["action_id"] for e in post["blocks"][1]["elements"]]
    assert action_ids == ["approve", "reject"]


def test_user_text_is_escaped(client):
    slash(client, 'laptop "<!channel> urgent"')
    (post,) = client.slack.named("chat_postMessage")
    assert "<!channel>" not in post["blocks"][0]["text"]["text"]


# --- approvals ----------------------------------------------------------------


def test_approve_updates_message_and_dms_requester(client):
    slash(client, "laptop")
    r = click(client, 1, "approve")
    assert r.status_code == 200

    req = db.get_request(1)
    assert req["status"] == "approved"
    assert req["decided_by"] == APPROVER

    (update,) = client.slack.named("chat_update")
    assert "actions" not in [b["type"] for b in update["blocks"]]  # buttons removed
    assert client.slack.named("conversations_open") == [{"users": REQUESTER}]
    dm = client.slack.named("chat_postMessage")[-1]
    assert dm["channel"] == "DREQUESTER"
    assert "approved" in dm["text"]


def test_reject(client):
    slash(client, "laptop")
    click(client, 1, "reject")
    assert db.get_request(1)["status"] == "rejected"


def test_double_click_is_idempotent(client):
    slash(client, "laptop")
    assert click(client, 1, "approve").status_code == 200
    assert click(client, 1, "approve").status_code == 200

    assert db.get_request(1)["status"] == "approved"
    assert len(client.slack.named("chat_update")) == 1
    assert len(client.slack.named("conversations_open")) == 1


def test_late_reject_cannot_override_approval(client):
    slash(client, "laptop")
    click(client, 1, "approve", user="UFIRST")
    click(client, 1, "reject", user="USECOND")

    req = db.get_request(1)
    assert req["status"] == "approved"
    assert req["decided_by"] == "UFIRST"


def test_unknown_request_is_ignored(client):
    assert click(client, 999, "approve").status_code == 200
    assert client.slack.calls == []
