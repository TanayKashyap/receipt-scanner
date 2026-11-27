import io
import re
import json
import logging
from datetime import datetime
from typing import Dict, Any, Tuple, Optional, List, Set
from PIL import Image, ImageOps

from app.config import settings
from app.models import ReceiptExtractionResult

logger = logging.getLogger(__name__)

EXTRACTION_PROMPT_TEMPLATE = """You are an expert financial receipt OCR AI specializing in English Canada retail and dining receipts.
Analyze this receipt image with extreme precision and extract these fields:

1. "Store": The name of the store, business, merchant, or restaurant.
   - Look at the top header, banner, logo, or transaction header.
   - Examples of Canadian merchants: "Tim Hortons", "Shoppers Drug Mart", "Costco Wholesale", "Canadian Tire", "Loblaws", "No Frills", "Walmart", "Metro", "Sobeys", "Starbucks", "Dollarama", "LCBO", "Rexall".

2. "Raw_Date": The EXACT date text snippet as printed on the receipt without reformatting (e.g., "14/10/26", "24-OCT-2026", "11/04/2026 13:45", "OCT 15 2026", "26/04/18").

3. "Date": The normalized date formatted strictly as "YYYY-MM-DD".
   - All receipts are from English Canada (CAD currency).
   - Follow Canadian date conventions carefully:
     * Alphanumeric dates with month names/abbreviations (e.g., OCT, NOV, AVR, JUIN) take highest precedence.
     * Canadian Moneris / debit/credit terminal slips print "YY/MM/DD" (e.g., "26/10/24" means October 24, 2026).
     * If pure numeric (e.g., "04/11/2026"): Canadian domestic retailers (Tim Hortons, Shoppers, Loblaws, Canadian Tire, Metro, Sobeys, LCBO) typically use DD/MM/YYYY. US chains operating in Canada (Costco, Walmart, Starbucks, McDonald's) often print MM/DD/YYYY.
     * Crucial: Receipts cannot be printed in the future! The date must not be later than today ({current_date}).
     * If date is completely illegible or missing, use: {current_date}

4. "Amount": The final total amount paid or charged in Canadian Dollars (CAD) as a positive decimal float number (e.g. 14.85).
   - Look specifically for "TOTAL", "GRAND TOTAL", "AMOUNT PAID", "TOTAL DUE", or the credit/debit card charged/approved amount.
   - Extract the full number with dollars and cents (e.g., 28.50).
   - Strip all currency signs ($/CAD), commas, or spaces.

Return ONLY strictly valid JSON matching this schema:
{{
  "Store": "Store Name",
  "Raw_Date": "exact date string from receipt",
  "Date": "YYYY-MM-DD",
  "Amount": 0.00
}}
No other text, comments, or explanations."""

# Retailer heuristics for Canadian market disambiguation
US_CHAINS_IN_CANADA: Set[str] = {
    "costco", "costco wholesale", "walmart", "starbucks", "starbucks coffee",
    "mcdonald's", "mcdonalds", "home depot", "the home depot", "target",
    "subway", "best buy", "apple", "amazon", "whole foods", "whole foods market",
    "marshalls", "tjx", "winners", "homesense"
}

CANADIAN_DOMESTIC_CHAINS: Set[str] = {
    "tim hortons", "tims", "tim horton", "shoppers drug mart", "shoppers",
    "pharmaprix", "loblaws", "loblaw", "no frills", "real canadian superstore",
    "superstore", "canadian tire", "metro", "sobeys", "lcbo", "rexall",
    "dollarama", "food basics", "freshco", "farm boy", "giant tiger",
    "petro-canada", "petro canada", "esso", "circle k", "couche-tard",
    "longo's", "longos", "fortinos", "zehrs", "valumart", "iga"
}

CANADIAN_MONTH_MAP: Dict[str, int] = {
    # English full
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    # English abbrev
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
    # French full & abbrev (frequent on bilingual Canadian receipts)
    "janvier": 1, "janv": 1, "fevrier": 2, "février": 2, "fev": 2, "fév": 2, "fevr": 2, "févr": 2,
    "mars": 3, "avril": 4, "avr": 4, "mai": 5, "juin": 6, "juillet": 7, "juil": 7, "juill": 7,
    "aout": 8, "août": 8, "aou": 8, "septembre": 9, "octobre": 10, "novembre": 11, "decembre": 12, "décembre": 12, "déc": 12,
    # 2-letter Moneris / POS slips
    "ja": 1, "fe": 2, "mr": 3, "al": 4, "ma": 5, "jn": 6, "jl": 7, "au": 8, "se": 9, "oc": 10, "no": 11, "de": 12
}

def _to_valid_date(year: int, month: int, day: int) -> Optional[datetime]:
    """Helper to safely construct datetime or return None if invalid calendar date"""
    try:
        if year < 100:
            year = 2000 + year if year <= 50 else 1900 + year
        if year < 2000 or year > 2099:
            return None
        return datetime(year, month, day)
    except (ValueError, TypeError):
        return None

def normalize_canadian_date(
    date_str: Optional[str],
    raw_date_snippet: Optional[str] = None,
    store_name: Optional[str] = None,
    reference_date: Optional[datetime] = None
) -> str:
    """
    Robust date normalizer tailored specifically for English Canada receipts.
    Handles ISO, Moneris POS terminal slips (YY/MM/DD), English and French bilingual months,
    day > 12 disambiguation, future date rejection, and store-specific defaults.
    """
    ref_date = reference_date or datetime.now()
    fallback_date = ref_date.strftime("%Y-%m-%d")

    candidates: List[str] = []
    if raw_date_snippet and str(raw_date_snippet).strip():
        candidates.append(str(raw_date_snippet).strip())
    if date_str and str(date_str).strip() and str(date_str).strip() not in candidates:
        candidates.append(str(date_str).strip())

    if not candidates:
        return fallback_date

    clean_store = (store_name or "").lower().strip()
    is_us_chain = any(chain in clean_store for chain in US_CHAINS_IN_CANADA)

    for cand in candidates:
        # Strip trailing timestamps like "14:22:10" or "T14:22:10"
        text = re.sub(r"[T\s]+\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?.*$", "", cand).strip()

        # 1. ISO format: YYYY-MM-DD or YYYY/MM/DD or YYYY.MM.DD
        iso_m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$", text)
        if iso_m:
            dt = _to_valid_date(int(iso_m.group(1)), int(iso_m.group(2)), int(iso_m.group(3)))
            if dt:
                return dt.strftime("%Y-%m-%d")

        # 2. Alphanumeric Month patterns
        # Pattern 2a: DD-MMM-YYYY or DD MMM YYYY (e.g. 14-OCT-2026, 14 Oct 2026, 14-OCT-26, 14 AVR 2026)
        alpha_m1 = re.match(r"^(\d{1,2})[-/\s]+([A-Za-zÀ-ÿ]{2,10})[-/,\s]+(\d{2,4})$", text)
        if alpha_m1:
            day_v = int(alpha_m1.group(1))
            m_str = alpha_m1.group(2).lower()
            year_v = int(alpha_m1.group(3))
            if m_str in CANADIAN_MONTH_MAP:
                dt = _to_valid_date(year_v, CANADIAN_MONTH_MAP[m_str], day_v)
                if dt:
                    return dt.strftime("%Y-%m-%d")

        # Pattern 2b: MMM-DD-YYYY or MMM DD, YYYY (e.g. OCT 14, 2026, October 14 2026, Oct-14-26)
        alpha_m2 = re.match(r"^([A-Za-zÀ-ÿ]{2,10})[-/\s]+(\d{1,2})[-/,\s]+(\d{2,4})$", text)
        if alpha_m2:
            m_str = alpha_m2.group(1).lower()
            day_v = int(alpha_m2.group(2))
            year_v = int(alpha_m2.group(3))
            if m_str in CANADIAN_MONTH_MAP:
                dt = _to_valid_date(year_v, CANADIAN_MONTH_MAP[m_str], day_v)
                if dt:
                    return dt.strftime("%Y-%m-%d")

        # Pattern 2c: YYYY-MMM-DD or YYYY MMM DD (e.g. 2026-OCT-14)
        alpha_m3 = re.match(r"^(\d{4})[-/\s]+([A-Za-zÀ-ÿ]{2,10})[-/\s]+(\d{1,2})$", text)
        if alpha_m3:
            year_v = int(alpha_m3.group(1))
            m_str = alpha_m3.group(2).lower()
            day_v = int(alpha_m3.group(3))
            if m_str in CANADIAN_MONTH_MAP:
                dt = _to_valid_date(year_v, CANADIAN_MONTH_MAP[m_str], day_v)
                if dt:
                    return dt.strftime("%Y-%m-%d")

        # 3. Numeric formats: 3 numeric groups separated by / or - or .
        num_m = re.match(r"^(\d{1,4})[-/.](\d{1,2})[-/.](\d{1,4})$", text)
        if num_m:
            p1 = int(num_m.group(1))
            p2 = int(num_m.group(2))
            p3 = int(num_m.group(3))

            # Case A: Year is first (YYYY-MM-DD or YY/MM/DD Moneris)
            if p1 >= 1000:
                dt = _to_valid_date(p1, p2, p3)
                if dt:
                    return dt.strftime("%Y-%m-%d")
            elif p1 >= 20 and p1 <= 40 and p3 <= 31 and p2 <= 12:
                # Moneris YY/MM/DD vs DD/MM/YY
                dt_moneris = _to_valid_date(p1, p2, p3)
                dt_dmy = _to_valid_date(p3, p2, p1)
                
                valid_moneris = dt_moneris and dt_moneris <= ref_date
                valid_dmy = dt_dmy and dt_dmy <= ref_date

                if valid_moneris and not valid_dmy:
                    return dt_moneris.strftime("%Y-%m-%d")
                elif valid_dmy and not valid_moneris:
                    return dt_dmy.strftime("%Y-%m-%d")
                elif dt_moneris:
                    return dt_moneris.strftime("%Y-%m-%d")

            # Case B: Year is third (p3 is 4-digit or 2-digit)
            year_val = p3
            if year_val < 100:
                year_val = 2000 + year_val if year_val <= 50 else 1900 + year_val

            # Subcase B1: p1 > 12 and p2 <= 12 -> Unambiguously DD/MM/YYYY
            if p1 > 12 and p2 <= 12:
                dt = _to_valid_date(year_val, p2, p1)
                if dt:
                    return dt.strftime("%Y-%m-%d")

            # Subcase B2: p1 <= 12 and p2 > 12 -> Unambiguously MM/DD/YYYY
            if p1 <= 12 and p2 > 12:
                dt = _to_valid_date(year_val, p1, p2)
                if dt:
                    return dt.strftime("%Y-%m-%d")

            # Subcase B3: Both p1 <= 12 and p2 <= 12 (Ambiguous case)
            if p1 <= 12 and p2 <= 12:
                dt_dmy = _to_valid_date(year_val, p2, p1) # DD/MM/YYYY
                dt_mdy = _to_valid_date(year_val, p1, p2) # MM/DD/YYYY

                # Future Date Rule: Receipts cannot be in the future!
                dmy_in_future = bool(dt_dmy and dt_dmy > ref_date)
                mdy_in_future = bool(dt_mdy and dt_mdy > ref_date)

                if dmy_in_future and not mdy_in_future and dt_mdy:
                    return dt_mdy.strftime("%Y-%m-%d")
                if mdy_in_future and not dmy_in_future and dt_dmy:
                    return dt_dmy.strftime("%Y-%m-%d")

                # Store Context Rule
                if is_us_chain and dt_mdy:
                    return dt_mdy.strftime("%Y-%m-%d")
                if dt_dmy:
                    return dt_dmy.strftime("%Y-%m-%d")
                elif dt_mdy:
                    return dt_mdy.strftime("%Y-%m-%d")

    # Fallback if already valid YYYY-MM-DD
    if date_str and re.match(r"^\d{4}-\d{2}-\d{2}$", date_str.strip()):
        return date_str.strip()

    return fallback_date

def normalize_date(
    date_str: str,
    raw_date: Optional[str] = None,
    store: Optional[str] = None,
    reference_date: Optional[datetime] = None
) -> str:
    """Backward-compatible wrapper for normalize_canadian_date"""
    return normalize_canadian_date(
        date_str=date_str,
        raw_date_snippet=raw_date,
        store_name=store,
        reference_date=reference_date
    )

def normalize_amount(amount_val: Any) -> float:
    """Normalize amount to float (CAD)"""
    if isinstance(amount_val, (int, float)):
        return round(float(amount_val), 2)
    
    if isinstance(amount_val, str):
        # Remove CAD, $, commas, spaces
        cleaned = re.sub(r"[^\d.-]", "", amount_val)
        try:
            return round(float(cleaned), 2)
        except ValueError:
            pass
            
    return 0.0

def _extract_field(data: dict, *keys: str) -> Any:
    """Helper to extract field value case-insensitively with synonyms"""
    if not isinstance(data, dict):
        return None
    for k in keys:
        for dk, dv in data.items():
            if dk.lower() == k.lower() and dv is not None:
                return dv
    return None

def clean_json_response(raw_text: str) -> Dict[str, Any]:
    """Extract and parse JSON from model response text"""
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.MULTILINE)
        text = re.sub(r"\s*```$", "", text, flags=re.MULTILINE)
        text = text.strip()
        
    try:
        data = json.loads(text)
        if isinstance(data, list) and len(data) > 0 and isinstance(data[0], dict):
            return data[0]
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        # Check if response contains a JSON list of dicts: [{...}]
        list_match = re.search(r"\[\s*\{.*?\}\s*\]", text, re.DOTALL)
        if list_match:
            try:
                arr = json.loads(list_match.group(0))
                if len(arr) > 0 and isinstance(arr[0], dict):
                    return arr[0]
            except Exception:
                pass
        # Check if response contains a single JSON dict: {...}
        match = re.search(r"\{[^{}]*\}", text, re.DOTALL)
        if match:
            return json.loads(match.group(0))
        raise ValueError(f"Could not parse valid JSON from response: {text[:200]}")
    return {}

def extract_receipt_data(image_bytes: bytes, mime_type: str = "image/jpeg") -> ReceiptExtractionResult:
    """
    Extract Store, Date, and Amount (CAD) from receipt image using Gemini API.
    Optimized for high-speed, low-latency, and low token cost.
    """
    api_key = settings.GEMINI_API_KEY.strip()
    is_key_missing = (
        not api_key or
        api_key == "your_gemini_api_key_here" or
        len(api_key) < 10
    )

    if is_key_missing:
        logger.warning("Gemini API key not configured. Returning simulated CAD demo extraction.")
        img_len = len(image_bytes)
        # Canadian merchant mock stores
        mock_stores = ["Tim Hortons", "Loblaws", "Shoppers Drug Mart", "Canadian Tire", "Metro", "Costco Wholesale"]
        mock_store = mock_stores[img_len % len(mock_stores)]
        mock_amount = round(12.75 + (img_len % 65) + 0.49, 2)
        
        return ReceiptExtractionResult(
            Store=mock_store,
            Date=datetime.now().strftime("%Y-%m-%d"),
            Amount=mock_amount,
            Raw_Date=datetime.now().strftime("%d/%m/%Y"),
            is_mock=True,
            raw_response="Demo Mode: Set GEMINI_API_KEY in backend/.env to use live Gemini model."
        )

    # Validate, orient, and optimize image with Pillow for fast, highly accurate inference
    try:
        pil_image = Image.open(io.BytesIO(image_bytes))
        # Crucial for mobile cameras: auto-rotate based on EXIF orientation so receipts are upright
        try:
            pil_image = ImageOps.exif_transpose(pil_image)
        except Exception:
            pass

        if pil_image.mode not in ("RGB", "L"):
            pil_image = pil_image.convert("RGB")
            
        # Ensure high resolution for crisp OCR of small receipt digits
        max_dim = 2000
        if max(pil_image.size) > max_dim:
            pil_image.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            
    except Exception as e:
        raise ValueError(f"Invalid image file: {str(e)}")

    try:
        import google.generativeai as genai
        genai.configure(api_key=api_key)
        
        current_date = datetime.now().strftime("%Y-%m-%d")
        extraction_prompt = EXTRACTION_PROMPT_TEMPLATE.format(current_date=current_date)

        # Prioritize fast, high-accuracy Flash models with graceful fallbacks
        candidate_models = [
            settings.GEMINI_MODEL,
            "gemini-3.5-flash-lite",
            "gemini-flash-lite-latest",
            "gemini-3.8-flash",
            "gemini-3.5-flash",
            "gemini-flash-latest"
        ]
        candidate_models = list(dict.fromkeys(candidate_models))
        
        last_error = None
        for model_name in candidate_models:
            try:
                model = genai.GenerativeModel(
                    model_name=model_name,
                    generation_config={
                        "temperature": 0.0,       # 0.0 temperature for deterministic extraction
                        "max_output_tokens": 500, # Safe output token budget
                        "response_mime_type": "application/json"
                    }
                )
                
                response = model.generate_content([
                    extraction_prompt,
                    pil_image
                ])
                
                raw_text = response.text or "{}"
                parsed = clean_json_response(raw_text)
                
                store_val = _extract_field(parsed, "Store", "store", "merchant", "vendor", "business", "name")
                if not store_val or str(store_val).strip().lower() in ("none", "null", ""):
                    store = "Unknown Store"
                else:
                    store = str(store_val).strip()
                
                raw_date_val = _extract_field(parsed, "Raw_Date", "raw_date", "RawDate", "rawDate")
                date_raw = _extract_field(parsed, "Date", "date", "transaction_date", "receipt_date")
                
                date_val = normalize_canadian_date(
                    date_str=str(date_raw) if date_raw else None,
                    raw_date_snippet=str(raw_date_val) if raw_date_val else None,
                    store_name=store
                )

                amount_raw = _extract_field(parsed, "Amount", "amount", "total", "grand_total", "total_amount", "balance")
                amount_val = normalize_amount(amount_raw if amount_raw is not None else 0.0)
                
                return ReceiptExtractionResult(
                    Store=store,
                    Date=date_val,
                    Amount=amount_val,
                    Raw_Date=str(raw_date_val).strip() if raw_date_val else date_val,
                    is_mock=False,
                    raw_response=raw_text
                )
            except Exception as model_err:
                last_error = model_err
                logger.warning(f"Model {model_name} failed: {model_err}, trying fallback...")
                continue
                
        raise RuntimeError(f"All Gemini models failed. Last error: {str(last_error)}")

    except Exception as e:
        logger.error(f"Gemini OCR extraction failed: {e}")
        raise RuntimeError(f"Receipt extraction failed: {str(e)}")
