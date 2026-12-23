"""The retriever (docs/plans/RETRIEVER-PLAN.md section 7): a question in plain words -> tia.answer/1.

    Retriever(sources, chat).ask("does PR 12 change GET /orders/{id}, and which tests should I run for PR 12?")

Analyse (clauses -> parts, phrase rules) -> resolve (names, changes, services, repositories; ask back when unclear) -> plan and execute
(the graph views, Ask TIA's own retriever for the intents it answers, stored analysis reports for changes) -> compose (one part per
question, each in its shape, section 10). Rows, numbers and names come only from those sources; summaries come from templates.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Optional

from ..chat import planner as chat_planner
from ..chat.engine import ChatRetriever
from ..chat.resolve import resolve as resolve_names
from . import changes as chg
from . import graphops as go
from .analyse import MAX_PARTS, analyse, names_in
from .catalogue import CHAT_INTENT, INTENTS, SEVERAL_CHANGES
from .contract import SCHEMA, answer_status

log = logging.getLogger("tia.retriever")


def _graph_store_error(e: Exception) -> bool:
    """A failure of the graph store itself (the neo4j driver's errors, or TIA's Neo4jUnavailable), not of TIA's own code."""
    mod = type(e).__module__ or ""
    return mod == "neo4j" or mod.startswith("neo4j.") or type(e).__name__ == "Neo4jUnavailable"

MAX_QUESTION = 1000
PAGE = {"concise": 50, "full": 200}
_REF = re.compile(r"\b(?:it|its|them|those|these|they|their|that one|this one)\b", re.I)
_SOURCE_OF = {"consumers": "GET /api/v1/graph/query?question=consumers", "dependencies": "GET /api/v1/graph/query?question=dependencies",
              "tests": "GET /api/v1/graph/query?question=tests", "covers": "GET /api/v1/graph/query?question=covers",
              "flow": "GET /api/v1/graph/flows", "coverage": "GET /api/v1/coverage", "hotspots": "GET /api/v1/graph/shared-components",
              "landscape": "GET /api/v1/repositories", "profile": "GET /api/v1/graph", "contains": "GET /api/v1/graph", "file": "GET /api/v1/graph"}
_NOUN = {"node": "component", "endpoint": "endpoint", "test": "test", "change": "pull request", "link": "link", "dependency": "dependency",
         "conflict": "conflict", "repository": "repository", "business": "business item"}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else (f"{n} {word[:-1]}ies" if word.endswith("y") and word[-2:-1] not in "aeiou" else f"{n} {word}s")


def _cursor(question: str, part: int, offset: int) -> str:
    raw = json.dumps({"h": hashlib.sha256(question.encode()).hexdigest()[:12], "p": part, "o": offset}).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def read_cursor(question: str, cursor: str) -> tuple:
    """-> (part number, offset). Raises ValueError when the cursor is not one of this question's."""
    try:
        d = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode())
        if d.get("h") != hashlib.sha256(question.encode()).hexdigest()[:12]:
            raise ValueError("the cursor belongs to another question: send it with the question it came with")
        return int(d["p"]), int(d["o"])
    except (KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ValueError("the cursor is not valid") from e


def _strs(xs) -> list:
    out = []
    for x in xs or []:
        s = x if isinstance(x, str) else (x.get("reason") or x.get("note") or x.get("text")) if isinstance(x, dict) else None
        if s and s not in out:
            out.append(str(s))
    return out


def _evidence(rows: list) -> dict:
    out = {"exact": 0, "probable": 0, "heuristic": 0}
    for r in rows:
        c = r.get("confidence") or go.confidence(r.get("evidence_status"))
        if c in out:
            out[c] += 1
    return out


def _node_fields(r: dict) -> dict:
    for k in ("node", "type", "name", "repo", "service", "file", "line"):
        r.setdefault(k, None)
    return r


class Retriever:
    def __init__(self, sources, chat: Optional[ChatRetriever] = None, wait_s: float = 0.0, sleep=time.sleep, budget_s: float = 30.0,
                 assistant=None):
        """wait_s: how long a question about a change that is being analysed waits for the analysis before answering
        analysis_pending (TIA_ASK_WAIT_MS; plan 7.3)."""
        self.src = sources
        self.budget_s = budget_s
        self.assistant = assistant             # the organisation's language model, when allowed (tia.retriever.llm; plan 7.7)
        self.go = sources.ops                  # graph rows: the graph store or the in-memory graph (tia.retriever.ops)
        self.chg = sources.changeops           # change rows: pull-request overlays or the reports
        self.chat = chat or ChatRetriever(sources.chat)
        self.wait_s = wait_s
        self._sleep = sleep

    # ---- the whole flow --------------------------------------------------------------------------------------------------------
    def ask(self, question: str, *, repository: Optional[str] = None, intent: Optional[str] = None, detail: str = "concise",
            cursor: Optional[str] = None, choice: Optional[str] = None, previous: Optional[dict] = None,
            conversation_id: Optional[str] = None, turn_id: Optional[str] = None, shape: Optional[str] = None) -> dict:
        t0 = time.monotonic()
        q = " ".join(str(question or "").split())
        if not q:
            raise ValueError("the question is empty")
        if len(q) > MAX_QUESTION:
            raise ValueError(f"the question is longer than {MAX_QUESTION} characters")
        if detail not in PAGE:
            raise ValueError("detail must be concise or full")
        page_part, offset = read_cursor(q, cursor) if cursor else (None, 0)
        self.page = PAGE[detail]
        self.question = q
        self.freshness_changes: dict = {}
        g = self.src.graph()
        known_services = self.go.services(g) if g is not None else []
        known_repos = [r["name"] for r in self.src.repositories()]
        self.known_repos = known_repos
        self.repository = repository
        self.choice = choice
        read = analyse(q, known_services, known_repos, given_intent=intent)
        if shape:                                                   # a follow-up asked "how many" of the previous question
            for p in read["parts"]:
                if shape == INTENTS.get(p["intent"], {}).get("shape") or shape in INTENTS.get(p["intent"], {}).get("also", ()):
                    p["shape"] = shape
        if self.assistant is not None and getattr(self.assistant, "propose_on", False) and not intent:
            from .analyse import shape_of
            from .llm import apply_proposals
            apply_proposals(read, self.assistant, shape_of)
        early = self._parallel(read["parts"], t0)
        parts, prev_rows, prev_chat = [], None, previous
        for i, p in enumerate(read["parts"]):
            refers = bool(_REF.search(p["text"])) and len(parts) > 0
            got = early[i] if i in early else self._run(p, prev_rows if refers else None, prev_chat)
            for x in got:
                if len(parts) < MAX_PARTS:
                    parts.append(x)
            last = got[-1] if got else None
            if last and isinstance(last.get("result"), dict) and last["result"].get("rows"):
                prev_rows = last["result"]["rows"]
            if last and last.get("_chat_prev"):
                prev_chat = last["_chat_prev"]
        for i, p in enumerate(parts, 1):
            p["part"] = i
            p.pop("_chat_prev", None)
            self._page(p, i, offset if page_part == i else 0)
        if page_part is not None:
            parts = [p for p in parts if p["part"] == page_part] or parts[:1]
            for p in parts:
                p["page_of_part"], p["part"] = p["part"], 1
        statuses = [p["status"] for p in parts]
        ask_back = next(({"part": p["part"], "question": p["summary"], "options": p.pop("_options")} for p in parts if p.get("_options")), None)
        for p in parts:
            p.pop("_options", None)
            p.pop("_all_rows", None)
        summary = parts[0]["summary"] if len(parts) == 1 else " ".join(f"({p['part']}) {p['summary']}" for p in parts)
        if read["unread"]:
            summary += f" Not answered (a message holds at most {MAX_PARTS} questions): " + "; ".join(read["unread"]) + "."
        out = {"schema": SCHEMA, "question": q, "status": answer_status(statuses), "summary": summary, "parts": parts, "ask_back": ask_back,
               "follow_ups": self._follow_ups(parts), "freshness": self._freshness(), "conversation_id": conversation_id, "turn_id": turn_id,
               "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "took_ms": int((time.monotonic() - t0) * 1000)}
        if self.assistant is not None:
            new = self.assistant.rephrase(out)
            if new:
                out.update(summary=new, summary_rules=summary)
            out["assisted"] = {"model": True, "used": sorted(set(self.assistant.used)), "summary_rephrased": bool(new),
                               "calls": [{k: c.get(k) for k in ("purpose", "outcome", "chars_sent")} for c in self.assistant.calls]}
        return out

    # ---- parts ----------------------------------------------------------------------------------------------------------------
    def _parallel(self, parts: list, t0: float) -> dict:
        """Parts that depend on no other part (no reference to earlier rows, not a conversational follow-up) run side by side, within
        the message's budget (TIA_ASK_BUDGET_MS, plan 7.5); a part still running when the budget is spent is answered as an error that
        says so, never as a silent partial list. -> {index: [part answers]}."""
        free = [i for i, p in enumerate(parts) if not (i > 0 and _REF.search(p["text"])) and p["intent"] not in CHAT_INTENT]
        if len(free) < 2:
            return {}
        import contextvars
        from concurrent.futures import ThreadPoolExecutor, wait
        pool = ThreadPoolExecutor(max_workers=min(4, len(free)))
        futs = {i: pool.submit(contextvars.copy_context().run, self._run, parts[i], None, None) for i in free}
        left = max(0.5, self.budget_s - (time.monotonic() - t0))
        wait(list(futs.values()), timeout=left)
        pool.shutdown(wait=False, cancel_futures=True)
        out = {}
        for i, f in futs.items():
            if f.done() and not f.cancelled():
                out[i] = f.result()
            else:
                out[i] = [self._base(parts[i], status="error", summary=f"This part was not answered within the message's time budget "
                                                                      f"({int(self.budget_s * 1000)} ms).",
                                     limits=["time budget spent (TIA_ASK_BUDGET_MS): ask this part on its own"])]
        return out

    def _base(self, p: dict, **kw) -> dict:
        out = {"part": 0, "clause": p["clause"], "text": p["text"], "intent": p["intent"], "intent_how": p["intent_how"],
               "matched": p["matched"], "shape": p["shape"], "targets": [], "filters": p["filters"], "status": "ok", "summary": "",
               "result": None, "limits": [], "sources": [], "next_cursor": None}
        out.update(kw)
        return out

    def _run(self, p: dict, prev_rows: Optional[list], prev_chat: Optional[dict]) -> list:
        intent = p["intent"]
        try:
            if intent == "refused":
                return [self._refused(p)]
            if prev_rows and intent in ("untested", "coverage", "owners", "tests") and not p["changes"] and not p["endpoints"] \
                    and self._names_nothing(p):
                return [self._rows_of_part(p, prev_rows)]
            if intent in SEVERAL_CHANGES:
                return [self._several(p)]
            if p["changes"] and (INTENTS[intent]["group"] == "change" or intent == "owners"):
                return [self._change(p)]
            if intent in ("open_changes", "changes_affecting"):
                return [self._open(p)]
            handler = getattr(self, "_i_" + intent, None)
            if handler is not None:
                return [handler(p)]
            if intent in CHAT_INTENT:
                return self._chat(p, prev_chat)
            return [self._base(p, status="error", summary=f"TIA has no way to answer {intent} questions yet.")]
        except Exception as e:                                       # noqa: BLE001 - one part fails alone (plan 7.4)
            if _graph_store_error(e) and self.src.to_memory(f"{type(e).__name__}: {str(e)[:200]}"):
                log.warning("graph store failed during an answer (intent=%s, %s): answering from the in-memory graph", intent,
                            type(e).__name__)
                try:
                    from ..graphdb import POOL
                    POOL.failed(e)                                   # the next requests start in memory until Neo4j answers again
                except Exception:                                    # noqa: BLE001
                    pass
                self.go, self.chg = self.src.ops, self.src.changeops
                return self._run(p, prev_rows, prev_chat)            # once: the store is memory now, so this cannot loop
            log.warning("retriever part failed: intent=%s error=%s: %s", intent, type(e).__name__, str(e)[:200],
                        exc_info=True)                               # the operator sees it; the question text is not logged
            return [self._base(p, status="error", summary="This part could not be answered because of an error inside TIA.",
                               limits=[f"error: {type(e).__name__}: {str(e)[:200]}"])]

    def _names_nothing(self, p: dict) -> bool:
        return not p["services"] and not p["repos"] and not self._resolve(p["text"]).resolved

    # ---- shaping list rows into the part's shape (10.4) -------------------------------------------------------------------------
    def _filtered(self, p: dict, rows: list, own_services: set) -> tuple:
        notes = []
        for f in p["filters"]:
            if f["kind"] == "type":
                before = len(rows)
                rows = [r for r in rows if r.get("type") == f["value"]]
                notes.append(f"Only {f['value']} rows are shown (\"{f['said']}\"): {len(rows)} of {before}.")
            elif f["kind"] == "evidence":
                rows = [r for r in rows if (r.get("confidence") or self.go.confidence(r.get("evidence_status"))) == "exact"]
                notes.append("Only rows with confirmed evidence are shown.")
            elif f["kind"] == "depth":
                rows = [r for r in rows if (r.get("depth") or 1) <= f["value"]]
                notes.append("Only direct relationships are shown.")
            elif f["kind"] == "entry_point":
                before = len(rows)
                rows = [r for r in rows if r.get("entry_point") is True or (r.get("entry_point") is None and r.get("type") in ("endpoint", "listener"))]
                notes.append(f"Only entry points are shown (\"{f['said']}\"): {len(rows)} of {before}.")
        chat_filters = [f for f in p["filters"] if f["kind"] in ("untested", "other_service", "severity")]
        if chat_filters:
            rows, more = chat_planner.apply(rows, chat_filters, own_services)
            notes += more
        top = next((f["value"] for f in p["filters"] if f["kind"] == "top"), None)
        if top:
            rows = rows[:top]
        return rows, notes

    def _listed(self, p: dict, rows: list, row_kind: str, columns: list, phrase: str, *, second: Optional[set] = None,
                own_services: set = frozenset(), unit: Optional[str] = None, at_least: bool = False, hidden: int = 0) -> dict:
        """Rows of a list intent -> the part's result in its shape (list, count or yes_no), status and summary."""
        rows, notes = self._filtered(p, rows, set(own_services))
        if row_kind == "node" and rows and all(r.get("type") == "endpoint" and "method" in r for r in rows):
            row_kind = "endpoint"
        if row_kind in ("node", "endpoint", "test"):
            rows = [_node_fields(r) for r in rows]
        noun = unit or _NOUN.get(row_kind, "row")
        out = {"notes": notes}
        if p["shape"] == "count":
            by: dict = {}
            for r in rows:
                k = r.get("service") or r.get("repo") or r.get("other") or "-"
                by[k] = by.get(k, 0) + 1
            out["result"] = {"value": len(rows), "unit": noun + "s", "by": [{"key": k, "value": v} for k, v in sorted(by.items())],
                             "at_least": at_least, "evidence": _evidence(rows), "row_kind": row_kind, "sample": rows[:10]}
            out["status"] = "ok" if rows else "empty"
            out["summary"] = f"{'At least ' if at_least else ''}{_plural(len(rows), noun)}: {phrase}."
        elif p["shape"] == "yes_no":
            if second:
                hit = [r for r in rows if r.get("node") in second or r.get("change") in second]
            else:
                hit = rows
            answer = "yes" if hit else "no"
            out["result"] = {"answer": answer, "row_kind": row_kind, "because": hit[:10]}
            out["status"] = "ok"
            out["summary"] = (f"Yes: {phrase} ({_plural(len(hit), noun)})." if hit else
                              f"No: TIA found nothing for \"{p['text'].rstrip('?')}\" in what it analysed.")
            if answer == "no":
                out["limits_extra"] = ["\"No\" means none found in the repositories TIA analysed and could read."]
        else:
            out["result"] = {"row_kind": row_kind, "columns": columns, "rows": rows, "total": len(rows), "hidden": hidden,
                             "truncated": False, "at_least": at_least, "evidence": _evidence(rows)}
            out["status"] = "ok" if rows else "empty"
            out["summary"] = f"{'At least ' if at_least else ''}{_plural(len(rows), noun)}: {phrase}." if rows else \
                f"TIA found no {noun}s: {phrase}."
        return out

    def _apply(self, part: dict, shaped: dict) -> dict:
        part["result"] = shaped["result"]
        part["status"] = shaped["status"] if part["status"] in ("ok",) else part["status"]
        part["summary"] = shaped["summary"]
        part["limits"] = part["limits"] + shaped.get("limits_extra", [])
        if shaped.get("notes"):
            part["notes"] = shaped["notes"]
        return part

    def _page(self, part: dict, number: int, offset: int) -> None:
        res = part.get("result")
        if part["shape"] != "list" or not isinstance(res, dict) or not isinstance(res.get("rows"), list):
            return
        rows = res["rows"]
        page = rows[offset:offset + self.page]
        res["rows"] = page
        res["truncated"] = offset + len(page) < len(rows)
        part["next_cursor"] = _cursor(self.question, number, offset + len(page)) if res["truncated"] else None
        if offset:
            part["offset"] = offset

    # ---- resolution helpers ---------------------------------------------------------------------------------------------------
    def _index(self, repository: Optional[str] = None):
        return self.chat.cache.get(self.src.chat, repository or self.repository)

    def _resolve(self, text: str, prefer_type: Optional[str] = None, only_tests: bool = False, skip: tuple = ()):
        return resolve_names(text, self._index(), self.chat.settings, prefer_type=prefer_type, only_tests=only_tests, skip=skip)

    def _component(self, p: dict, prefer_type: Optional[str] = None, only_tests: bool = False, text: Optional[str] = None) -> dict:
        """One component named in the part -> {"status": ok | ambiguous | needs_choice | not_found, "node", "target", "options"}."""
        if self.choice and not re.fullmatch(r".+#\d+", self.choice) and not self.choice.startswith("analyse:"):
            g = self.src.graph()
            if g is not None and self.choice in g.nodes:
                return {"status": "ok", "node": self.choice, "target": self._target("component", self.choice, self.choice), "options": []}
        g = self.src.graph()
        if g is not None:
            for ep in p["endpoints"]:
                found = self.go.find(g, ep, ("endpoint",)) or self.go.endpoints_named(g, _norm_ep, ep)
                if len(found) == 1:
                    return {"status": "ok", "node": found[0], "target": self._target("component", ep, found[0]), "options": []}
        skip = tuple(c["said"] for c in p["changes"]) + tuple(s for _, s in p["services"] + p["repos"])
        res = self._resolve(text or p["text"], prefer_type=prefer_type, only_tests=only_tests, skip=skip)
        if res.status in ("not_found", "none_named") or not res.resolved:
            return {"status": "not_found", "node": None, "target": None, "options": [], "words": res.words}
        if res.status == "needs_choice" or (len(res.resolved) > 1 and not res.listed and res.status != "ok"):
            opts = [{"label": f"{c.entry.label} ({c.entry.repo})", "value": c.entry.id} for c in (res.resolved + res.alternatives)[:10]]
            return {"status": "needs_choice", "node": None, "target": None, "options": opts}
        c = res.resolved[0]
        return {"status": "ok", "node": c.entry.id, "options": [],
                "target": {"kind": "component", "said": " ".join(res.words) or c.entry.label,
                           "resolved": {"node": c.entry.id, "type": c.entry.type, "name": c.entry.label},
                           "alternatives": [{"node": a.entry.id, "name": a.entry.label} for a in res.alternatives[:5]]}}

    def _target(self, kind: str, said: str, node: str) -> dict:
        g = self.src.graph()
        n = (g.nodes.get(node) if g is not None else None) or {}
        return {"kind": kind, "said": said, "resolved": {"node": node, "type": n.get("type"), "name": self.go.label(g, node) if g is not None else node},
                "alternatives": []}

    def _no_target(self, p: dict, got: dict, what: str) -> dict:
        if got["status"] == "needs_choice":
            return self._base(p, status="needs_choice", summary=f"Several components match: which {what} do you mean?", _options=got["options"])
        return self._base(p, status="not_found", summary=f"TIA found no {what} by that name in the code you can read.",
                          limits=[f"Words read as the name: {' '.join(got.get('words') or []) or p['text']}"])

    # ---- Ask TIA's intents --------------------------------------------------------------------------------------------------------
    def _chat(self, p: dict, prev_chat: Optional[dict]) -> list:
        intent = p["intent"]
        ci = CHAT_INTENT[intent]
        repo = self.repository                       # "in <repository>" inside the question is read by Ask TIA itself
        text = p["text"]
        if intent == "cross_repo_impact":           # "what in customer-portal breaks if X changes": the scope is not the subject
            repo = None
            for _, said in p["repos"] + p["services"]:
                text = re.sub(r"\b(?:in|of|from|inside|within)\s+" + re.escape(said), " ", text, flags=re.I)
                text = re.sub(re.escape(said), " ", text, flags=re.I)
        comp = self.choice if self.choice and not re.fullmatch(r".+#\d+", self.choice) and not self.choice.startswith("analyse:") else None
        refer = prev_chat if _REF.search(text) else None
        out = self.chat.ask(text, intent=ci, repository=repo, component=comp, previous=refer)
        resolved = out.get("resolved") or []
        if len(resolved) > 1 and intent not in ("landscape", "profile", "contains", "file", "hotspots", "coverage", "untested"):
            parts = []
            for r in resolved[:3]:
                one = self.chat.ask(text, intent=ci, repository=repo, component=r.get("node"))
                parts.append(self._chat_part(p, one, intent, "ambiguous" if out["status"] == "ambiguous" else None))
            return parts
        return [self._chat_part(p, out, intent, None)]

    def _chat_part(self, p: dict, out: dict, intent: str, force: Optional[str]) -> dict:
        part = self._base(p, limits=_strs(out.get("limits")), sources=[{"route": _SOURCE_OF.get(CHAT_INTENT[intent], "POST /api/v1/chat"),
                                                                          "graph_version": out.get("graph_version")}])
        part["intent_how"] = p["intent_how"] if p["intent_how"] != "default" else ((out.get("intent") or {}).get("how") or "default")
        if part["intent_how"] not in ("rule", "model", "given", "default", "follow_up"):
            part["intent_how"] = "rule"
        part["targets"] = [{"kind": "component", "said": r.get("match") or r.get("name"), "resolved": {k: r.get(k) for k in ("node", "type", "name")},
                            "alternatives": []} for r in out.get("resolved") or []]
        alts = out.get("alternatives") or []
        part["_chat_prev"] = {"context": out.get("context"), "rows": out.get("rows") or []}
        st = out.get("status")
        if st == "needs_choice":
            part.update(status="needs_choice", summary=out.get("summary") or "Several components match: which one do you mean?",
                        _options=[{"label": f"{a.get('name')} ({a.get('repo')})", "value": a.get("node")} for a in alts[:10]])
            return part
        if st in ("not_found", "no_component"):
            part.update(status="not_found", summary=out.get("summary") or "TIA found nothing by that name in the code you can read.")
            return part
        rows = [dict(r) for r in (out.get("rows") or out.get("answers") or [])]
        for r in rows:
            r.pop("parts", None)
            r.pop("score", None)
            r.setdefault("evidence_status", r.get("status") if r.get("status") in self.go.EVIDENCE_RANK else None)
        name = ", ".join(t["resolved"]["name"] or "" for t in part["targets"]) or "the landscape"
        if intent == "flow":
            return self._flow(part, rows, name)
        if intent == "untested":
            rows = [r for r in rows if not (r.get("covered") or 0) and not (r.get("partial") or 0)]
            for r in rows:
                r["tested"] = False
        if intent == "api_consumers":
            rows = [r for r in rows if r.get("type") not in ("endpoint",)]
        if intent == "cross_repo_impact" and (p["repos"] or p["services"]):
            keep = {n for n, _ in p["repos"] + p["services"]}
            rows = [r for r in rows if r.get("repo") in keep or r.get("service") in keep]
        kind = INTENTS[intent]["row_kind"]
        if kind == "repository" and not all(r.get("type") in ("repository", None) and r.get("name") for r in rows):
            kind = "node"
        if intent == "tests":
            rows = [r for r in rows if r.get("type") in ("test", None) or str(r.get("type", "")).startswith("test")]
            kind = "test"
        phrase = {"consumers": f"what depends on {name}", "dependencies": f"what {name} depends on", "tests": f"tests that exercise {name}",
                  "covers": f"what {name} exercises", "hotspots": "the components most entry points share",
                  "coverage": "entry points and their technical coverage", "untested": "entry points with no test",
                  "landscape": "what TIA has registered", "profile": f"what {name} holds", "contains": f"where {name} is",
                  "file": f"what the file holds", "api_consumers": f"callers of {name}",
                  "cross_repo_impact": f"what in {', '.join(n for n, _ in p['repos'] + p['services'])} depends on {name}"}.get(intent, intent)
        own = {(t["resolved"] or {}).get("service") for t in part["targets"]} | {r.get("service") for r in out.get("resolved") or []}
        shaped = self._listed(p, rows, kind, ["name", "type", "service", "repo", "file", "line", "depth", "evidence_status"], phrase,
                              own_services={s for s in own if s})
        self._apply(part, shaped)
        if out.get("notes"):
            part.setdefault("notes", [])
            part["notes"] += [n for n in out["notes"] if n not in part["notes"]]
        if force:
            part["status"] = force
        return part

    def _flow(self, part: dict, rows: list, name: str) -> dict:
        g = self.src.graph()
        paths = []
        for r in rows[:3]:
            if g is not None and r.get("node") in g.nodes:
                paths += self.go.flow_paths(g, r["node"])
        part["result"] = {"found": bool(paths), "paths": paths, "direction": "execution",
                          "text": [line for r in rows[:3] for line in (r.get("text_all") or r.get("text") or [])]}
        part["status"] = "ok" if paths else "empty"
        part["summary"] = (f"{name} runs {_plural(len(paths), 'call chain')}." if paths else f"TIA has no analysed flow for {name}.")
        return part

    def _rows_of_part(self, p: dict, prev_rows: list) -> dict:
        ref = _REF.search(p["text"])
        part = self._base(p, targets=[{"kind": "rows_of_part", "said": ref.group(0) if ref else "",
                                       "resolved": {"rows": len(prev_rows)}, "alternatives": []}],
                          sources=[{"route": "rows of the previous part"}])
        rows = [dict(r) for r in prev_rows]
        intent = p["intent"]
        if intent in ("untested", "coverage"):
            judged = [r for r in rows if "tested" in r or isinstance(r.get("tests"), list)]
            if not judged:
                part.update(status="ok", result={"answer": "cannot_tell", "row_kind": "node", "because": []} if p["shape"] == "yes_no" else
                            {"row_kind": "node", "columns": ["name"], "rows": [], "total": 0, "hidden": 0, "truncated": False,
                             "at_least": False, "evidence": _evidence([])},
                            summary="The previous rows do not say which tests they have, so TIA cannot tell which are untested.")
                if p["shape"] == "count":
                    part["result"] = {"value": 0, "unit": "components", "by": [], "at_least": True, "evidence": _evidence([]),
                                      "row_kind": "node", "sample": []}
                part["limits"].append("Test links are not known for these rows.")
                return part
            rows = [r for r in judged if not (r.get("tested") if "tested" in r else r.get("tests"))]
            p2 = {**p, "filters": [f for f in p["filters"] if f["kind"] != "untested"]}
            return self._apply(part, self._listed(p2, rows, "node", ["name", "type", "service", "file", "line"],
                                                  f"of the {_plural(len(prev_rows), 'row')} above, the ones with no test"))
        if intent == "owners":
            owners = self.src.owners()
            for r in rows:
                r["owner"] = owners.get(r.get("service"))
            return self._apply(part, self._listed(p, rows, "node", ["name", "service", "owner"], "owners of the rows above"))
        tests, seen = [], set()
        for r in rows:
            for t in r.get("tests") or []:
                name = t if isinstance(t, str) else t.get("name")
                if name and name not in seen:
                    seen.add(name)
                    tests.append({"node": f"{r.get('repo')}:test:{name}", "type": "test", "name": name, "repo": r.get("repo"),
                                  "service": r.get("service"), "file": None, "line": None, "covers": r.get("name"),
                                  "evidence_status": r.get("evidence_status"), "confidence": r.get("confidence")})
        return self._apply(part, self._listed(p, tests, "test", ["name", "covers", "repo"], "tests of the rows above"))

    def _refused(self, p: dict) -> dict:
        low = p["text"].lower()
        if re.match(r"^(?:please )?(?:delete|remove|drop|merge|approve|close|reopen|rename|create|deploy|push|revert)\b", low):
            why = "TIA answers questions about code and changes; it does not change anything."
        else:
            why = ("TIA answers about a change only when the question names it exactly (a pull request number such as PR 12, or a commit "
                   "id): \"" + (p["matched"] or "that phrase") + "\" names no change.")
        return self._base(p, intent="change_impact" if "change" in low or "pr" in low.split() else p["intent"], status="refused", summary=why)

    # ---- one change ---------------------------------------------------------------------------------------------------------------
    def _repo_hint(self, p: dict) -> Optional[str]:
        if self.choice and re.fullmatch(r".+#\d+", self.choice):
            return self.choice.removeprefix("analyse:").rsplit("#", 1)[0]
        if p["repos"]:
            return p["repos"][0][0]
        if p["services"]:
            svc = p["services"][0][0]
            if svc in self.known_repos:
                return svc
        return self.repository

    def _resolve_change(self, p: dict, mention: dict, hint: Optional[str]) -> dict:
        r = self.chg.resolve(self.src, mention, hint)
        waited = 0.0
        while (r["status"] == "ok" and r["change"]["analysis_status"] in ("queued", "running") and r["report"] is None
               and waited < self.wait_s):
            self._sleep(1.0)
            waited += 1.0
            self.src._memo.clear()
            r = self.chg.resolve(self.src, mention, hint)
        if r["status"] == "ok":
            c = r["change"]
            self.freshness_changes[c["change"]] = {"change": c["change"], "head_commit": c.get("head_commit"),
                                                   "analysed_at": c.get("analysed_at"), "analysis_status": c.get("analysis_status")}
        return r

    def _offer_analysis(self, part: dict, repo: Optional[str], number) -> dict:
        """Decision D6: a pull request TIA does not track is offered for analysis to a caller who may start one, never analysed on its own;
        choosing the offer queues the analysis and the part says it is pending."""
        if not repo or number is None or self.src.analyse_now is None or not self.src.pr_capable(repo):
            part["summary"] += (" A user with the analyze permission can start an analysis." if repo is None or self.src.pr_capable(repo)
                                else f" {repo} is read from a local path, which has no pull requests.")
            return part
        value = f"analyse:{repo}#{int(number)}"
        if self.choice == value:
            try:
                job = self.src.analyse_now(repo, int(number))
            except LookupError as e:                                     # not a pull request: nothing queued, nothing recorded
                part.update(status="not_found", summary=str(e)[:300])
                return part
            except Exception as e:                                       # noqa: BLE001 - the offer fails alone
                part.update(status="error", summary=f"The analysis of {repo}#{number} could not be started: {str(e)[:200]}")
                return part
            part.update(status="analysis_pending", retry_after_s=30, summary=f"The analysis of {repo}#{number} is queued (job {job.get('job_id')}): "
                                                                            "ask again in about 30 seconds.")
            part["sources"] = [{"route": "POST /api/v1/ask (analyse now)", "job_id": job.get("job_id")}]
            return part
        part["summary"] += f" You can have TIA analyse {repo}#{number} now."
        part["_options"] = [{"label": f"Analyse {repo} PR {number} now", "value": value}]
        return part

    def _change_target(self, mention: dict, info: dict) -> dict:
        keep = ("change", "repo", "number", "title", "state", "head_commit", "analysis_id", "analysis_status", "analysed_head", "stale_head",
                "expected_ready_s")
        return {"kind": "change", "said": mention["said"], "resolved": {k: info.get(k) for k in keep if k in info}, "alternatives": []}

    def _change(self, p: dict) -> dict:
        mention = p["changes"][0]
        r = self._resolve_change(p, mention, self._repo_hint(p))
        part = self._base(p)
        if r["status"] == "needs_choice":
            part.update(status="needs_choice", summary=f"Several repositories have {mention['said']}: which one do you mean?", _options=r["options"])
            return part
        if r["status"] == "not_found":
            part.update(status="not_found", summary=f"TIA has no analysis of {mention['said']} in the repositories you can read.")
            return part
        if r["status"] == "not_tracked":
            part.update(status="not_tracked", targets=[{"kind": "change", "said": mention["said"], "resolved": r["change"], "alternatives": []}],
                        summary=f"TIA does not track {mention['said']}: no webhook, poller or scanner has reported it.")
            return self._offer_analysis(part, r["change"].get("repo") or (self.known_repos[0] if len(self.known_repos) == 1 else None),
                                        mention.get("number"))
        info, rep = r["change"], r["report"]
        part["targets"] = [self._change_target(mention, info)]
        key = info["change"]
        if p["intent"] == "change_status":
            return self._change_status(part, info)
        if rep is None:
            if info["analysis_status"] in ("queued", "running"):
                wait = int(info.get("expected_ready_s") or self.chg.DEFAULT_READY_S)
                part.update(status="analysis_pending", retry_after_s=min(max(wait // 2, 5), 120),
                            summary=f"{key} is being analysed ({info['analysis_status']}); ask again in about {min(max(wait // 2, 5), 120)} seconds.")
            elif info["analysis_status"] == "failed":
                part.update(status="analysis_failed", summary=f"The analysis of {key} failed: {info.get('failure') or 'no reason recorded'}.")
            else:
                part.update(status="not_tracked", summary=f"TIA knows {key} but has no analysis of it yet.")
                return self._offer_analysis(part, info.get("repo"), info.get("number"))
            return part
        aid = rep.get("analysis_id")
        part["sources"] = [{"route": f"GET /api/v1/impact-analyses/{aid}", "analysis_id": aid, "change": key}]
        part["limits"] = _strs([u for u in rep.get("unknowns") or [] if u.get("affects_confidence")])[:5]
        drift = self.chg.drift(rep)
        if drift:
            part["limits"].append(f"{key}'s base is {drift} commit(s) behind the landscape's commit of {info.get('repo')}: what changed on the "
                                  "default branch since is not part of this analysis")
        if rep.get("status") in ("complete_with_gaps", "partial"):
            part["limits"].insert(0, f"The analysis is {rep['status'].replace('_', ' ')}: not every path could be checked.")
        if info.get("stale_head"):
            part["limits"].insert(0, f"This answer is for head {str(info.get('analysed_head'))[:7]}; the newest head "
                                     f"{str(info.get('head_commit'))[:7]} is {'being analysed' if info['analysis_status'] in ('queued', 'running') else 'not analysed yet'}.")
        if info["analysis_status"] == "failed":
            part["status"] = "analysis_failed"
            part["limits"].insert(0, f"The newest analysis failed ({info.get('failure')}): this is the earlier analysis.")
        g = self.src.graph()
        intent = p["intent"]
        owners = self.src.owners()
        if intent == "change_why":
            return self._change_why(part, p, rep, g, key)
        if intent == "change_plan":
            plan = self.src.agent_plan(aid)
            part.update(result={"schema": "tia.agent-plan/1", "analysis_id": aid, "plan": plan, "next_cursor": plan.get("next_cursor")},
                        summary=f"The agent plan for {key}: {_plural(len(plan.get('items') or []), 'item')} to act on.")
            part["sources"].append({"route": f"GET /api/v1/impact-analyses/{aid}/agent-plan"})
            return part
        if intent == "change_risk":
            return self._change_risk(part, info, rep, aid)
        second, unit = None, None
        if p["shape"] == "yes_no":
            got = self._component(p)
            second = {got["node"]} if got["status"] == "ok" else None
            if got["status"] == "ok":
                part["targets"].append(got["target"])
        if intent == "change_impact":
            rows, kind, cols, phrase = self.chg.reached_rows(rep), "node", ["name", "type", "service", "depth", "effect", "tested"], f"what {key} reaches"
        elif intent == "change_files":
            rows, kind, cols, phrase = self.chg.changed_rows(rep, g), "node", ["name", "type", "change", "effect", "file", "line"], f"what {key} changes"
        elif intent == "change_new_endpoints":
            rows = [r for r in self.chg.changed_rows(rep, g) if r["type"] == "endpoint" and r.get("change") in ("endpoint_added", "added")]
            kind, cols, phrase = "endpoint", ["name", "method", "path", "file", "line"], f"endpoints {key} adds"
        elif intent == "change_breaking":
            rows = [r for r in self.chg.changed_rows(rep, g) if r.get("effect") == "breaking"] + \
                   [r for r in self.chg.reached_rows(rep) if r.get("effect") == "breaking"]
            kind, cols, phrase = "node", ["name", "type", "change", "service", "depth"], f"what {key} breaks"
        elif intent == "change_consumers":
            rows, kind, cols, phrase = self.chg.service_rows(rep, owners, False), "node", ["name", "entry_points", "functions", "breaking", "owner"], \
                f"other services {key} reaches"
            unit = "service"
        elif intent == "owners":
            rows, kind, cols, phrase = self.chg.service_rows(rep, owners, True), "node", ["name", "owner", "entry_points"], f"owners of what {key} touches"
            unit = "service"
        elif intent == "change_tests":
            rows, kind, cols, phrase = self.chg.test_rows(rep, g), "test", ["name", "file", "priority", "why", "last_result"], f"tests to run for {key}"
        elif intent == "business_impact":
            rows, kind, cols, phrase = self.chg.business_rows(rep), "business", ["kind", "name", "domain"], f"business items {key} touches"
            if not rep.get("business_impact"):
                part["limits"].append("No Knowledge Fabric business context was connected to this analysis.")
        else:
            rows, kind, cols, phrase = self.chg.reached_rows(rep), "node", ["name", "type", "service"], f"what {key} reaches"
        own = {(rep.get("change") or {}).get("service")}
        self._apply(part, self._listed(p, rows, kind, cols, phrase, second=second, own_services=own, unit=unit))
        if intent == "owners" and p["shape"] == "list" and rows:
            part["summary"] = _owners_line(part["result"]["rows"], f"What {key} touches is owned by")
        return part

    def _change_status(self, part: dict, info: dict) -> dict:
        part["result"] = {"subject": {"kind": "change", "key": info["change"]}, "state": info.get("state"),
                          "analysis_status": info["analysis_status"], "head_commit": info.get("head_commit"),
                          "analysed_head": info.get("analysed_head"), "stale_head": bool(info.get("stale_head")), "failure": info.get("failure"),
                          "expected_ready_s": info.get("expected_ready_s"), "updated_at": info.get("analysed_at")}
        st = info["analysis_status"]
        part["summary"] = {
            "done": f"{info['change']} is analysed" + (f" (head {str(info.get('analysed_head'))[:7]})" if info.get("analysed_head") else "") +
                    ("; a newer head is not analysed yet." if info.get("stale_head") else "."),
            "queued": f"{info['change']} is waiting to be analysed (about {info.get('expected_ready_s')} seconds).",
            "running": f"{info['change']} is being analysed (about {info.get('expected_ready_s')} seconds).",
            "failed": f"The newest analysis of {info['change']} failed: {info.get('failure')}.",
        }.get(st, f"{info['change']} has no analysis yet.")
        part["sources"] = [{"route": "GET /api/v1/pull-requests", "change": info["change"]}]
        return part

    def _change_why(self, part: dict, p: dict, rep: dict, g, key: str) -> dict:
        got = self._component(p)
        if got["status"] != "ok":
            return self._no_target(p, got, "component") | {"targets": part["targets"]}
        part["targets"].append(got["target"])
        found = self.chg.why_path(rep, got["node"], g)
        if found is None and g is not None:
            for c in self.chg.changed_rows(rep, g):
                found = self.go.path(g, c["node"], got["node"])
                if found:
                    break
        name = got["target"]["resolved"]["name"]
        if p["shape"] == "yes_no":
            part["result"] = {"answer": "yes" if found else "no", "row_kind": "node", "because": [_node_fields(dict(h)) for h in found["hops"]] if found else []}
        else:
            part["result"] = {"found": bool(found), "paths": [found] if found else [], "direction": "change"}
        part["status"] = "ok" if found or p["shape"] == "yes_no" else "empty"
        part["summary"] = (f"{key} reaches {name} in {_plural(len(found['steps']), 'step')}: " +
                           " -> ".join(h.get("name") or h["node"] for h in found["hops"]) + "." if found else
                           f"TIA found no path from {key} to {name}.")
        return part

    def _change_risk(self, part: dict, info: dict, rep: dict, aid: str) -> dict:
        sm = rep.get("summary") or {}
        sev = sm.get("by_severity") or {}
        effects = {r.get("effect") for r in self.chg.changed_rows(rep) + self.chg.reached_rows(rep)}
        risk = ("high" if sev.get("critical") or sev.get("high") or "breaking" in effects else
                "medium" if sev.get("medium") or "behaviour_change" in effects else "low")
        try:
            plan = self.src.agent_plan(aid)
            spots = plan.get("blind_spots") or []
        except Exception:                                            # noqa: BLE001 - the card still stands without the plan
            spots = []
        sets = self.chg.sets_of(rep)
        card = {**{k: info.get(k) for k in ("change", "repo", "number", "title", "state", "head_commit", "analysis_status")},
                "risk": risk, "completeness": rep.get("status"), "findings": sm.get("findings"), "by_severity": sev,
                "counts": {k: len(v) for k, v in sets.items()}, "blind_spots": spots[:10],
                "unknowns": _strs(rep.get("unknowns"))[:10]}
        part.update(result={"card_kind": "change", "card": card},
                    summary=f"{info['change']} is {risk} risk: {_plural(sm.get('findings') or 0, 'finding')}, "
                            f"{_plural(len(sets['entry_points']), 'entry point')} reached; the analysis is {str(rep.get('status')).replace('_', ' ')}.")
        return part

    # ---- several changes -------------------------------------------------------------------------------------------------------
    def _several(self, p: dict) -> dict:
        part = self._base(p)
        hint = self._repo_hint(p)
        infos, reps, missing = [], [], []
        for m in p["changes"][:5]:
            r = self._resolve_change(p, m, hint)
            if r["status"] == "needs_choice":
                part.update(status="needs_choice", summary=f"Several repositories have {m['said']}: which one do you mean?", _options=r["options"])
                return part
            if r["status"] != "ok" or r["report"] is None:
                missing.append(m["said"])
                continue
            infos.append((m, r["change"]))
            reps.append(r["report"])
            part["targets"].append(self._change_target(m, r["change"]))
        if len(reps) < 2:
            part.update(status="not_found" if not reps else "partial", result=None,
                        summary=f"TIA needs at least two analysed changes to compare; no analysis was found for: {', '.join(missing)}.")
            if part["status"] == "partial":
                part["status"] = "not_found"
            return part
        if missing:
            part["limits"].append(f"Left out (no analysis): {', '.join(missing)}.")
        items = [i["change"] for _, i in infos]
        g = self.src.graph()
        part["sources"] = [{"route": f"GET /api/v1/impact-analyses/{r.get('analysis_id')}", "change": i} for r, i in zip(reps, items)]
        part["limits"].append("Compared from the stored analysis reports.")
        intent = p["intent"]
        if intent == "compare_changes":
            sets = self.chg.compare(items, reps, g)
            shared = [m for name in ("changed", "entry_points", "functions", "data", "tests") for m in sets[name]["in_all"]]
            if p["shape"] == "yes_no":
                part["result"] = {"answer": "yes" if shared else "no", "row_kind": "node", "because": [_node_fields(dict(m)) for m in shared[:10]]}
                part["summary"] = (f"Yes: {' and '.join(items)} share {_plural(len(shared), 'component')}." if shared else
                                   f"No: {' and '.join(items)} share nothing TIA found.")
            else:
                part["result"] = {"items": items, "sets": sets, "at_least": [], "from_reports": items}
                part["summary"] = (f"{' and '.join(items)} share {_plural(len(sets['entry_points']['in_all']), 'entry point')}, "
                                   f"{_plural(len(sets['changed']['in_all']), 'changed component')} and {_plural(len(sets['tests']['in_all']), 'test')}.")
            return part
        if intent == "change_conflicts":
            rows = self.chg.conflicts(items, reps, g)
            return self._apply(part, self._listed(p, rows, "conflict", ["name", "type", "by_change"], f"components more than one of {', '.join(items)} change",
                                                  unit="conflict"))
        mode = "intersection" if re.search(r"\bboth\b|\ball of them\b|\bin common\b|\bshared\b|\bevery\b", p["text"], re.I) else "union"
        rows = self.chg.combined_tests(items, reps, g, mode)
        part["mode"] = mode
        return self._apply(part, self._listed(p, rows, "test", ["name", "file", "priority", "changes"],
                                              f"tests for {'every one' if mode == 'intersection' else 'any'} of {', '.join(items)}"))

    # ---- open pull requests ----------------------------------------------------------------------------------------------------
    def _change_row(self, pr: dict, rep: Optional[dict], owners: dict) -> dict:
        a = pr.get("analysis") or {}
        sev = a.get("by_severity") or {}
        risk = None
        if a:
            risk = "high" if sev.get("critical") or sev.get("high") or a.get("effect") == "breaking" else \
                "medium" if sev.get("medium") or a.get("effect") == "behaviour_change" else "low"
        services = sorted({r.get("service") for r in self.chg.reached_rows(rep) + self.chg.changed_rows(rep) if r.get("service")}) if rep else []
        return {"change": f"{pr['repo']}#{pr['number']}", "repo": pr["repo"], "number": pr["number"], "title": pr.get("title"),
                "state": pr.get("state"), "draft": pr.get("draft"), "analysis_status": "done" if a else "none", "risk": risk,
                "effect": a.get("effect"), "head_commit": pr.get("head_commit"), "analysed_head": a.get("proposed_revision"),
                "analysed_at": None, "services": services, "updated_at": pr.get("last_event_at")}

    def _open(self, p: dict) -> dict:
        part = self._base(p, sources=[{"route": "GET /api/v1/pull-requests"}])
        low = p["text"].lower()
        state = "merged" if re.search(r"\bmerged\b", low) else "closed" if re.search(r"\bclosed\b", low) else "open"
        repo = p["repos"][0][0] if p["repos"] and not p["services"] else None
        prs = self.src.pull_requests(repo, state)
        owners = self.src.owners()
        rows = []
        self.chg.prefetch([pr.get("latest_analysis") for pr in prs[:200]] +
                          ([pr.get("latest_analysis") for pr in self.src.pull_requests(None, state)[:200]] if p["intent"] == "changes_affecting" else []))
        drafts_asked = bool(re.search(r"\bdrafts?\b", low))
        hidden_drafts = 0
        if p["intent"] == "open_changes":
            svc = p["services"][0][0] if p["services"] else None
            for pr in prs[:200]:
                if bool(pr.get("draft")) != drafts_asked and (pr.get("draft") or drafts_asked):
                    hidden_drafts += 1 if pr.get("draft") else 0
                    continue                       # decision D9: drafts are analysed and marked, listed only when asked for
                rep = self.src.report(pr["latest_analysis"]) if pr.get("latest_analysis") else None
                row = self._change_row(pr, rep, owners)
                if svc and svc not in row["services"] and pr["repo"] != svc:
                    continue
                if any(f["kind"] == "risky" for f in p["filters"]) and row["risk"] != "high":
                    continue
                rows.append(row)
            where = f" on {svc or repo}" if (svc or repo) else ""
            part["targets"] = [{"kind": "open_changes", "said": p["matched"] or "open pull requests", "resolved": {"state": state, "scope": svc or repo},
                                "alternatives": []}]
            rows.sort(key=lambda r: (r.get("updated_at") or ""), reverse=True)
            out = self._apply(part, self._listed(p, rows, "change", ["change", "title", "risk", "analysis_status", "services"],
                                                 f"{state} {'draft ' if drafts_asked else ''}pull requests{where}", unit="pull request"))
            if hidden_drafts:
                out["limits"] = (out.get("limits") or []) + [f"{hidden_drafts} draft pull request(s) not listed: ask for drafts to see them"]
            return out
        # changes_affecting: a component, a service or a repository
        svc = p["services"][0][0] if p["services"] else None
        node = None
        if not svc and not p["repos"]:
            got = self._component(p)
            if got["status"] != "ok":
                return self._no_target(p, got, "component")
            node = got["node"]
            part["targets"].append(got["target"])
        else:
            part["targets"].append({"kind": "service" if svc else "repository", "said": (p["services"] or p["repos"])[0][1],
                                    "resolved": {"name": svc or p["repos"][0][0]}, "alternatives": []})
        what = node or svc or p["repos"][0][0]
        for pr in self.src.pull_requests(None, state)[:200]:
            rep = self.src.report(pr["latest_analysis"]) if pr.get("latest_analysis") else None
            if rep is None:
                continue
            ch = {r["node"]: r for r in self.chg.changed_rows(rep, self.src.graph())}
            re_ = {r["node"]: r for r in self.chg.reached_rows(rep)}
            hit = None
            if node:
                if node in ch:
                    hit = ("changes", ch[node].get("effect"), 0)
                elif node in re_:
                    hit = ("reaches", re_[node].get("effect"), re_[node].get("depth"))
            else:
                key = "service" if svc else "repo"
                cs = [r for r in ch.values() if r.get(key) == what]
                rs = [r for r in re_.values() if r.get(key) == what]
                if cs:
                    hit = ("changes", cs[0].get("effect"), 0)
                elif rs:
                    hit = ("reaches", rs[0].get("effect"), min(r.get("depth") or 1 for r in rs))
            if hit:
                row = self._change_row(pr, rep, owners)
                row.update(how=hit[0], effect=hit[1] or row.get("effect"), depth=hit[2])
                rows.append(row)
        rows.sort(key=lambda r: (r["how"] != "changes", r.get("depth") or 0, r["change"]))
        name = self.go.label(self.src.graph(), node) if node and self.src.graph() is not None else what
        return self._apply(part, self._listed(p, rows, "change", ["change", "title", "how", "effect", "risk"], f"{state} pull requests that touch {name}",
                                              unit="pull request"))

    # ---- landscape intents answered from the graph ------------------------------------------------------------------------------
    def _graph_or_none(self, p: dict):
        g = self.src.graph()
        if g is None:
            return None, self._base(p, status="not_found", summary="TIA has no analysed code you can read: register and scan a repository first.")
        return g, None

    def _services_of(self, p: dict, g) -> list:
        out = [s for s, _ in p["services"]]
        for r, _ in p["repos"]:
            for s in sorted({n.get("service") for n in g.nodes.values() if n.get("repo") == r and n.get("service")}):
                if s not in out:
                    out.append(s)
        return out

    def _i_service_links(self, p: dict) -> dict:
        g, err = self._graph_or_none(p)
        if err:
            return err
        svcs = self._services_of(p, g)
        if len(svcs) < 2:
            return self._base(p, status="not_found", summary="Name two services to see how they are connected.")
        a, b = svcs[:2]
        part = self._base(p, targets=[{"kind": "service", "said": s, "resolved": {"name": s}, "alternatives": []} for s in (a, b)],
                          sources=[{"query": "service_links", "from_service": a, "to_service": b}])
        rows = self.go.service_links(g, a, b)
        return self._apply(part, self._listed(p, rows, "link", ["kind", "from_service", "to_service", "what", "evidence_status"],
                                              f"links between {a} and {b}", unit="link"))

    def _direction(self, p: dict, said: str) -> str:
        low = p["text"].lower()
        i = low.find(said.lower())
        m = re.search(r"\b(?:use|uses|call|calls|depend|depends|rely|relies|consume|consumes|need|needs|talk|talks)\b", low)
        if m is None or i < 0:
            return "used_by"
        return "uses" if i < m.start() else "used_by"

    def _i_service_dependencies(self, p: dict) -> dict:
        g, err = self._graph_or_none(p)
        if err:
            return err
        svcs = self._services_of(p, g)
        if not svcs:
            return self._base(p, status="not_found", summary="Name a service.")
        s = svcs[0]
        said = p["services"][0][1] if p["services"] else s
        d = self._direction(p, said)
        part = self._base(p, targets=[{"kind": "service", "said": said, "resolved": {"name": s, "direction": d}, "alternatives": []}],
                          sources=[{"query": "service_dependencies", "service": s, "direction": d}])
        rows = self.go.dependencies(g, s, d, "service")
        return self._apply(part, self._listed(p, rows, "dependency", ["other", "links", "strongest"],
                                              f"services {s} uses" if d == "uses" else f"services that use {s}", unit="service"))

    def _i_repository_dependencies(self, p: dict) -> dict:
        g, err = self._graph_or_none(p)
        if err:
            return err
        repo = p["repos"][0][0] if p["repos"] else (p["services"][0][0] if p["services"] and p["services"][0][0] in self.known_repos else None)
        if repo is None and p["services"]:
            svc = p["services"][0][0]
            repo = next((n.get("repo") for n in g.nodes.values() if n.get("service") == svc), None)
        if repo is None:
            return self._base(p, status="not_found", summary="Name a repository.")
        said = (p["repos"] or p["services"])[0][1]
        d = self._direction(p, said)
        part = self._base(p, targets=[{"kind": "repository", "said": said, "resolved": {"name": repo, "direction": d}, "alternatives": []}],
                          sources=[{"query": "repository_dependencies", "repo": repo, "direction": d}])
        rows = self.go.dependencies(g, repo, d, "repository")
        return self._apply(part, self._listed(p, rows, "dependency", ["other", "links", "strongest"],
                                              f"repositories {repo} depends on" if d == "uses" else f"repositories that depend on {repo}",
                                              unit="repository"))

    def _i_path(self, p: dict) -> dict:
        g, err = self._graph_or_none(p)
        if err:
            return err
        halves = re.split(r"\b(?:reach(?:es)?|affects?|impacts?|get to|lead to|connect(?:s|ed)? to|and)\b", p["text"], maxsplit=1, flags=re.I)
        if len(halves) < 2:
            return self._base(p, status="not_found", summary="Name two components: how does A reach B?")
        a = self._component({**p, "endpoints": [e for e in p["endpoints"] if e in halves[0]]}, text=halves[0])
        b = self._component({**p, "endpoints": [e for e in p["endpoints"] if e in halves[1]]}, text=halves[1])
        # a name several components share: the one candidate a path exists for is the one meant (several: ask back)
        if a["status"] == "needs_choice" and b["status"] == "ok":
            fit = [o["value"] for o in a["options"] if self.go.path(g, o["value"], b["node"])]
            if len(fit) == 1:
                a = {"status": "ok", "node": fit[0], "target": self._target("component", halves[0].strip(), fit[0]), "options": []}
        if b["status"] == "needs_choice" and a["status"] == "ok":
            fit = [o["value"] for o in b["options"] if self.go.path(g, a["node"], o["value"])]
            if len(fit) == 1:
                b = {"status": "ok", "node": fit[0], "target": self._target("component", halves[1].strip(), fit[0]), "options": []}
        for got in (a, b):
            if got["status"] != "ok":
                return self._no_target(p, got, "component")
        part = self._base(p, targets=[a["target"], b["target"]], sources=[{"query": "path_between", "from": a["node"], "to": b["node"]}])
        found = self.go.path(g, a["node"], b["node"])
        reverse = False
        if found is None:
            found = self.go.path(g, b["node"], a["node"])
            reverse = found is not None
        na, nb = a["target"]["resolved"]["name"], b["target"]["resolved"]["name"]
        if p["shape"] == "yes_no":
            part["result"] = {"answer": "yes" if found and not reverse else "no", "row_kind": "node",
                              "because": [_node_fields(dict(h)) for h in found["hops"]] if found and not reverse else []}
        else:
            part["result"] = {"found": bool(found), "paths": [found] if found else [], "direction": "change"}
            part["status"] = "ok" if found else "empty"
        if reverse:
            part["limits"].append(f"A change to {na} does not reach {nb}; a change to {nb} reaches {na} (shown).")
        part["summary"] = (f"A change to {nb if reverse else na} reaches {na if reverse else nb} in {_plural(len(found['steps']), 'step')}: "
                           + " -> ".join(h["name"] or h["node"] for h in found["hops"]) + "." if found else
                           f"TIA found no path between {na} and {nb} (up to 12 steps).")
        return part

    def _i_describe(self, p: dict) -> dict:
        g, err = self._graph_or_none(p)
        if err:
            return err
        if p["services"] and not self._resolve(p["text"], skip=tuple(s for _, s in p["services"])).resolved:
            s = p["services"][0][0]
            part = self._base(p, targets=[{"kind": "service", "said": p["services"][0][1], "resolved": {"name": s}, "alternatives": []}],
                              sources=[{"route": "GET /api/v1/graph"}])
            card = self.go.service_card(g, s, self.src.owners(), self.src.landscape()[0])
            part.update(result={"card_kind": "service", "card": card},
                        summary=f"{s}: {_plural(card['endpoints'], 'endpoint')} in {', '.join(card['repositories'])}"
                                + (f", owned by {card['owner']}" if card.get("owner") else "") + ".")
            return part
        got = self._component(p)
        if got["status"] != "ok":
            return self._no_target(p, got, "component")
        card = self.go.component_card(g, got["node"], self.src.owners())
        part = self._base(p, targets=[got["target"]], sources=[{"route": "GET /api/v1/graph"}])
        part.update(result={"card_kind": "component", "card": card},
                    summary=f"{card['name']} is a {card['type']} in {card['repo']}" + (f" ({card['file']}:{card['line']})" if card.get("file") else "")
                            + f": {_plural(card['direct_consumers'], 'direct consumer')}, {_plural(card['direct_tests'], 'direct test')}.")
        return part

    def _i_data_access(self, p: dict) -> dict:
        g, err = self._graph_or_none(p)
        if err:
            return err
        got = self._component(p, prefer_type="table")
        if got["status"] != "ok":
            return self._no_target(p, got, "table")
        part = self._base(p, targets=[got["target"]], sources=[{"query": "data_access", "table": got["node"]}])
        name = got["target"]["resolved"]["name"]
        return self._apply(part, self._listed(p, self.go.data_access(g, got["node"]), "node", ["name", "access", "service", "file", "line"],
                                              f"code that reads or writes {name}"))

    def _i_events(self, p: dict) -> dict:
        g, err = self._graph_or_none(p)
        if err:
            return err
        got = self._component(p, prefer_type="topic")
        if got["status"] != "ok":
            return self._no_target(p, got, "topic")
        part = self._base(p, targets=[got["target"]], sources=[{"query": "event_flow", "topic": got["node"]}])
        name = got["target"]["resolved"]["name"]
        return self._apply(part, self._listed(p, self.go.event_flow(g, got["node"]), "node", ["name", "role", "service"],
                                              f"publishers, consumers and schemas of {name}"))

    def _i_owners(self, p: dict) -> dict:
        g, err = self._graph_or_none(p)
        if err:
            return err
        owners = self.src.owners()
        if p["services"]:
            rows = [{"node": f"service:{s}", "type": "service", "name": s, "repo": None, "service": s, "file": None, "line": None,
                     "owner": owners.get(s)} for s, _ in p["services"]]
            part = self._base(p, targets=[{"kind": "service", "said": said, "resolved": {"name": s}, "alternatives": []} for s, said in p["services"]],
                              sources=[{"query": "owners_of"}])
        else:
            got = self._component(p)
            if got["status"] != "ok":
                return self._no_target(p, got, "component")
            rows = [self.go.node_row(g, got["node"], owner=owners.get((g.nodes.get(got["node"]) or {}).get("service")))]
            part = self._base(p, targets=[got["target"]], sources=[{"query": "owners_of"}])
        if not any(r.get("owner") for r in rows):
            part["limits"].append("No owner is configured for this service (tia-services.yaml owner or the organisation's ownership setting).")
        self._apply(part, self._listed(p, rows, "node", ["name", "service", "owner"], "owners"))
        if p["shape"] == "list" and rows:
            part["summary"] = _owners_line(part["result"]["rows"], "Owners:")
        return part

    def _i_endpoint_card(self, p: dict) -> dict:
        ep = p["endpoints"][0] if p["endpoints"] else None
        if ep is None:
            got = self._component(p, prefer_type="endpoint")
            if got["status"] != "ok":
                return self._no_target(p, got, "endpoint")
            ep = got["node"]
        card = self.src.endpoint_card(ep, self._repo_hint(p))
        part = self._base(p, sources=[{"route": "GET /api/v1/graph/endpoint", "endpoint": ep}],
                          targets=[{"kind": "component", "said": ep, "resolved": {"node": card.get("node") or card.get("id"), "type": "endpoint",
                                                                                   "name": ep}, "alternatives": []}])
        st = card.get("status")
        if st == "ambiguous":
            part.update(status="needs_choice", summary=f"Several endpoints match {ep}: which one?",
                        _options=[{"label": f"{c.get('name') or c.get('node')} ({c.get('repo')})", "value": c.get("node")}
                                  for c in (card.get("candidates") or [])[:10]])
            return part
        if st == "not_found":
            part.update(status="not_found", summary=f"TIA found no endpoint {ep} in the code you can read.")
            return part
        ep_name = (card.get("endpoint") or {}).get("name") if isinstance(card.get("endpoint"), dict) else None
        part.update(result={"card_kind": "endpoint", "card": card},
                    summary=f"Everything TIA knows about {ep_name or ep}: inputs, responses, sign-in, examples, handler, consumers and tests.")
        return part

    def _i_endpoints_of(self, p: dict) -> dict:
        g, err = self._graph_or_none(p)
        if err:
            return err
        svc = p["services"][0][0] if p["services"] else None
        repo = p["repos"][0][0] if p["repos"] and not svc else None
        if not svc and not repo:
            return self._base(p, status="not_found", summary="Name a service or repository.")
        part = self._base(p, targets=[{"kind": "service" if svc else "repository", "said": (p["services"] or p["repos"])[0][1],
                                       "resolved": {"name": svc or repo}, "alternatives": []}],
                          sources=[{"query": "endpoints_of", "service": svc, "repo": repo}])
        return self._apply(part, self._listed(p, self.go.endpoints_of(g, svc, repo), "endpoint", ["method", "path", "handler", "tests", "file", "line"],
                                              f"endpoints of {svc or repo}"))

    def _i_spec_check(self, p: dict) -> dict:
        repo = p["repos"][0][0] if p["repos"] else (p["services"][0][0] if p["services"] and p["services"][0][0] in self.known_repos else None)
        if repo is None and len(self.known_repos) == 1:
            repo = self.known_repos[0]
        if repo is None:
            part = self._base(p, status="needs_choice", summary="Which repository's OpenAPI document should be checked?",
                              _options=[{"label": r, "value": r} for r in self.known_repos[:10]])
            return part
        out = self.src.spec_check(repo)
        rows = []
        for e in out.get("endpoints") or []:
            rows.append({"node": e.get("id"), "type": "endpoint", "name": f"{e.get('method')} {e.get('path')}", "repo": repo, "service": None,
                         "file": e.get("file"), "line": e.get("line"), "method": e.get("method"), "path": e.get("path"),
                         "spec": e.get("source"), "verdict": e.get("verdict"), "evidence_status": "source_confirmed", "confidence": "exact"})
        if re.search(r"\bmissing from the spec\b|\bundocumented\b|\bnot (?:in|documented)\b", p["text"], re.I):
            rows = [r for r in rows if r["spec"] == "code only"]
        part = self._base(p, targets=[{"kind": "repository", "said": repo, "resolved": {"name": repo, "spec": out.get("spec")}, "alternatives": []}],
                          sources=[{"route": "GET /api/v1/spec-check", "repo": repo}])
        if not out.get("spec"):
            part["limits"].append(f"{repo} has no OpenAPI document TIA found.")
        sm = out.get("summary") or {}
        if p["shape"] == "yes_no":                  # "does the document match the code?": yes only when nothing differs
            differ = [r for r in rows if r["spec"] != "code + spec" or r.get("verdict") == "differs"]
            if not out.get("spec"):
                part.update(result={"answer": "cannot_tell", "row_kind": "endpoint", "because": []},
                            summary=f"TIA cannot tell: {repo} has no OpenAPI document it found.")
            else:
                agree = [r for r in rows if r not in differ]
                part.update(result={"answer": "no" if differ else "yes", "row_kind": "endpoint", "because": [] if differ else agree[:10],
                                    "differences": differ[:50]},
                            summary=(f"No: {_plural(len(differ), 'endpoint')} of {repo} differ between the OpenAPI document and the code."
                                     if differ else f"Yes: all {_plural(len(rows), 'endpoint')} of {repo} match its OpenAPI document."))
            return part
        shaped = self._listed(p, rows, "endpoint", ["method", "path", "spec", "verdict"], f"endpoints of {repo} against its OpenAPI document")
        self._apply(part, shaped)
        if sm and p["shape"] == "list":
            part["summary"] += (f" {sm.get('code + spec', 0)} in code and spec, {sm.get('spec only', 0)} only in the spec, "
                                f"{sm.get('code only', 0)} only in the code.")
        return part

    def _i_test_run(self, p: dict) -> dict:
        g, err = self._graph_or_none(p)
        if err:
            return err
        got = self._component(p, only_tests=True)
        if got["status"] != "ok":
            return self._no_target(p, got, "test")
        card = self.go.test_card(g, got["node"], self.src.landscape()[0])
        part = self._base(p, targets=[got["target"]], sources=[{"route": "GET /api/v1/graph"}])
        part.update(result={"card_kind": "test", "card": card},
                    summary=(f"Run {card['name']} with: {card['command']} (from {card['working_directory']})." if card.get("command") else
                             f"TIA does not know how to run {card['name']}: no test runner was found for its language."))
        return part

    def _i_freshness(self, p: dict) -> dict:
        f = self.src.freshness()
        repo = p["repos"][0][0] if p["repos"] else None
        part = self._base(p, sources=[{"route": "GET /api/v1/freshness"}])
        rec = next((r for r in f.get("repositories") or [] if r.get("name") == repo or r.get("repo") == repo), None) if repo else None
        part["targets"] = [{"kind": "repository" if repo else "landscape", "said": repo or "the landscape", "resolved": {"name": repo}, "alternatives": []}]
        part["result"] = {"subject": {"kind": "repository" if repo else "landscape", "key": repo or "landscape"},
                          "state": "complete" if f.get("complete") else "incomplete",
                          "analysis_status": (rec or {}).get("scan_status") or ("done" if f.get("complete") else "behind"),
                          "head_commit": (rec or {}).get("commit"), "analysed_head": (rec or {}).get("scanned_commit") or (rec or {}).get("commit"),
                          "stale_head": bool((rec or {}).get("behind")) or bool(f.get("behind")), "failure": None, "expected_ready_s": None,
                          "updated_at": (rec or {}).get("scanned_at") or f.get("built_at")}
        part["summary"] = f.get("line") or ("The scan is up to date." if f.get("complete") else "Some repositories are behind or not scanned.")
        return part

    # ---- landscape history (phase 7) ----------------------------------------------------------------------------------------------
    def _when(self, low: str):
        """-> ("version", n) | ("time", datetime) | None, from "version 3", "a week ago", "3 days ago", "yesterday", "last month"."""
        from datetime import timedelta
        m = re.search(r"\bversions? (\d+)\b", low)
        if m:
            return "version", int(m.group(1))
        m = re.search(r"\b(a|an|one|two|three|\d+) (hour|day|week|month)s? ago\b", low)
        words = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3}
        unit_s = {"hour": 3600, "day": 86400, "week": 7 * 86400, "month": 30 * 86400}
        now = datetime.now(timezone.utc)
        if m:
            n = words.get(m.group(1)) or int(m.group(1))
            return "time", now - timedelta(seconds=n * unit_s[m.group(2)])
        if re.search(r"\byesterday\b", low):
            return "time", now - timedelta(days=1)
        m = re.search(r"\blast (week|month)\b", low)
        if m:
            return "time", now - timedelta(seconds=unit_s[m.group(1)])
        return None

    def _history_or_none(self, p: dict):
        h = self.src.history
        if h is None:
            return None, self._base(p, status="not_found", summary="Landscape history needs the graph store (Neo4j): it is not in use, so "
                                                                   "only the current landscape can be asked about.",
                                    limits=["TIA_GRAPH_BACKEND is not neo4j, or Neo4j holds no landscape yet"])
        return h, None

    def _version_of(self, h, when) -> tuple:
        """-> (seq or None, note)."""
        kept = h.versions()
        seqs = sorted(v["seq"] for v in kept)
        if when is None:
            return None, ""
        if when[0] == "version":
            return (when[1], "") if when[1] in seqs else (None, f"version {when[1]} is not kept (kept: {', '.join(map(str, seqs)) or 'none'}; "
                                                                f"TIA_GRAPH_KEEP_VERSIONS)")
        seq = h.at_time(when[1])
        if seq is None:
            oldest = min(kept, key=lambda v: v["seq"]) if kept else None
            return None, ("no kept version is that old" + (f" (the oldest kept, version {oldest['seq']}, was written {oldest['written_at']})"
                                                          if oldest else ""))
        return seq, ""

    def _i_landscape_diff(self, p: dict) -> dict:
        h, refusal = self._history_or_none(p)
        if refusal:
            return refusal
        low = p["text"].lower()
        part = self._base(p, sources=[{"route": "GET /api/v1/graph/store/versions"}])
        kept = h.versions()
        head = max((v["seq"] for v in kept), default=None)
        m = re.search(r"\bbetween versions? (\d+) and (\d+)\b", low)
        if m:
            since, until, note = int(m.group(1)), int(m.group(2)), ""
        else:
            since, note = self._version_of(h, self._when(low))
            until = head
            if since is None and not note:
                since = head - 1 if head and head > 1 else None
                note = "" if since else "only one landscape version is kept: there is nothing to compare it with"
        part["targets"] = [{"kind": "versions", "said": p["matched"] or "landscape history",
                            "resolved": {"since": since, "until": until, "kept": sorted(v["seq"] for v in kept)}, "alternatives": []}]
        if since is None or until is None:
            part.update(status="not_found", summary=f"TIA cannot compare landscape versions: {note}.")
            return part
        d = h.diff(since, until)
        if d.get("note"):
            part.update(status="not_found", summary=f"TIA cannot compare versions {since} and {until}: {d['note']}.")
            return part
        rows = [{**r, "node": r["id"], "relationship": None, "evidence_status": "source_confirmed", "confidence": "exact"} for r in d["components"]]
        out = self._apply(part, self._listed(p, rows, "node", ["name", "type", "change", "repo"],
                                             f"components added or removed since landscape version {since} (now version {until})"))
        sm = d.get("summary") or {}
        out["limits"] = (out.get("limits") or []) + [f"relationships: {sm.get('relationships_added', 0)} added, {sm.get('relationships_removed', 0)} "
                                                     f"removed between versions {since} and {until}"] + (["the list was cut"] if d.get("truncated") else [])
        return out

    def _i_as_of(self, p: dict) -> dict:
        h, refusal = self._history_or_none(p)
        if refusal:
            return refusal
        low = p["text"].lower()
        seq, note = self._version_of(h, self._when(low))
        part = self._base(p, sources=[{"route": "GET /api/v1/graph/query", "landscape_version": seq}])
        if seq is None:
            part.update(status="not_found", summary=f"TIA cannot answer for that time: {note or 'no version or time was named'}.")
            return part
        question = "consumers" if re.search(r"\bwho (?:called|calls|used|uses)|\bconsumers?\b|\bbreak", low) else \
            "tests" if re.search(r"\btests?\b", low) else "dependencies"
        names = [n for n in names_in(p["text"]) if n] + [e for e in p["endpoints"]]
        got = None
        for n in names:
            got = h.query(seq, question, n)
            if got.get("status") in ("ok", "ambiguous"):
                break
        part["targets"] = [{"kind": "component", "said": (names or [""])[0], "resolved": {"node": ((got or {}).get("component") or {}).get("node"),
                                                                                         "landscape_version": seq}, "alternatives": []}]
        if not got or got.get("status") == "not_found":
            part.update(status="not_found", summary=f"No component with that name existed at landscape version {seq}.")
            return part
        if got["status"] == "ambiguous":
            part.update(status="needs_choice", summary=f"Several components had that name at version {seq}: which one do you mean?",
                        _options=[{"label": f"{c['name']} ({c.get('repo')})", "value": c["node"]} for c in got.get("candidates", [])[:10]])
            return part
        res = got.get("results") or {}
        rows = res.get({"consumers": "consumers", "dependencies": "dependencies", "tests": "tests"}[question]) or []
        out = self._apply(part, self._listed(p, rows, "test" if question == "tests" else "node", ["name", "type", "service", "depth"],
                                             f"{question} of {got['component']['name']} at landscape version {seq}"))
        out["limits"] = (out.get("limits") or []) + _strs(got.get("limits"))[:3]
        return out

    # ---- envelope -------------------------------------------------------------------------------------------------------------
    def _freshness(self) -> dict:
        try:
            f = self.src.freshness() or {}
        except Exception:                                            # noqa: BLE001 - freshness is context, never a failure
            f = {}
        land = {k: f.get(k) for k in ("line", "complete", "graph_version", "built_at", "behind", "not_scanned") if k in f}
        land["repositories"] = [{"name": r.get("name"), "commit": r.get("commit") or (r.get("last_scan") or {}).get("commit"),
                                 "scanned_at": r.get("scanned_at") or (r.get("last_scan") or {}).get("finished_at")}
                                for r in self.src.repositories()]
        land["graph_store"] = dict(self.src.graph_store)
        used = self.chg.sources_used()
        if used:
            land["graph_store"]["change_rows"] = used
        return {"landscape": land, "changes": list(self.freshness_changes.values())}

    def _follow_ups(self, parts: list) -> list:
        out = []
        for p in parts:
            t = next((x for x in p["targets"] if x.get("kind") == "component"), None)
            c = next((x for x in p["targets"] if x.get("kind") == "change"), None)
            name = ((t or {}).get("resolved") or {}).get("name")
            ch = ((c or {}).get("resolved") or {}).get("change")
            if ch and p["intent"] != "change_tests":
                out.append(f"which tests should I run for {_said_change(ch)}?")
            if ch and p["intent"] != "change_plan":
                out.append(f"what should an agent test for {_said_change(ch)}?")
            if name and p["intent"] == "consumers":
                out.append(f"which tests cover {name}?")
            if name and p["intent"] in ("tests", "dependencies"):
                out.append(f"who uses {name}?")
        return list(dict.fromkeys(out))[:3]


def _owners_line(rows: list, lead: str) -> str:
    bits = [f"{r.get('name')} ({r.get('owner') or 'no owner configured'})" for r in rows[:5]]
    return f"{lead} {'; '.join(bits)}" + (f" and {len(rows) - 5} more." if len(rows) > 5 else ".")


def _said_change(key: str) -> str:
    if "#" in key:
        repo, n = key.rsplit("#", 1)
        return f"PR {n} in {repo}" if repo else f"PR {n}"
    return key.split("@")[-1]


def _norm_ep(s: str) -> str:
    m, _, path = str(s).partition(" ")
    return m.upper() + " " + re.sub(r"\{[^}]*\}|<[^>]*>|:\w+", "{}", path.rstrip("/"))


__all__ = ["Retriever", "read_cursor", "names_in"]
