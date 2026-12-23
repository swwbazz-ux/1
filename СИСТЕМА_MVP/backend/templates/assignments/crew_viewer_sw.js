// {{ version }}. Never persist names, work schedules or the sign-in page.
self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', event => {
    const request = event.request;
    if (request.mode !== 'navigate' || !request.url.startsWith(self.registration.scope)) return;
    event.respondWith(fetch(request, {cache: 'no-store'}).catch(() => new Response(
        '<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">' +
        '<title>Расстановка · Нет связи</title><body style="font:17px system-ui;margin:12vh auto;padding:24px;max-width:28rem;color:#18362d">' +
        '<h1>Нет связи</h1><p>Для просмотра расстановки нужно подключение к серверу.</p>' +
        '<a style="color:#165c45" href="">Попробовать снова</a></body></html>',
        {status: 503, headers: {'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store'}}
    )));
});
