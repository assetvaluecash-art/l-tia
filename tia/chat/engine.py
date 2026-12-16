"""One question in, a ranked answer out: intent -> component -> TIA -> rank.

    ChatRetriever(client).ask("who uses the job client?")          # client: tia.chat.Client, built by the API for the current request

The answer always says how the question was read (`intent`, `resolved`), what TIA could not see (`limits`) and, when the name was not
clear, which other components it could have meant (`alternatives`). `status` is one of:

  ok            answered
  ambiguous     several components fit about equally; each is answered and labelled
  needs_choice  too many fit equally to answer them all: `alternatives` lists them, ask again with one (`component=` a node id)
  empty         the component was found; TIA has no rows for this question
  not_found     no component (or no analysed change) matches
  no_component  the question names nothing to look up
"""
from __future__ import annotations

import re
from typing import Callable, Optional

from ..kfbridge import ISSUE_KEY
from ..kfrouter import COMMIT, NOT_ISSUE_PREFIXES, PR, anchors
from . import followup, planner, retrieve
from . import landscape as scopes
from .split import split
from .client import TiaError
from .index import IndexCache
from .intent import COMPONENT_INTENTS, EXPANDABLE, answer_type, classify, classify_all
from .rank import top
from .resolve import Candidate, Resolution, resolve
from .settings import Settings
from .text import ENDPOINT, content_words, is_code_like, raw_tokens

MAX_QUESTION = 1000
_ANCHOR_WORDS = {"issue_key": "issue", "pull_request": "pull request", "commit": "commit"}
_NOT_ANALYSED = "TIA has not analysed the change the question names."
_DEFAULT_NOTE = ("No question type was recognised, so this shows who uses the component. Ask \"what does it depend on\", "
                 "\"which tests cover it\" or \"show its flow\" for the other views.")


CHANGE_TYPES = ("issue_key", "pull_request", "commit")
MAX_PARTS = 4
_QWORDS = re.compile(r"\b(?:how|why|when|where|what|which|who|whom|whose|is|are|was|were|does|do|did|can|could|should|would|will|tell|list|"
                     r"show|explain|give|describe|find|name)\b", re.I)
_LEAD_VERB = re.compile(r"^\s*(?:please\s+)?(?:list|show|give|get|find|fetch|display|name)(?:\s+me)?\b", re.I)
_WANTED = {"endpoint": "endpoint", "api": "endpoint", "route": "endpoint", "function": "function", "method": "function", "class": "type",
           "table": "table", "schema": "schema", "test": "test", "service": "service", "page": "page", "screen": "page", "topic": "topic"}
_HOW_MANY = re.compile(r"\b(?:how many|number of|count of|list|show|which|what)(?: me)?(?: all)?(?: the)? (endpoints?|apis?|routes?|functions?|methods?|"
                       r"class(?:es)?|tables?|schemas?|tests?|services?|pages?|screens?|topics?)\b", re.I)
_UNDERSTOOD = ("TIA answers: who uses a component, what it depends on, which tests cover it, what a test covers, the flow of an entry "
               "point, what is not tested, the most shared components, what a pull request, commit or issue changes, how many repositories, "
               "services or endpoints there are, what a repository or service contains, and when it was last scanned.")


def change_anchors(question: str) -> list:
    """The exact identifiers of a change in the question (tia.kfrouter.anchors): what makes it a question about a finished report."""
    return [a for a in anchors(question) if a["type"] in CHANGE_TYPES]


def spans(question: str) -> list:
    """The pieces of text the change anchors were read from, so they are not also read as component names."""
    q = str(question or "")
    out = [m.group(0) for m in PR.finditer(q)]
    out += [m.group(1) for m in COMMIT.finditer(q) if re.search(r"[0-9]", m.group(1)) and re.search(r"[a-f]", m.group(1))]
    out += [k for k in ISSUE_KEY.findall(q) if k.split("-")[0] not in NOT_ISSUE_PREFIXES]
    return out


_REPO_PHRASE = re.compile(r"\b(?:in|of|from|inside|within|for)\s+(?:the\s+)?(?:repo(?:sitory)?\s+)?([A-Za-z0-9][A-Za-z0-9._-]*)(?:\s+repo(?:sitory)?)?", re.I)


def _repository_in(q: str, repos: set) -> tuple:
    """"In KFabric-Ingestion-V2, who calls stop_job?" -> ("KFabric-Ingestion-V2", "who calls stop_job?"): a registered repository the caller
    can read, named after in/of/from, is a filter and not the component (A.6)."""
    low = {r.lower(): r for r in repos}
    for m in _REPO_PHRASE.finditer(q):
        name = low.get(m.group(1).lower())
        if name:
            rest = (q[:m.start()] + " " + q[m.end():]).strip(" ,")
            return name, " ".join(rest.split())
    return None, q


def _many(word: str) -> str:
    w = str(word or "item")
    return w + "es" if w.endswith(("s", "x", "ch", "sh")) else w[:-1] + "ies" if w.endswith("y") and w[-2:-1] not in "aeiou" else w + "s"


def _plural(n, one: str, many: Optional[str] = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


class ChatRetriever:
    def __init__(self, client, settings: Optional[Settings] = None, cache: Optional[IndexCache] = None, llm=None,
                 semantic: Optional[Callable] = None):
        """llm: an optional llm.QuestionReader (off unless given). semantic(index, text) -> [(node id, score, detail)]: an optional
        last resolution tier (off unless given). When llm is set and semantic is not, llm.semantic is used."""
        self.client = client
        self.settings = settings or Settings()
        self.cache = cache or IndexCache()
        self.llm = llm
        if semantic is not None:
            self.semantic = semantic
        elif llm is not None and hasattr(llm, "semantic"):
            self.semantic = llm.semantic
        else:
            self.semantic = None

    # ---- the whole flow -----------------------------------------------------------------------------------------------------------
    def ask(self, question: str, *, top_n: Optional[int] = None, repository: Optional[str] = None, context: Optional[dict] = None,
            component: Optional[str] = None, intent: Optional[str] = None, previous: Optional[dict] = None,
            history: Optional[list] = None, filters: Optional[list] = None) -> dict:
        """previous: the previous turn of the same conversation ({"context", "rows"}): "the second one", "same for X", "it" and, after a
        change, "which tests should I rerun?" are read against it (A.3). context: the previous answer's `context` alone, for a client
        that keeps no conversation. component: a node id chosen from `alternatives`. intent: overrides the phrase rules.
        The answer carries every ranked row in `rows` (at most retrieve.MAX_ROWS) and the first page (top_n) in `answers`."""
        q = " ".join(str(question or "").split())
        if not q:
            raise ValueError("the question is empty")
        if len(q) > MAX_QUESTION:
            raise ValueError(f"the question is longer than {MAX_QUESTION} characters")
        s = self.settings.with_(top_n=top_n)
        index = self.cache.get(self.client, repository)
        prev_ctx = (previous or {}).get("context") or context or {}
        out = {"question": q, "status": "ok", "intent": None, "resolved": [], "answers": [], "answers_total": 0, "alternatives": [],
               "summary": "", "totals": [], "notes": [], "limits": list(index.notes), "graph_version": index.graph_version,
               "context": prev_ctx or None, "rows": []}
        if not index.entries:
            out.update(status="not_found", intent=classify(q, intent),
                       summary="TIA has no analysed code you can read: ingest a repository first.")
            return out
        # 0. a follow-up of the previous answer (A.3): phrase rules, no model
        fu = followup.read(q) if (previous or context) and component is None else None
        follow = None
        if fu and fu["act"] in ("more", "all"):
            out.update(status="no_component", intent={"value": prev_ctx.get("intent") or "none", "how": "follow_up", "matched": fu["act"]},
                       summary="There is no earlier list in this conversation to continue: ask a question first.")
            return out
        if fu and fu["act"] == "pick":
            rows = (previous or {}).get("rows") or []
            i = fu["index"]
            row = rows[-1] if i == -1 and rows else rows[i - 1] if 0 < i <= len(rows) else None
            if row is None:
                out.update(status="not_found", intent={"value": prev_ctx.get("intent") or "none", "how": "follow_up", "matched": fu["said"]},
                           summary=(f"The last list has {len(rows)} row(s): there is no row {i}." if rows else
                                    "There is no earlier list in this conversation to pick from."))
                return out
            if row.get("node") in index.by_id:
                component, follow = row["node"], f"{fu['said']} of the previous list ({row.get('name')})"
                q = fu["rest"] or q
                if intent is None and classify(q)["how"] == "default":
                    intent = prev_ctx.get("intent") if prev_ctx.get("intent") in COMPONENT_INTENTS + ("flow",) else "consumers"
            else:                                                    # a test case, a business item: say what TIA knows about the row
                out.update(intent={"value": prev_ctx.get("intent") or "none", "how": "follow_up", "matched": fu["said"]},
                           answers=[{"rank": 1, **row}], rows=[{"rank": 1, **row}], answers_total=1,
                           summary=f"{row.get('name')}: {row.get('why') or row.get('type') or ''}".strip())
                return out
        if fu and fu["act"] == "same_question" and intent is None and classify(fu["text"])["how"] == "default" \
                and prev_ctx.get("intent") in COMPONENT_INTENTS + ("flow", "coverage"):
            q, intent, follow = fu["text"], prev_ctx["intent"], f"the same question about {fu['text']}"
        if follow:
            out["notes"].append(f"Read as a follow-up: {follow}.")
        # several questions in one message (A.5), or several question types about the same code ("the users and tests of X")
        if component is None and fu is None and intent is None:
            parts = [(p, None) for p in split(q)]
            if len(parts) == 1:
                many = [i for i in classify_all(q) if i in EXPANDABLE]
                if len(many) > 1 and not planner.read(q)["filters"]:
                    parts = [(q, i) for i in many]
            if len(parts) > 1:
                return self._parts(out, parts[:MAX_PARTS], s, repository, previous, context, history)
        # "in <repository>": a filter, never the subject (A.6)
        if repository is None:
            repo, q2 = _repository_in(q, {e.repo for e in index.entries if e.repo})
            if repo:
                repository, q = repo, q2
                index = self.cache.get(self.client, repository)
                out["notes"].append(f"Answered within repository {repo}.")
        if component is None and not change_anchors(q) and (intent is None or intent in scopes.SCOPES):
            scoped = self._scope(out, q, index, s, repository, intent)
            if scoped is not None:
                return scoped
        plan = planner.read(q)
        if plan["intent"] and intent is None:
            intent = plan["intent"]
        out["_filters"] = plan["filters"] + list(filters or [])
        # rules first (A.9): the model reads the question only when no phrase rule did
        read = self.llm.read(q, index=index) if self.llm is not None and classify(q, intent)["how"] == "default" else None

        # 1. a named change (pull request, commit, issue key): the finished report, never a guess
        named = change_anchors(q) if component is None else []
        skip = tuple(spans(q))
        if named:
            what = ", ".join(f"{_ANCHOR_WORDS[a['type']]} {a['value']}" for a in named)
            try:
                analyses = self.client.resolve(named).get("analyses") or []
            except TiaError as e:
                analyses = []
                out["notes"].append(f"TIA could not look up {what}: {e}")
            if analyses:
                out["intent"] = {"value": "change", "how": "anchor", "matched": what}
                return self._change(out, q, analyses, s)
            out["notes"].append(f"TIA has no analysis that names {what}. It does not guess a change from a question: analyse the change "
                                "in TIA first, then ask again.")
        # 1b. after a change answer, "which tests should I rerun?", "and the business impact?" are about that change (A.3)
        prev_an = prev_ctx.get("analysis")
        if prev_an and not named and component is None and intent is None:
            asp, rule0 = retrieve.change_aspect(q), classify(q)
            if asp or rule0["how"] == "default" or rule0.get("focus") == "impact":
                out["intent"] = {"value": "change", "how": "follow_up", "matched": f"analysis {prev_an.get('analysis_id')}"}
                return self._change(out, q, [prev_an], s)

        # 2. what is asked (phrase rules win when they match; the LLM fills in only when rules have no phrase)
        rule = classify(q, intent)
        if intent is None and read and read.get("intent") in scopes.SCOPES and rule["how"] == "default":
            scoped = self._scope(out, q, index, s, repository, read["intent"])
            if scoped is not None:
                scoped["intent"] = {**scoped["intent"], "how": "llm"}
                return scoped
        if intent is None and read and read.get("intent") and rule["how"] == "default":
            out["intent"] = {"value": read["intent"], "how": "llm", "matched": None}
        elif intent is None and rule["how"] == "default" and prev_ctx.get("intent") in COMPONENT_INTENTS + ("flow",):
            out["intent"] = {"value": prev_ctx["intent"], "how": "follow_up", "matched": "the previous question"}   # no phrase: same question
        else:
            out["intent"] = rule
        if follow and out["intent"]["how"] == "given":
            out["intent"] = {**out["intent"], "how": "follow_up", "matched": follow}
        kind = out["intent"]["value"]
        if kind == "change":
            out.update(status="not_found", summary=_NOT_ANALYSED if named else
                       "The question is about a change but does not name one. TIA answers for a change that is named exactly: a pull "
                       "request number (PR 123), a commit hash or an issue key.")
            return out
        if out["intent"]["how"] == "default" and component is None and not named and not self._bare(q, skip):
            planned = self._planned(q, s, repository, index, history) if self.llm is not None and hasattr(self.llm, "plan") else None
            return planned if planned is not None else self._not_understood(out, index)
        if out["intent"]["how"] == "default":
            out["notes"].append(_DEFAULT_NOTE)
        if kind == "hotspots":
            out["context"] = {"components": [], "intent": "hotspots"}
            return self._finish(out, retrieve.hotspots(self.client, s), s, self._hotspot_summary)

        # 3. which component ("which endpoints call X": `endpoints` is the kind of answer wanted, not part of X's name)
        wanted, said = answer_type(q)
        if wanted:
            skip += (said,)
        lead = _LEAD_VERB.match(q)                                   # "list all ...": the verb is never part of a component's name
        res = self._resolve(q[lead.end():] if lead else q, read, index, s, kind, skip, component, prev_ctx)
        out["_listed"] = res.listed
        out["notes"] += res.notes
        out["_unknown"] = list(res.unknown)                        # words the code has nowhere: counted for the vocabulary (A.8)
        out["resolved"] = [c.public() for c in res.resolved]
        out["alternatives"] = [c.public() for c in res.alternatives]
        landscape = kind == "coverage" and res.status in ("not_found", "none_named")
        if landscape and res.words:
            out["notes"].append(f"No component matches {', '.join(res.words)}: coverage is shown for all entry points.")
        if not landscape and res.status in ("not_found", "none_named", "needs_choice"):
            ans = self._unresolved(out, res, kind, named)
            if ans["status"] in ("not_found", "no_component") and not res.action and self.llm is not None and hasattr(self.llm, "plan"):
                planned = self._planned(q, s, repository, index, history)
                if planned is not None:
                    return planned
            return ans
        if res.resolved:
            out["context"] = {"components": [{"node": c.entry.id, "score": round(c.score, 3)} for c in res.resolved], "intent": kind}

        # 4. ask TIA, 5. rank
        if kind == "coverage":
            found = retrieve.coverage(self.client, res.resolved, s, repository, only_api=wanted == "endpoint")
            if found is None:
                out["notes"].append("Coverage is kept per entry point; for other code the tests that exercise it are listed instead.")
                kind = "tests"
                out["intent"] = {**out["intent"], "value": "tests"}
                found = retrieve.component_rows(self.client, kind, res.resolved, s, repository)
            return self._finish(out, found, s, self._coverage_summary if kind == "coverage" else self._component_summary, res)
        if kind == "flow":
            return self._finish(out, retrieve.flows(self.client, index, res.resolved, s, repository), s, self._flow_summary, res)
        found = retrieve.component_rows(self.client, kind, res.resolved, s, repository, focus=out["intent"].get("focus"),
                                        only_type=wanted if kind in ("consumers", "dependencies") else None)
        if kind == "tests" and not found.answers:
            # TIA attaches tests to code, not to routes: for an entry point its coverage view is where its tests are listed
            eps = [c for c in res.resolved if c.entry.type in ("endpoint", "listener")]
            cov = retrieve.coverage(self.client, eps, s, repository) if eps else None
            if cov is not None and cov.answers:
                out["notes"].append("TIA's graph attaches no test to this entry point itself; its coverage view (the technical aspects "
                                    "of the entry point and the tests that address each) is shown instead.")
                out["intent"] = {**out["intent"], "value": "coverage"}
                return self._finish(out, cov, s, self._coverage_summary, res)
        return self._finish(out, found, s, self._component_summary, res)

    # ---- steps --------------------------------------------------------------------------------------------------------------------
    def _resolve(self, q: str, read: Optional[dict], index, s: Settings, kind: str, skip: tuple, component: Optional[str],
                 context: Optional[dict]) -> Resolution:
        if component is not None:
            e = index.by_id.get(component)
            if e is None:
                return Resolution("not_found", notes=[f"No component with the id {component} is in the current graph."])
            return Resolution("ok", [Candidate(e, 1.0, "chosen", "chosen by the user")], close=1)
        semantic = (lambda t: self.semantic(index, t)) if self.semantic is not None else None
        prefer = "endpoint" if kind in ("flow", "coverage") else None
        only_tests = kind == "covers"

        def _resolve(text: str, use_semantic: bool = True) -> Resolution:
            return resolve(text, index, s, only_tests=only_tests, prefer_type=prefer, skip=skip,
                           semantic=semantic if use_semantic else None)

        # LLM aliases first when present (synonyms like terminate -> cancel_job), then mentions+aliases, then the raw question
        res = Resolution("none_named")
        tried = []
        if read and read.get("aliases"):
            tried.append(" ".join(read["aliases"]))
        if read and (read.get("mentions") or read.get("aliases")):
            tried.append(" ".join([*(read.get("mentions") or []), *(read.get("aliases") or [])]))
        tried.append(q)
        texts, seen_text = [], set()
        for text in tried:
            text = " ".join(text.split())
            if text and text not in seen_text:
                seen_text.add(text)
                texts.append(text)
        for i, text in enumerate(texts):
            cand = _resolve(text, use_semantic=(i == len(texts) - 1))
            if cand.status in ("ok", "ambiguous") and cand.resolved:
                res = cand
                break
            if cand.status == "needs_choice" and (res.status in ("none_named", "not_found") or not res.alternatives):
                res = cand
            elif res.status in ("none_named", "not_found") and cand.status != "none_named":
                res = cand
        # when many weak route/path hits pad a needs_choice, keep only the strong name hits if they fit
        if res.status == "needs_choice":
            strong = [c for c in res.alternatives
                      if c.match in ("exact_name", "endpoint", "node_id", "identifier_words") and c.score >= 0.90]
            if 1 <= len(strong) <= s.max_resolved:
                res = Resolution("ok" if len(strong) == 1 else "ambiguous", strong,
                                 [c for c in res.alternatives if c not in strong][:s.max_alternatives],
                                 close=len(strong), words=res.words, unknown=res.unknown, hint=res.hint, notes=res.notes)
        if component is None and len(res.resolved) <= 1 and res.status in ("ok", "not_found") and re.search(r",|\b(?:and|or)\b", q):
            got = []
            for seg in [x for x in re.split(r",|\band\b|\bor\b", q) if x.strip()]:
                r2 = _resolve(seg, use_semantic=False)
                if r2.status in ("ok", "ambiguous"):                # a phrase that fits two components equally answers both, as alone
                    got += [c for c in r2.resolved if c.entry.id not in {x.entry.id for x in got}]
            if len(got) >= 2:
                got = got[:6]
                return Resolution("ambiguous", got, close=len(got), words=res.words, unknown=[], notes=res.notes, listed=True)
        if res.status == "not_found" and kind == "covers":
            res.notes.append("\"What does it cover\" is asked of a test, and no test matches. For the tests of a component ask "
                             "\"which tests cover ...\".")
        if res.status == "none_named" and kind != "coverage" and context and context.get("components"):
            kept = [Candidate(index.by_id[c["node"]], float(c.get("score") or 1.0), "follow_up", "the component of the previous question")
                    for c in context["components"] if c.get("node") in index.by_id]
            if kind == "covers":
                kept = [c for c in kept if c.entry.type == "test"]
            if kept:
                return Resolution("ok" if len(kept) == 1 else "ambiguous", kept, close=len(kept), notes=res.notes)
        return res

    _ASPECT_WORDS = {"tests": "which tests should I rerun", "entry_points": "which entry points should I test",
                     "business": "what is the business impact", "unknowns": "what could not be checked", "findings": "what breaks"}

    def _planned(self, q: str, s: Settings, repository, index, history) -> Optional[dict]:
        """The language model's plan for a question the rules could not read (A.9). Each step is run by TIA's rules (a retriever with no
        model), the last step's answer is returned: every row is TIA's. None when the model gave no usable plan."""
        steps = self.llm.plan(q, history=history, index=index)
        if not steps:
            return None
        rules = ChatRetriever(self.client, self.settings, self.cache)
        last, done = None, []
        for st in steps:
            a, tool = st["args"], st["tool"]
            flt = [{"kind": "untested", "said": "untested"} if f == "untested" else {"kind": "other_service", "said": "in another service"}
                   if f == "other_service" else {"kind": "severity", "value": f, "said": f} for f in a.get("filters") or []]
            if tool == "graph_query" and a.get("question") in COMPONENT_INTENTS and a.get("component"):
                last = rules.ask(a["component"], intent=a["question"], top_n=s.top_n, repository=repository, filters=flt)
            elif tool == "flow" and a.get("entry_point"):
                last = rules.ask(a["entry_point"], intent="flow", top_n=s.top_n, repository=repository)
            elif tool == "coverage":
                last = rules.ask(a.get("component") or "what is not tested", intent="coverage", top_n=s.top_n, repository=repository)
            elif tool == "shared_components":
                last = rules.ask("which components are most shared", intent="hotspots", top_n=s.top_n, repository=repository)
            elif tool == "change" and a.get("identifier"):
                last = rules.ask(f"{self._ASPECT_WORDS.get(a.get('aspect') or 'findings', 'what breaks')} for {a['identifier']}",
                                 top_n=s.top_n, repository=repository, filters=flt)
            else:
                continue
            done.append(f"{tool}({', '.join(f'{k}={v}' for k, v in a.items())})")
        if last is None:
            return None
        last["question"] = q
        last["intent"] = {**(last.get("intent") or {}), "how": "llm_plan", "matched": "; ".join(done)}
        last["notes"] = [f"Planned by the language model: {'; then '.join(done)}. Every row comes from TIA."] + (last.get("notes") or [])
        return last

    def _parts(self, out: dict, parts: list, s: Settings, repository, previous, context, history=None) -> dict:
        """Several questions (or question types) in one message, answered in order. A part refers to the one before ("... and which tests
        cover it?"); a part that names nothing borrows the components another part named ("who uses and what does X depend on?"). Rows are
        numbered across the parts, so "the fifth one" means the fifth row shown."""
        answers, prev = [], previous
        for text, given in parts:
            a = self.ask(text, top_n=s.top_n, repository=repository, previous=prev, context=None if prev else context, intent=given, history=history)
            answers.append(a)
            if (a.get("context") or {}).get("components") or (a.get("context") or {}).get("analysis"):
                prev = {"context": a["context"], "rows": a.get("rows") or []}
        named = next((a["context"] for a in answers if (a.get("context") or {}).get("components")), None)
        if named:
            for i, (text, given) in enumerate(parts):
                if answers[i]["status"] in ("no_component", "not_understood"):
                    answers[i] = self.ask(text, top_n=s.top_n, repository=repository, context={"components": named["components"]},
                                          intent=given or (classify(text)["value"] if classify(text)["how"] == "rule" else named.get("intent")))
        rows, unknown = [], []
        for i, a in enumerate(answers, 1):
            off = len(rows)
            rows += [{**r, "rank": off + int(r.get("rank") or 0), "part": i} for r in a.pop("rows", None) or []]
            a["answers"] = [{**r, "rank": off + int(r.get("rank") or 0), "part": i} for r in a.get("answers") or []]
            unknown += a.get("_unknown") or []
            for k in [k for k in a if k.startswith("_")]:
                a.pop(k)
        good = [a for a in answers if a["status"] in ("ok", "ambiguous", "removed")]
        out.update(status="ok" if good else answers[0]["status"], parts=answers, rows=rows, answers=[], answers_total=len(rows),
                   intent={"value": "several", "how": "rule", "matched": f"{len(parts)} questions"},
                   summary=" ".join(f"({i}) {a['summary']}" for i, a in enumerate(answers, 1)),
                   context=next((a["context"] for a in reversed(answers) if a.get("context")), out.get("context")))
        out["notes"].append(f"The message holds {len(parts)} questions: each is answered in turn.")
        out["_unknown"] = unknown
        out.pop("_filters", None)
        return out

    # ---- the landscape, one repository or service, freshness (A.12) ------------------------------------------------------------------------
    def _scope(self, out: dict, q: str, index, s: Settings, repository, intent) -> Optional[dict]:
        paths = scopes.files_in(q, index)
        if paths and (intent in ("file", "profile", "contains")
                      or (intent is None and (scopes.asks_about_file(q) or classify(q, None)["how"] == "default"))):
            one = paths[0] if len(paths) == 1 else None
            out["intent"] = {"value": "file", "how": "given" if intent else "rule", "matched": one or f"{len(paths)} files"}
            out["context"] = {"components": [], "intent": "file", "subject": one}
            out.pop("_filters", None)
            found = scopes.in_file(index, one) if one else scopes.files_named(index, paths, q.strip())
            return self._finish(out, found, s, self._scope_summary)
        subject = repository or scopes.subject_in(q, index)
        m = _HOW_MANY.search(q)
        wanted = _WANTED.get(m.group(1).lower().rstrip("s").replace("classe", "class")) if m else None
        if wanted is None:
            wanted, _ = answer_type(q)
        others = [t for t in raw_tokens(q) if not (subject and t.lower() == subject.lower())]
        names_code = bool(ENDPOINT.search(q)) or any(is_code_like(t) for t in others)
        kind = intent if intent in scopes.SCOPES else scopes.scope_of(q, index, subject, wanted, names_code)
        if kind is None:
            return None
        if kind in ("profile", "contains") and not subject:
            kind = "landscape"
        if kind == "contains" and not wanted:
            kind = "profile"
        svc = next((e for e in index.entries if e.type == "service" and subject and (e.name == subject or e.repo == subject)), None)
        out["intent"] = {"value": kind, "how": "given" if intent else "rule", "matched": subject or "the landscape"}
        out["context"] = {"components": [{"node": svc.id, "score": 1.0}] if svc else [], "intent": kind, "subject": subject}
        if kind == "landscape":
            found = scopes.landscape(self.client, index, wanted, q)
        elif kind == "profile":
            found = scopes.profile(self.client, index, subject)
        elif kind == "contains":
            found = scopes.contains(index, subject, wanted)
        else:
            found = scopes.freshness(self.client, subject)
        out.pop("_filters", None)
        return self._finish(out, found, s, self._scope_summary)

    @staticmethod
    def _bare(q: str, skip: tuple) -> bool:
        """Only a name ("fetch_payments", "payment fetcher"): the one case where no phrase still means "who uses it"."""
        return not _QWORDS.search(q) and len(content_words(q, skip)[0]) <= 4

    def _not_understood(self, out: dict, index) -> dict:
        svc = next((e.name for e in index.entries if e.type == "service"), None)
        fn = next((e.label for e in index.entries if e.type == "function"), None)
        out["suggestions"] = [x for x in ([f"who uses {fn}?", f"which tests cover {fn}?"] if fn else []) +
                              ([f"tell me about {svc}", f"which endpoints does {svc} have?"] if svc else []) +
                              ["how many repositories are ingested?", "which components are most shared?", "what is not tested?"]][:6]
        out["notes"] = [n for n in out["notes"] if n != _DEFAULT_NOTE]
        out.update(status="not_understood", summary="TIA could not tell what is asked. " + _UNDERSTOOD)
        return out

    def _scope_summary(self, out: dict) -> str:
        t = out["totals"][0]
        sc = t.get("scope")
        if sc == "landscape":
            if t.get("asked") == "languages":
                return f"The code you can read is written in {', '.join(t['languages']) or 'no language TIA recognised'}." + self._shown(out)
            if t.get("asked") == "repositories":
                return (f"TIA has {_plural(t['repositories'], 'repository', 'repositories')} you can read, with {_plural(t['services'], 'service')}, "
                        f"{_plural(t['endpoints'], 'endpoint')}, {_plural(t['functions'], 'function')} and {_plural(t['tests'], 'test')}"
                        + (f", in {', '.join(t['languages'][:5])}" if t.get("languages") else "") + "."
                        + (f" {t['freshness']}" if t.get("freshness") else "") + self._shown(out))
            return (f"There {'is' if t.get('count') == 1 else 'are'} {_plural(t.get('count', 0), t.get('asked', 'item'), _many(t.get('asked', 'item')))} "
                    f"in the {_plural(t['repositories'], 'repository', 'repositories')} you can read." + self._shown(out))
        if sc == "profile":
            bits = [f"{t['component']} exposes {_plural(t['endpoints'], 'endpoint')}"
                    + (f" and {_plural(t['pages'], 'page')}" if t.get("pages") else ""),
                    f"keeps {_plural(t['tables'], 'table or data entity', 'tables or data entities')}" if t.get("tables") else None,
                    f"has {_plural(t['functions'], 'function')}, {_plural(t['classes'], 'class', 'classes')} and {_plural(t['tests'], 'test')}",
                    f"calls {', '.join(t['calls'])}" if t.get("calls") else None,
                    f"is called by {', '.join(t['called_by'])}" if t.get("called_by") else None]
            text = "; ".join(b for b in bits if b) + "."
            text += f" Written in {', '.join(t['languages'][:4])}." if t.get("languages") else ""
            text += (f" Last scanned {t['scanned']}" + (f" at {t['commit']}" if t.get("commit") else "")
                     + ("; its branch has moved on since" if t.get("behind") else "") + ".")
            return text + self._shown(out)
        if sc == "contains":
            return f"{t['component']} has {_plural(t['count'], t['asked'], _many(t['asked']))}." + self._shown(out)
        if sc == "file":
            bits = [f"documents {_plural(t['documented'], 'endpoint')} the code implements" if t.get("documented") else None,
                    f"lists {_plural(t['spec_only'], 'endpoint')} no code implements" if t.get("spec_only") else None,
                    ("defines " + ", ".join(_plural(n, k, _many(k)) for k, n in t["defined"].items())) if t.get("defined") else None]
            text = "; ".join(b for b in bits if b)
            return (f"{t['component']} {text}." if text else f"TIA found nothing in {t['component']}.") + self._shown(out)
        if sc == "files":
            return (f"{_plural(t['count'], 'file')} match \"{t['component']}\"; name one of them to see what it holds and how it is "
                    "connected." + self._shown(out))
        if t.get("component") and t["component"] != "the whole landscape" and out["answers"]:
            return f"{t['component']}: {out['answers'][0]['why']}."
        return (t.get("line") or "TIA has no scan record to show.") + self._shown(out)

    def _removed(self, out: dict, q: str) -> Optional[dict]:
        """A component the current code no longer has: say when it went and who used it before, instead of "not found" (A.6)."""
        names = [t for t in re.findall(r"[A-Za-z_][\w.]*", q) if ("_" in t or re.search(r"[a-z][A-Z]", t)) and len(t) > 2]
        names += [f"{m.group(1).upper()} {m.group(2)}" for m in re.finditer(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/\S+)", q, re.I)]
        if not names:
            return None
        try:
            gone = self.client.removed(names)
        except TiaError:
            return None
        if not gone:
            return None
        rows = []
        for g in gone:
            for c in g.get("callers") or []:
                rows.append({"name": c.get("name"), "type": c.get("type"), "node": None, "repo": c.get("repo"), "file": c.get("file"),
                             "line": c.get("line"), "why": f"called {g['name']} in the previous version", "evidence_status": c.get("evidence_status")})
        first = gone[0]
        out.update(status="removed", rows=[{"rank": i, **r} for i, r in enumerate(rows, 1)], answers_total=len(rows),
                   intent=out.get("intent") or {"value": "consumers", "how": "default", "matched": None},
                   summary=(f"{first['name']} is not in the current code of {first.get('repo')}: the revision TIA scans now"
                            + (f" ({first['now_revision'][:7]})" if first.get("now_revision") else "") + " no longer has it. "
                            + (f"In the previous version it was used by {len(rows)} component(s); they are listed." if rows else
                               "In the previous version nothing used it.")
                            + (f" Changes analysed since: {', '.join(first['analyses'][:3])}." if first.get("analyses") else "")))
        out["answers"] = out["rows"][:10]
        out["notes"].append("Answered from the previous version of the graph: the component was removed or renamed since.")
        return out

    def _unresolved(self, out: dict, res: Resolution, kind: str, named: list) -> dict:
        if res.status == "not_found" and not res.action:
            gone = self._removed(out, out["question"])
            if gone is not None:
                return gone
        if res.status == "needs_choice":
            out["status"] = "needs_choice"
            out["summary"] = (f"{res.close} components fit \"{' '.join(res.words) or out['question']}\" about equally, too many to answer "
                              "them all. Choose one of the alternatives, or name it more exactly (its class, its file).")
        elif res.status == "none_named" and named:           # the question is only about the change, and TIA has no report for it
            what = ", ".join(f"{_ANCHOR_WORDS[a['type']]} {a['value']}" for a in named)
            out.update(status="not_found", summary=_NOT_ANALYSED, intent={"value": "change", "how": "anchor", "matched": what})
            out["notes"] = [n for n in out["notes"] if n != _DEFAULT_NOTE]
        elif res.status == "none_named":
            out["status"] = "no_component"
            out["summary"] = "The question names no component. Name a function, an endpoint (GET /path), a class, a test or a file."
        elif res.action:
            rest = " ".join(w for w in res.words if w != res.action)
            out["status"] = "not_found"
            out["summary"] = (f"No component in the analysed code does \"{res.action}\"" + (f" for \"{rest}\"" if rest else "") + ". TIA does "
                              "not answer with a component that does something else (see notes)" +
                              ("; related components are listed as alternatives." if res.alternatives else "."))
        else:
            out["status"] = "not_found"
            out["summary"] = "No component in the analysed code matches" + (f" \"{' '.join(res.words)}\"." if res.words else " the question.")
        return out

    def _change(self, out: dict, q: str, analyses: list, s: Settings) -> dict:
        asp = retrieve.change_aspect(q)
        an = analyses[0]
        out["context"] = {"components": [], "intent": "change", "aspect": asp or "findings",
                          "analysis": {k: an.get(k) for k in ("analysis_id", "repository", "status", "pull_request", "proposed_revision")}}
        return self._finish(out, retrieve.change(self.client, q, analyses, asp, s), s, self._change_summary)

    def _finish(self, out: dict, found, s: Settings, summarise, res: Optional[Resolution] = None) -> dict:
        filters = out.pop("_filters", None) or []
        if filters and found.answers:
            own = {c.entry.service for c in (res.resolved if res else []) if c.entry.service}
            found.answers, notes = planner.apply(found.answers, filters, own)
            out["notes"] += notes
        ranked = ([{"rank": i, **a} for i, a in enumerate(found.answers[:retrieve.MAX_ROWS], 1)] if found.ranked
                  else top(found.answers, retrieve.MAX_ROWS))
        out["rows"] = ranked
        out["answers"] = [{k: v for k, v in a.items() if k != "text_all"} for a in ranked[:s.top_n]]
        out["answers_total"] = len(found.answers)
        out["totals"] = found.totals
        out["notes"] += found.notes
        for x in found.limits:
            if x not in out["limits"]:
                out["limits"].append(x)
        if not out["answers"]:
            out["status"] = "empty"
        elif res is not None and res.status == "ambiguous":
            out["status"] = "ambiguous"
        out["summary"] = summarise(out)
        return out

    # ---- summaries: counts TIA gave, in a sentence -------------------------------------------------------------------------------------
    @staticmethod
    def _shown(out: dict) -> str:
        n, total = len(out["answers"]), out["answers_total"]
        return "" if not n else (f" All {n} are shown." if n == total and n > 1 else
                                 f" 1-{n} of {total} are shown: ask \"show me the rest\" or \"show all\" for more." if n < total else "")

    def _component_summary(self, out: dict) -> str:
        kind = out["intent"]["value"]
        parts = []
        for t in out["totals"]:
            name = t["component"]
            if kind == "consumers":
                text = f"{name} is used by {_plural(t.get('consumers', 0), 'component')}"
                if t.get("consumers"):
                    text += f", {t.get('entry_points', 0)} of them entry points"
                if t.get("services"):
                    text += f", in {_plural(t['services'], 'other service')}"
                if t.get("tests"):
                    text += f"; {_plural(t['tests'], 'test is', 'tests are')} attached"
            elif kind == "dependencies":
                text = f"{name} depends on {_plural(t.get('dependencies', 0), 'component')}"
                extra = [_plural(t[k], label) for k, label in (("data", "data item"), ("topics", "topic"),
                                                               ("endpoints_of_other_services", "endpoint of other services",)) if t.get(k)]
                if extra:
                    text += f" ({', '.join(extra)})"
            elif kind == "tests":
                text = f"{name} is exercised by {_plural(t.get('tests', 0), 'test')}"
                if t.get("tests"):
                    text += f": {t.get('direct', 0)} directly, {t.get('through_callers', 0)} through its callers"
            else:
                text = (f"{name} is attached to {_plural(t.get('attached_to', 0), 'component')} and exercises "
                        f"{t.get('also_exercises', 0)} more through them")
            parts.append(text + ".")
        if not parts:
            return "TIA could not answer for the resolved component."
        named = out.get("_listed") or all(r.get("match") in ("exact_name", "endpoint", "node_id", "route", "chosen", "follow_up")
                                            for r in out.get("resolved") or [])
        lead = ((f"{len(parts)} components were named; each is answered. " if named else
                 f"{len(parts)} components fit the words about equally; each is answered. ") if out["status"] == "ambiguous" else "")
        return lead + " ".join(parts) + self._shown(out)

    def _flow_summary(self, out: dict) -> str:
        if not out["answers"]:
            return "TIA has no flow to show for the resolved component."
        return " ".join(f"{a['name']} runs {_plural(a['lines_total'] - 1, 'step')}." for a in out["answers"])

    def _coverage_summary(self, out: dict) -> str:
        parts = []
        for t in out["totals"]:
            if t["component"] == "all entry points":
                parts.append(f"{t.get('percent')}% of {t.get('aspects')} technical aspects over {t.get('entry_points')} entry points and pages "
                             f"are covered ({t.get('covered')} covered, {t.get('partial')} partial, {t.get('missing')} missing), from "
                             f"{t.get('automated_tests')} automated and {t.get('written_tests')} written tests. The entry points with the "
                             "largest gaps come first.")
            else:
                parts.append(f"{t['component']}: {t.get('covered')} of {t.get('total')} technical aspects covered ({t.get('percent')}%), "
                             f"{t.get('missing')} missing. The missing ones come first.")
        return " ".join(parts) + self._shown(out)

    def _hotspot_summary(self, out: dict) -> str:
        t = out["totals"][0] if out["totals"] else {}
        if not out["answers"]:
            return "TIA lists no component that several entry points share."
        text = f"{_plural(t.get('shared_components', 0), 'component is', 'components are')} shared by two or more entry points; the most shared come first."
        if t.get("rule_gaps"):
            text += f" TIA also lists {_plural(t['rule_gaps'], 'rule gap')} (a rule one consumer applies and another does not)."
        return text + self._shown(out)

    def _change_summary(self, out: dict) -> str:
        t = out["totals"][0]
        of = f" of {t['repository']}" if t.get("repository") else ""
        pr = f", pull request {t['pull_request']}" if t.get("pull_request") else ""
        rev = f", revision {t['revision']}" if t.get("revision") else ""
        head = f"Analysis {t['component']}{of}{pr}{rev} ({t.get('status_words') or t.get('status')})"
        a = t.get("aspect")
        if a == "tests" and t.get("written_tests"):
            body = (f"rerun {_plural(t.get('selected', 0), 'written test case')}"
                    + (f"; {t['unmapped']} name nothing TIA can match: check them by hand" if t.get("unmapped") else "")
                    + (f"; {t['not_selected']} are not reached by the change" if t.get("not_selected") else ""))
        elif a == "tests":
            body = f"{_plural(t.get('automated', 0), 'automated test')} exercise what the change reaches"
        elif a == "entry_points":
            body = f"{_plural(t.get('entry_points', 0), 'entry point')} to test, the strongest change effect first"
        elif a == "business":
            body = (f"{_plural(t.get('business', 0), 'business item')} reached" if t.get("business") else "no business impact recorded")
        elif a == "unknowns":
            body = f"{_plural(t.get('unknowns', 0), 'thing')} TIA could not fully check, those that limit the report first"
        else:
            body = (f"{_plural(t.get('findings', 0), 'finding')}" + (f", {t['need_attention']} need attention" if t.get("need_attention") else "")
                    + "; the ones that need attention come first. Ask \"which tests should I rerun?\" or \"what could not be checked?\"")
        return f"{head}: {body}." + self._shown(out)
