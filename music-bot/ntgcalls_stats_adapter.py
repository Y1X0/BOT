import asyncio
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

try:
    import ntgcalls  # type: ignore
except ImportError:
    ntgcalls = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class MediaSample:
    timestamp: str
    direction: str
    packets_lost: Optional[int] = None
    packets_received: Optional[int] = None
    packets_sent: Optional[int] = None
    bytes_received: Optional[int] = None
    bytes_sent: Optional[int] = None
    jitter_ms: Optional[float] = None
    rtt_ms: Optional[float] = None
    raw_source: str = "NOT_AVAILABLE"


@dataclass
class CallMediaSessionState:
    session_key: str
    chat_id: Optional[int] = None
    call_id: Optional[int] = None
    engine_attached: bool = False
    media_flow_verified: bool = False
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)
    samples: List[MediaSample] = field(default_factory=list)


class NTgCallsStatsAdapter:
    MAX_SESSIONS = 32

    def __init__(
        self,
        stats_provider: Optional[Callable[[Any, Optional[int], Optional[int]], Dict[str, Any]]] = None,
    ) -> None:
        self._stats_provider = stats_provider
        self._sessions: Dict[str, CallMediaSessionState] = {}

    @staticmethod
    def build_session_key(chat_id: Optional[int], call_id: Optional[int]) -> str:
        c_part = str(chat_id) if chat_id is not None else "no_chat"
        call_part = str(call_id) if call_id is not None else "no_call"
        return f"chat:{c_part}::call:{call_part}"

    def discover_api(self) -> Dict[str, Any]:
        ts = _utc_now_iso()
        if ntgcalls is None:
            return {
                "timestamp": ts,
                "classification": "LIMITATION",
                "installed": False,
                "version": None,
                "exposed_symbols": [],
                "candidate_symbol_names": [],
                "stats_api_verifiable": False,
                "note": "مكتبة ntgcalls غير مثبتة في بيئة التشغيل الحالية",
            }

        version = getattr(ntgcalls, "__version__", None) or getattr(ntgcalls, "version", None)
        if callable(version):
            try:
                version = version()
            except Exception:
                version = None

        symbols = [name for name in dir(ntgcalls) if not name.startswith("__")]
        candidate_names = [
            name
            for name in symbols
            if any(k in name.lower() for k in ("stat", "rtc", "metric", "rtt", "jitter", "loss", "bitrate"))
        ]

        # وجود اسم أو رمز في dir() لا يثبت توفر API قابلة للقياس ما لم يُختبر على جلسة حية بمزود قياس
        return {
            "timestamp": ts,
            "classification": "OBSERVED FACT",
            "installed": True,
            "version": str(version) if version is not None else "NOT_AVAILABLE",
            "exposed_symbols": symbols,
            "candidate_symbol_names": sorted(set(candidate_names)),
            "stats_api_verifiable": False,
            "note": (
                "رصد الرموز المتاحة في الوحدة لا يثبت وحده توفر واجهة إحصائيات قابلة للقياس "
                "لارتباطها بحالة جلسة وسائط نشطة"
            ),
        }

    def get_or_create_session(
        self,
        chat_id: Optional[int] = None,
        call_id: Optional[int] = None,
        reset_counters: bool = False,
    ) -> CallMediaSessionState:
        now = _utc_now_iso()
        key = self.build_session_key(chat_id, call_id)
        existing = self._sessions.get(key)

        if existing is None or reset_counters:
            state = CallMediaSessionState(
                session_key=key,
                chat_id=chat_id,
                call_id=call_id,
                engine_attached=False,
                media_flow_verified=False,
                created_at=now,
                updated_at=now,
                samples=[],
            )
            self._sessions[key] = state
            self._evict_old_sessions(keep=key)
            return state

        existing.updated_at = now
        return existing

    def _evict_old_sessions(self, keep: str) -> None:
        # ابقِ آخر MAX_SESSIONS جلسات فقط لمنع نمو الذاكرة
        if len(self._sessions) <= self.MAX_SESSIONS:
            return
        ordered = sorted(
            (k for k in self._sessions if k != keep),
            key=lambda k: self._sessions[k].updated_at,
        )
        for k in ordered[: len(self._sessions) - self.MAX_SESSIONS]:
            del self._sessions[k]

    def reset_session(self, chat_id: Optional[int], call_id: Optional[int]) -> None:
        key = self.build_session_key(chat_id, call_id)
        if key in self._sessions:
            self._sessions[key].samples.clear()
            self._sessions[key].engine_attached = False
            self._sessions[key].media_flow_verified = False
            self._sessions[key].updated_at = _utc_now_iso()

    def mark_engine_attached(self, chat_id: Optional[int], call_id: Optional[int]) -> None:
        # يُستدعى فقط من كود ربط محرك NTgCalls الفعلي بالجلسة
        state = self.get_or_create_session(chat_id=chat_id, call_id=call_id)
        state.engine_attached = True
        state.updated_at = _utc_now_iso()

    def record_sample(
        self,
        chat_id: Optional[int],
        call_id: Optional[int],
        sample: MediaSample,
    ) -> None:
        state = self.get_or_create_session(chat_id=chat_id, call_id=call_id)
        state.samples.append(sample)
        state.updated_at = sample.timestamp
        if (sample.packets_received or 0) > 0 or (sample.packets_sent or 0) > 0:
            state.media_flow_verified = True

    def _empty_direction_block(self) -> Dict[str, Any]:
        return {
            "status": "NOT_AVAILABLE",
            "metrics": {
                "packet_loss": "NOT_AVAILABLE",
                "jitter_ms": "NOT_AVAILABLE",
                "bitrate_kbps": "NOT_AVAILABLE",
                "rtt_ms": "NOT_AVAILABLE",
            },
            "measurement_source": {
                "packet_loss": "NOT_AVAILABLE",
                "jitter_ms": "NOT_AVAILABLE",
                "bitrate_kbps": "NOT_AVAILABLE",
                "rtt_ms": "NOT_AVAILABLE",
            },
        }

    def _build_direction_from_raw(
        self,
        collected: List[Dict[str, Any]],
        direction: str,
    ) -> Dict[str, Any]:
        latest_raw = collected[-1].get("raw") if collected else {}
        dir_data = latest_raw.get(direction) if isinstance(latest_raw, dict) else None
        if not isinstance(dir_data, dict):
            return self._empty_direction_block()

        metrics: Dict[str, Any] = {}
        sources: Dict[str, str] = {}

        p_lost = dir_data.get("packets_lost")
        p_recv = dir_data.get("packets_received")
        if (
            isinstance(p_lost, (int, float))
            and isinstance(p_recv, (int, float))
            and (p_lost + p_recv) > 0
        ):
            metrics["packet_loss"] = round((float(p_lost) / float(p_lost + p_recv)) * 100.0, 4)
            sources["packet_loss"] = "ntgcalls_stats_provider"
        else:
            metrics["packet_loss"] = "NOT_AVAILABLE"
            sources["packet_loss"] = "NOT_AVAILABLE"

        for field_name, out_key in (
            ("jitter_ms", "jitter_ms"),
            ("bitrate_kbps", "bitrate_kbps"),
            ("rtt_ms", "rtt_ms"),
        ):
            val = dir_data.get(field_name)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                metrics[out_key] = round(float(val), 4)
                sources[out_key] = "ntgcalls_stats_provider"
            else:
                metrics[out_key] = "NOT_AVAILABLE"
                sources[out_key] = "NOT_AVAILABLE"

        has_any = any(v != "NOT_AVAILABLE" for v in metrics.values())
        return {
            "status": "PARTIAL_OR_MEASURED" if has_any else "NOT_AVAILABLE",
            "metrics": metrics,
            "measurement_source": sources,
        }

    async def collect_window_async(
        self,
        chat_id: Optional[int] = None,
        call_id: Optional[int] = None,
        engine_handle: Any = None,
        samples_count: int = 2,
        interval_sec: float = 0.25,
    ) -> Dict[str, Any]:
        ts = _utc_now_iso()
        state = self.get_or_create_session(chat_id=chat_id, call_id=call_id)
        api_info = self.discover_api()

        media_path_attached = bool(state.engine_attached and state.media_flow_verified)

        if (
            self._stats_provider is None
            or engine_handle is None
            or chat_id is None
            or call_id is None
        ):
            return {
                "timestamp": ts,
                "session_key": state.session_key,
                "chat_id": state.chat_id,
                "call_id": state.call_id,
                "media_path_attached": media_path_attached,
                "classification": "NOT_AVAILABLE",
                "api_discovery": api_info,
                "directions": {
                    "incoming": self._empty_direction_block(),
                    "outgoing": self._empty_direction_block(),
                },
                "note": (
                    "لا يوجد ارتباط جلسة وسائط نشطة بمزود قياس موثق؛ "
                    "جميع مؤشرات Layer 3 تبقى NOT_AVAILABLE"
                ),
            }

        collected: List[Dict[str, Any]] = []
        for idx in range(max(1, samples_count)):
            raw = self._stats_provider(engine_handle, state.chat_id, state.call_id)
            collected.append({"sample_index": idx, "timestamp": _utc_now_iso(), "raw": raw})
            if idx < samples_count - 1 and interval_sec > 0:
                await asyncio.sleep(interval_sec)

        return {
            "timestamp": _utc_now_iso(),
            "session_key": state.session_key,
            "chat_id": state.chat_id,
            "call_id": state.call_id,
            "media_path_attached": media_path_attached,
            "classification": "OBSERVED FACT",
            "api_discovery": api_info,
            "samples_collected": len(collected),
            "directions": {
                "incoming": self._build_direction_from_raw(collected, "incoming"),
                "outgoing": self._build_direction_from_raw(collected, "outgoing"),
            },
            "note": "تم جمع عينات من مزود الإحصائيات المربوط دون افتراض أي قيم غير متوفرة",
        }


async def main() -> None:
    chat_id_raw = sys.argv[1] if len(sys.argv) >= 2 else os.environ.get("TARGET_CHAT_ID", "")
    call_id_raw = sys.argv[2] if len(sys.argv) >= 3 else os.environ.get("TARGET_CALL_ID", "")
    chat_id = int(chat_id_raw) if chat_id_raw.lstrip("-").isdigit() else None
    call_id = int(call_id_raw) if call_id_raw.isdigit() else None

    adapter = NTgCallsStatsAdapter()
    report = await adapter.collect_window_async(chat_id=chat_id, call_id=call_id, samples_count=1)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
