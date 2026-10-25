// Push-approval scaffold (FR-M10-09, P2): shows a notification with the approve/reject links the server sent.
// Delivery needs a VAPID key and the pywebpush package on the server; see docs/notifications.md.
self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (e) {
    data = { title: "Hnyzon", body: event.data ? event.data.text() : "" };
  }
  const actions = (data.actions || []).slice(0, 2).map((a, i) => ({ action: String(i), title: a.label }));
  event.waitUntil(self.registration.showNotification(data.title || "Hnyzon", { body: data.body || "", actions, data }));
});
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const links = (event.notification.data && event.notification.data.actions) || [];
  const chosen = event.action ? links[Number(event.action)] : null;
  event.waitUntil(self.clients.openWindow(chosen ? chosen.url : "/decisions"));
});
