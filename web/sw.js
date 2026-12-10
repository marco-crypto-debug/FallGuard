self.addEventListener('install', (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('push', (event) => {
  let payload = {};
  if (event.data) {
    try {
      payload = event.data.json();
    } catch {
      try {
        const text = event.data.text();
        payload = text ? JSON.parse(text) : {};
      } catch {
        payload = { body: event.data.text() };
      }
    }
  }

  const title = payload.title || 'FallGuard 緊急跌倒警報';
  const body = payload.body || '偵測到疑似長者跌倒事件，請立即開啟控制台確認！';
  const tag = payload.tag || payload.alert_id || 'fallguard-alert';
  const url = payload.url || '/';

  event.waitUntil(
    self.registration.showNotification(title, {
      body,
      icon: './icon-192.png',
      badge: './icon-192.png',
      tag,
      renotify: true,
      requireInteraction: true,
      vibrate: [300, 150, 300, 150, 500],
      data: {
        url,
        alert_id: payload.alert_id || null,
      },
    })
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || '/';

  event.waitUntil((async () => {
    const windowClients = await self.clients.matchAll({
      type: 'window',
      includeUncontrolled: true,
    });
    for (const client of windowClients) {
      if ('focus' in client) {
        await client.focus();
        if (targetUrl && targetUrl !== '/' && 'navigate' in client) {
          try {
            await client.navigate(targetUrl);
          } catch {}
        }
        return;
      }
    }
    if (self.clients.openWindow) {
      return self.clients.openWindow(targetUrl);
    }
  })());
});
