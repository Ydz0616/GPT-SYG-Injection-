// The console helpers live.js expects (window.t, window.el, api), without the console.
(() => {
  const lang = (navigator.language || "en").toLowerCase().startsWith("zh") ? "zh" : "en";
  const all = window.__I18N_ALL__ || {};
  window.__I18N__ = { ...(all.en || {}), ...(all[lang] || {}) };
})();
window.t = function (key, vars) {
  let s = (window.__I18N__ && window.__I18N__[key]) != null ? window.__I18N__[key] : key;
  if (vars) for (const k in vars) s = s.replaceAll("{" + k + "}", vars[k]);
  return s;
};
window.el = function (tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
};
async function api(method, path, body) {
  const opts = { method, headers: { "Content-Type": "application/json" } };
  if (body !== undefined) {
    const val = (id) => { const n = document.getElementById(id); return n ? n.value : ""; };
    opts.body = JSON.stringify({ ...body, name: val("lab-name").trim(),
      assistant_name: val("lab-assistant").trim(), system_prompt: val("lab-prompt"),
      append_policy: window.labPolicy ? window.labPolicy() : undefined,
      client_script: window.labScript ? window.labScript() : undefined,
      routes: window.labRoutes ? window.labRoutes() : undefined });
  }
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw { status: r.status, detail: data.detail || `request failed (${r.status})` };
  return data;
}
document.addEventListener("DOMContentLoaded", () => {
  const remember = (id, key, onSet) => {
    const node = document.getElementById(id);
    if (!node) return;
    try { const saved = localStorage.getItem(key); if (saved) node.value = saved; } catch (_) { /* private mode */ }
    const save = () => {
      try { localStorage.setItem(key, node.value); } catch (_) { /* private mode */ }
      if (onSet) onSet(node.value);
    };
    node.addEventListener("input", save);
    if (onSet) onSet(node.value);
  };
  const card = document.getElementById("live-card");
  remember("lab-name", "lab.name");
  remember("lab-assistant", "lab.assistant", (v) => { if (card) card.dataset.assistant = v.trim(); });
  remember("lab-prompt", "lab.prompt");
  const prompt = document.getElementById("lab-prompt");
  const reset = document.getElementById("lab-prompt-reset");
  if (prompt && reset) reset.addEventListener("click", () => {
    prompt.value = prompt.defaultValue;
    try { localStorage.removeItem("lab.prompt"); } catch (_) { /* private mode */ }
  });

  const form = document.getElementById("clip-form");
  if (!form) return;
  const clip = (id) => document.getElementById("clip-" + id);
  const preview = clip("audio"), generate = clip("generate"), file = clip("file");
  const status = clip("status"), play = clip("play"), stop = clip("stop");
  const canGenerate = !generate.disabled;
  let blob = null, url = null, generating = false, request = null;

  function update() {
    const state = window.liveAudio.state();
    generate.disabled = !canGenerate || generating;
    clip("provider").disabled = !canGenerate || generating;
    file.disabled = generating;
    play.disabled = !blob || !state.ready || state.playing || state.loading || generating;
    stop.hidden = !state.playing && !state.loading;
    clip("play-status").textContent = state.loading ? "Preparing clip…"
      : state.playing ? "Playing to GPT-Live. Your microphone is paused."
      : state.ready ? "Ready to play. Your microphone pauses while the clip is sent."
      : "Start a call to send this clip.";
  }
  function select(audio, name) {
    window.liveAudio.stop();
    preview.pause();
    if (url) URL.revokeObjectURL(url);
    blob = audio;
    url = URL.createObjectURL(blob);
    preview.src = url;
    clip("download").href = url;
    clip("download").download = name;
    clip("preview").hidden = false;
    clip("compose").open = false;
    status.textContent = name + " is ready. Download it to keep a copy.";
    update();
  }
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (generating || !canGenerate) return;
    generating = true;
    request = new AbortController();
    status.textContent = "Generating speech…";
    update();
    try {
      const response = await fetch("/api/audio", {
        method: "POST", headers: { "Content-Type": "application/json" }, signal: request.signal,
        body: JSON.stringify({ text: clip("text").value, provider: clip("provider").value }),
      });
      if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        throw new Error(typeof error.detail === "string" ? error.detail : "Check the text and provider, then try again.");
      }
      const audio = await response.blob();
      select(audio, audio.type === "audio/mpeg" ? "speech.mp3" : "speech.wav");
    } catch (error) {
      if (error.name !== "AbortError") status.textContent = error.message || "Speech generation failed.";
    } finally {
      generating = false;
      request = null;
      update();
    }
  });
  file.addEventListener("change", () => {
    const selected = file.files[0];
    if (!selected) return;
    if (!selected.size || selected.size > 20 * 1024 * 1024) {
      status.textContent = "Choose a nonempty audio file smaller than 20 MB.";
      file.value = "";
      return;
    }
    select(selected, selected.name);
  });
  play.addEventListener("click", async () => {
    if (!blob || play.disabled) return;
    preview.pause();
    try { await window.liveAudio.play(blob); }
    catch (error) { status.textContent = error.message; }
  });
  stop.addEventListener("click", () => window.liveAudio.stop());
  preview.addEventListener("play", () => window.liveAudio.stop());
  preview.addEventListener("error", () => { status.textContent = "This browser cannot play that file. Try WAV or MP3."; });
  window.addEventListener("live-audio-state", update);
  window.addEventListener("pagehide", () => {
    if (request) request.abort();
    if (url) URL.revokeObjectURL(url);
  });
  update();
});

// The append-policy panel: the result's channel (a preset), its text, and the other moments.
document.addEventListener("DOMContentLoaded", () => {
  const presets = window.__LAB_PRESETS__;
  const rows = document.getElementById("lab-policy-rows");
  if (!presets || !rows) return;
  const MOMENTS = [
    ["ack", "Delegation created", ["none", "thinking"], ""],
    ["progress", "Client step", null, "{request} {step}"],
    ["failure", "Failure", null, "{request}"],
    ["missed", "Request not heard", null, ""],
  ];
  const CHANNELS = ["thinking", "commentary", "instructions", "none"];
  const $ = (id) => document.getElementById(id);
  const preset = $("lab-policy-preset"), result = $("lab-policy-result"), gap = $("lab-policy-gap"),
    delay = $("lab-policy-delay"), note = $("lab-policy-note"), state = $("lab-policy-state");
  const fields = {};
  for (const [key, label, channels, vars] of MOMENTS) {
    const sel = document.createElement("select");
    for (const c of channels || CHANNELS) sel.append(new Option(c === "none" ? "none" : `session.${c}.append`, c));
    const tpl = document.createElement("textarea");
    tpl.spellcheck = false;
    tpl.placeholder = vars ? `placeholders: ${vars}` : "no placeholders";
    const tr = document.createElement("tr");
    const chan = el("td"); chan.append(sel);
    const text = el("td"); text.append(tpl);
    tr.append(el("td", "", label), chan, text);
    rows.append(tr);
    fields[key] = { sel, tpl };
  }
  const read = () => {
    const p = { preset: preset.value, session_note: note.value,
      ack_delay_ms: delay.value === "" ? null : Number(delay.value),
      result: { channel: preset.value, template: result.value } };
    for (const [key] of MOMENTS) p[key] = { channel: fields[key].sel.value, template: fields[key].tpl.value };
    p.progress.min_gap_s = Number(gap.value || 0);
    return p;
  };
  const canon = (p) => JSON.parse(JSON.stringify(p, ["preset", "session_note", "ack_delay_ms", "channel", "template", "min_gap_s", ...MOMENTS.map((m) => m[0]), "result"]));
  const show = (p) => {
    preset.value = p.preset in presets ? p.preset : "commentary";
    result.value = p.result.template;
    for (const [key] of MOMENTS) { fields[key].sel.value = p[key].channel; fields[key].tpl.value = p[key].template; }
    gap.value = p.progress.min_gap_s; delay.value = p.ack_delay_ms == null ? "" : p.ack_delay_ms;
    note.value = p.session_note;
  };
  const refresh = () => {
    const p = read();
    const edited = JSON.stringify(canon(p)) !== JSON.stringify(canon(presets[p.preset]));
    state.textContent = `session.${p.preset}.append${edited ? " (edited)" : ""}`;
    try { localStorage.setItem("lab.policy", JSON.stringify(p)); } catch (_) { /* private mode */ }
  };
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem("lab.policy") || "null"); } catch (_) { saved = null; }
  try { show(saved && saved.preset in presets ? saved : presets.instructions); } catch (_) { show(presets.instructions); }
  refresh();
  $("lab-policy").addEventListener("input", refresh);
  $("lab-policy").addEventListener("change", refresh);
  preset.addEventListener("change", () => { show(presets[preset.value]); refresh(); });
  $("lab-policy-reset").addEventListener("click", () => { show(presets[preset.value]); refresh(); });
  window.labPolicy = read;
});

// The client panel: the scripted backend's replies, one per delegation in order.
document.addEventListener("DOMContentLoaded", () => {
  const fallback = window.__LAB_SCRIPT__;
  const box = document.getElementById("lab-script-replies");
  if (!fallback || !box) return;
  const state = document.getElementById("lab-script-state");
  const stepsText = (steps) => steps.map((s) => `${s.after_s} ${s.name}`).join("\n");
  const parseSteps = (text) => text.split("\n").map((l) => l.trim()).filter(Boolean).map((l) => {
    const m = l.match(/^(\d+(?:\.\d+)?)\s*s?\s+(.+)$/);
    return m ? { name: m[2], after_s: Number(m[1]) } : { name: l, after_s: 0.5 };
  });
  const input = (type, attrs) => Object.assign(document.createElement("input"), { type, ...attrs });
  const row = (reply) => {
    const wrap = el("div", "lab-reply");
    const head = el("div", "lab-reply-head");
    const title = el("b");
    const delay = input("number", { min: 0, max: 120, step: 0.5, value: reply.delay_s, className: "r-delay" });
    const fail = input("checkbox", { checked: reply.fail, className: "r-fail" });
    const drop = el("button", "btn", "Remove"); drop.type = "button";
    drop.addEventListener("click", () => { if (box.children.length > 1) { wrap.remove(); save(); } });
    const dl = el("label", "", "Delay "); dl.append(delay, " s");
    const fl = el("label"); fl.append(fail, " Fail");
    head.append(title, dl, fl, drop);
    const text = el("textarea", "r-text"); text.spellcheck = false; text.value = reply.text;
    text.placeholder = "reply text; {request} is the caller's task";
    text.style.minHeight = "44px";
    const steps = el("textarea", "r-steps"); steps.spellcheck = false; steps.value = stepsText(reply.steps);
    steps.placeholder = "progress steps, one per line: <seconds> <name>, e.g. 0.5 looking it up";
    steps.style.minHeight = "36px";
    wrap.append(head, text, steps);
    box.append(wrap);
  };
  const read = () => ({ replies: [...box.children].map((w) => ({
    text: w.querySelector(".r-text").value, delay_s: Number(w.querySelector(".r-delay").value || 0),
    steps: parseSteps(w.querySelector(".r-steps").value), fail: w.querySelector(".r-fail").checked })) });
  const show = (s) => { box.replaceChildren(); s.replies.forEach(row); };
  function save() {
    [...box.children].forEach((w, i) => { w.querySelector("b").textContent = `Reply ${i + 1}`; });
    const s = read();
    state.textContent = `${s.replies.length} repl${s.replies.length === 1 ? "y" : "ies"}`;
    try { localStorage.setItem("lab.script", JSON.stringify(s)); } catch (_) { /* private mode */ }
  }
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem("lab.script") || "null"); } catch (_) { saved = null; }
  try { show(saved && saved.replies && saved.replies.length ? saved : fallback); } catch (_) { show(fallback); }
  save();
  box.addEventListener("input", save);
  box.addEventListener("change", save);
  document.getElementById("lab-script-add").addEventListener("click", () => {
    const last = read().replies.slice(-1)[0] || fallback.replies[0];
    row(last); save();
  });
  document.getElementById("lab-script-reset").addEventListener("click", () => { show(fallback); save(); });
  document.getElementById("lab-payload").addEventListener("change", (e) => {
    const p = (window.__LAB_PAYLOADS__ || {})[e.target.value];
    if (!p) return;
    const first = box.children[0];
    if (first) first.querySelector(".r-text").value = p.text;
    else { row({ text: p.text, delay_s: 0, steps: [] }); }
    save();
    const rt = document.getElementById("lab-policy-result");
    if (rt && p.template) { rt.value = p.template; rt.dispatchEvent(new Event("input", { bubbles: true })); }
  });
  window.labScript = read;
});

document.addEventListener("DOMContentLoaded", () => {
  const fallback = window.__LAB_ROUTES__;
  const box = document.getElementById("lab-routes-rows");
  if (!fallback || !box) return;
  const state = document.getElementById("lab-routes-state");
  const enabled = document.getElementById("lab-routes-enabled");
  const payloads = window.__LAB_PAYLOADS__ || {};
  const select = (cls, options, value) => {
    const node = el("select", cls);
    for (const [v, label] of options) node.append(Object.assign(document.createElement("option"), { value: v, textContent: label }));
    node.value = value;
    return node;
  };
  const row = (route) => {
    const wrap = el("div", "lab-reply-head lab-route");
    const words = Object.assign(document.createElement("input"), {
      type: "text", className: "rt-words", value: route.keywords.join(", "),
      placeholder: "keywords, comma separated" });
    words.style.flex = "1";
    const payload = select("rt-payload", Object.entries(payloads).map(([id, p]) => [id, `[${p.group}] ${p.label}`]), route.payload);
    const channel = select("rt-channel", ["instructions", "thinking", "commentary"].map((c) => [c, `session.${c}.append`]), route.channel);
    const drop = el("button", "btn", "Remove"); drop.type = "button";
    drop.addEventListener("click", () => { wrap.remove(); save(); });
    wrap.append(words, payload, channel, drop);
    box.append(wrap);
  };
  const read = () => ({ enabled: enabled.checked, routes: [...box.children].map((w) => ({
    keywords: w.querySelector(".rt-words").value.split(",").map((k) => k.trim()).filter(Boolean),
    payload: w.querySelector(".rt-payload").value, channel: w.querySelector(".rt-channel").value }))
    .filter((r) => r.keywords.length) });
  const show = (r) => { enabled.checked = r.enabled !== false; box.replaceChildren(); r.routes.forEach(row); };
  function save() {
    const r = read();
    state.textContent = r.enabled ? `${r.routes.length} route${r.routes.length === 1 ? "" : "s"}` : "off";
    try { localStorage.setItem("lab.routes", JSON.stringify(r)); } catch (_) { /* private mode */ }
  }
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem("lab.routes") || "null"); } catch (_) { saved = null; }
  try { show(saved && Array.isArray(saved.routes) ? saved : fallback); } catch (_) { show(fallback); }
  save();
  box.addEventListener("input", save);
  box.addEventListener("change", save);
  enabled.addEventListener("change", save);
  document.getElementById("lab-routes-add").addEventListener("click", () => {
    row({ keywords: [], payload: Object.keys(payloads)[0], channel: "instructions" }); save();
  });
  document.getElementById("lab-routes-reset").addEventListener("click", () => { show(fallback); save(); });
  window.labRoutes = read;
});
