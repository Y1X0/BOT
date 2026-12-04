import asyncio
import ipaddress
import socket
import struct
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple


def _is_valid_ip(ip_val: Optional[str]) -> bool:
    if not ip_val or ip_val == "NOT_AVAILABLE":
        return False
    try:
        ipaddress.ip_address(ip_val.strip())
        return True
    except ValueError:
        return False


def extract_verified_target(call_result: Dict[str, Any]) -> Tuple[Optional[str], Optional[int]]:
    verdict = call_result.get("verdict") if isinstance(call_result.get("verdict"), dict) else {}
    for key in ("CALL_MEDIA_IP", "OBSERVED_ENDPOINT"):
        candidate = verdict.get(key)
        if isinstance(candidate, str) and candidate != "NOT_AVAILABLE":
            raw = candidate.strip()
            if ":" in raw:
                host, port_s = raw.rsplit(":", 1)
                if _is_valid_ip(host) and port_s.isdigit():
                    port_i = int(port_s)
                    if 1 <= port_i <= 65535:
                        return host.strip(), port_i
            elif _is_valid_ip(raw):
                return raw, 32000

    raw_ip = call_result.get("ip")
    raw_port = call_result.get("port")
    if _is_valid_ip(raw_ip) and isinstance(raw_port, int) and 1 <= raw_port <= 65535:
        return str(raw_ip).strip(), raw_port

    return None, None


def send_udp_probe_sync(
    target_ip: str,
    target_port: int,
    count: int = 20,
    interval_ms: float = 20.0,
    timeout_sec: float = 0.6,
) -> Dict[str, Any]:
    safe_count = max(1, min(int(count), 500))
    safe_interval_sec = max(0.002, min(float(interval_ms) / 1000.0, 1.0))
    family = socket.AF_INET6 if ":" in target_ip else socket.AF_INET

    sent = 0
    replies = 0
    rtts_ms = []
    send_errors = 0

    start_all = time.perf_counter()
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout_sec)
        for seq in range(1, safe_count + 1):
            t_send = time.perf_counter()
            # Compact probe frame: magic (4B) + seq (4B) + monotonic timestamp (8B)
            payload = struct.pack("!4sId", b"UDPP", seq, t_send)
            try:
                sock.sendto(payload, (target_ip, target_port))
                sent += 1
            except OSError:
                send_errors += 1

            try:
                _, _ = sock.recvfrom(2048)
                t_recv = time.perf_counter()
                replies += 1
                rtts_ms.append((t_recv - t_send) * 1000.0)
            except TimeoutError:
                pass
            except OSError:
                pass

            if seq < safe_count:
                time.sleep(safe_interval_sec)

    elapsed_ms = (time.perf_counter() - start_all) * 1000.0

    if replies > 0 and sent > 0:
        measured_loss_pct: Any = round(max(0.0, ((sent - replies) / sent) * 100.0), 2)
        rtt_summary: Any = {
            "min_ms": round(min(rtts_ms), 2),
            "avg_ms": round(sum(rtts_ms) / len(rtts_ms), 2),
            "max_ms": round(max(rtts_ms), 2),
        }
    else:
        measured_loss_pct = "NOT_AVAILABLE"
        rtt_summary = "NOT_AVAILABLE"

    return {
        "status": "PROBED",
        "mode": "REAL_UDP_DATAGRAM_SEND",
        "target_ip": target_ip,
        "target_port": target_port,
        "sent_packets": sent,
        "send_errors": send_errors,
        "replies_received": replies,
        "measured_loss_pct": measured_loss_pct,
        "rtt_ms": rtt_summary,
        "elapsed_ms": round(elapsed_ms, 2),
    }


async def probe_udp_endpoint(
    target_ip: str,
    target_port: int,
    loss_pct: float = 25.0,
    delay_ms: float = 30.0,
    count: int = 20,
) -> Dict[str, Any]:
    _ = loss_pct
    res = await asyncio.to_thread(
        send_udp_probe_sync,
        target_ip,
        target_port,
        count,
        delay_ms,
        0.6,
    )
    res["requested_jitter_or_delay_ms"] = delay_ms
    return res


async def run_udp_full_chain(
    link: str,
    window_sec: float,
    loss_pct: float,
    delay_ms: float,
    count: int,
    inspect_call_fn: Callable[[str, float], Awaitable[Dict[str, Any]]],
    loss_step_fn: Optional[Callable[[str, int, float, float, int], Awaitable[Dict[str, Any]]]] = None,
    stun_step_fn: Optional[Callable[[], Awaitable[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    call_result = await inspect_call_fn(link, window_sec)
    target_ip, target_port = extract_verified_target(call_result)
    active_loss_fn = loss_step_fn or probe_udp_endpoint

    if target_ip and target_port:
        loss_result = await active_loss_fn(target_ip, target_port, loss_pct, delay_ms, count)
    else:
        loss_result = {
            "status": "NOT_AVAILABLE",
            "reason": "NO_VERIFIED_TARGET_IP_FROM_CALL",
            "target_ip": "NOT_AVAILABLE",
            "target_port": "NOT_AVAILABLE",
            "measured_loss_pct": "NOT_AVAILABLE",
        }

    stun_result = await stun_step_fn() if stun_step_fn else {"status": "DEFERRED_TO_REAL_UDP"}

    return {
        "target_link": link,
        "window_sec": window_sec,
        "step_1_call_and_ip": call_result,
        "step_2_linked_loss": loss_result,
        "step_3_stun": stun_result,
    }