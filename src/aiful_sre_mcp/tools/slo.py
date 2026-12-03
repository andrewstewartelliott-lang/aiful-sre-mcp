"""SLO and error-budget arithmetic. Pure functions: no I/O, safe to call anywhere."""

from __future__ import annotations

from typing import Annotated

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from aiful_sre_mcp.tools import READ_ONLY_LOCAL

SloPercent = Annotated[float, Field(gt=0, lt=100, description="SLO target as a percent, e.g. 99.9")]

# Multiwindow, multi-burn-rate alerts from the Google SRE Workbook (ch. 5), for a 30-day SLO:
# (name, long window hours, short window hours, share of budget spent in the long window)
_ALERT_POLICIES = [
    ("page_fast", 1, 5 / 60, 0.02),
    ("page_slow", 6, 0.5, 0.05),
    ("ticket", 72, 6, 0.10),
]


def _fmt_duration(seconds: float) -> str:
    seconds = max(0.0, seconds)
    days, rem = divmod(int(round(seconds)), 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = [f"{days}d"] if days else []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def availability_to_downtime(availability_percent: SloPercent) -> dict:
    """Allowed downtime per day, week, 30 days, quarter and year for an availability target."""
    budget = 1 - availability_percent / 100
    periods = {"day": 1, "week": 7, "30_days": 30, "quarter": 91.25, "year": 365}
    return {
        "availability_percent": availability_percent,
        "error_budget_ratio": budget,
        "allowed_downtime": {
            name: {
                "seconds": round(days * 86400 * budget, 1),
                "human": _fmt_duration(days * 86400 * budget),
            }
            for name, days in periods.items()
        },
    }


def calculate_error_budget(
    slo_target_percent: SloPercent,
    window_days: Annotated[float, Field(gt=0, le=366)] = 30,
    total_events: Annotated[int | None, Field(ge=0, description="Requests in the window.")] = None,
    bad_events: Annotated[
        int | None, Field(ge=0, description="Failed requests in the window.")
    ] = None,
    downtime_minutes: Annotated[
        float | None, Field(ge=0, description="For time-based SLOs: minutes of downtime so far.")
    ] = None,
) -> dict:
    """Error budget for an SLO window, and how much of it is spent.

    Give total_events and bad_events for a request-based SLO, or downtime_minutes for a
    time-based one. With neither, returns only the size of the budget.
    """
    budget_ratio = 1 - slo_target_percent / 100
    window_minutes = window_days * 24 * 60
    result: dict = {
        "slo_target_percent": slo_target_percent,
        "window_days": window_days,
        "error_budget_ratio": budget_ratio,
        "budget_minutes": round(window_minutes * budget_ratio, 2),
        "budget_human": _fmt_duration(window_minutes * budget_ratio * 60),
    }

    consumed: float | None = None
    if total_events is not None or bad_events is not None:
        if total_events is None or bad_events is None:
            raise ToolError("give both total_events and bad_events")
        if bad_events > total_events:
            raise ToolError("bad_events cannot exceed total_events")
        if total_events == 0:
            raise ToolError("total_events must be greater than 0")
        allowed_bad = total_events * budget_ratio
        consumed = bad_events / allowed_bad
        result.update(
            {
                "observed_success_percent": round(100 * (1 - bad_events / total_events), 5),
                "allowed_bad_events": round(allowed_bad, 1),
                "remaining_bad_events": round(allowed_bad - bad_events, 1),
            }
        )
    elif downtime_minutes is not None:
        consumed = downtime_minutes / (window_minutes * budget_ratio)
        result["remaining_minutes"] = round(window_minutes * budget_ratio - downtime_minutes, 2)

    if consumed is not None:
        result["budget_consumed_percent"] = round(consumed * 100, 2)
        result["budget_remaining_percent"] = round((1 - consumed) * 100, 2)
        result["slo_met"] = consumed <= 1
        result["status"] = (
            "exhausted" if consumed >= 1 else "at_risk" if consumed >= 0.75 else "healthy"
        )
    return result


def calculate_burn_rate(
    slo_target_percent: SloPercent,
    error_rate_percent: Annotated[
        float, Field(ge=0, le=100, description="Observed error rate over the lookback, percent.")
    ],
    slo_window_days: Annotated[float, Field(gt=0, le=366)] = 30,
    budget_remaining_percent: Annotated[float, Field(ge=0, le=100)] = 100,
) -> dict:
    """How fast an error rate burns the budget, when it runs out, and which alerts would fire.

    A burn rate of 1 spends exactly the whole budget over the SLO window.
    Alert thresholds follow the multiwindow, multi-burn-rate policy of the Google SRE Workbook.
    """
    budget_ratio = 1 - slo_target_percent / 100
    burn_rate = (error_rate_percent / 100) / budget_ratio
    window_hours = slo_window_days * 24

    if burn_rate > 0:
        hours_to_exhaustion = (budget_remaining_percent / 100) * window_hours / burn_rate
        exhaustion = {
            "hours": round(hours_to_exhaustion, 2),
            "human": _fmt_duration(hours_to_exhaustion * 3600),
        }
    else:
        exhaustion = None

    alerts = []
    for name, long_h, short_h, share in _ALERT_POLICIES:
        threshold = share * window_hours / long_h
        alerts.append(
            {
                "policy": name,
                "long_window": _fmt_duration(long_h * 3600),
                "short_window": _fmt_duration(short_h * 3600),
                "burn_rate_threshold": round(threshold, 2),
                "error_rate_threshold_percent": round(threshold * budget_ratio * 100, 4),
                "would_fire": burn_rate >= threshold,
            }
        )

    return {
        "slo_target_percent": slo_target_percent,
        "error_rate_percent": error_rate_percent,
        "burn_rate": round(burn_rate, 3),
        "budget_exhausted_in": exhaustion,
        "alert_policies": alerts,
        "severity": next((a["policy"] for a in alerts if a["would_fire"]), "none"),
    }


def register(mcp: FastMCP) -> None:
    for fn in (availability_to_downtime, calculate_error_budget, calculate_burn_rate):
        mcp.tool(fn, tags={"slo"}, annotations=READ_ONLY_LOCAL)
