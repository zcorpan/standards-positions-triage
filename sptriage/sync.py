"""Fetch and cache GitHub issues, project fields, labels, and people lists."""

import json
import sys
import time
from datetime import datetime, timedelta, timezone

from . import config, gh
from .http import cached

DAY = 86400

ISSUE_FIELDS = """
  number title body state stateReason createdAt updatedAt closedAt lastEditedAt locked activeLockReason
  author { login }
  labels(first:40) { nodes { name } }
  assignees(first:10) { nodes { login } }
  participants(first:60) { nodes { login } }
  projectItems(first:5) { nodes { id project { number } fieldValueByName(name:"Status") {
    ... on ProjectV2ItemFieldSingleSelectValue { name } } } }
  comments(last:10) { totalCount nodes { author { login } createdAt lastEditedAt body url
    isMinimized minimizedReason } }
"""

ISSUES_QUERY = """
query($owner:String!, $name:String!, $cursor:String, $since:DateTime) {
  %s
  repository(owner:$owner, name:$name) {
    issues(first:50, after:$cursor, filterBy:{since:$since}, orderBy:{field:UPDATED_AT, direction:ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes { %s }
    }
  }
}
""" % ("%s", ISSUE_FIELDS)

ISSUE_QUERY = """
query($owner:String!, $name:String!, $number:Int!) {
  %s
  repository(owner:$owner, name:$name) { issue(number:$number) { %s } }
}
""" % ("%s", ISSUE_FIELDS)

# Without project access GitHub returns null project items rather than an error, which would look like
# every issue having left project 262.
_PROJECT_CHECK = "visible: organization(login:$owner) { projectV2(number:%d) { id } }" % config.PROJECT_NUMBER
ISSUES_QUERY %= _PROJECT_CHECK
ISSUE_QUERY %= _PROJECT_CHECK


def _issue_query(query, **variables):
    data = gh.graphql(query, owner=config.OWNER, name=config.NAME, **variables)
    if not (data.get("visible") or {}).get("projectV2"):
        raise gh.GhError(f"can't see project {config.PROJECT_NUMBER}: the token needs read access to "
                         f"{config.OWNER}'s projects (a classic token with read:project)")
    return data


def _issues_path():
    return config.cache_dir() / "issues.json"


def load_issues():
    path = _issues_path()
    if not path.exists():
        raise SystemExit("No issue cache; run `python3 -m sptriage sync` first.")
    with open(path) as f:
        return {int(k): v for k, v in json.load(f)["issues"].items()}


LOCK_REASONS = {"OFF_TOPIC": "off-topic", "TOO_HEATED": "too heated", "RESOLVED": "resolved", "SPAM": "spam"}


def _flatten(node):
    items = [
        {"id": i["id"], "status": (i.get("fieldValueByName") or {}).get("name")}
        for i in node["projectItems"]["nodes"]
        if i and (i.get("project") or {}).get("number") == config.PROJECT_NUMBER  # null: a project the token can't see
    ]
    return {
        "number": node["number"],
        "title": node["title"],
        "body": node["body"] or "",
        "body_edited": node.get("lastEditedAt"),
        "state": node["state"],
        "state_reason": node["stateReason"],
        "created": node["createdAt"],
        "updated": node["updatedAt"],
        "closed": node["closedAt"],
        "lock": LOCK_REASONS.get(node["activeLockReason"], "") if node["locked"] else None,
        "author": (node["author"] or {}).get("login"),
        "labels": [l["name"] for l in node["labels"]["nodes"]],
        "assignees": [a["login"] for a in node["assignees"]["nodes"]],
        "participants": [p["login"] for p in node["participants"]["nodes"]],
        "project_item": items[0]["id"] if items else None,
        "status": items[0]["status"] if items else None,
        "comment_count": node["comments"]["totalCount"],
        "comments": [
            {"author": (c["author"] or {}).get("login"), "at": c["createdAt"], "body": c["body"], "url": c["url"],
             "edited": c.get("lastEditedAt"), "minimized": (c.get("minimizedReason") or "hidden") if c.get("isMinimized") else None}
            for c in node["comments"]["nodes"]
        ],
    }


def sync_issues(full=False, log=print):
    path = _issues_path()
    store = {"synced_at": None, "issues": {}}
    if path.exists() and not full:
        with open(path) as f:
            store = json.load(f)
    since = store["synced_at"]
    started = datetime.now(timezone.utc)
    if since:
        # small overlap for clock skew
        since = (datetime.fromisoformat(since) - timedelta(minutes=5)).isoformat()
    cursor, n, t0 = None, 0, time.time()
    while True:
        data = _issue_query(ISSUES_QUERY, cursor=cursor, since=since)
        conn = data["repository"]["issues"]
        for node in conn["nodes"]:
            store["issues"][str(node["number"])] = _flatten(node)
            n += 1
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor = conn["pageInfo"]["endCursor"]
    store["synced_at"] = started.isoformat()
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(store, f)
    tmp.replace(path)
    log(f"synced {n} issue(s) in {time.time() - t0:.1f}s ({len(store['issues'])} cached)")
    return store


def refresh_issue(number):
    """Re-fetch one issue into the cache (used before writing a dossier or applying a plan)."""
    node = _issue_query(ISSUE_QUERY, number=number)["repository"]["issue"]
    issue = _flatten(node)
    path = _issues_path()
    if path.exists():
        with open(path) as f:
            store = json.load(f)
        store["issues"][str(number)] = issue
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(store, f)
        tmp.replace(path)
    return issue


PROJECT_QUERY = """
query($owner:String!, $number:Int!) {
  organization(login:$owner) { projectV2(number:$number) { id
    field(name:"Status") { ... on ProjectV2SingleSelectField { id options { id name } } } } }
}
"""


def project_meta():
    def fetch():
        p = gh.graphql(PROJECT_QUERY, owner=config.OWNER, number=config.PROJECT_NUMBER)["organization"]["projectV2"]
        return {
            "project_id": p["id"],
            "status_field": p["field"]["id"],
            "options": {o["name"]: o["id"] for o in p["field"]["options"]},
        }

    return cached("project", DAY, fetch)


def repo_labels():
    def fetch():
        data = gh.api(f"repos/{config.REPO}/labels?per_page=100", paginate=True)
        return {l["name"]: {"color": l["color"], "description": l.get("description") or ""} for l in data}

    return cached("labels", DAY, fetch)


PEOPLE = "gh-people"
PEOPLE_WARN_AGE = 30 * DAY
_OLD_PEOPLE = ("assignable", "team", "leads", "org-members", "viewer")
_people = None


def refresh_people(log=print):
    """Fetch the lists that need more than public read (team and private org members) and write them
    all at once to `.cache/gh-people.json`. Run with a login that has `read:org`; any failed or empty
    fetch aborts without writing."""
    me = gh.viewer()

    def logins(path):
        data = gh.api(f"{path}?per_page=100", paginate=True)
        out = sorted({u["login"] for u in data or []})
        if not out:
            raise SystemExit(f"`{path}` came back empty; not writing the people cache. Does this login have read:org?")
        return out

    people = {
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
        "viewer": me,
        "assignable": logins(f"repos/{config.REPO}/assignees"),
        "team": logins(f"orgs/{config.OWNER}/teams/{config.CONTRIBUTOR_TEAM}/members"),
        "leads": logins(f"orgs/{config.OWNER}/teams/{config.LEADS_TEAM}/members"),
        "org_members": logins(f"orgs/{config.OWNER}/members"),
    }
    people["team_role"] = (gh.api(f"orgs/{config.OWNER}/teams/{config.CONTRIBUTOR_TEAM}/memberships/{me}")["role"]
                           if me in people["team"] else None)
    path = config.cache_dir() / f"{PEOPLE}.json"
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(people, f)
    tmp.replace(path)
    for name in _OLD_PEOPLE:
        (config.cache_dir() / f"{name}.json").unlink(missing_ok=True)
    global _people
    _people = people
    log(f"people cache: {len(people['assignable'])} assignable, {len(people['team'])} {config.CONTRIBUTOR_TEAM}, "
        f"{len(people['leads'])} leads, {len(people['org_members'])} org members (as {me})")
    return people


def people_age():
    """Days since `sync --people`, or None when there's no people cache."""
    path = config.cache_dir() / f"{PEOPLE}.json"
    if not path.exists():
        return None
    with open(path) as f:
        at = datetime.fromisoformat(json.load(f)["refreshed_at"])
    return (datetime.now(timezone.utc) - at).total_seconds() / DAY


def people():
    """The people cache written by `sync --people`. Never refetched here: a public-read token would get
    partial lists."""
    global _people
    if _people is None:
        path = config.cache_dir() / f"{PEOPLE}.json"
        if not path.exists():
            raise SystemExit(f"No people cache ({path}). Run `python3 -m sptriage sync --people` "
                             "in your own terminal, logged in to gh with read:org.")
        with open(path) as f:
            _people = json.load(f)
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(_people["refreshed_at"])).total_seconds() / DAY
        if age > PEOPLE_WARN_AGE / DAY:
            print(f"warning: people cache is {age:.0f} days old; run `python3 -m sptriage sync --people` "
                  "with your full gh login.", file=sys.stderr)
    return _people


def assignable():
    return set(people()["assignable"])


def contributor_team():
    return set(people()["team"])


def leads_team():
    return set(people()["leads"])


def viewer():
    """The login that ran `sync --people` (you)."""
    return people()["viewer"]


def team_role():
    """Your role in the contributor team ("maintainer", "member") or None."""
    return people()["team_role"]


def org_members():
    """Logins in the mozilla GitHub org, including private members visible to a member caller."""
    return set(people()["org_members"])


def locked():
    """{issue number (str): lock reason or ""} for locked issues, from the issue cache (locking bumps updatedAt,
    so incremental syncs see it). Search can't do this: fine-grained tokens can't search, even public repos."""
    issues = load_issues()
    if any("lock" not in i for i in issues.values()):
        raise gh.GhError("issue cache predates lock state; run `python3 -m sptriage sync --full` once")
    return {str(n): i["lock"] for n, i in issues.items() if i["lock"] is not None}


def timeline(number, ttl=3600):
    """Assignment and label events for one issue."""

    def fetch():
        events = gh.api(f"repos/{config.REPO}/issues/{number}/timeline?per_page=100", paginate=True) or []
        keep = []
        for e in events:
            ev = e.get("event")
            if ev in ("assigned", "unassigned"):
                keep.append({"event": ev, "at": e["created_at"], "login": e["assignee"]["login"], "by": (e.get("actor") or {}).get("login")})
            elif ev in ("labeled", "unlabeled"):
                keep.append({"event": ev, "at": e["created_at"], "label": e["label"]["name"], "by": (e.get("actor") or {}).get("login")})
            elif ev in ("renamed", "closed", "reopened", "cross-referenced"):
                item = {"event": ev, "at": e.get("created_at"), "by": (e.get("actor") or {}).get("login")}
                if ev == "cross-referenced":
                    src = (e.get("source") or {}).get("issue") or {}
                    item["ref"] = src.get("html_url")
                    if src.get("pull_request") and src.get("state") == "open":
                        item["open_pr"] = src.get("title") or ""
                keep.append(item)
        return keep

    (config.cache_dir() / "timeline").mkdir(exist_ok=True)
    return cached(f"timeline/{number}", ttl, fetch)
