#!/usr/bin/env python3
"""
Combine all issues-*.csv files into a single ranked top 100 list.
Uses the same ranking criteria as the original fetch_temporalio_issues.py script.
"""

import os
import sys
import csv
import glob
import argparse
from typing import List, Dict, Any


def read_csv_files(pattern: str = "issues-*.csv", verbose: bool = False) -> List[Dict[str, Any]]:
    """
    Read all CSV files matching the pattern and combine them into a single list.
    """
    all_rows = []
    csv_files = glob.glob(pattern)
    
    if not csv_files:
        print(f"ERROR: No CSV files found matching pattern '{pattern}'", file=sys.stderr)
        return []
    
    if verbose:
        print(f"Found {len(csv_files)} CSV files: {', '.join(csv_files)}")
    
    for csv_file in csv_files:
        if verbose:
            print(f"Reading {csv_file}...")
        
        try:
            with open(csv_file, 'r', newline='', encoding='utf-8') as f:
                reader = csv.DictReader(f)
                file_rows = list(reader)
                
                # Convert numeric fields to proper types for sorting
                for row in file_rows:
                    try:
                        row['importance_score'] = float(row.get('importance_score', 0))
                        row['num_comments_plus_reactions'] = int(row.get('num_comments_plus_reactions', 0))
                        row['issue_number'] = int(row.get('issue_number', 0))
                        row['overall_ranking'] = int(row.get('overall_ranking', 0))
                        row['comments_count'] = int(row.get('comments_count', 0))
                        
                        # Convert reaction counts to integers
                        for reaction_field in ['reactions_THUMBS_UP', 'reactions_THUMBS_DOWN', 'reactions_ROCKET', 
                                             'reactions_HOORAY', 'reactions_EYES', 'reactions_HEART', 
                                             'reactions_LAUGH', 'reactions_CONFUSED', 'comment_reacts_total']:
                            row[reaction_field] = int(row.get(reaction_field, 0))
                            
                    except (ValueError, TypeError) as e:
                        if verbose:
                            print(f"Warning: Failed to convert numeric fields for issue {row.get('issue_number', 'unknown')} in {csv_file}: {e}")
                        continue
                
                all_rows.extend(file_rows)
                
                if verbose:
                    print(f"  -> Added {len(file_rows)} issues from {csv_file}")
                    
        except Exception as e:
            print(f"ERROR: Failed to read {csv_file}: {e}", file=sys.stderr)
            continue
    
    if verbose:
        print(f"Total issues collected: {len(all_rows)}")
    
    return all_rows


def rank_issues(rows: List[Dict[str, Any]], verbose: bool = False) -> List[Dict[str, Any]]:
    """
    Rank issues using the same criteria as the original script:
    1. importance_score (descending)
    2. num_comments_plus_reactions (descending) 
    3. repo (ascending)
    4. issue_number (ascending)
    """
    if verbose:
        print("Ranking issues using original criteria...")
    
    # Sort using the same criteria as fetch_temporalio_issues.py
    rows.sort(key=lambda r: (
        -r["importance_score"], 
        -r["num_comments_plus_reactions"], 
        r["repo"], 
        r["issue_number"]
    ))
    
    # Update overall_ranking field and create combined issue field
    for idx, row in enumerate(rows, 1):
        row["overall_ranking"] = idx
        
        # Create combined issue field: "#{issue_number} {issue_name}"
        issue_number = row.get("issue_number", "")
        issue_name = row.get("issue_name", "")
        row["issue"] = f"#{issue_number} {issue_name}"
    
    return rows


def write_top100_csv(rows: List[Dict[str, Any]], output_file: str = "temporalio_top100_combined.csv", verbose: bool = False) -> bool:
    """
    Write the top 100 issues to a CSV file.
    """
    top100 = rows[:100]
    
    # Define fieldnames with combined issue field (keeping issue_url for Excel hyperlinking)
    fieldnames = [
        "overall_ranking", "repo", "issue", "issue_url", "ai_summary", "author",
        "created_at", "updated_at", "labels", "comments_count",
        "reactions_THUMBS_UP", "reactions_THUMBS_DOWN", "reactions_ROCKET", "reactions_HOORAY",
        "reactions_EYES", "reactions_HEART", "reactions_LAUGH", "reactions_CONFUSED",
        "comment_reacts_total", "num_comments_plus_reactions", "capability_hits", "importance_score",
    ]
    
    try:
        with open(output_file, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            
            for row in top100:
                try:
                    # Ensure all required fields are present
                    output_row = {k: row.get(k, "") for k in fieldnames}
                    writer.writerow(output_row)
                except Exception as e:
                    if verbose:
                        print(f"Warning: Failed to write row for issue {row.get('issue_number', 'unknown')}: {e}")
                    continue
        
        if verbose:
            print(f"Successfully wrote {len(top100)} issues to {output_file}")
        
        return True
        
    except Exception as e:
        print(f"ERROR: Failed to write {output_file}: {e}", file=sys.stderr)
        return False


def print_summary(rows: List[Dict[str, Any]], top_n: int = 10):
    """
    Print a summary of the top N issues.
    """
    print(f"\n=== TOP {top_n} ISSUES ACROSS ALL REPOSITORIES ===")
    print(f"{'Rank':<4} {'Repo':<15} {'Score':<8} {'Reactions':<10} {'Issue':<70}")
    print("-" * 107)
    
    for i, row in enumerate(rows[:top_n], 1):
        repo = row.get('repo', '')[:14]
        score = f"{row.get('importance_score', 0):.1f}"[:7]
        reactions = str(row.get('num_comments_plus_reactions', 0))[:9]
        issue = row.get('issue', '')[:69]
        
        print(f"{i:<4} {repo:<15} {score:<8} {reactions:<10} {issue:<70}")


def main():
    parser = argparse.ArgumentParser(description="Combine all issues-*.csv files into a ranked top 100 list")
    parser.add_argument("--pattern", default="issues-*.csv", 
                       help="File pattern for CSV files to combine (default: issues-*.csv)")
    parser.add_argument("--output", default="temporalio_top100_combined.csv",
                       help="Output CSV file name (default: temporalio_top100_combined.csv)")
    parser.add_argument("--verbose", "-v", action="store_true", 
                       help="Enable verbose output")
    parser.add_argument("--summary", "-s", action="store_true",
                       help="Print summary of top 10 issues to console")
    parser.add_argument("--top-n", type=int, default=10,
                       help="Number of top issues to show in summary (default: 10)")
    
    args = parser.parse_args()
    
    # Read all CSV files
    if args.verbose:
        print("=== COMBINING TEMPORAL ISSUES CSV FILES ===")
    
    all_rows = read_csv_files(args.pattern, args.verbose)
    
    if not all_rows:
        print("ERROR: No issues found to process", file=sys.stderr)
        return 1
    
    # Rank the issues
    ranked_rows = rank_issues(all_rows, args.verbose)
    
    # Write top 100 to CSV
    success = write_top100_csv(ranked_rows, args.output, args.verbose)
    
    if not success:
        return 1
    
    # Print summary if requested
    if args.summary:
        print_summary(ranked_rows, args.top_n)
    
    # Print final statistics
    repo_counts = {}
    for row in ranked_rows[:100]:
        repo = row.get('repo', 'unknown')
        repo_counts[repo] = repo_counts.get(repo, 0) + 1
    
    print(f"\n=== FINAL STATISTICS ===")
    print(f"Total issues processed: {len(all_rows)}")
    print(f"Top 100 issues written to: {args.output}")
    print(f"Repository distribution in top 100:")
    for repo, count in sorted(repo_counts.items(), key=lambda x: -x[1]):
        print(f"  {repo}: {count} issues")
    
    return 0


if __name__ == "__main__":
    try:
        exit_code = main()
        sys.exit(exit_code)
    except KeyboardInterrupt:
        print("\nScript interrupted by user", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(f"FATAL ERROR: {e}", file=sys.stderr)
        sys.exit(1)
