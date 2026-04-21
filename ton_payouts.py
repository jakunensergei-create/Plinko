import time
import requests
import re

MIN_PAYOUT_BALANCE_RESERVE_NANO = 50000000


class TonPayoutError(Exception):
    pass


def _split_mnemonic(value: str):
    return [item.strip().lower() for item in re.split(r"[\s,;]+", str(value or "").strip()) if item.strip()]


def _toncenter_headers(api_key: str = ""):
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if str(api_key or "").strip():
        headers["X-API-Key"] = str(api_key or "").strip()
    return headers


def _extract_result(payload, fallback: str):
    if not isinstance(payload, dict):
        raise TonPayoutError(fallback)
    if payload.get("ok") is False:
        raise TonPayoutError(str(payload.get("error") or fallback))
    if "result" in payload:
        return payload.get("result")
    return payload


def _extract_message_hash(result) -> str:
    if isinstance(result, str):
        return result.strip()
    if isinstance(result, dict):
        for key in ("message_hash_norm", "hash_norm", "message_hash", "hash"):
            value = str(result.get(key) or "").strip()
            if value:
                return value
    raise TonPayoutError("TON Center did not return a message hash")


def _extract_wallet_balance_nano(info) -> int:
    if not isinstance(info, dict):
        return 0
    raw_value = info.get("balance")
    try:
        return int(raw_value or 0)
    except Exception:
        try:
            return int(float(raw_value or 0))
        except Exception:
            return 0


def _tonsdk_wallet_from_mnemonic(mnemonic_phrase: str):
    try:
        from tonsdk.contract.wallet import WalletVersionEnum, Wallets
    except Exception as exc:
        raise TonPayoutError("tonsdk is not installed. Run pip install -r requirements.txt") from exc

    words = _split_mnemonic(mnemonic_phrase)
    if len(words) not in {12, 24}:
        raise TonPayoutError("TON payout mnemonic must contain 12 or 24 words")

    try:
        _mnemonics, _pub_k, priv_k, wallet = Wallets.from_mnemonics(words, WalletVersionEnum.v4r2, 0)
    except Exception as exc:
        raise TonPayoutError(f"Failed to build TON wallet from mnemonic: {exc}") from exc

    return wallet, priv_k


def get_payout_wallet_address(*, mnemonic_phrase: str, configured_wallet: str = "") -> str:
    from database import display_ton_wallet, ton_wallets_equal

    wallet, _ = _tonsdk_wallet_from_mnemonic(mnemonic_phrase)
    derived_wallet = display_ton_wallet(wallet.address.to_string(True, True, True))
    configured_wallet = display_ton_wallet(configured_wallet)

    if configured_wallet and not ton_wallets_equal(configured_wallet, derived_wallet):
        raise TonPayoutError("TON_PAYOUT_WALLET does not match TON_PAYOUT_MNEMONIC")

    return derived_wallet


def get_wallet_information(*, api_base: str, wallet_address: str, api_key: str = ""):
    base = str(api_base or "").strip().rstrip("/")
    if not base:
        raise TonPayoutError("TONCENTER_API_BASE is empty")

    try:
        response = requests.get(
            f"{base}/walletInformation",
            params={"address": wallet_address},
            headers=_toncenter_headers(api_key),
            timeout=20,
        )
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as exc:
        raise TonPayoutError(f"Failed to query wallet information: {exc}") from exc
    except Exception as exc:
        raise TonPayoutError(f"Invalid TON Center wallet response: {exc}") from exc

    info = _extract_result(data, "wallet_information_failed")
    if not isinstance(info, dict):
        raise TonPayoutError("TON Center wallet information response is invalid")
    return info


def _send_boc(*, api_base: str, boc_base64: str, api_key: str = "") -> str:
    base = str(api_base or "").strip().rstrip("/")
    if not base:
        raise TonPayoutError("TONCENTER_API_BASE is empty")

    v2_base = base.replace("/api/v3", "/api/v2") if "/api/v3" in base else base

    try:
        response = requests.post(
            f"{v2_base}/sendBocReturnHash",
            json={"boc": boc_base64},
            headers=_toncenter_headers(api_key),
            timeout=25,
        )
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as exc:
        raise TonPayoutError(f"Failed to send TON external message: {exc}") from exc
    except Exception as exc:
        raise TonPayoutError(f"Invalid TON sendBoc response: {exc}") from exc

    result = _extract_result(data, "send_boc_failed")
    return _extract_message_hash(result)


def _find_transaction_by_message(*, api_base: str, message_hash: str, api_key: str = "", limit: int = 10):
    base = str(api_base or "").strip().rstrip("/")
    if not base:
        raise TonPayoutError("TONCENTER_API_BASE is empty")

    try:
        response = requests.get(
            f"{base}/transactionsByMessage",
            params={"msg_hash": message_hash, "limit": int(limit)},
            headers=_toncenter_headers(api_key),
            timeout=20,
        )
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as exc:
        raise TonPayoutError(f"Failed to query transactionsByMessage: {exc}") from exc
    except Exception as exc:
        raise TonPayoutError(f"Invalid transactionsByMessage response: {exc}") from exc

    if not isinstance(data, dict):
        raise TonPayoutError("transactionsByMessage response is invalid")

    transactions = data.get("transactions") or []
    if not isinstance(transactions, list):
        return []
    return transactions


def _build_transfer_boc(*, mnemonic_phrase: str, recipient_wallet: str, amount_nano: int, seqno: int):
    import base64
    try:
        from tonsdk.utils import bytes_to_b64str
    except Exception as exc:
        raise TonPayoutError("tonsdk is not installed. Run pip install -r requirements.txt") from exc

    wallet, private_key = _tonsdk_wallet_from_mnemonic(mnemonic_phrase)

    try:
        query = wallet.create_transfer_message(
            to_addr=str(recipient_wallet),
            amount=int(amount_nano),
            seqno=int(seqno),
            payload=None,
            send_mode=3,
            secret_key=private_key,
        )
    except TypeError:
        query = wallet.create_transfer_message(
            str(recipient_wallet),
            int(amount_nano),
            int(seqno),
            payload=None,
        )
    except Exception as exc:
        raise TonPayoutError(f"Failed to build TON transfer message: {exc}") from exc

    try:
        message = query["message"]
        return bytes_to_b64str(message.to_boc(False))
    except Exception:
        try:
            return base64.b64encode(query["message"].to_boc(False)).decode()
        except Exception as exc:
            raise TonPayoutError(f"Failed to serialize TON transfer message: {exc}") from exc


def send_ton_payout(
    *,
    recipient_wallet: str,
    amount_nano: int,
    mnemonic_phrase: str,
    payout_wallet: str,
    api_base: str,
    api_key: str = "",
    confirm_timeout_seconds: int = 25,
    poll_interval_seconds: float = 1.5,
):
    from database import display_ton_wallet, ton_wallets_equal

    recipient_wallet = display_ton_wallet(recipient_wallet)
    payout_wallet = get_payout_wallet_address(mnemonic_phrase=mnemonic_phrase, configured_wallet=payout_wallet)

    if not recipient_wallet:
        raise TonPayoutError("Recipient wallet is empty")
    if int(amount_nano or 0) <= 0:
        raise TonPayoutError("Amount for TON payout must be positive")
    if ton_wallets_equal(recipient_wallet, payout_wallet):
        raise TonPayoutError("Recipient wallet matches payout wallet")

    before = get_wallet_information(api_base=api_base, wallet_address=payout_wallet, api_key=api_key)
    balance_nano = _extract_wallet_balance_nano(before)
    minimum_required_nano = int(amount_nano) + int(MIN_PAYOUT_BALANCE_RESERVE_NANO)
    if balance_nano < minimum_required_nano:
        raise TonPayoutError(
            f"Insufficient payout wallet balance: required at least {minimum_required_nano} nano, current {balance_nano} nano"
        )
    seqno = int(before.get("seqno") or 0)
    boc_base64 = _build_transfer_boc(
        mnemonic_phrase=mnemonic_phrase,
        recipient_wallet=recipient_wallet,
        amount_nano=int(amount_nano),
        seqno=seqno,
    )
    message_hash = _send_boc(api_base=api_base, boc_base64=boc_base64, api_key=api_key)

    deadline = time.time() + max(5, int(confirm_timeout_seconds or 25))
    tx_hash = ""
    tx_lt = ""
    while time.time() < deadline:
        try:
            transactions = _find_transaction_by_message(api_base=api_base, message_hash=message_hash, api_key=api_key)
            if transactions:
                tx = transactions[0] if isinstance(transactions[0], dict) else {}
                description = tx.get("description") or {}
                action = description.get("action") or {}
                compute_ph = description.get("compute_ph") or {}
                if description.get("aborted"):
                    raise TonPayoutError("Outgoing TON payout transaction was aborted")
                if compute_ph and compute_ph.get("success") is False:
                    raise TonPayoutError("Outgoing TON payout compute phase failed")
                if action and action.get("success") is False:
                    raise TonPayoutError("Outgoing TON payout action phase failed")
                tx_hash = str(tx.get("hash") or "").strip()
                tx_lt = str(tx.get("lt") or "").strip()
                break
        except TonPayoutError:
            raise
        except Exception:
            pass

        try:
            current = get_wallet_information(api_base=api_base, wallet_address=payout_wallet, api_key=api_key)
            if int(current.get("seqno") or 0) > seqno:
                if not tx_hash:
                    tx_hash = str(current.get("last_transaction_hash") or "").strip()
                if not tx_lt:
                    tx_lt = str(current.get("last_transaction_lt") or "").strip()
                if tx_hash or tx_lt:
                    break
        except Exception:
            pass

        time.sleep(max(0.5, float(poll_interval_seconds or 1.5)))

    if not tx_hash and not tx_lt:
        raise TonPayoutError("TON payout was not confirmed in time")

    return {
        "message_hash": message_hash,
        "tx_hash": tx_hash,
        "tx_lt": tx_lt,
        "payout_wallet": payout_wallet,
        "recipient_wallet": recipient_wallet,
        "amount_nano": int(amount_nano),
    }
