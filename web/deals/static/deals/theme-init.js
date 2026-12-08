try {
  if (localStorage.getItem("covenant-color-scheme") === "dark") {
    document.documentElement.dataset.studioTheme = "dark";
  }
} catch (_e) {}
