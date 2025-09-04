#!/usr/bin/env python3
"""
Create a single Excel workbook (.xlsx) with all CSV files as separate tabs.
This file can be uploaded to Google Drive and converted to Google Sheets.

The first tab contains the combined top 100 issues, followed by individual
repository tabs in the same order as defined in the original script.
"""

import os
import sys
import csv
import argparse
from typing import List, Dict, Any, Optional

try:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.hyperlink import Hyperlink
except ImportError:
    print("ERROR: openpyxl library is required. Install with: pip install openpyxl", file=sys.stderr)
    sys.exit(1)


# Repository order from the original fetch_temporalio_issues.py script
REPO_ORDER = [
    "features", "temporal", "sdk-go", "sdk-java", "sdk-typescript", 
    "sdk-python", "sdk-dotnet", "sdk-ruby", "sdk-core", "cli", 
    "api", "cloud-api", "ui", "cloud-ui", "tctl", "temporalite"
]

# Reaction emoji mappings
REACTION_EMOJIS = {
    "comments_count": "💬",
    "reactions_THUMBS_UP": "👍",
    "reactions_THUMBS_DOWN": "👎", 
    "reactions_ROCKET": "🚀",
    "reactions_HOORAY": "🎉",
    "reactions_EYES": "👀",
    "reactions_HEART": "❤️",
    "reactions_LAUGH": "😄",
    "reactions_CONFUSED": "😕"
}


def clean_text_content(text: str) -> str:
    """
    Clean up extra blank lines and whitespace from text content.
    """
    if not text:
        return text
    
    # Split into lines and strip whitespace from each line
    lines = [line.strip() for line in text.split('\n')]
    
    # Remove empty lines and rejoin with single newlines
    cleaned_lines = [line for line in lines if line]
    
    return '\n'.join(cleaned_lines)


def clean_ai_summary_content(text: str) -> str:
    """
    Clean AI summary content by removing the first line and extra blank lines.
    """
    if not text:
        return text
    
    # Split into lines and strip whitespace from each line
    lines = [line.strip() for line in text.split('\n')]
    
    # Remove empty lines
    cleaned_lines = [line for line in lines if line]
    
    # Remove the first line if there are any lines
    if cleaned_lines:
        cleaned_lines = cleaned_lines[1:]
    
    return '\n'.join(cleaned_lines)


def build_enhanced_issue_content(headers: List[str], row_data: List[str]) -> str:
    """
    Build enhanced issue content with reaction stats and scores.
    Returns a multi-line string with issue title, reaction rollup, and scores.
    """
    # Get the base issue text (line 1) - try both "issue" and separate fields
    issue_text = ""
    if "issue" in headers:
        issue_idx = headers.index("issue")
        issue_text = row_data[issue_idx] if issue_idx < len(row_data) else ""
    else:
        # Build from separate fields for individual repo CSVs
        try:
            issue_number_idx = headers.index("issue_number") if "issue_number" in headers else None
            issue_name_idx = headers.index("issue_name") if "issue_name" in headers else None
            
            if issue_number_idx is not None and issue_name_idx is not None:
                issue_number = row_data[issue_number_idx] if issue_number_idx < len(row_data) else ""
                issue_name = row_data[issue_name_idx] if issue_name_idx < len(row_data) else ""
                issue_text = f"#{issue_number} {issue_name}"
        except (ValueError, IndexError):
            issue_text = "Issue information unavailable"
    
    # Build reaction rollup stats (line 2)
    reaction_parts = []
    
    # Add comments if > 0
    try:
        comments_idx = headers.index("comments_count")
        comments_count = int(row_data[comments_idx]) if comments_idx < len(row_data) and row_data[comments_idx] else 0
        if comments_count > 0:
            reaction_parts.append(f"💬 {comments_count}")
    except (ValueError, IndexError):
        pass
    
    # Add reaction counts if > 0
    for reaction_field, emoji in REACTION_EMOJIS.items():
        if reaction_field == "comments_count":  # Already handled above
            continue
        try:
            reaction_idx = headers.index(reaction_field)
            reaction_count = int(row_data[reaction_idx]) if reaction_idx < len(row_data) and row_data[reaction_idx] else 0
            if reaction_count > 0:
                reaction_parts.append(f"{emoji} {reaction_count}")
        except (ValueError, IndexError):
            pass
    
    reaction_line = " | ".join(reaction_parts) if reaction_parts else "No reactions"
    
    # Build scores summary (line 3)
    try:
        total_interactions_idx = headers.index("num_comments_plus_reactions")
        total_interactions = row_data[total_interactions_idx] if total_interactions_idx < len(row_data) else "0"
    except (ValueError, IndexError):
        total_interactions = "0"
    
    try:
        importance_idx = headers.index("importance_score")
        importance_score = row_data[importance_idx] if importance_idx < len(row_data) else "0"
    except (ValueError, IndexError):
        importance_score = "0"
    
    scores_line = f"Total interactions: {total_interactions}  Overall importance: {importance_score}"
    
    # Combine all three lines (we'll apply bold formatting to the cell instead of using rich text)
    enhanced_content = f"{issue_text}\n{reaction_line}\n{scores_line}"
    
    return enhanced_content


def should_enhance_issue_column(headers: List[str]) -> bool:
    """
    Determine if this sheet should have enhanced issue column treatment.
    Returns True if it has issue-related columns that can be enhanced.
    """
    # Check if it already has combined "issue" column or has separate issue fields
    return ("issue" in headers or 
            ("issue_number" in headers and "issue_name" in headers))


def read_csv_file(file_path: str, verbose: bool = False) -> tuple[List[str], List[List[str]]]:
    """
    Read a CSV file and return headers and rows.
    Returns (headers, rows) or ([], []) if file doesn't exist or fails to read.
    """
    if not os.path.exists(file_path):
        if verbose:
            print(f"Warning: File {file_path} not found, skipping...")
        return [], []
    
    try:
        with open(file_path, 'r', newline='', encoding='utf-8') as f:
            reader = csv.reader(f)
            headers = next(reader, [])
            rows = list(reader)
            
        if verbose:
            print(f"Read {file_path}: {len(rows)} rows")
        
        return headers, rows
        
    except Exception as e:
        if verbose:
            print(f"Error reading {file_path}: {e}")
        return [], []


def create_worksheet(workbook: Workbook, sheet_name: str, headers: List[str], rows: List[List[str]], verbose: bool = False) -> bool:
    """
    Create a worksheet in the workbook with the given data.
    Returns True if successful, False otherwise.
    """
    if not headers or not rows:
        if verbose:
            print(f"Skipping sheet '{sheet_name}' - no data")
        return False
    
    try:
        # Create worksheet
        ws = workbook.create_sheet(title=sheet_name)
        
        # Determine if this sheet should have enhanced issue column treatment
        enhance_issues = should_enhance_issue_column(headers)
        
        # Find issue-related column indices in original data
        original_issue_url_col_idx = None
        original_issue_col_idx = None
        original_issue_number_col_idx = None
        original_issue_name_col_idx = None
        
        try:
            if "issue" in headers:
                original_issue_col_idx = headers.index("issue")
            if "issue_url" in headers:
                original_issue_url_col_idx = headers.index("issue_url")
            if "issue_number" in headers:
                original_issue_number_col_idx = headers.index("issue_number")
            if "issue_name" in headers:
                original_issue_name_col_idx = headers.index("issue_name")
        except ValueError:
            pass
        
        # Filter headers and create new structure with consistent column ordering
        if enhance_issues:
            # Remove issue_url and optionally separate issue fields
            temp_headers = []
            for h in headers:
                if h == "issue_url":
                    continue
                elif h in ["issue_number", "issue_name"] and original_issue_col_idx is None:
                    # Skip separate issue fields if we don't already have combined "issue" column
                    continue
                else:
                    temp_headers.append(h)
            
            # Add "issue" column if it wasn't already there
            if "issue" not in temp_headers:
                # Insert "issue" column after "repo" or at the beginning
                insert_pos = 1 if "repo" in temp_headers else 0
                temp_headers.insert(insert_pos, "issue")
            
            # Reorder to ensure consistent column structure: [rank, repo, issue, ...]
            filtered_headers = []
            
            # 1st column: rank (renamed from overall_ranking if present)
            if "overall_ranking" in temp_headers:
                filtered_headers.append("rank")
            
            # 2nd column: repo (always ensure repo is 2nd)
            if "repo" in temp_headers:
                filtered_headers.append("repo")
            
            # 3rd column: issue (if enhanced)
            if "issue" in temp_headers:
                filtered_headers.append("issue")
            
            # Add remaining columns in original order (skip overall_ranking as it's renamed to rank)
            for h in temp_headers:
                if h not in filtered_headers and h != "overall_ranking":
                    filtered_headers.append(h)
        else:
            # Just remove issue_url column and ensure repo is 2nd
            temp_headers = [h for h in headers if h != "issue_url"]
            
            # Reorder to ensure consistent column structure
            filtered_headers = []
            
            # 1st column: rank (renamed from overall_ranking if present)
            if "overall_ranking" in temp_headers:
                filtered_headers.append("rank")
            
            # 2nd column: repo (always ensure repo is 2nd)
            if "repo" in temp_headers:
                filtered_headers.append("repo")
            
            # Add remaining columns in original order (skip overall_ranking as it's renamed to rank)
            for h in temp_headers:
                if h not in filtered_headers and h != "overall_ranking":
                    filtered_headers.append(h)
        
        # Find filtered column indices
        filtered_issue_col_idx = None
        filtered_ai_summary_col_idx = None
        if "issue" in filtered_headers:
            filtered_issue_col_idx = filtered_headers.index("issue") + 1
        if "ai_summary" in filtered_headers:
            filtered_ai_summary_col_idx = filtered_headers.index("ai_summary") + 1
        
        # Add filtered headers with formatting
        for col, header in enumerate(filtered_headers, 1):
            cell = ws.cell(row=1, column=col, value=header)
            cell.font = Font(bold=True)
            cell.fill = PatternFill(start_color="E6E6FA", end_color="E6E6FA", fill_type="solid")
            cell.alignment = Alignment(vertical='top')
        
        # Add data rows with enhanced issue column treatment
        for row_idx, row_data in enumerate(rows, 2):
            # Build filtered row data matching the reordered filtered_headers structure
            filtered_row_data = []
            
            for header in filtered_headers:
                if header == "issue":
                    # This will be handled specially below with enhanced content
                    filtered_row_data.append("")
                elif header == "rank":
                    # Map to original "overall_ranking" column
                    if "overall_ranking" in headers:
                        original_idx = headers.index("overall_ranking")
                        value = row_data[original_idx] if original_idx < len(row_data) else ""
                        filtered_row_data.append(value)
                    else:
                        filtered_row_data.append("")
                elif header in headers:
                    # Copy existing value from original position
                    original_idx = headers.index(header)
                    value = row_data[original_idx] if original_idx < len(row_data) else ""
                    filtered_row_data.append(value)
                else:
                    # Header not found in original data
                    filtered_row_data.append("")
            
            # Add filtered row data to worksheet
            for col_idx, cell_value in enumerate(filtered_row_data, 1):
                # Check if this is the issue column and enhance its content
                if col_idx == filtered_issue_col_idx and enhance_issues:
                    # Build enhanced issue content with reactions and scores
                    enhanced_content = build_enhanced_issue_content(headers, row_data)
                    cell = ws.cell(row=row_idx, column=col_idx, value=enhanced_content)
                    
                    # Enable text wrapping for the issue column to display multiple lines
                    cell.alignment = Alignment(wrap_text=True, vertical='top')
                    
                    # Create hyperlink if we have issue_url in original data
                    if (original_issue_url_col_idx is not None and 
                        len(row_data) > original_issue_url_col_idx):
                        
                        issue_url = row_data[original_issue_url_col_idx]
                        if issue_url and issue_url.startswith('http'):
                            # Create hyperlink
                            cell.hyperlink = issue_url
                            cell.style = "Hyperlink"  # Apply Excel's built-in hyperlink style
                else:
                    # Regular cell for non-issue columns
                    # Clean up ai_summary content if this is the ai_summary column
                    if col_idx == filtered_ai_summary_col_idx:
                        cleaned_value = clean_ai_summary_content(str(cell_value)) if cell_value else cell_value
                        cell = ws.cell(row=row_idx, column=col_idx, value=cleaned_value)
                        # Enable text wrapping for ai_summary column as it may contain multiple lines
                        cell.alignment = Alignment(wrap_text=True, vertical='top')
                    else:
                        cell = ws.cell(row=row_idx, column=col_idx, value=cell_value)
                        # Ensure all cells are top-aligned
                        cell.alignment = Alignment(vertical='top')
            
            # Let Excel auto-fit row height to content - no fixed height needed
        
        # Auto-adjust column widths (with reasonable limits) using filtered headers
        for col in range(1, len(filtered_headers) + 1):
            column_letter = get_column_letter(col)
            max_length = 0
            
            # Check header length
            if col <= len(filtered_headers):
                max_length = max(max_length, len(str(filtered_headers[col-1])))
            
            # Check a sample of data for width calculation
            sample_rows = min(100, len(rows))
            for row in rows[:sample_rows]:
                # For enhanced issue column, use a reasonable estimate
                if col == filtered_issue_col_idx and enhance_issues:
                    max_length = max(max_length, 60)  # Estimate for enhanced content
                else:
                    # Build filtered row data for width calculation using same logic as above
                    filtered_row = []
                    for header in filtered_headers:
                        if header == "issue":
                            filtered_row.append("")  # Skip issue column for this calculation
                        elif header == "rank":
                            # Map to original "overall_ranking" column
                            if "overall_ranking" in headers:
                                original_idx = headers.index("overall_ranking")
                                value = row[original_idx] if original_idx < len(row) else ""
                                filtered_row.append(value)
                            else:
                                filtered_row.append("")
                        elif header in headers:
                            original_idx = headers.index(header)
                            value = row[original_idx] if original_idx < len(row) else ""
                            filtered_row.append(value)
                        else:
                            filtered_row.append("")
                    
                    if col-1 < len(filtered_row) and filtered_row[col-1]:
                        max_length = max(max_length, len(str(filtered_row[col-1])))
            
            # Set column width with specific widths for special columns
            if col == filtered_issue_col_idx:
                # Issue column: set to specific width of 715 pixels (converted to Excel units)
                # Excel width units: 1 unit ≈ 7.5 pixels, so 715 pixels ≈ 95.3 units
                adjusted_width = 95.3
            elif col == filtered_ai_summary_col_idx:
                # AI summary column: set to specific width of 1200 pixels (converted to Excel units)
                # Excel width units: 1 unit ≈ 7.5 pixels, so 1200 pixels ≈ 160 units
                adjusted_width = 160
            else:
                # Other columns: use calculated width with reasonable limits
                adjusted_width = min(max(max_length + 2, 8), 50)
            ws.column_dimensions[column_letter].width = adjusted_width
        
        if verbose:
            print(f"Created sheet '{sheet_name}' with {len(rows)} rows and {len(filtered_headers)} columns")
        
        return True
        
    except Exception as e:
        if verbose:
            print(f"Error creating sheet '{sheet_name}': {e}")
        return False


def create_excel_workbook(output_file: str = "temporalio_issues_combined.xlsx", verbose: bool = False) -> bool:
    """
    Create an Excel workbook with all CSV files as separate tabs.
    """
    if verbose:
        print(f"Creating Excel workbook: {output_file}")
    
    # Create new workbook
    wb = Workbook()
    
    # Remove the default sheet created by openpyxl
    default_sheet = wb.active
    
    sheets_created = 0
    
    # First tab: Combined Top 100
    top100_file = "temporalio_top100_combined.csv"
    if verbose:
        print(f"Adding top 100 combined issues from {top100_file}")
    
    headers, rows = read_csv_file(top100_file, verbose)
    if headers and rows:
        if create_worksheet(wb, "Top 100 Combined", headers, rows, verbose):
            sheets_created += 1
    else:
        if verbose:
            print(f"Warning: Could not read {top100_file}, this sheet will be skipped")
    
    # Add individual repository tabs in the specified order
    for repo in REPO_ORDER:
        csv_file = f"issues-{repo}.csv"
        
        if verbose:
            print(f"Adding repository: {repo} from {csv_file}")
        
        headers, rows = read_csv_file(csv_file, verbose)
        if headers and rows:
            # Create a clean sheet name (Excel has sheet name restrictions)
            sheet_name = repo.replace("-", " ").title()
            if len(sheet_name) > 31:  # Excel sheet name limit
                sheet_name = sheet_name[:31]
            
            if create_worksheet(wb, sheet_name, headers, rows, verbose):
                sheets_created += 1
        elif verbose:
            print(f"Skipping {repo} - no data found in {csv_file}")
    
    # Remove the default sheet if we created other sheets
    if sheets_created > 0:
        wb.remove(default_sheet)
    else:
        if verbose:
            print("Warning: No sheets were created, keeping default empty sheet")
        return False
    
    # Save the workbook
    try:
        wb.save(output_file)
        if verbose:
            print(f"Successfully saved {output_file} with {sheets_created} sheets")
        return True
        
    except Exception as e:
        print(f"ERROR: Failed to save {output_file}: {e}", file=sys.stderr)
        return False


def print_file_summary(output_file: str, verbose: bool = False):
    """
    Print a summary of what files were found and processed.
    """
    print(f"\n=== FILE SUMMARY ===")
    
    # Check for top 100 file
    top100_exists = os.path.exists("temporalio_top100_combined.csv")
    print(f"Top 100 Combined: {'✓' if top100_exists else '✗'} temporalio_top100_combined.csv")
    
    # Check for individual repository files
    found_repos = []
    missing_repos = []
    
    for repo in REPO_ORDER:
        csv_file = f"issues-{repo}.csv"
        if os.path.exists(csv_file):
            found_repos.append(repo)
        else:
            missing_repos.append(repo)
    
    print(f"\nRepository CSV files found: {len(found_repos)}")
    for repo in found_repos:
        print(f"  ✓ issues-{repo}.csv")
    
    if missing_repos:
        print(f"\nRepository CSV files missing: {len(missing_repos)}")
        for repo in missing_repos:
            print(f"  ✗ issues-{repo}.csv")
    
    if os.path.exists(output_file):
        file_size = os.path.getsize(output_file)
        size_mb = file_size / (1024 * 1024)
        print(f"\nOutput file: {output_file} ({size_mb:.1f} MB)")
        print(f"Ready for upload to Google Drive and conversion to Google Sheets!")
    else:
        print(f"\nERROR: Output file {output_file} was not created")


def main():
    parser = argparse.ArgumentParser(description="Create Excel workbook from temporal issues CSV files")
    parser.add_argument("--output", default="temporalio_issues_combined.xlsx",
                       help="Output Excel file name (default: temporalio_issues_combined.xlsx)")
    parser.add_argument("--verbose", "-v", action="store_true", 
                       help="Enable verbose output")
    parser.add_argument("--summary", "-s", action="store_true",
                       help="Show summary of files found/missing")
    
    args = parser.parse_args()
    
    if args.verbose:
        print("=== CREATING TEMPORAL ISSUES EXCEL WORKBOOK ===")
        print(f"Expected repository order: {', '.join(REPO_ORDER)}")
        print()
    
    # Create the Excel workbook
    success = create_excel_workbook(args.output, args.verbose)
    
    if not success:
        print("ERROR: Failed to create Excel workbook", file=sys.stderr)
        return 1
    
    # Print summary if requested or if verbose
    if args.summary or args.verbose:
        print_file_summary(args.output, args.verbose)
    
    print(f"\nSUCCESS: Created {args.output}")
    print("Next steps:")
    print("1. Upload this file to Google Drive")
    print("2. Right-click and select 'Open with Google Sheets'")
    print("3. Google Sheets will automatically convert it with all tabs preserved")
    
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
