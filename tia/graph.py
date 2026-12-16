"""In-memory typed dependency graph built from repository extracts."""
from __future__ import annotations

import functools
import re
from collections import defaultdict
from dataclasses import asdict

from .data import add_data_layer, add_sql_lineage
from .extract_python import STDLIB, module_name
from .graphschema import TRAVERSED_DST_TO_SRC, TRAVERSED_SRC_TO_DST
from .graphstructure import add_structure
from .models import CONTRACT_CONFIRMED, INFERRED, SOURCE_CONFIRMED, Edge, RepoExtract
from .pymodules import NAMING_MAX, nearest
from .resolve import resolve_consumers

# Relationships whose destination change affects the source (caller / subclass / reader), and the reverse: both from the graph schema
# (tia.graphschema, docs/GRAPH-SCHEMA.md), which is the one place a relationship's impact direction is decided.
_IMPACT_DST = TRAVERSED_DST_TO_SRC
_IMPACT_SRC = TRAVERSED_SRC_TO_DST


# a call linked by its name alone links to every function of that name: past this many it would link everything, so it links nothing
AMBIGUOUS_MAX = 8

# A call or a base class linked by name reaches only code of the caller's own language family: a TypeScript `set.has(x)` is not a Python
# method `has`, and Python's built-in `str(x)` is not a TypeScript function named `str`. Code in two languages talks over HTTP, gRPC,
# events or a database, which have their own relationships. Languages that call each other directly share a family. Found on Sentry
# (Python and TypeScript in one repository): a nine-line change reached 30,000 functions, half of them through such links.
_FAMILY = {"py": "py", "pyi": "py", "pyx": "py",
           "ts": "js", "tsx": "js", "js": "js", "jsx": "js", "mjs": "js", "cjs": "js", "mts": "js", "cts": "js", "vue": "js", "svelte": "js",
           "java": "jvm", "kt": "jvm", "kts": "jvm", "scala": "jvm", "groovy": "jvm",
           "c": "c", "h": "c", "cc": "c", "cpp": "c", "cxx": "c", "hpp": "c", "hh": "c", "hxx": "c", "m": "c", "mm": "c"}


@functools.lru_cache(maxsize=131072)
def language_family(path: str) -> str:
    """The language family of a source file (see _FAMILY); a language not listed is its own family (its extension)."""
    base = (path or "").rsplit("/", 1)[-1]
    ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    return _FAMILY.get(ext, ext)


# Methods of a language's own standard types (Java's Optional, Stream, Map, List, Object; Python's dict, list, str and loggers;
# JavaScript's Array, Map, Set, Promise, String). A call of one of these names on a receiver whose type TIA does not know is far more
# often the standard type's method than a repository method of the same name, so it is not linked by name: Keycloak's
# optional.isPresent() linked to Attribute.isPresent and map.entrySet() to a session mapping's entrySet, and one change reached 11,977
# functions. A call on this / self, on a declared type, or through an imported module is still linked.
STANDARD_METHODS = {
    "jvm": frozenset("""isPresent isEmpty ifPresent orElse orElseGet orElseThrow get getOrDefault map flatMap filter stream collect forEach
        toList toArray reduce findFirst findAny anyMatch allMatch noneMatch count sorted distinct limit skip peek min max entrySet keySet values
        size contains containsKey containsValue add addAll put putAll putIfAbsent remove removeIf clear iterator hasNext next getKey getValue
        equals hashCode toString compareTo length charAt substring trim startsWith endsWith split replace toLowerCase toUpperCase format
        valueOf of apply accept test join append build""".split()),
    "py": frozenset("""get items keys values pop popitem update setdefault append extend insert remove clear copy sort reverse index count
        add discard join split rsplit strip lstrip rstrip format startswith endswith lower upper replace encode decode read readline write
        close hexdigest digest debug info warning error exception critical""".split()),
    "js": frozenset("""map filter forEach reduce find findIndex some every includes indexOf push pop shift unshift slice splice concat join
        sort keys values entries has get set delete clear add then catch finally toString trim split replace startsWith endsWith
        toLowerCase toUpperCase json text""".split()),
}


# the files a relative JavaScript / TypeScript import can name: the path with a script extension, or the folder's index
_JS_MODULE_FILES = tuple(x + e for x in ("", "/index") for e in (".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts", ".cjs"))


def standard_method(name: str, path: str) -> bool:
    return name in STANDARD_METHODS.get(language_family(path), ())


def same_family(cands: list, path: str) -> list:
    """The candidates written in the language family of `path` (none when it has none: another language's function is not called)."""
    fam = language_family(path)
    return [c for c in cands if language_family(c.file) == fam]


@functools.lru_cache(maxsize=65536)
def _op_norm(name: str) -> str:
    """An operation id as a generated client names it: retrieveAll_1 -> retrieveall1 (case and separators are not significant)."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _structural(path: str) -> bool:
    from .lang.generic import EXTENSIONS
    return path.lower().endswith(EXTENSIONS)


def _file_stem(path: str) -> str:
    return path.rsplit("/", 1)[-1].split(".", 1)[0].lower()


def _test_stem(path: str) -> str:
    """order_test.rb, order_spec.rb, test_order.rb, OrderTest.php, OrderTests.swift, order.test.lua -> order"""
    base = path.rsplit("/", 1)[-1]
    stem = base.split(".", 1)[0]
    stem = re.sub(r"^test_|_(test|spec|tests)$|(Test|Tests|Spec)$", "", stem)
    return stem.lower()


def _path_matches(template: str, concrete: str) -> bool:
    """Endpoint template ('/a/{}/b') vs a test's concrete or templated path ('/a/123/b')."""
    ta, tb = template.strip("/").split("/"), concrete.strip("/").split("/")
    return len(ta) == len(tb) and all(x == y or x == "{}" or y == "{}" for x, y in zip(ta, tb))


class Graph:
    def __init__(self):
        self.nodes: dict[str, dict] = {}
        self.edges: list[Edge] = []
        self._impact: dict[str, list] = defaultdict(list)
        self._deps: dict[str, list] = defaultdict(list)     # the reverse of _impact: what a node depends on
        self._sorted: dict = {}                             # impacted_by's sorted lists (a traversal asks for each node more than once)
        self.unresolved: list[dict] = []
        self.resolution_stats: dict = {}
        self.ambiguous_calls = 0
        self.ambiguous_dropped = 0                  # calls whose name matches more than AMBIGUOUS_MAX functions: not linked
        self.sql_unresolved: list[dict] = []        # procedure calls that match no analysed definition (FR-041)
        # tests whose file name (test_api.py) matched several equally near modules: not linked by name (plan C2)
        self.naming_ambiguous: list[dict] = []

    def add_node(self, nid: str, **attrs):
        self.nodes[nid] = attrs

    def add_edge(self, e: Edge):
        self.edges.append(e)
        # impact direction (who is affected when `key` changes)
        if e.rel in _IMPACT_SRC:  # handler change -> endpoint; producer change -> the topic it publishes to
            self._impact[e.src].append((e.dst, e))
            self._deps[e.dst].append((e.src, e))
            self._sorted.pop(e.src, None)
        elif e.rel in _IMPACT_DST:
            self._impact[e.dst].append((e.src, e))     # table/column -> entity -> function: who is affected by a data change
            self._deps[e.src].append((e.dst, e))
            self._sorted.pop(e.dst, None)
        # EXPOSES / MIGRATES and the use-case structure (screens, fields, rules) are not traversed

    def impacted_by(self, nid: str):
        got = self._sorted.get(nid)
        if got is None:
            got = self._sorted[nid] = sorted(self._impact.get(nid, []), key=lambda t: (t[0], t[1].rel))
        return got

    def depends_on(self, nid: str):
        """What a change to these nodes would reach `nid` through (the reverse of impacted_by)."""
        return sorted(self._deps.get(nid, []), key=lambda t: (t[0], t[1].rel))

    def to_dict(self) -> dict:
        # a plain dict per edge (dataclasses.asdict deep-copies every field: minutes for a 250,000-edge graph)
        edges = [{"src": e.src, "rel": e.rel, "dst": e.dst, "status": e.status, "strategy": e.strategy, "rule": e.rule, "evidence": e.evidence}
                 for e in self.edges]
        return {"nodes": self.nodes, "edges": edges, "unresolved": self.unresolved,
                "resolution_stats": self.resolution_stats, "ambiguous_calls": self.ambiguous_calls, "sql_unresolved": self.sql_unresolved,
                "ambiguous_dropped": self.ambiguous_dropped, "naming_ambiguous": self.naming_ambiguous}

    @staticmethod
    def from_dict(d: dict) -> "Graph":
        g = Graph()
        g.nodes = d["nodes"]
        # add_edge, inlined: a very large repository's graph has millions of edges
        edges, imp, deps, to_dst, to_src = g.edges, g._impact, g._deps, _IMPACT_SRC, _IMPACT_DST
        for x in d["edges"]:
            e = Edge(x["src"], x["rel"], x["dst"], x["status"], x.get("strategy"), x.get("rule"), x.get("evidence", {}))
            edges.append(e)
            r = e.rel
            if r in to_dst:
                imp[e.src].append((e.dst, e))
                deps[e.dst].append((e.src, e))
            elif r in to_src:
                imp[e.dst].append((e.src, e))
                deps[e.src].append((e.dst, e))
        g.unresolved, g.resolution_stats, g.ambiguous_calls = d["unresolved"], d["resolution_stats"], d["ambiguous_calls"]
        g.sql_unresolved = d.get("sql_unresolved", [])
        g.ambiguous_dropped = d.get("ambiguous_dropped", 0)
        g.naming_ambiguous = d.get("naming_ambiguous", [])
        return g


def add_events(g, extracts: dict):
    """Topics (global: one Kafka topic name is one node), producers, consumers (listener nodes, like outbound call sites) and the
    schema each topic carries (FR-019)."""
    def topic(t):
        nid = f"topic:{t}"
        if nid not in g.nodes:
            g.add_node(nid, type="topic", repo=None, service=None, file=None, line=None, name=t)
        return nid
    for repo, ex in extracts.items():
        ev = lambda file, line: {"repo": repo, "file": file, "line": line, "commit": ex.commit}
        for e in ex.events:
            t = topic(e["topic"])
            status, strat = (CONTRACT_CONFIRMED, "E2") if e.get("declared") else (SOURCE_CONFIRMED, "E1")
            if e["kind"] == "produces":
                src = e["function_id"] or f"svc:{ex.service}"
                g.add_edge(Edge(src, "PUBLISHES", t, status, strat, None, ev(e["file"], e["line"])))
            else:
                lid = f"{repo}:{e['file']}:{e['line']}:consumes:{e['topic']}"
                g.add_node(lid, type="listener", repo=repo, service=ex.service, file=e["file"], line=e["line"], name=f"{e['via']} {e['topic']}")
                g.add_edge(Edge(lid, "CONSUMES_EVENT", t, status, strat, None, ev(e["file"], e["line"])))
                if e["function_id"] and (g.nodes.get(e["function_id"]) or {}).get("type") == "function":
                    g.add_edge(Edge(e["function_id"], "ISSUES", lid, SOURCE_CONFIRMED, "extract", None, ev(e["file"], e["line"])))
        for s in ex.event_schemas:
            g.add_node(s["id"], type="event_schema", repo=repo, service=ex.service, file=s["file"], line=s["line"], name=s["name"])
            if s.get("topic"):
                inferred = s.get("topic_source") == "file_name"
                g.add_edge(Edge(topic(s["topic"]), "USES_SCHEMA", s["id"], INFERRED if inferred else CONTRACT_CONFIRMED,
                                f"schema-{s.get('topic_source')}", "INF-SCHEMA-FILE-NAME" if inferred else None, ev(s["file"], s["line"])))


def build_graph(extracts: dict[str, RepoExtract], strip_prefixes: tuple = (),
                test_naming: bool = True) -> Graph:
    g = Graph()
    fn_by_repo_name: dict[str, dict[str, list]] = {}
    for repo, ex in extracts.items():
        for svc in ex.services():                     # one service per repository, or one per service folder of a monorepo
            g.add_node(f"svc:{svc}", type="service", repo=repo, service=svc)
        by_name = defaultdict(list)
        for f in ex.functions:
            g.add_node(f.id, type="function", repo=repo, service=ex.service_of(f.file), file=f.file,
                       line=f.line, name=f.qualname)
            by_name[f.qualname.split(".")[-1]].append(f)
        fn_by_repo_name[repo] = by_name
        for tdecl in ex.types:
            node = g.nodes.get(tdecl.id)
            if node is not None and node.get("type") == "function":
                # a Django view class is the function of its configuration (tia.extract_django): one node, which stays a function (tests,
                # calls and endpoints link to it) and INHERITS from its bases. Relabelled a type, 3,797 of Sentry's edges broke the schema.
                node["kind"] = tdecl.kind
                continue
            g.add_node(tdecl.id, type="type", repo=repo, service=tdecl.service, file=tdecl.file,
                       line=tdecl.line, name=tdecl.name, kind=tdecl.kind)
        for s in ex.schemas:
            g.add_node(s.id, type="schema", repo=repo, service=s.service, file=s.file, line=s.line, name=s.name)
        for e in ex.endpoints:
            g.add_node(e.id, type="endpoint", repo=repo, service=e.service, file=e.file, line=e.line,
                       method=e.method, path=e.norm_path, route=e.path, **({"spec_file": e.spec_file} if e.spec_file else {}))
        for c in ex.callsites:
            g.add_node(c.id, type="callsite", repo=repo, service=c.service, file=c.file, line=c.line,
                       **({"client_pkg": c.client_pkg, "client_attr": c.client_attr} if c.client_pkg else {}),
                       **({"handles_statuses": list(c.handles_statuses)} if getattr(c, "handles_statuses", None) else {}))
        for t in ex.tests:
            g.add_node(t.id, type="test", repo=repo, service=ex.service_of(t.file), file=t.file, line=t.line, name=t.name)

    # OpenAPI operation ids: per repository, and landscape-wide (None) for a test using another service's generated client
    op_index: dict = {None: defaultdict(list)}
    for repo, ex in extracts.items():
        per = op_index.setdefault(repo, defaultdict(list))
        for e in ex.endpoints:
            if e.operation and len(_op_norm(e.operation)) >= 6:      # short names (get, list) are not distinctive
                per[_op_norm(e.operation)].append(e)
                op_index[None][_op_norm(e.operation)].append(e)
    for repo, ex in extracts.items():
        ev = lambda file, line: {"repo": repo, "file": file, "line": line, "commit": ex.commit}
        by_name = fn_by_repo_name[repo]
        types_by_name = defaultdict(list)
        for tdecl in ex.types:
            types_by_name[tdecl.name].append(tdecl)
        schema_ids = {s.name: s.id for s in ex.schemas}
        for e in ex.endpoints:
            g.add_edge(Edge(f"svc:{e.service}", "EXPOSES", e.id, SOURCE_CONFIRMED, "extract", None, ev(e.file, e.line)))
            # an endpoint declared only in a specification has no handler in the code; nor has a route served by a library's handler
            # (ginSwagger.WrapHandler(...), http.FileServer(...)): no function of the repository to link, so no dangling HANDLES edge
            if e.source == "code" and e.handler_id in g.nodes:
                # a Go handler found by its method name alone (another method of that name could exist where TIA cannot see) is
                # inferred, not read: the plan shows it as a lead to confirm (tia.lang.golang.resolve_handlers)
                how = (e.handler_hint or {}).get("resolved")
                g.add_edge(Edge(e.handler_id, "HANDLES", e.id, INFERRED if how == "probable" else SOURCE_CONFIRMED,
                                "go-handler-name" if how == "probable" else "go-handler-type" if how == "exact" else "extract",
                                "R-GO-HANDLER-NAME" if how == "probable" else None, ev(e.file, e.line)))
            for nm in ([e.response_schema] if e.response_schema else []) + list(e.request_schemas):
                if nm in schema_ids:
                    g.add_edge(Edge(e.id, "USES_SCHEMA", schema_ids[nm], SOURCE_CONFIRMED, "extract", None,
                                    ev(e.file, e.line)))
        for c in ex.callsites:
            # a test's own HTTP calls are how it tests (test-http-call), not a function's outbound call (Grafana: 685 Go tests)
            if c.function_id and (g.nodes.get(c.function_id) or {}).get("type") == "function":
                g.add_edge(Edge(c.function_id, "ISSUES", c.id, SOURCE_CONFIRMED, "extract", None, ev(c.file, c.line)))
        fn_ids = {f.id for f in ex.functions}
        # a repository holding several services (a monorepo): a name found in the caller's own service is that one; the same class or
        # function name in another service is another service's code, linked only when the caller's own service has none (shared code).
        # Without this, six services that each have a DateUtils linked every call and every test to all six (5.7 million edges).
        svc_cache: dict = {}

        def svc(path):
            if path not in svc_cache:
                svc_cache[path] = ex.service_of(path)
            return svc_cache[path]
        multi = bool(ex.service_roots)

        def own_service(cands: list, path, exclude=None) -> list:
            """cands in the service of `path` when it has any (the caller itself counts: a recursive call resolves in its own service),
            else all; then without `exclude` (the caller)."""
            if multi and len(cands) > 1:
                mine = svc(path)
                cands = [c for c in cands if svc(c.file) == mine] or cands
            return [c for c in cands if c.id != exclude] if exclude is not None else cands
        named_in: dict = {}

        def named(name: str, path: str) -> list:
            """The functions called `name` in the language family of `path` (same_family), worked out once per name and family: a name such
            as get or save has hundreds of candidates and tens of thousands of callers."""
            k = (name, language_family(path))
            if k not in named_in:
                named_in[k] = same_family(by_name.get(name, []), path)
            return named_in[k]
        # calls through a receiver of known type link to that type's methods, its ancestors' and its implementations' (an interface
        # call reaches each implementation); a type the repository does not declare (String, List, a framework class) links nothing
        parents, children = defaultdict(set), defaultdict(set)
        for tdecl in ex.types:
            for b in tdecl.bases:
                parents[tdecl.name].add(b)
                children[b].add(tdecl.name)
        family_cache: dict = {}

        def family(t: str) -> list:
            if t not in family_cache:
                seen, todo = {t}, [t]
                for rel in (parents, children):
                    todo = [t]
                    while todo and len(seen) < 200:
                        for nxt in rel.get(todo.pop(), ()):
                            if nxt not in seen:
                                seen.add(nxt)
                                todo.append(nxt)
                family_cache[t] = sorted(seen)
            return family_cache[t]
        by_class = defaultdict(list)
        for fn in ex.functions:
            parts = fn.qualname.split(".")
            if len(parts) > 1:
                by_class[(parts[-2], parts[-1])].append(fn)
        # A Python call through a name whose module the file says ("mod:<module>#m", tia.extract_python._call_ref) is the repository's code
        # only when the repository has that module's package: a standard-library name only as a top-level package (at the root, or under a
        # plain folder such as src/), any other name anywhere in a module path. Otherwise it is an installed library's (click.echo,
        # logger.error). In the repository, the function of that name in that module (or the method of that class) is the one called.
        py_tops, py_segments = set(), set()
        mod_of: dict = {}
        for fn in ex.functions:
            if fn.file.endswith((".py", ".pyi")):
                mod_of[fn.file] = module_name(fn.file)
        for m in set(mod_of.values()):
            parts = m.split(".")
            py_tops.update(parts[:2])
            py_segments.update(parts)

        def own_package(pkg: str) -> bool:
            return pkg in py_tops if pkg in STDLIB else pkg in py_segments

        def in_module(m: str, file: str) -> bool:
            fm = mod_of.get(file)
            return fm is not None and (fm == m or fm.endswith("." + m))

        def from_module(mod: str, callee: str) -> list:
            """The functions named `callee` at module level of module `mod`, or methods `callee` of class `mod`'s last part in its parent."""
            cands = [c for c in by_name.get(callee, ()) if "." not in c.qualname and in_module(mod, c.file)]
            if not cands and "." in mod:
                parent, cls = mod.rsplit(".", 1)
                cands = [c for c in by_class.get((cls, callee), ()) if in_module(parent, c.file)]
            return cands
        for f in ex.functions:
            # code the framework runs for this function although it never calls it (Spring @ModelAttribute, FastAPI Depends): a call
            for inv in f.invokes:
                if inv["function"] in fn_ids and inv["function"] != f.id:
                    g.add_edge(Edge(f.id, "CALLS", inv["function"], inv.get("status") or SOURCE_CONFIRMED, "framework",
                                    inv.get("rule"), ev(f.file, f.line)))
            if f.receivers:
                for r in f.receivers:
                    typ, _, callee = r.partition("#")
                    if typ.startswith("mod:"):
                        mod = typ[4:]
                        if not own_package(mod.split(".")[0]):
                            continue                      # an installed library's code, not the repository's
                        exact = own_service(same_family(from_module(mod, callee), f.file), f.file)
                        if exact and all(c.id == f.id for c in exact):
                            continue                      # the function calls itself
                        exact = [c for c in exact if c.id != f.id]
                        if len(exact) == 1:
                            g.add_edge(Edge(f.id, "CALLS", exact[0].id, SOURCE_CONFIRMED, "extract", None, ev(f.file, f.line)))
                            continue
                        if 1 < len(exact) <= AMBIGUOUS_MAX:   # two copies of that module (two services' copies of a package)
                            g.ambiguous_calls += len(exact)
                            for cand in exact:
                                g.add_edge(Edge(f.id, "CALLS", cand.id, INFERRED, "extract", "INF-CALL-AMBIGUOUS", ev(f.file, f.line)))
                            continue
                        typ = "?"                         # not in that module (re-exported, or a chain): by name, as before
                    if typ == "?" and standard_method(callee, f.file):
                        continue                          # optional.isPresent(), map.entrySet() on an unknown receiver: STANDARD_METHODS
                    if typ == "~":
                        typ = "?"                         # a Python bare name (helper()): by name, never filtered as a standard method
                    if typ != "?":
                        cands = own_service(same_family([c for cls in family(typ) for c in by_class.get((cls, callee), ())], f.file), f.file, f.id)
                        if len(cands) == 1:
                            g.add_edge(Edge(f.id, "CALLS", cands[0].id, SOURCE_CONFIRMED, "extract", None, ev(f.file, f.line)))
                        elif len(cands) > AMBIGUOUS_MAX:  # an interface with very many implementations (a command-handler bus)
                            g.ambiguous_dropped += 1
                        elif cands:                       # one call, several implementations: which one runs is decided at run time
                            g.ambiguous_calls += len(cands)
                            for cand in cands:
                                g.add_edge(Edge(f.id, "CALLS", cand.id, INFERRED, "extract", "INF-CALL-POLYMORPHIC", ev(f.file, f.line)))
                        continue
                    cands = own_service(named(callee, f.file), f.file, f.id)
                    if len(cands) == 1:
                        g.add_edge(Edge(f.id, "CALLS", cands[0].id, SOURCE_CONFIRMED, "extract", None, ev(f.file, f.line)))
                    elif 1 < len(cands) <= AMBIGUOUS_MAX:
                        g.ambiguous_calls += len(cands)
                        for cand in cands:
                            g.add_edge(Edge(f.id, "CALLS", cand.id, INFERRED, "extract", "INF-CALL-AMBIGUOUS", ev(f.file, f.line)))
                    elif cands:
                        g.ambiguous_dropped += 1          # a name shared by too many functions links nothing (it would link everything)
                continue
            for callee in f.calls:
                if standard_method(callee, f.file):
                    continue                              # list.map(), set.has() and the like: STANDARD_METHODS
                cands = own_service(named(callee, f.file), f.file, f.id)
                if len(cands) > 1:
                    # an unqualified call from a method resolves to its own class first (Java this.x(), Python self.x()), then to a
                    # module-level function of its own file: the same name elsewhere in the repository is not what it calls
                    own = f.qualname.rsplit(".", 1)[0] if "." in f.qualname else None
                    same = [c for c in cands if own and c.file == f.file and c.qualname.rsplit(".", 1)[0] == own]
                    same = same or [c for c in cands if c.file == f.file and "." not in c.qualname]
                    if len(same) == 1:
                        cands = same
                if len(cands) > AMBIGUOUS_MAX:
                    g.ambiguous_dropped += 1
                    continue
                if len(cands) == 1:
                    g.add_edge(Edge(f.id, "CALLS", cands[0].id, SOURCE_CONFIRMED, "extract", None, ev(f.file, f.line)))
                elif len(cands) > 1:
                    # keep every candidate as an inferred edge instead of dropping the call (Pulse port)
                    g.ambiguous_calls += len(cands)
                    for cand in cands:
                        g.add_edge(Edge(f.id, "CALLS", cand.id, INFERRED, "extract", "INF-CALL-AMBIGUOUS", ev(f.file, f.line)))
        test_ids = {t.id for t in ex.tests}
        for tdecl in ex.types:
            if tdecl.id in test_ids:
                continue                                  # a test class (drogon's TestCase : CaseBase): its node is the test
            for base in tdecl.bases:
                cands = [c for c in own_service(same_family(types_by_name.get(base, []), tdecl.file), tdecl.file, tdecl.id) if c.id not in test_ids]
                if len(cands) == 1:
                    g.add_edge(Edge(tdecl.id, "INHERITS", cands[0].id, SOURCE_CONFIRMED, "extract", None, ev(tdecl.file, tdecl.line)))
                elif len(cands) > 1:
                    for cand in cands:
                        g.add_edge(Edge(tdecl.id, "INHERITS", cand.id, INFERRED, "extract", "INF-INHERITS-AMBIGUOUS",
                                        ev(tdecl.file, tdecl.line)))
        # ---- test association (TFD: TESTS is a static association, not execution) -------------------
        funcs_by_module = defaultdict(list)
        for f in ex.functions:
            funcs_by_module[module_name(f.file)].append(f)
        # indexes (a repository of thousands of tests and modules made the plain loops quadratic); the iteration order is the plain
        # loops' order, so the graph is the same
        mod_order = {m: i for i, m in enumerate(funcs_by_module)}
        mods_by_last = defaultdict(list)
        # every dot-ending of a module name: an import names a module from its source root (kbfabric_ingest.ingest.kg_writer), while
        # the module is named from the repository root (ingestion.KFabric-Ingestion-V6.kbfabric_ingest.ingest.kg_writer) - plan C1
        mods_by_ending = defaultdict(list)
        for m in funcs_by_module:
            mods_by_last[m.rsplit(".", 1)[-1]].append(m)
            parts = m.split(".")
            for k in range(len(parts)):
                mods_by_ending[".".join(parts[k:])].append(m)

        def module_file(m):
            return funcs_by_module[m][0].file

        def own_service_modules(mods: list, path) -> list:
            """modules in the service of `path` when it has any, else all (the module-level twin of own_service)."""
            if multi and len(mods) > 1:
                mine = svc(path)
                return [m for m in mods if svc(module_file(m)) == mine] or mods
            return mods
        fns_by_stem = defaultdict(list)
        for f in ex.functions:
            fns_by_stem[_file_stem(f.file)].append(f)
        eps_by_method = defaultdict(list)
        for ep in ex.endpoints:
            eps_by_method[ep.method].append(ep)
        js_by_file: dict = defaultdict(list)    # file -> its JavaScript / TypeScript functions (a test's relative imports name files)
        for f in ex.functions:
            if language_family(f.file) == "js":
                js_by_file[f.file].append(f)
        go_by_folder: dict = defaultdict(list)  # (folder, name) -> the Go functions and methods of that name in that folder's code
        for f in ex.functions:
            if f.file.endswith(".go") and not f.file.endswith("_test.go"):
                go_by_folder[(f.file.rsplit("/", 1)[0] if "/" in f.file else "", f.qualname.split(".")[-1])].append(f)
        imported: dict = {}                     # import -> the modules it can name (tens of thousands of tests share a few thousand imports)

        def modules_named(imp: str) -> frozenset:
            if imp not in imported:
                parts = imp.split(".")
                found = set(mods_by_ending.get(imp, ()))
                found.update(m for m in (".".join(parts[k:]) for k in range(1, len(parts))) if m in mod_order)
                imported[imp] = frozenset(found)
            return imported[imp]
        for t in ex.tests:
            linked = False
            # a test that calls a client generated from the OpenAPI specification (fineractClient().loans().retrieveLoan(id)) calls the
            # operation of that id: unique ids link the test to the endpoint (by name, so inferred)
            for name in sorted(set(t.called)):
                cands = op_index.get(repo, {}).get(_op_norm(name)) or op_index.get(None, {}).get(_op_norm(name)) or []
                if len(cands) == 1:
                    g.add_edge(Edge(t.id, "TESTS", cands[0].id, INFERRED, "test-client-operation", "INF-TEST-CLIENT-OPERATION",
                                    ev(t.file, t.line)))
                    linked = True
            for key in t.http_calls:
                for ep in eps_by_method.get(key[0], ()):
                    if _path_matches(ep.norm_path, key[1]):
                        g.add_edge(Edge(t.id, "TESTS", ep.id, SOURCE_CONFIRMED, "test-http-call", None,
                                        ev(t.file, t.line)))
                        linked = True
            # a module the test imports: the import and the module name end each other at a dot (backend.app.models imported as
            # app.models, or kbfabric_ingest.ingest.kg_writer declared under ingestion/KFabric-Ingestion-V6/). When one repository holds
            # several matching modules (two copies of a service), the ones nearest the test are meant (plan C1)
            matched: set = set()
            for imp in sorted(set(t.imports)):
                cands = modules_named(imp)
                if len(cands) > 1:
                    cands = nearest(own_service_modules(sorted(cands, key=mod_order.get), t.file), t.file, module_file)
                matched.update(cands)
            for mod in sorted(matched, key=mod_order.get):
                for f in own_service(funcs_by_module[mod], t.file):
                    if f.qualname.split(".")[-1] in t.called and f.id != t.id:
                        g.add_edge(Edge(t.id, "TESTS", f.id, SOURCE_CONFIRMED, "test-import-call", None,
                                        ev(t.file, t.line)))
                        linked = True
            if t.file.endswith("_test.go"):
                # a Go package is its folder, and its tests sit in it calling it without an import: a name the test calls is that folder's
                # function or method of the name (Grafana: 4% of 49,526 Go tests were linked before)
                folder = t.file.rsplit("/", 1)[0] if "/" in t.file else ""
                for name in sorted(set(t.called)):
                    cands = go_by_folder.get((folder, name), [])
                    if len(cands) == 1:
                        g.add_edge(Edge(t.id, "TESTS", cands[0].id, SOURCE_CONFIRMED, "test-call-same-package", None, ev(t.file, t.line)))
                    elif 1 < len(cands) <= AMBIGUOUS_MAX:
                        for f in cands:
                            g.add_edge(Edge(t.id, "TESTS", f.id, INFERRED, "test-call-same-package", "INF-TEST-CALL-PACKAGE", ev(t.file, t.line)))
                    linked = linked or bool(cands) and len(cands) <= AMBIGUOUS_MAX
            js_imports = [i[3:] for i in t.imports if i.startswith("js:")]
            if js_imports:
                # a JavaScript / TypeScript test imports the module it tests by relative path (import { f } from "./fontProviderInfo"):
                # the functions of that module it calls (the module is a file of any script extension, or a folder's index)
                called = set(t.called)
                for imp in js_imports:
                    for cand_file in (imp + e for e in _JS_MODULE_FILES):
                        for f in js_by_file.get(cand_file, ()):
                            if f.qualname.split(".")[-1] in called and f.id != t.id:
                                g.add_edge(Edge(t.id, "TESTS", f.id, SOURCE_CONFIRMED, "test-import-call", None, ev(t.file, t.line)))
                                linked = True
            if not linked and _structural(t.file):
                # structure-only languages (tia.lang.generic) have no module imports to go by: a test that calls a function whose name is
                # unique in the repository tests it, the same rule CALLS edges use
                for name in sorted(set(t.called)):
                    cands = own_service(by_name.get(name, []), t.file, t.id)
                    if len(cands) == 1:
                        g.add_edge(Edge(t.id, "TESTS", cands[0].id, SOURCE_CONFIRMED, "test-call-name", None, ev(t.file, t.line)))
                        linked = True
            if test_naming and not linked and _structural(t.file):
                stem = _test_stem(t.file)
                fns = [f for f in (own_service(fns_by_stem.get(stem, []), t.file) if stem else ()) if f.file != t.file]
                # only the nearest files of that name, and none when more than NAMING_MAX are equally near (plan C2)
                files = nearest(sorted({f.file for f in fns}), t.file)
                if len(files) > NAMING_MAX:
                    g.naming_ambiguous.append({"test": t.id, "file": t.file, "name_matches": len(files)})
                    files = []
                for f in fns:
                    if f.file in files:
                        g.add_edge(Edge(t.id, "TESTS", f.id, INFERRED, "test-naming", "INF-TEST-NAMING", ev(t.file, t.line)))
                linked = True
            if test_naming and not linked:
                stem = t.file.rsplit("/", 1)[-1]
                if stem.endswith(".java"):
                    stem = next((stem[:-len(x) - 5] for x in ("Tests", "Test", "IT") if stem.endswith(x + ".java")), None)
                else:
                    stem = stem[5:-3] if stem.startswith("test_") else stem[:-8] if stem.endswith("_test.py") else None
                if stem:
                    # a Java module is named by its package, so one module may hold the files of several services: the functions of the
                    # test's own service, when it has any. Of the modules with that name only the nearest to the test (tests/x/test_api.py
                    # -> x/api.py), and none when more than NAMING_MAX are equally near: a name alone cannot tell which is meant (plan C2)
                    mods = own_service_modules(sorted(mods_by_last.get(stem, ()), key=mod_order.get), t.file)
                    mods = nearest(mods, t.file, module_file)
                    if len(mods) > NAMING_MAX:
                        g.naming_ambiguous.append({"test": t.id, "file": t.file, "name_matches": len(mods)})
                        mods = []
                    fns = own_service([f for mod in mods for f in funcs_by_module[mod]], t.file)
                    for f in fns:
                        g.add_edge(Edge(t.id, "TESTS", f.id, INFERRED, "test-naming", "INF-TEST-NAMING",
                                        ev(t.file, t.line)))

    add_events(g, extracts)
    edges, unresolved, stats, synthetic = resolve_consumers(extracts, strip_prefixes)
    for nid, attrs in synthetic.items():
        g.add_node(nid, **attrs)
    for e in edges:
        g.add_edge(e)
    g.unresolved, g.resolution_stats = unresolved, stats
    add_data_layer(g, extracts)
    add_sql_lineage(g, extracts)
    add_structure(g, extracts)
    return g
