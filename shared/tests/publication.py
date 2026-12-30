"""Exercise both publication stages against a test-only local Git remote."""
import json
import tempfile
from pathlib import Path

from shared import history_store


def publish_fixture(fetch_data, payload, store, now):
    assert store.remote_url and Path(store.remote_url).is_dir()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        hist, snap = fetch_data.stage_pending_records(payload, root)
        pending = json.loads(hist.read_text())
        assert not any(key.startswith(("daily:", "snapshot:")) for key in pending["item_ids"])
        receipt = history_store.build_upload_receipt(
            channel=store.channel, video_id="fixture-video",
            market_date=payload["market_date"], date_toronto=history_store.toronto_date_str(now),
            uploaded_at=now.isoformat(),
        )
        path = root / "upload_receipt.json"
        path.write_text(json.dumps(receipt))
        history_store.commit_after_upload(
            store.channel, branch=store.branch, remote_url=store.remote_url, now=now,
            receipt_path=path, pending_history_path=hist, pending_snapshot_path=snap,
        )
