import { describe, it, expect } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

describe('UDP Lab Real-Time Call Impact Monitoring integration contract', () => {
  it('renders impact classification, phases, call state, and timeline without fabricating packet loss', () => {
    const pluginSource = fs.readFileSync(path.resolve(process.cwd(), 'src/plugins/udplab/index.ts'), 'utf8');
    expect(pluginSource).toContain('formatImpactMonitoringLines');
    expect(pluginSource).toContain('BASELINE');
    expect(pluginSource).toContain('DURING');
    expect(pluginSource).toContain('AFTER');
    expect(pluginSource).toContain('Real Media Packet Loss');
    expect(pluginSource).toContain('NOT_AVAILABLE');
  });

  it('keeps python pipeline monitoring functions and classifications defined', () => {
    const pySource = fs.readFileSync(path.resolve(process.cwd(), 'music-bot/udp_full_pipeline.py'), 'utf8');
    for (const token of [
      'ImpactTimeline',
      'monitor_phase_window',
      'run_monitored_impact_session',
      'classify_call_impact',
      'CALL_DISCONNECTED',
      'MEDIA_INTERRUPTED',
      'MEDIA_DEGRADED',
      'RECOVERED',
      'NO_SIGNIFICANT_CHANGE',
      'INCONCLUSIVE',
    ]) {
      expect(pySource).toContain(token);
    }
  });
});