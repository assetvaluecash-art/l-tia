"""Questions about the landscape and about one repository or service, not about one component (docs/plans/CONSUMER-VALUE-PLAN.md A.12).

  landscape  "how many repositories are ingested?", "how many services / endpoints / tests?", "list all repositories",
             "what languages are used?"                                   -> one row per repository (or per language, or per item asked for)
  profile    "tell me about statement-service", "what does payments-service do?"
                                                                           -> what it exposes, stores and contains; which services it calls and
                                                                              which call it; its tests; how current its scan is
  contains   "which endpoints does statement-service have?", "list the tables of payments-service"
                                                                           -> the items of that kind inside it (it EXPOSES them; nobody "uses" them)
  freshness  "when was payments-service last scanned?", "is customer-portal up to date?"
                                                                           -> branch, commit, scan time, behind its branch or not
  file       "what is in ingestion-studio-job-hitl.openapi.yaml?", "which endpoints does payments.openapi.yaml document?"
                                                                           -> what the file defines; for a specification, the code endpoints
                                                                              it documents and the operations no code implements

Every count comes from the caller's own name index (only repositories they may read) and the API's repository and freshness views. No
model is involved.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Optional

from .retrieve import Found

SCOPES = ("landscape", "profile", "contains", "freshness", "file")
SPEC_SUFFIXES = (".yaml", ".yml", ".json")

LANGUAGES = {".py": "Python", ".java": "Java", ".kt": "Kotlin", ".kts": "Kotlin", ".go": "Go", ".cs": "C#", ".ts": "TypeScript", ".tsx": "TypeScript",
             ".js": "JavaScript", ".jsx": "JavaScript", ".mjs": "JavaScript", ".rb": "Ruby", ".php": "PHP", ".scala": "Scala", ".rs": "Rust",
             ".swift": "Swift", ".c": "C", ".cpp": "C++", ".cc": "C++", ".h": "C/C++", ".sql": "SQL", ".yaml": "YAML", ".yml": "YAML",
             ".json": "JSON", ".html": "HTML", ".vue": "Vue", ".dart": "Dart", ".ex": "Elixir", ".clj": "Clojure", ".groovy": "Groovy",
             ".proto": "Protobuf", ".graphql": "GraphQL", ".avsc": "Avro", ".xml": "XML"}
KIND_WORDS = {"endpoint": "endpoint", "listener": "event listener", "function": "function", "type": "class", "schema": "schema",
              "table": "table", "entity": "data entity", "topic": "topic", "service": "service", "test": "test", "page": "page"}
WANTED_TYPES = {"endpoint": ("endpoint", "listener"), "function": ("function",), "type": ("type",), "schema": ("schema",),
                "table": ("table", "entity"), "test": ("test",), "service": ("service",), "page": ("page",), "topic": ("topic",)}

_LANDSCAPE = re.compile(r"\bhow many\b|\b(?:list|show|which|what)(?: me)?(?: all)?(?: of)?(?: the)? (?:repos?|repositories|services|languages|"
                        r"technologies|tech stack|stack)\b|\bwhat (?:is|was|has been|have been) (?:ingested|scanned|analy[sz]ed|registered)\b"
                        r"|\boverview\b|\b(?:statistics|stats|size) of (?:the )?(?:landscape|code|system|graph)\b|\blanguages?\b", re.I)
_FRESH = re.compile(r"\b(?:last|latest|recently) (?:scanned|scan|synced|sync|updated|analy[sz]ed|ingested)\b"
                    r"|\bwhen (?:was|were|did) .{0,80}?(?:scanned|synced|updated|analy[sz]ed|ingested|scan|sync)\b"
                    r"|\b(?:is|are) .{0,80}? (?:up to date|current|stale|behind|fresh|outdated)\b|\bhow (?:old|fresh|current|recent) is\b", re.I)
_PROFILE = re.compile(r"\btell me (?:more )?about\b|\bwhat (?:does|do) \S+(?: service| repo(?:sitory)?)? do\b|\bdescribe\b"
                      r"|\b(?:overview|summary|profile) of\b|\bwhat(?:'s| is) (?:in|inside)\b|\bwhat is \S+(?: service| repo(?:sitory)?)?\s*\??$", re.I)
_CONTAINS = re.compile(r"\b(?:have|has|expose[sd]?|contains?|owns?|provides?|offers?|serves?|defines?|define[sd]|implements?|in it)\b", re.I)
_FILE_NAME = re.compile(r"[\w.@/-]+\.[A-Za-z][A-Za-z0-9]{0,7}\b")
_FILE_ASK = re.compile(r"\bdocument(?:s|ed)?\b|\bdescribed?\b|\b(?:list|show)\b|\bconnect(?:s|ed)?\b|\blinked\b", re.I)


def files_in(q: str, index) -> list:
    """The files of the code the caller can read that the question names: by path, by file name, or by the end of a file name
    ("openapi.yaml" names payments.openapi.yaml and orders-openapi.yaml)."""
    files = {f for e in index.entries for f in (e.file, e.spec_file) if f}
    for tok in _FILE_NAME.findall(q):
        t = tok.strip("./").lower()
        hits = sorted(f for f in files if f.lower() == t or f.lower().endswith("/" + t))
        if not hits and "/" not in t:
            hits = sorted(f for f in files if any(f.rsplit("/", 1)[-1].lower().endswith(sep + t) for sep in (".", "-", "_")))
        if hits:
            return hits
    return []


def asks_about_file(q: str) -> bool:
    return bool(_PROFILE.search(q) or _CONTAINS.search(q) or _FILE_ASK.search(q))


def subject_in(q: str, index) -> Optional[str]:
    """A repository or service the caller can read, named anywhere in the question (whole word, case ignored)."""
    names = {e.repo for e in index.entries if e.repo} | {e.service for e in index.entries if e.service}
    for n in sorted(names, key=len, reverse=True):
        if re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", q, re.I):
            return n
    return None


def scope_of(q: str, index, subject: Optional[str], wanted: Optional[str], names_code: bool) -> Optional[str]:
    """landscape | profile | contains | freshness | None. names_code: the question names a component exactly (then it is a component
    question, not a landscape one)."""
    if _FRESH.search(q):
        return "freshness"
    if subject and _PROFILE.search(q):
        return "profile"
    if subject and wanted and (_CONTAINS.search(q) or re.search(rf"\b(?:of|in|inside|within)\s+(?:the\s+)?{re.escape(subject)}", q, re.I)):
        return "contains"
    if not names_code and _LANDSCAPE.search(q):
        return "profile" if subject and not wanted else ("contains" if subject else "landscape")
    return None


def _in(e, subject: Optional[str]) -> bool:
    return subject is None or e.repo == subject or e.service == subject


def _lang(file: Optional[str]) -> Optional[str]:
    if not file or "." not in file.rsplit("/", 1)[-1]:
        return None
    return LANGUAGES.get("." + file.rsplit(".", 1)[-1].lower())


def _age(hours) -> str:
    if hours is None:
        return "never"
    return f"{max(1, round(hours * 60))} min ago" if hours < 1 else f"{round(hours)} h ago" if hours < 48 else f"{round(hours / 24)} days ago"


def _counts(index, subject: Optional[str] = None) -> tuple:
    kinds: Counter = Counter()
    files: dict = defaultdict(set)
    for e in index.entries:
        if not _in(e, subject):
            continue
        kinds[e.type] += 1
        lang = _lang(e.file)
        if lang and e.file:
            files[lang].add((e.repo, e.file))
    return kinds, {k: len(v) for k, v in sorted(files.items(), key=lambda kv: -len(kv[1]))}


def landscape(client, index, wanted: Optional[str], q: str) -> Found:
    inv = client.inventory()
    fresh = {r["repo"]: r for r in (inv.get("freshness") or {}).get("repositories") or []}
    repos = sorted(r["name"] for r in inv.get("repositories") or [])
    out = Found(ranked=True)
    kinds, langs = _counts(index)
    services = sorted({e.service for e in index.entries if e.service})
    total = {"component": "the whole landscape", "scope": "landscape", "repositories": len(repos), "services": len(services),
             "endpoints": kinds.get("endpoint", 0) + kinds.get("listener", 0), "functions": kinds.get("function", 0),
             "tests": kinds.get("test", 0), "tables": kinds.get("table", 0) + kinds.get("entity", 0), "languages": list(langs),
             "freshness": (inv.get("freshness") or {}).get("line")}
    if wanted and wanted in WANTED_TYPES:
        for e in sorted((e for e in index.entries if e.type in WANTED_TYPES[wanted]), key=lambda e: (e.repo or "", e.label)):
            out.answers.append({"name": e.label, "type": KIND_WORDS.get(e.type, e.type), "node": e.id, "repo": e.repo, "service": e.service,
                                "file": e.file, "line": e.line, "why": f"in {e.repo}" + (f" (service {e.service})" if e.service and e.service != e.repo else "")})
        total.update(asked=KIND_WORDS.get(wanted, wanted), count=len(out.answers))
    elif re.search(r"\blanguages?\b|\btechnolog|\bstack\b", q, re.I):
        for lang, n in langs.items():
            where = sorted({r for r, _ in _files_of(index, lang)})
            out.answers.append({"name": lang, "type": "language", "node": None, "repo": None, "why": f"{n} file(s) in {', '.join(where)}"})
        total["asked"] = "languages"
    else:
        for name in repos:
            k, lg = _counts(index, name)
            f = fresh.get(name) or {}
            svc = sorted({e.service for e in index.entries if e.repo == name and e.service})
            why = (f"service {', '.join(svc) or name}; {k.get('endpoint', 0) + k.get('listener', 0)} endpoint(s), {k.get('function', 0)} function(s), "
                   f"{k.get('test', 0)} test(s)" + (f"; {', '.join(lg)}" if lg else "") + f"; scanned {_age(f.get('age_hours'))}"
                   + (f" at {f['commit'][:7]}" if f.get("commit") else "") + ("; behind its branch" if f.get("behind") else "")
                   + ("; the last scan failed" if f.get("scan_status") == "failed" else ""))
            out.answers.append({"name": name, "type": "repository", "node": None, "repo": name, "why": why})
        total["asked"] = "repositories"
    out.totals.append(total)
    return out


def _files_of(index, lang: str) -> set:
    return {(e.repo, e.file) for e in index.entries if e.file and _lang(e.file) == lang}


def profile(client, index, subject: str) -> Found:
    """One repository or service as a whole: what it exposes and stores, what it calls and what calls it, its tests, its scan."""
    out = Found(ranked=True)
    kinds, langs = _counts(index, subject)
    for t in ("endpoint", "listener", "page", "table", "entity", "topic"):
        for e in sorted((e for e in index.entries if _in(e, subject) and e.type == t), key=lambda e: e.label):
            out.answers.append({"name": e.label, "type": KIND_WORDS.get(t, t), "node": e.id, "repo": e.repo, "service": e.service, "file": e.file,
                                "line": e.line, "why": f"{'exposed' if t in ('endpoint', 'listener', 'page') else 'kept'} by {subject}"})
    calls, called_by = set(), set()
    svc = next((e for e in index.entries if e.type == "service" and (e.name == subject or e.repo == subject)), None)
    if svc is not None:
        for q, dest in (("dependencies", calls), ("consumers", called_by)):
            try:
                r = client.graph_query(q, svc.id, None, 200)
            except Exception:                                      # noqa: BLE001 - a profile without the call lists is still useful
                continue
            dest |= set(((r.get("results") or {}).get("services")) or [])
    fresh = next((r for r in (client.inventory().get("freshness") or {}).get("repositories") or [] if r["repo"] == subject), None) or {}
    out.totals.append({"component": subject, "scope": "profile", "endpoints": kinds.get("endpoint", 0) + kinds.get("listener", 0),
                       "pages": kinds.get("page", 0), "functions": kinds.get("function", 0), "classes": kinds.get("type", 0),
                       "tables": kinds.get("table", 0) + kinds.get("entity", 0), "tests": kinds.get("test", 0), "languages": list(langs),
                       "calls": sorted(calls - {subject}), "called_by": sorted(called_by - {subject}), "scanned": _age(fresh.get("age_hours")),
                       "commit": (fresh.get("commit") or "")[:7] or None, "behind": bool(fresh.get("behind"))})
    return out


def contains(index, subject: str, wanted: str) -> Found:
    out = Found(ranked=True)
    types = WANTED_TYPES.get(wanted, (wanted,))
    for e in sorted((e for e in index.entries if _in(e, subject) and e.type in types), key=lambda e: e.label):
        out.answers.append({"name": e.label, "type": KIND_WORDS.get(e.type, e.type), "node": e.id, "repo": e.repo, "service": e.service,
                            "file": e.file, "line": e.line, "why": f"in {subject}"})
    out.totals.append({"component": subject, "scope": "contains", "asked": KIND_WORDS.get(wanted, wanted), "count": len(out.answers)})
    return out


def doc_lines(e) -> list:
    """What the specification says about an endpoint, as the lines shown under its answer."""
    return ([f"Summary: {e.summary}"] if e.summary else []) + ([f"Description: {e.description}"] if e.description else []) \
        + ([f"Tags: {', '.join(e.tags)}"] if e.tags else []) + ([f"operationId: {e.operation_id}"] if e.operation_id else [])


def in_file(index, path: str) -> Found:
    """What one file defines; for a specification also the code endpoints it documents and the operations no code implements."""
    out = Found(ranked=True)
    spec = path.lower().endswith(SPEC_SUFFIXES)
    documented = sorted((e for e in index.entries if e.spec_file == path and e.file != path), key=lambda e: (e.label, e.repo or ""))
    for e in documented:
        out.answers.append({"name": e.label, "type": "endpoint", "node": e.id, "repo": e.repo, "service": e.service, "file": e.file,
                            "line": e.line, "why": f"documented in {path}; implemented in {e.file}:{e.line}",
                            **({"text": doc_lines(e)} if doc_lines(e) else {})})
    defined = sorted((e for e in index.entries if e.file == path), key=lambda e: (e.type != "endpoint", e.type, e.label))
    spec_only = 0
    for e in defined:
        only = spec and e.type == "endpoint"
        spec_only += only
        out.answers.append({"name": e.label, "type": KIND_WORDS.get(e.type, e.type), "node": e.id, "repo": e.repo, "service": e.service,
                            "file": e.file, "line": e.line,
                            "why": "documented here, but TIA finds no code that implements it" if only else f"defined in {path}",
                            **({"text": doc_lines(e)} if doc_lines(e) else {})})
    kinds = Counter(e.type for e in defined if not (spec and e.type == "endpoint"))
    out.totals.append({"component": path, "scope": "file", "documented": len(documented), "spec_only": spec_only,
                       "defined": {KIND_WORDS.get(t, t): n for t, n in kinds.most_common()}})
    return out


def files_named(index, paths: list, asked: str) -> Found:
    """Several files match the name asked: one row per file, with what it holds; asking about one of them gives its contents."""
    out = Found(ranked=True)
    for p in paths:
        t = in_file(index, p).totals[0]
        bits = ([f"documents {t['documented']} endpoint(s) the code implements"] if t["documented"] else []) \
            + ([f"lists {t['spec_only']} endpoint(s) no code implements"] if t["spec_only"] else []) \
            + [f"{n} {k}(s)" for k, n in t["defined"].items()]
        repo = next((e.repo for e in index.entries if p in (e.file, e.spec_file)), None)
        out.answers.append({"name": p, "type": "file", "node": None, "repo": repo, "file": p, "line": None,
                            "why": "; ".join(bits) or "nothing TIA recognised"})
    out.totals.append({"component": asked, "scope": "files", "count": len(paths)})
    return out


def freshness(client, subject: Optional[str]) -> Found:
    out = Found(ranked=True)
    f = client.inventory().get("freshness") or {}
    for r in f.get("repositories") or []:
        if subject and r["repo"] != subject:
            continue
        out.answers.append({"name": r["repo"], "type": "repository", "node": None, "repo": r["repo"],
                            "why": (f"branch {r.get('branch') or 'default'}, commit {r.get('commit') or 'none'}, scanned {_age(r.get('age_hours'))}"
                                    + (f" ({r['scanned_at']})" if r.get("scanned_at") else "")
                                    + (f"; behind: the branch is at {r['remote_commit']}" if r.get("behind") else "")
                                    + ("; the last scan failed" if r.get("scan_status") == "failed" else "")
                                    + ("; never scanned" if r.get("scan_status") == "never" else ""))})
    out.totals.append({"component": subject or "the whole landscape", "scope": "freshness", "line": f.get("line"), "complete": f.get("complete")})
    return out
