"""Official rate-limit responses mapped to the windows shown in the cockpit."""

import time


def _integer(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _object(value):
    return value if isinstance(value, dict) else {}


def resets_in_human(resets_at, now=None):
    """Format an absolute Unix reset time. Missing times have no countdown."""
    if resets_at is None:
        return "时间未知"
    remaining = int(resets_at - (time.time() if now is None else now))
    if remaining < 60:
        return "即将重置"
    hours, minutes = divmod(remaining // 60, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}天{hours}小时"
    if hours:
        return f"{hours}小时{minutes}分"
    return f"{minutes}分"


def _canonical_period(minutes):
    if minutes is None:
        return None
    if 240 <= minutes <= 360:
        return "5h"
    if 9000 <= minutes <= 11520:
        return "7d"
    if 40000 <= minutes <= 46000:
        return "30d"
    return None


def _other_period_label(minutes):
    if minutes is None or minutes <= 0:
        return "未知周期"
    if minutes < 1440:
        return f"{round(minutes / 60)}h"
    return f"{round(minutes / 1440)}d"


def compute_account_score(snapshot: dict) -> float:
    short = snapshot.get("window_5h")
    week = snapshot.get("window_7d")
    primary = short or week
    if (snapshot.get("ordinary_usage_allowed") is False or not primary
            or primary["remaining_percent"] <= 0):
        return 0.0
    if short:
        score = 0.65 * short["remaining_percent"]
        if week:
            score += 0.35 * week["remaining_percent"]
    else:
        score = week["remaining_percent"]
        if (snapshot.get("plan_type") or "").lower() == "pro":
            score += 5
    return round(float(max(0, min(105, score))), 2)


def normalize_rate_limits(raw_resp: dict) -> dict:
    result = raw_resp.get("result", raw_resp)
    if not isinstance(result, dict):
        raise ValueError("额度响应格式无效")
    fallback = _object(_object(result.get("rateLimitsByLimitId")).get("codex"))
    limits = _object(result.get("rateLimits"))
    if fallback and (limits.get("limitId") not in (None, "codex")
                     or not any(limits.get(k) for k in ("primary", "secondary"))):
        limits = fallback
    windows = {}
    others = []
    for name in ("primary", "secondary"):
        raw = limits.get(name)
        if not isinstance(raw, dict):
            continue
        used = _integer(raw.get("usedPercent"))
        if used is None:
            continue
        duration = _integer(raw.get("windowDurationMins"))
        period = _canonical_period(duration)
        label = period or _other_period_label(duration)
        reset = _integer(raw.get("resetsAt"))
        window = {
            "label": label,
            "used_percent": used,
            "remaining_percent": max(0, min(100, 100 - used)),
            "window_duration_mins": duration,
            "resets_at": reset,
            "resets_in_human": resets_in_human(reset),
        }
        if period in ("5h", "7d") and period not in windows:
            windows[period] = window
        else:
            others.append(window)
    credits = _object(limits.get("credits"))
    balance = credits.get("balance")
    allowed = result.get("ordinaryUsageAllowed")
    reset_credits = _object(result.get("rateLimitResetCredits"))
    snapshot = {
        "account_id": result.get("accountId"),
        "plan_type": limits.get("planType") or result.get("planType"),
        "ordinary_usage_allowed": allowed if isinstance(allowed, bool) else None,
        "window_5h": windows.get("5h"),
        "window_7d": windows.get("7d"),
        "window_other": others,
        "reset_credits_available": max(0, _integer(reset_credits.get("availableCount")) or 0),
        "credits_balance": str(balance) if isinstance(balance, (str, int, float)) else None,
    }
    snapshot["score"] = compute_account_score(snapshot)
    return snapshot


parse_rate_limits = normalize_rate_limits
