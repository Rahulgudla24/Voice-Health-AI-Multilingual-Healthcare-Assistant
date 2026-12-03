/* Runs before first paint: apply the saved theme and text size so the page never flashes. */
(function () {
  try {
    var t = localStorage.getItem("vh_theme");
    if (t === "light" || t === "dark") document.documentElement.setAttribute("data-theme", t);
    var s = parseFloat(localStorage.getItem("vh_fs"));
    if (s >= 0.85 && s <= 1.6) document.documentElement.style.setProperty("--fs", String(s));
  } catch (e) { /* storage unavailable: defaults are fine */ }
})();
