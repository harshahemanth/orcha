const CACHE = 'orcha-shell-v38';
const SHELL = ['/', '/app.js?v=38', '/style.css?v=38', '/manifest.webmanifest', '/icon.svg', '/theme.js?v=38'];
const PATHS = new Set(SHELL.map(path => path.split('?')[0]));
self.addEventListener('install', event => event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(SHELL)).then(() => self.skipWaiting())));
self.addEventListener('activate', event => event.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(key => key !== CACHE).map(key => caches.delete(key)))).then(() => self.clients.claim())));
self.addEventListener('fetch', event => {const url = new URL(event.request.url); if(event.request.method !== 'GET' || url.origin !== location.origin || !PATHS.has(url.pathname)) return; event.respondWith(fetch(event.request).catch(() => caches.match(event.request, {ignoreSearch:true})));});
