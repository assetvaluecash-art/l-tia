"""Per-tenant configuration, versioned (UC1-24; PRD 7.3 configurable severity, FR-016 configurable limits, PL-003 per-tenant configuration).

    {"limits":      {"max_depth": 0, "max_results": 0, "time_budget_seconds": 0, "max_concurrent_jobs": 4},   # 0: no limit (the default)
     "paths":       {"strip_prefixes": ["/gateway", "/api/v1"]},            # gateway prefixes removed before paths are matched (TFD 5.5)
     "tests":       {"naming_convention": true},                           # associate tests by file-naming convention (labelled inferred)
     "severity":    {"overrides": {"SEV-LOCAL": "medium"}, "inferred_cap": "medium", "stale_cap": "medium"},
     "materiality": {"severities": ["critical", "high", "medium"], "breaking_on_path": true},
     "criticality": {"payments-service": "critical"},                      # wins over the service's own tia-services.yaml
     "comments":    {"audience": "target"}}                               # "target" | "all"; unset = the deployment default

Rules this module keeps:
  * strict: an unknown key, a wrong type or an out-of-range value is rejected with EVERY problem listed (and a "did you mean"), never
    silently ignored - a typo in a severity setting must not quietly leave the default in force;
  * versioned and immutable: every change is a new version (insert-only table); saving an identical configuration is a no-op;
  * deterministic: a report records the exact configuration it was produced under, and reproduction uses THAT, not the current one;
  * the default configuration (nothing stored) leaves every report and snapshot identity exactly as it was before this feature existed;
  * transparent: whatever a configuration changes about a finding is recorded on it (see impact.py), never hidden.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from typing import Optional

from .models import SEVERITY_ORDER
from .severity import RULE_IDS
from .kfsettings import canonical as kf_canonical, validate as validate_kf

SEVERITIES = tuple(SEVERITY_ORDER)                                  # unknown, low, medium, high, critical
CAPS = ("none",) + SEVERITIES[1:]                                   # none removes the cap
CRITICALITIES = ("critical", "high", "medium", "low", "none")
AUDIENCES = ("target", "readers", "all")
# 0 means no limit for the analysis limits (the default: an analysis follows the whole impact, whatever the repository's size); a tenant
# that wants shorter analyses sets a limit, and an analysis that reaches it is partial and says which limit it reached (AC-012)
BOUNDS = {"max_depth": (0, 1000), "max_results": (0, 1_000_000), "time_budget_seconds": (0, 86400), "max_concurrent_jobs": (1, 16)}
SERVICE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_PREFIXES, MAX_EXCLUDES, MAX_SERVICES, MAX_COMMENT = 50, 100, 2000, 500
SECTIONS = {
    "limits": ("max_depth", "max_results", "time_budget_seconds", "max_concurrent_jobs"),
    "paths": ("strip_prefixes", "exclude_patterns"), "tests": ("naming_convention",), "severity": ("overrides", "inferred_cap", "stale_cap"),
    "materiality": ("severities", "breaking_on_path"), "comments": ("audience",), "compatibility": ("rules",),
    "itsm": ("provider", "instance_url", "auto_attach"),
    "retention": ("graph_days", "analysis_days", "runtime_days", "incident_days", "audit_days", "chat_days"), "incidents": ("window_hours",),
    "chat": ("llm", "vocabulary"), "scan": ("schedule_minutes",)}
SCAN_DEFAULT_MINUTES = 1440                                # a daily sweep of every repository (CONSUMER-VALUE-PLAN C.2, decision D6)
MAX_VOCABULARY = 500
TOP_LEVEL = tuple(SECTIONS) + ("criticality", "ownership", "policies", "coordination", "knowledge_fabric")


class ConfigError(Exception):
    """Every problem with a submitted configuration, each naming the setting it is about."""

    def __init__(self, problems: list):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class TenantConfig:
    max_depth: int = 0                    # 0: no limit
    max_results: int = 0                  # 0: no limit
    time_budget_seconds: float = 0        # 0: no limit
    max_concurrent_jobs: int = 4
    strip_prefixes: tuple = ()
    exclude_patterns: tuple = ()          # path globs skipped during extraction (vendor/**, *.min.js, ...)
    test_naming: bool = True
    severity_overrides: dict = field(default_factory=dict)
    inferred_cap: str = "medium"
    stale_cap: str = "medium"
    material_severities: tuple = ("critical", "high", "medium")
    breaking_is_material: bool = True
    criticality: dict = field(default_factory=dict)
    comment_audience: Optional[str] = None
    compatibility: dict = field(default_factory=dict)      # compatibility rule id -> breaking | compatible (FR-018 full, FR-019)
    ownership: dict = field(default_factory=dict)          # service -> owning team (wins over tia-services.yaml owner; FR-033, FR-045)
    itsm: dict = field(default_factory=dict)               # change-management integration (FR-038): provider, instance_url, auto_attach
    policies: dict = field(default_factory=lambda: {"mode": "advisory", "rules": []})   # release policy (FR-033, FR-036)
    retention: dict = field(default_factory=dict)          # *_days -> days kept (absent = forever; PRD 11.4, tia.retention)
    incident_window_hours: float = 72                      # how far before an incident a deployment counts as time-correlated (FR-031)
    coordination: dict = field(default_factory=lambda: {"auto_notify": False, "channels": {}, "default": None})   # FR-045
    knowledge_fabric: dict = field(default_factory=dict)   # the Knowledge Fabric bridge (tia.kfbridge; docs/KF-BRIDGE.md section 7)
    chat_llm: bool = False                                # Ask TIA may use the operator's language-model gateway; off by default (CONSUMER-VALUE-PLAN D1)
    chat_vocabulary: dict = field(default_factory=dict)   # the organisation's words: "terminate" -> "cancel" (CONSUMER-VALUE-PLAN A.8)
    scan_schedule_minutes: Optional[int] = SCAN_DEFAULT_MINUTES   # scheduled sweep of every repository; None = off (C.2)
    version: int = 0                                      # 0 = nothing stored: the built-in defaults
    digest: str = "default"

    # ---- identity ----------------------------------------------------------------------------------------------------
    @property
    def is_default(self) -> bool:
        return self.version == 0

    @property
    def id(self) -> str:
        return "default" if self.is_default else f"tenant-v{self.version}:{self.digest[:8]}"

    def ident(self, rules_version: str) -> str:
        """The configuration identity a report carries: the rules version alone for the defaults (as before), else with the tenant's version."""
        return rules_version if self.is_default else f"{rules_version};{self.id}"

    # ---- (de)serialisation ------------------------------------------------------------------------------------------
    def to_dict(self) -> dict:
        """The full, normalised settings in their user-facing shape (defaults filled in)."""
        return {"limits": {"max_depth": self.max_depth, "max_results": self.max_results,
                           "time_budget_seconds": self.time_budget_seconds, "max_concurrent_jobs": self.max_concurrent_jobs},
                "paths": {"strip_prefixes": list(self.strip_prefixes), "exclude_patterns": list(self.exclude_patterns)},
                "tests": {"naming_convention": self.test_naming},
                "severity": {"overrides": dict(sorted(self.severity_overrides.items())), "inferred_cap": self.inferred_cap,
                             "stale_cap": self.stale_cap},
                "materiality": {"severities": list(self.material_severities), "breaking_on_path": self.breaking_is_material},
                "criticality": dict(sorted(self.criticality.items())),
                "comments": {"audience": self.comment_audience},
                "compatibility": {"rules": dict(sorted(self.compatibility.items()))},
                "ownership": dict(sorted(self.ownership.items())),
                "itsm": {"provider": self.itsm.get("provider"), "instance_url": self.itsm.get("instance_url"),
                         "auto_attach": bool(self.itsm.get("auto_attach", False))},
                "policies": {"mode": self.policies.get("mode", "advisory"), "rules": list(self.policies.get("rules", []))},
                "retention": {**{k: self.retention.get(k) for k in SECTIONS["retention"] if k != "chat_days"},
                              **({"chat_days": self.retention["chat_days"]} if self.retention.get("chat_days") else {})},   # added later: only when set
                "incidents": {"window_hours": self.incident_window_hours},
                "coordination": {"auto_notify": bool(self.coordination.get("auto_notify")), "channels": dict(sorted((self.coordination.get("channels") or {}).items())),
                                 "default": self.coordination.get("default")},
                "knowledge_fabric": kf_canonical(self.knowledge_fabric),
                # sections added later appear only when they differ from the defaults, so a configuration that never mentions them keeps
                # exactly the identity (settings digest) it had before
                **({"chat": {**({"llm": True} if self.chat_llm else {}),
                             **({"vocabulary": dict(sorted(self.chat_vocabulary.items()))} if self.chat_vocabulary else {})}}
                   if self.chat_llm or self.chat_vocabulary else {}),
                **({"scan": {"schedule_minutes": self.scan_schedule_minutes}}
                   if self.scan_schedule_minutes != SCAN_DEFAULT_MINUTES else {})}

    def settings_digest(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def stamped(self, version: int) -> "TenantConfig":
        return replace(self, version=version, digest=self.settings_digest())

    @staticmethod
    def from_stored(settings: dict, version: int, digest: str) -> "TenantConfig":
        return replace(parse(settings), version=version, digest=digest)


DEFAULT = TenantConfig()


def _suggest(key: str, known) -> str:
    near = difflib.get_close_matches(str(key), list(known), n=1, cutoff=0.6)
    return f" (did you mean '{near[0]}'?)" if near else ""


def _int(problems, path, v, lo, hi, allow_float=False):
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and (allow_float or isinstance(v, int) or float(v).is_integer())
    if not ok:
        problems.append(f"{path} must be a number" if allow_float else f"{path} must be a whole number")
        return None
    if not lo <= v <= hi:
        problems.append(f"{path} must be between {lo} and {hi} (got {v})")
        return None
    return v if allow_float else int(v)


def parse(raw) -> TenantConfig:
    """Validate a submitted configuration (missing settings keep their defaults) -> TenantConfig. Raises ConfigError listing every problem."""
    problems: list = []
    if not isinstance(raw, dict):
        raise ConfigError(["the configuration must be a JSON object"])
    for k in raw:
        if k not in TOP_LEVEL:
            problems.append(f"unknown setting '{k}'{_suggest(k, TOP_LEVEL)}")
    kw: dict = {}

    def section(name):
        v = raw.get(name)
        if v is None:
            return {}
        if not isinstance(v, dict):
            problems.append(f"{name} must be an object")
            return {}
        for k in v:
            if k not in SECTIONS.get(name, ()):
                problems.append(f"unknown setting '{name}.{k}'{_suggest(k, SECTIONS.get(name, ()))}")
        return v
    lim = section("limits")
    for key, (lo, hi) in BOUNDS.items():
        if key in lim:
            got = _int(problems, f"limits.{key}", lim[key], lo, hi, allow_float=key == "time_budget_seconds")
            if got is not None:
                kw[key] = got
    paths = section("paths")
    if "strip_prefixes" in paths:
        pv = paths["strip_prefixes"]
        out = []
        if not isinstance(pv, list) or not all(isinstance(x, str) for x in pv):
            problems.append("paths.strip_prefixes must be a list of strings")
        elif len(pv) > MAX_PREFIXES:
            problems.append(f"paths.strip_prefixes may hold at most {MAX_PREFIXES} prefixes")
        else:
            for x in pv:
                p = x.strip().rstrip("/").lower()
                if not p.startswith("/") or len(p) < 2 or len(p) > 200 or re.search(r"[\s{}?#]", p):
                    problems.append(f"paths.strip_prefixes: '{x}' is not a path prefix (it must start with '/', e.g. '/api/v1', and contain "
                                    "no spaces, braces, '?' or '#')")
                elif p in out:
                    problems.append(f"paths.strip_prefixes: '{x}' is listed twice")
                else:
                    out.append(p)
            kw["strip_prefixes"] = tuple(out)
    if "exclude_patterns" in paths:
        pv = paths["exclude_patterns"]
        out = []
        if not isinstance(pv, list) or not all(isinstance(x, str) for x in pv):
            problems.append("paths.exclude_patterns must be a list of strings")
        elif len(pv) > MAX_EXCLUDES:
            problems.append(f"paths.exclude_patterns may hold at most {MAX_EXCLUDES} patterns")
        else:
            for x in pv:
                p = x.replace("\\", "/").strip()
                if not p or len(p) > 200:
                    problems.append(f"paths.exclude_patterns: '{x}' is not a usable path glob")
                elif p in out:
                    problems.append(f"paths.exclude_patterns: '{x}' is listed twice")
                else:
                    out.append(p)
            kw["exclude_patterns"] = tuple(out)
    tests = section("tests")
    if "naming_convention" in tests:
        if isinstance(tests["naming_convention"], bool):
            kw["test_naming"] = tests["naming_convention"]
        else:
            problems.append("tests.naming_convention must be true or false")
    sev = section("severity")
    if "overrides" in sev:
        ov, out = sev["overrides"], {}
        if not isinstance(ov, dict):
            problems.append("severity.overrides must be an object of rule id -> severity")
        else:
            for rule, level in ov.items():
                if rule not in RULE_IDS:
                    problems.append(f"severity.overrides: unknown rule '{rule}'{_suggest(rule, RULE_IDS)}; rules are {', '.join(RULE_IDS)}")
                elif level not in SEVERITIES:
                    problems.append(f"severity.overrides.{rule} must be one of {', '.join(SEVERITIES)} (got {level!r})")
                else:
                    out[rule] = level
            kw["severity_overrides"] = out
    for key, attr in (("inferred_cap", "inferred_cap"), ("stale_cap", "stale_cap")):
        if key in sev:
            if sev[key] in CAPS:
                kw[attr] = sev[key]
            else:
                problems.append(f"severity.{key} must be one of {', '.join(CAPS)} (got {sev[key]!r}); 'none' removes the cap")
    mat = section("materiality")
    if "severities" in mat:
        sv = mat["severities"]
        if not isinstance(sv, list) or not all(x in SEVERITIES for x in sv) or len(set(sv)) != len(sv):
            problems.append(f"materiality.severities must be a list of distinct severities from {', '.join(SEVERITIES)}")
        else:
            kw["material_severities"] = tuple(sorted(sv, key=SEVERITIES.index, reverse=True))
    if "breaking_on_path" in mat:
        if isinstance(mat["breaking_on_path"], bool):
            kw["breaking_is_material"] = mat["breaking_on_path"]
        else:
            problems.append("materiality.breaking_on_path must be true or false")
    crit = raw.get("criticality")
    if crit is not None:
        if not isinstance(crit, dict):
            problems.append("criticality must be an object of service name -> level")
        elif len(crit) > MAX_SERVICES:
            problems.append(f"criticality may name at most {MAX_SERVICES} services")
        else:
            out = {}
            for svc, level in crit.items():
                if not SERVICE_NAME.match(str(svc)):
                    problems.append(f"criticality: '{svc}' is not a valid service name")
                elif level not in CRITICALITIES:
                    problems.append(f"criticality.{svc} must be one of {', '.join(CRITICALITIES)} (got {level!r})")
                else:
                    out[svc] = level            # 'none' is kept: it removes a criticality the service declared for itself
            kw["criticality"] = out
    com = section("comments")
    if "audience" in com:
        if com["audience"] is None or com["audience"] in AUDIENCES:
            kw["comment_audience"] = com["audience"]
        else:
            problems.append(f"comments.audience must be one of {', '.join(AUDIENCES)} or null (got {com['audience']!r})")
    own = raw.get("ownership")
    if own is not None:
        if not isinstance(own, dict) or len(own) > MAX_SERVICES:
            problems.append(f"ownership must be an object of service name -> team (at most {MAX_SERVICES})")
        else:
            out = {}
            for svc, team in own.items():
                if not SERVICE_NAME.match(str(svc)):
                    problems.append(f"ownership: '{svc}' is not a valid service name")
                elif not isinstance(team, str) or not team.strip() or len(team) > 120:
                    problems.append(f"ownership.{svc} must be a team name")
                else:
                    out[svc] = team.strip()
            kw["ownership"] = out
    if raw.get("policies") is not None:
        from .policy import validate as validate_policies
        pol = validate_policies(raw["policies"], problems)
        if pol is not None:
            kw["policies"] = pol
    it = section("itsm")
    if it:
        out = {}
        if it.get("provider") not in (None, "servicenow"):
            problems.append(f"itsm.provider must be servicenow or null (got {it.get('provider')!r})")
        elif it.get("provider"):
            out["provider"] = "servicenow"
        url = it.get("instance_url")
        if url is not None:
            if not isinstance(url, str) or not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?/?", url):
                problems.append("itsm.instance_url must be https://<instance host> (for example https://acme.service-now.com)")
            else:
                out["instance_url"] = url.rstrip("/")
        if "auto_attach" in it:
            if isinstance(it["auto_attach"], bool):
                out["auto_attach"] = it["auto_attach"]
            else:
                problems.append("itsm.auto_attach must be true or false")
        if out.get("provider") and not out.get("instance_url"):
            problems.append("itsm.instance_url is required when itsm.provider is set")
        kw["itsm"] = {k: v for k, v in out.items() if v}          # canonical: auto_attach false == absent, so to_dict() round-trips
    ret = section("retention")
    if ret:
        from .retention import validate as validate_retention
        r = validate_retention({k: v for k, v in ret.items() if k in SECTIONS["retention"]}, problems)   # unknown keys: reported above
        if r is not None:
            kw["retention"] = {k: v for k, v in r.items() if v is not None}       # canonical: null == absent == keep forever
    if raw.get("coordination") is not None:
        from .coordination import validate as validate_coordination
        co = validate_coordination(raw["coordination"], problems)
        if co is not None:
            kw["coordination"] = co
    inc = section("incidents")
    if "window_hours" in inc:
        w = inc["window_hours"]
        if isinstance(w, bool) or not isinstance(w, (int, float)) or not 1 <= w <= 2160:
            problems.append("incidents.window_hours must be a number of hours from 1 to 2160")
        else:
            kw["incident_window_hours"] = w
    comp = section("compatibility")
    if "rules" in comp:
        rv, out = comp["rules"], {}
        known = compatibility_rules()
        if not isinstance(rv, dict):
            problems.append("compatibility.rules must be an object of rule id -> breaking | compatible")
        else:
            for rule, level in rv.items():
                if rule not in known:
                    problems.append(f"compatibility.rules: unknown rule '{rule}'{_suggest(rule, known)}; rules are {', '.join(sorted(known))}")
                elif level not in ("breaking", "compatible"):
                    problems.append(f"compatibility.rules.{rule} must be breaking or compatible (got {level!r})")
                else:
                    out[rule] = level
            kw["compatibility"] = out
    chat = section("chat")
    if "llm" in chat:
        if isinstance(chat["llm"], bool):
            kw["chat_llm"] = chat["llm"]
        else:
            problems.append("chat.llm must be true or false")
    if "vocabulary" in chat:
        voc = chat["vocabulary"]
        word = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{0,59}$")
        if not isinstance(voc, dict) or len(voc) > MAX_VOCABULARY:
            problems.append(f"chat.vocabulary must be an object of at most {MAX_VOCABULARY} word -> word of the code entries")
        else:
            bad = [k for k, v in voc.items() if not (isinstance(k, str) and isinstance(v, str) and word.match(k) and word.match(v))]
            if bad:
                problems.append(f"chat.vocabulary: '{bad[0]}' must map a word to a word (letters, digits, space, - or _; at most 60)")
            else:
                kw["chat_vocabulary"] = {k.strip().lower(): v.strip().lower() for k, v in voc.items()}
    scan = section("scan")
    if "schedule_minutes" in scan:
        m = scan["schedule_minutes"]
        if m is None:
            kw["scan_schedule_minutes"] = None
        else:
            v = _int(problems, "scan.schedule_minutes", m, 15, 10080)
            if v is not None:
                kw["scan_schedule_minutes"] = v
    if raw.get("knowledge_fabric") is not None:
        kf = validate_kf(raw["knowledge_fabric"], problems)
        if kf is not None and kf_canonical(kf) != kf_canonical({}):     # the defaults are stored as {}, so a round trip is a fixed point
            kw["knowledge_fabric"] = kf_canonical(kf)
    if problems:
        raise ConfigError(problems)
    return TenantConfig(**kw)


def compatibility_rules() -> dict:
    """Every configurable compatibility rule and its default (REST contracts, event and message contracts)."""
    from .contracts import RULES
    from .events import EVENT_RULES
    return {**RULES, **EVENT_RULES}


def diff(a: dict, b: dict) -> list:
    """Setting-by-setting differences between two normalised configurations: [{path, from, to}] (None = not set)."""
    out = []

    def walk(x, y, path):
        if isinstance(x, dict) or isinstance(y, dict):
            x, y = x if isinstance(x, dict) else {}, y if isinstance(y, dict) else {}
            for k in sorted(set(x) | set(y)):
                walk(x.get(k), y.get(k), f"{path}.{k}" if path else k)
        elif x != y:
            out.append({"path": path, "from": x, "to": y})
    walk(a, b, "")
    return out


# ---- persistence (shared by the runtime Store and the admin CLI; the caller supplies a tenant-bound or admin connection) --------------------
def latest(conn, tenant_id: str) -> TenantConfig:
    row = conn.execute("select version, config, config_hash from tenant_config_versions where tenant_id = %s order by version desc limit 1",
                       (tenant_id,)).fetchone()
    return TenantConfig.from_stored(row[1], row[0], row[2]) if row else DEFAULT


def get_version(conn, tenant_id: str, version: int) -> Optional[dict]:
    r = conn.execute("select version, config, config_hash, comment, actor, created_at from tenant_config_versions "
                     "where tenant_id = %s and version = %s", (tenant_id, version)).fetchone()
    return _meta(r) if r else None


def list_versions(conn, tenant_id: str, limit: int = 50) -> list:
    return [_meta(r, with_config=False) for r in conn.execute(
        "select version, config, config_hash, comment, actor, created_at from tenant_config_versions where tenant_id = %s "
        "order by version desc limit %s", (tenant_id, limit))]


def _meta(r, with_config: bool = True) -> dict:
    d = {"version": r[0], "id": f"tenant-v{r[0]}:{r[2][:8]}", "hash": r[2], "comment": r[3], "actor": r[4], "created_at": r[5].isoformat(timespec="seconds")}
    return {**d, "config": r[1]} if with_config else d


class ConfigConflict(Exception):
    """The configuration changed since the version the caller edited (expected_version): the change is not saved."""

    def __init__(self, version: int):
        super().__init__("the configuration changed since you read it: reload and apply your change again")
        self.version = version


def latest_raw(conn, tenant_id: str) -> tuple:
    """(version, stored settings) of the newest version, read in the caller's transaction; (0, {}) when none. Take the configuration lock
    first (put_version's advisory lock) for a read-modify-write that cannot lose another save."""
    r = conn.execute("select version, config from tenant_config_versions where tenant_id = %s order by version desc limit 1", (tenant_id,)).fetchone()
    return (r[0], r[1]) if r else (0, {})


def lock(conn, tenant_id: str) -> None:
    conn.execute("select pg_advisory_xact_lock(hashtextextended(%s, 11))", (str(tenant_id),))


def put_version(conn, tenant_id: str, raw: dict, comment: Optional[str] = None, actor: Optional[str] = None,
                expected_version: Optional[int] = None) -> dict:
    """Validate and store a new version. Identical to the current version -> no new version (created False). Raises ConfigError, and
    ConfigConflict when expected_version is given and is not the current version (checked under the configuration lock, so two saves of the
    same version can never both succeed)."""
    cfg = parse(raw)
    from .scrub import scrub_text
    from psycopg.types.json import Jsonb
    settings, digest = cfg.to_dict(), cfg.settings_digest()
    comment = scrub_text((comment or "").strip()[:MAX_COMMENT], True)[0] or None
    lock(conn, tenant_id)
    last = conn.execute("select version, config, config_hash from tenant_config_versions where tenant_id = %s order by version desc limit 1",
                        (tenant_id,)).fetchone()
    if expected_version is not None and expected_version != (last[0] if last else 0):
        raise ConfigConflict(last[0] if last else 0)
    if last and last[2] == digest:
        return {"version": last[0], "created": False, "id": f"tenant-v{last[0]}:{digest[:8]}", "changes": []}
    changes = diff(last[1] if last else DEFAULT.to_dict(), settings)
    version = (last[0] if last else 0) + 1
    conn.execute("insert into tenant_config_versions (tenant_id, version, config, config_hash, comment, actor) values (%s, %s, %s, %s, %s, %s)",
                 (tenant_id, version, Jsonb(settings), digest, comment, (actor or "")[:64] or None))
    return {"version": version, "created": True, "id": f"tenant-v{version}:{digest[:8]}", "changes": changes}
