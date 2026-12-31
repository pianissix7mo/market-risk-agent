"""Offline acceptance: use the production selector, render, mux and delivery path.
Only I/O to external services is faked. All content and the audio track are synthetic.
Run as python -m shared.tests.annual_render_smoke [channel ...] with production media tools.
"""
import hashlib
import os
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import shared
from shared import annual_shorts as daily

DAY = "2027-01-01"
CID = "UC" + "x" * 22


def fixture(channel, tmp):
    if channel == "careers-future":
        return dict(id="PF2027-001", subject="虚拟职业", soc="00-0000", hook="示例",
                    official_title="Synthetic occupation", editorial_angle="测试",
                    sources={"credit": "Synthetic"}, data=dict(
                        country="US", currency="USD", wage_year=2025, projection_years=[2025, 2035],
                        typical_entry_education="Bachelor's degree", on_the_job_training="None",
                        median_annual_wage_usd=10000, employment_2025=100, employment_2035=120,
                        net_change_jobs=20, net_change_pct=20, annual_average_openings=10))
    if channel == "hard-math-decoded":
        return dict(id="MATH2027-001", question="One plus one?", answer="2",
                    visual={"scene": "synthetic"}, screens=[
                        dict(stage=s, seconds=4, text=t) for s, t in zip(
                            ["Question", "Think", "Answer", "Why"], ["One plus one?", "Count", "2", "One pair"])])
    stars = channel == "human-stars"
    screens = [dict(index=i+1, text="测试", visual={"short_label": "测试"},
                    **({"start_sec": 4*i, "duration_sec": 4} if stars else
                       {"start_s": 4*i, "duration_s": 4})) for i in range(4)]
    if not stars:
        return dict(id="HIS2027-001", title="测试", era="示例", region="测试", category="类别",
                    screens=screens, visual=dict(mode="original_only", kind="timeline",
                                                  asset_files=[], labels=["测试"]))
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=blue:s=300x400", "-threads", "1", "-frames:v", "1", tmp / "fixture.jpg"],
                   check=True)
    file = dict(id="fixture", relative_file="fixture.jpg",
                sha256=hashlib.sha256((tmp / "fixture.jpg").read_bytes()).hexdigest())
    return dict(id="PH2027-001", person_id="test", date=DAY, birth_date="1900-01-01",
                birth_year=1900, field="样例", region_context="测试", name_zh="示例",
                name_original="Test", screens=screens, portrait=dict(file=file, artist="Fixture",
                    license="CC0", modifications="None", attribution_description="Synthetic", page_url=""))


def run(channel, tmp, silence):
    row = fixture(channel, tmp)
    store = {"uploads": {}}
    api = Mock()
    api.load_upload_state.return_value = (store, None)
    api.verify_expected_channel.return_value = CID
    api.upload_video.return_value = "testvideo01"

    def update(key, entry, message, **kwargs):
        assert store["uploads"][key]["status"] == "pending"
        store["uploads"][key] = entry

    api.update_upload_state_entry.side_effect = update
    with ExitStack() as s:
        def mock(obj, attr, **kw):
            return s.enter_context(patch.object(obj, attr, **kw))

        s.enter_context(patch.dict(os.environ, dict(CHANNEL=channel, ENABLED="yes",
                       EXPECTED_YOUTUBE_CHANNEL_ID=CID, ALL_CHANNEL_IDS=CID, GITHUB_REF="refs/heads/main",
                       GITHUB_EVENT_NAME="workflow_dispatch")))
        s.enter_context(patch.object(shared, "youtube_upload", api, create=True))
        s.enter_context(patch.object(daily.audio_pool, "FALLBACK_MUSIC_FILE", silence))
        mock(daily.history_store, "toronto_date_str", return_value=DAY)
        mock(daily.annual_drive, "catalog", return_value=("fixture", [row]))
        if channel == "human-stars":
            mock(daily.annual_drive, "records", return_value=[row])
            mock(daily.annual_drive, "asset", return_value=(tmp / "fixture.jpg").read_bytes())
        mock(daily.annual_drive, "drive", side_effect=AssertionError("Unexpected network"))
        mock(daily.state_sync, "update_json_file", side_effect=lambda path, mutate, *a, **k: mutate(store))
        daily.main()
        daily.main()  # already confirmed: no second submission
        assert api.upload_video.call_count == 1
        assert store["uploads"][f"{channel}:{DAY}"]["status"] == "confirmed"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        silence = tmp / "silence.wav"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        "anullsrc=r=44100:cl=stereo", "-t", "1", silence], check=True)
        for channel in (sys.argv[1:] or daily.SUBJECT):
            run(channel, tmp, silence)
            print(f"{channel}: 480 frames / 16 seconds / AAC / one simulated upload", flush=True)
