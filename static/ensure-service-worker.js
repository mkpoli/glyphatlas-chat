// The homeserver serves media only to signed-in requests, and Element's service worker is what signs them.
// A forced refresh (Ctrl+F5) starts the page without that worker, so every image would fail; an ordinary
// reload brings it back. It happens once per forced refresh, so a browser that always bypasses the worker
// is left alone.
(async () => {
  const workers = navigator.serviceWorker;
  if (!workers) return;
  const key = "glyphatlas-reloaded-for-media";
  if (workers.controller) {
    sessionStorage.removeItem(key);
    return;
  }
  const registration = await workers.getRegistration();
  if (!registration?.active || sessionStorage.getItem(key)) return;
  sessionStorage.setItem(key, "1");
  location.reload();
})().catch((error) => console.warn("checking the media service worker", error));
