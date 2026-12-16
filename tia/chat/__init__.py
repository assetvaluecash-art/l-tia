"""Ask TIA: a question in plain words, answered from the code graph the caller may read (docs/plans/CHAT-PLAN.md).

Phrase rules, a name index and TIA's own views answer every question. When the operator configures a gateway, Ask TIA uses it by default
to help read questions and word summaries; any gateway failure or `chat.llm: false` falls back to rules-only. Every answer still says how
the question was read, which components it could also have meant and what TIA could not see.
"""
from __future__ import annotations

from .client import Client, TiaError
from .engine import MAX_QUESTION, ChatRetriever
from .index import IndexCache
from .intent import INTENTS
from .settings import Settings

__all__ = ["ChatRetriever", "Client", "IndexCache", "INTENTS", "MAX_QUESTION", "Settings", "TiaError"]
