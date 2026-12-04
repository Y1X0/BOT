import asyncio
import socket
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from udp_full_pipeline import (
    ImpactTimeline,
    classify_call_impact,
    run_monitored_impact_session,
    run_udp_full_chain,
    send_udp_probe_sync,
    summarize_window_samples,
)


class UdpImpactMonitoringTests(unittest.TestCase):
    def test_zero_replies_does_not_claim_packet_loss(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        res = send_udp_probe_sync("127.0.0.1", port, count=3, interval_ms=5.0, timeout_sec=0.05)
        self.assertEqual(res["sent_packets"], 3)
        self.assertEqual(res["replies_received"], 0)
        self.assertEqual(res["measured_loss_pct"], "NOT_AVAILABLE")
        self.assertEqual(res["actual_media_packet_loss"], "NOT_AVAILABLE")

    def test_classification_call_disconnected(self) -> None:
        base = summarize_window_samples("BASELINE", 0.0, 1.0, [{"incoming_pps": 50.0, "incoming_bitrate_kbps": 64.0, "incoming_jitter_ms": 5.0, "call_state": "CONNECTED"}])
        dur = summarize_window_samples("DURING", 1.0, 2.0, [{"incoming_pps": 0.0, "incoming_bitrate_kbps": 0.0, "incoming_jitter_ms": 5.0, "call_state": "DISCONNECTED"}])
        aft = summarize_window_samples("AFTER", 2.0, 3.0, [{"incoming_pps": 0.0, "incoming_bitrate_kbps": 0.0, "incoming_jitter_ms": 5.0, "call_state": "DISCONNECTED"}])
        out = classify_call_impact(base, dur, aft)
        self.assertEqual(out["classification"], "CALL_DISCONNECTED")
        self.assertEqual(out["actual_media_packet_loss"], "NOT_AVAILABLE")

    def test_classification_media_interrupted_and_recovered(self) -> None:
        base = summarize_window_samples("BASELINE", 0.0, 1.0, [{"incoming_pps": 50.0, "incoming_bitrate_kbps": 64.0, "incoming_jitter_ms": 4.0, "call_state": "CONNECTED"}])
        dur = summarize_window_samples("DURING", 1.0, 2.0, [{"incoming_pps": 0.0, "incoming_bitrate_kbps": 0.0, "incoming_jitter_ms": 4.0, "call_state": "CONNECTED"}])
        aft_interrupted = summarize_window_samples("AFTER", 2.0, 3.0, [{"incoming_pps": 0.0, "incoming_bitrate_kbps": 0.0, "incoming_jitter_ms": 4.0, "call_state": "CONNECTED"}])
        aft_recovered = summarize_window_samples("AFTER", 2.0, 3.0, [{"incoming_pps": 49.0, "incoming_bitrate_kbps": 63.0, "incoming_jitter_ms": 4.5, "call_state": "CONNECTED"}])

        self.assertEqual(classify_call_impact(base, dur, aft_interrupted)["classification"], "MEDIA_INTERRUPTED")
        self.assertEqual(classify_call_impact(base, dur, aft_recovered)["classification"], "RECOVERED")

    def test_classification_media_degraded_and_no_significant_change(self) -> None:
        base = summarize_window_samples("BASELINE", 0.0, 1.0, [{"incoming_pps": 50.0, "incoming_bitrate_kbps": 64.0, "incoming_jitter_ms": 4.0, "call_state": "CONNECTED"}])
        dur_deg = summarize_window_samples("DURING", 1.0, 2.0, [{"incoming_pps": 50.0, "incoming_bitrate_kbps": 64.0, "incoming_jitter_ms": 25.0, "call_state": "CONNECTED"}])
        aft_deg = summarize_window_samples("AFTER", 2.0, 3.0, [{"incoming_pps": 50.0, "incoming_bitrate_kbps": 64.0, "incoming_jitter_ms": 24.0, "call_state": "CONNECTED"}])
        aft_same = summarize_window_samples("AFTER", 2.0, 3.0, [{"incoming_pps": 50.0, "incoming_bitrate_kbps": 64.0, "incoming_jitter_ms": 4.2, "call_state": "CONNECTED"}])

        self.assertEqual(classify_call_impact(base, dur_deg, aft_deg)["classification"], "MEDIA_DEGRADED")
        self.assertEqual(classify_call_impact(base, base, aft_same)["classification"], "NO_SIGNIFICANT_CHANGE")

    def test_classification_inconclusive_on_capture_loss_or_missing_state(self) -> None:
        base = summarize_window_samples("BASELINE", 0.0, 1.0, [{"incoming_pps": 50.0, "incoming_bitrate_kbps": 64.0, "incoming_jitter_ms": 4.0, "call_state": "NOT_AVAILABLE"}])
        dur = summarize_window_samples("DURING", 1.0, 2.0, [{"incoming_pps": 0.0, "incoming_bitrate_kbps": 0.0, "incoming_jitter_ms": 4.0, "call_state": "DISCONNECTED"}])
        aft = summarize_window_samples("AFTER", 2.0, 3.0, [{"incoming_pps": 50.0, "incoming_bitrate_kbps": 64.0, "incoming_jitter_ms": 4.0, "call_state": "NOT_AVAILABLE"}])
        # Without a reliable CONNECTED baseline call_state, DISCONNECTED is not claimed
        self.assertNotEqual(classify_call_impact(base, dur, aft)["classification"], "CALL_DISCONNECTED")

        interrupted_win = summarize_window_samples("DURING", 1.0, 2.0, [], capture_interrupted=True)
        self.assertEqual(classify_call_impact(base, interrupted_win, aft)["classification"], "INCONCLUSIVE")

    def test_integration_monitored_session_and_non_overlapping_windows(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        async def _sample(_t: float) -> dict:
            return {
                "incoming_pps": 48.0,
                "incoming_bitrate_kbps": 60.0,
                "incoming_jitter_ms": 3.5,
                "packets_matched": 12,
                "media_endpoint": f"127.0.0.1:{port}",
                "call_state": "CONNECTED",
            }

        async def _inspect(_link: str, _win: float) -> dict:
            return {"verdict": {"CALL_MEDIA_IP": f"127.0.0.1:{port}"}}

        chain = asyncio.run(
            run_udp_full_chain(
                link="https://t.me/testgroup",
                window_sec=2.0,
                loss_pct=0.0,
                delay_ms=5.0,
                count=2,
                inspect_call_fn=_inspect,
                sample_fn=_sample,
            )
        )
        step2 = chain["step_2_linked_loss"]
        wins = step2["windows"]
        self.assertLessEqual(wins["BASELINE"]["t_end_mono"], wins["DURING"]["t_start_mono"])
        self.assertLessEqual(wins["DURING"]["t_end_mono"], wins["AFTER"]["t_start_mono"])

        event_types = [ev["event_type"] for ev in step2["event_timeline"]]
        self.assertIn("PHASE_START", event_types)
        self.assertIn("PHASE_END", event_types)
        self.assertIn("PROBE_SENT", event_types)
        self.assertEqual(step2["actual_media_packet_loss"], "NOT_AVAILABLE")


if __name__ == "__main__":
    unittest.main()