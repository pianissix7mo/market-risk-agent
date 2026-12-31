"""Read only direct descendants of the configured private collection."""
import hashlib
import json
import os
import re
from urllib import parse, request

FOLDER = "application/vnd.google-apps.folder"
CATALOGS = {
    "careers-future": ("01 专业与未来", "专业与未来_2027_FINAL_365.jsonl", "PF"),
    "hard-math-decoded": ("02 Hard Math Decoded", "Hard_Math_Decoded_2027_FINAL_AUDITED_365.jsonl", "MATH"),
    "human-stars": ("03 人类群星录", "人类群星录_2027_FINAL_365_实存版.jsonl", "PH"),
    "civilization-history": ("04 人类文明与战争史", "人类文明与战争史_2027_FINAL_365.jsonl", "HIS"),
}
INDEX = {
    "human-stars": "人类群星录_2027_肖像实存资产清单_365.jsonl",
    "civilization-history": "人类文明与战争史_2027_FINAL_365_assets.jsonl",
}


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def checked(key):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
        raise ValueError("Invalid identifier")
    return key


def drive(key="", **params):
    url = "https://www.googleapis.com/drive/v3/files"
    if key:
        url += "/" + checked(key)
    req = request.Request(url + "?" + parse.urlencode(params),
                          headers={"Authorization": "Bearer " + os.environ["ACCESS_TOKEN"]})
    limit = 16 << 20
    with request.build_opener(NoRedirect()).open(req, timeout=30) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Oversize file")
    return raw if params.get("alt") == "media" else json.loads(raw)


def metadata(key):
    info = drive(checked(key), fields="id,parents,name,mimeType,trashed")
    if info["id"] != key or info["trashed"] or info["mimeType"].endswith(".shortcut"):
        raise ValueError("Invalid Drive entry")
    return info


def child(parent, name, folder=False):
    # Names are constants, never supplied by a catalog.
    page = drive(q=f"'{checked(parent)}' in parents and name = '{name}' and trashed = false",
                 fields="nextPageToken,incompleteSearch,files(id)", pageSize=2)
    if page.get("nextPageToken") or page.get("incompleteSearch"):
        raise ValueError("Ambiguous result")
    item, = page["files"]
    info = metadata(item["id"])
    if (info["parents"] != [parent] or info["name"] != name or
            (info["mimeType"] == FOLDER) != folder):
        raise ValueError("Unexpected child")
    return item["id"]


def records(parent, name):
    raw = drive(child(parent, name), alt="media")
    return [json.loads(line) for line in raw.decode("utf-8-sig").splitlines() if line.strip()]


def catalog(channel):
    root = checked(os.environ["ROOT_ID"])
    folder, name, prefix = CATALOGS[channel]
    if metadata(root)["mimeType"] != FOLDER:
        raise ValueError("Missing root")
    parent = child(root, folder, True)
    if channel == "hard-math-decoded":
        parent = child(parent, "Independent Audit", True)
    rows = sorted(records(parent, name), key=lambda r: r["id"])
    if [r["id"] for r in rows] != [f"{prefix}2027-{i:03}" for i in range(1, 366)]:
        raise ValueError("Invalid annual series")
    return parent, rows


def asset(parent, key, digest):
    info = metadata(key)
    if info["mimeType"] == FOLDER:
        raise ValueError("Expected file")
    for _ in range(12):
        ancestor, = info["parents"]
        if ancestor == parent:
            raw = drive(key, alt="media")
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError("Asset mismatch")
            return raw
        info = metadata(ancestor)
        if info["mimeType"] != FOLDER:
            break
    raise ValueError("Outside channel folder")


def prepare(channel, parent, row, tmp):
    if channel not in INDEX:
        return ""
    if channel == "civilization-history" and not row["visual"]["asset_files"]:
        return ""
    entries = records(parent, INDEX[channel])
    if channel == "human-stars":
        entry, = [e for e in entries if e["id"] == row["id"]]
        portrait = row["portrait"]
        file = portrait["file"]
        if entry["person_id"] != row["person_id"] or entry["portrait"]["file"] != file:
            raise ValueError("Portrait mismatch")
        key, digest = file["id"], file["sha256"]
        credit = "\n".join([portrait["attribution_description"], portrait["modifications"],
                            portrait["license"], portrait["page_url"]])
    else:
        name, = row["visual"]["asset_files"]
        entry, = [e for e in entries if e["name"] == name and row["id"] in e["episode_ids"]]
        key, digest = entry["drive_file_id"], entry["sha256"]
        credit = "\n".join(entry[k] for k in
                           ("title", "creator", "credit", "license", "source_url", "rights_url"))
        (tmp / "index").write_text(json.dumps(entry))
    (tmp / checked(key)).write_bytes(asset(parent, key, digest))
    return credit
