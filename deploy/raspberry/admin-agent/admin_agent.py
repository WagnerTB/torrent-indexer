#!/usr/bin/env python3
"""admin-agent: administração LAN-only dos containers do stack de mídia.

Decisões de escopo (2026-11-26):
- Só containers Docker do projeto Compose (padrão `media`).
- Ações permitidas: start, stop, restart e o deploy do app Aldebaran via uma
  chave SSH restrita a um único script no host (git update, build e publicação).
  Nada de exec, imagens, volumes, redes, compose ou .env.
- Login dedicado por senha (funciona mesmo se o Jellyfin estiver fora).
- Escuta somente na LAN (bind no IP da LAN + allowlist de origem/rede).
- Todas as ações são registradas em auditoria.

O acesso ao Docker é feito por um `docker-socket-proxy` interno, que só libera
`GET /containers/json` e as ações de start/stop/restart. Este processo nunca
monta o socket do Docker e nunca lê o compose ou o .env.

O deploy do Aldebaran não roda neste container: ele chama, por SSH, uma chave
com `restrict,command=".../deploy-request.sh"` no host. A chave só consegue
executar esse script.

Uso:
    LISTEN_PORT=8093 python3 admin_agent.py

Rotas:
    GET  /health
    GET  /admin/ping
    GET  /admin/services
    GET  /admin/audit?limit=20
    GET  /admin/deploy?lines=80
    GET  /admin/wake/schedules
    GET  /admin/wake/status
    POST /admin/wake
         corpo JSON opcional: {"confirm": "wake"}
    POST /admin/wake/schedules
         corpo JSON: {"label": "...", "time": "07:30", "days": [0,1,2,3,4], "enabled": true}
    POST /admin/wake/schedules/{id}
         mesmo corpo, campos opcionais
    POST /admin/wake/schedules/{id}/run
    DELETE /admin/wake/schedules/{id}
    POST /admin/services/{service}/{start|stop|restart}
         corpo JSON: {"confirm": "<service>"}
    POST /admin/deploy
         corpo JSON: {"confirm": "deploy", "notes": "uma linha por item"}
    POST /admin/deploy/update
         corpo JSON: {"confirm": "update"}
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "0.4.0"
MAX_BODY = 16 * 1024
ACTIONS = ("start", "stop", "restart")

# Containers que aparecem na lista, mas nunca podem ser parados por esta API.
# `autoheal` reinicia containers unhealthy; o proxy e o próprio agente são
# infraestrutura de administração.
PROTECTED = {"admin-agent", "docker-socket-proxy", "autoheal"}

# Serviços que exigem confirmação digitada no navegador (o servidor sempre
# exige o campo `confirm`, mas a UI reforça para estes).
CRITICAL = {
    "redis",
    "meilisearch",
    "solvearr",
    "homepage",
    "media-agent",
    "media-bff",
    "media-gateway",
}

DISPLAY_NAMES = {
    "torrent-indexer": "Torrent Indexer",
    "redis": "Redis",
    "meilisearch": "Meilisearch",
    "solvearr": "FlareSolverr (solvearr)",
    "qbittorrent": "qBittorrent",
    "sonarr": "Sonarr",
    "prowlarr": "Prowlarr",
    "bazarr": "Bazarr",
    "jellyfin": "Jellyfin",
    "stremio-server": "Stremio Server",
    "homepage": "Homepage",
    "gaming-agent": "Gaming Agent",
    "media-agent": "Media Agent",
    "media-bff": "Media BFF",
    "media-gateway": "Media Gateway",
    "radarr": "Radarr",
    "seerr": "Seerr",
    "autoheal": "Autoheal",
    "admin-agent": "Admin Agent",
    "docker-socket-proxy": "Docker Socket Proxy",
}

LISTEN_PORT = int(os.getenv("LISTEN_PORT", "8093"))
LISTEN_HOST = os.getenv("LISTEN_HOST", "0.0.0.0")
PASSWORD_FILE = os.getenv("ADMIN_PASSWORD_FILE", "/app/.admin_password")
DOCKER_URL = os.getenv("DOCKER_URL", "http://docker-socket-proxy:2375").rstrip("/")
COMPOSE_PROJECT = os.getenv("COMPOSE_PROJECT", "media").strip() or "media"
AUDIT_FILE = os.getenv("AUDIT_FILE", "/state/admin-audit.jsonl")
AUDIT_MAX_BYTES = int(os.getenv("AUDIT_MAX_BYTES", str(1024 * 1024)))

DEPLOY_SSH_TARGET = os.getenv("DEPLOY_SSH_TARGET", "").strip()
DEPLOY_SSH_KEY = os.getenv("DEPLOY_SSH_KEY", "/run/secrets/deploy_key")
DEPLOY_KNOWN_HOSTS = os.getenv("DEPLOY_KNOWN_HOSTS", "/app/known_hosts")
DEPLOY_STATUS_FILE = os.getenv("DEPLOY_STATUS_FILE", "/state/aldebaran-deploy.json")
DEPLOY_LOG_FILE = os.getenv("DEPLOY_LOG_FILE", "/state/aldebaran-deploy.log")
DEPLOY_REQUEST_FILE = os.getenv("DEPLOY_REQUEST_FILE", "/state/aldebaran-deploy-request.json")
TOOLS_POLICY_FILE = os.getenv("TOOLS_POLICY_FILE", "/state/tools_policy.json")

log = logging.getLogger("admin-agent")

_AUDIT_LOCK = threading.Lock()
_FAIL_LOCK = threading.Lock()
_FAILURES: dict[str, list[float]] = {}
_FAIL_WINDOW = 60.0
_FAIL_LIMIT = 5


class AdminError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _csv_env(name: str, default: str) -> list[str]:
    raw = os.getenv(name, default)
    return [part.strip() for part in raw.split(",") if part.strip()]


def _as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if value is None:
        return default
    return bool(value)


# Agendamento de Wake-on-LAN. O admin-agent não fala com o Docker para isso:
# ele chama o endpoint /wake do gaming-agent, que já tem o MAC/IP do PC.
WAKE_SCHEDULE_FILE = os.getenv("WAKE_SCHEDULE_FILE", "/state/wake-schedules.json")
WAKE_SCHEDULE_MAX = int(os.getenv("WAKE_SCHEDULE_MAX", "32"))
GAMING_URL = os.getenv("GAMING_URL", "http://127.0.0.1:8100").rstrip("/")
WAKE_SCHEDULER_ENABLED = _as_bool(os.getenv("WAKE_SCHEDULER_ENABLED", "1"), True)
WAKE_SCHEDULER_TICK = float(os.getenv("WAKE_SCHEDULER_TICK_SECONDS", "20"))
# Se o Pi reiniciar alguns segundos depois do horário, ainda vale acordar o PC.
WAKE_FIRE_WINDOW = float(os.getenv("WAKE_FIRE_WINDOW_SECONDS", "180"))
WEEKDAY_LABELS = ("Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom")


def _networks() -> list[ipaddress._BaseNetwork]:
    result = []
    for value in _csv_env(
        "ADMIN_ALLOWED_NETWORKS",
        "127.0.0.0/8,::1/128",
    ):
        try:
            result.append(ipaddress.ip_network(value))
        except ValueError:
            log.warning("ADMIN_ALLOWED_NETWORKS inválido, ignorando: %s", value)
    if not result:
        result.append(ipaddress.ip_network("127.0.0.0/8"))
    return result


ALLOWED_NETWORKS = _networks()
ALLOWED_ORIGINS = _csv_env(
    "ADMIN_ALLOWED_ORIGINS",
    "http://localhost:3000,http://127.0.0.1:3000",
)


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def admin_password() -> str:
    """Lê a senha a cada request; trocar o arquivo não exige restart."""
    env_value = os.getenv("ADMIN_PASSWORD", "")
    if env_value:
        return env_value.strip()
    try:
        with open(PASSWORD_FILE, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def parse_health(status: str) -> str:
    match = re.search(r"\((?:health: )?(healthy|unhealthy|starting)\)", status or "")
    return match.group(1) if match else ""


def format_ports(ports) -> list[str]:
    result = []
    for item in ports or []:
        if not isinstance(item, dict):
            continue
        private = item.get("PrivatePort")
        public = item.get("PublicPort")
        kind = item.get("Type") or "tcp"
        if public:
            result.append(f"{public}->{private}/{kind}")
        elif private:
            result.append(f"{private}/{kind}")
    return sorted(set(result))[:8]


def display_name(service: str) -> str:
    return DISPLAY_NAMES.get(service) or service.replace("-", " ").replace("_", " ").title()


def docker_request(method: str, path: str, timeout: float = 45.0) -> tuple[int, bytes]:
    request = urllib.request.Request(
        DOCKER_URL + path,
        method=method,
        headers={"Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except Exception as error:  # noqa: BLE001 - vira erro HTTP controlado
        raise AdminError(503, "docker_unavailable", f"Docker proxy indisponível: {error}") from None


def docker_json(path: str, timeout: float = 10.0):
    status, body = docker_request("GET", path, timeout=timeout)
    if status != 200:
        raise AdminError(502, "docker_error", f"Docker respondeu {status}")
    try:
        return json.loads(body.decode("utf-8") or "[]")
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AdminError(502, "docker_error", f"Resposta inválida do Docker: {error}") from None


def media_containers() -> list[dict]:
    data = docker_json("/containers/json?all=1")
    if not isinstance(data, list):
        raise AdminError(502, "docker_error", "Docker não retornou uma lista de containers")
    result = []
    for item in data:
        if not isinstance(item, dict):
            continue
        labels = item.get("Labels") or {}
        if labels.get("com.docker.compose.project") != COMPOSE_PROJECT:
            continue
        service = labels.get("com.docker.compose.service") or ""
        if not service:
            continue
        result.append(item)
    return result


def public_container(item: dict) -> dict:
    labels = item.get("Labels") or {}
    service = labels.get("com.docker.compose.service") or ""
    state = str(item.get("State") or "unknown")
    status = str(item.get("Status") or "")
    protected = service in PROTECTED
    return {
        "service": service,
        "name": display_name(service),
        "state": state,
        "status": status,
        "health": parse_health(status),
        "image": item.get("Image") or "",
        "ports": format_ports(item.get("Ports")),
        "protected": protected,
        "critical": service in CRITICAL,
        "can_start": not protected and state not in ("running", "paused", "restarting"),
        "can_stop": not protected and state in ("running", "paused", "restarting"),
        "can_restart": not protected,
    }


def list_services() -> list[dict]:
    services = [public_container(item) for item in media_containers()]
    services.sort(key=lambda service: (service["state"] != "running", service["name"].lower()))
    return services


def resolve_container(service: str) -> dict:
    for item in media_containers():
        labels = item.get("Labels") or {}
        if labels.get("com.docker.compose.service") == service:
            return item
    raise AdminError(404, "service_not_found", f"serviço não encontrado: {service}")


def perform_action(service: str, action: str) -> None:
    if action not in ACTIONS:
        raise AdminError(400, "invalid_action", f"ação inválida: {action}")
    if service in PROTECTED:
        raise AdminError(403, "protected_service", f"{service} é protegido e não pode ser alterado")
    item = resolve_container(service)
    container_id = str(item.get("Id") or "")
    if not container_id:
        raise AdminError(502, "docker_error", "container sem Id")
    path = f"/containers/{urllib.parse.quote(container_id, safe='')}/{action}"
    if action in ("stop", "restart"):
        path += "?t=30"
    status, body = docker_request("POST", path, timeout=45.0)
    if status in (204, 304):
        return
    detail = body.decode("utf-8", errors="replace").strip()[:240]
    if status == 404:
        raise AdminError(404, "container_not_found", "container sumiu antes da ação")
    raise AdminError(502, "docker_error", f"Docker respondeu {status}: {detail}")


# --------------------------------------------------------------------------
# Agendamento de Wake-on-LAN
# --------------------------------------------------------------------------

_WAKE_LOCK = threading.RLock()


def parse_wake_time(value) -> str:
    """Normaliza "7:30", "07:30" e "0730" para "07:30"."""
    raw = str(value or "").strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if not match:
        match = re.fullmatch(r"(\d{2})(\d{2})", raw)
    if not match:
        raise AdminError(400, "invalid_time", 'horário inválido; use "HH:MM"')
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise AdminError(400, "invalid_time", 'horário inválido; use "HH:MM"')
    return f"{hour:02d}:{minute:02d}"


def parse_wake_days(value) -> list[int]:
    """Aceita [0..6] (0=segunda, 6=domingo) e devolve ordenado/sem repetição."""
    if not isinstance(value, (list, tuple)):
        raise AdminError(400, "invalid_days", "days deve ser uma lista de 0 (segunda) a 6 (domingo)")
    days: list[int] = []
    for item in value:
        if isinstance(item, bool):
            raise AdminError(400, "invalid_days", "days deve conter números de 0 a 6")
        try:
            number = int(item)
        except (TypeError, ValueError):
            raise AdminError(400, "invalid_days", "days deve conter números de 0 a 6") from None
        if number < 0 or number > 6:
            raise AdminError(400, "invalid_days", "days deve conter números de 0 a 6")
        if number not in days:
            days.append(number)
    if not days:
        raise AdminError(400, "invalid_days", "escolha pelo menos um dia")
    return sorted(days)


def normalize_wake_schedule(payload, base: dict | None = None) -> dict:
    if not isinstance(payload, dict):
        raise AdminError(400, "invalid_payload", "envie um objeto JSON")
    source = dict(base or {})
    source.update(payload)
    label = str(source.get("label") or "Ligar PC").strip()[:80] or "Ligar PC"
    return {
        "label": label,
        "time": parse_wake_time(source.get("time")),
        "days": parse_wake_days(source.get("days")),
        "enabled": _as_bool(source.get("enabled", True), True),
    }


def _read_wake_store() -> list[dict]:
    try:
        with open(WAKE_SCHEDULE_FILE, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(value, dict):
        return []
    items = value.get("schedules")
    if not isinstance(items, list):
        return []
    result = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            fields = normalize_wake_schedule(item, item)
        except AdminError:
            continue
        merged = dict(item)
        merged.update(fields)
        result.append(merged)
    return result


def _write_wake_store(items: list[dict]) -> None:
    payload = {"version": 1, "schedules": items}
    directory = os.path.dirname(WAKE_SCHEDULE_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    temporary = WAKE_SCHEDULE_FILE + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, WAKE_SCHEDULE_FILE)
    except OSError as error:
        raise AdminError(503, "state_write_failed", f"falha ao gravar agendas: {error}") from None


def list_wake_schedules() -> list[dict]:
    with _WAKE_LOCK:
        items = _read_wake_store()
    items.sort(key=lambda item: (str(item.get("time") or ""), str(item.get("label") or "")))
    return items


def public_wake_schedule(item: dict) -> dict:
    """Remove o marcador interno usado para não repetir o disparo."""
    return {key: value for key, value in item.items() if key != "last_fire_epoch"}


def create_wake_schedule(payload) -> dict:
    fields = normalize_wake_schedule(payload)
    with _WAKE_LOCK:
        items = _read_wake_store()
        if len(items) >= max(1, WAKE_SCHEDULE_MAX):
            raise AdminError(409, "too_many_schedules", f"limite de {WAKE_SCHEDULE_MAX} agendas")
        existing = {str(item.get("id") or "") for item in items}
        schedule_id = "wk_" + secrets.token_hex(4)
        while schedule_id in existing:
            schedule_id = "wk_" + secrets.token_hex(4)
        now = iso_now()
        item = {
            "id": schedule_id,
            **fields,
            "created_at": now,
            "updated_at": now,
            "last_run_at": None,
            "last_result": None,
            "last_error": None,
            "last_source": None,
            "last_fire_epoch": 0,
        }
        items.append(item)
        _write_wake_store(items)
    return item


def update_wake_schedule(schedule_id: str, payload) -> dict:
    with _WAKE_LOCK:
        items = _read_wake_store()
        for item in items:
            if str(item.get("id") or "") != schedule_id:
                continue
            item.update(normalize_wake_schedule(payload, item))
            item["updated_at"] = iso_now()
            _write_wake_store(items)
            return item
    raise AdminError(404, "schedule_not_found", "agenda não encontrada")


def delete_wake_schedule(schedule_id: str) -> None:
    with _WAKE_LOCK:
        items = _read_wake_store()
        remaining = [item for item in items if str(item.get("id") or "") != schedule_id]
        if len(remaining) == len(items):
            raise AdminError(404, "schedule_not_found", "agenda não encontrada")
        _write_wake_store(remaining)


def _mark_wake_run(
    schedule_id: str,
    source: str,
    result: str,
    error: str = "",
    fire_epoch: float | None = None,
) -> None:
    with _WAKE_LOCK:
        items = _read_wake_store()
        changed = False
        for item in items:
            if str(item.get("id") or "") != schedule_id:
                continue
            item["last_run_at"] = iso_now()
            item["last_result"] = result
            item["last_error"] = (error or "").strip()[:240] or None
            item["last_source"] = source
            if fire_epoch is not None:
                item["last_fire_epoch"] = float(fire_epoch)
            changed = True
            break
        if changed:
            _write_wake_store(items)


def send_wake() -> dict:
    """Envia o pedido de WOL para o gaming-agent (porta privada, sem senha)."""
    if not GAMING_URL:
        raise AdminError(503, "wake_unavailable", "GAMING_URL não configurado")
    request = urllib.request.Request(
        GAMING_URL + "/wake",
        method="POST",
        data=b"{}",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=6.0) as response:
            status = response.status
            body = response.read(4096)
    except urllib.error.HTTPError as error:
        status = error.code
        body = error.read(4096)
    except Exception as error:  # noqa: BLE001 - vira erro HTTP controlado
        raise AdminError(503, "wake_unavailable", f"gaming-agent inacessível: {error}") from None
    try:
        data = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        data = {}
    if status != 200 or not isinstance(data, dict) or not data.get("ok"):
        detail = ""
        if isinstance(data, dict):
            detail = str(data.get("error") or "")
        raise AdminError(
            502, "wake_failed", f"gaming-agent respondeu {status}" + (f": {detail}" if detail else "")
        )
    return {"ok": True, "sent": True}


def read_gaming_status() -> dict:
    if not GAMING_URL:
        raise AdminError(503, "wake_unavailable", "GAMING_URL não configurado")
    try:
        with urllib.request.urlopen(GAMING_URL + "/status", timeout=3.0) as response:
            status = response.status
            body = response.read(4096)
    except urllib.error.HTTPError as error:
        status = error.code
        body = error.read(4096)
    except Exception as error:  # noqa: BLE001
        raise AdminError(503, "wake_unavailable", f"gaming-agent inacessível: {error}") from None
    try:
        data = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        data = {}
    if status != 200 or not isinstance(data, dict):
        raise AdminError(502, "wake_failed", f"gaming-agent respondeu {status}")
    return {
        "online": bool(data.get("online")),
        "status": str(data.get("status") or ""),
        "checked_at": data.get("checked_at"),
    }


def due_wake_schedule(schedule: dict, now: datetime | None = None):
    """Devolve o horário devido (datetime local) ou None.

    A janela `WAKE_FIRE_WINDOW` evita disparar um horário muito antigo caso o
    Pi fique fora do ar, mas cobre um restart alguns segundos depois do horário.
    """
    if not schedule.get("enabled"):
        return None
    try:
        hour, minute = (int(part) for part in str(schedule.get("time") or "").split(":", 1))
        days = parse_wake_days(schedule.get("days"))
    except (ValueError, AdminError):
        return None
    current = now or datetime.now()
    if current.weekday() not in days:
        return None
    candidate = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    delta = (current - candidate).total_seconds()
    if delta < 0 or delta > max(1.0, WAKE_FIRE_WINDOW):
        return None
    last = float(schedule.get("last_fire_epoch") or 0)
    if candidate.timestamp() <= last:
        return None
    return candidate


def run_wake_scheduler_tick(now: datetime | None = None) -> list[dict]:
    """Dispara todas as agendas devidas. Retorna o que foi acionado."""
    current = now or datetime.now()
    fired = []
    for schedule in list_wake_schedules():
        candidate = due_wake_schedule(schedule, current)
        if candidate is None:
            continue
        schedule_id = str(schedule.get("id") or "")
        label = str(schedule.get("label") or "")
        epoch = candidate.timestamp()
        try:
            send_wake()
        except AdminError as error:
            # Não grava `last_fire_epoch`: o próximo tick tenta de novo dentro
            # da janela, caso o gaming-agent estivesse subindo junto com o Pi.
            _mark_wake_run(schedule_id, "schedule", "error", error.message)
            audit(
                "wake_schedule",
                "scheduler",
                action="run",
                schedule=schedule_id,
                label=label,
                result="error",
                error=error.message,
            )
            log.warning("agenda %s falhou: %s", label or schedule_id, error.message)
            continue
        _mark_wake_run(schedule_id, "schedule", "ok", fire_epoch=epoch)
        audit(
            "wake_schedule",
            "scheduler",
            action="run",
            schedule=schedule_id,
            label=label,
            result="ok",
        )
        fired.append({"id": schedule_id, "label": label, "time": candidate.isoformat()})
        log.info("WOL agendado disparado: %s (%s)", label or schedule_id, schedule["time"])
    return fired


def run_wake_schedule_manual(schedule_id: str) -> dict:
    with _WAKE_LOCK:
        items = _read_wake_store()
        found = next(
            (item for item in items if str(item.get("id") or "") == schedule_id),
            None,
        )
        if found is None:
            raise AdminError(404, "schedule_not_found", "agenda não encontrada")
        label = str(found.get("label") or "")
    send_wake()
    _mark_wake_run(schedule_id, "manual", "ok")
    return {"ok": True, "sent": True, "id": schedule_id, "label": label}


def wake_scheduler_loop() -> None:
    log.info(
        "agendador de WOL ativo (arquivo=%s, tick=%ss, janela=%ss)",
        WAKE_SCHEDULE_FILE,
        WAKE_SCHEDULER_TICK,
        WAKE_FIRE_WINDOW,
    )
    while True:
        try:
            run_wake_scheduler_tick()
        except Exception:  # noqa: BLE001 - o loop não pode morrer
            log.exception("falha no agendador de WOL")
        time.sleep(max(5.0, WAKE_SCHEDULER_TICK))


def start_wake_scheduler() -> threading.Thread | None:
    if not WAKE_SCHEDULER_ENABLED:
        log.info("agendador de WOL desativado (WAKE_SCHEDULER_ENABLED=0)")
        return None
    thread = threading.Thread(target=wake_scheduler_loop, name="wake-scheduler", daemon=True)
    thread.start()
    return thread



def read_deploy_status() -> dict:
    try:
        with open(DEPLOY_STATUS_FILE, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {"state": "idle", "message": "nenhum deploy executado"}
    if not isinstance(value, dict):
        return {"state": "idle", "message": "status inválido"}
    state = str(value.get("state") or "idle")
    if state not in ("idle", "starting", "running", "success", "failed"):
        state = "unknown"
    if state in ("starting", "running"):
        try:
            updated = float(value.get("updated_epoch") or 0)
        except (TypeError, ValueError):
            updated = 0
        if updated and time.time() - updated > 180:
            state = "failed"
            value["message"] = (
                "execução interrompida (sem heartbeat); provavelmente o Pi reiniciou"
            )
            value["stale"] = True
    value["state"] = state
    return value


def read_deploy_log(limit: int) -> list[str]:
    if limit <= 0:
        return []
    try:
        with open(DEPLOY_LOG_FILE, encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError:
        return []
    return [line.rstrip("\n") for line in lines[-limit:]]


def write_deploy_request(action: str, notes: str, bump: bool, push: bool) -> None:
    payload = {
        "action": action,
        "notes": notes[:4000],
        "bump": bump,
        "push": push,
        "requested_at": iso_now(),
    }
    temporary = DEPLOY_REQUEST_FILE + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        os.replace(temporary, DEPLOY_REQUEST_FILE)
    except OSError as error:
        raise AdminError(503, "deploy_request_failed", f"falha ao gravar pedido: {error}") from None


def trigger_deploy(
    action: str = "deploy", notes: str = "", bump: bool = False, push: bool = False
) -> dict:
    if action not in ("deploy", "update"):
        raise AdminError(400, "invalid_action", f"ação inválida: {action}")
    if not DEPLOY_SSH_TARGET:
        raise AdminError(503, "deploy_not_configured", "DEPLOY_SSH_TARGET não configurado")
    write_deploy_request(action, notes, bump, push)
    command = [
        "ssh",
        "-T",
        "-i", DEPLOY_SSH_KEY,
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={DEPLOY_KNOWN_HOSTS}",
        "-o", "ConnectTimeout=10",
        "-o", "LogLevel=ERROR",
        DEPLOY_SSH_TARGET,
    ]
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=20, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AdminError(503, "deploy_unavailable", f"falha ao chamar o Pi: {error}") from None
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip().replace("\n", " ")[:240]
        raise AdminError(502, "deploy_failed", f"ssh retornou {completed.returncode}: {detail}")
    try:
        value = json.loads(completed.stdout.strip() or "{}")
    except json.JSONDecodeError:
        raise AdminError(502, "deploy_invalid", "resposta inválida do deploy-request") from None
    if not isinstance(value, dict):
        raise AdminError(502, "deploy_invalid", "resposta inválida do deploy-request")
    return value


def audit(event: str, client: str, **fields) -> None:
    record = {"ts": iso_now(), "event": event, "client": client}
    record.update(fields)
    line = json.dumps(record, ensure_ascii=False)
    with _AUDIT_LOCK:
        try:
            directory = os.path.dirname(AUDIT_FILE)
            if directory:
                os.makedirs(directory, exist_ok=True)
            if os.path.exists(AUDIT_FILE) and os.path.getsize(AUDIT_FILE) > AUDIT_MAX_BYTES:
                rotated = AUDIT_FILE + ".1"
                try:
                    os.remove(rotated)
                except OSError:
                    pass
                os.replace(AUDIT_FILE, rotated)
            with open(AUDIT_FILE, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as error:
            log.warning("falha ao gravar auditoria: %s", error)


def read_audit(limit: int) -> list[dict]:
    try:
        with open(AUDIT_FILE, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return []
    items = []
    for line in lines[-limit:]:
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            items.append(value)
    items.reverse()
    return items


_TOOLS_ID_RE = re.compile(r"^[A-Za-z0-9._@-]{1,128}$")


def read_tools_policy() -> list:
    try:
        with open(TOOLS_POLICY_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    raw = data.get("allowed")
    if not isinstance(raw, list):
        return []
    return [item.strip() for item in raw if isinstance(item, str) and item.strip()]


def write_tools_policy(allowed: list) -> None:
    directory = os.path.dirname(TOOLS_POLICY_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    temporary = TOOLS_POLICY_FILE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump({"allowed": allowed}, handle, ensure_ascii=False)
    os.replace(temporary, TOOLS_POLICY_FILE)


def rate_ok(client: str) -> bool:
    now = time.time()
    with _FAIL_LOCK:
        failures = [stamp for stamp in _FAILURES.get(client, []) if now - stamp < _FAIL_WINDOW]
        _FAILURES[client] = failures
        return len(failures) < _FAIL_LIMIT


def record_failure(client: str) -> None:
    with _FAIL_LOCK:
        _FAILURES.setdefault(client, []).append(time.time())


def clear_failures(client: str) -> None:
    with _FAIL_LOCK:
        _FAILURES.pop(client, None)


class AdminServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    server_version = f"admin-agent/{VERSION}"

    def log_message(self, *args):  # evita poluir o log a cada poll de 15s
        log.debug("%s - %s", self.client_address[0], args[0] if args else "")

    def _network_ok(self) -> bool:
        try:
            address = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        return any(address in network for network in ALLOWED_NETWORKS)

    def _origin(self) -> str:
        return self.headers.get("Origin", "")

    def _origin_ok(self) -> bool:
        origin = self._origin()
        return not origin or origin in ALLOWED_ORIGINS

    def _cors_headers(self) -> dict[str, str]:
        origin = self._origin()
        if origin and origin in ALLOWED_ORIGINS:
            return {
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, X-Admin-Password",
                "Access-Control-Max-Age": "600",
                "Vary": "Origin",
            }
        return {}

    def _send(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        for key, value in self._cors_headers().items():
            self.send_header(key, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, code: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(code, "application/json; charset=utf-8", body)

    def _guard(self) -> bool:
        if not self._network_ok():
            self._json(403, {"ok": False, "error": "rede não permitida"})
            return False
        if not self._origin_ok():
            self._json(403, {"ok": False, "error": "origem não permitida"})
            return False
        return True

    def _authorized(self) -> tuple[bool, int, str]:
        client = self.client_address[0]
        if not rate_ok(client):
            return False, 429, "muitas tentativas; aguarde 1 minuto"
        expected = admin_password()
        if not expected:
            return False, 503, "senha do admin-agent não configurada"
        provided = self.headers.get("X-Admin-Password", "")
        if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            record_failure(client)
            audit("auth_failed", client, path=self.path)
            return False, 401, "senha inválida"
        clear_failures(client)
        return True, 200, ""

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > MAX_BODY:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def _handle_deploy(self, action: str, confirm: str) -> None:
        ok, code, message = self._authorized()
        if not ok:
            self._json(code, {"ok": False, "error": message})
            return
        payload = self._read_json()
        if not isinstance(payload, dict) or payload.get("confirm") != confirm:
            self._json(400, {
                "ok": False,
                "error": f'confirmação inválida; envie {{"confirm": "{confirm}"}}',
            })
            return
        notes = ""
        bump = False
        push = False
        if action == "deploy":
            raw_notes = payload.get("notes", "")
            if isinstance(raw_notes, list):
                raw_notes = "\n".join(str(item) for item in raw_notes)
            notes = str(raw_notes or "").strip()[:4000]
            bump = _as_bool(payload.get("bump", True), True)
            push = _as_bool(payload.get("push", True), True)
        client = self.client_address[0]
        try:
            deploy = trigger_deploy(action, notes, bump, push)
        except AdminError as error:
            audit("deploy", client, result="error", action=action, error=error.message)
            self._json(error.status, {"ok": False, "error": error.message})
            return
        audit("deploy", client, result="ok", action=action, state=deploy.get("state"))
        self._json(202, {"ok": True, "deploy": deploy})

    def do_OPTIONS(self):
        if not self._network_ok():
            self._json(403, {"ok": False, "error": "rede não permitida"})
            return
        if not self._origin_ok():
            self._json(403, {"ok": False, "error": "origem não permitida"})
            return
        self._send(204, "text/plain; charset=utf-8", b"")

    def do_GET(self):
        if not self._guard():
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/health":
            self._json(200, {"ok": True, "version": VERSION})
            return

        if path in (
            "/admin/ping",
            "/admin/services",
            "/admin/audit",
            "/admin/deploy",
            "/admin/wake/schedules",
            "/admin/wake/status",
            "/admin/tools-policy",
        ):
            ok, code, message = self._authorized()
            if not ok:
                self._json(code, {"ok": False, "error": message})
                return
            if path == "/admin/ping":
                self._json(200, {
                    "ok": True,
                    "version": VERSION,
                    "client": self.client_address[0],
                })
                return
            if path == "/admin/wake/schedules":
                self._json(200, {
                    "ok": True,
                    "schedules": [
                        public_wake_schedule(item) for item in list_wake_schedules()
                    ],
                    "weekdays": list(WEEKDAY_LABELS),
                    "timezone": os.getenv("TZ") or datetime.now().astimezone().tzname() or "local",
                    "generated_at": iso_now(),
                })
                return
            if path == "/admin/wake/status":
                try:
                    status = read_gaming_status()
                except AdminError as error:
                    self._json(200, {
                        "ok": True,
                        "online": False,
                        "available": False,
                        "error": error.message,
                    })
                    return
                self._json(200, {"ok": True, "available": True, **status})
                return
            if path == "/admin/services":
                try:
                    services = list_services()
                except AdminError as error:
                    self._json(error.status, {"ok": False, "error": error.message})
                    return
                self._json(200, {
                    "ok": True,
                    "services": services,
                    "generated_at": iso_now(),
                })
                return
            if path == "/admin/deploy":
                query = urllib.parse.parse_qs(parsed.query)
                try:
                    lines = int((query.get("lines") or ["80"])[0])
                except (TypeError, ValueError):
                    lines = 80
                lines = max(0, min(200, lines))
                self._json(200, {
                    "ok": True,
                    "deploy": read_deploy_status(),
                    "log_tail": read_deploy_log(lines),
                })
                return
            if path == "/admin/tools-policy":
                self._json(200, {"ok": True, "allowed": read_tools_policy()})
                return
            query = urllib.parse.parse_qs(parsed.query)
            try:
                limit = int((query.get("limit") or ["20"])[0])
            except (TypeError, ValueError):
                limit = 20
            limit = max(1, min(200, limit))
            self._json(200, {"ok": True, "items": read_audit(limit)})
            return

        self._json(404, {"ok": False, "error": "rota não encontrada"})

    def _handle_wake_write(self, rest: list[str]) -> None:
        ok, code, message = self._authorized()
        if not ok:
            self._json(code, {"ok": False, "error": message})
            return
        client = self.client_address[0]
        action = "run"
        schedule_id = ""
        label = ""
        event = "wake"
        try:
            if rest == ["wake"]:
                action = "manual"
                payload = self._read_json()
                if isinstance(payload, dict) and payload.get("confirm") not in (None, "", "wake"):
                    self._json(400, {
                        "ok": False,
                        "error": 'confirmação inválida; envie {"confirm": "wake"} ou omita',
                    })
                    return
                send_wake()
                audit("wake", client, result="ok")
                self._json(200, {"ok": True, "sent": True})
                return

            event = "wake_schedule"
            if rest == ["wake", "schedules"]:
                action = "create"
                item = create_wake_schedule(self._read_json())
                schedule_id = str(item.get("id") or "")
                label = str(item.get("label") or "")
                audit(
                    "wake_schedule", client, action=action, schedule=schedule_id,
                    label=label, result="ok",
                )
                self._json(201, {"ok": True, "schedule": public_wake_schedule(item)})
                return

            if len(rest) == 3 and rest[:2] == ["wake", "schedules"]:
                action = "update"
                schedule_id = urllib.parse.unquote(rest[2])
                item = update_wake_schedule(schedule_id, self._read_json())
                label = str(item.get("label") or "")
                audit(
                    "wake_schedule", client, action=action, schedule=schedule_id,
                    label=label, result="ok",
                )
                self._json(200, {"ok": True, "schedule": public_wake_schedule(item)})
                return

            if len(rest) == 4 and rest[:2] == ["wake", "schedules"] and rest[3] == "run":
                action = "run"
                schedule_id = urllib.parse.unquote(rest[2])
                item = run_wake_schedule_manual(schedule_id)
                label = str(item.get("label") or "")
                audit(
                    "wake_schedule", client, action=action, schedule=schedule_id,
                    label=label, result="ok",
                )
                self._json(200, item)
                return

            self._json(404, {"ok": False, "error": "rota não encontrada"})
        except AdminError as error:
            audit(
                event, client, action=action, schedule=schedule_id, label=label,
                result="error", error=error.message,
            )
            self._json(error.status, {"ok": False, "error": error.message})

    def _handle_wake_delete(self, rest: list[str]) -> None:
        if len(rest) != 3 or rest[:2] != ["wake", "schedules"]:
            self._json(404, {"ok": False, "error": "rota não encontrada"})
            return
        ok, code, message = self._authorized()
        if not ok:
            self._json(code, {"ok": False, "error": message})
            return
        client = self.client_address[0]
        schedule_id = urllib.parse.unquote(rest[2])
        try:
            delete_wake_schedule(schedule_id)
        except AdminError as error:
            audit(
                "wake_schedule", client, action="delete", schedule=schedule_id,
                result="error", error=error.message,
            )
            self._json(error.status, {"ok": False, "error": error.message})
            return
        audit("wake_schedule", client, action="delete", schedule=schedule_id, result="ok")
        self._json(200, {"ok": True, "id": schedule_id})

    def do_PUT(self):
        self.do_POST()

    def do_DELETE(self):
        if not self._guard():
            return
        parsed = urllib.parse.urlsplit(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        self._handle_wake_delete(parts[1:] if parts[:1] == ["admin"] else ["__not_found__"])

    def do_POST(self):
        if not self._guard():
            return
        parsed = urllib.parse.urlsplit(self.path)
        parts = [part for part in parsed.path.split("/") if part]

        if parts[:1] == ["admin"] and parts[1:2] == ["wake"]:
            self._handle_wake_write(parts[1:])
            return

        if parts == ["admin", "deploy", "update"]:
            self._handle_deploy("update", "update")
            return

        if parts == ["admin", "deploy"]:
            self._handle_deploy("deploy", "deploy")
            return

        if parts == ["admin", "tools-policy"]:
            ok, code, message = self._authorized()
            if not ok:
                self._json(code, {"ok": False, "error": message})
                return
            payload = self._read_json()
            raw = payload.get("allowed") if isinstance(payload, dict) else None
            if not isinstance(raw, list):
                self._json(400, {"ok": False, "error": "allowed precisa ser uma lista"})
                return
            if len(raw) > 500:
                self._json(400, {"ok": False, "error": "allowed excede 500 itens"})
                return
            allowed = []
            seen = set()
            for item in raw:
                if not isinstance(item, str):
                    self._json(400, {"ok": False, "error": "cada item de allowed precisa ser texto"})
                    return
                value = item.strip()
                if not _TOOLS_ID_RE.match(value):
                    self._json(400, {"ok": False, "error": "identificador inválido em allowed"})
                    return
                if value not in seen:
                    seen.add(value)
                    allowed.append(value)
            try:
                write_tools_policy(allowed)
            except OSError:
                self._json(500, {"ok": False, "error": "falha ao gravar a lista"})
                return
            audit("tools_policy", self.client_address[0], result="ok", count=len(allowed))
            self._json(200, {"ok": True, "allowed": allowed})
            return

        if len(parts) != 4 or parts[0] != "admin" or parts[1] != "services":
            self._json(404, {"ok": False, "error": "rota não encontrada"})
            return

        service = urllib.parse.unquote(parts[2])
        action = parts[3]
        if action not in ACTIONS:
            self._json(400, {"ok": False, "error": f"ação inválida: {action}"})
            return

        ok, code, message = self._authorized()
        if not ok:
            self._json(code, {"ok": False, "error": message})
            return

        payload = self._read_json()
        if not isinstance(payload, dict):
            payload = {}
        confirm = str(payload.get("confirm") or "")
        if confirm != service:
            self._json(400, {
                "ok": False,
                "error": "confirmação inválida; envie {\"confirm\": \"<serviço>\"}",
            })
            return

        client = self.client_address[0]
        try:
            perform_action(service, action)
        except AdminError as error:
            audit("action", client, service=service, action=action, result="error", error=error.message)
            self._json(error.status, {"ok": False, "error": error.message})
            return
        audit("action", client, service=service, action=action, result="ok")
        self._json(200, {"ok": True, "service": service, "action": action})


def main() -> int:
    parser = argparse.ArgumentParser(description="admin-agent")
    parser.add_argument("--host", default=LISTEN_HOST)
    parser.add_argument("--port", type=int, default=LISTEN_PORT)
    args = parser.parse_args()

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    log.info("admin-agent %s em %s:%s", VERSION, args.host, args.port)
    log.info("docker=%s projeto=%s", DOCKER_URL, COMPOSE_PROJECT)
    log.info("redes permitidas: %s", [str(network) for network in ALLOWED_NETWORKS])
    log.info("origens permitidas: %s", ALLOWED_ORIGINS)
    if not admin_password():
        log.warning("senha não configurada; rotas /admin responderão 503")

    start_wake_scheduler()

    server = AdminServer((args.host, args.port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
