# Disaster recovery: поднять всё с нуля

Сценарий: сервер потерян (или уехал провайдер). Есть домен, `.env` в менеджере
паролей и бэкап в объектном хранилище.

## 1. Пять команд

```bash
# 1. новый VPS + bootstrap (пользователь, ufw, docker, swap, TZ)
ssh root@NEW_IP 'bash -s' < utilities/scripts/bootstrap.sh

# 2. код платформы и приложения
git clone <repo-url> ~/utilities && cd ~/utilities
git clone <kwork-agent-url> services/kwork-agent

# 3. секреты (из менеджера паролей, не из git)
cp .env.example .env && $EDITOR .env && chmod 600 .env

# 4. данные: последний бэкап из хранилища
./scripts/restore.sh s3:backups/latest.tar.gz

# 5. поднять
./scripts/deploy.sh
```

Проверка: `curl -fsS localhost:8099/api/ready` → `200`, затем
`docker compose exec kwork-agent python -m kwork_agent status` — число заказов
должно совпасть с манифестом бэкапа.

## 2. Что должно быть в бэкапе

| Артефакт | Где | Зачем |
|---|---|---|
| `kwork.db` (снапшот `VACUUM INTO`) | архив бэкапа | заказы, скоры, черновики, история уведомлений |
| `config.toml`, `profile.toml` | архив бэкапа | чтобы не восстанавливать настройки по памяти |
| `manifest.json` | архив бэкапа | проверка: сколько строк должно быть в базе |
| `.env` | менеджер паролей | секреты намеренно **не** попадают в бэкап |
| `bark-data` (bbolt) | restic | ключи устройств Bark; потеря = перерегистрация телефона |
| `caddy-data` | не бэкапим | сертификаты выпускаются заново |

## 3. Проверка бэкапа перед верой в него

Раз в месяц (или после изменения схемы):

```bash
docker exec kwork-agent python -m kwork_agent backup --check /app/data/backups/<файл>.tar.gz
```

Вывод `✅ бэкап целый` означает: архив читается, `PRAGMA integrity_check = ok`,
счётчики в базе совпадают с манифестом. Только после этого бэкап считается
рабочим — «файл создался» ничего не доказывает.

## 4. Restore drill (обязателен при приёмке)

```bash
# разворачиваем в отдельный каталог и поднимаем второй экземпляр на другом порту
mkdir -p /tmp/drill && docker run --rm -u root \
  -v kwork-data-drill:/data -v /tmp/drill:/backup alpine:3.20 \
  sh -c 'cp /backup/*.tar.gz /data/ && tar xzf /data/*.tar.gz -C /data'
docker run --rm -v kwork-data-drill:/data -p 127.0.0.1:18099:8099 \
  -v "$PWD/stacks/kwork-agent/config/config.toml:/app/config.toml:ro" \
  kwork-agent:local serve --dashboard
curl -fsS localhost:18099/api/status | jq '.db.projects'
```

Сравнить число заказов с манифестом, потом убрать: `docker volume rm kwork-data-drill`.

## 5. Если бэкапа нет

- `kwork.db` можно восстановить только из архива — данные Kwork заново
  соберутся за сутки (доска скользящая, ~160 новых заказов в день), но история
  скоров и черновиков потеряется.
- `profile.toml` и `config.toml` лежат в git (если вы их коммитили) — иначе
  восстанавливать по памяти.
- Ключ Bark перерегистрировать в приложении: новый `device_key` → в `.env` →
  `docker compose up -d kwork-agent` (перезапуск, чтобы подхватить env).

## 6. Чего в этом документе нет

- Миграции между провайдерами с сохранением IP (нужна только если Kwork начнёт
  резать новый адрес — тогда см. RUNBOOK, раздел «403 от Kwork»).
- Автоматического failover: сервер один, и это осознанное решение.
