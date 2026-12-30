/* SimGo Service Worker：接收 Web Push 并显示系统通知（iPhone 主屏幕 Web App / 桌面浏览器） */
'use strict';

self.addEventListener('install', function () {
  self.skipWaiting();
});

self.addEventListener('activate', function (event) {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('push', function (event) {
  var data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (err) {
    try { data = { title: 'SimGo 通知', body: event.data ? event.data.text() : '' }; } catch (e2) { data = {}; }
  }
  if (typeof data !== 'object' || data === null) data = { body: String(data || '') };
  var title = data.title || 'SimGo 通知';
  var opts = {
    body: data.body || '',
    icon: data.icon || '/static/icon-192.png',
    badge: data.badge || '/static/icon-192.png',
    tag: data.tag || ('simgo-' + Date.now()),
    data: data.data || { url: '/' },
    renotify: false
  };
  event.waitUntil(self.registration.showNotification(title, opts));
});

self.addEventListener('notificationclick', function (event) {
  event.notification.close();
  var url = (event.notification.data && event.notification.data.url) || '/';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (list) {
      for (var i = 0; i < list.length; i++) {
        if (list[i].url && list[i].url.indexOf(self.location.origin) === 0 && 'focus' in list[i]) {
          return list[i].focus();
        }
      }
      if (self.clients.openWindow) return self.clients.openWindow(url);
    })
  );
});
