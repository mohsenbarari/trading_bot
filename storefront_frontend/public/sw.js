/* Minimal, stateless, tenant-safe storefront service worker.
 * Every API, HTML, manifest and asset response stays live and network-only.
 * The only fallback is an inline Persian offline card for navigation requests.
 */
const OFFLINE_HTML =
  '<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">' +
  '<meta name="viewport" content="width=device-width,initial-scale=1">' +
  '<title>اتصال اینترنت برقرار نیست</title>' +
  '<style>html,body{margin:0;padding:0;min-height:100%}' +
  'body{font-family:Vazirmatn,Tahoma,"Segoe UI",sans-serif;background:#FCF9F4;' +
  'color:#1F1B16;min-height:100vh;display:flex;align-items:center;' +
  'justify-content:center;padding:24px;box-sizing:border-box}' +
  '.card{width:100%;max-width:22rem;background:#fff;border:1px solid #E5DDD0;' +
  'border-radius:22px;padding:28px 22px;text-align:center;' +
  'box-shadow:0 10px 28px rgba(31,27,22,.08)}' +
  'h1{font-size:1.15rem;margin:0 0 10px}' +
  'p{margin:0 0 18px;color:#6C6255;font-size:.92rem;line-height:1.9}' +
  'button{min-height:44px;padding:10px 22px;border-radius:16px;border:0;' +
  'background:#8C5A00;color:#fff;font:inherit;font-weight:600;cursor:pointer}' +
  '</style></head><body><main class="card">' +
  '<h1>اتصال اینترنت برقرار نیست</h1>' +
  '<p>برای مشاهدهٔ وب‌اپ، اتصال خود را بررسی کنید و دوباره تلاش کنید.</p>' +
  '<button type="button" onclick="location.reload()">تلاش مجدد</button>' +
  '</main></body></html>';

self.addEventListener('install', () => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (!request || request.method !== 'GET') return;

  let url;
  try {
    url = new URL(request.url);
  } catch (_error) {
    return;
  }

  if (url.origin !== self.location.origin) return;
  if (request.mode !== 'navigate') return;
  if (
    url.pathname.startsWith('/api/') ||
    url.pathname === '/manifest.webmanifest' ||
    url.pathname === '/sw.js'
  ) {
    return;
  }

  event.respondWith(
    fetch(request).catch(
      () =>
        new Response(OFFLINE_HTML, {
          status: 503,
          headers: {
            'Content-Type': 'text/html; charset=utf-8',
            'Cache-Control': 'no-store',
          },
        }),
    ),
  );
});
