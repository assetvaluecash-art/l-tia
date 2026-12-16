"""Endpoints of web frameworks whose routes live in a route file of their own, in a language TIA otherwise reads for structure only:

* Ruby on Rails   config/routes.rb, config/routes/*.rb   namespace / scope / resources / resource / member / collection / get ... to:
* Laravel (PHP)   routes/*.php                            Route::get / match / resource / apiResource, prefix()->group(), group([...])
* Phoenix (Elixir) lib/*_web/router.ex                    scope "/x", Module / get / resources / live, pipe_through

route_facts(path, text) reads one route file (pure: the per-file cache keeps its result). resolve_routes(out) runs at assembly: each route
names a controller and an action, which is the controller's method of that name (Api.V1.StatusesController.index,
App.Http.Controllers.SongController.index, PlausibleWeb.Api.StatsController.query): the endpoint's handler, so a change to the method
reaches the endpoint. A route whose method is not in the repository is still an endpoint, without a handler.

The readers follow the frameworks' route DSLs line by line (a block stack for do ... end and for PHP closures); they do not run Ruby, PHP
or Elixir, so routes built in loops or by metaprogramming are not seen."""
from __future__ import annotations

import posixpath
import re
from typing import Optional

from .models import Endpoint, normalize_path

VERBS = ("get", "post", "put", "patch", "delete", "head", "options")


def framework_of(path: str) -> Optional[str]:
    p = path.replace("\\", "/")
    if p.endswith(".rb") and (p == "config/routes.rb" or p.endswith("/config/routes.rb") or "/config/routes/" in "/" + p):
        return "rails"
    if p.endswith(".php") and ("/routes/" in "/" + p) and "/vendor/" not in "/" + p and "/tests/" not in "/" + p:
        return "laravel"
    if p.endswith(".ex") and posixpath.basename(p) == "router.ex" and "/deps/" not in "/" + p:
        return "phoenix"
    return None


def route_facts(path: str, text: str) -> list:
    fw = framework_of(path)
    if fw == "rails":
        return _rails(path, text)
    if fw == "laravel":
        return _laravel(path, text)
    if fw == "phoenix":
        return _phoenix(path, text)
    return []


def _uncomment(line: str) -> str:
    """A Ruby or Elixir line without its # comment; a # inside a string ('statuses#index', "#{x}") is kept."""
    q, i = None, 0
    while i < len(line):
        c = line[i]
        if q:
            if c == "\\":
                i += 2
                continue
            if c == q:
                q = None
        elif c in "'\"":
            q = c
        elif c == "#":
            return line[:i]
        i += 1
    return line


def _join(*parts: str) -> str:
    out = "/".join(p.strip("/") for p in parts if p and p.strip("/"))
    return "/" + out


def _camel(s: str) -> str:
    return "".join(w[:1].upper() + w[1:] for w in re.split(r"[_\-]", s) if w)


def _fact(fw, method, path, controller, action, line, file, auth=None) -> dict:
    return {"framework": fw, "method": method.upper(), "path": path, "controller": controller, "action": action, "line": line, "file": file,
            **({"auth": auth} if auth else {})}


# ---- Rails ----------------------------------------------------------------------------------------------------------------------------------
_RB_STR = r"""['"]([^'"]*)['"]"""
_RB_SYM_OR_STR = r"""(?::(\w+)|['"]([^'"]*)['"])"""
RESOURCES_ACTIONS = [("index", "GET", ""), ("create", "POST", ""), ("new", "GET", "/new"), ("show", "GET", "/:id"),
                     ("edit", "GET", "/:id/edit"), ("update", "PATCH", "/:id"), ("update", "PUT", "/:id"), ("destroy", "DELETE", "/:id")]
RESOURCE_ACTIONS = [("show", "GET", ""), ("create", "POST", ""), ("new", "GET", "/new"), ("edit", "GET", "/edit"), ("update", "PATCH", ""),
                    ("update", "PUT", ""), ("destroy", "DELETE", "")]


def _rb_list(line: str, key: str) -> Optional[set]:
    """only: [:index, :show] / only: :index / except: %i[new edit]."""
    m = re.search(rf"\b{key}:\s*(\[[^\]]*\]|%[iw]\[[^\]]*\]|:\w+)", line)
    if not m:
        return None
    return set(re.findall(r"\w+", m.group(1).replace("%i", "").replace("%w", "")))


def _rb_opt(line: str, key: str) -> Optional[str]:
    m = re.search(rf"\b{key}:\s*{_RB_SYM_OR_STR}", line)
    return (m.group(1) or m.group(2)) if m else None


def _rails(file: str, text: str) -> list:
    out: list = []
    # frames: {"path", "module", "kind": None | "member" | "collection" | "resources", "res": resource frame for member/collection}
    stack = [{"path": "", "module": [], "kind": None, "controller": None}]
    concerns: dict = {}              # concern :batch do ... end -> [(member | collection | None, verb, segment)]
    for n, raw in enumerate(text.split("\n"), 1):
        s = _uncomment(raw).strip()
        if not s:
            continue
        top = stack[-1]
        opens = bool(re.search(r"\bdo(\s*\|[^|]*\|)?\s*$", s))
        if s == "end" or s.startswith("end ") or s.startswith("end."):
            if len(stack) > 1:
                stack.pop()
            continue
        if top.get("kind") == "concern":
            # a concern's routes belong to the resources that name it (concerns: :batch), not to where it is declared
            cm = re.match(r"(member|collection)\s+do\b", s)
            vm = re.match(r"(get|post|put|patch|delete)\s*\(?\s*" + _RB_SYM_OR_STR, s)
            if cm:
                stack.append({**top, "scope": cm.group(1)})
            elif vm:
                concerns[top["concern"]].append((top.get("scope"), vm.group(1).upper(), vm.group(2) or vm.group(3) or ""))
                if opens:
                    stack.append({**top})
            elif opens:
                stack.append({**top})
            continue
        m = re.match(r"concern\s+:(\w+)\s+do\b", s)
        if m:
            concerns[m.group(1)] = []
            stack.append({**top, "kind": "concern", "concern": m.group(1), "scope": None})
            continue
        m = re.match(r"with_options\b(.*)$", s)
        if m and opens:                                  # with_options only: [:index] do ... end: options of the resources inside
            stack.append({**top, "opts": (top.get("opts", "") + " " + m.group(1)).strip()})
            continue
        m = re.match(r"(namespace)\s+" + _RB_SYM_OR_STR + r"(.*)$", s)
        if m:
            name = m.group(2) or m.group(3)
            p = _rb_opt(s, "path") or name
            mod = _rb_opt(s, "module") or name
            frame = {"path": _join(top["path"], p), "module": top["module"] + [mod], "kind": None, "controller": None}
            if opens:
                stack.append(frame)
            continue
        m = re.match(r"scope\b(.*)$", s)
        if m:
            rest = m.group(1)
            pm = re.match(r"\s*\(?\s*" + _RB_STR, rest)
            p = pm.group(1) if pm else (_rb_opt(rest, "path") or "")
            mod = _rb_opt(rest, "module")
            frame = {"path": _join(top["path"], p), "module": top["module"] + ([mod] if mod else []), "kind": None,
                     "controller": _rb_opt(rest, "controller") or top.get("controller")}
            if opens:
                stack.append(frame)
            continue
        m = re.match(r"(resources|resource)\s+" + _RB_SYM_OR_STR + r"(.*)$", s)
        if m:
            plural = m.group(1) == "resources"
            name = m.group(2) or m.group(3)
            rest = m.group(4)
            if top.get("opts") and not re.search(r"\b(only|except):", rest):
                rest = rest + " " + top["opts"]             # inherited from an enclosing with_options
            base = top["path"]
            if top["kind"] == "resources" and top.get("res_plural"):                 # nested: /posts/:post_id/comments
                base = top["res_path"] + "/:" + _singular(top["res_name"]) + "_id"
            elif top["kind"] == "resources":
                base = top["res_path"]
            seg = _rb_opt(rest, "path") or name
            rpath = _join(base, seg)
            ctrl_name = _rb_opt(rest, "controller") or (name if plural else _plural(name))
            ctrl = _controller(top["module"], ctrl_name)
            only, except_ = _rb_list(rest, "only"), _rb_list(rest, "except")
            for action, verb, suffix in (RESOURCES_ACTIONS if plural else RESOURCE_ACTIONS):
                if (only is not None and action not in only) or (except_ is not None and action in except_):
                    continue
                if "/:id" in suffix and _rb_opt(rest, "param"):
                    suffix = suffix.replace(":id", ":" + _rb_opt(rest, "param"))
                out.append(_fact("rails", verb, rpath + suffix, ctrl, action, n, file))
            for cname in sorted(_rb_list(rest, "concerns") or ()):
                for scope, verb, cseg in concerns.get(cname, ()):
                    cbase = rpath + ("/:id" if scope == "member" and plural else "")
                    out.append(_fact("rails", verb, _join(cbase, cseg), ctrl, re.sub(r"\W", "_", cseg.strip("/")), n, file))
            if opens:
                stack.append({"path": top["path"], "module": top["module"], "kind": "resources", "res_path": rpath, "res_name": name,
                              "res_plural": plural, "controller": ctrl_name, **({"opts": top["opts"]} if top.get("opts") else {})})
            continue
        m = re.match(r"(member|collection)\s+do\b", s)
        if m and top["kind"] == "resources":
            stack.append({**top, "kind": m.group(1), "res": top})
            continue
        m = re.match(r"(root)\b(.*)$", s)
        if m:
            to = re.search(r"(?:to:\s*|^\s*\(?\s*)" + _RB_STR, m.group(2))
            if to and "#" in to.group(1):
                c, a = to.group(1).split("#", 1)
                out.append(_fact("rails", "GET", _join(top["path"]), _controller(top["module"], c), a, n, file))
            if opens:
                stack.append({**top, "kind": None})
            continue
        m = re.match(r"(get|post|put|patch|delete|match)\s*\(?\s*" + _RB_SYM_OR_STR + r"(.*)$", s)
        if m:
            verb, seg, rest = m.group(1), (m.group(2) or m.group(3) or ""), m.group(4)
            verbs = [verb.upper()] if verb != "match" else [v.upper() for v in (_rb_list(rest, "via") or {"get"}) if v in VERBS] or ["GET"]
            target = re.search(r"(?:to:\s*|=>\s*)" + _RB_STR, rest)
            action = _rb_opt(rest, "action")
            if top["kind"] in ("member", "collection"):
                res = top["res"]
                base = res["res_path"] + ("/:id" if top["kind"] == "member" and res.get("res_plural") else "")
                path = _join(base, seg)
                ctrl = _controller(top["module"], res["controller"])
                act = action or (target.group(1).split("#")[-1] if target and "#" in target.group(1) else re.sub(r"\W", "_", seg))
            else:
                base = top["res_path"] if top["kind"] == "resources" else top["path"]
                path = _join(base, seg)
                if target and "#" in target.group(1):
                    c, act = target.group(1).split("#", 1)
                    ctrl = _controller(top["module"], c)
                elif top.get("controller"):
                    ctrl, act = _controller(top["module"], top["controller"]), action or re.sub(r"\W", "_", seg.strip("/").split("/")[-1])
                else:
                    ctrl, act = None, None
            for v in verbs:
                out.append(_fact("rails", v, path, ctrl, act, n, file))
            if opens:
                stack.append({**top, "kind": top["kind"]})
            continue
        if opens or re.match(r"(if|unless|case|begin|while|until|def|class|module)\b", s):
            stack.append({**top})                     # any other block (constraints, concerns, if): it nests, the prefixes stay
    return out


def _singular(s: str) -> str:
    """statuses -> status, addresses -> address, boxes -> box, policies -> policy, houses -> house, orders -> order."""
    if s.endswith("ies"):
        return s[:-3] + "y"
    if s.endswith("ouses"):
        return s[:-1]
    if s.endswith(("uses", "sses", "xes", "ches", "shes", "zes")):
        return s[:-2]
    return s[:-1] if s.endswith("s") and not s.endswith("ss") else s


def _plural(s: str) -> str:
    """inbox -> inboxes, policy -> policies, status -> statuses, profile -> profiles (Rails' controller of a singular resource)."""
    if s.endswith("y") and not s.endswith(("ay", "ey", "oy", "uy")):
        return s[:-1] + "ies"
    if s.endswith("s") and not s.endswith(("ss", "us", "is")):
        return s                                         # already plural: resource :relationships -> RelationshipsController
    if s.endswith(("s", "x", "z", "ch", "sh")):
        return s + "es"
    return s + "s"


def _controller(modules: list, name: str) -> str:
    """["api", "v1"], "statuses" -> Api.V1.StatusesController; "admin/users" -> Admin.UsersController."""
    parts = [_camel(m) for m in modules] + [_camel(x) for x in name.split("/")]
    parts[-1] = parts[-1] + "Controller"
    return ".".join(parts)


# ---- Laravel --------------------------------------------------------------------------------------------------------------------------------
_PHP_STR = r"""['"]([^'"]*)['"]"""
LARAVEL_RESOURCE = [("index", "GET", ""), ("create", "GET", "/create"), ("store", "POST", ""), ("show", "GET", "/{id}"),
                    ("edit", "GET", "/{id}/edit"), ("update", "PUT", "/{id}"), ("update", "PATCH", "/{id}"), ("destroy", "DELETE", "/{id}")]


def _laravel(file: str, text: str) -> list:
    out: list = []
    uses = {m.group(2) or m.group(1).rsplit("\\", 1)[-1]: m.group(1).replace("\\", ".")
            for m in re.finditer(r"^\s*use\s+([\w\\]+)(?:\s+as\s+(\w+))?\s*;", text, re.M)}
    base = "/api" if posixpath.basename(file) == "api.php" else ""      # RouteServiceProvider's default prefix for routes/api.php
    # statements: from "Route::" to ";" (a route) or to the "{" of a group's closure; braces are counted to close groups
    stack = [{"prefix": base, "controller": None, "auth": [], "depth": 0}]
    depth, i, n = 0, 0, len(text)
    text_nc = re.sub(r"//[^\n]*|/\*.*?\*/", lambda m: " " * len(m.group(0)), text, flags=re.S)
    while i < n:
        c = text_nc[i]
        if c in "'\"":                                                    # skip strings
            j = text_nc.find(c, i + 1)
            i = n if j < 0 else j + 1
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            while len(stack) > 1 and depth < stack[-1]["depth"]:
                stack.pop()
        elif text_nc.startswith("Route::", i):
            j = i
            end = None
            while j < n:                                                  # the statement ends at ";" or at a closure's "{"
                if text_nc[j] in "'\"":
                    k = text_nc.find(text_nc[j], j + 1)
                    j = n if k < 0 else k + 1
                    continue
                if text_nc[j] == ";":
                    end = ("stmt", j)
                    break
                if text_nc[j] == "{" and re.search(r"function\s*\([^)]*\)\s*(use\s*\([^)]*\)\s*)?$|fn\s*\([^)]*\)\s*=>\s*$",
                                                   text_nc[i:j]):
                    end = ("group", j)
                    break
                j += 1
            if end is None:
                break
            stmt = text_nc[i:end[1]]
            line = text.count("\n", 0, i) + 1
            top = stack[-1]
            if end[0] == "group":
                prefix, ctrl, auth = top["prefix"], top["controller"], list(top["auth"])
                for name, arg in re.findall(r"(?:Route::|->)(\w+)\(([^()]*(?:\([^()]*\)[^()]*)*)\)", stmt):
                    if name == "prefix":
                        s_ = re.search(_PHP_STR, arg)
                        prefix = _join(prefix, s_.group(1)) if s_ else prefix
                    elif name == "controller":
                        ctrl = _php_class(arg, uses) or ctrl
                    elif name == "middleware" and re.search(r"auth", arg):
                        auth += re.findall(_PHP_STR, arg)
                if re.search(r"(?:Route::|->)group\(\s*\[", stmt):
                    # Route::group(['prefix' => 'x', 'middleware' => [...]], function () {: the statement stops at the closure's "{",
                    # so the options are read from its text
                    pm = re.search(r"['\"]prefix['\"]\s*=>\s*" + _PHP_STR, stmt)
                    prefix = _join(prefix, pm.group(1)) if pm else prefix
                    mm = re.search(r"['\"]middleware['\"]\s*=>\s*(\[[^\]]*\]|" + _PHP_STR + ")", stmt)
                    if mm and "auth" in mm.group(1):
                        auth += re.findall(_PHP_STR, mm.group(1))
                depth += 1
                stack.append({"prefix": prefix, "controller": ctrl, "auth": auth, "depth": depth})
                i = end[1] + 1
                continue
            out += _laravel_route(stmt, top, uses, line, file)
            i = end[1] + 1
            continue
        i += 1
    return out


def _php_class(arg: str, uses: dict) -> Optional[str]:
    m = re.search(r"([\w\\]+)::class", arg)
    if not m:
        return None
    name = m.group(1).lstrip("\\")
    short = name.rsplit("\\", 1)[-1]
    return uses.get(short, name.replace("\\", "."))


def _laravel_route(stmt: str, top: dict, uses: dict, line: int, file: str) -> list:
    out = []
    auth = list(top["auth"]) + (re.findall(_PHP_STR, m.group(1)) if (m := re.search(r"->middleware\(([^)]*auth[^)]*)\)", stmt)) else [])
    m = re.match(r"Route::(get|post|put|patch|delete|options|any|match)\(\s*(?:(\[[^\]]*\])\s*,\s*)?" + _PHP_STR + r"\s*,?\s*(.*)$", stmt, re.S)
    if m:
        verb, verbs_arr, seg, rest = m.group(1), m.group(2), m.group(3), m.group(4)
        verbs = ([v.upper() for v in re.findall(_PHP_STR, verbs_arr)] if verb == "match" and verbs_arr else
                 ["GET", "POST", "PUT", "PATCH", "DELETE"] if verb == "any" else [verb.upper()])
        ctrl, action = None, None
        arr = re.match(r"\s*\[\s*([\w\\]+::class)\s*,\s*" + _PHP_STR + r"\s*\]", rest)
        at = re.match(r"\s*" + r"""['"]([\w\\]+)@(\w+)['"]""", rest)
        inv = re.match(r"\s*([\w\\]+)::class\s*\)", rest)
        if arr:
            ctrl, action = _php_class(arr.group(1), uses), arr.group(2)
        elif at:
            ctrl, action = uses.get(at.group(1).rsplit("\\", 1)[-1], at.group(1).replace("\\", ".")), at.group(2)
        elif inv:                                                        # an invokable controller
            ctrl, action = _php_class(inv.group(1) + "::class", uses), "__invoke"
        elif top["controller"] and re.match(r"\s*" + _PHP_STR, rest):     # Route::controller(X::class)->group(...): an action name
            ctrl, action = top["controller"], re.match(r"\s*" + _PHP_STR, rest).group(1)
        for v in verbs:
            out.append(_fact("laravel", v, _join(top["prefix"], seg), ctrl, action, line, file, auth))
        return out
    m = re.match(r"Route::(resource|apiResource)\(\s*" + _PHP_STR + r"\s*,\s*([\w\\]+::class)(.*)$", stmt, re.S)
    if m:
        kind, name, cls, rest = m.groups()
        ctrl = _php_class(cls, uses)
        only = re.search(r"->only\(\s*\[([^\]]*)\]", rest)
        except_ = re.search(r"->except\(\s*\[([^\]]*)\]", rest)
        only_set = set(re.findall(_PHP_STR, only.group(1))) if only else None
        except_set = set(re.findall(_PHP_STR, except_.group(1))) if except_ else set()
        segs = name.split(".")                                           # photos.comments -> /photos/{photo}/comments
        rpath = top["prefix"]
        for k, sg in enumerate(segs):
            rpath = _join(rpath, sg) + ("/{" + _singular(sg) + "}" if k < len(segs) - 1 else "")
        for action, verb, suffix in LARAVEL_RESOURCE:
            if kind == "apiResource" and action in ("create", "edit"):
                continue
            if (only_set is not None and action not in only_set) or action in except_set:
                continue
            out.append(_fact("laravel", verb, rpath + suffix.replace("{id}", "{" + _singular(segs[-1]) + "}"), ctrl, action, line, file, auth))
    return out


# ---- Phoenix --------------------------------------------------------------------------------------------------------------------------------
PHOENIX_RESOURCES = [("index", "GET", ""), ("new", "GET", "/new"), ("create", "POST", ""), ("show", "GET", "/:id"),
                     ("edit", "GET", "/:id/edit"), ("update", "PATCH", "/:id"), ("update", "PUT", "/:id"), ("delete", "DELETE", "/:id")]


def _phoenix(file: str, text: str) -> list:
    out: list = []
    stack = [{"path": "", "alias": "", "auth": [], "kind": None}]
    pipelines: dict = {}
    current_pipeline = None
    for n, raw in enumerate(text.split("\n"), 1):
        s = _uncomment(raw).strip()
        if not s:
            continue
        top = stack[-1]
        opens = bool(re.search(r"\bdo\s*$", s)) or bool(re.search(r"\bfn\b.*->\s*$", s))
        if s == "end" or s.startswith("end "):
            if len(stack) > 1:
                if stack[-1].get("kind") == "pipeline":
                    current_pipeline = None
                stack.pop()
            continue
        m = re.match(r"pipeline\s+:(\w+)\s+do", s)
        if m:
            current_pipeline = m.group(1)
            pipelines[current_pipeline] = False
            stack.append({**top, "kind": "pipeline"})
            continue
        if current_pipeline is not None:
            if re.search(r"auth|require_\w*user|ensure_\w*user|api_key|bearer|token", s, re.I):
                pipelines[current_pipeline] = True
            if opens:
                stack.append({**top, "kind": "pipeline"})
            continue
        m = re.match(r"scope\s+\"([^\"]*)\"\s*(?:,\s*([\w.]+))?(.*)$", s)
        if m:
            alias = m.group(2) if m.group(2) and m.group(2)[0].isupper() else ""
            frame = {"path": _join(top["path"], m.group(1)), "alias": ".".join(x for x in (top["alias"], alias) if x),
                     "auth": list(top["auth"]), "kind": None}
            if opens:
                stack.append(frame)
            continue
        m = re.match(r"pipe_through\s+(.*)$", s)
        if m:
            names = re.findall(r":(\w+)", m.group(1))
            top["auth"] = top["auth"] + [x for x in names if pipelines.get(x)]
            continue
        m = re.match(r"(get|post|put|patch|delete|options|head)\s+\"([^\"]*)\"\s*,\s*([\w.]+)\s*,\s*:(\w+)", s)
        if m:
            verb, seg, mod, action = m.groups()
            out.append(_fact("phoenix", verb, _join(top["path"], seg), _alias(top["alias"], mod), action, n, file, top["auth"]))
            if opens:
                stack.append({**top})
            continue
        m = re.match(r"resources\s+\"([^\"]*)\"\s*,\s*([\w.]+)(.*)$", s)
        if m:
            seg, mod, rest = m.groups()
            base = top["res_path"] + "/:" + _singular(top["res_name"]) + "_id" if top.get("kind") == "resources" else top["path"]
            rpath = _join(base, seg)
            only = re.search(r"only:\s*\[([^\]]*)\]", rest)
            except_ = re.search(r"except:\s*\[([^\]]*)\]", rest)
            only_set = set(re.findall(r":(\w+)", only.group(1))) if only else None
            except_set = set(re.findall(r":(\w+)", except_.group(1))) if except_ else set()
            singleton = "singleton: true" in rest
            for action, verb, suffix in PHOENIX_RESOURCES:
                if (only_set is not None and action not in only_set) or action in except_set or (singleton and action == "index"):
                    continue
                suffix = suffix.replace("/:id", "") if singleton else suffix
                out.append(_fact("phoenix", verb, rpath + suffix, _alias(top["alias"], mod), action, n, file, top["auth"]))
            if opens:
                stack.append({**top, "kind": "resources", "res_path": rpath, "res_name": seg.strip("/").split("/")[-1]})
            continue
        m = re.match(r"live\s+\"([^\"]*)\"\s*,\s*([\w.]+)", s)
        if m:
            out.append(_fact("phoenix", "GET", _join(top["path"], m.group(1)), _alias(top["alias"], m.group(2)), "mount", n, file, top["auth"]))
            continue
        if opens:
            stack.append({**top})
    return out


def _alias(scope_alias: str, mod: str) -> str:
    return f"{scope_alias}.{mod}" if scope_alias else mod


# ---- assembly -------------------------------------------------------------------------------------------------------------------------------
def resolve_routes(out, strip: tuple = ()) -> None:
    """Each route fact becomes an endpoint of the extract; its handler is the controller's method of the action's name."""
    facts = getattr(out, "route_facts", None) or []
    if not facts:
        return
    by_qual: dict = {}
    by_tail: dict = {}
    for f in out.functions:
        q = f.qualname.lower()
        by_qual.setdefault(q, []).append(f)
        parts = q.split(".")
        if len(parts) >= 2:
            by_tail.setdefault(".".join(parts[-2:]), []).append(f)
    # a controller inherits actions from its base classes (Admin::Settings::BrandingController < Admin::SettingsController): the base,
    # resolved as Ruby does, relative to the class's own module first
    # (a class's full name is its methods' prefix: `module Admin; class SettingsController` is declared as SettingsController)
    class_names = {t.name.lower() for t in out.types} | {f.qualname.lower().rsplit(".", 1)[0] for f in out.functions if "." in f.qualname}
    base_of: dict = {}
    for t in out.types:
        if t.bases:
            base = ".".join(t.bases).lower()
            base_of[t.name.lower()] = base
            for f in out.functions:                      # the same class under its full name (the methods' prefix in its file)
                if f.file == t.file and f.qualname.lower().endswith("." + t.name.lower() + "." + f.qualname.lower().rsplit(".", 1)[-1]):
                    base_of.setdefault(f.qualname.lower().rsplit(".", 1)[0], base)

    def inherited(cls: str, action: str) -> list:
        seen: set = set()
        while cls and cls not in seen and len(seen) < 8:
            seen.add(cls)
            found = by_qual.get(f"{cls}.{action}")
            if found:
                return found
            base = base_of.get(cls)
            if not base:
                return []
            mod = cls.split(".")[:-1]
            cls = next((q for q in [".".join(mod[:k] + [base]) for k in range(len(mod), -1, -1)] if q in class_names), None)
        return []
    seen = {e.id for e in out.endpoints}
    for r in facts:
        handler_id, handler = None, None
        if r.get("controller") and r.get("action"):
            want = f"{r['controller']}.{r['action']}".lower()
            cands = by_qual.get(want) or inherited(r["controller"].lower(), r["action"].lower()) or [f for f in by_tail.get(".".join(want.split(".")[-2:]), ())
                                          if f.qualname.lower().endswith("." + want) or want.endswith("." + f.qualname.lower())]
            if not cands:                                                # the class's namespace is not the controller's (App\Http\...)
                cands = by_tail.get(".".join(want.split(".")[-2:]), [])
            if len(cands) == 1:
                handler_id, handler = cands[0].id, cands[0].qualname
            else:
                handler = f"{r['controller']}#{r['action']}"
        service = out.service_of(r["file"]) if hasattr(out, "service_of") else out.service
        np_ = normalize_path(r["path"], strip)
        eid = f"{service}:{r['method']} {np_}"
        if eid in seen:
            continue
        seen.add(eid)
        out.endpoints.append(Endpoint(id=eid, service=service, repo=out.repo, method=r["method"], path=r["path"], norm_path=np_,
                                      handler=handler, handler_id=handler_id, file=r["file"], line=r["line"], auth=list(r.get("auth") or []),
                                      routed_by=r["framework"]))
        if handler_id is None and r.get("controller"):
            out.route_unknowns.append({"file": r["file"], "line": r["line"], "kind": "route",
                                       "reason": f"{r['controller']}#{r['action']} is not a method TIA found in the repository"})
