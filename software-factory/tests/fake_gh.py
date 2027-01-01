#!/usr/bin/env python3
"""Minimal stateful stand-in for `gh`, enough to exercise fx end to end.
State lives in $FAKE_GH_STATE (JSON). Every call is appended to state['calls'].
"""
import base64
import hashlib
import json
import os
import re
import sys
import time

STATE = os.environ["FAKE_GH_STATE"]
st = json.load(open(STATE)) if os.path.exists(STATE) else {}
st.setdefault("issues", {}); st.setdefault("labels", []); st.setdefault("calls", [])
st.setdefault("next", 1); st.setdefault("deps", []); st.setdefault("subs", [])
st.setdefault("reviews", []); st.setdefault("comments", []); st.setdefault("statuses", [])
st.setdefault("threads", []); st.setdefault("merged", [])
args = sys.argv[1:]
include_headers = args[0] == "api" and "--include" in args
if include_headers:
    args.remove("--include")  # calls records the logical operation, independent of response formatting
checkout_repo = st.get("checkout_repo", "acme/app")
checkout_host = st.get("checkout_host", "github.com")
explicit_repo = os.environ.get("GH_REPO") or ""
view_target = next((a for a in args[2:] if re.fullmatch(r"(?:[\w.-]+/)?[\w.-]+/[\w.-]+", a)), "") \
    if args[:2] == ["repo", "view"] else ""
named_repo = view_target if args[:2] == ["repo", "view"] else explicit_repo
target = named_repo or checkout_repo
# gh's default host: GH_HOST, else the only host it is signed in to, else github.com. `gh api` always uses it,
# a bare OWNER/REPO too. Without a named repository, the other commands follow the checkout's remote.
signed_in = st.get("signed_in") or sorted({a.get("host", checkout_host) for a in (st.get("accounts") or {}).values()}
                                          or {checkout_host})
default_host = os.environ.get("GH_HOST") or (signed_in[0] if len(signed_in) == 1 else "github.com")
if args[0] == "auth":
    host = args[args.index("--hostname") + 1] if "--hostname" in args else default_host
elif args[0] == "api":
    host = default_host
elif target.count("/") == 2:
    host = target.split("/")[0]
else:
    host = default_host if named_repo else os.environ.get("GH_HOST") or checkout_host
target = "/".join(target.split("/")[-2:]).lower()
repo_rows = {"acme/app": {"id": st.get("repo_id", 1), "full_name": "acme/app"}, **st.get("repo_rows", {})}
stdin = sys.stdin.read() if not sys.stdin.isatty() else ""
st["calls"].append(args)


def response_headers(status):
    print(f"HTTP/2.0 {status}")
    if st.get("retry_after") is not None and status == 403:
        print(f"Retry-After: {st['retry_after']}")
    print()


def out(obj):
    if include_headers:
        response_headers(200)
    print(json.dumps(obj))


# Branch protection. st["rule"] is the one stored rule, in GraphQL's field names; allowances are counts.
NO_RULE = dict(
    id="BPR_1", pattern="main", allowsDeletions=False, allowsForcePushes=False, blocksCreations=False,
    dismissesStaleReviews=False, isAdminEnforced=False, lockAllowsFetchAndMerge=False, lockBranch=False,
    requireLastPushApproval=False, requiredApprovingReviewCount=None, requiredDeploymentEnvironments=[],
    requiresApprovingReviews=False, requiresCodeOwnerReviews=False, requiresCommitSignatures=False,
    requiresConversationResolution=False, requiresDeployments=False, requiresLinearHistory=False,
    requiresStatusChecks=False, requiresStrictStatusChecks=False, restrictsPushes=False,
    restrictsReviewDismissals=False, requiredStatusChecks=[], pushAllowances=0, reviewDismissalAllowances=0,
    bypassPullRequestAllowances=0, bypassForcePushAllowances=0)


def rule_from_put(b):
    """REST's PUT replaces the whole rule: whatever the body does not say is gone."""
    checks, reviews, push = b["required_status_checks"], b["required_pull_request_reviews"], b["restrictions"]
    return dict(
        NO_RULE, isAdminEnforced=bool(b["enforce_admins"]), requiresStatusChecks=checks is not None,
        requiresStrictStatusChecks=bool((checks or {}).get("strict")),
        requiredStatusChecks=[{"context": c, "app": None} for c in (checks or {}).get("contexts", [])],
        requiresApprovingReviews=reviews is not None,
        requiredApprovingReviewCount=(reviews or {}).get("required_approving_review_count"),
        restrictsPushes=push is not None, pushAllowances=sum(len(v) for v in (push or {}).values()),
        requiresConversationResolution=bool(b.get("required_conversation_resolution")),
        allowsForcePushes=bool(b.get("allow_force_pushes")), allowsDeletions=bool(b.get("allow_deletions")))


def rest_protection(r):
    """The GET shape: flags wrapped in {"enabled": …}. Like GitHub, it says nothing about required
    deployments or force-push exceptions."""
    d = {"url": "x", "required_signatures": {"url": "x", "enabled": r["requiresCommitSignatures"]},
         "enforce_admins": {"url": "x", "enabled": r["isAdminEnforced"]}}
    for k, f in (("required_linear_history", "requiresLinearHistory"), ("allow_force_pushes", "allowsForcePushes"),
                 ("allow_deletions", "allowsDeletions"), ("block_creations", "blocksCreations"),
                 ("required_conversation_resolution", "requiresConversationResolution"),
                 ("lock_branch", "lockBranch"), ("allow_fork_syncing", "lockAllowsFetchAndMerge")):
        d[k] = {"enabled": r[f]}
    if r["requiresStatusChecks"]:
        cs = r["requiredStatusChecks"]
        d["required_status_checks"] = {"url": "x", "strict": r["requiresStrictStatusChecks"],
                                       "contexts": [c["context"] for c in cs],
                                       "checks": [{"context": c["context"], "app_id": 15368 if c["app"] else None}
                                                  for c in cs]}
    if r["requiresApprovingReviews"]:
        d["required_pull_request_reviews"] = {
            "url": "x", "required_approving_review_count": r["requiredApprovingReviewCount"],
            "dismiss_stale_reviews": r["dismissesStaleReviews"],
            "require_code_owner_reviews": r["requiresCodeOwnerReviews"],
            "require_last_push_approval": r["requireLastPushApproval"]}
    if r["restrictsPushes"]:
        d["restrictions"] = {"url": "x", "users": [{"login": f"u{i}"} for i in range(r["pushAllowances"])],
                             "teams": [], "apps": []}
    return d


def http_error(status, message):
    """gh's HTTP 4xx/5xx: JSON error body on stdout, `gh: <message> (HTTP n)` on stderr, exit 1."""
    if include_headers:
        response_headers(status)
    body = {"message": message, "documentation_url": "https://docs.github.com/rest", "status": str(status)}
    print(json.dumps([body] if "--slurp" in args else body))
    sys.stderr.write(f"gh: {message} (HTTP {status})\n")
    save()
    sys.exit(1)


def save():
    json.dump(st, open(STATE, "w"))


def exported_token():
    """gh takes an exported token by the kind of host alone: any *.ghe.com, any other server."""
    keys = ("GH_TOKEN", "GITHUB_TOKEN") if host == "github.com" or host.endswith(".ghe.com") else (
        "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
    return os.environ.get(keys[0]) or os.environ.get(keys[1])


def account_for_call():
    """Resolve test credentials as gh does and record the login alongside each call."""
    accounts = st.get("accounts")
    if args[:2] == ["auth", "token"] and "--user" not in args and exported_token():
        save()
        print(exported_token())
        sys.exit(0)
    if args[:2] == ["auth", "token"] and "--user" not in args and accounts is None:
        save()
        print("fake-token") if host in signed_in else sys.exit(f"no oauth token found for {host}")
        sys.exit(0)
    if accounts is None:
        return None
    active = st.get("active")
    hosted = {name: a for name, a in accounts.items() if a.get("host", checkout_host) == host}
    if active not in hosted:
        active = next(iter(hosted), None)
    if args[:2] == ["auth", "token"]:
        login = args[args.index("--user") + 1] if "--user" in args else active
        if "--user" in args and st.get("no_token_user"):
            save()
            sys.exit("unknown flag: --user")
        token = hosted.get(login, {}).get("token")
        save()
        if not token:
            sys.exit(f"no oauth token found for {host} account {login}")
        print(token)
        sys.exit(0)
    if args[:2] == ["auth", "git-credential"]:
        if args[2:3] == ["get"]:
            fields = dict(line.split("=", 1) for line in stdin.splitlines() if "=" in line)
            token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
            login = None
            if token:
                login = next((name for name, a in accounts.items() if a["token"] == token), "x-access-token")
            elif active and active in accounts:
                token = accounts[active].get("token")
                login = active
            st.setdefault("call_accounts", []).append([args, login])
            st.setdefault("credentials", []).append([fields.get("host"), login])
            save()
            if not token:
                sys.exit(1)
            if "protocol" in fields:
                print(f"protocol={fields['protocol']}")
            if "host" in fields:
                print(f"host={fields['host']}")
            print(f"username={login or 'x-access-token'}")
            print(f"password={token}")
            sys.exit(0)
        save()
        sys.exit(0)
    if args[:2] == ["auth", "status"] and "--json" in args:
        out({"hosts": {host: [{"login": name, "active": name == active, "state": "success"}
                             for name in hosted]}})
        save()
        sys.exit(0)
    token = exported_token()
    login = next((name for name, a in accounts.items() if a["token"] == token), None) if token else active
    st.setdefault("call_accounts", []).append([args, login])
    if login and login not in hosted:  # a token means nothing to another host
        http_error(401, "Bad credentials")
    return dict(accounts.get(login, {}), login=login)


def check_repo_access(account):
    if account is None:
        return
    cmd = args[:2]
    query = next((a for a in args if a.startswith("query=")), "")
    targets_repo = (args[0] in ("repo", "issue", "pr", "label")
                    or (args[0] == "api" and args[1].startswith("repos/"))
                    or "repository(" in query)
    if not targets_repo:
        return
    view_error = st.get("repo_view_errors", {}).get(account["login"])
    if cmd == ["repo", "view"] and view_error:
        save()
        sys.exit(f"GraphQL: {view_error} (repository)")
    status, message = st.get("repo_errors", {}).get(account["login"], (0, ""))
    if status:
        http_error(status, message)
    requested = "/".join(args[1].split("/")[1:3]) if cmd[0] == "api" and args[1].startswith("repos/") else target
    full = repo_rows.get(requested.lower(), {}).get("full_name", requested)
    if full.lower() not in account.get("repos", []):
        status = st.get("repo_denied_status", 404)
        if cmd == ["repo", "view"] and status == 403:
            save()
            sys.exit("GraphQL: Resource not accessible by personal access token (repository)")
        if cmd == ["repo", "view"] and st.get("repo_graphql_error"):
            save()
            sys.exit(f"GraphQL: Could not resolve to a Repository with the name '{requested}'. (repository)")
        http_error(status, "Not Found" if status == 404 else "Forbidden")


def cur_head(advance=False):
    """The PR head. `heads` (a list) models pushes landing between calls: each read advances one step."""
    hs = st.get("heads")
    if hs:
        h = hs[0]
        if advance and len(hs) > 1:
            st["heads"] = hs[1:]
        return h
    return st.get("head", "fff0000aaa1111")


def page_of(items, path, default_pp=30, cap=None):
    """One page of a REST list, like GitHub: per_page/page query params, optional total cap."""
    items = items[:cap] if cap else items
    pp = int((re.search(r"per_page=(\d+)", path) or [0, default_pp])[1])
    pg = int((re.search(r"[?&]page=(\d+)", path) or [0, 1])[1])
    return items[(pg - 1) * pp:pg * pp]


def raw_bytes(v):
    """A repo file in state: text, or {"b64": raw bytes} / {"text", "encoding": "none"} / {"symlink": target}."""
    if isinstance(v, str):
        return v.encode()
    if "b64" in v:
        return base64.b64decode(v["b64"])
    return (v.get("text") or v.get("symlink") or "").encode()


def publish_review_comments(review):
    for c in review.get("comments", []):
        st["threads"].append({"id": f"PRRT_{len(st['threads'])}", "isResolved": False,
                              "isOutdated": False, "path": c.get("path"), "line": c.get("line"),
                              "comments": {"nodes": [{"body": c.get("body", ""), "author": review["user"]}]}})
    for t, b in review.pop("replies", []):
        st.setdefault("replies", []).append([t, b])
        for th in st["threads"]:
            if th["id"] == t:
                th["comments"]["nodes"].append({"body": b, "author": review["user"]})


def new_issue(title, body, labels):
    n = st["next"]; st["next"] += 1
    st["issues"][str(n)] = dict(number=n, id=1000 + n, title=title, body=body, labels=labels or [], state="OPEN",
                                html_url=f"https://github.com/acme/app/issues/{n}")
    return st["issues"][str(n)]


if args[:2] == ["repo", "view"] and st.get("repo_view_hang"):
    time.sleep(30)
if args[0] != "auth":
    st.setdefault("call_hosts", []).append([args, host])
    if args[0] != "api" and not named_repo and host != checkout_host:
        save()
        sys.exit("none of the git remotes configured for this repository correspond to the GH_HOST environment "
                 "variable. Try adding a matching remote or unsetting the variable")
    if args[0] != "api" and not named_repo and not os.environ.get("GH_HOST") \
            and checkout_host not in ("github.com", *signed_in):  # an exported token makes no host known
        save()
        sys.exit("none of the git remotes configured for this repository point to a known GitHub host. "
                 "To tell gh about a new GitHub host, please use `gh auth login`")
account = account_for_call()
if args[0] != "auth" and host != checkout_host:  # the repository exists only on the checkout's host
    http_error(404, "Not Found")
if args[0] in ("pr", "issue") and st.get("cli_error"):  # these go through GraphQL and show no headers
    save()
    sys.exit("GraphQL: " + st["cli_error"])
check_repo_access(account)
rc = 0
if args[:2] == ["pr", "view"] and (int(args[2]) in st.get("pr_view_fail", [])
                                   or st.get("state_read_fail") and args[-1] == "state"):
    http_error(502, "Bad Gateway")
elif args[:2] == ["auth", "git-credential"]:
    if args[2:3] == ["get"]:
        fields = dict(line.split("=", 1) for line in stdin.splitlines() if "=" in line)
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if not token:
            rc = 1
        else:
            if "protocol" in fields:
                print(f"protocol={fields['protocol']}")
            if "host" in fields:
                print(f"host={fields['host']}")
            print("username=x-access-token")
            print(f"password={token}")
elif args[:2] == ["repo", "view"]:
    full = repo_rows.get(target, {}).get("full_name", target)
    out({"nameWithOwner": full, "defaultBranchRef": {"name": st.get("default_branch", "main")},
         "url": f"https://{host}/{full}"})
elif args[:2] == ["label", "create"]:
    if st.get("label_hang"):
        time.sleep(30)  # a stuck network call: fx must time it out, not wait
    st["labels"].append(args[2])
elif args[:2] == ["issue", "list"]:
    if "--search" in args:
        sys.stderr.write("search used\n"); sys.exit(9)
    label = args[args.index("--label") + 1]
    items = [i for i in st["issues"].values() if label in i["labels"]]
    out([{"number": i["number"], "state": i["state"], "body": i["body"],
          "labels": [{"name": l} for l in i["labels"]]} for i in items])
elif args[:2] == ["issue", "edit"]:
    i = st["issues"][args[2]]
    if "--add-label" in args:
        i["labels"].append(args[args.index("--add-label") + 1])
    if "--remove-label" in args:
        i["labels"].remove(args[args.index("--remove-label") + 1])
elif args[:2] == ["pr", "list"]:
    # --label is not applied: gh sends a label filter through search, which lags a just-opened PR.
    if st.get("pr_list_fail"):
        http_error(502, "Bad Gateway")
    if "--state" in args and args[args.index("--state") + 1] == "all" and "--head" in args:
        head = args[args.index("--head") + 1]
        out([row for row in st.get("pr_history", []) if row["headRefName"] == head]
            + [{"number": int(n), "url": f"https://github.com/acme/app/pull/{n}", "state": "OPEN",
                "headRefName": b, "isCrossRepository": False,
                "baseRefName": st.get("base_branch", st.get("default_branch", "main"))}
               for n, b in st.get("pr_heads", {}).items() if b == head
               and all(str(row["number"]) != n for row in st.get("pr_history", []))])
    elif "--head" in args:
        head = args[args.index("--head") + 1]
        heads = st.get("pr_heads", {})
        out([row for row in st.get("pr_history", []) if row["headRefName"] == head and row["state"] == "OPEN"]
            + [{"number": int(n), "url": f"https://github.com/acme/app/pull/{n}",
                "isCrossRepository": False, "baseRefName": st.get("base_branch", "main")}
               for n, b in heads.items() if b == head])
    else:
        labels = st.get("open_pr_labels") or {}
        rows = []
        for n in st.get("open_prs", []):
            names = labels[str(n)] if str(n) in labels else ["factory"]
            rows.append({"number": n, "labels": [{"name": name} for name in names]})
        out(rows)
elif args[:2] == ["pr", "create"]:
    error = st.get("pr_create_error")
    if st.get("no_drafts") and "--draft" in args:
        error = "Draft pull requests are not supported in this repository."
    if error:
        sys.stderr.write(error + "\n")
        save()
        sys.exit(1)
    head = args[args.index("--head") + 1] if "--head" in args else None
    history = st.get("pr_history", [])
    if st.get("pr_create_exists") or any(row["headRefName"] == head and not row["isCrossRepository"]
                                         and row["state"] == "OPEN" for row in history):
        import subprocess as _sp
        _head = _sp.run(["git", "branch", "--show-current"], capture_output=True,
                        text=True).stdout.strip() or "feat"
        sys.stderr.write(f"a pull request for branch {_head} already exists\n")
        save()
        sys.exit(1)
    st["pr_body"] = stdin; st["pr_title"] = args[args.index("--title") + 1]
    if head:
        st.setdefault("pr_history", []).append(dict(headRefName=head, state="OPEN", isCrossRepository=False,
                                                    baseRefName=args[args.index("--base") + 1], number=77,
                                                    url="https://github.com/acme/app/pull/77"))
    if "--draft" in args or "draft" in st:
        st["draft"] = "--draft" in args
    print("https://github.com/acme/app/pull/77")
elif args[:2] == ["pr", "edit"]:
    n = str(args[2])
    if "--title" in args:
        st["pr_title"] = args[args.index("--title") + 1]
    if "--body" in args:
        st["pr_body"] = args[args.index("--body") + 1]
    elif "--body-file" in args and args[args.index("--body-file") + 1] == "-":
        st["pr_body"] = stdin
    print(f"https://github.com/acme/app/pull/{n}")
elif args[:2] == ["pr", "view"]:
    fields = args[args.index("--json") + 1]
    if fields == "headRefName" and "--jq" in args:
        n = str(args[2])
        known = (set(map(str, st.get("pr_numbers", []))) | set(map(str, st.get("open_prs", [])))
                 | set(st.get("diffs", {}).keys()))
        if ("pr_numbers" in st or "open_prs" in st or "diffs" in st) and n not in known:
            sys.stderr.write("no pull requests found\n"); rc = 1
        else:
            head = (st.get("pr_heads", {}) or {}).get(n, "feat/19-supervised-runs")
            sys.stdout.write(head if head.endswith("\n") else head + "\n")
    elif "closingIssuesReferences" in fields and st.get("closing_fail"):
        http_error(502, "Bad Gateway")
    elif "closingIssuesReferences" in fields:
        default = st.get("default_branch", "main")
        base = st.get("base_branch", default)
        links = st.get("closing", []) if base == default else st.get("manual_closing", [])
        out({"closingIssuesReferences": [{"number": n, "url": f"https://{host}/{target}/issues/{n}"} for n in links]
             + [{"number": n, "url": f"https://github.com/other/lib/issues/{n}"} for n in st.get("foreign_closing", [])],
             **({"baseRefName": base} if "baseRefName" in fields else {}),
             **({"body": st.get("pr_body", "")} if "body" in fields else {})})
    elif "commits" in fields:
        out({"commits": st.get("commits", [{"oid": "abc1234def5678", "messageHeadline": "feat"},
                                         {"oid": "fff0000aaa1111", "messageHeadline": "fix"}])})
    else:
        mseq = st.get("mergeable_seq")
        if mseq:  # each pr-view read advances one step, like `heads` models pushes landing between calls
            merg, st["mergeable_seq"] = mseq[0], mseq[1:] or [mseq[-1]]
        else:
            merg = st.get("mergeable", "MERGEABLE")
        n = str(args[2])
        info = {"headRefOid": cur_head(advance="headRefOid" in fields), "isDraft": st.get("draft", False),
                "state": st.get("pr_state", "OPEN"),
                "mergeable": merg,
                "headRefName": (st.get("pr_heads", {}) or {}).get(n, "feat/19-supervised-runs"),
                "url": f"https://github.com/acme/app/pull/{n}",
                "title": st.get("pr_title", f"PR #{n}"),
                "body": st.get("pr_body", "")}
        if st.get("queued") and st.get("queue_state_reads") is not None:
            st["queue_state_reads"] -= 1
            if st["queue_state_reads"] <= 0:
                st["merged"].append(n)
                st.pop("queued")
        if st["merged"]:
            info.update(state="MERGED", mergedAt=st.get("merged_at", "2026-01-01T00:00:00Z"))
        if not st.get("omit_base"):  # baseRefName is omitted here on purpose only in fallback tests
            info["baseRefName"] = st.get("base_branch", st.get("default_branch", "main"))
        out(info)
elif args[:2] == ["pr", "diff"]:
    n = str(args[2]) if len(args) > 2 else ""
    d = st.get("diffs", {}).get(n)
    if d is None:
        sys.stderr.write("no pull requests found\n"); rc = 1
    else:
        raw = raw_bytes(d)
        limit = "files (300)" if len(st.get("files", [])) > 300 else (
            "lines (20000)" if raw.count(b"\n") > 20000 else None)
        escape_flag = "--allow-escape-sequences" in args
        if limit:
            sys.stderr.write("could not find pull request diff: HTTP 406: Sorry, the diff exceeded the maximum number of "
                             f"{limit} (https://api.github.com/repos/{target}/pulls/{n})\n")
            rc = 1
        elif escape_flag and st.get("old_gh_diff"):
            sys.stderr.write("unknown flag: --allow-escape-sequences\n")
            rc = 1
        elif b"\x1b" in raw and not (st.get("old_gh_diff") or escape_flag):
            sys.stderr.write("the diff contains terminal escape sequences; "
                             "pass --allow-escape-sequences to output it anyway\n")
            rc = 1
        else:
            sys.stdout.buffer.write(raw if raw.endswith(b"\n") else raw + b"\n")
            sys.stdout.buffer.flush()
elif args[:2] == ["pr", "checks"]:
    if st.get("checks_fail"):  # API/auth/rate-limit: gh exits 1 with EMPTY stdout
        sys.stderr.write("gh: API rate limit exceeded (HTTP 403)\n")
        save()
        sys.exit(1)
    checks = st.get("checks")
    if checks is None:
        runs = st.get("workflow_runs", [])
        checks = [] if runs and all(r.get("conclusion") in ("action_required", "startup_failure")
                                    for r in runs) else [{"name": "ci", "bucket": "pass"}]
    if st.get("no_ci") or checks == []:  # no check contexts, even when a workflow run exists
        sys.stderr.write("no checks reported on the 'feat' branch\n")
        save()
        sys.exit(1)
    newest = {}
    for check in sorted(checks, key=lambda c: c.get("startedAt") or "", reverse=True):
        key = ("status", check["context"]) if check.get("context") else (
            "check", check["name"], check.get("workflow") or "", check.get("event") or "")
        newest.setdefault(key, check)
    checks = list(newest.values())
    if "--json" in args:
        fields = args[args.index("--json") + 1].split(",")
        out([{k: c[k] for k in fields if k in c} for c in checks])
        rc = st.get("legacy_checks_exit", 0)
    elif any(c.get("bucket") in ("fail", "cancel") for c in checks):
        rc = 1
    elif any(c.get("bucket") == "pending" for c in checks):
        rc = 8
elif args[:2] == ["pr", "ready"]:
    undo = "--undo" in args
    if st.get("draft") and not undo:
        st.setdefault("ready_events", []).append(
            {"__typename": "ReadyForReviewEvent", "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    st["draft"] = undo
elif args[:2] == ["pr", "merge"] and "--match-head-commit" in args and \
        args[args.index("--match-head-commit") + 1] != cur_head():
    sys.stderr.write("GraphQL: Head branch was modified. Review and try the merge again. (mergePullRequest)\n"); rc = 1
elif args[:2] == ["pr", "merge"] and st.get("merge_queue"):
    st["queued"] = args[2]
    print("will be added to the merge queue when ready")
elif args[:2] == ["pr", "merge"]:
    st["merged"].append(args[2])
    if st.get("merge_local_fail"):
        sys.stderr.write("failed to delete local branch\n"); rc = 1
    default = st.get("default_branch", "main")
    for n in st.get("closes_on_merge", []) if st.get("base_branch", default) == default else []:
        st["issues"][str(n)]["state"] = "CLOSED"
elif args[:2] == ["project", "item-add"]:
    pass
elif args[0] == "api" and args[1] == "graphql":
    err = st.get("graphql_http_error")
    if err:
        if isinstance(err, dict):
            http_error(err.get("status", 401), err.get("message", "Bad credentials"))
        elif isinstance(err, list) and len(err) >= 2:
            http_error(err[0], err[1])
        else:
            http_error(401, "Bad credentials")
    if st.get("gql_fail_first", 0) > st.get("gql_failed", 0):
        st["gql_failed"] = st.get("gql_failed", 0) + 1
        http_error(403, st.get("gql_rate_message", "You have exceeded a secondary rate limit."))
    q = next(a for a in args if a.startswith("query="))
    if "READY_FOR_REVIEW_EVENT" in q:
        nodes = st.get("ready_events", [])
        if isinstance(nodes, list):
            nodes = nodes[-1:]
        out({"data": {"repository": {"pullRequest": {"timelineItems": {"nodes": nodes}}}}})
        save(); sys.exit(0)
    if "updateBranchProtectionRule(" in q:
        if st.get("rule_update_error"):
            out({"data": {"updateBranchProtectionRule": None}, "errors": [{"type": "FORBIDDEN",
                 "message": st["rule_update_error"]}]})
            save(); sys.exit(1)
        given = re.search(r"input:\s*\{branchProtectionRuleId:\s*\$id,\s*(.*)\}\)\s*\{", q, re.S).group(1)
        new = json.loads("{" + re.sub(r"(\w+):", r'"\1":', given) + "}")
        assert set(new) <= set(NO_RULE) and "id=BPR_1" in args, given
        if "requiredStatusChecks" in new:  # the list replaces the old one; appId "any" ties a check to no app
            new["requiredStatusChecks"] = [{"context": c["context"], "app": None if c.get("appId") == "any"
                                            else {"id": c.get("appId", "auto")}} for c in new["requiredStatusChecks"]]
        st["rule"].update(new)
        st["rule"].update(st.get("rule_update_drops", {}))  # a write that also changes something else
        if st.get("rule_update_lands_then_fails"):  # applied, but the answer never arrives
            http_error(502, "Bad Gateway")
        out({"data": {"updateBranchProtectionRule": {"clientMutationId": None}}})
        save(); sys.exit(0)
    if "branchProtectionRule" in q:
        st["rule_reads"] = st.get("rule_reads", 0) + 1
        if st.get("rule_read_fail_at") == st["rule_reads"]:
            http_error(502, "Bad Gateway")
        r = None if st.get("rule_hidden") else st.get("rule")
        r = r and {k: {"totalCount": v} if k.endswith("Allowances") else v for k, v in r.items()}
        out({"data": {"repository": {"ref": {"branchProtectionRule": r}}}})
        save(); sys.exit(0)
    if "node(id:" in q and "... on PullRequestReview" not in q:
        if st.get("node_error"):
            http_error(403, "API rate limit exceeded")
        elif st.get("project_hidden") or (account is not None and "PVT_1" not in account.get("boards", [])):
            out({"data": {"node": None}, "errors": [{"type": "NOT_FOUND",
                 "message": "Could not resolve to a node with the global id of 'PVT_1'"}]})
            rc = 1
        else:
            out({"data": {"node": {"id": "PVT_1", **({"viewerCanUpdate": (account or {}).get("board_access") != "read"}
                                                 if "viewerCanUpdate" in q else {})}}})
    elif ":issue(number:" in q:
        res = {}
        errs = []
        for n in re.findall(r"i(\d+):issue", q):
            i = st["issues"].get(n)
            if not i:
                res["i" + n] = None
                errs.append({"type": "NOT_FOUND", "message": f"Could not resolve to an Issue with the number of {n}."})
                continue
            item = st.setdefault("items", {}).get(f"I_{n}")
            blocked_by = []
            for blocked, blocker_id in st.get("deps") or []:
                if int(blocked) != i["number"]:
                    continue
                b = int(blocker_id) - 1000  # issue id is 1000 + number
                blocker = st["issues"].get(str(b), {})
                blocked_by.append({"number": b, "state": blocker.get("state", "OPEN").upper()})
            here = {"nameWithOwner": "acme/app"}
            up = next((st["issues"].get(str(p)) for p, kid in st["subs"] if kid == i["id"]), None)
            kids = [k for k in st["issues"].values() if [i["number"], k["id"]] in st["subs"]]
            far = [{"number": 1, "state": x, "repository": {"nameWithOwner": "acme/other"}}
                   for x in st.get("far_subs", {}).get(n, [])]
            res["i" + n] = {"id": f"I_{n}", "number": i["number"], "state": i["state"].upper(),
                            "stateReason": (i.get("state_reason") or "").upper() or None,
                            "body": i["body"], "blockedBy": {"nodes": blocked_by},
                            "parent": up and {"number": up["number"], "repository": here},
                            "subIssues": {"totalCount": len(kids + far), "nodes": far + [
                                {"number": k["number"], "state": k["state"].upper(), "repository": here}
                                for k in kids]},
                            "labels": {"nodes": [{"name": l} for l in i["labels"]]},
                            "closedByPullRequestsReferences": {"nodes": st.get("issue_prs", {}).get(n, [])},
                            "projectItems": {"nodes": [{"id": item["id"], "project": {"id": "PVT_1"},
                                                        "fieldValueByName": {"optionId": item.get("option")}}]
                                             if item else []}}
        out({"data": {"repository": res}, **({"errors": errs} if errs else {})})
        if errs:
            rc = 1
    elif "projectV2(number" in q:
        kind = "organization" if "organization(" in q else "user"
        if kind != st.get("owner_kind", "organization"):
            out({"data": {kind: None}, "errors": [
                {"type": "NOT_FOUND", "message": f"Could not resolve to {kind}"}]})
            rc = 1
        elif account is not None and "PVT_1" not in account.get("boards", []):
            out({"data": {kind: {"projectV2": None}}})
        else:
            out({"data": {kind: {"projectV2": {"id": "PVT_1", "title": "Factory board",
                **({"viewerCanUpdate": (account or {}).get("board_access") != "read"} if "viewerCanUpdate" in q else {}),
                "items": {"totalCount": st.get("project_items", 0)}, "fields": {"nodes": [
                {"id": "F_status", "name": "Status", "options": st.get("status_options",
                 [{"id": "o1", "name": "Todo"}, {"id": "o2", "name": "In Progress"}, {"id": "o3", "name": "Done"}])},
                *([{"id": "F_lane", "name": "Factory Lane", "options": st["lane_options"]}] if st.get("lane_options") else []),
                {}]}}}}})
    elif "updateProjectV2Field(" in q:
        names = re.findall(r'name:"([^"]+)"', q)
        fid = re.search(r'fieldId:"([^"]+)"', q).group(1)
        opts = [{"id": f"{fid}_{i}", "name": nm} for i, nm in enumerate(names)]
        st["status_options" if fid == "F_status" else "lane_options"] = opts
        st.setdefault("field_updates", []).append(fid)
        out({"data": {"updateProjectV2Field": {"projectV2Field": {"id": fid,
             "name": "Status" if fid == "F_status" else "Factory Lane", "options": opts}}}})
    elif "createProjectV2Field(" in q:
        names = re.findall(r'name:"([^"]+)"', q)[1:]
        st["lane_options"] = [{"id": f"X{i}", "name": nm} for i, nm in enumerate(names)]
        out({"data": {"createProjectV2Field": {"projectV2Field": {"id": "F_lane", "name": "Factory Lane",
              "options": st["lane_options"]}}}})
    elif "addProjectV2ItemById" in q:
        c = next(a for a in args if a.startswith("c="))[2:]
        st.setdefault("items_added", []).append(c)
        st.setdefault("items", {}).setdefault(c, {"id": "ITEM_" + c})
        out({"data": {"addProjectV2ItemById": {"item": {"id": "ITEM_" + c}}}})
    elif "updateProjectV2ItemFieldValue" in q:
        i = next(a for a in args if a.startswith("i="))[2:]
        o = next(a for a in args if a.startswith("o="))[2:]
        st.setdefault("lane_sets", []).append([i, o])
        st.setdefault("items", {}).setdefault(i[len("ITEM_"):], {"id": i})["option"] = o
        out({"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": i}}}})
    elif "... on PullRequestReviewThread{" in q:
        thread_id = next(a for a in args if a.startswith("id="))[3:]
        thread = next((t for t in st["threads"] if t["id"] == thread_id), None)
        if thread is None:
            out({"data": {"node": None}})
        else:
            offset = int(next((a[6:] for a in args if a.startswith("after=")), "0"))
            comments = thread["comments"]["nodes"]
            nodes = [dict(c, viewerDidAuthor=(c.get("author") or {}).get("login") == st.get("me", "factory-bot"))
                     for c in comments[offset:offset + 100]]
            out({"data": {"node": st.get("reply_comments_response", {"comments": {"nodes": nodes, "pageInfo": {
                "hasNextPage": len(comments) > offset + 100, "endCursor": str(offset + 100)}}})}})
    elif "... on PullRequestReview{" in q:
        if st.get("review_identity_fail"):
            out({"data": {"node": None}, "errors": [{"message": "Resource not accessible by integration"}]})
        else:
            node_id = next(a for a in args if a.startswith("id="))[3:]
            review = next((r for r in st["reviews"] if r.get("node_id", f"PRR_{r.get('id')}") == node_id), None)
            out({"data": {"node": None if review is None else {
                "viewerDidAuthor": review.get("user", {}).get("login") == st.get("me", "factory-bot")}}})
    elif "reviewThreads" in q:
        threads = json.loads(json.dumps(st["threads"]))
        for thread in threads:
            thread["comments"]["nodes"] = thread["comments"]["nodes"][:50]
            for comment in thread["comments"]["nodes"]:
                if "authorAssociation" in q:
                    comment.setdefault("authorAssociation", "COLLABORATOR")
                comment["viewerDidAuthor"] = (comment.get("author") or {}).get("login") == st.get("me", "factory-bot")
        out({"data": {"repository": {"pullRequest": {"reviewThreads": {
            "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": threads}}}}})
    elif "addPullRequestReviewThreadReply" in q:
        b = next(a for a in args if a.startswith("b="))[2:]
        t = next(a for a in args if a.startswith("t="))[2:]
        if st.pop("reply_creates_pending", False):
            st["reviews"].append({"id": 42, "state": "PENDING", "body": "",
                                  "user": {"login": st.get("me", "factory-bot")}})
        pending = next((r for r in st["reviews"] if r.get("state") == "PENDING"
                        and r.get("user", {}).get("login") == st.get("me", "factory-bot")), None)
        if pending is not None:
            pending.setdefault("replies", []).append([t, b])
        else:
            st.setdefault("replies", []).append([t, b])
            for th in st["threads"]:
                if th["id"] == t:
                    th["comments"]["nodes"].append({"body": b, "author": {"login": st.get("me", "factory-bot")}})
        if st.pop("reply_write_fail", False):
            http_error(502, "Reply Bad Gateway")
        out({"data": {"addPullRequestReviewThreadReply": {"comment": {
            "id": "PRRC_reply", "pullRequestReview": {
                "databaseId": pending["id"] if pending is not None else None,
                "state": "PENDING" if pending is not None else "COMMENTED"}}}}})
    elif "resolveReviewThread" in q:
        if st.pop("resolve_write_fail", False):
            http_error(502, "Resolve Bad Gateway")
        t = next(a for a in args if a.startswith("t="))[2:]
        for th in st["threads"]:
            if th["id"] == t:
                th["isResolved"] = True
        out({"data": {}})
elif args[0] == "api":
    path = args[1]
    method = args[args.index("-X") + 1] if "-X" in args else "GET"
    body = json.loads(stdin) if stdin.strip() else {}
    if path == "user":
        if st.get("user_fail"):
            http_error(401, "Bad credentials")
        else:
            out({"login": account["login"] if account is not None else st.get("me", "factory-bot")})
    elif path == "rate_limit":
        out({"resources": {"core": {"remaining": 0, "reset": st.get("limit_reset", 1800000000)},
                           "graphql": {"remaining": 0, "reset": st.get("limit_reset", 1800000000)}}})
    elif path.startswith("repos/") and path.count("/") == 2 and method == "GET":
        entry = repo_rows.get(path[6:].lower())
        if entry is None:
            http_error(404, "Not Found")
        out(entry)
    elif path == "repos/acme/app/issues" and method == "POST":
        out(new_issue(body["title"], body["body"], body.get("labels")))
    elif re.fullmatch(r"repos/acme/app/issues/\d+", path) and method in ("GET", "PATCH"):
        if st.get("issue_hang"):
            time.sleep(30)
        n = path.split("/")[-1]
        if method == "GET" and int(n) in st.get("issue_get_fail", []):
            http_error(500, "Server error")
        elif int(n) in st.get("deleted_issues", []):
            http_error(410, "This issue was deleted")
        elif n not in st["issues"] and int(n) not in st.get("pr_numbers", []):
            http_error(404, "Not Found")
        elif int(n) in st.get("pr_numbers", []):  # the issues API also serves pull requests
            out({"number": int(n), "state": "open", "pull_request": {"url": "x"}, "labels": []})
        elif method == "GET":
            i = st["issues"][n]
            out(dict(i, labels=[{"name": l} for l in i["labels"]]))
        elif body.get("state") == "closed" and int(n) in st.get("close_fail", []):
            token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
            message = "Forbidden " + token if st.get("echo_token_on_close") and token else "Forbidden"
            http_error(403, message)
        else:
            i = st["issues"][n]; i.update(body); out(i)
    elif re.fullmatch(r"repos/acme/app/issues/\d+/labels/[\w-]+", path) and method == "DELETE":
        n, label = path.split("/")[4], path.split("/")[-1]
        i = st["issues"].get(n)
        if int(n) in st.get("label_delete_fail", []):
            http_error(403, "Forbidden")
        elif i is None or label not in i["labels"]:
            http_error(404, "Label does not exist")
        else:
            i["labels"].remove(label); out([{"name": l} for l in i["labels"]])
    elif path.startswith("repos/acme/app/issues?") and method == "GET":
        if st.get("issues_list_fail"):
            http_error(403, "rate limit exceeded")
        else:
            q = dict(kv.split("=") for kv in path.split("?")[1].split("&"))
            since = q.get("since")
            fresh = lambda i: not since or i.get("updated_at", "9999") >= since
            want = [l for l in q.get("labels", "").split(",") if l]   # comma-separated: all must match
            items = [dict(i, labels=[{"name": l} for l in i["labels"]], state=i["state"].lower())
                     for i in st["issues"].values() if (q.get("state") == "all" or i["state"].lower() == q.get("state"))
                     and fresh(i) and all(l in i["labels"] for l in want)]
            # fx labels its PRs "factory": the issues listing returns them too (they carry a pull_request key)
            items += [{"number": n, "state": "open", "pull_request": {"url": "x"}, "labels": [{"name": "factory"}]}
                      for n in st.get("pr_numbers", []) if all(l == "factory" for l in want)]
            items.sort(key=lambda i: -i["number"])
            pp, pg = int(q.get("per_page", 30)), int(q.get("page", 1))
            out(items[(pg - 1) * pp: pg * pp])
    elif path.endswith("/dependencies/blocked_by"):
        st["deps"].append([int(path.split("/")[-3]), body["issue_id"]]); out({"ok": 1})
    elif path.endswith("/sub_issues"):
        link = [int(path.split("/")[-2]), body["sub_issue_id"]]
        if st.get("sub_issue_fail"):
            http_error(500, "Server error")
        elif link in st["subs"]:
            http_error(422, "the issue is already a sub-issue of this parent")
        elif any(s[1] == link[1] and s[0] != link[0] for s in st["subs"]) and not body.get("replace_parent"):
            http_error(422, "Validation Failed")  # a sub-issue hangs under at most one parent
        else:
            st["subs"] = [s for s in st["subs"] if s[1] != link[1]]  # replace_parent moves the link
            st["subs"].append(link); out({"ok": 1})
    elif re.fullmatch(r"repos/acme/app/rules/branches/[^/]+", path) and method == "GET":
        if st.get("branch_rules_raw_error"):
            body, stderr_msg = st["branch_rules_raw_error"]
            print(json.dumps(body))
            if stderr_msg:
                sys.stderr.write(stderr_msg + "\n")
            save()
            sys.exit(1)
        elif st.get("branch_rules_error"):
            http_error(*st["branch_rules_error"])
        elif st.get("free_private"):
            http_error(403, "Upgrade to GitHub Pro or make this repository public to enable this feature.")
        else:
            pages = st.get("branch_rules_pages", [[]])
            out(pages if "--paginate" in args and "--slurp" in args else pages[0])
    elif "/branches/" in path and path.endswith("/protection"):
        if st.get("free_private"):
            http_error(403, "Upgrade to GitHub Pro or make this repository public to enable this feature.")
        elif method == "GET":
            if st.get("protection_get_error"):
                http_error(*st["protection_get_error"])
            elif not st.get("rule"):
                http_error(404, "Branch not protected")
            else:
                out(rest_protection(st["rule"]))
        elif st.get("protection_put_error"):
            http_error(*st["protection_put_error"])
        else:
            st["protection"] = body; st["rule"] = rule_from_put(body); out(rest_protection(st["rule"]))
    elif path.endswith("/protection/required_status_checks/contexts") and method == "POST":
        if st.get("contexts_error"):
            http_error(*st["contexts_error"])
        elif not (st.get("rule") or {}).get("requiresStatusChecks"):
            http_error(404, "Required status checks not enabled")
        else:  # appends: the other checks and their apps stay
            have = [c["context"] for c in st["rule"]["requiredStatusChecks"]]
            st["rule"]["requiredStatusChecks"] += [{"context": c, "app": None} for c in body["contexts"] if c not in have]
            out([c["context"] for c in st["rule"]["requiredStatusChecks"]])
    elif path == "repos/acme/app" and method == "PATCH":
        out({})
    elif re.match(r"repos/acme/app/actions/runs\?", path):
        page = int((re.search(r"[?&]page=(\d+)", path) or [0, 1])[1])
        if st.get("runs_fail_page") == page:
            http_error(502, "Bad Gateway")
        sha = (re.search(r"[?&]head_sha=([^&]+)", path) or [0, ""])[1]
        runs = [r for r in st.get("workflow_runs", []) if not sha or r.get("head_sha", sha) == sha]
        out(st.get("runs_pages", {}).get(str(page), {"total_count": len(runs), "workflow_runs": page_of(runs, path)}))
    elif re.search(r"/commits/[^/]+/check-runs\?", path):
        page = int((re.search(r"[?&]page=(\d+)", path) or [0, 1])[1])
        if st.get("check_runs_fail_page") == page:
            http_error(502, "Bad Gateway")
        checks = st.get("check_runs", [])
        out({"total_count": len(checks), "check_runs": page_of(checks, path)})
    elif re.search(r"pulls/\d+/commits", path):
        cs = st.get("commits", [{"oid": "abc1234def5678", "messageHeadline": "feat"},
                                {"oid": "fff0000aaa1111", "messageHeadline": "fix"}])
        if st.get("commits_fail") or st.get("commits_fail_page") == int((re.search(r"[?&]page=(\d+)", path) or [0, 1])[1]):
            http_error(502, "Bad Gateway")
        else:  # GitHub lists at most 250 commits for a PR; pages honour per_page (like any REST list)
            out([{"sha": c["oid"], "commit": {"message": c["messageHeadline"] + "\n\nbody"},
                  "parents": [{"sha": s} for s in c["parents"]] if isinstance(c.get("parents"), list)
                  else [{"sha": "p"}] * c.get("parents", 1)}
                 for c in page_of(cs[:250], path, default_pp=250)])
    elif re.search(r"pulls/\d+/files", path):
        out(page_of(st.get("files", []), path, cap=3000))  # GitHub lists at most 3000 files
    elif re.search(r"pulls/\d+/reviews/\d+/comments", path) and method == "GET":
        if st.get("review_comments_fail_page") == int((re.search(r"[?&]page=(\d+)", path) or [0, 1])[1]):
            http_error(502, "Comments Bad Gateway")
        review_id = int(path.split("/")[-2])
        review = next((r for r in st["reviews"] if r.get("id") == review_id), None)
        if review is None:
            http_error(404, "Not Found")
        comments = review.get("comments", []) + [{"body": b} for _, b in review.get("replies", [])]
        out(page_of(comments, path))
    elif re.search(r"pulls/\d+/reviews/\d+/events$", path) and method == "POST":
        review_id = int(path.split("/")[-2])
        review = next((r for r in st["reviews"] if r.get("id") == review_id), None)
        if review is None:
            http_error(404, "Not Found")
        if st.get("review_submit_fail"):
            http_error(502, "Bad Gateway")
        if review.get("state") != "PENDING" or review.get("user", {}).get("login") != st.get("me", "factory-bot"):
            http_error(422, "Review is not pending for the authenticated user")
        review["state"] = {"COMMENT": "COMMENTED", "REQUEST_CHANGES": "CHANGES_REQUESTED",
                           "APPROVE": "APPROVED"}[body["event"]]
        review["event"] = body["event"]
        if "body" in body:
            review["body"] = body["body"]
        publish_review_comments(review)
        out(review)
    elif re.search(r"pulls/\d+/reviews", path) and method == "POST":
        if any(r.get("state") == "PENDING" and r.get("user", {}).get("login") == st.get("me", "factory-bot")
               for r in st["reviews"]):
            http_error(422, "User can only have one pending review per pull request")
        if body["event"] == "REQUEST_CHANGES" and st.get("own_pr"):
            http_error(422, "Can not request changes on your own pull request")
        else:
            review_id = max((r.get("id", 0) for r in st["reviews"]), default=0) + 1
            body.update(id=review_id, state={"COMMENT": "COMMENTED", "REQUEST_CHANGES": "CHANGES_REQUESTED",
                                           "APPROVE": "APPROVED"}.get(body.get("event"), "PENDING"),
                        user={"login": st.get("me", "factory-bot")})
            st["reviews"].append(body)
            if st.pop("review_post_orphan", False):  # GitHub can retain a draft after failing a submit
                body["state"] = "PENDING"
                http_error(502, "Bad Gateway")
            out(body)
            if body["state"] != "PENDING":
                publish_review_comments(body)
    elif re.search(r"pulls/\d+/reviews", path):
        if st.get("reviews_list_fail_page") == int((re.search(r"[?&]page=(\d+)", path) or [0, 1])[1]):
            http_error(502, "Bad Gateway")
        reviews = [dict(r, node_id=r.get("node_id", f"PRR_{r.get('id')}"),
                        author_association=r.get("author_association", "COLLABORATOR"))
                   for r in page_of(st["reviews"], path)]
        if st.get("reviews_omit_node_id"):
            for review in reviews:
                review.pop("node_id", None)
        out(reviews)
    elif re.search(r"pulls/\d+/comments", path) and method == "POST":
        f_ = st.get("thread_post_fail") or body.get("subject_type") == "file" and st.get("file_post_fail")
        if f_:
            http_error(f_[0], f_[1]) if isinstance(f_, (list, tuple)) else http_error(f_, "Validation Failed")
        st["comments"].append(body)
        # file-level review comments open resolvable threads, like GitHub; fx posts as the authed user
        st["threads"].append({"id": f"PRRT_{len(st['threads'])}", "isResolved": False,
                              "isOutdated": False, "path": body.get("path"), "line": body.get("line"),
                              "comments": {"nodes": [{"body": body.get("body", ""),
                                                      "author": {"login": st.get("me", "factory-bot")}}]}})
        out({"id": 2})
    elif "/compare/" in path:
        f_ = st.get("compare_fail")
        if f_:
            http_error(f_[0], f_[1])
        key = path.split("/compare/")[1].split("?")[0]
        c = (st.get("compare") or {}).get(key)
        if c is None:
            http_error(404, "Not Found")
        else:
            out({"status": c.get("status", "identical"), "files": c.get("files", [])})
    elif "/statuses/" in path and method == "POST":
        if st.get("status_post_fail"):  # GitHub refuses the status (403 limit, 422 invalid context, …)
            f_ = st["status_post_fail"]
            http_error(f_[0], f_[1]) if isinstance(f_, (list, tuple)) else http_error(f_, "Forbidden")
        st["statuses"].append(dict(body, sha=path.split("/")[-1], creator={"login": st.get("me", "factory-bot")},
                                   created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
        out({})
    elif re.fullmatch(r"repos/acme/app/commits/[0-9a-z]+(\?.*)?", path):
        if st.get("detail_fail"):
            http_error(502, "Bad Gateway")
        else:  # files paginate (300 per page by default), at most 3000 in all
            fs = st.get("commit_files", {}).get(path.split("/")[-1].split("?")[0], [])
            out({"files": page_of(fs, path, default_pp=300, cap=3000)})
    elif re.search(r"commits/[^/]+/status(\?.*)?$", path):
        st["status_gets"] = st.get("status_gets", 0) + 1  # the tests count status reads (carry probe cost)
        if st.get("status_fail"):
            http_error(502, "Bad Gateway")
        else:  # the combined status: latest per context, PAGED (30 by default, 100 per page max)
            sha = path.split("?")[0].split("/")[-2]
            latest = {}
            for x in st["statuses"]:
                if x.get("sha") == sha:
                    latest[x["context"]] = x
            sts = [{"context": c, "state": x["state"], "description": x.get("description"),
                    "creator": x.get("creator"), "created_at": x.get("created_at")} for c, x in latest.items()]
            pp = int((re.search(r"per_page=(\d+)", path) or [0, 30])[1])
            out({"statuses": page_of(sts, path, default_pp=pp if 0 < pp <= 100 else 100),
                 "total_count": len(sts)})
    elif re.search(r"issues/\d+/comments", path) and method == "POST":
        n = re.search(r"issues/(\d+)/comments", path).group(1)
        if st.get("comment_post_fail") or int(n) in st.get("comment_fail_issues", []):
            http_error(502, "Bad Gateway")
        cid = 500 + len(st.setdefault("issue_comments", []))
        st["issue_comments"].append({"id": cid, "issue": n, "body": body["body"],
                                     "author_association": "COLLABORATOR",  # fx posts as the authenticated user
                                     "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                     "user": {"login": st.get("me", "factory-bot")}}); out({"id": cid})
    elif re.search(r"issues/\d+/comments", path):
        n = re.search(r"issues/(\d+)/comments", path).group(1)
        if st.get("comments_fail"):
            http_error(502, "Bad Gateway")
        else:
            allc = [dict(c, author_association=c.get("author_association", "COLLABORATOR"))
                    for c in st.get("issue_comments", []) if c["issue"] == n]
            pp = int((re.search(r"per_page=(\d+)", path) or [0, 100])[1]); pg = int((re.search(r"[?&]page=(\d+)", path) or [0, 1])[1])
            out(allc[(pg - 1) * pp:pg * pp])
    elif re.search(r"issues/comments/\d+", path) and method == "PATCH":
        cid = int(path.split("/")[-1])
        hit = [c for c in st.get("issue_comments", []) if c["id"] == cid]
        if not hit:
            http_error(404, "Not Found")  # a deleted comment, like GitHub
        for c in hit:
            c["body"] = body["body"]
        out({"id": cid})
    elif re.match(r"repos/[^/]+/[^/]+/(git/trees|contents)/", path):
        full = "/".join(path.split("/")[1:3])
        r_ = st.get("repos", {}).get(full)
        if r_ is None or r_.get("denied"):
            http_error(403 if r_ else 404, "Forbidden" if r_ else "Not Found")
        else:
            m_ = re.search(r"[?&]ref=([^&]+)", path)
            ref = path.split("/git/trees/")[1].split("?")[0] if "/git/trees/" in path else (m_.group(1) if m_ else None)
            files = (r_.get("refs") or {}).get(ref, r_["files"])
            if "/git/trees/" in path:
                def entry(p, v):
                    b = raw_bytes(v)
                    return {"path": p, "type": "blob", "size": len(b),
                            "mode": "120000" if isinstance(v, dict) and "symlink" in v else "100644",
                            "sha": hashlib.sha1(b"blob %d\0" % len(b) + b).hexdigest()}
                out({"truncated": bool(r_.get("truncated")), "tree": [entry(p, v) for p, v in files.items()]})
            else:
                fp = path.split("/contents/", 1)[1].split("?")[0]
                v = files.get(fp)
                if v is None:
                    http_error(404, "Not Found")
                elif isinstance(v, dict) and "symlink" in v:
                    out({"type": "symlink", "target": v["symlink"], "path": fp})
                elif isinstance(v, dict) and v.get("encoding") == "none":  # files over 1 MB
                    out({"type": "file", "encoding": "none", "content": "", "path": fp})
                else:
                    out({"type": "file", "encoding": "base64", "content": base64.b64encode(raw_bytes(v)).decode()})
    else:
        sys.stderr.write(f"fake gh: unhandled api {path} {method}\n"); rc = 1
else:
    sys.stderr.write(f"fake gh: unhandled {args}\n"); rc = 1
save()
sys.exit(rc)
