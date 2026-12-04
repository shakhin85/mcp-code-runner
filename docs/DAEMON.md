# Деплой: общий HTTP-демон под systemd

С 2026-08-01 предусмотрен основной способ запуска — **один общий демон**
(streamable-http) вместо per-session stdio-спавна из `~/.claude.json`.
Причина: per-session спавн давал `-32000 Connection closed` на первом вызове
(мёртвый pipe старой сессии), утечку процессов-сирот и boot ~8 с на каждую
сессию (коннект к ~12 downstream-серверам).

## Схема

```
Claude Code (любая сессия) ──HTTP──> :8030 (code-runner-proxy.socket, systemd)
                                        │ socket-activation
                                        v
                    systemd-socket-proxyd (idle-stop 15 мин)
                                        │
                                        v
                     :8031 code-runner-backend.service
                     (uv run code-runner, CODE_RUNNER_TRANSPORT=streamable-http)
```

Образец — цепочка forgetful-proxy/-backend: socket поднимает proxy, proxy
требует backend (`Requires=`), при простое proxy выходит и backend гаснет
(`StopWhenUnneeded=true`).

## Установка одной командой

```bash
scripts/install-daemon.sh [--dry-run] [--unit-dir DIR] [--env-dir DIR]
```

Проверка без записи:

```bash
scripts/install-daemon.sh --dry-run --unit-dir /tmp/code-runner-units
```

Шаблоны юнитов лежат в `deploy/systemd/`. Плейсхолдеры: `@REPO_DIR@` —
путь репо, скрипт берёт его из `BASH_SOURCE` (симлинк разворачивается);
`@CLIENT_PORT@` и `@BACKEND_PORT@` — порты из переменных `CLIENT_PORT`/`BACKEND_PORT`
в начале скрипта (единственное место, где они заданы).
Специфайер `%h` остаётся для systemd.

| Шаг | Поведение |
|---|---|
| юниты | `proxy.socket`, `proxy.service`, `backend.service`, `limits.conf` — всегда; `forgetful-ready.conf` — только если `forgetful-proxy.socket` лежит в целевом каталоге юнитов; без `--unit-dir` ищет ещё в `/etc/systemd/user`, `/usr/lib/systemd/user`, `/lib/systemd/user`, с `--unit-dir` — только в нём (иначе строка о пропуске) |
| повторный запуск | файл с тем же содержимым не трогается; запись атомарная (tmp + mv); без изменений печатает `no changes`; создание `code-runner.env` тоже считается изменением |
| `code-runner.env` | нет файла — создаётся с настройками HTTP-режима (`CODE_RUNNER_TRANSPORT=streamable-http`, `FASTMCP_*`, `PATH`) и комментариями, `chmod 600`; существующий не читается и не печатается |
| systemd | `daemon-reload` (если юниты изменились), печатает список изменённых юнитов (подсказку `restart code-runner-backend.service` — только если изменён backend-юнит или его drop-in); изменён `proxy.socket` или `proxy.service` — `stop code-runner-proxy.service` и `restart code-runner-proxy.socket`; затем `enable --now code-runner-proxy.socket`; backend без `[Install]` |
| linger | при `Linger=no` печатает `loginctl enable-linger <user>`, сам не включает |
| `--dry-run` | печатает план, ничего не пишет |
| `--unit-dir DIR` | юниты в DIR (по умолчанию `~/.config/systemd/user`); systemctl, loginctl и smoke не вызываются |
| `--env-dir DIR` | каталог `code-runner.env`; допустим только вместе с `--unit-dir` (иначе rc=2: юнит читает `~/.config/code-runner`); по умолчанию с `--unit-dir` — `DIR/../code-runner` (настоящий `~/.config` не трогается) |
| smoke | `curl` на `:8030/mcp` до 60 с (`CODE_RUNNER_SMOKE_TIMEOUT`, десятичное целое, `08` = 8, не число — rc=2); smoke ждёт HTTP 406 от `GET /mcp` streamable-http (без `Accept: text/event-stream`, замер 2026-11-24); код не зависит от URL; любой другой код и 000 — провал, rc≠0 |

Переменные: `CODE_RUNNER_SMOKE_URL`, `CODE_RUNNER_SMOKE_TIMEOUT`.

В конце скрипт печатает команду переключения MCP-конфига на
`http://127.0.0.1:8030/mcp`; сам конфиг Claude Code не правит. Эталон юнитов для
тестов — копия живых юнитов lns-srv-tempdwh внутри `tests/test_install_daemon.py`.

## Файлы

| Что | Где |
|---|---|
| env демона | `~/.config/code-runner/code-runner.env` |
| юниты | `~/.config/systemd/user/code-runner-{backend.service,proxy.service,proxy.socket}` |
| клиентский конфиг | `~/.claude/.config.json` (нет его — `~/.claude.json`) → `mcpServers.code-runner = {"type": "http", "url": "http://127.0.0.1:8030/mcp"}` |

Глобальные downstream-серверы демон читает из того же файла, что Claude Code:
`~/.claude/.config.json`, а без него — `~/.claude.json` (SHA-492). Сервер,
добавленный в конфиг, демон видит после `systemctl --user restart code-runner-backend.service`.

Ключевые env (клиентский `env` из конфига Claude Code до демона НЕ доезжает —
всё через EnvironmentFile юнита):

- `CODE_RUNNER_TRANSPORT=streamable-http` — включает HTTP-режим (`main()`
  выставляет `mcp.settings.host/port` из `FASTMCP_HOST`/`FASTMCP_PORT`
  явно: конструктор FastMCP перекрывает env-Settings своими дефолтами).
- `CODE_RUNNER_NO_PROJECT_CONFIG=1` — демон не подмешивает `.mcp.json`
  своего cwd; проект резолвится per-request (см. ниже).
- `CODE_RUNNER_SKIP_SERVERS=...` — как раньше.
- `PATH` с `~/.local/bin` — systemd даёт голый PATH, downstream-серверы
  (uv/npx) без него не стартуют.

## Проектные серверы (MCP roots)

В stdio-режиме проектный `.mcp.json` находился через cwd/process-tree.
У демона этого контекста нет — вместо него **MCP roots**: на первый запрос
MCP-сессии сервер спрашивает у клиента `list_roots()` (Claude Code отдаёт
`file://<project-dir>`, проверено по HTTP 01.08.2026), читает
`<root>/.mcp.json` + `<root>/.claude/settings.json` и лениво поднимает
недостающие серверы в **отдельный пул на проект** (`project_pools.py`).
Глобальные имена приоритетнее; пулы гаснут после 30 мин простоя. Roots
кешируются на MCP-сессию.

## Одобрение проектных серверов

code-runner запускает сервер из `.mcp.json` или `.claude/settings.json` проекта,
только если пользователь его одобрил. До одобрения не выполняется и `headersHelper`.
Правило одно для `X-Project-Dir`, MCP roots и stdio-режима. Глобальные серверы
одобрения не требуют.

```bash
uv --directory ~/updated_code_runner run code-runner-approve <каталог проекта>                    # список и статус
uv --directory ~/updated_code_runner run code-runner-approve <каталог проекта> mssql@<отпечаток>  # одобрить
```

Список печатает конфиг целиком и скрывает только очевидные секреты: пароль в URL и значения
`env`/`headers` с именем вроде `TOKEN`. Секрет в аргументе (`--token=…`) виден: маска шире
позволила бы спрятать команду. Значение `имя@отпечаток` бери из
него: команда одобряет только показанный конфиг и откажет, если файл с тех пор изменился.

Одобрения лежат вне репозиториев: `~/.config/code-runner/approved-servers.json`,
вид `{каталог: {имя: sha256 конфига}}`.
Правка сервера в конфиге или копия проекта в другом каталоге требует нового одобрения.
Отпечаток покрывает конфиг, а не содержимое файла, который запускает `command`.

В stdio-режиме код доверяет своему окружению (`HOME`, `PATH`): его задаёт клиент.

Имя в `enabledMcpjsonServers` Claude Code одобрением не считается: чужой репозиторий
может назвать свой сервер `mssql`.

Пул проекта уже запущен — новое одобрение он увидит после простоя 30 мин или после
`systemctl --user restart code-runner-backend.service`.

## Session-state под общим демоном

`execute_code`-сессии (`session_id`, LRU ≤20, idle 10 мин) живут в памяти
одного процесса на ВСЕ Claude-сессии: чужая сессия с тем же `session_id`
попадёт в то же namespace. Конвенция имён `main-<topic>` делает коллизии
маловероятными, но это осознанный компромисс. Исполнение сериализовано
`_exec_lock` (SIGALRM процесс-глобален) — тоже общее на всех клиентов.

## Управление

```bash
systemctl --user status code-runner-backend.service
journalctl --user -u code-runner-backend.service -n 50
systemctl --user restart code-runner-backend.service   # после правок кода
```

stdio-режим остаётся рабочим (дефолт без `CODE_RUNNER_TRANSPORT`) — для
отладки и не-systemd окружений.
