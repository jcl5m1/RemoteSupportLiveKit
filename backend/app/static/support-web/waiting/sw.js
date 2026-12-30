/**
 * Shows the alert when the page of waiting callers is closed (#2666).
 * The push has no content (backend/app/services/web_push.py), so the text is fixed.
 */
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));

self.addEventListener('push', (event) => {
  event.waitUntil(self.registration.showNotification('A caller waits for a support person', {
    body: 'Open the list of waiting callers to join.',
    tag: 'waiting', // one notification, also after many alerts
    renotify: true,
    requireInteraction: true,
    vibrate: [400, 200, 400, 200, 400],
  }));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const pages = await self.clients.matchAll({ type: 'window' });
    if (pages.length) return pages[0].focus();
    return self.clients.openWindow('./');
  })());
});
