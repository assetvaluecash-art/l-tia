"""The name index: every component of the graph a question may name, with the words of its name and of its file path.

Built from TIA's graph view at function level (the most detailed one), which the caller is allowed to read, and kept until the graph
version changes. The view is capped at 5000 nodes a call: when it is cut, the index is built repository by repository, and a
repository that is still cut is reported as incomplete rather than silently searched in part.
"""
from __future__ import annotations

import math
import threading
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from typing import Optional

from .text import STOP, norm_route, similarity, split_identifier, stem

VIEW_LIMIT = 5000
NOT_NAMEABLE = ("callsite", "unresolved")          # a call site has a position, not a name
UNKNOWN_WEIGHT = math.log(21)                      # the weight of a word found in one name in twenty
TYPE_ORDER = {"endpoint": 0, "listener": 0, "function": 1, "type": 2, "schema": 3, "table": 4, "entity": 4, "topic": 4,
              "service": 5, "test": 6}


@dataclass(frozen=True)
class Entry:
    id: str
    type: str
    label: str               # as TIA shows it: "get_job_client", "DocumentParser.parse_file", "GET /jobs/{}", "class Timer"
    name: str                # the simple name: "parse_file", "Timer"; for an endpoint its label
    qualname: str            # "DocumentParser.parse_file"; equal to name when there is no qualifier
    repo: Optional[str]
    service: Optional[str]
    file: Optional[str]
    line: Optional[int]
    name_words: tuple        # stems of the simple name (an endpoint: of its route)
    qual_words: tuple        # stems of the qualifier (the class; an endpoint: its HTTP method)
    path_words: tuple        # stems of the file path
    method: Optional[str] = None
    route: Optional[str] = None
    spec_file: Optional[str] = None  # an endpoint: the specification that documents it
    summary: Optional[str] = None    # an endpoint: what its documentation says, shown with the answer
    description: Optional[str] = None
    tags: tuple = ()
    operation_id: Optional[str] = None

    def public(self) -> dict:
        return {"node": self.id, "type": self.type, "name": self.label, "repo": self.repo, "file": self.file, "line": self.line}


def _stems(words) -> tuple:
    out = []
    for w in words:
        s = stem(w)
        if s and s not in out:
            out.append(s)
    return tuple(out)


def entry_of(node: dict) -> Optional[Entry]:
    t = node.get("type")
    nid = node.get("id")
    if not nid or not t or t in NOT_NAMEABLE:
        return None
    label = str(node.get("label") or nid)
    method = route = None
    if t == "endpoint" and " " in label:
        method, route = label.split(" ", 1)
        method, route = method.upper(), norm_route(route)
        name = qualname = label
        name_words, qual_words = _stems(split_identifier(route)), (method.lower(),)
    else:
        qualname = label[6:] if t == "type" and label.startswith("class ") else label
        if "::" in nid and nid.split("::", 1)[1].split(".")[-1] == qualname.split(".")[-1]:
            qualname = nid.split("::", 1)[1]                       # a test's label is its simple name: the class is in its id
        qualifier, _, name = qualname.rpartition(".")
        words = split_identifier(name)
        # words a question never carries as a name ("with", "from"; "test" in a test's name) are not held against the name
        words = [w for w in words if w not in STOP and not (t == "test" and w in ("test", "tests"))] or words
        name_words, qual_words = _stems(words), _stems(split_identifier(qualifier))
    file = node.get("file")
    path = file.rsplit(".", 1)[0] if file and "." in file.rsplit("/", 1)[-1] else (file or "")
    return Entry(id=nid, type=t, label=label, name=name, qualname=qualname, repo=node.get("repo"), service=node.get("service"),
                 file=file, line=node.get("line"), name_words=name_words, qual_words=tuple(w for w in qual_words if w not in name_words),
                 path_words=tuple(w for w in _stems(split_identifier(path)) if w not in name_words), method=method, route=route,
                 spec_file=node.get("spec_file"), summary=node.get("summary"), description=node.get("description"),
                 tags=tuple(node.get("tags") or ()), operation_id=node.get("operation_id"))


@dataclass
class NameIndex:
    entries: list
    graph_version: Optional[str]
    notes: list = field(default_factory=list)          # what a user must know about the index (an incomplete repository)
    cache: dict = field(default_factory=dict)          # other per-graph-version lookups (declared routes of entry points)

    def __post_init__(self):
        self.by_id = {e.id: e for e in self.entries}
        n = max(len(self.entries), 1)
        df, pdf = Counter(), Counter()
        for e in self.entries:
            df.update(set(e.name_words) | set(e.qual_words))
            pdf.update(set(e.path_words))
        self.idf = {w: math.log(1 + n / c) for w, c in df.items()}
        self.path_idf = {w: math.log(1 + n / c) for w, c in pdf.items()}
        self._weights: dict = {}

    def known(self, word: str) -> bool:
        """Does any name or path in the code have this word (or one that starts like it)?"""
        return self.weight(word, strict=True) is not None

    def weight(self, word: str, strict: bool = False):
        """How much a question word counts: rare words in the code count more. A word the code does not have counts like a
        common one (UNKNOWN_WEIGHT: it may be an English word that says nothing, or a term the code names differently; either
        way the answer says the word was not found), or None when `strict`."""
        if word not in self._weights:
            w = self.idf.get(word) or self.path_idf.get(word)
            if w is None:
                near = [v for k, v in self.idf.items() if similarity(word, k)] or [v for k, v in self.path_idf.items() if similarity(word, k)]
                w = max(near) if near else None
            self._weights[word] = w
        w = self._weights[word]
        return w if strict or w is not None else UNKNOWN_WEIGHT


def _nodes(view: dict) -> list:
    return [e for e in (entry_of(n) for n in view.get("nodes") or []) if e]


def build_index(client, repository: Optional[str] = None, version: Optional[str] = None) -> NameIndex:
    version = version or client.graph_head()
    view = client.graph_view("function", repos=repository, limit=VIEW_LIMIT)
    notes: list = []
    if not (view.get("stats") or {}).get("truncated"):
        return NameIndex(_nodes(view), version, notes)
    if repository:
        s = view["stats"]
        notes.append(f"The name index of repository {repository} is incomplete ({s.get('nodes')} of {s.get('total_nodes')} components): "
                     "a name missing from it cannot be found. Name the component exactly, or ask TIA directly.")
        return NameIndex(_nodes(view), version, notes)
    repos = sorted({n.get("repo") for n in client.graph_view("service", limit=VIEW_LIMIT).get("nodes") or []
                    if n.get("type") == "service" and n.get("repo")})
    seen: dict = {}
    for repo in repos:
        v = client.graph_view("function", repos=repo, limit=VIEW_LIMIT)
        for e in _nodes(v):
            seen.setdefault(e.id, e)
        s = v.get("stats") or {}
        if s.get("truncated"):
            notes.append(f"The name index of repository {repo} is incomplete ({s.get('nodes')} of {s.get('total_nodes')} components): "
                         "a name missing from it cannot be found. Name the component exactly, or narrow the question to a repository.")
    return NameIndex(list(seen.values()), version, notes)


class IndexCache:
    """One index per (server, caller, repository), rebuilt when TIA's graph version changes. The caller is part of the key because
    two callers may be allowed to read different repositories."""

    def __init__(self, size: int = 16):
        self._size = size
        self._items: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

    def get(self, client, repository: Optional[str] = None) -> NameIndex:
        key = (client.fingerprint, repository or "")
        head = client.graph_head()
        with self._lock:
            hit = self._items.get(key)
            if hit is not None and hit.graph_version == head:
                self._items.move_to_end(key)
                return hit
        built = build_index(client, repository, head)
        with self._lock:
            self._items[key] = built
            self._items.move_to_end(key)
            while len(self._items) > self._size:
                self._items.popitem(last=False)
        return built
