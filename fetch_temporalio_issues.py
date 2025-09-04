#!/usr/bin/env python3
"""
Fetch and rank ALL open GitHub issues across *every* repository in an organization,
including comment counts and emoji reaction counts, then export a ranked CSV.
"""
import os, sys, time, math, json, argparse, csv, re, logging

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

CORE_REPOS = {
    "features", "temporal", "sdk-go", "sdk-java", "sdk-typescript", "sdk-python", "sdk-dotnet", "sdk-ruby", "sdk-core", "cli", "api", "cloud-api", "ui", "cloud-ui", "tctl", "temporalite"
}

# CORE_REPOS = {
#    "temporal"
# }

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

def gql(token: str, query: str, variables: Dict[str, Any], verbose: bool=False, max_retries: int=5) -> Dict[str, Any]:
    """Execute GraphQL query with retry logic for network and API errors."""
    base_delay = 1.0
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {"query": query, "variables": variables}
    
    for attempt in range(max_retries):
        try:
            if verbose and attempt > 0:
                print(f"[GitHub] Retry attempt {attempt + 1} for GraphQL query", file=sys.stderr)
            
            r = requests.post(GITHUB_API_URL, headers=headers, json=payload, timeout=60)
            
            if verbose:
                print(f"GraphQL status: {r.status_code}", file=sys.stderr)
                if r.status_code != 200:
                    print(r.text[:500], file=sys.stderr)
            
            # Handle rate limiting with specific retry logic
            if r.status_code == 403:
                # Check if it's a rate limit issue
                rate_limit_remaining = r.headers.get('X-RateLimit-Remaining', '0')
                if rate_limit_remaining == '0':
                    reset_time = r.headers.get('X-RateLimit-Reset')
                    if reset_time and attempt < max_retries - 1:
                        reset_timestamp = int(reset_time)
                        current_time = int(time.time())
                        wait_time = max(reset_timestamp - current_time + 5, 60)  # Add 5s buffer, min 60s
                        if verbose:
                            print(f"[GitHub] Rate limit hit, waiting {wait_time}s until reset", file=sys.stderr)
                        time.sleep(min(wait_time, 300))  # Cap at 5 minutes
                        continue
            
            r.raise_for_status()
            data = r.json()
            
            if "errors" in data:
                # Some GraphQL errors might be retryable
                error_messages = [str(err) for err in data['errors']]
                error_text = ' '.join(error_messages).lower()
                
                if any(keyword in error_text for keyword in ['timeout', 'server error', 'internal error', 'unavailable']):
                    if attempt < max_retries - 1:
                        delay = base_delay * (2 ** attempt)
                        if verbose:
                            print(f"[GitHub] Retryable GraphQL error, waiting {delay:.1f}s: {error_text[:100]}", file=sys.stderr)
                        time.sleep(delay)
                        continue
                
                raise RuntimeError(f"GraphQL error: {data['errors']}")
            
            if verbose and attempt > 0:
                print(f"[GitHub] GraphQL success on attempt {attempt + 1}", file=sys.stderr)
            
            return data["data"]
            
        except requests.exceptions.RequestException as e:
            delay = base_delay * (2 ** attempt)
            
            if verbose:
                print(f"[GitHub] Attempt {attempt + 1} failed: {str(e)[:100]}...", file=sys.stderr)
            
            if attempt == max_retries - 1:
                if verbose:
                    print(f"[GitHub] All {max_retries} GraphQL attempts failed", file=sys.stderr)
                raise RuntimeError(f"GitHub GraphQL API failed after {max_retries} attempts: {str(e)}")
            
            # Handle different types of network errors
            error_str = str(e).lower()
            if any(keyword in error_str for keyword in ['dns', 'resolve', 'nodename', 'connection']):
                # DNS/connection errors - longer delays
                delay = min(delay * 2, 30)
                if verbose:
                    print(f"[GitHub] Network/DNS error detected, waiting {delay:.1f}s before retry", file=sys.stderr)
            elif 'timeout' in error_str:
                # Timeout errors - moderate delays
                delay = min(delay, 15)
                if verbose:
                    print(f"[GitHub] Timeout detected, waiting {delay:.1f}s before retry", file=sys.stderr)
            else:
                if verbose:
                    print(f"[GitHub] Unknown error, waiting {delay:.1f}s before retry", file=sys.stderr)
            
            time.sleep(delay)


def rest_list_repos(token: str, org: str, only_public: bool=True, include_archived: bool=False, max_repos: int=None, verbose: bool=False, max_retries: int=3):  # fallback to unauth on 403
    """
    Use REST v3 to list repositories (more reliable than GraphQL for some tokens) with retry logic.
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
    base_delay = 1.0
    
    while url:
        # Retry logic for each REST API call
        for attempt in range(max_retries):
            try:
                if verbose and attempt > 0:
                    print(f"[REST] Retry attempt {attempt + 1} for {url}", file=sys.stderr)
                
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
                        break  # Break retry loop to try with new session
                    else:
                        # Rate limit handling
                        rate_limit_remaining = r.headers.get('X-RateLimit-Remaining', '0')
                        if rate_limit_remaining == '0' and attempt < max_retries - 1:
                            reset_time = r.headers.get('X-RateLimit-Reset')
                            if reset_time:
                                reset_timestamp = int(reset_time)
                                current_time = int(time.time())
                                wait_time = max(reset_timestamp - current_time + 5, 60)
                                if verbose:
                                    print(f"[REST] Rate limit hit, waiting {wait_time}s until reset", file=sys.stderr)
                                time.sleep(min(wait_time, 300))
                                continue
                        r.raise_for_status()
                
                r.raise_for_status()
                
                if verbose and attempt > 0:
                    print(f"[REST] Success on attempt {attempt + 1}", file=sys.stderr)
                
                break  # Success, break retry loop
                
            except requests.exceptions.RequestException as e:
                delay = base_delay * (2 ** attempt)
                
                if verbose:
                    print(f"[REST] Attempt {attempt + 1} failed: {str(e)[:100]}...", file=sys.stderr)
                
                if attempt == max_retries - 1:
                    if verbose:
                        print(f"[REST] All {max_retries} attempts failed for {url}", file=sys.stderr)
                    raise RuntimeError(f"GitHub REST API failed after {max_retries} attempts: {str(e)}")
                
                # Handle different types of network errors
                error_str = str(e).lower()
                if any(keyword in error_str for keyword in ['dns', 'resolve', 'nodename', 'connection']):
                    delay = min(delay * 2, 30)
                    if verbose:
                        print(f"[REST] Network/DNS error detected, waiting {delay:.1f}s before retry", file=sys.stderr)
                elif 'timeout' in error_str:
                    delay = min(delay, 15)
                    if verbose:
                        print(f"[REST] Timeout detected, waiting {delay:.1f}s before retry", file=sys.stderr)
                else:
                    if verbose:
                        print(f"[REST] Unknown error, waiting {delay:.1f}s before retry", file=sys.stderr)
                
                time.sleep(delay)
        else:
            # If we reach here, all retries failed and we didn't break out
            continue
        
        # Parse response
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

As a final step, remove an extra blank lines within the output content.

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

def fetch_repo_issues(org: str, repo: str, token: str, openai_api_key: str=None, max_issues_per_repo: int=None, deep: bool=True, verbose: bool=False, github_retries: int=5):
    """
    Fetch and process issues for a single repository using two-stage processing:
    Stage 1: Fetch all issues, process, and rank to get top 100
    Stage 2: Generate AI summaries only for the top 100 issues
    Returns a list of processed issue rows with AI summaries if enabled.
    """
    # Initialize OpenAI client if API key is provided
    openai_client = None
    if openai_api_key:
        openai_client = OpenAI(api_key=openai_api_key)
        if verbose:
            print(f"[info] OpenAI client initialized for AI summarization", file=sys.stderr)

    if verbose:
        if max_issues_per_repo:
            print(f"[scan] Stage 1: Fetching up to {max_issues_per_repo} issues for {org}/{repo}", file=sys.stderr)
        else:
            print(f"[scan] Stage 1: Fetching all open issues for {org}/{repo}", file=sys.stderr)

    rows = []
    error_counts = {"issues_skipped": 0, "comments_failed": 0, "ai_failed": 0}
    
    # Track failed requests for later retry (Stage 1 only GitHub requests)
    failed_requests = {
        "github_issues": [],      # Failed issue fetches: {"org": org, "repo": repo, "cursor": cursor}
        "github_comments": [],    # Failed comment fetches: {"org": org, "repo": repo, "issue_number": number, "cursor": cursor, "issue_data": issue}
    }
    
    # Track stage-specific statistics
    stage_stats = {
        "stage1_issues_fetched": 0,
        "stage2_ai_summaries_generated": 0
    }
    
    try:
        cursor = None
        fetched = 0
        repo_errors = 0

        while True:
            try:
                data = gql(token, ISSUES_Q, {"owner": org, "name": repo, "cursor": cursor}, verbose=verbose, max_retries=github_retries)
                if not data:
                    if verbose:
                        print(f"[error] No data returned for {org}/{repo}", file=sys.stderr)
                    break
                    
                rate = data["rateLimit"]
                wait_if_needed(rate, verbose)
                
                issues = data["repository"]["issues"]
                if not issues:
                    if verbose:
                        print(f"[warning] No issues data for {org}/{repo}", file=sys.stderr)
                    break

                nodes = issues["nodes"] or []
                if not nodes:
                    if verbose:
                        print(f"[info] No more issues found for {org}/{repo}", file=sys.stderr)
                    break

                for issue in nodes:
                    try:
                        number = issue.get("number")
                        if not number:
                            continue

                        if verbose:
                            print(f"[issue] Processing issue #{number}: {issue.get('title', 'No title')[:50]}", file=sys.stderr)

                        comment_reacts_total = 0
                        all_comments = []

                        if deep:
                            c_cursor = None
                            while True:
                                try:
                                    cdata = gql(token, COMMENTS_Q, {"owner": org, "name": repo, "number": number, "cursor": c_cursor}, verbose=verbose, max_retries=github_retries)
                                    if not cdata:
                                        break
                                        
                                    crate = cdata["rateLimit"]
                                    wait_if_needed(crate, verbose)
                                    comments = ((cdata or {}).get("repository") or {}).get("issue", {}).get("comments")
                                    if not comments:
                                        break
                                    for c in comments["nodes"] or []:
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
                                except Exception as e:
                                    if verbose:
                                        print(f"[error] Failed to fetch comments for issue {number}: {e}", file=sys.stderr)
                                    
                                    # Store failed comment request for later retry
                                    failed_requests["github_comments"].append({
                                        "org": org,
                                        "repo": repo,
                                        "issue_number": number,
                                        "cursor": c_cursor,
                                        "issue_data": issue,
                                        "comments_so_far": all_comments.copy(),
                                        "reacts_so_far": comment_reacts_total
                                    })
                                    
                                    error_counts["comments_failed"] += 1
                                    break  # Continue without comments for this issue

                        score, total_discussion, reactions_breakdown, caps_hits = score_issue(repo, issue, comment_reacts_total)
                        labels = [l.get("name", "") for l in (issue.get("labels", {}) or {}).get("nodes", [])]
                        
                        # Store issue data for potential AI summary generation later (Stage 2)
                        rows.append({
                            "repo": repo,
                            "issue_number": number,
                            "issue_name": normalize(issue.get("title", "")),
                            "issue_url": issue.get("url", ""),
                            "ai_summary": "",  # Will be populated in Stage 2 for top 100 issues
                            "author": (issue.get("author") or {}).get("login", ""),
                            "created_at": issue.get("createdAt", ""),
                            "updated_at": issue.get("updatedAt", ""),
                            "labels": ";".join(labels),
                            "comments_count": issue.get("comments", {}).get("totalCount", 0),
                            "reactions_THUMBS_UP": reactions_breakdown.get("THUMBS_UP", 0),
                            "reactions_THUMBS_DOWN": reactions_breakdown.get("THUMBS_DOWN", 0),
                            "reactions_ROCKET": reactions_breakdown.get("ROCKET", 0),
                            "reactions_HOORAY": reactions_breakdown.get("HOORAY", 0),
                            "reactions_EYES": reactions_breakdown.get("EYES", 0),
                            "reactions_HEART": reactions_breakdown.get("HEART", 0),
                            "reactions_LAUGH": reactions_breakdown.get("LAUGH", 0),
                            "reactions_CONFUSED": reactions_breakdown.get("CONFUSED", 0),
                            "comment_reacts_total": comment_reacts_total,
                            "num_comments_plus_reactions": total_discussion,
                            "capability_hits": ";".join(caps_hits),
                            "importance_score": round(score, 3),
                            # Store raw data for AI summary generation in Stage 2
                            "_issue_data": issue,
                            "_comments_data": all_comments.copy(),
                            "_reactions_data": reactions_breakdown,
                        })
                        fetched += 1
                        stage_stats["stage1_issues_fetched"] += 1

                        # Progress reporting every 10 issues
                        if verbose and fetched % 10 == 0:
                            if max_issues_per_repo:
                                print(f"[stage1] GitHub progress: {fetched}/{max_issues_per_repo} issues processed", file=sys.stderr)
                            else:
                                print(f"[stage1] GitHub progress: {fetched} issues processed", file=sys.stderr)

                        # Check if we've reached the maximum issues limit
                        if max_issues_per_repo and fetched >= max_issues_per_repo:
                            if verbose:
                                print(f"[limit] Reached max issues limit ({max_issues_per_repo}) for {org}/{repo}", file=sys.stderr)
                            break  # Break out of the issue processing loop

                    except Exception as e:
                        if verbose:
                            print(f"[error] Failed to process issue {issue.get('number', 'unknown')}: {e}", file=sys.stderr)
                        error_counts["issues_skipped"] += 1
                        continue  # Skip this issue and continue with next

                # Check if we've reached the limit after processing this page
                if max_issues_per_repo and fetched >= max_issues_per_repo:
                    break  # Break out of the page fetching loop

                if not issues["pageInfo"]["hasNextPage"]:
                    break
                cursor = issues["pageInfo"]["endCursor"]
                repo_errors = 0  # Reset error count on successful page fetch
            except Exception as e:
                if verbose:
                    print(f"[error] Failed to fetch issues page for {org}/{repo}: {e}", file=sys.stderr)
                
                # Store failed request for later retry
                failed_requests["github_issues"].append({
                    "org": org,
                    "repo": repo,
                    "cursor": cursor,
                    "max_issues_per_repo": max_issues_per_repo,
                    "deep": deep,
                    "fetched_so_far": fetched
                })
                
                repo_errors += 1
                if repo_errors >= 3:  # Skip repo after 3 consecutive errors
                    if verbose:
                        print(f"[error] Too many consecutive errors for {org}/{repo} - will retry failed pages later", file=sys.stderr)
                    break
                continue  # Try next page
                
    except Exception as e:
        if verbose:
            print(f"[error] Failed to process repository {org}/{repo}: {e}", file=sys.stderr)
        return rows, error_counts, failed_requests

    # STAGE 1 COMPLETE: Sort and rank all issues to get top 100
    if verbose:
        print(f"[stage1] Completed fetching {len(rows)} issues for {org}/{repo}", file=sys.stderr)
    
    # Sort and rank all issues
    rows.sort(key=lambda r: (-r["importance_score"], -r["num_comments_plus_reactions"], r["issue_number"])) 
    for idx, r in enumerate(rows, 1):
        r["overall_ranking"] = idx
    
    # Get top issues for AI summary generation (up to 100, or whatever was fetched if less)
    top_issues_for_ai = rows[:100]
    
    # STAGE 2: Generate AI summaries for top-ranked issues only
    ai_failed_requests = []  # Track failed AI requests for retry
    
    if openai_client and top_issues_for_ai:
        if verbose:
            print(f"[stage2] Generating AI summaries for top {len(top_issues_for_ai)} issues in {org}/{repo}", file=sys.stderr)
        
        for i, issue_row in enumerate(top_issues_for_ai, 1):
            try:
                if verbose and i % 10 == 0:  # Progress update every 10 issues
                    print(f"[stage2] AI progress: {i}/{len(top_issues_for_ai)} summaries completed", file=sys.stderr)
                
                ai_summary = generate_ai_summary(
                    openai_client, 
                    issue_row["_issue_data"], 
                    issue_row["_comments_data"], 
                    issue_row["_reactions_data"], 
                    verbose
                )
                issue_row["ai_summary"] = ai_summary
                stage_stats["stage2_ai_summaries_generated"] += 1
                
            except Exception as e:
                if verbose:
                    print(f"[error] AI summary failed for issue {issue_row['issue_number']}: {e}", file=sys.stderr)
                
                # Store failed AI request for later retry
                ai_failed_requests.append({
                    "issue_row": issue_row,
                    "issue": issue_row["_issue_data"],
                    "comments": issue_row["_comments_data"],
                    "reactions": issue_row["_reactions_data"],
                })
                
                issue_row["ai_summary"] = "AI summary generation failed"
                error_counts["ai_failed"] += 1
        
        if verbose:
            print(f"[stage2] Completed AI summaries: {len(top_issues_for_ai) - len(ai_failed_requests)}/{len(top_issues_for_ai)} successful", file=sys.stderr)
    
    # Clean up internal data fields from all rows (not needed in final output)
    for row in rows:
        if "_issue_data" in row:
            del row["_issue_data"]
        if "_comments_data" in row:
            del row["_comments_data"] 
        if "_reactions_data" in row:
            del row["_reactions_data"]

    # Retry failed GitHub requests from Stage 1
    retry_success_counts = {"github_issues": 0, "github_comments": 0, "openai_summaries": 0}
    
    if any(len(failed_requests[key]) > 0 for key in failed_requests):
        if verbose:
            print(f"[retry] Stage 1 retry phase for {org}/{repo}...", file=sys.stderr)
            print(f"[retry] Will retry: {len(failed_requests['github_issues'])} GitHub issue pages, {len(failed_requests['github_comments'])} comment fetches", file=sys.stderr)
        
        # Retry failed GitHub issue requests
        for retry_attempt in range(5):
            if not failed_requests["github_issues"]:
                break
            
            if verbose:
                print(f"[retry] GitHub issues retry attempt {retry_attempt + 1}/5 ({len(failed_requests['github_issues'])} remaining)", file=sys.stderr)
            
            remaining_failures = []
            for req in failed_requests["github_issues"]:
                try:
                    data = gql(token, ISSUES_Q, {"owner": req["org"], "name": req["repo"], "cursor": req["cursor"]}, verbose=verbose, max_retries=github_retries)
                    rate = data["rateLimit"]
                    wait_if_needed(rate, verbose)
                    issues = data["repository"]["issues"]
                    
                    # Process the successfully fetched issues
                    nodes = issues["nodes"] or []
                    for issue in nodes:
                        try:
                            number = issue.get("number")
                            if not number:
                                continue
                            
                            comment_reacts_total = 0
                            all_comments = []
                            
                            if req["deep"]:
                                c_cursor = None
                                while True:
                                    try:
                                        cdata = gql(token, COMMENTS_Q, {"owner": req["org"], "name": req["repo"], "number": number, "cursor": c_cursor}, verbose=verbose, max_retries=github_retries)
                                        crate = cdata["rateLimit"]
                                        wait_if_needed(crate, verbose)
                                        comments = ((cdata or {}).get("repository") or {}).get("issue", {}).get("comments")
                                        if not comments:
                                            break
                                        for c in comments["nodes"] or []:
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
                                    except:
                                        break
                            
                            score, total_discussion, reactions_breakdown, caps_hits = score_issue(req["repo"], issue, comment_reacts_total)
                            labels = [l.get("name", "") for l in (issue.get("labels", {}) or {}).get("nodes", [])]
                            
                            ai_summary = ""
                            if openai_client:
                                try:
                                    ai_summary = generate_ai_summary(openai_client, issue, all_comments, reactions_breakdown, verbose)
                                except:
                                    ai_summary = "AI summary generation failed"
                            
                            rows.append({
                                "repo": req["repo"],
                                "issue_number": number,
                                "issue_name": normalize(issue.get("title", "")),
                                "issue_url": issue.get("url", ""),
                                "ai_summary": ai_summary,
                                "author": (issue.get("author") or {}).get("login", ""),
                                "created_at": issue.get("createdAt", ""),
                                "updated_at": issue.get("updatedAt", ""),
                                "labels": ";".join(labels),
                                "comments_count": issue.get("comments", {}).get("totalCount", 0),
                                "reactions_THUMBS_UP": reactions_breakdown.get("THUMBS_UP", 0),
                                "reactions_THUMBS_DOWN": reactions_breakdown.get("THUMBS_DOWN", 0),
                                "reactions_ROCKET": reactions_breakdown.get("ROCKET", 0),
                                "reactions_HOORAY": reactions_breakdown.get("HOORAY", 0),
                                "reactions_EYES": reactions_breakdown.get("EYES", 0),
                                "reactions_HEART": reactions_breakdown.get("HEART", 0),
                                "reactions_LAUGH": reactions_breakdown.get("LAUGH", 0),
                                "reactions_CONFUSED": reactions_breakdown.get("CONFUSED", 0),
                                "comment_reacts_total": comment_reacts_total,
                                "num_comments_plus_reactions": total_discussion,
                                "capability_hits": ";".join(caps_hits),
                                "importance_score": round(score, 3),
                            })
                            retry_success_counts["github_issues"] += 1
                        except:
                            continue
                except:
                    remaining_failures.append(req)
            
            failed_requests["github_issues"] = remaining_failures
            if not remaining_failures:
                break
        
        # Retry failed comment requests
        for retry_attempt in range(5):
            if not failed_requests["github_comments"]:
                break
                
            if verbose:
                print(f"[retry] Comments retry attempt {retry_attempt + 1}/5 ({len(failed_requests['github_comments'])} remaining)", file=sys.stderr)
            
            remaining_failures = []
            for req in failed_requests["github_comments"]:
                try:
                    # Find the corresponding issue in rows to update it
                    issue_row = None
                    for row in rows:
                        if row["repo"] == req["repo"] and row["issue_number"] == req["issue_number"]:
                            issue_row = row
                            break
                    
                    if not issue_row:
                        continue
                    
                    all_comments = req["comments_so_far"].copy()
                    comment_reacts_total = req["reacts_so_far"]
                    c_cursor = req["cursor"]
                    
                    while True:
                        cdata = gql(token, COMMENTS_Q, {"owner": req["org"], "name": req["repo"], "number": req["issue_number"], "cursor": c_cursor}, verbose=verbose, max_retries=github_retries)
                        crate = cdata["rateLimit"]
                        wait_if_needed(crate, verbose)
                        comments = ((cdata or {}).get("repository") or {}).get("issue", {}).get("comments")
                        if not comments:
                            break
                        for c in comments["nodes"] or []:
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
                    
                    # Update the issue with new comment data
                    score, total_discussion, reactions_breakdown, caps_hits = score_issue(req["repo"], req["issue_data"], comment_reacts_total)
                    issue_row["comment_reacts_total"] = comment_reacts_total
                    issue_row["num_comments_plus_reactions"] = total_discussion
                    issue_row["importance_score"] = round(score, 3)
                    
                    # Update AI summary if possible
                    if openai_client and issue_row["ai_summary"] == "AI summary generation failed":
                        try:
                            ai_summary = generate_ai_summary(openai_client, req["issue_data"], all_comments, reactions_breakdown, verbose)
                            issue_row["ai_summary"] = ai_summary
                        except:
                            pass
                    
                    retry_success_counts["github_comments"] += 1
                except:
                    remaining_failures.append(req)
            
            failed_requests["github_comments"] = remaining_failures
            if not remaining_failures:
                break

    # Stage 2 Retry: Retry failed AI summaries for top 100 issues
    if ai_failed_requests and openai_client:
        if verbose:
            print(f"[retry] Stage 2 retry phase: AI summaries for {org}/{repo}...", file=sys.stderr)
            print(f"[retry] Will retry: {len(ai_failed_requests)} AI summaries", file=sys.stderr)
        
        for retry_attempt in range(5):
            if not ai_failed_requests:
                break
                
            if verbose:
                print(f"[retry] AI summaries retry attempt {retry_attempt + 1}/5 ({len(ai_failed_requests)} remaining)", file=sys.stderr)
            
            remaining_ai_failures = []
            for req in ai_failed_requests:
                try:
                    ai_summary = generate_ai_summary(openai_client, req["issue"], req["comments"], req["reactions"], verbose)
                    req["issue_row"]["ai_summary"] = ai_summary
                    retry_success_counts["openai_summaries"] += 1
                    stage_stats["stage2_ai_summaries_generated"] += 1
                except:
                    remaining_ai_failures.append(req)
            
            ai_failed_requests = remaining_ai_failures
            if not remaining_ai_failures:
                break

    # Report summary for this repo
    if verbose:
        print(f"[summary] Repository {org}/{repo}: Successfully processed {len(rows)} issues", file=sys.stderr)
        if any(retry_success_counts.values()):
            print(f"[summary] Retry successes: {retry_success_counts['github_issues']} GitHub issues, {retry_success_counts['github_comments']} comment fetches, {retry_success_counts['openai_summaries']} AI summaries", file=sys.stderr)
        
        remaining_failures = sum(len(failed_requests[key]) for key in failed_requests) + len(ai_failed_requests)
        if remaining_failures > 0:
            print(f"[summary] Remaining failures after retries: {len(failed_requests['github_issues'])} GitHub issues, {len(failed_requests['github_comments'])} comment fetches, {len(ai_failed_requests)} AI summaries", file=sys.stderr)
        
        if any(error_counts.values()):
            print(f"[summary] Original errors: {error_counts['issues_skipped']} issues skipped, {error_counts['comments_failed']} comment fetches failed, {error_counts['ai_failed']} AI summaries failed", file=sys.stderr)
        else:
            print("[summary] No errors encountered during processing", file=sys.stderr)

    # Issues are already sorted and ranked in Stage 1 - return results
    return rows, error_counts, failed_requests, stage_stats


def write_repo_csv(repo_name: str, rows: list, verbose: bool=False):
    """
    Write the top 100 issues for a repository to a CSV file.
    Returns the filename and success status.
    """
    # Take only top 100 issues
    top100 = rows[:100]
    
    # Generate filename
    filename = f"issues-{repo_name}.csv"
    
    fieldnames = [
        "overall_ranking","repo","issue_number","issue_name","issue_url","ai_summary","author",
        "created_at","updated_at","labels","comments_count",
        "reactions_THUMBS_UP","reactions_THUMBS_DOWN","reactions_ROCKET","reactions_HOORAY",
        "reactions_EYES","reactions_HEART","reactions_LAUGH","reactions_CONFUSED",
        "comment_reacts_total","num_comments_plus_reactions","capability_hits","importance_score",
    ]
    
    try:
        with open(filename, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            w.writeheader()
            for r in top100:
                try:
                    w.writerow({k: r.get(k, "") for k in fieldnames})
                except Exception as e:
                    if verbose:
                        print(f"[warning] Failed to write row for issue {r.get('issue_number', 'unknown')}: {e}", file=sys.stderr)
                    continue
        
        if verbose:
            print(f"[csv] Wrote {len(top100)} issues to {filename}", file=sys.stderr)
        return filename, True
        
    except Exception as e:
        if verbose:
            print(f"[error] Failed to write CSV file {filename}: {e}", file=sys.stderr)
        return filename, False


def process_repositories(org: str, token: str, openai_api_key: str=None, include_archived: bool=False, only_public: bool=True, max_repos: int=None, max_issues_per_repo: int=None, deep: bool=True, verbose: bool=False, github_retries: int=5, skip_existing: bool=False):
    """
    Process repositories one at a time, writing individual CSV files for each.
    Returns summary statistics.
    """
    #repos = rest_list_repos(token, org, only_public=only_public, include_archived=include_archived, max_repos=max_repos, verbose=verbose, max_retries=github_retries)
    repos = CORE_REPOS

    if max_repos:
        repos = repos[:max_repos]

    if verbose:
        print(f"[info] Will process {len(repos)} repositories", file=sys.stderr)
        for r in repos:
            print(f"  - repo: {org}/{r}", file=sys.stderr)

    total_stats = {
        "repos_processed": 0,
        "repos_skipped_existing": 0, 
        "repos_failed": 0,
        "total_issues": 0,
        "csv_files_written": 0,
        "stage1_issues_fetched": 0,
        "stage2_ai_summaries_generated": 0
    }

    for i, repo in enumerate(repos, 1):
        repo_filename = f"issues-{repo}.csv"
        
        # Check if output file already exists and skip if requested
        if skip_existing and os.path.exists(repo_filename):
            if verbose:
                print(f"[skip] ({i}/{len(repos)}) {org}/{repo} - output file {repo_filename} already exists", file=sys.stderr)
            total_stats["repos_skipped_existing"] += 1
            
            # Log skipped repository to results.log
            logging.info(f"REPO_SKIPPED: {org}/{repo} - Output file {repo_filename} already exists")
            continue

        if verbose:
            print(f"[process] ({i}/{len(repos)}) Processing {org}/{repo}...", file=sys.stderr)

        try:
            # Process this repository
            rows, error_counts, failed_requests, stage_stats = fetch_repo_issues(
                org=org, 
                repo=repo, 
                token=token, 
                openai_api_key=openai_api_key,
                max_issues_per_repo=max_issues_per_repo,
                deep=deep,
                verbose=verbose,
                github_retries=github_retries
            )

            if not rows:
                if verbose:
                    print(f"[warning] No issues found for {org}/{repo}", file=sys.stderr)
                total_stats["repos_failed"] += 1
                
                # Log repository with no issues to results.log
                logging.warning(f"REPO_NO_ISSUES: {org}/{repo} - No issues found")
                continue

            # Write CSV for this repository
            filename, csv_success = write_repo_csv(repo, rows, verbose)
            
            if csv_success:
                total_stats["csv_files_written"] += 1
                total_stats["total_issues"] += len(rows)
                total_stats["stage1_issues_fetched"] += stage_stats["stage1_issues_fetched"]
                total_stats["stage2_ai_summaries_generated"] += stage_stats["stage2_ai_summaries_generated"]
                if verbose:
                    print(f"[success] {org}/{repo}: {len(rows)} issues -> {filename}", file=sys.stderr)
                
                # Log successful repository processing to results.log
                logging.info(f"REPO_SUCCESS: {org}/{repo} - Stage1: {stage_stats['stage1_issues_fetched']} issues fetched, Stage2: {stage_stats['stage2_ai_summaries_generated']} AI summaries, Total: {len(rows)} issues -> {filename}")
            else:
                total_stats["repos_failed"] += 1
                if verbose:
                    print(f"[error] Failed to write CSV for {org}/{repo}", file=sys.stderr)
                
                # Log failed repository processing to results.log
                logging.warning(f"REPO_FAILED: {org}/{repo} - Failed to write CSV file")

            total_stats["repos_processed"] += 1

        except Exception as e:
            if verbose:
                print(f"[error] Failed to process repository {org}/{repo}: {e}", file=sys.stderr)
            total_stats["repos_failed"] += 1
            
            # Log repository processing failure to results.log
            logging.error(f"REPO_ERROR: {org}/{repo} - Processing failed: {str(e)}")
            continue

    return total_stats


def fetch_all(org: str, token: str, openai_api_key: str=None, include_archived: bool=False, only_public: bool=True, max_repos: int=None, max_issues_per_repo: int=None, deep: bool=True, verbose: bool=False, github_retries: int=5):
    """Legacy function for backward compatibility - now just aggregates all repos into one list."""
    #repos = rest_list_repos(token, org, only_public=only_public, include_archived=include_archived, max_repos=max_repos, verbose=verbose, max_retries=github_retries)
    repos = CORE_REPOS

    if max_repos:
        repos = repos[:max_repos]

    all_rows = []
    
    for repo in repos:
        if verbose:
            print(f"[legacy] Processing repository: {org}/{repo}", file=sys.stderr)
        
        try:
            rows, error_counts, failed_requests, stage_stats = fetch_repo_issues(
                org=org, 
                repo=repo, 
                token=token, 
                openai_api_key=openai_api_key,
                max_issues_per_repo=max_issues_per_repo,
                deep=deep,
                verbose=verbose,
                github_retries=github_retries
            )
            all_rows.extend(rows)
        except Exception as e:
            if verbose:
                print(f"[error] Failed to process repository {org}/{repo}: {e}", file=sys.stderr)
            continue

    # Sort globally across all repositories
    all_rows.sort(key=lambda r: (-r["importance_score"], -r["num_comments_plus_reactions"], r["repo"], r["issue_number"])) 
    for idx, r in enumerate(all_rows, 1):
        r["overall_ranking"] = idx
    
    return all_rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("org")
    ap.add_argument("--out", default="temporalio_issues_ranked.csv")
    ap.add_argument("--include-archived", action="store_true", default=False)
    ap.add_argument("--only-public", action="store_true", default=True)
    ap.add_argument("--max-repos", type=int, default=None)
    ap.add_argument("--max-issues-per-repo", type=int, default=None)
    ap.add_argument("--deep", action="store_true", default=True)
    ap.add_argument("--verbose", action="store_true", default=False)
    ap.add_argument("--dry-run", action="store_true", default=False)
    ap.add_argument("--enable-ai-summary", action="store_true", default=False, 
                    help="Enable AI summarization (requires OPENAI_API_KEY environment variable)")
    ap.add_argument("--github-retries", type=int, default=5,
                    help="Maximum retry attempts for GitHub API calls (default: 5)")
    ap.add_argument("--skip-existing", action="store_true", default=False,
                    help="Skip repositories that already have output CSV files")
    args = ap.parse_args()

    # Setup logging to results.log file
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(message)s',
        handlers=[
            logging.FileHandler('results.log', mode='a', encoding='utf-8'),
        ]
    )
    
    # Suppress verbose HTTP request logs from OpenAI and related libraries
    logging.getLogger("openai").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    
    # Log the start of processing
    logging.info(f"=== Starting GitHub Issues Processing for {args.org} ===")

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

    if args.dry_run:
        # For dry run, just use the legacy function to count issues
        rows = fetch_all(
            org=args.org,
            token=token,
            openai_api_key=None,  # Skip AI for dry run
            include_archived=args.include_archived,
            only_public=args.only_public,
            max_repos=args.max_repos,
            max_issues_per_repo=args.max_issues_per_repo,
            deep=args.deep,
            verbose=args.verbose,
            github_retries=args.github_retries,
        )
        print(json.dumps({"issues_found": len(rows)}, indent=2))
        return 0

    # Execute repository processing with error handling
    try:
        stats = process_repositories(
            org=args.org,
            token=token,
            openai_api_key=openai_api_key,
            include_archived=args.include_archived,
            only_public=args.only_public,
            max_repos=args.max_repos,
            max_issues_per_repo=args.max_issues_per_repo,
            deep=args.deep,
            verbose=args.verbose,
            github_retries=args.github_retries,
            skip_existing=args.skip_existing
        )
    except Exception as e:
        print(f"CRITICAL ERROR during repository processing: {e}", file=sys.stderr)
        if args.verbose:
            import traceback
            traceback.print_exc()
        return 1

    # Report final statistics
    if args.verbose or stats["csv_files_written"] == 0:
        print(f"[summary] Processing completed:", file=sys.stderr)
        print(f"  - Repositories processed: {stats['repos_processed']}", file=sys.stderr)
        print(f"  - Repositories skipped (existing): {stats['repos_skipped_existing']}", file=sys.stderr)
        print(f"  - Repositories failed: {stats['repos_failed']}", file=sys.stderr)
        print(f"  - Stage 1: {stats['stage1_issues_fetched']} issues fetched from GitHub", file=sys.stderr)
        print(f"  - Stage 2: {stats['stage2_ai_summaries_generated']} AI summaries generated", file=sys.stderr)
        print(f"  - Total issues collected: {stats['total_issues']}", file=sys.stderr)
        print(f"  - CSV files written: {stats['csv_files_written']}", file=sys.stderr)

    # Log final summary to results.log
    logging.info(f"=== Processing Complete for {args.org} ===")
    logging.info(f"FINAL_SUMMARY: Repos processed: {stats['repos_processed']}, Repos skipped: {stats['repos_skipped_existing']}, Repos failed: {stats['repos_failed']}, Stage1 issues: {stats['stage1_issues_fetched']}, Stage2 summaries: {stats['stage2_ai_summaries_generated']}, Total issues: {stats['total_issues']}, CSV files: {stats['csv_files_written']}")

    if stats["csv_files_written"] == 0:
        print("ERROR: No CSV files were successfully written. Check your GitHub token and network connection.", file=sys.stderr)
        logging.error(f"FINAL_RESULT: FAILURE - No CSV files written for {args.org}")
        return 1
    else:
        print(f"SUCCESS: Completed processing with {stats['csv_files_written']} CSV files written and {stats['total_issues']} total issues collected.")
        logging.info(f"FINAL_RESULT: SUCCESS - {stats['csv_files_written']} CSV files written, {stats['total_issues']} total issues for {args.org}")
        return 0


if __name__ == "__main__":
    try:
        exit_code = main()
        sys.exit(exit_code if exit_code is not None else 0)
    except KeyboardInterrupt:
        print("\nScript interrupted by user", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(f"FATAL ERROR: {e}", file=sys.stderr)
        sys.exit(1)