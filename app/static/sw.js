// PocketComposer service worker: makes the app installable and shows a friendly page when the server can't be
// reached. Everything else goes straight to the network: scores, audio and the API are never cached here.
const VERSION = "pc-sw-1";

const OFFLINE = `<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Offline · PocketComposer</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0f1117;color:#e2e8f0;
font:16px/1.6 Inter,system-ui,sans-serif;padding:20px}div{max-width:420px;background:#1a1d27;border:1px solid #2c2f3e;
border-radius:10px;padding:24px}h1{font-size:22px;letter-spacing:-.02em;margin:0 0 8px}p{color:#8492a6;margin:0 0 16px}
button{background:#095b1b;color:#fff;border:0;border-radius:8px;padding:10px 18px;font:600 15px Inter,system-ui,sans-serif;
cursor:pointer;min-height:44px}button:hover{background:#0c7424}</style></head><body><div>
<h1>Can't reach PocketComposer</h1><p>Your device is offline, or the server is restarting. Your pieces are safe on the
server. Try again in a moment.</p><button onclick="location.reload()">Try again</button></div></body></html>`;

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

self.addEventListener("fetch", (e) => {
  if (e.request.mode !== "navigate") return; // not a page load: the browser handles it as usual
  e.respondWith(fetch(e.request).catch(() =>
    new Response(OFFLINE, { status: 503, headers: { "Content-Type": "text/html; charset=utf-8" } })));
});
