// Runs before the first paint (a classic script in <head>; the CSP allows only same-origin scripts, no inline ones).
// Settings > Account > Appearance stores "dark" or "light" per device under "uacc-appearance"; anything else means
// follow the device (prefers-color-scheme, handled in CSS alone). Keep in step with src/appearance.ts.
(function () {
  var mode = null;
  try { mode = localStorage.getItem("uacc-appearance"); } catch (e) { /* storage blocked: follow the device */ }
  if (mode !== "dark" && mode !== "light") return;
  document.documentElement.setAttribute("data-theme", mode);
  var bar = mode === "dark" ? "#121b27" : "#edf1f5";
  var metas = document.querySelectorAll('meta[name="theme-color"]');
  for (var i = 0; i < metas.length; i++) metas[i].setAttribute("content", bar);
})();
