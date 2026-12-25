const CACHE_NAME = 'printer-guide-static-v1.0.4';
const PRECACHE_URLS = [
  '/static/icons/printer-guide.svg',
  '/static/icons/favicon-32x32.png',
  '/static/manifest.json'
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => {
      return cache.addAll(PRECACHE_URLS);
    }).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((cacheNames) => {
      return Promise.all(
        cacheNames
          .filter((name) => name.startsWith('printer-guide-') && name !== CACHE_NAME)
          .map((name) => caches.delete(name))
      );
    }).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  const url = new URL(request.url);

  if (
    request.method !== 'GET' ||
    url.origin !== self.location.origin ||
    !url.pathname.startsWith('/static/')
  ) {
    return;
  }

  event.respondWith(
    fetch(request).then(async (networkResponse) => {
      if (networkResponse.ok) {
        try {
          const cache = await caches.open(CACHE_NAME);
          await cache.put(request, networkResponse.clone());
        } catch (error) {
          console.error('Service Worker cache update failed:', error);
        }
      }
      return networkResponse;
    }).catch(async (error) => {
      const cachedResponse = await caches.match(request, { ignoreSearch: true });
      if (cachedResponse) {
        return cachedResponse;
      }
      throw error;
    })
  );
});