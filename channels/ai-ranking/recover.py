"""After manually verifying Studio, reconcile a single AI upload claim.

Never upload anything here; public history is restored only from an exact,
trusted receipt and staged snapshot bound to this encrypted upload claim.
"""
import argparse
import re
import sys
from pathlib import Path
from delivery import State
from shared import history_store


def verified_public_files(claim, vid, receipt_path, snapshot_path):
    digest = history_store.pending_payload_digests(snapshot_path=snapshot_path)
    receipt = history_store.validate_upload_receipt(
        receipt_path, expected_channel="ai-ranking", expected_date=claim["date"],
    )
    if (
        not claim.get("claim_id")
        or claim.get("pending_sha256") != digest
        or receipt.get("claim_id") != claim["claim_id"]
        or receipt.get("pending_sha256") != digest
        or receipt.get("video_id") != vid
        or receipt.get("market_date") != claim["date"]
        or receipt.get("privacy") != "public"
        or receipt.get("mode") != "public"
        or receipt.get("delivery_outcome") != "newly_uploaded"
    ):
        raise ValueError("Receipt/snapshot do not match this exact confirmed public AI upload")
    # Validate full staged data before changing encrypted state.
    history_store.commit_after_upload(
        "ai-ranking", receipt_path=receipt_path, pending_snapshot_path=snapshot_path, dry_run=True,
    )


def recover(store, vid, *, receipt_path=None, snapshot_path=None):
    if vid != "NO_UPLOAD" and not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        raise ValueError("Expected an ASCII 11-character video ID")
    if (receipt_path is None) != (snapshot_path is None):
        raise ValueError("Supply both trusted receipt and snapshot, or neither")
    restore_public = receipt_path is not None
    state = store.data
    pending = state.get("pending")
    if not pending:
        # A previous save may have confirmed delivery but snapshot commit was
        # interrupted. Only the most recent bound public claim can be replayed.
        last = state.get("last_public_claim") or {}
        day = last.get("date")
        if (not restore_public or last.get("video_id") != vid
                or state.get("sent", {}).get(day) != vid
                or state.get("sent_modes", {}).get(day) != "public"):
            raise RuntimeError("No matching pending or confirmed public recovery claim")
        verified_public_files(last, vid, receipt_path, snapshot_path)
        history_store.commit_after_upload("ai-ranking", receipt_path=receipt_path, pending_snapshot_path=snapshot_path)
        return "Restored verified public snapshot"
    if vid == "NO_UPLOAD":
        if pending.get("date") in state.get("sent", {}):
            raise RuntimeError("A confirmed AI video already exists for this claim's date")
        if restore_public:
            raise ValueError("NO_UPLOAD cannot restore a snapshot")
        del state["pending"]
        store.save()
        return "Cleared pending after manual verification of no upload"

    mode, day = pending["mode"], pending["date"]
    if mode not in {"public", "private"}:
        raise ValueError("Invalid pending AI mode")
    if (state.get("sent", {}).get(day) not in {None, vid}
            or state.get("sent_modes", {}).get(day) not in {None, mode}):
        raise RuntimeError("Conflicting confirmed AI video; reconcile before recovery")
    if restore_public:
        if mode != "public":
            raise ValueError("Private recovery must not commit a public snapshot")
        verified_public_files(pending, vid, receipt_path, snapshot_path)
    state.setdefault("sent", {})[day] = vid
    state.setdefault("sent_modes", {})[day] = mode
    board = pending["board"]
    state.setdefault("last", {})[mode + str(board["t"])] = board
    track = history_store._music_name(pending.get("music_track"))
    if mode == "private" and track and (state.get("last_private_music") or {}).get("date", "") <= day:
        state["last_private_music"] = {"date": day, "video_id": vid, "track": track}
    if (mode == "public" and pending.get("claim_id") and pending.get("pending_sha256")
            and (state.get("last_public_claim") or {}).get("date", "") <= day):
        state["last_public_claim"] = {"date": day, "video_id": vid, "claim_id": pending["claim_id"],
                                      "pending_sha256": pending["pending_sha256"]}
    del state["pending"]
    store.save()
    if restore_public:
        history_store.commit_after_upload("ai-ranking", receipt_path=receipt_path, pending_snapshot_path=snapshot_path)
        return "Recovered confirmed upload and verified public snapshot"
    if mode == "public":
        print("No trusted public receipt/snapshot supplied; only delivery state recovered.", file=sys.stderr)
    return "Recovered confirmed upload"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video_id", help="Manually verified Studio ID, or NO_UPLOAD after verifying absence")
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--snapshot", type=Path)
    args = parser.parse_args()
    if args.video_id != "NO_UPLOAD" and not re.fullmatch(r"[A-Za-z0-9_-]{11}", args.video_id):
        parser.error("Expected an ASCII 11-character video ID")
    print(recover(State(), args.video_id, receipt_path=args.receipt, snapshot_path=args.snapshot))


if __name__ == "__main__":
    main()
