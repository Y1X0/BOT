import { env } from '../config/env';
import { createLogger } from '../core/logger';

const log = createLogger('nsfw');

/** The token the classifier authenticates with (dedicated key, else the HF one). */
function apiKey(): string | undefined {
  return env.NSFW_API_KEY || env.VOICE_ENGINE_HF_TOKEN || undefined;
}

/** True when a key is configured, so the guard can actually run. */
export function nsfwConfigured(): boolean {
  return !!apiKey();
}

export interface NsfwResult {
  nsfw: boolean; // score >= NSFW_THRESHOLD
  score: number; // 0..1 probability the image is pornographic/explicit
}

/**
 * Score an image for explicit content via an external classifier (default: the
 * Hugging Face inference API for Falconsai/nsfw_image_detection).
 *
 * FAIL-OPEN by contract: returns `null` on any missing-key / network / timeout /
 * model-loading / parse error. The caller must treat `null` as "don't delete" —
 * the guard only ever removes content it is positively told is explicit, so a
 * classifier outage can never start deleting the group's normal images.
 */
export async function classifyImage(bytes: Buffer, mime = 'image/jpeg'): Promise<NsfwResult | null> {
  const key = apiKey();
  if (!key) return null; // not configured → no-op
  if (!bytes?.length) return null;

  try {
    const res = await fetch(env.NSFW_API_URL, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${key}`,
        'Content-Type': mime,
        Accept: 'application/json',
      },
      body: new Uint8Array(bytes),
      signal: AbortSignal.timeout(Math.max(2, env.NSFW_TIMEOUT_SEC) * 1000),
    });

    if (!res.ok) {
      // 503 = model cold-loading on HF; anything else is a transient error.
      log.debug({ status: res.status }, 'nsfw classifier non-OK (fail-open)');
      return null;
    }

    // HF image-classification shape: [{label, score}, ...] (sometimes nested once).
    const data = (await res.json()) as unknown;
    const arr = Array.isArray(data) && Array.isArray(data[0]) ? (data[0] as unknown[]) : (data as unknown[]);
    if (!Array.isArray(arr)) return null;

    let score = 0;
    for (const item of arr) {
      const row = item as { label?: string; score?: number };
      const label = String(row.label ?? '').toLowerCase();
      if ((label === 'nsfw' || label === 'porn' || label === 'explicit') && typeof row.score === 'number') {
        score = Math.max(score, row.score);
      }
    }

    return { nsfw: score >= env.NSFW_THRESHOLD, score };
  } catch (err) {
    log.debug({ err }, 'nsfw classify failed (fail-open)');
    return null;
  }
}
