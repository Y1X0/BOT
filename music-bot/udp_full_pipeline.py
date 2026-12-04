import asyncio
import ipaddress
import socket
import struct
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple


VALID_CALL_STATES = {"CONNECTED", "DISCONNECTED", "NOT_CONNECTED", "UNKNOWN", "NOT_AVAILABLE"}
VALID_CLASSIFICATIONS = {
    "CALL_DISCONNECTED",
    "MEDIA_INTERRUPTED",
    "MEDIA_DEGRADED",
    "RECOVERED",
    "NO_SIGNIFICANT_CHANGE",
    "INCONCLUSIVE",
}


def _is_valid_ip(ip_val: Optional[str]) -> bool:
    if not ip_val or ip_val == "NOT_AVAILABLE":
        return False
    try:
        ipaddress.ip_address(ip_val.strip())
        return True
    except ValueError:
        return False


def _normalize_endpoint(endpoint_val: Optional[str], default_port: int = 32000) -> Optional[str]:
    if not endpoint_val or endpoint_val == "NOT_AVAILABLE":
        return None
    raw = endpoint_val.strip()
    if ":" in raw:
        host, port_s = raw.rsplit(":", 1)
        if _is_valid_ip(host) and port_s.isdigit():
            port_i = int(port_s)
            if 1 <= port_i <= 65535:
                return f"{host.strip()}:{port_i}"
        return None
    if _is_valid_ip(raw):
        return f"{raw}:{default_port}"
    return None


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


class ImpactTimeline:
    """Monotonic event timeline recording phase boundaries, probe sends, state/endpoint shifts, and gaps."""

    def __init__(self, origin_monotonic: Optional[float] = None) -> None:
        self._origin = time.perf_counter() if origin_monotonic is None else origin_monotonic
        self._events: List[Dict[str, Any]] = []

    def record(
        self,
        event_type: str,
        phase: str,
        t_mono: Optional[float] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ts = time.perf_counter() if t_mono is None else t_mono
        entry = {
            "t_mono": round(ts, 6),
            "t_rel_ms": round((ts - self._origin) * 1000.0, 3),
            "phase": phase,
            "event_type": event_type,
            "details": details or {},
        }
        self._events.append(entry)
        return entry

    def events(self) -> List[Dict[str, Any]]:
        return sorted(self._events, key=lambda item: (item["t_mono"], item["t_rel_ms"]))


def _to_float_or_none(val: Any) -> Optional[float]:
    if val is None or val == "NOT_AVAILABLE" or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if num == num and abs(num) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _normalize_call_state(raw_state: Any) -> str:
    if not isinstance(raw_state, str) or not raw_state.strip():
        return "NOT_AVAILABLE"
    upper = raw_state.strip().upper()
    if upper in {"ACTIVE", "IN_CALL", "CONNECTED", "JOINED", "LIVE"}:
        return "CONNECTED"
    if upper in {"ENDED", "LEFT", "DISCONNECTED", "HANGUP", "CLOSED"}:
        return "DISCONNECTED"
    if upper in {"NOT_CONNECTED", "IDLE", "NONE"}:
        return "NOT_CONNECTED"
    if upper in VALID_CALL_STATES:
        return upper
    return "UNKNOWN"


def summarize_window_samples(
    phase: str,
    t_start: float,
    t_end: float,
    samples: List[Dict[str, Any]],
    capture_interrupted: bool = False,
    gap_notes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    pps_vals: List[float] = []
    bitrate_vals: List[float] = []
    jitter_vals: List[float] = []
    packets_vals: List[float] = []
    endpoints: List[str] = []
    call_states: List[str] = []
    sample_capture_interrupted = bool(capture_interrupted)

    for s in samples:
        if s.get("capture_interrupted") is True:
            sample_capture_interrupted = True
        pps = _to_float_or_none(s.get("incoming_pps"))
        br = _to_float_or_none(s.get("incoming_bitrate_kbps"))
        jit = _to_float_or_none(s.get("incoming_jitter_ms"))
        pkts = _to_float_or_none(s.get("packets_matched"))
        if pps is not None:
            pps_vals.append(pps)
        if br is not None:
            bitrate_vals.append(br)
        if jit is not None:
            jitter_vals.append(jit)
        if pkts is not None:
            packets_vals.append(pkts)

        ep = _normalize_endpoint(s.get("media_endpoint") or s.get("CALL_MEDIA_IP"))
        if ep:
            endpoints.append(ep)

        st = _normalize_call_state(s.get("call_state"))
        call_states.append(st)

    unique_endpoints: List[str] = []
    for ep in endpoints:
        if ep not in unique_endpoints:
            unique_endpoints.append(ep)

    known_states = [st for st in call_states if st not in {"NOT_AVAILABLE", "UNKNOWN"}]
    reliable_call_state: str
    if known_states:
        reliable_call_state = known_states[-1]
    elif call_states and all(st == "NOT_AVAILABLE" for st in call_states):
        reliable_call_state = "NOT_AVAILABLE"
    elif call_states:
        reliable_call_state = "UNKNOWN"
    else:
        reliable_call_state = "NOT_AVAILABLE"

    return {
        "phase": phase,
        "t_start_mono": round(t_start, 6),
        "t_end_mono": round(t_end, 6),
        "duration_ms": round(max(0.0, (t_end - t_start) * 1000.0), 3),
        "sample_count": len(samples),
        "capture_interrupted": sample_capture_interrupted,
        "gaps": list(gap_notes or []),
        "incoming_pps_avg": round(sum(pps_vals) / len(pps_vals), 3) if pps_vals else "NOT_AVAILABLE",
        "incoming_bitrate_kbps_avg": round(sum(bitrate_vals) / len(bitrate_vals), 3) if bitrate_vals else "NOT_AVAILABLE",
        "incoming_jitter_ms_avg": round(sum(jitter_vals) / len(jitter_vals), 3) if jitter_vals else "NOT_AVAILABLE",
        "packets_matched_sum": int(sum(packets_vals)) if packets_vals else 0,
        "endpoints_observed": unique_endpoints,
        "endpoint_changed_within_phase": len(unique_endpoints) > 1,
        "call_state": reliable_call_state,
        "call_state_history": call_states,
    }


def classify_call_impact(
    baseline: Dict[str, Any],
    during: Dict[str, Any],
    after: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Classifies observable call/media shifts across BASELINE, DURING, and AFTER.
    Never treats replies_received=0 as packet loss, never claims actual media packet loss
    without sequence numbers, and returns INCONCLUSIVE when data or reliable state is missing.
    """
    reasons: List[str] = []

    if (
        baseline.get("capture_interrupted")
        or during.get("capture_interrupted")
        or after.get("capture_interrupted")
    ):
        return {
            "classification": "INCONCLUSIVE",
            "actual_media_packet_loss": "NOT_AVAILABLE",
            "reasons": ["CAPTURE_INTERRUPTED_DURING_MONITORING"],
        }

    if (
        baseline.get("sample_count", 0) < 1
        or during.get("sample_count", 0) < 1
        or after.get("sample_count", 0) < 1
    ):
        return {
            "classification": "INCONCLUSIVE",
            "actual_media_packet_loss": "NOT_AVAILABLE",
            "reasons": ["INSUFFICIENT_WINDOW_SAMPLES"],
        }

    b_state = baseline.get("call_state", "NOT_AVAILABLE")
    d_state = during.get("call_state", "NOT_AVAILABLE")
    a_state = after.get("call_state", "NOT_AVAILABLE")

    # Call disconnect requires a reliable call_state observation showing active -> disconnected
    if b_state == "CONNECTED" and (d_state == "DISCONNECTED" or a_state == "DISCONNECTED"):
        reasons.append("RELIABLE_CALL_STATE_TRANSITION_TO_DISCONNECTED")
        return {
            "classification": "CALL_DISCONNECTED",
            "actual_media_packet_loss": "NOT_AVAILABLE",
            "reasons": reasons,
        }

    b_pps = _to_float_or_none(baseline.get("incoming_pps_avg"))
    d_pps = _to_float_or_none(during.get("incoming_pps_avg"))
    a_pps = _to_float_or_none(after.get("incoming_pps_avg"))

    b_br = _to_float_or_none(baseline.get("incoming_bitrate_kbps_avg"))
    d_br = _to_float_or_none(during.get("incoming_bitrate_kbps_avg"))
    a_br = _to_float_or_none(after.get("incoming_bitrate_kbps_avg"))

    b_jit = _to_float_or_none(baseline.get("incoming_jitter_ms_avg"))
    d_jit = _to_float_or_none(during.get("incoming_jitter_ms_avg"))
    a_jit = _to_float_or_none(after.get("incoming_jitter_ms_avg"))

    if b_pps is None and b_br is None:
        return {
            "classification": "INCONCLUSIVE",
            "actual_media_packet_loss": "NOT_AVAILABLE",
            "reasons": ["MISSING_BASELINE_MEDIA_RATE_METRICS"],
        }

    b_ep = baseline.get("endpoints_observed") or []
    d_ep = during.get("endpoints_observed") or []
    a_ep = after.get("endpoints_observed") or []
    all_eps: List[str] = []
    for ep in b_ep + d_ep + a_ep:
        if ep not in all_eps:
            all_eps.append(ep)
    endpoint_shifted = len(all_eps) > 1

    during_interrupted = False
    if b_pps is not None and b_pps > 0 and d_pps is not None and d_pps <= max(0.5, b_pps * 0.1):
        during_interrupted = True
        reasons.append("DURING_INCOMING_PPS_NEAR_ZERO")
    if b_br is not None and b_br > 0 and d_br is not None and d_br <= max(1.0, b_br * 0.1):
        during_interrupted = True
        reasons.append("DURING_INCOMING_BITRATE_NEAR_ZERO")

    during_degraded = False
    if not during_interrupted:
        if b_pps is not None and b_pps > 0 and d_pps is not None and d_pps < b_pps * 0.75:
            during_degraded = True
            reasons.append("DURING_INCOMING_PPS_DROP_OVER_25PCT")
        if b_br is not None and b_br > 0 and d_br is not None and d_br < b_br * 0.75:
            during_degraded = True
            reasons.append("DURING_INCOMING_BITRATE_DROP_OVER_25PCT")
        if b_jit is not None and d_jit is not None:
            if (b_jit > 0 and d_jit >= b_jit * 1.5 and (d_jit - b_jit) >= 10.0) or (
                b_jit == 0 and d_jit >= 15.0
            ):
                during_degraded = True
                reasons.append("DURING_INCOMING_JITTER_ELEVATED")
        if endpoint_shifted:
            during_degraded = True
            reasons.append("MEDIA_ENDPOINT_CHANGED_ACROSS_WINDOWS")

    # Check recovery in AFTER if an interruption or degradation occurred in DURING
    recovered = False
    if during_interrupted or during_degraded:
        pps_ok = (b_pps is None) or (a_pps is not None and a_pps >= b_pps * 0.85)
        br_ok = (b_br is None) or (a_br is not None and a_br >= b_br * 0.85)
        jit_ok = (b_jit is None or d_jit is None) or (
            a_jit is not None and a_jit <= max(b_jit * 1.2, b_jit + 5.0)
        )
        state_ok = a_state != "DISCONNECTED"
        if pps_ok and br_ok and jit_ok and state_ok:
            recovered = True
            reasons.append("AFTER_METRICS_RETURNED_NEAR_BASELINE")

    if during_interrupted:
        cls = "RECOVERED" if recovered else "MEDIA_INTERRUPTED"
        return {
            "classification": cls,
            "actual_media_packet_loss": "NOT_AVAILABLE",
            "reasons": reasons,
        }

    if during_degraded:
        cls = "RECOVERED" if recovered else "MEDIA_DEGRADED"
        return {
            "classification": cls,
            "actual_media_packet_loss": "NOT_AVAILABLE",
            "reasons": reasons,
        }

    return {
        "classification": "NO_SIGNIFICANT_CHANGE",
        "actual_media_packet_loss": "NOT_AVAILABLE",
        "reasons": ["METRICS_WITHIN_NORMAL_RANGE"],
    }


def send_udp_probe_sync(
    target_ip: str,
    target_port: int,
    count: int = 20,
    interval_ms: float = 20.0,
    timeout_sec: float = 0.6,
    timeline: Optional[ImpactTimeline] = None,
    phase: str = "DURING",
) -> Dict[str, Any]:
    safe_count = max(1, min(int(count), 500))
    safe_interval_sec = max(0.002, min(float(interval_ms) / 1000.0, 1.0))
    family = socket.AF_INET6 if ":" in target_ip else socket.AF_INET

    sent = 0
    replies = 0
    rtts_ms: List[float] = []
    send_errors = 0
    probe_events: List[Dict[str, Any]] = []

    start_all = time.perf_counter()
    if timeline is not None:
        timeline.record("PROBE_BATCH_START", phase, t_mono=start_all, details={"target_ip": target_ip, "target_port": target_port, "count": safe_count})

    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout_sec)
        for seq in range(1, safe_count + 1):
            t_send = time.perf_counter()
            payload = struct.pack("!4sId", b"UDPP", seq, t_send)
            send_ok = False
            try:
                sock.sendto(payload, (target_ip, target_port))
                sent += 1
                send_ok = True
            except OSError:
                send_errors += 1

            ev_entry = {
                "seq": seq,
                "t_send_mono": round(t_send, 6),
                "send_ok": send_ok,
                "target_ip": target_ip,
                "target_port": target_port,
            }
            probe_events.append(ev_entry)
            if timeline is not None:
                timeline.record("PROBE_SENT", phase, t_mono=t_send, details=ev_entry)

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

    end_all = time.perf_counter()
    elapsed_ms = (end_all - start_all) * 1000.0
    if timeline is not None:
        timeline.record("PROBE_BATCH_END", phase, t_mono=end_all, details={"sent": sent, "replies": replies, "elapsed_ms": round(elapsed_ms, 2)})

    # Never equate replies == 0 with packet loss; report NOT_AVAILABLE when no replies arrived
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
        "actual_media_packet_loss": "NOT_AVAILABLE",
        "rtt_ms": rtt_summary,
        "elapsed_ms": round(elapsed_ms, 2),
        "probe_events": probe_events,
    }


async def probe_udp_endpoint(
    target_ip: str,
    target_port: int,
    loss_pct: float = 25.0,
    delay_ms: float = 30.0,
    count: int = 20,
    timeline: Optional[ImpactTimeline] = None,
    phase: str = "DURING",
) -> Dict[str, Any]:
    _ = loss_pct
    res = await asyncio.to_thread(
        send_udp_probe_sync,
        target_ip,
        target_port,
        count,
        delay_ms,
        0.6,
        timeline,
        phase,
    )
    res["requested_jitter_or_delay_ms"] = delay_ms
    return res


async def monitor_phase_window(
    phase: str,
    duration_sec: float,
    sample_fn: Callable[[float], Awaitable[Dict[str, Any]]],
    timeline: ImpactTimeline,
    poll_interval_sec: float = 0.25,
) -> Dict[str, Any]:
    """Monitors a contiguous non-overlapping phase window and records timeline events."""
    t_start = time.perf_counter()
    timeline.record("PHASE_START", phase, t_mono=t_start, details={"planned_duration_sec": duration_sec})
    samples: List[Dict[str, Any]] = []
    gap_notes: List[str] = []
    capture_interrupted = False
    prev_ep: Optional[str] = None
    prev_state: Optional[str] = None

    deadline = t_start + max(0.0, duration_sec)
    while True:
        now = time.perf_counter()
        if now > deadline and len(samples) > 0:
            break
        try:
            snap = await sample_fn(now)
        except Exception as exc:
            capture_interrupted = True
            gap_notes.append(f"SAMPLE_ERROR:{type(exc).__name__}")
            timeline.record("CAPTURE_LOST", phase, t_mono=now, details={"error": str(exc)})
            break

        if isinstance(snap, dict):
            if snap.get("capture_interrupted") is True:
                capture_interrupted = True
                gap_notes.append("CAPTURE_INTERRUPTED_FLAG")
                timeline.record("CAPTURE_LOST", phase, t_mono=now, details={"reason": snap.get("reason") or "INTERRUPTED"})
            ep = _normalize_endpoint(snap.get("media_endpoint") or snap.get("CALL_MEDIA_IP"))
            if ep and prev_ep and ep != prev_ep:
                timeline.record("ENDPOINT_CHANGE", phase, t_mono=now, details={"from": prev_ep, "to": ep})
            if ep:
                prev_ep = ep

            st = _normalize_call_state(snap.get("call_state"))
            if st not in {"NOT_AVAILABLE", "UNKNOWN"} and prev_state and st != prev_state:
                timeline.record("CALL_STATE_CHANGE", phase, t_mono=now, details={"from": prev_state, "to": st})
            if st not in {"NOT_AVAILABLE", "UNKNOWN"}:
                prev_state = st

            samples.append(snap)

        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        await asyncio.sleep(min(poll_interval_sec, remaining))

    t_end = time.perf_counter()
    timeline.record("PHASE_END", phase, t_mono=t_end, details={"samples": len(samples), "capture_interrupted": capture_interrupted})
    return summarize_window_samples(
        phase=phase,
        t_start=t_start,
        t_end=t_end,
        samples=samples,
        capture_interrupted=capture_interrupted,
        gap_notes=gap_notes,
    )


async def run_monitored_impact_session(
    target_ip: str,
    target_port: int,
    count: int,
    interval_ms: float,
    sample_fn: Callable[[float], Awaitable[Dict[str, Any]]],
    baseline_sec: float = 0.5,
    after_sec: float = 0.5,
    poll_interval_sec: float = 0.25,
) -> Dict[str, Any]:
    """Runs strictly sequential BASELINE -> DURING (with UDP probe) -> AFTER monitoring windows."""
    origin = time.perf_counter()
    timeline = ImpactTimeline(origin_monotonic=origin)

    baseline_win = await monitor_phase_window(
        phase="BASELINE",
        duration_sec=baseline_sec,
        sample_fn=sample_fn,
        timeline=timeline,
        poll_interval_sec=poll_interval_sec,
    )

    during_start = time.perf_counter()
    timeline.record("PHASE_START", "DURING", t_mono=during_start, details={"target_ip": target_ip, "target_port": target_port})
    during_samples: List[Dict[str, Any]] = []
    during_gaps: List[str] = []
    during_interrupted = False
    stop_monitor = asyncio.Event()

    async def _poll_during() -> None:
        nonlocal during_interrupted
        while not stop_monitor.is_set():
            now = time.perf_counter()
            try:
                snap = await sample_fn(now)
                if isinstance(snap, dict):
                    if snap.get("capture_interrupted") is True:
                        during_interrupted = True
                        during_gaps.append("CAPTURE_INTERRUPTED_FLAG")
                        timeline.record("CAPTURE_LOST", "DURING", t_mono=now, details={"reason": snap.get("reason") or "INTERRUPTED"})
                    during_samples.append(snap)
            except Exception as exc:
                during_interrupted = True
                during_gaps.append(f"SAMPLE_ERROR:{type(exc).__name__}")
                timeline.record("CAPTURE_LOST", "DURING", t_mono=now, details={"error": str(exc)})
            try:
                await asyncio.wait_for(stop_monitor.wait(), timeout=poll_interval_sec)
            except TimeoutError:
                pass

    poll_task = asyncio.create_task(_poll_during())
    try:
        probe_res = await probe_udp_endpoint(
            target_ip=target_ip,
            target_port=target_port,
            loss_pct=0.0,
            delay_ms=interval_ms,
            count=count,
            timeline=timeline,
            phase="DURING",
        )
    finally:
        stop_monitor.set()
        await poll_task

    during_end = time.perf_counter()
    timeline.record("PHASE_END", "DURING", t_mono=during_end, details={"samples": len(during_samples), "capture_interrupted": during_interrupted})
    during_win = summarize_window_samples(
        phase="DURING",
        t_start=during_start,
        t_end=during_end,
        samples=during_samples,
        capture_interrupted=during_interrupted,
        gap_notes=during_gaps,
    )

    after_win = await monitor_phase_window(
        phase="AFTER",
        duration_sec=after_sec,
        sample_fn=sample_fn,
        timeline=timeline,
        poll_interval_sec=poll_interval_sec,
    )

    classification = classify_call_impact(baseline_win, during_win, after_win)

    all_eps: List[str] = []
    for ep in (baseline_win.get("endpoints_observed") or []) + (during_win.get("endpoints_observed") or []) + (after_win.get("endpoints_observed") or []):
        if ep not in all_eps:
            all_eps.append(ep)

    return {
        "target_ip": target_ip,
        "target_port": target_port,
        "sent_packets": probe_res.get("sent_packets", 0),
        "send_errors": probe_res.get("send_errors", 0),
        "replies_received": probe_res.get("replies_received", 0),
        "measured_loss_pct": probe_res.get("measured_loss_pct", "NOT_AVAILABLE"),
        "actual_media_packet_loss": "NOT_AVAILABLE",
        "rtt_ms": probe_res.get("rtt_ms", "NOT_AVAILABLE"),
        "elapsed_ms": probe_res.get("elapsed_ms", 0.0),
        "windows": {
            "BASELINE": baseline_win,
            "DURING": during_win,
            "AFTER": after_win,
        },
        "endpoint_stability": {
            "endpoints_observed": all_eps,
            "endpoint_changed": len(all_eps) > 1,
        },
        "call_states": {
            "BASELINE": baseline_win.get("call_state", "NOT_AVAILABLE"),
            "DURING": during_win.get("call_state", "NOT_AVAILABLE"),
            "AFTER": after_win.get("call_state", "NOT_AVAILABLE"),
        },
        "classification": classification,
        "event_timeline": timeline.events(),
    }


async def run_udp_full_chain(
    link: str,
    window_sec: float,
    loss_pct: float,
    delay_ms: float,
    count: int,
    inspect_call_fn: Callable[[str, float], Awaitable[Dict[str, Any]]],
    loss_step_fn: Optional[Callable[[str, int, float, float, int], Awaitable[Dict[str, Any]]]] = None,
    stun_step_fn: Optional[Callable[[], Awaitable[Dict[str, Any]]]] = None,
    sample_fn: Optional[Callable[[float], Awaitable[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    call_result = await inspect_call_fn(link, window_sec)
    target_ip, target_port = extract_verified_target(call_result)
    active_loss_fn = loss_step_fn or probe_udp_endpoint

    if target_ip and target_port:
        if sample_fn is not None and loss_step_fn is None:
            loss_result = await run_monitored_impact_session(
                target_ip=target_ip,
                target_port=target_port,
                count=count,
                interval_ms=delay_ms,
                sample_fn=sample_fn,
            )
        else:
            loss_result = await active_loss_fn(target_ip, target_port, loss_pct, delay_ms, count)
    else:
        loss_result = {
            "status": "NOT_AVAILABLE",
            "reason": "NO_VERIFIED_TARGET_IP_FROM_CALL",
            "target_ip": "NOT_AVAILABLE",
            "target_port": "NOT_AVAILABLE",
            "measured_loss_pct": "NOT_AVAILABLE",
            "actual_media_packet_loss": "NOT_AVAILABLE",
            "classification": {
                "classification": "INCONCLUSIVE",
                "actual_media_packet_loss": "NOT_AVAILABLE",
                "reasons": ["NO_VERIFIED_TARGET_IP_FROM_CALL"],
            },
            "event_timeline": [],
        }

    stun_result = await stun_step_fn() if stun_step_fn else {"status": "DEFERRED_TO_REAL_UDP"}

    return {
        "target_link": link,
        "window_sec": window_sec,
        "step_1_call_and_ip": call_result,
        "step_2_linked_loss": loss_result,
        "step_3_stun": stun_result,
    }