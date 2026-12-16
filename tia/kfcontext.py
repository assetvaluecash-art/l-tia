"""The domains and product lines a repository can be scanned under (docs/plans/KF-PRODUCTION-HARDENING-PLAN.md step 5).

Knowledge Fabric 2.5 never ingests anything without an explicit customer, domain and product line: its Ingestion Studio asks
GET /ingestion/context?customer_id=... for the customer's CONFIGURED domains and, under each, its product lines (from the customer's saved
ontology), and every ingestion submits one of those ids ("never inferred from document content"). TIA offers a person exactly those choices
when a repository is registered, so its code is linked inside the same scope Knowledge Fabric used for the documents.

Source of the choices, in order:
  1. Knowledge Fabric's own GET {TIA_KF_INGESTION_URL}/ingestion/context?customer_id=<bound customer> (Authorization: Bearer
     TIA_KF_INGESTION_TOKEN), through TIA's outbound guard; https unless TIA_KF_INGESTION_ALLOW_PRIVATE allows a private http address;
  2. otherwise the bound customer's DomainRoot and ProductLine nodes in Knowledge Fabric's Neo4j (tia.neo4jgraph.kf_catalog).
"""
from __future__ import annotations

import json
import os
import urllib.parse
from typing import Optional

from . import netsafe


class KfContextError(Exception):
    """Knowledge Fabric's ingestion context could not be read."""


def config_from_env() -> Optional[dict]:
    url = (os.environ.get("TIA_KF_INGESTION_URL") or "").strip().rstrip("/")
    if not url:
        return None
    return {"url": url, "token": os.environ.get("TIA_KF_INGESTION_TOKEN") or None,
            "private_ok": os.environ.get("TIA_KF_INGESTION_ALLOW_PRIVATE", "").strip().lower() in ("1", "true", "yes")}


def fetch(cfg: dict, customer_id: str) -> dict:
    """GET /ingestion/context for one customer -> {"source", "customer_id", "domains": [{"id", "name", "product_lines": [{"id", "name"}]}]}.
    Raises KfContextError."""
    u = urllib.parse.urlsplit(cfg["url"])
    if u.scheme not in ("https", "http") or not u.hostname or (u.scheme == "http" and not cfg.get("private_ok")):
        raise KfContextError("TIA_KF_INGESTION_URL must be an https URL (http only with TIA_KF_INGESTION_ALLOW_PRIVATE inside a private network)")
    headers = {"Accept": "application/json", "User-Agent": "tia"}
    if cfg.get("token"):
        headers["Authorization"] = f"Bearer {cfg['token']}"
    url = f"{cfg['url']}/ingestion/context?{urllib.parse.urlencode({'customer_id': customer_id})}"
    try:
        status, raw = netsafe.request("GET", url, headers=headers, private_ok=bool(cfg.get("private_ok")))
    except netsafe.FetchError as e:
        raise KfContextError(f"Knowledge Fabric's ingestion service could not be reached: {e}")
    if status >= 400:
        raise KfContextError(f"Knowledge Fabric's ingestion service answered HTTP {status}")
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        raise KfContextError("Knowledge Fabric's ingestion service did not answer JSON")
    return normalise(data, "kf_ingestion_context", customer_id)


def normalise(data: dict, source: str, customer_id: str) -> dict:
    domains = []
    for d in (data or {}).get("domains") or []:
        if not isinstance(d, dict) or not d.get("id"):
            continue
        pls = [{"id": str(p["id"]), "name": str(p.get("name") or p["id"])} for p in d.get("product_lines") or []
               if isinstance(p, dict) and p.get("id")]
        domains.append({"id": str(d["id"]), "name": str(d.get("name") or d["id"]), "product_lines": sorted(pls, key=lambda p: p["name"])})
    return {"source": source, "customer_id": customer_id, "domains": sorted(domains, key=lambda d: d["id"])}


def from_catalog(catalog: dict, customer_id: str) -> dict:
    """The same shape from the business tree read in Neo4j (tia.neo4jgraph.kf_catalog)."""
    return normalise({"domains": [{"id": d["domain"], "name": d["domain"],
                                   "product_lines": [{"id": p.get("product_line_id"), "name": p.get("name")} for p in d.get("product_lines") or []
                                                     if p.get("product_line_id")]}
                                  for d in (catalog or {}).get("domains") or []]}, "neo4j", customer_id)


def check(scope: list, options: dict) -> list:
    """The problems of a scope against the configured choices: a domain or product line Knowledge Fabric does not offer for this customer."""
    allowed = {d["id"]: {p["id"] for p in d["product_lines"]} for d in options.get("domains") or []}
    out = []
    for e in scope:
        if e["domain"] not in allowed:
            out.append(f"domain {e['domain']!r} is not configured for this customer in Knowledge Fabric")
        elif e["product_line_id"] not in allowed[e["domain"]]:
            out.append(f"product line {e['product_line']!r} is not configured in domain {e['domain']!r}")
    return out
