# Запуск в контейнере

Образ собирается без единой pip-зависимости: приложению нужен только Python 3.11+
и стандартная библиотека. Поэтому Dockerfile короткий, а образ — `python:3.12-slim`.

## 1. Сборка и запуск

```bash
docker build -t kwork-agent:local .
docker run -d --name kwork-agent \
  -p 127.0.0.1:8099:8099 \
  -v kwork-data:/app/data \
  -v "$PWD/deploy/docker/config.toml:/app/config.toml:ro" \
  -v "$PWD/profile.toml:/app/profile.toml:ro" \
  -e BARK_DEVICE_KEY=... \
  -e TZ=Europe/Moscow \
  kwork-agent:local
```

Внутри контейнера процесс один — `python -m kwork_agent serve --dashboard`.
Никаких PID-файлов и systemd: рестартом занимается Docker. Команды
`kwork-agent service …` внутри контейнера намеренно возвращают код 2 и просят
использовать restart policy — иначе появился бы второй механизм управления.

## 2. Что важно знать до первого запуска

| Место | Почему |
|---|---|
| `TZ=Europe/Moscow` | `scheduler.quiet_hours` сравнивается с **локальным** временем; в UTC ночной режим уедет на 3 часа |
| том на `/app/data` | SQLite + `inbox.md` + бэкапы; без тома всё умрёт при пересоздании контейнера |
| владелец тома `10001:10001` | процесс работает под непривилегированным пользователем; иначе `unable to open database file` |
| `web.host = "0.0.0.0"` | внутри контейнера `127.0.0.1` недоступен из docker-сети, reverse proxy не достучится |
| `channels = ["bark","file"]` | в контейнере нет `notify-send`, desktop-канал бессмыслен |
| `llm.enabled = false` | тестовый режим: запросов к API нет, черновики — шаблон; для ИИ включить флаг и задать `DEEPSEEK_API_KEY` |

Права на том чинятся одной командой (идемпотентно):

```bash
docker run --rm --user root -v kwork-data:/data alpine chown -R 10001:10001 /data
```

## 3. Healthcheck

Образ проверяет сам себя через `HEALTHCHECK`, а именно `GET /api/health`:

- `200` — планировщик жив (heartbeat свежее `2×interval`);
- `503` — процесс отвечает, но цикл не идёт (завис скан, поток лёг).

`GET /api/ready` — про пользу, а не жизнь: `503`, если база недоступна или
последний скан старше `3×interval`. Именно его стоит вешать в мониторинг.

Оба эндпоинта **не требуют токена** (в отличие от `/api/status`): их дёргают
Docker и Uptime Kuma из внутренней сети, а данные там минимальные — возраст
heartbeat/скана.

## 4. Обновление

```bash
git pull
docker compose up -d --build kwork-agent   # или: docker build + docker restart
docker compose logs --tail=50 kwork-agent
```

Схема БД меняется только вместе с кодом; перед обновлением, которое трогает
схему, снимите бэкап: `docker exec kwork-agent python -m kwork_agent backup --out /app/data/backups`.

## 5. Бэкап и восстановление

```bash
# снапшот на живой базе (VACUUM INTO, без остановки) + конфиг + манифест
docker exec kwork-agent python -m kwork_agent backup --out /app/data/backups

# проверка архива: integrity_check и сверка счётчиков с манифестом
docker exec kwork-agent python -m kwork_agent backup --check /app/data/backups/<файл>.tar.gz
```

Архив — один `.tar.gz` с `kwork.db`, `config.toml`, `profile.toml` и
`manifest.json` (версия, счётчики, результат проверки). Восстановление:

```bash
docker compose stop kwork-agent
docker exec -u root kwork-agent python -m kwork_agent restore --from /app/data/backups/<файл>.tar.gz
docker compose start kwork-agent
```

`restore` отказывается работать при запущенном демоне (это защита от порчи базы)
и требует `--force` только если вы точно знаете, что делаете.

## 6. Типовые ошибки

| Симптом | Причина | Лечение |
|---|---|---|
| `healthy: starting` дольше минуты | heartbeat ещё не записан (первый скан идёт) | подождать; `logs` покажет `цикл 1: скан` |
| `unable to open database file` | том принадлежит root | `chown -R 10001:10001` на томе |
| дашборд отвечает 502 в reverse proxy | `web.host` остался `127.0.0.1` | взять `deploy/docker/config.toml`, где `0.0.0.0` |
| пуши не приходят | `bark.endpoint` смотрит на недоступный адрес | внутри compose — `http://bark-server:8080/push` |
| `service start` вернул 2 | это контейнер | так и задумано, используйте `docker restart` |
| контейнер убит по таймауту при остановке | скан не успел прерваться | `stop_grace_period: 90s`; скан теперь проверяет сигнал между страницами |
