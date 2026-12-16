"""Identity and relationship resolution (TFD 5.4 / 5.5).

This is the only place cross-repository relationships are created, and only through
the enumerated strategies:

  R1 generated/shared client      -> source_confirmed
  R2 fully resolved HTTP call     -> source_confirmed
  R3 declared contract (pact-like)-> contract_confirmed
  R4 service map (input to R1/R2 only)
  R5 unique path match (INF-PATH-UNIQUE) -> inferred

Matching names alone never creates a relationship.
"""
from __future__ import annotations

from collections import defaultdict

MESSAGING_PACKAGES = {"kafka", "confluent_kafka", "aiokafka", "faust"}

from .models import (CONFIRMED, CONTRACT_CONFIRMED, CORROBORATED, INFERRED,
                     SOURCE_CONFIRMED, Edge, RepoExtract, normalize_path)


def merged_service_map(extracts: dict[str, RepoExtract]) -> dict:
    m = {"config_keys": {}, "hosts": {}, "packages": {}, "criticality": {}, "owners": {}}
    for ex in extracts.values():
        sm = ex.service_map or {}
        for k in ("config_keys", "hosts", "packages"):
            m[k].update(sm.get(k) or {})
        if sm.get("criticality"):
            m["criticality"][ex.service] = sm["criticality"]
        if sm.get("owner"):
            m["owners"][ex.service] = sm["owner"]
    return m


_FRONT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}


def _is_local_host(value) -> bool:
    """localhost / 127.0.0.1 / 0.0.0.0, with or without scheme and port."""
    host = str(value or "").split("//")[-1].split("/")[0].lower()
    if host.startswith("["):                      # [::1]:8000
        host = host[1:host.find("]")] if "]" in host else host[1:]
    elif host.count(":") == 1:                    # localhost:8000
        host = host.split(":")[0]
    return host in _LOCAL_HOSTS


def looks_like_api_client(cls) -> bool:
    """A class named like a generated OpenAPI / service client (LoansApi, ApiClient, FeesClient), not a library object (Document,
    Counter). Unknown class (older extracts): treated as a client, as before (plan C5)."""
    if not cls:
        return True
    return str(cls).endswith(("Api", "API", "ApiClient", "Client"))


def _own_package_names(ex: RepoExtract) -> set:
    """Folder names and Python module names of the repository's own code: an import from one of them is the repository's own code, not
    a client of another service (a script importing kbfabric_ingest from the same repository)."""
    names: set = set()
    for path in {f.file for f in ex.functions} | {cs.file for cs in ex.callsites}:
        parts = path.replace("\\", "/").split("/")
        names.update(parts[:-1])
        if parts[-1].endswith(".py"):
            names.add(parts[-1][:-3])
    return names


def _other_tier(call_file: str, endpoint_file: str) -> bool:
    """A front end calling the back end of its own repository (one service: a React client in polling-app-client/ calling the Spring server in
    polling-app-server/): the call and the route are in different languages or under different top folders. A back end calling its own
    routes (same language, same folder) is not linked to itself."""
    a, b = (call_file or "").replace("\\", "/"), (endpoint_file or "").replace("\\", "/")
    if a.lower().endswith(_FRONT) != b.lower().endswith(_FRONT):
        return True
    top = lambda x: x.split("/", 1)[0] if "/" in x else ""      # noqa: E731
    return top(a) != top(b)


def resolve_consumers(extracts: dict[str, RepoExtract], strip_prefixes: tuple = ()):
    """-> (edges, unresolved, stats, synthetic_nodes)

    edges: CONSUMES_API edges (callsite|contract_ref -> endpoint)
    unresolved: [{id, repo, file, line, reason}]
    """
    smap = merged_service_map(extracts)
    services = {svc: ex for ex in extracts.values() for svc in ex.services()}      # a monorepo's service folders are services too
    endpoints_by_service: dict[str, list] = defaultdict(list)
    endpoints_by_key: dict[tuple, list] = defaultdict(list)
    for ex in extracts.values():
        for e in ex.endpoints:
            endpoints_by_service[e.service].append(e)
            endpoints_by_key[(e.method, e.norm_path)].append(e)
    keys_by_service = {s: {(e.method, e.norm_path) for e in eps} for s, eps in endpoints_by_service.items()}
    variant_pairs: set = set()

    def variants(a: str, b: str) -> bool:
        """Two services that expose nearly the same endpoints (at least 80% of the smaller set, 3 or more): versions of one service."""
        ka, kb = keys_by_service.get(a, set()), keys_by_service.get(b, set())
        small = min(len(ka), len(kb))
        same = small >= 3 and len(ka & kb) >= 0.8 * small
        if same:
            variant_pairs.add(tuple(sorted((a, b))))
        return same

    edges: list[Edge] = []
    unresolved: list[dict] = []
    by_strategy: dict[str, int] = defaultdict(int)
    synthetic: dict[str, dict] = {}
    resolved_ids: dict[str, Edge] = {}
    total = 0
    # plan C4/C5 (10 Dec 2026): what is not an outbound call to another service is counted apart, not as an unresolved call
    from .testcases import is_test_path
    not_outbound = {"own_service": 0, "test_code": 0, "own_package": 0}
    unmapped_clients: dict[str, int] = defaultdict(int)

    def ev(cs):
        return {"repo": cs.repo, "file": cs.file, "line": cs.line}

    for ex in extracts.values():
        own_names = _own_package_names(ex)
        for cs in ex.callsites:
            top = (cs.client_pkg or "").split(".")[0]
            if top in MESSAGING_PACKAGES:
                continue                         # a Kafka client call is an event (tia.events), not an HTTP call to resolve
            if is_test_path(cs.file):
                not_outbound["test_code"] += 1   # a test calling an API tests it (TESTS, test-http-call); it is not a consumer
                continue
            if cs.client_pkg and cs.client_pkg not in smap["packages"]:
                if top in own_names:
                    not_outbound["own_package"] += 1     # the repository's own code (kbfabric_ingest, scripts), not a service client
                    continue
                if not looks_like_api_client(cs.client_cls):
                    unmapped_clients[top] += 1           # a library (docx.Document): listed apart, not counted as a service call
                    continue
                # a generated API client (FeesApi) that no service map names: a call to a service TIA cannot attribute (unresolved)
            total += 1
            edge = None
            reason = cs.reason

            # ---- R1: generated / shared client --------------------------------------------
            if cs.client_pkg:
                prov = smap["packages"].get(cs.client_pkg)            # R4 input
                if prov and prov in endpoints_by_service:
                    cands = [e for e in endpoints_by_service[prov]
                             if e.handler.split(".")[-1] == cs.client_attr]
                    if len(cands) == 1:
                        edge = Edge(cs.id, "CONSUMES_API", cands[0].id, SOURCE_CONFIRMED, "R1",
                                    None, ev(cs))
                    else:
                        reason = (f"generated client method '{cs.client_attr}' matches "
                                  f"{len(cands)} operations in {prov}")
                else:
                    reason = f"client package '{cs.client_pkg}' is not mapped to a provider service"

            # ---- R2: fully resolved HTTP call ------------------------------------------------
            elif cs.norm_path is not None and cs.base_kind:
                prov = None
                if cs.base_kind == "config_key":
                    prov = smap["config_keys"].get(cs.base_value)      # R4
                elif cs.base_kind == "host":
                    prov = smap["hosts"].get(cs.base_value) or (cs.base_value if cs.base_value in services else None)
                if prov and prov in endpoints_by_service:
                    cands = [e for e in endpoints_by_service[prov]
                             if e.norm_path == cs.norm_path and (cs.method is None or e.method == cs.method)]
                    if len(cands) == 1:
                        edge = Edge(cs.id, "CONSUMES_API", cands[0].id, SOURCE_CONFIRMED, "R2", None, ev(cs))
                    elif cands:
                        reason = f"call matches {len(cands)} endpoints in {prov}"
                    else:
                        reason = f"no endpoint {cs.method or '*'} {cs.norm_path} found in {prov}"
                elif prov:
                    reason = f"provider {prov} not in analysed scope"

            # ---- R5: unique path match (inferred) -----------------------------------------------
            if edge is None and cs.norm_path is not None and cs.client_pkg is None:
                same_path = (endpoints_by_key.get((cs.method or "GET", cs.norm_path), []) if cs.method is not None else
                             [e for k, v in endpoints_by_key.items() if k[1] == cs.norm_path for e in v])
                # plan C4: the caller's own service (same tier) declares this path: a call to itself, not to another service. Before,
                # the own service was left out and the call was linked to whichever other copy of the service declared the same path.
                if any(e.service == cs.service and not _other_tier(cs.file, e.file) for e in same_path):
                    not_outbound["own_service"] += 1
                    total -= 1
                    continue
                # a local URL (localhost) names no service: it is not linked to another service by its path alone
                if cs.base_kind == "host" and _is_local_host(cs.base_value):
                    unresolved.append({"id": cs.id, "repo": cs.repo, "file": cs.file, "line": cs.line,
                                       "reason": f"local URL ({cs.base_value}): not linked to another service by its path alone"})
                    continue
                cands = [e for e in same_path if e.service != cs.service or _other_tier(cs.file, e.file)]
                # plan C4 step 4: a service exposing nearly the same endpoints as the caller's is another version of it (KF-2.5 and
                # KF-V6): a path match never links the two
                twins = [e for e in cands if e.service != cs.service and variants(cs.service, e.service)]
                if twins:
                    cands = [e for e in cands if e not in twins]
                    if not cands:
                        reason = (reason or "") + f" the path is declared by {twins[0].service}, which looks like another version of {cs.service}"
                if len(cands) == 1 and not (cs.base_kind and reason and "no endpoint" in reason):
                    edge = Edge(cs.id, "CONSUMES_API", cands[0].id, INFERRED, "R5", "INF-PATH-UNIQUE", ev(cs))
                elif len(cands) > 1:
                    reason = (reason or "") + f" path matches {len(cands)} endpoints (ambiguous)"
                elif not reason:
                    reason = "no endpoint with this path in analysed scope"

            if edge:
                edges.append(edge)
                resolved_ids[cs.id] = edge
            else:
                unresolved.append({"id": cs.id, "repo": cs.repo, "file": cs.file, "line": cs.line,
                                   "reason": (reason or "unresolved outbound call").strip()})

    # ---- R3: declared contracts ------------------------------------------------------------------
    for ex in extracts.values():
        for ci, c in enumerate(ex.contracts):
            prov = c.get("provider")
            for ii, it in enumerate(c.get("interactions", [])):
                method = (it.get("method") or "GET").upper()
                np_ = normalize_path(it.get("path", ""), strip_prefixes)
                cands = [e for e in endpoints_by_service.get(prov, []) if e.method == method and e.norm_path == np_]
                if len(cands) != 1:
                    unresolved.append({"id": f"{ex.repo}:{c['_file']}#{ii}", "repo": ex.repo, "file": c["_file"],
                                       "line": 0, "reason": f"contract interaction {method} {np_} "
                                       f"not found in provider '{prov}'"})
                    continue
                ep = cands[0]
                # corroborate an existing code-level edge from the same consumer repo
                hit = next((e for cs in ex.callsites if (e := resolved_ids.get(cs.id)) and e.dst == ep.id), None)
                if hit:
                    hit.strategy = f"{hit.strategy}+R3"
                    hit.status = CORROBORATED
                    hit.evidence = {**hit.evidence, "contract_file": c["_file"]}
                    continue
                nid = f"{ex.repo}:{c['_file']}#{ii}"
                synthetic[nid] = {"type": "contract_ref", "repo": ex.repo, "service": ex.service,
                                  "file": c["_file"], "line": 0}
                edges.append(Edge(nid, "CONSUMES_API", ep.id, CONTRACT_CONFIRMED, "R3", None,
                                  {"repo": ex.repo, "file": c["_file"], "line": 0}))
                by_strategy["R3"] += 1
                total += 1
    for e in edges:
        if e.src in resolved_ids and resolved_ids[e.src] is e:
            for s in (e.strategy or "").split("+"):
                if s != "R3":
                    by_strategy[s] += 1
    resolved = sum(1 for _ in resolved_ids) + sum(1 for n in synthetic)
    stats = {"outbound_call_sites": total, "outbound_call_sites_resolved": resolved,
             "resolution_rate": round(resolved / total, 3) if total else None,
             "resolution_by_strategy": dict(sorted(by_strategy.items())),
             # plan C4/C5: calls that are not outbound calls to another service, and client packages no service map names
             "not_outbound_calls": dict(not_outbound),
             "unmapped_client_packages": dict(sorted(unmapped_clients.items(), key=lambda kv: (-kv[1], kv[0]))[:20]),
             "unmapped_client_calls": sum(unmapped_clients.values()),
             "service_versions": [list(p) for p in sorted(variant_pairs)]}
    unresolved.sort(key=lambda u: (u["repo"], u["file"], u["line"]))
    return edges, unresolved, stats, synthetic
