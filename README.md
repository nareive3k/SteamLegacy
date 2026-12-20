# SteamLegacy

**Библиотека Steam на старом Intel Mac.**

SteamLegacy помогает находить, устанавливать и запускать совместимые версии купленных игр на macOS Mojave 10.14.6. Официальный клиент Steam остаётся запущенным в фоне.

[![Скачать SteamLegacy 1.0](https://img.shields.io/badge/Скачать-SteamLegacy_1.0-FF984D?style=for-the-badge)](https://github.com/nareive3k/SteamLegacy/releases/download/v1.0.0/SteamLegacy-1.0-6075-macOS-Intel.zip) · [Инструкция по установке](#установка) · [Гайд: Steam на Mojave](https://steam-mojave-start.coralmagpie3.chatgpt.site) · [Исходники](source) · [Что нового в 1.0](https://github.com/nareive3k/SteamLegacy/releases/tag/v1.0.0)

![SteamLegacy на macOS Mojave: библиотека слева, карточка Dead Cells справа](steamlegacy-split.png)

[Библиотека на всю ширину окна](steamlegacy-library.png)

## Исходники и вход в Steam

[Код релиза 1.0 (6075)](source) можно посмотреть прямо на GitHub. [Архив с исходниками и сборщиком](https://github.com/nareive3k/SteamLegacy/releases/download/v1.0.0/SteamLegacy-1.0-6075-source.zip) позволяет собрать приложение самостоятельно.

Вход подтверждается QR-кодом в Steam. Сессия по умолчанию хранится локально в файле; её можно перенести в macOS Keychain. [Как это устроено и где смотреть в коде](source#как-работает-вход).

## Что умеет

- Поиск по библиотеке и фильтрация игр.
- Просмотр системных требований перед скачиванием, если они доступны в Steam.
- Установка и запуск совместимых игр через Steam.
- Ручная синхронизация сохранений через кнопку **Cloud**. Кнопка **«Играть»** сама ничего не синхронизирует.

## Установка

1. Скачайте ZIP по кнопке выше. Не выбирайте автоматически созданный архив `Source code.zip`.
2. Распакуйте архив целиком и откройте `install.command`.
3. Следуйте подсказкам установщика. Компиляция и Apple Command Line Tools не нужны; может понадобиться интернет для установки Python и зависимостей.
4. Войдите в Steam. Если официальный клиент попросит войти отдельно, используйте тот же аккаунт и оставьте клиент запущенным в фоне.
5. В игре со Steam Cloud нажмите **Cloud** перед запуском, чтобы скачать прогресс, и после выхода, чтобы отправить изменения.

## Совместимость

Запуск проверен на MacBook Pro 13″ Mid 2012 (Intel Core i5, Intel HD Graphics 4000, 8 ГБ ОЗУ, macOS Mojave 10.14.6). Совместимость и Steam Cloud зависят от игры и её версии. Приложение не подписано Developer ID.

SteamLegacy не связан с Valve. Требуется собственный аккаунт Steam и лицензия на игру.
