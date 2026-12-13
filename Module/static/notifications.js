const notificationList = document.getElementById("notification-list");
const notificationCount = document.getElementById("notification-count");
const enableBrowserNotifications = document.getElementById(
  "enable-browser-notifications"
);
const disablePushNotifications = document.getElementById(
  "disable-push-notifications"
);
const notificationStatus = document.getElementById("notification-status");
const headerNotifications = document.getElementById("header-notifications");
const csrfToken =
  document.querySelector('meta[name="csrf-token"]')?.content ?? "";

function positionNotificationPanel() {
  const summary = headerNotifications?.querySelector("summary");
  const panel = headerNotifications?.querySelector(".notification-content");
  if (!headerNotifications?.open || !summary || !panel) return;

  const summaryRect = summary.getBoundingClientRect();
  const containerRect = headerNotifications.getBoundingClientRect();
  const width = Math.min(440, window.innerWidth - 24);
  const left = Math.max(
    12,
    Math.min(summaryRect.left, window.innerWidth - width - 12)
  );
  panel.style.width = `${width}px`;
  panel.style.left = `${left - containerRect.left}px`;
  panel.style.right = "auto";
  panel.style.transform = "none";
}

headerNotifications?.addEventListener("toggle", positionNotificationPanel);
window.addEventListener("resize", positionNotificationPanel);

if (notificationList && notificationCount) {
  let latestNotificationId = Math.max(
    0,
    ...Array.from(notificationList.querySelectorAll("[data-notification-id]"))
      .map((item) => Number(item.dataset.notificationId))
      .filter(Number.isFinite)
  );

  function renderNotifications(notifications, unreadCount, notifyNew) {
    notificationCount.textContent = String(unreadCount);
    headerNotifications?.toggleAttribute("data-unread", unreadCount > 0);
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
        new Notification(notification.title, {
          body: notification.body,
          tag: `trava-notification-${notification.id}`,
        });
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

  notificationList.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    const item = form.closest("[data-notification-id]");
    if (!item) return;
    event.preventDefault();
    const response = await fetch(
      `/api/notifications/${item.dataset.notificationId}/read`,
      {
        method: "PATCH",
        headers: { "X-CSRF-Token": csrfToken },
      }
    );
    if (!response.ok) {
      setNotificationStatus("Не удалось отметить уведомление прочитанным.");
      return;
    }
    await refreshNotifications(false);
  });

  function setNotificationStatus(message) {
    if (notificationStatus) notificationStatus.textContent = message;
  }

  function base64UrlToBytes(value) {
    const padded = value + "=".repeat((4 - (value.length % 4)) % 4);
    const decoded = atob(padded.replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(decoded, (character) => character.charCodeAt(0));
  }

  async function getPushConfig() {
    const response = await fetch("/api/push/config", {
      headers: { Accept: "application/json" },
    });
    if (!response.ok) {
      throw new Error("Не удалось проверить настройки push-уведомлений.");
    }
    return response.json();
  }

  async function updatePushControls() {
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      enableBrowserNotifications.textContent =
        "Push не поддерживается браузером";
      setNotificationStatus(
        "Внутренние уведомления доступны, пока сайт открыт."
      );
      return;
    }
    try {
      const registration = await navigator.serviceWorker.getRegistration("/");
      const subscription = await registration?.pushManager.getSubscription();
      if (subscription) {
        disablePushNotifications.hidden = false;
        enableBrowserNotifications.textContent =
          "Обновить подписку на этом устройстве";
        setNotificationStatus("Фоновые уведомления включены на этом устройстве.");
      }
    } catch (error) {
      setNotificationStatus(error.message);
    }
  }

  enableBrowserNotifications?.addEventListener("click", async () => {
    if (!("Notification" in window)) {
      enableBrowserNotifications.textContent =
        "Уведомления не поддерживаются браузером";
      return;
    }
    try {
      const permission = await Notification.requestPermission();
      if (permission !== "granted") {
        setNotificationStatus("Разрешение на уведомления не предоставлено.");
        return;
      }
      const config = await getPushConfig();
      if (!config.enabled) {
        enableBrowserNotifications.textContent =
          "Уведомления браузера разрешены";
        setNotificationStatus(
          "Оповещения работают только пока страница открыта. " +
            "Фоновый push ещё не настроен администратором."
        );
        return;
      }
      if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
        setNotificationStatus(
          "Для фоновых уведомлений откройте установленное web-приложение " +
            "в поддерживаемом браузере."
        );
        return;
      }

      const registration = await navigator.serviceWorker.register(
        "/service-worker.js"
      );
      let subscription = await registration.pushManager.getSubscription();
      if (!subscription) {
        subscription = await registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: base64UrlToBytes(config.public_key),
        });
      }
      const response = await fetch("/api/push/subscriptions", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfToken,
        },
        body: JSON.stringify({ subscription: subscription.toJSON() }),
      });
      if (!response.ok) {
        const result = await response.json();
        throw new Error(result.error || "Не удалось сохранить подписку.");
      }
      disablePushNotifications.hidden = false;
      enableBrowserNotifications.textContent =
        "Обновить подписку на этом устройстве";
      setNotificationStatus("Фоновые уведомления включены на этом устройстве.");
    } catch (error) {
      setNotificationStatus(error.message);
    }
  });

  disablePushNotifications?.addEventListener("click", async () => {
    try {
      const registration = await navigator.serviceWorker.getRegistration("/");
      const subscription = await registration?.pushManager.getSubscription();
      if (subscription) {
        const response = await fetch("/api/push/subscriptions", {
          method: "DELETE",
          headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": csrfToken,
          },
          body: JSON.stringify({ endpoint: subscription.endpoint }),
        });
        if (!response.ok) {
          throw new Error("Не удалось отключить push-подписку на сервере.");
        }
        await subscription.unsubscribe();
      }
      disablePushNotifications.hidden = true;
      enableBrowserNotifications.textContent = "Включить уведомления";
      setNotificationStatus("Фоновые уведомления отключены на этом устройстве.");
    } catch (error) {
      setNotificationStatus(error.message);
    }
  });

  updatePushControls();
  window.setInterval(() => {
    refreshNotifications(true);
  }, 30_000);
}
