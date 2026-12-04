import asyncio
import ipaddress
import json
import logging
import math
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from ntgcalls_stats_adapter import NTgCallsStatsAdapter

try:
    import psutil  # type: ignore
except ImportError:
    psutil = None

try:
    from telethon import TelegramClient
    from telethon.errors import FloodWaitError, RPCError, SessionPasswordNeededError, UserDeactivatedError
    from telethon.sessions import StringSession
    from telethon.tl.functions.channels import GetFullChannelRequest
    from telethon.tl.functions.messages import CheckChatInviteRequest, GetFullChatRequest, ImportChatInviteRequest
    from telethon.tl.functions.phone import GetGroupCallRequest
    from telethon.tl.types import Channel, Chat, GroupCall, GroupCallDiscarded, InputChannel, InputGroupCall

    TELETHON_AVAILABLE = True
except ImportError:
    TELETHON_AVAILABLE = False

    class _Missing(Exception):
        pass

    FloodWaitError = RPCError = SessionPasswordNeededError = UserDeactivatedError = _Missing


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)sZ [%(levelname)s] %(name)s - %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
    stream=sys.stderr,
)
logger = logging.getLogger("tg_media_lab")

TELEGRAM_CIDR_NETWORKS: Tuple[ipaddress._BaseNetwork, ...] = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "91.105.192.0/23",
        "91.108.4.0/22",
        "91.108.8.0/22",
        "91.108.12.0/22",
        "91.108.16.0/22",
        "91.108.20.0/22",
        "91.108.56.0/22",
        "149.154.160.0/20",
        "185.76.151.0/24",
        "2001:67c:4e8::/48",
        "2001:b28:f23c::/48",
        "2001:b28:f23d::/48",
        "2001:b28:f23f::/48",
        "2a0a:f280::/32",
    )
)

CHANNEL_MSG_LINK_RE = re.compile(
    r"^https?://(?:t\.me|telegram\.me)/c/(\d+)(?:/(\d+))?(?:[/?#].*)?$",
    re.IGNORECASE,
)
INVITE_PLUS_LINK_RE = re.compile(
    r"^https?://(?:t\.me|telegram\.me)/\+([A-Za-z0-9_-]{4,})(?:[/?#].*)?$",
    re.IGNORECASE,
)
INVITE_JOINCHAT_LINK_RE = re.compile(
    r"^https?://(?:t\.me|telegram\.me)/joinchat/([A-Za-z0-9_-]{4,})(?:[/?#].*)?$",
    re.IGNORECASE,
)
PUBLIC_LINK_RE = re.compile(
    r"^https?://(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,})(?:/(\d+))?(?:[/?#].*)?$",
    re.IGNORECASE,
)


MAX_WINDOW_SEC = 10.0


def parse_window_sec(raw_window: Any, default: float = 2.0) -> Tuple[bool, float]:
    if raw_window is None or str(raw_window).strip() == "":
        return True, default
    try:
        val = float(raw_window)
    except (TypeError, ValueError):
        return False, default
    if not math.isfinite(val) or val <= 0 or val > MAX_WINDOW_SEC:
        return False, default
    return True, val


def parse_telegram_link(link: str) -> Dict[str, Any]:
    cleaned = (link or "").strip()
    if not cleaned:
        return {"valid": False, "reason": "EMPTY_LINK"}

    m = CHANNEL_MSG_LINK_RE.match(cleaned)
    if m:
        raw_id = int(m.group(1))
        msg_id = int(m.group(2)) if m.group(2) else None
        return {
            "valid": True,
            "kind": "private_channel",
            "peer_id": int(f"-100{raw_id}"),
            "message_id": msg_id,
        }

    for regex in (INVITE_PLUS_LINK_RE, INVITE_JOINCHAT_LINK_RE):
        m = regex.match(cleaned)
        if m:
            return {
                "valid": True,
                "kind": "invite_hash",
                "invite_hash": m.group(1),
            }

    m = PUBLIC_LINK_RE.match(cleaned)
    if m:
        username = m.group(1)
        if username.lower() in {"joinchat", "c", "s"}:
            return {"valid": False, "reason": "RESERVED_PATH"}
        msg_id = int(m.group(2)) if m.group(2) else None
        return {
            "valid": True,
            "kind": "public_username",
            "username": username,
            "message_id": msg_id,
        }

    return {"valid": False, "reason": "UNSUPPORTED_TELEGRAM_URL"}


def match_telegram_cidr(ip_str: Optional[str]) -> Optional[str]:
    if not ip_str:
        return None
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return None
    for net in TELEGRAM_CIDR_NETWORKS:
        if ip_obj.version == net.version and ip_obj in net:
            return str(net)
    return None


def _safe_rpc_error_code(exc: BaseException) -> str:
    if isinstance(exc, asyncio.TimeoutError):
        return "TIMEOUT"
    if isinstance(exc, FloodWaitError):
        return "FLOOD_WAIT"
    if isinstance(exc, SessionPasswordNeededError):
        return "SESSION_2FA_REQUIRED"
    if isinstance(exc, UserDeactivatedError):
        return "SESSION_DEACTIVATED"
    if isinstance(exc, RPCError):
        code = getattr(exc, "code", None)
        return f"RPC_{code}" if code else "RPC_ERROR"
    return type(exc).__name__


async def ensure_mtproto_connected(client: TelegramClient, timeout_sec: float = 10.0) -> Tuple[bool, str]:
    try:
        if not client.is_connected():
            await asyncio.wait_for(client.connect(), timeout=timeout_sec)
        authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=timeout_sec)
        if not authorized:
            return False, "SESSION_UNAUTHORIZED"
        return True, "CONNECTED"
    except Exception as exc:
        code = _safe_rpc_error_code(exc)
        logger.warning("MTProto connection check failed code=%s", code)
        return False, code


async def layer1_mtproto_discovery(
    client: TelegramClient,
    link: str,
    rpc_timeout_sec: float = 10.0,
) -> Dict[str, Any]:
    ts = _utc_now_iso()
    parsed = parse_telegram_link(link)
    if not parsed.get("valid"):
        return {
            "timestamp": ts,
            "classification": "NOT_VERIFIED",
            "ok": False,
            "error_code": parsed.get("reason", "INVALID_LINK"),
            "has_group_call_object": False,
            "call_active": False,
            "call_state": "NOT_VERIFIED",
            "note": "الرابط غير صالح أو غير مدعوم",
        }

    connected, conn_status = await ensure_mtproto_connected(client, timeout_sec=rpc_timeout_sec)
    if not connected:
        return {
            "timestamp": ts,
            "classification": "NOT_VERIFIED",
            "ok": False,
            "error_code": conn_status,
            "has_group_call_object": False,
            "call_active": False,
            "call_state": "NOT_VERIFIED",
            "note": "جلسة MTProto غير متصلة أو غير مصرح بها",
        }

    try:
        entity: Any = None
        kind = parsed["kind"]

        if kind == "private_channel":
            entity = await asyncio.wait_for(client.get_entity(parsed["peer_id"]), timeout=rpc_timeout_sec)
        elif kind == "public_username":
            entity = await asyncio.wait_for(client.get_entity(parsed["username"]), timeout=rpc_timeout_sec)
        elif kind == "invite_hash":
            invite_hash = parsed["invite_hash"]
            invite_info = await asyncio.wait_for(
                client(CheckChatInviteRequest(hash=invite_hash)),
                timeout=rpc_timeout_sec,
            )
            chat_obj = getattr(invite_info, "chat", None)
            if chat_obj is not None:
                entity = chat_obj
            elif os.environ.get("ALLOW_JOIN_INVITE", "").lower() in {"1", "true", "yes"}:
                updates = await asyncio.wait_for(
                    client(ImportChatInviteRequest(hash=invite_hash)),
                    timeout=rpc_timeout_sec,
                )
                chats = getattr(updates, "chats", None) or []
                entity = chats[0] if chats else None
                logger.warning("ALLOW_JOIN_INVITE: account joined chat via invite link (side effect)")
                parsed["joined_via_invite"] = True
            else:
                return {
                    "timestamp": ts,
                    "classification": "LIMITATION",
                    "ok": False,
                    "error_code": "INVITE_REQUIRES_MEMBERSHIP",
                    "has_group_call_object": False,
                    "call_active": False,
                    "call_state": "NOT_VERIFIED",
                    "note": "رابط الدعوة يتطلب عضوية في الدردشة ولم يتم الانضمام تلقائياً",
                }

        if entity is None:
            return {
                "timestamp": ts,
                "classification": "NOT_VERIFIED",
                "ok": False,
                "error_code": "ENTITY_NOT_FOUND",
                "has_group_call_object": False,
                "call_active": False,
                "call_state": "NOT_VERIFIED",
                "note": "تعذر التحقق من الكيان المرتبط بالرابط",
            }

        call_obj: Any = None
        if isinstance(entity, Channel):
            full_res = await asyncio.wait_for(
                client(
                    GetFullChannelRequest(
                        channel=InputChannel(channel_id=entity.id, access_hash=entity.access_hash)
                    )
                ),
                timeout=rpc_timeout_sec,
            )
            call_obj = getattr(full_res.full_chat, "call", None)
        elif isinstance(entity, Chat):
            full_res = await asyncio.wait_for(
                client(GetFullChatRequest(chat_id=entity.id)),
                timeout=rpc_timeout_sec,
            )
            call_obj = getattr(full_res.full_chat, "call", None)
        else:
            return {
                "timestamp": ts,
                "classification": "NOT_VERIFIED",
                "ok": True,
                "entity_type": type(entity).__name__,
                "has_group_call_object": False,
                "call_active": False,
                "call_state": "NO_GROUP_CALL",
                "note": "الكيان ليس قناة أو مجموعة تدعم Group Call",
            }

        if call_obj is None:
            return {
                "timestamp": ts,
                "classification": "OBSERVED FACT",
                "ok": True,
                "entity_id": getattr(entity, "id", None),
                "entity_type": type(entity).__name__,
                "has_group_call_object": False,
                "call_active": False,
                "call_state": "NO_CALL",
                "note": "لا يوجد كائن Group Call مرتبط بالكيان حالياً",
            }

        if isinstance(call_obj, GroupCallDiscarded):
            return {
                "timestamp": ts,
                "classification": "OBSERVED FACT",
                "ok": True,
                "entity_id": getattr(entity, "id", None),
                "has_group_call_object": True,
                "call_active": False,
                "call_state": "DISCARDED",
                "call_id": getattr(call_obj, "id", None),
                "note": "المكالمة الجماعية منتهية (GroupCallDiscarded) وليست نشطة",
            }

        # full_chat.call is an InputGroupCall (id + access_hash) — exactly what
        # GetGroupCallRequest needs. (It is NOT a full GroupCall; requiring that
        # here made every live call read as "not active".) Only bail when the
        # object can't be used for the detailed lookup; otherwise fall through.
        if not (hasattr(call_obj, "id") and hasattr(call_obj, "access_hash")):
            return {
                "timestamp": ts,
                "classification": "NOT_VERIFIED",
                "ok": True,
                "entity_id": getattr(entity, "id", None),
                "has_group_call_object": True,
                "call_active": False,
                "call_state": type(call_obj).__name__.upper(),
                "call_id": getattr(call_obj, "id", None),
                "note": "كائن المكالمة لا يحمل id/access_hash للتحقق التفصيلي",
            }

        # التحقق التفصيلي عبر GetGroupCallRequest شرط لتأكيد حالة المكالمة النشطة
        try:
            gc_detail = await asyncio.wait_for(
                client(
                    GetGroupCallRequest(
                        call=InputGroupCall(
                            id=call_obj.id,
                            access_hash=call_obj.access_hash,
                        ),
                        limit=1,
                    )
                ),
                timeout=rpc_timeout_sec,
            )
            detailed_call = getattr(gc_detail, "call", None)
            if isinstance(detailed_call, GroupCallDiscarded):
                return {
                    "timestamp": ts,
                    "classification": "OBSERVED FACT",
                    "ok": True,
                    "entity_id": getattr(entity, "id", None),
                    "has_group_call_object": True,
                    "call_active": False,
                    "call_state": "DISCARDED",
                    "call_id": getattr(call_obj, "id", None),
                    "note": "تبيّن من GetGroupCallRequest أن المكالمة منتهية",
                }
            if not isinstance(detailed_call, GroupCall):
                return {
                    "timestamp": ts,
                    "classification": "NOT_VERIFIED",
                    "ok": True,
                    "entity_id": getattr(entity, "id", None),
                    "has_group_call_object": True,
                    "call_active": False,
                    "call_state": "UNVERIFIED_CALL_STATE",
                    "call_id": getattr(call_obj, "id", None),
                    "note": "لم يتم تأكيد حالة GroupCall النشطة من GetGroupCallRequest",
                }

            return {
                "timestamp": ts,
                "classification": "OBSERVED FACT",
                "ok": True,
                "entity_id": getattr(entity, "id", None),
                "entity_type": type(entity).__name__,
                "has_group_call_object": True,
                "call_active": True,
                "call_state": "ACTIVE_VERIFIED",
                "call_id": getattr(detailed_call, "id", getattr(call_obj, "id", None)),
                "call_title": getattr(detailed_call, "title", None),
                "participants_count": getattr(detailed_call, "participants_count", None),
                "note": "تم تأكيد وجود Group Call نشطة عبر GetGroupCallRequest",
            }
        except Exception as detail_exc:
            err_code = _safe_rpc_error_code(detail_exc)
            return {
                "timestamp": ts,
                "classification": "NOT_VERIFIED",
                "ok": True,
                "entity_id": getattr(entity, "id", None),
                "has_group_call_object": True,
                "call_active": False,
                "call_state": "DETAIL_QUERY_FAILED",
                "error_code": err_code,
                "call_id": getattr(call_obj, "id", None),
                "note": "تعذر تأكيد حالة المكالمة من GetGroupCallRequest فلا تُعد نشطة",
            }

    except Exception as exc:
        err_code = _safe_rpc_error_code(exc)
        logger.warning("Layer 1 discovery error code=%s", err_code)
        return {
            "timestamp": ts,
            "classification": "NOT_VERIFIED",
            "ok": False,
            "error_code": err_code,
            "has_group_call_object": False,
            "call_active": False,
            "call_state": "NOT_VERIFIED",
            "note": "تعذر إتمام استعلام MTProto ضمن المهلة أو الصلاحيات المتاحة",
        }


def _collect_local_udp(pids: List[int]) -> Dict[str, Any]:
    """The obtainable truth: the LOCAL UDP ports the media worker opened, and
    whether any media socket is present. The REMOTE address is not here because
    WebRTC uses unconnected UDP sockets (sendto), so it never appears in the
    socket table — reading it would need packet capture (CAP_NET_RAW)."""
    if psutil is None:
        return {"present": False, "ports": [], "socket_count": 0, "note": "psutil غير متوفر"}
    ports: List[int] = []
    count = 0
    for pid in pids:
        try:
            for c in psutil.Process(pid).net_connections(kind="udp"):
                count += 1
                if c.laddr and getattr(c.laddr, "port", None):
                    ports.append(int(c.laddr.port))
        except Exception:  # noqa: BLE001
            continue
    return {"present": count > 0, "ports": sorted(set(ports)), "socket_count": count}


def _resolve_media_worker_pids(explicit_pids: Optional[List[int]] = None) -> Tuple[List[int], List[Dict[str, Any]]]:
    pids: List[int] = []
    notes: List[Dict[str, Any]] = []

    if psutil is None:
        return [], [{"type": "LIMITATION", "detail": "psutil غير متوفر في بيئة التشغيل"}]

    candidates: List[int] = []
    if explicit_pids:
        candidates.extend(explicit_pids)
    else:
        env_pids = os.environ.get("MEDIA_WORKER_PIDS", "").strip()
        if env_pids:
            for token in env_pids.split(","):
                t = token.strip()
                if t.isdigit():
                    candidates.append(int(t))
                elif t:
                    notes.append({"type": "INVALID_PID_ENTRY", "value": t})

        if not candidates:
            try:
                for proc in psutil.process_iter(attrs=["pid", "name", "cmdline"]):
                    info = proc.info
                    name = (info.get("name") or "").lower()
                    cmdline = " ".join(info.get("cmdline") or []).lower()
                    if "ntgcalls" in name or "ntgcalls" in cmdline or "tgcalls" in cmdline:
                        candidates.append(int(info["pid"]))
            except Exception as exc:
                notes.append({"type": "PROCESS_SCAN_LIMITATION", "detail": type(exc).__name__})

    seen = set()
    for pid in candidates:
        if pid in seen:
            continue
        seen.add(pid)
        try:
            if psutil.pid_exists(pid) and psutil.Process(pid).is_running():
                pids.append(pid)
            else:
                notes.append({"type": "PID_NOT_RUNNING", "pid": pid})
        except Exception as exc:
            notes.append({"type": "PID_CHECK_ERROR", "pid": pid, "detail": type(exc).__name__})

    return pids, notes


async def layer2_udp_endpoint_discovery(
    call_active: bool,
    window_sec: float = 2.0,
    poll_interval_sec: float = 0.25,
    explicit_pids: Optional[List[int]] = None,
) -> Dict[str, Any]:
    ts_start = _utc_now_iso()
    evidence: List[Dict[str, Any]] = []

    if not call_active:
        return {
            "timestamp": ts_start,
            "ip": None,
            "port": None,
            "ip_version": None,
            "endpoint_state": "NOT_VERIFIED",
            "evidence_level": "NONE",
            "classification": "NOT_VERIFIED",
            "observed_during_active_call": False,
            "evidence": evidence,
            "note": "لا توجد مكالمة نشطة مؤكدة في Layer 1 ليتم ربط اتصالات UDP بها",
        }

    pids, pid_notes = _resolve_media_worker_pids(explicit_pids)
    evidence.extend(pid_notes)

    if psutil is None:
        return {
            "timestamp": _utc_now_iso(),
            "ip": None,
            "port": None,
            "ip_version": None,
            "endpoint_state": "NOT_VERIFIED",
            "evidence_level": "NONE",
            "classification": "LIMITATION",
            "observed_during_active_call": False,
            "evidence": evidence,
            "note": "تعذر فحص اتصالات UDP بسبب غياب psutil",
        }

    if not pids:
        return {
            "timestamp": _utc_now_iso(),
            "ip": None,
            "port": None,
            "ip_version": None,
            "endpoint_state": "NOT_VERIFIED",
            "evidence_level": "NONE",
            "classification": "NOT_VERIFIED",
            "observed_during_active_call": False,
            "evidence": evidence,
            "note": "لم يتم التحقق من وجود PID لعملية وسائط/ntgcalls نشطة لفحص sockets الخاصة بها",
        }

    telegram_candidates: List[Dict[str, Any]] = []
    other_udp_sockets: List[Dict[str, Any]] = []
    permission_blocked = False

    loop = asyncio.get_running_loop()
    deadline = loop.time() + window_sec

    while True:
        sample_ts = _utc_now_iso()
        for pid in pids:
            try:
                proc = psutil.Process(pid)
                proc_name = proc.name()
                for c in proc.net_connections(kind="udp"):
                    l_ip = c.laddr.ip if c.laddr else None
                    l_port = int(c.laddr.port) if (c.laddr and c.laddr.port) else None
                    r_ip = c.raddr.ip if c.raddr else None
                    r_port = int(c.raddr.port) if (c.raddr and c.raddr.port) else None

                    if not r_ip or not r_port:
                        other_udp_sockets.append(
                            {
                                "sample_ts": sample_ts,
                                "pid": pid,
                                "process": proc_name,
                                "socket_type": "LOCAL_OR_UNCONNECTED_UDP",
                                "local": f"{l_ip}:{l_port}" if l_ip else None,
                                "remote": None,
                            }
                        )
                        continue

                    matched_cidr = match_telegram_cidr(r_ip)
                    ip_ver = None
                    try:
                        ip_ver = f"IPv{ipaddress.ip_address(r_ip).version}"
                    except ValueError:
                        ip_ver = None

                    rec = {
                        "sample_ts": sample_ts,
                        "pid": pid,
                        "process": proc_name,
                        "socket_type": "REMOTE_UDP",
                        "ip_version": ip_ver,
                        "local": f"{l_ip}:{l_port}" if l_ip else None,
                        "remote": f"{r_ip}:{r_port}",
                        "ip": r_ip,
                        "port": r_port,
                        "tg_cidr": matched_cidr,
                    }
                    if matched_cidr:
                        telegram_candidates.append(rec)
                    else:
                        other_udp_sockets.append(rec)
            except (psutil.AccessDenied, PermissionError):
                permission_blocked = True
                evidence.append(
                    {
                        "sample_ts": sample_ts,
                        "pid": pid,
                        "type": "PERMISSION_DENIED",
                        "detail": "قيود صلاحيات في بيئة الاستضافة تمنع قراءة بعض اتصالات العملية",
                    }
                )
            except psutil.NoSuchProcess:
                evidence.append(
                    {
                        "sample_ts": sample_ts,
                        "pid": pid,
                        "type": "PROCESS_EXITED",
                        "detail": "العملية انتهت أثناء فترة الرصد",
                    }
                )
            except Exception as exc:
                evidence.append(
                    {
                        "sample_ts": sample_ts,
                        "pid": pid,
                        "type": "SOCKET_INSPECTION_ERROR",
                        "detail": type(exc).__name__,
                    }
                )

        if loop.time() >= deadline:
            break
        await asyncio.sleep(min(poll_interval_sec, max(0.01, deadline - loop.time())))

    evidence.extend(telegram_candidates[:10])
    evidence.extend(other_udp_sockets[:5])

    # اشتراط رصد مرشح Telegram عبر نافذة زمنية خلال مكالمة مؤكدة
    if telegram_candidates:
        first = telegram_candidates[0]
        return {
            "timestamp": _utc_now_iso(),
            "ip": first["ip"],
            "port": first["port"],
            "ip_version": first["ip_version"],
            "endpoint_state": "TELEGRAM_NETWORK_CANDIDATE",
            "evidence_level": "CANDIDATE_CIDR_PROCESS_WINDOW",
            "classification": "INTERPRETATION",
            "observed_during_active_call": True,
            "evidence": evidence,
            "note": (
                "مرشح شبكي ضمن نطاقات Telegram أثناء مكالمة مؤكدة؛ لا يُعد CALL_ENDPOINT_VERIFIED "
                "دون إثبات ارتباط مباشر بمسار الوسائط في NTgCalls"
            ),
        }

    return {
        "timestamp": _utc_now_iso(),
        "ip": None,
        "port": None,
        "ip_version": None,
        "endpoint_state": "NOT_VERIFIED",
        "evidence_level": "NONE",
        "classification": "LIMITATION" if permission_blocked else "NOT_VERIFIED",
        "observed_during_active_call": False,
        "evidence": evidence,
        "note": (
            "تعذر رصد اتصال UDP بعيد مطابق لنطاقات Telegram خلال فترة المكالمة بسبب قيود صلاحيات"
            if permission_blocked
            else "لم يتم رصد اتصال UDP بعيد مطابق لنطاقات Telegram مرتبط بالعملية خلال فترة المكالمة"
        ),
    }


def layer3_media_measurements(
    layer1: Dict[str, Any],
    layer2: Dict[str, Any],
    ntg_report: Dict[str, Any],
) -> Dict[str, Any]:
    ts = _utc_now_iso()
    call_active = bool(layer1.get("call_active"))
    ep_state = layer2.get("endpoint_state", "NOT_VERIFIED")
    media_attached = bool(ntg_report.get("media_path_attached"))

    telegram_network_candidate = bool(
        call_active
        and bool(layer2.get("observed_during_active_call"))
        and ep_state in {"TELEGRAM_NETWORK_CANDIDATE", "CALL_ENDPOINT_VERIFIED"}
    )
    call_endpoint_verified = bool(
        call_active and media_attached and ep_state == "CALL_ENDPOINT_VERIFIED"
    )

    directions = ntg_report.get("directions") if isinstance(ntg_report, dict) else None
    inc = directions.get("incoming", {}) if isinstance(directions, dict) else {}
    inc_metrics = inc.get("metrics", {}) if isinstance(inc, dict) else {}
    inc_sources = inc.get("measurement_source", {}) if isinstance(inc, dict) else {}

    metrics = {
        "rtp_udp_packet_loss": inc_metrics.get("packet_loss", "NOT_AVAILABLE"),
        "jitter_ms": inc_metrics.get("jitter_ms", "NOT_AVAILABLE"),
        "bitrate_kbps": inc_metrics.get("bitrate_kbps", "NOT_AVAILABLE"),
        "rtt_ms": inc_metrics.get("rtt_ms", "NOT_AVAILABLE"),
    }
    sources = {
        "rtp_udp_packet_loss": inc_sources.get("packet_loss", "NOT_AVAILABLE"),
        "jitter_ms": inc_sources.get("jitter_ms", "NOT_AVAILABLE"),
        "bitrate_kbps": inc_sources.get("bitrate_kbps", "NOT_AVAILABLE"),
        "rtt_ms": inc_sources.get("rtt_ms", "NOT_AVAILABLE"),
    }

    return {
        "timestamp": ts,
        "states": {
            "telegram_network_candidate": telegram_network_candidate,
            "call_endpoint_verified": call_endpoint_verified,
            "media_path_attached": media_attached,
        },
        "classification": "NOT_AVAILABLE",
        "metrics": metrics,
        "measurement_source": sources,
        "note": (
            "جميع مقاييس الوسائط تبقى NOT_AVAILABLE لعدم توفر قياس مباشر وموثّق من جلسة NTgCalls نشطة"
        ),
    }


def build_endpoint_verdict(
    layer1: Dict[str, Any],
    layer2: Dict[str, Any],
    layer3: Dict[str, Any],
) -> Dict[str, Any]:
    l2_ip = layer2.get("ip")
    l2_port = layer2.get("port")
    l2_state = layer2.get("endpoint_state", "NOT_VERIFIED")
    observed_during_call = bool(layer2.get("observed_during_active_call"))
    call_active = bool(layer1.get("call_active"))
    states = layer3.get("states", {})

    observed_endpoint = (
        f"{l2_ip}:{l2_port}"
        if (l2_ip and l2_port and l2_state != "NOT_VERIFIED")
        else "NOT_AVAILABLE"
    )

    telegram_network_candidate = (
        f"{l2_ip}:{l2_port}"
        if (
            l2_ip
            and l2_port
            and call_active
            and observed_during_call
            and states.get("telegram_network_candidate") is True
            and l2_state == "TELEGRAM_NETWORK_CANDIDATE"
        )
        else "NOT_AVAILABLE"
    )

    # لا يُعتمد CALL_MEDIA_IP إلا بوجود دليل مباشر من جلسة NTgCalls يربط endpoint بمسار الوسائط
    call_media_ip = (
        f"{l2_ip}:{l2_port}"
        if (
            l2_ip
            and l2_port
            and call_active
            and states.get("media_path_attached") is True
            and states.get("call_endpoint_verified") is True
            and l2_state == "CALL_ENDPOINT_VERIFIED"
        )
        else "NOT_AVAILABLE"
    )

    return {
        "USER_SUPPLIED_ENDPOINT": "NOT_AVAILABLE",
        "OBSERVED_ENDPOINT": observed_endpoint,
        "TELEGRAM_NETWORK_CANDIDATE": telegram_network_candidate,
        "CALL_MEDIA_IP": call_media_ip,
    }


async def analyze_telegram_link(link: str, window_sec: float = 2.0) -> Dict[str, Any]:
    run_ts = _utc_now_iso()
    ok_win, valid_window = parse_window_sec(window_sec)
    if not ok_win:
        empty_l1 = {
            "timestamp": run_ts,
            "classification": "NOT_VERIFIED",
            "ok": False,
            "error_code": "INVALID_WINDOW_SEC",
            "has_group_call_object": False,
            "call_active": False,
            "call_state": "NOT_VERIFIED",
            "note": "مدة الفحص window_sec غير صالحة",
        }
        empty_l2 = {
            "timestamp": run_ts,
            "ip": None,
            "port": None,
            "ip_version": None,
            "endpoint_state": "NOT_VERIFIED",
            "evidence_level": "NONE",
            "classification": "NOT_VERIFIED",
            "observed_during_active_call": False,
            "evidence": [],
            "note": "لم يتم تنفيذ الفحص بسبب مدة غير صالحة",
        }
        ntg_empty = await NTgCallsStatsAdapter().collect_window_async(samples_count=1, interval_sec=0.0)
        l3_empty = layer3_media_measurements(empty_l1, empty_l2, ntg_empty)
        return {
            "timestamp": run_ts,
            "ip": None,
            "port": None,
            "endpoint_source": "NOT_VERIFIED",
            "evidence_level": "NONE",
            "classification": "NOT_VERIFIED",
            "evidence": [],
            "note": "NOT_AVAILABLE: قيمة window_sec غير صالحة",
            "verdict": build_endpoint_verdict(empty_l1, empty_l2, l3_empty),
            "layer1_mtproto": empty_l1,
            "layer2_udp": empty_l2,
            "layer3_media": l3_empty,
            "ntgcalls_adapter": ntg_empty,
        }

    # TG_* أولاً، ثم API_ID/API_HASH المستخدمة في المساعد (music-bot/config.py).
    # ملاحظة: TG_STRING_SESSION يجب أن تكون جلسة Telethon، وليست SESSION_STRING الخاصة بـ Pyrogram.
    api_id_raw = (os.environ.get("TG_API_ID") or os.environ.get("API_ID") or "").strip()
    api_hash = (os.environ.get("TG_API_HASH") or os.environ.get("API_HASH") or "").strip()
    session_str = os.environ.get("TG_STRING_SESSION", "").strip()

    # FORCE path: the streamer already joined the call via its own (Pyrogram)
    # session, so the media worker + UDP socket exist. Skip the separate Telethon
    # discovery entirely and go straight to Layer 2/3 UDP inspection. This makes
    # /call_inspect work with NO TG_STRING_SESSION at all.
    if os.environ.get("FORCE_CALL_ACTIVE") == "1":
        forced_chat = os.environ.get("FORCE_CHAT_ID", "")
        l1 = {
            "timestamp": run_ts, "classification": "OBSERVED FACT", "ok": True,
            "entity_id": int(forced_chat) if forced_chat.lstrip("-").isdigit() else None,
            "has_group_call_object": True, "call_active": True,
            "call_state": "ACTIVE_FORCED_BY_STREAMER", "call_id": None,
            "note": "المساعد منضمّ للمكالمة فعلياً عبر جلسته؛ تم تخطّي فحص Telethon",
        }
        l2 = await layer2_udp_endpoint_discovery(call_active=True, window_sec=valid_window)
        # The obtainable local-side truth: which UDP ports the media worker opened.
        _pids, _ = _resolve_media_worker_pids()
        l2["local_media"] = _collect_local_udp(_pids)
        ntg_report = await NTgCallsStatsAdapter().collect_window_async(
            chat_id=l1.get("entity_id"), call_id=None, samples_count=1, interval_sec=0.0)
        l3 = layer3_media_measurements(l1, l2, ntg_report)
        ep = l2.get("endpoint_state", "NOT_VERIFIED")
        return {
            "timestamp": _utc_now_iso(),
            "ip": l2.get("ip") if ep != "NOT_VERIFIED" else None,
            "port": l2.get("port") if ep != "NOT_VERIFIED" else None,
            "endpoint_source": ep, "evidence_level": l2.get("evidence_level", "NONE"),
            "classification": l2.get("classification", "NOT_VERIFIED"),
            "evidence": l2.get("evidence", []), "note": l2.get("note", ""),
            "verdict": build_endpoint_verdict(l1, l2, l3),
            "layer1_mtproto": l1, "layer2_udp": l2, "layer3_media": l3,
            "ntgcalls_adapter": ntg_report,
        }

    if not TELETHON_AVAILABLE or not api_id_raw.isdigit() or not api_hash or not session_str:
        l1_err = {
            "timestamp": run_ts,
            "classification": "NOT_VERIFIED",
            "ok": False,
            "error_code": "TELETHON_NOT_INSTALLED" if not TELETHON_AVAILABLE else "MISSING_MTPROTO_CREDENTIALS",
            "has_group_call_object": False,
            "call_active": False,
            "call_state": "NOT_VERIFIED",
            "note": "إعدادات TG_API_ID أو TG_API_HASH أو TG_STRING_SESSION غير مكتملة على السيرفر",
        }
        l2_err = {
            "timestamp": run_ts,
            "ip": None,
            "port": None,
            "ip_version": None,
            "endpoint_state": "NOT_VERIFIED",
            "evidence_level": "NONE",
            "classification": "NOT_VERIFIED",
            "observed_during_active_call": False,
            "evidence": [],
            "note": "لم يتم إثبات ارتباط UDP endpoint بمسار وسائط Telegram",
        }
        ntg_err = await NTgCallsStatsAdapter().collect_window_async(samples_count=1, interval_sec=0.0)
        l3_err = layer3_media_measurements(l1_err, l2_err, ntg_err)
        return {
            "timestamp": run_ts,
            "ip": None,
            "port": None,
            "endpoint_source": "NOT_VERIFIED",
            "evidence_level": "NONE",
            "classification": "NOT_VERIFIED",
            "evidence": [],
            "note": l1_err["note"],
            "verdict": build_endpoint_verdict(l1_err, l2_err, l3_err),
            "layer1_mtproto": l1_err,
            "layer2_udp": l2_err,
            "layer3_media": l3_err,
            "ntgcalls_adapter": ntg_err,
        }

    # TG_STRING_SESSION must be a TELETHON session string. A Pyrogram/Kurigram
    # SESSION_STRING has a different format and makes StringSession() raise, which
    # used to crash the whole resolver (rc=1). Fail cleanly to NOT_VERIFIED instead.
    try:
        _tl_session = StringSession(session_str)
    except Exception as se:  # noqa: BLE001
        logger.warning("invalid TG_STRING_SESSION (not a Telethon session?): %s", type(se).__name__)
        l1_bad = {
            "timestamp": run_ts, "classification": "NOT_VERIFIED", "ok": False,
            "error_code": "INVALID_TELETHON_SESSION", "has_group_call_object": False,
            "call_active": False, "call_state": "NOT_VERIFIED",
            "note": "TG_STRING_SESSION غير صالحة كجلسة Telethon (غالباً جلسة Pyrogram بالغلط)",
        }
        l2_bad = {
            "timestamp": run_ts, "ip": None, "port": None, "ip_version": None,
            "endpoint_state": "NOT_VERIFIED", "evidence_level": "NONE",
            "classification": "NOT_VERIFIED", "observed_during_active_call": False,
            "evidence": [], "note": "لم يُنفّذ فحص UDP بسبب جلسة Telethon غير صالحة",
        }
        ntg_bad = await NTgCallsStatsAdapter().collect_window_async(samples_count=1, interval_sec=0.0)
        l3_bad = layer3_media_measurements(l1_bad, l2_bad, ntg_bad)
        return {
            "timestamp": run_ts, "ip": None, "port": None,
            "endpoint_source": "NOT_VERIFIED", "evidence_level": "NONE",
            "classification": "NOT_VERIFIED", "evidence": [],
            "note": l1_bad["note"],
            "verdict": build_endpoint_verdict(l1_bad, l2_bad, l3_bad),
            "layer1_mtproto": l1_bad, "layer2_udp": l2_bad,
            "layer3_media": l3_bad, "ntgcalls_adapter": ntg_bad,
        }

    client = TelegramClient(_tl_session, int(api_id_raw), api_hash)
    try:
        l1 = await layer1_mtproto_discovery(client, link)
        l2 = await layer2_udp_endpoint_discovery(
            call_active=bool(l1.get("call_active")),
            window_sec=valid_window,
        )
        adapter = NTgCallsStatsAdapter()
        ntg_report = await adapter.collect_window_async(
            chat_id=l1.get("entity_id") if isinstance(l1.get("entity_id"), int) else None,
            call_id=l1.get("call_id") if isinstance(l1.get("call_id"), int) else None,
            samples_count=1,
            interval_sec=0.0,
        )
        l3 = layer3_media_measurements(l1, l2, ntg_report)
        verdict = build_endpoint_verdict(l1, l2, l3)

        exposed_ip = l2.get("ip") if l2.get("endpoint_state") != "NOT_VERIFIED" else None
        exposed_port = l2.get("port") if l2.get("endpoint_state") != "NOT_VERIFIED" else None

        return {
            "timestamp": _utc_now_iso(),
            "ip": exposed_ip,
            "port": exposed_port,
            "endpoint_source": l2.get("endpoint_state", "NOT_VERIFIED"),
            "evidence_level": l2.get("evidence_level", "NONE"),
            "classification": l2.get("classification", "NOT_VERIFIED"),
            "evidence": l2.get("evidence", []),
            "note": l2.get("note", ""),
            "verdict": verdict,
            "layer1_mtproto": l1,
            "layer2_udp": l2,
            "layer3_media": l3,
            "ntgcalls_adapter": ntg_report,
        }
    finally:
        try:
            if client.is_connected():
                await asyncio.wait_for(client.disconnect(), timeout=5.0)
        except Exception:
            pass


if __name__ == "__main__":
    if len(sys.argv) < 2:
        now_s = _utc_now_iso()
        print(
            json.dumps(
                {
                    "timestamp": now_s,
                    "ip": None,
                    "port": None,
                    "endpoint_source": "NOT_VERIFIED",
                    "evidence_level": "NONE",
                    "classification": "NOT_VERIFIED",
                    "evidence": [],
                    "note": "لم يتم تمرير رابط للتحليل",
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    win_arg = sys.argv[2] if len(sys.argv) >= 3 else "2.0"
    result = asyncio.run(analyze_telegram_link(sys.argv[1], window_sec=win_arg))
    print(json.dumps(result, ensure_ascii=False))
