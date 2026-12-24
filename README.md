# SteamLegacy

**Библиотека Steam на старом Intel Mac. Актуальная версия: 1.0.4 (6086).**

SteamLegacy помогает находить, устанавливать и запускать совместимые версии купленных игр на macOS Mojave 10.14.6. Официальный клиент Steam остаётся запущенным в фоне.

[![Скачать SteamLegacy 1.0.4](https://img.shields.io/badge/Скачать-SteamLegacy_1.0.4-FF984D?style=for-the-badge)](https://github.com/nareive3k/SteamLegacy/releases/download/v1.0.4/SteamLegacy-1.0.4-6086-macOS-Intel.zip) · [Установка](#установка) · [Гайд: Steam на Mojave](https://steam-mojave-start.coralmagpie3.chatgpt.site) · [Исходники](source) · [Релиз 1.0.4](https://github.com/nareive3k/SteamLegacy/releases/tag/v1.0.4)

![SteamLegacy 1.0.3 на macOS Mojave: библиотека слева, карточка Dead Cells справа](steamlegacy-split.png)

![SteamLegacy 1.0.3: библиотека на всю ширину окна](steamlegacy-library.png)

## Что нового в 1.0.4 (6086)

- **Системный прокси macOS для Cloud.** SteamLegacy использует системный выбор маршрута для HTTPS GET/PUT, включая правила исключений. Поддержаны прямое соединение и стандартный HTTP CONNECT, используемый в настройке Secure Web Proxy (HTTPS). SOCKS, PAC и прокси с отдельной авторизацией не поддерживаются; скрытого обхода через прямой маршрут нет.
- **Безопасный транспорт.** Исходный сервер Steam Cloud, HTTPS и проверка сертификата сохранены. Настройки macOS не меняются. Автоматические повторы отправки не добавлены; журнал, защита от повторной записи и ручная кнопка Cloud остаются как в 1.0.3.
- **Проверка маршрута.** `SteamLegacy-Cloud-Proxy.command` из полного архива показывает выбранный системой тип маршрута и проверяет только публичные HTTPS-корни двух серверов, не читая и не отправляя сохранения.
- Интерфейс, проверка совместимости и параллельная работа не изменены.

## Возможности, представленные в 1.0.3 (6084)

- **Надёжнее Cloud.** Незавершённая отправка проверяется по точному файлу, исходной ревизии и фактическим байтам. Повтор допустим только для неподтверждённой операции при доказанном исходном состоянии. После успешного PUT этап Commit записывается в журнал; при потерянном ответе, временно устаревшем списке или завершённом Commit приложение только проверяет запись чтением. Повторного PUT нет.
- **Подтверждение фактического прогресса.** Размер, SHA-1, платформы и скачанные байты проверяются до завершения операции. Если другие облачные записи изменились, подтверждается только точно проверенный файл, остальные не принимаются автоматически. Более новый локальный прогресс сохраняется; после новой подтверждённой игровой сессии он может быть отправлен обычной кнопкой Cloud.
- **Понятная диагностика сети.** Строка состояния различает Valve API, HTTPS GET/PUT, DNS, подключение и TLS; показывает публичное имя сервера, когда оно известно, без подписанных URL или токенов. Дополнительная команда `SteamLegacy-Cloud-Network.command` проверяет доступность серверов без чтения или отправки сейвов.
- **Совместимость во время скачивания.** Проверка требований и совместимости работает отдельно от активной загрузки.
- **Игра и загрузки одновременно.** Можно запустить другую уже полностью установленную и зарегистрированную игру, пока скачивается одна игра. Запуск недоустановленной или скачиваемой игры заблокирован. SteamLegacy не вводит собственного ограничения скорости во время игры; реальная скорость зависит от сети, диска, Steam и общей нагрузки.
- **Новый стеклянный интерфейс.** Фон из обложки выбранной игры (или первой видимой игры при отсутствии выбора), плавное размытие, полупрозрачные панели, чёткая обложка, мягкий выбор и оранжевая кнопка запуска. Размытие готовится асинхронно и кэшируется, без постоянного живого размытия.

## Основные возможности

- **Ставит совместимый официальный Steam.** На чистой системе `install.command` скачивает архивную сборку Valve `1726604483` для Mojave и проверяет её файлы. Если эта сборка уже установлена и проходит проверку, скачивать её заново не нужно. Если найден другой клиент, установщик не заменяет его автоматически. [Как устроена загрузка](source/archive_bootstrap.py).
- **Загружает вашу библиотеку из Steam.** Авторизация QR-кодом в мобильном Steam, без ввода пароля в SteamLegacy. Если официальный клиент запросит вход, войдите там в тот же аккаунт.
- **Оставляет функции Steam за официальным клиентом.** Во время игры он остаётся запущенным в фоне. Учёт времени и достижения работают через Steam, когда их поддерживает конкретная игра.
- **Помогает выбрать игру и сборку.** Поиск, фильтры, проверка совместимости и просмотр опубликованных требований до скачивания.

### Сохранения: кнопка Cloud

Если синхронизируете сохранения через SteamLegacy, оставьте **штатный Steam Cloud в клиенте Steam выключенным**. Так два механизма не будут одновременно пытаться обновить одни и те же файлы. До игры нажмите **Cloud**, чтобы скачать прогресс, а после выхода нажмите **Cloud** ещё раз, чтобы отправить новые или изменённые сейвы. При конфликте облачная версия не перезаписывается автоматически. **«Играть»** сама ничего не синхронизирует. Если предыдущая отправка уже завершилась, первый клик проверит её без повторной записи; следующий клик обработает оставшиеся изменения при выполнении условий безопасности.

## Установка

1. Скачайте и полностью распакуйте [ZIP 6086](https://github.com/nareive3k/SteamLegacy/releases/download/v1.0.4/SteamLegacy-1.0.4-6086-macOS-Intel.zip). Это полный архив: подходит для чистой установки и прямого обновления, устанавливать предыдущие версии по очереди не нужно.
2. Если SteamLegacy открыт, закройте его (⌘Q). Официальный Steam можно оставить открытым. Запустите `install.command`.
3. Нужны Apple Command Line Tools; полный Xcode не нужен. При первой установке нужен интернет. Установщик собирает Intel-приложение с целевой системой macOS 10.14 до замены, при обновлении Steam и игры не переустанавливаются.

Подтвердите вход в библиотеку по QR-коду в мобильном Steam. Если официальный клиент попросит войти отдельно, используйте тот же аккаунт и оставьте клиент запущенным.

[Предыдущая версия 1.0.3 (6084)](https://github.com/nareive3k/SteamLegacy/releases/tag/v1.0.3) и [версия 1.0.2 (6077)](https://github.com/nareive3k/SteamLegacy/releases/tag/v1.0.2) остаются доступными.

## Исходники и вход в Steam

[Исходники](source) соответствуют исполняемому коду сборки 6086; полный установочный архив также содержит сборочный шаблон и инструкции.

Сессия по умолчанию хранится локально в файле; её можно перенести в macOS Keychain. [Как это устроено](source#как-работает-вход). Не публикуйте QR-коды, токены, полный журнал или подписанные ссылки Steam Cloud.

## Совместимость и проверка

На реальном Intel Mac с macOS Mojave 10.14.6 автор подтвердил отправку и проверку скачиванием двух файлов сохранения Fahrenheit через системный HTTPS-прокси на сборке 6086. Пройдены 59 синтетических тестов, включая операции рабочего backend, восстановление незавершённых отправок, конфликтные и сетевые сценарии, параллельность и локальный HTTPS CONNECT с проверкой сертификата. Это не означает проверку всех игр, типов прокси, измерение скорости параллельных загрузок или производительности интерфейса. Совместимость и Steam Cloud зависят от игры, версии и сети. Приложение не подписано Developer ID.

SteamLegacy не связан с Valve. Требуется собственный аккаунт Steam и лицензия на игру.

## English summary

SteamLegacy 1.0.4 (build 6086) targets Intel Macs running macOS Mojave 10.14.6. New: Cloud HTTPS GET/PUT follows macOS system proxy selection, including bypass rules. Direct routing and standard HTTP CONNECT (Secure Web Proxy / HTTPS) are supported; SOCKS, PAC and separately authenticated proxies are not supported. There is no silent direct fallback, TLS verification is retained, and no new automatic upload retries are introduced. `SteamLegacy-Cloud-Proxy.command` checks only public HTTPS roots and reports the selected route, without accessing saves. Existing durable commit reconciliation, compatibility checks during downloads, playing another installed game while downloading, no SteamLegacy-imposed bandwidth cap, and the smooth glass UI remain unchanged. Download the [full installer](https://github.com/nareive3k/SteamLegacy/releases/download/v1.0.4/SteamLegacy-1.0.4-6086-macOS-Intel.zip), unpack it and run `install.command` with Apple Command Line Tools. The installer builds the x86_64 app locally before replacing an older version; official Steam and saves remain in place. The author confirmed two Fahrenheit files uploaded and verified on native Mojave via system HTTPS proxy; 59 synthetic tests passed. Whole-library compatibility, all proxy modes and measured parallel/graphics performance remain unverified. Keep official Steam running and disable its own Cloud when using SteamLegacy's manual Cloud button. [Previous 1.0.3 release](https://github.com/nareive3k/SteamLegacy/releases/tag/v1.0.3) remains available.
