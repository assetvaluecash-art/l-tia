"""Go adapter (PRD FR-040: net/http, chi, gin; also echo and gorilla/mux).

Routes: http.HandleFunc / mux.HandleFunc / mux.Handle ("GET /orders/{id}" method patterns of Go 1.22 included), chi r.Get/Post/...,
gin router.GET/POST/..., echo e.GET/..., gorilla r.HandleFunc(path, h).Methods("GET"). Outbound calls: http.Get/Post/Head,
http.NewRequest(method, url, ...), client.Get/Post; a URL built from a variable that holds os.Getenv("X") resolves through the config key X.
Request bodies: json.NewDecoder(r.Body).Decode(&v) and gin's c.ShouldBindJSON/BindJSON(&v) name v's struct type. Schemas: structs with
json tags (field names from the tag); validate:"..." (go-playground) and binding:"..." (gin) give required and constraints.
Tests: Test* functions in *_test.go; httptest.NewRequest(method, path, ...) gives the HTTP calls they make.
"""
from __future__ import annotations

import re

import tree_sitter_go

from ..models import TypeDecl, normalize_path
from .common import (add_callsite, add_endpoint, add_function, add_schema, add_test, new_extract, parser, string_value, template_path,
                     text_of, walk)

_P = parser(tree_sitter_go.language())
VERBS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}
CHI = {"Get": "GET", "Post": "POST", "Put": "PUT", "Delete": "DELETE", "Patch": "PATCH", "Head": "HEAD"}
CLIENT_VERBS = {"Get": "GET", "Post": "POST", "Head": "HEAD", "PostForm": "POST"}
# a router created here has no prefix of its own (gin.Default(), echo.New(), chi.NewRouter(), ...)
ROOT_CTORS = re.compile(r"^(gin\.(Default|New)|echo\.New|chi\.NewRouter|mux\.NewRouter|fiber\.New|http\.NewServeMux)$")



def _unqualified(t):
    """models.Customer -> Customer, []models.Customer -> []Customer: schemas are known by their struct name."""
    return re.sub(r"^(\[\])?\w+\.", r"\1", t) if t else t


def _unwrapped(node):
    """A handler passed through middleware, api.APISessionRequired(getDrafts) / http.HandlerFunc(h): the function it wraps (its first
    argument, when that is a name), up to three wrappers deep; any other expression as it is. Mattermost wraps every handler so."""
    for _ in range(3):
        if node is None or node.type != "call_expression":
            break
        args = node.child_by_field_name("arguments")
        named = args.named_children if args is not None else []
        first = named[0] if named else None
        # the one argument, or a first argument that is a plain name (handlers.LoggingHandler(os.Stdout, h) is not unwrapped)
        if first is None or not (len(named) == 1 and first.type in ("identifier", "selector_expression", "call_expression")
                                 or first.type == "identifier"):
            break
        node = first
    return node


def _handler_hint(h: str, local_types: dict, local_ctors: dict, import_paths: dict, folder: str):
    """How to find, at assembly, a handler this file names but does not declare (Go resolves it across files and packages):
      listOrders              a function of the same package, maybe in another file      {"kind": "func", "dir": folder}
      handler.Health          a function of an imported package                          {"kind": "func", "import": path}
      h.Get  (h := pkg.T{} / &pkg.T{} / var h pkg.T / a parameter h *pkg.T)              {"kind": "method", "type": "T", ...}
      h.Get  (h := pkg.NewT(...))   the constructor's result type, read at assembly        {"kind": "method", "ctor": "NewT", ...}
      h.Get  (anything else, s.orders.Get)  only the method name: linked if one method has it {"kind": "method"}"""
    if not h or not re.fullmatch(r"[A-Za-z_][\w.]*", h):
        return None                                     # a call (ginSwagger.WrapHandler(...)), a literal: nothing to look up
    parts = h.split(".")
    if len(parts) == 1:
        return {"kind": "func", "dir": folder, "name": h}
    member = parts[-1]
    if len(parts) == 2 and parts[0] in import_paths:
        return {"kind": "func", "import": import_paths[parts[0]], "name": member}

    def where(qualified: str) -> dict:
        q, _, name = qualified.rpartition(".")
        return ({"import": import_paths[q]} if q in import_paths else {"dir": folder} if not q else {}), name

    if len(parts) == 2 and parts[0] in local_types:
        loc, t = where(local_types[parts[0]].lstrip("*[]"))
        return {"kind": "method", **loc, "type": t, "name": member}
    if len(parts) == 2 and parts[0] in local_ctors:
        loc, ctor = where(local_ctors[parts[0]])
        return {"kind": "method", **loc, "ctor": ctor, "name": member}
    return {"kind": "method", "name": member}


def resolve_handlers(out) -> None:
    """Link the routes whose handler another file declares (handler hints) to that function: by package folder and receiver type
    (exact), else, when only the method name is known, to the one method of the repository with that name (probable). A handler
    still not found stays as it was and is recorded in route_unknowns: an unresolved handler is never guessed between candidates."""
    eps = [e for e in out.endpoints if getattr(e, "handler_hint", None)]
    if not eps:
        return
    go = [f for f in out.functions if f.file.endswith(".go")]
    ids = {f.id for f in out.functions}
    by_dir: dict = {}
    by_method: dict = {}
    for f in go:
        d = f.file.rsplit("/", 1)[0] if "/" in f.file else ""
        by_dir[(d, f.qualname)] = f
        if "." in f.qualname:
            by_method.setdefault(f.qualname.split(".", 1)[1], []).append(f)
    dirs = sorted({d for d, _ in by_dir}, key=len, reverse=True)

    def folder_of(hint: dict):
        """An import path is the module path plus the package's folder below go.mod, which need not be the repository root
        (go.mod in app/: github.com/x/shop/handler is app/handler). The folder sharing the most trailing segments with the import path
        wins; a tie between folders is not guessed."""
        if "dir" in hint:
            return hint["dir"]
        segs = (hint.get("import") or "").split("/")
        best, score, tie = None, 0, False
        for d in dirs:
            ds = d.split("/") if d else []
            k = 0
            while k < min(len(ds), len(segs)) and ds[-1 - k] == segs[-1 - k]:
                k += 1
            if k > score:
                best, score, tie = d, k, False
            elif k == score and k:
                tie = True
        return best if score and not tie else None

    for e in eps:
        hint = dict(e.handler_hint)
        if e.handler_id in ids:                          # declared later in the same file: already right
            e.handler_hint = None
            continue
        d, found, how = folder_of(hint), None, None
        if hint["kind"] == "func" and d is not None:
            found, how = by_dir.get((d, hint["name"])), "exact"
        elif hint["kind"] == "method":
            t = hint.get("type")
            if not t and hint.get("ctor") and d is not None:
                ctor = by_dir.get((d, hint["ctor"]))
                ret = ((ctor.signature or {}).get("returns") or "") if ctor else ""
                m = re.match(r"\(?\s*\*?(?:\w+\.)?([A-Za-z_]\w*)", ret)
                t = m.group(1) if m and m.group(1) not in ("error", "func", "interface") else None
            if t and d is not None:
                found, how = by_dir.get((d, f"{t}.{hint['name']}")), "exact"
            if found is None:
                cands = [f for f in by_method.get(hint["name"], []) if not t or f.qualname == f"{t}.{hint['name']}"]
                if len(cands) == 1:
                    found, how = cands[0], "probable"
        if found is None:
            e.handler_hint = {**hint, "resolved": None}
            out.route_unknowns.append({"file": e.file, "line": e.line, "kind": "go_handler",
                                       "reason": f"{e.method} {e.path}: handler {e.handler} is declared in another file TIA could not "
                                                 "identify (its inputs, data and calls are not linked to the endpoint)"})
            continue
        e.handler_id, e.handler = found.id, found.qualname
        e.handler_hint = {**hint, "resolved": how}
        sig = found.signature or {}
        if not e.request_schemas and sig.get("request_type"):
            e.request_schemas = [sig["request_type"].lstrip("[]")]
        if not e.response_schema and sig.get("response_type"):
            r = sig["response_type"]
            e.response_schema, e.response_shape = r.lstrip("[]"), ("list" if r.startswith("[]") else "object")


def join_route(prefix: str, route: str) -> str:
    """A group prefix and a route registered on it: gin joins them as paths (Group("/customers").GET(":id") is /customers/:id), so a
    segment is never glued to the prefix; "" on a group is the group itself."""
    if not prefix or not route:
        return prefix + route
    if prefix.endswith("/") or route.startswith("/"):
        return prefix.rstrip("/") + "/" + route.lstrip("/")
    return prefix + "/" + route

def _tag(tag: str, key: str):
    m = re.search(key + r':"([^"]*)"', tag or "")
    return m.group(1) if m else None


def _field_rules(tag: str) -> tuple:
    required, c = False, {}
    for src in (_tag(tag, "validate"), _tag(tag, "binding")):
        for rule in (src or "").split(","):
            k, _, v = rule.partition("=")
            if k == "required":
                required = True
            elif k == "email":
                c["format"] = "email"
            elif k == "oneof" and v:
                c["allowed"] = v.split()
            elif k in ("max", "min", "gt", "gte", "lt", "lte") and v:
                try:
                    num = float(v)
                    num = int(num) if num.is_integer() else num
                except ValueError:
                    continue
                c[{"max": "max_length", "min": "min_length", "gt": "exclusive_minimum", "gte": "minimum", "lt": "exclusive_maximum",
                   "lte": "maximum"}[k]] = num
    return required, c


def extract_file(repo: str, service: str, path: str, text: str, strip: tuple = ()):
    out = new_extract(repo, service)
    tree = _P.parse(text.encode("utf-8"))
    root = tree.root_node
    if root.has_error and not any(c.type in ("function_declaration", "method_declaration") for c in root.children):
        out.files_failed.append({"file": path, "error": "Go source does not parse"})
        return out
    out.files_analysed = 1
    is_test = path.endswith("_test.go")
    # route groups (gin/echo .Group("/api")) passed into registration functions of other packages: a route registered on a parameter
    # gets its prefix from the callers (resolved at assembly, like FastAPI include_router); the package is the file's directory
    pkg = path.rsplit("/", 1)[0].replace("/", ".") if "/" in path else "main"
    imports: dict = {}
    import_paths: dict = {}                                                # alias -> the import path as written (handler hints)
    for n in walk(root):
        if n.type == "import_spec" and n.child_by_field_name("path") is not None:
            ip = text_of(n.child_by_field_name("path")).strip('"`')
            alias = text_of(n.child_by_field_name("name")) if n.child_by_field_name("name") is not None else ip.rsplit("/", 1)[-1]
            imports[alias] = ip.replace("/", ".")
            import_paths[alias] = ip
    folder = path.rsplit("/", 1)[0] if "/" in path else ""
    env_vars: dict = {}                                                    # variable -> config key (x := os.Getenv("X"))
    for n in walk(root):
        if n.type in ("var_spec", "const_spec", "short_var_declaration", "assignment_statement"):
            names = [c for c in (n.child_by_field_name("name"), n.child_by_field_name("left")) if c is not None]
            val = n.child_by_field_name("value") or n.child_by_field_name("right")
            if names and val is not None:
                vt = text_of(val)
                m = re.search(r'os\.(?:Getenv|LookupEnv)\("([^"]+)"\)', vt)
                lit = re.fullmatch(r'"(https?://[^"]*)"', vt.strip())
                for nm in re.findall(r"[A-Za-z_]\w*", text_of(names[0]))[:1]:
                    if m:
                        env_vars[nm] = ("config_key", m.group(1))
                    elif lit:
                        env_vars[nm] = ("literal", lit.group(1))
    # ---- schemas: structs with json tags ----------------------------------------------------------------------------------------
    for n in walk(root):
        if n.type == "type_spec" and n.child_by_field_name("type") is not None and n.child_by_field_name("type").type == "struct_type":
            fields = {}
            for fd in walk(n.child_by_field_name("type")):
                if fd.type != "field_declaration":
                    continue
                tag = text_of(fd.child_by_field_name("tag"))
                jname = (_tag(tag, "json") or "").split(",")[0]
                nm = text_of(fd.child_by_field_name("name"))
                if jname == "-" or not nm:
                    continue
                req, c = _field_rules(tag)
                typ = text_of(fd.child_by_field_name("type"))
                f = {"type": typ, "required": req}
                if typ.startswith("[]"):
                    f["multi"] = True
                if typ.startswith("*"):
                    f["nullable"] = True
                if c:
                    f["constraints"] = c
                fields[jname or nm] = f
            add_schema(out, service, repo, path, text_of(n.child_by_field_name("name")), fields, n.start_point[0] + 1)
            if not is_test:
                # struct embedding (Go's composition): the embedded types, unqualified, as the struct's bases (a gRPC server embeds
                # pb.UnimplementedXServer: tia.extract_proto.link_grpc finds the implementation through it)
                bases = []
                for fl in n.child_by_field_name("type").children:
                    for fd in (fl.children if fl.type == "field_declaration_list" else []):
                        if fd.type != "field_declaration" or any(c.type == "field_identifier" for c in fd.children):
                            continue
                        tag = fd.child_by_field_name("tag")
                        decl = text_of(fd)[: (tag.start_byte - fd.start_byte) if tag is not None else None]
                        m = re.match(r"\s*\*?\s*(?:\w+\.)?([A-Za-z_]\w*)", decl)
                        if m and m.group(1) not in bases:
                            bases.append(m.group(1))
                nm_ = text_of(n.child_by_field_name("name"))
                out.types.append(TypeDecl(id=f"{repo}:{path}::{nm_}", repo=repo, service=service, name=nm_, file=path,
                                          line=n.start_point[0] + 1, bases=bases, kind="class"))
    # ---- functions, routes, calls, tests ------------------------------------------------------------------------------------------
    funcs = {}
    for n in root.children:
        if n.type not in ("function_declaration", "method_declaration"):
            continue
        name = text_of(n.child_by_field_name("name"))
        recv = n.child_by_field_name("receiver")
        rtype = re.sub(r"[^A-Za-z0-9_]", "", text_of(recv).split()[-1]) if recv is not None and text_of(recv).split() else ""
        qual = f"{rtype}.{name}" if rtype else name
        fid = f"{repo}:{path}::{qual}"
        funcs[name] = fid
        body = n.child_by_field_name("body")
        calls, http = [], []
        params = n.child_by_field_name("parameters")
        sig = {"params": [{"name": text_of(p.child_by_field_name("name")), "kind": "positional", "type": text_of(p.child_by_field_name("type"))}
                          for p in (params.named_children if params is not None else []) if p.type == "parameter_declaration"],
               "returns": text_of(n.child_by_field_name("result")) or None}
        local_types = {}
        local_ctors = {}                                     # variable -> the constructor it was made with (h := handler.NewOrders(db))
        param_idx = {}
        for i, p in enumerate([p for p in (params.named_children if params is not None else []) if p.type == "parameter_declaration"]):
            ptype = text_of(p.child_by_field_name("type")).lstrip("*") if p.child_by_field_name("type") is not None else ""
            for c in p.children:
                if c.type == "identifier":
                    param_idx[text_of(c)] = i
                    if re.fullmatch(r"(?:\w+\.)?[A-Za-z_]\w*", ptype):
                        local_types[text_of(c)] = ptype      # func Register(r *gin.Engine, h *handler.Orders): h is a handler.Orders
        groups, roots = {}, set()
        for x in walk(body) if body is not None else []:
            if x.type in ("short_var_declaration", "assignment_statement", "var_spec"):
                left = x.child_by_field_name("left") or x.child_by_field_name("name")
                right = x.child_by_field_name("right") or x.child_by_field_name("value")
                lv = re.findall(r"[A-Za-z_]\w*", text_of(left))[:1] if left is not None else []
                rv = right.named_children[0] if right is not None and right.type == "expression_list" and right.named_children else right
                if lv and rv is not None and rv.type == "call_expression":
                    fn_ = rv.child_by_field_name("function")
                    if fn_ is not None and fn_.type == "selector_expression" and text_of(fn_.child_by_field_name("field")) == "Group":
                        a_ = rv.child_by_field_name("arguments").named_children if rv.child_by_field_name("arguments") is not None else []
                        if a_ and string_value(a_[0]) is not None:
                            groups[lv[0]] = (fn_.child_by_field_name("operand"), string_value(a_[0]))
                    elif fn_ is not None and ROOT_CTORS.match(text_of(fn_)):
                        roots.add(lv[0])

        def anchor(node, depth=0):
            """(kind, prefix): kind ("param", i) / ("root",) / ("unknown",) for a router expression of this function."""
            if node is None or depth > 12:
                return ("unknown",), ""
            if node.type == "identifier":
                v = text_of(node)
                if v in groups:
                    base, pre = groups[v]
                    a, p = anchor(base, depth + 1)
                    return a, join_route(p, pre)
                if v in param_idx:
                    return ("param", param_idx[v]), ""
                if v in roots:
                    return ("root",), ""
            elif node.type == "call_expression":
                fn_ = node.child_by_field_name("function")
                if fn_ is not None and fn_.type == "selector_expression" and text_of(fn_.child_by_field_name("field")) == "Group":
                    a_ = node.child_by_field_name("arguments").named_children if node.child_by_field_name("arguments") is not None else []
                    if a_ and string_value(a_[0]) is not None:
                        a, p = anchor(fn_.child_by_field_name("operand"), depth + 1)
                        return a, join_route(p, string_value(a_[0]))
                if fn_ is not None and ROOT_CTORS.match(text_of(fn_)):
                    return ("root",), ""
            return ("unknown",), ""
        for x in walk(body) if body is not None else []:
            if x.type == "var_spec" and x.child_by_field_name("type") is not None:
                local_types[text_of(x.child_by_field_name("name"))] = text_of(x.child_by_field_name("type")).lstrip("*")
            elif x.type == "short_var_declaration":
                m = re.match(r"\s*(\w+)\s*:=\s*&?(\[\])?((?:\w+\.)?\w+)\{", text_of(x))
                if m:
                    local_types[m.group(1)] = (m.group(2) or "") + m.group(3)
                else:
                    m = re.match(r"\s*(\w+)\s*(?:,\s*\w+\s*)?:=\s*&?((?:\w+\.)?New\w*)\(", text_of(x))
                    if m:
                        local_ctors[m.group(1)] = m.group(2)
            if x.type != "call_expression":
                continue
            fn = x.child_by_field_name("function")
            args = [a for a in (x.child_by_field_name("arguments").named_children if x.child_by_field_name("arguments") is not None else [])]
            fname = text_of(fn)
            last = fname.rsplit(".", 1)[-1]
            calls.append(last)
            line = x.start_point[0] + 1
            # ---- routes
            if last in ("HandleFunc", "Handle") and args and string_value(args[0]) is not None and not is_test:
                pat = string_value(args[0])
                verb, _, route = pat.partition(" ") if re.match(r"^[A-Z]+ /", pat) else ("", "", pat)
                methods = [verb] if verb in VERBS else []
                parent = x.parent
                mchain = text_of(parent.parent) if parent is not None and parent.parent is not None else ""
                mm = re.search(r'\.Methods\(([^)]*)\)', mchain)
                if mm:                                   # .Methods("POST") or .Methods(http.MethodPost) (Mattermost: every route read as GET)
                    methods = [(a or b).upper() for a, b in re.findall(r'"([A-Z]+)"|\bhttp\.Method([A-Z][a-z]+)\b', mm.group(1))] or methods
                h = text_of(_unwrapped(args[1])) if len(args) > 1 else ""
                hint = None if h in funcs else _handler_hint(h, local_types, local_ctors, import_paths, folder)
                for m_ in methods or ["GET"]:
                    add_endpoint(out, service, repo, path, m_, route, h, funcs.get(h, f"{repo}:{path}::{h}"), line, strip)
                    out.endpoints[-1].handler_hint = hint
            elif (last in CHI or last.upper() in VERBS and last.isupper()) and len(args) >= 2 and string_value(args[0]) is not None \
                    and fname.split(".")[0] not in ("http", "client", "c", "ctx") and not fname.startswith("http.") and not is_test:
                verb = CHI.get(last, last.upper())
                h = text_of(_unwrapped(args[-1]))
                if args[-1].type == "func_literal":       # an inline handler is part of the function that registers it
                    h = f"{name} (inline handler, line {args[-1].start_point[0] + 1})"
                    funcs.setdefault(h, fid)
                a, pre = anchor(fn.child_by_field_name("operand")) if fn is not None and fn.type == "selector_expression" else (("unknown",), "")
                route = join_route(pre, string_value(args[0]))
                if not route and a[0] != "param":         # an empty route on a group passed in from outside gets its prefix later
                    route = "/"
                add_endpoint(out, service, repo, path, verb, route, h, funcs.get(h, f"{repo}:{path}::{h}"), line, strip)
                if h not in funcs:
                    out.endpoints[-1].handler_hint = _handler_hint(h, local_types, local_ctors, import_paths, folder)
                if a[0] == "param":
                    out.endpoints[-1].router = f"{pkg}.{name}:p{a[1]}"
            # ---- request bodies
            elif last in ("Decode", "ShouldBindJSON", "BindJSON", "ShouldBind", "Bind") and args:
                v = text_of(args[0]).lstrip("&")
                if v in local_types:
                    funcs.setdefault("__req__" + fid, _unqualified(local_types[v]))
            # ---- response bodies: json.NewEncoder(w).Encode(v), gin/echo c.JSON(status, v)
            if (last == "Encode" and "NewEncoder" in fname and args) or (last in ("JSON", "IndentedJSON") and len(args) >= 2):
                v = text_of(args[-1]).lstrip("&")
                lit = re.match(r"^(\[\])?(?:\w+\.)?([A-Z]\w*)\{", v)
                t = _unqualified(local_types.get(v)) or ((lit.group(1) or "") + lit.group(2) if lit else None)
                if t and re.fullmatch(r"(\[\])?[A-Z]\w*", t):
                    funcs.setdefault("__resp__" + fid, t)
            # ---- a router (group) passed to a registration function: its prefix applies to the routes that function registers
            if not is_test and args:
                target = None
                if fn is not None and fn.type == "identifier":
                    target = f"{pkg}.{fname}"
                elif fn is not None and fn.type == "selector_expression" and text_of(fn.child_by_field_name("operand")) in imports:
                    target = f"{imports[text_of(fn.child_by_field_name('operand'))]}.{text_of(fn.child_by_field_name('field'))}"
                if target:
                    for i, arg in enumerate(args):
                        a, pre = anchor(arg)
                        if a[0] == "param" or (a[0] == "root" and pre):
                            out.router_includes.append({"router": f"{target}:p{i}", "parent": f"{pkg}.{name}:p{a[1]}" if a[0] == "param" else None,
                                                        "prefix": pre, "file": path, "line": line})
            # ---- outbound calls
            if fname.startswith("http.") and last in CLIENT_VERBS and args or (re.search(r"[Cc]lient\.(Get|Post|Head)$", fname) and args):
                add_callsite(out, repo, service, path, line, fid, CLIENT_VERBS.get(last, "GET"), _url(args[0], env_vars), strip)
            elif last in ("NewRequest", "NewRequestWithContext") and fname.startswith("http.") and len(args) >= 2:
                a = args[1:] if last == "NewRequest" else args[2:]
                method = string_value(args[0] if last == "NewRequest" else args[1]) or ""
                method = method.upper() if method else re.sub(r"^http\.Method", "", text_of(args[0] if last == "NewRequest" else args[1])).upper() or None
                add_callsite(out, repo, service, path, line, fid, method, _url(a[0], env_vars), strip)
            elif fname == "httptest.NewRequest" and len(args) >= 2:
                m_ = string_value(args[0]) or re.sub(r"^http\.Method", "", text_of(args[0])).upper()
                p_ = string_value(args[1])
                if p_ and p_.startswith("/"):
                    http.append([m_.upper(), normalize_path(p_.split("?")[0], strip)])
        if is_test and name.startswith("Test"):
            add_test(out, repo, path, qual, name, n.start_point[0] + 1, [], calls, http)
        else:
            # the body type a handler binds and the one it answers with: kept on the function, so a route registered in another file
            # (main.go: r.GET("/x", h.Get)) still gets them once resolve_handlers links it (signature_diff compares params and returns only)
            for key, k in (("request_type", "__req__"), ("response_type", "__resp__")):
                if funcs.get(k + fid):
                    sig[key] = funcs[k + fid]
            add_function(out, repo, path, qual, n, calls, sig, n.start_point[0] + 1)
    # request schemas found in handlers
    for e in out.endpoints:
        t = funcs.get("__req__" + e.handler_id)
        if t:
            e.request_schemas = [t.lstrip("[]")]
        r = funcs.get("__resp__" + e.handler_id)
        if r:
            e.response_schema, e.response_shape = r.lstrip("[]"), ("list" if r.startswith("[]") else "object")
    return out


def _url(n, env_vars: dict) -> tuple:
    """A Go URL expression -> (path, base_kind, base_value, reason)."""
    s = string_value(n)
    if s is not None:
        from .common import url_parts
        return url_parts(s)
    t = text_of(n)
    m = re.fullmatch(r'fmt\.Sprintf\(\s*"([^"]*)"\s*(?:,(.*))?\)', t, re.S)
    if m:
        fmt_, args = m.group(1), [a.strip() for a in (m.group(2) or "").split(",") if a.strip()]
        pieces, parts, ai = re.split(r"(%[sdvq])", fmt_), [], 0
        for p in pieces:
            if re.fullmatch(r"%[sdvq]", p):
                a = args[ai] if ai < len(args) else ""
                ai += 1
                parts.append(("v", _base(a, env_vars)) if not parts else ("v", None))
            elif p:
                parts.append(("s", p))
        return template_path(parts)
    if n.type == "binary_expression":
        flat = []

        def rec(x):
            if x.type == "binary_expression" and text_of(x.child_by_field_name("operator")) == "+":
                rec(x.child_by_field_name("left"))
                rec(x.child_by_field_name("right"))
            elif string_value(x) is not None:
                flat.append(("s", string_value(x)))
            else:
                flat.append(("v", _base(text_of(x), env_vars) if not flat else None))
        rec(n)
        return template_path(flat)
    return (None, None, None, f"URL expression not statically resolvable: {t[:60]}")


def _base(expr: str, env_vars: dict):
    expr = expr.strip()
    m = re.fullmatch(r'os\.Getenv\("([^"]+)"\)', expr)
    if m:
        return ("config_key", m.group(1))
    if expr in env_vars:
        kind, v = env_vars[expr]
        if kind == "literal":
            from urllib.parse import urlsplit
            return ("host", urlsplit(v).hostname)
        return (kind, v)
    return None
