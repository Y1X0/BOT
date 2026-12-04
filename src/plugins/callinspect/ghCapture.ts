// Drives the GitHub Actions "Capture Call Media Endpoint" workflow from the bot:
// dispatch it, wait for the run, download its result artifact, parse the JSON.
// This is what lets /call_inspect return the real remote media endpoint (which
// Render can't capture) with no manual GitHub steps.
//
// Requires env GH_TOKEN (a token with Actions read+write on the repo). Optional:
// GH_REPO (default Y1X0/BOT), GH_REF (default the deploy branch),
// CAPTURE_WORKFLOW (default capture_call_media.yml).
import AdmZip from 'adm-zip';

const GH_API = 'https://api.github.com';
const REPO = process.env.GH_REPO || 'Y1X0/BOT';
const REF = process.env.GH_REF || 'claude/telegram-group-bot-xenp00';
const WORKFLOW = process.env.CAPTURE_WORKFLOW || 'capture_call_media.yml';

export interface CaptureResult {
  ok: boolean;
  CALL_MEDIA_IP?: string;
  endpoint_kind?: string;
  packets_matched?: number;
  telegram_cidr?: string;
  error?: string;
  note?: string;
  runUrl?: string;
  // Real measurements of the received media stream (capture account ← TG server).
  incoming_packets?: number;
  incoming_bitrate_kbps?: number | string;
  incoming_jitter_ms?: number | string;
  incoming_pps?: number | string;
  status: 'done' | 'not_configured' | 'dispatch_failed' | 'timeout' | 'no_artifact' | 'error';
}

function pickNum(v: unknown): number | string | undefined {
  if (typeof v === 'number') return v;
  if (v === 'NOT_AVAILABLE') return 'NOT_AVAILABLE';
  return undefined;
}

// --- Callback delivery (preferred): Actions POSTs the result straight to the
// bot, so we never depend on downloading an artifact zip. ------------------
interface Pending {
  token: string;
  resolve: (r: CaptureResult) => void;
  timer: ReturnType<typeof setTimeout>;
}
const pending = new Map<string, Pending>();

function parseCaptureRaw(raw: Record<string, unknown>): CaptureResult {
  return {
    ok: raw.ok === true,
    status: 'done',
    CALL_MEDIA_IP: typeof raw.CALL_MEDIA_IP === 'string' ? raw.CALL_MEDIA_IP : 'NOT_AVAILABLE',
    endpoint_kind: typeof raw.endpoint_kind === 'string' ? raw.endpoint_kind : undefined,
    packets_matched: typeof raw.packets_matched === 'number' ? raw.packets_matched : undefined,
    telegram_cidr: typeof raw.telegram_cidr === 'string' ? raw.telegram_cidr : undefined,
    error: typeof raw.error === 'string' ? raw.error : undefined,
    note: typeof raw.note === 'string' ? raw.note : undefined,
    incoming_packets: typeof raw.incoming_packets === 'number' ? raw.incoming_packets : undefined,
    incoming_bitrate_kbps: pickNum(raw.incoming_bitrate_kbps),
    incoming_jitter_ms: pickNum(raw.incoming_jitter_ms),
    incoming_pps: pickNum(raw.incoming_pps),
  };
}

/** Called by the HTTP route when Actions posts a result. Returns false if the
 *  tag/token don't match a pending capture (so the route can 401). */
export function deliverCaptureResult(tag: string, token: string, raw: Record<string, unknown>): boolean {
  const p = pending.get(tag);
  if (!p || p.token !== token) return false;
  clearTimeout(p.timer);
  pending.delete(tag);
  p.resolve(parseCaptureRaw(raw));
  return true;
}

function headers(token: string): Record<string, string> {
  return {
    Authorization: `Bearer ${token}`,
    Accept: 'application/vnd.github+json',
    'X-GitHub-Api-Version': '2022-11-28',
  };
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/**
 * Preferred path: dispatch the workflow with a callback URL, and wait for
 * Actions to POST the result back to the bot (no artifact download needed).
 * botBaseUrl is the bot's public origin (e.g. https://…onrender.com).
 */
export async function runCaptureViaCallback(
  link: string,
  windowSec: number,
  botBaseUrl: string,
  opts: { token?: string; timeoutMs?: number } = {},
): Promise<CaptureResult> {
  const ghToken = opts.token ?? process.env.GH_TOKEN ?? '';
  if (!ghToken) return { ok: false, status: 'not_configured', note: 'GH_TOKEN غير مضبوط على السيرفر' };

  const runTag = `b${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;
  const cbToken = Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2);
  const callbackUrl = `${botBaseUrl.replace(/\/+$/, '')}/capture_result`;

  const waitResult = new Promise<CaptureResult>((resolve) => {
    const timer = setTimeout(() => {
      pending.delete(runTag);
      resolve({ ok: false, status: 'timeout', note: 'لم يصل رد من Actions خلال المهلة' });
    }, opts.timeoutMs ?? 6 * 60 * 1000);
    pending.set(runTag, { token: cbToken, resolve, timer });
  });

  try {
    const res = await fetch(`${GH_API}/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`, {
      method: 'POST',
      headers: { ...headers(ghToken), 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ref: REF,
        inputs: {
          target_input: link,
          window_sec: String(windowSec),
          run_tag: runTag,
          callback_url: callbackUrl,
          callback_token: cbToken,
        },
      }),
    });
    if (res.status !== 204) {
      const p = pending.get(runTag);
      if (p) {
        clearTimeout(p.timer);
        pending.delete(runTag);
      }
      const body = await res.text().catch(() => '');
      return { ok: false, status: 'dispatch_failed', error: `HTTP ${res.status}`, note: body.slice(0, 160) };
    }
  } catch (e) {
    const p = pending.get(runTag);
    if (p) {
      clearTimeout(p.timer);
      pending.delete(runTag);
    }
    return { ok: false, status: 'dispatch_failed', error: (e as Error).message };
  }

  return waitResult;
}

/**
 * Dispatch the capture workflow and wait for its result.
 * Returns a structured CaptureResult; never throws.
 */
export async function runGithubCapture(
  link: string,
  windowSec: number,
  opts: { token?: string; timeoutMs?: number } = {},
): Promise<CaptureResult> {
  const token = opts.token ?? process.env.GH_TOKEN ?? '';
  if (!token) return { ok: false, status: 'not_configured', note: 'GH_TOKEN غير مضبوط على السيرفر' };

  const runTag = `b${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
  const dispatchedAt = Date.now();

  // 1) Dispatch
  try {
    const res = await fetch(`${GH_API}/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`, {
      method: 'POST',
      headers: { ...headers(token), 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ref: REF,
        inputs: { target_input: link, window_sec: String(windowSec), run_tag: runTag },
      }),
    });
    if (res.status !== 204) {
      const body = await res.text().catch(() => '');
      return { ok: false, status: 'dispatch_failed', error: `HTTP ${res.status}`, note: body.slice(0, 160) };
    }
  } catch (e) {
    return { ok: false, status: 'dispatch_failed', error: (e as Error).message };
  }

  // 2) Find the run by its run-name tag (created after we dispatched)
  const deadline = dispatchedAt + (opts.timeoutMs ?? 5 * 60 * 1000);
  let runId: number | null = null;
  let runUrl: string | undefined;
  while (Date.now() < deadline && runId === null) {
    await sleep(4000);
    try {
      const res = await fetch(
        `${GH_API}/repos/${REPO}/actions/workflows/${WORKFLOW}/runs?event=workflow_dispatch&per_page=20`,
        { headers: headers(token) },
      );
      if (!res.ok) continue;
      const data = (await res.json()) as { workflow_runs?: Array<Record<string, unknown>> };
      for (const r of data.workflow_runs ?? []) {
        const name = String(r.name ?? r.display_title ?? '');
        const created = Date.parse(String(r.created_at ?? '')) || 0;
        if (name.includes(runTag) && created >= dispatchedAt - 60_000) {
          runId = Number(r.id);
          runUrl = String(r.html_url ?? '');
          break;
        }
      }
    } catch {
      /* keep polling */
    }
  }
  if (runId === null) return { ok: false, status: 'timeout', note: 'لم يُعثر على تشغيل Actions في الوقت المحدد', runUrl };

  // 3) Wait for the run to complete
  while (Date.now() < deadline) {
    await sleep(5000);
    try {
      const res = await fetch(`${GH_API}/repos/${REPO}/actions/runs/${runId}`, { headers: headers(token) });
      if (!res.ok) continue;
      const r = (await res.json()) as { status?: string; html_url?: string };
      runUrl = r.html_url ?? runUrl;
      if (r.status === 'completed') break;
    } catch {
      /* keep polling */
    }
  }

  // 4) Download the result artifact and parse result.json
  try {
    const listed = await fetch(`${GH_API}/repos/${REPO}/actions/runs/${runId}/artifacts`, {
      headers: headers(token),
    });
    const arts = (await listed.json()) as { artifacts?: Array<{ id: number; name: string }> };
    const art = (arts.artifacts ?? []).find((a) => a.name === 'capture-result');
    if (!art) return { ok: false, status: 'no_artifact', note: 'انتهى التشغيل بدون نتيجة', runUrl };

    // The zip endpoint 302-redirects to a signed blob URL that must be fetched
    // WITHOUT the GitHub auth header. Handle the redirect manually so the auth
    // header isn't re-sent (which the blob store rejects).
    let buf: Buffer;
    const zipRes = await fetch(`${GH_API}/repos/${REPO}/actions/artifacts/${art.id}/zip`, {
      headers: headers(token),
      redirect: 'manual',
    });
    if (zipRes.status >= 300 && zipRes.status < 400) {
      const loc = zipRes.headers.get('location');
      if (!loc) return { ok: false, status: 'error', error: 'no_redirect_location', runUrl };
      const blob = await fetch(loc);
      if (!blob.ok) return { ok: false, status: 'error', error: `blob HTTP ${blob.status}`, runUrl };
      buf = Buffer.from(await blob.arrayBuffer());
    } else if (zipRes.ok) {
      buf = Buffer.from(await zipRes.arrayBuffer());
    } else {
      const t = await zipRes.text().catch(() => '');
      return { ok: false, status: 'error', error: `zip HTTP ${zipRes.status}`, note: t.slice(0, 120), runUrl };
    }
    const entry = new AdmZip(buf).getEntries().find((e) => e.entryName.endsWith('result.json'));
    if (!entry) return { ok: false, status: 'no_artifact', note: 'النتيجة غير موجودة في المخرجات', runUrl };

    const parsed = JSON.parse(entry.getData().toString('utf-8')) as Record<string, unknown>;
    return { ...parseCaptureRaw(parsed), runUrl };
  } catch (e) {
    return { ok: false, status: 'error', error: (e as Error).message, runUrl };
  }
}
