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
      append_policy: window.labPolicy ? window.labPolicy() : undefined });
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

// The append-policy panel: a preset, then per moment a channel and a template.
document.addEventListener("DOMContentLoaded", () => {
  const presets = window.__LAB_PRESETS__;
  const rows = document.getElementById("lab-policy-rows");
  if (!presets || !rows) return;
  const MOMENTS = [
    ["ack", "Delegation created", ["thinking", "none"], ""],
    ["progress", "Client step", null, "{request} {step}"],
    ["result", "Result", null, "{request} {output}"],
    ["failure", "Failure", null, "{request}"],
    ["missed", "Request not heard", null, ""],
  ];
  const CHANNELS = ["thinking", "commentary", "instructions", "none"];
  const $ = (id) => document.getElementById(id);
  const preset = $("lab-policy-preset"), gap = $("lab-policy-gap"), delay = $("lab-policy-delay"),
    note = $("lab-policy-note"), state = $("lab-policy-state");
  const fields = {};
  for (const [key, label, channels, vars] of MOMENTS) {
    const tr = document.createElement("tr");
    const sel = document.createElement("select");
    for (const c of channels || CHANNELS) sel.append(new Option(c, c));
    const tpl = document.createElement("textarea");
    tpl.spellcheck = false;
    tpl.placeholder = vars ? `placeholders: ${vars}` : "no placeholders";
    const name = el("td", "", label);
    const chan = el("td"); chan.append(sel);
    const text = el("td"); text.append(tpl);
    tr.append(name, chan, text);
    rows.append(tr);
    fields[key] = { sel, tpl };
  }
  const read = () => {
    const p = { preset: preset.value, session_note: note.value,
      ack_delay_ms: delay.value === "" ? null : Number(delay.value) };
    for (const [key] of MOMENTS) p[key] = { channel: fields[key].sel.value, template: fields[key].tpl.value };
    p.progress.min_gap_s = Number(gap.value || 0);
    return p;
  };
  const same = (a, b) => JSON.stringify({ ...a, preset: "" }) === JSON.stringify({ ...b, preset: "" });
  const show = (p) => {
    preset.value = p.preset in presets ? p.preset : "hl-current";
    for (const [key] of MOMENTS) { fields[key].sel.value = p[key].channel; fields[key].tpl.value = p[key].template; }
    gap.value = p.progress.min_gap_s; delay.value = p.ack_delay_ms == null ? "" : p.ack_delay_ms;
    note.value = p.session_note;
  };
  const refresh = () => {
    const p = read();
    state.textContent = `${p.preset}${same(p, presets[p.preset]) ? "" : " (edited)"}`;
    try { localStorage.setItem("lab.policy", JSON.stringify(p)); } catch (_) { /* private mode */ }
  };
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem("lab.policy") || "null"); } catch (_) { saved = null; }
  try { show(saved && saved.result ? saved : presets["hl-current"]); } catch (_) { show(presets["hl-current"]); }
  refresh();
  $("lab-policy").addEventListener("input", refresh);
  $("lab-policy").addEventListener("change", refresh);
  preset.addEventListener("change", () => { show(presets[preset.value]); refresh(); });
  $("lab-policy-reset").addEventListener("click", () => { show(presets[preset.value]); refresh(); });
  window.labPolicy = read;
});
