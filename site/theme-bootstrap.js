(() => {
  const prefersDark = Boolean(
    window.matchMedia &&
      window.matchMedia("(prefers-color-scheme: dark)").matches,
  );
  let theme = prefersDark ? "dark" : "light";
  try {
    const savedTheme = localStorage.getItem("sentryinsight-theme");
    if (savedTheme === "light" || savedTheme === "dark") theme = savedTheme;
  } catch {}
  document.documentElement.dataset.theme = theme;
  const themeColor = document.querySelector('meta[name="theme-color"]');
  if (themeColor) {
    themeColor.setAttribute(
      "content",
      theme === "dark" ? "#10171d" : "#f4f7f9",
    );
  }
})();
