import ipaddress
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
        if isinstance(candidate, str) and ":" in candidate and candidate != "NOT_AVAILABLE":
            host, port_s = candidate.rsplit(":", 1)
            if _is_valid_ip(host) and port_s.isdigit():
                port_i = int(port_s)
                if 1 <= port_i <= 65535:
                    return host, port_i

    raw_ip = call_result.get("ip")
    raw_port = call_result.get("port")
    if _is_valid_ip(raw_ip) and isinstance(raw_port, int) and 1 <= raw_port <= 65535:
        return str(raw_ip), raw_port

    return None, None


async def run_udp_full_chain(
    link: str,
    window_sec: float,
    loss_pct: float,
    delay_ms: float,
    count: int,
    inspect_call_fn: Callable[[str, float], Awaitable[Dict[str, Any]]],
    loss_step_fn: Callable[[str, int, float, float, int], Awaitable[Dict[str, Any]]],
    stun_step_fn: Callable[[], Awaitable[Dict[str, Any]]],
) -> Dict[str, Any]:
    call_result = await inspect_call_fn(link, window_sec)
    target_ip, target_port = extract_verified_target(call_result)

    if target_ip and target_port:
        loss_result = await loss_step_fn(target_ip, target_port, loss_pct, delay_ms, count)
    else:
        loss_result = {
            "status": "NOT_AVAILABLE",
            "reason": "NO_VERIFIED_TARGET_IP_FROM_CALL",
            "target_ip": "NOT_AVAILABLE",
            "target_port": "NOT_AVAILABLE",
            "packet_loss": "NOT_AVAILABLE",
        }

    stun_result = await stun_step_fn()

    return {
        "target_link": link,
        "window_sec": window_sec,
        "step_1_call_and_ip": call_result,
        "step_2_linked_loss": loss_result,
        "step_3_stun": stun_result,
    }