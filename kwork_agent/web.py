"""Локальный дашборд и API управления.

Только stdlib: `http.server` + один HTML-файл, встроенный в модуль.
Слушает 127.0.0.1, поэтому наружу не торчит. Действия (скан, пауза,
тестовый пуш) выполняются в том же процессе, что и планировщик.
"""

from __future__ import annotations

import hmac
import json
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import Config
from .pipeline import Pipeline
from .status import (
    doctor,
    doctor_ok,
    liveness,
    readiness,
    render_text,
    snapshot,
)


class ControlState:
    """Общее состояние действий, запущенных из веба."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.scan_running = False
        self.scan_started_at: str | None = None
        self.scan_finished_at: str | None = None
        self.scan_result: str | None = None


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Dashboard:
    def __init__(self, config: Config, pipeline: Pipeline) -> None:
        self.config = config
        self.pipeline = pipeline
        self.state = ControlState()
        self.token = config.secret("web.token_env")
        self.port = int(config.get("web.port", 8099))

    # --- действия -------------------------------------------------------
    def run_scan(self) -> None:
        with self.state.lock:
            if self.state.scan_running:
                return
            self.state.scan_running = True
            self.state.scan_started_at = _now()
            self.state.scan_result = None
        try:
            result = self.pipeline.scan()
            sent = 0
            if not self.pipeline.is_paused():
                sent = self.pipeline.notify_pending()
            summary = f"{result.summary()}; отправлено уведомлений: {sent}"
            if result.errors:
                summary += f"; ошибки: {'; '.join(result.errors)}"
            self.state.scan_result = summary
        except Exception as exc:  # noqa: BLE001
            self.state.scan_result = f"ошибка: {type(exc).__name__}: {exc}"
        finally:
            with self.state.lock:
                self.state.scan_running = False
                self.state.scan_finished_at = _now()

    def status_payload(self) -> dict[str, Any]:
        snap = snapshot(self.config, self.pipeline.db)
        snap["control"]["scan_running"] = self.state.scan_running
        snap["control"]["scan_started_at"] = self.state.scan_started_at
        snap["control"]["scan_finished_at"] = self.state.scan_finished_at
        snap["control"]["scan_result"] = self.state.scan_result
        snap["text"] = render_text(snap)
        return snap

    def tail_log(self, lines: int = 80) -> str:
        raw = str(self.config.get("service.log_path", "data/agent.log"))
        path = Path(raw)
        if not path.is_absolute():
            path = self.config.root / path
        if not path.exists():
            return "лог-файла пока нет"
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 64 * 1024))
            data = fh.read().decode("utf-8", errors="replace")
        return "\n".join(data.splitlines()[-lines:])

    def checks(self) -> list[dict[str, str]]:
        rows = doctor(self.config, self.pipeline.db)
        return [{"level": lvl, "name": name, "detail": detail} for lvl, name, detail in rows]

    def checks_ok(self) -> bool:
        return doctor_ok(doctor(self.config, self.pipeline.db))


class _Handler(BaseHTTPRequestHandler):
    dashboard: Dashboard  # проставляется при создании сервера
    server_version = "kwork-agent"

    # --- инфраструктура -------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return  # не засоряем stderr

    def _authorized(self, query: dict[str, list[str]]) -> bool:
        # Читаем на каждый запрос: токен можно добавить в .env без перезапуска.
        token = self.dashboard.config.secret("web.token_env")
        if not token:
            return True
        supplied = self.headers.get("X-Token") or (query.get("token") or [""])[0]
        return bool(supplied) and hmac.compare_digest(supplied, token)

    def _json(self, payload: dict[str, Any], code: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _text(self, text: str, code: int = 200, ctype: str = "text/plain; charset=utf-8") -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    # --- маршруты -------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        route = parsed.path.rstrip("/") or "/"

        # Health-эндпоинты без токена: их дёргают Docker healthcheck и Uptime Kuma
        # из внутренней сети, а данные там минимальные (возраст heartbeat/скана).
        if route in ("/api/health", "/api/ready"):
            try:
                config, db = self.dashboard.config, self.dashboard.pipeline.db
                if route == "/api/health":
                    ok, payload = liveness(config, db)
                else:
                    ok, payload = readiness(config, db)
                self._json(payload, HTTPStatus.OK if ok else HTTPStatus.SERVICE_UNAVAILABLE)
            except Exception as exc:  # noqa: BLE001
                self._json(
                    {"status": "error", "error": f"{type(exc).__name__}: {exc}"},
                    HTTPStatus.SERVICE_UNAVAILABLE,
                )
            return

        if not self._authorized(query):
            self._json({"error": "требуется токен"}, HTTPStatus.UNAUTHORIZED)
            return
        try:
            if route in ("/", "/index.html"):
                self._text(PAGE, ctype="text/html; charset=utf-8")
            elif route == "/api/status":
                self._json(self.dashboard.status_payload())
            elif route == "/api/doctor":
                checks = self.dashboard.checks()
                self._json({"ok": self.dashboard.checks_ok(), "checks": checks})
            elif route == "/api/logs":
                lines = int((query.get("lines") or ["80"])[0])
                self._text(self.dashboard.tail_log(min(max(lines, 1), 1000)))
            else:
                self._json({"error": "не найдено"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"{type(exc).__name__}: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if not self._authorized(query):
            self._json({"error": "требуется токен"}, HTTPStatus.UNAUTHORIZED)
            return
        route = parsed.path.rstrip("/")
        body = self._read_json()
        try:
            if route == "/api/scan":
                if not self.dashboard.config.get("web.allow_scan", True):
                    self._json({"error": "запуск скана из веба выключен"}, HTTPStatus.FORBIDDEN)
                    return
                if self.dashboard.state.scan_running:
                    self._json({"status": "уже выполняется"}, HTTPStatus.CONFLICT)
                    return
                threading.Thread(target=self.dashboard.run_scan, daemon=True).start()
                self._json({"status": "скан запущен"}, HTTPStatus.ACCEPTED)
            elif route == "/api/pause":
                minutes = body.get("minutes")
                reason = str(body.get("reason") or "из дашборда")
                until = self.dashboard.pipeline.pause(
                    int(minutes) if minutes else None, reason
                )
                self._json({"status": "пауза", "until": until})
            elif route == "/api/resume":
                self.dashboard.pipeline.resume()
                self._json({"status": "пауза снята"})
            elif route == "/api/notify-test":
                from .notify import Notice

                db = self.dashboard.pipeline.db
                row = db.list_projects(limit=1)
                notice = Notice(
                    project=row[0] if row else {
                        "id": 0, "title": "Тест kwork-agent",
                        "description": "Проверка канала", "url": "https://kwork.ru/projects",
                        "budget": 15000, "offers_count": 2, "deadline_days": 7,
                        "category_name": "Разработка и IT",
                    },
                    score=90, matched=["kubernetes"], reasons=["проверка канала"],
                )
                results = self.dashboard.pipeline.notifier.send(
                    notice, channels=["bark", "desktop", "telegram", "webhook"]
                )
                self._json({"results": results})
            elif route == "/api/doctor":
                checks = self.dashboard.checks()
                ok = self.dashboard.checks_ok()
                self._json({"ok": ok, "checks": checks})
            else:
                self._json({"error": "не найдено"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"{type(exc).__name__}: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)


class _Server(ThreadingHTTPServer):
    daemon_threads = True


def start_dashboard(config: Config, pipeline: Pipeline) -> tuple[_Server, threading.Thread]:
    """Поднимает дашборд в фоновом потоке. Возвращает (сервер, поток)."""
    host = str(config.get("web.host", "127.0.0.1"))
    port = int(config.get("web.port", 8099))
    dashboard = Dashboard(config, pipeline)

    handler = type("BoundHandler", (_Handler,), {"dashboard": dashboard})
    server = _Server((host, port), handler)
    # port=0 в конфиге означает «любой свободный» — удобно для тестов и
    # для случая, когда 8099 занят.
    dashboard.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, name="dashboard", daemon=True)
    thread.start()
    return server, thread


PAGE = """<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>kwork-agent</title>
<style>
:root{--bg:#12141a;--card:#1b1e27;--line:#2a2f3d;--fg:#e6e8ee;--dim:#8b93a7;--ok:#3ecf8e;--warn:#f0b429;--err:#f2545b}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;align-items:center;gap:12px;padding:16px 22px;border-bottom:1px solid var(--line)}
h1{font-size:16px;margin:0;font-weight:600}
.badge{padding:2px 10px;border-radius:999px;font-size:12px;font-weight:600}
.b-ok{background:rgba(62,207,142,.15);color:var(--ok)}
.b-warn{background:rgba(240,180,41,.15);color:var(--warn)}
.b-err{background:rgba(242,84,91,.15);color:var(--err)}
main{padding:18px 22px;display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(300px,1fr))}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.card h2{margin:0 0 10px;font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--dim);font-weight:600}
.kv{display:grid;grid-template-columns:auto 1fr;gap:4px 14px;font-size:13px}
.kv dt{color:var(--dim)}
.kv dd{margin:0;font-variant-numeric:tabular-nums}
table{width:100%;border-collapse:collapse;font-size:13px}
td{padding:5px 6px;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child td{border-bottom:0}
a{color:#7aa2ff;text-decoration:none}
button{background:#252a36;color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:7px 12px;font:inherit;cursor:pointer}
button:hover{border-color:#3c4256}
button:disabled{opacity:.5;cursor:default}
.row{display:flex;gap:8px;flex-wrap:wrap}
pre{margin:0;white-space:pre-wrap;font-size:12px;color:var(--dim);max-height:260px;overflow:auto}
.wide{grid-column:1/-1}
.log{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:#b9c0d0}
</style></head><body>
<header><h1>kwork-agent</h1><span id="health" class="badge b-warn">…</span>
<span id="updated" style="color:var(--dim);font-size:12px"></span></header>
<main>
 <div class="card"><h2>Служба</h2><dl class="kv" id="service"></dl></div>
 <div class="card"><h2>Заказы</h2><dl class="kv" id="db"></dl></div>
 <div class="card"><h2>Каналы</h2><div id="channels"></div></div>
 <div class="card"><h2>Управление</h2><div class="row" style="margin-bottom:10px">
   <button onclick="act('scan')" id="btn-scan">Сканировать</button>
   <button onclick="act('pause')">Пауза 1 ч</button>
   <button onclick="act('resume')">Снять паузу</button>
   <button onclick="act('notify-test')">Тест пуша</button>
  </div><pre id="action">готов</pre></div>
 <div class="card wide"><h2>Топ заказов выше порога</h2><table id="matches"></table></div>
 <div class="card wide"><h2>Лог</h2><pre class="log" id="log">—</pre></div>
</main>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const badge={ok:['b-ok','работает'],paused:['b-warn','пауза'],stale:['b-warn','нет heartbeat'],
 degraded:['b-warn','деградация'],stopped:['b-err','остановлен']};
function money(v){return v?Math.round(v).toLocaleString('ru-RU')+' ₽':'—'}
async function load(){
 try{
  const r=await fetch('/api/status'); const s=await r.json();
  const h=badge[s.health]||['b-warn',s.health];
  $('health').className='badge '+h[0]; $('health').textContent=h[1];
  $('updated').textContent='обновлено '+new Date(s.generated_at).toLocaleTimeString('ru-RU');
  $('service').innerHTML=[['pid',s.service.pid??'—'],['heartbeat',s.service.heartbeat_age_seconds!=null?s.service.heartbeat_age_seconds+' с назад':'—'],
   ['циклов',s.service.cycle],['пауза',s.control.paused?('да'+(s.control.paused_until?' до '+s.control.paused_until:'')):'нет'],
   ['порог',s.threshold],['интервал',s.interval_seconds+' с']]
   .map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('');
  $('db').innerHTML=[['в базе',s.db.projects],['за сутки',s.db.new_24h],['оценено',s.db.scored],
   ['выше порога',s.scores.above_threshold],['ждут пуша',s.scores.pending_notifications],
   ['черновиков',s.db.drafts],['ошибка',s.service.last_error||'—']]
   .map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('');
  $('channels').innerHTML=s.channels.filter(c=>c.enabled).map(c=>
   `<div style="margin-bottom:6px">${c.ready?'✅':'⚠️'} <b>${esc(c.name)}</b> — ${
     c.ready?(esc(c.last_status||'ещё не отправлял')):'нет ключа'}</div>`).join('')||'нет включённых каналов';
  $('matches').innerHTML=s.recent_matches.map(m=>
   `<tr><td style="width:3em"><b>${m.score!=null?Math.round(m.score):'—'}</b></td>
     <td><a href="${esc(m.url)}" target="_blank" rel="noopener">${esc(m.title)}</a></td>
     <td style="width:7em;color:var(--dim)">${money(m.budget)}</td></tr>`).join('')
     ||'<tr><td colspan="3" style="color:var(--dim)">пока пусто</td></tr>';
  if(s.control.scan_running){$('btn-scan').disabled=true;$('action').textContent='скан выполняется…'}
  else{$('btn-scan').disabled=false;if(s.control.scan_result)$('action').textContent=s.control.scan_result}
 }catch(e){$('health').className='badge b-err';$('health').textContent='нет связи'}
}
async function act(a){
 $('action').textContent='…';
 try{
  const r=await fetch('/api/'+a,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  $('action').textContent=JSON.stringify(await r.json(),null,1);
 }catch(e){$('action').textContent='ошибка: '+e}
 load();
}
async function logs(){try{const r=await fetch('/api/logs?lines=40');$('log').textContent=await r.text()}catch(e){}}
load();logs();setInterval(load,5000);setInterval(logs,15000);
</script></body></html>
"""
