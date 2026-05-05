import json
import os
import re
import sys
from datetime import date, datetime, timezone

import requests
from dotenv import load_dotenv

load_dotenv()

GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
GITHUB_OWNER = os.environ["GITHUB_OWNER"]
GITHUB_REPO = os.environ["GITHUB_REPO"]
GITHUB_REPO_FRONTEND = os.environ["GITHUB_REPO_FRONTEND"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]
NOTION_MEETINGS_DB = os.environ["NOTION_MEETINGS_DB"]
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
SLACK_BOT_TOKEN = os.environ["SLACK_BOT_TOKEN"]
SLACK_CHANNEL_ID = os.environ["SLACK_CHANNEL_ID"]
LINEAR_API_KEY = os.environ["LINEAR_API_KEY"]

MW_INITIATIVE_ID = "74984c78-8e02-4e2f-9589-e12a92ccebd5"

LINEAR_ISSUE_RE = re.compile(r"\b([A-Z]+-\d+)\b")

MW_KEYWORDS = ["mattioli", "iress", "xplan", "morningstar", "pension lab", "pgm", "risk profile", "fact find"]


# --- GitHub ---

def fetch_merged_prs_since(owner, repo, since_date):
    """Fetch all PRs merged on or after since_date (YYYY-MM-DD)."""
    url = f"https://api.github.com/repos/{owner}/{repo}/pulls"
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}
    params = {"state": "closed", "sort": "updated", "direction": "desc", "per_page": 100}
    prs = []
    while url:
        resp = requests.get(url, headers=headers, params=params)
        resp.raise_for_status()
        page = resp.json()
        for pr in page:
            merged_at = pr.get("merged_at")
            if not merged_at:
                continue
            if merged_at[:10] < since_date:
                # PRs are sorted by updated desc; once merged_at is before since_date we can stop
                return prs
            prs.append(pr)
        url = resp.links.get("next", {}).get("url")
        params = {}
    return prs


def is_mw_pr(pr, mw_identifiers):
    text = f"{pr.get('title', '')} {pr.get('body', '') or ''}".lower()
    ids = {m.upper() for m in LINEAR_ISSUE_RE.findall(text)}
    if ids & mw_identifiers:
        return True
    return any(kw in text for kw in MW_KEYWORDS)


def format_pr(pr, repo_name):
    number = pr["number"]
    title = pr["title"]
    merged_at = pr["merged_at"][:10]
    author = pr["user"]["login"]
    body = (pr.get("body") or "").strip()
    # Truncate long bodies
    if len(body) > 600:
        body = body[:600] + "…"
    lines = [f"[{repo_name}] PR #{number} ({merged_at}) {author}: {title}"]
    if body:
        lines.append(f"  {body}")
    return "\n".join(lines)


# --- Linear ---

def fetch_mw_linear_identifiers():
    headers = {"Authorization": LINEAR_API_KEY, "Content-Type": "application/json"}

    initiative_query = """
    query($initiativeId: String!) {
        initiative(id: $initiativeId) {
            projects { nodes { id name } }
        }
    }
    """
    resp = requests.post(
        "https://api.linear.app/graphql",
        headers=headers,
        json={"query": initiative_query, "variables": {"initiativeId": MW_INITIATIVE_ID}},
    )
    resp.raise_for_status()
    projects = resp.json()["data"]["initiative"]["projects"]["nodes"]
    print(f"MW initiative has {len(projects)} project(s): {[p['name'] for p in projects]}")

    issues_query = """
    query($projectId: String!, $cursor: String) {
        project(id: $projectId) {
            issues(first: 250, after: $cursor) {
                nodes { identifier }
                pageInfo { hasNextPage endCursor }
            }
        }
    }
    """
    identifiers = set()
    for project in projects:
        cursor = None
        while True:
            resp = requests.post(
                "https://api.linear.app/graphql",
                headers=headers,
                json={"query": issues_query, "variables": {"projectId": project["id"], "cursor": cursor}},
            )
            resp.raise_for_status()
            data = resp.json()["data"]["project"]["issues"]
            for issue in data["nodes"]:
                identifiers.add(issue["identifier"].upper())
            if not data["pageInfo"]["hasNextPage"]:
                break
            cursor = data["pageInfo"]["endCursor"]
    return identifiers


# --- Notion ---

def notion_headers():
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }


def fetch_mw_meetings(limit=2):
    url = f"https://api.notion.com/v1/databases/{NOTION_MEETINGS_DB}/query"
    payload = {
        "filter": {
            "and": [
                {"property": "Meeting Title", "title": {"contains": "Mattioli"}},
                {"property": "Meeting Type", "select": {"equals": "Working Group"}},
            ]
        },
        "sorts": [{"property": "Date", "direction": "descending"}],
        "page_size": limit,
    }
    resp = requests.post(url, headers=notion_headers(), json=payload)
    resp.raise_for_status()
    return resp.json().get("results", [])


def get_page_blocks(page_id):
    url = f"https://api.notion.com/v1/blocks/{page_id}/children"
    params = {"page_size": 100}
    blocks = []
    while url:
        resp = requests.get(url, headers=notion_headers(), params=params)
        resp.raise_for_status()
        data = resp.json()
        blocks.extend(data.get("results", []))
        url = data.get("next_cursor") and f"https://api.notion.com/v1/blocks/{page_id}/children?start_cursor={data['next_cursor']}"
        params = {}
    return blocks


def extract_rich_text(rich_text_list):
    return "".join(rt.get("plain_text", "") for rt in rich_text_list)


def blocks_to_transcript(blocks):
    """Flatten all block text into a single readable transcript."""
    lines = []
    for block in blocks:
        btype = block.get("type", "")
        content = block.get(btype, {})
        text = extract_rich_text(content.get("rich_text", [])).strip()
        if text:
            lines.append(text)
    return "\n\n".join(lines)


def format_meeting_context(meeting):
    props = meeting.get("properties", {})
    title = extract_rich_text(props.get("Meeting Title", {}).get("title", []))
    meeting_date = (props.get("Date", {}).get("date") or {}).get("start", "Unknown date")
    blocks = get_page_blocks(meeting["id"])
    transcript = blocks_to_transcript(blocks)
    return f"Meeting: {title} ({meeting_date})\n\n{transcript}"


def get_meeting_date(meeting):
    props = meeting.get("properties", {})
    return (props.get("Date", {}).get("date") or {}).get("start")


# --- Anthropic ---

def call_anthropic(prompt):
    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": "claude-sonnet-4-20250514",
            "max_tokens": 2048,
            "messages": [{"role": "user", "content": prompt}],
        },
    )
    resp.raise_for_status()
    return resp.json()["content"][0]["text"]


# --- Slack ---

LAST_POST_FILE = os.path.join(os.path.dirname(__file__), ".last_slack_post.json")


def post_to_slack(text):
    resp = requests.post(
        "https://slack.com/api/chat.postMessage",
        headers={"Authorization": f"Bearer {SLACK_BOT_TOKEN}", "Content-Type": "application/json"},
        json={"channel": SLACK_CHANNEL_ID, "text": text},
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Slack error: {data.get('error')}")
    ts = data.get("ts")
    channel = data.get("channel", SLACK_CHANNEL_ID)
    with open(LAST_POST_FILE, "w") as f:
        json.dump({"channel": channel, "ts": ts}, f)
    print(f"Message ts saved: {ts}")


def delete_last_post():
    if not os.path.exists(LAST_POST_FILE):
        print("No saved post found.")
        sys.exit(1)
    with open(LAST_POST_FILE) as f:
        saved = json.load(f)
    resp = requests.post(
        "https://slack.com/api/chat.delete",
        headers={"Authorization": f"Bearer {SLACK_BOT_TOKEN}", "Content-Type": "application/json"},
        json={"channel": saved["channel"], "ts": saved["ts"]},
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Slack delete error: {data.get('error')}")
    os.remove(LAST_POST_FILE)
    print("Message deleted.")


# --- Main ---

def main():
    print("Fetching Mattioli Woods working group meetings from Notion...")
    meetings = fetch_mw_meetings(limit=2)
    if not meetings:
        print("No MW working group meetings found. Exiting.")
        sys.exit(1)

    since_date = get_meeting_date(meetings[0])
    if not since_date:
        print("Could not determine meeting date. Exiting.")
        sys.exit(1)

    print("Fetching MW issue identifiers from Linear...")
    mw_identifiers = fetch_mw_linear_identifiers()
    print(f"Found {len(mw_identifiers)} MW issues in Linear.")

    print(f"Fetching merged PRs since {since_date}...")
    backend_prs = fetch_merged_prs_since(GITHUB_OWNER, GITHUB_REPO, since_date)
    frontend_prs = fetch_merged_prs_since(GITHUB_OWNER, GITHUB_REPO_FRONTEND, since_date)

    all_prs = backend_prs + frontend_prs
    mw_prs = [pr for pr in all_prs if is_mw_pr(pr, mw_identifiers)]

    print(f"Total merged PRs: {len(all_prs)} ({len(backend_prs)} backend, {len(frontend_prs)} frontend)")
    print(f"MW-related PRs: {len(mw_prs)}")

    pr_lines = []
    for pr in mw_prs:
        repo_name = GITHUB_REPO if pr in backend_prs else GITHUB_REPO_FRONTEND
        pr_lines.append(format_pr(pr, repo_name))

    prs_text = "\n\n".join(pr_lines) if pr_lines else "No MW-related PRs found."

    print("Extracting meeting context from Notion...")
    meeting_contexts = [format_meeting_context(m) for m in meetings]
    meetings_text = "\n\n---\n\n".join(meeting_contexts)

    if "--dry-run" in sys.argv:
        print("\n" + "─" * 60)
        print("DEBUG: MW PRs")
        print("─" * 60)
        print(prs_text)
        print("\n" + "─" * 60)
        print("DEBUG: MEETING TRANSCRIPTS")
        print("─" * 60)
        print(meetings_text[:3000] + ("…" if len(meetings_text) > 3000 else ""))
        print("─" * 60 + "\n")

    today = date.today().isoformat()
    prompt = f"""You are preparing a pre-call briefing for a CTO about to join a Mattioli Woods (MW) working group call.

Today: {today}. PR window: since {since_date}.

--- MEETING TRANSCRIPTS ---
{meetings_text}

--- MW-RELATED PULL REQUESTS SINCE LAST MEETING ---
{prs_text}

The meeting transcripts are raw — extract what's relevant yourself. Look for: things Otto (our company) committed to doing, action items, open questions, unresolved decisions, and anything MW asked for.

Produce a briefing in exactly this structure, using Slack formatting only (*bold* for headers, • for bullets, numbers for lists). No markdown other than Slack markdown (no **, no #). Keep it scannable — read in 2 minutes, not studied.

*Summary*
2-3 sentences. Stick strictly to facts: what Otto has been focused on since the last meeting (based on the PRs), and what today's call needs to cover (based on open questions and decisions). No sentiment, no mood, no speculation.

*Actions from last meeting*
A short list of actions that were agreed or committed to in the previous meeting — things Otto (our company) committed to delivering, things MW asked for, or follow-ups that were explicitly flagged from either side. Label each item with (Otto) or (MW) to show who owns it. Mark each as done (if there's a matching PR or evidence it was completed) or outstanding. Omit this section if no clear actions were identified.

*Call agenda*
A numbered list of things to cover today, drawn from open questions and any unresolved or pending decisions across both meetings. Order by importance. Be specific — frame each as something to get an answer or decision on, not a vague topic.

*Technical progress*
What has actually shipped or been worked on, based on the PRs. One concise plain-English line per item. Maximum 5 items. No jargon, no waffle.

*Watch points*
Risks, blockers, or anything that could erode client trust if not addressed. Bullets only. Only include real concerns — omit this section entirely if there are none."""

    print("Generating briefing via Anthropic API...")
    briefing = call_anthropic(prompt)

    header = f"*MW Weekly Brief — {today}*\n\n"

    full_message = header + briefing

    if "--dry-run" in sys.argv:
        output_path = os.path.expanduser("~/Desktop/mw_briefing_draft.txt")
        with open(output_path, "w") as f:
            f.write(full_message)
        print(f"Draft saved to {output_path}")
    else:
        print("Posting to Slack...")
        post_to_slack(full_message)
        print("Done.")


if __name__ == "__main__":
    if "--delete-last" in sys.argv:
        delete_last_post()
    else:
        main()
