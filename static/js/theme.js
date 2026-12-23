// System theme detection and switching
(function() {
  const html = document.documentElement;
  function applySystemTheme() {
    if (document.documentElement.getAttribute('data-theme') === 'system') {
      const isDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
      html.setAttribute('data-theme', isDark ? 'dark' : 'light');
    }
  }
  applySystemTheme();
  window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', applySystemTheme);
})();
