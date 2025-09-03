#!/usr/bin/env python3
"""
Fetch and rank ALL open GitHub issues across *every* repository in an organization,
including comment counts and emoji reaction counts, then export a ranked CSV.
"""
import os, sys, time, math, json, argparse, csv, re

def dbg(enabled, *args):
    if enabled:
        print(*args, file=sys.stderr)
from datetime import datetime
from typing import Dict, Any, List, Tuple
import requests
from openai import OpenAI

GITHUB_API_URL = "https://api.github.com/graphql"

REACTION_WEIGHTS = {
    "THUMBS_UP": 3.0,
    "ROCKET": 2.0,
    "HOORAY": 2.0,
    "EYES": 1.0,
    "HEART": 1.0,
    "LAUGH": 0.5,
    "CONFUSED": -0.25,
    "THUMBS_DOWN": -1.0,
}

# CORE_REPOS = {
#    "temporal", "sdk-core", "sdk-go", "sdk-java", "sdk-typescript", "sdk-python",
#    "api", "api-go", "cli", "server", "web", "ui", "tctl", "temporalite"
#}

# CORE_REPOS = {
#    "features", "temporal", "sdk-core", "sdk-go", "sdk-java", "sdk-typescript", "sdk-python",
#    "api", "api-go", "cli", "server", "web", "ui", "tctl", "temporalite"
# }

CORE_REPOS = {
    "features"
}

CAPABILITY_PATTERNS = {
    "snapshot_or_continue_as_new_inherit": r"(snapshot|continue-?as-?new).*(inherit|carry).*?(activities|child|children|signals?|updates?|inbox)",
    "w2w_update": r"workflow[- ]to[- ]workflow.*update|update.*workflow.*workflow",
    "w2w_signal_update_with_start": r"(signalWithStart|updateWithStart|signal with start|update with start)",
    "wait_for_state_plus_nexus": r"wait.*workflow.*state.*(nexus|operation)",
    "schedules_actions_activities_nexus": r"(schedule|schedules).*(activity|activities|nexus|operation)",
    "create_schedules_from_workflows": r"create.*schedule.*from.*workflow|workflow.*create.*schedule",
    "history_optimization_skip_replay_data": r"(history|event).*optim(ize|isation).*(replay|inputs?|logs?)",
    "store_query_results_on_completion": r"(store|persist).*query.*(completion|complete).*metadata",
    "soft_workflow_timeout_cancel": r"(soft).*timeout.*cancel|cancel.*on.*timeout",
    "external_workflow_handle_wait": r"(external).*workflow.*(handle|reference).*(wait|await).*completion",
    "start_children_without_wait": r"(start|spawn).*child(workflow|ren).*(without|no).*wait",
    "separate_uniqueness_vs_retention": r"(uniqueness|id uniqueness).*separate.*retention",
    "unlimited_retention_cloud": r"(unlimited|very large|infinite).*retention.*cloud",
    "remove_workflow_lock_cloud": r"(cloud).*(remove|no).*workflow.*lock|pipeline|pipelining",
    "unify_activity_and_local_activity_flush": r"(unif(y|ication)).*local.*activity|workflow.*flush",
    "change_workflow_owner": r"(change|transfer).*workflow.*owner",
    "update_handlers_across_can": r"(update|operation).*handler.*(continue[- ]as[- ]new|CAN)",
    "activity_retry_on_worker_crash_no_timeout": r"(activity|activities).*retry.*worker.*crash.*without.*timeout",
}
CAPABILITY_BOOST = 6.0

def gql(token: str, query: str, variables: Dict[str, Any], verbose: bool=False) -> Dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {"query": query, "variables": variables}
    r = requests.post(GITHUB_API_URL, headers=headers, json=payload, timeout=60)
    if verbose:
        print(f"GraphQL status: {r.status_code}", file=sys.stderr)
        if r.status_code != 200:
            print(r.text[:500], file=sys.stderr)
    r.raise_for_status()
    data = r.json()
    if "errors" in data:
        raise RuntimeError(f"GraphQL error: {data['errors']}")
    return data["data"]


def rest_list_repos(token: str, org: str, only_public: bool=True, include_archived: bool=False, max_repos: int=None, verbose: bool=False):  # fallback to unauth on 403
    """
    Use REST v3 to list repositories (more reliable than GraphQL for some tokens).
    Returns a list of repo names.
    """
    import requests
    repos = []
    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "temporal-issues-crawler"
    })
    type_param = "public" if only_public else "all"
    url = f"https://api.github.com/orgs/{org}/repos?per_page=100&type={type_param}&sort=full_name&direction=asc"
    unauth_fallback_used = False
    while url:
        r = session.get(url, timeout=60)
        if verbose:
            print(f"[REST] GET {url} -> {r.status_code}", file=sys.stderr)
        if r.status_code == 403:
            # If we are allowed to list public repos unauthenticated, fall back
            if only_public and not unauth_fallback_used:
                if verbose:
                    try:
                        print(f"[REST] 403 payload: {r.text[:500]}", file=sys.stderr)
                        print("[REST] Falling back to UNAUTHENTICATED public repo listing", file=sys.stderr)
                    except Exception:
                        pass
                # Create a new session without Authorization
                session_noauth = requests.Session()
                session_noauth.headers.update({
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "User-Agent": "temporal-issues-crawler"
                })
                # switch URL to type=public to be explicit
                url = f"https://api.github.com/orgs/{org}/repos?per_page=100&type=public&sort=full_name&direction=asc"
                session = session_noauth
                unauth_fallback_used = True
                continue
            else:
                r.raise_for_status()
        r.raise_for_status()
        arr = r.json()
        for repo in arr:
            if repo.get("fork"):
                continue
            if (not include_archived) and repo.get("archived"):
                continue
            name = repo.get("name")
            if name:
                repos.append(name)
                if max_repos and len(repos) >= max_repos:
                    break
        if max_repos and len(repos) >= max_repos:
            break
        # pagination via Link header
        next_url = None
        if "link" in r.headers:
            links = r.headers["link"].split(",")
            for link in links:
                parts = link.split(";")
                if len(parts) >= 2 and 'rel="next"' in parts[1]:
                    next_url = parts[0].strip()[1:-1]
                    break
        url = next_url
    return repos

# FIX: use ALIASES so GitHub GraphQL doesn't see argument conflicts on 'repositories'
ORG_REPOS_Q = """
query($org:String!, $cursor:String, $onlyPublic:Boolean!) {
  rateLimit { remaining resetAt cost nodeCount }
  organization(login: $org) {
    reposPublic: repositories(first: 100, after: $cursor, isFork: false, privacy: PUBLIC) @include(if: $onlyPublic) {
      nodes { name isArchived isDisabled }
      pageInfo { hasNextPage endCursor }
      totalCount
    }
    reposAll: repositories(first: 100, after: $cursor, isFork: false) @skip(if: $onlyPublic) {
      nodes { name isArchived isDisabled isPrivate }
      pageInfo { hasNextPage endCursor }
      totalCount
    }
  }
}
"""

ISSUES_Q = """
query($owner:String!, $name:String!, $cursor:String) {
  rateLimit { remaining resetAt cost nodeCount }
  repository(owner:$owner, name:$name) {
    issues(first: 100, after:$cursor, states:OPEN, orderBy:{field:UPDATED_AT, direction:DESC}) {
      nodes {
        number title url createdAt updatedAt
        author { login }
        labels(first: 20) { nodes { name } }
        comments { totalCount }
        bodyText
        reactions(content: THUMBS_UP) { totalCount }
        r_thumbsDown: reactions(content: THUMBS_DOWN) { totalCount }
        r_rocket: reactions(content: ROCKET) { totalCount }
        r_hooray: reactions(content: HOORAY) { totalCount }
        r_eyes: reactions(content: EYES) { totalCount }
        r_heart: reactions(content: HEART) { totalCount }
        r_laugh: reactions(content: LAUGH) { totalCount }
        r_confused: reactions(content: CONFUSED) { totalCount }
      }
      pageInfo { hasNextPage endCursor }
      totalCount
    }
  }
}
"""

COMMENTS_Q = """
query($owner:String!, $name:String!, $number:Int!, $cursor:String) {
  rateLimit { remaining resetAt cost }
  repository(owner:$owner, name:$name) {
    issue(number:$number) {
      comments(first: 100, after:$cursor) {
        nodes {
          author { login }
          createdAt
          bodyText
          reactions(content: THUMBS_UP) { totalCount }
          r_thumbsDown: reactions(content: THUMBS_DOWN) { totalCount }
          r_rocket: reactions(content: ROCKET) { totalCount }
          r_hooray: reactions(content: HOORAY) { totalCount }
          r_eyes: reactions(content: EYES) { totalCount }
          r_heart: reactions(content: HEART) { totalCount }
          r_laugh: reactions(content: LAUGH) { totalCount }
          r_confused: reactions(content: CONFUSED) { totalCount }
        }
        pageInfo { hasNextPage endCursor }
        totalCount
      }
    }
  }
}
"""

def wait_if_needed(limit_info: dict, verbose: bool=False):
    remaining = limit_info.get("remaining", 1)
    reset_at = limit_info.get("resetAt")
    if remaining < 50 and reset_at:
        reset_ts = datetime.fromisoformat(reset_at.replace('Z','+00:00')).timestamp()
        now = time.time()
        sleep_s = max(0, int(reset_ts - now) + 5)
        if verbose:
            print(f"[rate-limit] remaining={remaining}, sleeping {sleep_s}s until reset", file=sys.stderr)
        if sleep_s > 0:
            time.sleep(min(sleep_s, 120))

def normalize(s: str) -> str:
    return re.sub(r"\s+", " ", (s or '')).strip()

def detect_capability_boost(title: str, body: str, labels: List[str]):
    hits = []
    hay = " ".join([title or "", body or "", " ".join(labels or [])]).lower()
    for key, pat in CAPABILITY_PATTERNS.items():
        if re.search(pat, hay, flags=re.IGNORECASE):
            hits.append(key)
    boost = CAPABILITY_BOOST * len(hits) if hits else 0.0
    return hits, boost

def score_issue(repo: str, issue: dict, comment_reacts_total: int):
    thumbs_up = issue.get("reactions", {}).get("totalCount", 0)
    thumbs_down = issue.get("r_thumbsDown", {}).get("totalCount", 0)
    rocket = issue.get("r_rocket", {}).get("totalCount", 0)
    hooray = issue.get("r_hooray", {}).get("totalCount", 0)
    eyes = issue.get("r_eyes", {}).get("totalCount", 0)
    heart = issue.get("r_heart", {}).get("totalCount", 0)
    laugh = issue.get("r_laugh", {}).get("totalCount", 0)
    confused = issue.get("r_confused", {}).get("totalCount", 0)

    reactions_breakdown = {
        "THUMBS_UP": thumbs_up,
        "THUMBS_DOWN": thumbs_down,
        "ROCKET": rocket,
        "HOORAY": hooray,
        "EYES": eyes,
        "HEART": heart,
        "LAUGH": laugh,
        "CONFUSED": confused,
    }

    reaction_score = sum(REACTION_WEIGHTS[k] * reactions_breakdown.get(k, 0) for k in reactions_breakdown)
    comments_count = issue.get("comments", {}).get("totalCount", 0)
    comments_score = math.sqrt(comments_count) * 1.5

    labels = [l["name"] for l in (issue.get("labels", {}) or {}).get("nodes", [])]
    caps_hits, caps_boost = detect_capability_boost(issue.get("title", ""), issue.get("bodyText", ""), labels)

    repo_bonus = 1.0 if repo in CORE_REPOS else 0.0
    score = reaction_score + comments_score + caps_boost + repo_bonus

    total_discussion = int(comments_count + sum(reactions_breakdown.values()) + comment_reacts_total)
    return score, total_discussion, reactions_breakdown, caps_hits

def generate_ai_summary(client: OpenAI, issue: dict, comments: List[dict], reactions_breakdown: dict, verbose: bool = False) -> str:
    """Generate structured 4-line AI summary of issue including content, comments, and reactions with retry logic."""
    max_retries = 5
    base_delay = 1.0  # Base delay in seconds
    
    # Prepare content for summarization (do this once, outside the retry loop)
    title = issue.get("title", "")
    body = issue.get("bodyText", "")[:2000]  # Limit body length
    labels = [l["name"] for l in (issue.get("labels", {}) or {}).get("nodes", [])]
    
    # Include top comments (limit to avoid token limits)
    comment_texts = []
    for comment in comments[:5]:  # Only top 5 comments
        comment_body = comment.get("bodyText", "")
        if comment_body and len(comment_body) > 20:  # Only meaningful comments
            comment_texts.append(comment_body[:300])  # Limit comment length
    
    # Prepare reaction summary
    total_reactions = sum(reactions_breakdown.values())
    reaction_summary = ""
    if total_reactions > 0:
        top_reactions = [(k.replace("_", " ").title(), v) for k, v in reactions_breakdown.items() if v > 0]
        top_reactions.sort(key=lambda x: x[1], reverse=True)
        reaction_summary = f" Reactions: {', '.join([f'{v} {k}' for k, v in top_reactions[:3]])}"
    
    # Create prompt
    content_parts = [f"Title: {title}"]
    if body.strip():
        content_parts.append(f"Description: {body}")
    if labels:
        content_parts.append(f"Labels: {', '.join(labels)}")
    if comment_texts:
        content_parts.append(f"Key Comments: {' | '.join(comment_texts)}")
    if reaction_summary:
        content_parts.append(reaction_summary)
    
    content = "\n".join(content_parts)
    
    prompt = f"""

You are an expert product manager. Analyze a GitHub issue and output exactly four sentences in exactly this order:

1. Problem → Use the issue title verbatim or cleaned up as a direct one-sentence summary. No labels or prefixes.
2. Impact → One-sentence impact of the issue (so a product manager can understand the issue and prioritize it), prefixed with "Impact:".
3. Solution → One-sentence summary of the most proposed solution, prefixed with "Ask:".
4. Status → One-sentence summary of the current status, including discussion or reactions, prefixed with "Status:".

Formatting rules (must be followed):
- Each sentence must be on its own line, separated by a single newline character (`\n`).
- Do not insert blank lines between sentences — no extra line spacing, only one newline between each sentence.
- The output must be suitable for direct pasting into a Google Sheet cell, with four clean lines.
- Do not use quotes, brackets, bullets, numbering, or extra blank lines.
- Do not include escaped `\n` — write real newlines.
- Output only the four sentences, nothing before or after.
- Do NOT prefix lines with bullets, dashes, or numbering (e.g., no "1.", "•", "-").

Content rules (must be followed):
- Eliminate boilerplate phrases such as "The issue discusses", "This issue requests", "Users need to", "User is asking for", "The problem is that".
- Each sentence must add unique information and not repeat context.

Output should be product-oriented, information-dense, easy to scan across many issues, and formatted with exactly four sentences in the specified order, separated by newlines.

{content}

Summary (exact 4 lines, each one sentence, each sentence ends with a newline character):"""
    
    # Retry logic with exponential backoff
    for attempt in range(max_retries):
        try:
            if verbose and attempt > 0:
                print(f"[AI] Retry attempt {attempt + 1} for issue: {title[:50]}...", file=sys.stderr)
            elif verbose:
                print(f"[AI] Generating summary for issue: {title[:50]}...", file=sys.stderr)
            
            response = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                max_tokens=300,
                temperature=0.2,
                timeout=30  # Add timeout to prevent hanging
            )
            
            summary = response.choices[0].message.content.strip()
            # Remove any leading/trailing whitespace and ensure proper formatting
            # The new prompt format requests exactly 4 lines, so no character limit needed
                
            if verbose and attempt > 0:
                print(f"[AI] Success on attempt {attempt + 1}", file=sys.stderr)
                
            return summary
            
        except Exception as e:
            # Calculate delay for exponential backoff
            delay = base_delay * (2 ** attempt)
            
            if verbose:
                print(f"[AI] Attempt {attempt + 1} failed: {str(e)[:100]}...", file=sys.stderr)
            
            # Check if this is the last attempt
            if attempt == max_retries - 1:
                if verbose:
                    print(f"[AI] All {max_retries} attempts failed for issue: {title[:50]}...", file=sys.stderr)
                return f"AI summary failed after {max_retries} attempts"
            
            # Specific handling for different error types
            error_str = str(e).lower()
            if "rate limit" in error_str or "quota" in error_str:
                # For rate limit errors, use longer delays
                delay = min(delay * 2, 60)  # Cap at 60 seconds
                if verbose:
                    print(f"[AI] Rate limit detected, waiting {delay:.1f}s before retry", file=sys.stderr)
            elif "timeout" in error_str or "connection" in error_str:
                # For network errors, shorter delays
                delay = min(delay, 10)  # Cap at 10 seconds
                if verbose:
                    print(f"[AI] Network error detected, waiting {delay:.1f}s before retry", file=sys.stderr)
            else:
                if verbose:
                    print(f"[AI] Unknown error, waiting {delay:.1f}s before retry", file=sys.stderr)
            
            # Wait before retrying
            time.sleep(delay)
    
    # This should never be reached due to the logic above, but just in case
    return "AI summary generation failed"

def fetch_all(org: str, token: str, openai_api_key: str=None, include_archived: bool=False, only_public: bool=True, max_repos: int=None, max_issues_per_repo: int=None, deep: bool=True, verbose: bool=False):
    #repos = rest_list_repos(token, org, only_public=only_public, include_archived=include_archived, max_repos=max_repos, verbose=verbose)
    repos = CORE_REPOS

    # Initialize OpenAI client if API key is provided
    openai_client = None
    if openai_api_key:
        openai_client = OpenAI(api_key=openai_api_key)
        if verbose:
            print("[info] OpenAI client initialized for AI summarization", file=sys.stderr)

    if verbose:
        print(f"[info] repos to scan: {len(repos)}", file=sys.stderr)
        for r in repos:
            print(f"  - repo: {org}/{r}", file=sys.stderr)

    rows = []
    for i, repo in enumerate(repos, 1):
        if verbose:
            print(f"[scan] ({i}/{len(repos)}) {org}/{repo}", file=sys.stderr)
        cursor = None
        fetched = 0
        while True:
            data = gql(token, ISSUES_Q, {"owner": org, "name": repo, "cursor": cursor}, verbose=verbose)
            rate = data["rateLimit"]
            wait_if_needed(rate, verbose)
            issues = data["repository"]["issues"]
            if verbose:
                print(f"    [issues] totalCount={issues.get('totalCount')} for {org}/{repo}", file=sys.stderr)
            nodes = issues["nodes"] or []
            for issue in nodes:
                number = issue["number"]
                comment_reacts_total = 0
                all_comments = []  # Store comment data for AI summary
                
                if deep:
                    c_cursor = None
                    while True:
                        cdata = gql(token, COMMENTS_Q, {"owner": org, "name": repo, "number": number, "cursor": c_cursor}, verbose=verbose)
                        crate = cdata["rateLimit"]
                        wait_if_needed(crate, verbose)
                        comments = ((cdata or {}).get("repository") or {}).get("issue", {}).get("comments")
                        if not comments:
                            break
                        for c in comments["nodes"] or []:
                            # Store comment data for AI summary
                            all_comments.append(c)
                            
                            comment_reacts_total += (
                                (c.get("reactions") or {}).get("totalCount", 0) +
                                (c.get("r_thumbsDown") or {}).get("totalCount", 0) +
                                (c.get("r_rocket") or {}).get("totalCount", 0) +
                                (c.get("r_hooray") or {}).get("totalCount", 0) +
                                (c.get("r_eyes") or {}).get("totalCount", 0) +
                                (c.get("r_heart") or {}).get("totalCount", 0) +
                                (c.get("r_laugh") or {}).get("totalCount", 0) +
                                (c.get("r_confused") or {}).get("totalCount", 0)
                            )
                        if not comments["pageInfo"]["hasNextPage"]:
                            break
                        c_cursor = comments["pageInfo"]["endCursor"]

                score, total_discussion, reactions_breakdown, caps_hits = score_issue(repo, issue, comment_reacts_total)
                labels = [l["name"] for l in (issue.get("labels", {}) or {}).get("nodes", [])]
                
                # Generate AI summary if OpenAI client is available
                ai_summary = ""
                if openai_client:
                    ai_summary = generate_ai_summary(openai_client, issue, all_comments, reactions_breakdown, verbose)

                rows.append({
                    "repo": repo,
                    "issue_number": number,
                    "issue_name": normalize(issue.get("title")),
                    "issue_url": issue.get("url"),
                    "ai_summary": ai_summary,
                    "author": (issue.get("author") or {}).get("login"),
                    "created_at": issue.get("createdAt"),
                    "updated_at": issue.get("updatedAt"),
                    "labels": ";".join(labels),
                    "comments_count": issue.get("comments", {}).get("totalCount", 0),
                    "reactions_THUMBS_UP": reactions_breakdown["THUMBS_UP"],
                    "reactions_THUMBS_DOWN": reactions_breakdown["THUMBS_DOWN"],
                    "reactions_ROCKET": reactions_breakdown["ROCKET"],
                    "reactions_HOORAY": reactions_breakdown["HOORAY"],
                    "reactions_EYES": reactions_breakdown["EYES"],
                    "reactions_HEART": reactions_breakdown["HEART"],
                    "reactions_LAUGH": reactions_breakdown["LAUGH"],
                    "reactions_CONFUSED": reactions_breakdown["CONFUSED"],
                    "comment_reacts_total": comment_reacts_total,
                    "num_comments_plus_reactions": total_discussion,
                    "capability_hits": ";".join(caps_hits),
                    "importance_score": round(score, 3),
                })

                fetched += 1
                if max_issues_per_repo and fetched >= max_issues_per_repo:
                    break
            if max_issues_per_repo and fetched >= max_issues_per_repo:
                break
            if not issues["pageInfo"]["hasNextPage"]:
                break
            cursor = issues["pageInfo"]["endCursor"]

    rows.sort(key=lambda r: (-r["importance_score"], -r["num_comments_plus_reactions"], r["repo"], r["issue_number"])) 
    for idx, r in enumerate(rows, 1):
        r["overall_ranking"] = idx
    return rows

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--org", default="temporalio")
    ap.add_argument("--out", default="temporalio_issues_ranked.csv")
    ap.add_argument("--deep", dest="deep", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--include-archived", action="store_true", default=False)
    ap.add_argument("--only-public", dest="only_public", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--max-repos", type=int, default=None)
    ap.add_argument("--max-issues-per-repo", type=int, default=None)
    ap.add_argument("--verbose", action="store_true", default=False)
    ap.add_argument("--dry-run", action="store_true", default=False)
    ap.add_argument("--enable-ai-summary", action="store_true", default=False, 
                    help="Enable AI summarization (requires OPENAI_API_KEY environment variable)")
    args = ap.parse_args()

    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if not token:
        print("ERROR: Set GITHUB_TOKEN (or GH_TOKEN) environment variable.", file=sys.stderr)
        sys.exit(1)

    openai_api_key = None
    if args.enable_ai_summary:
        openai_api_key = os.getenv("OPENAI_API_KEY")
        if not openai_api_key:
            print("ERROR: Set OPENAI_API_KEY environment variable when using --enable-ai-summary.", file=sys.stderr)
            sys.exit(1)

    rows = fetch_all(
        org=args.org,
        token=token,
        openai_api_key=openai_api_key,
        include_archived=args.include_archived,
        only_public=args.only_public,
        max_repos=args.max_repos,
        max_issues_per_repo=args.max_issues_per_repo,
        deep=args.deep,
        verbose=args.verbose,
    )

    if args.dry_run:
        print(json.dumps({"issues_found": len(rows)}, indent=2))
        return

    fieldnames = [
        "overall_ranking","issue_name","issue_url","ai_summary","repo","issue_number","author",
        "created_at","updated_at","labels","comments_count",
        "reactions_THUMBS_UP","reactions_THUMBS_DOWN","reactions_ROCKET","reactions_HOORAY",
        "reactions_EYES","reactions_HEART","reactions_LAUGH","reactions_CONFUSED",
        "comment_reacts_total","num_comments_plus_reactions","capability_hits","importance_score",
    ]
    with open(args.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fieldnames})

    top100 = rows[:100]
    top_path = args.out.replace(".csv", "_top100.csv")
    with open(top_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in top100:
            w.writerow({k: r.get(k, "") for k in fieldnames})

    print(f"Wrote {len(rows)} rows to {args.out}")
    print(f"Wrote top-100 subset to {top_path}")

if __name__ == "__main__":
    main()
