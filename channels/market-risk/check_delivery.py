"""Read-only market-risk scheduling check, shared by production and morning recovery.

The run's success is not proof of publication. Use the same completed-session
calendar as the data generator and the existing channel-scoped ledger reader
(with its legacy fallback). Keep ambiguous states blocked for reconciliation.
"""
from __future__ import annotations

import re
import sys
from datetime import datetime

from daily_risk import latest_completed_bar_cutoff
from shared.youtube_upload import load_upload_state


def should_run_for_session(now: datetime | None = None) -> bool:
    """True only if the latest completed trading session has no upload claim."""
    day = latest_completed_bar_cutoff(now).isoformat()
    state, _ = load_upload_state(channel="market-risk")
    uploads = state["uploads"]
    # Both names are recognized by the production uploader (including legacy
    # ledgers). A conflicted or malformed claim must never permit a retry.
    video_ids = set()
    for prefix in ("finance", "market-risk"):
        key = f"{prefix}:{day}"
        if key not in uploads:
            continue
        entry = uploads[key]
        if not isinstance(entry, dict):
            raise RuntimeError("Invalid market-risk upload claim; reconcile the ledger")
        if str(entry.get("status", "")).lower() == "pending":
            raise RuntimeError("Market-risk upload pending; reconcile in YouTube Studio")
        video_id = entry.get("video_id")
        if (
            str(entry.get("status", "")).lower() != "confirmed"
            or not isinstance(video_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id)
            or entry.get("market_date", day) != day
            or entry.get("state_channel", "market-risk") not in {"market-risk", "finance"}
        ):
            raise RuntimeError("Invalid market-risk upload claim; reconcile the ledger")
        video_ids.add(video_id)
    if len(video_ids) > 1:
        raise RuntimeError("Conflicting market-risk upload claims; reconcile the ledger")
    # Respect existing confirmed private/unlisted deliveries as well: never
    # upload a second copy automatically to change visibility.
    return not video_ids


def main() -> int:
    try:
        should_run = should_run_for_session()
    except Exception as exc:
        # No raw remote response or auth configuration in logs. A failing
        # check is neither proof of delivery nor permission to upload.
        why = (
            "A claim is pending or invalid; verify the ledger/YouTube Studio."
            if isinstance(exc, RuntimeError) and "market-risk upload" in str(exc).lower()
            else "Unable to check the market-risk upload ledger."
        )
        print(f"::error::{why} ({type(exc).__name__})", file=sys.stderr)
        return 1
    print("should_run=" + ("true" if should_run else "false"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
