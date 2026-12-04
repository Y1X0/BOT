"""
Voice-chat streamer service (headless — no bot token).

Logs in the ASSISTANT user account, joins group voice chats, and streams audio
via WebRTC (py-tgcalls). Your existing management bot drives it over this small
HTTP API, so users only ever talk to ONE bot.

Endpoints (all POST JSON unless noted; send header  X-Token: <STREAMER_TOKEN>):
  /join    {invite_link}       → assistant joins a group (rate-limited)
  /play    {chat_id, query}   → search + play or enqueue
  /skip    {chat_id}          → next in queue (or leave if empty)
  /pause   {chat_id}
  /resume  {chat_id}
  /stop    {chat_id}          → clear queue + leave + end the voice chat
  /startvc {chat_id}          → open a voice chat
  /stopvc  {chat_id}          → close the voice chat
  /queue   {chat_id}          → current + upcoming
  /story   {username,story_id}→ download a Telegram story → relay to storage
  /health  (GET)              → {ok: true}

The assistant must be an admin with the "manage voice chats" right.
"""
import asyncio
import logging
import os
import random
import statistics
import time
from urllib.parse import urlsplit

import aiohttp

# py-tgcalls' sync shim calls asyncio.get_event_loop() at import time, which
# raises "no current event loop" on Python 3.12+ (default on newer distros).
# Ensure a current loop exists BEFORE importing pytgcalls/pyrogram.
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from aiohttp import web
from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pytgcalls import filters as call_filters
from pytgcalls.types import MediaStream

from typing import Optional

from pyrogram.raw.functions.phone import GetGroupParticipants

import config
import queue_manager as qm
import sessiongen_api
from call_control import NoAccess, _active_call, _is_no_access, call_is_open, end_call, start_call
from clients import assistant, calls
from youtube import search

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("streamer")

routes = web.RouteTableDef()

# True once the assistant + PyTgCalls are connected and playback is possible.
_ready = False

# Anti-flood for /join: joining many groups fast gets a user account banned by
# Telegram, so allow at most one join attempt per this many seconds (global,
# in-memory — good enough for a single streamer instance).
_JOIN_COOLDOWN = 60.0
_last_join = 0.0

# De-dup identical /play requests per chat within a short window. The management
# bot may re-send /play after its own client-side timeout even though the first
# request already succeeded here (a slow search/download), which would otherwise
# play the same song twice. chat_id -> (query, monotonic_ts).
_recent_play: dict[int, tuple[str, float]] = {}
_DEDUP_S = 30.0

# The assistant's own Telegram user id (set once at startup) — the management
# bot needs it to promote the assistant to admin after it joins.
_assistant_id = 0

# Bulk-import state. Conservative by design — a user account that copies too fast
# gets banned, so: one import at a time, slow random delays, a hard per-session
# cap, and a full stop on the first FloodWait.
_importing = False
_import_stop = False
IMPORT_MAX = 200          # hard cap per session
IMPORT_MIN_DELAY = 3.0    # seconds between copies (randomized up to +2)

# Strong refs to detached background tasks so the event loop's weak references
# don't let them be garbage-collected before they finish.
_bg_tasks: set = set()


def _spawn(coro) -> None:
    task = asyncio.ensure_future(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


def _audio(url: str) -> MediaStream:
    return MediaStream(url, video_flags=MediaStream.Flags.IGNORE)


# Tracks already pushed to the archive this session, so replaying a song doesn't
# re-upload it every time. Keyed by webpage url (or title|duration as a fallback).
_archived_keys: set = set()


async def _archive_bg(track: dict) -> None:
    """Best-effort: upload a just-played track to the archive channel so the next
    request for it is served instantly. Fully detached — it must NEVER affect
    playback, so every failure is swallowed."""
    storage = config.MUSIC_STORAGE_CHANNEL_ID
    if not storage or not track or track.get("no_archive"):
        return
    key = (track.get("webpage") or "").strip() or f"{track.get('title', '')}|{int(track.get('duration') or 0)}"
    if key in _archived_keys:
        return
    _archived_keys.add(key)
    if len(_archived_keys) > 3000:
        _archived_keys.clear()
        _archived_keys.add(key)
    url = track.get("url")
    if not url:
        _archived_keys.discard(key)
        return
    try:
        await assistant.send_audio(
            storage,
            url,
            title=(track.get("title") or "غير معروف")[:200],
            performer=((track.get("uploader") or "")[:120] or None),
            duration=int(track.get("duration") or 0),
        )
        log.info("archived played track: %s", track.get("title"))
    except Exception as e:
        _archived_keys.discard(key)  # let a later play retry it
        log.info("archive-on-play failed for %s: %s", track.get("title"), e)


async def _has_live_call(chat_id: int) -> bool:
    """True only if the assistant is really streaming in this chat right now.

    py-tgcalls exposes active calls via the async `calls` property, which
    returns Dict[int, Call] keyed by chat_id. We use this to detect a STALE
    _active entry: if queue_manager thinks something is playing but there is
    no live call (a WebRTC drop or error that never fired stream_end), every
    future /play would silently enqueue behind a track that will never advance.
    """
    try:
        active = await calls.calls
        return int(chat_id) in active
    except Exception as e:
        # If we can't tell, assume there IS a live call so we don't stomp a
        # real one — the enqueue path is the safe default here.
        log.info("could not read active calls for %s: %s", chat_id, e)
        return True


async def _log_playback_soon(chat_id: int) -> None:
    """After a play() succeeds, check whether audio is REALLY flowing.

    py-tgcalls has no stream_start event in this version, but Call.playback
    reflects the actual state: ACTIVE = ffmpeg is feeding audio, IDLE = the
    play() call "succeeded" yet nothing is streaming (e.g. a silent manifest).
    Runs detached so it never delays the HTTP response.
    """
    try:
        await asyncio.sleep(1.5)  # let frames start before we sample
        call = (await calls.calls).get(int(chat_id))
        state = getattr(call, "playback", None)
        if state is not None and "ACTIVE" in str(state):
            log.info("stream started in %s (playback=%s)", chat_id, state)
        else:
            log.warning("no audio flowing in %s (playback=%s) — likely a bad/silent stream", chat_id, state)
    except Exception as e:
        log.info("could not read playback state in %s: %s", chat_id, e)


async def _play_now(chat_id: int, track: dict) -> None:
    """Stream a track into an ALREADY-OPEN voice chat.

    This never opens or closes a call — that is /startvc's job. Opening a call
    here (CreateGroupCall) would DESTROY any running call and replace it, which
    caused an open/close loop when a track failed to start. The caller must
    verify a call is open (_require_open_call) before invoking this.

    We still retry a few times: a call just opened by /startvc may not be
    registered on Telegram's side yet. A fresh MediaStream is built per attempt
    (the object may hold state after a failed play).

    Recovery: py-tgcalls can get stuck thinking it's still joined from an old
    call (AlreadyJoinedError) after a WebRTC drop or an abruptly-closed call.
    On whichever attempt first hits that, leave_call clears the stale internal
    state (once — leaving repeatedly would churn), then the loop retries.
    """
    last: Optional[Exception] = None
    recovered = False
    for attempt in range(5):
        if attempt:
            await asyncio.sleep(1.5)  # let Telegram register a freshly-opened call
        try:
            await calls.play(chat_id, _audio(track["url"]))
            _spawn(_log_playback_soon(chat_id))  # detached audio-liveness check
            _spawn(_archive_bg(track))  # detached archive-on-play
            return
        except Exception as e:
            last = e
            log.info("play attempt %d in %s failed: %s: %s", attempt + 1, chat_id, type(e).__name__, e)
            if not recovered and (type(e).__name__ == "AlreadyJoinedError" or "already joined" in str(e).lower()):
                recovered = True
                log.info("stuck join in %s — leaving to clear stale state", chat_id)
                try:
                    await calls.leave_call(chat_id)
                except Exception as le:
                    log.info("leave_call during recovery in %s: %s", chat_id, le)
    raise last if last else RuntimeError("play failed")


def _authorized(request: web.Request) -> bool:
    # STREAMER_TOKEN is required (enforced in config.validate), so this always
    # checks the header — no open fallback.
    return request.headers.get("X-Token") == config.STREAMER_TOKEN


async def _body(request: web.Request) -> dict:
    # Parse the JSON body at most ONCE per request and cache it on the request
    # object, so a handler that reads it twice never triggers a second read()
    # that could fail mid-stream.
    if "_json" in request:
        return request["_json"]
    try:
        data = await request.json()
    except Exception:
        data = {}
    request["_json"] = data
    return data


def _track_info(track: dict) -> dict:
    return {
        "title": track.get("title"),
        "duration": track.get("duration", 0),
        "webpage": track.get("webpage", ""),
        "thumb": track.get("thumb", ""),
        "uploader": track.get("uploader", ""),
    }


async def _require_open_call(chat_id: int) -> Optional[web.Response]:
    """None if a voice chat is open in this chat; otherwise an error Response.

    Distinguishes "assistant isn't in the group" (PEER_ID_INVALID → the bot
    tells the user to run /vcjoin) from "no call is open" (no_call → open one
    with /vcstart). Playback/queue actions must never run without an open call.
    """
    try:
        if await call_is_open(assistant, chat_id):
            return None
    except NoAccess:
        return web.json_response({"ok": False, "error": "not_member"})
    return web.json_response({"ok": False, "error": "no_call"})


@routes.get("/")
async def root(_: web.Request) -> web.Response:
    # Always 200 — platform port-detection / uptime probes just need the port open.
    return web.json_response({"ok": True})


@routes.get("/health")
async def health(_: web.Request) -> web.Response:
    # Report NOT-READY (503) until the assistant account is actually connected.
    # The management bot wakes a spun-down instance by polling /health, then plays
    # the moment it goes green — if we returned 200 while _ready is still False,
    # the bot would fire /play too early (the aiohttp server comes up ~25-40s
    # before the assistant finishes connecting) and playback would fail.
    if not _ready:
        return web.json_response({"ok": False, "starting": True}, status=503)
    return web.json_response({"ok": True})


@routes.post("/udptest")
async def udptest(request: web.Request) -> web.Response:
    """Run the outbound-UDP (STUN) check on demand and report. Voice/WebRTC can
    only work when UDP is open, so this is the definitive 'can the كول play here?'
    probe — surfaced to the owner via a bot command."""
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    try:
        from udptest import check
        udp = await asyncio.get_event_loop().run_in_executor(None, check)
    except Exception as e:  # pragma: no cover
        return web.json_response({"ok": True, "udp": False, "error": str(e)[:120]})
    return web.json_response({"ok": True, "udp": bool(udp), "ready": _ready})


# ── Owner-only SESSION_STRING generator (driven by the management bot) ───────
# The management bot gates these to the owner (owner id + private chat) and the
# shared STREAMER_TOKEN authenticates the HTTP call. Nothing sensitive is logged.
@routes.post("/sessiongen/start")
async def sessiongen_start(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    data = await _body(request)
    try:
        uid = int(data.get("uid") or 0)
    except (TypeError, ValueError):
        uid = 0
    if uid <= 0:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)
    kind = str(data.get("kind") or "pyrogram")
    return web.json_response(await sessiongen_api.start(uid, kind))


@routes.post("/sessiongen/submit")
async def sessiongen_submit(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    data = await _body(request)
    try:
        uid = int(data.get("uid") or 0)
    except (TypeError, ValueError):
        uid = 0
    value = str(data.get("value") or "")
    if uid <= 0:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)
    return web.json_response(await sessiongen_api.submit(uid, value))


@routes.post("/sessiongen/cancel")
async def sessiongen_cancel(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    data = await _body(request)
    try:
        uid = int(data.get("uid") or 0)
    except (TypeError, ValueError):
        uid = 0
    if uid > 0:
        await sessiongen_api.cancel(uid)
    return web.json_response({"ok": True})


# ── Call-inspect resolver (runs HERE, where telethon/psutil + the media worker +
# the Telethon session all live) ────────────────────────────────────────────
# The management bot's /call_inspect calls this; running the resolver in the
# management bot's own container fails because the Python deps and the media
# worker are only in THIS container.
@routes.post("/call_inspect")
async def call_inspect(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    data = await _body(request)
    link = str(data.get("link") or "").strip()
    try:
        window = float(data.get("windowSec") or 2.0)
    except (TypeError, ValueError):
        window = 2.0
    window = max(0.0, min(10.0, window))
    if not link:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)

    # Autojoin so /call_inspect works by LINK from anywhere (incl. a private chat):
    # resolve the group from the link itself, silently join its call so the
    # ntgcalls media worker (and its UDP socket) exists, inspect, then leave if we
    # joined. The passed chat_id is only a fallback (and only if it's a group).
    target_chat_id = await _resolve_link_chatid(link)
    if target_chat_id is None:
        try:
            c = int(data.get("chat_id"))
            if c < 0:
                target_chat_id = c
        except (TypeError, ValueError):
            pass

    autojoin = bool(data.get("autojoin", True)) and target_chat_id is not None and target_chat_id < 0
    joined_here = False
    force_active = False
    join_note = "no_target" if target_chat_id is None else "resolved"
    if autojoin:
        try:
            status = await silent_call_join(target_chat_id, int(window) + 15)
            join_note = status
            if status in ("joined", "already"):
                # The assistant is in the call now → the media worker exists, so the
                # resolver can inspect the UDP path without a separate Telethon session.
                force_active = True
                joined_here = status == "joined"
                if joined_here:
                    await asyncio.sleep(1.5)  # let WebRTC open the UDP socket
        except Exception as e:  # noqa: BLE001
            join_note = f"join_failed:{type(e).__name__}"
            log.info("call_inspect autojoin failed for %s: %s", target_chat_id, e)

    import os as _os
    import sys as _sys

    script = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "assistant_ip_resolver.py")
    env = dict(_os.environ)
    # The call's UDP socket is owned by THIS process (py-tgcalls runs in-process),
    # so point the resolver's media-worker inspection at our own PID.
    env.setdefault("MEDIA_WORKER_PIDS", str(_os.getpid()))
    # Tell the resolver the call is live (we just joined) so it inspects the UDP
    # path directly, with no second Telethon session required.
    if force_active and target_chat_id is not None:
        env["FORCE_CALL_ACTIVE"] = "1"
        env["FORCE_CHAT_ID"] = str(target_chat_id)
    try:
        try:
            proc = await asyncio.create_subprocess_exec(
                _sys.executable, script, link, str(window),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
            )
        except Exception as e:  # noqa: BLE001
            return web.json_response({"ok": False, "error": f"spawn:{type(e).__name__}", "join": join_note})
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=window + 50)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            return web.json_response({"ok": False, "error": "timeout", "join": join_note})
        text = (out or b"").decode("utf-8", "replace").strip()
        if not text:
            errtxt = (err or b"").decode("utf-8", "replace").strip()
            # Log the tail of the traceback (where the actual exception line is), not
            # just the head, so failures are diagnosable from the service logs.
            log.warning("call_inspect resolver rc=%s stderr-tail: %s", proc.returncode, errtxt[-1500:])
            return web.json_response({"ok": False, "error": "no_output", "stderr": errtxt[-800:], "join": join_note})
        return web.json_response({"ok": True, "stdout": text, "join": join_note})
    finally:
        # If WE joined for this inspection, leave again — don't linger in the call.
        if joined_here:
            try:
                await calls.leave_call(int(target_chat_id))
            except Exception as e:  # noqa: BLE001
                log.info("call_inspect auto-leave failed for %s: %s", target_chat_id, e)


@routes.post("/play")
async def play(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    if not _ready:
        return web.json_response({"ok": False, "error": "starting"})
    data = await _body(request)
    chat_id, query = data.get("chat_id"), (data.get("query") or "").strip()
    if not chat_id or not query:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)
    chat_id = int(chat_id)

    # The call must already be open. /play must NEVER open (or close) a call —
    # doing so destroys a running one. If none is open, tell the user to open
    # one first, without searching or touching the queue.
    guard = await _require_open_call(chat_id)
    if guard is not None:
        return guard

    # Ignore a duplicate re-send of the same request (bot timed out and retried).
    now = time.monotonic()
    prev = _recent_play.get(chat_id)
    if prev and prev[0] == query and (now - prev[1]) < _DEDUP_S:
        log.info("duplicate /play for %s (%r) — ignoring re-send", chat_id, query)
        return web.json_response({"ok": True, "queued": False, "duplicate": True, "title": query})
    _recent_play[chat_id] = (query, now)
    if len(_recent_play) > 500:
        _recent_play.clear()

    track = await search(query)
    if not track or not track.get("url"):
        return web.json_response({"ok": False, "error": "not_found"})

    # Something already playing → enqueue. But only trust queue_manager if a
    # real call is live; otherwise _active is STALE (a drop that never fired
    # stream_end) and we must play now instead of enqueuing into the void.
    if qm.active(chat_id) and await _has_live_call(chat_id):
        pos = qm.enqueue(chat_id, track)
        return web.json_response({"ok": True, "queued": True, "position": pos, **_track_info(track)})

    if qm.active(chat_id):
        log.info("stale active track in %s with no live call — playing directly", chat_id)
        qm.clear(chat_id)

    qm.set_active(chat_id, track)
    try:
        await _play_now(chat_id, track)
    except Exception as e:
        qm.clear(chat_id)
        return web.json_response({"ok": False, "error": str(e)})
    return web.json_response({"ok": True, "queued": False, **_track_info(track)})


@routes.post("/playfile")
async def playfile(request: web.Request) -> web.Response:
    """Play a DIRECT audio URL (e.g. a Telegram voice/audio file link) with no
    search — used when a user replies «تشغيل» to a voice/audio message. Mirrors
    /play's enqueue-or-play logic but builds the track straight from the URL."""
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    if not _ready:
        return web.json_response({"ok": False, "error": "starting"})
    data = await _body(request)
    chat_id, url = data.get("chat_id"), (data.get("url") or "").strip()
    if not chat_id or not url:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)
    chat_id = int(chat_id)

    guard = await _require_open_call(chat_id)
    if guard is not None:
        return guard

    track = {
        "url": url,
        "title": (str(data.get("title") or "مقطع صوتي"))[:200],
        "duration": int(data.get("duration") or 0),
        "webpage": "",
        "thumb": "",
        "uploader": (str(data.get("uploader") or ""))[:120],
        "no_archive": True,  # a Telegram file is already stored — don't re-upload
    }

    if qm.active(chat_id) and await _has_live_call(chat_id):
        pos = qm.enqueue(chat_id, track)
        return web.json_response({"ok": True, "queued": True, "position": pos, **_track_info(track)})
    if qm.active(chat_id):
        qm.clear(chat_id)
    qm.set_active(chat_id, track)
    try:
        await _play_now(chat_id, track)
    except Exception as e:
        qm.clear(chat_id)
        return web.json_response({"ok": False, "error": str(e)})
    return web.json_response({"ok": True, "queued": False, **_track_info(track)})


@routes.post("/skip")
async def skip(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    chat_id = int((await _body(request)).get("chat_id") or 0)
    guard = await _require_open_call(chat_id)
    if guard is not None:
        return guard
    nxt = qm.next_track(chat_id)
    if not nxt:
        qm.clear(chat_id)
        try:
            await calls.leave_call(chat_id)
        except Exception:
            pass
        return web.json_response({"ok": True, "ended": True})
    try:
        await calls.play(chat_id, _audio(nxt["url"]))
        _spawn(_archive_bg(nxt))  # detached archive-on-play
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})
    return web.json_response({"ok": True, "ended": False, **_track_info(nxt)})


@routes.post("/pause")
async def pause(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    chat_id = int((await _body(request)).get("chat_id") or 0)
    guard = await _require_open_call(chat_id)
    if guard is not None:
        return guard
    try:
        await calls.pause(chat_id)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})


@routes.post("/resume")
async def resume(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    chat_id = int((await _body(request)).get("chat_id") or 0)
    guard = await _require_open_call(chat_id)
    if guard is not None:
        return guard
    try:
        await calls.resume(chat_id)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})


@routes.post("/stop")
async def stop(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    chat_id = int((await _body(request)).get("chat_id") or 0)
    qm.clear(chat_id)
    try:
        await calls.leave_call(chat_id)
    except Exception:
        pass
    try:
        await end_call(assistant, chat_id)
    except Exception:
        pass
    return web.json_response({"ok": True})


@routes.post("/members")
async def members(request: web.Request) -> web.Response:
    """Return the group's full member list via the ASSISTANT user account. A Bot
    API bot can't list members, but a real user account can — used for mention-all.
    The assistant must be a member of the group."""
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    chat_id = int((await _body(request)).get("chat_id") or 0)
    if not chat_id:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)
    out = []
    try:
        async for m in assistant.get_chat_members(chat_id):
            u = getattr(m, "user", None)
            if not u or getattr(u, "is_bot", False) or getattr(u, "is_deleted", False):
                continue
            out.append({"id": u.id, "name": (u.first_name or u.username or "عضو")})
            if len(out) >= 2000:  # safety cap for very large groups
                break
    except Exception as e:
        log.info("get_chat_members failed for %s: %s", chat_id, e)
        return web.json_response({"ok": False, "error": str(e)[:120]})
    return web.json_response({"ok": True, "members": out, "count": len(out)})


# --- Experiment: can a BOT (not the assistant) enumerate group members? ---
# A Pyrogram client logged in with the bot token, sharing the same API_ID/HASH.
# Created lazily on first use so it never affects normal streamer operation.
_bot_client: Optional[Client] = None
_bot_client_lock = asyncio.Lock()


async def _get_bot_client() -> Optional[Client]:
    global _bot_client
    if _bot_client is not None:
        return _bot_client
    async with _bot_client_lock:
        if _bot_client is not None:
            return _bot_client
        if not config.BOT_TOKEN:
            return None
        # no_updates=True is REQUIRED: without it this bot client would run its own
        # getUpdates loop and collide with the main bot's long polling (Telegram
        # kills one with a 409 "terminated by other getUpdates"). We only make API
        # calls here, never receive updates, so disable the updates dispatcher.
        c = Client(
            "botclient",
            api_id=config.API_ID,
            api_hash=config.API_HASH,
            bot_token=config.BOT_TOKEN,
            in_memory=True,
            no_updates=True,
        )
        await c.start()
        me = await c.get_me()
        log.info("bot MTProto client started: @%s (is_bot=%s)", me.username, me.is_bot)
        _bot_client = c
        return _bot_client


@routes.post("/members_bot")
async def members_bot(request: web.Request) -> web.Response:
    """List a group's members using the BOT token over MTProto
    (channels.getParticipants). The bot must be an admin of the group. Returns
    the full {id, name} list — this is what powers mention-all without needing an
    assistant account. On failure returns the exact exception name/message."""
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    chat_id = int((await _body(request)).get("chat_id") or 0)
    if not chat_id:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)
    try:
        client = await _get_bot_client()
    except Exception as e:
        return web.json_response({"ok": False, "error": f"login_failed: {type(e).__name__}: {e}"[:200]})
    if client is None:
        return web.json_response({"ok": False, "error": "no_bot_token"})
    out: list[dict] = []
    capped = False
    try:
        async for m in client.get_chat_members(chat_id):
            u = getattr(m, "user", None)
            if not u or getattr(u, "is_bot", False) or getattr(u, "is_deleted", False):
                continue
            out.append({"id": u.id, "name": (u.first_name or u.username or "عضو")})
            if len(out) >= 5000:  # safety cap for very large groups
                capped = True
                break
    except Exception as e:
        return web.json_response({"ok": False, "error": f"{type(e).__name__}: {e}"[:250]})
    return web.json_response({"ok": True, "members": out, "count": len(out), "capped": capped})


@routes.post("/join")
async def join(request: web.Request) -> web.Response:
    """Make the assistant join a group via its invite link, so it can then be
    promoted to admin and stream. Rate-limited to avoid a Telegram ban."""
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    if not _ready:
        return web.json_response({"ok": False, "error": "starting"})
    data = await _body(request)
    invite = (data.get("invite_link") or "").strip()
    if not invite:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)
    want_id = data.get("chat_id")

    global _last_join
    now = time.monotonic()
    if now - _last_join < _JOIN_COOLDOWN:
        return web.json_response({"ok": False, "error": "too_fast"})

    try:
        chat = await assistant.join_chat(invite)
        # Every outcome below actually reached Telegram's join path, so it
        # counts toward the anti-flood cooldown — but a bad/expired link (in
        # the except) never resolved and must NOT burn the user's minute.
        _last_join = time.monotonic()
        # Safety: the invite must be for the SAME group the command came from.
        # Otherwise a moderator could point the assistant at an unrelated group.
        joined_id = getattr(chat, "id", None)
        if want_id and joined_id is not None and joined_id != int(want_id):
            try:
                await assistant.leave_chat(joined_id)
            except Exception:
                pass
            return web.json_response({"ok": False, "error": "wrong_group"})
        return web.json_response({"ok": True, "assistant_id": _assistant_id})
    except Exception as e:
        name = type(e).__name__
        log.info("join failed (%s): %s", name, e)
        if name in ("InviteHashExpired", "InviteHashInvalid", "InviteHashEmpty"):
            # Invite never resolved — not a real join attempt, don't cool down.
            return web.json_response({"ok": False, "error": "bad_link"})
        _last_join = time.monotonic()
        if name == "UserAlreadyParticipant":
            return web.json_response({"ok": True, "already": True, "assistant_id": _assistant_id})
        if name in ("UserBannedInChannel", "ChannelBanned", "ChatWriteForbidden"):
            return web.json_response({"ok": False, "error": "banned"})
        if name == "FloodWait":
            seconds = getattr(e, "value", None) or getattr(e, "x", None) or 0
            return web.json_response({"ok": False, "error": "flood_wait", "seconds": int(seconds)})
        return web.json_response({"ok": False, "error": str(e)})


@routes.post("/startvc")
async def startvc(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    chat_id = int((await _body(request)).get("chat_id") or 0)
    # Fresh call → fresh queue. If a previous call was ended from Telegram directly
    # (not via /stopvc), its old active/queued tracks would otherwise linger and
    # new songs would wrongly queue behind a phantom "now playing".
    qm.clear(chat_id)
    _recent_play.pop(chat_id, None)
    try:
        await start_call(assistant, chat_id)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})


@routes.post("/stopvc")
async def stopvc(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    chat_id = int((await _body(request)).get("chat_id") or 0)
    qm.clear(chat_id)
    try:
        await calls.leave_call(chat_id)
    except Exception:
        pass
    try:
        ended = await end_call(assistant, chat_id)
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})
    return web.json_response({"ok": True, "ended": ended})


def _classify_participant(p, users: dict, admins: set, now: int) -> dict:
    """Turn one raw GroupCallParticipant into a scored dict.

    The score infers how likely this participant is the source of a
    call-disrupting flood. Telegram relays media through its SFU, so raw
    per-account UDP byte counts are NOT observable from a participant (confirmed:
    py-tgcalls/ntgcalls expose no inbound per-source stats). Instead the signal
    is the call SIGNALING: an instant/automated join, being unmuted AND actively
    transmitting (active_date), plus new/anonymous-account flags. Admins and the
    assistant are whitelisted (score -1) so they're never the hunted account."""
    peer = getattr(p, "peer", None)
    uid = getattr(peer, "user_id", None)
    date = int(getattr(p, "date", now) or now)
    joined_ago = max(0, now - date)
    ad = getattr(p, "active_date", None)
    active_ago = (now - int(ad)) if ad else None
    muted = bool(getattr(p, "muted", False))
    ssrc = int(getattr(p, "source", 0) or 0)
    volume = getattr(p, "volume", None)

    if uid is None:
        cid = getattr(peer, "channel_id", None)
        return {
            "id": int(cid) if cid else 0, "name": "قناة/مشارك مجهول", "username": None,
            "kind": "channel", "joined_ago": joined_ago, "active_ago": active_ago,
            "muted": muted, "ssrc": ssrc, "volume": volume, "is_admin": False,
            "is_assistant": False, "score": 2, "reasons": ["قناة/مجهول يبثّ بالكول"],
        }

    uid = int(uid)
    u = users.get(uid)
    name = (((getattr(u, "first_name", "") or "") + " " + (getattr(u, "last_name", "") or "")).strip()) if u else ""
    username = getattr(u, "username", None) if u else None
    if not name:
        name = username or "بلا اسم"
    is_assistant = (uid == _assistant_id)
    is_admin = uid in admins

    score = 0
    reasons = []
    if not muted:
        score += 3
        reasons.append("غير مكتوم")
    if active_ago is not None and active_ago <= 10:
        score += 3
        reasons.append("نشِط الآن (يبثّ)")
    if joined_ago <= 5:
        score += 4
        reasons.append("انضمام فوري (<5ث)")
    elif joined_ago <= 30:
        score += 2
        reasons.append("انضمّ حديثاً")
    if u is not None:
        if not username and not getattr(u, "photo", None):
            score += 1
            reasons.append("بلا يوزر/صورة")
        if getattr(u, "scam", False) or getattr(u, "fake", False):
            score += 2
            reasons.append("موسوم scam/fake")

    if is_assistant or is_admin:
        score = -1
        reasons = ["المساعد — مستثنى"] if is_assistant else ["مشرف — مستثنى"]

    return {
        "id": uid, "name": name[:64], "username": username, "kind": "user",
        "joined_ago": joined_ago, "active_ago": active_ago, "muted": muted,
        "ssrc": ssrc, "volume": volume, "is_admin": is_admin,
        "is_assistant": is_assistant, "score": score, "reasons": reasons,
    }


async def _fetch_call_admins(chat_id: int) -> set:
    """Admin user ids (whitelist). Best-effort — a failure only risks flagging an
    admin, never missing a real attacker."""
    admins: set = set()
    try:
        from pyrogram.enums import ChatMembersFilter
        async for m in assistant.get_chat_members(chat_id, filter=ChatMembersFilter.ADMINISTRATORS):
            if getattr(m, "user", None):
                admins.add(m.user.id)
    except Exception as e:  # noqa: BLE001
        log.info("call admin fetch failed for %s: %s", chat_id, e)
    return admins


async def _scan_call(chat_id: int):
    """Return (call, {count, entries}) for the live VC, or (None, error_str).

    Shared by /vcwatch (on-demand) and the /vcguard background monitor so both
    rank participants identically."""
    try:
        call = await _active_call(assistant, chat_id)
    except Exception as e:  # noqa: BLE001
        if _is_no_access(e):
            return (None, "not_member")
        return (None, str(e)[:160])
    if not call:
        return (None, "no_call")
    try:
        res = await assistant.invoke(
            GetGroupParticipants(call=call, ids=[], sources=[], offset="", limit=200)
        )
    except Exception as e:  # noqa: BLE001
        return (None, f"{type(e).__name__}: {e}"[:200])
    users = {u.id: u for u in getattr(res, "users", [])}
    admins = await _fetch_call_admins(chat_id)
    now = int(time.time())
    entries = [_classify_participant(p, users, admins, now) for p in getattr(res, "participants", [])]
    entries.sort(key=lambda x: x["score"], reverse=True)
    return (call, {"count": getattr(res, "count", len(entries)), "entries": entries})


@routes.post("/vcwatch")
async def vcwatch(request: web.Request) -> web.Response:
    """List the live voice-chat participants, ranked most-suspicious first.
    DETECTION ONLY — never mutes or kicks. The owner acts via /ban or /kick."""
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    if not _ready:
        return web.json_response({"ok": False, "error": "starting"})
    data = await _body(request)
    chat_id = int(data.get("chat_id") or 0)
    if not chat_id:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)
    call, scan = await _scan_call(chat_id)
    if call is None:
        return web.json_response({"ok": False, "error": scan})
    return web.json_response({
        "ok": True, "chat_id": chat_id,
        "count": scan["count"], "participants": scan["entries"],
    })


# --- Live voice-chat guard: a background watcher per chat ---------------------
# Continuously (every ~1.5s while a call is open) re-ranks participants and, the
# INSTANT an account matching the flood signature appears (recently joined +
# unmuted + actively transmitting, not an admin/assistant), alerts the owner —
# and, if automute is on, force-mutes it so the call doesn't drop. There is no
# per-account UDP byte count to read (the platform doesn't expose it), so "when
# the UDP spiked" is detected as "when that account's stream went active".
_guards: dict = {}  # chat_id -> {"task", "automute", "alerted": set, "since"}


def _is_live_threat(e: dict) -> bool:
    """The flood signature: a non-whitelisted account that JUST joined and is
    already unmuted and actively transmitting. Requiring the recent-join gate is
    what separates an attacker from a normal member who is simply talking."""
    return (
        e.get("score", -1) >= 0
        and e.get("kind") == "user"
        and not e.get("muted", False)
        and e.get("joined_ago", 9999) <= 45
        and e.get("active_ago") is not None
        and e["active_ago"] <= 15
    )


async def _mute_in_call(call, uid: int) -> bool:
    """Force-mute a participant in the group call (needs the assistant's
    manage-call right). This is the only lever that keeps the call alive — you
    cannot throttle another account's UDP. Returns True on success."""
    try:
        from pyrogram.raw.functions.phone import EditGroupCallParticipant
        peer = await assistant.resolve_peer(uid)
        await assistant.invoke(EditGroupCallParticipant(call=call, participant=peer, muted=True))
        return True
    except Exception as e:  # noqa: BLE001
        log.info("guard mute failed for %s: %s", uid, e)
        return False


async def _notify_guard(chat_id: int, payload: dict) -> None:
    """Push a guard event to the management bot (which messages the group/owner)."""
    if not config.BOT_CALLBACK_URL:
        return
    parts = urlsplit(config.BOT_CALLBACK_URL)
    url = f"{parts.scheme}://{parts.netloc}/vc/guard"
    try:
        async with aiohttp.ClientSession() as s:
            await s.post(
                url, json={"chat_id": chat_id, **payload},
                headers={"X-Token": config.STREAMER_TOKEN},
                timeout=aiohttp.ClientTimeout(total=10),
            )
    except Exception as e:  # noqa: BLE001
        log.info("guard notify failed for %s: %s", chat_id, e)


async def _vcguard_loop(chat_id: int, automute: bool) -> None:
    log.info("vcguard started for %s (automute=%s)", chat_id, automute)
    g = _guards.get(chat_id)
    if g is None:
        return
    try:
        while True:
            call, scan = await _scan_call(chat_id)
            if call is None:
                if scan == "no_call":
                    await _notify_guard(chat_id, {"event": "stopped", "reason": "انتهى الكول"})
                break
            for e in scan["entries"]:
                if e["id"] in g["alerted"]:
                    continue
                if _is_live_threat(e):
                    g["alerted"].add(e["id"])
                    muted = await _mute_in_call(call, e["id"]) if automute else False
                    await _notify_guard(chat_id, {
                        "event": "threat",
                        "account": {"id": e["id"], "name": e["name"], "username": e["username"]},
                        "joined_ago": e["joined_ago"], "reasons": e["reasons"], "muted": muted,
                    })
            await asyncio.sleep(1.5)
    except asyncio.CancelledError:
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("vcguard loop error for %s: %s", chat_id, e)
    finally:
        _guards.pop(chat_id, None)
        log.info("vcguard stopped for %s", chat_id)


@routes.post("/vcguard")
async def vcguard(request: web.Request) -> web.Response:
    """Start/stop the live voice-chat guard. Body: {chat_id, action, automute?}.
      action = "on"     → begin watching (requires an open call)
      action = "off"    → stop watching
      action = "status" → report whether it's running
    automute=True force-mutes a detected attacker (keeps the call alive);
    default False = detect + alert only."""
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    if not _ready:
        return web.json_response({"ok": False, "error": "starting"})
    data = await _body(request)
    chat_id = int(data.get("chat_id") or 0)
    action = str(data.get("action") or "status")
    automute = bool(data.get("automute", False))
    if not chat_id:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)

    g = _guards.get(chat_id)
    if action == "status":
        return web.json_response({"ok": True, "active": bool(g), "automute": bool(g and g["automute"])})
    if action == "off":
        if g and g.get("task"):
            g["task"].cancel()
        return web.json_response({"ok": True, "active": False})

    # action == "on": require a live call before arming.
    call, scan = await _scan_call(chat_id)
    if call is None:
        return web.json_response({"ok": False, "error": scan})
    if g and g.get("task") and not g["task"].done():
        g["automute"] = automute  # let it be toggled live
        return web.json_response({"ok": True, "active": True, "automute": automute, "already": True})
    entry = {"task": None, "automute": automute, "alerted": set(), "since": int(time.time())}
    _guards[chat_id] = entry
    entry["task"] = asyncio.ensure_future(_vcguard_loop(chat_id, automute))
    return web.json_response({"ok": True, "active": True, "automute": automute, "watching": scan["count"]})


@routes.post("/queue")
async def queue(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    chat_id = int((await _body(request)).get("chat_id") or 0)
    cur = qm.active(chat_id)
    return web.json_response({
        "ok": True,
        "active": _track_info(cur) if cur else None,
        "upcoming": [_track_info(t) for t in qm.upcoming(chat_id)],
    })


@routes.post("/clearqueue")
async def clearqueue(request: web.Request) -> web.Response:
    """Clear the UPCOMING queue but keep the current track playing."""
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    chat_id = int((await _body(request)).get("chat_id") or 0)
    removed = qm.clear_upcoming(chat_id)
    return web.json_response({"ok": True, "removed": removed})


@routes.post("/remove")
async def remove(request: web.Request) -> web.Response:
    """Remove a single upcoming track by its 1-based position."""
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    data = await _body(request)
    chat_id = int(data.get("chat_id") or 0)
    index = int(data.get("index") or 0)
    track = qm.remove(chat_id, index)
    if not track:
        return web.json_response({"ok": False, "error": "bad_index"})
    return web.json_response({"ok": True, **_track_info(track)})


@routes.post("/story")
async def story(request: web.Request) -> web.Response:
    """Download a Telegram STORY (which the Bot API cannot access) via the
    assistant user account, relay it into the archive storage channel, and
    return the message ref so the management bot can copy it to the requester.

    Body: {peer, story_id}. `peer` is a @username OR a numeric user id (used
    when the poster has no username but the story was shared, so the bot knows
    the id). Requires MUSIC_STORAGE_CHANNEL_ID (the bot is admin there, so it
    can copyMessage the result out)."""
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    if not _ready:
        return web.json_response({"ok": False, "error": "starting"})
    storage = config.MUSIC_STORAGE_CHANNEL_ID
    if not storage:
        return web.json_response({"ok": False, "error": "no_storage"})
    data = await _body(request)
    # Accept `peer` (username or numeric id); fall back to legacy `username`.
    raw = str(data.get("peer") or data.get("username") or "").strip().lstrip("@")
    peer: object = int(raw) if raw.lstrip("-").isdigit() else raw
    try:
        story_id = int(data.get("story_id") or 0)
    except (TypeError, ValueError):
        story_id = 0
    if not raw or story_id <= 0:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)
    return await _fetch_story(peer, story_id, storage)


async def _fetch_story(peer: object, story_id: int, storage: int) -> web.Response:
    import os
    import tempfile

    label = str(peer)

    # 1) Resolve the story via the user account (MTProto). A numeric peer needs
    #    the assistant to already know that user (common group / seen) — else
    #    Telegram raises PEER_ID_INVALID and we report it as "unseen".
    try:
        st = await assistant.get_stories(peer, story_id)
    except Exception as e:  # noqa: BLE001
        low = str(e).lower()
        if "not_occupied" in low or "username_invalid" in low or "peer_id_invalid" in low or "username_not" in low:
            return web.json_response({"ok": False, "error": "baduser"})
        if "forbidden" in low or "private" in low or "restricted" in low:
            return web.json_response({"ok": False, "error": "private"})
        log.info("get_stories failed for %s/%s: %s", label, story_id, e)
        return web.json_response({"ok": False, "error": "notfound", "detail": str(e)[:140]})
    if isinstance(st, list):
        st = st[0] if st else None
    if not st:
        return web.json_response({"ok": False, "error": "notfound"})

    # 2) Download its media to a temp file.
    try:
        path = await assistant.download_media(
            st, file_name=os.path.join(tempfile.gettempdir(), f"story_{label}_{story_id}")
        )
    except Exception as e:  # noqa: BLE001
        log.info("story download failed for %s/%s: %s", label, story_id, e)
        return web.json_response({"ok": False, "error": "failed", "detail": str(e)[:140]})
    if not path:
        return web.json_response({"ok": False, "error": "failed"})

    # 3) Relay it into the storage channel; the bot copies it out from there.
    is_video = bool(getattr(st, "video", None)) or "video" in str(getattr(st, "media", "")).lower()
    is_photo = bool(getattr(st, "photo", None)) or "photo" in str(getattr(st, "media", "")).lower()
    caption = f"📥 ستوري: {label}"
    try:
        if is_video:
            sent = await assistant.send_video(storage, path, caption=caption)
            kind = "video"
        elif is_photo:
            sent = await assistant.send_photo(storage, path, caption=caption)
            kind = "photo"
        else:
            sent = await assistant.send_document(storage, path, caption=caption)
            kind = "document"
    except Exception as e:  # noqa: BLE001
        log.info("story relay failed for %s/%s: %s", label, story_id, e)
        return web.json_response({"ok": False, "error": "failed", "detail": str(e)[:140]})
    finally:
        try:
            os.remove(path)
        except OSError:
            pass

    return web.json_response(
        {"ok": True, "storage_chat_id": sent.chat.id, "message_id": sent.id, "kind": kind}
    )


@routes.post("/ytdownload")
async def ytdownload(request: web.Request) -> web.Response:
    """Download a FULL YouTube video via yt-dlp (cookies + deno JS runtime), then
    upload it to Telegram through the assistant USER account (up to ~4GB, which a
    bot can't). Runs in the BACKGROUND so the long download never blocks the HTTP
    request or the voice loop; the bot is told the result via `callback`.

    Body: {url, quality?, chat_id, callback, cookies?}. `cookies` is a Netscape
    cookies.txt CONTENT (from a throwaway YouTube account). We write it, let
    yt-dlp refresh it in place, and return the refreshed copy in the callback so
    the bot can persist it — keeping the login alive instead of dying daily."""
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    if not _ready:
        return web.json_response({"ok": False, "error": "starting"})
    data = await _body(request)
    url = str(data.get("url") or "").strip()
    if not url:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)
    quality = str(data.get("quality") or "720").strip()
    chat_id = data.get("chat_id")
    callback = str(data.get("callback") or "").strip()
    cookies = data.get("cookies")
    asyncio.create_task(_run_ytdownload(url, quality, chat_id, callback, cookies))
    return web.json_response({"ok": True, "status": "started"})


async def _yt_notify(callback: str, payload: dict) -> None:
    if not callback:
        return
    try:
        async with aiohttp.ClientSession() as s:
            await s.post(
                callback, json=payload,
                headers={"X-Token": config.STREAMER_TOKEN},
                timeout=aiohttp.ClientTimeout(total=20),
            )
    except Exception as e:
        log.info("yt callback failed: %s", e)


async def _run_ytdownload(url, quality, chat_id, callback, cookies) -> None:
    import glob as _glob
    import os
    import shutil
    import sys
    import tempfile

    # IMPORTANT: write to real container disk, NOT /tmp. On Render /tmp is tmpfs
    # (RAM-backed), so a multi-GB download would fill the 512MB RAM and OOM the
    # box. /app/data is on the writable disk layer.
    base = os.getenv("YT_WORKDIR") or "/app/data"
    try:
        os.makedirs(base, exist_ok=True)
    except OSError:
        base = tempfile.gettempdir()
    workdir = tempfile.mkdtemp(prefix="ytdl_", dir=base)
    cookiefile = os.path.join(workdir, "cookies.txt")
    have_cookies = False
    if cookies:
        try:
            with open(cookiefile, "w", encoding="utf-8") as f:
                f.write(cookies)
            have_cookies = True
        except Exception as e:  # noqa: BLE001
            log.warning("yt: write cookies failed: %s", e)
    if not have_cookies:
        envck = os.getenv("YT_COOKIES") or ""
        if envck and os.path.exists(envck):
            try:
                shutil.copyfile(envck, cookiefile)
                have_cookies = True
            except OSError:
                pass

    if quality in ("best", "", None):
        fmt = "bv*+ba/b"
    else:
        fmt = f"bv*[height<={quality}]+ba/b[height<={quality}]/b"

    outtmpl = os.path.join(workdir, "%(title).150B [%(id)s].%(ext)s")
    cmd = [
        sys.executable, "-m", "yt_dlp", "-v", "--live-from-start",
        "-f", fmt, "--merge-output-format", "mp4", "--no-part", "--no-playlist",
        # Memory-frugal on the 512MB free box (bot+streamer already use ~400MB):
        # one fragment at a time, small HTTP chunks, tiny buffer — avoids the RAM
        # spike that OOM-killed the container mid-download.
        "--concurrent-fragments", "1",
        "--http-chunk-size", "10M",
        "--buffer-size", "16K",
        # Lightweight clients only (ios/android/tv_embedded): they don't trigger
        # the nsig JS challenge, so Deno (~150MB) is never spawned — the memory
        # hog that OOM'd the 512MB box. Listing several gives a fallback so that
        # if YouTube 403s one client from this IP, another can still serve the
        # formats. Heavy web clients are deliberately excluded (they'd need Deno
        # + a PO token, which don't fit in 512MB alongside the bot).
        "--extractor-args", "youtube:player_client=ios,android,tv_embedded",
        "-o", outtmpl,
    ]
    if shutil.which("deno"):
        cmd += ["--js-runtimes", "deno"]
    if have_cookies:
        cmd += ["--cookies", cookiefile]
    cmd.append(url)

    # Log the workdir's filesystem TYPE so we can see tmpfs (RAM-backed, bad) vs
    # a real disk (overlay/ext4). Decides whether the cache-drop below can help.
    try:
        import subprocess as _sp
        fsinfo = _sp.run(["df", "-hT", base], capture_output=True, text=True, timeout=5).stdout
        log.info("yt: workdir=%s fs: %s", base, " | ".join(fsinfo.splitlines()))
    except Exception:  # noqa: BLE001
        pass

    # Background: periodically flush + drop the download file's page cache. On a
    # real disk this keeps RAM flat (the 512MB box OOM'd because the growing
    # file's cache filled memory). No-op/ineffective if the fs is tmpfs.
    import threading
    _stop_cache = threading.Event()

    def _drop_cache() -> None:
        while not _stop_cache.is_set():
            try:
                os.sync()
                for entry in os.scandir(workdir):
                    if entry.is_file():
                        try:
                            fd = os.open(entry.path, os.O_RDONLY)
                            try:
                                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                            finally:
                                os.close(fd)
                        except OSError:
                            pass
            except Exception:  # noqa: BLE001
                pass
            _stop_cache.wait(3)

    _cache_thread = threading.Thread(target=_drop_cache, daemon=True)
    _cache_thread.start()

    log.info("yt: downloading %s (quality=%s, cookies=%s)", url, quality, have_cookies)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        out, _ = await proc.communicate()
        rc = proc.returncode
    except Exception as e:  # noqa: BLE001
        _stop_cache.set()
        log.warning("yt: subprocess failed: %s", e)
        await _yt_notify(callback, {"chat_id": chat_id, "ok": False, "error": "failed", "detail": str(e)[:300]})
        shutil.rmtree(workdir, ignore_errors=True)
        return
    finally:
        _stop_cache.set()

    full = (out or b"").decode("utf-8", "replace")
    tail = full[-2000:]
    media = [
        f for f in _glob.glob(os.path.join(workdir, "*"))
        if os.path.isfile(f) and os.path.basename(f) != "cookies.txt"
        and f.rsplit(".", 1)[-1].lower() in ("mp4", "mkv", "webm", "mov", "m4a", "ts")
    ]

    if rc != 0 or not media:
        # Pull the human-readable reason lines (yt-dlp prints ERROR:/WARNING: and
        # the playability status) so we can see WHY instead of just a traceback.
        reason_lines = [
            ln.strip() for ln in full.splitlines()
            if ln.strip().startswith(("ERROR:", "WARNING:")) or "playability" in ln.lower()
        ]
        reason = " | ".join(reason_lines[-4:]) or tail[-300:]
        low = (reason + " " + tail).lower()
        if "sign in to confirm" in low or "login_required" in low or "not a bot" in low:
            err = "botwall"
        elif "members-only" in low or "join this channel" in low or "private video" in low or "members on level" in low:
            err = "private"
        elif "this live event will begin" in low or "premiere" in low or "will begin in" in low or "starts in" in low:
            err = "notlive"
        elif "requested format is not available" in low:
            err = "format"
        elif "no space left" in low or "enospc" in low:
            err = "nospace"
        elif "video unavailable" in low or "removed" in low:
            err = "unavailable"
        else:
            err = "failed"
        log.info("yt: download failed (%s). reason: %s", err, reason[-600:])
        await _yt_notify(callback, {"chat_id": chat_id, "ok": False, "error": err, "detail": reason[-350:]})
        shutil.rmtree(workdir, ignore_errors=True)
        return

    # Upload via the assistant USER account (big-file capable).
    target_env = os.getenv("YT_TARGET_CHAT") or "me"
    target = int(target_env) if str(target_env).lstrip("-").isdigit() else target_env
    title = os.path.basename(media[0])
    try:
        for f in sorted(media):
            cap = os.path.basename(f)
            try:
                await assistant.send_video(target, f, caption=cap)
            except Exception:  # noqa: BLE001 — some containers reject as video; fall back
                await assistant.send_document(target, f, caption=cap, force_document=True)
    except Exception as e:  # noqa: BLE001
        log.warning("yt: upload failed: %s", e)
        await _yt_notify(callback, {"chat_id": chat_id, "ok": False, "error": "upload", "detail": str(e)[:300]})
        shutil.rmtree(workdir, ignore_errors=True)
        return

    # Read the refreshed cookies back so the bot can persist them (self-refresh).
    refreshed = None
    try:
        if os.path.exists(cookiefile):
            with open(cookiefile, encoding="utf-8") as f:
                refreshed = f.read()
    except OSError:
        pass

    log.info("yt: done → %s", title)
    await _yt_notify(callback, {"chat_id": chat_id, "ok": True, "title": title, "cookies": refreshed})
    shutil.rmtree(workdir, ignore_errors=True)


@routes.post("/import")
async def import_audio(request: web.Request) -> web.Response:
    """Bulk-import audio from a source channel into the archive storage channel.
    Runs in the background, slowly, and stops on the first FloodWait."""
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    if not _ready:
        return web.json_response({"ok": False, "error": "starting"})
    global _importing
    if _importing:
        return web.json_response({"ok": False, "error": "already_importing"})
    if not config.MUSIC_STORAGE_CHANNEL_ID:
        return web.json_response({"ok": False, "error": "no_storage_channel"})
    data = await _body(request)
    source = (data.get("source") or "").strip()
    limit = max(1, min(int(data.get("limit") or 50), IMPORT_MAX))
    notify_chat = data.get("notify_chat")
    if not source:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)
    _importing = True
    _spawn(_run_import(source, limit, config.MUSIC_STORAGE_CHANNEL_ID, notify_chat))
    return web.json_response({"ok": True, "started": True, "limit": limit})


@routes.post("/importstop")
async def import_stop(request: web.Request) -> web.Response:
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    global _import_stop
    _import_stop = True
    return web.json_response({"ok": True, "importing": _importing})


async def _notify_import(notify_chat, text: str) -> None:
    """Send import progress to the bot, which relays it to the owner."""
    if not notify_chat or not config.BOT_CALLBACK_URL:
        return
    parts = urlsplit(config.BOT_CALLBACK_URL)
    url = f"{parts.scheme}://{parts.netloc}/import/progress"
    try:
        async with aiohttp.ClientSession() as s:
            await s.post(
                url,
                json={"chat_id": notify_chat, "text": text},
                headers={"X-Token": config.STREAMER_TOKEN},
                timeout=aiohttp.ClientTimeout(total=10),
            )
    except Exception as e:
        log.info("import notify failed: %s", e)


_AUDIO_EXT = (".mp3", ".m4a", ".flac", ".wav", ".ogg", ".opus", ".aac", ".wma", ".alac", ".aif", ".aiff")


def _is_audio_msg(msg) -> bool:
    """Music channels often upload MP3s as documents, not native audio — treat
    an audio-mime / audio-extension document as a song too."""
    if getattr(msg, "audio", None):
        return True
    doc = getattr(msg, "document", None)
    if doc:
        mime = (getattr(doc, "mime_type", "") or "").lower()
        name = (getattr(doc, "file_name", "") or "").lower()
        if mime.startswith("audio/") or name.endswith(_AUDIO_EXT):
            return True
    return False


async def _run_import(source: str, limit: int, storage: int, notify_chat) -> None:
    global _importing, _import_stop
    copied = 0
    scanned = 0
    first_err = ""
    scan_cap = limit * 20  # don't crawl an entire huge channel
    try:
        try:
            await assistant.join_chat(source)
        except Exception as e:
            log.info("import join %s: %s", source, e)
        await _notify_import(notify_chat, f"📥 بدأ الاستيراد من {source} (حد {limit}).")
        seen = {"audio": 0, "document": 0, "video": 0, "voice": 0, "photo": 0, "other": 0}
        async for msg in assistant.get_chat_history(source):
            if _import_stop:
                await _notify_import(notify_chat, f"🛑 وقّفت الاستيراد عند {copied} أغنية.")
                return
            scanned += 1
            if scanned > scan_cap:
                break
            # Tally what we see so a "0 songs" result can explain itself.
            for kind in ("audio", "document", "video", "voice", "photo"):
                if getattr(msg, kind, None):
                    seen[kind] += 1
                    break
            else:
                seen["other"] += 1
            if not _is_audio_msg(msg):
                continue
            try:
                await msg.copy(storage)
                copied += 1
            except Exception as e:
                if type(e).__name__ == "FloodWait":
                    secs = getattr(e, "value", None) or getattr(e, "x", None) or 30
                    await _notify_import(notify_chat, f"⏸ FloodWait {secs}s — بوقف الاستيراد احتراماً له عند {copied}.")
                    return  # full stop on flood, per policy
                if not first_err:
                    first_err = f"{type(e).__name__}: {e}"
                log.info("import copy failed: %s", e)
                continue
            if copied >= limit:
                break
            if copied % 25 == 0:
                await _notify_import(notify_chat, f"📥 استوردت {copied} أغنية…")
            await asyncio.sleep(IMPORT_MIN_DELAY + random.random() * 2)  # 3–5s
        if copied:
            tail = ""
        elif first_err:
            # We found audio but every copy failed — surface the real reason.
            hint = ""
            up = first_err.upper()
            if "FORWARD" in up or "PROTECT" in up or "SAVE" in up:
                hint = "\n↳ القناة المصدر مانعة النسخ/الحفظ (Restrict Saving Content). لازم مصدر غير مقيّد."
            elif "PEER_ID_INVALID" in up or "CHANNEL_INVALID" in up or "WRITE_FORBIDDEN" in up or "BANNED" in up:
                hint = "\n↳ الحساب المساعد مش عضو/مخوّل بقناة الأرشيف. ضيفه عضو فيها وخليه يقدر ينشر."
            tail = f" وجدت {seen['audio']} صوت بس فشل النسخ.\nالخطأ: {first_err}{hint}"
        else:
            tail = (
                f" (فحصت {scanned} رسالة → صوت={seen['audio']}, ملفات={seen['document']}, "
                f"فيديو={seen['video']}, صوتيات={seen['voice']}, صور={seen['photo']}, غير ذلك={seen['other']})."
            )
        await _notify_import(notify_chat, f"✅ خلص الاستيراد: {copied} أغنية.{tail}")
    except Exception as e:
        log.warning("import error: %s", e)
        await _notify_import(notify_chat, f"⚠️ توقّف الاستيراد بخطأ عند {copied}: {e}")
    finally:
        _importing = False
        _import_stop = False


# Auto-advance: when a track ends, play the next queued one (or leave if empty).
# NOTE: pass an INSTANCE — stream_end() — not the class; the framework awaits it.
@calls.on_update(call_filters.stream_end())
async def _on_stream_end(_, update) -> None:
    chat_id = getattr(update, "chat_id", None)
    if chat_id is None:
        return
    nxt = qm.next_track(chat_id)
    if not nxt:
        try:
            await calls.leave_call(chat_id)
        except Exception:
            pass
        return
    try:
        # Use _play_now (retries + AlreadyJoined recovery + archive/liveness) rather
        # than a single calls.play, so a transient hiccup between tracks doesn't
        # lose the song and stall the whole queue.
        await _play_now(chat_id, nxt)
        log.info("auto-advanced in %s → %s", chat_id, nxt.get("title"))
        await _notify_now_playing(chat_id, nxt)
    except Exception as e:
        log.warning("auto-advance failed in %s: %s", chat_id, e)


async def _notify_now_playing(chat_id: int, track: dict) -> None:
    """Tell the management bot which track just auto-started, so it posts the
    now-playing card. Best-effort — never breaks playback if the bot is down."""
    if not config.BOT_CALLBACK_URL:
        return
    payload = {
        "chat_id": chat_id,
        "title": track.get("title"),
        "uploader": track.get("uploader", ""),
        "duration": track.get("duration", 0),
        "thumb": track.get("thumb", ""),
    }
    try:
        async with aiohttp.ClientSession() as s:
            await s.post(
                config.BOT_CALLBACK_URL,
                json=payload,
                headers={"X-Token": config.STREAMER_TOKEN},
                timeout=aiohttp.ClientTimeout(total=10),
            )
    except Exception as e:
        log.info("now-playing notify failed for %s: %s", chat_id, e)


def _udp_ok() -> bool:
    """Log whether outbound UDP works here (WebRTC needs it)."""
    try:
        from udptest import check
        return check()
    except Exception as e:
        log.warning("UDP check failed to run: %s", e)
        return False


# --- /call_lab : honest in-call network lab (admins only) ---------------------
# Joins the group's OPEN voice chat, streams a short tone, and during streaming
# measures REAL control-plane values (RTT to Telegram + jitter + local loop
# jitter + signaling-request loss). The call's media-path metrics (UDP/SRTP
# packet loss and bitrate) are NOT measurable from py-tgcalls/ntgcalls, so they
# are reported honestly as NOT_AVAILABLE — no invented/assumed numbers.
_CALL_LAB_TONE = "/tmp/call_lab_tone.wav"


def _ensure_tone() -> bool:
    if os.path.exists(_CALL_LAB_TONE):
        return True
    try:
        import subprocess
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=330:duration=70",
             "-filter:a", "volume=0.15", "-ar", "48000", "-ac", "2", _CALL_LAB_TONE],
            check=True, capture_output=True, timeout=30,
        )
        return os.path.exists(_CALL_LAB_TONE)
    except Exception as e:  # noqa: BLE001
        log.warning("call_lab tone generation failed: %s", e)
        return False


def _rfc_jitter(vals: list) -> float:
    j = 0.0
    for a, b in zip(vals, vals[1:]):
        j += (abs(b - a) - j) / 16.0
    return j


@assistant.on_message(filters.command("call_lab") & filters.group)
async def call_lab_handler(_, message) -> None:
    chat_id = message.chat.id
    uid = message.from_user.id if message.from_user else 0
    # Admins only (prevents random members from making the assistant join/leave).
    try:
        from pyrogram.enums import ChatMemberStatus
        m = await assistant.get_chat_member(chat_id, uid)
        if m.status not in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR):
            return
    except Exception:  # noqa: BLE001
        return

    parts = (message.text or "").split()
    duration = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 15
    duration = max(5, min(60, duration))

    status = await message.reply_text(
        "🎙️ <b>مختبر مكالمة تيليجرام الحي (call_lab)</b>\n"
        f"• القروب: <code>{chat_id}</code> | المدة: <code>{duration}s</code>\n"
        "• جارٍ الربط بالمكالمة وتجهيز القياس…",
        parse_mode=ParseMode.HTML,
    )

    if not _ensure_tone():
        await status.edit_text("❌ تعذّر تجهيز ملف الصوت (ffmpeg).")
        return

    try:
        await calls.play(chat_id, _audio(_CALL_LAB_TONE))
    except Exception as e:  # noqa: BLE001
        await status.edit_text(
            "❌ تعذّر الانضمام للمكالمة — تأكد أنها <b>مفتوحة</b> (شغّلها عبر /vcstart):\n"
            f"<code>{type(e).__name__}: {e}</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    rtts: list = []
    loop_iv: list = []
    failed = 0
    t0 = time.perf_counter()
    last = t0
    last_edit = 0.0
    ticks = 0

    while (time.perf_counter() - t0) < duration:
        ts = time.perf_counter()
        try:
            await assistant.get_me()
            rtts.append((time.perf_counter() - ts) * 1000.0)
        except Exception:  # noqa: BLE001
            failed += 1
        now = time.perf_counter()
        loop_iv.append((now - last) * 1000.0)
        last = now
        ticks += 1
        if now - last_edit >= 2.0:
            avg = statistics.mean(rtts) if rtts else 0.0
            jit = _rfc_jitter(rtts)
            try:
                await status.edit_text(
                    f"📡 <b>قياس مباشر داخل المكالمة</b> ({now - t0:.0f}/{duration}s)\n"
                    f"• زمن استجابة التحكّم (Control-plane RTT): <code>{avg:.1f} ms</code>\n"
                    f"• تذبذب (RFC 3550): <code>{jit:.2f} ms</code>\n"
                    "• مقاييس صوت المكالمة (UDP/SRTP): <code>NOT_AVAILABLE</code>",
                    parse_mode=ParseMode.HTML,
                )
                last_edit = now
            except Exception:  # noqa: BLE001
                pass
        await asyncio.sleep(0.25)

    try:
        await calls.leave_call(chat_id)
    except Exception:  # noqa: BLE001
        pass

    total = time.perf_counter() - t0
    avg = statistics.mean(rtts) if rtts else 0.0
    mn = min(rtts) if rtts else 0.0
    mx = max(rtts) if rtts else 0.0
    net_jit = _rfc_jitter(rtts)
    sched_jit = statistics.stdev(loop_iv) if len(loop_iv) > 1 else 0.0
    sig_loss = failed / max(ticks, 1) * 100.0

    await status.edit_text(
        "✅ <b>تقرير مختبر مكالمة تيليجرام (قياس صادق)</b>\n\n"
        "• الحالة: انضمّ المساعد وبثّ داخل مكالمة القروب فعلياً\n"
        f"• المدة: <code>{total:.1f} s</code>\n\n"
        "<b>— طبقة التحكّم/الإشارة (حقيقية، لكنها ليست مسار الصوت) —</b>\n"
        f"• Control-plane RTT: <code>{avg:.1f} ms</code> (أدنى <code>{mn:.1f}</code> / أقصى <code>{mx:.1f}</code>)\n"
        f"• Network Jitter (RFC 3550): <code>{net_jit:.2f} ms</code>\n"
        f"• Local Loop Jitter: <code>{sched_jit:.2f} ms</code>\n"
        f"• Signaling Request Loss (فشل طلبات تحكّم): <code>{sig_loss:.2f}%</code>\n\n"
        "<b>— مقاييس مسار صوت المكالمة (UDP/SRTP) —</b>\n"
        "• Packet Loss: <code>NOT_AVAILABLE</code> (غير مكشوف في py-tgcalls/ntgcalls)\n"
        "• SRTP Bitrate: <code>NOT_AVAILABLE</code> (يحتاج التقاط حزم خارج الحاوية)\n\n"
        "📌 <i>للتقرير: الصوت يُنقل عبر UDP/SRTP لخوادم تيليجرام الوسيطة. القيم أعلاه "
        "من طبقة التحكّم وتوقيت العملية — ومقاييس مسار الصوت تُعرض NOT_AVAILABLE بأمانة "
        "لأنها غير مكشوفة في هذه الطبقة (تُقاس بالتقاط حزم خارجي فقط).</i>",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


# --- /vcjoin : fast, silent join of an active group call (admins only) --------
# The CORRECT way to "join a call" in this stack: PyTgCalls (calls.play), which
# generates the real WebRTC params and spawns the ntgcalls media worker — the
# same worker whose UDP sockets /call_inspect inspects. A raw MTProto
# JoinGroupCall with empty params does NOT carry media and spawns no worker, so
# it is useless here and clashes with the Pyrogram+PyTgCalls session.
#
# It streams SILENCE (not an audible tone), so a real group hears nothing, then
# leaves automatically when the silence ends (stream_end → leave_call, since the
# queue is empty). Bounded duration keeps a user account from lingering in calls,
# which is what gets accounts flagged.
_VC_SILENCE = "/tmp/vc_silence.ogg"


def _ensure_silence(duration: int) -> bool:
    """Generate a tiny silent Opus file of the given length (regenerated per call
    so the duration is exact). Opus keeps silence to a few KB regardless of length."""
    try:
        import subprocess
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
             "-t", str(int(duration)), "-c:a", "libopus", "-b:a", "8k", _VC_SILENCE],
            check=True, capture_output=True, timeout=30,
        )
        return os.path.exists(_VC_SILENCE)
    except Exception as e:  # noqa: BLE001
        log.warning("vcjoin silence generation failed: %s", e)
        return False


async def _resolve_link_chatid(link: str) -> Optional[int]:
    """Resolve a Telegram GROUP/channel link to its chat_id via the assistant
    (Pyrogram), so /call_inspect works from a private chat by link alone.

    Handles t.me/c/<id>, public t.me/<username>, and t.me/+<hash> /joinchat/<hash>
    (the latter only if the assistant is already a member). Returns None if it
    can't resolve or the assistant has no access."""
    import re as _re

    s = (link or "").strip()
    m = _re.search(r"t\.me/c/(\d+)", s)
    if m:
        return int(f"-100{m.group(1)}")
    # Invite or public — Pyrogram get_chat accepts an invite link or a username.
    m = _re.search(r"t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]{4,})", s)
    ref: Optional[str] = None
    if m:
        ref = s  # pass the full invite link
    else:
        m = _re.search(r"t\.me/([A-Za-z][A-Za-z0-9_]{3,})", s)
        if m:
            ref = m.group(1)
    if not ref:
        return None
    try:
        chat = await assistant.get_chat(ref)
        return int(getattr(chat, "id", 0)) or None
    except Exception as e:  # noqa: BLE001
        log.info("resolve link %s failed: %s", s, type(e).__name__)
        return None


async def silent_call_join(chat_id: int, duration: int) -> str:
    """Join the active group call silently via PyTgCalls, for at most `duration`s.

    Shared by /calljoin and /call_inspect's autojoin. Returns a status string:
      "already"  → the assistant is already in this call (no action)
      "too_fast" → anti-flood cooldown still active
      "joined"   → joined now (caller may later leave, or let it auto-expire)
    Raises on a real join failure (closed call, missing rights, …)."""
    if await _has_live_call(chat_id):
        return "already"

    global _last_join
    now = time.monotonic()
    if now - _last_join < _JOIN_COOLDOWN:
        return "too_fast"

    if not _ensure_silence(duration):
        raise RuntimeError("silence_gen_failed")

    # Fail fast: if the voice chat is closed/unjoinable, calls.play can hang.
    # Cap it so /call_inspect returns quickly instead of timing out.
    await asyncio.wait_for(calls.play(chat_id, _audio(_VC_SILENCE)), timeout=15)
    _last_join = time.monotonic()
    return "joined"


@assistant.on_message(filters.command("calljoin") & filters.group)
async def calljoin_handler(_, message) -> None:
    # NOTE: named /calljoin (join the voice CALL), distinct from the management
    # bot's /vcjoin (join the GROUP via invite link) — different action, no clash.
    chat_id = message.chat.id
    uid = message.from_user.id if message.from_user else 0
    # Admins only — same gate as /call_lab, so random members can't make the
    # assistant hop into calls.
    try:
        from pyrogram.enums import ChatMemberStatus
        m = await assistant.get_chat_member(chat_id, uid)
        if m.status not in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR):
            return
    except Exception:  # noqa: BLE001
        return

    parts = (message.text or "").split()
    duration = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 60
    duration = max(5, min(300, duration))

    try:
        result = await silent_call_join(chat_id, duration)
    except Exception as e:  # noqa: BLE001
        await message.reply_text(
            "❌ تعذّر الانضمام — تأكد أن المكالمة <b>مفتوحة</b> (شغّلها عبر /vcstart):\n"
            f"<code>{type(e).__name__}: {e}</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    if result == "already":
        await message.reply_text("ℹ️ المساعد أصلاً داخل مكالمة هذا القروب.")
    elif result == "too_fast":
        wait = int(_JOIN_COOLDOWN - (time.monotonic() - _last_join))
        await message.reply_text(f"⏳ انتظر {max(wait, 1)}s قبل محاولة انضمام جديدة (حماية من الحظر).")
    else:
        await message.reply_text(
            f"✅ انضم المساعد للمكالمة بصمت لمدة <code>{duration}s</code> ثم يخرج تلقائياً.\n"
            "الآن شغّل <code>/call_inspect</code> من بوت الإدارة والمحرّك شغّال.",
            parse_mode=ParseMode.HTML,
        )


async def _serve() -> None:
    # WebRTC needs outbound UDP; log at boot so any host's logs reveal instantly
    # whether it will work here.
    log.info("Checking outbound UDP (needed for WebRTC voice)…")
    _udp_ok()

    # Start the HTTP control API FIRST so /health and /play (search) work even
    # if the assistant can't connect — search is independent of the session, and
    # this avoids a crash loop when the session is temporarily invalid.
    app = web.Application()
    app.add_routes(routes)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", config.PORT)
    await site.start()
    log.info("HTTP control API listening on 0.0.0.0:%s", config.PORT)

    # Wait a bit so any previous deployment fully shuts down before we connect
    # the assistant — avoids two instances briefly sharing the session on a
    # redeploy (Telegram kills that with AUTH_KEY_DUPLICATED).
    if config.START_DELAY > 0:
        log.info("waiting %ss before connecting the assistant (redeploy safety)…", config.START_DELAY)
        await asyncio.sleep(config.START_DELAY)

    # Connect the assistant + PyTgCalls (needed for actual playback). Do NOT
    # crash the whole service if this fails — keep serving so search still works
    # and the session can be fixed without the container crash-looping.
    asyncio.create_task(_connect_assistant_with_retry())

    await asyncio.Event().wait()  # serve forever


async def _connect_assistant_with_retry() -> None:
    """Connect the assistant with retries. On a redeploy the previous instance
    may still hold the Telegram session for a few seconds, so the first attempt
    often fails with AUTH_KEY_DUPLICATED — we retry (with backoff) until the old
    instance releases it, instead of giving up and leaving the service unusable.

    `_ready` (which gates uploads/downloads) is set as soon as the USER client is
    up; PyTgCalls (voice only) is started best-effort afterward, so a voice-stack
    hiccup never blocks the video-download/upload feature."""
    global _ready, _assistant_id
    delay = 8
    for attempt in range(1, 16):
        try:
            await assistant.start()
            me = await assistant.get_me()
            _assistant_id = me.id
            _ready = True
            log.info("Streamer up. Assistant: %s (id %s).", me.first_name, me.id)
            try:
                await calls.start()
                log.info("PyTgCalls started (voice enabled).")
            except Exception as e:  # noqa: BLE001 — voice optional; uploads still work
                log.warning("PyTgCalls failed to start (voice disabled): %s", e)
            return
        except Exception as e:  # noqa: BLE001
            log.error("assistant connect attempt %d/15 failed: %s", attempt, e)
            try:
                await assistant.disconnect()
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
    log.error("assistant could not connect after retries — session may be revoked; regenerate SESSION_STRING.")


def _setup_cookies() -> None:
    """If YT_COOKIES_CONTENT is set (a Netscape cookies.txt), write it to a file
    and point yt-dlp at it. Cookies let YouTube work from a datacenter IP."""
    import os as _os
    content = _os.getenv("YT_COOKIES_CONTENT")
    if not content:
        return
    path = "/tmp/yt_cookies.txt"
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        _os.environ["YT_COOKIES"] = path
        log.info("YouTube cookies loaded (%d bytes).", len(content))
    except Exception as e:
        log.warning("failed to write cookies file: %s", e)


def main() -> None:
    config.validate()
    _setup_cookies()
    loop = asyncio.get_event_loop()
    loop.run_until_complete(_serve())


if __name__ == "__main__":
    main()
