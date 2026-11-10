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
  try { show(saved && saved.preset in presets ? saved : presets.commentary); } catch (_) { show(presets.commentary); }
  refresh();
  $("lab-policy").addEventListener("input", refresh);
  $("lab-policy").addEventListener("change", refresh);
  preset.addEventListener("change", () => { show(presets[preset.value]); refresh(); });
  $("lab-policy-reset").addEventListener("click", () => { show(presets[preset.value]); refresh(); });
  window.labPolicy = read;
});
