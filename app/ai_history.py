"""SQLite storage and presentation helpers for authorized AI conversations."""

import os
import re
from datetime import datetime, timezone

from flask import current_app

from app import db
from app.models import AIConversation, AIMessage
from app.reporting_dates import business_datetime


NEW_TITLE = "Новый чат"
MAX_TITLE = 100
MAX_PAGE = 50
MAX_TURNS = 4

_SECRET_TEXT = re.compile(
    r"(?i)(?:\b(?:api[\s_-]*key|access[\s_-]*token|secret[\s_-]*key|password|пароль)\s*[:=]\s*\S+"
    r"|\b(?:password|пароль)\s+[\w]+[-_!@#][^\s]+"
    r"|\bbearer\s+[a-z0-9_.-]{8,}|\bAIza[a-z0-9_-]{30,}|\b(?:tvly|sk|ghp)[_-][a-z0-9_-]{12,}"
    r"|-----begin [a-z ]*private key-----|://[^/\s:@]+:[^/\s@]+@)"
)


def contains_credentials(value):
    secrets = (current_app.secret_key, os.environ.get("GEMINI_API_KEY", ""), os.environ.get("TAVILY_API_KEY", ""))
    return bool(_SECRET_TEXT.search(value) or any(
        isinstance(secret, str) and secret.strip() and secret.strip() in value
        for secret in secrets
    ))


def valid_chat_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def begin_write():
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))


def scoped_chats(scope):
    user_id, role, branch_id, _ = scope
    return AIConversation.query.filter_by(user_id=user_id, role=role, branch_id=branch_id)


def conversation_summary(chat):
    return {
        "id": chat.id, "title": chat.title,
        "created_at": business_datetime(chat.created_at).isoformat(timespec="seconds"),
        "updated_at": business_datetime(chat.updated_at).isoformat(timespec="seconds"),
    }


def transcript(chat_id, before=None):
    query = AIMessage.query.filter_by(conversation_id=chat_id)
    if before is not None:
        query = query.filter(AIMessage.id < before)
    rows = query.order_by(AIMessage.id.desc()).limit(MAX_PAGE + 1).all()
    return {
        "messages": [{
            "id": row.id, "role": row.role, "content": row.content,
            "created_at": business_datetime(row.created_at).isoformat(timespec="seconds"),
            **({key: row.details[key] for key in ("basis", "sources")} if row.details else {}),
        } for row in reversed(rows[:MAX_PAGE])],
        "before": rows[MAX_PAGE - 1].id if len(rows) > MAX_PAGE else None,
    }


def history_for_prompt(chat_id):
    recent = AIMessage.query.filter_by(conversation_id=chat_id).order_by(AIMessage.id.desc()).limit(MAX_TURNS * 2).all()
    rows = list(reversed(recent))
    return [{
        **answer.details["routing"],
        "id": answer.id, "question": question.content[:800], "answer": answer.content[:1000],
        "sections": set(answer.details["routing"]["sections"]),
    } for question, answer in zip(rows[::2], rows[1::2])]


def replay_result(chat_id, request_id, question):
    saved = {row.role: row for row in AIMessage.query.filter_by(
        conversation_id=chat_id, request_id=request_id,
    ).all()}
    if not saved:
        return None
    if saved["user"].content != question:
        raise MessageConflict
    assistant = saved["assistant"]
    return {
        "answer": assistant.content,
        **{key: assistant.details[key] for key in ("basis", "sources", "web_status")},
    }


class MessageConflict(Exception):
    """The operation ID or conversation state conflicts with a submitted turn."""
