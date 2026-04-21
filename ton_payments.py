from decimal import Decimal, ROUND_HALF_UP, ROUND_DOWN, InvalidOperation
from typing import Any, Dict, Optional

import os
import requests

from config import (
    TON_API_KEY,
    TON_INVOICE_LIFETIME,
    MIN_TON_DEPOSIT,
    TONCENTER_API_BASE,
    TONCENTER_API_KEY,
    WEBHOOK_URL,
    TON_WEBHOOK_SECRET,
    get_stars_per_ton,
)

BASE_URL = "https://tonconsole.com/api/v1/services/invoices"


def _request_timeout() -> tuple[float, float]:
    try:
        connect_timeout = max(0.5, float(str(os.getenv("TON_API_CONNECT_TIMEOUT_SECONDS", "2.5")).strip() or 2.5))
    except Exception:
        connect_timeout = 2.5
    try:
        read_timeout = max(1.0, float(str(os.getenv("TON_API_READ_TIMEOUT_SECONDS", "6.0")).strip() or 6.0))
    except Exception:
        read_timeout = 6.0
    return (connect_timeout, read_timeout)


def _build_callback_url() -> str:
    url = str(WEBHOOK_URL or "").strip()
    if not url:
        return ""

    secret = str(TON_WEBHOOK_SECRET or "").strip()
    if not secret or "secret=" in url:
        return url

    separator = "&" if "?" in url else "?"
    return f"{url}{separator}secret={secret}"


class TonApiError(Exception):
    pass


def _headers() -> Dict[str, str]:
    if not TON_API_KEY:
        raise TonApiError("TON_API_KEY is empty in the environment")
    return {
        "Authorization": f"Bearer {TON_API_KEY}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _toncenter_headers() -> Dict[str, str]:
    headers = {"Accept": "application/json"}
    if TONCENTER_API_KEY:
        headers["X-API-Key"] = TONCENTER_API_KEY
    return headers


def _to_decimal(value) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise TonApiError(f"Invalid decimal value: {value}")


def _rate_decimal(stars_per_ton: Optional[float] = None) -> Decimal:
    rate = stars_per_ton if stars_per_ton is not None else get_stars_per_ton()
    rate = _to_decimal(rate)
    if rate <= 0:
        raise TonApiError("STARS_PER_TON must be greater than 0")
    return rate


def stars_to_ton(stars: int, stars_per_ton: Optional[float] = None) -> float:
    stars = int(stars)
    if stars <= 0:
        return 0.0

    amount = (Decimal(stars) / _rate_decimal(stars_per_ton)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return float(amount)


def ton_to_stars(amount_ton: float, stars_per_ton: Optional[float] = None) -> int:
    amount = _to_decimal(amount_ton)
    if amount <= 0:
        return 0

    stars = (amount * _rate_decimal(stars_per_ton)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(stars)


def to_nano(amount_ton: float) -> str:
    amount = _to_decimal(amount_ton)
    if amount <= 0:
        raise TonApiError("amount_ton must be greater than 0")

    nano = (amount * Decimal("1000000000")).quantize(Decimal("1"), rounding=ROUND_DOWN)
    return str(int(nano))


def _safe_json(response: requests.Response) -> Dict[str, Any]:
    try:
        data = response.json()
    except Exception:
        raise TonApiError(
            f"TON API returned non-JSON response: {response.status_code} {response.text}"
        )

    if not isinstance(data, dict):
        raise TonApiError(f"TON API returned invalid JSON structure: {data}")

    return data


def _extract_error_message(data: Dict[str, Any], fallback: str) -> str:
    if not isinstance(data, dict):
        return fallback

    for key in ("error", "message", "detail", "description"):
        value = data.get(key)
        if value:
            return str(value)

    if isinstance(data.get("errors"), list) and data["errors"]:
        return str(data["errors"][0])

    return fallback


def _unwrap_invoice_payload(data: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise TonApiError(f"TON API returned invalid payload: {data}")

    if isinstance(data.get("invoice"), dict):
        return data["invoice"]

    if isinstance(data.get("data"), dict):
        inner = data["data"]
        if isinstance(inner.get("invoice"), dict):
            return inner["invoice"]
        return inner

    return data


def _normalize_invoice(data: Dict[str, Any]) -> Dict[str, Any]:
    payload = _unwrap_invoice_payload(data)

    invoice_id = payload.get("id") or payload.get("invoice_id")
    status = str(payload.get("status", "pending")).strip().lower()
    if status in {"completed", "success", "succeeded", "confirmed"}:
        status = "paid"
    payment_link = payload.get("payment_link") or payload.get("pay_url") or payload.get("url") or ""
    amount = payload.get("amount") or payload.get("amount_nano") or ""
    pay_to_address = payload.get("pay_to_address") or payload.get("address") or ""
    paid_by_address = payload.get("paid_by_address") or ""
    overpayment = payload.get("overpayment") or ""

    if not invoice_id:
        raise TonApiError(f"TON API response does not contain invoice id: {data}")

    return {
        **payload,
        "id": str(invoice_id),
        "status": status,
        "payment_link": str(payment_link),
        "amount": str(amount),
        "pay_to_address": str(pay_to_address),
        "paid_by_address": str(paid_by_address),
        "overpayment": str(overpayment),
    }


def create_invoice(amount_ton: float, description: str = "") -> Dict[str, Any]:
    amount = _to_decimal(amount_ton)
    if amount <= 0:
        raise TonApiError("amount_ton must be greater than 0")

    if amount < _to_decimal(MIN_TON_DEPOSIT):
        raise TonApiError(f"Minimum TON deposit is {MIN_TON_DEPOSIT}")

    life_time = int(TON_INVOICE_LIFETIME or 1800)
    if life_time <= 0:
        life_time = 1800

    payload = {
        "amount": to_nano(float(amount)),
        "life_time": life_time,
        "currency": "TON",
        "description": description or "Plinko TON deposit",
    }
    callback_url = _build_callback_url()
    if callback_url:
        payload["callback_url"] = callback_url

    try:
        response = requests.post(
            f"{BASE_URL}/invoice",
            headers=_headers(),
            json=payload,
            timeout=_request_timeout(),
        )
    except requests.RequestException as exc:
        raise TonApiError(f"TON create invoice request failed: {exc}")

    if response.status_code == 404:
        raise TonApiError("TON create invoice failed: endpoint not found")

    data = _safe_json(response)

    if not response.ok:
        message = _extract_error_message(
            data,
            f"TON create invoice failed: {response.status_code} {response.text}"
        )
        raise TonApiError(message)

    invoice = _normalize_invoice(data)

    if not invoice["payment_link"]:
        raise TonApiError(f"TON API returned invoice without payment link: {data}")

    return invoice


def fetch_invoice(invoice_id: str) -> Dict[str, Any]:
    invoice_id = str(invoice_id).strip()
    if not invoice_id:
        raise TonApiError("invoice_id is empty")

    last_response = None
    for endpoint in (f"{BASE_URL}/{invoice_id}", f"{BASE_URL}/invoice/{invoice_id}"):
        try:
            response = requests.get(
                endpoint,
                headers=_headers(),
                timeout=_request_timeout(),
            )
        except requests.RequestException as exc:
            raise TonApiError(f"TON fetch invoice request failed: {exc}")

        last_response = response
        if response.status_code == 404:
            continue

        data = _safe_json(response)
        if not response.ok:
            message = _extract_error_message(
                data,
                f"TON fetch invoice failed: {response.status_code} {response.text}"
            )
            raise TonApiError(message)
        return _normalize_invoice(data)

    if last_response is not None and last_response.status_code == 404:
        raise TonApiError("invoice_not_found")
    raise TonApiError("invoice_fetch_failed")


def fetch_incoming_messages(wallet_address: str, *, start_utime: int = 0, limit: int = 50) -> list[Dict[str, Any]]:
    wallet_address = str(wallet_address or "").strip()
    if not wallet_address:
        return []

    base = str(TONCENTER_API_BASE or "").strip().rstrip("/")
    if not base:
        raise TonApiError("TONCENTER_API_BASE is empty")

    params = {
        "destination": wallet_address,
        "direction": "in",
        "exclude_externals": "true",
        "limit": max(1, min(200, int(limit or 50))),
        "sort": "desc",
    }
    if int(start_utime or 0) > 0:
        params["start_utime"] = int(start_utime)

    try:
        response = requests.get(
            f"{base}/messages",
            params=params,
            headers=_toncenter_headers(),
            timeout=_request_timeout(),
        )
    except requests.RequestException as exc:
        raise TonApiError(f"TON incoming messages request failed: {exc}")

    data = _safe_json(response)
    if not response.ok:
        message = _extract_error_message(
            data,
            f"TON incoming messages failed: {response.status_code} {response.text}"
        )
        raise TonApiError(message)

    messages = data.get("messages") or []
    if not isinstance(messages, list):
        return []

    normalized: list[Dict[str, Any]] = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        normalized.append(
            {
                "hash": str(item.get("hash") or item.get("hash_norm") or "").strip(),
                "tx_hash": str(item.get("in_msg_tx_hash") or "").strip(),
                "source": str(item.get("source") or "").strip(),
                "destination": str(item.get("destination") or "").strip(),
                "value": str(item.get("value") or "0").strip(),
                "created_at": int(item.get("created_at") or 0),
                "body_hash": str(item.get("body_hash") or "").strip(),
                "bounced": bool(item.get("bounced")),
            }
        )
    return normalized
