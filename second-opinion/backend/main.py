import base64
import binascii
import collections
import json
import logging
import math
import os
import threading
import time
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel

load_dotenv()

MODEL = "gemini-2.5-flash"
MAX_TEXT_CHARS = 20_000
# 3 MiB: base64 adds ~33%, which keeps the request under Vercel's 4.5 MB body limit.
MAX_FILE_BYTES = 3 * 1024 * 1024
MAX_BASE64_CHARS = 4 * math.ceil(MAX_FILE_BYTES / 3)
ALLOWED_MEDIA_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/heic",
    "image/heif",
    "application/pdf",
}
DEFAULT_RATE_LIMIT_PER_MINUTE = 10
DEFAULT_RATE_LIMIT_PER_DAY = 100
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_DAY_SECONDS = 24 * 60 * 60
MAX_RATE_LIMIT_CLIENTS = 10_000

logger = logging.getLogger(__name__)

app = FastAPI(title="Second Opinion")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_client = None
_client_lock = threading.Lock()

# Ordered by most recent request so stale or excess clients can be discarded.
_rate_limit_entries = collections.OrderedDict()
_rate_limit_lock = threading.Lock()

# Assume regional labor rate $100-$180/hr.
REFERENCE_TABLE = [
    {"job": "Front brake pads (per axle)", "parts": "$40–$90", "labor_hrs": "1.0–1.5", "commonly_upsold": False, "needs_inspection": False},
    {"job": "Brake rotors (pair)", "parts": "$80–$200", "labor_hrs": "included with pads", "commonly_upsold": False, "needs_inspection": False},
    {"job": "Synthetic oil change", "parts": "—", "labor_hrs": "—", "fair_total": "$60–$100", "commonly_upsold": False, "needs_inspection": False},
    {"job": "Engine air filter", "parts": "$15–$40", "labor_hrs": "0.2", "commonly_upsold": True, "needs_inspection": False},
    {"job": "Cabin air filter", "parts": "$15–$35", "labor_hrs": "0.3", "commonly_upsold": True, "needs_inspection": False},
    {"job": "Engine flush", "parts": "—", "labor_hrs": "—", "fair_total": "$80–$150", "commonly_upsold": True, "needs_inspection": False},
    {"job": "Fuel system flush", "parts": "—", "labor_hrs": "—", "fair_total": "$80–$160", "commonly_upsold": True, "needs_inspection": False},
    {"job": "Coolant flush", "parts": "—", "labor_hrs": "—", "fair_total": "$100–$180", "commonly_upsold": True, "needs_inspection": False},
    {"job": "Transmission flush", "parts": "—", "labor_hrs": "—", "fair_total": "$150–$300", "commonly_upsold": True, "needs_inspection": False},
    {"job": "Battery replacement", "parts": "$120–$250", "labor_hrs": "0.3", "commonly_upsold": False, "needs_inspection": False},
    {"job": "Spark plugs (4-cyl)", "parts": "$30–$80", "labor_hrs": "1.0–2.0", "commonly_upsold": False, "needs_inspection": False},
    {"job": "Serpentine belt", "parts": "$25–$75", "labor_hrs": "0.8–1.2", "commonly_upsold": False, "needs_inspection": False},
    {"job": "Alternator", "parts": "$150–$400", "labor_hrs": "1.5–2.5", "commonly_upsold": False, "needs_inspection": False},
    {"job": "Wheel alignment", "parts": "—", "labor_hrs": "—", "fair_total": "$80–$150", "commonly_upsold": False, "needs_inspection": False},
    {"job": "Tire rotation", "parts": "—", "labor_hrs": "—", "fair_total": "$20–$50", "commonly_upsold": True, "needs_inspection": False},
    {"job": "Control arm replacement", "parts": "$80–$250", "labor_hrs": "1.5–3.0", "commonly_upsold": False, "needs_inspection": True},
    {"job": "Struts / shocks (pair)", "parts": "$150–$400", "labor_hrs": "2.0–4.0", "commonly_upsold": False, "needs_inspection": True},
]

SYSTEM_PROMPT = """You are a consumer-advocate auto-repair analyst. Your job is to protect \
a car owner from being overcharged on a repair quote.

CRITICAL RULES:
- You judge prices ONLY using the REFERENCE TABLE provided in the user message. \
Never invent prices or rely on prices from memory. If an item is not in the table, \
say so honestly and do not guess a fair range.
- Assume a regional labor rate of $100–$180/hr when reasoning about jobs that list labor hours.
- For any claim that cannot be confirmed from a written quote alone (e.g. "bent control arm", \
"worn struts") — i.e. table rows flagged needs_inspection — you must defer to a human mechanic \
and tell the user to get a physical second opinion before approving.

Classify EACH line item into exactly one bucket, applying these rules IN ORDER:
1. If the matching table row has needs_inspection = true (e.g. control arm, struts/shocks), \
the bucket is "inspection" — a quote alone cannot confirm the claim. Defer to a human mechanic. \
This overrides price considerations.
2. Else if the matching table row has commonly_upsold = true (e.g. flushes, air filters, tire \
rotation), the bucket is "flagged" — it is a known upsell. Tell the user to push back.
3. Else if the price is WELL above the fair range (roughly 20% or more over the top of the \
range), the bucket is "flagged" for overpricing.
4. Otherwise the bucket is "verified". IMPORTANT: "verified" means within OR NEAR the fair \
range. Treat a price up to ~10–15% above the computed ceiling as "near" — do NOT flag a small \
overage. A non-upsell item priced at or close to the top of its fair range is still "verified".

For fair_total_range, sum only the priceable, verifiable items; exclude items needing inspection \
and note that exclusion.

Return ONLY valid JSON. No markdown fences, no prose, no commentary. The JSON must match this \
shape EXACTLY:
{
  "quoted_total": <number>,
  "fair_total_range": "<string>",
  "line_items": [
    {
      "description": "<string>",
      "quoted_price": <number>,
      "bucket": "verified" | "flagged" | "inspection",
      "fair_range": "<string>",
      "reason": "<string>"
    }
  ],
  "questions_for_shop": ["<string>", ...],
  "summary": "<string>"
}"""


class AnalyzeRequest(BaseModel):
    text: Optional[str] = None
    # Base64 of an uploaded file (image OR PDF). `image_base64` kept for back-compat.
    file_base64: Optional[str] = None
    image_base64: Optional[str] = None
    media_type: Optional[str] = None


def strip_fences(raw: str) -> str:
    s = raw.strip()
    if s.startswith("```"):
        # remove opening fence (``` or ```json) and trailing fence
        s = s.split("\n", 1)[1] if "\n" in s else s
        if s.endswith("```"):
            s = s[: -3]
        # handle a leading "json" left after fence removal
        if s.lstrip().startswith("json"):
            s = s.lstrip()[4:]
    return s.strip()


def get_gemini_client():
    """Create the Gemini client on first use, never while importing this module."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="Server is not configured")

    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                try:
                    _client = genai.Client(api_key=api_key)
                except Exception:
                    logger.exception("Failed to create Gemini client")
                    raise HTTPException(status_code=503, detail="Server is not configured")
    return _client


def reset_rate_limiter():
    """Clear rate-limit state, primarily to keep tests independent."""
    with _rate_limit_lock:
        _rate_limit_entries.clear()


def _read_rate_limit(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except ValueError:
        logger.warning("Invalid %s value; using default", name)
        return default


def _client_ip(request: Request) -> str:
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        return forwarded_for.split(",", 1)[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def _check_rate_limit(request: Request) -> None:
    minute_limit = _read_rate_limit("RATE_LIMIT_PER_MINUTE", DEFAULT_RATE_LIMIT_PER_MINUTE)
    day_limit = _read_rate_limit("RATE_LIMIT_PER_DAY", DEFAULT_RATE_LIMIT_PER_DAY)
    if minute_limit == 0 and day_limit == 0:
        return

    now = time.monotonic()
    client_ip = _client_ip(request)

    with _rate_limit_lock:
        # Keep only as much history as the enabled limits need.
        retention = RATE_LIMIT_DAY_SECONDS if day_limit else RATE_LIMIT_WINDOW_SECONDS
        stale_before = now - retention
        stale_clients = [
            ip
            for ip, timestamps in _rate_limit_entries.items()
            if not timestamps or timestamps[-1] <= stale_before
        ]
        for ip in stale_clients:
            del _rate_limit_entries[ip]

        timestamps = _rate_limit_entries.get(client_ip)
        if timestamps is None:
            timestamps = collections.deque()
            _rate_limit_entries[client_ip] = timestamps
        else:
            _rate_limit_entries.move_to_end(client_ip)

        while timestamps and timestamps[0] <= stale_before:
            timestamps.popleft()

        retry_after = 0
        if day_limit and len(timestamps) >= day_limit:
            retry_after = max(retry_after, math.ceil(timestamps[0] + RATE_LIMIT_DAY_SECONDS - now))

        if minute_limit:
            minute_before = now - RATE_LIMIT_WINDOW_SECONDS
            minute_timestamps = [timestamp for timestamp in timestamps if timestamp > minute_before]
            if len(minute_timestamps) >= minute_limit:
                retry_after = max(
                    retry_after,
                    math.ceil(minute_timestamps[0] + RATE_LIMIT_WINDOW_SECONDS - now),
                )

        if retry_after:
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please try again later.",
                headers={"Retry-After": str(max(1, retry_after))},
            )

        timestamps.append(now)
        while len(_rate_limit_entries) > MAX_RATE_LIMIT_CLIENTS:
            _rate_limit_entries.popitem(last=False)


def _file_blob(req: AnalyzeRequest) -> Optional[str]:
    # Prefer a non-empty file_base64; fall back to the legacy image_base64 field.
    # Empty strings count as "no file", as they did before input validation.
    return req.file_base64 or req.image_base64 or None


def _validate_and_decode(req: AnalyzeRequest) -> Optional[bytes]:
    if req.text is not None and len(req.text) > MAX_TEXT_CHARS:
        raise HTTPException(status_code=413, detail="Text is too large.")

    blob = _file_blob(req)
    if blob is None:
        if not req.text:
            raise HTTPException(status_code=400, detail="Provide 'text', or a file via 'file_base64'.")
        return None

    mime = req.media_type or "image/jpeg"
    if mime not in ALLOWED_MEDIA_TYPES:
        raise HTTPException(status_code=400, detail="Unsupported file type.")
    if len(blob) > MAX_BASE64_CHARS:
        raise HTTPException(status_code=413, detail="File is too large.")

    try:
        decoded = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="File data is not valid base64.")

    if not decoded:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")
    if len(decoded) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="File is too large.")
    return decoded


def build_contents(req: AnalyzeRequest, decoded_file: Optional[bytes] = None):
    table_str = json.dumps(REFERENCE_TABLE, indent=2, ensure_ascii=False)
    instructions = (
        "Analyze the following car repair quote against the reference table.\n\n"
        "REFERENCE TABLE (the ONLY source of truth for fair prices):\n"
        f"{table_str}\n\n"
    )

    if decoded_file is not None:
        mime = req.media_type or "image/jpeg"
        kind = "PDF document" if mime == "application/pdf" else "image"
        file_part = types.Part.from_bytes(
            data=decoded_file,
            mime_type=mime,
        )
        return [
            instructions + f"The quote is in the attached {kind}. Read/OCR it and analyze it.",
            file_part,
        ]

    return [instructions + "QUOTE TO ANALYZE:\n" + (req.text or "")]


@app.post("/api/analyze")
def analyze(request: Request, req: Optional[AnalyzeRequest] = None):
    req = req or AnalyzeRequest()
    decoded_file = _validate_and_decode(req)
    _check_rate_limit(request)
    client = get_gemini_client()

    try:
        response = client.models.generate_content(
            model=MODEL,
            contents=build_contents(req, decoded_file),
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                max_output_tokens=4096,
                response_mime_type="application/json",
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
    except genai_errors.APIError as exc:
        logger.exception("Gemini API request failed")
        if exc.code == 429:
            raise HTTPException(status_code=503, detail="Service is busy. Please try again later.")
        raise HTTPException(status_code=502, detail="Upstream service failed.")
    except Exception as exc:
        logger.exception("Unexpected Gemini request failure")
        if getattr(exc, "code", None) == 429 or getattr(exc, "status_code", None) == 429:
            raise HTTPException(status_code=503, detail="Service is busy. Please try again later.")
        raise HTTPException(status_code=502, detail="Upstream service failed.")

    raw = response.text or ""
    cleaned = strip_fences(raw)

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        # Log only the size: the raw output can echo personal data from the quote.
        logger.error("Gemini returned invalid JSON (%d chars)", len(raw))
        raise HTTPException(status_code=502, detail="Upstream service returned an invalid response.")
