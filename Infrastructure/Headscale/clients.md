# Подключение устройств сотрудников к Headscale

Устройства используют официальное приложение **Tailscale Client**, настроенное на собственный URL Headscale. Вход через облачный Tailscale account/control server не нужен. URL и команды ниже являются placeholders: подставьте реальный публичный FQDN после установки.

Эти инструкции подключают устройство только к VPN. Текущий TRAVA Web/API слушает `127.0.0.1` на Mac и через Headscale недоступен. Не выдавайте сотрудникам обещание удалённого доступа к сайту, пока не настроены доверенный HTTPS reverse proxy, VPN-only bind/firewall и production server.

Перед выдачей:

1. Администратор создаёт отдельную запись Headscale на сотрудника.
2. Сотрудник инициирует регистрацию своего устройства на `https://<HEADSCALE_FQDN>`.
3. Администратор сверяет имя/тип устройства и подтверждает его (`headscale auth register ...`).
4. В `policy.hujson` добавляется точное имя пользователя в `group:trava-staff`, затем выполняется `headscale policy check --file /etc/headscale/policy.hujson` и `systemctl reload headscale`.
5. Не выдавайте общий аккаунт. Не пересылайте auth key в общий чат. Если администратор регистрирует устройство сам, применяйте одноразовый ключ с коротким сроком (по умолчанию Headscale preauth key одноразовый и действует один час).

## macOS (магазинский компьютер или Mac сотрудника)

1. Установите официальный Tailscale client для macOS.
2. В приложении: удерживая **Option**, нажмите значок Tailscale → **Debug** → **Custom Login Server** → **Add Account…**. Введите `https://<HEADSCALE_FQDN>` и завершите вход в браузере.
3. Для устройств, которые настраивает администратор, CLI-вариант из Terminal:

   ```sh
   sudo tailscale login --login-server https://<HEADSCALE_FQDN>
   ```

4. Для компьютера магазина используйте отдельное серверное устройство с `tag:trava-store`; после одобрения запишите его VPN IP/MagicDNS имя. Порт 5050 не публикуйте через роутер.

## iPhone

1. Установите официальный Tailscale из App Store.
2. Откройте приложение → значок аккаунта → **Log in…** → меню вверху справа → **Use custom coordination server**.
3. Введите `https://<HEADSCALE_FQDN>` и продолжите регистрацию. Администратор Headscale должен одобрить ожидающее устройство.
4. После подключения проверьте VPN status в приложении и доступ к TRAVA только через VPN-адрес. Переключение Wi-Fi/мобильной сети проверьте отдельно на реальном телефоне.

## Android

1. Установите официальный Tailscale из Google Play или F-Droid.
2. Приложение → Settings → **Accounts** → меню ⋮ → **Use an alternate server**.
3. Введите `https://<HEADSCALE_FQDN>`, завершите вход и дождитесь подтверждения устройства администратором.
4. Проверьте подключение и доступ к сайту по VPN-адресу; протестируйте мобильную сеть и смену Wi-Fi.

Для подготовки устройства администратором доступна регистрация с одноразовым Headscale preauth key: в приложении после ввода URL открыть **Accounts** → ⋮ → **Use an auth key**. Ключ выдаётся для конкретного устройства и не хранится в репозитории.

## Windows

1. Установите официальный Tailscale client.
2. Администратор откройте PowerShell и запустите:

   ```powershell
   tailscale login --login-server https://<HEADSCALE_FQDN>
   ```

3. Завершите вход в браузере; администратор подтверждает ожидающее устройство в Headscale.
4. На компьютере магазина с Windows включите **Preferences → Run unattended**, если служба VPN должна работать без вошедшего пользователя. На персональных устройствах это включайте только если такова политика организации.

## Проверка и отзыв

- Администратор VPS: `sudo headscale nodes list`; проверить владельца, hostname, IP и connected/last seen.
- macOS/Windows с CLI: `tailscale status`. В мобильном приложении проверять отображаемый статус VPN.
- Потерянное устройство: `sudo headscale nodes delete --identifier <NODE_ID>`.
- Увольнение сотрудника: удалить его из `group:trava-staff`, проверить policy, выполнить `systemctl reload headscale`, затем `sudo headscale users destroy --name <HEADSCALE_USERNAME>`. В будущем веб-системе отдельно заблокировать аккаунт TRAVA и завершить его сессии.
- Отключение пользователя VPN не заменяет отключение сайта, и наоборот.

### Официальные инструкции Headscale

- [macOS и iOS](https://headscale.net/stable/usage/connect/apple/)
- [Android](https://headscale.net/stable/usage/connect/android/)
- [Windows](https://headscale.net/stable/usage/connect/windows/)
- [Регистрация и pre-auth keys](https://headscale.net/stable/ref/registration/)
