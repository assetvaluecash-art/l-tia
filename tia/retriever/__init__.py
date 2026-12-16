"""The retriever (docs/plans/RETRIEVER-PLAN.md section 7): one question in plain words -> one answer in tia.answer/1 (section 10).

Several questions in one message, about code, a change or several changes, across repositories and services, each part answered in one
of eight shapes from TIA's own views and stored analysis reports. Phrase rules read the question; no language model is needed.

    POST /api/v1/ask   GET /api/v1/ask/schema   GET /api/v1/ask/intents   MCP ask_tia   tia ask "..."
"""
from __future__ import annotations

from .catalogue import INTENTS, public as intents_public
from .contract import SCHEMA, answer_status, json_schema, validate
from .engine import MAX_QUESTION, Retriever, read_cursor
from .sources import Sources

__all__ = ["INTENTS", "MAX_QUESTION", "Retriever", "SCHEMA", "Sources", "answer_status", "intents_public", "json_schema", "read_cursor",
           "validate"]
