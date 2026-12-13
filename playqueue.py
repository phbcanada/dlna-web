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
#   * print()s replaced with logging (this module was already headless,
#     so this is a mechanical change).
#   * Every mutation (add/next/prev/clear/play/stop) now publishes a
#     "queue_status" event, and playback attempts publish "now_playing",
#     so a browser tab's queue panel updates live without polling.
#   * Added snapshot() (JSON-safe queue dump) and play_at(index) for the
#     web API -- clicking a track in the queue panel jumps straight to it.
#   * Renderer commands already return True/False (see dlnarenderer.py);
#     this module now surfaces failures as warnings + events instead of
#     silently trusting they worked, since the renderer being off is an
#     expected state, not a bug.
#
# Architecture refactor (queue/session split):
#   Historically this module had a single PlayQueue class that conflated
#   two different lifetimes: the track list + position (which has no
#   reason to depend on a renderer being attached) and the renderer
#   session (GENA/polling, transport commands -- which by definition
#   needs a live renderer). That coupling meant the queue was destroyed
#   and recreated every time a renderer was selected or lost, even though
#   nothing about "what tracks are queued" actually changed.
#
#   This is now two classes:
#     - Queue: pure data. Track list, current_idx, shuffle bookkeeping,
#       playlist save/load. Never touches a renderer. Long-lived --
#       created once and survives renderer selection/loss.
#     - PlaybackSession: renderer-bound. Owns the GENA listener/polling
#       thread and every call that actually pushes a URI to a renderer.
#       Takes a Queue reference and asks it "what's the next/prev/current
#       track" via advance()/retreat()/jump_to()/prepare_for_play(),
#       which return data (or None) without side effects on the
#       renderer -- only PlaybackSession decides whether to act on what
#       comes back.
#
#   PlayQueue below is now a thin backward-compatible facade over both,
#   kept so the original CLI (controller.py/main.py/dlnabrowser.py)
#   doesn't need to change at all.
# --------------------------------------------------------------------------
import threading
import time
import os
import logging
import random

import requests
import socket
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, HTTPServer

from events import events

logger = logging.getLogger("playqueue")
gena_logger = logging.getLogger("playqueue.gena")


def _extinf_seconds(track):
    """The #EXTINF length field: whole seconds, or -1 (M3U's "unknown")
    when the media server didn't report a duration for this track."""
    secs = track.get("duration_seconds")
    return secs if isinstance(secs, int) and secs >= 0 else -1


# This handles the inbound network traffic from the device
class GENAEventHTTPHandler(BaseHTTPRequestHandler):
    def do_NOTIFY(self):
        content_length = int(self.headers.get('Content-Length', 0))
        if content_length > 0:
            payload = self.rfile.read(content_length).decode('utf-8')
            gena_logger.debug(f"NOTIFY SID={self.headers.get('SID')}: {payload}")
            if "LastChange" in payload:
                # The 200 below isn't sent until this returns, and handling
                # a STOPPED can run the probe and start the next track
                # (several SOAP round trips to the same renderer that's
                # waiting on this reply). Single-threaded server, so any
                # further NOTIFY queues behind it too. Logged when slow, to
                # decide whether to acknowledge first and process after.
                started = time.monotonic()
                self.process_transport_event(payload)
                elapsed = time.monotonic() - started
                if elapsed > 1.0:
                    gena_logger.warning(
                        f"NOTIFY handling took {elapsed:.1f}s before we acknowledged it "
                        f"(SID={self.headers.get('SID')})."
                    )

        # Always return HTTP 200 OK to acknowledge the event receipt
        self.send_response(200)
        self.end_headers()

    def process_transport_event(self, xml_payload):
        try:
            if isinstance(xml_payload, bytes):
                xml_payload = xml_payload.decode('utf-8', errors='ignore')

            sanitized_xml = xml_payload.replace("& ", "&amp; ")

            root = ET.fromstring(sanitized_xml)
            for item in root.iter():
                if 'LastChange' in item.tag:
                    inner_xml = item.text
                    if not inner_xml:
                        continue

                    sanitized_inner = inner_xml.replace("& ", "&amp; ")
                    try:
                        state_nodes = ET.fromstring(sanitized_inner).iter()
                    except ET.ParseError:
                        import re
                        state_match = re.search(r'TransportState\s+val="([^"]+)"', inner_xml)
                        if state_match:
                            class DummyNode:
                                tag = 'TransportState'
                                attrib = {'val': state_match.group(1)}
                            # A plain list, not an Element -- so the loop
                            # below iterates state_nodes directly rather
                            # than calling .iter() (which a list lacks,
                            # and which made this fallback always raise).
                            state_nodes = [DummyNode()]
                        else:
                            continue

                    for state_node in state_nodes:
                        # RenderingControl LastChange. Only the Master
                        # channel drives the UI slider (it's the only one
                        # we Get/SetVolume on); some renderers omit the
                        # channel attribute entirely, so treat that as
                        # Master too.
                        if state_node.tag.endswith('Volume') and \
                                state_node.attrib.get('channel', 'Master') == 'Master':
                            session = self.server.play_queue
                            try:
                                vol = int(state_node.attrib.get('val', ''))
                            except ValueError:
                                continue
                            gena_logger.debug(f"Device broadcast: Volume {vol}")
                            if session.on_volume_change:
                                session.on_volume_change(session, vol)
                            continue

                        if 'TransportState' in state_node.tag:
                            state = state_node.attrib.get('val', '')
                            # NOTE: attribute name kept as "play_queue" for
                            # minimal diff, but this is now a PlaybackSession
                            # instance (see _start_gena_listener below).
                            session = self.server.play_queue

                            with session.state_lock:
                                current_was_playing = session.was_playing

                                gena_logger.debug(
                                    f"Device broadcast: {state} (was_playing={current_was_playing})"
                                )

                                if state in ("PLAYING", "TRANSITIONING"):
                                    session.was_playing = True

                                elif state in ("STOPPED", "NO_MEDIA_PRESENT", "PAUSED_PLAYBACK"):
                                    if current_was_playing and state != "PAUSED_PLAYBACK":
                                        gena_logger.info(
                                            "Playing -> stopped notification received -- "
                                            "confirming with the renderer before advancing queue."
                                        )
                                        session.handle_stopped_notification()

        except Exception as e:
            gena_logger.warning(f"GENA event parsing error: {e}")

    def log_message(self, format, *args):
        # Silence BaseHTTPRequestHandler's default access-log-to-stderr; we
        # log meaningfully above instead.
        pass


class Queue:
    """Renderer-independent play queue: track list, position, shuffle
    bookkeeping, and playlist file I/O. Nothing in this class calls a
    renderer or assumes one exists -- it's safe to build up, browse, and
    reorder a queue with no renderer selected at all.

    Mutation methods that affect *what track is current* (advance,
    retreat, jump_to, prepare_for_play) return the resulting track dict
    (or None) rather than playing it -- it's up to the caller (normally
    a PlaybackSession) to decide whether/how to push that to a renderer.
    This keeps "what's next" (a queue question) separate from "tell the
    device to play it" (a session question).
    """

    def __init__(self):
        self.queue = []            # List of dicts: [{'title': x, 'uri': y, 'mime': z}]
        self.current_idx = -1

        # RLock, not Lock: clear() calls stop-adjacent bookkeeping while
        # already holding the lock in some call paths below.
        self.lock = threading.RLock()

        # Playback runs in cycles: one cycle plays every track in the
        # queue once, then stops. `played` lists the indices played this
        # cycle, in the order they played (shuffle's skip-back walks it
        # backwards). It is shared by both modes; shuffle never reorders
        # self.queue itself, because the displayed queue, playlist saves
        # and remove_at()'s index bookkeeping all assume a stable list.
        #   * Next / end of track: mark the current track played and move
        #     on -- linear to the following index (wrapping to 0), shuffle
        #     to a random unplayed track. If the linear next has already
        #     played, or shuffle has nothing left, the cycle is over: stop.
        #   * The current track is never in `played` while it is current,
        #     so Play after a Stop just replays it.
        self.shuffle_enabled = False
        self.played = []
        # False when no cycle is running: never played since a reset
        # (renderer selected/lost, queue cleared), or the last cycle
        # finished. Play then starts a fresh cycle -- on a random track
        # with shuffle on -- and Next/Prev do nothing, so pressing Next
        # can't quietly start the queue over again.
        self.cycle_active = False

        # Called by load_playlist() for each saved entry as
        # (relative_path, title, length_seconds, uri) and returns the
        # dict DLNABrowser.resolve_playlist_entry() does. Set by AppState
        # to the browser's resolver; left None by the CLI, which loads
        # saved addresses as they are. A callback rather than a browser
        # reference so this module stays renderer/library independent.
        self.playlist_entry_resolver = None

    # ------------------------------------------------------------------
    # Web-facing helpers
    # ------------------------------------------------------------------

    def snapshot(self):
        """JSON-safe dump of queue contents + position, for the REST API
        and for event payloads."""
        with self.lock:
            return {
                "queue": [
                    {"title": t.get("title"), "uri": t.get("uri"),
                     "duration_seconds": t.get("duration_seconds")}
                    for t in self.queue
                ],
                "current_idx": self.current_idx,
                "shuffle": self.shuffle_enabled,
            }

    def _publish_queue_status(self):
        events.publish("queue_status", self.snapshot())

    def current_track(self):
        """Returns a shallow copy of the track at current_idx, or None if
        nothing's current. Used by state.py to overlay browse-time
        library metadata (e.g. artist) that a renderer's own
        GetPositionInfo/TrackMetaData echo doesn't reliably include --
        gmediarender in particular doesn't populate it, so the renderer
        isn't always the authoritative source for every display field
        the way it is for title/duration/position."""
        with self.lock:
            if 0 <= self.current_idx < len(self.queue):
                return dict(self.queue[self.current_idx])
        return None

    def get_current_track(self):
        """CLI-facing equivalent of current_track() (kept as a separate
        name for backward compatibility with controller.py)."""
        with self.lock:
            if 0 <= self.current_idx < len(self.queue):
                return self.queue[self.current_idx]
            return None

    def set_shuffle(self, enabled):
        """Turns shuffle on/off. Turning it on keeps the cycle's played
        marks, so shuffle just picks from what hasn't played. Turning it
        off clears them and carries on as if the current track had just
        been clicked: linear play from here round to just before it."""
        with self.lock:
            self.shuffle_enabled = bool(enabled)
            if not self.shuffle_enabled:
                self.played = []
            logger.info(f"Shuffle {'enabled' if self.shuffle_enabled else 'disabled'}.")
        self._publish_queue_status()

    def _start_cycle(self):
        """Caller must hold self.lock."""
        self.played = []
        self.cycle_active = True
        logger.info(f"Starting a cycle through the queue at track {self.current_idx + 1}.")

    def _end_cycle(self):
        """Caller must hold self.lock. Returns advance()'s stop result."""
        logger.info("Every track in the queue has played -- end of cycle.")
        self.played = []
        self.cycle_active = False
        return {"track": None, "stop": True}

    def _mark_played(self, idx):
        """Caller must hold self.lock."""
        if 0 <= idx < len(self.queue) and idx not in self.played:
            self.played.append(idx)

    def _next_after(self, idx):
        """Caller must hold self.lock. Picks the track after `idx`
        without moving anything: linear wraps to 0, shuffle picks a
        random unplayed track. None means the cycle is complete."""
        if self.shuffle_enabled:
            remaining = [i for i in range(len(self.queue)) if i not in self.played]
            return random.choice(remaining) if remaining else None
        nxt = (idx + 1) % len(self.queue)
        return None if nxt in self.played else nxt

    def _tracks_added(self):
        """Caller must hold self.lock. Called after tracks are appended.
        Shuffle needs nothing: new tracks are unplayed, so they're in
        the pool. Linear unmarks the current track onward, so the loop
        reaches the new tracks at the end even if it already wrapped
        (some tracks may then play twice -- accepted, to keep it simple)."""
        if self.cycle_active and not self.shuffle_enabled:
            self.played = [i for i in self.played if i < self.current_idx]

    def reset_position(self):
        """Resets playback position to the start of the queue without
        touching queue contents -- called by AppState whenever the
        renderer session is torn down (lost, or a different renderer
        selected). Nothing is playing, nothing has played, current_idx
        points at track 0 (or -1 if the queue is empty) ready for a
        future Play, and no attempt is made to reconcile this against
        whatever the newly-attached renderer might separately be
        reporting as playing."""
        with self.lock:
            self.current_idx = 0 if self.queue else -1
            self.played = []
            self.cycle_active = False
        self._publish_queue_status()

    def jump_to(self, index):
        """Moves current_idx directly to `index` and starts a new cycle
        there -- clicking a track means "start here and play everything".
        Does not play anything; returns the track at that position so
        the caller can decide whether to push it to a renderer.
        Returns {"ok": bool, "track": dict|None}."""
        with self.lock:
            if not (0 <= index < len(self.queue)):
                return {"ok": False, "track": None}
            self.current_idx = index
            self._start_cycle()
            track = dict(self.queue[self.current_idx])
        self._publish_queue_status()
        return {"ok": True, "track": track}

    def prepare_for_play(self):
        """Called when Play is pressed while stopped. Mid-cycle, replays
        the current track (it hasn't been marked played). With no cycle
        running (fresh queue, or the last one finished) starts a new
        one: on a random track with shuffle on, otherwise at the cursor
        -- which a finished linear cycle leaves on the track it started
        from. Returns the track dict, or None if the queue is empty."""
        with self.lock:
            if not self.queue:
                return None
            if not (0 <= self.current_idx < len(self.queue)):
                self.current_idx = 0
            if not self.cycle_active:
                if self.shuffle_enabled:
                    self.current_idx = random.randrange(len(self.queue))
                self._start_cycle()
            track = dict(self.queue[self.current_idx])
        self._publish_queue_status()
        return track

    def advance(self):
        """Next button and natural end of track: marks the current track
        played and moves on. Does not play anything -- returns:
          {"track": dict, "stop": False}       -- move to this track
          {"track": None, "stop": True}        -- every track has played
                                                  this cycle; stop
          {"track": None, "stop": False, "no_op": True}
                                                 -- no cycle running;
                                                    only Play or a click
                                                    starts one
        """
        with self.lock:
            if not self.cycle_active or not self.queue:
                logger.info("No cycle in progress -- press Play to start one.")
                result = {"track": None, "stop": False, "no_op": True}
            else:
                self._mark_played(self.current_idx)
                nxt = self._next_after(self.current_idx)
                if nxt is None:
                    if not self.shuffle_enabled:
                        # The played track that stopped us is where this
                        # loop started; leave the cursor there so Play
                        # replays the same loop.
                        self.current_idx = (self.current_idx + 1) % len(self.queue)
                    result = self._end_cycle()
                else:
                    self.current_idx = nxt
                    result = {"track": dict(self.queue[self.current_idx]), "stop": False}
        self._publish_queue_status()
        return result

    def retreat(self):
        """Prev button: leaves the current track unplayed, goes back one
        and unmarks it -- linear to the previous index (stopping at
        track 0, no wrap), shuffle to the last track played. Returns
        {"track": dict, "stop": False}, or {"track": None, "stop": False,
        "no_op": True} when there's nowhere to go back to (deliberately
        never "stop"s -- playback just doesn't move)."""
        with self.lock:
            prev = None
            if self.cycle_active and self.queue:
                if self.shuffle_enabled:
                    if self.played:
                        prev = self.played.pop()
                elif self.current_idx > 0:
                    prev = self.current_idx - 1
                    if prev in self.played:
                        self.played.remove(prev)
            if prev is None:
                logger.info("Nothing earlier to go back to.")
                result = {"track": None, "stop": False, "no_op": True}
            else:
                self.current_idx = prev
                result = {"track": dict(self.queue[self.current_idx]), "stop": False}
        self._publish_queue_status()
        return result

    def clear(self):
        """Clears queue contents and resets position. Does NOT touch a
        renderer -- if a session is attached, the caller (PlaybackSession
        / the route) is responsible for stopping it first."""
        with self.lock:
            self.queue.clear()
            self.current_idx = -1
            self.played = []
            self.cycle_active = False
            logger.info("Queue cleared.")
        self._publish_queue_status()

    def display_queue(self):
        """CLI-only pretty-printer."""
        with self.lock:
            print("\n" + "=" * 50)
            print(" 🎶 CURRENT PLAY QUEUE:")
            print("=" * 50)
            if not self.queue:
                print("   (Queue is empty)")
            else:
                for idx, track in enumerate(self.queue):
                    prefix = "➔ ▶ " if idx == self.current_idx else "    "
                    print(f"{prefix}{idx + 1}. {track['title']}")
            print("=" * 50)

    def add_to_queue(self, track_item):
        with self.lock:
            self.queue.append(track_item)
            logger.info(f"Queued: {track_item['title']}")
            if self.current_idx == -1:
                self.current_idx = 0
            self._tracks_added()
        self._publish_queue_status()

    def insert_and_select(self, track_item):
        """Inserts track_item immediately after the current track (or at
        the front if nothing's current) and makes it current. Used for
        "play this now" -- returns the track so the caller can decide
        whether to push it to a renderer immediately."""
        with self.lock:
            insert_pos = self.current_idx + 1 if self.current_idx != -1 else 0
            self.queue.insert(insert_pos, track_item)
            self.played = [(i + 1 if i >= insert_pos else i) for i in self.played]
            if self.cycle_active:
                # Same as Next: the interrupted track counts as played.
                self._mark_played(self.current_idx)
                self.current_idx = insert_pos
                self._tracks_added()
            else:
                self.current_idx = insert_pos
                self._start_cycle()
            track = dict(self.queue[self.current_idx])
        self._publish_queue_status()
        return track

    def remove_at(self, index):
        """Removes the track at `index` from the queue -- used by the "X"
        button on each queue row. Does not itself talk to a renderer;
        returns enough information for a PlaybackSession (if attached)
        to decide what to do about playback:
          {"ok": True, "removed": dict, "advance_track": dict|None,
           "should_stop": bool}
        Removing the current track mid-cycle skips forward, like Next:
        advance_track is the track to push to the renderer. should_stop
        is set when the queue is now empty, or every remaining track has
        already played this cycle."""
        with self.lock:
            if not (0 <= index < len(self.queue)):
                return {"ok": False}

            removing_current = (index == self.current_idx)
            removed = self.queue.pop(index)
            logger.info(f"Removed from queue: {removed.get('title', 'Unknown')}")
            # The removed track no longer exists to be played or not;
            # everything after it shifts down by one.
            self.played = [(i - 1 if i > index else i) for i in self.played if i != index]

            advance_track = None
            should_stop = False

            if not self.queue:
                self.current_idx = -1
                self.played = []
                self.cycle_active = False
                should_stop = True
            elif removing_current and not self.cycle_active:
                # No cycle running, so nothing to skip to: just keep the
                # cursor on a valid row.
                self.current_idx = min(index, len(self.queue) - 1)
            elif removing_current:
                # Same as Next, except the removed track isn't marked.
                # Linear's "following track" is the one that slid into
                # this position (or track 0 if it was the last row).
                # (_next_after(index - 1) gives exactly that, wrapping.)
                nxt = self._next_after(index - 1)
                if nxt is None:
                    self.current_idx = index % len(self.queue)
                    self._end_cycle()
                    should_stop = True
                else:
                    self.current_idx = nxt
                    advance_track = dict(self.queue[self.current_idx])
            elif index < self.current_idx:
                self.current_idx -= 1

        self._publish_queue_status()
        return {
            "ok": True,
            "removed": removed,
            "advance_track": advance_track,
            "should_stop": should_stop,
        }

    # ------------------------------------------------------------------
    # Playlist file I/O -- operates on disk + queue data only, no renderer
    # ------------------------------------------------------------------

    def save_playlist(self, playlist_name):
        """Generates a local server-compatible M3U file from the current queue tracks."""
        if not playlist_name:
            playlist_name = "my_playlist"

        save_dir = os.path.expanduser("~/.playlists")
        os.makedirs(save_dir, exist_ok=True)
        filepath = os.path.join(save_dir, f"{playlist_name}.m3u")

        try:
            with self.lock:
                tracks_snapshot = list(self.queue)

            with open(filepath, "w", encoding="utf-8") as f:
                f.write("#EXTM3U\n")
                for track in tracks_snapshot:
                    rel_path = track.get('relative_path')
                    uri = track.get('uri')
                    if rel_path and uri:
                        f.write(f"#EXTINF:{_extinf_seconds(track)},{track['title']}\n")
                        f.write(f"#URI:{uri}\n")
                        f.write(f"{rel_path}\n")

            logger.info(f"Playlist '{playlist_name}' saved to {filepath}")
            return True
        except Exception as e:
            logger.warning(f"Failed to save playlist '{playlist_name}': {e}")
            return False

    def _resolve_playlist_entries(self, playlist_name, tracks):
        """Points each loaded entry at its track's current address (see
        DLNABrowser.resolve_playlist_entry()). Changes only the tracks
        going into the queue, never the .m3u file: the next save writes
        the current addresses. An entry that can't be matched keeps its
        saved address, so it behaves exactly as before this existed."""
        if not self.playlist_entry_resolver:
            return
        fixed = missing = 0
        for track in tracks:
            try:
                r = self.playlist_entry_resolver(
                    track['relative_path'], track['title'],
                    track.get('duration_seconds'), track['uri'])
            except Exception as e:
                logger.warning(f"Playlist '{playlist_name}': could not check '{track['title']}': {e}")
                continue
            if r["status"] == "fixed":
                logger.info(
                    f"Playlist '{playlist_name}': '{track['title']}' has moved: "
                    f"{track['uri']} -> {r['uri']}"
                )
                track['uri'] = r['uri']
                track['relative_path'] = r['relative_path']
                fixed += 1
            elif r["status"] == "missing":
                logger.warning(
                    f"Playlist '{playlist_name}': '{track['title']}' not found in the library "
                    f"({r['reason']}) -- keeping its saved address {track['uri']}"
                )
                missing += 1
        if fixed or missing:
            logger.info(
                f"Playlist '{playlist_name}': {fixed} entr{'y' if fixed == 1 else 'ies'} updated to "
                f"current addresses, {missing} not found. Save the playlist to keep the updates."
            )

    def load_playlist(self, playlist_name):
        """Loads and appends tracks from a local M3U file back into the active play queue."""
        save_dir = os.path.expanduser("~/.playlists")
        filepath = os.path.join(save_dir, f"{playlist_name}.m3u")

        if not os.path.exists(filepath):
            logger.warning(f"Playlist file not found: {filepath}")
            return False

        try:
            new_tracks = []
            current_title = "Unknown Track"
            current_uri = None
            current_duration = None

            with open(filepath, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#EXTM3U"):
                        continue

                    if line.startswith("#EXTINF:"):
                        parts = line.split(",", 1)
                        if len(parts) > 1:
                            current_title = parts[1]
                        # -1 is M3U's "length unknown" -- which is what
                        # every playlist saved before durations existed has.
                        try:
                            secs = int(parts[0][len("#EXTINF:"):].strip())
                            current_duration = secs if secs >= 0 else None
                        except ValueError:
                            current_duration = None
                    elif line.startswith("#URI:"):
                        current_uri = line[5:].strip()
                    elif not line.startswith("#"):
                        uri = current_uri if current_uri else (line if line.startswith("http") else "")
                        if uri:
                            new_tracks.append({
                                'title': current_title,
                                'uri': uri,
                                'relative_path': line,
                                'duration_seconds': current_duration,
                            })
                        current_title = "Unknown Track"
                        current_uri = None
                        current_duration = None

            if new_tracks:
                self._resolve_playlist_entries(playlist_name, new_tracks)
                with self.lock:
                    initial_empty = len(self.queue) == 0
                    self.queue.extend(new_tracks)
                    if initial_empty and self.current_idx == -1:
                        self.current_idx = 0
                    self._tracks_added()
                logger.info(f"Loaded {len(new_tracks)} tracks from playlist '{playlist_name}'.")
                self._publish_queue_status()
                return True

            logger.warning(f"No valid streaming tracks found in playlist '{playlist_name}'.")
            return False
        except Exception as e:
            logger.warning(f"Failed to load playlist '{playlist_name}': {e}")
            return False

    def add_track_to_playlist(self, index, playlist_name):
        """Appends the single track at queue position `index` to a
        playlist file on disk -- unlike save_playlist/load_playlist,
        which operate on the *entire* queue, this touches one track and
        leaves the queue itself untouched. Backs the "+" button on each
        queue row, for building up a playlist gradually while browsing
        and queueing normally.

        Skips (without treating it as an error) if a track with the same
        URI is already in the playlist file -- clicking "+" again on a
        track already added is far more likely an accidental repeat
        click than a deliberate request for a duplicate entry.

        Returns {"ok": bool, "added": bool, "title": str|None}."""
        with self.lock:
            if not (0 <= index < len(self.queue)):
                return {"ok": False, "added": False, "title": None}
            track = dict(self.queue[index])  # snapshot while holding the lock

        title = track.get("title", "Unknown")
        rel_path = track.get("relative_path")
        uri = track.get("uri")
        if not rel_path or not uri:
            logger.warning(f"Cannot add '{title}' to playlist '{playlist_name}' -- missing library path.")
            return {"ok": False, "added": False, "title": title}

        save_dir = os.path.expanduser("~/.playlists")
        os.makedirs(save_dir, exist_ok=True)
        filepath = os.path.join(save_dir, f"{playlist_name}.m3u")

        try:
            existing_uris = set()
            file_exists = os.path.exists(filepath)
            if file_exists:
                with open(filepath, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("#URI:"):
                            existing_uris.add(line[5:].strip())

            if uri in existing_uris:
                logger.info(f"'{title}' is already in playlist '{playlist_name}' -- skipped duplicate.")
                return {"ok": True, "added": False, "title": title}

            with open(filepath, "a", encoding="utf-8") as f:
                if not file_exists:
                    f.write("#EXTM3U\n")
                f.write(f"#EXTINF:{_extinf_seconds(track)},{title}\n")
                f.write(f"#URI:{uri}\n")
                f.write(f"{rel_path}\n")

            logger.info(f"Added '{title}' to playlist '{playlist_name}'.")
            return {"ok": True, "added": True, "title": title}
        except Exception as e:
            logger.warning(f"Failed to add '{title}' to playlist '{playlist_name}': {e}")
            return {"ok": False, "added": False, "title": title}


class PlaybackSession:
    """Renderer-bound playback session: GENA/polling monitoring and every
    call that actually pushes a URI to a renderer. Takes a Queue and asks
    it what track should be current via advance()/retreat()/jump_to()/
    prepare_for_play() -- those calls never touch the renderer
    themselves, so this class is the only place that decides whether/how
    to act on the result.

    Never raises on renderer failure -- a rejected or unreachable
    renderer is expected, not exceptional; methods return True/False and
    log/publish instead."""

    def __init__(self, renderer, queue):
        self.renderer = renderer
        self.queue = queue

        self.running = True
        self.state_lock = threading.Lock()
        self.was_playing = False

        # =====================================================================
        # EXPERIMENTAL TOGGLE: Set to True to override monitor loop with GENA
        # =====================================================================
        self.use_gena = True

        # Reference to the running GENA HTTPServer, if any, so shutdown()
        # can actually stop it and release its port -- without this, the
        # listener from a previous renderer selection stays bound forever,
        # and every renderer switch after the first one silently loses
        # GENA (falls back to polling) because the port is still taken.
        self.gena_server = None

        # Called with an int 0-100 when a RenderingControl NOTIFY reports
        # a volume change. Set by AppState; left None by the CLI facade.
        # A callback rather than importing state here, so this module
        # stays renderer/session-level and the CLI keeps working.
        self.on_volume_change = None

        # Called with a track URI, returns the media server's <res>
        # attributes for it (or None) to forward in SetAVTransportURI.
        # Set by AppState to the browser's lookup; left None by the CLI
        # facade, which keeps sending a bare <res>.
        self.res_attrs_lookup = None

        # What was last pushed to the renderer, and when. Diagnostic
        # only: logged when a stop is confirmed, so a track the renderer
        # refuses (stopped a fraction of a second after loading) stands
        # out from a real end of track.
        self.loaded_track = None
        self.loaded_at = None

    # ------------------------------------------------------------------
    # Playback -- reads queue state via Queue's data methods, then acts
    # on the renderer based on what comes back
    # ------------------------------------------------------------------

    def _start_playback(self, track):
        """Pushes `track` to the renderer and publishes now_playing.
        Caller (play/play_now/next/prev/play_at/remove_at) is
        responsible for getting the track from the Queue first."""
        self.was_playing = False
        res_attrs = self.res_attrs_lookup(track['uri']) if self.res_attrs_lookup else None
        ok = self.renderer.play_uri(track['uri'], track['title'], res_attrs)
        if ok:
            self.loaded_track = {
                "title": track['title'],
                "uri": track['uri'],
                "protocol_info": (res_attrs or {}).get("protocolInfo"),
            }
            self.loaded_at = time.monotonic()
            self.was_playing = True
            logger.info(f"Now playing: {track['title']}")
        else:
            logger.warning(
                f"Could not start playback for '{track['title']}' -- "
                f"renderer '{self.renderer.friendly_name}' may be offline."
            )
        events.publish("now_playing", {"title": track['title'], "ok": ok})

    def play(self):
        track = self.queue.prepare_for_play()
        if track is None:
            logger.info("Play requested but queue is empty.")
            return
        self._start_playback(track)

    def play_now(self, track_item):
        track = self.queue.insert_and_select(track_item)
        self._start_playback(track)

    def pause(self):
        ok = self.renderer.pause()
        if not ok:
            logger.warning("Pause command failed -- renderer may be offline.")
        return ok

    def toggle_play(self):
        """Toggles between play and pause depending on the renderer's active state."""
        try:
            state = self.renderer.get_transport_state()
        except Exception:
            state = "STOPPED"

        if state in ("PLAYING", "TRANSITIONING"):
            logger.info("Toggling: pausing playback.")
            self.pause()
        elif state == "PAUSED_PLAYBACK":
            # A bare Play continues from the paused position. Going
            # through play() here would re-send SetAVTransportURI, which
            # reloads the track and restarts it from 0:00.
            logger.info("Toggling: resuming paused playback.")
            if not self.renderer.resume():
                logger.warning("Resume command failed -- renderer may be offline.")
        elif state == "UNKNOWN":
            logger.warning("Cannot toggle playback -- renderer is not responding.")
        else:
            logger.info("Toggling: resuming/starting playback.")
            self.play()

    def stop(self):
        self.was_playing = False
        ok = self.renderer.stop()
        if not ok:
            logger.debug("Stop command did not reach renderer (likely already offline).")
        return ok

    def next(self):
        result = self.queue.advance()
        if result.get("no_op"):
            return
        if result["track"] is not None:
            self._start_playback(result["track"])
        elif result["stop"]:
            self.stop()

    def _describe_loaded_track(self):
        """One-line summary of the last track pushed to the renderer and
        how long ago, for the confirmed-stop log lines."""
        if not self.loaded_track or self.loaded_at is None:
            return "no track recorded as loaded"
        t = self.loaded_track
        return (
            f"'{t['title']}' was loaded {time.monotonic() - self.loaded_at:.2f}s ago "
            f"[{t['protocol_info'] or 'no res attributes'}] {t['uri']}"
        )

    def handle_stopped_notification(self):
        """Called by the GENA handler when a NOTIFY reports the
        transport moving from playing to stopped -- rather than trusting
        that immediately, re-confirms with a fresh GetTransportInfo
        probe before advancing the queue. Some renderers (the GGMM
        speaker in particular) have shown NOTIFYs that no longer match
        the device's actual state by the time we process them -- likely
        the device (or the media server it's pulling from) being slow
        to respond right after being told to load a new track. Only
        advances if the probe still shows stopped; if it shows the
        renderer is actually playing/transitioning, treats the
        notification as stale and leaves it alone for whatever real
        event comes next to sort out."""
        self.was_playing = False
        confirmed_state = self.renderer.get_transport_state()
        if confirmed_state in ("PLAYING", "TRANSITIONING"):
            logger.info(
                f"Stopped-notification probe found the renderer actually "
                f"{confirmed_state} -- treating the notification as stale, not advancing. "
                f"{self._describe_loaded_track()}"
            )
            self.was_playing = True
            return
        if confirmed_state == "UNKNOWN":
            # The probe itself failed (timeout / unreachable), so we can't
            # tell a real track end from the GGMM's spurious post-load
            # STOPPED. Advancing here would skip a track; same rule as the
            # polling loop, which never acts on UNKNOWN. was_playing goes
            # back to True so the next real STOPPED is probed again.
            logger.warning(
                f"Stopped-notification probe got no answer from the renderer "
                f"(UNKNOWN: {self.renderer.last_transport_error}) -- not advancing."
            )
            self.was_playing = True
            return
        logger.info(
            f"Stopped-notification probe confirmed {confirmed_state} -- advancing queue. "
            f"{self._describe_loaded_track()}"
        )
        self.next()

    def prev(self):
        result = self.queue.retreat()
        if result.get("no_op"):
            return
        if result["track"] is not None:
            self._start_playback(result["track"])

    def play_at(self, index):
        """Jumps directly to a specific queue position and plays it --
        used when the user clicks a track in the queue panel."""
        result = self.queue.jump_to(index)
        if not result["ok"]:
            return False
        self._start_playback(result["track"])
        return True

    def remove_at(self, index):
        """Removes a track from the queue and, if that affects what's
        currently playing, tells the renderer accordingly (advance to
        the track that slid into its place, or stop if there's nothing
        left)."""
        result = self.queue.remove_at(index)
        if not result["ok"]:
            return False
        if result["should_stop"]:
            self.stop()
        elif result["advance_track"] is not None:
            # current_idx is only the queue's cursor, not proof anything
            # is playing: it's 0 right after tracks are added to an empty
            # queue, and it stays put after Stop or the end of the queue.
            # Deleting that row while idle used to start the next track.
            # Ask the renderer, the same way toggle_play() does.
            transport_state = self.renderer.get_transport_state()
            if transport_state in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
                self._start_playback(result["advance_track"])
            else:
                logger.info(
                    f"Removed the current queue entry while the renderer is "
                    f"{transport_state} -- not starting the next track."
                )
        return True

    # ------------------------------------------------------------------
    # GENA subscription plumbing
    # ------------------------------------------------------------------

    def _get_local_ip(self):
        """Forces finding the real local IP interface facing the renderer."""
        try:
            from urllib.parse import urlparse

            event_url = getattr(self.renderer, 'avtransport_event_url', "")
            if event_url:
                target_host = urlparse(event_url).hostname
            else:
                target_host = self.renderer.host

            if not target_host or target_host.lower() == "unknown":
                return "0.0.0.0"

            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((target_host, 80))
            local_ip = s.getsockname()[0]
            s.close()
            return local_ip
        except Exception as e:
            logger.debug(f"Auto-IP detection failed: {e}")
            return "0.0.0.0"

    def _start_gena_listener(self):
        """Spins up the HTTP backend and sends the SUBSCRIBE packet safely."""
        local_ip = self._get_local_ip()
        local_port = 8089  # Choose any open port on your system

        logger.info(f"Local GENA listener binding to: http://{local_ip}:{local_port}")
        if local_ip in ["0.0.0.0", "127.0.0.1"]:
            logger.warning("Local IP resolved to loopback -- renderer won't be able to route events back here.")

        def run_server():
            try:
                server = HTTPServer((local_ip, local_port), GENAEventHTTPHandler)
                server.play_queue = self
                self.gena_server = server
                server.serve_forever()
            except Exception as e:
                logger.warning(f"GENA background server failed to start: {e}. Falling back to polling.")
                self._start_local_monitor_thread()

        threading.Thread(target=run_server, daemon=True).start()

        def send_subscribe():
            event_url = getattr(self.renderer, 'avtransport_event_url', None)
            if not event_url:
                self._start_local_monitor_thread()
                return

            headers = {
                "HOST": event_url.split("://")[1].split("/")[0],
                "TIMEOUT": "Second-300"
            }

            current_sid = getattr(self, 'gena_sid', None)

            if current_sid:
                headers["SID"] = current_sid
                logger.debug(f"Renewing GENA subscription lease for SID: {current_sid}")
            else:
                headers["CALLBACK"] = f"<http://{local_ip}:{local_port}/>"
                headers["NT"] = "upnp:event"
                logger.info(f"Sending initial SUBSCRIBE to: {event_url}")

            try:
                res = requests.request("SUBSCRIBE", event_url, headers=headers, timeout=5)

                if res.status_code == 200:
                    if not current_sid:
                        self.gena_sid = res.headers.get('SID')
                        logger.info(f"GENA subscription active. SID: {self.gena_sid}")
                    else:
                        logger.debug("GENA subscription lease renewed.")

                    if getattr(self, 'use_gena', True):
                        self.renewal_timer = threading.Timer(150.0, send_subscribe)
                        self.renewal_timer.daemon = True
                        self.renewal_timer.start()
                else:
                    logger.warning(f"GENA subscribe rejected ({res.status_code}). Falling back to polling.")
                    self._start_local_monitor_thread()

            except Exception as e:
                logger.info(f"GENA handshake failed ({e}) -- renderer likely offline or doesn't support "
                            f"eventing. Falling back to polling.")
                self._start_local_monitor_thread()

        # A short delay guarantees the HTTP server thread above is fully
        # listening before we try to subscribe.
        threading.Timer(1.0, send_subscribe).start()
        threading.Timer(1.0, lambda: self._subscribe_rendering_control(local_ip, local_port)).start()

    def _subscribe_rendering_control(self, local_ip, local_port):
        """Second GENA subscription, to RenderingControl, so volume changes
        made on the device itself (GGMM knob, TV remote) reach the UI.
        Deliberately separate from the AVTransport subscription above and
        much less fussy: failure here only means remote volume changes go
        unnoticed (the pre-existing behaviour), so there is no polling
        fallback -- just a log line. Both subscriptions share the one
        listener; no routing is needed because AVTransport's LastChange
        never carries Volume and RenderingControl's never carries
        TransportState (see process_transport_event())."""
        if not self.running:
            return
        event_url = getattr(self.renderer, 'rendering_control_event_url', None)
        if not event_url:
            return

        headers = {
            "HOST": event_url.split("://")[1].split("/")[0],
            "TIMEOUT": "Second-300"
        }
        current_sid = getattr(self, 'rc_gena_sid', None)
        if current_sid:
            headers["SID"] = current_sid
        else:
            headers["CALLBACK"] = f"<http://{local_ip}:{local_port}/>"
            headers["NT"] = "upnp:event"
            logger.info(f"Sending RenderingControl SUBSCRIBE to: {event_url}")

        try:
            res = requests.request("SUBSCRIBE", event_url, headers=headers, timeout=5)
        except Exception as e:
            logger.info(f"RenderingControl subscribe failed ({e}) -- remote volume changes won't be tracked.")
            self.rc_gena_sid = None
            return

        if res.status_code != 200:
            logger.info(f"RenderingControl subscribe rejected ({res.status_code}) -- "
                        f"remote volume changes won't be tracked.")
            self.rc_gena_sid = None
            return

        if not current_sid:
            self.rc_gena_sid = res.headers.get('SID')
            logger.info(f"RenderingControl subscription active. SID: {self.rc_gena_sid}")
        else:
            logger.debug("RenderingControl subscription lease renewed.")

        # Checked again here because shutdown() may have run while the
        # SUBSCRIBE request above was in flight; re-arming then would
        # leave an orphan timer renewing a dead session's lease.
        if self.running:
            self.rc_renewal_timer = threading.Timer(
                150.0, self._subscribe_rendering_control, args=(local_ip, local_port))
            self.rc_renewal_timer.daemon = True
            self.rc_renewal_timer.start()

    def _start_local_monitor_thread(self):
        """Background SOAP-polling fallback for renderers that reject GENA."""
        logger.info("Launching background polling monitor thread.")
        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.monitor_thread.start()

    def _monitor_loop(self):
        """Background thread loop verifying track status every second.
        Tolerant of a renderer that is intermittently or permanently
        unreachable -- it just keeps polling quietly rather than crashing
        the thread, since "renderer is off right now" is a normal state
        for a device that isn't always on."""
        while self.running:
            try:
                if self.renderer.control_url:
                    state = self.renderer.get_transport_state()

                    if state in ("PLAYING", "TRANSITIONING"):
                        self.was_playing = True
                    elif state in ("STOPPED", "NO_MEDIA_PRESENT", "PAUSED_PLAYBACK"):
                        if self.was_playing and state != "PAUSED_PLAYBACK":
                            self.was_playing = False
                            logger.info(f"Polling saw {state} -- advancing queue. {self._describe_loaded_track()}")
                            self.next()
                    # state == "UNKNOWN" (renderer unreachable): nothing to
                    # do here: AppState's ticker thread is responsible for
                    # surfacing connectivity to the UI. We simply don't
                    # advance the queue on an indeterminate state.
            except Exception as e:
                logger.debug(f"Monitor loop iteration error: {e}")
            time.sleep(1.5)

    def start_monitoring(self):
        if self.use_gena:
            self._start_gena_listener()
        else:
            self._start_local_monitor_thread()

    def shutdown(self):
        """Cleans up background assets on application close or renderer switch."""
        logger.info("Tearing down PlaybackSession resources.")
        if hasattr(self, 'renewal_timer'):
            self.renewal_timer.cancel()
        if hasattr(self, 'rc_renewal_timer'):
            self.rc_renewal_timer.cancel()

        self.running = False

        if self.gena_server is not None:
            try:
                # shutdown() blocks until serve_forever() (running on the
                # listener's own thread) has actually exited, then
                # server_close() releases the socket -- by the time this
                # returns, the port is genuinely free for the next
                # session's GENA listener to bind to. Must be called
                # from a different thread than serve_forever() is
                # running on, which is always true here (this runs on
                # whatever thread triggered the renderer switch).
                self.gena_server.shutdown()
                self.gena_server.server_close()
                logger.info("GENA listener stopped and port released.")
            except Exception as e:
                logger.warning(f"Error stopping GENA listener (port may remain briefly held): {e}")
            finally:
                self.gena_server = None


class PlayQueue:
    """Backward-compatible facade combining a Queue + PlaybackSession
    under the original combined API, so the CLI (controller.py,
    main.py, dlnabrowser.py) doesn't need any changes. The web app
    (state.py/app.py) uses Queue and PlaybackSession directly instead,
    since it needs them decoupled."""

    def __init__(self, renderer, *args, **kwargs):
        self._queue = Queue()
        self._session = PlaybackSession(renderer, self._queue)

    @property
    def renderer(self):
        return self._session.renderer

    def start_monitoring(self):
        self._session.start_monitoring()

    def get_current_track(self):
        return self._queue.get_current_track()

    def display_queue(self):
        self._queue.display_queue()

    def add_to_queue(self, track_item):
        self._queue.add_to_queue(track_item)

    def next(self):
        self._session.next()

    def prev(self):
        self._session.prev()

    def toggle_play(self):
        self._session.toggle_play()

    def stop(self):
        self._session.stop()

    def clear(self):
        self._session.stop()
        self._queue.clear()

    def save_playlist(self, playlist_name):
        return self._queue.save_playlist(playlist_name)

    def load_playlist(self, playlist_name):
        return self._queue.load_playlist(playlist_name)

    def shutdown(self):
        self._session.shutdown()
