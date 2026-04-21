import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

from flask import request

from config import API_TOKEN, TON_WEBHOOK_SECRET

TELEGRAM_INITDATA_MAX_AGE = 86400  # 24 hours


def _parse_init_data(init_data: str):
    return dict(parse_qsl(str(init_data or ""), keep_blank_values=True))


def get_request_init_data() -> str:
    """
    Пытаемся получить init_data:
    1) из заголовка X-Telegram-Init-Data
    2) из JSON body: init_data
    3) из query string: init_data
    """
    try:
        header_value = request.headers.get("X-Telegram-Init-Data", "").strip()
        if header_value:
            return header_value
    except Exception:
        pass

    try:
        data = request.get_json(silent=True) or {}
        body_value = str(data.get("init_data") or "").strip()
        if body_value:
            return body_value
    except Exception:
        pass

    try:
        query_value = str(request.args.get("init_data", "") or "").strip()
        if query_value:
            return query_value
    except Exception:
        pass

    return ""


def parse_init_data_user_id(init_data: str):
    try:
        data = _parse_init_data(init_data)
        user_raw = data.get("user")
        if not user_raw:
            return None
        user = json.loads(user_raw)
        return int(user.get("id"))
    except Exception:
        return None


def parse_init_data_user(init_data: str):
    try:
        data = _parse_init_data(init_data)
        user_raw = data.get("user")
        if not user_raw:
            return None

        user = json.loads(user_raw)
        user_id = int(user.get("id"))

        return {
            "user_id": user_id,
            "user": user,
            "auth_date": int(data.get("auth_date", "0")),
            "query_id": data.get("query_id", ""),
            "start_param": data.get("start_param", ""),
            "chat_type": data.get("chat_type", ""),
            "chat_instance": data.get("chat_instance", ""),
        }
    except Exception:
        return None


def verify_telegram(init_data: str) -> bool:
    if not init_data or not API_TOKEN:
        return False

    try:
        data = _parse_init_data(init_data)
        hash_value = str(data.pop("hash", "")).strip()
        if not hash_value:
            return False

        auth_date = int(data.get("auth_date", "0"))
        now = int(time.time())

        if auth_date <= 0:
            return False

        if auth_date > now + 60:
            return False

        if (now - auth_date) > TELEGRAM_INITDATA_MAX_AGE:
            return False

        data_check_string = "\n".join(
            f"{k}={v}" for k, v in sorted(data.items())
        )

        secret_key = hmac.new(
            b"WebAppData",
            API_TOKEN.encode(),
            hashlib.sha256
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode(),
            hashlib.sha256
        ).hexdigest()

        return hmac.compare_digest(calculated_hash, hash_value)
    except Exception:
        return False


def verify_and_parse_telegram(init_data: str):
    if not verify_telegram(init_data):
        return None
    return parse_init_data_user(init_data)


def verify_request_telegram():
    """
    Удобная функция для Flask:
    - достает init_data из request
    - проверяет подпись Telegram
    - возвращает распарсенный user
    """
    init_data = get_request_init_data()
    if not init_data:
        return None
    return verify_and_parse_telegram(init_data)


def verify_request_user_id(expected_user_id) -> bool:
    """
    Проверяем, что user_id из Telegram initData совпадает с user_id из запроса.
    """
    try:
        expected_user_id = int(expected_user_id)
    except Exception:
        return False

    parsed = verify_request_telegram()
    if not parsed:
        return False

    try:
        return int(parsed["user_id"]) == expected_user_id
    except Exception:
        return False


def verify_ton_webhook(signature: str) -> bool:
    if not TON_WEBHOOK_SECRET:
        return False

    provided = str(signature or "").strip()
    expected = str(TON_WEBHOOK_SECRET or "").strip()

    if not provided or not expected:
        return False

    return hmac.compare_digest(provided, expected)