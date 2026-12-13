#!/usr/bin/env bash
# Диагностика «скан вроде идёт, а новых заказов нет».
# Запуск на хосте с контейнером: ./scripts/diagnose-scan.sh
set -uo pipefail
cd "$(dirname "$0")/.."
C="${KWORK_AGENT_CONTAINER:-kwork-agent}"

say() { printf '\n== %s\n' "$1"; }

say "контейнер"
if ! docker inspect "$C" >/dev/null 2>&1; then
    echo "  контейнера ${C} нет — стек не поднят"
    exit 2
fi
docker inspect "$C" --format '  статус: {{.State.Status}}  health: {{if .State.Health}}{{.State.Health.Status}}{{else}}нет{{end}}  restarts: {{.RestartCount}}'
docker inspect "$C" --format '  запущен: {{.State.StartedAt}}'

say "статус агента"
docker exec "$C" python -m kwork_agent status 2>&1 | sed 's/^/  /' | head -25

say "база: когда появлялись заказы"
docker exec -i "$C" python - <<'PY'
import sqlite3
con = sqlite3.connect('/app/data/kwork.db')
con.row_factory = sqlite3.Row
one = lambda sql: con.execute(sql).fetchone()[0]
total = one('select count(*) from projects')
for days in (1, 7, 30):
    n = one(f"select count(*) from projects where julianday(first_seen_at) >= julianday('now','-{days} day')")
    print(f'  новых за {days} дн.: {n}')
print('  последний first_seen_at:', one('select max(first_seen_at) from projects'))
meta = dict(con.execute('select key, value from meta'))
print('  last_scan_at:', meta.get('last_scan_at'))
print('  last_error :', meta.get('last_error'))
print('  paused     :', meta.get('paused'), meta.get('pause_reason') or '')
print('  всего заказов:', total)
scored = one('select count(*) from scores')
above = one('select count(*) from scores where score >= 50')
print(f'  оценено: {scored}, из них >=50: {above}')
print('  последние события скана:')
for r in con.execute("select kind, payload, created_at from events where kind like 'scan%' order by id desc limit 8"):
    print(f'    {r["created_at"]}  {r["kind"]}  {(r["payload"] or "")[:150]}')
PY

say "логи за сутки (скан и ошибки)"
docker logs --since 24h "$C" 2>&1 | grep -Ei "скан|error|traceback|403|429|лимит" | tail -20 | sed 's/^/  /' || echo "  ничего подозрительного"

say "циклы планировщика за сутки"
docker logs --since 24h "$C" 2>&1 | grep -c "цикл" | sed 's/^/  циклов: /'

say "ручной скан одной страницы (без уведомлений)"
docker exec "$C" python -m kwork_agent scan --pages 1 --no-notify 2>&1 | tail -6 | sed 's/^/  /'

say "Kwork из контейнера"
docker exec "$C" python -c "import urllib.request; r=urllib.request.urlopen('https://kwork.ru/projects', timeout=25); b=r.read(); print('  HTTP', r.status, 'байт', len(b))" 2>&1 | tail -2

cat <<'EOF'

Как читать результат:
  • «новых за 7 дн.: 0», ручной скан тоже 0 → дело в выдаче/парсере, не в планировщике;
  • «новых за 7 дн.: 0», ручной скан даёт >0 → серверный скан не выполняется:
    смотреть last_scan_at, last_error, паузу и число циклов;
  • last_error содержит «лимит площадки» → 403/429: снизить частоту и число страниц;
  • last_scan_at свежий, а заказов нет → KW-3: время скана пишется даже при ошибке,
    статус врёт. Смотреть события scan_failed/scan_rate_limited.
EOF
