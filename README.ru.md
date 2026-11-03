# Syncope

[English](README.md) | [Русский](README.ru.md)

Локальный асинхронный сервис для каталогизации, интеллектуальной дедупликации и кроссплатформенной синхронизации музыкальной медиатеки между ПК (Windows) и Android-устройством (через ADB), а также управления плейлистами.

> **Статус:** ранняя стадия разработки. Доменный слой с юнит-тестами, архитектурная документация, инструменты, Windows-транспорт файловой системы и Android ADB-транспорт уже готовы; персистентность, прикладные сервисы и движки ещё не реализованы.
>
> **Полнота Android:** сканирование библиотеки намеренно консервативно. Кадр sync `DONE` не доказывает успешный `opendir`/`readdir`, поэтому LIBRARY-снапшоты Android остаются частичными и не могут служить основанием для автоматического destructive reconciliation. Поддерживаемый профиль требует одновременно `stat_v2` и `ls_v2`; это безопасный partial transport, а не подтверждённо-полный.

## Ключевые идеи

- **Гипер-настраиваемость** — поведение любого узла системы (стратегии матчинга, пулы загрузок, Master-устройство, раскладка файлов) определяется гранулярным `config/config.yaml`, который правится как вручную, так и через бота на лету.
- **Headless-ядро с Telegram UI** — Sync/Catalog Engine работает автономно; Telegram-бот (`aiogram 3.x` + `aiogram-dialog`) — внешний пульт управления и визуализатор стейта.
- **DDD & Data Mapper** — слои `domain` / `application` / `infra` / `db` с контрактами `Base*`; ORM-модели изолированы от доменных сущностей.
- **Async-first** — полная неблокирующая модель I/O: диск, сеть, ADB (`async_adbutils`) и CLI-подпроцессы.

## Технологический стек

Python 3.12+ · SQLite (aiosqlite) · SQLAlchemy 2.1.4 · Alembic · ruamel.yaml + pydantic · mutagen · aiohttp · jmespath · async_adbutils · aiogram 3.x + aiogram-dialog · matplotlib · openpyxl · Fluent (i18n)

Разработка: uv · ruff · mypy (strict) · pytest

## Структура проекта

```
src/syncope/
├── application/   # use-cases: каталог, матчинг, синхронизация, удаление, задачи, ...
├── bootstrap/     # composition root, жизненный цикл приложения
├── config/        # YAML Engine: загрузка / запись / валидация config.yaml
├── core/          # события, порт i18n
├── db/            # SQLAlchemy-модели, мапперы, репозитории, миграции
├── domain/        # сущности, объекты-значения, правила и порты
├── infra/         # адаптеры: adb, fs, hashing, metadata, http, cache, proc
├── plugins/       # модули расширения: ytdlp, vk_music, shazamio, tag_organizer
└── ui/telegram/   # бот: диалоги, клавиатуры, мидлвары, презентеры, локали
tests/             # unit / integration / e2e + factories и fixtures
docs/adr/          # архитектурные решения (EN)
```

## Подключение Android

Файловые операции никогда не запускают CLI `adb`. Установите platform-tools отдельно и используйте явный helper:

```bash
uv run python scripts/adb_setup.py start-server
uv run python scripts/adb_setup.py pair --pair-address 192.0.2.10:37000
uv run python scripts/adb_setup.py connect --address 192.0.2.10:5555
uv run python scripts/adb_setup.py status
```

`usb-tcpip` требует `--yes` и явный `--serial`, если подключено несколько устройств; используйте его только в доверенной сети. Вернуть устройство на USB: `scripts/adb_setup.py usb --serial SERIAL`. Код сопряжения запрашивается интерактивно и передаётся через stdin — он не попадает в argv или логи.

Hardware-тесты опциональны и создают только одноразовые подкаталоги внутри указанного root:

```bash
SYNCOPE_ANDROID_SERIAL=emulator-5554 SYNCOPE_ANDROID_ROOT=/sdcard/Download \
  uv run pytest tests/integration/adb -m hardware
```

## Разработка

```bash
uv sync                 # установить зависимости в .venv
uv run ruff check .     # линт
uv run ruff format --check . # форматирование
uv run mypy             # проверка типов (strict)
uv run pytest           # тесты
```

## Документация

- Базовая концепция (RU): [`docs/базовая концепция.txt`](docs/%D0%B1%D0%B0%D0%B7%D0%BE%D0%B2%D0%B0%D1%8F%20%D0%BA%D0%BE%D0%BD%D1%86%D0%B5%D0%BF%D1%86%D0%B8%D1%8F.txt)
- ADR (EN): [`docs/adr/README.md`](docs/adr/README.md)

## Лицензия

Лицензия пока не выбрана; пустой файл LICENSE не предоставляет прав на использование.
