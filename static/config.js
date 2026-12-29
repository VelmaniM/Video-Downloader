// Runtime API configuration for OmniDL.
// - Local dev & direct Render hosting use same-origin relative URLs ("").
// - Vercel (or any separate static frontend host) points directly to the Render backend.
(() => {
  const host = window.location.hostname || "";
  const isLocal = host === "localhost" || host === "127.0.0.1" || host === "[::1]";
  const isRender = host.endsWith(".onrender.com");
  window.OMNIDL_API_BASE = (window.OMNIDL_API_BASE || "").trim() || (
    isLocal || isRender ? "" : "https://omnidl-video-downloader.onrender.com"
  );
})();
