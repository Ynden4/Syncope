# Syncope

[English](README.md) | [Русский](README.ru.md)

Локальный асинхронный сервис для каталогизации, интеллектуальной дедупликации и кроссплатформенной синхронизации музыкальной медиатеки между ПК (Windows) и Android-устройством (через ADB), а также управления плейлистами.

> **Статус:** MVP (CLI). Реализованы: доменный слой, архитектурная документация, инструменты, Windows- и Android ADB-транспорты, персистентность и конфигурация, read-only сканирование устройств, приём музыкального каталога, приём плейлистов, matching, discovery пар плейлистов, scoped-синхронизация плейлистов с guarded create и сохранением связей, долговечный журнал задач, sealed-синхронизация файлов (`catalog sync plan`/`apply`/`inspect`) с inspectable step ledger: COPY по умолчанию и opt-in versioned DELETE; явное удаление (OmniDelete, device-only и DB-only), а также составной full sync (`sync run`) поверх catalog COPY, playlist writes и доказанных OmniDelete-целей с единым durable-ledger. Telegram UI и плагины загрузок ещё не реализованы.
>
> **Полнота Android:** сканирование библиотеки намеренно консервативно. Кадр sync `DONE` не доказывает успешный `opendir`/`readdir`, поэтому LIBRARY-снапшоты Android остаются частичными и не могут служить основанием для автоматического destructive reconciliation. Для `preserve_tree` отсутствие проверяется точечным `stat` по всем выбранным roots; для `flat` используется bounded recursive proof с `find -print0`, `stat_v2` и проверкой идентичности каталогов. Любая ошибка, тайм-аут или symlink дают явный issue/conflict, а не absence.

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
├── ui/cli/        # foreground CLI: устройства, сканы, каталог, плейлисты, задачи
└── ui/telegram/   # бот: диалоги, клавиатуры, middleware, презентеры, локали
tests/             # unit / integration / e2e + factories и fixtures
docs/adr/          # архитектурные решения (EN)
```

## Установка

Установите зафиксированные зависимости, создайте рабочие файлы из примеров, один раз примените схему и проверьте console entry point:

```bash
uv sync --locked
cp config/config.example.yaml config/config.yaml
cp config/directory_pairs.example.yaml config/directory_pairs.yaml
cp config/playlist_pairs.example.yaml config/playlist_pairs.yaml
cp .env.example .env
uv run alembic upgrade head
uv run syncope devices list
```

`uv run syncope ...` эквивалентно `uv run python -m syncope.main ...`.

## Конфигурация

`config/config.yaml` — единственный источник истины для общих настроек. Он проверяется строгими pydantic-схемами и редактируется как вручную, так и через бота; программные изменения атомарно заменяют только нужную ветку и сохраняют комментарии вне её. `devices.items` — список дескрипторов с дискриминатором `kind`, поэтому поддерживается любое число Windows- и Android-устройств; `devices.master` — id устройства или `bidirectional`. Два **pair-файла** вынесены отдельно, потому что они машинно-зависимы или заполняются автоматически, а `full_sync.scope_policy` и `deletion` остаются в `config.yaml` и перечислены ниже:

- `config/directory_pairs.yaml` — корни библиотеки, сопоставленные между устройствами по id (`targets`, `playlist_targets`, `paths`, `roles`, `excluded`). Файл ведётся вручную. `roles` (`tracks`/`playlists`) применяются к самому глубокому подходящему корню; отсутствующая запись означает обе роли. `targets` обязан указывать на существующий корень с ролью `tracks`, `playlist_targets` — с ролью `playlists`; для playlist-only устройства оба ключа необязательны. Исключения устройства действуют независимо от роли и глубины.
- `config/playlist_pairs.yaml` — пары плейлистов с необязательным `master`-устройством и одной или несколькими ссылками. Заполняется командой `playlists discover --save` или подтверждённым `playlists sync apply`; новые auto-пары создаются с `master: null`, ручные правки (`source: manual`) сохраняются, а созданные пары получают `matched_by: created` и `confidence: null`. Пара может начинаться с одной ссылки; `playlists.create_missing: true` создаёт отсутствующую копию, а вторая ссылка добавляется compare-and-swap после проверенной публикации.
- `playlists.missing_entries` (`off` по умолчанию, `report` или `remove`) обрабатывает строки, чей файл отсутствует на обоих спаренных устройствах. Очистка разрешена только внутри directory pair с зеркальными `tracks`-корнями и только после exact targeted observations; `report` добавляет non-blocking issue без перезаписи, `remove` перезаписывает плейлист без строки, а пустой плейлист остаётся валидным (`#EXTM3U`). `full_sync.missing_entries` переопределяет режим для `sync run`; эффективный режим запечатывается в план.
- `full_sync.scope_policy` (`device` по умолчанию или `catalog_scope`) определяет, насколько далеко full-sync-удаление смотрит на известные копии. `device` сохраняет строку при копии вне выбранной пары; `catalog_scope` пропускает весь кандидат, если любая известная локация вне выбранного catalog scope. Значение запечатывается в план.
- `full_sync.missing_playlists` (`keep` по умолчанию, `report` или `delete`) обрабатывает master-плейлист, доказанно отсутствующий на лидере. `report` ничего не меняет и добавляет информацию; `delete` удаляет точную follower-копию (или только проверяет отсутствие с `cleanup_only`, если обе стороны пусты), удаляет строки плейлиста в каталоге и удаляет или отключает пару в конфигурации через compare-and-swap. Bidirectional-пары никогда не удаляются; требуется `--confirm-deletes`.
- Секция `deletion` в `config.yaml` управляет только OmniDelete: `omni.matched_copies` (`off`, `accepted` или `sha256` по умолчанию), необязательный `omni.matching_min_score`, `playlists.purge` (по умолчанию `true`) и `playlists.unsupported` (`block` или `preserve`). `playlists.auto_purge_on_delete` остаётся deprecated-алиасом `deletion.playlists.purge`. Прямое device-only/DB-only удаление от этой политики не зависит.
- `logging` настраивает логирование только для пространства логгеров `syncope`: `level`, ротируемый `file` (`null` отключает файл), `max_bytes`, `backup_count` и `console` (stderr). Явно переданные секреты маскируются; токены и коды сопряжения ADB не должны попадать в логи.

Создайте рабочие файлы из примеров, как показано в разделе [Установка](#установка). Рабочие файлы в `.gitignore`, в репозитории остаются только примеры. Секреты (токен Telegram и будущие токены плагинов) хранятся только в `.env`, не в YAML. Относительные пути разрешаются от корня проекта, а не от текущего каталога процесса. Нестандартные пути задаются через `SYNCOPE_CONFIG`, `SYNCOPE_DIRECTORY_PAIRS` и `SYNCOPE_PLAYLIST_PAIRS`; `SYNCOPE_DATABASE_URL` и `SYNCOPE_ANDROID_SERIAL` переопределяют URL базы и серийный номер единственного включённого Android-устройства во время выполнения, не изменяя файл.

## Foreground CLI

Реализованный срез — headless CLI, работающий в переднем плане. Схема применяется один раз, как показано в разделе «Установка»; запускайте команды из корня проекта:

```bash
uv run python -m syncope.main devices list
uv run python -m syncope.main devices show pc
uv run python -m syncope.main scan pc
uv run python -m syncope.main catalog scan pc
uv run python -m syncope.main catalog list --limit 50
uv run python -m syncope.main catalog show <track id>
uv run python -m syncope.main catalog search <text>
uv run python -m syncope.main playlists scan pc
uv run python -m syncope.main playlists list --limit 50
uv run python -m syncope.main playlists discover --left-device pc --right-device phone --json
uv run python -m syncope.main playlists sync plan --left-device pc --right-device phone --json
uv run python -m syncope.main playlists sync apply <32 hex> --json
uv run python -m syncope.main playlists sync inspect <32 hex> --json
uv run python -m syncope.main playlists sync inspect <32 hex> --backup-dir <dir>
uv run python -m syncope.main matching run --local-device pc --remote-device phone
uv run python -m syncope.main matching run --local-device pc --remote-device phone --pair <pair id>
uv run python -m syncope.main catalog sync plan --left-device pc --right-device phone --slot music
uv run python -m syncope.main catalog sync plan --left-device pc --right-device phone --slot music --include-deletes
uv run python -m syncope.main catalog sync apply --plan-id <32 hex> --json
uv run python -m syncope.main catalog sync apply --plan-id <32 hex> --confirm-deletes --json
uv run python -m syncope.main catalog sync inspect --plan-id <32 hex> --json
uv run python -m syncope.main catalog sync inspect --plan-id <32 hex> --observe --json
uv run python -m syncope.main sync run --left-device pc --right-device phone --slot music
uv run python -m syncope.main sync run --left-device pc --right-device phone --slot music --confirm-deletes --json
uv run python -m syncope.main sync run --left-device pc --right-device phone --pair <pair id> --playlist-pair <pair id> --scope-policy device
uv run python -m syncope.main catalog omni-delete <track id> --json
uv run python -m syncope.main catalog delete-device <track id> --device pc --json
uv run python -m syncope.main catalog delete-db <track id> --confirm --json
uv run python -m syncope.main playlists delete-device <playlist id> --json
uv run python -m syncope.main playlists delete-db <playlist id> --confirm --json
uv run python -m syncope.main deletion inspect <plan id> --json
uv run python -m syncope.main deletion inspect <plan id> --observe --json
uv run python -m syncope.main deletion apply <plan id> --confirm --json
uv run python -m syncope.main deletion resume <plan id> --confirm --json
uv run python -m syncope.main tasks list
uv run python -m syncope.main tasks show <task id> --json
uv run python -m syncope.main tasks journal <task id> --json
```

`scan DEVICE` снимает read-only снапшот устройства. `catalog scan DEVICE` читает метаданные, хеширует подходящее аудио и сохраняет треки; аудио вне корней с ролью `tracks` отбрасывается до I/O. `playlists scan DEVICE` импортирует `.m3u8` только из корней с ролью `playlists` и сопоставляет записи только с уже существующими треками каталога: сначала выполните `catalog scan`; отсутствующие треки попадают в диагностику и никогда не создаются импортом плейлистов. Вложенный playlist-only корень не считается музыкальным, а запись может ссылаться из playlist-корня в tracks-корень, но не наоборот. Android-записи с `/sdcard`, `/storage/self/primary` или `/mnt/sdcard` перед сопоставлением приводятся к тому варианту storage-пути, который используют настроенные корни. Read-команды не захватывают транспорт и executor lock. Добавьте `--json` для UTF-8 JSON. Коды выхода: `0` успех, `2` неверный ввод/неизвестный id/нет подтверждения/неизвестный или уже запущенный план, `3` частичный скан, конфликт, недоказанная проверка, незавершённый или uncertain apply, `4` сбой транспорта/БД/журнала, `5` executor занят, `130` отменено.

### Синхронизация плейлистов

`playlists discover` выполняет read-only трассировку по имени/содержимому и печатает предложения, включая ambiguous и unverified. `--save` добавляет только eligible auto-пары с `master: null`; `--accept-unverified` явно подтверждает непроверенные совпадения по имени. Существующие manual, master, disabled и created записи резервируют свои физические стороны; без `--save` ничего не пишется.

`playlists sync plan` сохраняет sealed v2-план, не изменяя ни одно устройство. `--pair` ограничивает план одним id пары. При `playlists.create_missing: true` planner может создать отсутствующую копию из единственной валидной исходной копии включённой пары или синтезировать пару для действительно непарного плейлиста, если live-листинг совпадает с каталогом и для него нет ни одного discovery-предложения. Явная ссылка важнее mapping; иначе отсутствующий путь строится по тому же id `DirectoryPairConfig` с ролью `playlists`, затем по `playlist_targets`, с сохранением подкаталогов и basename источника. В режиме `master` источник обязан быть лидером; в `bidirectional` можно создать любую отсутствующую сторону. Пустой источник рендерится как валидный `#EXTM3U`; неразрешимая запись блокирует весь create. Пары с двумя отсутствующими сторонами, неизвестные/занятые цели, коллизии и неоднозначный discovery получают issue и не дают действия. При `playlists.missing_entries: report|remove` строки, доказанно отсутствующие на всех зеркальных сторонах, только репортятся без перезаписи или удаляются обычным guarded merge; остальные строки и файлы, существующие хотя бы на одной стороне, не затрагиваются. `sync run` дополнительно может создать отсутствующую копию выбранной неполной пары при `create_missing`, а две доказанно пустые стороны остаются информационными вместо блокировки. На Android create сначала использует проверенный hard link, а при его отсутствии — эксклюзивный маркер `#SYNCOPE-CLAIM` и проверенный no-copy rename, поэтому FUSE-хранилище без hard links больше не отключает create; незавершённый claim показывается как `playlist_create_claim_present` и требует inspect/ручного удаления перед новым планом.

`playlists sync apply` принимает только сохранённый `plan_id`. Перед стартом каждого шага ledger он заново читает pair store и fingerprint конфигурации, проверяет применимость, перед dispatch перепроверяет цель, после публикации проверяет байты и только затем сохраняет ссылку пары через compare-and-swap. Backup есть только у replace-шагов; у create `backup = NULL`. Windows использует проверенную родительскую цепочку и `rename_without_replacing`; Android — проверенную публикацию hard-link из той же папки, без `mv -n`, прямого `push` и частично видимой копии. Если безопасного примитива нет — `create_unavailable`. Если dispatch нельзя доказать или YAML-ссылка не сохранилась, apply останавливается со статусом `uncertain` (`create_uncertain` / `playlist_link_unsaved`) и никогда не повторяет публикацию. `playlists sync inspect` читает ledger и текущие байты без устройств (опционально экспортирует сохранённые backup'ы replace), показывает `published`/`absent`/`divergent`/`unknown`, `link_state` (`saved`/`missing`/`not_required`) и наличие backup.

### Синхронизация каталога

`catalog sync plan` создаёт durable задачу `catalog_sync_plan`, наблюдает обе стороны и сохраняет sealed JSON-план в `sync_plans`; `plan_id` выделяется до I/O. `--slot` и `--pair` взаимоисключающие: `--pair` берёт ровно два физических root одного pair, без остальных зеркал слота. `--include-deletes` повышает только те sealed preview, для которых scoped-доказательство отсутствия свежее и проверено; исполняемые DELETE индексируются после всех COPY в `sync_steps`. `catalog sync apply` принимает только `plan_id` (позиционно или через `--plan-id`), перед первой записью заново проверяет sealed plan, конфигурацию, source facts и отсутствие target, затем выполняет COPY и DELETE через ledger `pending -> running -> done|failed|uncertain`. Для плана с DELETE обязателен `--confirm-deletes`; без него команда завершается до создания apply-задачи. `catalog sync inspect` читает `sync_plans`/`sync_steps` без устройств и транспортов. Повторный apply того же плана — ошибка `sync_plan_consumed`.

### Явное удаление

Удаление — отдельный hard-delete-контур; оно никогда не выводится из sync-плана. `catalog omni-delete` запечатывает OmniDelete-артефакт для одного трека. `deletion apply` / `resume` требуют `--confirm`, сначала перезаписывают M3U8, затем удаляют аудиофайлы и одной транзакцией удаляют каталожные записи; каждый шаг фиксируется в `deletion_plans` / `deletion_steps`. `deletion inspect` только читает журнал; `--observe` записывает read-only наблюдения по uncertain-целям.

`catalog delete-device` удаляет один точный аудиофайл и ссылки на него в управляемых M3U8 на выбранном устройстве, сохраняя каталожные строки; `playlists delete-device` удаляет один управляемый `.m3u8`, сохраняя строки плейлистов. `catalog delete-db` / `playlists delete-db` удаляют только каталожные строки и никогда файлы. Режим OmniDelete задаёт `deletion.omni.matched_copies`: `off` удаляет только выбранный трек, `accepted` — также принятые каталожные совпадения, `sha256` (по умолчанию) — только принятые совпадения с одинаковым полным SHA-256. Отсутствие полного хеша никогда не запускает новое хеширование ради разрешения удаления. Внешние и неуправляемые локации сохраняются с warning `unmanaged_locations_kept`. `deletion.playlists.purge=false` пропускает перезапись M3U8, но всё равно удаляет позиции из плейлистов; `unsupported=preserve` сохраняет неподдерживаемые строки M3U8 и выдаёт warning `unsupported_lines_preserved`.

### Полная синхронизация

`sync run` — единая точка входа full sync. Команда резервирует пару устройств, выполняет read-only двухстадийное планирование каталога и плейлистов и отдельный неизменяемый план удаления. Если в плане есть unlinks, purge или удаление каталога, без `--confirm-deletes` команда завершается с `EXIT_INVALID`, освобождает reservation и не создаёт задачу. После подтверждения одна задача `full_sync` в одной транзакции сохраняет и claim-ит оба subplan, затем выполняет catalog COPY, playlist writes, OmniDelete и финальную транзакцию БД через `full_sync_runs` / `full_sync_actions`. Запуск fail-stop: partial/interrupted не возобновляется, нужен новый `sync run`. Коды выхода: `0` complete, `2` invalid/нет `--confirm-deletes`, `3` blocker/partial/incomplete, `4` failed/interrupted, `5` reservation busy, `130` cancelled. Устаревший single-location владелец target-пути безопасно объединяется во время копирования: ссылки плейлистов переходят на скопированный source-track, stale-строка удаляется, аудиофайлы не удаляются; `--confirm-deletes` не требуется. Схема плейлистов v2 остаётся применимой; full sync использует v3 с projected COPY guards. При `full_sync.missing_playlists: report|delete` доказанно отсутствующий master-плейлист становится информационным или удаляется вместе с follower-копией; `delete` выполняет guarded `playlist_delete` после playlist purges, удаляет строки плейлиста в финальной транзакции и затем удаляет или отключает пару в конфигурации через compare-and-swap. Если обе стороны пусты, выполняется только проверка отсутствия (`cleanup_only`); изменённая или отсутствующая пара блокирует запуск до любых файловых или DB-изменений.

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
SYNCOPE_ANDROID_SERIAL=emulator-5554 \
SYNCOPE_ANDROID_ROOT=/sdcard/Download \
SYNCOPE_HARDWARE_MEDIA_DIR=/path/to/local/music \
  uv run pytest tests/integration/adb -m hardware
```

`SYNCOPE_HARDWARE_MEDIA_DIR` нужен только real-media hardware-проверкам. Без hardware-переменных opt-in проверки пропускаются.

## Разработка

```bash
uv sync --locked        # установить точные версии из lock-файла в .venv
uv run ruff check .     # линт
uv run ruff format --check . # форматирование
uv run mypy             # проверка типов (strict)
uv lock --check              # проверить, что uv.lock соответствует pyproject.toml
uv run mypy --platform linux # поймать Linux-only ошибки типов на Windows
uv run pytest           # тесты
```

`--locked` делает локальную установку воспроизводимой по `uv.lock`, а `uv lock --check` проверяет, что lock всё ещё соответствует `pyproject.toml`. Один и тот же набор тестов запускается в CI на Windows и Linux. Windows-тесты файловых адаптеров и ADB hardware-тесты автоматически пропускаются на Linux/без opt-in устройства; ни один платформенный тест не должен валить Linux job.

## Документация

- Карта проекта (EN): [`docs/project-map.md`](docs/project-map.md)
- Базовая концепция (RU): [`docs/базовая концепция.md`](docs/%D0%B1%D0%B0%D0%B7%D0%BE%D0%B2%D0%B0%D1%8F%20%D0%BA%D0%BE%D0%BD%D1%86%D0%B5%D0%BF%D1%86%D0%B8%D1%8F.md)
- ADR (EN): [`docs/adr/README.md`](docs/adr/README.md)
- Решение full sync: [`docs/adr/0033-full-sync.md`](docs/adr/0033-full-sync.md)
- Решение об очистке отсутствующих плейлистов: [`docs/adr/0034-playlist-missing-cleanup.md`](docs/adr/0034-playlist-missing-cleanup.md)
- Решение о portable-создании плейлистов: [`docs/adr/0035-playlist-exclusive-claim-create.md`](docs/adr/0035-playlist-exclusive-claim-create.md)

## Лицензия

MIT License. См. [LICENSE](LICENSE). Copyright (c) 2026 Ynden4.
