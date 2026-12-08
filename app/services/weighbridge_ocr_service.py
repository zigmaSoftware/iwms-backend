"""Read a weighbridge slip photo with Google Gemini.

Sends the image to Gemini's ``generateContent`` REST endpoint (plain
``requests`` — no SDK dependency) and asks for a JSON object shaped like
the TripWeighment fields, so the result can later prefill the Weighbridge
Weighment form.

Settings (from .env):
    GEMINI_API_KEY   required
    GEMINI_MODEL            optional, default "gemini-3.8-flash"
    GEMINI_FALLBACK_MODELS  optional, comma-separated, tried when the main one is busy
"""

import base64
import json
import logging
import time

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

ALLOWED_MIME_TYPES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # Gemini inline data limit is ~20 MB per request.
FALLBACK_STATUSES = {404, 429, 500, 503}  # 404 = model retired/unavailable
RETRY_DELAY = 1  # seconds before trying the next model
REQUEST_TIMEOUT = 20  # a slip normally reads in 3–10 s; longer means the model is overloaded

PROMPT = """You are reading a photo of a weighbridge (weigh bridge) slip / ticket
from India. Extract the values exactly as printed.

Rules:
- Weights must be numbers in KILOGRAMS. If the slip prints tonnes (T/MT),
  multiply by 1000. Do not include units in the number.
- "Gross" may be printed as "Gross", "Loaded", "First Weight" or "1st Wt".
  "Tare" may be "Tare", "Empty", "Second Weight" or "2nd Wt". "Net" is
  gross minus tare. Use your judgment when the labels differ.
- weighed_at: the date and time of the weighment in ISO 8601
  (YYYY-MM-DDTHH:MM). Indian slips usually print DD/MM/YYYY. If there are
  separate gross and tare times, use the later one. Time only if printed.
- vehicle_no: the vehicle registration number, uppercase, no spaces.
- Use null for any field that is not on the slip or not legible. Never guess.
- confidence: your overall confidence (0 to 1) that the weights are correct.
- notes: anything unclear, e.g. "net weight smudged" (empty string if none).
"""

RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "weighbridge_name": {"type": "STRING", "nullable": True},
        "ticket_no": {"type": "STRING", "nullable": True},
        "vehicle_no": {"type": "STRING", "nullable": True},
        "weighed_at": {"type": "STRING", "nullable": True},
        "material": {"type": "STRING", "nullable": True},
        "gross_weight_kg": {"type": "NUMBER", "nullable": True},
        "tare_weight_kg": {"type": "NUMBER", "nullable": True},
        "net_weight_kg": {"type": "NUMBER", "nullable": True},
        "confidence": {"type": "NUMBER"},
        "notes": {"type": "STRING"},
    },
    "required": [
        "weighbridge_name", "ticket_no", "vehicle_no", "weighed_at", "material",
        "gross_weight_kg", "tare_weight_kg", "net_weight_kg", "confidence", "notes",
    ],
}


class WeighbridgeOcrError(Exception):
    """A user-facing failure (bad image, missing key, Gemini error)."""


def _check_weights(data):
    """Flag readings whose gross − tare does not match net (OCR misread)."""
    warnings = []
    gross, tare, net = (data.get(k) for k in ("gross_weight_kg", "tare_weight_kg", "net_weight_kg"))
    if gross is not None and tare is not None:
        if tare > gross:
            warnings.append("Tare is greater than gross.")
        elif net is None:
            data["net_weight_kg"] = round(gross - tare, 2)
            warnings.append("Net weight not printed; calculated as gross − tare.")
        elif abs((gross - tare) - net) > 1:
            warnings.append(
                f"Gross − tare = {gross - tare:g} kg but net reads {net:g} kg. Check the slip."
            )
    if data.get("net_weight_kg") is None:
        warnings.append("Net weight could not be read.")
    return warnings


def read_weighbridge_slip(image_bytes, mime_type):
    """Return ``{"data": {...}, "warnings": [...], "model": str, "usage": {...}}``."""
    api_key = getattr(settings, "GEMINI_API_KEY", "")
    if not api_key:
        raise WeighbridgeOcrError("GEMINI_API_KEY is not set in the backend .env.")
    if mime_type not in ALLOWED_MIME_TYPES:
        raise WeighbridgeOcrError(f"Unsupported image type '{mime_type}'. Use JPG, PNG or WEBP.")
    if not image_bytes:
        raise WeighbridgeOcrError("The image is empty.")
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise WeighbridgeOcrError("Image is larger than 10 MB.")

    model = getattr(settings, "GEMINI_MODEL", "") or "gemini-3.8-flash"
    body = {
        "contents": [{
            "parts": [
                {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(image_bytes).decode()}},
                {"text": PROMPT},
            ],
        }],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": RESPONSE_SCHEMA,
        },
    }

    # A busy model (429/500/503), a timeout or a retired model (404) moves on
    # to the next model in the list; anything else is a real error.
    fallbacks = [m.strip() for m in getattr(settings, "GEMINI_FALLBACK_MODELS", "").split(",") if m.strip()]
    models = [model] + [m for m in fallbacks if m != model]
    resp = None
    for i, candidate in enumerate(models):
        if i:
            time.sleep(RETRY_DELAY)
        try:
            resp = requests.post(
                GEMINI_URL.format(model=candidate),
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json=body,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.Timeout:
            logger.warning("Gemini %s timed out", candidate)
            resp = None
            continue
        except requests.RequestException as exc:
            logger.warning("Gemini request failed: %s", exc)
            raise WeighbridgeOcrError("Could not reach Gemini. Check the server's internet connection.") from exc
        if resp.status_code in FALLBACK_STATUSES:
            logger.warning("Gemini %s returned %s, trying next model", candidate, resp.status_code)
            continue
        model = candidate
        break
    else:
        raise WeighbridgeOcrError(
            "Gemini is busy right now (high demand) on all configured models. Please try again in a minute."
        )

    if resp.status_code != 200:
        try:
            message = resp.json().get("error", {}).get("message", "")
        except ValueError:
            message = resp.text[:300]
        logger.warning("Gemini error %s: %s", resp.status_code, message)
        raise WeighbridgeOcrError(f"Gemini returned {resp.status_code}: {message}")

    payload = resp.json()
    try:
        text = payload["candidates"][0]["content"]["parts"][0]["text"]
        data = json.loads(text)
    except (KeyError, IndexError, ValueError) as exc:
        logger.warning("Unexpected Gemini response: %s", str(payload)[:500])
        raise WeighbridgeOcrError("Gemini did not return readable data for this image.") from exc

    return {
        "data": data,
        "warnings": _check_weights(data),
        "model": model,
        "usage": payload.get("usageMetadata", {}),
    }
