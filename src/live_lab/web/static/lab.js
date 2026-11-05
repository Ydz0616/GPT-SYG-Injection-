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
    const name = document.getElementById("lab-name");
    opts.body = JSON.stringify({ ...body, name: name ? name.value.trim() : "" });
  }
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw { status: r.status, detail: data.detail || `request failed (${r.status})` };
  return data;
}
document.addEventListener("DOMContentLoaded", () => {
  const name = document.getElementById("lab-name");
  if (!name) return;
  try { name.value = localStorage.getItem("lab.name") || name.value; } catch (_) { /* private mode */ }
  name.addEventListener("change", () => {
    try { localStorage.setItem("lab.name", name.value.trim()); } catch (_) { /* private mode */ }
  });
});
