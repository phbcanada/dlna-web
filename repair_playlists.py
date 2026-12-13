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
view breadcrumbs). The app re-finds entries this way every time it
loads a playlist (DLNABrowser.resolve_playlist_entry()), but only in the
queue; this script applies the same matching to the files themselves.
An entry whose address still belongs to a track with its title is left
as is; otherwise the script browses to its folder, finds the track with
the same title (closest length if several), and rewrites the address
and the path line's file name. Entries it can't match confidently are
left alone and listed for fixing by hand.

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
from xml.sax.saxutils import escape

import requests

from dlnabrowser import DLNABrowser

def norm(s):
    return (s or "").strip().casefold()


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
                # Same matching as the app does on every playlist load,
                # except that "does the saved address still belong to a
                # track with this title" asks MiniDLNA's Search, since
                # this script doesn't crawl the whole library first.
                r = browser.resolve_playlist_entry(
                    s, title or "", length, old_uri,
                    confirm=lambda uri, t: uri in title_search(browser, t))
                if r["status"] == "missing":
                    problems.append((title or s, f"{r['reason']}; address {old_uri} answers {address_status(old_uri)}"))
                elif r["status"] == "ok":
                    ok += 1
                else:
                    print(f"  {title}\n      {old_uri}\n   -> {r['uri']}")
                    lines[uri_idx] = f"#URI:{r['uri']}"
                    lines[i] = r["relative_path"]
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
