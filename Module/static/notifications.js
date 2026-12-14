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

  for (const logoutForm of document.querySelectorAll('form[action="/logout"]')) {
    let submitAfterCleanup = false;
    logoutForm.addEventListener("submit", async (event) => {
      if (submitAfterCleanup) return;
      if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
        return;
      }
      event.preventDefault();
      const submitter = event.submitter;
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
            throw new Error("Не удалось отключить push на этом устройстве.");
          }
          try {
            await subscription.unsubscribe();
          } catch {
            setNotificationStatus(
              "Подписка удалена на сервере, но браузер не смог отключить её локально."
            );
          }
        }
        submitAfterCleanup = true;
        if (
          submitter instanceof HTMLButtonElement ||
          submitter instanceof HTMLInputElement
        ) {
          logoutForm.requestSubmit(submitter);
        } else {
          logoutForm.requestSubmit();
        }
      } catch (error) {
        setNotificationStatus(
          `Не удалось отключить push перед выходом: ${error.message} Выход отменён. Попробуйте ещё раз.`
        );
        if (headerNotifications) headerNotifications.open = true;
      }
    });
  }

  const isAppleMobile =
    /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const isAndroid = /Android/i.test(navigator.userAgent);
  const isStandaloneApp =
    navigator.standalone === true ||
    window.matchMedia("(display-mode: standalone)").matches;

  function showAndroidPushInstructions(browserSupported) {
    if (!browserSupported) {
      enableBrowserNotifications.textContent = "Откройте сайт в Chrome";
      setNotificationStatus(
        "Этот браузер не поддерживает push. Откройте сайт в Chrome (не во встроенном окне приложения), нажмите «Включить уведомления» и разрешите их. Если доступ уже запрещён: Chrome → ⋮ → Настройки → Настройки сайта → Уведомления → zstvi.ru → Разрешить."
      );
      return;
    }
    enableBrowserNotifications.textContent = "Включить уведомления";
    setNotificationStatus(
      "На Android нажмите «Включить уведомления» и разрешите их в браузере. Если доступ уже запрещён: Chrome → ⋮ → Настройки → Настройки сайта → Уведомления → zstvi.ru → Разрешить."
    );
  }

  function showPushUnavailable() {
    if (isAppleMobile && !isStandaloneApp) {
      enableBrowserNotifications.textContent = "Как включить на iPhone";
      setNotificationStatus(
        "На iPhone и iPad push работает только в веб-приложении, добавленном на экран «Домой» (iOS/iPadOS 16.4+). В Safari нажмите «Поделиться» → «На экран Домой», затем откройте приложение с экрана «Домой»."
      );
      return;
    }
    if (isAppleMobile) {
      enableBrowserNotifications.textContent = "Push недоступен";
      setNotificationStatus(
        "Для push на iPhone и iPad требуется iOS/iPadOS 16.4+ и запуск приложения с экрана «Домой»."
      );
      return;
    }
    if (isAndroid) {
      showAndroidPushInstructions(false);
      return;
    }
    enableBrowserNotifications.textContent =
      "Push не поддерживается браузером";
    setNotificationStatus(
      "Внутренние уведомления доступны, пока сайт открыт."
    );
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

  async function isPushSubscriptionRegistered(subscription) {
    const response = await fetch("/api/push/subscriptions/status", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken,
      },
      body: JSON.stringify({ endpoint: subscription.endpoint }),
    });
    if (!response.ok) {
      throw new Error("Не удалось проверить push-подписку этого устройства.");
    }
    const result = await response.json();
    return result.registered === true;
  }

  async function updatePushControls() {
    if (isAppleMobile && !isStandaloneApp) {
      showPushUnavailable();
      return;
    }
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      showPushUnavailable();
      return;
    }
    try {
      const registration = await navigator.serviceWorker.getRegistration("/");
      const subscription = await registration?.pushManager.getSubscription();
      if (subscription) {
        if (await isPushSubscriptionRegistered(subscription)) {
          disablePushNotifications.hidden = false;
          enableBrowserNotifications.textContent =
            "Обновить подписку на этом устройстве";
          setNotificationStatus(
            "Фоновые уведомления включены на этом устройстве."
          );
        } else {
          disablePushNotifications.hidden = true;
          enableBrowserNotifications.textContent =
            "Обновить подписку на этом устройстве";
          setNotificationStatus(
            "Подписка этого браузера устарела. Нажмите «Обновить подписку», чтобы подключить устройство заново."
          );
        }
      } else if (isAndroid) {
        showAndroidPushInstructions(true);
      }
    } catch (error) {
      setNotificationStatus(error.message);
    }
  }

  enableBrowserNotifications?.addEventListener("click", async () => {
    if (isAppleMobile && !isStandaloneApp) {
      showPushUnavailable();
      return;
    }
    if (!("Notification" in window)) {
      showPushUnavailable();
      return;
    }
    try {
      const permission = await Notification.requestPermission();
      if (permission !== "granted") {
        if (isAndroid) {
          showAndroidPushInstructions(true);
        } else {
          setNotificationStatus("Разрешение на уведомления не предоставлено.");
        }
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
        showPushUnavailable();
        return;
      }

      const registration = await navigator.serviceWorker.register(
        "/service-worker.js"
      );
      let subscription = await registration.pushManager.getSubscription();
      if (
        subscription &&
        !(await isPushSubscriptionRegistered(subscription))
      ) {
        const unsubscribed = await subscription.unsubscribe();
        if (!unsubscribed) {
          throw new Error(
            "Не удалось обновить устаревшую подписку. Повторите попытку."
          );
        }
        subscription = null;
      }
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
