import { execFile } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";
import { isIP } from "node:net";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

const STREAMER_URL = (process.env.STREAMER_URL || "").replace(/\/+$/, "");
const STREAMER_TOKEN = process.env.STREAMER_TOKEN || "";

export interface EndpointVerdict {
  USER_SUPPLIED_ENDPOINT: string;
  OBSERVED_ENDPOINT: string;
  TELEGRAM_NETWORK_CANDIDATE: string;
  CALL_MEDIA_IP: string;
}

export interface EndpointAnalysisResult {
  timestamp: string;
  sourceInput: string;
  ip: string | null;
  port: number | null;
  endpointSource: string;
  evidenceLevel: string;
  classification: string;
  evidence: unknown[];
  note: string;
  verdict: EndpointVerdict;
  layer1?: Record<string, unknown>;
  layer2?: Record<string, unknown>;
  layer3?: Record<string, unknown>;
  ntgcallsAdapter?: Record<string, unknown>;
}

export const TELEGRAM_LINK_REGEX =
  /https?:\/\/(?:t\.me|telegram\.me)\/(?:c\/\d+(?:\/\d+)?|\+[A-Za-z0-9_-]{4,}|joinchat\/[A-Za-z0-9_-]{4,}|[A-Za-z][A-Za-z0-9_]{3,}(?:\/\d+)?)(?:[/?#][^\s]*)?/i;
const DIRECT_HOST_PORT_REGEX = /^(\d{1,3}(?:\.\d{1,3}){3}):(\d{1,5})(?:\s+(\d+(?:\.\d+)?))?$/;

export function isValidIpv4(ip: string): boolean {
  const parts = ip.split(".");
  if (parts.length !== 4) return false;
  return parts.every((part) => {
    if (!/^\d{1,3}$/.test(part)) return false;
    const num = Number(part);
    return num >= 0 && num <= 255;
  });
}

export function isValidPort(port: number): boolean {
  return Number.isInteger(port) && port >= 1 && port <= 65535;
}

export const MAX_WINDOW_SEC = 10;

export function isValidWindowSec(windowSec: number): boolean {
  return typeof windowSec === "number" && Number.isFinite(windowSec) && windowSec > 0 && windowSec <= MAX_WINDOW_SEC;
}

// زمن Python = مدة الرصد + اتصال MTProto وعدة استعلامات (مهلة كل منها 10 ث) + هامش
export function computeExecTimeoutMs(windowSec: number): number {
  return Math.ceil((windowSec + 45) * 1000);
}

function displayMetric(v: unknown): string {
  if (typeof v === "number" && Number.isFinite(v)) return String(v);
  if (typeof v === "string" && v.trim()) return v;
  return "NOT_AVAILABLE";
}

// نفس venv المساعد في Docker (telethon + psutil مثبتة فيه)، وإلا python3 من النظام.
const STREAMER_VENV_PYTHON = "/opt/streamer-venv/bin/python";
export function defaultPythonBin(): string {
  if (process.env.PYTHON_BIN) return process.env.PYTHON_BIN;
  return existsSync(STREAMER_VENV_PYTHON) ? STREAMER_VENV_PYTHON : "python3";
}

export async function runPythonEndpointAnalyzer(
  link: string,
  windowSec = 2.0,
  pythonBin = defaultPythonBin(),
  scriptPath = process.env.RESOLVER_SCRIPT_PATH || path.join(process.cwd(), "music-bot", "assistant_ip_resolver.py"),
  execFn: typeof execFileAsync = execFileAsync,
): Promise<EndpointAnalysisResult> {
  if (!isValidWindowSec(windowSec)) {
    return {
      timestamp: new Date().toISOString(),
      sourceInput: link,
      ip: null,
      port: null,
      endpointSource: "NOT_VERIFIED",
      evidenceLevel: "NONE",
      classification: "NOT_VERIFIED",
      evidence: [],
      note: "NOT_AVAILABLE: مدة الفحص يجب أن تكون رقماً موجباً بين 0 و10 ثوانٍ",
      verdict: {
        USER_SUPPLIED_ENDPOINT: "NOT_AVAILABLE",
        OBSERVED_ENDPOINT: "NOT_AVAILABLE",
        TELEGRAM_NETWORK_CANDIDATE: "NOT_AVAILABLE",
        CALL_MEDIA_IP: "NOT_AVAILABLE",
      },
    };
  }

  let stdoutText = "";
  try {
    const out = await execFn(pythonBin, [scriptPath, link, String(windowSec)], {
      timeout: computeExecTimeoutMs(windowSec),
      maxBuffer: 2 * 1024 * 1024,
    });
    stdoutText = String(out.stdout ?? "").trim();
  } catch (err: unknown) {
    const timedOut =
      typeof err === "object" &&
      err !== null &&
      (("killed" in err && Boolean((err as { killed?: boolean }).killed)) ||
        ("code" in err && String((err as { code?: unknown }).code) === "ETIMEDOUT"));

    return {
      timestamp: new Date().toISOString(),
      sourceInput: link,
      ip: null,
      port: null,
      endpointSource: "NOT_VERIFIED",
      evidenceLevel: "NONE",
      classification: "NOT_VERIFIED",
      evidence: [],
      note: timedOut
        ? "NOT_AVAILABLE: انتهت المهلة الزمنية لتنفيذ فحص Python"
        : "NOT_AVAILABLE: فشل تنفيذ أداة الفحص في Python",
      verdict: {
        USER_SUPPLIED_ENDPOINT: "NOT_AVAILABLE",
        OBSERVED_ENDPOINT: "NOT_AVAILABLE",
        TELEGRAM_NETWORK_CANDIDATE: "NOT_AVAILABLE",
        CALL_MEDIA_IP: "NOT_AVAILABLE",
      },
    };
  }

  if (!stdoutText) {
    return {
      timestamp: new Date().toISOString(),
      sourceInput: link,
      ip: null,
      port: null,
      endpointSource: "NOT_VERIFIED",
      evidenceLevel: "NONE",
      classification: "NOT_VERIFIED",
      evidence: [],
      note: "NOT_AVAILABLE: لم تُرجع أداة الفحص مخرجات صالحة",
      verdict: {
        USER_SUPPLIED_ENDPOINT: "NOT_AVAILABLE",
        OBSERVED_ENDPOINT: "NOT_AVAILABLE",
        TELEGRAM_NETWORK_CANDIDATE: "NOT_AVAILABLE",
        CALL_MEDIA_IP: "NOT_AVAILABLE",
      },
    };
  }

  let raw: Record<string, unknown>;
  try {
    const parsed = JSON.parse(stdoutText);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("Invalid JSON root");
    }
    raw = parsed as Record<string, unknown>;
  } catch {
    return {
      timestamp: new Date().toISOString(),
      sourceInput: link,
      ip: null,
      port: null,
      endpointSource: "NOT_VERIFIED",
      evidenceLevel: "NONE",
      classification: "NOT_VERIFIED",
      evidence: [],
      note: "NOT_AVAILABLE: تعذر قراءة مخرجات JSON الصالحة من أداة الفحص",
      verdict: {
        USER_SUPPLIED_ENDPOINT: "NOT_AVAILABLE",
        OBSERVED_ENDPOINT: "NOT_AVAILABLE",
        TELEGRAM_NETWORK_CANDIDATE: "NOT_AVAILABLE",
        CALL_MEDIA_IP: "NOT_AVAILABLE",
      },
    };
  }

  const rawIp = typeof raw.ip === "string" && isIP(raw.ip) !== 0 ? raw.ip : null;
  const rawPort =
    typeof raw.port === "number" && isValidPort(raw.port) ? raw.port : null;
  const rawState =
    typeof raw.endpoint_source === "string" ? raw.endpoint_source : "NOT_VERIFIED";
  const allowedStates = new Set([
    "TELEGRAM_NETWORK_CANDIDATE",
    "CALL_ENDPOINT_VERIFIED",
  ]);
  const validEndpoint = Boolean(rawIp && rawPort) && allowedStates.has(rawState);

  const rawVerdict =
    raw.verdict && typeof raw.verdict === "object"
      ? (raw.verdict as Record<string, unknown>)
      : {};

  const verdict: EndpointVerdict = {
    USER_SUPPLIED_ENDPOINT: "NOT_AVAILABLE",
    OBSERVED_ENDPOINT:
      validEndpoint && typeof rawVerdict.OBSERVED_ENDPOINT === "string"
        ? rawVerdict.OBSERVED_ENDPOINT
        : "NOT_AVAILABLE",
    TELEGRAM_NETWORK_CANDIDATE:
      validEndpoint &&
      rawState === "TELEGRAM_NETWORK_CANDIDATE" &&
      typeof rawVerdict.TELEGRAM_NETWORK_CANDIDATE === "string"
        ? rawVerdict.TELEGRAM_NETWORK_CANDIDATE
        : "NOT_AVAILABLE",
    CALL_MEDIA_IP:
      validEndpoint &&
      rawState === "CALL_ENDPOINT_VERIFIED" &&
      typeof rawVerdict.CALL_MEDIA_IP === "string"
        ? rawVerdict.CALL_MEDIA_IP
        : "NOT_AVAILABLE",
  };

  return {
    timestamp: typeof raw.timestamp === "string" ? raw.timestamp : new Date().toISOString(),
    sourceInput: link,
    ip: validEndpoint ? rawIp : null,
    port: validEndpoint ? rawPort : null,
    endpointSource: validEndpoint ? rawState : "NOT_VERIFIED",
    evidenceLevel:
      validEndpoint && typeof raw.evidence_level === "string"
        ? raw.evidence_level
        : "NONE",
    classification:
      typeof raw.classification === "string" ? raw.classification : "NOT_VERIFIED",
    evidence: Array.isArray(raw.evidence) ? raw.evidence : [],
    note:
      typeof raw.note === "string" && raw.note.trim()
        ? raw.note
        : "NOT_AVAILABLE: لم يتم إثبات ارتباط endpoint بمسار المكالمة",
    verdict,
    layer1:
      raw.layer1_mtproto && typeof raw.layer1_mtproto === "object"
        ? (raw.layer1_mtproto as Record<string, unknown>)
        : undefined,
    layer2:
      raw.layer2_udp && typeof raw.layer2_udp === "object"
        ? (raw.layer2_udp as Record<string, unknown>)
        : undefined,
    layer3:
      raw.layer3_media && typeof raw.layer3_media === "object"
        ? (raw.layer3_media as Record<string, unknown>)
        : undefined,
    ntgcallsAdapter:
      raw.ntgcalls_adapter && typeof raw.ntgcalls_adapter === "object"
        ? (raw.ntgcalls_adapter as Record<string, unknown>)
        : undefined,
  };
}

/**
 * Run the resolver on the streamer service (where telethon/psutil, the Telethon
 * session, and the media worker all live) instead of locally. It reuses
 * runPythonEndpointAnalyzer's parsing/failure handling by feeding it the
 * streamer's stdout through a shim that mimics execFile.
 */
export async function runStreamerEndpointAnalyzer(
  link: string,
  windowSec = 2.0,
  chatId?: number | string,
): Promise<EndpointAnalysisResult> {
  const shim = (async (_bin: string, _args: string[], opts?: { timeout?: number }) => {
    const c = new AbortController();
    const t = setTimeout(() => c.abort(), opts?.timeout ?? 60000);
    let res: Response;
    try {
      res = await fetch(`${STREAMER_URL}/call_inspect`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...(STREAMER_TOKEN ? { "X-Token": STREAMER_TOKEN } : {}) },
        body: JSON.stringify(
          chatId !== undefined && chatId !== null
            ? { link, windowSec, chat_id: chatId, autojoin: true }
            : { link, windowSec },
        ),
        signal: c.signal,
      });
    } catch (e) {
      // AbortError → surface as a timeout so the caller shows the timeout note.
      if ((e as { name?: string })?.name === "AbortError") throw { killed: true };
      throw e;
    } finally {
      clearTimeout(t);
    }
    const body = (await res.json().catch(() => null)) as
      | { ok?: boolean; stdout?: string; error?: string }
      | null;
    if (!body || body.ok !== true || typeof body.stdout !== "string") {
      if (body?.error === "timeout") throw { code: "ETIMEDOUT" };
      throw new Error(`streamer call_inspect failed: ${body?.error ?? "no_output"}`);
    }
    return { stdout: body.stdout, stderr: "" };
  }) as unknown as typeof execFileAsync;

  return runPythonEndpointAnalyzer(link, windowSec, "", "", shim);
}

export async function inspectTargetInput(
  inputText: string,
  windowSec = 2.0,
  analyzer?: (link: string, winSec: number) => Promise<EndpointAnalysisResult>,
  chatId?: number | string,
): Promise<EndpointAnalysisResult> {
  const run =
    analyzer ??
    ((link: string, winSec: number) =>
      STREAMER_URL
        ? runStreamerEndpointAnalyzer(link, winSec, chatId)
        : runPythonEndpointAnalyzer(link, winSec));
  const trimmed = (inputText || "").trim();
  const nowIso = new Date().toISOString();

  if (!trimmed) {
    return {
      timestamp: nowIso,
      sourceInput: "",
      ip: null,
      port: null,
      endpointSource: "NOT_VERIFIED",
      evidenceLevel: "NONE",
      classification: "NOT_VERIFIED",
      evidence: [],
      note: "NOT_AVAILABLE: لم يتم إدخال رابط أو عنوان هدف",
      verdict: {
        USER_SUPPLIED_ENDPOINT: "NOT_AVAILABLE",
        OBSERVED_ENDPOINT: "NOT_AVAILABLE",
        TELEGRAM_NETWORK_CANDIDATE: "NOT_AVAILABLE",
        CALL_MEDIA_IP: "NOT_AVAILABLE",
      },
    };
  }

  const directMatch = trimmed.match(DIRECT_HOST_PORT_REGEX);
  if (directMatch) {
    const ipCandidate = directMatch[1];
    const portCandidate = Number(directMatch[2]);
    const parsedWin = directMatch[3] ? Number(directMatch[3]) : windowSec;

    if (!isValidIpv4(ipCandidate) || !isValidPort(portCandidate) || !isValidWindowSec(parsedWin)) {
      return {
        timestamp: nowIso,
        sourceInput: trimmed,
        ip: null,
        port: null,
        endpointSource: "NOT_VERIFIED",
        evidenceLevel: "NONE",
        classification: "NOT_VERIFIED",
        evidence: [],
        note: "NOT_AVAILABLE: عنوان IPv4 أو Port أو مدة الفحص غير صالحة",
        verdict: {
          USER_SUPPLIED_ENDPOINT: "NOT_AVAILABLE",
          OBSERVED_ENDPOINT: "NOT_AVAILABLE",
          TELEGRAM_NETWORK_CANDIDATE: "NOT_AVAILABLE",
          CALL_MEDIA_IP: "NOT_AVAILABLE",
        },
      };
    }

    const supplied = `${ipCandidate}:${portCandidate}`;
    return {
      timestamp: nowIso,
      sourceInput: trimmed,
      ip: null,
      port: null,
      endpointSource: "USER_SUPPLIED_ENDPOINT",
      evidenceLevel: "USER_PROVIDED_ONLY",
      classification: "OBSERVED FACT",
      evidence: [{ type: "user_supplied_endpoint", value: supplied }],
      note: "تم تسجيل العنوان المدخل من المستخدم كـ USER_SUPPLIED_ENDPOINT فقط؛ لا يُعد عنواناً مرصوداً أو عنوان مكالمة صوتية",
      verdict: {
        USER_SUPPLIED_ENDPOINT: supplied,
        OBSERVED_ENDPOINT: "NOT_AVAILABLE",
        TELEGRAM_NETWORK_CANDIDATE: "NOT_AVAILABLE",
        CALL_MEDIA_IP: "NOT_AVAILABLE",
      },
    };
  }

  const linkMatch = trimmed.match(TELEGRAM_LINK_REGEX);
  if (!linkMatch) {
    return {
      timestamp: nowIso,
      sourceInput: trimmed,
      ip: null,
      port: null,
      endpointSource: "NOT_VERIFIED",
      evidenceLevel: "NONE",
      classification: "NOT_VERIFIED",
      evidence: [],
      note: "NOT_AVAILABLE: الرابط غير صالح أو غير مدعوم",
      verdict: {
        USER_SUPPLIED_ENDPOINT: "NOT_AVAILABLE",
        OBSERVED_ENDPOINT: "NOT_AVAILABLE",
        TELEGRAM_NETWORK_CANDIDATE: "NOT_AVAILABLE",
        CALL_MEDIA_IP: "NOT_AVAILABLE",
      },
    };
  }

  return run(linkMatch[0], windowSec);
}

export function formatCallInspectMessage(res: EndpointAnalysisResult): string {
  const l1 = res.layer1 ?? {};
  const callState = typeof l1.call_state === "string" ? l1.call_state : "NOT_VERIFIED";
  const callActive = Boolean(l1.call_active);

  const l3 = res.layer3 && typeof res.layer3 === "object" ? (res.layer3 as Record<string, unknown>) : {};
  const metrics =
    l3.metrics && typeof l3.metrics === "object"
      ? (l3.metrics as Record<string, unknown>)
      : {};

  const loss = displayMetric(metrics.rtp_udp_packet_loss);
  const jitter = displayMetric(metrics.jitter_ms);
  const bitrate = displayMetric(metrics.bitrate_kbps);
  const rtt = displayMetric(metrics.rtt_ms);

  // Local-side truth we CAN obtain: the media worker's own UDP ports + presence.
  const l2 = res.layer2 && typeof res.layer2 === "object" ? (res.layer2 as Record<string, unknown>) : {};
  const lm =
    l2.local_media && typeof l2.local_media === "object" ? (l2.local_media as Record<string, unknown>) : {};
  const mediaPresent = Boolean(lm.present);
  const localPorts = Array.isArray(lm.ports) ? (lm.ports as unknown[]).join(", ") : "";
  const sockCount = typeof lm.socket_count === "number" ? lm.socket_count : 0;

  return [
    "[ /call_inspect — فحص الجلسة والمكالمة ]",
    `الوقت (UTC)                 : ${res.timestamp}`,
    `المصدر                      : ${res.sourceInput}`,
    `حالة المكالمة (Layer 1)     : ${callState} (نشطة مؤكدة: ${callActive ? "نعم" : "لا"})`,
    "",
    "[ وسائط المساعد (المتاح فعلياً) ]",
    `• تدفق وسائط نشط   : ${mediaPresent ? "نعم ✅" : "لا"}`,
    `• بورتات UDP محلية : ${localPorts || "NOT_AVAILABLE"}`,
    `• عدد السوكِتّات    : ${sockCount}`,
    "",
    "[ العنوان البعيد (مسار الصوت) ]",
    `• OBSERVED_ENDPOINT          : ${res.verdict.OBSERVED_ENDPOINT}`,
    `• CALL_MEDIA_IP              : ${res.verdict.CALL_MEDIA_IP}`,
    "  ↳ غير متاح: WebRTC يستخدم UDP غير موصول، فالعنوان البعيد غير مكشوف",
    "    (يحتاج التقاط حزم — صلاحية غير متوفرة على Render).",
    "",
    "[ مؤشرات Layer 3 ]",
    `• Packet Loss : ${loss}`,
    `• Jitter      : ${jitter}`,
    `• Bitrate     : ${bitrate}`,
    `• RTT         : ${rtt}`,
    "",
    `ملاحظة: ${res.note}`,
  ].join("\n");
}
