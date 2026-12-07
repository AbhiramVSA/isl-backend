const CACHE = 'equal-console-v3';
const SHELL = ['/', '/login', '/dashboard', '/reports', '/map', '/history', '/profile', '/manifest.webmanifest', '/icon.svg', '/cid-seal.png'];
// Never keep these offline: management data (staff, reporters, audit), credentials, and the voice,
// pipeline and push status, where an old "ready" would be wrong.
const NO_STORE = ['/admin/', '/auth/', '/officer/pipelines/', '/officer/voice/', '/officer/notifications/'];
self.addEventListener('install', event => event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(SHELL))));
self.addEventListener('message', event => {
  if (event.data?.type === 'SKIP_WAITING') self.skipWaiting();
});
self.addEventListener('activate', event => event.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(key => key !== CACHE).map(key => caches.delete(key)))).then(() => self.clients.claim())));
// A clicked notification brings the console forward on its page, or opens it.
self.addEventListener('notificationclick', event => {
  event.notification.close();
  let url = new URL(event.notification.data?.href || '/dashboard', self.location.origin);
  if (url.origin !== self.location.origin) url = new URL('/dashboard', self.location.origin);
  event.waitUntil((async () => {
    const tabs = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const tab = tabs.find(item => item.url === url.href) || tabs[0];
    if (!tab) return self.clients.openWindow(url.href);
    try {
      const focused = await tab.focus();
      if (focused.url !== url.href) await focused.navigate(url.href);
    } catch {
      // A tab this worker does not control cannot be navigated.
      await self.clients.openWindow(url.href);
    }
  })());
});
self.addEventListener('fetch', event => {
  if (event.request.method !== 'GET') return;
  const url = new URL(event.request.url);
  if (url.pathname.includes('/api/')) {
    if (NO_STORE.some(part => url.pathname.includes(part))) return;
    event.respondWith(fetch(event.request).then(response => { const copy=response.clone(); caches.open(CACHE).then(cache=>cache.put(event.request,copy)); return response; }).catch(()=>caches.match(event.request).then(cached=>cached||new Response(JSON.stringify({detail:'Offline'}),{status:503,headers:{'Content-Type':'application/json'}}))));
    return;
  }
  event.respondWith(fetch(event.request).then(response => { caches.open(CACHE).then(cache=>cache.put(event.request,response.clone())); return response; }).catch(()=>caches.match(event.request).then(cached=>cached||caches.match('/dashboard'))));
});
