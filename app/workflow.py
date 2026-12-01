"""Business logic: parse requests, build Slack messages, send notifications.

The Slack-calling functions here run as background tasks, after the HTTP
handler has already acknowledged Slack (Slack requires a response in < 3s).
"""

import logging
import shlex

from slack_sdk.errors import SlackApiError

from app import db

log = logging.getLogger(__name__)

# button action_id -> resulting status
ACTIONS = {"approve": "approved", "reject": "rejected"}

MAX_ITEM_LEN = 100
MAX_REASON_LEN = 500

USAGE = 'Usage: `/request <item> "<reason>"`  e.g. `/request laptop "need for new project"`'


def parse_request_text(text: str) -> tuple[str, str]:
    """`laptop "need for new project"` -> ("laptop", "need for new project")."""
    text = (text or "").strip()
    if not text:
        raise ValueError("empty request")
    try:
        parts = shlex.split(text)
    except ValueError:  # unbalanced quotes: fall back to plain whitespace split
        parts = text.split()
    item, reason = parts[0], " ".join(parts[1:])
    if len(item) > MAX_ITEM_LEN or len(reason) > MAX_REASON_LEN:
        raise ValueError("request too long")
    return item, reason


def _esc(text: str) -> str:
    """Escape user text for Slack mrkdwn so it can't inject @channel pings or links."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _summary(req: dict) -> str:
    reason = _esc(req["reason"]) if req["reason"] else "_no reason given_"
    return (
        f"*Request #{req['id']}* from <@{req['requester_id']}>\n"
        f"*Item:* {_esc(req['item'])}\n"
        f"*Reason:* {reason}"
    )


def pending_blocks(req: dict) -> list[dict]:
    rid = str(req["id"])
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": _summary(req)}},
        {
            "type": "actions",
            "block_id": f"decision_{rid}",
            "elements": [
                {
                    "type": "button",
                    "action_id": "approve",
                    "style": "primary",
                    "text": {"type": "plain_text", "text": "Approve"},
                    "value": rid,
                },
                {
                    "type": "button",
                    "action_id": "reject",
                    "style": "danger",
                    "text": {"type": "plain_text", "text": "Reject"},
                    "value": rid,
                },
            ],
        },
    ]


def decided_blocks(req: dict) -> list[dict]:
    icon = ":white_check_mark:" if req["status"] == "approved" else ":x:"
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": _summary(req)}},
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"{icon} *{req['status'].capitalize()}* by <@{req['decided_by']}>",
                }
            ],
        },
    ]


def post_request(client, req: dict, channel: str) -> None:
    """Post the Approve/Reject message to the approver channel."""
    try:
        resp = client.chat_postMessage(
            channel=channel,
            text=f"New request #{req['id']}: {req['item']}",  # notification fallback
            blocks=pending_blocks(req),
        )
        db.attach_message(req["id"], resp["channel"], resp["ts"])
        log.info("approval_posted", extra={"request_id": req["id"], "channel": channel})
    except SlackApiError as exc:
        log.error(
            "approval_post_failed",
            extra={"request_id": req["id"], "slack_error": exc.response.get("error")},
        )


def notify_decision(client, req: dict) -> None:
    """Replace the buttons with the outcome and DM the requester."""
    rid = req["id"]
    if req.get("channel_id") and req.get("message_ts"):
        try:
            client.chat_update(
                channel=req["channel_id"],
                ts=req["message_ts"],
                text=f"Request #{rid} {req['status']}",
                blocks=decided_blocks(req),
            )
        except SlackApiError as exc:
            log.error(
                "approval_update_failed",
                extra={"request_id": rid, "slack_error": exc.response.get("error")},
            )

    try:
        dm = client.conversations_open(users=req["requester_id"])
        icon = ":white_check_mark:" if req["status"] == "approved" else ":x:"
        client.chat_postMessage(
            channel=dm["channel"]["id"],
            text=(
                f"{icon} Your request #{rid} for *{_esc(req['item'])}* was "
                f"*{req['status']}* by <@{req['decided_by']}>."
            ),
        )
        log.info("requester_notified", extra={"request_id": rid, "status": req["status"]})
    except SlackApiError as exc:
        log.error(
            "requester_notify_failed",
            extra={"request_id": rid, "slack_error": exc.response.get("error")},
        )
