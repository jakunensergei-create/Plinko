from secrets import SystemRandom

from config import LUCKY_BLUE_WEIGHT, LUCKY_ORANGE_WEIGHT, LUCKY_RED_WEIGHT

_rng = SystemRandom()
_DEFAULT_SAFE_MAX_PLAYER_RTP = 0.98

OUTCOMES = {
    'blue': {'multiplier': 2, 'title': 'x2 Синий'},
    'orange': {'multiplier': 2, 'title': 'x2 Оранжевый'},
    'red': {'multiplier': 5, 'title': 'x5 Красный'},
}


def _weight(value, default):
    try:
        value = float(value)
    except Exception:
        value = default
    return max(0.0, value)


def _default_weights():
    return {
        'blue': 0.49,
        'orange': 0.49,
        'red': 0.02,
    }


def _min_feasible_target_rtp():
    inverse_sum = 0.0
    for meta in OUTCOMES.values():
        multiplier = max(1.0, float(meta.get('multiplier') or 1.0))
        inverse_sum += 1.0 / multiplier
    if inverse_sum <= 0.0:
        return _DEFAULT_SAFE_MAX_PLAYER_RTP
    return min(0.99, max(0.01, 1.0 / inverse_sum))


def _normalize_target_rtp(target_rtp):
    try:
        value = float(target_rtp)
    except Exception:
        value = _DEFAULT_SAFE_MAX_PLAYER_RTP
    if value > 1.0:
        value /= 100.0
    min_feasible = _min_feasible_target_rtp()
    return max(min_feasible, min(0.99, value))


def _safe_weights(base_weights, target_rtp=None):
    safe_target_rtp = _normalize_target_rtp(target_rtp)
    caps = {}
    for color, meta in OUTCOMES.items():
        multiplier = max(1.0, float(meta.get('multiplier') or 1.0))
        caps[color] = safe_target_rtp / multiplier

    safe = {}
    for color in OUTCOMES.keys():
        safe[color] = min(float(base_weights.get(color) or 0.0), float(caps[color]))

    total = float(sum(safe.values()))
    if total <= 0.0:
        safe = {k: min(_default_weights()[k], caps[k]) for k in OUTCOMES.keys()}
        total = float(sum(safe.values()))

    if total < 1.0 - 1e-9:
        remaining = 1.0 - total
        for _ in range(8):
            spare = {c: max(0.0, caps[c] - safe[c]) for c in OUTCOMES.keys()}
            spare_total = float(sum(spare.values()))
            if spare_total <= 1e-12:
                break
            added = 0.0
            for color in OUTCOMES.keys():
                if spare[color] <= 0:
                    continue
                add_part = min(spare[color], remaining * (spare[color] / spare_total))
                if add_part <= 0:
                    continue
                safe[color] += add_part
                added += add_part
            remaining = max(0.0, remaining - added)
            if remaining <= 1e-9:
                break
    elif total > 1.0 + 1e-9:
        safe = {k: (v / total) for k, v in safe.items()}

    fixed_total = float(sum(safe.values()))
    if fixed_total <= 0.0:
        fallback = _default_weights()
        return {k: float(v) for k, v in fallback.items()}
    return {k: float(v) / fixed_total for k, v in safe.items()}


def get_weights(target_rtp=None):
    blue = _weight(LUCKY_BLUE_WEIGHT, 49.0)
    orange = _weight(LUCKY_ORANGE_WEIGHT, 49.0)
    red = _weight(LUCKY_RED_WEIGHT, 2.0)
    total = blue + orange + red
    if total <= 0:
        return _safe_weights(_default_weights(), target_rtp=target_rtp)
    base = {
        'blue': blue / total,
        'orange': orange / total,
        'red': red / total,
    }
    return _safe_weights(base, target_rtp=target_rtp)


def expected_rtp(weights=None, target_rtp=None):
    weights = weights or get_weights(target_rtp=target_rtp)
    return {
        'blue': round(weights['blue'] * 2.0, 4),
        'orange': round(weights['orange'] * 2.0, 4),
        'red': round(weights['red'] * 5.0, 4),
    }


def spin(target_rtp=None):
    weights = get_weights(target_rtp=target_rtp)
    keys = ['blue', 'orange', 'red']
    outcome = _rng.choices(keys, weights=[weights[k] for k in keys], k=1)[0]
    meta = OUTCOMES[outcome]
    rtp_map = expected_rtp(weights, target_rtp=target_rtp)
    return {
        'color': outcome,
        'multiplier': int(meta['multiplier']),
        'title': meta['title'],
        'weights': {k: round(v, 6) for k, v in weights.items()},
        'rtp_by_color': rtp_map,
        'max_player_rtp': round(max(rtp_map.values()), 4),
        'target_rtp_applied': round(_normalize_target_rtp(target_rtp), 4),
        'min_feasible_target_rtp': round(_min_feasible_target_rtp(), 4),
    }
