"""tia.answer/1 as plain text, for the command line (tia ask) and logs: the summary, then each part in its shape. An unknown shape is shown
by its summary (plan section 10.8)."""
from __future__ import annotations

_COLS = 6
_ROWS = 20


def _cell(v) -> str:
    if isinstance(v, (list, tuple)):
        v = ", ".join(str(x.get("name") if isinstance(x, dict) else x) for x in v[:4]) + (" ..." if len(v) > 4 else "")
    elif isinstance(v, dict):
        v = ", ".join(f"{k}={x}" for k, x in list(v.items())[:4])
    s = "" if v is None else str(v)
    return s if len(s) <= 60 else s[:57] + "..."


def _table(rows: list, columns: list) -> list:
    cols = [c for c in (columns or [])][:_COLS] or ["name"]
    grid = [cols] + [[_cell(r.get(c)) for c in cols] for r in rows[:_ROWS]]
    width = [max(len(row[i]) for row in grid) for i in range(len(cols))]
    out = ["  " + "  ".join(x.ljust(width[i]) for i, x in enumerate(row)).rstrip() for row in grid]
    out.insert(1, "  " + "  ".join("-" * w for w in width))
    if len(rows) > _ROWS:
        out.append(f"  ... {len(rows) - _ROWS} more")
    return out


def _part(p: dict) -> list:
    lines = [f"({p['part']}) {p['intent']} - {p['shape']} - {p['status']}", f"    {p['summary']}"]
    res = p.get("result")
    if isinstance(res, dict):
        shape = p["shape"]
        if shape == "list":
            lines += _table(res.get("rows") or [], res.get("columns") or [])
            if p.get("next_cursor"):
                lines.append(f"  more rows: --cursor {p['next_cursor']}")
        elif shape == "count":
            lines += [f"  {b['key']}: {b['value']}" for b in res.get("by") or []]
        elif shape == "yes_no":
            lines += _table(res.get("because") or [], ["name", "type", "service", "file", "line"]) if res.get("because") else []
        elif shape == "describe":
            card = res.get("card") or {}
            for k in [k for k in card if not isinstance(card[k], (dict, list))][:14]:
                lines.append(f"  {k}: {_cell(card[k])}")
        elif shape == "explain":
            for i, path in enumerate((res.get("paths") or [])[:5], 1):
                hops = [h.get("name") or h.get("node") for h in path.get("hops") or []]
                rels = [s.get("rel") for s in path.get("steps") or []]
                chain = hops[0] if hops else ""
                for rel, hop in zip(rels, hops[1:]):
                    chain += f" -[{rel}]-> {hop}"
                lines.append(f"  {i}. {chain}")
        elif shape == "compare":
            for name, sets in (res.get("sets") or {}).items():
                only = ", ".join(f"only {k}: {len(v)}" for k, v in (sets.get("only") or {}).items())
                lines.append(f"  {name}: in all {len(sets.get('in_all') or [])}; {only}")
        elif shape == "plan":
            plan = res.get("plan") or {}
            for it in (plan.get("items") or [])[:10]:
                lines.append(f"  - [{it.get('level')}] {it.get('title') or it.get('check') or it.get('id')}")
        elif shape == "status":
            for k in ("state", "analysis_status", "head_commit", "analysed_head", "stale_head", "failure", "expected_ready_s", "updated_at"):
                if res.get(k) not in (None, ""):
                    lines.append(f"  {k}: {res[k]}")
    if p.get("retry_after_s"):
        lines.append(f"  ask again in {p['retry_after_s']} s")
    lines += [f"  ! {x}" for x in (p.get("limits") or [])[:5]]
    return lines


def text(answer: dict) -> str:
    out = [answer.get("summary") or "", ""]
    for p in answer.get("parts") or []:
        out += _part(p) + [""]
    ab = answer.get("ask_back")
    if ab:
        out.append(f"{ab['question']} Ask again with --choice and one of: " + ", ".join(o["value"] for o in ab["options"]))
    fresh = (answer.get("freshness") or {}).get("landscape") or {}
    if fresh.get("line"):
        out.append(fresh["line"])
    return "\n".join(out).rstrip() + "\n"
