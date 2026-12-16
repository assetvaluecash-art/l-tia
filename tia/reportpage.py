"""The shareable report page for one analysis (UC1-16): what the PR comment and the check run link to.

Server-rendered HTML with no JavaScript and no external resources, so it opens anywhere, prints cleanly and cannot execute anything
a repository put into a finding. Every value is escaped. It shows exactly what the report holds (including the unknowns that limit
confidence) and links to the machine-readable report, the evidence and the comment text. It is built from the report the caller is
allowed to see, so audience redaction has already been applied.
"""
from __future__ import annotations

from html import escape as _e

SEVERITIES = ("critical", "high", "medium", "low", "unknown")
STATUS_LABEL = {
    "complete": "complete",
    "complete_with_gaps": "finished with gaps",
    "partial": "incomplete",
    "failed": "failed",
    "running": "still running",
}
STATUS_NOTE = {
    "running": "The analysis is still running; this page shows what exists so far.",
    "failed": "The analysis failed. Do not use this result to decide impact.",
    # a result with gaps must say so where it is read, not only in its status word (the unknowns are listed further down)
    "complete_with_gaps": "The analysis finished, but some gaps remain (see what could not be fully checked, below): you should not treat "
                          "every path as fully checked.",
    "partial": "Part of the code could not be analysed, so the impact shown is incomplete: you should not treat every path as fully "
               "checked, and look at what could not be checked before relying on it.",
}
CSS = """
:root{--bg:#fff;--fg:#1b1f24;--mut:#5b6572;--line:#d8dde3;--card:#f6f8fa;--warn:#fff4d6;--warnl:#e0b04a;
--critical:#7f1d1d;--high:#d32f2f;--medium:#b7791f;--low:#6b7280;--unknown:#94a3b8;--ok:#1a7f37}
@media (prefers-color-scheme:dark){:root{--bg:#0f1317;--fg:#e6e9ee;--mut:#9aa4b2;--line:#2b333d;--card:#171c22;--warn:#3a2f10;--warnl:#8a6a1f;
--critical:#f87171;--high:#fb7185;--medium:#f5b942;--low:#9aa4b2;--unknown:#64748b;--ok:#3fb950}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,Segoe UI,Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px 48px}h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 8px;
border-bottom:1px solid var(--line);padding-bottom:4px}.mut{color:var(--mut)}code{font:13px ui-monospace,Consolas,monospace;
background:var(--card);padding:1px 4px;border-radius:4px;word-break:break-all}
.badge{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:1px 10px;font-size:13px;margin-left:6px}
.banner{background:var(--warn);border:1px solid var(--warnl);border-radius:6px;padding:10px 14px;margin:14px 0}
table{border-collapse:collapse;width:100%;font-size:14px}th,td{border-bottom:1px solid var(--line);padding:8px 6px;text-align:left;
vertical-align:top}th{color:var(--mut);font-weight:600}.sev{font-weight:700;text-transform:uppercase;font-size:12px}
.s-critical{color:var(--critical)}.s-high{color:var(--high)}.s-medium{color:var(--medium)}.s-low{color:var(--low)}.s-unknown{color:var(--unknown)}
.cards{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}.card{background:var(--card);border:1px solid var(--line);border-radius:6px;
padding:6px 12px}.card b{font-size:18px}details{margin-top:6px}summary{cursor:pointer;color:var(--mut)}ul{margin:4px 0 4px 18px;padding:0}
footer{margin-top:36px;color:var(--mut);font-size:13px}.wrap{overflow-x:auto}a{color:inherit}
table.report{table-layout:fixed;min-width:860px}table.report td{overflow-wrap:anywhere}
dl.why{margin:0 0 6px}dl.why dt{font-size:11px;font-weight:600;color:var(--mut);text-transform:uppercase;letter-spacing:.03em;margin-top:6px}
dl.why dt:first-child{margin-top:0}dl.why dd{margin:1px 0 0}dl.why ul{margin:2px 0 2px 16px}
.chip{display:inline-block;white-space:nowrap;font-size:13px}.chip i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:4px}
.pathsvg{max-width:100%;height:auto;display:block}.legend{font-size:13px;margin:6px 0 0}
@media print{details{display:block}summary{display:none}}
@media (max-width:700px){table.report{min-width:0;table-layout:auto}.stack tr:first-child{display:none}.stack,.stack tbody,.stack tr,.stack td{display:block;width:100%}
.stack tr{border:1px solid var(--line);border-radius:6px;margin:8px 0;padding:4px 10px}.stack td{border:0;padding:4px 0}
.stack td::before{content:attr(data-label);display:block;color:var(--mut);font-size:12px}}
"""


def _sev(s: str) -> str:
    return f'<span class="sev s-{_e(s)}">{_e(s)}</span>'


def _loc(repo, file, line) -> str:
    if not file:
        return _e(str(repo or ""))
    return f"{_e(str(repo or ''))}:{_e(str(file))}" + (f":{_e(str(line))}" if line else "")


# one colour per component type: the same colours as the web UI (tia/web/index.html TYPE_COLOR)
TYPE_COLOR = {"service": "#1f4fd8", "endpoint": "#2a9df4", "schema": "#8e5bd9", "function": "#8b95a5", "callsite": "#12a594", "contract_ref": "#8a9a2e",
              "test": "#3ba55d", "entity": "#b8651b", "table": "#0b6e4f", "column": "#7bc4a4", "migration": "#6b7280", "type": "#c2410c", "topic": "#b83280",
              "listener": "#d53f8c", "event_schema": "#805ad5", "procedure": "#0e7490", "runtime_ref": "#00838f", "redacted": "#9e9e9e"}
TYPE_NAME = {"endpoint": "endpoint (API)", "callsite": "outbound call", "contract_ref": "declared contract", "entity": "data entity", "type": "class",
             "topic": "event topic", "listener": "event listener", "event_schema": "event schema", "procedure": "stored procedure",
             "runtime_ref": "seen at runtime", "redacted": "hidden"}
EDGE_COLOR = {"contract_confirmed": "#1565c0", "runtime_observed": "#00838f", "inferred": "#ef6c00", "stale": "#9e9e9e"}
SEV_FILL = {"critical": "#7f1d1d", "high": "#d32f2f", "medium": "#f5a524", "low": "#9aa3af", "unknown": "#cbd5e1"}


def _short(p: dict) -> str:
    """A path hop's short name: the function, the endpoint, 'call file:line'; a hop the reader may not see stays hidden."""
    node, t = str(p.get("node") or ""), p.get("type")
    if t == "redacted" or not node or node == "[redacted]":
        return "[hidden]"
    if t == "callsite":
        return f"call {p.get('file') or ''}:{p.get('line') or ''}"
    if t == "runtime_ref":
        return node.replace("runtime:", "", 1).split("->")[0] + " (seen at runtime)"
    if "::" in node:
        return node.split("::")[-1]
    return node.split(":", 1)[1] if ":" in node else node


def _chip(t: str, text: str | None = None) -> str:
    return (f'<span class="chip"><i style="background:{TYPE_COLOR.get(t, "#9aa3af")}"></i>'
            f'{_e(TYPE_NAME.get(t, t or "component") if text is None else text)}</span>')


def _split_reason(reason: str) -> tuple[str, str]:
    """('why this is affected', 'what changed'): the report writes them as one sentence, '... . Change: ...'."""
    how, sep, changed = str(reason or "").partition(". Change: ")
    return (how + "." if sep else how), changed.rstrip(".")


def _why(changed: str, how: str, path: list, where: str = "", limits=(), todo: str = "") -> str:
    """'Why' in labelled parts instead of one long sentence."""
    part = lambda k, v: f"<dt>{k}</dt><dd>{v}</dd>" if v else ""         # noqa: E731
    hops = " <span class=\"mut\">&rarr;</span> ".join(_chip(p.get("type"), _short(p)) for p in path or [])
    return ('<dl class="why">' + part("What changed", _e(changed)) + part("Why this is affected", _e(how)) + part("Path from the change", hops)
            + part("Evidence", f"<code>{where}</code>" if where else "") + part("What to do", _e(todo))
            + part("Limits", "<br>".join(_e(x) for x in limits)) + "</dl>")


def _path_svg(path: list, edges: list, severity: str | None = None) -> str:
    """The row's impact path as a drawing (no script: the page allows none). Top to bottom, from the change to what is affected:
    the changed component has a red ring, the affected one is filled by severity, links carry their relationship and evidence colour."""
    if len(path or []) < 2:
        return '<span class="mut">-</span>'
    step, w = 52, 250
    h = step * (len(path) - 1) + 40
    out = [f'<svg class="pathsvg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" '
           f'aria-label="Impact path: {_e(" to ".join(_short(p) for p in path))}">']
    for i in range(len(path) - 1):
        e = edges[i] if i < len(edges) else {}
        col = EDGE_COLOR.get(e.get("status"), "#2e7d32")
        y1, y2 = 20 + i * step + 11, 20 + (i + 1) * step - 13
        dash = ' stroke-dasharray="5 4"' if e.get("status") == "inferred" else ""
        out.append(f'<line x1="16" y1="{y1}" x2="16" y2="{y2 - 6}" stroke="{col}" stroke-width="2"{dash}/>'
                   f'<polygon points="11,{y2 - 7} 21,{y2 - 7} 16,{y2 + 1}" fill="{col}"/>')      # the arrow head (no marker: ids must stay unique on the page)
        out.append(f'<text x="30" y="{(y1 + y2) // 2 + 3}" font-size="9" fill="currentColor" opacity=".65">{_e(str(e.get("rel") or ""))}'
                   f'{" (inferred)" if e.get("status") == "inferred" else ""}</text>')
    for i, p in enumerate(path):
        y, last = 20 + i * step, i == len(path) - 1
        name = _short(p)
        fill = SEV_FILL.get(severity, TYPE_COLOR.get(p.get("type"), "#9aa3af")) if last and severity else TYPE_COLOR.get(p.get("type"), "#9aa3af")
        ring = ' stroke="#d32f2f" stroke-width="4"' if i == 0 else ' stroke="currentColor" stroke-opacity=".3" stroke-width="1"'
        out.append(f'<circle cx="16" cy="{y}" r="{10 if last else 8}" fill="{fill}"{ring}><title>{_e(TYPE_NAME.get(p.get("type"), str(p.get("type"))))}</title></circle>')
        out.append(f'<text x="34" y="{y + 4}" font-size="11" fill="currentColor"><title>{_e(name)}</title>{_e(name if len(name) <= 34 else name[:33] + "...")}</text>')
    return "".join(out) + "</svg>"


LEGEND = ('<p class="mut legend">Graph: red ring = what changed; arrows follow the impact; the affected component is filled by severity; '
          'a dashed orange link is inferred. Types: ' + " ".join(_chip(t) for t in ("function", "endpoint", "callsite", "test", "type", "entity", "table",
                                                                                 "topic", "runtime_ref")) + "</p>")


PAGE_FINDINGS = 1000          # findings drawn on one report page (a central change in a very large repository has thousands)


def _finding_row(f: dict) -> str:
    extra = []
    d = f.get("data")
    if d:
        acc = "".join(f"<li>{_e(a['op'])}: <code>{_e(a['function'])}</code> ({_loc(a.get('repo'), a.get('file'), a.get('line'))})</li>"
                      for a in d.get("accessors", []))
        extra.append(f"<details><summary>Data access ({_e(str(d.get('accessor_count', 0)))})</summary>"
                     f"<div>entity <code>{_e(d['entity'])}</code>, table <code>{_e(d['table'])}</code>, database <code>{_e(d['database'])}</code>"
                     f"<ul>{acc}</ul></div></details>")
    if f.get("tests"):
        extra.append("<details><summary>Tests</summary><ul>" + "".join(
            f"<li><code>{_e(t['name'])}</code> ({_e(t['file'])}, {_e(t['association'])})</li>" for t in f["tests"]) + "</ul></details>")
    if f.get("required_verification"):
        extra.append("<details><summary>Required verification</summary><ul>" + "".join(
            f"<li>{_e(v)}</li>" for v in f["required_verification"]) + "</ul></details>")
    rt = f.get("runtime")
    if rt:
        extra.append(f"<details><summary>Observed at runtime</summary><div>{_e(', '.join(rt['environments']) or 'environment not reported')}: "
                     f"{_e(str(rt['calls_observed']))} call(s) between {_e(str(rt['window'][0]))} and {_e(str(rt['window'][1]))}"
                     f"{'; caller versions ' + _e(', '.join(rt['caller_versions'])) if rt['caller_versions'] else ''}</div></details>")
    ev = _e(str(f["evidence_status"]).replace("_", " ")) + (f"<br><span class=\"mut\">{_e(f['resolution_strategy'])}</span>" if f.get("resolution_strategy") else "")
    how, changed = _split_reason(f.get("reason"))
    e0 = f.get("evidence") or {}
    why = _why(changed, how, f.get("path", []), _loc(e0.get("repo"), e0.get("file"), e0.get("line")) if e0.get("file") else "",
               f.get("limitations", []), f.get("remediation") or "")
    kind = f"<br>{_chip(f['node_type'])}" if f.get("node_type") else ""
    return (f"<tr id=\"{_e(f['id'])}\"><td data-label=\"Severity\">{_sev(f['severity'])}<br><span class=\"mut\">{_e(f['severity_rule'])}</span></td>"
            f"<td data-label=\"Component\">{_e(f['component'])}<br><span class=\"mut\">{_e(f['repository'])}</span>{kind}</td>"
            f"<td data-label=\"Evidence\">{ev}</td>"
            f"<td data-label=\"Why\">{why}{''.join(extra)}</td>"
            f"<td data-label=\"Graph\">{_path_svg(f.get('path', []), f.get('path_edges', []), f.get('severity'))}</td></tr>")


EFFECT_TEXT = {"breaking": "breaking", "behaviour_change": "behaviour change", "compatible_change": "compatible change",
               "no_functional_change": "no functional change", "unknown": "unknown (file-level)"}
EFFECT_CLASS = {"breaking": "s-high", "behaviour_change": "s-medium", "compatible_change": "s-low", "no_functional_change": "s-low", "unknown": "s-unknown"}


def _states(t: dict) -> str:
    """The distinct evidence states of a test (FR-023): exists, associated, run result, executed, validated."""
    st = t.get("states")
    if not st:
        return ""
    run = t.get("run") or {}
    where = f" in build {_e(str(run.get('build')))}" + ("" if run.get("of_analysed_revision") else " of another revision") if run else ""
    return f' <span class="badge">{_e(" / ".join(st))}</span><span class="mut">{where}</span>'


def _evidence_sections(report: dict) -> str:
    out = ""
    recs = report.get("test_recommendations") or {}
    if recs.get("tests"):
        rows = "".join(f"<tr><td data-label=\"Priority\">{_e(str(r['priority']))}</td><td data-label=\"Test\"><code>{_e(r['test'])}</code><br>"
                       f"<span class=\"mut\">{_e(r['repo'])}:{_e(r['file'])}</span></td><td data-label=\"Why\">{'<br>'.join(_e(w) for w in r['why'])}</td>"
                       f"<td data-label=\"Last result\">{_e(str(r.get('last_result') or ''))}</td></tr>" for r in recs["tests"])
        out += ("<h2>Recommended tests</h2><div class=\"wrap\"><table class=\"stack\"><tr><th>Priority</th><th>Test</th><th>Why</th><th>Last result</th></tr>"
                f"{rows}</table></div><p class=\"mut\">{_e(recs['note'])}</p>")
    gaps = report.get("test_gaps") or []
    if gaps:
        out += "<h3>Without test evidence</h3><ul>" + "".join(f"<li>{_e(g.get('entry_point') or g.get('component'))}: {_e(g['text'])}</li>" for g in gaps) + "</ul>"
    dep = report.get("deployments")
    if dep:
        rows = "".join(f"<tr><td data-label=\"Repository\">{_e(r)}</td><td data-label=\"Environment\">{_e(env)}</td>"
                       f"<td data-label=\"Deployed\"><code>{_e(d['revision'][:12])}</code></td>"
                       f"<td data-label=\"Compared\">{'analysed revision' if d['is_analysed_revision'] else '<b>not the analysed revision</b>'}"
                       f"{'; the proposed change' if d.get('is_proposed_revision') else ''}{_dep_notes(d)}</td></tr>"
                       for r, envs in sorted(dep["by_repo"].items()) for env, d in sorted(envs.items()))
        out += ("<h2>Deployments</h2><div class=\"wrap\"><table class=\"stack\"><tr><th>Repository</th><th>Environment</th><th>Deployed</th><th>Compared</th></tr>"
                f"{rows}</table></div>") if rows else ""
    bl = report.get("builds")                                                       # FR-007 build artifacts
    if bl:
        label = {"proposed_revision": "proposed", "base_revision": "base", "analysed_revision": "analysed"}
        rows = ""
        for r, kinds in sorted(bl["by_repo"].items()):
            for k, b in kinds.items():
                if b:
                    arts = " ".join(f"<code>{_e(a['name'])}{':' + _e(a['version']) if a.get('version') else ''}</code>" for a in b.get("artifacts") or []) or "none recorded"
                    status = "<b>failed</b>" if b["status"] == "failed" else _e(b["status"])
                    rows += (f"<tr><td data-label=\"Repository\">{_e(r)}</td><td data-label=\"Revision\">{_e(label.get(k, k))} <code>{_e(b['revision'][:12])}</code></td>"
                             f"<td data-label=\"Build\">{_e(b['build_id'])}</td><td data-label=\"Status\">{status}</td><td data-label=\"Artifacts\">{arts}</td></tr>")
                else:
                    rows += (f"<tr><td data-label=\"Repository\">{_e(r)}</td><td data-label=\"Revision\">{_e(label.get(k, k))}</td>"
                             f"<td data-label=\"Build\" colspan=\"3\"><span class=\"mut\">no build recorded for this revision</span></td></tr>")
        out += ("<h2>Builds</h2><div class=\"wrap\"><table class=\"stack\"><tr><th>Repository</th><th>Revision</th><th>Build</th><th>Status</th><th>Artifacts</th></tr>"
                f"{rows}</table></div>") if rows else ""
    fs = (report.get("failure_signatures") or {}).get("signatures") or []          # FR-007 failure signatures
    if fs:
        rows = "".join(f"<tr><td data-label=\"Failure\"><code>{_e(s['pattern'])}</code></td><td data-label=\"Assessment\">{_e(s['assessment'])}</td>"
                       f"<td data-label=\"Runs\">{_e(str(s['runs']))}</td><td data-label=\"Tests\">{'<br>'.join(_e(t) for t in s['tests'])}</td>"
                       f"<td data-label=\"Incidents\">{'<br>'.join(_e(i['id']) for i in s['incidents']) or 'none'}</td></tr>" for s in fs)
        out += ("<h2>Failure signatures</h2><div class=\"wrap\"><table class=\"stack\"><tr><th>Failure (normalised)</th><th>Assessment</th><th>Runs</th>"
                f"<th>Tests</th><th>Incidents</th></tr>{rows}</table></div><p class=\"mut\">{_e(report['failure_signatures']['note'])}</p>")
    return out


def _dep_notes(d: dict) -> str:
    out = ""
    if d.get("rollbacks"):
        r = d["rollbacks"][-1]
        out += f"<br><b>rolled back</b> to <code>{_e(r['to_revision'][:7])}</code> at {_e(r['at'])}"
    if d.get("build"):
        out += f"<br><span class=\"mut\">artifact built by {_e(d['build']['build_id'])} ({_e(d['build']['status'])})</span>"
    if d.get("artifact_revision_mismatch"):
        out += f"<br><b>the artifact was built from <code>{_e(d['build']['revision'][:7])}</code>, not this revision</b>"
    return out


def _test_scope(report: dict) -> str:
    ts = report.get("test_scope")
    if not ts:
        return '<p class="mut">No test scope was recorded for this analysis.</p>'
    rows = []
    for e in ts["entry_points"] + ts["code_without_entry_point"]:
        name = (f"{_e(e['label'])}<br><code>{_e(e['entry_point'])}</code>" if e.get("label") else f"<code>{_e(e['entry_point'])}</code>")
        if e["type"] != "endpoint":
            name += '<br><span class="mut">no analysed API endpoint</span>'
        tests = "".join(f"<li><code>{_e(t['name'])}</code> <span class=\"mut\">({_e(t['file'])}, {_e(t['association'])})</span>{_states(t)}</li>" for t in e["tests"])
        ev = "" if e["evidence_status"] in ("source_confirmed", "contract_confirmed", "corroborated") else f"<br><span class=\"mut\">{_e(str(e['evidence_status']).replace('_', ' '))}</span>"
        rows.append(f"<tr><td data-label=\"Entry point\">{name}</td><td data-label=\"Service\">{_e(e['service'])}<br><span class=\"mut\">{_e(e['repo'])}</span></td>"
                    f"<td data-label=\"Change effect\"><span class=\"sev {EFFECT_CLASS[e['change_effect']]}\">{_e(EFFECT_TEXT[e['change_effect']])}</span>{ev}</td>"
                    f"<td data-label=\"Why\">{_why('; '.join(e.get('changes') or []), _split_reason(e.get('why'))[0], e.get('path', []), _loc(e.get('repo'), e.get('file'), e.get('line')) if e.get('file') else '')}"
                    + (f"<dl class=\"why\"><dt>Tests found</dt><dd><ul>{tests}</ul></dd></dl>" if tests else '<dl class="why"><dt>Tests found</dt><dd class="mut">No test found for it.</dd></dl>')
                    + f"</td><td data-label=\"Graph\">{_path_svg(e.get('path', []), e.get('path_edges', []))}</td></tr>")
    out = (f'<div class="wrap"><table class="stack report"><tr><th style="width:19%">Entry point</th><th style="width:13%">Service</th><th style="width:11%">Change effect</th>'
           f'<th style="width:33%">Why, and the tests found</th><th style="width:24%">Graph</th></tr>{"".join(rows)}</table></div>{LEGEND}'
           if rows else '<p class="mut">No entry point is reached by this change.</p>')
    for gp in ts["rule_gaps"]:
        title = "Rule moved into the shared service" if gp.get("resolved_by_this_change") else "Possible rule gap"
        have = "".join(f"<li>applied by <code>{_e(a['entry_point'])}</code> ({_e(a['service'])}) in <code>{_e(a['function'])}</code> "
                       f"<span class=\"mut\">({_loc(a['repo'], a.get('function_file'), a.get('function_line'))})</span>: <code>{_e(a['expr'])}</code></li>"
                       for a in gp["applied_by"])
        lack = "".join(f"<li>not applied by <code>{_e(m['entry_point'])}</code> ({_e(m['service'])})</li>" for m in gp["missing_in"])
        out += f'<div class="banner"><b>{title}</b>: {_e(gp["reason"])}<ul>{have}{lack}</ul></div>'
    for c in ts["consistency_checks"]:
        out += f"<p><b>Consistency check</b>: {_e(c['check'])}</p>"
    for c in ts.get("config_checks", []):
        eps = ", ".join(f"<code>{_e(e['entry_point'])}</code>" for e in c["entry_points"])
        out += f'<div class="banner"><b>Configuration</b>: {_e(c["check"])}' + (f"<br>Entry points: {eps}" if eps else "") + "</div>"
    if (ts.get("redacted") or {}).get("items"):
        out += f'<p class="mut">{_e(ts["redacted"]["note"])}</p>'
    return _regression(ts.get("regression") or {}) + out


def _regression(reg: dict) -> str:
    """Which of the tester's written test cases to run again, before the entry-point detail."""
    s = reg.get("summary") or {}
    if not s.get("test_cases"):
        return ""
    def row(c, why):
        return (f"<tr><td data-label=\"Test case\"><code>{_e(c['id'])}</code> {_e(c['title'])}<br><span class=\"mut\">{_e(c.get('file') or '')}"
                f"{' &middot; ' + _e(c['priority']) if c.get('priority') else ''}</span></td><td data-label=\"Why\">{why}</td></tr>")
    sel = "".join(row(c, f"<span class=\"sev {EFFECT_CLASS[c['change_effect']]}\">{_e(EFFECT_TEXT[c['change_effect']])}</span> {_e(c['reason'])}")
                  for c in reg["selected"])
    out = f"<h3>{_e(s['headline'])}</h3>"
    if sel:
        out += f'<div class="wrap"><table class="stack report"><tr><th style="width:40%">Test case to run again</th><th>Why</th></tr>{sel}</table></div>'
    if reg["unmapped"]:
        out += ('<div class="banner"><b>Could not be mapped - review by hand</b><ul>'
                + "".join(f"<li><code>{_e(c['id'])}</code> {_e(c['title'])}: {_e(c['reason'])}</li>" for c in reg["unmapped"]) + "</ul></div>")
    if reg["not_selected"]:
        out += ("<details><summary>Not affected by this change (" + str(len(reg["not_selected"])) + ")</summary><ul>"
                + "".join(f"<li><code>{_e(c['id'])}</code> {_e(c['title'])}: {_e(c['reason'])}</li>" for c in reg["not_selected"]) + "</ul></details>")
    if reg.get("changed_by_this_change"):
        out += ("<p>Added or edited by this change (new tests for the change, not regression): "
                + ", ".join(f"<code>{_e(c['id'])}</code> {_e(c['title'])}" for c in reg["changed_by_this_change"]) + "</p>")
    if reg.get("withheld"):
        out += f'<p class="mut">{_e(reg["withheld"]["note"])}</p>'
    return out + f'<p class="mut">{_e(reg["basis"])}</p>'


def _business(report: dict) -> str:
    """Knowledge Fabric: the business side of the change (docs/KF-BRIDGE.md)."""
    bi = report.get("business_impact")
    if not bi:
        return ""
    out = f"<h2>Business impact (Knowledge Fabric)</h2><p><b>{_e(bi['summary']['headline'])}</b></p>"
    if bi.get("paths"):                                           # CONSUMER-VALUE-PLAN B.2: what the change means for the business, one row per path
        rows = []
        for p in bi["paths"]:
            cases = ", ".join(_e(c["id"]) + ("" if c["in_suite"] else ' <span class="mut">(not in your suite)</span>')
                              + (' <b>selected</b>' if c["selected"] else "") for c in p["test_cases"][:8]) or '<span class="mut">none linked</span>'
            weak = ' <span class="mut">(found by name, not yet confirmed)</span>' if p.get("evidence_status") == "inferred" else ""
            rows.append(f"<tr><td>{_e(p['title'])}{weak}</td><td>{_e(p['change_effect'].replace('_', ' '))}</td>"
                        f"<td>{_e(', '.join(p['user_stories'] + p['requirements'][:3])) or '-'}</td><td>{cases}</td>"
                        f"<td>{_e(', '.join(p['defects'] + p['incidents'])) or '-'}</td></tr>")
        out += ('<div class="wrap"><table class="stack"><thead><tr><th>Business path (code -> entry point -> service -> business item)</th>'
                "<th>Change effect</th><th>Stories and requirements</th><th>Business test cases</th><th>Open defects and incidents</th></tr></thead>"
                "<tbody>" + "".join(rows) + "</tbody></table></div>")
    if bi.get("products"):
        rows = []
        for row in bi["products"]:
            svcs = ", ".join(f"<code>{_e(x['service'])}</code>" + (f' <span class="mut">(via {_e(", ".join(x["via"]))}, inferred)</span>'
                                                                   if x.get("via") else "") for x in row["services"])
            fn = f' <span class="mut">&gt; {_e(", ".join(row["functions"]))}</span>' if row["functions"] else ""
            rows.append(f"<tr><td><b>{_e(row['product_line'])}</b>{fn} <span class='mut'>({_e(row['domain'])})</span></td><td>{svcs}</td>"
                        f"<td>{row['entry_points']}</td><td>{len(row['test_cases'])}</td></tr>")
        out += ("<table><thead><tr><th>Product affected</th><th>Services</th><th>Entry points to test</th><th>Business test cases</th></tr>"
                "</thead><tbody>" + "".join(rows) + "</tbody></table>")
    if bi["test_cases"]:
        rows = []
        for c in bi["test_cases"]:
            chain = " &rarr; ".join(_e(x) for x in [c["via"][0]["service"], f"{c['via'][0]['system']} ({c['domain']})"] + c["via"][0]["requirements"][:1])
            mark = ' <span class="mut">(also in your repository suite)</span>' if c["also_in_repository_suite"] else ""
            rows.append(f"<tr><td><code>{_e(c['id'])}</code>{mark}</td><td>{chain}</td><td>{_e(c['evidence_status'])}</td></tr>")
        out += ("<table><thead><tr><th>Business test case</th><th>Reached through</th><th>Evidence</th></tr></thead><tbody>"
                + "".join(rows) + "</tbody></table>")
    items = []
    for sy in bi["systems"]:
        extra = "".join('<br><span class="mut">' + label + ": " + ", ".join(_e(x["name"] or "") for x in sy[key][:8]) + "</span>"
                        for key, label in (("requirements", "Requirements"), ("processes", "Processes"), ("defects", "Defects"),
                                           ("incidents", "Incidents")) if sy[key])
        items.append(f"<li><code>{_e(sy['service'])}</code> realises <b>{_e(sy['system'])}</b> ({_e(sy['domain'])}, {_e(sy['link']['status'])}){extra}</li>")
    what_of = {"FormCapture": "form", "DataEntity": "data entity", "Rule": "business rule"}
    for it in bi.get("items") or []:
        extra = "".join('<br><span class="mut">' + label + ": " + ", ".join(_e(x["name"] or "") for x in it.get(key, [])[:8]) + "</span>"
                        for key, label in (("requirements", "Requirements"), ("processes", "Processes"), ("defects", "Defects")) if it.get(key))
        what = what_of.get(it["kf_label"], it["kf_label"])
        items.append(f"<li>{_e(it['kind'])} <code>{_e(it['tia_name'])}</code> ({_e(it['service'])}) {_e(it['rel'].lower())} {what} "
                     f"<b>{_e(it['kf_name'])}</b> ({_e(it['domain'])}, {_e(it['link']['status'])}){extra}</li>")
    for st in bi.get("user_stories") or []:
        reqs = ", ".join(_e(r["name"] or "") for r in st.get("requirements", [])[:8])
        title = _e(st["story"]) if st["story"] != st["key"] else ""
        named = ", ".join((["commit " + ", ".join(_e(c[:7]) for c in st["commits"][:3])] if st["commits"] else [])
                          + [_e(str(x).replace("_", " ")) for x in st.get("named_in") or []])
        items.append(f"<li>implements user story <b>{_e(st['key'])}</b> {title} <span class='mut'>({named})</span>"
                     + (f"<br><span class='mut'>Requirements: {reqs}</span>" if reqs else "") + "</li>")
    if items:
        out += "<ul>" + "".join(items) + "</ul>"
    out += "".join(f'<p class="mut">{_e(x)}</p>' for x in bi["limits"])
    if (bi.get("withheld") or {}).get("note"):
        out += f'<p class="mut">{_e(bi["withheld"]["note"])}</p>'
    return out


def _components(report: dict) -> str:
    rows = []
    for c in report.get("change", {}).get("changed_components", []):
        if c["type"] in ("function", "module_value", "class_field", "class", "file") and c.get("effect") in EFFECT_TEXT                 and c.get("change") != "file_level":
            rows.append(f"<li><b>{_e(EFFECT_TEXT[c['effect']])}</b> {_e(c.get('detail') or c['name'])}</li>")
            continue
        if c["type"] == "function" or c.get("change") == "file_level":
            continue
        mapped = c.get("mapped_by")
        tail = f" &mdash; mapped by {len(mapped)} entity(ies)" if mapped is not None and c["type"].startswith("db_") else ""
        flag = "BREAKING" if c.get("breaking") else "non-breaking"
        rows.append(f"<li><b>{_e(flag)}</b> {_e(c.get('detail') or c['name'])} <span class=\"mut\">({_e(str(c.get('file') or ''))}"
                    f"{':' + _e(str(c['line'])) if c.get('line') else ''}){tail}</span></li>")
    return f"<ul>{''.join(rows)}</ul>" if rows else '<p class="mut">No contract, schema or code change was detected.</p>'


def _unknowns(report: dict) -> str:
    unk = report.get("unknowns", [])
    if not unk:
        return '<p class="mut">None recorded.</p>'
    rows = []
    for u in sorted(unk, key=lambda u: (not u.get("affects_confidence"), u["area"])):
        tag = "limits this report" if u.get("affects_confidence") else "for information"
        n = f" ({_e(str(u['count']))})" if u.get("count") else ""
        red = f" <span class=\"mut\">[{_e(str(u['redacted_items']))} item(s) not shown]</span>" if u.get("redacted_items") else ""
        rows.append(f"<li><b>{_e(u['area'])}</b>{n} <span class=\"mut\">[{tag}]</span><br>{_e(u['reason'])}{red}</li>")
    return f"<ul>{''.join(rows)}</ul>"


def _spec_drift(report: dict) -> str:
    """Plan B8: where the OpenAPI document and the code disagree (new with this change; older drift counted)."""
    sd = report.get("spec_drift") or {}
    new, unverified, resolved, existing = sd.get("new") or [], sd.get("new_unverified") or [], sd.get("resolved") or [], sd.get("existing", 0)
    if not (new or unverified or resolved or existing):
        return ""
    items = "".join(f"<li>{_e(d['detail'])} <span class=\"mut\">({_e(d['file'])}:{d['line']})</span></li>" for d in new)
    note = (f"<p class=\"mut\">Not verified: {len(unverified)} documented error status(es) TIA does not see the code return.</p>"
            if unverified else "")
    return (f"<h3>Specification drift</h3><p>{len(new)} new" + (f", {len(resolved)} fixed" if resolved else "")
            + (f"; {existing} already existed before this change" if existing else "") + ".</p>"
            + (f"<ul>{items}</ul>" if items else "") + note)


def _coverage(report: dict) -> str:
    cov = report.get("coverage")
    if not cov:
        return '<p class="mut">No coverage was recorded for this analysis.</p>'
    rows = "".join(f"<tr><td data-label=\"Repository\">{_e(r['repo'])}</td><td data-label=\"Service\">{_e(r['service'])}</td>"
                   f"<td data-label=\"Revision\"><code>{_e(str(r['commit'])[:12])}</code></td>"
                   f"<td data-label=\"Scan\">{_e(str(r.get('freshness', {}).get('scan_status', 'unknown')))}</td>"
                   f"<td data-label=\"Files failed\">{_e(str(r.get('files_failed', 0)))}</td></tr>"
                   for r in cov.get("repositories_analysed", []))
    bits = []
    if cov.get("outbound_call_sites"):
        bits.append(f"{cov['outbound_call_sites_resolved']}/{cov['outbound_call_sites']} calls to other services identified "
                    f"({round(100 * (cov.get('resolution_rate') or 0))}%)")
    if cov.get("unmapped_client_calls"):
        top = ", ".join(f"{p} {n}" for p, n in list((cov.get("unmapped_client_packages") or {}).items())[:5])
        bits.append(f"{cov['unmapped_client_calls']} calls through client packages no service map names, not counted ({_e(top)})")
    for a, b in (cov.get("service_versions") or [])[:5]:
        bits.append(f"{_e(a)} and {_e(b)} look like versions of one service: calls between them are not linked by path")
    other = cov.get("not_outbound_calls") or {}
    if any(other.values()):
        bits.append("not calls to another service, not counted: " + ", ".join(
            f"{other[k]} {v}" for k, v in (("own_service", "to the caller's own service"), ("own_package", "into the repository's own packages"),
                                            ("test_code", "from test code")) if other.get(k)))
    if cov.get("data"):
        d = cov["data"]
        bits.append(f"{d['entities']} data entities, {d['data_access_relationships']} data-access relationships, {d['migrations']} migrations")
    if cov.get("traversal", {}).get("truncated"):
        bits.append("the search stopped early because a limit was reached")
    inacc = "".join(f"<li>{_e(x['repo'])}: {_e(x['error'])}</li>" for x in cov.get("repositories_inaccessible", []))
    return ((f"<p>{_e('; '.join(bits))}.</p>" if bits else "") +
            f"<div class=\"wrap\"><table class=\"stack\"><tr><th>Repository</th><th>Service</th><th>Revision</th><th>Scan</th><th>Files failed</th></tr>{rows}</table></div>" +
            (f"<p><b>Not readable:</b></p><ul>{inacc}</ul>" if inacc else ""))


def render_page(report: dict, analysis_url: str = "") -> str:
    """analysis_url: the path of this page's API ('/api/v1/impact-analyses/<id>'), used for the machine-readable links."""
    ch, st = report.get("change", {}), report["status"]
    s = report.get("summary")
    cards = ""
    if s:
        sev = s["by_severity"]
        cards = ('<div class="cards">' + f'<div class="card"><b>{_e(str(s["findings"]))}</b> findings</div>'
                 f'<div class="card"><b>{_e(str(s["material_findings"]))}</b> need attention</div>' +
                 "".join(f'<div class="card"><b class="s-{k}">{_e(str(sev[k]))}</b> {k}</div>' for k in SEVERITIES if sev.get(k)) + "</div>")
        held = report.get("redacted", {}).get("findings", 0)
        if held:
            cards += f'<p class="banner">{_e(str(held))} finding(s) in repositories you cannot access are omitted from this page.</p>'
        if not s["findings"] and not held and s.get("message"):
            cards += f"<p>{_e(s['message'])}</p>"
    fs = report.get("findings", [])
    rows = "".join(_finding_row(f) for f in fs[:PAGE_FINDINGS])
    if len(fs) > PAGE_FINDINGS:                          # a page stays readable: every finding is in the report's JSON
        rows += (f'<tr><td colspan="5" class="mut">The first {PAGE_FINDINGS:,} of {len(fs):,} findings are shown (most severe first); all of '
                 f'them are in the report&#39;s JSON (GET /api/v1/impact-analyses/{_e(str(report.get("analysis_id") or ""))}).</td></tr>')
    table = (f'<div class="wrap"><table class="stack report"><tr><th style="width:13%">Severity</th><th style="width:14%">Component</th><th style="width:11%">Evidence</th>'
             f'<th style="width:38%">Why</th><th style="width:24%">Graph</th></tr>{rows}</table></div>{LEGEND}'
             if rows else '<p class="mut">No findings.</p>')
    note = f'<div class="banner">{_e(STATUS_NOTE[st])}</div>' if st in STATUS_NOTE else ""
    if st == "failed" and report.get("failure_reason"):
        note += f'<p><b>Reason:</b> {_e(str(report["failure_reason"]))}</p>'
    pr = f" &middot; pull request #{_e(str(ch['pull_request']))}" if ch.get("pull_request") is not None else ""
    base, head = str(ch.get("base_revision", ""))[:7], str(ch.get("proposed_revision", ""))[:7]
    snap = report.get("evidence_snapshot_id")
    links = ""
    if analysis_url:
        u = _e(analysis_url)
        links = (f'<p><a href="{u}">Report (JSON)</a> &middot; <a href="{u}/comment">Pull request comment (markdown)</a>'
                 + (f' &middot; <a href="{u}/evidence">Evidence</a>' if snap else "") + "</p>")
    ver = report.get("extractor_versions") or {}
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>TIA analysis {_e(report['analysis_id'])}</title><style>{CSS}</style></head>
<body><main>
<h1>Technical impact analysis <span class="badge">{_e(STATUS_LABEL.get(st, st))}</span></h1>
<p class="mut"><code>{_e(str(ch.get('repository', '')))}</code> {_e(base)} &rarr; {_e(head)}{pr} &middot; change type <b>{_e(str(ch.get('change_type', 'unknown')))}</b>
&middot; analysis <code>{_e(report['analysis_id'])}</code></p>
{note}{cards}{links}
<h2>What to test</h2>{_test_scope(report) if st != "failed" else '<p class="mut">The analysis failed.</p>'}
{_business(report) if st != "failed" else ""}
{_evidence_sections(report) if st != "failed" else ""}
<h2>Findings</h2>{table}
<h2>Changes analysed</h2>{_components(report)}
<h2>What we could not fully check</h2>{_unknowns(report)}
<h2>Coverage</h2>{_coverage(report)}{_spec_drift(report)}
<h2>Evidence</h2>
<p>Evidence snapshot <code>{_e(str(snap or 'none'))}</code>. The analysis can be re-run on this snapshot and must give an identical result
(<code>POST {_e(analysis_url or '/api/v1/impact-analyses/&lt;id&gt;')}/reproduce</code>).</p>
<footer>Advisory only &mdash; this report does not block a merge. Generated {_e(str(report.get('generated_at', '')))} &middot;
configuration <code>{_e(str(report.get('configuration_version', '')))}</code> &middot; extractors
<code>{_e(', '.join(f'{k} {v}' for k, v in sorted(ver.items())))}</code></footer>
</main></body></html>
"""


def not_found_page() -> str:
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="robots" content="noindex"><title>Not found</title>'
            f'<style>{CSS}</style></head><body><main><h1>Analysis not found</h1><p class="mut">There is no analysis with this id that you '
            f"can see.</p></main></body></html>")
