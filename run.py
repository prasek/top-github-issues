#!/usr/bin/env python3
"""
Orchestrate the complete Temporal Issues processing pipeline.

This script runs the three main scripts in sequence:
1. fetch_temporalio_issues.py - Fetch GitHub issues from all repositories
2. combine_top100_issues.py - Create combined top 100 ranking across all repos
3. create_excel_workbook.py - Create Excel workbook for Google Sheets upload

Usage:
    python3 run.py temporalio --enable-ai-summary
    python3 run.py temporalio --dry-run
    python3 run.py temporalio --max-issues-per-repo 50 --skip-existing
"""

import os
import sys
import subprocess
import argparse
import time
from datetime import datetime


def run_command(cmd: list, step_name: str, verbose: bool = False) -> bool:
    """
    Run a command and return True if successful, False otherwise.
    """
    if verbose:
        print(f"\n{'='*60}")
        print(f"STEP: {step_name}")
        print(f"COMMAND: {' '.join(cmd)}")
        print(f"{'='*60}")
    else:
        print(f"\n[{step_name}] Starting...")
    
    start_time = time.time()
    
    try:
        # Run the command
        result = subprocess.run(cmd, check=True, capture_output=False)
        
        duration = time.time() - start_time
        
        if verbose:
            print(f"\n✓ {step_name} completed successfully in {duration:.1f}s")
        else:
            print(f"[{step_name}] ✓ Completed in {duration:.1f}s")
        
        return True
        
    except subprocess.CalledProcessError as e:
        duration = time.time() - start_time
        print(f"\n✗ {step_name} failed after {duration:.1f}s")
        print(f"Exit code: {e.returncode}")
        return False
    except KeyboardInterrupt:
        print(f"\n✗ {step_name} interrupted by user")
        raise
    except Exception as e:
        duration = time.time() - start_time
        print(f"\n✗ {step_name} failed after {duration:.1f}s: {e}")
        return False


def check_dependencies() -> bool:
    """
    Check if required dependencies are available.
    """
    required_files = [
        "fetch_temporalio_issues.py",
        "combine_top100_issues.py", 
        "create_excel_workbook.py"
    ]
    
    missing_files = []
    for file in required_files:
        if not os.path.exists(file):
            missing_files.append(file)
    
    if missing_files:
        print("ERROR: Missing required scripts:", file=sys.stderr)
        for file in missing_files:
            print(f"  - {file}", file=sys.stderr)
        return False
    
    # Check environment variables
    github_token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if not github_token:
        print("ERROR: GITHUB_TOKEN (or GH_TOKEN) environment variable is required", file=sys.stderr)
        return False
    
    return True


def main():
    parser = argparse.ArgumentParser(description="Run complete Temporal Issues processing pipeline")
    
    # Arguments that get passed to fetch_temporalio_issues.py
    parser.add_argument("org", help="GitHub organization name")
    parser.add_argument("--enable-ai-summary", action="store_true", default=False,
                       help="Enable AI summarization (requires OPENAI_API_KEY)")
    parser.add_argument("--max-issues-per-repo", type=int, default=None,
                       help="Limit issues per repository")
    parser.add_argument("--max-repos", type=int, default=None,
                       help="Limit number of repositories to process")
    parser.add_argument("--github-retries", type=int, default=5,
                       help="Maximum retry attempts for GitHub API calls")
    parser.add_argument("--skip-existing", action="store_true", default=False,
                       help="Skip repositories with existing CSV files")
    parser.add_argument("--dry-run", action="store_true", default=False,
                       help="Dry run mode (only counts issues)")
    parser.add_argument("--include-archived", action="store_true", default=False,
                       help="Include archived repositories")
    parser.add_argument("--only-public", action="store_true", default=True,
                       help="Only process public repositories")
    parser.add_argument("--no-deep", action="store_true", default=False,
                       help="Skip comment fetching for faster processing")
    
    # Pipeline control arguments
    parser.add_argument("--verbose", "-v", action="store_true",
                       help="Enable verbose output")
    parser.add_argument("--step", choices=["1", "2", "3", "fetch", "combine", "excel"],
                       help="Run only a specific step (1=fetch, 2=combine, 3=excel)")
    parser.add_argument("--excel-output", default="temporalio_issues_combined.xlsx",
                       help="Excel output filename")
    parser.add_argument("--top100-output", default="temporalio_top100_combined.csv", 
                       help="Top 100 CSV output filename")
    
    args = parser.parse_args()
    
    # Check dependencies
    if not check_dependencies():
        return 1
    
    # Special handling for AI summary requirement
    if args.enable_ai_summary:
        openai_key = os.getenv("OPENAI_API_KEY")
        if not openai_key:
            print("ERROR: OPENAI_API_KEY environment variable is required when using --enable-ai-summary", file=sys.stderr)
            return 1
    
    print("=" * 80)
    print("TEMPORAL ISSUES PROCESSING PIPELINE")
    print(f"Organization: {args.org}")
    print(f"Started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    if args.enable_ai_summary:
        print("AI Summaries: ✓ Enabled")
    if args.max_issues_per_repo:
        print(f"Max Issues Per Repo: {args.max_issues_per_repo}")
    if args.skip_existing:
        print("Skip Existing: ✓ Enabled")
    print("=" * 80)
    
    pipeline_start = time.time()
    steps_completed = 0
    total_steps = 1 if args.dry_run else 3
    
    # Step 1: Fetch GitHub Issues
    if not args.step or args.step in ["1", "fetch"]:
        cmd = ["python3", "fetch_temporalio_issues.py", args.org]
        
        # Add optional arguments
        if args.enable_ai_summary:
            cmd.append("--enable-ai-summary")
        if args.max_issues_per_repo:
            cmd.extend(["--max-issues-per-repo", str(args.max_issues_per_repo)])
        if args.max_repos:
            cmd.extend(["--max-repos", str(args.max_repos)])
        if args.github_retries != 5:
            cmd.extend(["--github-retries", str(args.github_retries)])
        if args.skip_existing:
            cmd.append("--skip-existing")
        if args.dry_run:
            cmd.append("--dry-run")
        if args.include_archived:
            cmd.append("--include-archived")
        if args.only_public:
            cmd.append("--only-public")
        if args.no_deep:
            cmd.append("--no-deep")
        if args.verbose:
            cmd.append("--verbose")
        
        success = run_command(cmd, "Fetch GitHub Issues", args.verbose)
        if not success:
            print("\n✗ Pipeline failed at step 1 (GitHub Issues Fetch)")
            return 1
        
        steps_completed += 1
        
        # For dry run, we stop here
        if args.dry_run:
            print(f"\n✓ Dry run completed successfully")
            return 0
    
    # Step 2: Combine Top 100 (skip if only running step 3)
    if not args.step or args.step in ["2", "combine"]:
        cmd = ["python3", "combine_top100_issues.py"]
        
        # Add optional arguments
        if args.top100_output != "temporalio_top100_combined.csv":
            cmd.extend(["--output", args.top100_output])
        if args.verbose:
            cmd.extend(["--verbose", "--summary"])
        
        success = run_command(cmd, "Combine Top 100 Issues", args.verbose)
        if not success:
            print(f"\n⚠️  Step 2 failed, but continuing to step 3...")
            print("Note: Excel workbook will be created without the Top 100 Combined tab")
        else:
            steps_completed += 1
    
    # Step 3: Create Excel Workbook (skip if only running steps 1-2)
    if not args.step or args.step in ["3", "excel"]:
        cmd = ["python3", "create_excel_workbook.py"]
        
        # Add optional arguments
        if args.excel_output != "temporalio_issues_combined.xlsx":
            cmd.extend(["--output", args.excel_output])
        if args.verbose:
            cmd.extend(["--verbose", "--summary"])
        
        success = run_command(cmd, "Create Excel Workbook", args.verbose)
        if not success:
            print("\n✗ Pipeline failed at step 3 (Excel Workbook Creation)")
            return 1
        
        steps_completed += 1
    
    # Pipeline summary
    total_duration = time.time() - pipeline_start
    
    print("\n" + "=" * 80)
    print("PIPELINE COMPLETED SUCCESSFULLY!")
    print(f"Total Duration: {total_duration:.1f}s ({total_duration/60:.1f}m)")
    print(f"Steps Completed: {steps_completed}/{total_steps}")
    print(f"Completed: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    
    if not args.dry_run:
        print("\nOutput Files:")
        if os.path.exists(args.excel_output):
            file_size = os.path.getsize(args.excel_output) / (1024 * 1024)
            print(f"  ✓ {args.excel_output} ({file_size:.1f} MB)")
        if os.path.exists(args.top100_output):
            print(f"  ✓ {args.top100_output}")
        
        print("\nNext Steps:")
        print(f"1. Upload {args.excel_output} to Google Drive")
        print("2. Right-click and select 'Open with Google Sheets'")
        print("3. Google Sheets will convert it with all tabs preserved")
    
    print("=" * 80)
    
    return 0


if __name__ == "__main__":
    try:
        exit_code = main()
        sys.exit(exit_code)
    except KeyboardInterrupt:
        print("\n\nPipeline interrupted by user", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(f"\nFATAL ERROR: {e}", file=sys.stderr)
        sys.exit(1)
