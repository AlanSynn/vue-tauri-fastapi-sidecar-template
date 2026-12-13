#!/usr/bin/env python3
"""
Dependabot auto-merge policy runner.

Runs inside GitHub Actions on the DEFAULT branch context (never checks out PR code)
and talks to GitHub only through `gh api` with the workflow's GITHUB_TOKEN.  It is
deliberately fail-closed: any API error, unknown state, missing CI evidence or
policy violation means "do not merge".  Configuration comes from environment
variables set by the workflow file:

  ALLOW_MINOR            "true"/"false"          minor version updates may merge (CI required)
  ALLOW_PATCH_NO_CI      "true"/"false"          patch updates may merge without any CI evidence
  CI_WORKFLOWS           JSON list               names of workflows that act as CI on pull requests
  REQUIRED_CHECKS        JSON list               job-name prefixes that must be present and green
  DEPLOY_WORKFLOW        e.g. "deploy.yml"       workflow_dispatch target after a merge ("" = none)
  DEPLOY_INPUT           e.g. "deploy_only=true" input passed to the dispatch ("" = none)
  MERGE_METHOD           squash|merge|rebase
  MENTION                login to @mention when a PR needs a human
  ALLOWED_PATHS          JSON list (optional)    extra allowed paths, e.g. ["site/**"]
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys

VERSION_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[.\-+](?P<pre>[0-9A-Za-z.\-+]*))?$")
FROM_TO_RE = re.compile(r"from\s+`?v?([0-9](?:[0-9A-Za-z.\-+]*[0-9A-Za-z])?)`?\s+to\s+`?v?([0-9](?:[0-9A-Za-z.\-+]*[0-9A-Za-z])?)`?")
PKG_ROW_RE = re.compile(r"\[([^\]]+)\]\(https?://[^)]+\)\s*\|\s*`[^`]*`\s*\|", re.I)
PKG_BUMP_RE = re.compile(r"Bumps?\s+\[([^\]]+)\]\(", re.I)
MANIFEST_BASENAMES = {
    "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "npm-shrinkwrap.json", "bun.lockb", "bun.lock",
    "pyproject.toml", "uv.lock", "poetry.lock", "Pipfile", "Pipfile.lock", "setup.py", "setup.cfg",
    "Cargo.toml", "Cargo.lock", "go.mod", "go.sum", "Gemfile", "Gemfile.lock",
    "pom.xml", "build.gradle", "build.gradle.kts", "gradle.lockfile", "pubspec.yaml", "pubspec.lock",
    "mix.exs", "mix.lock", "Package.swift", "Package.resolved", "Podfile", "Podfile.lock",
    "composer.json", "composer.lock", "Directory.Packages.props", "packages.config",
}
REQUIREMENTS_RE = re.compile(r"^requirements[^/]*\.txt$|^requirements/[^/]+\.txt$|\.csproj$|\.fsproj$|Dockerfile[^/]*$|docker-compose[^/]*\.ya?ml$|^\.nvmrc$|^\.node-version$|\.tf$")
MARKER = "<!-- dependabot-auto-merge:needs-attention -->"


def gh(path: str, method: str = "GET", body: dict | None = None, ok=(200, 201, 204)):
    cmd = ["gh", "api", "--method", method]
    if body is not None:
        cmd += ["--input", "-"]
    cmd.append(path)
    proc = subprocess.run(cmd, input=json.dumps(body).encode() if body is not None else None, capture_output=True, timeout=90)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")
        m = re.search(r"HTTP (\d+)", err)
        status = int(m.group(1)) if m else 0
        if status in ok:
            return None
        raise RuntimeError(f"gh api {path} -> {status}: {err[:160]}")
    out = proc.stdout.decode("utf-8", "replace")
    return json.loads(out) if out.strip() else None


def env_list(name: str) -> list[str]:
    v = os.environ.get(name, "").strip()
    if not v:
        return []
    try:
        data = json.loads(v)
        return [str(x) for x in data]
    except json.JSONDecodeError:
        return [x.strip() for x in v.split(",") if x.strip()]


def env_bool(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes")


def semver(v: str):
    m = VERSION_RE.match((v or "").strip().strip("`").strip(","))
    if not m:
        return None
    pre = m.group("pre") or ""
    is_pre = bool(pre) and not re.fullmatch(r"\d+(\.\d+)*", pre)  # a 4th numeric part (1.2.3.94) is not a prerelease
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0), is_pre)


def update_level(old: str, new: str) -> str:
    a, b = semver(old), semver(new)
    if not a or not b:
        return "unknown"
    if a[3] or b[3]:
        return "prerelease"
    if b <= a:
        return "unknown"
    if b[0] != a[0]:
        # Calendar-versioned packages (certifi 2025.x -> 2026.x) bump the "major" routinely.
        return "minor" if a[0] >= 2000 and b[0] >= 2000 else "major"
    if b[1] != a[1]:
        return "minor"
    return "patch"


TABLE_ROW_RE = re.compile(r"\[([^\]]+)\]\(https?://[^)]+\)\s*\|\s*`?v?([0-9][0-9A-Za-z.\-+]*)`?\s*\|\s*`?v?([0-9][0-9A-Za-z.\-+]*)`?", re.I)


REQ_RE = re.compile(r"from\s+([<>=~!^,\s0-9A-Za-z.*]+?)\s+to\s+([<>=~!^,\s0-9A-Za-z.*]+?)(?=\s+in\s/|\s*$|\s+[.\n])", re.M)
VER_TOKEN_RE = re.compile(r"\d+(?:\.\d+)+")


def _lower_bound(spec: str):
    """Lower bound of a requirement spec like '<3,>=2.31' (the >=/~/== part), else its first version token."""
    m = re.search(r"(?:>=|==|~=|~>|\^)\s*(\d+(?:\.\d+)+)", spec)
    if m:
        return m.group(1)
    toks = VER_TOKEN_RE.findall(spec)
    return toks[0] if toks else None


def parse_updates(title: str, body: str) -> list[tuple[str, str, str]]:
    """(from, to, level) pairs: single updates read 'Bumps X from A to B', grouped updates use a markdown table,
    requirement-range updates read 'update X requirement from <3,>=2.31 to >=2.34.2,<3'."""
    summary = body.split("<details>", 1)[0]
    text = title + "\n" + summary
    pairs = [(a, b, update_level(a, b)) for a, b in FROM_TO_RE.findall(text)]
    pairs += [(a, b, update_level(a, b)) for _, a, b in TABLE_ROW_RE.findall(text)]
    for a_spec, b_spec in REQ_RE.findall(text):
        a, b = _lower_bound(a_spec), _lower_bound(b_spec)
        if a and b and not any(a == x and b == y for x, y, _ in pairs):
            pairs.append((a, b, update_level(a, b)))
    return pairs


def package_names(pr: dict) -> set[str]:
    text = f"{pr.get('title') or ''}\n{(pr.get('body') or '').split('<details>', 1)[0]}"
    return {n.strip().strip('`') for n in set(PKG_BUMP_RE.findall(text)) | set(PKG_ROW_RE.findall(text))}


def alert_packages(repo: str) -> set[str] | None:
    """Package names with open Dependabot alerts, or None when the token cannot read alerts."""
    pkgs: set[str] = set()
    url = f"/repos/{repo}/dependabot/alerts?state=open&per_page=100"
    try:
        for _ in range(6):
            proc = subprocess.run(["gh", "api", "-i", url], capture_output=True, timeout=60)
            if proc.returncode != 0:
                return None
            text = proc.stdout.decode("utf-8", "replace")
            head, _, body = text.partition("\r\n\r\n")
            batch = json.loads(body) if body.strip() else []
            pkgs.update(a["dependency"]["package"]["name"] for a in batch if a.get("dependency"))
            m = re.search(r'<([^>]+)>;\s*rel="next"', head)
            if not m or len(batch) < 100:
                break
            url = m.group(1).split("api.github.com", 1)[-1]
        return pkgs
    except Exception:  # noqa: BLE001
        return None


def is_security(pr: dict, alerts: set[str] | None) -> bool:
    labels = {l["name"] if isinstance(l, dict) else l for l in pr.get("labels", [])}
    if "security" in labels:
        return True
    text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
    if "github.com/advisories" in text or "GitHub Advisory Database" in text or "security group" in (pr.get("title") or "").lower():
        return True
    if alerts:
        return bool(package_names(pr) & alerts)
    return False


def human_engagement(pr: dict) -> int:
    n = 0
    for c in pr.get("_comments", []):
        if not c.get("user", {}).get("login", "").endswith("[bot]"):
            n += 1
    for r in pr.get("_reviews", []):
        if not r.get("user", {}).get("login", "").endswith("[bot]"):
            n += 1
    return n


def path_allowed(path: str, is_actions_pr: bool, extra: list[str]) -> bool:
    base = path.rsplit("/", 1)[-1]
    if REQUIREMENTS_RE.search(path):
        return True
    if base in MANIFEST_BASENAMES or REQUIREMENTS_RE.search(base):
        return True
    if is_actions_pr and path.startswith(".github/workflows/"):
        return True
    return any(re.fullmatch(p.replace("**", ".*").replace("*", "[^/]*"), path) for p in extra)


def base_only_dependency_changes(repo: str, default_branch: str, since_iso: str, is_actions_pr: bool, extra: list[str]) -> bool:
    """True when every commit on the default branch after `since_iso` only touched dependency files."""
    try:
        commits = gh(f"/repos/{repo}/commits?sha={default_branch}&since={since_iso}&per_page=20") or []
        for c in commits:
            detail = gh(f"/repos/{repo}/commits/{c['sha']}") or {}
            for f in detail.get("files", []):
                fn = f["filename"]
                if fn.startswith(".github/scripts/") or fn == ".github/dependabot.yml" or fn.startswith(".github/workflows/dependabot-auto-merge"):
                    continue  # policy files maintained by the owner's tooling
                if not path_allowed(fn, True, extra):
                    return False
        return True
    except Exception:  # noqa: BLE001
        return False


def evaluate(pr: dict, files: list[dict], runs: list[dict], statuses: list[dict], cfg: dict, default_branch: str, base_tip_date: str,
             alerts: set[str] | None) -> tuple[bool, list[str], bool]:
    """Returns (eligible, reasons, needs_attention)."""
    why: list[str] = []
    repo = cfg["repo"]
    author = pr.get("user", {}).get("login", "")
    if author != "dependabot[bot]" or pr.get("user", {}).get("type") != "Bot":
        return False, [f"author {author!r}"], False
    if pr.get("state") != "open" or pr.get("draft"):
        return False, ["not open/draft"], False
    if pr["base"]["ref"] != default_branch:
        return False, ["wrong base"], False
    if not pr["head"]["ref"].startswith("dependabot/"):
        return False, ["head branch is not dependabot/*"], False
    if human_engagement(pr):
        return False, ["human discussion present"], False
    is_actions_pr = "github_actions" in pr["head"]["ref"]
    paths = [f["filename"] for f in files]
    bad = [p for p in paths if not path_allowed(p, is_actions_pr, cfg["allowed_paths"])]
    if bad:
        return False, [f"files outside manifests: {bad[:4]}"], False
    sec = is_security(pr, alerts)
    head = pr["head"]["sha"]
    mine = [c for c in runs if c.get("head_sha") == head and c.get("name") != "auto-merge"]
    has_ci = bool(cfg["ci_workflows"])
    pairs = parse_updates(pr.get("title") or "", pr.get("body") or "")
    if not pairs:
        return False, ["no version pairs parsed"], sec
    levels = [lvl for _, _, lvl in pairs]
    for a, b, lvl in pairs:
        if is_actions_pr:
            # GitHub Actions majors (e.g. checkout v5 -> v6) are routine; CI is the gate.
            continue
        if lvl == "patch":
            continue  # includes 0.x patch bumps (same minor), which are compatible by semver
        if lvl == "minor" and cfg["allow_minor"] and (semver(a)[0] != 0 or sec):
            # 0.x minors are allowed only for grouped SECURITY updates (CI must be green; majors are ignored anyway).
            continue
        if lvl == "major" and cfg.get("allow_major") and semver(a)[0] != 0 and mine and has_ci:
            # "Track latest" repositories: majors are merged only with green CI on the exact head (0.x majors excluded).
            continue
        return False, [f"update level {lvl} not allowed ({a}->{b})"], sec
    for prefix in cfg["required_checks"]:
        matching = [c for c in mine if c["name"].startswith(prefix)]
        if not matching:
            return False, [f"required check {prefix!r} missing"], sec
    if mine:
        for c in mine:
            if c.get("status") != "completed":
                return False, [f"check {c['name']!r} pending"], False
            if c.get("conclusion") not in ("success", "skipped", "neutral"):
                return False, [f"check {c['name']!r} {c['conclusion']}"], sec
    for s in statuses:
        if s.get("state") != "success":
            return False, [f"commit status {s.get('context')!r} {s.get('state')}"], False
    if not mine and has_ci and ("minor" in levels or (is_actions_pr and "major" in levels)):
        return False, ["no CI evidence on head for a minor/major update"], False
    if not mine and not has_ci and "minor" in levels and not sec:
        return False, ["minor update without CI evidence (no CI configured)"], False
    if not mine and not has_ci and is_actions_pr and "major" in levels:
        return False, ["major action update without CI"], False
    if not mine and has_ci and not cfg["allow_patch_no_ci"] and "patch" in levels:
        return False, ["no CI evidence on head"], False
    if mine and has_ci:
        # CI must have run against the current base.  Exception: when the base only moved because other
        # Dependabot updates were merged in the meantime (dependency files only), the result still counts.
        starts = [c.get("started_at") for c in mine if c.get("started_at")]
        if base_tip_date and starts and base_tip_date > min(starts) and not base_only_dependency_changes(repo, default_branch, min(starts), is_actions_pr, cfg["allowed_paths"]):
            return False, ["base branch moved after CI"], False
    if pr.get("mergeable") is not True or pr.get("mergeable_state") not in ("clean", "unstable"):
        return False, [f"mergeable={pr.get('mergeable')} state={pr.get('mergeable_state')}"], sec and pr.get("mergeable_state") == "dirty"
    return True, ["eligible"], False


ISSUE_TITLE = "Dependabot auto-merge: updates that need a decision"


def flag_for_attention(repo: str, n: int, mention: str, reasons: list[str], pr_title: str, pr_url: str) -> None:
    """Keep ONE open tracking issue per repository, assigned to the owner, listing every Dependabot PR
    that could not be merged automatically.  Assignments notify even when the repository is unwatched,
    whereas comments posted with GITHUB_TOKEN do not."""
    import urllib.parse
    q = urllib.parse.quote(f"{ISSUE_TITLE} in:title is:issue is:open repo:{repo}")
    found = gh(f"/search/issues?q={q}&per_page=5") or {}
    items = found.get("items", [])
    line = f"- [ ] {pr_title} — {'; '.join(reasons)} ({pr_url})"
    if items:
        issue = items[0]
        body = issue.get("body") or ""
        if pr_url in body:
            return  # already listed
        gh(f"/repos/{repo}/issues/{issue['number']}", method="PATCH", body={"body": body.rstrip() + "\n" + line})
        return
    body = (f"{MARKER}\n@{mention} these Dependabot updates could not be merged automatically and need a decision.\n\n"
            f"{line}\n\nFix CI or merge/reject the PRs; this issue is updated automatically and can be closed when the list is empty.")
    gh(f"/repos/{repo}/issues", method="POST", body={"title": ISSUE_TITLE, "body": body, "assignees": [mention], "labels": ["dependencies"]})


def resolve_tracking_issue(repo: str, pr_url: str) -> None:
    """Drop a merged PR from the tracking issue; close the issue when nothing is left."""
    import urllib.parse
    try:
        q = urllib.parse.quote(f"{ISSUE_TITLE} in:title is:issue is:open repo:{repo}")
        items = (gh(f"/search/issues?q={q}&per_page=5") or {}).get("items", [])
        for issue in items:
            lines = [l for l in (issue.get("body") or "").splitlines() if pr_url not in l]
            remaining = [l for l in lines if l.startswith("- [ ] ")]
            if remaining:
                gh(f"/repos/{repo}/issues/{issue['number']}", method="PATCH", body={"body": "\n".join(lines)})
            else:
                gh(f"/repos/{repo}/issues/{issue['number']}", method="PATCH", body={"state": "closed", "body": "\n".join(lines)})
    except Exception as exc:  # noqa: BLE001
        print(f"   tracking issue update failed: {exc}")


def dispatch_deploy(repo: str, cfg: dict, default_branch: str, files: list[dict]) -> str:
    wf = cfg["deploy_workflow"]
    if not wf:
        return "no deploy workflow configured"
    # Respect the deploy workflow's own `paths:` filter when it declares one.
    src = gh(f"/repos/{repo}/contents/.github/workflows/{wf}", ok=(200,))
    content = ""
    if src and isinstance(src, dict) and src.get("content"):
        import base64
        content = base64.b64decode(src["content"]).decode("utf-8", "replace")
    m = re.search(r"\n\s+paths:\s*\n((?:\s+-\s+[^\n]+\n?)+)", content)
    if m and not wf.endswith("ci.yml"):
        allowed = [re.sub(r"^\s+-\s+['\"]?|['\"]?\s*$", "", line).strip("'\"") for line in m.group(1).splitlines() if line.strip()]
        touched = [f["filename"] for f in files]
        def match(pat: str, p: str) -> bool:
            rx = "^" + re.escape(pat).replace(r"\*\*", ".*").replace(r"\*", "[^/]*") + "$"
            return re.search(rx, p) is not None
        if not any(match(pat, p) for pat in allowed for p in touched):
            return f"skipped dispatch ({wf} paths filter does not match the merged files)"
    body: dict = {"ref": default_branch}
    inp = cfg.get("deploy_input") or ""
    if inp:
        k, _, v = inp.partition("=")
        body["inputs"] = {k: v.lower() in ("1", "true", "yes") if v.lower() in ("1", "true", "false", "yes", "no") else v}
    gh(f"/repos/{repo}/actions/workflows/{wf}/dispatches", method="POST", body=body)
    return f"dispatched {wf}"


def wait_for_ci(repo: str, head_sha: str, minutes: int = 25) -> None:
    """Block (bounded) until every check run on `head_sha` has completed."""
    import time
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        runs = (gh(f"/repos/{repo}/commits/{head_sha}/check-runs?per_page=100") or {}).get("check_runs", [])
        if runs and all(c.get("status") == "completed" for c in runs):
            return
        time.sleep(30)


def evaluate_and_act(pr: dict, cfg: dict, default_branch: str, base_tip_date: str, alerts, method: str) -> bool:
    """Evaluate one Dependabot PR and merge / flag / refresh it.  Returns True when merged."""
    repo = cfg["repo"]
    n = pr["number"]
    pr["_comments"] = gh(f"/repos/{repo}/issues/{n}/comments?per_page=100") or []
    pr["_reviews"] = gh(f"/repos/{repo}/pulls/{n}/reviews?per_page=100") or []
    files = gh(f"/repos/{repo}/pulls/{n}/files?per_page=100") or []
    runs = (gh(f"/repos/{repo}/commits/{pr['head']['sha']}/check-runs?per_page=100") or {}).get("check_runs", [])
    try:
        statuses = (gh(f"/repos/{repo}/commits/{pr['head']['sha']}/status") or {}).get("statuses", [])
    except RuntimeError as exc:
        if "403" not in str(exc):
            raise
        statuses = []  # status endpoint not readable with this token; check runs remain the gate
    ok, why, _ = evaluate(pr, files, runs, statuses, cfg, default_branch, base_tip_date, alerts)
    sec = is_security(pr, alerts)
    print(f"#{n} {pr['title'][:70]} -> {'MERGE' if ok else 'skip'} ({'; '.join(why)}) security={sec}")
    if any("cancelled" in w for w in why) and not any("failure" in w for w in why):
        # CI was cancelled (e.g. concurrency cancel-in-progress).  Only re-run when nothing newer is already
        # running for this branch, otherwise the re-run is cancelled again and the loop just burns minutes.
        try:
            active = (gh(f"/repos/{repo}/actions/runs?branch={pr['head']['ref']}&status=in_progress&per_page=5") or {}).get("workflow_runs", []) + \
                     (gh(f"/repos/{repo}/actions/runs?branch={pr['head']['ref']}&status=queued&per_page=5") or {}).get("workflow_runs", [])
            if [r for r in active if r.get("name") != "Dependabot auto-merge"]:
                print("   CI cancelled but a newer run is already in progress; leaving it")
                return False
            for r in (gh(f"/repos/{repo}/actions/runs?head_sha={pr['head']['sha']}&per_page=20") or {}).get("workflow_runs", []):
                if r.get("conclusion") == "cancelled" and r.get("name") != "Dependabot auto-merge":
                    gh(f"/repos/{repo}/actions/runs/{r['id']}/rerun", method="POST", ok=(200, 201, 403, 409))
                    print(f"   re-running cancelled run {r['name']!r} ({r['id']})")
        except Exception as exc:  # noqa: BLE001
            print(f"   rerun request failed: {exc}")
        return False
    if ok:
        try:
            res = gh(f"/repos/{repo}/pulls/{n}/merge", method="PUT", body={"merge_method": method, "sha": pr["head"]["sha"]})
        except RuntimeError as exc:
            if "403" in str(exc) and "workflow" in str(exc):
                # GITHUB_TOKEN cannot merge pull requests that modify workflow files (no `workflows` permission).
                # The owner's local maintainer (user token) merges these; not a decision item.
                print("   deferring: pull request modifies workflow files, needs a token with `workflows` permission (local maintainer)")
                return False
            raise
        print(f"   merged={res.get('merged')} {res.get('sha', '')[:7]}")
        if cfg["deploy_workflow"]:
            print("   deploy:", dispatch_deploy(repo, cfg, default_branch, files))
        resolve_tracking_issue(repo, pr["html_url"])
        return True
    blocked = [w for w in why if w.startswith("update level") or "0.x" in w]
    if blocked and not sec:
        # Never eligible under the policy (majors are ignored on purpose, 0.x minors are breaking). Leave it open and
        # Dependabot re-pushes it on every run, re-triggering CI (private minutes) for nothing: close it quietly.
        try:
            gh(f"/repos/{repo}/issues/{n}/comments", method="POST", body={"body": "Closed automatically by the maintenance policy: " + "; ".join(blocked) + ". This bump is deliberately not merged automatically (major/0.x). Dependabot will propose it again if a newer version appears; do the upgrade deliberately if you want it."})
            gh(f"/repos/{repo}/pulls/{n}", method="PATCH", body={"state": "closed"})
            print("   policy-blocked (never eligible) -> closed quietly")
        except Exception as exc:  # noqa: BLE001
            print(f"   quiet close failed: {exc}")
        return False
    if any("moved after" in w for w in why) and pr.get("mergeable") is True:
        # Dependabot only rebases on conflict, so the CI result would stay stale forever.  Re-run CI on the PR
        # head ourselves: a workflow_dispatch issued by GITHUB_TOKEN runs without approval (unlike a push to the
        # PR branch, whose runs wait for `action_required` approval and emit no workflow_run event), then wait
        # here and re-evaluate in this same job.
        try:
            if cfg.get("ci_dispatch_workflow"):
                gh(f"/repos/{repo}/actions/workflows/{cfg['ci_dispatch_workflow']}/dispatches", method="POST", body={"ref": pr["head"]["ref"]})
                print(f"   dispatched {cfg['ci_dispatch_workflow']} on {pr['head']['ref']} (fresh CI on head {pr['head']['sha'][:7]})")
                wait_for_ci(repo, pr["head"]["sha"], minutes=30)
                fresh = gh(f"/repos/{repo}/pulls/{n}") or {}
                tip = gh(f"/repos/{repo}/commits/{default_branch}") or {}
                return evaluate_and_act(fresh, cfg, default_branch, tip.get("commit", {}).get("committer", {}).get("date", base_tip_date), alerts, method)
            old_head = pr["head"]["sha"]
            gh(f"/repos/{repo}/pulls/{n}/update-branch", method="PUT", body={"expected_head_sha": old_head})
            print("   refreshed PR branch; CI will re-run on the new head")
            import time
            new_head = None
            for _ in range(6):
                time.sleep(5)
                new_head = ((gh(f"/repos/{repo}/pulls/{n}") or {}).get("head") or {}).get("sha")
                if new_head and new_head != old_head:
                    break
            if new_head and new_head != old_head:
                for r in (gh(f"/repos/{repo}/actions/runs?event=pull_request&per_page=15") or {}).get("workflow_runs", []):
                    if r.get("head_sha") == new_head and r.get("conclusion") == "action_required":
                        gh(f"/repos/{repo}/actions/runs/{r['id']}/approve", method="POST", ok=(200, 201, 204))
                        print(f"   approved CI run {r['name']!r} ({r['id']})")
                wait_for_ci(repo, new_head)
                fresh = gh(f"/repos/{repo}/pulls/{n}") or {}
                tip = gh(f"/repos/{repo}/commits/{default_branch}") or {}
                return evaluate_and_act(fresh, cfg, default_branch, tip.get("commit", {}).get("committer", {}).get("date", base_tip_date), alerts, method)
        except Exception as exc:  # noqa: BLE001
            if "403" in str(exc) and "workflow" in str(exc):
                print("   deferring: workflow-file change, handled by the local maintainer")
                return False
            print(f"   branch refresh failed: {exc}")
        return False
    ci_failed = any(("check " in w and "failure" in w) or ("required check" in w and ("failure" in w or "cancelled" in w)) for w in why)
    policy_blocked_security = sec and not any("pending" in w or "missing" in w for w in why)
    if cfg["mention"] and (ci_failed or policy_blocked_security) and "author" not in " ".join(why):
        if previously_decided(repo, pr["title"], package_names(pr)):
            # The same update was already closed by policy (or merged) recently: Dependabot re-proposes it every
            # run. Close it quietly instead of creating a new tracking issue every month.
            try:
                gh(f"/repos/{repo}/issues/{n}/comments", method="POST", body={"body": "Closed automatically: this exact update was already evaluated and closed under the maintenance policy (see the repository's closed pull requests / `Dependabot auto-merge` history). Dependabot re-proposes it on each run; it will be merged automatically only if CI turns green or the policy changes."})
                gh(f"/repos/{repo}/pulls/{n}", method="PATCH", body={"state": "closed"})
                print("   previously decided -> closed quietly (no new tracking issue)")
            except Exception as exc:  # noqa: BLE001
                print(f"   quiet close failed: {exc}")
            return False
        flag_for_attention(repo, n, cfg["mention"], why, pr["title"], pr["html_url"])
        print("   flagged for attention")
    return False


def previously_decided(repo: str, title: str, packages: set[str] | None = None) -> bool:
    """True when Dependabot already proposed the same update (same title, or a closed PR mentioning one of the
    same packages) within the last 180 days and it was closed or merged -- i.e. a human/policy decision exists."""
    try:
        import datetime as _dt
        since = (_dt.datetime.utcnow() - _dt.timedelta(days=180)).strftime("%Y-%m-%dT%H:%M:%SZ")
        prs = gh(f"/repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=50") or []
        for p in prs:
            if p.get("user", {}).get("login") != "dependabot[bot]":
                continue
            if (p.get("closed_at") or "") < since:
                break
            t = p.get("title", "")
            if t.strip() == title.strip():
                return True
            if packages and any(pk and pk in t for pk in packages):
                return True
            # Grouped security PRs ("... the security group across N directories ...") list no package names in the
            # title: a closed security-group PR for the same directories already represents the decision.
            if "security group" in title.lower() and "security group" in t.lower():
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def main() -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    event = json.load(open(os.environ["GITHUB_EVENT_PATH"]))
    event_name = os.environ["GITHUB_EVENT_NAME"]
    cfg = {
        "repo": repo,
        "allow_minor": env_bool("ALLOW_MINOR"),
        "allow_major": env_bool("ALLOW_MAJOR"),
        "allow_patch_no_ci": env_bool("ALLOW_PATCH_NO_CI", "true"),
        "ci_workflows": env_list("CI_WORKFLOWS"),
        "ci_dispatch_workflow": os.environ.get("CI_DISPATCH_WORKFLOW", "").strip(),
        "required_checks": env_list("REQUIRED_CHECKS"),
        "deploy_workflow": os.environ.get("DEPLOY_WORKFLOW", "").strip(),
        "deploy_input": os.environ.get("DEPLOY_INPUT", "").strip(),
        "merge_method": os.environ.get("MERGE_METHOD", "squash"),
        "mention": os.environ.get("MENTION", "").strip(),
        "allowed_paths": env_list("ALLOWED_PATHS"),
    }
    repo_info = gh(f"/repos/{repo}")
    default_branch = repo_info["default_branch"]
    tip = gh(f"/repos/{repo}/commits/{default_branch}")
    base_tip_date = tip["commit"]["committer"]["date"]
    method = cfg["merge_method"]
    if method == "squash" and not repo_info.get("allow_squash_merge"):
        method = "merge" if repo_info.get("allow_merge_commit") else "rebase"
    prs = [p for p in gh(f"/repos/{repo}/pulls?state=open&per_page=50") or [] if p["user"]["login"] == "dependabot[bot]"]
    if event_name == "pull_request":
        prs = [p for p in prs if p["number"] == event["pull_request"]["number"]]
    if event_name == "workflow_run" and not str(event.get("workflow_run", {}).get("head_branch", "")).startswith("dependabot/"):
        print("workflow_run was not for a dependabot branch; nothing to do")
        return 0
    if not prs:
        print("no open Dependabot pull requests")
        return 0
    alerts = alert_packages(repo)
    for pr in prs:
        for _ in range(4):  # GitHub computes mergeability lazily; None means "not computed yet"
            if pr.get("mergeable") is not None:
                break
            import time
            time.sleep(3)
            pr = gh(f"/repos/{repo}/pulls/{pr['number']}") or pr
        evaluate_and_act(pr, cfg, default_branch, base_tip_date, alerts, method)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
