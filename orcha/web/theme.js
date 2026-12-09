/* Applies the viewer's theme choice before first paint. A display preference only, kept per browser. */
(function () {
  try {
    var theme = localStorage.getItem("orcha-theme");
    if (theme === "light" || theme === "dark") document.documentElement.setAttribute("data-theme", theme);
  } catch (e) { /* Storage unavailable: follow the system setting. */ }
})();
