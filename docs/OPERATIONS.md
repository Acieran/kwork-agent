# Эксплуатация: служба, контроль, диагностика

Три способа держать агента запущенным — выбирается по ситуации.

| Способ | Когда | Что даёт |
|---|---|---|
| `kwork-agent serve` в терминале | отладка, первый запуск | живёт пока открыт терминал, лог в stdout |
| `kwork-agent service start` | нет systemd, песочница, WSL, быстрый старт | PID-файл, лог в файл, stop/restart/status |
| `systemctl --user` | обычный десктоп/сервер | автозапуск, рестарт при падении, journald |

## 1. PID-супервизор (работает везде)

```bash
kwork-agent service start      # запуск в фоне + дашборд на 127.0.0.1:8099
kwork-agent service status     # pid, порт, состояние, снимок базы
kwork-agent service logs -n 50 # хвост data/agent.log
kwork-agent service restart
kwork-agent service stop
```

Устройство: `data/kwork-agent.pid` содержит PID, процесс отвязан от терминала
(`start_new_session`), stdout/stderr пишутся в `data/agent.log`. При старте
проверяется, что порт дашборда поднялся; если процесс упал — в ответе будет
хвост лога, а не молчание.

PID-файл защищён от переиспользования: перед доверием проверяется, что в
`/proc/<pid>/cmdline` действительно `kwork_agent`. Иначе `systemctl`-стиль
«убить по PID» однажды убил бы чужой процесс.

## 2. systemd --user (для постоянной работы)

```bash
kwork-agent service install --start
# или вручную:
systemctl --user daemon-reload
systemctl --user enable --now kwork-agent
systemctl --user status kwork-agent
journalctl --user -u kwork-agent -f
```

Юнит пишется в `~/.config/systemd/user/kwork-agent.service`:

```ini
[Service]
Type=simple
WorkingDirectory=/home/aciearan/kwork-agent
ExecStart=/usr/bin/python3 -m kwork_agent serve --dashboard
EnvironmentFile=-/home/aciearan/kwork-agent/.env
Restart=always
RestartSec=10
StandardOutput=append:/home/aciearan/kwork-agent/data/agent.log
StandardError=append:/home/aciearan/kwork-agent/data/agent.log
```

`EnvironmentFile` с ведущим `-` означает «нет файла — не падать». Секреты
(`BARK_DEVICE_KEY`, `DEEPSEEK_API_KEY`) лежат в `.env` и в юнит не попадают.

Проверить, видит ли окружение user-bus:

```bash
systemctl --user is-system-running   # должно быть running/degraded
```

Если ответ `Failed to connect to bus`, ты внутри контейнера/песочницы —
используй PID-супервизор.

### Переезд с cron

Раньше: `*/10 * * * * kwork-agent serve --once`.
Теперь очередь сканов и интервалы держит сам процесс — cron не нужен:

```bash
crontab -e            # удалить строку с kwork_agent
systemctl --user enable --now kwork-agent
```

Внутри цикла остаётся вся логика: тихие часы, дедупликация уведомлений,
авточерновики, heartbeat.

## 3. Дашборд

`http://127.0.0.1:8099` — поднимается вместе с `serve --dashboard`
(и автоматически при `service start`).

Вкладки:

- **Обзор** — статус, счётчики, каналы, топ заказов за `web.matches_days`
  (по умолчанию 14 дней — старые месячные заказы сюда не попадают),
  последние уведомления, хвост лога; `Сканировать`, `Пауза 1 ч`, `Снять паузу`,
  `Тест пуша`.
- **Заказы** — все заказы, включая ниже порога: поиск (включая кириллицу без
  учёта регистра), категория, диапазон скора, окно дней, сортировка, пагинация;
  у строки раскрываются `reasons` (полный разбор), видны даты «найден» и
  «опубликован» и когда/куда уведомлялся заказ.
- **История** — уведомления о заказах (время, скор, канал, статус/ошибка,
  заказ) и служебные алерты (`alert_sent`, `alert_recovered`, `scan_failed`…).
- **Веса** — редактор весов навыков и параметров (`notify_threshold`,
  `price_min`, `saturation`, `core_weight`, `skill_scale`) с предпросмотром
  распределения и топа; «Проверить текст» считает скор произвольного заказа;
  «Применить» пишет `data/scoring_overrides.toml` и пересчитывает базу;
  «Сбросить» удаляет переопределения.

Имя канала в панели кликабельно по сути — статус последней отправки и текст
ошибки от площадки видны прямо там.

Безопасность: слушает только `127.0.0.1`. Если нужен токен (например, проброс
через SSH-туннель), задай `KWORK_WEB_TOKEN` в `.env` — тогда все запросы
требуют `?token=...` или заголовок `X-Token`, иначе `401`.

API (пригодится для своей автоматизации):

| Метод | Путь | Смысл |
|---|---|---|
| GET | `/api/status` | полный снимок состояния в JSON |
| GET | `/api/doctor` | проверки окружения |
| GET | `/api/logs?lines=80` | хвост лога |
| POST | `/api/scan` | запустить скан (202, выполняется в фоне) |
| POST | `/api/pause` | `{"minutes": 60, "reason": "..."}` |
| POST | `/api/resume` | снять паузу |
| POST | `/api/notify-test` | пуш по всем каналам |
| GET | `/api/projects?min_score=&max_score=&category=&days=&search=&sort=&limit=&offset=` | отладочный список заказов (включая ниже порога) с датами и `reasons` |
| GET | `/api/history?type=notifications|alerts&days=&channel=&status=&limit=&offset=` | история уведомлений / служебных алертов |
| GET | `/api/scoring` | эффективные веса, параметры, распределение, активны ли оверрайды |
| POST | `/api/scoring/preview` | `{weights, settings}` → распределение и топ без записи |
| POST | `/api/scoring/test` | `{title, description, category_id, budget, offers_count, deadline_days}` → скор и причины |
| POST | `/api/scoring/apply` | применить веса: записать оверрайды, перечитать профиль, rescore |
| POST | `/api/scoring/reset` | удалить переопределения и вернуть базовые веса |

## 4. Контроль из консоли

```bash
kwork-agent status     # то же, что дашборд, но текстом; exit 3 если не работает
kwork-agent doctor     # проверки: config, profile, БД, каналы, LLM, демон, диск
kwork-agent pause --minutes 120 --reason "уезжаю"
kwork-agent resume
kwork-agent logs -n 100
```

`status` и `doctor` возвращают код выхода, поэтому годятся для мониторинга
извне:

```bash
kwork-agent status >/dev/null || echo "kwork-agent не в порядке" | mail -s alert you@example.com
```

## 5. Состояние внутри

Всё в таблице `meta` той же SQLite-базы — поэтому консоль, дашборд и служба
видят одно и то же:

| Ключ | Смысл |
|---|---|
| `daemon_pid`, `daemon_started_at` | кто и когда |
| `heartbeat_at`, `cycle_count` | живость и номер цикла |
| `last_scan_at` | когда последний раз ходили на площадку |
| `last_error` | последняя ошибка цикла (пусто — всё хорошо) |
| `paused`, `paused_until`, `pause_reason` | пауза уведомлений |

Правила здоровья:

- `ok` — процесс жив, heartbeat свежий, скан был недавно;
- `paused` — жив, но уведомления на паузе (скан продолжается);
- `degraded` — жив, но скан не проходил дольше трёх интервалов;
- `stale` — процесс есть, heartbeat старый (завис/убили незаметно);
- `stopped` — процесса нет.

## 6. Алерты о тихой поломке

Обычные уведомления приходят только на заказы выше порога. Если скан упал,
площадка ответила 429 или выдача опустела, такие уведомления молчат — и поломка
выглядит как «просто нет заказов». Поэтому у агента отдельный контур алертов.

| Алерт | Когда срабатывает | Что значит |
|---|---|---|
| `scan_error` | в мете непустой `last_error` | скан упал: сеть, 403/429, изменился формат |
| `scan_stale` | последний скан старше `scan_stale_minutes` | цикл завис или демон не работает |
| `no_new_orders` | новых заказов нет дольше `no_new_orders_hours` | сломался парсер или сузился фильтр |

Настройки в `config.toml`:

```toml
[alerts]
enabled = true
scan_stale_minutes = 45
no_new_orders_hours = 72
cooldown_minutes = 360
```

Как это работает:

- проверка идёт каждый цикл, сразу после уведомлений;
- пока алерт «горит», повтор не чаще `cooldown_minutes`; при смене текста
  ошибки — сразу;
- когда условие ушло — приходит одно сообщение «снова в норме»;
- алерты идут теми же каналами, что и заказы (`notify.channels`), но минуют
  порог скоринга и таблицу `notifications` — иначе алерт о поломке сам упирался
  бы в фильтр.

Ручная проверка:

```bash
python -m kwork_agent alerts --dry-run   # что было бы отправлено
python -m kwork_agent alerts --force     # отправить принудительно
```

Проверка «на живом»: погасить сеть контейнеру или вписать ошибку в мету:

```bash
docker exec kwork-agent python -m kwork_agent alerts --force
```

В Docker-контуре дополнительно стоит монитор Kuma на `http://kwork-agent:8099/api/health`:
если демон умрёт, алерты изнутри не отправятся, а Kuma заметит и дёрнет
`bark-bridge` через webhook.

## 7. Что делать, когда не работает

| Симптом | Причина и лечение |
|---|---|
| `status` → `stale` | процесс завис: `service restart`, смотреть `logs` |
| порт 8099 занят | поменять `web.port` в `config.toml` или освободить порт |
| `service start` → «процесс завершился при старте» | в ответе уже хвост лога; чаще всего битый `config.toml` или `profile.toml` |
| `doctor` → `канал bark: нет ключа` | `BARK_DEVICE_KEY` в `.env` рядом с `config.toml` |
| `doctor` → `llm: выключена` | норма для тестового режима: черновики шаблонные, запросов к API нет |
| `doctor` → `llm: включена, но нет ключа` | включил `llm.enabled = true`, но не задал `DEEPSEEK_API_KEY` |
| `systemctl --user` → `Failed to connect to bus` | среда без user-сессии, используй PID-супервизор |
| пуши не приходят, а `status` ок | проверить `notify.channels`, порог `notify_threshold` и `pause` |
| новых заказов нет несколько дней, а `status` бодрый | `last_scan_at` пишется даже при ошибке (KW-3), поэтому статус врёт. Запустить `./scripts/diagnose-scan.sh`: он покажет, идёт ли скан, что в `last_error`, есть ли пауза и сколько заказов реально появилось за 7 дней |
| в выдаче только «Персональный помощник», «Соцсети», «Видео» | агент сканирует все категории. Для IT-фокуса задать `[source.kwork] categories = [11, 255]` — 11 «Разработка и IT» (включая подкатегории), 255 «Сервера и хостинг». Важно: 37 — это «Создание сайта», а не хостинг |
| после `rescore` пришла лавина пушей | старые заказы стали выше нового порога | `[notify] max_age_hours = 72` отсекает заказы старше 72 ч; проверить, что конфиг применён |
| нужно понять, почему мало/много уведомлений | профиль/порог не откалиброваны | `python -m kwork_agent eval-scoring --top 20` (только чтение), затем правка `profile.toml` и `rescore` |
| `last_error` содержит «лимит площадки» | Kwork вернул 403/429: уменьшить `scan.max_pages`, увеличить `scheduler.interval_seconds`, не сканировать все категории подряд |
