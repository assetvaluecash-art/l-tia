"""Python source adapter: endpoints, schemas, outbound call sites, functions, tests.

Uses the stdlib ``ast`` module only; repository code is parsed, never executed.
Emits normalised entities with source locations. It never creates graph edges.
"""
from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
import posixpath
import re
from typing import Optional
from urllib.parse import urlsplit

import yaml

from . import EXTRACTOR_VERSION
from .extract_data import (alembic_migration, django_migration, extract_file as extract_data_file, is_data_file,
                           resolve_data)
from .extract_java import extract_file as extract_java_file, keep_reachable_schemas, module_fqn, resolve_advice, resolve_clients
from .extract_orm import function_refs, model_entity
from .extract_ui import assemble_pages, extract_ui_file, is_ui_file
from .testcases import is_testcase_file, parse_testcases
from .extract_openapi import extract_openapi, is_openapi_candidate, is_openapi_file
from .extract_asyncapi import extract_asyncapi, is_asyncapi_file, link_asyncapi
from .extract_graphql import extract_graphql, is_graphql_file, is_graphql_path, link_graphql
from .extract_proto import extract_proto, is_proto_file, link_grpc
from .extract_routes import framework_of, resolve_routes, route_facts
from .spec_refs import resolve_spec_refs
from .extract_django import file_facts as django_file_facts, resolve as resolve_django
from .registry import catalog_service_map
from .events import TOPIC as EVENT_TOPIC, assign_topics, is_event_schema_file, parse_event_schema
from .scrub import scrub_extract
from .adapters import adapter_for, run as run_adapter
from .sqllineage import embedded as embedded_sql, is_sql_source, parse_definitions
from .streams import connector_facts, is_connector_path, stream_facts
from .models import (CallSite, Endpoint, Function, RepoExtract, Schema, TestCase, TypeDecl,
                     normalize_path)

HTTP_VERBS = {"get", "post", "put", "delete", "patch"}
CLIENT_ROOTS = {"requests", "httpx", "session", "client", "http", "api"}
TEST_CLIENT_NAMES = {"client", "test_client", "tc"}
# packages whose classes are frameworks, not generated API clients
NON_CLIENT_PACKAGES = {"fastapi", "flask", "starlette", "pydantic", "django", "requests", "httpx",
                       "sqlalchemy", "typing", "dataclasses", "collections", "pathlib", "os",
                       # generic HTTP / networking libraries and ORMs: their objects are not generated API clients (their URL calls are
                       # read as outbound calls by maybe_callsite)
                       "urllib3", "aiohttp", "sqlmodel", "pymongo", "redis", "boto3", "botocore", "celery", "jwt", "passlib", "pwdlib"}
STDLIB = set(getattr(__import__("sys"), "stdlib_module_names", ())) | {"BaseHTTPServer", "SimpleHTTPServer", "httplib", "urllib2", "urlparse",
                                                                       "cookielib", "Cookie", "StringIO", "cStringIO", "Queue"}
# receivers whose .get / .delete are an ORM session's, not an HTTP client's, when called with a model class (session.get(Item, id))
ORM_RECEIVERS = re.compile(r"^(session|db|db_session|dbsession|sess|s|async_session|orm|repo|repository|uow)$", re.I)
# Python's own functions and classes (list(), str(), filter(), open(), ValueError()): a call to one that the file does not shadow (a def,
# an assignment or an import of that name) is never a call to the repository's code. Sentry: list() linked to a CLI command named list.
PY_BUILTINS = frozenset(n for n in dir(__import__("builtins")) if not n.startswith("_"))


def module_name(path: str) -> str:
    if path.endswith(".java"):
        return module_fqn(path)
    p = path[:-3] if path.endswith(".py") else path
    if p.endswith("/__init__"):
        p = p[: -len("/__init__")]
    return p.replace("/", ".")


def _is_test_file(path: str) -> bool:
    base = posixpath.basename(path)
    # unittest's own discovery pattern is test*.py (tests.py, test_x.py); pytest also collects *_test.py
    return (base.startswith("test") and base.endswith(".py")) or base.endswith("_test.py") or "/tests/" in "/" + path


def _const_str(n) -> Optional[str]:
    return n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else None


def _unparse(n) -> str:
    try:
        return ast.unparse(n)
    except Exception:  # pragma: no cover
        return "?"


# ---- field and parameter rules (UC-3) ---------------------------------------------------------------------------------------------
CONSTRAINT_KW = {"min_length": "min_length", "max_length": "max_length", "ge": "minimum", "le": "maximum", "gt": "exclusive_minimum",
                 "lt": "exclusive_maximum", "pattern": "pattern", "regex": "pattern", "min_items": "min_items", "max_items": "max_items",
                 "multiple_of": "multiple_of"}
PARAM_CALLS = {"Field", "Query", "Path", "Body", "Header", "Cookie", "Form"}
MULTI_TYPES = {"List", "list", "Set", "set", "Sequence", "Tuple", "tuple", "FrozenSet", "conlist"}
SKIP_PARAM_TYPES = {"Request", "Response", "BackgroundTasks", "Session", "AsyncSession", "WebSocket", "HTTPConnection"}


def _literal(n):
    if isinstance(n, ast.Constant) and isinstance(n.value, (str, int, float, bool)) and n.value is not Ellipsis:
        return n.value
    if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub) and isinstance(n.operand, ast.Constant) and isinstance(n.operand.value, (int, float)):
        return -n.operand.value
    return None


def _call_name(n) -> str:
    return _unparse(n.func).split(".")[-1] if isinstance(n, ast.Call) else ""


def _call_root(n) -> Optional[str]:
    """The name a receiver expression starts from: hashlib.sha256(x).hexdigest -> hashlib, self.repo.items[0] -> self; None when it starts
    from something else (a literal, a lambda)."""
    while isinstance(n, (ast.Attribute, ast.Call, ast.Subscript)):
        n = n.func if isinstance(n, ast.Call) else n.value
    return n.id if isinstance(n, ast.Name) else None


def _param_call(ann, dflt) -> Optional[ast.Call]:
    """The FastAPI marker of a handler parameter: its default (x: str = Header()) or its Annotated metadata (x: Annotated[str, Header()])."""
    if isinstance(dflt, ast.Call):
        return dflt
    if isinstance(ann, ast.Subscript) and _unparse(ann.value).split(".")[-1] == "Annotated" and isinstance(ann.slice, ast.Tuple):
        return next((x for x in ann.slice.elts[1:] if isinstance(x, ast.Call)), None)
    return None


def _type_names(t: str) -> set:
    """The type names an annotation mentions: 'Optional[api.Job] | None' -> {'Optional', 'Job', 'None'}."""
    return {n.split(".")[-1] for n in re.findall(r"[A-Za-z_][\w.]*", t or "")}


def _kw_constraints(call: ast.Call) -> dict:
    out = {}
    for kw in call.keywords:
        if kw.arg in CONSTRAINT_KW and _literal(kw.value) is not None:
            out[CONSTRAINT_KW[kw.arg]] = _literal(kw.value)
    return out


def _ann_info(ann) -> dict:
    """What an annotation says about a value: multi-valued, nullable, allowed values, constraints, email format."""
    info = {"multi": False, "nullable": False, "constraints": {}}

    def walk(a):
        if a is None:
            return
        if isinstance(a, ast.BinOp) and isinstance(a.op, ast.BitOr):                      # X | None
            for side in (a.left, a.right):
                if isinstance(side, ast.Constant) and side.value is None:
                    info["nullable"] = True
                else:
                    walk(side)
            return
        if isinstance(a, ast.Call) and _call_name(a) in ("constr", "conint", "confloat", "conlist", "condecimal"):
            info["constraints"].update(_kw_constraints(a))
            if _call_name(a) == "conlist":
                info["multi"] = True
            return
        if isinstance(a, ast.Subscript):
            head = _unparse(a.value).split(".")[-1]
            args = a.slice.elts if isinstance(a.slice, ast.Tuple) else [a.slice]
            if head == "Optional":
                info["nullable"] = True
                walk(args[0])
            elif head == "Union":
                for x in args:
                    if isinstance(x, ast.Constant) and x.value is None:
                        info["nullable"] = True
                    else:
                        walk(x)
            elif head == "Literal":
                vals = [_literal(x) for x in args]
                if all(v is not None for v in vals):
                    info["constraints"]["allowed"] = vals
            elif head == "Annotated":
                walk(args[0])
                for x in args[1:]:
                    if isinstance(x, ast.Call) and _call_name(x) in PARAM_CALLS:
                        info["constraints"].update(_kw_constraints(x))
            elif head in MULTI_TYPES:
                info["multi"] = True
                walk(args[0])
            return
        if _unparse(a).split(".")[-1] == "EmailStr":
            info["constraints"]["format"] = "email"

    walk(ann)
    return info


def py_field(ann, value) -> dict:
    """A schema field or handler parameter: type, required, and the rules the annotation and default declare."""
    info = _ann_info(ann)
    d = {"type": _unparse(ann) if ann is not None else "", "required": value is None}
    default = None
    if isinstance(value, ast.Call) and _call_name(value) in PARAM_CALLS:
        first = value.args[0] if value.args else next((k.value for k in value.keywords if k.arg == "default"), None)
        has_factory = any(k.arg == "default_factory" for k in value.keywords)
        d["required"] = (first is None and not has_factory) or (isinstance(first, ast.Constant) and first.value is Ellipsis)
        if first is not None and not d["required"]:
            default = _literal(first)
            if isinstance(first, ast.Constant) and first.value is None:
                info["nullable"] = True
        info["constraints"].update(_kw_constraints(value))
    elif isinstance(value, ast.Constant) and value.value is None:
        info["nullable"] = True
    elif value is not None:
        default = _literal(value)
    if info["multi"]:
        d["multi"] = True
    if info["nullable"]:
        d["nullable"] = True
    if info["constraints"]:
        d["constraints"] = info["constraints"]
    if default is not None:
        d["default"] = default
    return d


def _status_of(n) -> Optional[int]:
    v = _literal(n)
    if isinstance(v, int) and 100 <= v <= 599:
        return v
    m = re.search(r"HTTP_(\d{3})_", _unparse(n)) if isinstance(n, ast.Attribute) else None
    if m:
        return int(m.group(1))
    if isinstance(n, ast.Attribute) and n.attr.isupper() and _unparse(n.value).endswith("HTTPStatus"):
        from http import HTTPStatus                       # HTTPStatus.CONFLICT -> 409
        member = getattr(HTTPStatus, n.attr, None)
        return int(member) if member is not None else None
    return None


def raised_statuses(node) -> list:
    """HTTP error statuses a handler raises (HTTPException(404) / status.HTTP_404_NOT_FOUND) or returns (JSONResponse(status_code=409))."""
    out = []
    for n in ast.walk(node):
        if isinstance(n, ast.Return) and n.value is not None:
            # Flask / Connexion: return body, 404 (also inside `x or ('Not found', 404)` and `a if c else (b, 409)`)
            for t in ast.walk(n.value):
                if isinstance(t, ast.Tuple) and len(t.elts) in (2, 3):
                    st = _status_of(t.elts[1])
                    if st and st >= 400:
                        out.append({"status": st, "line": n.lineno})
        if isinstance(n, ast.Call) and _call_name(n).rsplit(".", 1)[-1] == "abort" and n.args:     # flask.abort(404)
            st = _status_of(n.args[0])
            if st and st >= 400:
                out.append({"status": st, "line": n.lineno})
            continue
        call = n.exc if isinstance(n, ast.Raise) and isinstance(n.exc, ast.Call) else n.value if isinstance(n, ast.Return) and isinstance(n.value, ast.Call) else None
        if call is None or not _call_name(call).endswith(("HTTPException", "Response", "JSONResponse")):
            continue
        st = next((_status_of(k.value) for k in call.keywords if k.arg == "status_code"), None)
        if st is None and call.args and _call_name(call).endswith("HTTPException"):
            st = _status_of(call.args[0])
        if st and st >= 400:
            detail = next((_const_str(k.value) for k in call.keywords if k.arg == "detail"), None)
            out.append({"status": st, "line": n.lineno, **({"detail": detail[:120]} if detail else {})})
    return sorted(out, key=lambda x: (x["line"], x["status"]))


def checked_statuses(node) -> list:
    """Error statuses (400 and above) a function compares a response's status with: resp.status_code == 409, in (404, 409),
    e.response.status_code != 422, resp.status == 404 (aiohttp). A consumer that checks a status relies on the provider returning it
    (plan B6b)."""
    out = set()
    for n in ast.walk(node):
        if not isinstance(n, ast.Compare):
            continue
        sides = [n.left] + list(n.comparators)
        if not any(_unparse(s).endswith(("status_code", ".status")) for s in sides):
            continue
        for s in sides:
            if _unparse(s).endswith(("status_code", ".status")):
                continue
            for x in (s.elts if isinstance(s, (ast.Tuple, ast.List, ast.Set)) else [s]):
                st = _status_of(x)
                if st and st >= 400:
                    out.add(st)
    return sorted(out)


def asserted_statuses(node) -> list:
    """HTTP statuses a test asserts: r.status_code == 404, r.status_code in (400, 422)."""
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Compare) and _unparse(n.left).endswith("status_code"):
            for c in n.comparators:
                for x in (c.elts if isinstance(c, (ast.Tuple, ast.List, ast.Set)) else [c]):
                    st = _status_of(x)
                    if st:
                        out.add(st)
    return sorted(out)


def literal_values(node, limit: int = 60) -> list:
    """The data a test uses: string and number literals and dict keys (bounded; long strings are not data)."""
    out = []
    for n in ast.walk(node):
        v = _literal(n)
        if v is not None and not isinstance(v, bool) and len(str(v)) <= 60 and str(v) not in out:
            out.append(str(v))
        elif isinstance(n, ast.Constant) and isinstance(n.value, bool) and str(n.value) not in out:
            out.append(str(n.value))
        if len(out) >= limit:
            break
    return out


AUTH_NAME = re.compile(r"(auth|user|token|admin|role|permission|scope|login|principal|current|security|api_key|apikey|jwt|oauth)", re.I)


def _dependency_names(n) -> list:
    """The functions a FastAPI dependency expression runs: Depends(get_db), Security(check), Annotated[User, Depends(get_current_user)]."""
    if n is None:
        return []
    out = []
    for sub in ast.walk(n):
        if isinstance(sub, ast.Call) and _call_name(sub) in ("Depends", "Security") and sub.args:
            a = sub.args[0]
            if isinstance(a, (ast.Name, ast.Attribute)):
                out.append(_unparse(a).split(".")[-1])
    return sorted(set(out))


def _is_auth_dependency(n) -> bool:
    """Security(...) always; Depends(x) when x is named like an authentication or authorisation check (Depends(get_db) is not)."""
    if not isinstance(n, ast.Call) or _call_name(n) not in ("Depends", "Security"):
        return False
    return _call_name(n) == "Security" or bool(n.args and AUTH_NAME.search(_unparse(n.args[0])))


def _signature(node) -> dict:
    """Parameters (name, kind, whether they have a default) and the return annotation: what callers depend on."""
    a = node.args
    pos = a.posonlyargs + a.args
    first_default = len(pos) - len(a.defaults)
    params = [{"name": x.arg, "kind": "positional", "default": i >= first_default} for i, x in enumerate(pos)]
    if a.vararg:
        params.append({"name": a.vararg.arg, "kind": "var_positional", "default": True})
    params += [{"name": x.arg, "kind": "keyword", "default": d is not None} for x, d in zip(a.kwonlyargs, a.kw_defaults)]
    if a.kwarg:
        params.append({"name": a.kwarg.arg, "kind": "var_keyword", "default": True})
    return {"params": params, "returns": _unparse(node.returns) if node.returns else None}


def _body_hash(node) -> str:
    """The function's hash without its docstring (comments and formatting are not in the syntax tree at all)."""
    body = node.body
    if body and isinstance(body[0], ast.Expr) and _const_str(body[0].value) is not None:
        body = body[1:]
    parts = [node.name, ast.dump(node.args), ast.dump(node.returns) if node.returns else ""]
    parts += [ast.dump(d) for d in node.decorator_list] + [ast.dump(s) for s in body]
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def _item_fields(cond, var: str) -> set:
    """Fields of the loop item a condition reads: item["x"], item.get("x"), item.x."""
    gets = set()
    out = set()
    for n in ast.walk(cond):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get"
                and isinstance(n.func.value, ast.Name) and n.func.value.id == var and n.args and _const_str(n.args[0])):
            out.add(_const_str(n.args[0]))
            gets.add(id(n.func))
    for n in ast.walk(cond):
        if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name) and n.value.id == var and _const_str(n.slice):
            out.add(_const_str(n.slice))
        elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == var and id(n) not in gets:
            out.add(n.attr)
    return out


def item_filters(node) -> list:
    """Conditions that decide which items of a collection a function keeps: the business rules it applies to data
    (comprehension conditions, filter(lambda ...), and loops that skip or collect items). Only conditions on the items' fields count."""
    out = []

    def add(cond, var, line, negate=False):
        fields = _item_fields(cond, var)
        if fields:
            expr = _unparse(cond)
            out.append({"line": line, "expr": f"not ({expr})" if negate else expr, "fields": sorted(fields)})

    for n in ast.walk(node):
        if isinstance(n, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            for gen in n.generators:
                if isinstance(gen.target, ast.Name):
                    for cond in gen.ifs:
                        add(cond, gen.target.id, n.lineno)
        elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "filter" and n.args
              and isinstance(n.args[0], ast.Lambda) and len(n.args[0].args.args) == 1):
            add(n.args[0].body, n.args[0].args.args[0].arg, n.lineno)
        elif isinstance(n, (ast.For, ast.AsyncFor)) and isinstance(n.target, ast.Name):
            var = n.target.id
            for st in n.body:
                if not isinstance(st, ast.If):
                    continue
                if any(isinstance(x, ast.Continue) for x in st.body):
                    add(st.test, var, st.lineno, negate=True)               # skipped items: the rule keeps the others
                elif any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr in ("append", "add", "yield")
                         and any(isinstance(a, ast.Name) and a.id == var for a in c.args) for x in st.body for c in ast.walk(x)):
                    add(st.test, var, st.lineno)
                elif any(isinstance(x, ast.Expr) and isinstance(x.value, ast.Yield) for x in st.body):
                    add(st.test, var, st.lineno)
    return sorted(out, key=lambda f: (f["line"], f["expr"]))


# dependency-injection containers' markers in a parameter's type (dishka FromDishka[Service], dependency-injector Provide[Container.x]):
# the framework supplies them, the caller never sends them
_DI_MARKER = re.compile(r"\b(?:FromDishka|Provide|Provider|Inject|Injected|FromContainer)\b")
_PATH_VAR = re.compile(r"\{(\w+)(?::[^}]*)?\}|<(?:(\w+)(?:\([^>]*\))?:)?(\w+)>|(?<=/):(\w+)")
_CONVERTER_TYPE = {"int": "int", "float": "float", "uuid": "UUID", "path": "str", "string": "str", "str": "str"}


def template_path_params(path: str, params: list) -> list:
    """Path variables the route template names that the handler's declared parameters do not cover (a Flask view's unannotated
    `def get(username)` for "/contacts/<username>", "/items/<int:item_id>"): each is a mandatory path input, typed by its converter."""
    have = {p.get("name") for p in params if p.get("in") == "path"}
    out = list(params)
    for m in _PATH_VAR.finditer(path or ""):
        name = m.group(1) or m.group(3) or m.group(4)
        if name and name not in have:
            conv = (m.group(2) or "").lower()
            out.append({"name": name, "in": "path", "type": _CONVERTER_TYPE.get(conv, "str"), "required": True, "from_template": True})
            have.add(name)
    return out


class _FileVisitor:
    def __init__(self, repo: str, service: str, path: str, tree: ast.Module, out: RepoExtract,
                 strip_prefixes: tuple):
        self.repo, self.service, self.path, self.tree, self.out = repo, service, path, tree, out
        self.strip = strip_prefixes
        self.consts: dict[str, tuple[str, str]] = {}     # NAME -> (kind, value)
        self.imports: dict[str, str] = {}                # alias -> module (or module.attr)
        self.import_modules: list[str] = []
        self.imported_modules: list[str] = []            # plan C1: resolved relative imports and imported names, for test links
        self.fn_statuses: dict = {}                      # function id -> HTTP statuses it checks on a response (plan B6b)
        self.router_prefix: dict[str, str] = {}
        self.client_vars: dict[str, tuple[str, str]] = {}  # unparsed target -> (pkg, class)
        self.is_test = _is_test_file(path)
        self.is_migration = False        # Alembic / Django migration modules declare schema changes, not data access
        self.local: dict = {}            # the current function's own resolvable names (see _local_consts)
        self.modname = module_name(path)
        self.module_names: set = set()   # names assigned at module level (constants, aliases, routers)
        self.import_abs: dict = {}       # alias -> absolute dotted name, relative imports resolved against this file's package
        self.relative: set = set()       # aliases bound by a relative import (the repository's own code, never an external client)
        self.router_deps: dict = {}      # router variable -> dependency functions every route on it runs
        self.module_defs: set = set()    # functions and classes defined at module level (they shadow a built-in of the same name)
        self.made_by: dict = {}          # module-level variable -> the package whose call made it (logger = logging.getLogger(...) -> logging)

    def _absolute(self, node: ast.ImportFrom) -> str:
        """from .x import y / from .. import y in this file -> the absolute module (relative to the repository root)."""
        if not node.level:
            return node.module or ""
        parts = self.modname.split(".")
        keep = len(parts) - (node.level - 1 if self.path.endswith("__init__.py") else node.level)
        return ".".join(parts[:max(keep, 0)] + ([node.module] if node.module else []))

    # ---- module-level pre-pass -------------------------------------------------
    def prepass(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.imports[a.asname or a.name.split(".")[0]] = a.name
                    self.import_abs[a.asname or a.name.split(".")[0]] = a.name
                    self.import_modules.append(a.name)
            elif isinstance(node, ast.ImportFrom) and (node.module or node.level):
                if node.module:
                    self.import_modules.append(node.module)
                base = self._absolute(node)
                # plan C1: what a test imports, as module names a test link can match: a relative import resolved against this file
                # (from .x import y -> <package>.x; from . import x -> <package>.x), and each imported name, which may itself be a
                # module (from kbf.ingest import kg_writer -> kbf.ingest.kg_writer)
                if node.level and base:
                    self.imported_modules.append(base)
                for a in node.names:
                    if a.name != "*" and (base or node.module):
                        self.imported_modules.append(f"{base or node.module}.{a.name}")
                for a in node.names:
                    alias = a.asname or a.name
                    if node.module:
                        self.imports[alias] = f"{node.module}.{a.name}"
                    self.import_abs[alias] = f"{base}.{a.name}" if base else a.name
                    if node.level:
                        self.relative.add(alias)
        for node in self.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.module_defs.add(node.name)
            targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) and node.value else []
            for t in targets:
                if isinstance(t, ast.Name):
                    self.module_names.add(t.id)
                    if isinstance(node.value, ast.Call):
                        pkg = self._package_of(_call_root(node.value.func))
                        if pkg:
                            self.made_by[t.id] = pkg
                    deps = _dependency_names(node.value)
                    if deps and isinstance(node.value, ast.Subscript):
                        self.out.dep_aliases[t.id] = deps      # SessionDep = Annotated[Session, Depends(get_db)]
                    elif deps and _call_name(node.value) == "APIRouter":
                        self.router_deps[t.id] = deps          # APIRouter(dependencies=[Depends(check)]): every route on it runs them
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                t = node.targets[0]
                if isinstance(t, ast.Name):
                    c = self._const_ref(node.value)
                    if c:
                        self.consts[t.id] = c
                    if isinstance(node.value, ast.Call) and _call_name(node.value) in ("APIRouter", "Blueprint"):
                        for kw in node.value.keywords:
                            if kw.arg in ("prefix", "url_prefix") and _const_str(kw.value):
                                self.router_prefix[t.id] = _const_str(kw.value)
        # client variables: x = GeneratedClient(...) where the class is imported from a package. The repository's own modules (a relative
        # import, or the package this file belongs to), the standard library and generic HTTP libraries are not generated API clients.
        own_pkg = self.modname.split(".")
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.value, ast.Call):
                f = node.value.func
                if isinstance(f, ast.Name) and f.id in self.imports and f.id not in self.relative:
                    full = self.imports[f.id]
                    if "." in full:
                        pkg, cls = full.rsplit(".", 1)
                        top = pkg.split(".")[0]
                        if top not in NON_CLIENT_PACKAGES and top not in STDLIB and top not in own_pkg:
                            self.client_vars[_unparse(node.targets[0])] = (top, cls)
        # routers included into others (FastAPI include_router, Flask register_blueprint): their prefixes apply to the included routes
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("include_router", "register_blueprint"):
                arg = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg in ("router", "blueprint")), None)
                rid = self._router_id(arg)
                if rid is None:
                    continue
                key = "prefix" if node.func.attr == "include_router" else "url_prefix"
                pv = next((k.value for k in node.keywords if k.arg == key), None)
                prefix = "" if pv is None else _const_str(pv)              # None: a prefix TIA cannot read (settings.API_V1_STR)
                parent = f"{self.modname}:{node.func.value.id}" if isinstance(node.func.value, ast.Name) else None
                self.out.router_includes.append({"router": rid, "parent": parent, "prefix": prefix, "file": self.path, "line": node.lineno})

    def _reads(self, node) -> list:
        """Module-level names (this module's, or imported by name from another) and own attributes (self.x / cls.x) the function reads."""
        out = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                if sub.id in self.module_names:
                    out.add(f"{self.modname}.{sub.id}")
                elif sub.id in self.import_abs and "." in self.import_abs[sub.id]:
                    out.add(self.import_abs[sub.id])
            elif isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and sub.value.id in ("self", "cls"):
                out.add(f"self.{sub.attr}")
        return sorted(out)[:200]

    def _package_of(self, name: Optional[str]) -> Optional[str]:
        """The package a name was imported from by an absolute import (import click / from click import echo -> click), or that made a
        module-level variable (logger = logging.getLogger(...) -> logging). None: a relative import (the repository's own code), a name of
        this file, a parameter or a local."""
        if not name or name in self.relative:
            return None
        if name in self.import_abs:
            return self.import_abs[name].split(".")[0] or None
        return self.made_by.get(name)

    def _module_of(self, name: str, bare: bool) -> Optional[str]:
        """The module a name used in a call comes from, as Python resolves it: an imported name's module (from app.utils import helper;
        helper() -> app.utils; from app import utils; utils.helper() -> app.utils; a relative import resolved against this file), a function
        or class this file defines (this module), or the package whose call made a module-level variable (logging for logger)."""
        if name in self.import_abs:
            full = self.import_abs[name]
            return full.rsplit(".", 1)[0] if bare and "." in full else full
        if bare and name in self.module_defs:
            return self.modname
        return None if bare else self.made_by.get(name)

    def _call_ref(self, f, own: Optional[str]) -> Optional[str]:
        """What a call can reach in the repository: "Class#m" (self.m() / cls.m() in a method), "mod:<module>#m" (a call through a name
        whose module the file says, see _module_of: the graph looks in that module first, and links nothing when it is an installed
        library's), "~#m" (a bare name, linked by name), "?#m" (a method on a receiver of unknown type, linked by name unless it is a standard type's method: graph.STANDARD_METHODS). None: a call to one of Python's built-ins that the file does not shadow."""
        if isinstance(f, ast.Attribute):
            if isinstance(f.value, ast.Name) and f.value.id in ("self", "cls") and own:
                return f"{own}#{f.attr}"
            name = f.attr
            if isinstance(f.value, ast.Name):
                mod = self._module_of(f.value.id, False)
            else:                                        # a chain (hashlib.sha256(x).hexdigest()): only the package it starts from is known
                mod = self._package_of(_call_root(f.value))
        elif isinstance(f, ast.Name):
            if f.id in PY_BUILTINS and f.id not in self.module_defs and f.id not in self.module_names and f.id not in self.import_abs:
                return None
            mod = self._module_of(f.id, True)
            return f"mod:{mod}#{f.id}" if mod else f"~#{f.id}"     # "~": a bare name, never a method of a standard type
        else:
            return None
        return f"mod:{mod}#{name}" if mod else f"?#{name}"

    def _receivers(self, node, scope: list, deps: list, skip: set = frozenset()) -> list:
        """Each call with its receiver (see _call_ref; Python does not declare receiver types). FastAPI dependencies are plain function calls
        ("?"). skip: ids of nodes whose calls belong to another function (a route declared inside this one)."""
        own = self._own_class(node, scope)
        out = {f"~#{d}" for d in deps if not d.startswith("dep:")}
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call) and id(sub) not in skip:
                ref = self._call_ref(sub.func, own)
                if ref:
                    out.add(ref)
        return sorted(out)

    @staticmethod
    def _own_class(node, scope: list) -> Optional[str]:
        a = node.args.posonlyargs + node.args.args
        return scope[-1] if scope and a and a[0].arg in ("self", "cls") else None

    def _router_id(self, n) -> Optional[str]:
        """items.router / items_router (imported) / router (this file) -> "<module>:<variable>"."""
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in self.import_abs:
            return f"{self.import_abs[n.value.id]}:{n.attr}"
        if isinstance(n, ast.Name):
            full = self.import_abs.get(n.id)
            if full and "." in full:
                mod, var = full.rsplit(".", 1)
                return f"{mod}:{var}"
            return f"{self.modname}:{n.id}"
        return None

    def _const_ref(self, v) -> Optional[tuple[str, str]]:
        s = _const_str(v)
        if s is not None:
            return ("literal", s)
        if isinstance(v, ast.Call):
            fn = _unparse(v.func)
            if fn in ("os.getenv", "os.environ.get", "environ.get", "getenv") and v.args:
                k = _const_str(v.args[0])
                if k:
                    return ("config_key", k)
        if isinstance(v, ast.Subscript) and _unparse(v.value) in ("os.environ", "environ"):
            k = _const_str(v.slice)
            if k:
                return ("config_key", k)
        if isinstance(v, ast.Attribute) and _unparse(v.value) in ("settings", "config", "cfg"):
            return ("config_key", v.attr)
        return None

    # ---- main walk ---------------------------------------------------------------
    def run(self):
        self.prepass()
        self.visit_body(self.tree.body, [], None)

    def visit_body(self, body, scope, cls):
        for node in body:
            if isinstance(node, ast.ClassDef):
                self.visit_class(node, scope)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.visit_function(node, scope)
            else:
                # module-level statements may contain call sites (rare); attribute to no function
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call):
                        self.maybe_callsite(sub, None)

    def visit_class(self, node: ast.ClassDef, scope):
        if not (self.is_test or self.is_migration):
            ent = model_entity(node, self.repo, self.service, self.path, self.imports, self.out)
            if ent is not None:
                self.out.entities.append(ent)
        bases = {_unparse(b).split(".")[-1] for b in node.bases}
        # inheritance blast edges: every non-test class with its declared bases (standard-library and framework bases left out)
        skip_bases = {"object", "Object", "Exception", "BaseException", "type", "Enum", "IntEnum", "StrEnum",
                      "BaseModel", "ABC", "Protocol", "TypedDict", "Generic"}
        declared = [b for b in (_unparse(x).split(".")[-1] for x in node.bases) if b and b not in skip_bases]
        if not self.is_test and not self.is_migration:
            self.out.types.append(TypeDecl(id=f"{self.repo}:{self.path}::{node.name}", repo=self.repo, service=self.service,
                                           name=node.name, file=self.path, line=node.lineno, bases=declared, kind="class"))
        if bases & {"Enum", "IntEnum", "StrEnum"}:
            vals = [_literal(st.value) for st in node.body if isinstance(st, ast.Assign) and len(st.targets) == 1
                    and isinstance(st.targets[0], ast.Name) and _literal(st.value) is not None]
            if vals:
                self.out.enums[node.name] = vals
        if "BaseModel" in bases:
            fields = {}
            for st in node.body:
                if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                    fields[st.target.id] = py_field(st.annotation, st.value)
            self.out.schemas.append(Schema(
                id=f"{self.service}:schema:{node.name}", service=self.service, repo=self.repo,
                name=node.name, fields=fields, file=self.path, line=node.lineno))
        self.visit_body([n for n in node.body if not isinstance(n, ast.AnnAssign)],
                        scope + [node.name], node.name)

    def _nested_routes(self, node) -> list:
        """Route handlers declared inside this function: Flask's application factory (def create_app(): app = Flask(...); @app.route(...)
        def index()), FastAPI's create_app, a register_routes(app) helper. They are separate functions with their own endpoints; they
        may sit inside with / if / try blocks. A handler nested in another handler is found when that one is visited."""
        found: list = []

        def has_route(f) -> bool:
            return any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and (d.func.attr in HTTP_VERBS or d.func.attr == "route")
                       and bool(d.args) and _const_str(d.args[0]) is not None for d in f.decorator_list)

        def walk(body):
            for st in body:
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if has_route(st):
                        found.append(st)
                    else:
                        walk(st.body)                       # a helper that declares the handlers (def setup(): ... def handler())
                elif isinstance(st, ast.ClassDef):
                    continue
                else:
                    for fld in ("body", "orelse", "finalbody"):
                        walk(getattr(st, fld, None) or [])
                    for h in getattr(st, "handlers", None) or []:
                        walk(h.body)

        walk(node.body)
        return found

    def visit_function(self, node, scope):
        qual = ".".join(scope + [node.name])
        fid = f"{self.repo}:{self.path}::{qual}"
        nested = self._nested_routes(node)
        inside = {id(x) for r in nested for x in ast.walk(r)}      # their calls belong to them, not to the function that declares them
        own = self._own_class(node, scope)
        calls, code_calls = [], []                                 # code_calls: without Python's built-ins (see PY_BUILTINS)
        for sub in ast.walk(node):
            if id(sub) in inside:
                continue
            if isinstance(sub, ast.Call):
                f = sub.func
                if isinstance(f, (ast.Name, ast.Attribute)):
                    calls.append(f.id if isinstance(f, ast.Name) else f.attr)
                    if self._call_ref(f, own) is not None:
                        code_calls.append(calls[-1])
        h = hashlib.sha1(ast.dump(node).encode()).hexdigest()[:16]
        if self.is_test and node.name.startswith("test"):
            self.add_test(node, fid, calls)
        else:
            # FastAPI runs a parameter's dependencies before the function (Depends(get_db), Annotated[User, Depends(get_current_user)],
            # dependencies=[Depends(check)] on the route, an alias such as CurrentUser): they are calls although nothing calls them by name
            a_ = node.args
            deps = []
            for x in a_.posonlyargs + a_.args + a_.kwonlyargs:
                deps += _dependency_names(x.annotation)
                ann = x.annotation
                if isinstance(ann, (ast.Name, ast.Attribute)):
                    nm = _unparse(ann).split(".")[-1]
                    deps += self.out.dep_aliases.get(nm, []) or ([f"dep:{nm}"] if nm not in self.module_names and nm[:1].isupper() else [])
            for d in list(a_.defaults) + [x for x in a_.kw_defaults if x is not None]:
                deps += _dependency_names(d)
            for dec in node.decorator_list:
                for kw in (dec.keywords if isinstance(dec, ast.Call) else []):
                    if kw.arg == "dependencies":
                        deps += _dependency_names(kw.value)
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and isinstance(dec.func.value, ast.Name):
                    deps += self.router_deps.get(dec.func.value.id, [])
            self.out.functions.append(Function(id=fid, repo=self.repo, file=self.path, qualname=qual,
                                               line=node.lineno, hash=h, calls=sorted(set(code_calls + deps)),
                                               signature=_signature(node), body_hash=_body_hash(node), filters=item_filters(node),
                                               statuses=raised_statuses(node), end_line=getattr(node, "end_lineno", None),
                                               reads=self._reads(node), receivers=self._receivers(node, scope, deps, inside)))
            self.maybe_endpoint(node, fid, qual)
            if not self.is_migration:
                self.out.data_refs += function_refs(node, fid, self.path, scope, self.out)
            self.local = self._local_consts(node)
            self.fn_statuses[fid] = checked_statuses(node)      # plan B6b: the statuses this function checks on a response
            for stmt in node.body:          # body only: decorators are route declarations, not calls
                for sub in ast.walk(stmt):
                    if isinstance(sub, ast.Call) and id(sub) not in inside:
                        self.maybe_callsite(sub, fid)
                        self.maybe_event(sub, fid)
            self.local = {}
            for inner in nested:                                   # route handlers declared inside (application factory)
                self.visit_function(inner, scope + [node.name])
        # other nested functions are attributed to the enclosing function (not separately extracted)

    def _local_consts(self, fn) -> dict:
        """Names a function assigns one resolvable value to (base = os.getenv("ORDERS_URL"), url = "https://..."), so a call built from
        them resolves like one built from a module constant. A name assigned two different values is left out: never a guess."""
        seen: dict = {}
        for n in ast.walk(fn):
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                tgt, val = n.targets[0].id, n.value
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value is not None:
                tgt, val = n.target.id, n.value
            else:
                continue
            c = self._const_ref(val) if not (isinstance(val, ast.Name) and val.id in self.consts) else self.consts[val.id]
            seen.setdefault(tgt, set()).add(c)
        return {k: next(iter(v)) for k, v in seen.items() if len(v) == 1 and None not in v}

    def _name_const(self, n):
        if isinstance(n, ast.Name):
            if n.id in getattr(self, "local", {}):
                return self.local[n.id]                    # a local name shadows a module name, as in Python
            return self.consts.get(n.id)
        return None

    # ---- endpoints ------------------------------------------------------------------
    def maybe_endpoint(self, node, fid, qual):
        for dec in node.decorator_list:
            if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                continue
            attr, owner = dec.func.attr, dec.func.value
            methods = None
            if attr in HTTP_VERBS:
                methods = [attr.upper()]
            elif attr == "route":
                methods = ["GET"]
                for kw in dec.keywords:
                    if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                        methods = [(_const_str(e) or "").upper() for e in kw.value.elts]
            if not methods or not dec.args:
                continue
            path = _const_str(dec.args[0])
            if path is None:
                continue
            if isinstance(owner, ast.Name) and owner.id in self.router_prefix:
                path = self.router_prefix[owner.id] + path
            resp, status, auth = None, None, []
            for kw in dec.keywords:
                if kw.arg == "response_model":
                    resp = _unparse(kw.value)
                elif kw.arg == "status_code":
                    status = _status_of(kw.value) or (_literal(kw.value) if isinstance(_literal(kw.value), int) else None)
                elif kw.arg == "dependencies" and isinstance(kw.value, (ast.List, ast.Tuple)):
                    auth += [_unparse(d) for d in kw.value.elts if _is_auth_dependency(d)]
            a_ = node.args
            for d in list(a_.defaults) + [x for x in a_.kw_defaults if x is not None]:
                if _is_auth_dependency(d):
                    auth.append(_unparse(d))
            shape = None
            if resp:
                shape = "list" if re.match(r"(typing\.)?(List|list|Sequence|Set|set|Tuple|tuple)\[", resp) else "object"
            reqs = []
            pos_defaults = [None] * (len(node.args.args) - len(node.args.defaults)) + list(node.args.defaults)
            for a, dflt in zip(node.args.args, pos_defaults):
                if a.annotation is not None and _call_name(_param_call(a.annotation, dflt)) not in PARAM_CALLS - {"Body"} | {"Depends", "Security"}:
                    reqs.append(_unparse(a.annotation))
            params = template_path_params(path, self._params(node, path))
            for m in methods:
                np_ = normalize_path(path, self.strip)
                self.out.endpoints.append(Endpoint(
                    id=f"{self.service}:{m} {np_}", service=self.service, repo=self.repo, method=m,
                    path=path, norm_path=np_, handler=qual, handler_id=fid, file=self.path,
                    line=node.lineno, response_schema=resp, request_schemas=reqs, params=params, response_shape=shape,
                    success_status=status, auth=sorted(set(auth)),
                    router=self._router_id(owner) if isinstance(owner, ast.Name) else None))

    def _params(self, node, path: str) -> list:
        """Path, query and header parameters of a handler with their rules. A parameter typed with a request model is the body: it is
        dropped at assembly, when the repository's models are known."""
        a = node.args
        pos = a.posonlyargs + a.args
        defaults = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
        out = []
        for arg, dflt in list(zip(pos, defaults)) + list(zip(a.kwonlyargs, a.kw_defaults)):
            if arg.arg in ("self", "cls") or arg.annotation is None:
                continue
            call = _param_call(arg.annotation, dflt)
            kind = _call_name(call)
            if (_unparse(arg.annotation).split(".")[-1] in SKIP_PARAM_TYPES or kind in ("Depends", "Security", "Body", "Form", "File")
                    or "UploadFile" in _type_names(_unparse(arg.annotation)) or _DI_MARKER.search(_unparse(arg.annotation))):
                continue
            where = ("header" if kind == "Header" else "cookie" if kind == "Cookie"
                     else "path" if re.search(r"\{" + re.escape(arg.arg) + r"(:[^}]*)?\}", path) else "query")
            alias = next((_const_str(k.value) for k in call.keywords if k.arg == "alias"), None) if call is not None else None
            name = alias or arg.arg
            if where == "header" and not alias and not any(k.arg == "convert_underscores" and _literal(k.value) is False for k in call.keywords):
                name = arg.arg.replace("_", "-")               # FastAPI's Header() turns x_request_id into x-request-id
            f = py_field(arg.annotation, dflt)
            if where == "path":
                f["required"] = True
            out.append({"name": name, "in": where, **f, **({"explicit": True} if kind in PARAM_CALLS else {})})
        return out

    # ---- event producers and consumers (FR-019) -----------------------------------------
    def _topic(self, n) -> Optional[str]:
        if isinstance(n, ast.Name) and n.id in self.consts and self.consts[n.id][0] == "literal":
            return self.consts[n.id][1]
        return _const_str(n)

    def maybe_event(self, call: ast.Call, fid: Optional[str]):
        f, name = call.func, _call_name(call)
        owner = _unparse(f.value) if isinstance(f, ast.Attribute) else ""
        topics, kind = [], None
        if name in ("send", "produce", "send_and_wait") and isinstance(f, ast.Attribute) and re.search(r"produc|kafka|publisher", owner, re.I) and call.args:
            topics, kind = [self._topic(call.args[0])], "produces"
        elif name in ("KafkaConsumer", "AIOKafkaConsumer"):
            topics, kind = [self._topic(a) for a in call.args], "consumes"
        elif name == "subscribe" and re.search(r"consum|kafka", owner, re.I):
            arg = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "topics"), None)
            elts = arg.elts if isinstance(arg, (ast.List, ast.Tuple, ast.Set)) else [arg] if arg is not None else []
            topics, kind = [self._topic(a) for a in elts], "consumes"
        for t in topics:
            if t and EVENT_TOPIC.match(t):
                self.out.events.append({"kind": kind, "topic": t, "function_id": fid, "file": self.path, "line": call.lineno, "via": f"{owner}.{name}".strip(".")})

    # ---- outbound call sites ----------------------------------------------------------
    def maybe_callsite(self, call: ast.Call, fid: Optional[str]):
        f = call.func
        if not isinstance(f, ast.Attribute):
            return
        owner = _unparse(f.value)
        # generated client call:  <client_var>.<operation>(...)
        if owner in self.client_vars:
            pkg, cls = self.client_vars[owner]
            self.out.callsites.append(CallSite(
                id=f"{self.repo}:{self.path}:{call.lineno}", repo=self.repo, service=self.service,
                file=self.path, line=call.lineno, function_id=fid, method=None, norm_path=None,
                base_kind=None, base_value=None, client_pkg=pkg, client_attr=f.attr, client_cls=cls,
                handles_statuses=self._handled_statuses(fid)))
            return
        root = owner.split(".")[0].split("(")[0]
        if f.attr not in HTTP_VERBS and f.attr != "request":
            return
        if root not in CLIENT_ROOTS and not owner.endswith(("client", "session", "http")):
            return
        # an ORM session's get/delete takes a model class, an HTTP client's a URL: session.get(Item, id) is a database read
        first = call.args[0] if call.args else None
        fname = _unparse(first).split(".")[-1] if isinstance(first, (ast.Name, ast.Attribute)) else ""
        is_class = fname[:1].isupper() and any(c.islower() for c in fname) and fname not in self.consts      # Item, not BASE_URL
        if f.attr != "request" and is_class and (ORM_RECEIVERS.match(owner.split(".")[-1]) or self._orm_module()):
            return
        url_like = isinstance(first, (ast.Constant, ast.JoinedStr, ast.BinOp)) or (isinstance(first, ast.Name) and first.id in self.consts)
        if f.attr != "request" and not url_like and ORM_RECEIVERS.match(owner.split(".")[-1]) and self._orm_module():
            return                                    # session.delete(item), db.get(model_id) in a module that uses an ORM
        args = list(call.args)
        method = f.attr.upper() if f.attr != "request" else None
        if f.attr == "request" and args:
            m = _const_str(args[0])
            method = m.upper() if m else None
            args = args[1:]
        if not args:
            return
        path, bk, bv, reason = self.parse_url(args[0])
        self.out.callsites.append(CallSite(
            id=f"{self.repo}:{self.path}:{call.lineno}", repo=self.repo, service=self.service,
            file=self.path, line=call.lineno, function_id=fid, method=method,
            norm_path=normalize_path(path, self.strip) if path is not None else None,
            base_kind=bk, base_value=bv, reason=reason, handles_statuses=self._handled_statuses(fid)))

    def _handled_statuses(self, fid) -> list:
        return list(self.fn_statuses.get(fid) or [])

    def _orm_module(self) -> bool:
        return any(m.split(".")[0] in ("sqlalchemy", "sqlmodel", "django", "peewee", "tortoise", "pony", "mongoengine")
                   for m in self.import_modules)

    def _base_of(self, n):
        if self._name_const(n):
            return self._name_const(n)
        if isinstance(n, ast.Attribute) and _unparse(n.value) in ("settings", "config", "cfg"):
            return ("config_key", n.attr)
        c = self._const_ref(n)
        return c

    def parse_url(self, n):
        """-> (path_template|None, base_kind, base_value, reason)"""
        # resolve a bare name to a module constant (or a function-local one)
        nc = self._name_const(n)
        if nc and nc[0] == "literal":
            n = ast.Constant(nc[1])
        s = _const_str(n)
        if s is not None:
            if s.startswith(("http://", "https://")):
                u = urlsplit(s)
                return (u.path or "/", "host", u.hostname, None)
            return (s, None, None, "base URL not present in call")
        if isinstance(n, ast.JoinedStr):
            parts = []
            for v in n.values:
                if isinstance(v, ast.Constant):
                    parts.append(("s", v.value))
                else:
                    parts.append(("v", v.value))  # FormattedValue.value
            return self._from_parts(parts)
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            flat = []

            def walk(x):
                if isinstance(x, ast.BinOp) and isinstance(x.op, ast.Add):
                    walk(x.left); walk(x.right)
                elif _const_str(x) is not None:
                    flat.append(("s", _const_str(x)))
                else:
                    flat.append(("v", x))
            walk(n)
            return self._from_parts(flat)
        return (None, None, None, f"URL expression not statically resolvable: {_unparse(n)[:60]}")

    def _from_parts(self, parts):
        base_kind = base_val = None
        reason = None
        path = ""
        i = 0
        if parts and parts[0][0] == "v":
            c = self._base_of(parts[0][1])
            if c and c[0] == "literal" and c[1].startswith(("http://", "https://")):
                u = urlsplit(c[1]); base_kind, base_val = "host", u.hostname; path += u.path
            elif c:
                base_kind, base_val = c
            else:
                reason = f"base expression not resolvable: {_unparse(parts[0][1])[:40]}"
                return (None, None, None, reason)
            i = 1
        elif parts and parts[0][0] == "s" and parts[0][1].startswith(("http://", "https://")):
            # literal URL start, possibly with variables later
            lit = parts[0][1]
            u = urlsplit(lit)
            base_kind, base_val = "host", u.hostname
            path += lit[len(f"{u.scheme}://{u.netloc}"):]
            i = 1
        for kind, v in parts[i:]:
            path += v if kind == "s" else "{}"
        if not path.startswith("/"):
            return (None, base_kind, base_val, "path does not start with a literal segment")
        return (path, base_kind, base_val, None)

    # ---- tests ----------------------------------------------------------------------------
    def add_test(self, node, fid, calls):
        http, bodies = [], []
        for sub in ast.walk(node):
            if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr in HTTP_VERBS and sub.args):
                owner = _unparse(sub.func.value)
                if owner in TEST_CLIENT_NAMES or owner.endswith("client"):
                    s = _const_str(sub.args[0])
                    if s is None and isinstance(sub.args[0], ast.JoinedStr):
                        p, _, _, _ = self.parse_url(sub.args[0])
                        s = p
                    if s and s.startswith("/"):
                        http.append([sub.func.attr.upper(), normalize_path(s, self.strip)])
                        body = next((k.value for k in sub.keywords if k.arg in ("json", "data")), None)
                        if isinstance(body, ast.Dict):
                            vals = {_const_str(k): _literal(v) for k, v in zip(body.keys, body.values)
                                    if _const_str(k) is not None and _literal(v) is not None}
                            bodies.append([sub.func.attr.upper(), normalize_path(s, self.strip),
                                           sorted(_const_str(k) for k in body.keys if _const_str(k) is not None), vals])
        self.out.tests.append(TestCase(
            id=fid, repo=self.repo, file=self.path, name=node.name, line=node.lineno,
            imports=sorted(set(self.import_modules) | set(self.imported_modules)), called=sorted(set(calls)), http_calls=http,
            statuses=asserted_statuses(node), literals=literal_values(node), bodies=bodies))
        self.out.api_examples += self.asserted_responses(node)

    def asserted_responses(self, node) -> list:
        """Expected responses a test states: r = client.post("/x", ...); assert r.status_code == 201; assert r.json()["status"] == "PENDING"
        (or body = r.json(); assert body["status"] == ...; or assert r.json() == {...}). One example per response variable."""
        calls, alias = {}, {}
        for sub in ast.walk(node):
            if isinstance(sub, ast.Assign) and len(sub.targets) == 1 and isinstance(sub.targets[0], ast.Name) and isinstance(sub.value, ast.Call):
                c, name = sub.value, sub.targets[0].id
                if isinstance(c.func, ast.Attribute) and c.func.attr in HTTP_VERBS and c.args:
                    owner = _unparse(c.func.value)
                    s = _const_str(c.args[0])
                    if (owner in TEST_CLIENT_NAMES or owner.endswith("client")) and s and s.startswith("/"):
                        calls[name] = (c.func.attr.upper(), normalize_path(s, self.strip), sub.lineno)
                elif isinstance(c.func, ast.Attribute) and c.func.attr == "json" and isinstance(c.func.value, ast.Name):
                    alias[name] = c.func.value.id

        def resp_var(n):
            """The response variable an expression reads: r.json() / body (= r.json()) -> 'r'."""
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "json" and isinstance(n.func.value, ast.Name):
                return n.func.value.id
            if isinstance(n, ast.Name) and n.id in alias:
                return alias[n.id]
            return None

        got: dict = {}
        for a in ast.walk(node):
            if not (isinstance(a, ast.Assert) and isinstance(a.test, ast.Compare) and len(a.test.ops) == 1 and isinstance(a.test.ops[0], ast.Eq)):
                continue
            left, right = a.test.left, a.test.comparators[0]
            if isinstance(left, ast.Attribute) and left.attr == "status_code" and isinstance(left.value, ast.Name):
                st = _status_of(right)
                if st:
                    got.setdefault(left.value.id, {})["status"] = st
                continue
            try:
                value = ast.literal_eval(right)
            except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
                continue
            var = resp_var(left)
            if var:
                if isinstance(value, dict):
                    got.setdefault(var, {})["full"] = value
                continue
            if isinstance(left, ast.Subscript):
                var, key = resp_var(left.value), _const_str(left.slice)
                if var and key is not None:
                    got.setdefault(var, {}).setdefault("fields", {})[key] = value
        out = []
        for var, g in sorted(got.items()):
            if var not in calls or not ("full" in g or g.get("fields")):
                continue
            method, path, line = calls[var]
            body = g.get("full") or g["fields"]
            if len(json.dumps(body, default=str)) > 4000:
                continue
            out.append({"method": method, "norm_path": path, "status": g.get("status"), "body": body, "partial": "full" not in g,
                        "source": "test", "test": node.name, "file": self.path, "line": line})
        return out


BINARY_EXT = (".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".gz", ".tar", ".jar", ".class", ".exe", ".dll",
              ".so", ".woff", ".woff2", ".ttf", ".pyc", ".bin", ".lock", ".svg")
TEXT_EXT = (".md", ".txt", ".yaml", ".yml", ".json", ".toml", ".cfg", ".gitignore", ".xml", ".properties", ".gradle", ".sql",
            ".mod", ".sum", ".csproj", ".sln", ".kts.lock", ".editorconfig", ".npmrc")


APP_CONFIG_NAMES = ("application.yml", "application.yaml", "bootstrap.yml", "bootstrap.yaml", "application.properties",
                    "bootstrap.properties")
_SPRING_NAME = re.compile(r"^\s*spring\.application\.name\s*[=:]\s*([^\s#]+)", re.M)


def is_service_config(path: str) -> bool:
    """Spring configuration files that can name the service (main resources only, never test resources)."""
    return path.rsplit("/", 1)[-1] in APP_CONFIG_NAMES and "/src/test/" not in "/" + path


def spring_application_name(files: dict) -> Optional[str]:
    """spring.application.name: the name a Spring service registers under and is addressed by from other services."""
    for path in sorted((p for p in files if is_service_config(p)), key=lambda p: (len(p), p)):
        text = files[path]
        name = None
        if path.endswith((".yml", ".yaml")):
            try:
                for doc in yaml.safe_load_all(text):
                    if not isinstance(doc, dict):
                        continue
                    name = ((doc.get("spring") or {}).get("application") or {}).get("name") if isinstance(doc.get("spring"), dict) else None
                    name = name or doc.get("spring.application.name")
                    if name:
                        break
            except yaml.YAMLError:
                continue
        else:
            m = _SPRING_NAME.search(text)
            name = m.group(1) if m else None
        if isinstance(name, str) and name.strip() and "${" not in name:
            return name.strip()
    return None


def _flatten(doc, prefix: str, out: dict) -> None:
    if isinstance(doc, dict):
        for k, v in doc.items():
            _flatten(v, f"{prefix}.{k}" if prefix else str(k), out)
    elif doc is not None:
        out.setdefault(prefix, doc)


_SHARED = re.compile(r"(?:^|/)(?:shared|config-repo)/([A-Za-z0-9][A-Za-z0-9._-]*)\.(?:yml|yaml|properties)$")
_CONTEXT_KEYS = ("server.servlet.context-path", "server.context-path", "server.servlet.contextPath")


def is_shared_config(path: str) -> bool:
    """A Spring Cloud Config repository's per-service file (shared/<service>.yml): it can set another service's context path."""
    return bool(_SHARED.search(path)) and "/src/test/" not in "/" + path


_PLACEHOLDER_DEFAULT = re.compile(r"\$\{[A-Za-z0-9_.\-]+:([^${}]*)\}")


def placeholder_default(v):
    """A Spring value written ${ENV_VAR:default} is the default unless the environment sets the variable: what the code itself says."""
    if isinstance(v, str):
        m = _PLACEHOLDER_DEFAULT.fullmatch(v.strip())
        if m:
            return m.group(1).strip()
    return v


def _context_of(props: dict) -> Optional[str]:
    for k in _CONTEXT_KEYS:
        v = placeholder_default(props.get(k))
        if isinstance(v, str) and re.fullmatch(r"/[A-Za-z0-9._~/-]*", v.strip()) and v.strip() != "/":
            return v.strip().rstrip("/")
    return None


def context_path(files: dict) -> Optional[str]:
    """server.servlet.context-path of this service's own main configuration: every route is served under it."""
    return _context_of(spring_properties({p: t for p, t in files.items() if is_service_config(p)}))


def external_context_paths(files: dict) -> dict:
    """service -> context path set for it in a configuration repository (Spring Cloud Config 'shared' files)."""
    out = {}
    for p, text in files.items():
        m = _SHARED.search(p)
        if not m or not is_shared_config(p):
            continue
        cp = _context_of(_props_of(p, text))
        if cp:
            out[m.group(1)] = cp
    return out


def _props_of(path: str, text: str) -> dict:
    props: dict = {}
    if path.endswith((".yml", ".yaml")):
        try:
            for doc in yaml.safe_load_all(text):
                _flatten(doc, "", props)
        except yaml.YAMLError:
            return {}
    else:
        for line in text.splitlines():
            if "=" in line and not line.lstrip().startswith(("#", "!")):
                k, v = line.split("=", 1)
                props.setdefault(k.strip(), v.strip())
    return props


def spring_properties(files: dict) -> dict:
    """Flattened Spring Boot main configuration (application/bootstrap .yml/.properties); the shortest path wins."""
    props: dict = {}
    for path in sorted((p for p in files if is_service_config(p)), key=lambda p: (len(p), p)):
        text = files[path]
        if path.endswith((".yml", ".yaml")):
            try:
                for doc in yaml.safe_load_all(text):
                    _flatten(doc, "", props)
            except yaml.YAMLError:
                continue
        else:
            for line in text.splitlines():
                m = re.match(r"^\s*([\w.\-\[\]]+)\s*[=:]\s*(.*?)\s*$", line)
                if m and not line.lstrip().startswith(("#", "!")):
                    props.setdefault(m.group(1), m.group(2))
    return props


_EMBEDDED_DB = re.compile(r"^jdbc:(h2|hsqldb|derby|sqlite)\b", re.I)
_JDBC = re.compile(r"^jdbc:(\w+):(?:thin:)?@?(?://)?([^/;:?]+)(?::(\d+))?(?:[/:;](.*))?$", re.I)


def jdbc_database_id(url: str) -> Optional[str]:
    """Identity of the database a JDBC URL names (driver://host:port/name), or None for embedded / unresolvable URLs."""
    url = str(url).strip()
    if not url.startswith("jdbc:") or "${" in url or _EMBEDDED_DB.match(url):
        return None
    m = _JDBC.match(url)
    if not m:
        return None
    driver, host, port, rest = m.group(1).lower(), m.group(2).lower(), m.group(3) or "", m.group(4) or ""
    dbm = re.search(r"databasename=([^;&]+)", rest, re.I)
    name = dbm.group(1) if dbm else re.split(r"[?;&]", rest)[0].lstrip("/")
    return f"{driver}://{host}{':' + port if port else ''}/{name.lower()}" if name else None


_RESOURCES = re.compile(r"(^|/)src/main/resources(/config)?/[^/]+$")


def service_folder(path: str) -> Optional[str]:
    """The folder a service-naming file belongs to: <folder>/src/main/resources/application.yml -> <folder>; <folder>/tia-services.yaml ->
    <folder>; a file at the repository root -> "". None for a file that names no service."""
    name = path.rsplit("/", 1)[-1]
    if name in ("tia-services.yaml", "tia-services.yml"):
        return path.rsplit("/", 1)[0] if "/" in path else ""
    if is_service_config(path):
        m = _RESOURCES.search(path)
        return path[:m.start()] if m else (path.rsplit("/", 1)[0] if "/" in path else "")
    return None


PYTHON_PROJECT_FILES = ("pyproject.toml", "setup.py", "setup.cfg")


def is_python_project_file(path: str) -> bool:
    """pyproject.toml / setup.py / setup.cfg of a Python project (not under tests, examples or node_modules) - plan C6."""
    p = "/" + path
    return (path.rsplit("/", 1)[-1] in PYTHON_PROJECT_FILES
            and not any(d in p for d in ("/node_modules/", "/tests/", "/test/", "/examples/", "/site-packages/")))


def python_project_name(path: str, text: str) -> Optional[str]:
    """[project] name / [tool.poetry] name (pyproject.toml), [metadata] name (setup.cfg), name="..." (setup.py)."""
    try:
        if path.endswith("pyproject.toml"):
            import tomllib
            doc = tomllib.loads(text)
            name = (doc.get("project") or {}).get("name") or ((doc.get("tool") or {}).get("poetry") or {}).get("name")
        elif path.endswith("setup.cfg"):
            import configparser
            cp = configparser.ConfigParser()
            cp.read_string(text)
            name = cp.get("metadata", "name", fallback=None)
        else:
            m = re.search(r"""\bname\s*=\s*["']([^"']+)["']""", text)
            name = m.group(1) if m else None
    except Exception:                           # an unreadable project file names nothing; the folder name is used
        name = None
    return name.strip() if isinstance(name, str) and name.strip() else None


def _python_project_roots(files: dict) -> dict:
    """{folder: service} for the Python projects of a repository (plan C6, 10 Dec 2026): each folder with pyproject.toml / setup.py /
    setup.cfg, named by the project's own name, else by the folder. The root tia-services.yaml can turn it off
    (python_project_roots: false)."""
    root_decl = files.get("tia-services.yaml") or files.get("tia-services.yml")
    if root_decl:
        try:
            doc = yaml.safe_load(root_decl) or {}
            if isinstance(doc, dict) and doc.get("python_project_roots") is False:
                return {}
        except yaml.YAMLError:
            pass
    roots: dict = {}
    for path in sorted(p for p in files if is_python_project_file(p)):
        folder = path.rsplit("/", 1)[0] if "/" in path else ""
        if not folder:
            continue                                # a project at the repository root is the repository's own service
        name = python_project_name(path, files[path]) or folder.rsplit("/", 1)[-1]
        roots.setdefault(folder, name)
    return roots


_BUILD_MARKERS = {"pom.xml", "build.gradle", "build.gradle.kts", "package.json", "go.mod", "pyproject.toml", "requirements.txt", "setup.py",
                  "Gemfile", "composer.json", "Cargo.toml", "mix.exs", "deno.json"}
_NOT_A_SERVICE_DIR = {"node_modules", "vendor", "tests", "test", "examples", "example", "docs", "doc", ".github", "samples", "sample", "e2e", "build"}


def docker_service_roots(paths) -> dict:
    """{folder: service name} for the deployable services of a monorepo, read from file names alone: a folder holding both a Dockerfile and
    its own build file (pom.xml, package.json, go.mod, a .csproj ...) is a service. Empty unless at least two such folders exist (one is the
    repository's own service); a folder inside another candidate belongs to it. The name is the folder's, with its parent when two share a name."""
    by_folder: dict = {}
    for p in paths:
        parts = p.split("/")
        if len(parts) < 2 or any(seg in _NOT_A_SERVICE_DIR for seg in parts[:-1]):
            continue
        by_folder.setdefault("/".join(parts[:-1]), set()).add(parts[-1])
    cands = [f for f, names in by_folder.items()
             if any(n == "Dockerfile" or n.startswith("Dockerfile.") or n.endswith(".Dockerfile") for n in names)
             and (names & _BUILD_MARKERS or any(n.endswith((".csproj", ".fsproj")) for n in names))]
    cands = sorted(f for f in cands if not any(o != f and f.startswith(o + "/") for o in cands))
    if len(cands) < 2:
        return {}
    base = [f.rsplit("/", 1)[-1] for f in cands]
    return {f: (b if base.count(b) == 1 else "-".join(f.split("/")[-2:])) for f, b in zip(cands, base)}


def with_docker_roots(smap: dict, paths) -> dict:
    """The service map plus the Dockerfile-and-build-file folders as service roots; what an owner or Spring already named keeps its name."""
    extra = docker_service_roots(paths)
    if not extra:
        return smap
    roots = {**extra, **(smap.get("service_roots") or {})}
    return {**smap, "service_roots": roots} if len(set(roots.values())) >= 2 and len(roots) >= 2 else smap


def service_roots(files: dict) -> dict:
    """A repository that holds several services (a monorepo): {folder: service} for every sub-folder named by its own tia-services.yaml
    (service:) or Spring spring.application.name, or holding a Python project (pyproject.toml / setup.py / setup.cfg; plan C6). Empty
    unless at least two different services live in two different folders: a repository with one service keeps one name, as before."""
    roots: dict = {}
    declared: set = set()                                          # folders an owner named in tia-services.yaml: never renamed
    for folder, name in _python_project_roots(files).items():      # lowest precedence: an owner's or Spring's name wins below
        roots[folder] = name
    python_only = set(roots)
    for path in sorted(files):
        folder = service_folder(path)
        if not folder:
            continue
        name = None
        if path.endswith(("tia-services.yaml", "tia-services.yml")):
            try:
                doc = yaml.safe_load(files[path]) or {}
                name = doc.get("service") if isinstance(doc, dict) else None
            except yaml.YAMLError:
                name = None
        else:
            name = spring_application_name({path: files[path]})
        owner = path.endswith(("tia-services.yaml", "tia-services.yml"))
        if isinstance(name, str) and name.strip() and (folder not in roots or folder in python_only):
            roots[folder] = name.strip()
            python_only.discard(folder)
            if owner:
                declared.add(folder)
        elif isinstance(name, str) and name.strip() and owner:
            roots[folder] = name.strip()                      # an owner's own declaration wins over the framework's name
            declared.add(folder)
    roots = _distinct_copies(roots, declared)
    return roots if len(set(roots.values())) >= 2 and len(roots) >= 2 else {}


def _distinct_copies(roots: dict, declared: set) -> dict:
    """Copies of one project in several folders (KF-V2/.../ingest and KF-V3/.../ingest, both kbfabric-ingest) are different services: each
    gets the shortest trailing part of its folder that tells it apart (kbfabric-ingest@KFabric-Ingestion-V2). A name an owner declared in
    tia-services.yaml is kept as given."""
    by_name: dict = {}
    for folder, name in roots.items():
        by_name.setdefault(name, []).append(folder)
    out = dict(roots)
    for name, folders in by_name.items():
        copies = [f for f in folders if f not in declared]
        if len(folders) < 2 or not copies:
            continue
        parts = {f: f.split("/") for f in folders}
        depth = next((k for k in range(1, max(len(p) for p in parts.values()) + 1)
                      if len({"/".join(p[-k:]) for p in parts.values()}) == len(folders)), None)
        for f in copies:
            out[f] = f"{name}@{'/'.join(parts[f][-depth:]) if depth else f}"
    return out


def service_for(path: str, roots: dict, default: str) -> str:
    """The service of one file: the deepest service folder containing it, else the repository's service."""
    best = max((r for r in roots if path == r or path.startswith(r + "/")), key=len, default=None) if roots else None
    return roots[best] if best is not None else default


def read_service_map(files: dict) -> dict:
    """Service identity + service map (R4) come from the owner-maintained tia-services.yaml; a Spring service without one
    is named by its spring.application.name. The database a service maps tables in is the declared ``database:`` or, for a
    Spring service, the one named by a literal spring.datasource.url."""
    smap: dict = {}
    for name in ("tia-services.yaml", "tia-services.yml"):
        if name in files:
            try:
                smap = yaml.safe_load(files[name]) or {}
            except yaml.YAMLError:
                smap = {}
            if not isinstance(smap, dict):
                smap = {}
    cat = catalog_service_map(files)                      # Backstage catalog-info.yaml: a fallback for what tia-services.yaml does not say
    for k_from, k_to in (("service", "service"), ("owner", "owner"), ("criticality", "criticality")):
        if cat.get(k_from) and not smap.get(k_to):
            smap = {**smap, k_to: cat[k_from]}
    roots = service_roots(files)
    if roots:
        smap = {**smap, "service_roots": roots}
    if not smap.get("service"):
        # in a repository holding several services, a sub-folder's spring.application.name names that folder's service, not the repository
        spring = spring_application_name({p: t for p, t in files.items() if service_folder(p) == ""} if roots else files)
        if spring:
            smap = {**smap, "service": spring}
    props = spring_properties(files)
    if smap.get("database"):
        smap = {**smap, "database": str(smap["database"]).strip().lower(), "database_source": "declared"}
    else:
        db = jdbc_database_id(props["spring.datasource.url"]) if "spring.datasource.url" in props else None
        if db:
            smap = {**smap, "database": db, "database_source": "datasource_url"}
    naming = [str(v) for k, v in props.items() if k.startswith("spring.jpa.hibernate.naming")]
    if any("SpringPhysicalNamingStrategy" not in v and "CamelCaseToUnderscoresNamingStrategy" not in v
           and "SpringImplicitNamingStrategy" not in v and "ImplicitNamingStrategyJpaCompliantImpl" not in v for v in naming):
        smap = {**smap, "jpa_custom_naming": True}
    return smap


SOURCE_EXT = (".py", ".java")
_LOCK_FILE = re.compile(r"(^|/)([^/]*-lock\.json|[^/]*\.lock\.json|pnpm-lock\.ya?ml|composer\.lock)$", re.I)


def maybe_specification(path: str) -> bool:
    """A YAML / JSON file that may be an OpenAPI document whatever its name (plan B1): read, and recognised by its content. Pact
    contracts (contracts/*.json, read at assembly) and lock files are not."""
    name = path.rsplit("/", 1)[-1]
    return (is_openapi_candidate(path) and not (path.startswith("contracts/") and path.endswith(".json"))
            and not _LOCK_FILE.search(path) and not is_service_config(path)
            and name not in ("tia-services.yaml", "tia-services.yml", "catalog-info.yaml", "catalog-info.yml")
            and not path.startswith(".github/"))


def is_extractable(path: str) -> bool:
    """Files whose facts are extracted per file and cached: Python and Java source, SQL and Liquibase migrations, front-end templates
    and scripts, written test cases, and YAML / JSON files that may be OpenAPI documents."""
    return (path.endswith(SOURCE_EXT) or adapter_for(path) is not None or is_data_file(path) or is_sql_source(path)
            or is_connector_path(path) or is_testcase_file(path) or maybe_specification(path) or is_event_schema_file(path)
            or is_ui_file(path) or is_graphql_path(path) or is_proto_file(path))


def extract_source(repo: str, service: str, path: str, text: str, strip_prefixes: tuple = ()) -> RepoExtract:
    """Facts from one source or migration file in any supported language."""
    if path.endswith(".java"):
        part = extract_java_file(repo, service, path, text, strip_prefixes)
    elif path.endswith(".py"):
        part = extract_file(repo, service, path, text, strip_prefixes)
    elif is_connector_path(path):
        # FR-042: Kafka Connect connector configurations (Scala goes through the structural adapter; its Spark / Kafka Streams pipelines are
        # added by stream_facts below)
        part = RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION)
        ev, acc, fns, unk = connector_facts(repo, path, text)
        part.events, part.sql_access, part.functions, part.data_unknowns = ev, acc, fns, unk
        part.files_analysed = 1 if fns else 0
    elif is_proto_file(path):                                        # protobuf / gRPC services, messages, HTTP rules
        part = extract_proto(repo, service, path, text, strip_prefixes)
    elif is_graphql_file(path, text):                                # GraphQL SDL or introspection JSON (before the JSON readers)
        part = extract_graphql(repo, service, path, text, strip_prefixes)
    elif path.lower().endswith((".graphql", ".graphqls", ".gql")):     # client operations only: no schema to read here
        part = RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION)
        part.non_python_files = 1
    elif maybe_specification(path) and is_openapi_file(path, text):      # B1: recognised by its content, whatever its name
        part = extract_openapi(repo, service, path, text, strip_prefixes)
    elif maybe_specification(path) and is_asyncapi_file(path, text):    # before the JSON-schema reader: events/*.json may be AsyncAPI
        part = extract_asyncapi(repo, service, path, text, strip_prefixes)
    elif is_event_schema_file(path):
        part = RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION)
        sch = parse_event_schema(path, text)
        if sch:
            part.event_schemas.append({"id": f"{service}:eschema:{sch['name']}", **sch, "file": path, "line": 1})
            part.files_analysed = 1
    elif is_testcase_file(path):
        part = RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION)
        try:
            part.manual_tests = parse_testcases(path, text)
            part.files_analysed = 1
        except ValueError as e:
            part.files_failed.append({"file": path, "error": f"test cases: {e}"})
    elif adapter_for(path) is not None:
        # Go / C# / Kotlin / TypeScript-JavaScript (and installed third-party adapters); a front-end script is ALSO read for pages
        part = run_adapter(adapter_for(path), repo, service, path, text, strip_prefixes)
        part.extractor_version = EXTRACTOR_VERSION
        if is_ui_file(path):
            part.ui_facts = extract_ui_file(path, text)
            if part.ui_facts:
                part.files_analysed = 1
    elif is_ui_file(path):
        part = RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION)
        part.ui_facts = extract_ui_file(path, text)
        if part.ui_facts or path.lower().endswith((".html", ".htm", ".vue")):
            part.files_analysed = 1
        else:
            part.non_python_files = 1          # a script with no page in it (e.g. Node server code) is still not analysed
    elif is_sql_source(path) and not is_data_file(path):
        part = RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION)
    elif maybe_specification(path) and not is_data_file(path):
        part = RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION)   # YAML / JSON, not a specification
    else:
        part = extract_data_file(repo, service, path, text)
    _sql_lineage(part, path, text)
    if path.endswith((".py", ".java", ".kt", ".kts", ".scala")):
        ev, acc, jobs, unk = stream_facts(repo, path, text, part.functions)
        part.events += ev
        part.sql_access += acc
        part.functions += jobs
        part.data_unknowns += unk
        if jobs or ev:
            part.files_analysed = part.files_analysed or 1
    if framework_of(path):                              # Rails / Laravel / Phoenix route files: endpoints at assembly (tia.extract_routes)
        part.route_facts = route_facts(path, text)
        if part.route_facts:
            part.files_analysed = part.files_analysed or 1
    part.secrets_withheld = scrub_extract(part)          # secrets in source never reach the cache, the graph or a report
    return part


def _sql_lineage(part: RepoExtract, path: str, text: str) -> None:
    """FR-041: stored procedures / views / triggers defined in SQL files, and SQL embedded in the functions of a source file. A statement
    that is read replaces the generic 'raw SQL not analysed' entry for it; dynamic SQL stays an unknown."""
    if is_sql_source(path):
        procs, unk = parse_definitions(path, text)
        if procs:
            part.procedures += procs
            part.files_analysed = part.files_analysed or 1
        part.data_unknowns += unk
        return
    if not part.functions or part.migrations:
        return
    acc, unk, covered = embedded_sql(path, text, part.functions)
    part.sql_access += acc
    part.data_unknowns += unk
    if covered:
        spans = [(f.line, f.end_line or f.line, f.id) for f in part.functions]
        read_fns = {fid for fid, _ in covered}

        def owner(line):
            inside = [s for s in spans if s[0] <= line <= s[1]]
            return min(inside, key=lambda s: s[1] - s[0])[2] if inside else None
        part.data_unknowns = [u for u in part.data_unknowns if not (u.get("kind") == "raw_sql" and owner(u.get("line") or 0) in read_fns)]
        # a SQL-text library (JDBC, Spring JDBC, EntityManager native queries) whose every statement in this file was read is analysed now;
        # one with any dynamic statement, and libraries that do not take SQL text (jOOQ, MyBatis mappers, MongoDB, Redis), stay unknowns
        if not unk:
            sql_text_libs = ("JDBC", "Spring JDBC", "JPA EntityManager", "Spring Data JDBC")
            part.data_unknowns = [u for u in part.data_unknowns if not (u.get("kind") == "data_access_library"
                                                                        and u["reason"].split(" is used here")[0] in sql_text_libs)]


# ---- syntax newer than the interpreter TIA runs on -------------------------------------------------------------------------------
_EXCEPT_NO_PARENS = re.compile(r"^(\s*except\*?\s+)(?!\()([A-Za-z_][\w.]*(?:\s*,\s*[A-Za-z_][\w.]*)+)(\s*:)")    # PEP 758 (3.14)
_TYPE_ALIAS = re.compile(r"^(\s*)type\s+([A-Za-z_]\w*)\s*(?=[\[=])")                                          # PEP 695 (3.12)
_GENERIC_DEF = re.compile(r"^(\s*(?:async\s+)?(?:def|class)\s+[A-Za-z_]\w*)\[")                              # PEP 695 (3.12)


def _drop_brackets(line: str, start: int) -> str:
    """Remove the [...] that opens at `start` (type parameters), nested brackets included."""
    depth = 0
    for i in range(start, len(line)):
        depth += {"[": 1, "]": -1}.get(line[i], 0)
        if depth == 0:
            return line[:start] + line[i + 1:]
    return line


_STRING_PREFIXES = {"r", "u", "b", "br", "rb", "f", "fr", "rf"}
_GENERIC_OPEN = re.compile(r"^[ \t]*(?:async\s+)?(?:def|class)\s+[A-Za-z_]\w*\[", re.M)


def _string_end(text: str, i: int, quote: str, raw: bool) -> int:
    """The index after a plain string literal whose body starts at i."""
    n = len(text)
    while i < n:
        if text.startswith(quote, i):
            return i + len(quote)
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == "\n" and len(quote) == 1:
            return i
        i += 1
    return n


def _fstring_end(text: str, i: int, quote: str, raw: bool, enclosing: frozenset = frozenset()) -> tuple:
    """(the index after an f-string whose body starts at i, whether it needs Python 3.12: a replacement field holding, anywhere in it
    (nested strings included), the quote of this or an enclosing f-string or a backslash; or a comment or, in a one-line f-string, a
    line break - PEP 701)."""
    n, newer = len(text), False
    forbidden = enclosing | {quote[0]}

    def field(j: int) -> int:                            # j: after "{"; returns after the matching "}"
        nonlocal newer
        depth = 0
        while j < n:
            c = text[j]
            if c in "([{":
                depth += 1
            elif c in ")]":
                depth -= 1
            elif c == "}":
                if depth == 0:
                    return j + 1
                depth -= 1
            elif c == ":" and depth == 0 and text[j + 1:j + 2] != "=":
                j += 1                                   # the format specification: text and nested fields up to the closing }
                while j < n and text[j] != "}":
                    if text[j] == "{":
                        j = field(j + 1)
                        continue
                    if text[j] == "\n" and len(quote) == 1:
                        newer = True
                    j += 1
                return j + 1
            elif c in "\\#":
                newer = True
            elif c == "\n" and len(quote) == 1:
                newer = True
            elif c in "'\"":
                q = c * 3 if text.startswith(c * 3, j) else c
                k = j - 1
                while k >= 0 and text[k].isalpha():
                    k -= 1
                prefix = text[k + 1:j].lower()
                prefix = prefix if prefix in _STRING_PREFIXES else ""
                if "f" in prefix:
                    end, inner = _fstring_end(text, j + len(q), q, "r" in prefix, forbidden)
                else:
                    end, inner = _string_end(text, j + len(q), q, "r" in prefix), False
                seg = text[j:end]
                if inner or "\\" in seg or any(ch in seg for ch in forbidden):
                    newer = True                         # an enclosing quote or a backslash in a field: 3.12 only
                j = end
                continue
            j += 1
        return n

    while i < n:
        if text.startswith(quote, i):
            return i + len(quote), newer
        c = text[i]
        if c == "\\" and (not raw or text[i + 1:i + 2] in ("'", '"', "\\")):
            i += 2                                       # (in a raw f-string a backslash still keeps a quote from closing it)
            continue
        if c == "{":
            if text[i + 1:i + 2] == "{":
                i += 2
                continue
            i = field(i + 1)
            continue
        if c == "\n" and len(quote) == 1:
            return i, newer
        i += 1
    return n, newer


def _neutralise_new_fstrings(text: str) -> str:
    """Each f-string that only Python 3.12 reads (PEP 701) becomes an empty string with the same line breaks; the rest of the file is
    unchanged. Only for reading the structure: such an f-string's own text is not needed."""
    out, i, n, last = [], 0, len(text), 0
    while i < n:
        c = text[i]
        if c == "#":
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if c.isalpha() or c == "_":
            j = i
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            word = text[i:j]
            if j < n and text[j] in "'\"" and word.lower() in _STRING_PREFIXES:
                q = text[j] * 3 if text.startswith(text[j] * 3, j) else text[j]
                raw = "r" in word.lower()
                if "f" in word.lower():
                    end, newer = _fstring_end(text, j + len(q), q, raw)
                    if newer:
                        lines = text.count("\n", i, end)
                        out.append(text[last:i])
                        out.append('""' if not lines else '"""' + "\n" * lines + '"""')
                        last = end
                    i = end
                else:
                    i = _string_end(text, j + len(q), q, raw)
                continue
            i = j
            continue
        if c in "'\"":
            q = c * 3 if text.startswith(c * 3, i) else c
            i = _string_end(text, i + len(q), q, False)
            continue
        i += 1
    out.append(text[last:])
    return "".join(out)


def _drop_type_parameters(text: str) -> str:
    """def f[\\n T,\\n](...) / class C[\\n T\\n]: type parameters over several lines (3.12) removed; their line breaks move into the
    parameter list that follows (or an empty base list), so every line keeps its number."""
    out, last = [], 0
    for m in _GENERIC_OPEN.finditer(text):
        start = m.end() - 1
        if start < last:
            continue
        depth, j = 0, start
        while j < len(text):
            depth += {"[": 1, "]": -1}.get(text[j], 0)
            if depth == 0:
                break
            j += 1
        if j >= len(text):
            break
        breaks = "\n" * text.count("\n", start, j)
        out.append(text[last:start])
        if text[j + 1:j + 2] == "(":
            out.append("(" + breaks)
            last = j + 2
        else:
            out.append("(" + breaks + ")")
            last = j + 1
    out.append(text[last:])
    return "".join(out)


def _modernise(text: str) -> str:
    """Rewrite syntax added after Python 3.11 into an equivalent 3.11 form (line numbers stay the same): except A, B: without brackets
    (3.14), type X = ... aliases and def f[T] / class C[T] type parameters, on one line or several (3.12), and f-strings that only 3.12
    reads (their text is dropped). Only for reading the structure."""
    text = _drop_type_parameters(_neutralise_new_fstrings(text))
    out = []
    for line in text.split("\n"):
        line = _EXCEPT_NO_PARENS.sub(lambda m: f"{m.group(1)}({m.group(2)}){m.group(3)}", line)
        m = _TYPE_ALIAS.match(line)
        if m:
            rest = line[m.end():]
            if rest.startswith("["):
                rest = _drop_brackets(rest, 0)
            line = f"{m.group(1)}{m.group(2)}{rest}"
        m = _GENERIC_DEF.match(line)
        if m:
            line = _drop_brackets(line, m.end() - 1)
        out.append(line)
    return "\n".join(out)


def _newer_syntax_hint(text: str, e: SyntaxError) -> str:
    """For a file that does not parse: the Python TIA runs on, when the file may be valid in a newer one (syntax _modernise does not
    rewrite). Not said for a file that is not Python 3 at all (print statements)."""
    import sys
    if re.search(r"^\s*print\s+[\"'\w]", text, re.M):
        return ""
    return f" (if the file is valid Python, it uses syntax newer than Python {sys.version_info.major}.{sys.version_info.minor}, which TIA runs on)"


def parse_python(text: str, path: str) -> ast.Module:
    """ast.parse, and when the file uses syntax newer than this interpreter, the same file with that syntax rewritten (see _modernise).
    A file that still does not parse raises the original error."""
    try:
        return ast.parse(text, filename=path)
    except SyntaxError as first:
        modern = _modernise(text)
        if modern == text:
            raise
        try:
            return ast.parse(modern, filename=path)
        except SyntaxError:
            raise first from None


# ---- a file's shape outside its functions (classifies an edit that changes no function) ----------------------------------------
DATA_CLASS_BASES = {"BaseModel", "SQLModel", "TypedDict", "NamedTuple", "Model", "Schema", "Document", "Struct", "BaseSettings"}


def _fh(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def _no_docstring(body: list) -> list:
    return body[1:] if body and isinstance(body[0], ast.Expr) and _const_str(body[0].value) is not None else body


def python_file_facts(tree: ast.Module) -> dict:
    """Comments and formatting are not in the syntax tree, and functions are compared on their own: what is left is module-level
    assignments (by name), other module-level statements, imports, and each class's declaration and fields. Type annotations count only
    where they declare data (dataclasses, pydantic / SQLModel models, TypedDict, NamedTuple)."""
    module, other, imports, classes = {}, [], [], {}

    def visit_class(node: ast.ClassDef, scope: list):
        q = ".".join(scope + [node.name])
        bases = {_unparse(b).split(".")[-1] for b in node.bases}
        decs = [_unparse(d) for d in node.decorator_list]
        data_like = bool(bases & DATA_CLASS_BASES) or any("dataclass" in d or d.split("(")[0].endswith(("attr.s", "define", "frozen")) for d in decs)
        fields, rest = {}, []
        for st in _no_docstring(node.body):
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(st, ast.ClassDef):
                visit_class(st, scope + [node.name])
            elif isinstance(st, ast.Assign) and all(isinstance(t, ast.Name) for t in st.targets):
                for t in st.targets:
                    fields[t.id] = _fh(ast.dump(st.value))
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                if st.value is not None or data_like:
                    fields[st.target.id] = _fh(ast.dump(st.annotation) if data_like else "", ast.dump(st.value) if st.value else "")
            elif not isinstance(st, ast.Pass):
                rest.append(ast.dump(st))
        classes[q] = {"decl": _fh(node.name, *[ast.dump(b) for b in node.bases], *[ast.dump(k) for k in node.keywords],
                                  *[ast.dump(d) for d in node.decorator_list], *rest), "fields": fields}

    for st in _no_docstring(tree.body):
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(st, ast.ClassDef):
            visit_class(st, [])
        elif isinstance(st, (ast.Import, ast.ImportFrom)):
            imports.append(ast.dump(st))
        elif isinstance(st, ast.If) and _unparse(st.test).endswith("TYPE_CHECKING"):
            imports.append(ast.dump(st))                                  # imports for the type checker only
        elif isinstance(st, ast.Assign) and all(isinstance(t, ast.Name) for t in st.targets):
            for t in st.targets:
                module[t.id] = _fh(ast.dump(st.value))
        elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
            if st.value is not None:
                module[st.target.id] = _fh(ast.dump(st.value))
        else:
            other.append(ast.dump(st))
    return {"module": module, "other": _fh(*other) if other else "", "imports": _fh(*sorted(imports)) if imports else "",
            "classes": classes}


def extract_file(repo: str, service: str, path: str, text: str, strip_prefixes: tuple = ()) -> RepoExtract:
    """Facts from one Python file, as a partial RepoExtract. Depends only on (repo, service, path, text, strip)."""
    out = RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION)
    try:
        tree = parse_python(text, path)
    except SyntaxError as e:
        out.files_failed.append({"file": path, "error": f"SyntaxError line {e.lineno}" + _newer_syntax_hint(text, e)})
        return out
    out.files_analysed = 1
    out.file_facts[path] = python_file_facts(tree)
    tool = migration_tool(tree)
    v = _FileVisitor(repo, service, path, tree, out, strip_prefixes)
    v.is_migration = tool is not None
    v.run()
    if not tool:
        out.django_facts, view_config, serializers = django_file_facts(repo, path, tree, v.is_test, service)
        out.functions += view_config
        have = {s.name for s in out.schemas}
        out.schemas += [s for s in serializers if s.name not in have]
    if tool:
        mig = (alembic_migration if tool == "alembic" else django_migration)(repo, service, path, tree)
        if mig is not None:
            out.migrations.append(mig)
    return out


def migration_tool(tree: ast.Module) -> Optional[str]:
    """'alembic' / 'django' when the module imports the migration framework, else None."""
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module:
            names = [a.name for a in n.names]
            if n.module.startswith("alembic") and ("op" in names or n.module.startswith("alembic.op")):
                return "alembic"
            if n.module == "django.db" and "migrations" in names or n.module.startswith("django.db.migrations"):
                return "django"
        elif isinstance(n, ast.Import) and any(a.name.startswith("alembic") for a in n.names):
            return "alembic"
    return None


def _same_module(a: str, b: str) -> bool:
    """Module names as one file and its importer see them: backend.app.api.routes.items and app.api.routes.items are the same module."""
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def _same_router(a: str, b: str) -> bool:
    (ma, _, va), (mb, _, vb) = a.partition(":"), b.partition(":")
    return va == vb and _same_module(ma, mb)


def resolve_router_prefixes(out: RepoExtract, strip: tuple = ()) -> None:
    """A FastAPI router included with include_router(router, prefix="/users") (or a Flask blueprint registered with url_prefix) serves its
    routes under that prefix, through every router it is included into in turn. A prefix TIA cannot read (settings.API_V1_STR) adds
    nothing, as before; a router included twice serves its routes under both prefixes."""
    if not out.router_includes:
        return

    def prefixes(rid: str, seen: frozenset) -> list:
        incs = [r for r in out.router_includes if _same_router(r["router"], rid)]
        if not incs:
            return [""]
        res = []
        for r in incs:
            if r["parent"] is None or r["parent"] in seen:
                res.append(r["prefix"] or "")
                continue
            res += [p + (r["prefix"] or "") for p in prefixes(r["parent"], seen | {rid})]
        return sorted(set(res))

    eps = []
    for e in out.endpoints:
        pres = prefixes(e.router, frozenset()) if e.router else [""]
        for pre in pres:
            if not pre:
                eps.append(e)
                continue
            path = pre.rstrip("/") + ("" if e.path.startswith("/") or not e.path else "/") + e.path
            np_ = normalize_path(path, strip)
            eps.append(dataclasses.replace(e, path=path, norm_path=np_, id=f"{e.service}:{e.method} {np_}"))
    out.endpoints = eps


def resolve_dependency_params(out: RepoExtract) -> None:
    """A handler parameter typed with a dependency alias (current_user: CurrentUser, an Annotated[User, Depends(get_current_user)]) is
    supplied by the framework, not sent by the caller: it is not an input. An alias whose dependencies are named like an authentication
    check (get_current_user, verify_token) makes the endpoint an authenticated one."""
    aliases = out.dep_aliases
    if not aliases:
        return
    for e in out.endpoints:
        if e.source != "code" or not e.params:
            continue
        keep, auth = [], []
        for p in e.params:
            names = _type_names(p.get("type") or "") & set(aliases)
            if names and not p.get("explicit"):
                auth += [f"{n}: {', '.join(aliases[n])}" for n in sorted(names) if any(AUTH_NAME.search(d) for d in aliases[n])]
                continue
            keep.append(p)
        if len(keep) != len(e.params):
            e.params = keep
        if auth:
            e.auth = sorted(set(e.auth) | set(auth))


def resolve_dependencies(out: RepoExtract) -> None:
    """A parameter typed with a dependency alias declared in another file (current_user: CurrentUser) runs that alias's dependencies."""
    for f in out.functions:
        if any(c.startswith("dep:") for c in f.calls):
            names = {n for c in f.calls if c.startswith("dep:") for n in out.dep_aliases.get(c[4:], [])}
            f.calls = sorted({c for c in f.calls if not c.startswith("dep:")} | names)
            f.receivers = sorted(set(f.receivers) | {f"~#{n}" for n in names})


def flag_duplicate_routes(out: RepoExtract) -> None:
    """The same method and path declared by two handlers of one service: a caller, a test or a change cannot be told apart between them.
    Reported as a route TIA cannot resolve (and never compared as if they were one endpoint)."""
    by_id: dict = {}
    for e in out.endpoints:
        if e.source == "code":
            by_id.setdefault(e.id, []).append(e)
    # one handler registered twice for the same route (gin's "" and "/" variants of a group root) is one endpoint
    drop = {id(x) for es in by_id.values() for x in es[1:] if len({y.handler_id for y in es}) == 1}
    if drop:
        out.endpoints = [e for e in out.endpoints if id(e) not in drop]
        by_id = {k: es[:1] if len({y.handler_id for y in es}) == 1 else es for k, es in by_id.items()}
    for eid, es in sorted(by_id.items()):
        handlers = sorted({(x.file, x.line, x.handler) for x in es})
        if len(handlers) > 1:
            where = ", ".join(f"{f}:{ln}" for f, ln, _ in handlers[:4])
            out.route_unknowns.append({"file": handlers[0][0], "line": handlers[0][1],
                                       "reason": f"{es[0].method} {es[0].path} is declared by {len(handlers)} handlers ({where}): calls, tests and "
                                                 "changes cannot be told apart between them (an include prefix TIA cannot read?)"})


_API_INTERFACE = re.compile(r"Api(Delegate|Controller)?$")     # what openapi-generator names the interface a controller implements


def operation_handlers(out: RepoExtract) -> dict:
    """Specified operations served by a function the code never routes itself: the framework routes the specification to it.
    * Connexion (Python): operationId `app.get_pets` (or `x-openapi-router-controller: app` with `get_pets`) is function get_pets of module
      app; a class method (`api.Pets.search`) works too.
    * openapi-generator "API first" (Java / Kotlin): the controller implements the generated interface (OwnersApi, PetsApiDelegate) whose
      method of the operation id carries the mapping; the interface itself is generated at build time, so only its implementation is in
      the repository.
    -> {spec endpoint id: Function}. Only an unambiguous match links; several candidates are listed as an unknown, never guessed."""
    from .testcases import is_test_path
    funcs = [f for f in out.functions if not is_test_path(f.file)]
    py_by_qual: dict = {}
    jv_by_name: dict = {}
    api_classes = {t.name for t in out.types if any(_API_INTERFACE.search(b) for b in t.bases)}
    for f in funcs:
        if f.file.endswith(".py"):
            mod = f.file[:-3].replace("/", ".")
            mod = mod[: -len(".__init__")] if mod.endswith(".__init__") else mod
            py_by_qual.setdefault(f.qualname, []).append((mod, f))
        elif f.file.endswith((".java", ".kt")) and "." in f.qualname:
            cls, _, meth = f.qualname.rpartition(".")
            if cls.rsplit(".", 1)[-1] in api_classes:
                jv_by_name.setdefault(meth, []).append(f)
    out_map: dict = {}
    for e in out.endpoints:
        if e.source != "openapi" or not e.doc or not e.doc.get("operation_id"):
            continue
        oid = e.doc["operation_id"].strip()
        ctl = (e.doc.get("controller") or "").strip()
        full = f"{ctl}.{oid}" if ctl and not oid.startswith(ctl + ".") else oid
        cands: list = []
        if "." in full:                                       # Connexion: module path, then the function (or Class.method)
            parts = full.split(".")
            for k in range(len(parts) - 1, 0, -1):
                mod, qual = ".".join(parts[:k]), ".".join(parts[k:])
                cands = [f for m, f in py_by_qual.get(qual, []) if m == mod or m.endswith("." + mod)]
                if cands:
                    break
        else:
            cands = jv_by_name.get(oid, [])
        if len(cands) == 1:
            out_map[e.id] = cands[0]
        elif len(cands) > 1:
            out.route_unknowns.append({"file": e.file, "line": e.line, "kind": "spec_operation",
                                       "reason": f"{e.method} {e.path}: operation '{oid}' matches {len(cands)} functions "
                                                 f"({', '.join(sorted(f.file + ':' + str(f.line) for f in cands)[:3])}); none is linked"})
    return out_map


def merge_specifications(out: RepoExtract) -> None:
    """The same endpoint declared by the code and by an OpenAPI document: one endpoint with the code's structure, and the document's
    description, deprecation and documented errors. What the document declares is kept in spec_contract to compare (drift).
    An operation the code does not route itself but serves (Connexion, openapi-generator interfaces: ``operation_handlers``) becomes
    a code endpoint routed by the specification (routed_by "openapi"): its handler is that function, so a change to it reaches the
    endpoint, its consumers and its tests."""
    spec_by_id = {e.id: e for e in out.endpoints if e.source == "openapi"}
    spec_fields = {s.name: s.fields for s in out.schemas if s.file.lower().endswith((".yaml", ".yml", ".json"))}

    def contract(s):
        return {"params": [dict(p) for p in s.params if p.get("name")],      # with their rules: inputs when the code declares none
                "success_status": s.success_status, "request_schemas": list(s.request_schemas), "response_schema": s.response_schema,
                "request_fields": {k: v.get("type") for n in s.request_schemas for k, v in (spec_fields.get(n) or {}).items()},
                "response_fields": {k: v.get("type") for k, v in (spec_fields.get(s.response_schema) or {}).items()}}
    code_ids = set()
    for e in out.endpoints:
        if e.source != "code":
            continue
        code_ids.add(e.id)
        s = spec_by_id.get(e.id)
        if s is None:
            continue
        e.doc, e.deprecated, e.errors = s.doc, e.deprecated or s.deprecated, [dict(x) for x in s.errors]
        e.spec_file, e.spec_line = s.file, s.line
        e.spec_contract = contract(s)
    routed = operation_handlers(out)
    taken = {e.handler_id for e in out.endpoints if e.source == "code"}
    for sid, f in sorted(routed.items()):
        s = spec_by_id[sid]
        if sid in code_ids or f.id in taken:      # the code routes it itself (by path, or at another path: drift says so)
            continue
        code_ids.add(sid)
        out.endpoints.append(dataclasses.replace(
            s, source="code", routed_by="openapi", handler=f.qualname, handler_id=f.id, file=f.file, line=f.line,
            spec_file=s.file, spec_line=s.line, spec_contract=contract(s), errors=[dict(x) for x in s.errors],
            params=[dict(x) for x in s.params], request_schemas=list(s.request_schemas), auth=list(s.auth)))
    out.endpoints = [e for e in out.endpoints if e.source == "code" or e.id not in code_ids]


def assemble(repo: str, commit: str, tree_paths: list, smap: dict, service: str, per_file: dict,
             small_files: dict, strip: tuple = (), read_texts=None) -> RepoExtract:
    """Merge per-file facts into the repository extract. The same function serves full and incremental extraction,
    so an incremental result equals a full rescan by construction (AC-021).

    per_file:    path -> partial RepoExtract for every .py file (parsed or failed)
    small_files: path -> text for the files read in full anyway (contracts/*.json)
    """
    from .apiformats import detect_unread
    from .testrunners import detect as detect_test_runners
    out = RepoExtract(repo=repo, service=service, commit=commit, extractor_version=EXTRACTOR_VERSION, service_map=smap,
                      strip_prefixes=list(strip), service_roots=dict(smap.get("service_roots") or {}),
                      test_runners=detect_test_runners(tree_paths),      # from file names only: how an agent runs one test
                      api_documents_unread=detect_unread(tree_paths))    # API descriptions TIA does not read: blind spots
    for path in sorted(tree_paths):
        if is_extractable(path):
            part = per_file[path]
            out.files_analysed += part.files_analysed
            out.files_failed += part.files_failed
            out.endpoints += part.endpoints
            out.schemas += part.schemas
            out.callsites += part.callsites
            out.functions += part.functions
            out.tests += part.tests
            out.clients += part.clients
            out.typed_calls += part.typed_calls
            out.unsupported_clients += part.unsupported_clients
            out.entities += part.entities
            out.migrations += part.migrations
            out.data_unknowns += part.data_unknowns
            out.repositories += part.repositories
            out.data_refs += part.data_refs
            out.secrets_withheld += part.secrets_withheld
            out.non_python_files += part.non_python_files
            out.enums.update(part.enums)
            out.ui_facts += part.ui_facts
            out.manual_tests += part.manual_tests
            out.api_examples += part.api_examples
            out.events += part.events
            out.event_schemas += part.event_schemas
            out.sql_access += part.sql_access
            out.procedures += part.procedures
            out.types += part.types
            out.django_facts += part.django_facts
            out.route_facts += part.route_facts
            out.route_unknowns += part.route_unknowns
            out.file_facts.update(part.file_facts)
            out.router_includes += part.router_includes
            out.dep_aliases.update(part.dep_aliases)
            out.advice += part.advice
            out.js_bases.update(part.js_bases)
            for lang, n in (part.structure_only or {}).items():
                out.structure_only[lang] = out.structure_only.get(lang, 0) + n
        elif path.startswith("contracts/") and path.endswith(".json"):
            try:
                c = json.loads(small_files[path])
                c["_file"] = path
                out.contracts.append(c)
            except (json.JSONDecodeError, KeyError, TypeError):
                out.files_failed.append({"file": path, "error": "invalid JSON contract"})
        elif not path.endswith(TEXT_EXT + BINARY_EXT):
            out.non_python_files += 1
    resolve_django(out, strip)                 # Django url modules point at views in other files: routes are known only now
    resolve_routes(out, strip)                 # Rails / Laravel / Phoenix routes name controller methods of other files
    if out.js_bases or any(c.base_kind == "import" for c in out.callsites):
        from .lang.typescript import resolve_js_bases
        resolve_js_bases(out, strip)           # JavaScript calls whose base URL is a constant of another module
    # Spring Boot's spring.jersey.application-path wins over @ApplicationPath for the JAX-RS resources of the service it configures
    for root, files_ in ([(r, {p: t for p, t in small_files.items() if service_for(p, out.service_roots, "") == out.service_roots[r]})
                          for r in sorted(out.service_roots)] or [(None, small_files)]):
        jp = placeholder_default(spring_properties({p: t for p, t in files_.items() if is_service_config(p)}).get("spring.jersey.application-path"))
        if isinstance(jp, str) and re.fullmatch(r"/?[A-Za-z0-9._~/-]*", jp.strip()):
            svc = out.service if root is None else out.service_roots[root]
            out.router_includes = [r for r in out.router_includes if r["router"] != f"jaxrs:{svc}"] + [
                {"router": f"jaxrs:{svc}", "parent": None, "prefix": "/" + jp.strip().strip("/"), "file": None, "line": None}]
    resolve_router_prefixes(out, strip)        # FastAPI include_router / Flask register_blueprint prefixes live in other files
    if any(e.handler_hint for e in out.endpoints):
        from .lang.golang import resolve_handlers
        resolve_handlers(out)                  # Go handlers registered through a variable or another package are declared in other files
    resolve_dependencies(out)                  # FastAPI dependency aliases (CurrentUser) are declared in other files
    resolve_dependency_params(out)             # ... and such a parameter is not an input; an auth alias makes the endpoint authenticated
    resolve_advice(out)                        # Spring @ControllerAdvice applies to the handlers of every controller
    # a Spring service with server.servlet.context-path serves every route under it: that is the path its consumers call (applied before
    # the specifications are merged: a specification's servers URL already holds the context path)
    # (in a monorepo, each service folder has its own configuration and so its own context path)
    roots = out.service_roots
    scopes = [(r, {p: t for p, t in small_files.items() if service_for(p, roots, "") == roots[r]}) for r in sorted(roots)] if roots \
        else [(None, small_files)]
    for root, files_ in scopes:
        cp = context_path(files_)
        if root is None:
            out.context_path = cp
        if not cp:
            continue
        inside = (lambda f: True) if root is None else (lambda f, r=root: f == r or f.startswith(r + "/"))
        for e in out.endpoints:
            if e.file.endswith(".java") and inside(e.file):
                e.path = cp + ("" if e.path.startswith("/") else "/") + e.path
                e.norm_path = normalize_path(e.path, strip)
                e.id = f"{e.service}:{e.method} {e.norm_path}"
        for t in out.tests:                                   # MockMvc paths are relative to the servlet: put them under the same context
            if t.file.endswith(".java") and inside(t.file):
                t.http_calls = [[v, p if p.startswith(normalize_path(cp, strip)) else normalize_path(cp + p, strip)]
                                for v, p in t.http_calls]
    resolve_spec_refs(out, read_texts)        # OpenAPI references to other files of the repository (plan B3)
    # a specification declares what the code may also declare: the code wins on structure (the specification can be out of date) and
    # the specification adds its description, deprecation and documented errors, and what it declares, for drift (plan B7)
    link_grpc(out)                             # gRPC methods (and their HTTP rules) to the servicer / ImplBase / Unimplemented*Server method
    merge_specifications(out)
    link_graphql(out)                          # GraphQL root fields to their resolvers (before undeclared schemas are dropped)
    code_schemas = {s.name for s in out.schemas if not s.file.lower().endswith((".yaml", ".yml", ".json", ".proto"))}
    out.schemas = [s for s in out.schemas if s.name not in code_schemas or not s.file.lower().endswith((".yaml", ".yml", ".json", ".proto"))]
    resolve_data(out, smap)                    # ORM mappings, repositories and migrations need facts from several files
    resolve_clients(out, smap)                 # Java: Feign / shared-client calls need declarations from other files
    keep_reachable_schemas(out)
    # keep only declared schemas as endpoint request schemas
    names = {s.name for s in out.schemas}
    for e in out.endpoints:
        e.request_schemas = sorted({n for r in e.request_schemas for n in _type_names(r) if n in names})
        e.params = [{k: v for k, v in p.items() if k != "explicit"} for p in e.params                # a model parameter is the body,
                    if p.get("explicit") or not (_type_names(p["type"]) & names)]                    # Optional or not; Query()/Header() never
        if e.response_schema:
            # response_model=List[X] / list[X] -> X
            for nm in names:
                if nm == e.response_schema or f"[{nm}]" in e.response_schema:
                    e.response_schema = nm
                    break
            else:
                e.response_schema = e.response_schema if e.response_schema in names else None
    flag_duplicate_routes(out)
    out.external_context_paths = external_context_paths(small_files)
    out.ui_pages = assemble_pages(out.ui_facts, repo)
    assign_topics(out, smap)
    link_asyncapi(out)                         # AsyncAPI events and messages: duplicates collapsed, schema files take precedence
    out.endpoints.sort(key=lambda e: e.id)
    out.schemas.sort(key=lambda s: s.id)
    out.callsites.sort(key=lambda c: c.id)
    out.functions.sort(key=lambda f: f.id)
    out.tests.sort(key=lambda t: t.id)
    out.types.sort(key=lambda t: t.id)
    return out


def extract_repo(repo: str, commit: str, files: dict[str, str], strip_prefixes: tuple = ()) -> RepoExtract:
    """Extract all entities for one repository at one revision (full rescan)."""
    smap = with_docker_roots(read_service_map(files), list(files))
    service = smap.get("service", repo)
    roots = smap.get("service_roots") or {}
    per_file = {p: extract_source(repo, service_for(p, roots, service), p, files[p], strip_prefixes) for p in files if is_extractable(p)}
    return assemble(repo, commit, list(files), smap, service, per_file,
                    {p: t for p, t in files.items() if (p.startswith("contracts/") and p.endswith(".json")) or is_service_config(p) or is_shared_config(p)
                     or is_python_project_file(p)},
                    strip_prefixes, read_texts=lambda paths: {p: files[p] for p in paths if p in files})
