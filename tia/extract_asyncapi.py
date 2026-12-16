"""AsyncAPI adapter (PRD FR-019 / FR-020 events, FR-017 "external catalogs enrich and corroborate").

An AsyncAPI document is the owner's own statement of which topics a service sends to and receives from, and of the messages on them.
It is read into the event model the code readers already fill (``RepoExtract.events`` / ``RepoExtract.event_schemas``), so the
topic graph, the schema comparison (``events.diff_events``) and the consumers' view of a change apply to it unchanged. Like the
OpenAPI reader (``extract_openapi``):

* a document is recognised by its content (a top-level ``asyncapi:`` key holding a 2.x or 3.x version in the first 4 KB), whatever
  its name;
* it is parsed with ``yaml.safe_load`` / ``json`` only, and ``$ref`` is followed inside the same file only: nothing is fetched,
  another file is never opened (a file's facts depend only on that file, so the per-file cache stays valid);
* no model, no guessing: what the document does not say is left out.

Direction is the one place the two major versions differ, and getting it wrong reverses every edge of the graph:

* AsyncAPI 3.x describes the application itself: ``operations.<id>.action: send`` means it produces, ``receive`` that it consumes;
  the channel is a ``$ref`` to ``channels.<name>`` whose ``address`` is the topic (the channel key when the address is absent or
  null, i.e. dynamic).
* AsyncAPI 2.x describes what OTHERS may do with the application: ``publish`` on a channel means clients publish to it, so the
  application CONSUMES; ``subscribe`` means clients subscribe to it, so the application PRODUCES. The channel key is the topic.

Each operation becomes an event declared by the owner (``declared: True``, ``via: "asyncapi"``, no function: the code that sends or
listens is found by topic by the code readers). Each message payload that is a JSON Schema object (or an Avro record, by its
``schemaFormat``) becomes an event schema of format ``"asyncapi"`` tied to the operation's topic (``topic_source: "asyncapi"``).

Safety: a document over 5 MB, or one holding more than 1000 YAML anchors and aliases (the "billion laughs" expansion), is refused
before it is built; deep nesting (RecursionError) is reported as a failure; reference chains, nested properties and field counts are
bounded.
"""
from __future__ import annotations

import json
import re

import yaml

from . import EXTRACTOR_VERSION
from .events import parse_event_schema
from .extract_openapi import _key_at, _line_at, split_ref, walk_pointer
from .models import RepoExtract

ASYNCAPI_EXT = (".yaml", ".yml", ".json")
ASYNCAPI_NAME = re.compile(r"(?:^|/)asyncapi[^/]*\.(?:ya?ml|json)$", re.I)
MAX_ASYNCAPI = 5 * 1024 * 1024
MAX_ALIASES = 1000                 # YAML anchors + aliases together: a real document needs a handful, an expansion bomb thousands
SNIFF_BYTES = 4096
MAX_REF_DEPTH = 32                 # a chain of $ref to $ref ... (cycles are caught separately)
MAX_FIELD_DEPTH = 3                # nested object properties are named parent.child, down to this depth
MAX_FIELDS = 500                   # fields per message: a payload is a contract, not a data dump
MAX_SUMMARY = 300
_YAML_KEY = re.compile(r"""^asyncapi[ \t]*:[ \t]*["']?[23]\.""", re.M)      # top level: the key starts the line
_JSON_KEY = re.compile(r'"asyncapi"\s*:\s*"[23]\.')
_NAME_SAFE = re.compile(r"[^A-Za-z0-9._\-]")


def is_asyncapi_candidate(path: str) -> bool:
    """A file that may hold an AsyncAPI document: YAML or JSON, outside node_modules."""
    return path.lower().endswith(ASYNCAPI_EXT) and "/node_modules/" not in "/" + path


def is_asyncapi_file(path: str, text: str | None = None) -> bool:
    """With the text: a top-level ``asyncapi: 2.x|3.x`` key in the first 4 KB (the full parse still confirms it). Without it (only a
    path is known, e.g. a card): the name rule asyncapi*.yaml|yml|json, the same rule ``apiformats`` lists the format by."""
    if not is_asyncapi_candidate(path):
        return False
    if text is None:
        return bool(ASYNCAPI_NAME.search(path))
    head = text[:SNIFF_BYTES]
    return bool(_YAML_KEY.search(head) or _JSON_KEY.search(head))       # YAML may hold JSON text: either form counts


def _text(v, limit: int):
    if not isinstance(v, str) or not v.strip():
        return None
    v = " ".join(v.split())
    return v if len(v) <= limit else v[: limit - 3] + "..."


def _too_many_aliases(text: str) -> bool:
    """Counts anchors (&a) and aliases (*a) with the YAML scanner, which builds nothing, so an expansion bomb costs only its own
    length. A regular expression would count `*` in cron strings and Markdown descriptions."""
    n = 0
    for tok in yaml.scan(text, Loader=yaml.SafeLoader):
        if isinstance(tok, (yaml.AliasToken, yaml.AnchorToken)):
            n += 1
            if n > MAX_ALIASES:
                return True
    return False


class _Doc:
    """One parsed AsyncAPI document: local references, message lookup and the field reading of payloads."""

    def __init__(self, spec: dict, text: str):
        self.spec, self.text = spec, text

    def deref(self, node):
        """Follow local $refs (``#/...``) with cycle protection -> (node, name of the last reference or None). A reference to
        another file or a URL is not followed: the node comes back empty (nothing is fetched)."""
        seen: set = set()
        name = None
        for _ in range(MAX_REF_DEPTH):
            if not (isinstance(node, dict) and isinstance(node.get("$ref"), str)):
                break
            f, p = split_ref(node["$ref"])
            if f or p in seen:
                return {}, name
            seen.add(p)
            name = p.rsplit("/", 1)[-1].replace("~1", "/").replace("~0", "~") or name
            node = walk_pointer(self.spec, p)
        return (node if isinstance(node, dict) else {}), name

    def line_of(self, *keys) -> int | None:
        """Line of the last key, each searched after the previous one (``operations`` then the operation id); None when one is
        missing (the caller falls back to a line it knows)."""
        at = 0
        for k in keys:
            at = _key_at(self.text, str(k), at)
            if at < 0:
                return None
        return _line_at(self.text, at)

    def first_line(self, *paths, default: int = 1) -> int:
        """The line of the first key path found."""
        for p in paths:
            n = self.line_of(*p)
            if n is not None:
                return n
        return default

    # payload fields -------------------------------------------------------------------------------------------------------------

    def _merged(self, schema, depth: int = 0) -> dict:
        """A JSON Schema object with allOf members merged in (properties and required), local references followed."""
        sch, _ = self.deref(schema)
        if not isinstance(sch.get("allOf"), list) or depth > MAX_REF_DEPTH:
            return sch
        props, req = dict(sch.get("properties") or {}), list(sch.get("required") or [])
        for part in sch["allOf"]:
            m = self._merged(part, depth + 1)
            props.update(m.get("properties") or {})
            req += list(m.get("required") or [])
        return {**sch, "properties": props, "required": req}

    def fields(self, schema, prefix: str = "", depth: int = 0, out: dict | None = None) -> dict:
        """JSON Schema properties -> event fields {name: {"type", "required", "has_default", "allowed"?}}, the shape
        ``events.parse_event_schema`` gives so ``diff_events`` compares them the same way. A property that is itself an object with
        properties adds its own fields as parent.child (to MAX_FIELD_DEPTH): a nested field removed is a change for consumers too."""
        out = {} if out is None else out
        sch = self._merged(schema)
        if sch.get("type") == "array" and isinstance(sch.get("items"), dict) and not sch.get("properties") and depth == 0:
            sch = self._merged(sch["items"])                          # a message that is a list of records: the record's fields
        props = sch.get("properties")
        if not isinstance(props, dict):
            return out
        req = {str(r) for r in (sch.get("required") or []) if isinstance(r, (str, int))}
        for k, raw in props.items():
            if len(out) >= MAX_FIELDS:
                break
            raw = raw if isinstance(raw, dict) else {}
            target, ref_name = self.deref(raw)
            t = ref_name if "$ref" in raw and ref_name else target.get("type") or "object"      # as parse_event_schema names it
            t = " | ".join(map(str, t)) if isinstance(t, list) else str(t)
            enum = target.get("enum") if isinstance(target.get("enum"), list) else None
            name = f"{prefix}{k}"
            out[name] = {"type": t, "required": str(k) in req, "has_default": "default" in target,
                         **({"allowed": [str(x) for x in enum]} if enum is not None else {})}
            if depth + 1 < MAX_FIELD_DEPTH and isinstance(self._merged(raw).get("properties"), dict):
                self.fields(raw, f"{name}.", depth + 1, out)
        return out


def _payload_record(doc: _Doc, message: dict) -> tuple[dict, str] | None:
    """A message -> (fields, payload format) or None when its payload is not a schema TIA reads (a string, an external file)."""
    payload = message.get("payload")
    if not isinstance(payload, dict):
        return None
    fmt = str(message.get("schemaFormat") or "")
    if fmt.startswith("application/vnd.apache.avro"):               # Avro payload: the Avro reader the .avsc files go through
        sch = parse_event_schema("payload.avsc", json.dumps(doc.deref(payload)[0], default=str))
        return (sch["fields"], "avro") if sch and sch.get("format") == "avro" else None
    if isinstance(payload.get("schema"), dict) and isinstance(payload.get("schemaFormat"), str):    # 3.x multi-format schema object
        return _payload_record(doc, {"payload": payload["schema"], "schemaFormat": payload["schemaFormat"]})
    target = doc._merged(payload)
    if target.get("type") == "array" and isinstance(target.get("items"), dict):
        target = doc._merged(target["items"])
    if not isinstance(target.get("properties"), dict):
        return None                                                    # a scalar or open payload: no fields to compare
    return doc.fields(payload), "json-schema"


def _messages_2x(doc: _Doc, op: dict, line: int) -> list:
    """2.x: ``message`` of an operation, a single message or ``oneOf`` a list -> [(name or None, message dict, line)]. A message
    referenced from components is placed at its components entry, an inline one at its operation."""
    raw = op.get("message")
    if not isinstance(raw, dict):
        return []
    items = raw["oneOf"] if isinstance(raw.get("oneOf"), list) else [raw]
    out = []

    def at(ref_name):
        return doc.first_line(("components", "messages", ref_name), default=line) if ref_name else line
    for item in items:
        msg, ref_name = doc.deref(item)
        if isinstance(msg.get("oneOf"), list):                         # a component message that is itself a oneOf
            for sub in msg["oneOf"]:
                m2, n2 = doc.deref(sub)
                if m2:
                    out.append((m2.get("name") or n2, m2, at(n2)))
        elif msg:
            out.append((msg.get("name") or ref_name, msg, at(ref_name)))
    return out


def _messages_3x(doc: _Doc, op: dict, channel: dict, ch_key, line: int) -> list:
    """3.x: the operation's ``messages`` (references into the channel) or, when it lists none, every message of the channel
    -> [(name or None, message dict, line)]."""
    if isinstance(op.get("messages"), list) and op["messages"]:
        items = [(None, m) for m in op["messages"]]
    elif isinstance(channel.get("messages"), dict):
        items = list(channel["messages"].items())
    else:
        items = []
    out = []
    for key, item in items:
        msg, ref_name = doc.deref(item)
        if not msg:
            continue
        name = msg.get("name") or (ref_name if ref_name and not str(ref_name).isdigit() else None) or key
        mline = doc.first_line(("components", "messages", name), ("channels", ch_key, "messages", key or name), default=line) \
            if name else line
        out.append((name, msg, mline))
    return out


def _channel_3x(doc: _Doc, ref_holder) -> tuple[str | None, dict, str | None]:
    """A 3.x ``channel: {$ref: '#/channels/x'}`` -> (topic, channel, channel key). Topic: the channel's address, or its key when the
    address is absent or null (a dynamic address)."""
    if not isinstance(ref_holder, dict):
        return None, {}, None
    ch, key = doc.deref(ref_holder)
    if not ch and not key:
        return None, {}, None
    addr = ch.get("address")
    topic = str(addr) if isinstance(addr, (str, int, float)) and not isinstance(addr, bool) and str(addr).strip() else key
    return topic, ch, key


def _schema_name(name, operation_id: str, kind: str) -> str:
    n = str(name) if name else f"{operation_id}.{kind}.message"
    return _NAME_SAFE.sub("_", n)[:200]


def extract_asyncapi(repo: str, service: str, path: str, text: str, strip: tuple = ()) -> RepoExtract:
    """Facts of one AsyncAPI document. files_analysed=1 when it is read; a document that does not parse (or is refused by a safety
    limit) is one files_failed entry and nothing else; a YAML / JSON file that parses but is not AsyncAPI 2.x / 3.x counts as a
    non-analysed file. ``strip`` (gateway prefixes) is accepted for the reader signature shared with extract_openapi and unused:
    topics are not HTTP paths."""
    out = RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION)

    def fail(msg):
        out.files_failed.append({"file": path, "error": msg})
        return out

    if len(text) > MAX_ASYNCAPI or len(text.encode("utf-8", "replace")) > MAX_ASYNCAPI:
        return fail("AsyncAPI document larger than 5 MB")
    is_json = path.lower().endswith(".json")
    try:
        if not is_json and _too_many_aliases(text):
            return fail(f"AsyncAPI document holds more than {MAX_ALIASES} YAML anchors and aliases; not read")
        spec = json.loads(text) if is_json else yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as e:
        return fail(f"AsyncAPI document does not parse: {str(e)[:80]}")
    except RecursionError:
        return fail("AsyncAPI document nested too deeply; not read")
    version = str(spec.get("asyncapi")) if isinstance(spec, dict) and spec.get("asyncapi") is not None else ""
    if not version.startswith(("2.", "3.")):
        out.non_python_files = 1                                       # sniffed like AsyncAPI but is not a 2.x / 3.x document
        return out
    doc = _Doc(spec, text)
    try:
        if version.startswith("3."):
            _read_3x(doc, out, service, path)
        else:
            _read_2x(doc, out, service, path)
    except RecursionError:
        return fail("AsyncAPI document nested too deeply; not read")
    out.files_analysed = 1
    return out


def _add(out: RepoExtract, doc: _Doc, service: str, path: str, kind: str, topic, operation_id: str, op: dict, line: int,
         messages: list) -> None:
    if topic is None:
        return
    ev = {"kind": kind, "topic": str(topic), "function_id": None, "file": path, "line": line, "via": "asyncapi", "declared": True,
          "operation_id": operation_id}
    summary = _text(op.get("summary") or op.get("description"), MAX_SUMMARY)
    if summary:
        ev["summary"] = summary
    out.events.append(ev)
    for name, msg, mline in messages:
        rec = _payload_record(doc, msg)
        if rec is None:
            continue
        fields, payload_format = rec
        sname = _schema_name(name, operation_id, kind)
        sid = f"{service}:eschema:{sname}"
        if any(s["id"] == sid for s in out.event_schemas):
            continue                                                   # one record per message: the first topic it is used on
        out.event_schemas.append({"id": sid, "name": sname, "format": "asyncapi", "payload_format": payload_format, "fields": fields,
                                  "topic": str(topic), "topic_source": "asyncapi", "file": path, "line": mline,
                                  "operation_id": operation_id})


def _read_3x(doc: _Doc, out: RepoExtract, service: str, path: str) -> None:
    ops = doc.spec.get("operations")
    if not isinstance(ops, dict):
        return                                                         # a component library: no operations, nothing produced or consumed
    for op_key, raw in ops.items():
        op, _ = doc.deref(raw)
        action = op.get("action")
        if action not in ("send", "receive"):
            continue
        kind = "produces" if action == "send" else "consumes"
        topic, ch, ch_key = _channel_3x(doc, op.get("channel"))
        oid = str(op_key)
        line = doc.first_line(("operations", oid))
        _add(out, doc, service, path, kind, topic, oid, op, line, _messages_3x(doc, op, ch, ch_key, line))
        reply = op.get("reply")
        reply, _ = doc.deref(reply) if isinstance(reply, dict) else ({}, None)
        if reply:
            # request/reply: the reply travels the other way (a sender receives it, a receiver sends it). A runtime address
            # expression ($message.header#/replyTo) names no topic and is left out.
            rtopic, rch, rkey = _channel_3x(doc, reply.get("channel"))
            if rtopic is None and isinstance(reply.get("address"), dict):
                addr, _ = doc.deref(reply["address"])
                loc = addr.get("location")
                rtopic = loc if isinstance(loc, str) and loc and not loc.startswith("$") else None
            _add(out, doc, service, path, "consumes" if kind == "produces" else "produces", rtopic, f"{oid}.reply", reply, line,
                 _messages_3x(doc, reply, rch, rkey, line))


def _read_2x(doc: _Doc, out: RepoExtract, service: str, path: str) -> None:
    channels = doc.spec.get("channels")
    if not isinstance(channels, dict):
        return
    for ch_key, raw in channels.items():
        ch, _ = doc.deref(raw)
        for verb in ("publish", "subscribe"):
            op = ch.get(verb)
            if not isinstance(op, dict):
                continue
            # spec semantics: clients PUBLISH to the channel -> the application consumes; clients SUBSCRIBE -> it produces
            kind = "consumes" if verb == "publish" else "produces"
            oid = str(op.get("operationId") or f"{verb} {ch_key}")
            line = doc.first_line(("channels", ch_key, verb), ("channels", ch_key))
            _add(out, doc, service, path, kind, str(ch_key), oid, op, line, _messages_2x(doc, op, line))


def link_asyncapi(out: RepoExtract) -> None:
    """Assembly step: call it after ``events.assign_topics``. There is nothing to link by function: an AsyncAPI operation names no
    code, and the functions that send or listen are found by topic by the code readers; both meet on the topic node of the graph.
    What it does, and why:

    1. Identical declared events collapse (same file, kind, topic, line and operation): ``graph`` makes one listener node per
       file:line:topic, and a repeated producer edge says nothing new.
    2. ``topic_source`` goes back to "asyncapi" on AsyncAPI schemas: ``assign_topics`` labels every schema that carries a topic
       "schema"; the source matters to a reader (a channel of the owner's document, not a field of a schema file).
    3. Schema ids stay unique, because ``diff_events`` and the graph key event schemas by id. An AsyncAPI message identical to one
       already kept (another copy of the document) is dropped; one whose id is already taken by a schema file or by a different
       message becomes ``<id>@<file>`` (deterministic: it depends on the file only).
    4. Precedence notes where an AsyncAPI message and a schema file (.avsc / JSON Schema) describe the same event (same name, or same
       topic). The schema file keeps its record and its fields: it is what the code serialises with, and it keeps its own change
       history. When that schema file has no topic, or only one inferred from its file name, it takes the AsyncAPI channel's topic
       (``topic_source`` "asyncapi": an explicit declaration beats a name match). Both records point at each other
       (``schema_files`` / ``asyncapi``) with the field names that only one of them has, so the published contract and the code's
       schema disagreeing is visible. Nothing else is dropped.
    """
    seen, events = set(), []
    for e in out.events:
        if e.get("via") == "asyncapi":
            key = (e["file"], e["kind"], e["topic"], e["line"], e.get("operation_id"))
            if key in seen:
                continue
            seen.add(key)
        events.append(e)
    out.events[:] = events
    if not any(s.get("format") == "asyncapi" for s in out.event_schemas):
        return
    others = [s for s in out.event_schemas if s.get("format") != "asyncapi"]
    taken = {s["id"]: s for s in others}
    kept = []
    for s in sorted((s for s in out.event_schemas if s.get("format") == "asyncapi"), key=lambda s: (s["file"], s["line"], s["id"])):
        if s.get("topic") and s.get("topic_source") in ("schema", None):
            s["topic_source"] = "asyncapi"
        base_id = s["id"]
        alt_id = f"{base_id}@{s['file']}"
        if any(p is not None and p.get("format") == "asyncapi" and p["fields"] == s["fields"] and p.get("topic") == s.get("topic")
               for p in (taken.get(base_id), taken.get(alt_id))):
            continue                                                   # the same message in another copy of the document
        if base_id in taken:
            if alt_id in taken:                                        # two different messages of one name in one file: keep the first
                continue
            s["id"] = alt_id
        taken[s["id"]] = s
        kept.append((base_id, s))
    for base_id, s in kept:
        for o in others:
            same_name = o["id"] == base_id
            if not (same_name or (o.get("topic") and o.get("topic") == s.get("topic"))):
                continue
            if same_name and s.get("topic") and (not o.get("topic") or o.get("topic_source") == "file_name"):
                o["topic"], o["topic_source"] = s["topic"], "asyncapi"
            note = {"schema": o["id"], "file": o["file"], "line": o["line"]}
            only_aa, only_o = sorted(set(s["fields"]) - set(o["fields"])), sorted(set(o["fields"]) - set(s["fields"]))
            if only_aa or only_o:
                note["fields_only_in_asyncapi"], note["fields_only_in_schema_file"] = only_aa, only_o
            if note not in s.setdefault("schema_files", []):
                s["schema_files"].append(note)
            ref = {"schema": s["id"], "file": s["file"], "line": s["line"]}
            if ref not in o.setdefault("asyncapi", []):
                o["asyncapi"].append(ref)
            s["precedence"] = ("schema file: its record and fields are what the code serialises with; this AsyncAPI message is the "
                               "published contract, kept alongside")
    ids = {id(s) for _, s in kept}
    out.event_schemas[:] = [s for s in out.event_schemas if s.get("format") != "asyncapi" or id(s) in ids]

