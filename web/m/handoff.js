// Cross-harness session handoff sheet (docs/design/cross-harness-handoff.md):
// Default = AI-compacted editable brief across all 7 harnesses (zero source-quota burn),
// with opt-in Full transcript port for Claude <-> Codex and one-tap fallback on failure.
import { esc } from "./pane-model.js";

export const BRIEF_LIMIT = 10_000;
const utf8Bytes = (s) => new TextEncoder().encode(String(s || "")).length;

export const byteLabel = (n) => (n < 1e6 ? `${Math.max(1, Math.ceil(n / 1e3))} kB` : `${(n / 1e6).toFixed(1)} MB`);

export function vendorSummary(sourceLabel, target, compactor, daemonVendor, size, evidenceKind = "transcript") {
  const what = evidenceKind === "transcript"
    ? (size > 0 ? `a ${byteLabel(size)} transcript` : "the saved transcript")
    : "the pane's visible screen plus up to 2,000 scrollback rows, capped at 32,000 characters";
  if (compactor === "daemon" && daemonVendor) {
    return `Extracts ${what} from ${sourceLabel}, summarizes it via ${daemonVendor}, and lets you review and edit the brief before launching ${target.label} (${target.vendor}). Zero tokens are spent on the source account.`;
  }
  return `Extracts ${what} from ${sourceLabel} and compacts it directly with ${target.label} (${target.vendor}) in no-persist mode — no third vendor sees the transcript. You review and edit the brief before launch.`;
}

export function targetChoices(options, moveTargets, paneId) {
  const from = options.source_harness;
  return (options.targets || []).map((t) => {
    const accts = t.profiled ? moveTargets(paneId, from, t.key) : [];
    let reason = "";
    if (!t.available) reason = `${t.binary} not on PATH`;
    else if (t.profiled && !accts.length) reason = `No signed-in ${t.label} account`;
    return { ...t, accounts: accts, disabled: !!reason, reason };
  });
}

export function setupHandoff({ request, post, accounts, licon, notice, paneUrl, openLaunched, NO_TIMEOUT }) {
  const $ = (id) => document.getElementById(id);
  const dlg = $("move-dialog");
  let box = $("move-handoff");
  if (!box) {
    box = document.createElement("div");
    box.id = "move-handoff";
    box.hidden = true;
    $("move-choices").after(box);
  }
  let S = null;
  let seq = 0;

  const setBusy = (on) => {
    $("move-choices").inert = on;
    box.inert = on;
  };
  const reset = () => {
    S = null;
    seq++;
    box.hidden = true;
    box.replaceChildren();
    $("move-choices").hidden = false;
    setBusy(false);
  };
  dlg.addEventListener("close", reset);

  const failed = (what, maybe, error) =>
    notice(error.status === undefined ? `Connection lost; ${maybe}` : `Could not ${what}: ${error.detail || error.message}`, 6000);

  const go = (id) => {
    dlg.close();
    openLaunched(id);
  };

  function showChoices(what, rows) {
    box.hidden = true;
    box.replaceChildren();
    $("move-choices").hidden = false;
    $("move-what").textContent = what;
    $("move-choices").replaceChildren(...rows.map(([label, sub, act, disabled]) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.disabled = !!disabled;
      btn.innerHTML = `<span><strong>${label}</strong><small></small></span>${disabled ? "" : licon("chevron")}`;
      btn.querySelector("small").textContent = sub || "";
      if (!disabled && act) {
        btn.onclick = async () => {
          if ($("move-choices").inert) return;
          setBusy(true);
          try { await act(); } finally {
            setBusy(false);
            $("move-choices").firstElementChild?.focus();
          }
        };
      }
      return btn;
    }));
  }

  async function loadModels(target, acct, mine) {
    if (!target.launcher || !S?.options?.cwd) return;
    try {
      const r = await post("/api/launchers/models", {
        launcher: target.launcher,
        cwd: S.options.cwd,
        account: acct?.dir || null,
      });
      if (mine !== seq || !S || S.target?.key !== target.key) return;
      S.models = Array.isArray(r.models) ? r.models : [];
      if (S.step === "configure" && S.mode === "handoff") renderConfigure();
    } catch { /* default model always stays available */ }
  }

  function renderTargets() {
    S.step = "targets";
    const items = targetChoices(S.options, accounts.moveTargets, S.pane.pane_id);
    $("move-title").textContent = "Move to another agent";
    showChoices("Pick the agent to continue this work in a new window. This window keeps running until you exit it.", items.map((t) => {
      const sub = t.disabled ? t.reason
        : t.accounts.length > 1 ? `${t.vendor} · ${t.accounts.length} accounts`
        : t.accounts.length === 1 ? `${t.vendor} · ${t.accounts[0].name}` : t.vendor;
      return [esc(t.label), sub, () => pickTarget(t), t.disabled];
    }));
  }

  function pickTarget(t) {
    S.target = t;
    S.models = [];
    S.model = "";
    S.focus = "";
    S.brief = "";
    S.preview = null;
    S.nativeError = "";
    S.canNative = (S.options.native_targets || []).includes(t.key);
    S.mode = "handoff";
    const daemonOk = !!S.options.daemon_vendor;
    S.compactor = daemonOk ? "daemon" : (t.target_compact ? "target" : "daemon");
    if (t.accounts.length > 1) return renderAccounts();
    S.account = t.accounts[0] || null;
    loadModels(t, S.account, ++seq);
    renderConfigure();
  }

  function renderAccounts() {
    S.step = "account";
    $("move-title").textContent = `Move to ${S.target.label}`;
    showChoices(`Which ${S.target.label} account should it move to?`, [
      ...S.target.accounts.map((p) => [accounts.chip(p), p.sub, () => {
        S.account = p;
        loadModels(S.target, p, ++seq);
        renderConfigure();
      }]),
      ["Back", "Pick a different agent", () => renderTargets()],
    ]);
  }

  function renderConfigure() {
    S.step = "configure";
    const t = S.target, acct = S.account, opts = S.options;
    const daemonOk = !!opts.daemon_vendor, targetOk = !!t.target_compact;
    $("move-title").textContent = `Move to ${t.label}`;
    $("move-what").textContent = "";
    $("move-choices").hidden = true;
    box.hidden = false;
    const modeRow = S.canNative
      ? `<div class="hf-sec"><span class="hf-label">Method</span><div class="acct-seg">`
        + `<button type="button" data-mode="handoff" aria-pressed="${S.mode === "handoff"}">AI Handoff</button>`
        + `<button type="button" data-mode="native" aria-pressed="${S.mode === "native"}">Full transcript</button></div></div>`
      : "";
    if (S.mode === "native") {
      const sizeTxt = opts.size ? ` (a ${byteLabel(opts.size)} transcript)` : "";
      const trimNote = t.key === "claude"
        ? " A long conversation keeps its first request and the newest turns that fit, and a very long turn only its start."
        : "";
      const canFallback = daemonOk || targetOk;
      box.innerHTML = modeRow
        + `<p class="acct-note">Sends this conversation, tool output included${sizeTxt}, to ${esc(t.vendor)} and resumes it in ${esc(t.label)}${acct ? ` on ${esc(acct.name)}` : ""}, in a new window in ${esc(S.pane.session)}. Messages carry over word for word; tool calls and output as notes cut to 4,000 characters; reasoning stays behind.${trimNote} This window keeps running until you exit it.</p>`
        + (S.nativeError ? `<p class="acct-msg err" role="alert">${esc(S.nativeError)}</p>` : "")
        + `<div class="acct-btns"><button type="button" class="ghost" data-back>Back</button>`
        + (S.nativeError && canFallback ? `<button type="button" class="primary" data-fallback>Fall back to AI Handoff</button>` : "")
        + `<button type="button" class="${S.nativeError && canFallback ? "" : "primary"}" data-native-go>Send to ${esc(t.vendor)} and start</button></div>`;
    } else {
      const modelRow = S.models.length
        ? `<label class="hf-label" for="hf-model">Model (optional)</label><select id="hf-model"><option value="">Default model</option>`
          + S.models.map((m) => `<option value="${esc(m)}"${m === S.model ? " selected" : ""}>${esc(m)}</option>`).join("") + `</select>`
        : "";
      const compWhy = !daemonOk && !targetOk
        ? `<p class="acct-msg err">No compactor is available: daemon LLM is disabled and ${esc(t.label)} does not support verified tool-free compaction.</p>`
        : !targetOk ? `<small class="acct-else">Target-only is unavailable for ${esc(t.label)}.</small>`
        : !daemonOk ? `<small class="acct-else">Daemon LLM is unavailable; using ${esc(t.label)} directly.</small>` : "";
      const canBuild = (S.compactor === "daemon" && daemonOk) || (S.compactor === "target" && targetOk);
      box.innerHTML = modeRow
        + `<label class="hf-label" for="hf-focus">Focus note (optional)</label>`
        + `<input id="hf-focus" class="hf-input" maxlength="1000" value="${esc(S.focus)}" placeholder="e.g. Skip exploration, finish the failing test">`
        + modelRow
        + `<div class="hf-sec"><span class="hf-label">Compactor</span><div class="acct-seg">`
        + `<button type="button" data-comp="daemon" aria-pressed="${S.compactor === "daemon"}"${daemonOk ? "" : " disabled"}>Daemon LLM</button>`
        + `<button type="button" data-comp="target" aria-pressed="${S.compactor === "target"}"${targetOk ? "" : " disabled"}>Target only</button></div>${compWhy}</div>`
        + `<p class="acct-note">${esc(vendorSummary(opts.source_harness || "source", t, S.compactor, opts.daemon_vendor, opts.size, opts.evidence_kind))}</p>`
        + (S.error ? `<p class="acct-msg err" role="alert">${esc(S.error)}</p>` : "")
        + `<div class="acct-btns"><button type="button" class="ghost" data-back>Back</button>`
        + `<button type="button" class="primary" data-preview${canBuild ? "" : " disabled"}>Build handoff brief</button></div>`;
    }
    bindConfigure();
  }

  function bindConfigure() {
    box.querySelectorAll("[data-mode]").forEach((b) => {
      b.onclick = () => { S.mode = b.dataset.mode; S.error = ""; renderConfigure(); };
    });
    box.querySelectorAll("[data-comp]").forEach((b) => {
      b.onclick = () => { S.compactor = b.dataset.comp; S.error = ""; renderConfigure(); };
    });
    const focus = box.querySelector("#hf-focus");
    if (focus) focus.oninput = () => { S.focus = focus.value; };
    const model = box.querySelector("#hf-model");
    if (model) model.onchange = () => { S.model = model.value; };
    const back = box.querySelector("[data-back]");
    if (back) back.onclick = () => (S.target.accounts.length > 1 ? renderAccounts() : renderTargets());
    const preview = box.querySelector("[data-preview]");
    if (preview) preview.onclick = buildPreview;
    const nativeGo = box.querySelector("[data-native-go]");
    if (nativeGo) nativeGo.onclick = runNative;
    // Fallback opens the AI Handoff configuration first so the user sees the compactor
    // recipient before any transcript is sent to another vendor.
    const fb = box.querySelector("[data-fallback]");
    if (fb) fb.onclick = () => {
      S.mode = "handoff";
      S.error = "";
      if (S.compactor === "daemon" && !S.options.daemon_vendor && S.target.target_compact) S.compactor = "target";
      renderConfigure();
    };
  }

  async function buildPreview() {
    const mine = seq;
    S.error = "";
    setBusy(true);
    const btn = box.querySelector("[data-preview]");
    if (btn) btn.textContent = "Building brief…";
    try {
      const r = await post(paneUrl(S.pane.pane_id, "handoff/preview"), {
        birth: S.pane.birth,
        agent: S.target.key,
        dir: S.account?.dir || "",
        session_id: S.options.session_id || "",
        agent_token: S.options.agent_token || "",
        expected_evidence: S.options.evidence_kind || "",
        compactor: S.compactor,
        focus: S.focus,
      }, NO_TIMEOUT);
      if (mine !== seq || !S) return;
      S.preview = r;
      S.brief = r.brief;
      renderReview();
    } catch (error) {
      if (mine !== seq || !S) return;
      S.error = error.status === undefined ? "Connection lost while building the brief." : (error.detail || error.message);
      renderConfigure();
    } finally {
      if (mine === seq) setBusy(false);
    }
  }

  function renderReview() {
    S.step = "review";
    const p = S.preview, t = S.target;
    const srcMeta = p.used_screen ? "From screen capture" : `From transcript · ${p.source_turns} turns`;
    const meta = [srcMeta, p.truncated ? "trimmed to budget" : "", p.vendors?.join(" → ")].filter(Boolean).join(" · ");
    $("move-title").textContent = `Review brief for ${t.label}`;
    $("move-what").textContent = "";
    $("move-choices").hidden = true;
    box.hidden = false;
    box.innerHTML = `<p class="acct-note">${esc(meta)}</p>`
      + `<label class="hf-label" for="hf-brief">Editable handoff brief <small id="hf-size"></small></label>`
      + `<textarea id="hf-brief" class="hf-brief" rows="12" spellcheck="false"></textarea>`
      + `<p id="hf-over" class="acct-msg err" role="alert" hidden>Shorten the brief to ${byteLabel(BRIEF_LIMIT)} or less before starting.</p>`
      + (S.error ? `<p class="acct-msg err" role="alert">${esc(S.error)}</p>` : "")
      + `<div class="acct-btns"><button type="button" class="ghost" data-back>Back</button>`
      + `<button type="button" data-rebuild>Rebuild</button>`
      + `<button type="button" class="primary" data-launch>Start in ${esc(t.label)}</button></div>`;
    const area = box.querySelector("#hf-brief");
    const sizeEl = box.querySelector("#hf-size");
    const overEl = box.querySelector("#hf-over");
    const launchBtn = box.querySelector("[data-launch]");
    area.value = S.brief;
    const updateCount = () => {
      S.brief = area.value;
      const trimmed = S.brief.trim();
      const effective = trimmed.startsWith("-") ? `Handoff:\n\n${trimmed}` : trimmed;
      const n = utf8Bytes(effective);
      const over = n > BRIEF_LIMIT;
      sizeEl.textContent = `${byteLabel(n)} / ${byteLabel(BRIEF_LIMIT)}`;
      if (overEl) overEl.hidden = !over;
      launchBtn.disabled = !trimmed || over;
    };
    updateCount();
    area.oninput = updateCount;
    box.querySelector("[data-back]").onclick = renderConfigure;
    box.querySelector("[data-rebuild]").onclick = buildPreview;
    launchBtn.onclick = launchHandoff;
  }

  async function launchHandoff() {
    const mine = seq;
    S.error = "";
    setBusy(true);
    const btn = box.querySelector("[data-launch]");
    if (btn) btn.textContent = "Starting…";
    try {
      const r = await post(paneUrl(S.pane.pane_id, "move"), {
        mode: "handoff",
        dir: S.account?.dir || "",
        birth: S.pane.birth,
        session_id: S.options.session_id || "",
        agent_token: S.options.agent_token || "",
        expected_evidence: S.options.evidence_kind || "",
        agent: S.target.key,
        compactor: S.compactor,
        focus: S.focus,
        brief: S.brief,
        model: S.model || null,
      }, NO_TIMEOUT);
      if (mine !== seq || !S) return;
      renderDone(r.pane_id, r.warning, r.started !== false);
    } catch (error) {
      if (mine !== seq || !S) return;
      S.error = error.status === undefined ? "Connection lost; check for a new window before trying again." : (error.detail || error.message);
      renderReview();
    } finally {
      if (mine === seq) setBusy(false);
    }
  }

  async function runNative() {
    const mine = seq;
    S.nativeError = "";
    setBusy(true);
    const btn = box.querySelector("[data-native-go]");
    if (btn) btn.textContent = "Moving…";
    try {
      const r = await post(paneUrl(S.pane.pane_id, "move"), {
        mode: "native",
        dir: S.account?.dir || "",
        birth: S.pane.birth,
        session_id: S.options.session_id,
        agent_token: S.options.agent_token || "",
        agent: S.target.key,
      }, NO_TIMEOUT);
      if (mine !== seq || !S) return;
      renderDone(r.pane_id, r.warning, r.started !== false);
    } catch (error) {
      if (mine !== seq || !S) return;
      S.nativeError = error.status === undefined
        ? "Connection lost; the move may have completed. Look for its new window before falling back."
        : `Native import failed (${error.detail || error.message}). You can switch to AI Handoff instead.`;
      renderConfigure();
    } finally {
      if (mine === seq) setBusy(false);
    }
  }

  function renderDone(newPaneId, warning = "", started = true) {
    const t = S.target, acct = S.account;
    const canExit = Boolean(started && S.options.can_exit);
    $("move-title").textContent = started ? `Moved to ${t.label}` : `Starting ${t.label}`;
    const note = warning ? ` Note: ${warning}.` : "";
    const lead = !started
      ? `${t.label} was opened${acct ? ` on ${acct.name}` : ""} in a new window, but has not finished starting yet. Check the new window before closing this one.${note}`
      : canExit
        ? `${t.label} is running it${acct ? ` on ${acct.name}` : ""} in a new window. This window still runs until it exits.${note}`
        : `${t.label} is running it${acct ? ` on ${acct.name}` : ""} in a new window. Close the old window manually when you are ready.${note}`;
    const choices = [["Go to the new window", "", () => go(newPaneId)]];
    if (canExit) {
      choices.push(["Exit the old pane", "Types /exit here, then goes to the new window", async () => {
        try {
          await post(paneUrl(S.pane.pane_id, "exit"), {
            birth: S.pane.birth,
            session_id: S.options.session_id || "",
            agent_token: S.options.agent_token || "",
          });
        } catch (error) {
          failed("exit the old pane", "the old pane may have exited.", error);
        }
        go(newPaneId);
      }]);
    }
    showChoices(lead, choices);
  }

  async function open(pane) {
    if (!pane) return;
    reset();
    const mine = ++seq;
    if (!await accounts.refresh() || mine !== seq) {
      if (mine === seq) notice("Could not load the accounts.", 6000);
      return;
    }
    let options;
    try {
      options = await request(`${paneUrl(pane.pane_id, "handoff/options")}?birth=${encodeURIComponent(pane.birth ?? "")}`);
    } catch (error) {
      if (mine === seq) failed("load handoff options", "nothing was moved.", error);
      return;
    }
    if (mine !== seq) return;
    S = { pane, options, step: "targets" };
    renderTargets();
    dlg.showModal();
  }

  return { open, reset };
}
