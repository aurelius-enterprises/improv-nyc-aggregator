#!/usr/bin/env python3
"""Hard gate for automatic fix PRs (label `auto-fix`).

Importable module and CLI. CI runs `autofix_gate.py check <owner/repo> <pr>`; eng-merge imports it.
An auto-fix PR also needs an `eng-merge/approved` commit status (success, on its exact head, created by a login in
merge_approvers.txt): only eng-merge, with James's gh, posts it. Stdlib only. Exit codes of the CLI: 0 ok, 1 problems found, 3 gh failed.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys

MAX_BLOCK_FILES = 60
BOT_AUTHOR = "helper eng loop"
LABEL = "auto-fix"
APPROVAL_CONTEXT = "eng-merge/approved"

MIGRATION_RES = [
    re.compile(r"\bMIGRATIONS\b"),
    re.compile(r"migrate\.Migration\("),
    re.compile(r"\bmigrate\.upgrade(_all)?\("),
    re.compile(r"\b(CREATE|ALTER|DROP)\s+(?:\w+\s+){0,2}(TABLE|INDEX|VIEW|TRIGGER)\b", re.IGNORECASE),
    re.compile(r"\bPRAGMA\s+user_version\b", re.IGNORECASE),
]
CODE_SUFFIXES = (".py", ".sql", ".ts", ".js")

SAY_SO = [
    re.compile(r"say[- ]so", re.IGNORECASE),
    re.compile(
        r"\b(?:james|the owner)\b[^\n]{0,60}\b(?:approv\w*|authori[sz]\w*|okay\w*|ok'?d|agreed|signed off|said yes|go[- ]ahead)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:approv\w*|authori[sz]\w*)\s+by\s+(?:james|the owner)\b", re.IGNORECASE),
]


def load_logins(path):
    try:
        return [x.lower() for x in load_patterns(path)]
    except FileNotFoundError:
        return []


def load_approvers(path):
    """Logins (lower case) whose `eng-merge/approved` commit status counts; a missing file means nobody."""
    return load_logins(path)


def load_patterns(path):
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if line:
                out.append(line)
    return out


def _segment_regex(seg):
    out = []
    i = 0
    while i < len(seg):
        c = seg[i]
        if c == "*":
            out.append("[^/]*")
            while i + 1 < len(seg) and seg[i + 1] == "*":
                i += 1
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


def _compile(pattern):
    segs = pattern.strip("/").split("/")
    rx = ""
    need_slash = False
    for idx, seg in enumerate(segs):
        if seg == "**":
            if idx == len(segs) - 1:
                rx += "(?:/.*)?" if rx else ".*"
            else:
                rx += "/(?:.*/)?" if rx else "(?:.*/)?"
            need_slash = False
        else:
            rx += ("/" if need_slash else "") + _segment_regex(seg)
            need_slash = True
    return re.compile("^" + rx + "$")


_cache = {}


def glob_match(path, pattern):
    rx = _cache.get(pattern)
    if rx is None:
        rx = _cache[pattern] = _compile(pattern)
    return rx.match(path) is not None


def protected_hits(files, patterns):
    return [f for f in files if f and any(glob_match(f, p) for p in patterns)]


def migration_hits(file_patches):
    hits = []
    for path, patch in file_patches.items():
        if not path.endswith(CODE_SUFFIXES):
            continue
        if patch is None:
            hits.append(path)
            continue
        for line in patch.splitlines():
            if line[:1] in ("+", "-") and not line.startswith(("+++", "---")) and any(
                rx.search(line) for rx in MIGRATION_RES
            ):
                hits.append(path)
                break
    return hits


def _is_migr(name):
    return "MIGRAT" in (name or "").upper()


def _runner_ref(n):
    """A reference that marks code building or applying migrations: the migrate module, or a MIGRATION* name or
    attribute (not self./cls. attributes, which are ordinary object state such as a bot's _said_migrated)."""
    if isinstance(n, ast.Name):
        return n.id == "migrate" or "MIGRATION" in n.id.upper()
    if isinstance(n, ast.Attribute):
        if isinstance(n.value, ast.Name) and n.value.id in ("self", "cls"):
            return False
        return "MIGRATION" in n.attr.upper()
    return False


def _without_docstring(fn):
    body = fn.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(
            body[0].value.value, str):
        body = body[1:]
    return type(fn)(**{**{f: getattr(fn, f, None) for f in fn._fields}, "body": body})


def migrations_blocks(text):
    """What a migration is made of in one .py file, as comparable entries (formatting and comments do not count):
    - ast.dump of the value of every assignment whose target name contains MIGRAT (any case, any level), plus the
      body of any module-level function such a value names (fn(conn) entries);
    - ast.dump (docstring dropped) of every function or method named *MIGRAT*, or whose body references the
      `migrate` module or a MIGRATION* name or attribute (self./cls. attributes aside): the code that builds or
      applies the lists (store.scopes(), Store.init, ext.migrations(), FinStore._fin_migrate).
    Raises SyntaxError (or ValueError) on text that does not parse."""
    out = []
    tree = ast.parse(text)
    funcs = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _is_migr(node.name) or any(_runner_ref(n) for stmt in node.body for n in ast.walk(stmt)):
                out.append(("def", node.name, ast.dump(_without_docstring(node))))
            continue
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets, value = [node.target], node.value
        else:
            continue
        names = [n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name) and n.id not in ("self", "cls")]
        names += [t.attr for t in targets if isinstance(t, ast.Attribute)
                  and not (isinstance(t.value, ast.Name) and t.value.id in ("self", "cls"))]
        for name in names:
            if _is_migr(name):
                op = type(node.op).__name__ if isinstance(node, ast.AugAssign) else "="
                out.append((name, op, ast.dump(value) if value is not None else None))
                # a callable entry (fn(conn)) is part of the migration: its body counts too
                for ref in sorted({n.id for n in ast.walk(value) if isinstance(n, ast.Name)} if value else ()):
                    if ref in funcs:
                        out.append((name, ref, ast.dump(funcs[ref])))
    return out


def fetch_file(repo, path, sha, gh=None):
    """File text at a commit; None when absent (404). Raises RuntimeError on any other failure."""
    gh = gh or run_gh
    try:
        return gh(["api", "-H", "Accept: application/vnd.github.raw", f"repos/{repo}/contents/{path}?ref={sha}"])
    except RuntimeError as e:
        if "404" in str(e) or "Not Found" in str(e):
            return None
        raise


def migration_block_hits(facts, fetch=None):
    """Problems for .py files whose MIGRATIONS blocks differ between base and head."""
    fetch = fetch or fetch_file
    pairs = []
    for f in facts["files"]:
        if f["filename"].endswith(".py") or (f.get("previous_filename") or "").endswith(".py"):
            pairs.append((f.get("previous_filename") or f["filename"], f["filename"], f.get("status") or "modified"))
    if len(pairs) > MAX_BLOCK_FILES:
        return [f"could not compare MIGRATIONS lists: {len(pairs)} .py files changed"]
    out = []
    for old, new, status in pairs:
        try:
            a = b = None
            if old.endswith(".py") and status != "added":
                a = fetch(facts["repo"], old, facts["base"])
                if a is None:
                    raise RuntimeError(f"{old} missing at base but the PR says {status}")
            if new.endswith(".py") and status != "removed":
                b = fetch(facts["repo"], new, facts["head"])
                if b is None:
                    raise RuntimeError(f"{new} missing at head but the PR says {status}")
            if migrations_blocks(a or "") != migrations_blocks(b or ""):
                out.append(f"migration list changed: {new}")
        except (RuntimeError, SyntaxError, ValueError) as e:
            out.append(f"could not compare MIGRATIONS lists: {new} ({str(e)[:80]})")
    return out


def say_so_hits(body):
    out = []
    for rx in SAY_SO:
        for m in rx.finditer(body or ""):
            out.append(m.group(0))
    return out


def is_auto_fix(labels, commit_authors, pr_author=None, loop_logins=()):
    if any(str(l).lower() == LABEL for l in labels):
        return True
    if pr_author and str(pr_author).strip().lower() in {str(x).strip().lower() for x in loop_logins}:
        return True
    return any(str(a).strip().lower() == BOT_AUTHOR for a in commit_authors)


def run_gh(args):
    """Run gh; return stdout. Raises RuntimeError on failure."""
    p = subprocess.run(["gh", *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])} failed: {p.stderr.strip()[:300]}")
    return p.stdout


def _paginated_json(text):
    """`gh api --paginate` prints one JSON array per page, concatenated."""
    dec = json.JSONDecoder()
    text = text.strip()
    items, i = [], 0
    while i < len(text):
        obj, j = dec.raw_decode(text, i)
        items.extend(obj if isinstance(obj, list) else [obj])
        i = j
        while i < len(text) and text[i].isspace():
            i += 1
    return items


def merge_base(repo, base, head, gh=run_gh):
    """The commit the PR's file list is computed against, so a base branch that moved on is not read as a change.
    Falls back to the base tip (fails safe: extra differences only add problems)."""
    if not (base and head):
        return base
    sha = gh(["api", f"repos/{repo}/compare/{base}...{head}", "--jq", ".merge_base_commit.sha"]).strip()
    return sha or base


def pr_facts(repo, pr, gh=run_gh):
    files = _paginated_json(gh(["api", "--paginate", f"repos/{repo}/pulls/{pr}/files"]))
    view = json.loads(gh(["pr", "view", str(pr), "-R", repo, "--json", "labels,body,headRefOid,commits,author,baseRefOid"]))
    authors = []
    for c in view.get("commits") or []:
        for a in c.get("authors") or []:
            if a.get("name"):
                authors.append(a["name"])
    return {
        "repo": repo,
        "pr": pr,
        "labels": [l.get("name", "") for l in view.get("labels") or []],
        "body": view.get("body") or "",
        "head": view.get("headRefOid") or "",
        "base": merge_base(repo, view.get("baseRefOid") or "", view.get("headRefOid") or "", gh),
        "authors": authors,
        "author": (view.get("author") or {}).get("login") or "",
        "files": [
            {"filename": f.get("filename", ""), "previous_filename": f.get("previous_filename"), "patch": f.get("patch"),
             "status": f.get("status") or ""}
            for f in files
        ],
    }


def approval_problems(repo, sha, approvers, gh=None, pr=None):
    """Problems unless the newest `eng-merge/approved` status by an approver on this exact commit is `success`.
    Fails closed on any gh/API error or unreadable answer."""
    gh = gh or run_gh
    short = (sha or "")[:7]
    if not sha:
        return [f"no eng-merge approval: PR head unknown"]
    allowed = {str(a).strip().lower() for a in approvers}
    try:
        statuses = _paginated_json(gh(["api", "--paginate", f"repos/{repo}/commits/{sha}/statuses"]))
    except (RuntimeError, ValueError, OSError) as e:
        return [f"could not read eng-merge approval on {short}: {str(e)[:120]}"]
    for s in statuses:   # newest first
        if not isinstance(s, dict) or s.get("context") != APPROVAL_CONTEXT:
            continue
        if str((s.get("creator") or {}).get("login") or "").strip().lower() not in allowed:
            continue
        if s.get("state") == "success":
            want = f"eng-merge approved PR #{pr}"
            if pr is not None and str(s.get("description") or "") == want:
                return []
            return [f"no eng-merge approval on {short}: approval is not for PR #{pr} (description {str(s.get('description'))[:60]!r})"]
        return [f"no eng-merge approval on {short}: newest approver status is {s.get('state')!r}"]
    return [f"no eng-merge approval on {short}"]


def evaluate(facts, patterns, loop_logins=(), fetch=None, require_approval=True, approvers=(), gh=None):
    if not is_auto_fix(facts["labels"], facts["authors"], facts.get("author"), loop_logins):
        return []
    problems = []
    names = []
    for f in facts["files"]:
        names.append(f["filename"])
        if f.get("previous_filename"):
            names.append(f["previous_filename"])
    for p in protected_hits(names, patterns):
        problems.append(f"protected path touched: {p}")
    patches = {f["filename"]: f.get("patch") for f in facts["files"]}
    for p in migration_hits(patches):
        problems.append(f"migration change (content rule): {p}")
    problems.extend(migration_block_hits(facts, fetch))
    for s in say_so_hits(facts["body"]):
        problems.append(f"say-so quote in PR body: {s!r}")
    if require_approval:
        problems.extend(approval_problems(facts["repo"], facts.get("head") or "", approvers, gh, pr=facts.get("pr")))
    return problems


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    here = os.path.dirname(os.path.realpath(__file__))
    protected = os.path.join(here, "protected.txt")
    logins_path = os.path.join(here, "loop_logins.txt")
    if "--logins" in argv:
        i = argv.index("--logins")
        logins_path = argv[i + 1]
        del argv[i : i + 2]
    approvers_path = os.path.join(here, "merge_approvers.txt")
    if "--approvers" in argv:
        i = argv.index("--approvers")
        approvers_path = argv[i + 1]
        del argv[i : i + 2]
    if "--protected" in argv:
        i = argv.index("--protected")
        protected = argv[i + 1]
        del argv[i : i + 2]
    if len(argv) != 3 or argv[0] != "check":
        print("usage: autofix_gate.py check <owner/repo> <pr> [--protected FILE] [--logins FILE] [--approvers FILE]", file=sys.stderr)
        return 2
    try:
        facts = pr_facts(argv[1], argv[2])
    except (RuntimeError, ValueError, OSError) as e:
        print(f"gh failed: {e}", file=sys.stderr)
        return 3
    logins = load_logins(logins_path)
    if not is_auto_fix(facts["labels"], facts["authors"], facts.get("author"), logins):
        print("not an auto-fix PR")
        return 0
    problems = evaluate(facts, load_patterns(protected), logins, approvers=load_approvers(approvers_path))
    for p in problems:
        print(p)
    if problems:
        return 1
    print("auto-fix PR: no protected paths, eng-merge approved")
    return 0


if __name__ == "__main__":
    sys.exit(main())
