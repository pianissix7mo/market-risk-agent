"""Neutral, consistent display labels for binary market probabilities."""
import math


def format_probability_pct(prob: float) -> str:
    if not math.isfinite(prob) or not (0.0 <= prob <= 1.0):
        raise ValueError(f"Probability must be within [0, 1], got {prob!r}")
    pct = prob * 100.0
    if pct == 0.0:
        return "0%"
    if pct == 100.0:
        return "100%"
    # Fullwidth mathematical signs preserve inequality semantics while
    # remaining valid YouTube metadata. Never round a non-extreme to 0/100%.
    if pct < 0.5:
        return "＜1%"
    if pct < 1.0:
        return "＜1%" if round(pct, 1) >= 1.0 else f"{pct:.1f}%"
    if pct >= 99.5:
        return "＞99%"
    return f"{int(math.floor(pct + 0.5))}%"
