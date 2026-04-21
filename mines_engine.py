import math
import random
import hashlib
import json
import secrets
from typing import Dict, Optional, Tuple

from config import MINES_BOARD_SIZE, MINES_MAX_BOMBS, MINES_MIN_BOMBS
from database import add_feed, apply_atomic_balance_tx_ledger, award_referral_loss_ton, get_user_balances
from database_mines import add_mines_history, claim_active_mines_session, delete_mines_session, get_mines_session, list_mines_history, save_mines_session
from store_service import create_store_listing


_RNG = random.SystemRandom()
_FAIR_META_MARKER = "\n__mines_fair_meta__:"


def _round_ton(value) -> float:
    return round(float(value or 0.0), 6)


def _round_multiplier(value) -> float:
    return round(max(1.0, float(value or 1.0)), 4)


def _normalize_rtp_ratio(value, default=0.96) -> float:
    try:
        numeric = float(value)
    except Exception:
        numeric = float(default)
    if numeric > 1.0:
        numeric = numeric / 100.0
    return max(0.01, min(0.99, float(numeric)))


def _safe_int(value, default=0):
    try:
        return int(value)
    except Exception:
        return int(default)


def _cell_count() -> int:
    size = max(9, int(MINES_BOARD_SIZE or 25))
    return size


def _fair_payload(*, user_id: int, board_size: int, bombs_count: int, bombs: list[int], seed: str) -> str:
    bombs_csv = ",".join(str(int(x)) for x in sorted(bombs))
    return f"{int(user_id)}:{int(board_size)}:{int(bombs_count)}:{bombs_csv}:{str(seed or '')}"


def _fair_commit(payload: str) -> str:
    return hashlib.sha256(str(payload or "").encode("utf-8")).hexdigest()


def _extract_fair_meta(raw_payload: str) -> Dict:
    raw = str(raw_payload or "")
    marker_idx = raw.rfind(_FAIR_META_MARKER)
    if marker_idx < 0:
        return {}
    meta_raw = raw[marker_idx + len(_FAIR_META_MARKER):].strip()
    if not meta_raw:
        return {}
    try:
        meta = json.loads(meta_raw)
    except Exception:
        return {}
    return meta if isinstance(meta, dict) else {}


def _strip_fair_meta(raw_payload: str) -> str:
    raw = str(raw_payload or "")
    marker_idx = raw.rfind(_FAIR_META_MARKER)
    if marker_idx < 0:
        return raw
    return raw[:marker_idx]


def _attach_fair_meta(raw_payload: str, fair_meta: Dict) -> str:
    base = _strip_fair_meta(raw_payload).rstrip()
    encoded = json.dumps(fair_meta or {}, ensure_ascii=False, separators=(",", ":"))
    if base:
        return f"{base}{_FAIR_META_MARKER}{encoded}"
    return f"{_FAIR_META_MARKER}{encoded}"


def _build_fair_reveal_from_session(session: Dict) -> Dict:
    fair_meta = _extract_fair_meta(str(session.get("event_payload_raw") or ""))
    payload = str(fair_meta.get("payload") or "")
    commit = str(fair_meta.get("commit") or "")
    seed = str(fair_meta.get("seed") or "")
    bombs = fair_meta.get("bombs") if isinstance(fair_meta.get("bombs"), list) else []
    if not payload or not commit or not seed:
        return {}
    return {
        "algorithm": "sha256(user_id:board_size:bombs_count:bombs_csv:server_seed_hex)",
        "server_seed": seed,
        "payload": payload,
        "hash": _fair_commit(payload),
        "commit": commit,
        "bombs": [int(x) for x in bombs],
    }


def normalize_bombs_count(value) -> int:
    bombs = _safe_int(value, MINES_MIN_BOMBS)
    min_bombs = max(1, int(MINES_MIN_BOMBS or 1))
    # Keep at least one safe cell on the board and hard-cap user input.
    max_bombs = min(max(min_bombs, int(MINES_MAX_BOMBS or 24)), max(1, _cell_count() - 1))
    bombs = max(min_bombs, bombs)
    return min(bombs, max_bombs)


def calc_multiplier(bombs_count: int, safe_revealed: int, target_rtp: float) -> float:
    bombs = normalize_bombs_count(bombs_count)
    revealed = max(0, _safe_int(safe_revealed, 0))
    total_cells = _cell_count()
    max_safe = max(0, total_cells - bombs)
    if revealed <= 0:
        return 1.0
    revealed = min(revealed, max_safe)
    try:
        fair = math.comb(total_cells, revealed) / max(1, math.comb(max_safe, revealed))
    except Exception:
        fair = 1.0
    return _round_multiplier(max(1.0, fair * _normalize_rtp_ratio(target_rtp, default=0.96)))


def _stars_equivalent(amount_ton: float, stars_rate: float) -> int:
    rate = float(stars_rate or 0.0)
    if rate <= 0:
        return 0
    return max(0, int(round(float(amount_ton or 0.0) * rate)))


def _potential_payout(currency: str, bet_stars: int, bet_ton: float, multiplier: float) -> Tuple[int, float]:
    if currency == "stars":
        return max(0, int(round(int(bet_stars or 0) * multiplier))), 0.0
    return 0, _round_ton(float(bet_ton or 0.0) * multiplier)


def _profit_payload(currency: str, bet_stars: int, bet_ton: float, payout_stars: int, payout_ton: float) -> Tuple[int, float]:
    if currency == "stars":
        return max(0, int(payout_stars or 0) - int(bet_stars or 0)), 0.0
    return 0, _round_ton(float(payout_ton or 0.0) - float(bet_ton or 0.0))


def _session_view(session: Optional[Dict], user_id: int, stars_rate: float, *, include_history: bool = False) -> Dict:
    balances = get_user_balances(user_id)
    items = None
    if include_history:
        items = []
        history = list_mines_history(user_id, limit=20, offset=0)
        for item in history:
            items.append({
                "id": int(item.get("id") or 0),
                "result": str(item.get("result") or "lost"),
                "currency": str(item.get("currency") or "stars"),
                "bet_stars": int(item.get("bet_stars") or 0),
                "bet_ton": float(item.get("bet_ton") or 0.0),
                "payout_stars": int(item.get("payout_stars") or 0),
                "payout_ton": float(item.get("payout_ton") or 0.0),
                "profit_stars": int(item.get("profit_stars") or 0),
                "profit_ton": float(item.get("profit_ton") or 0.0),
                "bombs_count": int(item.get("bombs_count") or 1),
                "safe_revealed": int(item.get("safe_revealed") or 0),
                "multiplier": float(item.get("multiplier") or 0.0),
                "gift_code": str(item.get("gift_code") or ""),
                "created_at": int(item.get("created_at") or 0),
            })

    active = None
    if session:
        fair_meta = _extract_fair_meta(str(session.get("event_payload_raw") or ""))
        revealed = {int(x) for x in (session.get("revealed") or [])}
        active = {
            "currency": str(session.get("currency") or "stars"),
            "bet_stars": int(session.get("bet_stars") or 0),
            "bet_ton": float(session.get("bet_ton") or 0.0),
            "bombs_count": int(session.get("bombs_count") or 1),
            "board_size": int(session.get("board_size") or _cell_count()),
            "safe_revealed": int(session.get("safe_revealed") or 0),
            "current_multiplier": float(session.get("current_multiplier") or 1.0),
            "potential_payout_stars": int(session.get("potential_payout_stars") or 0),
            "potential_payout_ton": float(session.get("potential_payout_ton") or 0.0),
            "gift_code": str(session.get("gift_code") or ""),
            "fair_commit": str(fair_meta.get("commit") or ""),
            "revealed": sorted(revealed),
            "revealed_count": len(revealed),
            "cells": [
                {"index": idx, "revealed": idx in revealed}
                for idx in range(int(session.get("board_size") or _cell_count()))
            ],
        }

    payload = {
        "ok": True,
        "session": active,
        "balance_stars": balances["stars"],
        "balance_ton": balances["ton"],
        "stars_per_ton": float(stars_rate or 0.0),
    }
    if include_history:
        payload["history"] = items or []
    return payload


def get_state(user_id: int, stars_rate: float, *, include_history: bool = True) -> Dict:
    return _session_view(get_mines_session(user_id), user_id, stars_rate, include_history=include_history)


def _restore_active_session(user_id: int, session: Optional[Dict]):
    if not session:
        return
    restored = dict(session)
    restored["state"] = "active"
    save_mines_session(user_id, restored)


def start_game(
    *,
    user_id: int,
    currency: str,
    bet_stars: int,
    bet_ton: float,
    bombs_count: int,
    target_rtp: float,
    stars_rate: float,
    nft_payload: Optional[Dict] = None,
) -> Tuple[Dict, int]:
    existing = get_mines_session(user_id)
    if existing and str(existing.get("state") or "active") == "active":
        return {"error": "active_game_exists", "message": "Сначала заверши текущую игру в Мины", **get_state(user_id, stars_rate)}, 400

    total_cells = _cell_count()
    bombs = sorted(_RNG.sample(range(total_cells), normalize_bombs_count(bombs_count)))
    fair_seed = secrets.token_hex(16)
    fair_payload = _fair_payload(
        user_id=int(user_id),
        board_size=total_cells,
        bombs_count=normalize_bombs_count(bombs_count),
        bombs=bombs,
        seed=fair_seed,
    )
    fair_meta = {
        "seed": fair_seed,
        "payload": fair_payload,
        "commit": _fair_commit(fair_payload),
        "bombs": [int(x) for x in bombs],
    }
    base_event_payload_raw = str((nft_payload or {}).get("event_payload_raw") or "")
    session = save_mines_session(
        user_id,
        {
            "state": "active",
            "currency": currency,
            "bet_stars": int(bet_stars or 0),
            "bet_ton": _round_ton(bet_ton),
            "bombs_count": normalize_bombs_count(bombs_count),
            "board_size": total_cells,
            "bombs": bombs,
            "revealed": [],
            "safe_revealed": 0,
            "current_multiplier": 1.0,
            "potential_payout_stars": 0,
            "potential_payout_ton": 0.0,
            "gift_code": str((nft_payload or {}).get("gift_code") or ""),
            "gift_name": str((nft_payload or {}).get("gift_name") or ""),
            "gift_image_url": str((nft_payload or {}).get("gift_image_url") or ""),
            "event_payload_raw": _attach_fair_meta(base_event_payload_raw, fair_meta),
            "stars_value": int((nft_payload or {}).get("stars_value") or 0),
        },
    )
    state = _session_view(session, user_id, stars_rate, include_history=False)
    state["accepted_bet"] = True
    state["target_rtp"] = round(_normalize_rtp_ratio(target_rtp, default=0.96), 4)
    return state, 200


def _finalize_win(session: Dict, user_id: int, stars_rate: float, *, tx_type: str) -> Dict:
    currency = str(session.get("currency") or "stars")
    multiplier = _round_multiplier(session.get("current_multiplier") or 1.0)
    bet_stars = int(session.get("bet_stars") or 0)
    bet_ton = _round_ton(session.get("bet_ton") or 0.0)
    payout_stars, payout_ton = _potential_payout(currency, bet_stars, bet_ton, multiplier)
    profit_stars, profit_ton = _profit_payload(currency, bet_stars, bet_ton, payout_stars, payout_ton)

    if currency == "stars":
        if payout_stars > 0:
            apply_atomic_balance_tx_ledger(
                user_id,
                balance_amount=payout_stars,
                balance_currency="stars",
                tx_type=tx_type,
                tx_amount=payout_stars,
                tx_status="done",
                tx_meta=f"bet_stars={bet_stars};bombs={session.get('bombs_count')};safe_revealed={session.get('safe_revealed')};multiplier={multiplier};currency=stars",
                tx_currency="stars",
                ledger_from_user_id=0,
                ledger_to_user_id=user_id,
                ledger_amount=payout_stars,
                ledger_currency="stars",
                ledger_entry_group=tx_type,
                ledger_reference_type="mines_session",
                ledger_reference_id=user_id,
                ledger_meta=f"user_id={user_id};currency=stars;multiplier={multiplier}",
            )
            add_feed(user_id, multiplier, payout_stars)
    else:
        payout_value_ton = payout_ton
        if currency == "nft":
            payout_value_ton = _round_ton(max(0.0, bet_ton * max(0.0, multiplier - 1.0)))
            profit_ton = payout_value_ton
        apply_atomic_balance_tx_ledger(
            user_id,
            balance_amount=payout_value_ton,
            balance_currency="ton",
            tx_type=tx_type,
            tx_amount=payout_value_ton,
            tx_status="done",
            tx_meta=f"bet_ton={bet_ton};bombs={session.get('bombs_count')};safe_revealed={session.get('safe_revealed')};multiplier={multiplier};currency={currency};gift_code={session.get('gift_code') or ''}",
            tx_currency="ton",
            ledger_from_user_id=0,
            ledger_to_user_id=user_id,
            ledger_amount=payout_value_ton,
            ledger_currency="ton",
            ledger_entry_group=tx_type,
            ledger_reference_type="mines_session",
            ledger_reference_id=user_id,
            ledger_meta=f"user_id={user_id};currency={currency};multiplier={multiplier};gift_code={session.get('gift_code') or ''}",
            gift_code=str(session.get("gift_code") or ""),
            gift_name=str(session.get("gift_name") or "NFT"),
            gift_qty_delta=1 if currency == "nft" else 0,
            gift_stars_value=int(session.get("stars_value") or 0),
        )
        if payout_value_ton > 0:
            add_feed(user_id, multiplier, _stars_equivalent(payout_value_ton, stars_rate))
        payout_ton = payout_value_ton

    add_mines_history(
        user_id,
        {
            "state": "finished",
            "result": "cashed",
            "currency": currency,
            "bet_stars": bet_stars,
            "bet_ton": bet_ton,
            "payout_stars": payout_stars if currency == "stars" else 0,
            "payout_ton": payout_ton if currency != "stars" else 0.0,
            "profit_stars": profit_stars if currency == "stars" else 0,
            "profit_ton": profit_ton if currency != "stars" else 0.0,
            "bombs_count": int(session.get("bombs_count") or 1),
            "board_size": int(session.get("board_size") or _cell_count()),
            "safe_revealed": int(session.get("safe_revealed") or 0),
            "multiplier": multiplier,
            "revealed": session.get("revealed") or [],
            "bombs": session.get("bombs") or [],
            "gift_code": str(session.get("gift_code") or ""),
            "gift_name": str(session.get("gift_name") or ""),
        },
    )
    delete_mines_session(user_id)
    payload = get_state(user_id, stars_rate, include_history=False)
    payload.update(
        {
            "result": "cashed",
            "multiplier": multiplier,
            "payout_stars": payout_stars if currency == "stars" else 0,
            "payout_ton": payout_ton if currency != "stars" else 0.0,
            "profit_stars": profit_stars if currency == "stars" else 0,
            "profit_ton": profit_ton if currency != "stars" else 0.0,
            "bombs": session.get("bombs") or [],
            "revealed": session.get("revealed") or [],
            "fair_reveal": _build_fair_reveal_from_session(session),
        }
    )
    return payload


def cashout(user_id: int, stars_rate: float) -> Tuple[Dict, int]:
    session = claim_active_mines_session(user_id)
    if not session:
        current = get_mines_session(user_id)
        if current and str(current.get("state") or "").strip().lower() == "resolving":
            return {"error": "action_in_progress", "message": "Подождите, предыдущее действие ещё обрабатывается"}, 409
        return {"error": "game_not_found", "message": "Нет активной игры в Мины"}, 404
    try:
        if int(session.get("safe_revealed") or 0) <= 0:
            _restore_active_session(user_id, session)
            return {"error": "cashout_unavailable", "message": "Сначала открой хотя бы одну безопасную клетку"}, 400
        return _finalize_win(session, user_id, stars_rate, tx_type="mines_cashout"), 200
    except Exception:
        _restore_active_session(user_id, session)
        raise


def reveal_cell(user_id: int, cell_index: int, target_rtp: float, stars_rate: float) -> Tuple[Dict, int]:
    session = claim_active_mines_session(user_id)
    if not session:
        current = get_mines_session(user_id)
        if current and str(current.get("state") or "").strip().lower() == "resolving":
            return {"error": "action_in_progress", "message": "Подождите, предыдущее действие ещё обрабатывается"}, 409
        return {"error": "game_not_found", "message": "Нет активной игры в Мины"}, 404
    try:
        total_cells = int(session.get("board_size") or _cell_count())
        idx = _safe_int(cell_index, -1)
        if idx < 0 or idx >= total_cells:
            _restore_active_session(user_id, session)
            return {"error": "invalid_cell", "message": "Некорректная клетка"}, 400

        revealed = {int(x) for x in (session.get("revealed") or [])}
        if idx in revealed:
            _restore_active_session(user_id, session)
            return {"error": "already_revealed", "message": "Эта клетка уже открыта"}, 400

        bombs = {int(x) for x in (session.get("bombs") or [])}
        currency = str(session.get("currency") or "stars")
        bet_ton = _round_ton(session.get("bet_ton") or 0.0)

        if idx in bombs:
            if currency in {"ton", "nft"} and bet_ton > 0:
                award_referral_loss_ton(
                    user_id,
                    bet_ton,
                    source="mines" if currency == "ton" else "mines_nft",
                    extra_meta=f"bombs={session.get('bombs_count')};safe_revealed={session.get('safe_revealed')};bomb_hit={idx}",
                )
            if currency == "nft":
                create_store_listing(
                    gift_code=str(session.get("gift_code") or ""),
                    gift_name=str(session.get("gift_name") or "NFT"),
                    stars_value=int(session.get("stars_value") or 0),
                    ton_value=bet_ton,
                    source_game="mines",
                    source_user_id=user_id,
                    raw_payload=_strip_fair_meta(str(session.get("event_payload_raw") or "")),
                    image_url=str(session.get("gift_image_url") or ""),
                    source_meta=f"bombs={session.get('bombs_count')};safe_revealed={session.get('safe_revealed')};bomb_hit={idx}",
                )
            add_mines_history(
                user_id,
                {
                    "state": "finished",
                    "result": "lost",
                    "currency": currency,
                    "bet_stars": int(session.get("bet_stars") or 0),
                    "bet_ton": bet_ton,
                    "payout_stars": 0,
                    "payout_ton": 0.0,
                    "profit_stars": 0,
                    "profit_ton": 0.0,
                    "bombs_count": int(session.get("bombs_count") or 1),
                    "board_size": total_cells,
                    "safe_revealed": int(session.get("safe_revealed") or 0),
                    "multiplier": 0.0,
                    "revealed": sorted(revealed),
                    "bombs": sorted(bombs),
                    "bomb_hit_index": idx,
                    "gift_code": str(session.get("gift_code") or ""),
                    "gift_name": str(session.get("gift_name") or ""),
                },
            )
            delete_mines_session(user_id)
            payload = get_state(user_id, stars_rate)
            payload.update(
                {
                    "result": "lost",
                    "bomb_hit_index": idx,
                    "bombs": sorted(bombs),
                    "revealed": sorted(revealed),
                    "safe_revealed": int(session.get("safe_revealed") or 0),
                    "fair_reveal": _build_fair_reveal_from_session(session),
                }
            )
            return payload, 200

        revealed.add(idx)
        safe_revealed = len(revealed)
        multiplier = calc_multiplier(int(session.get("bombs_count") or 1), safe_revealed, target_rtp)
        payout_stars, payout_ton = _potential_payout(currency, int(session.get("bet_stars") or 0), bet_ton, multiplier)
        session["revealed"] = sorted(revealed)
        session["safe_revealed"] = safe_revealed
        session["current_multiplier"] = multiplier
        session["potential_payout_stars"] = payout_stars
        session["potential_payout_ton"] = payout_ton
        session["state"] = "active"
        saved = save_mines_session(user_id, session)

        if safe_revealed >= max(0, total_cells - int(session.get("bombs_count") or 1)):
            return _finalize_win(saved, user_id, stars_rate, tx_type="mines_auto_cashout"), 200

        payload = _session_view(saved, user_id, stars_rate, include_history=False)
        payload.update(
            {
                "result": "safe",
                "revealed_index": idx,
                "multiplier": multiplier,
                "potential_payout_stars": payout_stars if currency == "stars" else 0,
                "potential_payout_ton": payout_ton if currency != "stars" else 0.0,
            }
        )
        return payload, 200
    except Exception:
        _restore_active_session(user_id, session)
        raise
