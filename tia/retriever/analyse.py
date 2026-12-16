"""Step 1 of the retriever (docs/plans/RETRIEVER-PLAN.md 7.2 and 10.2): a message -> clauses -> parts. Phrase rules only; no model.

A clause is a question as written (at most MAX_CLAUSES). Each clause gives one or more parts: one per intent and per target set. This
module reads, per clause: the intent (the catalogue's 43, most specific rule first, Ask TIA's own rules last), the shape the question asks
for (list unless "how many" asks for a count or "does / is / are" for a yes or no), the changes it names (pull requests, commits), the
services and repositories it names, endpoints written as METHOD /path, and filters. Component names are resolved later (resolve step),
against the name index of what the caller may read.
"""
from __future__ import annotations

import re
from typing import Optional

from ..chat import planner
from ..chat.intent import EXPANDABLE, classify as chat_classify, classify_all
from ..kfrouter import COMMIT, ENDPOINT, PR
from .catalogue import INTENTS

MAX_CLAUSES = 4
MAX_PARTS = 8
_QWORD = r"(?:who|what|which|where|when|how|why|is|are|does|do|did|can|could|show|list|give|tell|find)"
_CUT = re.compile(rf"\s*;\s*|\?\s+(?=\S)|\s+(?:and|also|and also|then|plus)\s+(?={_QWORD}\b)", re.I)
_LIST = re.compile(r"(?:^|\s)(?:\(?\d{1,2}[).]|[-*•])\s+")


def clauses(message: str) -> tuple[list, list]:
    """-> (clauses, clauses not read because there were more than MAX_CLAUSES)."""
    q = " ".join(str(message or "").split())
    if len(_LIST.findall(q)) >= 2:                                    # "1) who owns X 2) its endpoints 3) its tests"
        items = [x.strip(" ,;") for x in _LIST.split(q) if x and x.strip(" ,;?")]
    else:
        items = [p.strip(" ,") for p in _CUT.split(q) if p and p.strip(" ,?")]
    items = items or [q]
    return items[:MAX_CLAUSES], items[MAX_CLAUSES:]


# ---- what a clause names ---------------------------------------------------------------------------------------------------------
def changes_in(text: str) -> list:
    """Pull requests and commits named exactly -> [{"kind": "pull_request", "number": 12, "said": "PR 12"} | {"kind": "commit", ...}]."""
    out = []
    for m in PR.finditer(text):
        n = int(m.group(1) or m.group(2))
        if not any(c.get("number") == n for c in out):
            out.append({"kind": "pull_request", "number": n, "said": m.group(0).strip()})
    for m in COMMIT.finditer(text):
        v = m.group(1)
        if re.search(r"[0-9]", v) and re.search(r"[a-f]", v):
            out.append({"kind": "commit", "revision": v.lower(), "said": v})
    return out


def names_in(text: str, names) -> list:
    """Known names (services, repositories) said as whole words, longest first, without overlaps -> [(name, said)]."""
    low = text.lower()
    taken, out = [], []
    for n in sorted({x for x in names if x}, key=len, reverse=True):
        for m in re.finditer(rf"(?<![\w./-]){re.escape(n.lower())}(?![\w/-])", low):
            if any(a < m.end() and m.start() < b for a, b in taken):
                continue
            taken.append((m.start(), m.end()))
            out.append((n, text[m.start():m.end()]))
            break
    return sorted(out, key=lambda x: low.find(x[1].lower()))


def endpoints_in(text: str) -> list:
    return [f"{m.group(1).upper()} {m.group(2)}" for m in ENDPOINT.finditer(text)]


def _clean(text: str) -> str:
    """Lower case without routes, so "GET /coverage" is a name and not a phrase."""
    return " ".join(t for t in text.lower().replace("?", " ").split() if "/" not in t)


# ---- intent rules (most specific first) -----------------------------------------------------------------------------------------
def _rx(p):
    return re.compile(p, re.I)


_PRS = r"(?:prs?|pull requests?|merge requests?|mrs?|changes)"
R = {
    "conflicts": _rx(r"\bconflict|\bclash|\bcollid|\bsame (?:files?|endpoints?|tables?|functions?|code|components?|config)"),
    "tests": _rx(r"\btests?\b|\brerun\b|\bregression\b"),
    "compare": _rx(r"\boverlap|\bdiffer|\bcompare|\bversus\b|\bvs\.?\b|\bboth\b|\bonly in\b|\bin common\b|\bshared? by\b"),
    "status": _rx(r"\banaly[sz]ed\b|\banaly[sz]is (?:status|done|finished|ready|up to date|running|failed)|\bstatus of\b|\bup to date\b"
                  r"|\bbeen analy[sz]ed\b|\bis .* ready\b|\bstill (?:running|being analy[sz]ed)"
                  r"|\bis (?:pr|pull request|mr|merge request) ?#?\d+ (?:merged|closed|open|still open|a draft)\b|\bwas (?:pr|pull request) ?#?\d+ merged\b"),
    "why": _rx(r"\bwhy\b"),
    "plan": _rx(r"\bwhat should (?:i|we|an agent|the agent|a tester|testers) (?:test|write|check|verify)|\btest plan\b|\bagent plan\b"
                r"|\bplan for\b|\bwhat to test\b"),
    "run_tests": _rx(r"\bwhich tests\b|\bwhat tests\b|\btests? (?:to|should|must|i should|we should) (?:run|rerun)|\brerun\b|\bregression tests?\b"
                     r"|\btests? (?:for|of)\b"),
    "risk": _rx(r"\brisk|\bdangerous\b|\bsafe to merge\b|\bblind spots?\b|\bcould not check\b|\bcan'?t check\b|\bcannot check\b"
                r"|\bnot able to check\b|\bconfidence\b|\bunknowns?\b"),
    "new_endpoints": _rx(r"\bnew (?:endpoints?|routes?|apis?)\b|\badd(?:s|ed|ing)? (?:any |new )?(?:endpoints?|routes?|apis?)\b"
                         r"|\b(?:endpoints?|routes?|apis?) (?:does|do|did) .* add\b"),
    "breaking": _rx(r"\bbreak|\bbroken\b|\bcontracts? change|\bincompatib"),
    "business": _rx(r"\bstor(?:y|ies)\b|\brequirements?\b|\bbusiness\b|\btest cases?\b|\bepics?\b"),
    "own": _rx(r"\bwho owns\b|\bowners?\b|\bowned by\b|\bwhich teams? owns?\b"),
    # what a change reaches, said in words (checked after every more specific change intent): a reading, not a fallback
    "impact": _rx(r"\breach(?:es|ed|ing)?\b|\bimpact(?:s|ed)?\b|\baffect(?:s|ed)?\b|\bblast radius\b|\bwhat (?:does|did|would|will) .* hit\b"),
    "teams": _rx(r"\bteams?\b|\bother services\b|\bwhich services\b|\bservices? (?:does|do|did) .* affect|\bconsumers?\b|\bdownstream\b"),
    "files": _rx(r"\bfiles?\b|\bwhat (?:did|does|do) .* change\b|\bwhat (?:was|is|got) changed\b|\bmodif|\bchang(?:e|es|ed) in\b"
                 r"|^(?:does|do|did) .* (?:change|modify|touch|remove|delete)\b"),
    "open": _rx(rf"\bopen {_PRS}|\b{_PRS} (?:are |that are |still )?open\b|\bwhat is open\b|\bwhat'?s open\b|\bpending {_PRS}|\bin flight\b"
                rf"|\b(?:list|show) (?:all |the )?{_PRS}\b|\b{_PRS} (?:in|on|for) |\b(?:merged|closed|draft) {_PRS}"),
    "touching": _rx(rf"\b{_PRS}\b.*\b(?:touch|chang|affect|reach|modif|hit|edit)|\b(?:anyone|anybody|someone) (?:else )?(?:changing|touching|editing)"),
    "links": _rx(r"\btalks? to\b|\bcommunicat|\bconnected\b|\bconnect\b|\bbetween\b|\blinks?\b|\bcalls? in\b|\buse in\b|\binteract"),
    "services_word": _rx(r"\bservices?\b"),
    "repos_word": _rx(r"\brepositor(?:y|ies)\b|\brepos?\b"),
    "uses_out": _rx(r"\b(?:does|do|did) .* (?:use|call|depend on|rely on|talk to|need)\b|\bdepend(?:s|encies)? of\b"),
    "uses_in": _rx(r"\b(?:use|uses|call|calls|depend on|depends on|rely on|consume|consumes)\b"),
    "card": _rx(r"\bhow (?:do|can|should) (?:i|we|you|one|an agent) (?:call|use|invoke|hit|request)\b|\brequest body\b|\bpayload\b"
                r"|\binputs?\b|\bparameters?\b|\bsign in\b|\bauth(?:entication|enticate|orization)?\b|\bwhat does .* (?:take|return|accept|expect|need|require)\b"
                r"|\bendpoint card\b|\bdescribe (?:the )?endpoint\b|\bresponses?\b|\bstatus codes?\b|\bexample request\b"),
    "endpoints_of": _rx(r"\bendpoints? (?:of|in|for|from)\b|\b(?:list|show|which|what) (?:the |all )?(?:endpoints?|routes?|apis?)\b"
                        r"|\b(?:endpoints?|routes?|apis?) (?:does|do) .* (?:have|expose|offer|serve)\b|\bexpose"),
    "spec": _rx(r"\bopen ?api\b|\bswagger\b|\bspec(?:ification)?s?\b|\bdocumented\b|\bundocumented\b"),
    "data": _rx(r"\bwho (?:reads?|writes?|updates?|inserts?|deletes? from)\b|\breads? from\b|\bwrites? (?:to|into)\b|\breaders?\b"
                r"|\bwriters?\b|\b(?:read|write)s? (?:the )?table\b|\btable\b"),
    "events": _rx(r"\bpublish|\bsubscrib|\btopics?\b|\bevents?\b|\bqueues?\b|\bmessages?\b|\bkafka\b"),
    "path": _rx(r"\bhow (?:does|do|can|could|would) .+ (?:reach|affect|get to|lead to|connect to)\b|\bpath (?:from|between)\b"
                r"|\bwhy (?:does|do|would) (?:a change to )?.+ (?:affect|reach|impact)\b"),
    "test_run": _rx(r"\bhow (?:do|can|should) (?:i|we|you) run\b|\brun (?:the )?test\b|\bcommand (?:to|for) run"),
    "describe": _rx(r"^(?:what|who) (?:is|are) (?!tested|covered|used|called|open|affected|not)\b|\btell me about\b|^describe\b"
                    r"|\bwhere (?:is|are) .+ (?:defined|declared|implemented)\b|\bexplain\b"),
    "front": _rx(r"\bfront ?ends?\b|\bui\b|\bscreens?\b|\bpages?\b|\bclients?\b|\bapps?\b|\bweb\b"),
    "untested": _rx(r"\buntested\b|\bno tests?\b|\bnot (?:been )?(?:tested|covered)\b|\bwithout (?:any )?tests?\b|\buncovered\b|\bmissing tests?\b"),
    "breaks_in": _rx(r"\b(?:breaks?|affected|impacted|broken)\b"),
}
_COUNT = _rx(r"\bhow many\b|\bnumber of\b|\bcount (?:of|the)\b|\bhow much\b")
_YES_NO = _rx(r"^(?:and |so |ok )?(?:does|do|did|is|are|was|were|can|could|has|have|will|would|should|any)\b")
_REFUSE = _rx(r"\bwhat (?:has |have |was |were |got )?changed\b|\brecent(?:ly)? chang(?:es?|ed)\b"
              r"|\b(?:last|latest|recent|my|our) (?:commit|pull request|pr|merge request|mr|release|deployment|diff|branch)s?\b")
_WRITE = _rx(r"^(?:please )?(?:delete|remove|drop|merge|approve|close|reopen|rename|create|deploy|push|revert)\b")


R["history_diff"] = _rx(r"\bwhat (?:has |have )?changed in the (?:landscape|graph|code ?base|architecture)\b|\bsince version \d+|"
                       r"\bbetween versions? \d+|\blandscape (?:changes|diff|history)\b|\bwhich versions?\b.*\bkept\b")
R["landscape_q"] = _rx(r"\bwhich (?:repositories|repos|services) (?:are|do you|does tia|have been)\b|\bhow many (?:repositories|repos|services)\b"
                      r"|\blist (?:all |the )?(?:repositories|repos|services)\b|\b(?:repositories|services) (?:are )?registered\b")
R["contains_q"] = _rx(r"\bwhich (?:repository|repo|service) (?:has|contains|holds|defines|owns the code of)\b|\bwhere does \S+ live\b")
R["profile_q"] = _rx(r"\bwhat(?: is|'s) in\b|\bwhat does (?:the )?\S+ (?:repository|repo|service) contain\b|\bdescribe (?:the )?(?:repository|repo)\b")
R["as_of"] = _rx(r"\b(?:a|an|one|two|three|\d+) (?:days?|weeks?|months?|hours?) ago\b|\b(?:at|in|as of) version \d+\b|\byesterday\b|"
                 r"\blast (?:week|month)\b")


def _pick(text: str, low: str, ctx: dict) -> tuple:
    """-> (intent, the words that decided it, how). ctx: counts of changes, services, repositories, endpoints, components said."""
    nch, nsv, nrp, nep = ctx["changes"], ctx["services"], ctx["repos"], ctx["endpoints"]

    def hit(name):
        m = R[name].search(ctx.get("bare", low) if name in ("services_word", "repos_word") else low)
        return m.group(0) if m else None

    if nch >= 2:
        for intent, rule in (("change_conflicts", "conflicts"), ("combined_tests", "tests"), ("compare_changes", "compare")):
            if hit(rule):
                return intent, hit(rule), "rule"
        return "compare_changes", None, "default"
    if nch == 1:
        for intent, rule in (("change_status", "status"), ("change_why", "why"), ("change_plan", "plan"), ("change_risk", "risk"),
                             ("change_new_endpoints", "new_endpoints"), ("business_impact", "business"), ("change_tests", "run_tests"),
                             ("change_breaking", "breaking"), ("owners", "own"), ("change_consumers", "teams"), ("change_files", "files"),
                             ("change_tests", "tests"), ("change_impact", "impact")):
            if hit(rule):
                return intent, hit(rule), "rule"
        return "change_impact", None, "default"
    if hit("touching"):
        return "changes_affecting", hit("touching"), "rule"
    if hit("open"):
        return "open_changes", hit("open"), "rule"
    if hit("history_diff"):
        return "landscape_diff", hit("history_diff"), "rule"
    if hit("landscape_q") and not nep:
        return "landscape", hit("landscape_q"), "rule"
    if hit("contains_q"):
        return "contains", hit("contains_q"), "rule"
    if hit("profile_q") and (nrp or nsv) and not ctx.get("components"):
        return "profile", hit("profile_q"), "rule"
    if hit("as_of") and (ctx.get("components") or nep) and not _REFUSE.search(low):
        return "as_of", hit("as_of"), "rule"
    if _REFUSE.search(low):
        return "refused", _REFUSE.search(low).group(0), "rule"
    if nsv >= 2 and (hit("links") or hit("uses_in") or hit("uses_out")):
        return "service_links", hit("links") or hit("uses_in") or hit("uses_out"), "rule"
    if hit("test_run"):
        return "test_run", hit("test_run"), "rule"
    if nep and hit("card") and not hit("front"):
        return "endpoint_card", hit("card"), "rule"
    if hit("spec") and (nrp or nsv or not nep):
        return "spec_check", hit("spec"), "rule"
    if (nsv or nrp) and hit("endpoints_of") and not nep and not ctx.get("components"):
        return "endpoints_of", hit("endpoints_of"), "rule"
    if nsv == 1 and hit("services_word") and (hit("uses_in") or hit("uses_out")):
        return "service_dependencies", hit("services_word"), "rule"
    if (nrp or nsv) and hit("repos_word") and (hit("uses_in") or hit("uses_out")) and not ctx.get("components"):
        return "repository_dependencies", hit("repos_word"), "rule"
    if nrp + nsv == 1 and hit("uses_out") and not ctx.get("components") and not nep:
        # "what does customer-portal depend on": a repository (or service) as a whole, not one component of it
        return ("repository_dependencies" if ctx.get("is_repo") else "service_dependencies"), hit("uses_out"), "rule"
    if hit("path") and ctx.get("components", 0) + nep >= 2:
        return "path", hit("path"), "rule"
    if hit("own"):
        return "owners", hit("own"), "rule"
    if hit("data") and not hit("events"):
        return "data_access", hit("data"), "rule"
    if hit("events") and re.search(r"\bpublish|\bsubscrib|\bconsum|\bwho\b|\blisten", low):
        return "events", hit("events"), "rule"
    if nep and hit("front") and (hit("uses_in") or re.search(r"\bwho\b|\bwhich\b", low)):
        return "api_consumers", hit("front"), "rule"
    if (nrp or nsv) and hit("breaks_in") and ctx.get("components", 0) + nep >= 1:
        return "cross_repo_impact", hit("breaks_in"), "rule"
    if hit("untested") and not ctx.get("components") and not nep and not R["uses_in"].search(low):
        return "untested", hit("untested"), "rule"
    if hit("describe") and not chat_classify(text)["how"] == "rule":
        return "describe", hit("describe"), "rule"
    c = chat_classify(text)
    if c["value"] == "change":
        return "refused", c["matched"], "rule"
    if c["value"] == "freshness" or re.search(r"\bfresh|\blast scann|\bwhen was .* scann|\bup to date\b", low):
        return "freshness", c.get("matched") or "scanned", "rule"
    return c["value"], c["matched"], c["how"]


def shape_of(intent: str, low: str) -> str:
    entry = INTENTS.get(intent)
    if entry is None:
        return "list"
    if "count" in entry["also"] and _COUNT.search(low):
        return "count"
    if "yes_no" in entry["also"] and _YES_NO.search(low):
        return "yes_no"
    return entry["shape"]


def filters_of(text: str, low: str, intent: str) -> list:
    out = list(planner.read(text)["filters"])
    if intent == "untested":
        out = [f for f in out if f["kind"] != "untested"]
    ep = re.search(r"\bentry[ -]?points?\b", low)
    if ep and intent in ("change_impact", "consumers", "cross_repo_impact"):
        out.append({"kind": "entry_point", "value": True, "said": ep.group(0)})
    m = re.search(r"\b(?:only |just )?(endpoints?|routes?|apis?|functions?|methods?|tables?|tests?)\b", low)
    if m and not ep and intent in ("consumers", "dependencies", "change_impact", "untested", "coverage", "cross_repo_impact", "hotspots", "owners"):
        word = m.group(1).rstrip("s")
        typ = {"endpoint": "endpoint", "route": "endpoint", "api": "endpoint", "function": "function", "method": "function",
               "table": "table", "test": "test"}.get(word)
        if typ:
            out.append({"kind": "type", "value": typ, "said": m.group(0)})
    if re.search(r"\bonly confirmed\b|\bconfirmed only\b", low):
        out.append({"kind": "evidence", "value": "exact", "said": "only confirmed"})
    if re.search(r"\bdirect(?:ly)?\b", low) and intent in ("consumers", "dependencies"):
        out.append({"kind": "depth", "value": 1, "said": "direct"})
    m = re.search(r"\btop (\d{1,3})\b", low)
    if m:
        out.append({"kind": "top", "value": int(m.group(1)), "said": m.group(0)})
    if re.search(r"\brisky\b|\brisk\b", low) and intent == "open_changes":
        out.append({"kind": "risky", "said": "risky"})
    return out


def read_clause(text: str, n: int, known_services, known_repos) -> list:
    """One clause -> its parts (before component resolution): [{"clause", "text", "intent", "intent_how", "matched", "shape",
    "changes", "services", "repos", "endpoints", "filters", "intent_given"?}]."""
    low = _clean(text)
    full = text.lower()
    chs = changes_in(text)
    svcs = names_in(text, known_services)
    repos = names_in(text, [r for r in known_repos if r.lower() not in {s.lower() for s, _ in svcs}])
    eps = endpoints_in(text)
    ctx = {"changes": len(chs), "services": len(svcs), "repos": len(repos), "endpoints": len(eps),
           "components": _component_words(text, chs, svcs, repos, eps),
           "is_repo": bool(repos) or any(s.lower() in {r.lower() for r in known_repos} for s, _ in svcs)}
    bare = low
    for _, said in svcs + repos:                       # "statement-service" is a name, not the word "service"
        bare = re.sub(re.escape(said.lower()), " x ", bare)
    ctx["bare"] = bare
    if _WRITE.search(low):
        intent, matched, how = "refused", _WRITE.search(low).group(0), "rule"
    else:
        intent, matched, how = _pick(text, full if ctx["changes"] else low, ctx)
    base = {"clause": n, "text": text, "changes": chs, "services": svcs, "repos": repos, "endpoints": eps}
    # several question types about the same thing: "show the users and tests of X" -> one part per type (10.2)
    if how != "default" and intent in EXPANDABLE and not planner.read(text)["filters"]:
        many = [i for i in classify_all(text) if i in EXPANDABLE]
        if len(many) > 1:
            return [{**base, "intent": i, "intent_how": "rule", "matched": None, "shape": shape_of(i, low), "filters": []} for i in many]
    if intent == "refused":
        return [{**base, "intent": "refused", "intent_how": how, "matched": matched, "shape": "list", "filters": []}]
    return [{**base, "intent": intent, "intent_how": how, "matched": matched, "shape": shape_of(intent, full),
             "filters": filters_of(text, low, intent)}]


_STOP = set("who what which where when how why is are was were does do did can could should would will show list give tell find me the a an "
            "of in on for to from by with and or it its it's this that these those all any some my our your their uses use used call calls "
            "called calling depend depends depending on rely relies tests test tested cover covers covered there have has had not no be been "
            "being about please i we you they them affect affected affects break breaks breaking reach reaches reached code component "
            "components endpoint endpoints function functions service services repository repositories repo repos changes change changed "
            "pr prs pull request requests merge mr open other else between talk talks connected link links each own owns owner owners "
            "team teams risky risk new add adds added should run rerun write read reads writes table tables topic topic events event "
            "describe explain defined where step by flow most shared happen happens up date analysed analyzed status if many much number "
            "count exist exists expose exposes offer offers serve serves list lists listed show shown give given anything something "
            "everything right now currently today ever still yet also just only both".split())


def _component_words(text: str, chs, svcs, repos, eps) -> int:
    """Roughly how many component names a clause holds (words that are not question words, services, repositories or changes): enough
    to tell "how does A reach B" (two) from "how does A work" (one)."""
    t = text
    for c in chs:
        t = t.replace(c["said"], " ")
    for _, said in svcs + repos:
        t = re.sub(re.escape(said), " ", t, flags=re.I)
    for e in eps:
        t = t.replace(e, " ")
    t = re.sub(r"\b(?:GET|POST|PUT|PATCH|DELETE)\s+/\S*", " ", t)
    words = [w for w in re.findall(r"[A-Za-z_][\w.]*", t) if w.lower() not in _STOP and len(w) > 2]
    code_like = [w for w in words if "_" in w or "." in w or re.search(r"[a-z][A-Z]", w)]
    return len(code_like) or (1 if words else 0)


_IT = re.compile(r"\b(?:for|of|in|by|on|about) it\b", re.I)
_ROWS_WORD = re.compile(r"\b(?:those|these|them|they)\b", re.I)
_BOTH = re.compile(r"\s*\b(?:for |of |in |to )?(?:both(?: of them)?|either of them|each of them|all of them|those (?:prs|pull requests|changes))\b", re.I)


def analyse(message: str, known_services=(), known_repos=(), given_intent: Optional[str] = None) -> dict:
    """-> {"parts": [...], "unread": [clauses not read]}: at most MAX_PARTS parts."""
    cls, unread = clauses(message)
    parts = []
    prev_changes: list = []
    for n, text in enumerate(cls, 1):
        if prev_changes and len(prev_changes) >= 2 and not changes_in(text) and _BOTH.search(text):
            # "compare PR 7 and PR 8; which tests should I run for both?": "both" are the earlier clause's changes
            text = f"{_BOTH.sub('', text).rstrip(' ?')} for {' and '.join(c['said'] for c in prev_changes)}?"
        elif len(prev_changes) == 1 and not changes_in(text) and _IT.search(text) and not _ROWS_WORD.search(text):
            # "what does PR 45 reach, and which tests should I run for it?": "it" is the change ("those" stays the rows above)
            text = _IT.sub(lambda m: m.group(0).replace("it", prev_changes[0]["said"]).replace("its", prev_changes[0]["said"] + "'s"), text, count=1)
        got = read_clause(text, n, known_services, known_repos)
        prev_changes = changes_in(text) or prev_changes
        if given_intent and given_intent in INTENTS and len(cls) == 1:
            low = text.lower()
            got = [{**got[0], "intent": given_intent, "intent_how": "given", "matched": None, "shape": shape_of(given_intent, low),
                    "filters": filters_of(text, _clean(text), given_intent)}]
        parts += got
    over = parts[MAX_PARTS:]
    return {"parts": parts[:MAX_PARTS], "unread": unread + [p["text"] for p in over if p["text"] not in unread]}
