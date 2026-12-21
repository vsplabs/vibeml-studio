// VibeML Studio frontend configuration.
// Local hosted server: apiBase "" (same origin) is correct as-is.
// GitHub Pages deployment: leave apiBase "" and set intakeUrl to your
// deployed intake Worker endpoint (see HOSTING.md) for upload-only mode,
// or set apiBase to a running backend's origin for full API mode.
window.VIBEML_CONFIG = {
  apiBase: "",
  intakeUrl: "https://vibeml-intake.vibeml-hosted.workers.dev/",
};
