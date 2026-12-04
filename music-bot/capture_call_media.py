"""
Capture the REMOTE media endpoint of a Telegram group call (packet capture).

This is the only thing that can fill CALL_MEDIA_IP, and it needs raw packet
capture (root), which Render does not grant — so it runs on GitHub Actions.

What it does, honestly:
  1. Logs in the assistant (Pyrogram) and joins the target group's active call
     via PyTgCalls, streaming SILENCE.
  2. While joined, sniffs UDP for a short window (scapy, needs root).
  3. Reports the destination IP:port that matches Telegram's media CIDRs and
     received the most packets — that is the call's media server endpoint.

IMPORTANT: in a GROUP call the remote endpoint is a TELEGRAM SERVER (SFU), never
a participant's address. Nothing here reveals any user's IP. If nothing is
captured, the result is NOT_AVAILABLE — no value is ever invented.

Env: API_ID, API_HASH, SESSION_STRING (Pyrogram). Args: <target_link> [window_sec].
Run as root (sudo) so scapy can capture.
"""
import asyncio
import ipaddress
import json
import os
import re
import subprocess
import sys
import statistics
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# Telegram media/data-center CIDR ranges (same set the resolver uses).
_TELEGRAM_CIDRS = tuple(
    ipaddress.ip_network(c)
    for c in (
        "91.105.192.0/23", "91.108.4.0/22", "91.108.8.0/22", "91.108.12.0/22",
        "91.108.16.0/22", "91.108.20.0/22", "91.108.56.0/22", "149.154.160.0/20",
        "185.76.151.0/24", "2001:67c:4e8::/48", "2001:b28:f23c::/48",
        "2001:b28:f23d::/48", "2001:b28:f23f::/48", "2a0a:f280::/32",
    )
)


def _match_tg_cidr(ip_str: str) -> Optional[str]:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return None
    for net in _TELEGRAM_CIDRS:
        if ip.version == net.version and ip in net:
            return str(net)
    return None


def _emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def _ensure_silence(path: str = "/tmp/cap_silence.ogg") -> Optional[str]:
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
             "-t", "600", "-c:a", "libopus", "-b:a", "8k", path],
            check=True, capture_output=True, timeout=30,
        )
        return path if os.path.exists(path) else None
    except Exception:
        return None


def _resolve_ref(link: str) -> str:
    s = (link or "").strip()
    m = re.search(r"t\.me/c/(\d+)", s)
    if m:
        return f"-100{m.group(1)}"
    m = re.search(r"t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]{4,})", s)
    if m:
        return s  # full invite link — Pyrogram get_chat accepts it
    m = re.search(r"t\.me/([A-Za-z][A-Za-z0-9_]{3,})", s)
    if m:
        return m.group(1)
    return s


async def run(target: str, window: float) -> dict:
    ts = _utc_now_iso()
    # Read either plain or TG_-prefixed names (session must be PYROGRAM — do NOT
    # fall back to TG_STRING_SESSION, which is a Telethon string).
    api_id = (os.environ.get("API_ID") or os.environ.get("TG_API_ID") or "").strip()
    api_hash = (os.environ.get("API_HASH") or os.environ.get("TG_API_HASH") or "").strip()
    # Prefer SESSION_STRING1 — a SEPARATE login of the same account dedicated to
    # capture, so it never collides with the streamer's live SESSION_STRING
    # (AUTH_KEY_DUPLICATED). Fall back to SESSION_STRING only if that's all there is.
    session = (os.environ.get("SESSION_STRING1") or os.environ.get("SESSION_STRING") or "").strip()
    if not api_id.isdigit() or not api_hash or not session:
        return {"timestamp": ts, "ok": False, "error": "MISSING_PYROGRAM_CREDENTIALS",
                "note": "املأ الأسرار الناقصة على GitHub (api_id/api_hash من TG_* أو API_*؛ session من SESSION_STRING)",
                "have": {"api_id": bool(api_id), "api_hash": bool(api_hash), "session": bool(session)},
                "CALL_MEDIA_IP": "NOT_AVAILABLE"}

    try:
        from pyrogram import Client
        from pytgcalls import PyTgCalls
        from pytgcalls.types import MediaStream
    except Exception as e:  # noqa: BLE001
        return {"timestamp": ts, "ok": False, "error": f"IMPORT:{type(e).__name__}",
                "note": str(e), "CALL_MEDIA_IP": "NOT_AVAILABLE"}

    try:
        from scapy.all import AsyncSniffer, IP, IPv6, UDP  # type: ignore
    except Exception as e:  # noqa: BLE001
        return {"timestamp": ts, "ok": False, "error": f"SCAPY_IMPORT:{type(e).__name__}",
                "note": "scapy غير متوفر — لا يمكن التقاط الحزم", "CALL_MEDIA_IP": "NOT_AVAILABLE"}

    dst_counter: Counter = Counter()
    # Incoming media (packets FROM a Telegram server TO us) — these are what we
    # actually RECEIVE, so their arrival times and sizes give REAL measurements
    # of this call's media as seen by the capture account.
    incoming_times: List[float] = []
    incoming_bytes = [0]

    def _on_pkt(pkt) -> None:
        try:
            if UDP not in pkt:
                return
            if IP in pkt:
                src, dst = pkt[IP].src, pkt[IP].dst
            elif IPv6 in pkt:
                src, dst = pkt[IPv6].src, pkt[IPv6].dst
            else:
                return
            if _match_tg_cidr(dst):  # outgoing → identifies the media server endpoint
                dst_counter[(dst, int(pkt[UDP].dport))] += 1
            if _match_tg_cidr(src):  # incoming media from the server
                incoming_times.append(float(pkt.time))
                incoming_bytes[0] += int(len(pkt))
        except Exception:
            pass

    silence = _ensure_silence()
    if not silence:
        return {"timestamp": ts, "ok": False, "error": "SILENCE_GEN_FAILED",
                "note": "تعذّر توليد ملف صامت (ffmpeg)", "CALL_MEDIA_IP": "NOT_AVAILABLE"}

    app = Client("cap", api_id=int(api_id), api_hash=api_hash, session_string=session, in_memory=True)
    calls = PyTgCalls(app)
    sniffer = AsyncSniffer(filter="udp", prn=_on_pkt, store=False)

    joined = False
    chat_id = None
    try:
        await app.start()
        chat = await app.get_chat(_resolve_ref(target))
        chat_id = int(getattr(chat, "id", 0))
        await calls.start()
        sniffer.start()
        try:
            # Fail fast if the call is closed/unjoinable instead of hanging.
            await asyncio.wait_for(
                calls.play(chat_id, MediaStream(silence, video_flags=MediaStream.Flags.IGNORE)),
                timeout=20,
            )
            joined = True
        except Exception as e:  # noqa: BLE001
            sniffer.stop()
            return {"timestamp": ts, "ok": False, "error": f"JOIN_FAILED:{type(e).__name__}",
                    "note": "تعذّر الانضمام — تأكد أن الكول مفتوح والمساعد عضو",
                    "detail": str(e)[:200], "CALL_MEDIA_IP": "NOT_AVAILABLE"}
        await asyncio.sleep(max(2.0, min(float(window), 30.0)))
    finally:
        try:
            sniffer.stop()
        except Exception:
            pass
        try:
            if joined and chat_id is not None:
                await calls.leave_call(chat_id)
        except Exception:
            pass
        try:
            await app.stop()
        except Exception:
            pass

    # Real measurements of the RECEIVED media stream (capture account ← TG server).
    def _incoming_metrics() -> Dict[str, Any]:
        n = len(incoming_times)
        if n < 2:
            return {"incoming_packets": n, "incoming_bitrate_kbps": "NOT_AVAILABLE",
                    "incoming_jitter_ms": "NOT_AVAILABLE", "incoming_pps": "NOT_AVAILABLE"}
        times = sorted(incoming_times)
        span = max(times[-1] - times[0], 1e-6)
        deltas = [(times[i] - times[i - 1]) * 1000.0 for i in range(1, n)]  # ms
        try:
            jitter = round(statistics.pstdev(deltas), 3) if len(deltas) > 1 else "NOT_AVAILABLE"
        except Exception:
            jitter = "NOT_AVAILABLE"
        return {
            "incoming_packets": n,
            "incoming_bitrate_kbps": round((incoming_bytes[0] * 8.0) / span / 1000.0, 2),
            "incoming_jitter_ms": jitter,
            "incoming_pps": round(n / span, 1),
            "measured_span_sec": round(span, 2),
        }

    metrics = _incoming_metrics()

    if not dst_counter and len(incoming_times) == 0:
        return {
            "timestamp": ts, "ok": True, "chat_id": chat_id,
            "packets_matched": 0, "CALL_MEDIA_IP": "NOT_AVAILABLE",
            "endpoint_kind": "NOT_AVAILABLE", **metrics,
            "note": "لم تُلتقط أي حزمة UDP على نطاقات تيليجرام خلال النافذة",
        }

    if dst_counter:
        (top_ip, top_port), _ = dst_counter.most_common(1)[0]
        endpoint = f"{top_ip}:{top_port}"
        cidr = _match_tg_cidr(top_ip)
    else:
        endpoint, cidr = "NOT_AVAILABLE", "NOT_AVAILABLE"

    return {
        "timestamp": ts, "ok": True, "chat_id": chat_id,
        "packets_matched": int(sum(dst_counter.values())) + len(incoming_times),
        "CALL_MEDIA_IP": endpoint,
        "endpoint_kind": "TELEGRAM_MEDIA_SERVER" if endpoint != "NOT_AVAILABLE" else "NOT_AVAILABLE",
        "telegram_cidr": cidr,
        **metrics,
        # Honest: real per-participant audio loss is NOT measurable (encrypted
        # transport, no readable sequence numbers) — never fabricated.
        "real_media_packet_loss": "NOT_AVAILABLE",
        "note": (
            "قياسات حقيقية من كولك (استقبال حساب الالتقاط من سيرفر تيليجرام). "
            "العنوان سيرفر SFU وليس مشاركاً؛ فقد صوت المشاركين غير قابل للقياس (مشفّر)."
        ),
    }


if __name__ == "__main__":
    if len(sys.argv) < 2:
        _emit({"ok": False, "error": "MISSING_TARGET", "CALL_MEDIA_IP": "NOT_AVAILABLE"})
        raise SystemExit(1)
    win = float(sys.argv[2]) if len(sys.argv) >= 3 and re.match(r"^\d+(\.\d+)?$", sys.argv[2]) else 8.0
    result = asyncio.run(run(sys.argv[1], win))
    payload = json.dumps(result, ensure_ascii=False)
    # Write the result to a file directly so it's CLEAN JSON — piping stdout to a
    # file also captures py-tgcalls' startup prints and corrupts the payload.
    result_file = os.environ.get("RESULT_FILE")
    if result_file:
        try:
            with open(result_file, "w", encoding="utf-8") as f:
                f.write(payload)
        except Exception:
            pass
    print(payload)
