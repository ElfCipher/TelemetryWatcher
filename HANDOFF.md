# Контекст проекта: Telemetry

Файл для быстрого восстановления контекста следующим агентом.
Все работы выполнялись в `/home/stas/Telemetry`.

## 1. Что это

Лёгкий сервис телеметрии для Linux по требованиям из `TASK.md`:
один процесс FastAPI + Uvicorn, сбор метрик через `psutil`, кольцевой буфер в
памяти, опциональный SQLite, REST + WebSocket, статический SPA-фронтенд.

`TASK.md` — исходное ТЗ, не переписывался. `README.md` — инструкция по
развёртыванию.

## 2. Текущее состояние

- Версия: `1.3.1`, пакет `telemetry`, модуль `telemetry`.
- Тесты: **64 passed** (`pytest`).
- Линтер: **ruff — all checks passed**.
- Сборка: wheel и sdist успешно собираются.
- Пробные запуски: REST, WebSocket, браузер, SQLite, auth — проверены.
- Серверы после проверок остановлены, порты `8765–8767` свободны.
- Git-репозитория в каталоге нет.

## 3. Структура

```text
/home/stas/Telemetry/
├── TASK.md                    # исходное ТЗ
├── README.md                  # запуск, env, systemd, примеры API
├── LICENSE                    # MIT
├── Makefile                   # install / test / lint / run / build / clean
├── pyproject.toml             # пакет, зависимости, pytest, ruff
├── requirements.txt
├── requirements-dev.txt
├── .gitignore
├── deploy/
│   └── telemetry.service      # systemd-юнит
├── telemetry/
│   ├── __init__.py            # __version__
│   ├── __main__.py            # python -m telemetry
│   ├── main.py                # CLI + uvicorn
│   ├── config.py              # Settings, env TELEMETRY_*
│   ├── models.py              # Pydantic-модели протокола
│   ├── collector.py           # оркестратор MetricsCollector, scheduler, broadcaster
│   ├── collectors/            # независимые Collector-ы по группам метрик
│   │   ├── base.py            # интерфейс Collector
│   │   ├── cpu.py
│   │   ├── memory.py
│   │   ├── network.py
│   │   ├── temperature.py
│   │   ├── processes.py
│   │   ├── disks.py           # статическая топология дисков + динамика usage/I/O
│   │   └── common.py
│   ├── storage.py             # deque + asyncio.Lock + SQLite
│   ├── api.py                 # FastAPI, REST, WS, static, auth
│   └── frontend/
│       ├── index.html
│       ├── style.css
│       ├── app.js
        ├── icon.png
│       └── vendor/chart.umd.min.js   # Chart.js 4.4.7, MIT, локально
├── tests/
│   ├── conftest.py
│   ├── test_config.py
│   ├── test_storage.py
│   ├── test_collector.py
│   ├── test_api.py
│   └── test_websocket.py
├── dist/                      # артефакты сборки
└── .venv/                     # рабочее окружение (не входит в пакет)
```

## 4. Архитектура и ключевые решения

### Collector (`telemetry/collector.py`, `telemetry/collectors/`)

- `Collector` (`collectors/base.py`) — интерфейс подколлектора: `collect()`
  возвращает словарь с полями `MetricPoint` (например `{"cpu": {...}}`),
  `prime()` прогревает rate-счётчики. `MetricsCollector` принимает список
  `collectors` в конструкторе (по умолчанию собирает стандартный набор) и
  только оркестрирует: добавляет timestamp, объединяет фрагменты, изолирует
  исключения отдельного коллектора, пишет в storage и публикует в broadcaster.
- Подколлекторы: `CpuCollector` (один вызов
  `psutil.cpu_percent(percpu=True)`, общий процент — среднее по ядрам;
  `os.getloadavg()`), `MemoryCollector`, `NetworkCollector`,
  `TemperatureCollector` (sysfs `/sys/class/thermal/thermal_zone0/temp`, затем
  `psutil.sensors_temperatures()`), `ProcessCollector` (топ по CPU;
  `memory_percent` запрашивается только у кандидатов на попадание в топ,
  включая все процессы с CPU на границе среза), `DisksCollector`.
- `DisksCollector` при инициализации один раз выполняет статическое
  обнаружение: `psutil.disk_partitions(all=False)`, RAID-членство через sysfs
  (`slaves`/`holders` у md и dm-raid `DMRAID*`), группировку разделов по
  базовому устройству (`nvme0n1p2` → `nvme0n1`, `sda1` → `sda`), sysfs-размеры
  несмонтированных дисков, фильтрацию loop/ram/zram/squashfs и pseudo-FS
  (`tmpfs`, `overlay`, `proc`, ...), fallback на `/`. В каждом `collect()`
  обновляются только динамические данные: `disk_usage()` по сохранённым
  точкам монтирования и `disk_io_counters(perdisk=True)`, причём I/O
  фильтруется по уже известному набору имён дисков из топологии. Явный `refresh()`
  пересканирует топологию. Несмонтированные физические диски попадают в
  `disks`; члены RAID скрываются, массивы (`md0`, `dm-raid`) остаются.
- Все подсистемы обёрнуты в `try/except`: недоступный датчик/счётчик не ломает
  точку, поля получают нули/`None`.
- Сбор выполняется в `asyncio.to_thread(self.collect)`, чтобы не блокировать
  event loop.
- Для обратной совместимости тестов `telemetry.collector` хранит атрибуты
  `psutil`, `os`, `_SYS_BLOCK`; стандартные подколлекторы получают psutil,
  loadavg и sysfs-путь при создании из `MetricsCollector`.
- Фоновый scheduler — `asyncio.create_task`; интервал меняется через
  `asyncio.Event` (`set_interval` будит цикл, новое значение применяется сразу).
- `MetricsBroadcaster` — fan-out в `asyncio.Queue` подписчиков WS; при
  переполнении очереди старые точки отбрасываются.
- `_prime()` при старте прогревает CPU/process counters psutil, чтобы первая
  точка не была нулевой.

### Storage (`telemetry/storage.py`)

- `collections.deque(maxlen=buffer_size)` + `asyncio.Lock`.
- `history(start, end, step)`:
  - фильтр включительно `start <= ts <= end`;
  - сортировка;
  - `step <= 1` — без прореживания;
  - иначе оставляет точки не чаще, чем раз в `step` секунд.
- SQLite опционален: таблица `metrics(ts REAL PRIMARY KEY, payload TEXT)`,
  JSON в payload, WAL, `synchronous=NORMAL`.
- Запись из `asyncio.to_thread`, flush раз в `sqlite_flush_sec` (30 с) и при
  `close()`.
- При flush БД обрезается до размера кольцевого буфера.
- `clear()` очищает и память, и SQLite (важно: `save([])` теперь делает
  `DELETE FROM metrics`).
- **Готча:** у `MetricsStorage` есть `__len__`, поэтому пустое хранилище
  ложно в boolean-контексте. В `api.py` использовать только
  `resolved_storage is not None`, не `resolved_storage or ...`.

### API (`telemetry/api.py`)

Префикс `/api/v1`:

| Метод | Путь | Поведение |
|---|---|---|
| GET | `/metrics` | последняя точка; `503`, если буфер пуст |
| GET | `/metrics/history` | `start`, `end` обязательны, `step>=1`; `start>end` → 400 |
| GET | `/processes` | `limit` 1..50, `sort=cpu\|memory`; `503`, если данных нет |
| GET | `/export` | `format=csv\|json`, attachment; CSV-колонки см. `CSV_COLUMNS` |
| POST | `/config` | `{"interval_sec": ...}`, валидация 0.5..3600 → 422 |
| GET | `/config` | текущий интервал, размер буфера, sqlite, версия |
| GET | `/auth/verify` | проверка Bearer-токена; `200` при валидном, `401` иначе |
| GET | `/health` | статус, интервал, число точек, версия, `auth_required`; вне auth |
| WS | `/ws/metrics` | latest + поток точек, команда `set_interval:<sec>` |

- Точка содержит `disk` (агрегат по всем физическим дискам) и
  `disks: List[DiskInfo]` — по элементу на физический диск. Поля `DiskInfo`:
  `name`, `device`, `mountpoint`, `mountpoints`, `fstype`, `total`, `used`,
  `percent`, `read_bytes`, `write_bytes`. Агрегат `disk` — сумма `total`/`used`
  и I/O по всем физическим дискам; старые точки без `disks` читаются с `[]`.
- Экспорт CSV: `timestamp,cpu_percent,mem_percent,temp_c,disk_percent,net_sent,net_recv,mem_used_mb,mem_total_mb,disk_used_mb,disk_total_mb,net_packets_sent,net_packets_recv,disks`;
  последняя колонка `disks` — JSON-массив `DiskInfo` (csv-модуль экранирует
  кавычки). Старые агрегатные колонки сохранены для совместимости.
- `Content-Disposition` без кавычек:
  `attachment; filename=telemetry_<start>_<end>.csv`.
- Временные метки в имени файла форматируются без scientific notation
  (`_timestamp_label`).
- Auth: если задан `TELEMETRY_TOKEN`, middleware требует
  `Authorization: Bearer <token>` для `/api/*`. Статика открыта. Для WS
  допускается `?token=<token>` или заголовок.
- `/health` отдаёт `auth_required: true|false` без авторизации — фронтенд
  использует это, чтобы решить, показывать ли экран ввода токена.
- `/api/v1/auth/verify` проходит через тот же middleware: `200` означает, что
  токен валиден, `401` — неверный или отсутствующий.
- WS при неверном токене закрывается до accept (код 4401; клиент `websockets`
  видит HTTP 403).
- WS-обработчик использует два task (sender/receiver) и общий `send_lock`.
  **Важно:** после отмены второго task нельзя делать `await gather(...)` —
  в Starlette TestClient это вызывает гонку и `concurrent.futures.CancelledError`
  на выходе из `websocket_connect`. Сейчас task только `cancel()`, без await.
- Документация: `/api/docs`, OpenAPI `/api/openapi.json` (под auth).
- Статика монтируется в `/` из `telemetry/frontend` (`StaticFiles(html=True)`).

### Config (`telemetry/config.py`)

`Settings` — dataclass, значения из env `TELEMETRY_*`:

| Переменная | По умолчанию |
|---|---|
| `TELEMETRY_HOST` | `0.0.0.0` |
| `TELEMETRY_PORT` | `8000` |
| `TELEMETRY_INTERVAL` | `2` |
| `TELEMETRY_MIN_INTERVAL` | `0.5` |
| `TELEMETRY_MAX_INTERVAL` | `3600` |
| `TELEMETRY_BUFFER_SIZE` | `3600` |
| `TELEMETRY_TOP_PROCESSES` | `5` |
| `TELEMETRY_SQLITE_PATH` | — |
| `TELEMETRY_SQLITE_FLUSH` | `30` |
| `TELEMETRY_TOKEN` | — |
| `TELEMETRY_FRONTEND_DIR` | `telemetry/frontend` |
| `TELEMETRY_START_COLLECTOR` | `true` |
| `TELEMETRY_LOG_LEVEL` | `info` |

CLI: `--host`, `--port`, `--interval`, `--buffer-size`, `--sqlite`, `--token`,
`--log-level`, `--version`.

### Frontend

- Тёмный адаптивный интерфейс, Chart.js 4.4.7 локально (офлайн).
- Карточки CPU/температура/RAM/приём/отдача и одна общая карточка «Диски»
  (`#disk-card`, статический `<details>` в `index.html`). В свёрнутом виде:
  агрегатный процент, занято/всего и количество дисков; при раскрытии —
  список всех физических дисков, по каждому устройство, ФС, все точки
  монтирования, занято/свободно/всего, полоса заполнения и накопительные
  чтение/запись. Раскрытая карточка занимает всю ширину сетки.
- `renderDiskCard(disks)` обновляет только содержимое статического `<details>`,
  поэтому состояние `open` не сбрасывается между точками (точки приходят
  каждые N секунд) и не требует хранения по `data-disk`.
  Несмонтированный диск показывается как «не смонтирован» с прочерками
  вместо занятого/процента. В старых точках без `disks` интерфейс строит один
  элемент из агрегатного `disk`.
- `index.html` подключает `style.css?v=...` и `app.js?v=...` — при изменениях
  фронтенда версию в query нужно поднимать, иначе браузер может держать
  старые ассеты в кэше.
- Графики нагрузки (CPU/RAM/темп.) и сети (КБ/с).
- Таблица топ-процессов.
- Смена интервала через `POST /api/v1/config`.
- Экспорт CSV/JSON через `fetch` + blob (работает с Bearer-токеном).
- WebSocket с exponential backoff; при переподключении вызывает
  `loadHistory()` для догона пропущенных точек.
- Auth-UI: при `auth_required` фронтенд проверяет токен в `localStorage`
  (ключ `telemetry.token`). Если токен есть и валиден — приложение стартует
  сразу, REST/WS/export получают `Authorization: Bearer ...`. Если токена нет
  или он недействителен — показывается полноэкранный экран ввода токена.
  После успешной проверки токен сохраняется в `localStorage`.
- Если в URL есть `?token=...`, токен проверяется, сохраняется в
  `localStorage`, а затем удаляется из адресной строки через
  `history.replaceState`.
- При `401` от любого `/api/*` во время работы приложение очищает сохранённый
  токен, останавливает WebSocket и снова показывает экран ввода.
- Ошибок в консоли браузера при проверке не было (кроме ожидаемого `401`
  при вводе неверного токена).

## 5. Тесты

Запуск:

```bash
cd /home/stas/Telemetry
.venv/bin/python -m pytest -q
```

Покрыто:

- `test_config.py` — env, границы интервала, невалидные значения.
- `test_storage.py` — latest/snapshot, ring buffer, history/step, preload,
  конкурентные добавления, SQLite roundtrip, фоновый flush, clear.
- `test_collector.py` — единицы, температура sysfs/psutil/None, graceful
  fallback, сбор всех физических дисков (группировка разделов, фильтрация
  loop/tmpfs, I/O и агрегат), скрытие членов md- и dm-raid, однократное
  обнаружение топологии дисков (usage обновляется каждый сбор), композиция
  пользовательских коллекторов и изоляция их ошибок, один вызов
  `cpu_percent(percpu=True)`, отложенный `memory_percent` для процессов,
  сортировка и лимит процессов, load average fallback, scheduler,
  set_interval, broadcaster.
- `test_api.py` — 503 на пустом буфере, метрики (включая `disks`),
  history-валидация, процессы, config, CSV/JSON export (колонка `disks`),
  имя файла, статика, health (`auth_required`), `/auth/verify`, auth,
  default app.
- Фикстура `collector` мокает `psutil.boot_time()` на `123456`, чтобы
  `/auth/verify`-тесты не зависели от реального времени загрузки машины.
- `test_websocket.py` — latest, команды, ошибки, ping, поток точек, auth.

Особенности тестовой инфраструктуры:

- `tests/conftest.py` — фикстуры `make_point`, `storage`, `collector`, `app`,
  `client`, `seed`, `seeded_client`.
- Синхронные тесты API используют `TestClient`; сидирование буфера:
  `client.portal.call(storage.add, point)`.
- Async-тесты — `pytest-asyncio`, `asyncio_mode = "auto"`.
- Для WS-потока используется `collect_func` с монотонными timestamp.
- `Settings(start_collector=False)` + `create_app(..., start_background=False)`
  отключают фоновый сборщик в тестах.

## 6. Сборка

```bash
cd /home/stas/Telemetry
.venv/bin/python -m build
```

Артефакты:

```text
dist/telemetry-1.3.1-py3-none-any.whl
dist/telemetry-1.3.1.tar.gz
```

В wheel включены `telemetry/frontend/*` и `frontend/vendor/chart.umd.min.js`
через `[tool.setuptools.package-data]`.

Проверка установленного пакета:

```bash
.venv/bin/python -m pip install --no-deps --force-reinstall dist/telemetry-1.3.1-py3-none-any.whl
.venv/bin/python -c "from telemetry.config import Settings; print(Settings().frontend_dir)"
```

## 7. Запуск

```bash
cd /home/stas/Telemetry
.venv/bin/python -m telemetry --host 0.0.0.0 --port 8000
# или
.venv/bin/telemetry --host 0.0.0.0 --port 8000
```

Опции SQLite и токена:

```bash
.venv/bin/telemetry \
  --host 0.0.0.0 --port 8000 \
  --sqlite /var/lib/telemetry/metrics.db \
  --token change-me
```

`README.md` содержит установку, systemd и примеры `curl`.

## 8. Проведённые пробные запуски

- REST на `127.0.0.1:8765`: health, metrics, history, processes, export
  CSV/JSON, статика — 200, реальные значения (CPU, ~44 °C, RAM, диск, сеть).
- WebSocket: получение точек, `set_interval:0.5`, ошибка на `set_interval:0`.
- SQLite на `127.0.0.1:8766`: после graceful stop в БД 47 строк; повторный
  запуск загрузил историю (52 точки).
- Auth на `127.0.0.1:8767`: без токена REST 401, с токеном 200; WS без токена
  отклоняется, с `?token=` работает.
- Auth-UI на `127.0.0.1:8768` (`--token testtoken`): при открытии страницы
  показан экран ввода; неверный токен → сообщение об ошибке; верный токен →
  приложение онлайн, токен в `localStorage`; после reload — автологин без
  экрана ввода. `?token=testtoken` также логинит и очищает query-строку.
  Невалидный сохранённый токен удаляется, снова показывается экран ввода.
- No-auth на `127.0.0.1:8769`: экран ввода не появляется, приложение онлайн.
- Браузер: страница открывается, статус «онлайн», графики и процессы
  обновляются, интервал меняется, CSV скачивается, console errors — нет
  (ожидаемый `401` при вводе неверного токена не считается ошибкой JS).

## 9. Важные ограничения и готчи

- Целевой Python — **3.9+**, фактически тестировалось на **3.14.4**.
  В коде намеренно используются `Optional[...]`, `List[...]`, `Dict[...]`,
  `from __future__ import annotations`. **Не запускать `ruff --fix` с
  правилом UP**: он предложит `X | None`, что сломает pydantic на Python 3.9.
- `python3-venv` в системе отсутствовал: `.venv` создан через
  `python3 -m venv --without-pip` и `get-pip.py`. При пересоздании окружения
  нужен `sudo apt install python3-venv` (см. `DEPLOY.md`).
- `aiofiles` из рекомендаций ТЗ не используется: экспорт формируется в памяти
  (`io.StringIO`), буфер ограничен, дополнительная зависимость не нужна.
- В точке хранится только `top_processes` (5 по умолчанию), поэтому
  `/processes?limit>5` вернёт максимум 5.
- Auth защищает только `/api/*`; `/health` и статика открыты. `/health`
  сообщает `auth_required`, поэтому фронтенд может решить, нужен ли токен.
- Токен браузера хранится в `localStorage` под ключом `telemetry.token`.
  При `401` от `/api/*` он удаляется, WebSocket останавливается, показывается
  экран ввода. `?token=...` поддерживается, но вырезается из URL после
  сохранения.
- В `TASK.md` осталась исходная спецификация; не путать с документацией
  реализации.
- Фронтенд лежит в `telemetry/frontend`, а не в корне `frontend/`, чтобы
  попадать в wheel.
- Тесты WS чувствительны к cleanup-логике: не добавлять `await gather` после
  `cancel()` в `websocket_metrics`.
- В `api.py` нельзя использовать `storage or MetricsStorage(...)` из-за
  `__len__`; только проверку `is not None`.

