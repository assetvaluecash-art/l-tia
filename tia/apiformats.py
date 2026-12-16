"""API description documents TIA does not read yet (docs/plans/AGENT-TEST-PLAN.md WP11).

Recognised by file name only, so a Code Scanner card carries the same fact. Each is listed in RepoExtract.api_documents_unread and
the agent plan shows it as a blind spot: the operations it declares are not in the graph. When a reader for a format is added, the
format leaves UNREAD.
"""
from __future__ import annotations

import re

UNREAD = (
    ("wsdl", re.compile(r"\.wsdl$", re.I)),
    ("raml", re.compile(r"\.raml$", re.I)),
    ("api_blueprint", re.compile(r"\.apib$", re.I)),
    ("postman", re.compile(r"(?:postman_collection[^/]*|\.postman_collection)\.json$", re.I)),
    ("har", re.compile(r"\.har$", re.I)),
    ("arazzo", re.compile(r"(?:^|/)[^/]*arazzo[^/]*\.(?:ya?ml|json)$", re.I)),
    ("typespec", re.compile(r"\.tsp$", re.I)),
    ("smithy", re.compile(r"\.smithy$", re.I)),
)
_SKIP = re.compile(r"(?:^|/)(?:node_modules|vendor|third_party|\.git|dist|build|target)/|(?:^|/)google/(?:api|protobuf|rpc)/")
MAX_LISTED = 200


def detect_unread(paths) -> list:
    """[{file, format}] for the API documents among paths that TIA does not read (vendored copies left out)."""
    out = []
    for p in sorted(paths or ()):
        if _SKIP.search(p):
            continue
        fmt = next((name for name, rx in UNREAD if rx.search(p)), None)
        if fmt:
            out.append({"file": p, "format": fmt})
            if len(out) >= MAX_LISTED:
                break
    return out
