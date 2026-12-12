// Light / dark theme. Loaded in <head> before the page paints, so there is no flash of the wrong theme.
// "system" (the default) follows the device; "light" and "dark" are kept in this browser (localStorage).
// House style: @media (prefers-color-scheme) plus :root[data-theme=dark|light] overrides (see theme.css).
(function () {
  var KEY = "pc-theme", root = document.documentElement;
  var mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: light)") : { matches: false };
  var BAR = { dark: "#0f1117", light: "#f6f7f9" };

  function get() {
    try { var v = localStorage.getItem(KEY); return v === "light" || v === "dark" ? v : "system"; }
    catch (e) { return "system"; }
  }
  function effective(mode) { mode = mode || get(); return mode === "system" ? (mq.matches ? "light" : "dark") : mode; }
  function apply() {
    var mode = get();
    if (mode === "system") root.removeAttribute("data-theme"); else root.setAttribute("data-theme", mode);
    var metas = document.querySelectorAll('meta[name="theme-color"]');
    for (var i = 0; i < metas.length; i++) metas[i].setAttribute("content", BAR[effective(mode)]);
    try { window.dispatchEvent(new CustomEvent("pc-theme", { detail: { mode: mode, effective: effective(mode) } })); }
    catch (e) { /* old browsers */ }
  }
  function set(mode) {
    try { if (mode === "light" || mode === "dark") localStorage.setItem(KEY, mode); else localStorage.removeItem(KEY); }
    catch (e) { /* private mode: this page only */ }
    apply();
  }

  window.pcTheme = { get: get, set: set, effective: effective };
  apply();
  document.addEventListener("DOMContentLoaded", apply);   // <meta name="theme-color"> may come after this script
  if (mq.addEventListener) mq.addEventListener("change", apply);
  window.addEventListener("storage", function (e) { if (e.key === KEY) apply(); });  // another tab changed it
})();
