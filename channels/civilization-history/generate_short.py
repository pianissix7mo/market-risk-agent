"""Offline rendering with Python 3.10+, FFmpeg, Noto CJK SC and Liberation Serif.

Default: Playwright with Chromium (CHROME_PATH can override discovery).
Alternative: CANVAS_BACKEND=node with @napi-rs/canvas 0.1.100.
Set CJK_FONT_DIR to standalone SC font files when TTC discovery fails.
Keep the local cache, JSONL inputs and output outside the repository.
Run with --help for arguments. Set SAMPLE_MP4 when running unittest
discovery in tests/ to verify a finished video with ffprobe.
"""
import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path


def select(path, key, value):
    with path.open(encoding="utf-8-sig") as stream:
        rows = [row for line in stream if line.strip()
                if (row := json.loads(line))[key] == value]
    if len(rows) != 1:
        raise ValueError(f"Expected one record for {value}")
    return rows[0]


def verified(root, file_id, name, digest):
    for key in [file_id, name]:
        if not key or Path(key).name != key:
            raise ValueError("Invalid asset key")
        path = (root / key).resolve()
        if path.is_relative_to(root.resolve()) and path.is_file():
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError("Asset does not match catalog")
            return raw
    raise FileNotFoundError(name)


def validate(row):
    if [(s["index"], s[START], s[DURATION]) for s in row["screens"]] != [
            (n + 1, n * 4, 4) for n in range(4)]:
        raise ValueError("Expected four consecutive 4s scenes")
    if any(not s["text"].strip() for s in row["screens"]):
        raise ValueError("Missing copy")


START, DURATION = "start_s", "duration_s"


def prepare(row, args):
    visual = row["visual"]
    files = visual["asset_files"]
    if visual["mode"] == "original_only" and not files:
        return None, "原创示意图"
    name, = files
    asset = select(args.manifest, "name", name)
    if row["id"] not in asset["episode_ids"] or not asset["license"]:
        raise ValueError("Unmatched exhibit")
    raw = verified(args.assets, asset["drive_file_id"], name, asset["sha256"])
    credits = "\n".join(asset[key] for key in
                        ("title", "creator", "credit", "license", "source_url", "rights_url"))
    if visual["mode"] == "basemap_plus_original":
        if visual["map"]["projection"] != "equirectangular" or asset["asset_type"] != "vector_basemap":
            raise ValueError("Unsupported projection or basemap")
        return json.loads(raw), credits
    if visual["mode"] != "documented_image" or not name.endswith(".jpg"):
        raise ValueError("Unsupported exhibit")
    return base64.b64encode(raw).decode(), credits


def render(row, media, credits, output):
    template = Path(__file__).parent / "templates" / "short.html"
    output.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg", "-v", "error", "-y", "-f", "image2pipe", "-framerate", "30",
        "-threads", "2", "-c:v", "mjpeg", "-i", "-", "-an", "-vf",
        "scale=in_range=full:out_range=tv:in_color_matrix=bt601:out_color_matrix=bt709",
        "-c:v", "libx264", "-threads", "3", "-preset", "veryfast", "-crf", "16",
        "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_trc", "bt709",
        "-color_primaries", "bt709", "-movflags", "+faststart",
        "-metadata", "comment=" + credits, str(output)]
    if os.getenv("CANVAS_BACKEND") == "node":
        with subprocess.Popen(command, stdin=subprocess.PIPE) as encoder:
            subprocess.run(["node", str(template.parents[1] / "canvas.cjs")],
                           input=json.dumps([row, media]).encode(),
                           stdout=encoder.stdin, check=True)
            encoder.stdin.close()
            if encoder.wait():
                raise RuntimeError("Encoding failed")
        return

    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME_PATH") or
                                     shutil.which("chromium"))
        page = browser.new_page(viewport={"width": 1080, "height": 1920}, offline=True)
        page.set_content(template.read_text(encoding="utf-8"))
        page.evaluate("setup", [row, media])
        for frame in (0, 119, 120, 239, 240, 359, 360, 479):
            page.evaluate("draw", frame)
        with subprocess.Popen(command, stdin=subprocess.PIPE) as encoder:
            for frame in range(480):
                encoder.stdin.write(base64.b64decode(page.evaluate("encode", frame)))
            encoder.stdin.close()
            if encoder.wait():
                raise RuntimeError("Encoding failed")
        browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("annual", type=Path, help="Local annual JSONL")
    parser.add_argument("assets", type=Path, help="Private cache keyed by Drive ID or filename")
    parser.add_argument("episode")
    parser.add_argument("output", type=Path)
    parser.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args()
    row = select(args.annual, "id", args.episode)
    validate(row)
    media, credits = prepare(row, args)
    render(row, media, credits, args.output)


if __name__ == "__main__":
    main()
