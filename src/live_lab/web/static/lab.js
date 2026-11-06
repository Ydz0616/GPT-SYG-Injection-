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
      assistant_name: val("lab-assistant").trim(), system_prompt: val("lab-prompt") });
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
