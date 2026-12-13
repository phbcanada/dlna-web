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
#
# --------------------------------------------------------------------------
# Web-service refactor notes:
#   * Added connect(desc_url): a non-interactive equivalent of the old
#     select_server()'s "I already know the URL" path. select_server()
#     (still used by the CLI) now delegates to it so there's one code
#     path for "point the browser at this server description URL".
#   * Diagnostic print()s now go through `logging`. The interactive menu
#     text in select_server()/start_ui() (actual CLI UI, not diagnostics)
#     stays as print()/input() since that's presentation, not logging.
# --------------------------------------------------------------------------
import socket
import requests
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlparse
import re
import os
import html
import logging

logger = logging.getLogger("dlnabrowser")


def classify_media_type(upnp_class, protocol_info):
    """Broad category for a file item -- 'audio', 'video', 'image', or
    'other' -- used only to pick a display icon in the browse list, never
    for compatibility/filtering decisions (real-world renderers are
    notoriously inconsistent about accurately reporting what they
    actually support, so nothing here gates what can be queued).

    Prefers upnp:class: a required, reliably-populated DIDL-Lite field,
    unlike the res element's protocolInfo/DLNA profile reporting which
    varies a lot between server and renderer implementations. Falls back
    to the MIME type parsed out of protocolInfo (protocol:network:
    contentFormat:additionalInfo) if upnp:class is missing or an
    unrecognized value."""
    if upnp_class:
        if "audioItem" in upnp_class:
            return "audio"
        if "videoItem" in upnp_class:
            return "video"
        if "imageItem" in upnp_class:
            return "image"

    if protocol_info:
        parts = protocol_info.split(":")
        if len(parts) >= 3:
            mime = parts[2]
            if mime.startswith("audio/"):
                return "audio"
            if mime.startswith("video/"):
                return "video"
            if mime.startswith("image/"):
                return "image"

    return "other"


_DIDL_DURATION_RE = re.compile(r'^\s*(\d+):(\d{1,2}):(\d{1,2})(?:\.\d+(?:/\d+)?)?\s*$')


def parse_didl_duration(value):
    """Whole seconds from a DIDL-Lite res@duration value, or None if it's
    missing or unparseable. The spec format is H+:MM:SS[.F+ or .F0/F1]
    (MiniDLNA sends e.g. "0:05:55.123"); the fraction is dropped since
    it's only ever displayed. This is the media server's own value from
    its scan of the file -- independent of whatever TrackDuration a
    renderer chooses to report during playback."""
    if not value:
        return None
    m = _DIDL_DURATION_RE.match(value)
    if not m:
        return None
    h, mins, secs = (int(g) for g in m.groups())
    return h * 3600 + mins * 60 + secs


# MIME type (from protocolInfo) -> short format label for the now-playing
# readout. Anything unlisted falls back to its subtype, uppercased.
# An "&" that doesn't start one of XML's five named entities or a
# numeric character reference.
_BARE_AMP = re.compile(r'&(?!(?:amp|lt|gt|quot|apos|#[0-9]+|#x[0-9A-Fa-f]+);)')


def parse_didl(result_xml, container_id=None):
    """Parses a Browse result's DIDL-Lite, repairing one known MiniDLNA
    defect if the first attempt fails.

    MiniDLNA cuts long comments (dc:description) at about 384 bytes, and
    it cuts the already-escaped text, so a comment can end in a partial
    entity such as "&q" (from "&quot;"). One such cut makes the whole
    listing invalid XML, and the regex fallback in browse_container()
    then paired titles with the wrong files (7 of 21 tracks, seen in a
    SoundCloud folder). Escaping any "&" that doesn't start a valid
    entity turns "&q" into literal text and changes nothing in a valid
    listing. Raises if the repair doesn't help, so the fallback still
    runs for other problems."""
    try:
        return ET.fromstring(result_xml)
    except ET.ParseError as first_error:
        repaired = _BARE_AMP.sub('&amp;', result_xml)
        if repaired == result_xml:
            raise
        root = ET.fromstring(repaired)
        # INFO, not WARNING: each one is a known, repaired case, and one
        # cut comment shows up in every view that lists the track (folder,
        # artist, album, genre...), about 20 lines per boot.
        logger.info(f"Repaired invalid DIDL from the media server in container "
                       f"'{container_id}' ({first_error}): escaped a stray '&', "
                       f"probably a comment the server cut off mid-entity.")
        return root


_FORMAT_LABELS = {
    "audio/mpeg": "MP3",
    "audio/flac": "FLAC", "audio/x-flac": "FLAC",
    "audio/mp4": "AAC", "audio/x-m4a": "AAC", "audio/aac": "AAC",
    "audio/x-ms-wma": "WMA",
    "audio/ogg": "OGG", "audio/x-ogg": "OGG", "application/ogg": "OGG",
    "audio/wav": "WAV", "audio/x-wav": "WAV", "audio/wave": "WAV",
    "audio/L16": "PCM",
    "audio/aiff": "AIFF", "audio/x-aiff": "AIFF",
}


def tech_summary(res_attrs):
    """One-line technical readout ("MP3 · 320 kbps · 44.1 kHz · Stereo")
    built from the media server's own <res> attributes, or None if none
    of them are present. Each part is dropped individually when its
    attribute is missing -- MiniDLNA leaves bitsPerSample off most lossy
    files, for example.

    res@bitrate is bytes/second per the UPnP AV spec, but MiniDLNA sends
    bits/second: a 128 kb/s MP3 (per ffprobe) came through as 1024 kbps
    when this multiplied by 8. So it's used as-is.

    Known limitation: for VBR MP3s MiniDLNA's figure can be far off (64
    kbps for a 187 kb/s VBR file, apparently one frame's rate). Deriving
    an average from size * 8 / duration was tried and dropped -- it
    reported wrong figures for CBR files -- so this shows what MiniDLNA
    reports."""
    if not res_attrs:
        return None

    def as_int(key):
        try:
            v = int(res_attrs.get(key, ""))
        except ValueError:
            return None
        return v if v > 0 else None

    parts = []
    pi = (res_attrs.get("protocolInfo") or "").split(":")
    if len(pi) >= 3 and pi[2]:
        mime = pi[2].split(";")[0]
        parts.append(_FORMAT_LABELS.get(mime) or re.sub(r'^x-', '', mime.split("/")[-1]).upper())
    bitrate = as_int("bitrate")
    if bitrate:
        parts.append(f"{round(bitrate / 1000)} kbps")
    rate = as_int("sampleFrequency")
    if rate:
        parts.append(f"{rate / 1000:g} kHz")
    bits = as_int("bitsPerSample")
    if bits:
        parts.append(f"{bits}-bit")
    channels = as_int("nrAudioChannels")
    if channels:
        parts.append({1: "Mono", 2: "Stereo"}.get(channels, f"{channels} ch"))
    return " · ".join(parts) or None


# Breadcrumb names left out of saved playlist paths (see
# DLNABrowser._get_relative_path()), so a saved "Browse Folders/SoundCloud"
# really lives at Browse Folders/music/SoundCloud.
PLAYLIST_SKIPPED_FOLDERS = ("root", "music", "folders", "audio")

# Lengths within this many seconds count as the same track when matching a
# playlist entry. MiniDLNA reports milliseconds; #EXTINF rounds to seconds.
PLAYLIST_LENGTH_TOLERANCE = 3


def _norm_title(s):
    return (s or "").strip().casefold()


def _pick_by_length(candidates, length):
    """Among same-title file items, the one whose length is closest to
    `length`. Returns (item, None), or (None, reason) when it can't
    choose confidently."""
    if length is None or length < 0:
        if len(candidates) == 1:
            return candidates[0], None
        return None, f"{len(candidates)} tracks with that title and no saved length to choose by"

    def diff(item):
        d = item.get("duration_seconds")
        return abs(d - length) if d is not None else float("inf")

    best = min(candidates, key=diff)
    if diff(best) > PLAYLIST_LENGTH_TOLERANCE:
        return None, (f"title matches but length differs "
                      f"(saved {length}s, found {best.get('duration_seconds')}s)")
    return best, None


class DLNABrowser:
    """Handles parsing the media tree from UPnP/DLNA media servers."""
    DEFAULT_DESC_URL = "http://192.168.132.5:8200/rootDesc.xml"
    NS_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
    NS_CD = "urn:schemas-upnp-org:service:ContentDirectory:1"
    NS_DIDL_UPNP = "urn:schemas-upnp-org:metadata-1-0/upnp/"

    def __init__(self):
        self.desc_url = None
        self.control_url = None
        self.friendly_name = "None"
        self.history = []
        self.current_id = "0"
        self.current_title = "Root"
        self.cache = {}
        # uri -> the media server's own <res> attributes for that file
        # (protocolInfo, duration, size, bitrate, ...), forwarded to the
        # renderer at play time -- see res_attrs_for_uri().
        self.res_attrs_by_uri = {}
        # uri -> display-only tag metadata (album, album art URL) for the
        # now-playing readout -- see track_meta_for_uri().
        self.track_meta_by_uri = {}
        self._titles_by_uri = None

    @staticmethod
    def get_friendly_name(desc_url):
        """Fetches the device's UPnP description XML to retrieve its friendly
        name (e.g. "MiniDLNA on nas", "Jellyfin Server") -- same standard
        <friendlyName> element DLNARenderer reads, just for a media server's
        own description document rather than a renderer's."""
        try:
            r = requests.get(desc_url, timeout=2)
            r.raise_for_status()
            ns = {'upnp': 'urn:schemas-upnp-org:device-1-0'}
            root = ET.fromstring(r.content)

            friendly_name_node = root.find('.//upnp:friendlyName', ns)
            if friendly_name_node is not None:
                name = friendly_name_node.text
                if name and "$(hostname)" in name:
                    actual_host = urlparse(desc_url).hostname or "Unknown"
                    name = name.replace("$(hostname)", actual_host)
                return name
        except Exception as e:
            logger.debug(f"Could not fetch friendly name from {desc_url}: {e}")
        return "Unknown Media Server"

    @staticmethod
    def discover_servers(timeout=3):
        """SSDP scan targeting ContentDirectory services."""
        logger.info("Broadcasting SSDP M-SEARCH for Content Directory services...")
        search_target = DLNABrowser.NS_CD

        ssdp_request = (
            "M-SEARCH * HTTP/1.1\r\n"
            "HOST: 239.255.255.250:1900\r\n"
            "MAN: \"ssdp:discover\"\r\n"
            f"ST: {search_target}\r\n"
            f"MX: {timeout}\r\n"
            "\r\n"
        )

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.settimeout(timeout)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        try:
            sock.sendto(ssdp_request.encode('utf-8'), ("239.255.255.250", 1900))
        except Exception as e:
            logger.warning(f"Failed to send SSDP request: {e}")
            return []

        discovered = {}
        try:
            while True:
                data, addr = sock.recvfrom(2048)
                response = data.decode('utf-8', errors='ignore')

                location_match = re.search(r'(?i)LOCATION:\s*(http://\S+)', response)
                st_match = re.search(r'(?i)ST:\s*(\S+)', response)
                usn_match = re.search(r'(?i)USN:\s*(\S+)', response)

                if location_match and st_match and st_match.group(1) == search_target:
                    loc_url = location_match.group(1)
                    usn = usn_match.group(1) if usn_match else loc_url
                    discovered[usn] = loc_url
        except socket.timeout:
            pass
        except Exception as e:
            logger.warning(f"Error during discovery capture: {e}")
        finally:
            sock.close()

        logger.info(f"Media server discovery found {len(discovered)} device(s).")
        return list(discovered.values())

    def connect(self, desc_url):
        """Non-interactive connection to a media server, given its description
        XML URL. Resets browse state (history/cache/position) since we may be
        pointing at a different server than before. Returns True/False and
        never raises -- an unreachable media server is an expected condition
        (server not running, wrong URL), not a fatal one."""
        self.desc_url = desc_url
        self.friendly_name = self.get_friendly_name(desc_url)
        self.history = []
        self.current_id = "0"
        self.current_title = "Root"
        self.cache = {}
        self.res_attrs_by_uri = {}
        self.track_meta_by_uri = {}
        self._titles_by_uri = None
        return self._fetch_control_url()

    def select_server(self):
        """Discovers servers and lets user pick an active ContentDirectory server. (CLI only.)"""
        urls = self.discover_servers()
        if not urls:
            print("[-] No UPnP Media Servers discovered via SSDP.")
            fallback = input(f"Enter server XML description URL [{self.DEFAULT_DESC_URL}]: ").strip()
            chosen = fallback if fallback else self.DEFAULT_DESC_URL
        elif len(urls) == 1:
            chosen = urls[0]
            print(f"[+] Automatically selected only available server: {chosen}")
        else:
            print("\n Discovered Media Servers:")
            for idx, url in enumerate(urls, 1):
                print(f"   {idx}. {url}")
            try:
                choice = int(input(f"Select a server (1-{len(urls)}): "))
                chosen = urls[choice - 1]
            except (ValueError, IndexError):
                chosen = urls[0]
                print(f"[!] Invalid selection. Defaulting to first server: {chosen}")

        return self.connect(chosen)

    def _fetch_control_url(self):
        """Queries description XML to grab the matching ContentDirectory controlURL."""
        try:
            r = requests.get(self.desc_url, timeout=3)
            r.raise_for_status()

            control_path = None
            try:
                root = ET.fromstring(r.content)
                for service in root.findall(".//service"):
                    st = service.find("serviceType")
                    if st is not None and self.NS_CD in st.text:
                        cu = service.find("controlURL")
                        if cu is not None:
                            control_path = cu.text
                            break
            except Exception:
                pass

            if not control_path:
                match = re.search(r'<serviceType>' + re.escape(self.NS_CD) + r'.*?<controlURL>(.*?)</controlURL>',
                                  r.text, re.DOTALL)
                if match:
                    control_path = match.group(1).strip()

            if control_path:
                self.control_url = urljoin(self.desc_url, control_path)
                return True

            logger.warning("Found server, but it doesn't expose a ContentDirectory control interface.")
            return False
        except Exception as e:
            logger.warning(f"Failed parsing server description ({self.desc_url}): {e}")
            return False

    def browse_container(self, container_id):
        """Sends a SOAP Browse action request to the Media Server container."""
        if container_id in self.cache:
            return self.cache[container_id]

        soap_payload = (
            f'<?xml version="1.0" encoding="utf-8"?>\n'
            f'<s:Envelope xmlns:s="{self.NS_SOAP}" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">\n'
            f'  <s:Body>\n'
            f'    <u:Browse xmlns:u="{self.NS_CD}">\n'
            f'      <ObjectID>{container_id}</ObjectID>\n'
            f'      <BrowseFlag>BrowseDirectChildren</BrowseFlag>\n'
            f'      <Filter>*</Filter>\n'
            f'      <StartingIndex>0</StartingIndex>\n'
            f'      <RequestedCount>0</RequestedCount>\n'
            f'      <SortCriteria></SortCriteria>\n'
            f'    </u:Browse>\n'
            f'  </s:Body>\n'
            f'</s:Envelope>'
        )

        headers = {
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"{self.NS_CD}#Browse"',
            "Connection": "close"
        }

        try:
            r = requests.post(self.control_url, data=soap_payload, headers=headers, timeout=4)
            r.raise_for_status()

            result_xml = None
            try:
                root = ET.fromstring(r.content)
                result_node = root.find(".//Result")
                if result_node is not None:
                    result_xml = result_node.text
            except Exception:
                pass

            if not result_xml:
                match = re.search(r'<Result>(.*?)</Result>', r.text, re.DOTALL)
                if match:
                    result_xml = html.unescape(match.group(1))

            if not result_xml:
                return []

            items = []
            try:
                didl_root = parse_didl(result_xml, container_id)
                for el in didl_root:
                    tag = el.tag.split('}')[-1]
                    if tag == 'container':
                        items.append(('folder', {
                            'id': el.attrib.get('id'),
                            'title': el.find('{http://purl.org/dc/elements/1.1/}title').text
                        }))
                    elif tag == 'item':
                        res_node = el.find('{urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/}res')
                        uri = res_node.text if res_node is not None else ""
                        protocol_info = res_node.attrib.get('protocolInfo') if res_node is not None else None
                        duration_seconds = parse_didl_duration(res_node.attrib.get('duration')) if res_node is not None else None
                        if res_node is not None and uri:
                            # Plain attributes only -- a namespaced one
                            # (e.g. dlna:profileID) would come back as
                            # "{ns}name" and can't be re-emitted as-is.
                            self.res_attrs_by_uri[uri] = {
                                k: v for k, v in res_node.attrib.items() if not k.startswith('{')
                            }
                        class_node = el.find(f'{{{self.NS_DIDL_UPNP}}}class')
                        upnp_class = class_node.text if class_node is not None else None
                        # Track artist first. MiniDLNA puts the file's
                        # ALBUM artist in upnp:artist when it has one
                        # ("VA" on compilations) and the track artist in
                        # dc:creator -- confirmed against the files' own
                        # tags. Without an album artist both hold the
                        # track artist. Other servers may send only
                        # upnp:artist, so that's the fallback.
                        artist_node = el.find('{http://purl.org/dc/elements/1.1/}creator')
                        if artist_node is None or not (artist_node.text or '').strip():
                            artist_node = el.find(f'{{{self.NS_DIDL_UPNP}}}artist')
                        artist = artist_node.text if artist_node is not None else None
                        if uri:
                            # A server may list several albumArtURI
                            # (different sizes/profiles); the first will do.
                            album_node = el.find(f'{{{self.NS_DIDL_UPNP}}}album')
                            art_node = el.find(f'{{{self.NS_DIDL_UPNP}}}albumArtURI')

                            def text_of(node_tag):
                                node = el.find(node_tag)
                                return ((node.text or '').strip() or None) if node is not None else None

                            self.track_meta_by_uri[uri] = {
                                'album': album_node.text if album_node is not None else None,
                                'album_art_uri': ((art_node.text or '').strip() or None) if art_node is not None else None,
                                # Info-popup only. These are all MiniDLNA
                                # sends beyond the above (checked across the
                                # whole library): no album artist, composer
                                # or disc number.
                                'track_number': text_of(f'{{{self.NS_DIDL_UPNP}}}originalTrackNumber'),
                                'genre': text_of(f'{{{self.NS_DIDL_UPNP}}}genre'),
                                'date': text_of('{http://purl.org/dc/elements/1.1/}date'),
                                'description': text_of('{http://purl.org/dc/elements/1.1/}description'),
                            }
                        items.append(('file', {
                            'id': el.attrib.get('id'),
                            'title': el.find('{http://purl.org/dc/elements/1.1/}title').text,
                            'artist': artist,
                            'uri': uri,
                            'media_type': classify_media_type(upnp_class, protocol_info),
                            'duration_seconds': duration_seconds,
                        }))
            except Exception:
                folders = re.findall(r'<container\s+id="([^"]+)"[^>]*>.*?<dc:title>([^<]+)</dc:title>', result_xml, re.DOTALL)
                for fid, ftitle in folders:
                    items.append(('folder', {'id': fid, 'title': ftitle}))

                files = re.findall(
                    r'<item\s+id="([^"]+)"[^>]*>.*?<dc:title>([^<]+)</dc:title>'
                    r'(?:.*?<upnp:artist[^>]*>([^<]*)</upnp:artist>)?'
                    r'(?:.*?<dc:creator>([^<]*)</dc:creator>)?'
                    r'(?:.*?<upnp:class>([^<]*)</upnp:class>)?'
                    r'.*?<res([^>]*)>([^<]+)</res>',
                    result_xml, re.DOTALL
                )
                for fid, ftitle, uartist, dcreator, uclass, res_attrs, furi in files:
                    pi_match = re.search(r'protocolInfo="([^"]*)"', res_attrs)
                    protocol_info = pi_match.group(1) if pi_match else None
                    dur_match = re.search(r'duration="([^"]*)"', res_attrs)
                    self.res_attrs_by_uri[furi] = {
                        k: html.unescape(v) for k, v in re.findall(r'([A-Za-z][\w.-]*)="([^"]*)"', res_attrs)
                    }
                    items.append(('file', {
                        # Track artist first; see the ElementTree path above.
                        'id': fid, 'title': ftitle, 'artist': dcreator or uartist or None, 'uri': furi,
                        'media_type': classify_media_type(uclass or None, protocol_info),
                        'duration_seconds': parse_didl_duration(dur_match.group(1) if dur_match else None),
                    }))
                # Display-only album/art, scanned per item block rather
                # than added to the ordered regex above, where one more
                # optional group in the wrong order would silently
                # swallow fields that match today.
                for block in re.findall(r'<item\s.*?</item>', result_xml, re.DOTALL):
                    res_m = re.search(r'<res[^>]*>([^<]+)</res>', block)
                    if not res_m:
                        continue
                    album_m = re.search(r'<upnp:album>([^<]*)</upnp:album>', block)
                    art_m = re.search(r'<upnp:albumArtURI[^>]*>([^<]*)</upnp:albumArtURI>', block)

                    def tag_text(tag):
                        m = re.search(rf'<{tag}>([^<]*)</{tag}>', block)
                        return (html.unescape(m.group(1)).strip() or None) if m else None

                    self.track_meta_by_uri[res_m.group(1)] = {
                        'album': html.unescape(album_m.group(1)) if album_m else None,
                        'album_art_uri': (html.unescape(art_m.group(1)).strip() or None) if art_m else None,
                        'track_number': tag_text('upnp:originalTrackNumber'),
                        'genre': tag_text('upnp:genre'),
                        'date': tag_text('dc:date'),
                        'description': tag_text('dc:description'),
                    }

            self.cache[container_id] = items
            return items

        except Exception as e:
            logger.warning(f"Browse error on container '{container_id}' (media server may be offline): {e}")
            return []

    def _uri_has_title(self, uri, title):
        """True if the crawled library has `uri` as a track titled
        `title`. Built from the browse cache on first use, so only
        meaningful after warm_cache() (the app only loads playlists once
        the crawl is done)."""
        if self._titles_by_uri is None:
            index = {}
            for items in self.cache.values():
                for kind, data in items:
                    if kind == "file" and data.get("uri"):
                        index.setdefault(data["uri"], set()).add(_norm_title(data.get("title")))
            self._titles_by_uri = index
        return _norm_title(title) in self._titles_by_uri.get(uri, ())

    def _find_folder(self, container_id, name):
        """Child folder of container_id called `name`, also looking
        through skipped-name folders in between (up to two levels, e.g.
        Music/Folders). Returns its id or None."""
        frontier = [container_id]
        for _ in range(3):
            next_frontier = []
            for cid in frontier:
                for kind, item in self.browse_container(cid):
                    if kind != "folder":
                        continue
                    if _norm_title(item["title"]) == _norm_title(name):
                        return item["id"]
                    if _norm_title(item["title"]) in PLAYLIST_SKIPPED_FOLDERS:
                        next_frontier.append(item["id"])
            frontier = next_frontier
        return None

    def resolve_playlist_entry(self, path_line, title, length, uri, confirm=None):
        """Finds the current address of a saved playlist entry. Saved
        addresses are MiniDLNA's MediaItems/<n>, and <n> is a database
        row that changes when a file is replaced, moved or re-added, so
        an old address can 404.

          1. If the saved address still belongs to a track with this
             title, keep it (`confirm(uri, title)`; defaults to the
             crawled library, no network).
          2. Otherwise browse the folder the entry was queued from (its
             path line) and take the track with the same title -- the
             closest length if there are several.

        Returns {"status": "ok"|"fixed"|"missing", "uri", "relative_path",
        "reason"}. "missing" keeps the saved uri/path, with the reason it
        couldn't be matched."""
        confirm = confirm or self._uri_has_title
        result = {"status": "ok", "uri": uri, "relative_path": path_line, "reason": None}
        if confirm(uri, title):
            return result

        segments = path_line.split("/")[:-1]
        cid = "0"
        for seg in segments:
            cid = self._find_folder(cid, seg)
            if cid is None:
                result.update(status="missing", reason=f"folder '{seg}' not found")
                return result

        candidates = [
            item for kind, item in self.browse_container(cid)
            if kind == "file" and _norm_title(item["title"]) == _norm_title(title)
        ]
        if not candidates:
            result.update(status="missing", reason="no track with that title in the folder")
            return result
        # The saved address is one of the same-title tracks here: keep
        # it, even if the length can't tell several apart (entries saved
        # before lengths were recorded have #EXTINF:-1).
        if any(item["uri"] == uri for item in candidates):
            return result
        item, reason = _pick_by_length(candidates, length)
        if item is None:
            result.update(status="missing", reason=reason)
            return result
        new_file = os.path.basename(urlparse(item["uri"]).path)
        result.update(status="fixed", uri=item["uri"],
                      relative_path="/".join(segments + [new_file]))
        return result

    def res_attrs_for_uri(self, uri):
        """The media server's <res> attributes for `uri`, or None if it
        isn't in the crawled library. Looked up by URI rather than
        carried on queue entries so tracks loaded from an M3U playlist
        (which only stores title/URI/path) get them too."""
        return self.res_attrs_by_uri.get(uri)

    def track_meta_for_uri(self, uri):
        """Display metadata for the now-playing readout: album, album art
        URL, and a technical summary built from the <res> attributes.
        Looked up by URI for the same reason as res_attrs_for_uri(). Any
        field may be None (untagged file, no art, not in the library)."""
        meta = self.track_meta_by_uri.get(uri) or {}
        return {
            'album': meta.get('album'),
            'album_art_uri': meta.get('album_art_uri'),
            'tech': tech_summary(self.res_attrs_by_uri.get(uri)),
        }

    def track_info_for_uri(self, uri):
        """Everything known about `uri` for the track info popup: the
        display metadata above plus genre, date, track number, comment,
        and the file details from <res>. Only fetched when the popup
        opens, so none of it rides on the 1-second playback tick. Any
        field may be None."""
        meta = self.track_meta_by_uri.get(uri) or {}
        res = self.res_attrs_by_uri.get(uri) or {}
        try:
            size = int(res.get('size', ''))
        except ValueError:
            size = None
        # MiniDLNA sends "0:03:22.004"; drop the milliseconds and a
        # leading "0:" hour for display.
        duration = re.sub(r'\.\d+$', '', res.get('duration') or '') or None
        if duration and duration.startswith('0:'):
            duration = duration[2:]
        return {
            'album': meta.get('album'),
            'album_art_uri': meta.get('album_art_uri'),
            'track_number': meta.get('track_number'),
            'genre': meta.get('genre'),
            'date': meta.get('date'),
            'description': meta.get('description'),
            'duration': duration,
            'size_bytes': size,
            'tech': tech_summary(res),
            'uri': uri,
        }

    def count_tracks(self, container_id):
        """Direct-child track count for a folder -- deliberately NOT
        recursive (queueing an entire subtree at once is explicitly out
        of scope, since it's how a single click could queue thousands of
        tracks). Backs both the "Queue All" cap and the per-folder
        "Queue N Tracks" buttons.

        Goes through browse_container(), so once warm_cache() has run at
        startup this is an in-memory count with no network round-trip --
        the whole point of pre-scanning the library."""
        items = self.browse_container(container_id)
        return sum(1 for item_type, _ in items if item_type == "file")

    def warm_cache(self, progress_callback=None, progress_every=10):
        """Recursively walks the entire folder tree from the root, browsing
        every container so its contents land in self.cache -- the exact
        same cache browse_container() already checks first, so this is
        purely "do the lazy-loading work upfront" rather than a separate
        cache mechanism. After this runs, browsing anywhere in the tree
        is instant (no SOAP round-trip) for the rest of the process's life.

        Deliberately sequential, not parallel: many DLNA servers (MiniDLNA
        especially) are a single modest daemon that doesn't handle
        concurrent Browse requests gracefully, so a firehose of parallel
        requests risks queuing delays or timeouts that would eat back any
        speed gained from parallelism -- one at a time is the safer default.

        progress_callback(folders_scanned, tracks_found), if given, is
        called periodically (every `progress_every` folders, plus always
        once at the end) so a caller can report live progress without
        it firing so often it floods whatever it's reporting to (e.g. an
        SSE stream).

        Returns (folders_scanned, tracks_found).
        """
        folders_scanned = 0
        tracks_found = 0
        to_visit = [self.current_id]
        visited = set()

        while to_visit:
            container_id = to_visit.pop(0)
            if container_id in visited:
                continue
            visited.add(container_id)

            items = self.browse_container(container_id)
            folders_scanned += 1

            for item_type, data in items:
                if item_type == "folder":
                    to_visit.append(data["id"])
                else:
                    tracks_found += 1

            if progress_callback and (folders_scanned % progress_every == 0):
                progress_callback(folders_scanned, tracks_found)

        if progress_callback:
            progress_callback(folders_scanned, tracks_found)

        logger.info(f"Library crawl complete: {folders_scanned} folders, {tracks_found} tracks cached.")
        return folders_scanned, tracks_found

    def _get_relative_path(self, item_title, item_uri):
        """Reconstructs the real relative file path from browser history breadcrumbs."""
        ignore_nodes = PLAYLIST_SKIPPED_FOLDERS
        path_segments = [title for (_, title) in self.history if title.lower() not in ignore_nodes]

        if self.current_title.lower() not in ignore_nodes:
            path_segments.append(self.current_title)

        parsed_url = urlparse(item_uri)
        filename = os.path.basename(parsed_url.path) if parsed_url.path else f"{item_title}.mp3"

        if filename.endswith(".mp3") or filename.endswith(".flac") or filename.endswith(".ogg") or filename.endswith(".m4a"):
            path_segments.append(filename)
        else:
            path_segments.append(f"{item_title}.mp3")

        return "/".join(path_segments)

    def display_folder(self, menu_items):
        """Prints directory/file menu items cleanly to the terminal screen. (CLI only.)"""
        print(f"\n📁 BROWSER: {self.current_title} (ID: {self.current_id})")
        print("─" * 60)

        if self.history:
            print("   0.  ⬅️  .. [Go Back]")

        for idx, (item_type, item_data) in enumerate(menu_items, 1):
            icon = "📁" if item_type == 'folder' else "🎵"
            print(f"  {idx:2d}. {icon} {item_data['title']}")
        print("─" * 60)

    def enqueue_item_by_index(self, menu_items, index, play_queue):
        """Validates index values and pushes targeted file nodes to the PlayQueue. (CLI only.)"""
        if index < 0 or index >= len(menu_items):
            print(f" [!] Selection {index + 1} is out of bounds.")
            return False

        item_type, item_data = menu_items[index]
        if item_type == 'file':
            item_data['relative_path'] = self._get_relative_path(item_data['title'], item_data['uri'])
            play_queue.add_to_queue(item_data)
            return True

        print(f" [!] Selection {index + 1} is a folder; skipped.")
        return False

    def handle_batch_enqueue(self, menu_items, raw_tokens, play_queue):
        """Parses batch multi-selections and range expressions. (CLI only.)"""
        target_indices = []

        if not raw_tokens:
            raw_tokens = [str(i) for i in range(1, len(menu_items) + 1)]

        for token in raw_tokens:
            if '-' in token:
                try:
                    start, end = map(int, token.split('-'))
                    target_indices.extend(range(start - 1, end))
                except ValueError:
                    pass
            elif token.isdigit():
                target_indices.append(int(token) - 1)

        queued_count = sum(1 for idx in target_indices if self.enqueue_item_by_index(menu_items, idx, play_queue))
        print(f"\n[+] Batch complete. Enqueued {queued_count} files.")

    def handle_navigation(self, menu_items, user_choice):
        """Evaluates folder selection or checks history back-tracking conditions. (CLI only.)"""
        try:
            idx = int(user_choice)
            if self.history and idx == 0:
                self.current_id, self.current_title = self.history.pop()
                return

            array_idx = idx - 1
            if array_idx < 0 or array_idx >= len(menu_items):
                print("\n[!] Invalid selection index range.")
                return

            item_type, item_data = menu_items[array_idx]
            if item_type == 'folder':
                self.history.append((self.current_id, self.current_title))
                self.current_id = item_data['id']
                self.current_title = item_data['title']
            elif item_type == 'file':
                print("\n[!] To queue single tracks, select them directly or use batch processing.")

        except ValueError:
            print("\n[!] Invalid entry format.")

    def start_ui(self, play_queue):
        """Active interactive browse selection interface. (CLI only.)"""
        while True:
            menu_items = self.browse_container(self.current_id)
            self.display_folder(menu_items)

            print(" Navigation Options:")
            print("   <num>    : Navigate into a folder")
            print("   q        : Queue ALL tracks found in the folder")
            print("   q <nums> : Queue tracks selectively (e.g., 'q 1', 'q 3 5 7-12')")
            print("   b        : Exit browser view back to playback controls")

            choice = input("\nChoose an option: ").strip()
            if not choice:
                continue
            if choice.lower() == 'b':
                break

            if choice.lower() == 'q' or choice.lower().startswith('q '):
                tokens = choice[2:].split() if choice.lower().startswith('q ') else []
                self.handle_batch_enqueue(menu_items, tokens, play_queue)
            else:
                self.handle_navigation(menu_items, choice)
