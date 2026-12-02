const notificationList = document.getElementById("notification-list");
const notificationCount = document.getElementById("notification-count");
const enableBrowserNotifications = document.getElementById(
  "enable-browser-notifications"
);
const csrfToken =
  document.querySelector('meta[name="csrf-token"]')?.content ?? "";

if (notificationList && notificationCount) {
  let latestNotificationId = Math.max(
    0,
    ...Array.from(notificationList.querySelectorAll("[data-notification-id]"))
      .map((item) => Number(item.dataset.notificationId))
      .filter(Number.isFinite)
  );

  function renderNotifications(notifications, unreadCount, notifyNew) {
    notificationCount.textContent = String(unreadCount);
    notificationList.replaceChildren();
    if (!notifications.length) {
      const empty = document.createElement("li");
      empty.className = "muted";
      empty.textContent = "Новых уведомлений нет.";
      notificationList.append(empty);
      return;
    }

    for (const notification of notifications) {
      const item = document.createElement("li");
      item.dataset.notificationId = String(notification.id);
      item.dataset.read = notification.read_at ? "true" : "false";

      const title = document.createElement("strong");
      title.textContent = notification.title;
      if (!notification.read_at) title.className = "unread";

      const body = document.createElement("p");
      body.textContent = notification.body;

      const created = document.createElement("small");
      created.className = "muted";
      created.textContent = notification.created_at;
      item.append(title, body, created);

      if (!notification.read_at) {
        const button = document.createElement("button");
        button.className = "secondary";
        button.type = "button";
        button.textContent = "Прочитано";
        button.addEventListener("click", async () => {
          const response = await fetch(
            `/api/notifications/${notification.id}/read`,
            {
              method: "PATCH",
              headers: { "X-CSRF-Token": csrfToken },
            }
          );
          if (response.ok) await refreshNotifications(false);
        });
        item.append(button);
      }

      if (
        notifyNew &&
        Number(notification.id) > latestNotificationId &&
        "Notification" in window &&
        Notification.permission === "granted"
      ) {
        new Notification(notification.title, { body: notification.body });
      }
      latestNotificationId = Math.max(
        latestNotificationId,
        Number(notification.id) || 0
      );
      notificationList.append(item);
    }
  }

  async function refreshNotifications(notifyNew) {
    const response = await fetch("/api/notifications", {
      headers: { Accept: "application/json" },
    });
    if (!response.ok) return;
    const result = await response.json();
    renderNotifications(
      result.notifications,
      result.unread_count,
      notifyNew
    );
  }

  enableBrowserNotifications?.addEventListener("click", async () => {
    if (!("Notification" in window)) {
      enableBrowserNotifications.textContent =
        "Уведомления не поддерживаются браузером";
      return;
    }
    const permission = await Notification.requestPermission();
    enableBrowserNotifications.textContent =
      permission === "granted"
        ? "Уведомления браузера разрешены"
        : "Разрешение не предоставлено";
  });

  window.setInterval(() => {
    refreshNotifications(true);
  }, 30_000);
}
