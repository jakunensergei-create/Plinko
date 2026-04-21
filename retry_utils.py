def format_retry_after_text(seconds: int) -> str:
    seconds = max(0, int(seconds or 0))
    if seconds <= 0:
        return ""
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, sec = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}д")
    if hours:
        parts.append(f"{hours}ч")
    if minutes:
        parts.append(f"{minutes}м")
    if sec and not parts:
        parts.append(f"{sec}с")
    return " ".join(parts[:3])
