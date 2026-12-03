"""اختبارات /call_inspect — الحالات الـ13 (جزء Python).

التشغيل: python -m pytest tests/ -q
لا تحتاج اتصالاً بتيليجرام: يُستبدل TelegramClient بعميل وهمي.
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import assistant_ip_resolver as R  # noqa: E402
import ntgcalls_stats_adapter as A  # noqa: E402
from telethon.tl.types import (  # noqa: E402
    Channel,
    ChatPhotoEmpty,
    GroupCall,
    GroupCallDiscarded,
)


def run(coro):
    return asyncio.run(coro)


def make_channel():
    return Channel(id=4471914454, title="t", photo=ChatPhotoEmpty(), date=None, access_hash=1)


def make_active_call():
    return GroupCall(
        id=1234567890, access_hash=2, participants_count=2, unmuted_video_limit=0,
        version=1, title="Group Call",
    )


class FakeFull:
    def __init__(self, call):
        self.full_chat = type("FC", (), {"call": call})()


class FakeClient:
    """عميل وهمي يحاكي استجابات MTProto."""

    def __init__(self, entity=None, listed_call=None, detailed_call=None, detail_exc=None):
        self.entity, self.listed_call = entity, listed_call
        self.detailed_call, self.detail_exc = detailed_call, detail_exc
        self.calls = []

    def is_connected(self):
        return True

    async def connect(self):
        pass

    async def is_user_authorized(self):
        return True

    async def get_entity(self, x):
        self.calls.append(("get_entity", x))
        return self.entity

    async def __call__(self, req):
        name = type(req).__name__
        self.calls.append((name, None))
        if name == "GetFullChannelRequest":
            return FakeFull(self.listed_call)
        if name == "GetGroupCallRequest":
            if self.detail_exc:
                raise self.detail_exc
            return type("GC", (), {"call": self.detailed_call})()
        raise AssertionError(f"unexpected request {name}")


# 1) رابط Telegram صالح
def test_01_valid_link_parsed():
    p = R.parse_telegram_link("https://t.me/c/4471914454/12")
    assert p["valid"] and p["kind"] == "private_channel"
    assert p["peer_id"] == -1004471914454 and p["message_id"] == 12
    assert R.parse_telegram_link("https://t.me/+AbCdEf12")["kind"] == "invite_hash"
    assert R.parse_telegram_link("https://t.me/some_group")["kind"] == "public_username"


def test_01b_cli_arg_order_window():
    assert R.parse_window_sec("2.5") == (True, 2.5)
    assert R.parse_window_sec(None) == (True, 2.0)
    for bad in ("0", "-1", "nan", "inf", "abc", "11"):
        assert R.parse_window_sec(bad)[0] is False, bad


# 2) رابط غير صالح — بدون أي استدعاء MTProto
def test_02_invalid_link_no_mtproto():
    client = FakeClient()
    l1 = run(R.layer1_mtproto_discovery(client, "https://example.com/x"))
    assert l1["ok"] is False and l1["call_active"] is False
    assert client.calls == []


# 4) و5) و7) مكالمة نشطة مؤكدة + مرشح UDP ضمن نطاق تيليجرام + بدون Media Engine
def test_04_05_07_active_call_candidate_not_media_ip(monkeypatch):
    client = FakeClient(make_channel(), make_active_call(), make_active_call())
    l1 = run(R.layer1_mtproto_discovery(client, "https://t.me/c/4471914454"))
    assert l1["call_active"] is True and l1["call_state"] == "ACTIVE_VERIFIED"

    l2 = {
        "ip": "91.108.56.10", "port": 598, "endpoint_state": "TELEGRAM_NETWORK_CANDIDATE",
        "observed_during_active_call": True,
    }
    ntg = run(A.NTgCallsStatsAdapter().collect_window_async(
        chat_id=l1["entity_id"], call_id=l1["call_id"], samples_count=1, interval_sec=0))
    l3 = R.layer3_media_measurements(l1, l2, ntg)
    v = R.build_endpoint_verdict(l1, l2, l3)

    assert l3["states"]["media_path_attached"] is False
    assert v["OBSERVED_ENDPOINT"] == "91.108.56.10:598"
    assert v["TELEGRAM_NETWORK_CANDIDATE"] == "91.108.56.10:598"
    assert v["CALL_MEDIA_IP"] == "NOT_AVAILABLE"
    assert v["USER_SUPPLIED_ENDPOINT"] == "NOT_AVAILABLE"


def test_04b_cidr_matching_ipv4_ipv6():
    assert R.match_telegram_cidr("149.154.167.51") == "149.154.160.0/20"
    assert R.match_telegram_cidr("2001:b28:f23d::a") == "2001:b28:f23d::/48"
    assert R.match_telegram_cidr("8.8.8.8") is None
    assert R.match_telegram_cidr("garbage") is None


# 6) مكالمة منتهية / غير موجودة
@pytest.mark.parametrize("listed,detailed,state", [
    (None, None, "NO_CALL"),
    (GroupCallDiscarded(id=1, access_hash=2, duration=10), None, "DISCARDED"),
    (make_active_call(), GroupCallDiscarded(id=1, access_hash=2, duration=10), "DISCARDED"),
])
def test_06_inactive_call(listed, detailed, state):
    client = FakeClient(make_channel(), listed, detailed)
    l1 = run(R.layer1_mtproto_discovery(client, "https://t.me/c/4471914454"))
    assert l1["call_active"] is False and l1["call_state"] == state
    l2 = run(R.layer2_udp_endpoint_discovery(call_active=False))
    assert l2["endpoint_state"] == "NOT_VERIFIED" and l2["ip"] is None


def test_06b_detail_query_failure_not_active():
    client = FakeClient(make_channel(), make_active_call(), detail_exc=asyncio.TimeoutError())
    l1 = run(R.layer1_mtproto_discovery(client, "https://t.me/c/4471914454"))
    assert l1["call_active"] is False and l1["call_state"] == "DETAIL_QUERY_FAILED"
    assert l1["error_code"] == "TIMEOUT"


# 8) NTgCalls غير مثبت
def test_08_ntgcalls_not_installed(monkeypatch):
    monkeypatch.setattr(A, "ntgcalls", None)
    info = A.NTgCallsStatsAdapter().discover_api()
    assert info["installed"] is False and info["classification"] == "LIMITATION"
    assert info["stats_api_verifiable"] is False


# 9) NTgCalls مثبت بدون API إحصائيات
def test_09_ntgcalls_installed_without_stats(monkeypatch):
    fake = type("M", (), {"get_stats": None, "rtc_metrics": None, "__version__": "2.0"})
    monkeypatch.setattr(A, "ntgcalls", fake)
    ad = A.NTgCallsStatsAdapter()
    info = ad.discover_api()
    assert info["installed"] is True and info["stats_api_verifiable"] is False
    rep = run(ad.collect_window_async(chat_id=1, call_id=2, samples_count=1, interval_sec=0))
    for d in ("incoming", "outgoing"):
        assert set(rep["directions"][d]["metrics"].values()) == {"NOT_AVAILABLE"}


# 12) تغيّر call_id + عدم نمو الذاكرة
def test_12_call_id_change_separates_sessions():
    ad = A.NTgCallsStatsAdapter()
    ad.mark_engine_attached(1, 100)
    ad.record_sample(1, 100, A.MediaSample(timestamp="t", direction="incoming", packets_received=5))
    old = ad.get_or_create_session(1, 100)
    assert old.engine_attached and old.media_flow_verified and len(old.samples) == 1

    new = ad.get_or_create_session(1, 101)
    assert new.session_key != old.session_key
    assert new.samples == [] and not new.engine_attached and not new.media_flow_verified


def test_12b_session_eviction():
    ad = A.NTgCallsStatsAdapter()
    for i in range(ad.MAX_SESSIONS + 20):
        ad.get_or_create_session(1, i)
    assert len(ad._sessions) == ad.MAX_SESSIONS
    assert ad.build_session_key(1, ad.MAX_SESSIONS + 19) in ad._sessions


def test_12c_media_attached_requires_both_flags():
    ad = A.NTgCallsStatsAdapter()
    ad.record_sample(1, 2, A.MediaSample(timestamp="t", direction="incoming", packets_received=5))
    s = ad.get_or_create_session(1, 2)
    assert (s.engine_attached and s.media_flow_verified) is False
    ad.mark_engine_attached(1, 2)
    assert s.engine_attached and s.media_flow_verified


# 13) كل مؤشرات Layer 3 غير متوفرة
def test_13_layer3_all_not_available():
    ntg = run(A.NTgCallsStatsAdapter().collect_window_async(samples_count=1, interval_sec=0))
    l3 = R.layer3_media_measurements({"call_active": True}, {}, ntg)
    assert set(l3["metrics"].values()) == {"NOT_AVAILABLE"}
    assert set(l3["measurement_source"].values()) == {"NOT_AVAILABLE"}


def test_13b_measured_values_pass_through():
    def provider(_h, _c, _k):
        return {"incoming": {"packets_lost": 1, "packets_received": 99, "jitter_ms": 4.2}}

    ad = A.NTgCallsStatsAdapter(stats_provider=provider)
    rep = run(ad.collect_window_async(chat_id=1, call_id=2, engine_handle=object(),
                                      samples_count=1, interval_sec=0))
    l3 = R.layer3_media_measurements({"call_active": True}, {}, rep)
    assert l3["metrics"]["rtp_udp_packet_loss"] == 1.0
    assert l3["metrics"]["jitter_ms"] == 4.2
    assert l3["metrics"]["rtt_ms"] == "NOT_AVAILABLE"


# مسار كامل: نقص بيانات الاعتماد يرجع JSON نظيفاً
def test_full_missing_credentials(monkeypatch):
    for k in ("TG_API_ID", "TG_API_HASH", "TG_STRING_SESSION"):
        monkeypatch.delenv(k, raising=False)
    out = run(R.analyze_telegram_link("https://t.me/c/1", window_sec="2"))
    assert out["layer1_mtproto"]["error_code"] == "MISSING_MTPROTO_CREDENTIALS"
    assert set(out["verdict"].values()) == {"NOT_AVAILABLE"}


def test_full_invalid_window():
    out = run(R.analyze_telegram_link("https://t.me/c/1", window_sec="30"))
    assert out["layer1_mtproto"]["error_code"] == "INVALID_WINDOW_SEC"
