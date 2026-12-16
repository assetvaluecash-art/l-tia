"""Words: how a question and a code name are cut into pieces that can be compared.

`get_job_client`, `JobClient` and "job client" all become the words job and client. Plurals and common verb endings are folded
("jobs", "scheduling"), and two words that share most of their start count as a partial match ("delete" and "deleting").
"""
from __future__ import annotations

import re

_PIECE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z0-9]+|[A-Z0-9]+")
_PUNCT = "?!,;:()[]\"'`<>"

# words that carry no component name
STOP = frozenset("""
a an the of to in on at by for from with within without into onto over under about as and or but nor so than then also too very just
i me my we us our you your he she they them their it its this that these those there here
is are was were be been being am do does did done doing have has had having can could would should will shall may might must
who whom whose what which where when why how whether if else not no yes any all some each every other another
please tell show give find look know want need like let say get got me more most much many few lot lots
""".split())

# words that say what is being asked, not what it is asked about (a name that contains one is still found when typed as code:
# `test_query`, `call_api`)
ASKING = frozenset("""
use uses used using usage usages call calls called calling caller callers callee callees consume consumes consumed consumer consumers
depend depends depended depending dependency dependencies dependent dependents rely relies relied
break breaks broken breaking change changes changed changing modify modifies modified remove removed rename renamed refactor
impact impacts impacted affect affects affected safe risk risky riskiest
test tests tested testing retest cover covers covered covering coverage exercise exercises exercised exercising untested
flow flows happen happens happened walk through step steps trace work works
code component components part parts piece pieces thing things shared common hotspot hotspots
directly indirectly currently really actually exactly else anything anyone something someone
blow blows up fall falls over goes wrong touch
""".split())

# words that name the kind of component wanted
TYPE_HINTS = {"endpoint": "endpoint", "endpoints": "endpoint", "route": "endpoint", "routes": "endpoint",
              "function": "function", "functions": "function", "method": "function", "methods": "function",
              "class": "type", "classes": "type", "schema": "schema", "schemas": "schema",
              "table": "table", "tables": "table"}

HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
ENDPOINT = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/[A-Za-z0-9_\-./{}:<>]*)", re.I)
_PARAM = re.compile(r"\{[^/{}]*\}|<[^/<>]*>|(?<=/):[A-Za-z_]\w*")


def split_identifier(name: str) -> list:
    """get_job_client -> [get, job, client]; HTMLReport2 -> [html, report2]; neo4j stays one word."""
    out = []
    for part in re.split(r"[^A-Za-z0-9]+", name or ""):
        out += [w.lower() for w in _PIECE.findall(part)]
    return out


def stem(word: str) -> str:
    w = word.lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    cut = None
    if len(w) > 5 and w.endswith("ing"):
        cut = w[:-3]
    elif len(w) > 4 and w.endswith("ed"):
        cut = w[:-2]
    if cut is not None:
        return cut[:-1] if len(cut) > 3 and cut[-1] == cut[-2] and cut[-1] not in "aeiouls" else cut       # submitted -> submit
    if len(w) > 4 and w.endswith(("sses", "xes", "zes", "ches", "shes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def similarity(a: str, b: str) -> float:
    """Two stems: 1.0 when equal, 0.8 when they share most of their start (delet / delete, schedul / scheduler), else 0."""
    if a == b:
        return 1.0
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    short, long = sorted((len(a), len(b)))
    return 0.8 if n >= 4 and n >= 0.75 * short and n >= 0.5 * long else 0.0


def norm_route(path: str) -> str:
    """/jobs/{job_id}, /jobs/<id> and /jobs/:id are all /jobs/{} (the form TIA's graph view shows)."""
    return _PARAM.sub("{}", path.strip()).rstrip("/") or "/"


def raw_tokens(question: str) -> list:
    """The question's tokens as typed, without the punctuation around them (inner dots, slashes and underscores are kept)."""
    out = []
    for tok in question.split():
        t = tok.strip(_PUNCT)
        t = re.sub(r"['’]s$", "", t).rstrip(".")
        if t:
            out.append(t)
    return out


def is_code_like(token: str) -> bool:
    """Looks like an identifier a person copied rather than an English word: has _ . :: / or inner capitals or digits among letters."""
    if any(c in token for c in "_/") or "::" in token or "." in token.strip("."):
        return True
    if re.search(r"[a-z][A-Z]", token) or re.search(r"[A-Z]{2,}[a-z]", token):
        return True
    return bool(re.search(r"[A-Za-z]", token) and re.search(r"\d", token))


def content_words(question: str, skip: tuple = ()) -> tuple[list, str | None]:
    """-> (stems of the words that may name a component, in order and without repeats; the type the question asks for, if any).
    `skip`: spans of the question already understood as something else (an endpoint, an exact name)."""
    q = question
    for s in skip:
        q = q.replace(s, " ")
    words, hint = [], None
    for tok in raw_tokens(q):
        for w in split_identifier(tok):
            if w in TYPE_HINTS:
                hint = hint or TYPE_HINTS[w]
            elif w not in STOP and len(w) > 1:
                words.append(w)
    out = []
    for w in words:
        if w in ASKING:
            continue
        s = stem(w)
        if s not in out:
            out.append(s)
    return out, hint
