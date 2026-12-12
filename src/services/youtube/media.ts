import { spawn } from 'node:child_process';
import { createWriteStream } from 'node:fs';
import { stat } from 'node:fs/promises';
import { Readable } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { createLogger } from '../../core/logger';

const log = createLogger('youtube:media');

/** Host of a URL, for redacted diagnostics (never log the full signed URL). */
function hostOf(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return '?';
  }
}

/** Shared helpers for the Piped/Invidious HTTP extraction engines. */
export const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36';

export async function fetchJson(
  url: string,
  timeoutMs = 15_000,
): Promise<Record<string, unknown> | Array<unknown> | null> {
  const c = new AbortController();
  const t = setTimeout(() => c.abort(), timeoutMs);
  const host = hostOf(url);
  try {
    const r = await fetch(url, { signal: c.signal, headers: { 'user-agent': UA } });
    if (!r.ok) {
      log.warn({ host, status: r.status }, 'fetchJson non-ok');
      return null;
    }
    return (await r.json()) as Record<string, unknown> | Array<unknown>;
  } catch (err) {
    log.warn({ host, err: String(err).slice(0, 80) }, 'fetchJson error (timeout/network)');
    return null;
  } finally {
    clearTimeout(t);
  }
}

/**
 * Stream a URL to a local file. Returns the number of BYTES written (0 on any
 * failure — still falsy, so `if (!await downloadTo(...))` keeps working). Logs a
 * redacted diagnostic (host + HTTP status + bytes) so we can tell a provider-
 * proxied stream from a direct googlevideo URL that the datacenter IP blocks.
 */
export async function downloadTo(url: string, dest: string, timeoutMs = 120_000): Promise<number> {
  const c = new AbortController();
  const t = setTimeout(() => c.abort(), timeoutMs);
  const host = hostOf(url);
  try {
    const r = await fetch(url, { signal: c.signal, headers: { 'user-agent': UA } });
    if (!r.ok || !r.body) {
      log.warn({ host, status: r.status }, 'media fetch not-ok');
      return 0;
    }
    await pipeline(
      Readable.fromWeb(r.body as Parameters<typeof Readable.fromWeb>[0]),
      createWriteStream(dest),
    );
    const bytes = await stat(dest).then((s) => s.size).catch(() => 0);
    log.info({ host, status: r.status, bytes }, 'media fetch ok');
    return bytes;
  } catch (err) {
    log.warn({ host, err: String(err).slice(0, 80) }, 'media fetch error (timeout/network)');
    return 0;
  } finally {
    clearTimeout(t);
  }
}

/** Transcode any audio file to MP3 with ffmpeg. Returns false on failure. */
export function ffmpegToMp3(input: string, output: string): Promise<boolean> {
  return new Promise((resolve) => {
    const p = spawn('ffmpeg', ['-y', '-i', input, '-vn', '-acodec', 'libmp3lame', '-q:a', '2', output], {
      stdio: 'ignore',
    });
    p.on('error', () => resolve(false));
    p.on('close', (code) => resolve(code === 0));
  });
}

/** Media duration in seconds via ffprobe (null if it can't be determined). */
function probeDurationSec(input: string): Promise<number | null> {
  return new Promise((resolve) => {
    const p = spawn(
      'ffprobe',
      ['-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', input],
      { stdio: ['ignore', 'pipe', 'ignore'] },
    );
    let out = '';
    p.stdout.on('data', (d) => (out += String(d)));
    p.on('error', () => resolve(null));
    p.on('close', () => {
      const n = parseFloat(out.trim());
      resolve(Number.isFinite(n) && n > 0 ? n : null);
    });
  });
}

/**
 * Make an audio file fit under `limitBytes` (Telegram's 50MB bot cap) by
 * re-encoding it to a lower mono CBR bitrate chosen from its duration. Returns a
 * path that fits — the original when it's already small enough, or a new
 * re-encoded file — or null if it still can't fit (e.g. duration unknown, or so
 * long that even 24 kbps exceeds the limit: ~4.8h). A long lecture that used to
 * be rejected now arrives as a smaller MP3 instead of silence.
 */
export async function shrinkAudioToLimit(input: string, limitBytes: number): Promise<string | null> {
  const size = await stat(input).then((s) => s.size).catch(() => 0);
  if (size > 0 && size <= limitBytes) return input;
  const dur = await probeDurationSec(input);
  if (!dur) return null;
  const target = Math.max(24, Math.min(128, Math.floor((limitBytes * 0.9 * 8) / 1000 / dur)));
  const output = `${input.replace(/\.[^.]+$/, '')}.fit${target}k.mp3`;
  const ok = await new Promise<boolean>((resolve) => {
    const p = spawn(
      'ffmpeg',
      ['-y', '-i', input, '-vn', '-ac', '1', '-c:a', 'libmp3lame', '-b:a', `${target}k`, output],
      { stdio: 'ignore' },
    );
    p.on('error', () => resolve(false));
    p.on('close', (code) => resolve(code === 0));
  });
  if (!ok) return null;
  const newSize = await stat(output).then((s) => s.size).catch(() => 0);
  log.info({ from: size, to: newSize, target }, 'shrank audio to fit Telegram limit');
  return newSize > 0 && newSize <= limitBytes ? output : null;
}
