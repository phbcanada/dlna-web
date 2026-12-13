# Copyright (c) 2026 Paul H. Breslin
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Lesser General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
"""Repairs saved playlists whose track addresses have gone stale.

Saved playlists (~/.playlists/*.m3u) record each track's MiniDLNA address,
http://<server>/MediaItems/<n>.<ext>, and <n> is just the item's row in
MiniDLNA's database. When a file is replaced, moved or re-added, it gets a
new number and the old address returns 404 -- or, after a full database
rebuild, possibly a different track.

Each entry also records the track's title, length (#EXTINF) and the
folder it was queued from (the path line, built from MiniDLNA's folder
view breadcrumbs). This script browses to that folder, finds the item
with the same title (closest length if several), and rewrites the
address and the path line's file name when they differ. Entries it
can't match confidently are left alone and listed for fixing by hand.

Only reports by default. --write rewrites the files, after copying each
changed one to <name>.m3u.bak. Stop dlna-web (or at least don't save
playlists from it) while writing, so it can't overwrite a file at the
same time.

    python repair_playlists.py                  # report on every playlist
    python repair_playlists.py Short-mix        # just one
    python repair_playlists.py --write          # fix them
"""
import argparse
import glob
import html
import logging
import os
import re
import shutil
import sys
from urllib.parse import urlparse
from xml.sax.saxutils import escape

import requests

from dlnabrowser import DLNABrowser

# Breadcrumb names the app leaves out of saved paths (see
# DLNABrowser._get_relative_path()), so a saved "Browse Folders/SoundCloud"
# really lives at Browse Folders/music/SoundCloud.
SKIPPED_FOLDERS = ("root", "music", "folders", "audio")

# Lengths within this many seconds count as the same track. MiniDLNA
# reports milliseconds and #EXTINF rounds to whole seconds.
LENGTH_TOLERANCE = 3


def norm(s):
    return (s or "").strip().casefold()


def find_folder(browser, container_id, name):
    """Child folder of container_id called `name`, also looking through
    any skipped-name folders in between (up to two levels, e.g. Music/
    Folders). Returns its id or None."""
    frontier = [container_id]
    for _ in range(3):
        next_frontier = []
        for cid in frontier:
            for kind, item in browser.browse_container(cid):
                if kind != "folder":
                    continue
                if norm(item["title"]) == norm(name):
                    return item["id"]
                if norm(item["title"]) in SKIPPED_FOLDERS:
                    next_frontier.append(item["id"])
        frontier = next_frontier
    return None


def title_search(browser, title):
    """URIs of items MiniDLNA's own Search finds with exactly this title,
    anywhere in the library. Used only to confirm a saved address: a
    miss just means "can't confirm", never "wrong"."""
    # MiniDLNA's exact match (dc:title = "...") misses titles containing
    # "&" however it's escaped, but "contains" works. So search for the
    # longest stretch of the title free of characters needing escaping,
    # then keep only exact title matches below.
    fragment = max(re.split(r'[&<>"\\]', title), key=len).strip()
    if not fragment:
        return set()
    criteria = escape(f'dc:title contains "{fragment}"')
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<s:Envelope xmlns:s="{browser.NS_SOAP}" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:Search xmlns:u="{browser.NS_CD}"><ContainerID>0</ContainerID>'
        f'<SearchCriteria>{criteria}</SearchCriteria><Filter>*</Filter>'
        '<StartingIndex>0</StartingIndex><RequestedCount>200</RequestedCount>'
        '<SortCriteria></SortCriteria></u:Search></s:Body></s:Envelope>'
    )
    headers = {
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPACTION": f'"{browser.NS_CD}#Search"',
    }
    try:
        r = requests.post(browser.control_url, data=body.encode("utf-8"), headers=headers, timeout=10)
        r.raise_for_status()
    except requests.RequestException:
        return set()
    didl = html.unescape(r.text)
    uris = set()
    for block in re.findall(r"<item\b.*?</item>", didl, re.DOTALL):
        t = re.search(r"<dc:title>(.*?)</dc:title>", block, re.DOTALL)
        u = re.search(r"<res[^>]*>([^<]+)</res>", block)
        if t and u and norm(html.unescape(t.group(1))) == norm(title):
            uris.add(u.group(1).strip())
    return uris


def check_entry(browser, folder_segments, title, length, old_uri):
    """Returns ("ok", None), ("fix", file_item) or ("problem", reason)."""
    cid = "0"
    for seg in folder_segments:
        cid = find_folder(browser, cid, seg)
        if cid is None:
            reason = f"folder '{seg}' not found"
            break
    else:
        candidates = [
            item for kind, item in browser.browse_container(cid)
            if kind == "file" and norm(item["title"]) == norm(title)
        ]
        # The saved address is one of the same-title tracks in this
        # folder: nothing to fix, even if the length can't tell several
        # apart (playlists saved before lengths were recorded).
        if any(item["uri"] == old_uri for item in candidates):
            return "ok", None
        if candidates:
            item, reason = pick_by_length(candidates, length)
            return ("fix", item) if item else ("problem", reason)
        reason = "no track with that title in the folder"

    # The saved path doesn't lead to the track (e.g. queued from a view
    # other than the folder tree). If the saved address still belongs to
    # a track with this exact title, the entry works as it is.
    if old_uri in title_search(browser, title):
        return "ok", None
    return "problem", reason


def pick_by_length(candidates, length):
    """Returns (file_item, None) for a confident match, or (None, reason)."""
    if length is None or length < 0:
        if len(candidates) == 1:
            return candidates[0], None
        return None, f"{len(candidates)} tracks with that title and no saved length to choose by"

    def diff(item):
        d = item.get("duration_seconds")
        return abs(d - length) if d is not None else float("inf")

    best = min(candidates, key=diff)
    if diff(best) > LENGTH_TOLERANCE:
        got = best.get("duration_seconds")
        return None, f"title matches but length differs (saved {length}s, found {got}s)"
    return best, None


def address_status(uri):
    try:
        return requests.head(uri, timeout=5).status_code
    except requests.RequestException as e:
        return type(e).__name__


def repair_file(browser, path, write):
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()

    name = os.path.basename(path)
    changed = fixed = ok = 0
    problems = []
    title, length, uri_idx = None, None, None

    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("#EXTINF:"):
            head, _, title = s.partition(",")
            try:
                length = int(head[len("#EXTINF:"):].strip())
            except ValueError:
                length = None
            uri_idx = None
        elif s.startswith("#URI:"):
            uri_idx = i
        elif s and not s.startswith("#"):
            # The path line ends an entry (same as Queue.load_playlist()).
            if uri_idx is None:
                problems.append((title or s, "no #URI line -- left as is"))
            else:
                old_uri = lines[uri_idx].strip()[len("#URI:"):].strip()
                segments = s.split("/")[:-1]
                status, detail = check_entry(browser, segments, title or "", length, old_uri)
                if status == "problem":
                    problems.append((title or s, f"{detail}; address {old_uri} answers {address_status(old_uri)}"))
                elif status == "ok":
                    ok += 1
                else:
                    item = detail
                    new_file = os.path.basename(urlparse(item["uri"]).path)
                    print(f"  {title}\n      {old_uri}\n   -> {item['uri']}")
                    lines[uri_idx] = f"#URI:{item['uri']}"
                    lines[i] = "/".join(segments + [new_file])
                    fixed += 1
                    changed = True
            title, length, uri_idx = None, None, None

    print(f"{name}: {ok} ok, {fixed} to fix, {len(problems)} need a look")
    for t, why in problems:
        print(f"  ?? {t}: {why}")

    if changed and write:
        shutil.copy2(path, path + ".bak")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        print(f"  written (original kept as {os.path.basename(path)}.bak)")
    return fixed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("playlists", nargs="*", help="playlist names (default: all in --dir)")
    ap.add_argument("--write", action="store_true", help="rewrite the files (default: report only)")
    ap.add_argument("--dir", default=os.path.expanduser("~/.playlists"))
    ap.add_argument("--server", default=os.environ.get("MEDIA_SERVER_DESC_URL"),
                    help="MiniDLNA description URL (default: $MEDIA_SERVER_DESC_URL)")
    args = ap.parse_args()

    if not args.server:
        sys.exit("Set MEDIA_SERVER_DESC_URL or pass --server, e.g. http://127.0.0.1:8200/rootDesc.xml")
    logging.basicConfig(level=logging.WARNING)

    browser = DLNABrowser()
    if not browser.connect(args.server):
        sys.exit(f"Could not reach the media server at {args.server}")

    if args.playlists:
        paths = [os.path.join(args.dir, p if p.endswith(".m3u") else p + ".m3u") for p in args.playlists]
    else:
        paths = sorted(glob.glob(os.path.join(args.dir, "*.m3u")))
    if not paths:
        sys.exit(f"No playlists found in {args.dir}")

    total = 0
    for path in paths:
        if not os.path.exists(path):
            print(f"{path}: not found")
            continue
        total += repair_file(browser, path, args.write)
    if total and not args.write:
        print("\nNothing written. Run again with --write to apply these fixes.")


if __name__ == "__main__":
    main()
