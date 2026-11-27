import io
import pytest
from datetime import datetime
from PIL import Image
from app.services.ocr_service import (
    normalize_date,
    normalize_canadian_date,
    normalize_amount,
    clean_json_response,
    extract_receipt_data
)

def create_dummy_image_bytes():
    """Generates a small in-memory test image"""
    img = Image.new("RGB", (100, 100), color=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()

def test_normalize_date():
    assert normalize_date("2026-10-15") == "2026-10-15"
    assert normalize_date("10/15/2026") == "2026-10-15"
    assert normalize_date("10-15-2026") == "2026-10-15"
    assert normalize_date("October 15, 2026") == "2026-10-15"
    assert normalize_date("15 Oct 2026") == "2026-10-15"
    # Fallback to valid format when empty
    fallback = normalize_date("")
    assert len(fallback) == 10 and fallback.count("-") == 2

def test_canadian_date_normalization():
    ref = datetime(2026, 11, 8)
    
    # 1. Moneris slip format (YY/MM/DD)
    assert normalize_canadian_date("26/10/24", reference_date=ref) == "2026-10-24"
    
    # 2. Bilingual French Canadian format
    assert normalize_canadian_date("14 AVR 2026", reference_date=ref) == "2026-04-14"
    assert normalize_canadian_date("08 JUIN 2026", reference_date=ref) == "2026-06-08"
    
    # 3. Ambiguous date 04/11/2026 at domestic Canadian retailer (Tim Hortons -> DD/MM/YYYY = 4 Nov 2026)
    assert normalize_canadian_date("04/11/2026", store_name="Tim Hortons", reference_date=ref) == "2026-11-04"
    assert normalize_canadian_date("04/11/2026", store_name="Canadian Tire", reference_date=ref) == "2026-11-04"
    assert normalize_canadian_date("04/11/2026", store_name="Shoppers Drug Mart", reference_date=ref) == "2026-11-04"
    
    # 4. Ambiguous date 04/11/2026 at US chain in Canada (Costco -> MM/DD/YYYY = 11 Apr 2026)
    assert normalize_canadian_date("04/11/2026", store_name="Costco Wholesale", reference_date=ref) == "2026-04-11"
    assert normalize_canadian_date("04/11/2026", store_name="Walmart", reference_date=ref) == "2026-04-11"
    assert normalize_canadian_date("04/11/2026", store_name="Starbucks", reference_date=ref) == "2026-04-11"
    
    # 5. Future Date elimination: 04/12/2026 (Dec 4, 2026 is future relative to ref Nov 8, 2026)
    assert normalize_canadian_date("04/12/2026", store_name="Tim Hortons", reference_date=ref) == "2026-04-12"
    
    # 6. Raw date snippet precedence over generic fallback
    assert normalize_canadian_date("2026-01-01", raw_date_snippet="14/10/26", reference_date=ref) == "2026-10-14"

def test_normalize_amount():
    assert normalize_amount(45.50) == 45.50
    assert normalize_amount(100) == 100.0
    assert normalize_amount("$45.50") == 45.50
    assert normalize_amount(" $ 1,234.56 ") == 1234.56
    assert normalize_amount("Total: 89.99") == 89.99
    assert normalize_amount("invalid") == 0.0

def test_clean_json_response():
    # Direct json
    assert clean_json_response('{"Store": "Target", "Date": "2026-10-24", "Amount": 15.00}') == {
        "Store": "Target", "Date": "2026-10-24", "Amount": 15.00
    }
    # Markdown wrapped
    raw_markdown = """```json
    {
      "Store": "Costco",
      "Date": "2026-10-20",
      "Amount": 182.40
    }
    ```"""
    res = clean_json_response(raw_markdown)
    assert res["Store"] == "Costco"
    assert res["Amount"] == 182.40

    # Embedded in explanatory text
    raw_text = "Here is the extracted information:\n{\"Store\": \"Trader Joe's\", \"Date\": \"2026-10-18\", \"Amount\": 34.22}\nHope this helps!"
    res2 = clean_json_response(raw_text)
    assert res2["Store"] == "Trader Joe's"
    assert res2["Amount"] == 34.22

def test_extract_receipt_data_demo_fallback(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    dummy_bytes = create_dummy_image_bytes()
    result = extract_receipt_data(dummy_bytes)
    assert result.Store != ""
    assert result.Amount > 0
    assert len(result.Date) == 10
    assert result.is_mock is True
