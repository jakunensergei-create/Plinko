from secrets import SystemRandom
import hashlib
import random

BASE_MULTIPLIERS = [0, 2, 0, 5, 0, 8, 0, 5, 0, 2, 0]
ROWS = 10
SLOTS = len(BASE_MULTIPLIERS)
BASE_WEIGHTS = [170, 95, 80, 85, 55, 30, 55, 85, 80, 95, 170]
_rng = SystemRandom()


def _target_rtp(target_rtp):
    try:
        value = float(target_rtp)
    except Exception:
        value = 0.98
    if value > 1:
        value = value / 100.0
    return max(0.01, min(value, 0.99))


def _expected_multiplier_for_weights(weights):
    total = float(sum(weights))
    if total <= 0:
        return 0.0
    return sum(float(m) * float(w) for m, w in zip(BASE_MULTIPLIERS, weights)) / total


def _weighted_expected_with_alpha(base_weights, alpha):
    adjusted = [float(w) * ((float(m) + 1.0) ** float(alpha)) for m, w in zip(BASE_MULTIPLIERS, base_weights)]
    return _expected_multiplier_for_weights(adjusted), adjusted


def get_active_weights(target_rtp=0.98, risk=None):
    target = _target_rtp(target_rtp)
    base_ev = _expected_multiplier_for_weights(BASE_WEIGHTS)
    if abs(base_ev - target) < 1e-6:
        return list(BASE_WEIGHTS)

    lo, hi = -12.0, 12.0
    best_weights = list(BASE_WEIGHTS)
    best_diff = abs(base_ev - target)

    for _ in range(80):
        mid = (lo + hi) / 2.0
        ev, candidate = _weighted_expected_with_alpha(BASE_WEIGHTS, mid)
        diff = abs(ev - target)
        if diff < best_diff:
            best_diff = diff
            best_weights = candidate
        if ev < target:
            lo = mid
        else:
            hi = mid

    return [max(0.0001, float(w)) for w in best_weights]


def get_scaled_multipliers(target_rtp=0.98, risk=None):
    return [float(m) for m in BASE_MULTIPLIERS]


def expected_rtp(risk=None, target_rtp=0.98):
    weights = get_active_weights(target_rtp=target_rtp)
    return float(_expected_multiplier_for_weights(weights))


def _build_path(slot_index: int) -> list[int]:
    slot_index = max(0, min(SLOTS - 1, int(slot_index)))
    path = [1] * slot_index + [0] * (ROWS - slot_index)
    _rng.shuffle(path)
    return path


def _rng_for_seed(seed: str) -> random.Random:
    digest = hashlib.sha256(str(seed or "").encode("utf-8")).digest()
    seed_int = int.from_bytes(digest, "big", signed=False)
    return random.Random(seed_int)


def _weighted_slot_for_rng(weights, rng_obj: random.Random) -> int:
    total = float(sum(float(w) for w in (weights or [])))
    if total <= 0:
        return 0
    marker = rng_obj.random() * total
    acc = 0.0
    for idx, w in enumerate(weights):
        acc += float(w)
        if marker <= acc:
            return int(idx)
    return max(0, len(weights) - 1)


def _build_path_for_rng(slot_index: int, rng_obj: random.Random) -> list[int]:
    slot_index = max(0, min(SLOTS - 1, int(slot_index)))
    path = [1] * slot_index + [0] * (ROWS - slot_index)
    rng_obj.shuffle(path)
    return path


def spin(user_id, bet, risk=None, target_rtp=0.98, fair_seed=None):
    bet = int(bet)
    if bet <= 0:
        raise ValueError('bet must be greater than 0')

    weights = get_active_weights(target_rtp=target_rtp)
    if fair_seed is not None:
        seeded_rng = _rng_for_seed(str(fair_seed))
        slot = _weighted_slot_for_rng(weights, seeded_rng)
        path = _build_path_for_rng(slot, seeded_rng)
    else:
        slot = _rng.choices(range(SLOTS), weights=weights, k=1)[0]
        path = _build_path(slot)
    multiplier = float(BASE_MULTIPLIERS[slot])

    return {
        'slot': int(slot),
        'multiplier': multiplier,
        'win': int(round(bet * multiplier)),
        'path': path,
        'rows': ROWS,
        'rtp': round(expected_rtp(target_rtp=target_rtp), 4),
        'target_rtp': round(_target_rtp(target_rtp), 4),
    }
