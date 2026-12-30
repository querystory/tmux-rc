import { STATES, sum } from './fleet-counts.js';

// Preserve independent pane evidence while applying source gaps only to their known sessions.
export function scopeHistory(scope, samples) {
  if (!scope.tools?.length && !scope.session) return samples;
  return samples.map(s => {
    if (s.n === null) return s;
    const matches = (session, tool) => (!scope.tools?.length || scope.tools.includes(tool)) && (!scope.session || session === scope.session);
    // A pane-bound worker contributes under its harness when its pane is filtered out, in its
    // group too, so a per-tool breakdown (the heatmap's) sums to the sample.
    const bound = g => (g.bound_workers || []).filter(w => !matches(w.pane_session, w.pane_tool));
    const groups = (s.groups || []).filter(g => matches(g.session, g.tool)).map(g => bound(g).length
      ? { ...g, background: sum([g.background, STATES.map((_, i) => bound(g).filter(w => w.state === i).length)]) } : g);
    if (!s.groups) return { ...s, n: null, groups: [], source: 'gap' };
    const missing = Object.hasOwn(s, 'worker_gap_sessions') && (!scope.session || s.worker_gap_sessions?.includes(scope.session) || (s.worker_gap_sessions === null && !groups.length));
    const background = sum(groups.map(g => g.background));
    return { ...s, groups, n: sum(groups.map(g => g.n)),
      foreground: s.foreground == null && !groups.length ? null : sum(groups.map(g => g.foreground)),
      background: missing ? null : Object.hasOwn(s, 'worker_gap_sessions')
        ? background
        : s.background == null && !groups.length ? null : background };
  });
}
