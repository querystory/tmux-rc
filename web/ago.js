// How long ago a page last changed (`s`, epoch seconds), as Scratch says it: its gallery's
// cards and the viewer's bar. A classic script (the sandboxed gallery can load no module from
// the app's origin), so it is `ago` on the global.
globalThis.ago = (s) => { const d = Date.now() / 1000 - s;
  return d < 3600 ? `${Math.max(1, Math.round(d / 60))}m ago` : d < 86400 ? `${Math.round(d / 3600)}h ago`
    : d < 7 * 86400 ? `${Math.round(d / 86400)}d ago` : new Date(s * 1000).toLocaleDateString(); };
