import pytest
from app.models import ReceiptRecord
from app.services.drive_service import upload_receipt_image
from app.services.sheets_service import export_receipts_to_sheet, build_sheet_rows_and_formatting

def test_drive_upload_demo_token():
    dummy_bytes = b"fake-jpeg-image-bytes"
    res = upload_receipt_image(
        access_token="demo_token_123",
        image_bytes=dummy_bytes,
        filename="Test_Receipt.jpg",
        store="Trader Joe's",
        date="2026-10-25",
        amount=42.50
    )
    assert res["file_id"].startswith("demo_drive_file_")
    assert "drive.google.com" in res["webViewLink"]
    assert res["folder_id"] == "demo_images_folder_id"

def test_sheets_export_grouping_and_subtotals():
    records = [
        ReceiptRecord(Store="Target", Date="2026-10-20", Amount=25.00, Drive_Image_URL="http://img1"),
        ReceiptRecord(Store="Whole Foods", Date="2026-10-18", Amount=50.00, Drive_Image_URL="http://img2"),
        ReceiptRecord(Store="Target", Date="2026-10-15", Amount=15.00, Drive_Image_URL="http://img3"),
    ]
    
    res = export_receipts_to_sheet(
        access_token="demo_token_456",
        records=records,
        sheet_title="Test_Export_2026"
    )
    
    assert res["records_count"] == 3
    assert res["stores_count"] == 2
    assert res["total_amount"] == 90.00
    assert "docs.google.com/spreadsheets" in res["spreadsheet_url"]
    assert res["title"] == "Test_Export_2026"

def test_sheets_chronological_sorting_and_totals():
    # Provide records out of order
    records = [
        ReceiptRecord(Store="Tim Hortons", Date="2026-11-04", Amount=4.50),
        ReceiptRecord(Store="Tim Hortons", Date="2026-09-12", Amount=3.25),
        ReceiptRecord(Store="Tim Hortons", Date="2026-10-20", Amount=5.75),
        ReceiptRecord(Store="Costco Wholesale", Date="2026-10-25", Amount=180.00),
        ReceiptRecord(Store="Costco Wholesale", Date="2026-08-15", Amount=95.50),
    ]

    rows, format_requests, grouped_by_store, sorted_stores, total_amount = build_sheet_rows_and_formatting(
        records=records,
        target_sheet_id=0,
        today_str="2026-11-08"
    )

    # 1. Verify chronological sorting under Tim Hortons
    tims_records = grouped_by_store["Tim Hortons"]
    assert len(tims_records) == 3
    assert tims_records[0].Date == "2026-09-12"
    assert tims_records[1].Date == "2026-10-20"
    assert tims_records[2].Date == "2026-11-04"

    # 2. Verify chronological sorting under Costco Wholesale
    costco_records = grouped_by_store["Costco Wholesale"]
    assert len(costco_records) == 2
    assert costco_records[0].Date == "2026-08-15"
    assert costco_records[1].Date == "2026-10-25"

    # 3. Verify store total rows exist in the generated rows
    costco_total_row = None
    tims_total_row = None
    overall_total_row = None

    for r in rows:
        if len(r) > 0 and r[0] == "Total for Costco Wholesale":
            costco_total_row = r
        if len(r) > 0 and r[0] == "Total for Tim Hortons":
            tims_total_row = r
        if len(r) > 0 and r[0] == "OVERALL TOTAL (CAD)":
            overall_total_row = r

    assert costco_total_row is not None
    assert "Store Total (2 charges)" in costco_total_row[1]
    assert costco_total_row[2].startswith("=SUM(C")

    assert tims_total_row is not None
    assert "Store Total (3 charges)" in tims_total_row[1]
    assert tims_total_row[2].startswith("=SUM(C")

    # 4. Verify overall total row exists and references the store total cells
    assert overall_total_row is not None
    assert "across 2 stores" in overall_total_row[1]
    assert overall_total_row[2].startswith("=SUM(C")
    assert "," in overall_total_row[2]  # Should sum multiple store total cells
