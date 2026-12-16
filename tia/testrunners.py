"""How to run one existing test, for a test agent (docs/plans/AGENT-TEST-PLAN.md, work package 3).

The test runners of a repository are known from the files that configure them, by name only (no file is read, so a Code Scanner card
carries the same facts): pytest.ini / pyproject.toml / conftest.py for pytest, pom.xml for Maven, build.gradle(.kts) for Gradle, go.mod
for Go, playwright.config.* / cypress.config.* / vitest.config.* / jest.config.* for the JavaScript runners, *.csproj for dotnet, and
package.json as the generic npm entry point. ``detect`` keeps, per folder, the runners whose marker file is in it (assembly fills
RepoExtract.test_runners); ``command_for`` picks the nearest folder above a test file with a runner for the test's language and writes
the command that runs that test alone, from that folder.

A command is TIA's best reading of the repository layout, not something TIA ran: ``basis`` says which marker file it came from, or
"convention" when no marker was found. The test id follows the "file=<path>#class=<class>#testcase=<name>" form that test-selection
tools use, so results can be matched to the item whatever the runner reports.
"""
from __future__ import annotations

import re
import shlex
from typing import Optional

MARKERS = (
    ("playwright", re.compile(r"(?:^|/)playwright\.config\.(?:ts|js|mjs|cjs|mts)$")),
    ("cypress", re.compile(r"(?:^|/)(?:cypress\.config\.(?:ts|js|mjs|cjs)|cypress\.json)$")),
    ("vitest", re.compile(r"(?:^|/)vitest\.config\.(?:ts|js|mjs|cjs|mts)$")),
    ("jest", re.compile(r"(?:^|/)jest\.config\.(?:ts|js|mjs|cjs|json)$")),
    ("maven", re.compile(r"(?:^|/)pom\.xml$")),
    ("gradle", re.compile(r"(?:^|/)build\.gradle(?:\.kts)?$")),
    ("go", re.compile(r"(?:^|/)go\.mod$")),
    ("pytest", re.compile(r"(?:^|/)(?:pytest\.ini|conftest\.py|pyproject\.toml|setup\.cfg|tox\.ini|setup\.py)$")),
    ("dotnet", re.compile(r"\.(?:csproj|fsproj)$")),
    ("npm", re.compile(r"(?:^|/)package\.json$")),
)
LANGUAGE_RUNNERS = {
    "python": ("pytest",),
    "java": ("maven", "gradle"), "kotlin": ("gradle", "maven"),
    "go": ("go",),
    "javascript": ("playwright", "cypress", "vitest", "jest", "npm"),
    "csharp": ("dotnet",),
}
EXT_LANGUAGE = {".py": "python", ".java": "java", ".kt": "kotlin", ".kts": "kotlin", ".go": "go", ".cs": "csharp",
                ".ts": "javascript", ".tsx": "javascript", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript"}
_IGNORED = re.compile(r"(?:^|/)(?:node_modules|vendor|\.git|dist|build|target|\.venv|venv)/")


def detect(paths) -> dict:
    """folder ("" for the repository root) -> sorted runner names whose marker file is in it."""
    out: dict = {}
    for p in paths or ():
        if _IGNORED.search(p):
            continue
        for name, rx in MARKERS:
            if rx.search(p):
                out.setdefault(p.rsplit("/", 1)[0] if "/" in p else "", set()).add(name)
    return {k: sorted(v) for k, v in sorted(out.items())}


def language_of(path: str) -> Optional[str]:
    m = re.search(r"\.[A-Za-z]+$", path or "")
    return EXT_LANGUAGE.get(m.group(0).lower()) if m else None


def _ancestors(path: str):
    parts = path.split("/")[:-1]
    for i in range(len(parts), -1, -1):
        yield "/".join(parts[:i])


def _rel(path: str, folder: str) -> str:
    return path[len(folder) + 1:] if folder and path.startswith(folder + "/") else path


def _js_runner(path: str, found: list) -> Optional[str]:
    """Which of the JavaScript runners configured in the folder runs this file: a Playwright spec, a Cypress spec, or a unit test."""
    low = path.lower()
    if "playwright" in found and (re.search(r"(?:^|/)(?:e2e|tests?-e2e|playwright)/", low) or ("cypress" not in found and ".spec." in low
                                                                                                and not any(r in found for r in ("vitest", "jest")))):
        return "playwright"
    if "cypress" in found and (re.search(r"(?:^|/)cypress/", low) or ".cy." in low):
        return "cypress"
    for r in ("vitest", "jest", "playwright", "cypress", "npm"):
        if r in found:
            return r
    return None


def command_for(test_file: str, name: str, qual: Optional[str], runners: dict) -> Optional[dict]:
    """The command that runs one test alone: {runner, command, cwd, test_id, basis}. qual: the qualified name TIA recorded (Class.test,
    title@line); None when unknown. None when the test's language has no runner TIA can name."""
    lang = language_of(test_file)
    if lang is None:
        return None
    wanted = LANGUAGE_RUNNERS[lang]
    folder, runner = None, None
    for anc in _ancestors(test_file):
        found = runners.get(anc) or []
        if lang == "javascript":
            r = _js_runner(test_file, found)
        else:
            r = next((x for x in wanted if x in found), None)
        if r:
            folder, runner = anc, r
            break
    basis = "marker"
    if runner is None:                                     # no marker file above the test: the language's usual runner, from the root
        runner = {"python": "pytest", "go": "go", "csharp": "dotnet"}.get(lang)
        if runner is None:
            return None
        folder, basis = "", "convention"
    rel = _rel(test_file, folder)
    cls = None
    if qual and "." in qual.split("@", 1)[0] and lang in ("python", "java", "kotlin", "csharp"):
        cls = qual.split("@", 1)[0].rsplit(".", 1)[0]
    q = shlex.quote
    if runner == "pytest":
        node = rel + "::" + (cls.replace(".", "::") + "::" if cls else "") + name
        cmd = f"python -m pytest {q(node)} -q"
    elif runner == "maven":
        cls_name = cls.split(".")[-1] if cls else re.sub(r"\.\w+$", "", rel.rsplit("/", 1)[-1])
        cmd = f"mvn -q test -Dtest={q(cls_name + '#' + name)} -Dsurefire.failIfNoSpecifiedTests=false"
    elif runner == "gradle":
        fq = _java_class(rel, cls)
        cmd = f"./gradlew test --tests {q(fq + '.' + name)}"
    elif runner == "go":
        pkg = "./" + rel.rsplit("/", 1)[0] if "/" in rel else "."
        cmd = f"go test {pkg} -run {q('^' + re.escape(name) + '$')} -count=1"
    elif runner == "playwright":
        cmd = f"npx playwright test {q(rel)} -g {q(name)}"
    elif runner == "cypress":
        cmd = f"npx cypress run --spec {q(rel)}"
    elif runner == "vitest":
        cmd = f"npx vitest run {q(rel)} -t {q(name)}"
    elif runner == "jest":
        cmd = f"npx jest {q(rel)} -t {q(name)}"
    elif runner == "dotnet":
        cmd = f"dotnet test --filter {q('FullyQualifiedName~' + ((cls + '.') if cls else '') + name)}"
    else:                                                  # npm: the project's own test script, narrowed to the file when it passes arguments on
        cmd = f"npm test -- {q(rel)}"
    test_id = f"file={test_file}" + (f"#class={cls}" if cls else "") + f"#testcase={name}"
    return {"runner": runner, "command": cmd, "cwd": folder or ".", "test_id": test_id,
            "basis": f"{runner} configured in {folder or 'the repository root'}" if basis == "marker" else
                     f"no runner configuration found: {runner} is the usual runner for {lang}"}


def _java_class(rel: str, cls: Optional[str]) -> str:
    """The fully qualified test class: the package from the path below src/test/java|kotlin, then the class."""
    m = re.search(r"src/test/(?:java|kotlin)/(.+)/[^/]+$", rel)
    pkg = m.group(1).replace("/", ".") if m else ""
    name = cls.split(".")[-1] if cls else re.sub(r"\.\w+$", "", rel.rsplit("/", 1)[-1])
    return f"{pkg}.{name}" if pkg else name


def suggest_test_file(target_file: str, lang: Optional[str], existing: list) -> Optional[str]:
    """Where a new test for code in target_file goes: an existing test file of the same module when there is one (existing: the repository's
    test files), else the language's naming convention next to the code's usual test folder."""
    if not target_file:
        return None
    stem = re.sub(r"\.\w+$", "", target_file.rsplit("/", 1)[-1])

    def norm(name: str) -> str:                            # test_orders.py, OrdersTest.java, orders.spec.ts, orders_test.go -> orders
        base = re.sub(r"(\.(?:test|spec|cy))?\.\w+$", "", name.rsplit("/", 1)[-1]).lower()
        return re.sub(r"^tests?_|_tests?$|tests?$|[-_]", "", base)

    key = norm(target_file)
    same = [f for f in existing if language_of(f) == lang and key and norm(f) == key]
    if same:
        return sorted(same, key=lambda f: (len(f), f))[0]
    folder = target_file.rsplit("/", 1)[0] if "/" in target_file else ""
    if lang == "python":
        return "tests/test_" + stem + ".py"
    if lang == "go":
        return target_file[:-3] + "_test.go"
    if lang in ("java", "kotlin"):
        ext = ".java" if lang == "java" else ".kt"
        return re.sub(r"src/main/", "src/test/", folder) + "/" + stem + "Test" + ext if "src/main/" in folder else (folder + "/" if folder else "") + stem + "Test" + ext
    if lang == "javascript":
        ext = target_file.rsplit(".", 1)[-1]
        return (folder + "/" if folder else "") + stem + ".test." + ext
    if lang == "csharp":
        return stem + "Tests.cs"
    return None
