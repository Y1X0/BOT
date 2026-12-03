// اختبارات /call_inspect — الحالات 3 و10 و11 + إصلاحات العرض وIPv6 والمهلة.
import { test, vi } from "vitest";

// The plugin imports the permissions helper (→ Prisma); not needed for these pure tests.
vi.mock("../src/utils/permissions", () => ({ isBotOwner: () => true }));
import assert from "node:assert/strict";
import { parseCallInspectArgs } from "../src/plugins/callinspect";
import {
  computeExecTimeoutMs,
  formatCallInspectMessage,
  inspectTargetInput,
  isValidWindowSec,
  runPythonEndpointAnalyzer,
} from "../src/plugins/callinspect/analyzer";

const ok = (payload: unknown) => async () => ({ stdout: JSON.stringify(payload), stderr: "" });

// 1) ترتيب الوسائط: link ثم windowSec
test("01 passes link then windowSec to python", async () => {
  let seen: string[] = [];
  let seenTimeout = 0;
  const execFn = (async (_bin: string, args: string[], opts: { timeout: number }) => {
    seen = args;
    seenTimeout = opts.timeout;
    return { stdout: "{}", stderr: "" };
  }) as never;
  await runPythonEndpointAnalyzer("https://t.me/c/1", 3, "python3", "r.py", execFn);
  assert.deepEqual(seen, ["r.py", "https://t.me/c/1", "3"]);
  assert.equal(seenTimeout, computeExecTimeoutMs(3));
});

// إصلاح 1: المهلة أكبر دائماً من أطول فحص مسموح
test("timeout always exceeds max window + RPC budget", () => {
  assert.equal(isValidWindowSec(10), true);
  assert.equal(isValidWindowSec(11), false);
  assert.ok(computeExecTimeoutMs(10) >= (10 + 40) * 1000);
});

// 2) رابط غير صالح لا يستدعي Python
test("02 invalid link never calls analyzer", async () => {
  let called = false;
  const r = await inspectTargetInput("https://example.com/x", 2, async () => {
    called = true;
    throw new Error("should not run");
  });
  assert.equal(called, false);
  assert.equal(r.endpointSource, "NOT_VERIFIED");
});

// 3) IP:PORT من المستخدم = USER_SUPPLIED_ENDPOINT فقط
test("03 user supplied endpoint stays separate", async () => {
  const r = await inspectTargetInput("91.108.56.10:598");
  assert.equal(r.verdict.USER_SUPPLIED_ENDPOINT, "91.108.56.10:598");
  assert.equal(r.verdict.OBSERVED_ENDPOINT, "NOT_AVAILABLE");
  assert.equal(r.verdict.CALL_MEDIA_IP, "NOT_AVAILABLE");
  assert.equal(r.ip, null);
  const bad = await inspectTargetInput("999.1.1.1:80");
  assert.equal(bad.verdict.USER_SUPPLIED_ENDPOINT, "NOT_AVAILABLE");
});

// 5) + إصلاح 3: مرشح IPv6 لا يُرمى
test("05 ipv6 telegram candidate is kept, CALL_MEDIA_IP stays N/A", async () => {
  const r = await runPythonEndpointAnalyzer("https://t.me/c/1", 2, "p", "s", ok({
    ip: "2001:b28:f23d::a",
    port: 598,
    endpoint_source: "TELEGRAM_NETWORK_CANDIDATE",
    verdict: {
      OBSERVED_ENDPOINT: "2001:b28:f23d::a:598",
      TELEGRAM_NETWORK_CANDIDATE: "2001:b28:f23d::a:598",
      CALL_MEDIA_IP: "NOT_AVAILABLE",
    },
  }) as never);
  assert.equal(r.ip, "2001:b28:f23d::a");
  assert.equal(r.verdict.TELEGRAM_NETWORK_CANDIDATE, "2001:b28:f23d::a:598");
  assert.equal(r.verdict.CALL_MEDIA_IP, "NOT_AVAILABLE");
});

// 10) فشل subprocess / مهلة
test("10 python failure and timeout handled", async () => {
  const fail = (async () => { throw Object.assign(new Error("x"), { code: 1 }); }) as never;
  const r1 = await runPythonEndpointAnalyzer("https://t.me/c/1", 2, "p", "s", fail);
  assert.match(r1.note, /فشل تنفيذ/);
  const to = (async () => { throw Object.assign(new Error("x"), { killed: true }); }) as never;
  const r2 = await runPythonEndpointAnalyzer("https://t.me/c/1", 2, "p", "s", to);
  assert.match(r2.note, /المهلة/);
});

// 11) JSON غير صالح
test("11 invalid json handled", async () => {
  for (const out of ["not json", "[1,2]", "null"]) {
    const r = await runPythonEndpointAnalyzer("https://t.me/c/1", 2, "p", "s",
      (async () => ({ stdout: out, stderr: "" })) as never);
    assert.equal(r.verdict.CALL_MEDIA_IP, "NOT_AVAILABLE");
    assert.equal(r.endpointSource, "NOT_VERIFIED");
  }
});

// إصلاح 2: القيم الرقمية تُعرض
test("numeric layer3 metrics are displayed", () => {
  const msg = formatCallInspectMessage({
    timestamp: "t", sourceInput: "s", ip: null, port: null, endpointSource: "NOT_VERIFIED",
    evidenceLevel: "NONE", classification: "x", evidence: [], note: "n",
    verdict: { USER_SUPPLIED_ENDPOINT: "NOT_AVAILABLE", OBSERVED_ENDPOINT: "NOT_AVAILABLE",
      TELEGRAM_NETWORK_CANDIDATE: "NOT_AVAILABLE", CALL_MEDIA_IP: "NOT_AVAILABLE" },
    layer3: { metrics: { rtp_udp_packet_loss: 1.5, jitter_ms: 4.2, bitrate_kbps: "NOT_AVAILABLE" } },
  });
  assert.match(msg, /Packet Loss : 1\.5/);
  assert.match(msg, /Jitter      : 4\.2/);
  assert.match(msg, /Bitrate     : NOT_AVAILABLE/);
  assert.match(msg, /RTT         : NOT_AVAILABLE/);
});

test("plugin arg parsing", () => {
  assert.deepEqual(parseCallInspectArgs("/call_inspect https://t.me/c/1 3"), { target: "https://t.me/c/1", windowSec: 3 });
  assert.deepEqual(parseCallInspectArgs("/call_inspect@MyBot 91.108.56.10:598"), { target: "91.108.56.10:598", windowSec: 2 });
  assert.ok("error" in parseCallInspectArgs("/call_inspect"));
  assert.ok("error" in parseCallInspectArgs("/call_inspect https://t.me/c/1 30"));
});
