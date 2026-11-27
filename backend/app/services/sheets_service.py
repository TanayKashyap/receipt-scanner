import logging
import re
from collections import defaultdict
from datetime import datetime
from typing import List, Dict, Any, Optional, Tuple

from googleapiclient.discovery import build
from google.oauth2.credentials import Credentials

from app.config import settings
from app.models import ReceiptRecord
from app.services.drive_service import get_or_create_folder, get_drive_service
from app.services.ocr_service import normalize_canadian_date

logger = logging.getLogger(__name__)

def parse_sort_date(date_str: Optional[str]) -> Tuple[int, int, int]:
    """
    Returns a sortable tuple (year, month, day) from any date string.
    Ensures strict chronological sorting of receipt charges under each store.
    """
    if not date_str or not isinstance(date_str, str):
        return (9999, 99, 99)
    clean = date_str.strip()
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", clean)
    if m:
        try:
            return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    try:
        norm = normalize_canadian_date(clean)
        m2 = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", norm)
        if m2:
            return (int(m2.group(1)), int(m2.group(2)), int(m2.group(3)))
    except Exception:
        pass
    return (9999, 99, 99)

def build_sheet_rows_and_formatting(
    records: List[ReceiptRecord],
    target_sheet_id: int = 0,
    today_str: Optional[str] = None
) -> Tuple[List[List[Any]], List[Dict[str, Any]], Dict[str, List[ReceiptRecord]], List[str], float]:
    """
    Builds the structured row data and Google Sheets format batch requests.
    - Groups receipts by Store
    - Sorts charges chronologically by Date
    - Adds dynamic Store Total rows: =SUM(C{start}:C{end})
    - Adds dynamic OVERALL TOTAL row: =SUM(C{store1},C{store2},...)
    """
    now_str = today_str or datetime.now().strftime("%Y-%m-%d")
    total_amount = sum(r.Amount for r in records)

    # 1. Group records by Store and sort chronologically by Date
    grouped_by_store: Dict[str, List[ReceiptRecord]] = defaultdict(list)
    for record in records:
        store_name = record.Store.strip() if record.Store else "Uncategorized"
        grouped_by_store[store_name].append(record)

    for store_name in grouped_by_store:
        grouped_by_store[store_name].sort(key=lambda r: parse_sort_date(r.Date))

    sorted_store_names = sorted(grouped_by_store.keys(), key=lambda s: s.lower())

    # 2. Build rows
    rows: List[List[Any]] = [
        [f"Receipts Expense Report (CAD) — {now_str}", "", "", "", ""],
        [f"Exported via Receipt Scanner PWA | Total Entries: {len(records)} | Total Spent: ${total_amount:,.2f} CAD", "", "", "", ""],
        ["", "", "", "", ""],
        ["Store / Merchant", "Transaction Date", "Amount (CAD)", "Image Link", "Notes"]
    ]

    format_requests: List[Dict[str, Any]] = []
    current_row_idx = 4  # 0-indexed: row 4 is line 5 in sheets
    store_total_sheet_rows: List[int] = []

    for store in sorted_store_names:
        store_records = grouped_by_store[store]

        # Store Group Header Row (e.g. Row 5)
        rows.append([f"🏬 {store}", "", "", "", f"{len(store_records)} charges"])
        format_requests.append({
            "repeatCell": {
                "range": {
                    "sheetId": target_sheet_id,
                    "startRowIndex": current_row_idx,
                    "endRowIndex": current_row_idx + 1,
                    "startColumnIndex": 0,
                    "endColumnIndex": 5
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 0.93, "green": 0.97, "blue": 0.94}, # Soft emerald
                        "textFormat": {"bold": True, "foregroundColor": {"red": 0.05, "green": 0.25, "blue": 0.15}}
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat)"
            }
        })
        current_row_idx += 1

        first_charge_sheet_row = current_row_idx + 1  # 1-indexed line number in Sheets

        # Individual Receipt Rows (strictly sorted chronologically by date)
        for item in store_records:
            img_link = item.Drive_Image_URL or "N/A"
            rows.append([
                store,
                item.Date or "Unknown",
                item.Amount,
                img_link,
                item.notes or ""
            ])
            current_row_idx += 1

        last_charge_sheet_row = current_row_idx  # 1-indexed line number in Sheets

        # Store Total Row
        store_total_sheet_row = current_row_idx + 1
        store_total_sheet_rows.append(store_total_sheet_row)
        store_total_formula = f"=SUM(C{first_charge_sheet_row}:C{last_charge_sheet_row})"

        rows.append([
            f"Total for {store}",
            f"Store Total ({len(store_records)} charges)",
            store_total_formula,
            "",
            ""
        ])

        format_requests.append({
            "repeatCell": {
                "range": {
                    "sheetId": target_sheet_id,
                    "startRowIndex": current_row_idx,
                    "endRowIndex": current_row_idx + 1,
                    "startColumnIndex": 0,
                    "endColumnIndex": 5
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 0.96, "green": 0.97, "blue": 0.98},
                        "textFormat": {"bold": True, "foregroundColor": {"red": 0.1, "green": 0.2, "blue": 0.3}},
                        "borders": {
                            "top": {"style": "SOLID", "color": {"red": 0.75, "green": 0.75, "blue": 0.75}},
                            "bottom": {"style": "SOLID", "color": {"red": 0.75, "green": 0.75, "blue": 0.75}}
                        }
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat,borders)"
            }
        })
        current_row_idx += 1

        # Spacer row
        rows.append(["", "", "", "", ""])
        current_row_idx += 1

    # OVERALL TOTAL Row
    grand_total_row_idx = current_row_idx
    if store_total_sheet_rows:
        store_cells = [f"C{r}" for r in store_total_sheet_rows]
        overall_total_formula = f"=SUM({','.join(store_cells)})"
    else:
        overall_total_formula = "=0.00"

    rows.append([
        "OVERALL TOTAL (CAD)",
        f"All {len(records)} charges across {len(sorted_store_names)} stores",
        overall_total_formula,
        "",
        ""
    ])

    format_requests.append({
        "repeatCell": {
            "range": {
                "sheetId": target_sheet_id,
                "startRowIndex": grand_total_row_idx,
                "endRowIndex": grand_total_row_idx + 1,
                "startColumnIndex": 0,
                "endColumnIndex": 5
            },
            "cell": {
                "userEnteredFormat": {
                    "backgroundColor": {"red": 0.08, "green": 0.14, "blue": 0.22}, # Dark navy
                    "textFormat": {"bold": True, "fontSize": 12, "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}},
                    "borders": {
                        "top": {"style": "SOLID", "color": {"red": 0.3, "green": 0.4, "blue": 0.5}},
                        "bottom": {"style": "DOUBLE", "color": {"red": 0.0, "green": 0.0, "blue": 0.0}}
                    }
                }
            },
            "fields": "userEnteredFormat(backgroundColor,textFormat,borders)"
        }
    })

    return rows, format_requests, grouped_by_store, sorted_store_names, total_amount

def get_sheets_service(access_token: str):
    """Build Google Sheets API client using user's OAuth access token"""
    credentials = Credentials(token=access_token)
    return build("sheets", "v4", credentials=credentials)

def export_receipts_to_sheet(
    access_token: str,
    records: List[ReceiptRecord],
    sheet_title: Optional[str] = None
) -> Dict[str, Any]:
    """
    Groups receipt records by Store, sorts by Date chronologically within each group,
    calculates store totals and an overall grand total with formulas,
    creates a formatted Google Sheet in Receipt_Scanner_App folder,
    applies professional formatting (frozen header, bold headers, currency formats, store totals, overall total),
    and returns spreadsheet details with direct link.
    """
    today_str = datetime.now().strftime("%Y-%m-%d")
    actual_title = sheet_title or f"Receipts_Export_{today_str}"

    rows, format_requests, grouped_by_store, sorted_store_names, total_amount = build_sheet_rows_and_formatting(
        records=records,
        target_sheet_id=0,
        today_str=today_str
    )

    # Demo / Mock check
    if access_token.startswith("demo_") or access_token == "mock_token":
        logger.info("Using simulated Google Sheets export for demo token.")
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        simulated_id = f"demo_sheets_id_{timestamp}"
        return {
            "spreadsheet_id": simulated_id,
            "spreadsheet_url": f"https://docs.google.com/spreadsheets/d/{simulated_id}/edit",
            "title": actual_title,
            "records_count": len(records),
            "stores_count": len(sorted_store_names),
            "total_amount": round(total_amount, 2),
            "folder_id": "demo_root_folder_id"
        }

    try:
        drive_service = get_drive_service(access_token)
        sheets_service = get_sheets_service(access_token)
        
        # 1. Get or create parent folder in user's Drive
        root_folder_id = get_or_create_folder(drive_service, folder_name=settings.DRIVE_APP_FOLDER)
        
        # 2. Create Spreadsheet using Google Sheets API
        spreadsheet_body = {
            "properties": {
                "title": actual_title
            }
        }
        created_sheet = sheets_service.spreadsheets().create(
            body=spreadsheet_body,
            fields="spreadsheetId,spreadsheetUrl,sheets(properties(sheetId,title))"
        ).execute()
        
        spreadsheet_id = created_sheet["spreadsheetId"]
        spreadsheet_url = created_sheet.get(
            "spreadsheetUrl", 
            f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
        )
        
        # Extract first sheet properties (sheetId and localized title)
        first_sheet = created_sheet["sheets"][0]["properties"]
        target_sheet_id = first_sheet.get("sheetId", 0)
        target_sheet_title = first_sheet.get("title", "Sheet1")
        
        # Move spreadsheet into the Receipt_Scanner_App folder
        try:
            drive_service.files().update(
                fileId=spreadsheet_id,
                addParents=root_folder_id,
                fields="id, parents"
            ).execute()
        except Exception as move_err:
            logger.warning(f"Could not move sheet to folder (still created in root): {move_err}")
        
        # Re-generate with the actual target_sheet_id if non-zero
        if target_sheet_id != 0:
            rows, format_requests, grouped_by_store, sorted_store_names, total_amount = build_sheet_rows_and_formatting(
                records=records,
                target_sheet_id=target_sheet_id,
                today_str=today_str
            )
        
        # 3. Push row values to Sheet
        target_range = f"'{target_sheet_title}'!A1"
        value_range = {
            "range": target_range,
            "majorDimension": "ROWS",
            "values": rows
        }
        sheets_service.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=target_range,
            valueInputOption="USER_ENTERED",
            body=value_range
        ).execute()
        
        # 4. Global styling requests
        # Title styling (Row 1)
        format_requests.append({
            "repeatCell": {
                "range": {"sheetId": target_sheet_id, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 5},
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 0.06, "green": 0.09, "blue": 0.16}, # Dark slate #0f172a
                        "textFormat": {"bold": True, "fontSize": 14, "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}}
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat)"
            }
        })
        
        # Table Header styling (Row 4 - index 3)
        format_requests.append({
            "repeatCell": {
                "range": {"sheetId": target_sheet_id, "startRowIndex": 3, "endRowIndex": 4, "startColumnIndex": 0, "endColumnIndex": 5},
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 0.12, "green": 0.16, "blue": 0.25}, # #1f2937
                        "textFormat": {"bold": True, "fontSize": 11, "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}},
                        "horizontalAlignment": "LEFT"
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment)"
            }
        })
        
        # Currency formatting for Amount column (Column C / Index 2) across all data and totals
        format_requests.append({
            "repeatCell": {
                "range": {"sheetId": target_sheet_id, "startRowIndex": 4, "endRowIndex": len(rows), "startColumnIndex": 2, "endColumnIndex": 3},
                "cell": {
                    "userEnteredFormat": {
                        "numberFormat": {"type": "CURRENCY", "pattern": "$#,##0.00"},
                        "horizontalAlignment": "RIGHT"
                    }
                },
                "fields": "userEnteredFormat(numberFormat,horizontalAlignment)"
            }
        })
        
        # Freeze top 4 rows
        format_requests.append({
            "updateSheetProperties": {
                "properties": {
                    "sheetId": target_sheet_id,
                    "gridProperties": {
                        "frozenRowCount": 4
                    }
                },
                "fields": "gridProperties.frozenRowCount"
            }
        })
        
        # Auto-resize column widths
        format_requests.append({
            "autoResizeDimensions": {
                "dimensions": {
                    "sheetId": target_sheet_id,
                    "dimension": "COLUMNS",
                    "startIndex": 0,
                    "endIndex": 5
                }
            }
        })
        
        # Execute batch format update
        sheets_service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": format_requests}
        ).execute()
        
        logger.info(f"Successfully generated formatted Google Sheet: {spreadsheet_id}")
        
        return {
            "spreadsheet_id": spreadsheet_id,
            "spreadsheet_url": spreadsheet_url,
            "title": actual_title,
            "records_count": len(records),
            "stores_count": len(sorted_store_names),
            "total_amount": round(total_amount, 2),
            "folder_id": root_folder_id
        }
        
    except Exception as e:
        logger.error(f"Google Sheets export failed: {e}")
        raise RuntimeError(f"Google Sheets export failed: {str(e)}")
