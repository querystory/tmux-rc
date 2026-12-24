// Live Mode mic tap, each block stamped with its capture time (lm-tap.js, unstamped, stays
// for a page that loaded before this one existed). Served as a real same-origin file, not an
// inline blob: URL —
// WebKit (every iOS browser) refuses a blob: worklet module with "Cross-origin script
// load denied by Cross-Origin Resource Sharing policy", so capture never started on phones.
registerProcessor("lm-tap-at", class extends AudioWorkletProcessor {
  // Each block with when its last sample was captured, on the audio clock (currentTime is the
  // start of this render quantum), so the page can tell how late it handles it.
  process(inputs) {
    const c = inputs[0][0];
    if (c) this.port.postMessage({ samples: c.slice(0), at: currentTime + c.length / sampleRate });
    return true;
  }
});
