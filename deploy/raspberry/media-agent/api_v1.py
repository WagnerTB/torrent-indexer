#!/usr/bin/env python3
r"""BFF `/api/v1` do app da família.

Módulo separado do `media_agent.py` de propósito: sobe em listener próprio para
não arriscar as rotas legadas que o Homepage usa na `:8097`.

Decisões que este arquivo implementa (ver plans/PLANO_APP_NATIVO_JELLYFIN.md):

- D3: o Jellyfin é o IdP. O app manda o `AccessToken` e recebe um token de
       sessão próprio (HMAC), curto e renovável.
- D4: sessão do Seerr por pessoa. O cookie `connect.sid` é guardado **cifrado
       em repouso** e mapeado a `(user_id, device_id)`.
- D6: rotas de admin só existem no servidor subido com `public=False`, que deve
       ficar preso à LAN/Tailscale. No listener público elas respondem 404.
- D7: a senha nunca é persistida aqui; quem guarda é o Keystore do app.

Só stdlib, como o resto do media-agent.

Uso:
    V1_STATE_DIR=/state python3 api_v1.py \
        --host 127.0.0.1 --port 8091 \          # público (atrás do cloudflared)
        --admin-host <LAN_IP> --admin-port 8092

Testes:
    python3 -m unittest test_api_v1 -v

Rotas públicas:
    GET  /api/v1/status
    POST /api/v1/session          {access_token, device_id}
    POST /api/v1/session/seerr    {username, password, device_id}
    POST /api/v1/session/logout
    GET  /api/v1/me
    GET  /api/v1/requests
    POST /api/v1/requests         {media_type, media_id, seasons?}
    GET  /api/v1/tv/{tmdbId}      temporadas normalizadas + pack
    POST /api/v1/requests/retry   {key | tvdbId+season}
    POST /api/v1/requests/accept-single {key | tvdbId+season}
    POST /api/v1/requests/hide    {key}
    POST /api/v1/requests/profile {kind, id, profile: legendado|dublado}
         troca o perfil, cancela o download em andamento e busca de novo
    GET  /api/v1/notifications    ?limit=&unread=
    POST /api/v1/notifications/read     {id}
    POST /api/v1/notifications/read-all
    POST /api/v1/devices          {fcm_token, device_id?, platform?}
    DELETE /api/v1/devices/{deviceId}
    GET  /api/v1/search           ?q=&page=&language=
    GET  /api/v1/discover
    GET  /api/v1/house
    GET  /api/v1/services
    GET  /api/v1/pc
    POST /api/v1/pc/wake
    GET  /api/v1/pc/tools/access  se o usuário pode ver as Ferramentas da Casa
    POST /api/v1/pc/tools/{acao}  desligar|cancelar|iniciar-qwen|parar-qwen
    GET  /api/v1/subs/quota
    GET  /api/v1/subs/queue
    POST /api/v1/subs/sync       {item_id, media_source_id, subtitle_index}
    GET  /api/v1/subs/sync/{id}  status da sincronização automática
    GET  /api/v1/vps             estado do Jellyfin/VPS (nunca inicia)
    POST /api/v1/vps/wake        inicialização explícita do usuário

Rotas de admin (só no listener --admin):
    GET  /api/v1/admin/ping
    GET  /api/v1/admin/downloads  ?status=1
    GET  /api/v1/admin/tools-policy
    PUT  /api/v1/admin/tools-policy  {"allowed": ["<Jellyfin user Id>", ...]}

Erros: `{"code": "...", "message": "..."}`.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPConnection, HTTPSConnection
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from vps_controller import (
    VpsController,
    VpsControllerConfig,
    VpsControllerError,
    unavailable_payload,
)

VERSION = "0.1.0"
# Keyword TMDB usada pelo Seerr para marcar anime (ver PLANO_PACKS_TEMPORADA.md).
ANIME_KEYWORD_ID = 210024
JELLYFIN_HEADER = (
    'MediaBrowser Client="family-bff", Device="server", '
    'DeviceId="family-bff", Version="' + VERSION + '"'
)
MAX_BODY = 64 * 1024
SESSION_MARGIN = 300  # renova 5 min antes do cookie do Seerr morrer

log = logging.getLogger("api_v1")

# Gêneros do discover: (id TMDB para filme, id TMDB para série).
DISCOVER_GENRES = {
    "action": (28, 10759),
    "comedy": (35, 35),
    "drama": (18, 18),
    "scifi": (878, 10765),
    "animation": (16, 16),
    "horror": (27, None),
    "romance": (10749, 10749),
    "documentary": (99, 99),
    "mystery": (9648, 9648),
}

# Categorias de descoberta: filtros extras aplicados aos endpoints gerais
# (/discover/movies e /discover/tv). Gênero 18 (drama) e 16 (animação) são
# válidos tanto para filme quanto para série no TMDB.
DISCOVER_CATEGORIES = {
    "dorama": {"genre": 18, "language": "ko|zh"},  # sem ja: anime contaminava dorama
    "anime": {"genre": 16, "keywords": ANIME_KEYWORD_ID},
}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str = "", retry_after: float | None = None):
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message or code
        self.retry_after = retry_after


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def parse_json(text: str):
    try:
        return json.loads(text) if text else None
    except json.JSONDecodeError:
        return None


def to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalizar_origem(result):
    """Junta `originCountry` em texto quando o Seerr manda lista.

    O Seerr devolve `originCountry` como lista (ex.: ["KR"]) em séries e não
    manda o campo em filmes. O app espera texto, então qualquer resposta com
    itens do Seerr passa por aqui antes de sair: busca e descoberta.
    """
    if not isinstance(result, dict):
        return result
    origem = result.get("originCountry")
    if isinstance(origem, list):
        result["originCountry"] = ",".join(str(c) for c in origem if c)
    return result


# --------------------------------------------------------------------------
# Cifra do cookie em repouso (encrypt-then-MAC, stdlib)
# --------------------------------------------------------------------------
#
# Não é "criptografia caseira" no sentido de inventar primitiva: é HMAC-SHA256
# usado como PRF em modo contador para o keystream, com tag de integridade
# separada (MAC com chave derivada). O objetivo é só que um vazamento do
# arquivo de estado não entregue cookies de sessão do Seerr prontos para uso.
# Se um dia entrar `cryptography` no container, trocar por Fernet é trivial.

def _derive(master: bytes, label: bytes) -> bytes:
    return hmac.new(master, label, hashlib.sha256).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(
            key, b"ctr" + nonce + counter.to_bytes(4, "big"), hashlib.sha256
        ).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def load_or_create_key(path: str) -> bytes:
    """Lê (ou cria) uma chave de 32 bytes com permissão 0600."""
    if os.path.exists(path):
        with open(path, "rb") as handle:
            key = handle.read()
        if len(key) < 32:
            raise ValueError(f"chave curta demais em {path}")
        return key
    key = secrets.token_bytes(32)
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key)
    log.info("chave criada em %s", path)
    return key


class SecretBox:
    def __init__(self, master: bytes):
        if len(master) < 32:
            raise ValueError("chave mestra precisa de ao menos 32 bytes")
        self._enc = _derive(master, b"enc")
        self._mac = _derive(master, b"mac")

    @classmethod
    def load_or_create(cls, path: str) -> "SecretBox":
        return cls(load_or_create_key(path))

    def seal(self, data: bytes) -> bytes:
        nonce = secrets.token_bytes(16)
        stream = _keystream(self._enc, nonce, len(data))
        cipher = bytes(a ^ b for a, b in zip(data, stream))
        tag = hmac.new(self._mac, b"mac" + nonce + cipher, hashlib.sha256).digest()
        return nonce + cipher + tag

    def open(self, blob: bytes) -> bytes:
        if len(blob) < 16 + 32:
            raise ApiError(500, "corrupt_state", "blob cifrado truncado")
        nonce, cipher, tag = blob[:16], blob[16:-32], blob[-32:]
        expected = hmac.new(self._mac, b"mac" + nonce + cipher, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise ApiError(500, "corrupt_state", "tag de integridade inválida")
        stream = _keystream(self._enc, nonce, len(cipher))
        return bytes(a ^ b for a, b in zip(cipher, stream))


# --------------------------------------------------------------------------
# Cliente HTTP mínimo
# --------------------------------------------------------------------------

class HttpJson:
    def __init__(self, base_url: str, timeout: float = 10.0):
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"URL inválida: {base_url!r}")
        self.scheme = parts.scheme
        self.host = parts.hostname
        self.port = parts.port or (443 if parts.scheme == "https" else 80)
        self.prefix = (parts.path or "").rstrip("/")
        self.timeout = timeout

    def request(self, method: str, path: str, body=None, headers=None, timeout=None):
        hdrs = {"Accept": "application/json", "User-Agent": f"family-bff/{VERSION}"}
        hdrs.update(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"

        wait = timeout if timeout is not None else self.timeout
        if self.scheme == "https":
            conn = HTTPSConnection(self.host, self.port, timeout=wait)
        else:
            conn = HTTPConnection(self.host, self.port, timeout=wait)
        try:
            conn.request(method, self.prefix + path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, resp.getheaders(), raw.decode("utf-8", "replace")
        finally:
            conn.close()

    def json(self, method: str, path: str, body=None, headers=None, timeout=None):
        status, raw_headers, text = self.request(method, path, body, headers, timeout)
        return status, raw_headers, text, parse_json(text)


# --------------------------------------------------------------------------
# Cliente do PhoneBox (agent no PC, HTTPS com certificado auto-assinado)
# --------------------------------------------------------------------------

# Ações das "Ferramentas da Casa" (POST /api/aldebaran/{acao} no agent).
PHONEBOX_ACTIONS = ("desligar", "cancelar", "iniciar-qwen", "parar-qwen")


class PhoneBoxClient:
    """HTTPS para o PhoneBox fixando o fingerprint SHA-256 do cert (DER).

    O certificado do agent é auto-assinado, então não dá para validar por CA.
    Em vez disso o handshake usa verify_mode=CERT_NONE só para obter o cert
    apresentado, e a requisição SÓ é enviada se o hash do DER bater com o
    fingerprint configurado (hex, ':' opcional, maiúsculas/minúsculas ok).
    Token e fingerprint nunca entram em log nem em resposta.
    """

    def __init__(self, base_url: str, token: str = "", fingerprint: str = "", timeout: float = 8.0):
        self.base_url = (base_url or "").strip()
        self.token = (token or "").strip()
        self.fingerprint = (fingerprint or "").strip().lower().replace(":", "")
        self.timeout = timeout

    def configured(self) -> bool:
        return bool(self.base_url and self.token and self.fingerprint)

    @staticmethod
    def _pinned_context() -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def request(self, method: str, path: str, body=None, timeout=None):
        if not self.configured():
            raise ApiError(
                503, "phonebox_not_configured",
                "PhoneBox não configurado no servidor.",
            )
        parts = urlsplit(self.base_url)
        if parts.scheme != "https" or not parts.hostname:
            raise ApiError(
                503, "phonebox_not_configured",
                "PHONEBOX_URL precisa ser uma URL https://.",
            )
        host = parts.hostname
        port = parts.port or 443
        prefix = (parts.path or "").rstrip("/")
        wait = timeout if timeout is not None else self.timeout

        headers = {
            "Accept": "application/json",
            "User-Agent": f"family-bff/{VERSION}",
            "Authorization": f"Bearer {self.token}",
        }
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"

        conn = HTTPSConnection(host, port, timeout=wait, context=self._pinned_context())
        try:
            conn.connect()
            try:
                der = conn.sock.getpeercert(binary_form=True) if conn.sock else None
            except (AttributeError, ValueError):
                der = None
            seen = hashlib.sha256(der).hexdigest() if der else ""
            if not seen or not hmac.compare_digest(
                seen.encode(), self.fingerprint.encode("utf-8", "replace")
            ):
                log.warning("phonebox: certificado não confere com o fingerprint fixado")
                raise ApiError(
                    503, "phonebox_cert_mismatch",
                    "O certificado do PhoneBox não confere com o fixado.",
                )
            conn.request(method, prefix + path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, raw.decode("utf-8", "replace")
        finally:
            conn.close()


def probe_http(base_url: str, path: str = "/", timeout: float = 2.0) -> dict:
    """Testa se um serviço responde. Qualquer resposta HTTP conta como "no ar"."""
    started = time.time()
    try:
        client = HttpJson(base_url, timeout=timeout)
        status, _, _ = client.request("GET", path, timeout=timeout)
        return {
            "ok": True,
            "http_code": status,
            "latency_ms": int((time.time() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - health check nunca deve lançar
        return {
            "ok": False,
            "error": str(exc)[:120],
            "latency_ms": int((time.time() - started) * 1000),
        }


# --------------------------------------------------------------------------
# Jellyfin
# --------------------------------------------------------------------------

class JellyfinClient:
    def __init__(self, base_url: str, timeout: float = 8.0):
        self.http = HttpJson(base_url, timeout)

    def authenticate(self, username: str, password: str):
        status, _, text, data = self.http.json(
            "POST",
            "/Users/AuthenticateByName",
            body={"Username": username, "Pw": password},
            headers={"Authorization": JELLYFIN_HEADER},
        )
        if status in (401, 403):
            raise ApiError(401, "invalid_credentials", "usuário ou senha inválidos")
        if status != 200 or not isinstance(data, dict):
            raise ApiError(502, "jellyfin_unavailable", f"Jellyfin respondeu {status}")
        token = data.get("AccessToken")
        if not token:
            raise ApiError(502, "jellyfin_unavailable", "login sem AccessToken")
        return str(token), data.get("User") or {}

    def me(self, token: str):
        status, _, text, data = self.http.json(
            "GET",
            "/Users/Me",
            headers={"Authorization": JELLYFIN_HEADER + f', Token="{token}"'},
        )
        if status in (401, 403):
            raise ApiError(401, "invalid_token", "token do Jellyfin inválido")
        if status != 200 or not isinstance(data, dict):
            raise ApiError(502, "jellyfin_unavailable", f"Jellyfin respondeu {status}")
        return data

    def api(self, method: str, path: str, api_key: str, body=None, timeout=None):
        """Chamada server-side usando uma API key (nunca exposta ao app)."""
        return self.http.json(
            method,
            path,
            body=body,
            headers={"Authorization": JELLYFIN_HEADER + f', Token="{api_key}"'},
            timeout=timeout,
        )


class AuthCache:
    """Valida tokens no Jellyfin com cache positivo e negativo.

    Sem isso, cada request do app viraria uma chamada no Pi. O cache negativo
    evita que um token revogado fique batendo no servidor.
    """

    def __init__(self, client: JellyfinClient, ttl: float = 300, negative_ttl: float = 30):
        self.client = client
        self.ttl = ttl
        self.negative_ttl = negative_ttl
        self.calls = 0
        self._cache: dict[str, tuple[float, dict | None]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def resolve(self, token: str):
        if not token:
            raise ApiError(401, "unauthorized", "token ausente")
        key = self._key(token)
        now = time.time()
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > now:
                if hit[1] is None:
                    raise ApiError(401, "invalid_token", "token do Jellyfin inválido")
                return hit[1]

        self.calls += 1
        try:
            user = self.client.me(token)
        except ApiError as exc:
            if exc.code == "invalid_token":
                with self._lock:
                    self._cache[key] = (now + self.negative_ttl, None)
            raise
        with self._lock:
            self._cache[key] = (now + self.ttl, user)
        return user

    def forget(self, token: str) -> None:
        with self._lock:
            self._cache.pop(self._key(token), None)


# --------------------------------------------------------------------------
# Seerr
# --------------------------------------------------------------------------

def cookie_from_headers(raw_headers, name: str = "connect.sid"):
    for header, value in raw_headers:
        if header.lower() != "set-cookie":
            continue
        jar = SimpleCookie()
        try:
            jar.load(value)
        except Exception:
            continue
        if name in jar:
            morsel = jar[name]
            attrs = {
                key: val for key, val in morsel.items() if val not in ("", None)
            }
            return morsel.value, attrs
    return None, {}


def cookie_expiry(attrs: dict, default_ttl: float = 30 * 86400) -> float:
    now = time.time()
    if "max-age" in attrs:
        try:
            return now + int(attrs["max-age"])
        except (TypeError, ValueError):
            pass
    if "expires" in attrs:
        try:
            parsed = parsedate_to_datetime(str(attrs["expires"]))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (TypeError, ValueError):
            pass
    return now + default_ttl


class SeerrClient:
    def __init__(self, base_url: str, timeout: float = 12.0):
        self.http = HttpJson(base_url, timeout)

    def login(self, username: str, password: str):
        status, raw_headers, text, data = self.http.json(
            "POST", "/api/v1/auth/jellyfin", body={"username": username, "password": password}
        )
        if status in (401, 403):
            raise ApiError(401, "seerr_invalid_credentials", "Seerr recusou as credenciais")
        if status not in (200, 201):
            raise ApiError(502, "seerr_unavailable", f"Seerr respondeu {status}")

        cookie, attrs = cookie_from_headers(raw_headers)
        if not cookie:
            raise ApiError(502, "seerr_no_cookie", "login aceito sem cookie connect.sid")
        expires = cookie_expiry(attrs) - SESSION_MARGIN
        return cookie, expires, (data or {})

    def call(self, cookie: str, method: str, path: str, body=None, timeout=None):
        status, _, text, data = self.http.json(
            method, path, body=body,
            headers={"Cookie": f"connect.sid={cookie}"},
            timeout=timeout,
        )
        return status, text, data


class MediaAgentClient:
    """Leitura do media-agent legado (Casa, Legendas e Downloads).

    O BFF fala com a `:8097` por localhost; as chaves dos *arr e a conta da
    OpenSubtitles continuam lá. Aqui só passa o recorte que o app precisa.
    """

    def __init__(self, base_url: str, timeout: float = 10.0):
        self.http = HttpJson(base_url, timeout)

    def get(self, path: str, timeout: float | None = None):
        try:
            status, _, text, data = self.http.json("GET", path, timeout=timeout)
        except OSError as exc:
            raise ApiError(
                503, "media_agent_unavailable", f"media-agent inacessível: {exc}"
            ) from None
        if status != 200 or data is None:
            raise ApiError(
                503, "media_agent_unavailable", f"media-agent respondeu {status}"
            )
        return data

    def post(self, path: str, body=None, timeout: float | None = None):
        try:
            status, _, text, data = self.http.json(
                "POST", path, body=body, timeout=timeout
            )
        except OSError as exc:
            raise ApiError(
                503, "media_agent_unavailable", f"media-agent inacessível: {exc}"
            ) from None
        if status != 200 or data is None:
            raise ApiError(
                503, "media_agent_unavailable", f"media-agent respondeu {status}"
            )
        return data

    def delete(self, path: str, timeout: float | None = None):
        try:
            status, _, text, data = self.http.json("DELETE", path, timeout=timeout)
        except OSError as exc:
            raise ApiError(
                503, "media_agent_unavailable", f"media-agent inacessível: {exc}"
            ) from None
        if status != 200 or data is None:
            raise ApiError(
                503, "media_agent_unavailable", f"media-agent respondeu {status}"
            )
        return data


class RateLimiter:
    """Janela deslizante simples, por chave (IP + bucket)."""

    def __init__(self, limit: int, window: float = 60.0):
        self.limit = limit
        self.window = window
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str):
        now = time.time()
        with self._lock:
            hits = [t for t in self._hits.get(key, ()) if now - t < self.window]
            if len(hits) >= self.limit:
                retry = self.window - (now - hits[0]) if hits else self.window
                self._hits[key] = hits
                return False, max(retry, 1.0)
            hits.append(now)
            self._hits[key] = hits
            if len(self._hits) > 2048:
                self._hits = {
                    k: v for k, v in self._hits.items()
                    if v and now - v[-1] < self.window
                }
            return True, 0.0


# --------------------------------------------------------------------------
# Store das sessões do Seerr
# --------------------------------------------------------------------------

class SessionStore:
    """Mantém `(user_id, device_id) -> cookie do Seerr`, cifrado em disco."""

    def __init__(self, path: str, box: SecretBox):
        self.path = path
        self.box = box
        self._lock = threading.Lock()
        self._sessions: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
            self._sessions = dict(data.get("sessions") or {})
        except (OSError, json.JSONDecodeError, AttributeError) as exc:
            log.warning("estado ilegível em %s: %s", self.path, exc)
            self._sessions = {}

    def _save(self) -> None:
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp"
        payload = {"version": 1, "sessions": self._sessions}
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, self.path)

    @staticmethod
    def _key(user_id: str, device_id: str) -> str:
        return f"{user_id}:{device_id}"

    def _evict(self, now: float) -> None:
        expired = [
            key for key, value in self._sessions.items()
            if float(value.get("expires_at", 0)) <= now
        ]
        for key in expired:
            self._sessions.pop(key, None)

    def put(self, user_id: str, device_id: str, cookie: str, expires_at: float) -> None:
        with self._lock:
            self._evict(time.time())
            self._sessions[self._key(user_id, device_id)] = {
                "user_id": user_id,
                "device_id": device_id,
                "cookie": base64.b64encode(self.box.seal(cookie.encode())).decode(),
                "expires_at": expires_at,
                "linked_at": time.time(),
            }
            self._save()

    def get(self, user_id: str, device_id: str):
        with self._lock:
            self._evict(time.time())
            entry = self._sessions.get(self._key(user_id, device_id))
            if not entry:
                return None
            cookie = self.box.open(base64.b64decode(entry["cookie"])).decode()
            return cookie, float(entry["expires_at"])

    def describe(self, user_id: str, device_id: str):
        with self._lock:
            self._evict(time.time())
            entry = self._sessions.get(self._key(user_id, device_id))
            if not entry:
                return None
            return {
                "linked_at": iso(float(entry.get("linked_at", 0))),
                "expires_at": iso(float(entry.get("expires_at", 0))),
            }

    def delete(self, user_id: str, device_id: str) -> bool:
        with self._lock:
            removed = self._sessions.pop(self._key(user_id, device_id), None) is not None
            if removed:
                self._save()
            return removed


# --------------------------------------------------------------------------
# Token de sessão do BFF
# --------------------------------------------------------------------------

def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64url(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


class TokenSigner:
    def __init__(self, key: bytes, ttl: float = 3600):
        self.key = key
        self.ttl = ttl

    def issue(self, user_id: str, name: str, device_id: str, is_admin: bool, now: float | None = None):
        issued = int(now if now is not None else time.time())
        payload = {
            "sub": user_id,
            "name": name,
            "dev": device_id,
            "adm": bool(is_admin),
            "iat": issued,
            "exp": issued + int(self.ttl),
        }
        body = b64url(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())
        sig = b64url(hmac.new(self.key, body.encode(), hashlib.sha256).digest())
        return f"{body}.{sig}", payload["exp"]

    def verify(self, token: str, max_expired: float = 0):
        try:
            body, sig = token.rsplit(".", 1)
        except ValueError:
            raise ApiError(401, "invalid_session", "token malformado") from None
        expected = b64url(hmac.new(self.key, body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            raise ApiError(401, "invalid_session", "assinatura inválida")
        try:
            payload = json.loads(unb64url(body))
        except (ValueError, json.JSONDecodeError):
            raise ApiError(401, "invalid_session", "payload inválido") from None
        # `max_expired` só é usado pelas rotas de VPS: o app precisa consultar e
        # acordar o servidor mesmo quando o Jellyfin (IdP) está desligado e o
        # token do BFF já venceu. A assinatura continua sendo validada.
        if int(payload.get("exp", 0)) <= time.time() - max(0, max_expired):
            raise ApiError(401, "session_expired", "sessão expirada")
        return payload


# --------------------------------------------------------------------------
# Configuração e serviços
# --------------------------------------------------------------------------

@dataclass
class Config:
    jellyfin_url: str
    seerr_url: str
    state_dir: str
    token_ttl: float = 3600
    jellyfin_cache_ttl: float = 300
    negative_cache_ttl: float = 30
    timeout: float = 10.0
    allowed_networks: tuple = field(default_factory=tuple)
    media_agent_url: str = "http://127.0.0.1:8097"
    gaming_url: str = "http://127.0.0.1:8100"
    radarr_url: str = "http://127.0.0.1:7878"
    sonarr_url: str = "http://127.0.0.1:8989"
    bazarr_url: str = "http://127.0.0.1:6767"
    prowlarr_url: str = "http://127.0.0.1:9696"
    qbittorrent_url: str = "http://127.0.0.1:8082"
    rate_limit_session: int = 20
    rate_limit_default: int = 240
    vps_token_grace: int = 30 * 86400
    vps_controller: VpsControllerConfig | None = None
    jellyfin_api_key: str = ""
    jellyfin_api_key_file: str = "/seerr/settings.json"
    subs_sync_enabled: bool = True
    subs_sync_timeout: float = 900.0
    subs_sync_max_offset: int = 300
    subs_sync_max_jobs: int = 2
    subs_sync_allowed_roots: tuple = ("/media",)
    # PhoneBox (agent no PC) para as "Ferramentas da Casa". Vazios = desligado.
    phonebox_url: str = ""
    phonebox_webhook_token: str = ""
    phonebox_cert_fingerprint: str = ""
    tools_policy_file: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        networks = []
        for item in os.getenv(
            "ALLOWED_NETWORKS", "127.0.0.0/8,::1/128,192.168.0.0/16,100.64.0.0/10"
        ).split(","):
            item = item.strip()
            if item:
                networks.append(ipaddress.ip_network(item))
        return cls(
            jellyfin_url=os.getenv("JELLYFIN_URL", "http://127.0.0.1:8096"),
            seerr_url=os.getenv("SEERR_URL", "http://127.0.0.1:5055"),
            state_dir=os.getenv("V1_STATE_DIR", os.getenv("STATE_DIR", "/state")),
            token_ttl=float(os.getenv("V1_TOKEN_TTL", "3600")),
            jellyfin_cache_ttl=float(os.getenv("V1_CACHE_TTL", "300")),
            negative_cache_ttl=float(os.getenv("V1_NEGATIVE_TTL", "30")),
            timeout=float(os.getenv("V1_TIMEOUT", "10")),
            allowed_networks=tuple(networks),
            media_agent_url=os.getenv("MEDIA_AGENT_URL", "http://127.0.0.1:8097"),
            gaming_url=os.getenv("GAMING_URL", "http://127.0.0.1:8100"),
            radarr_url=os.getenv("RADARR_URL", "http://127.0.0.1:7878"),
            sonarr_url=os.getenv("SONARR_URL", "http://127.0.0.1:8989"),
            bazarr_url=os.getenv("BAZARR_URL", "http://127.0.0.1:6767"),
            prowlarr_url=os.getenv("PROWLARR_URL", "http://127.0.0.1:9696"),
            qbittorrent_url=os.getenv("QBITTORRENT_URL", "http://127.0.0.1:8082"),
            rate_limit_session=int(os.getenv("V1_RATE_SESSION", "20")),
            rate_limit_default=int(os.getenv("V1_RATE_DEFAULT", "240")),
            vps_token_grace=int(os.getenv("V1_VPS_TOKEN_GRACE", str(30 * 86400))),
            vps_controller=VpsControllerConfig.from_env(),
            jellyfin_api_key=os.getenv("JELLYFIN_API_KEY", "").strip(),
            jellyfin_api_key_file=os.getenv(
                "JELLYFIN_API_KEY_FILE", "/seerr/settings.json"
            ).strip(),
            subs_sync_enabled=os.getenv("SUBS_SYNC_ENABLED", "1").strip().lower()
            not in ("0", "false", "no", "off"),
            subs_sync_timeout=float(os.getenv("SUBS_SYNC_TIMEOUT", "900")),
            subs_sync_max_offset=int(os.getenv("SUBS_SYNC_MAX_OFFSET", "300")),
            subs_sync_max_jobs=int(os.getenv("SUBS_SYNC_MAX_JOBS", "2")),
            subs_sync_allowed_roots=tuple(
                item.strip()
                for item in os.getenv("SUBS_SYNC_ROOTS", "/media").split(",")
                if item.strip()
            ),
            phonebox_url=os.getenv("PHONEBOX_URL", "").strip(),
            phonebox_webhook_token=os.getenv("PHONEBOX_WEBHOOK_TOKEN", "").strip(),
            phonebox_cert_fingerprint=os.getenv("PHONEBOX_CERT_FINGERPRINT", "").strip(),
            tools_policy_file=os.getenv("TOOLS_POLICY_FILE", "").strip(),
        )


# Identificador usado na política das Ferramentas da Casa: o `sub` do token,
# que é o Id do usuário no Jellyfin (estável mesmo se o nome mudar). O arquivo
# fica em <state_dir>/tools_policy.json como {"allowed": ["<id>", ...]}.
_TOOLS_ID_RE = re.compile(r"^[A-Za-z0-9._@-]{1,128}$")


def tools_policy_path(cfg: Config) -> str:
    if cfg.tools_policy_file:
        return cfg.tools_policy_file
    return os.path.join(cfg.state_dir, "tools_policy.json")


def load_tools_policy(cfg: Config) -> list:
    """Lê a lista de permitidos; arquivo ausente ou ilegível = lista vazia."""
    path = tools_policy_path(cfg)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("tools_policy ilegível em %s: %s", path, exc)
        return []
    allowed = data.get("allowed") if isinstance(data, dict) else None
    if not isinstance(allowed, list):
        return []
    return [item.strip() for item in allowed if isinstance(item, str) and item.strip()]


def save_tools_policy(cfg: Config, allowed: list) -> None:
    os.makedirs(cfg.state_dir, exist_ok=True)
    path = tools_policy_path(cfg)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump({"allowed": allowed}, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


class Services:
    def __init__(self, cfg: Config):
        os.makedirs(cfg.state_dir, exist_ok=True)
        self.cfg = cfg
        self.jellyfin = JellyfinClient(cfg.jellyfin_url, cfg.timeout)
        self.auth = AuthCache(
            self.jellyfin, cfg.jellyfin_cache_ttl, cfg.negative_cache_ttl
        )
        self.seerr = SeerrClient(cfg.seerr_url, cfg.timeout)
        self.media_agent = MediaAgentClient(cfg.media_agent_url, cfg.timeout)
        self.limiters = {
            "session": RateLimiter(cfg.rate_limit_session),
            "default": RateLimiter(cfg.rate_limit_default),
        }
        self.box = SecretBox.load_or_create(os.path.join(cfg.state_dir, "v1.key"))
        self.store = SessionStore(os.path.join(cfg.state_dir, "v1_sessions.json"), self.box)
        self.signer = TokenSigner(
            load_or_create_key(os.path.join(cfg.state_dir, "v1.token.key")),
            cfg.token_ttl,
        )
        self.vps = VpsController(cfg.vps_controller) if cfg.vps_controller else None
        self.subtitle_sync = SubtitleSyncService(cfg, self.jellyfin)
        self.phonebox = PhoneBoxClient(
            cfg.phonebox_url,
            cfg.phonebox_webhook_token,
            cfg.phonebox_cert_fingerprint,
            timeout=cfg.timeout,
        )


# --------------------------------------------------------------------------
# Sincronização automática de legendas (ffsubsync)
# --------------------------------------------------------------------------

class SyncFailure(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def load_jellyfin_api_key(cfg: Config) -> str:
    """Lê a API key do Jellyfin (env ou config do Jellyseerr, já montada no BFF)."""
    if cfg.jellyfin_api_key:
        return cfg.jellyfin_api_key
    try:
        with open(cfg.jellyfin_api_key_file, encoding="utf-8") as handle:
            settings = json.load(handle)
    except Exception:
        raise SyncFailure(
            "jellyfin_key_missing",
            "A chave do Jellyfin não está configurada no servidor.",
        ) from None
    key = str(((settings.get("jellyfin") or {}).get("apiKey") or "")).strip()
    if not key:
        raise SyncFailure(
            "jellyfin_key_missing",
            "A chave do Jellyfin não está configurada no servidor.",
        )
    return key


def _sync_headers(api_key: str) -> dict:
    return {"Authorization": JELLYFIN_HEADER + f', Token="{api_key}"'}


def _safe_media_path(path: str, roots) -> str:
    if not path:
        raise SyncFailure("media_not_found", "Arquivo de mídia não encontrado.")
    real = os.path.realpath(path)
    for root in roots or ("/media",):
        root_real = os.path.realpath(root)
        try:
            if os.path.commonpath([real, root_real]) == root_real:
                break
        except ValueError:
            continue
    else:
        raise SyncFailure("media_not_found", "Arquivo fora da pasta de mídia.")
    if not os.path.isfile(real):
        raise SyncFailure("media_not_found", "Arquivo de mídia não encontrado.")
    return real


@dataclass
class SyncTarget:
    video: str
    subtitle: str | None
    embedded_index: int | None
    language: str | None
    label: str | None
    extension: str


_IMAGE_SUBTITLE_CODECS = {
    "pgs", "pgssub", "hdmv_pgs_subtitle", "dvdsub", "vobsub",
    "dvb_subtitle", "xsub", "dvbsub",
}
_TEXT_SUBTITLE_CODECS = {
    "subrip", "srt", "ass", "ssa", "webvtt", "vtt", "mov_text", "text",
    "ttml", "sami", "microdvd", "mpl2", "realtext", "subviewer",
    "subviewer1", "vplayer",
}
_SYNC_EXTERNAL_EXTENSIONS = {".srt", ".ass", ".ssa"}
_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z]{2,4})?$")


def _safe_language(value) -> str:
    language = str(value or "").strip().replace("_", "-")
    return language if _LANGUAGE_RE.match(language) else "und"


def _sidecar_path(video: str, language) -> str:
    base, _ = os.path.splitext(video)
    return f"{base}.{_safe_language(language)}.srt"


def resolve_sync_targets(
    client: JellyfinClient,
    api_key: str,
    item_id: str,
    media_source_id: str | None,
    subtitle_index: int,
    roots,
) -> SyncTarget:
    """Localiza o vídeo e a legenda (externa ou embutida) no Jellyfin."""
    query = (
        "/Items?Ids=" + quote(item_id, safe="")
        + "&Fields=Path,MediaSources,MediaStreams&Limit=1"
    )
    status, _, _, data = client.api("GET", query, api_key)
    if status != 200 or not isinstance(data, dict):
        raise SyncFailure(
            "jellyfin_unavailable",
            "Não foi possível consultar o item no Jellyfin.",
        )
    items = data.get("Items") or []
    if not items:
        raise SyncFailure("item_not_found", "Item não encontrado no Jellyfin.")
    item = items[0] if isinstance(items[0], dict) else {}
    sources = [s for s in (item.get("MediaSources") or []) if isinstance(s, dict)]
    source = None
    if media_source_id:
        source = next(
            (s for s in sources if str(s.get("Id") or "") == media_source_id),
            None,
        )
    if source is None:
        source = sources[0] if sources else None
    if not source:
        raise SyncFailure("media_not_found", "Fonte de vídeo indisponível.")

    video = _safe_media_path(str(source.get("Path") or ""), roots)
    streams = [s for s in (source.get("MediaStreams") or []) if isinstance(s, dict)]
    stream = next(
        (
            s for s in streams
            if s.get("Type") == "Subtitle" and to_int(s.get("Index")) == subtitle_index
        ),
        None,
    )
    if stream is None:
        raise SyncFailure("subtitle_not_found", "Faixa de legenda não encontrada.")

    language = stream.get("Language")
    label = stream.get("DisplayTitle")
    if bool(stream.get("IsExternal")) and stream.get("Path"):
        subtitle = _safe_media_path(str(stream.get("Path") or ""), roots)
        extension = os.path.splitext(subtitle)[1].lower()
        if extension not in _SYNC_EXTERNAL_EXTENSIONS:
            raise SyncFailure(
                "subtitle_format",
                "A sincronização automática aceita legendas .srt, .ass ou .ssa.",
            )
        return SyncTarget(video, subtitle, None, language, label, extension)

    # Legenda embutida: precisa ser texto (imagem não dá para converter em SRT).
    codec = str(stream.get("Codec") or "").strip().lower()
    if codec in _IMAGE_SUBTITLE_CODECS:
        raise SyncFailure(
            "subtitle_image",
            "Esta legenda é uma imagem (PGS/DVD). Use o ajuste manual.",
        )
    if codec and codec not in _TEXT_SUBTITLE_CODECS:
        raise SyncFailure(
            "subtitle_format",
            "Esta faixa embutida não é uma legenda de texto compatível.",
        )
    embedded_index = to_int(stream.get("Index"))
    if embedded_index is None:
        raise SyncFailure("subtitle_not_found", "Faixa de legenda inválida.")
    return SyncTarget(video, None, embedded_index, language, label, ".srt")


def extract_embedded_subtitle(video_path: str, stream_index: int, output_path: str) -> None:
    """Extrai uma faixa de legenda embutida do MKV para SRT via ffmpeg."""
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-i", video_path,
        "-map", f"0:{stream_index}",
        "-c:s", "srt",
        output_path,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except FileNotFoundError:
        raise SyncFailure(
            "sync_unavailable",
            "O ffmpeg não está instalado no servidor.",
        ) from None
    except subprocess.TimeoutExpired:
        raise SyncFailure(
            "subtitle_extract_failed",
            "A extração da legenda demorou demais.",
        ) from None
    if result.returncode != 0:
        tail = (result.stderr or "").strip().splitlines()[-2:]
        log.warning("ffmpeg extração rc=%s: %s", result.returncode, " | ".join(tail)[:400])
        raise SyncFailure(
            "subtitle_extract_failed",
            "Não foi possível extrair esta legenda embutida.",
        )
    if not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
        raise SyncFailure(
            "subtitle_extract_failed",
            "A legenda embutida saiu vazia.",
        )


_TIMESTAMP_RE = re.compile(r"(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})")


def _first_cue_start_ms(path: str) -> int | None:
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as handle:
            for line in handle:
                if "-->" not in line:
                    continue
                match = _TIMESTAMP_RE.search(line)
                if not match:
                    continue
                hours, minutes, seconds, millis = match.groups()
                return (
                    (int(hours) * 3600 + int(minutes) * 60 + int(seconds)) * 1000
                    + int(millis.ljust(3, "0")[:3])
                )
    except OSError:
        return None
    return None


def _format_offset(offset_ms: int) -> str:
    return f"{offset_ms / 1000.0:+.1f} s".replace(".", ",")


_OFFSET_RE = re.compile(r"offset seconds:\s*(-?\d+(?:\.\d+)?)")


def _offset_from_log(text: str) -> int | None:
    match = _OFFSET_RE.search(text or "")
    if not match:
        return None
    return int(round(float(match.group(1)) * 1000))


def run_ffsubsync(
    video_path: str,
    subtitle_path: str,
    output_path: str,
    timeout: float,
    max_offset: int,
) -> tuple[float, str]:
    """Roda o ffsubsync com timeout e mata o ffmpeg filho se necessário."""
    cmd = [
        "ffsubsync",
        video_path,
        "-i",
        subtitle_path,
        "-o",
        output_path,
        "--max-offset-seconds",
        str(max_offset),
        "--skip-sync-on-low-quality",
        "--quality-max-offset-seconds",
        str(max_offset),
    ]
    env = dict(os.environ)
    env.update({"NO_COLOR": "1", "TERM": "dumb", "PYTHONUNBUFFERED": "1"})
    started = time.time()
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            start_new_session=True,
        )
    except FileNotFoundError:
        raise SyncFailure(
            "sync_unavailable",
            "O ffsubsync não está instalado no servidor.",
        ) from None

    try:
        saida, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()
        proc.communicate()
        raise SyncFailure(
            "sync_timeout",
            "A sincronização demorou demais e foi cancelada.",
        ) from None

    if proc.returncode != 0:
        tail = " | ".join((saida or "").strip().splitlines()[-2:])
        log.warning("ffsubsync rc=%s: %s", proc.returncode, tail[:400])
        raise SyncFailure(
            "sync_failed",
            "Não foi possível sincronizar esta legenda.",
        )
    if not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
        raise SyncFailure(
            "sync_low_confidence",
            "O alinhamento não foi confiável; a legenda não foi alterada.",
        )
    return round(time.time() - started, 1), (saida or "")


def refresh_jellyfin_item(
    client: JellyfinClient,
    api_key: str,
    item_id: str,
    video_path: str,
) -> bool:
    """Avisa o Jellyfin que o arquivo mudou (melhor esforço)."""
    headers = _sync_headers(api_key)
    ok = False
    try:
        status, _, _ = client.http.request(
            "POST",
            "/Library/Media/Updated",
            body={"Updates": [{"Path": video_path, "UpdateType": "Modified"}]},
            headers=headers,
            timeout=15,
        )
        ok = status in (200, 204)
    except Exception as exc:  # noqa: BLE001 - refresh nunca derruba o sync
        log.warning("jellyfin media updated falhou: %s", exc)
    try:
        item_path = quote(item_id, safe="")
        status, _, _ = client.http.request(
            "POST",
            f"/Items/{item_path}/Refresh?MetadataRefreshMode=ValidationOnly"
            "&ImageRefreshMode=None",
            headers=headers,
            timeout=15,
        )
        ok = ok or status in (200, 204)
    except Exception as exc:  # noqa: BLE001
        log.warning("jellyfin refresh do item falhou: %s", exc)
    return ok


class SubtitleSyncService:
    """Fila simples em memória (o BFF é ThreadingHTTPServer, um processo só).

    Um worker por vez para não sobrecarregar o Pi; o app acompanha por polling.
    """

    JOB_TTL = 3600.0

    def __init__(self, cfg: Config, jellyfin: JellyfinClient):
        self.cfg = cfg
        self.jellyfin = jellyfin
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._jobs: dict[str, dict] = {}
        self._pending: list[str] = []
        self._thread: threading.Thread | None = None

    # ---- API interna -----------------------------------------------------

    def _start_worker(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._loop,
                name="subtitle-sync",
                daemon=True,
            )
            self._thread.start()

    def _prune(self) -> None:
        now = time.time()
        for job_id, job in list(self._jobs.items()):
            finished = job.get("finished_at")
            if finished and now - finished > self.JOB_TTL:
                self._jobs.pop(job_id, None)

    def _update(self, job: dict, **fields) -> None:
        with self._lock:
            job.update(fields)

    def submit(
        self,
        owner: str,
        item_id: str,
        media_source_id: str | None,
        subtitle_index: int,
    ) -> dict:
        if not self.cfg.subs_sync_enabled:
            raise ApiError(
                503,
                "sync_disabled",
                "A sincronização automática está desativada.",
            )
        with self._lock:
            self._prune()
            for job in self._jobs.values():
                if (
                    job["status"] in ("queued", "running")
                    and job["item_id"] == item_id
                    and job.get("media_source_id") == media_source_id
                    and job["subtitle_index"] == subtitle_index
                ):
                    if job.get("owner") == owner:
                        return dict(job)
                    raise ApiError(
                        429,
                        "sync_busy",
                        "Já existe uma sincronização em andamento para esta legenda.",
                    )
            ativos = sum(
                1 for job in self._jobs.values()
                if job["status"] in ("queued", "running")
            )
            if ativos >= max(1, self.cfg.subs_sync_max_jobs):
                raise ApiError(
                    429,
                    "sync_busy",
                    "Já existe uma sincronização em andamento. "
                    "Tente de novo em alguns minutos.",
                )
            job = {
                "id": secrets.token_hex(8),
                "owner": owner,
                "item_id": item_id,
                "media_source_id": media_source_id,
                "subtitle_index": subtitle_index,
                "status": "queued",
                "message": "Na fila…",
                "code": None,
                "offset_ms": None,
                "created_at": time.time(),
                "started_at": None,
                "finished_at": None,
            }
            self._jobs[job["id"]] = job
            self._pending.append(job["id"])
            self._cond.notify()
        self._start_worker()
        return dict(job)

    def get(self, job_id: str, owner: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.get("owner") != owner:
                return None
            return dict(job)

    def public(self, job: dict) -> dict:
        started = job.get("started_at")
        finished = job.get("finished_at")
        elapsed = None
        if started:
            elapsed = round((finished or time.time()) - started, 1)
        return {
            "job_id": job["id"],
            "status": job["status"],
            "message": job.get("message"),
            "code": job.get("code"),
            "offset_ms": job.get("offset_ms"),
            "elapsed_seconds": elapsed,
            "external_created": bool(job.get("external_created")),
            "language": job.get("language"),
        }

    # ---- worker ----------------------------------------------------------

    def _loop(self) -> None:
        while True:
            with self._cond:
                while not self._pending:
                    self._cond.wait(timeout=60)
                job_id = self._pending.pop(0)
                job = self._jobs.get(job_id)
                if job is None:
                    continue
                job["status"] = "running"
                job["started_at"] = time.time()
                job["message"] = "Preparando sincronização…"

            try:
                self._execute(job)
            except SyncFailure as exc:
                self._update(
                    job,
                    status="error",
                    code=exc.code,
                    message=exc.message,
                    finished_at=time.time(),
                )
            except Exception:  # noqa: BLE001 - nunca mata o worker
                log.exception("falha inesperada no sync de legendas")
                self._update(
                    job,
                    status="error",
                    code="internal_error",
                    message="Erro interno ao sincronizar a legenda.",
                    finished_at=time.time(),
                )

    def _execute(self, job: dict) -> None:
        api_key = load_jellyfin_api_key(self.cfg)
        self._update(job, message="Consultando o Jellyfin…")
        target = resolve_sync_targets(
            self.jellyfin,
            api_key,
            job["item_id"],
            job.get("media_source_id"),
            int(job["subtitle_index"]),
            self.cfg.subs_sync_allowed_roots,
        )

        video = target.video
        extracted = None
        external_created = False
        backup = None
        offset_ms = 0
        temp_output = None

        if target.embedded_index is not None:
            self._update(job, message="Extraindo a legenda embutida…")
            extracted = os.path.join(
                tempfile.gettempdir(), f"subsync-{job['id']}.srt"
            )
            try:
                extract_embedded_subtitle(video, target.embedded_index, extracted)
            except Exception:
                try:
                    os.remove(extracted)
                except FileNotFoundError:
                    pass
                raise
            source_subtitle = extracted
            temp_output = _sidecar_path(video, target.language)
            if os.path.exists(temp_output):
                try:
                    os.remove(extracted)
                except FileNotFoundError:
                    pass
                raise SyncFailure(
                    "subtitle_exists",
                    "Já existe uma legenda externa para este idioma. "
                    "Sincronize essa faixa externa.",
                )
            original_start = None
        else:
            source_subtitle = target.subtitle
            original_start = (
                _first_cue_start_ms(source_subtitle)
                if target.extension == ".srt"
                else None
            )
            temp_output = (
                source_subtitle + f".sync-{job['id']}.tmp{target.extension}"
            )

        self._update(job, message="Analisando o áudio do vídeo…")
        try:
            elapsed, log_text = run_ffsubsync(
                video,
                source_subtitle,
                temp_output,
                self.cfg.subs_sync_timeout,
                self.cfg.subs_sync_max_offset,
            )
            offset_ms = _offset_from_log(log_text)
            if offset_ms is None:
                new_start = (
                    _first_cue_start_ms(temp_output)
                    if target.extension == ".srt"
                    else None
                )
                if original_start is not None and new_start is not None:
                    offset_ms = new_start - original_start
                else:
                    offset_ms = 0

            if target.embedded_index is not None:
                external_created = True
            else:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                backup = f"{source_subtitle}.bak.sync.{stamp}-{job['id'][:6]}"
                shutil.copy2(source_subtitle, backup)
                os.chmod(temp_output, os.stat(source_subtitle).st_mode)
                os.replace(temp_output, source_subtitle)
        except Exception:
            if target.embedded_index is not None:
                try:
                    os.remove(temp_output)
                except FileNotFoundError:
                    pass
            raise
        finally:
            if extracted:
                try:
                    os.remove(extracted)
                except FileNotFoundError:
                    pass
            if target.embedded_index is None:
                try:
                    os.remove(temp_output)
                except FileNotFoundError:
                    pass

        self._update(job, message="Atualizando o Jellyfin…")
        refreshed = refresh_jellyfin_item(
            self.jellyfin, api_key, job["item_id"], video
        )
        if abs(offset_ms) < 300:
            message = "Legenda sincronizada (já estava praticamente alinhada)."
        else:
            message = (
                "Legenda sincronizada (deslocamento de "
                + _format_offset(offset_ms)
                + ")."
            )
        if external_created:
            message += (
                " Nova faixa externa "
                + _safe_language(target.language).upper()
                + " criada."
            )
        if not refreshed:
            message += " Se a legenda nova não aparecer, reabra o vídeo."
        self._update(
            job,
            status="done",
            code="subtitle_synced",
            message=message,
            offset_ms=offset_ms,
            elapsed_seconds=elapsed,
            backup=backup,
            external_created=external_created,
            language=target.language,
            label=target.label,
            finished_at=time.time(),
        )


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def make_handler(services: Services, public: bool):
    cfg = services.cfg

    # Cache de metadados do Seerr (título/pôster) por (mediaType, tmdbId).
    # O payload de /request não traz pôster; buscamos uma vez e reusamos.
    meta_cache: dict[tuple[str, int], tuple[float, dict]] = {}
    meta_cache_lock = threading.Lock()
    meta_ttl = 6 * 3600.0
    meta_timeout = 3.0

    # Status dos serviços (probes paralelos) com cache curto.
    services_cache: dict[str, tuple[float, dict]] = {}
    services_cache_lock = threading.Lock()
    services_ttl = 15.0

    # Fila do *arr (progresso/status) por tmdbId/tvdbId, com cache curto.
    arr_cache: dict[str, tuple[float, tuple[dict, dict]]] = {}
    arr_cache_lock = threading.Lock()
    arr_ttl = 15.0
    arr_stale_ttl = 10.0

    # Recomendações do discover (famosas e não tão recentes), cache 10 min.
    discover_cache: dict[str, tuple[float, dict]] = {}
    discover_cache_lock = threading.Lock()

    # Jobs de pack por tvdbId (status no card), cache curto.
    pack_cache: dict[int, tuple[float, list]] = {}
    pack_cache_lock = threading.Lock()
    pack_ttl = 10.0

    # (tvdbId, temporada) que o usuário pediu, para filtrar avisos, cache 30 s.
    pairs_cache: dict[str, tuple[float, set]] = {}
    pairs_cache_lock = threading.Lock()
    pairs_ttl = 30.0

    class Handler(BaseHTTPRequestHandler):
        server_version = f"family-bff/{VERSION}"
        protocol_version = "HTTP/1.1"

        # ---- utilidades -------------------------------------------------

        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), fmt % args)

        def _body(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ApiError(400, "invalid_body", "Content-Length inválido") from None
            if length > MAX_BODY:
                raise ApiError(413, "body_too_large", "corpo grande demais")
            raw = self.rfile.read(length) if length else b""
            if not raw:
                return {}
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                raise ApiError(400, "invalid_json", "JSON inválido") from None
            if not isinstance(data, dict):
                raise ApiError(400, "invalid_json", "esperado um objeto JSON")
            return data

        def _send(self, status: int, payload, headers=None) -> None:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(raw)

        def _error(self, exc: ApiError) -> None:
            if exc.status >= 500:
                log.warning("erro %s %s: %s", exc.status, exc.code, exc.message)
            headers = {}
            if exc.retry_after is not None:
                headers["Retry-After"] = str(int(max(exc.retry_after, 1)))
            self._send(exc.status, {"code": exc.code, "message": exc.message}, headers)

        def _bearer(self) -> str:
            header = self.headers.get("Authorization") or ""
            if not header.lower().startswith("bearer "):
                raise ApiError(401, "unauthorized", "envie Authorization: Bearer <token>")
            return header[7:].strip()

        def _identity(self):
            return services.signer.verify(self._bearer())

        def _identity_vps(self):
            """Aceita token vencido dentro da janela de offline (VPS desligada).

            Só as rotas de VPS usam isso: sem o Jellyfin no ar não há como
            renovar a sessão, mas o aparelho já autorizado ainda pode consultar
            o estado e pedir a inicialização.
            """
            return services.signer.verify(
                self._bearer(), max_expired=cfg.vps_token_grace
            )

        def _query(self):
            return parse_qs(urlsplit(self.path).query)

        def _client_net_ok(self) -> bool:
            try:
                addr = ipaddress.ip_address(self.client_address[0])
            except ValueError:
                return False
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
                addr = addr.ipv4_mapped
            return any(addr in net for net in cfg.allowed_networks)

        # ---- rotas ------------------------------------------------------

        def do_GET(self):
            self._dispatch("GET")

        def do_HEAD(self):
            # Health checks (Cloudflare/monitoração) perguntam só cabeçalhos.
            path = urlsplit(self.path).path.rstrip("/") or "/"
            if path == "/api/v1/status":
                body = json.dumps({
                    "status": "ok", "version": VERSION, "time": iso(time.time()),
                }, separators=(",", ":")).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._dispatch("PUT")

        def do_DELETE(self):
            self._dispatch("DELETE")

        def _dispatch(self, method: str) -> None:
            path = urlsplit(self.path).path.rstrip("/") or "/"
            try:
                self._rate_limit(path)
                self._route(method, path)
            except ApiError as exc:
                self._error(exc)
            except BrokenPipeError:
                pass
            except Exception:
                log.exception("falha inesperada em %s %s", method, self.path)
                self._error(ApiError(500, "internal_error", "erro interno"))

        def _rate_limit(self, path: str) -> None:
            bucket = "session" if path.startswith("/api/v1/session") else "default"
            allowed, retry = services.limiters[bucket].check(
                f"{bucket}:{self.client_address[0]}"
            )
            if not allowed:
                raise ApiError(
                    429,
                    "rate_limited",
                    "muitas requisições; tente de novo em instantes",
                    retry_after=retry,
                )

        def _route(self, method: str, path: str) -> None:
            if path == "/api/v1/status" and method == "GET":
                return self._status()
            if path == "/api/v1/session" and method == "POST":
                return self._session()
            if path == "/api/v1/session/seerr" and method == "POST":
                return self._link_seerr()
            if path == "/api/v1/session/logout" and method == "POST":
                return self._logout()
            if path == "/api/v1/me" and method == "GET":
                return self._me()
            if path == "/api/v1/requests" and method == "GET":
                return self._list_requests()
            if path == "/api/v1/requests" and method == "POST":
                return self._create_request()
            if path == "/api/v1/requests/hide" and method == "POST":
                return self._hide_request()
            if path == "/api/v1/requests/profile" and method == "POST":
                return self._change_profile()
            if path == "/api/v1/requests/retry" and method == "POST":
                return self._retry_request()
            if path == "/api/v1/requests/accept-single" and method == "POST":
                return self._accept_single()
            if path == "/api/v1/notifications" and method == "GET":
                return self._notifications()
            if path == "/api/v1/notifications/read" and method == "POST":
                return self._notification_read()
            if path == "/api/v1/notifications/read-all" and method == "POST":
                return self._notification_read_all()
            if path == "/api/v1/devices" and method == "POST":
                return self._register_device()
            if path.startswith("/api/v1/tv/") and method == "GET":
                tmdb_id = to_int(path.rsplit("/", 1)[-1])
                if tmdb_id is None:
                    raise ApiError(404, "not_found", "rota inexistente")
                return self._tv_detail(tmdb_id)
            if path.startswith("/api/v1/devices/") and method == "DELETE":
                return self._delete_device(path.rsplit("/", 1)[-1])
            if path == "/api/v1/search" and method == "GET":
                return self._search()
            if path == "/api/v1/discover" and method == "GET":
                return self._discover()
            if path == "/api/v1/house" and method == "GET":
                return self._house()
            if path == "/api/v1/services" and method == "GET":
                return self._services()
            if path == "/api/v1/pc" and method == "GET":
                return self._pc()
            if path == "/api/v1/pc/wake" and method == "POST":
                return self._wake()
            if path == "/api/v1/pc/tools/access" and method == "GET":
                return self._tools_access()
            if path.startswith("/api/v1/pc/tools/") and method == "POST":
                return self._tools_action(path.rsplit("/", 1)[-1])
            if path == "/api/v1/subs/quota" and method == "GET":
                return self._subs_quota()
            if path == "/api/v1/subs/queue" and method == "GET":
                return self._subs_queue()
            if path == "/api/v1/subs/sync" and method == "POST":
                return self._subs_sync_start()
            if path.startswith("/api/v1/subs/sync/") and method == "GET":
                return self._subs_sync_status(path.rsplit("/", 1)[-1])
            if path == "/api/v1/vps" and method == "GET":
                return self._vps_status()
            if path == "/api/v1/vps/wake" and method == "POST":
                return self._vps_wake()
            if path == "/api/v1/admin/ping" and method == "GET":
                return self._admin_ping()
            if path == "/api/v1/admin/downloads" and method == "GET":
                return self._downloads()
            if path == "/api/v1/admin/tools-policy" and method == "GET":
                return self._tools_policy_get()
            if path == "/api/v1/admin/tools-policy" and method == "PUT":
                return self._tools_policy_put()
            raise ApiError(404, "not_found", "rota inexistente")

        def _status(self) -> None:
            self._send(200, {"status": "ok", "version": VERSION, "time": iso(time.time())})

        def _session(self) -> None:
            body = self._body()
            access_token = str(body.get("access_token") or "")
            device_id = str(body.get("device_id") or "").strip()
            if not device_id:
                raise ApiError(400, "device_id_required", "informe device_id")

            user = services.auth.resolve(access_token)
            policy = user.get("Policy") or {}
            user_id = str(user.get("Id") or "")
            if not user_id:
                raise ApiError(502, "jellyfin_unavailable", "usuário sem Id")

            token, exp = services.signer.issue(
                user_id,
                str(user.get("Name") or ""),
                device_id,
                bool(policy.get("IsAdministrator")),
            )
            link = services.store.describe(user_id, device_id)
            self._send(200, {
                "token": token,
                "expires_at": iso(exp),
                "user": {
                    "id": user_id,
                    "name": str(user.get("Name") or ""),
                    "is_admin": bool(policy.get("IsAdministrator")),
                },
                "seerr_linked": link is not None,
                "seerr_expires_at": (link or {}).get("expires_at"),
            })

        def _link_seerr(self) -> None:
            identity = self._identity()
            body = self._body()
            username = str(body.get("username") or "")
            password = str(body.get("password") or "")
            device_id = str(body.get("device_id") or identity["dev"])
            if not username or not password:
                raise ApiError(400, "credentials_required", "informe username e password")
            if device_id != identity["dev"]:
                raise ApiError(400, "device_mismatch", "device_id difere do token")

            cookie, expires, _ = services.seerr.login(username, password)
            services.store.put(identity["sub"], device_id, cookie, expires)
            self._send(200, {
                "seerr_linked": True,
                "seerr_expires_at": iso(expires),
            })

        def _logout(self) -> None:
            identity = self._identity()
            removed = services.store.delete(identity["sub"], identity["dev"])
            self._send(200, {"seerr_linked": False, "removed": removed})

        def _me(self) -> None:
            identity = self._identity()
            link = services.store.describe(identity["sub"], identity["dev"])
            self._send(200, {
                "user": {
                    "id": identity["sub"],
                    "name": identity.get("name") or "",
                    "is_admin": bool(identity.get("adm")),
                },
                "device_id": identity["dev"],
                "seerr_linked": link is not None,
                "seerr_expires_at": (link or {}).get("expires_at"),
            })

        def _seerr_cookie(self, identity):
            link = services.store.get(identity["sub"], identity["dev"])
            if not link:
                raise ApiError(
                    409, "seerr_not_linked",
                    "conta do Seerr não vinculada neste aparelho",
                )
            return link[0]

        def _seerr_result(self, status: int, text: str, data):
            if status == 200 and data is not None:
                return data
            if status in (401, 403):
                raise ApiError(
                    401, "seerr_session_expired",
                    "sessão do Seerr expirou; vincule de novo",
                )
            raise ApiError(502, "seerr_unavailable", f"Seerr respondeu {status}")

        def _seerr_metadata(self, cookie: str, media_type: str, tmdb_id: int, timeout=None):
            """Busca título/pôster no Seerr, com cache em memória (6 h)."""
            key = (media_type, tmdb_id)
            now = time.time()
            with meta_cache_lock:
                cached = meta_cache.get(key)
                if cached and cached[0] > now:
                    return cached[1]
            status, _, meta = services.seerr.call(
                cookie, "GET", f"/api/v1/{media_type}/{tmdb_id}",
                timeout=timeout or meta_timeout,
            )
            if status != 200 or not isinstance(meta, dict):
                return None
            with meta_cache_lock:
                meta_cache[key] = (now + meta_ttl, meta)
            return meta

        def _arr_pending_maps(self):
            """Mapa tmdbId/tvdbId -> item do *arr (com progresso), cache 15 s."""
            now = time.time()
            with arr_cache_lock:
                cached = arr_cache.get("data")
                if cached and cached[0] > now:
                    return cached[1]
            try:
                data = services.media_agent.get("/arr/pending?status=1", timeout=15)
            except ApiError as exc:
                log.warning("arr/pending falhou: %s", exc)
                with arr_cache_lock:
                    cached = arr_cache.get("data")
                    if cached:
                        arr_cache["data"] = (time.time() + arr_stale_ttl, cached[1])
                        return cached[1]
                return {}, {}
            movies, series = {}, {}
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("kind") == "movie" and item.get("tmdbId") is not None:
                    try:
                        movies[int(item["tmdbId"])] = item
                    except (TypeError, ValueError):
                        pass
                elif item.get("kind") == "series" and item.get("tvdbId") is not None:
                    try:
                        series[int(item["tvdbId"])] = item
                    except (TypeError, ValueError):
                        pass
            with arr_cache_lock:
                arr_cache["data"] = (now + arr_ttl, (movies, series))
            return movies, series

        def _is_anime(self, details) -> bool:
            if not isinstance(details, dict):
                return False
            for keyword in details.get("keywords") or []:
                if isinstance(keyword, dict) and to_int(keyword.get("id")) == ANIME_KEYWORD_ID:
                    return True
            genres = details.get("genres") or []
            animation = any(
                isinstance(genre, dict) and to_int(genre.get("id")) == 16
                for genre in genres
            )
            return bool(animation and details.get("originalLanguage") in ("ja", "zh", "ko"))

        def _owner_entries(self, user_id: str):
            try:
                data = services.media_agent.get(
                    f"/pack-owners?user_id={quote(str(user_id))}", timeout=6
                )
            except ApiError:
                return []
            return [
                pair for pair in (data.get("pairs") or [])
                if isinstance(pair, dict)
            ]

        def _pack_owner_pairs(self, user_id: str):
            pairs = set()
            for pair in self._owner_entries(user_id):
                tvdb_id = to_int(pair.get("tvdbId"))
                season = to_int(pair.get("season"))
                if tvdb_id and season is not None:
                    pairs.add((tvdb_id, season))
            return pairs

        def _request_pairs(self, cookie: str, identity):
            """{(tvdbId, temporada)} dos pedidos do usuário (None = indisponível)."""
            user_id = str(identity.get("sub") or "")
            now = time.time()
            with pairs_cache_lock:
                cached = pairs_cache.get(user_id)
                if cached and cached[0] > now:
                    return cached[1]
            owner_pairs = self._pack_owner_pairs(user_id)
            status, _, data = services.seerr.call(
                cookie,
                "GET",
                "/api/v1/request?take=100&skip=0&filter=all&sort=added",
                timeout=8,
            )
            if status != 200 or not isinstance(data, dict):
                return owner_pairs or None
            pairs = set(owner_pairs)
            for request in data.get("results") or []:
                if not isinstance(request, dict):
                    continue
                media = request.get("media") or {}
                tvdb_id = to_int(media.get("tvdbId"))
                if not tvdb_id:
                    continue
                seasons = request.get("seasons") or []
                numbers = []
                for season in seasons:
                    number = to_int(
                        season.get("seasonNumber") if isinstance(season, dict) else season
                    )
                    if number is not None:
                        numbers.append(number)
                if not numbers:
                    pairs.add((tvdb_id, None))
                for number in numbers:
                    pairs.add((tvdb_id, number))
            with pairs_cache_lock:
                pairs_cache[user_id] = (now + pairs_ttl, pairs)
            return pairs

        def _pack_jobs_for(self, tvdb_id: int):
            now = time.time()
            with pack_cache_lock:
                cached = pack_cache.get(tvdb_id)
                if cached and cached[0] > now:
                    return cached[1]
            try:
                data = services.media_agent.get(f"/pack-jobs?tvdbId={tvdb_id}", timeout=6)
            except ApiError:
                data = {}
            jobs = [
                job for job in (data.get("jobs") or [])
                if isinstance(job, dict) and job.get("status") != "ignored"
            ]
            with pack_cache_lock:
                pack_cache[tvdb_id] = (now + pack_ttl, jobs)
            return jobs

        def _tvdb_from(self, details):
            external = (details or {}).get("externalIds") or {}
            return to_int(external.get("tvdbId"))

        def _season_numbers(self, value, details):
            if value in (None, [], "all"):
                numbers = []
                for season in (details or {}).get("seasons") or []:
                    if not isinstance(season, dict):
                        continue
                    number = to_int(season.get("seasonNumber"))
                    if number and number > 0:
                        numbers.append(number)
                return numbers
            numbers = []
            for item in value:
                number = to_int(item)
                if number and number > 0:
                    numbers.append(number)
            return numbers

        def _claim_owners(self, identity, tvdb_id, seasons, details=None) -> None:
            numbers = [
                number for number in (
                    to_int(
                        season.get("seasonNumber")
                        if isinstance(season, dict) else season
                    )
                    for season in (seasons or [])
                )
                if number is not None and number > 0
            ]
            if not tvdb_id or not numbers:
                return
            try:
                services.media_agent.post(
                    "/pack-owners",
                    {
                        "user_id": str(identity["sub"]),
                        "tvdbId": tvdb_id,
                        "seasons": numbers,
                        "tmdbId": to_int((details or {}).get("id")),
                        "title": (details or {}).get("name") or "",
                        "posterPath": (details or {}).get("posterPath") or "",
                    },
                    timeout=8,
                )
                with pairs_cache_lock:
                    pairs_cache.pop(str(identity["sub"]), None)
            except ApiError:
                pass

        def _fallback_seasons(self, identity, details, seasons) -> int:
            """Seerr recusou (temporada parcial): monitora e cria o job no agente."""
            tvdb_id = self._tvdb_from(details)
            if not tvdb_id or not seasons:
                return 0
            title = (details or {}).get("name") or ""
            monitored = 0
            for season in seasons:
                try:
                    data = services.media_agent.post(
                        "/sonarr/season/monitor",
                        {
                            "tvdbId": tvdb_id,
                            "season": season,
                            "monitored": True,
                            "search": False,
                        },
                        timeout=8,
                    )
                    if data.get("ok"):
                        monitored += 1
                    services.media_agent.post(
                        "/pack-jobs/ensure",
                        {"tvdbId": tvdb_id, "season": season, "title": title},
                        timeout=8,
                    )
                except ApiError:
                    continue
            if monitored:
                self._claim_owners(identity, tvdb_id, seasons, details)
            return monitored

        def _append_local_packs(self, identity, data):
            """Inclui no /requests os packs pedidos fora do Seerr (temporada parcial)."""
            if not isinstance(data, dict):
                return data
            results = data.get("results")
            if not isinstance(results, list):
                return data
            owners = self._owner_entries(str(identity.get("sub") or ""))
            if not owners:
                return data
            covered = set()
            for request in results:
                media = request.get("media") or {}
                tvdb_id = to_int(media.get("tvdbId"))
                if not tvdb_id:
                    continue
                for season in request.get("seasons") or []:
                    number = to_int(
                        season.get("seasonNumber")
                        if isinstance(season, dict) else season
                    )
                    if number is not None:
                        covered.add((tvdb_id, number))
            appended = 0
            for owner in owners:
                tvdb_id = to_int(owner.get("tvdbId"))
                season = to_int(owner.get("season"))
                if not tvdb_id or season is None or (tvdb_id, season) in covered:
                    continue
                job = next(
                    (
                        item for item in self._pack_jobs_for(tvdb_id)
                        if to_int(item.get("season")) == season
                    ),
                    None,
                )
                if not job:
                    continue
                results.append({
                    "id": -(tvdb_id * 1000 + season),
                    "status": 2,
                    "type": "tv",
                    "requestedBy": {"displayName": identity.get("name") or ""},
                    "createdAt": job.get("updatedAt"),
                    "seasons": [{"seasonNumber": season, "status": 1}],
                    "media": {
                        "id": None,
                        "mediaType": "tv",
                        "tmdbId": to_int(owner.get("tmdbId")),
                        "tvdbId": tvdb_id,
                        "name": owner.get("title") or "",
                        "posterPath": owner.get("posterPath") or "",
                        "status": 3,
                    },
                })
                covered.add((tvdb_id, season))
                appended += 1
            if appended:
                data["results"] = results
                info = data.get("pageInfo")
                if isinstance(info, dict):
                    info["results"] = len(results)
            return data

        def _enrich_requests(self, cookie: str, data):
            """Adiciona pôster/título (Seerr), status/progresso (*arr) e pack."""
            if not isinstance(data, dict):
                return data
            results = data.get("results")
            if not isinstance(results, list):
                return data
            movies, series = self._arr_pending_maps()
            for pedido in results:
                if not isinstance(pedido, dict):
                    continue
                media = pedido.get("media")
                if not isinstance(media, dict):
                    continue
                media_type = media.get("mediaType")

                # 1) Título/pôster (o payload de /request não traz pôster).
                tmdb_id = None
                try:
                    tmdb_id = int(media.get("tmdbId"))
                except (TypeError, ValueError):
                    pass
                if media_type in ("movie", "tv") and tmdb_id is not None:
                    ja_tem_titulo = bool(media.get("title") or media.get("name"))
                    if not (ja_tem_titulo and media.get("posterPath")):
                        meta = self._seerr_metadata(cookie, media_type, tmdb_id)
                        if meta:
                            if media_type == "movie":
                                media["title"] = media.get("title") or meta.get("title")
                            else:
                                media["name"] = media.get("name") or meta.get("name")
                            media["posterPath"] = (
                                media.get("posterPath") or meta.get("posterPath")
                            )

                # 2) Status/progresso da fila do *arr.
                arr_item = None
                try:
                    if media_type == "movie" and media.get("tmdbId") is not None:
                        arr_item = movies.get(int(media["tmdbId"]))
                    elif media_type == "tv" and media.get("tvdbId") is not None:
                        arr_item = series.get(int(media["tvdbId"]))
                except (TypeError, ValueError):
                    arr_item = None
                if arr_item:
                    queue = arr_item.get("queue") or {}
                    media["arr"] = {
                        "key": arr_item.get("key"),
                        "kind": arr_item.get("kind"),
                        "id": arr_item.get("id"),
                        "profileId": arr_item.get("profileId"),
                        "profileName": arr_item.get("profileName"),
                        "status": arr_item.get("status"),
                        "progress": queue.get("progress"),
                        "eta": queue.get("timeleft"),
                        "error": (
                            arr_item.get("errorMessage")
                            or arr_item.get("lastError")
                            or ""
                        ),
                    }

                # 3) Status do pack por temporada (worker do media-agent).
                if media_type == "tv":
                    tvdb_id = to_int(media.get("tvdbId"))
                    if tvdb_id:
                        jobs = self._pack_jobs_for(tvdb_id)
                        wanted = set()
                        for season in pedido.get("seasons") or []:
                            number = to_int(
                                season.get("seasonNumber")
                                if isinstance(season, dict) else season
                            )
                            if number is not None:
                                wanted.add(number)
                        selected = [
                            job for job in jobs
                            if not wanted or to_int(job.get("season")) in wanted
                        ]
                        if selected:
                            media["packs"] = selected
                            media["pack"] = next(
                                (
                                    job for job in selected
                                    if job.get("status") in (
                                        "searching", "pack_found", "downloading", "importing",
                                    )
                                ),
                                selected[0],
                            )
            return data

        def _list_requests(self) -> None:
            identity = self._identity()
            cookie = self._seerr_cookie(identity)
            query = self._query()
            take = min(max(int((query.get("take") or ["50"])[0] or 50), 1), 100)
            skip = max(int((query.get("skip") or ["0"])[0] or 0), 0)
            status_filter = (query.get("filter") or ["all"])[0]
            status, text, data = services.seerr.call(
                cookie,
                "GET",
                f"/api/v1/request?take={take}&skip={skip}&filter={status_filter}&sort=added",
            )
            data = self._seerr_result(status, text, data)
            data = self._append_local_packs(identity, data)
            self._send(200, self._enrich_requests(cookie, data))

        def _notification_visible(self, note, pairs) -> bool:
            if pairs is None:
                return False
            tvdb_id = to_int(note.get("tvdbId"))
            if not tvdb_id:
                return False
            season = to_int(note.get("season"))
            if season is None:
                return any(pair[0] == tvdb_id for pair in pairs)
            return (tvdb_id, season) in pairs

        def _tv_detail(self, tmdb_id: int) -> None:
            identity = self._identity()
            cookie = self._seerr_cookie(identity)
            details = self._seerr_metadata(cookie, "tv", tmdb_id, timeout=6.0)
            if not isinstance(details, dict):
                raise ApiError(502, "seerr_unavailable", "não foi possível carregar a série")
            media_info = details.get("mediaInfo") or {}
            status_by_season = {}
            for row in media_info.get("seasons") or []:
                if isinstance(row, dict):
                    status_by_season[to_int(row.get("seasonNumber"))] = to_int(row.get("status"))
            external = details.get("externalIds") or {}
            tvdb_id = to_int(external.get("tvdbId")) or to_int(media_info.get("tvdbId"))
            pairs = self._request_pairs(cookie, identity) or set()
            seasons = []
            for row in details.get("seasons") or []:
                if not isinstance(row, dict):
                    continue
                number = to_int(row.get("seasonNumber"))
                if number is None or number <= 0:
                    continue
                state = status_by_season.get(number)
                if state == 5:
                    status = "available"
                elif state in (2, 3, 4):
                    status = "partial"
                else:
                    status = "missing"
                requested = bool(
                    tvdb_id and (
                        (tvdb_id, number) in pairs or (tvdb_id, None) in pairs
                    )
                )
                seasons.append({
                    "seasonNumber": number,
                    "name": row.get("name") or f"Temporada {number}",
                    "episodeCount": to_int(row.get("episodeCount")) or 0,
                    "airDate": row.get("airDate"),
                    "status": status,
                    "requested": requested,
                })
            self._send(200, {
                "ok": True,
                "tmdbId": tmdb_id,
                "tvdbId": tvdb_id,
                "title": details.get("name") or details.get("title") or "",
                "posterPath": details.get("posterPath"),
                "backdropPath": details.get("backdropPath"),
                "firstAirDate": details.get("firstAirDate"),
                "anime": self._is_anime(details),
                "mediaStatus": to_int(media_info.get("status")),
                "seasons": seasons,
            })

        def _notifications(self) -> None:
            identity = self._identity()
            cookie = self._seerr_cookie(identity)
            query = self._query()
            limit = min(max(to_int((query.get("limit") or ["50"])[0]) or 50, 1), 100)
            unread_only = (query.get("unread") or ["0"])[0].lower() in ("1", "true", "yes")
            data = services.media_agent.get(
                f"/notifications?user_id={quote(str(identity['sub']))}&limit=200",
                timeout=8,
            )
            items = [
                item for item in (data.get("notifications") or [])
                if isinstance(item, dict)
            ]
            if not identity.get("adm"):
                pairs = self._request_pairs(cookie, identity)
                items = [
                    item for item in items
                    if self._notification_visible(item, pairs)
                ]
            if unread_only:
                items = [item for item in items if not item.get("read")]
            unread = sum(1 for item in items if not item.get("read"))
            self._send(200, {
                "ok": True,
                "notifications": items[:limit],
                "unread": unread,
            })

        def _notification_read(self) -> None:
            identity = self._identity()
            body = self._body()
            notification_id = to_int(body.get("id"))
            if notification_id is None:
                raise ApiError(400, "id_required", "informe id")
            data = services.media_agent.post(
                "/notifications/read",
                {"id": notification_id, "user_id": str(identity["sub"])},
                timeout=8,
            )
            self._send(200, data)

        def _notification_read_all(self) -> None:
            identity = self._identity()
            data = services.media_agent.post(
                "/notifications/read-all",
                {"user_id": str(identity["sub"])},
                timeout=8,
            )
            self._send(200, data)

        def _pack_action(self, path: str) -> None:
            self._identity()
            body = self._body()
            key = str(body.get("key") or "").strip()
            if key:
                payload = {"key": key}
            else:
                tvdb_id = to_int(body.get("tvdbId"))
                season = to_int(body.get("season"))
                if not tvdb_id or season is None:
                    raise ApiError(400, "pack_target_required", "informe key ou tvdbId+season")
                payload = {"tvdbId": tvdb_id, "season": season}
            data = services.media_agent.post(path, payload, timeout=15)
            if not data.get("ok"):
                raise ApiError(
                    409, "pack_action_failed",
                    str(data.get("error") or "não foi possível executar a ação"),
                )
            self._send(200, data)

        def _retry_request(self) -> None:
            self._pack_action("/pack-jobs/retry")

        def _accept_single(self) -> None:
            self._pack_action("/pack-jobs/accept-single")

        def _register_device(self) -> None:
            identity = self._identity()
            body = self._body()
            token = str(body.get("fcm_token") or "").strip()
            device_id = str(body.get("device_id") or identity["dev"]).strip()
            if not token or not device_id:
                raise ApiError(400, "device_required", "informe fcm_token e device_id")
            data = services.media_agent.post(
                "/devices",
                {
                    "user_id": str(identity["sub"]),
                    "device_id": device_id,
                    "fcm_token": token,
                    "platform": str(body.get("platform") or ""),
                },
                timeout=8,
            )
            self._send(200, data)

        def _delete_device(self, device_id: str) -> None:
            identity = self._identity()
            device_id = str(device_id or "").strip()
            if not device_id:
                raise ApiError(400, "device_required", "informe device_id")
            data = services.media_agent.delete(
                f"/devices/{quote(str(identity['sub']))}/{quote(device_id)}",
                timeout=8,
            )
            self._send(200, data)

        def _search(self) -> None:
            identity = self._identity()
            cookie = self._seerr_cookie(identity)
            query = self._query()
            term = (query.get("q") or [""])[0].strip()
            if not term:
                raise ApiError(400, "query_required", "informe q")
            try:
                page = max(int((query.get("page") or ["1"])[0] or 1), 1)
            except ValueError:
                raise ApiError(400, "invalid_page", "page precisa ser inteiro") from None
            language = (query.get("language") or ["pt-BR"])[0]
            status, text, data = services.seerr.call(
                cookie,
                "GET",
                f"/api/v1/search?query={quote(term)}&page={page}&language={quote(language)}",
            )
            data = self._seerr_result(status, text, data)
            # Mesma normalização da descoberta: séries vêm com originCountry
            # em lista e o app espera texto.
            if isinstance(data, dict):
                for result in data.get("results") or []:
                    normalizar_origem(result)
            self._send(200, data)

        def _discover(self) -> None:
            """Recomendações; padrão: famosas, 1+ ano, nota >= 6.5 e >= 300 votos;
            categorias dorama/anime usam os endpoints gerais com filtros extras."""
            identity = self._identity()
            cookie = self._seerr_cookie(identity)
            query = self._query()

            def _int(name):
                try:
                    return int((query.get(name) or [""])[0])
                except (TypeError, ValueError):
                    return None

            def _float(name, default):
                try:
                    return float((query.get(name) or [""])[0])
                except (TypeError, ValueError):
                    return default

            media_type = (query.get("media_type") or ["all"])[0].lower()
            if media_type not in ("movie", "tv"):
                media_type = "all"
            genre = (query.get("genre") or [""])[0].strip().lower()
            category = (query.get("category") or [""])[0].strip().lower()
            if category not in DISCOVER_CATEGORIES:
                category = ""
            year_min = _int("year_min")
            year_max = _int("year_max")
            min_rating = max(_float("min_rating", 6.5), 0.0)
            min_votes_raw = _int("min_votes")
            # 0 explícito = "sem piso" (diferente de ausente, que usa o default).
            min_votes = 300 if min_votes_raw is None else max(min_votes_raw, 0)
            sort = (query.get("sort") or ["popular"])[0].lower()
            page = min(max(_int("page") or 1, 1), 500)
            enrich = (query.get("enrich") or ["1"])[0].lower() not in (
                "0", "false", "no"
            )

            sort_by = "vote_average.desc" if sort == "rating" else "popularity.desc"
            default_lte = (
                datetime.now(timezone.utc) - timedelta(days=365)
            ).strftime("%Y-%m-%d")
            date_gte = f"{year_min}-01-01" if year_min else None
            date_lte = f"{year_max}-12-31" if year_max else default_lte

            cache_key = (
                f"{media_type}|{genre}|{category}|{year_min}|{year_max}|"
                f"{min_rating}|{min_votes}|{sort}|{page}|{1 if enrich else 0}"
            )
            now = time.time()
            with discover_cache_lock:
                cached = discover_cache.get(cache_key)
                if cached and cached[0] > now:
                    return self._send(200, cached[1])

            genre_movie, genre_tv = DISCOVER_GENRES.get(genre, (None, None))
            kinds = []
            if media_type in ("movie", "all"):
                kinds.append(
                    ("movie", "/api/v1/discover/movies", "primaryRelease", genre_movie)
                )
            if media_type in ("tv", "all"):
                kinds.append(("tv", "/api/v1/discover/tv", "firstAir", genre_tv))

            itens = []
            # Aproximação: total_pages é o máximo entre os kinds consultados.
            total_pages = 1
            cat = DISCOVER_CATEGORIES.get(category)
            for kind, endpoint, prefix, genre_id in kinds:
                if cat is None and genre and genre_id is None:
                    continue
                # Um caminho só: o endpoint geral, que aceita gênero/nota/votos/data.
                # Gênero junto da categoria combina com vírgula (E no TMDB); sem
                # categoria, o gênero vai sozinho e ganha os pisos e o pager honesto.
                genre_param = None
                if cat is not None:
                    genre_param = str(cat["genre"])
                    if genre and genre_id is not None:
                        genre_param = f"{cat['genre']},{genre_id}"
                elif genre and genre_id is not None:
                    genre_param = str(genre_id)
                params = [("sortBy", sort_by), ("page", page)]
                if genre_param:
                    params.append(("genre", genre_param))
                if min_rating:
                    params.append(("voteAverageGte", min_rating))
                if min_votes:
                    params.append(("voteCountGte", min_votes))
                if date_gte:
                    params.append((f"{prefix}DateGte", date_gte))
                if date_lte:
                    params.append((f"{prefix}DateLte", date_lte))
                if cat is not None:
                    if cat.get("language"):
                        params.append(("language", cat["language"]))
                    if cat.get("keywords"):
                        params.append(("keywords", cat["keywords"]))
                path = f"{endpoint}?{urlencode(params)}"
                status, text, data = services.seerr.call(cookie, "GET", path)
                if status != 200 or not isinstance(data, dict):
                    continue
                total_pages = max(total_pages, int(data.get("totalPages") or 1))
                results = data.get("results") or []
                if genre:
                    # Rede de segurança: os pisos já foram ao Seerr; re-filtrar não dói.
                    filtrados = []
                    for result in results:
                        if not isinstance(result, dict):
                            continue
                        nota = result.get("voteAverage") or 0
                        votos = result.get("voteCount") or 0
                        if nota < min_rating or votos < min_votes:
                            continue
                        lancamento = (
                            result.get("releaseDate")
                            or result.get("firstAirDate")
                            or ""
                        )
                        if date_lte and lancamento and lancamento > date_lte:
                            continue
                        if date_gte and lancamento and lancamento < date_gte:
                            continue
                        filtrados.append(result)
                    if sort == "rating":
                        filtrados.sort(
                            key=lambda r: (r.get("voteAverage") or 0),
                            reverse=True,
                        )
                    results = filtrados
                for result in results:
                    if not isinstance(result, dict):
                        continue
                    itens.append({
                        "id": result.get("id"),
                        "mediaType": kind,
                        "title": result.get("title") or result.get("name"),
                        "posterPath": result.get("posterPath"),
                        "backdropPath": result.get("backdropPath"),
                        "overview": result.get("overview"),
                        "releaseDate": result.get("releaseDate"),
                        "firstAirDate": result.get("firstAirDate"),
                        "voteAverage": result.get("voteAverage"),
                        "originalLanguage": result.get("originalLanguage"),
                        "originCountry": normalizar_origem(result).get("originCountry"),
                        "mediaInfo": result.get("mediaInfo"),
                    })

            # Dedupe por (mediaType, id): evita repetidos quando os kinds se
            # sobrepõem ou o Seerr devolve o mesmo título em páginas vizinhas.
            vistos = set()
            unicos = []
            for item in itens:
                chave = (item["mediaType"], item["id"])
                if chave in vistos:
                    continue
                vistos.add(chave)
                unicos.append(item)
            itens = unicos

            filmes = [item for item in itens if item["mediaType"] == "movie"]
            series = [item for item in itens if item["mediaType"] == "tv"]
            misto = []
            for idx in range(max(len(filmes), len(series))):
                if idx < len(filmes):
                    misto.append(filmes[idx])
                if idx < len(series):
                    misto.append(series[idx])

            # O discover (sem language) vem em inglês. A Home enriquece os
            # primeiros itens (mediaInfo/título); a sub-tela pede enrich=0
            # para abrir rápido. Cache de 10 min.
            selecionados = misto[:20]
            if enrich:
                for item in selecionados[:12]:
                    meta = self._seerr_metadata(
                        cookie, item["mediaType"], item["id"]
                    )
                    if not isinstance(meta, dict):
                        continue
                    item["title"] = (
                        meta.get("title") or meta.get("name") or item["title"]
                    )
                    item["overview"] = meta.get("overview") or item["overview"]
                    item["posterPath"] = meta.get("posterPath") or item["posterPath"]
                    item["backdropPath"] = (
                        meta.get("backdropPath") or item["backdropPath"]
                    )
                    item["releaseDate"] = (
                        meta.get("releaseDate") or item["releaseDate"]
                    )
                    item["firstAirDate"] = (
                        meta.get("firstAirDate") or item["firstAirDate"]
                    )
                    if meta.get("voteAverage") is not None:
                        item["voteAverage"] = meta.get("voteAverage")
                    item["mediaInfo"] = (
                        meta.get("mediaInfo") or item.get("mediaInfo")
                    )

            payload = {
                "ok": True,
                "items": selecionados,
                "page": page,
                "total_pages": total_pages,
            }
            with discover_cache_lock:
                discover_cache[cache_key] = (now + 600, payload)
            self._send(200, payload)

        def _ensure_seasons_monitored(self, details, seasons) -> None:
            """Garante a flag `seasons[].monitored` (best-effort) após o pedido."""
            external = (details or {}).get("externalIds") or {}
            tvdb_id = to_int(external.get("tvdbId"))
            if not tvdb_id:
                return
            for season in seasons:
                number = to_int(season)
                if number is None:
                    continue
                try:
                    services.media_agent.post(
                        "/sonarr/season/monitor",
                        {
                            "tvdbId": tvdb_id,
                            "season": number,
                            "monitored": True,
                            "search": False,
                        },
                        timeout=8,
                    )
                except ApiError:
                    pass

        def _create_request(self) -> None:
            identity = self._identity()
            cookie = self._seerr_cookie(identity)
            body = self._body()
            media_type = str(body.get("media_type") or "")
            if media_type not in ("movie", "tv"):
                raise ApiError(400, "invalid_media_type", "use movie ou tv")
            try:
                media_id = int(body.get("media_id"))
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_media_id", "media_id precisa ser inteiro") from None

            payload = {"mediaType": media_type, "mediaId": media_id}
            if media_type == "tv":
                seasons = body.get("seasons")
                if seasons in (None, [], "all"):
                    payload["seasons"] = "all"
                else:
                    try:
                        payload["seasons"] = [int(s) for s in seasons]
                    except (TypeError, ValueError):
                        raise ApiError(400, "invalid_seasons", "seasons inválido") from None

            # Perfil alvo (dublado/legendado). IDs do *arr usados pela casa;
            # para anime os IDs diferem (10/8 na série, conforme o plano).
            profile = str(body.get("profile") or "").strip().lower()
            details = None
            anime = False
            if media_type == "tv":
                details = self._seerr_metadata(cookie, "tv", media_id, timeout=6.0)
                anime = self._is_anime(details)
            if profile in ("dublado", "legendado"):
                if media_type == "movie":
                    payload["profileId"] = 8 if profile == "dublado" else 7
                elif anime:
                    payload["profileId"] = 10 if profile == "dublado" else 8
                else:
                    payload["profileId"] = 9 if profile == "dublado" else 7

            status, text, data = services.seerr.call(
                cookie, "POST", "/api/v1/request", body=payload
            )
            if status in (200, 201) or (
                status == 202 and isinstance(data, dict) and data.get("id")
            ):
                if media_type == "tv":
                    requested = self._season_numbers(payload.get("seasons"), details)
                    created = data.get("seasons") if isinstance(data, dict) else None
                    missing = []
                    if isinstance(created, list) and created:
                        created_numbers = {
                            to_int(item.get("seasonNumber"))
                            for item in created if isinstance(item, dict)
                        }
                        missing = [
                            number for number in requested
                            if number not in created_numbers
                        ]
                    self._ensure_seasons_monitored(details, requested)
                    if missing:
                        self._fallback_seasons(identity, details, missing)
                    self._claim_owners(
                        identity, self._tvdb_from(details), requested, details
                    )
                return self._send(201, data)
            if status == 202:
                message = str(
                    (data or {}).get("message")
                    or "Nenhuma temporada disponível para pedir."
                )
                if media_type == "tv":
                    requested = self._season_numbers(payload.get("seasons"), details)
                    if self._fallback_seasons(identity, details, requested):
                        return self._send(201, {
                            "fallback": True,
                            "mediaType": "tv",
                            "mediaId": media_id,
                            "seasons": [
                                {"seasonNumber": number} for number in requested
                            ],
                        })
                raise ApiError(409, "no_seasons_available", message)
            if status == 409:
                raise ApiError(409, "already_requested", "pedido já existente")
            self._seerr_result(status, text, data)
            raise ApiError(502, "seerr_unavailable", f"Seerr respondeu {status}")

        def _hide_request(self) -> None:
            self._identity()
            body = self._body()
            key = str(body.get("key") or "").strip()
            if not key:
                raise ApiError(400, "key_required", "informe key")
            data = services.media_agent.post(
                "/requests/hide", {"keys": [key], "hidden": True}, timeout=10
            )
            self._send(200, {"ok": bool(data.get("ok")), "updated": data.get("updated")})

        def _change_profile(self) -> None:
            self._identity()
            body = self._body()
            kind = str(body.get("kind") or "").strip().lower()
            try:
                item_id = int(body.get("id"))
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_item", "informe kind e id") from None
            if kind not in ("movie", "series"):
                raise ApiError(400, "invalid_item", "use kind movie ou series")
            profile = str(body.get("profile") or "").strip().lower()
            if profile not in ("legendado", "dublado"):
                raise ApiError(400, "invalid_profile", "use legendado ou dublado")
            # O media-agent resolve o perfil (anime incluso), cancela o download
            # em andamento e dispara a busca de novo com o perfil novo.
            data = services.media_agent.post(
                "/arr/search",
                {"kind": kind, "id": item_id, "profile": profile, "cancel": True},
                timeout=30,
            )
            if not data.get("ok"):
                raise ApiError(
                    502, "arr_error",
                    str(data.get("error") or "falha ao trocar o perfil"),
                )
            with arr_cache_lock:
                arr_cache.pop("data", None)
            self._send(200, {
                "ok": True,
                "profile": data.get("profile"),
                "cancelled": data.get("cancelled") or 0,
            })

        def _house(self) -> None:
            self._identity()
            status = services.media_agent.get("/status", timeout=8)
            storage = services.media_agent.get("/storage", timeout=8)
            host = status.get("host") or {}
            cpu = status.get("cpu") or {}
            memory = status.get("memory") or {}
            temperature = status.get("temperature") or {}
            voltage = status.get("voltage") or {}
            items = []
            for item in storage.get("items") or []:
                items.append({
                    "id": item.get("id"),
                    "label": item.get("label"),
                    "percent": item.get("percent"),
                    "used": item.get("usedLabel"),
                    "free": item.get("freeLabel"),
                    "total": item.get("totalLabel"),
                })
            self._send(200, {
                "ok": True,
                "host": {
                    "name": host.get("hostname"),
                    "uptime": (status.get("uptime") or {}).get("label"),
                },
                "cpu": {
                    "percent": cpu.get("percent"),
                    "cores": cpu.get("cores"),
                    "load": [cpu.get("load1"), cpu.get("load5"), cpu.get("load15")],
                },
                "memory": {
                    "percent": memory.get("percent"),
                    "used": memory.get("usedLabel"),
                    "available": memory.get("availableLabel"),
                    "total": memory.get("totalLabel"),
                    "swap_percent": memory.get("swapPercent"),
                },
                "temperature": {
                    "celsius": temperature.get("celsius"),
                    "status": temperature.get("status"),
                },
                "throttled": bool(int(voltage.get("throttled") or 0)),
                "storage": items,
                "generated_at": status.get("generatedAt"),
            })

        def _services(self) -> None:
            self._identity()
            now = time.time()
            with services_cache_lock:
                cached = services_cache.get("data")
                if cached and cached[0] > now:
                    return self._send(200, cached[1])

            alvos = [
                ("jellyfin", "Jellyfin", cfg.jellyfin_url, "/System/Info/Public"),
                ("seerr", "Seerr", cfg.seerr_url, "/api/v1/settings/public"),
                ("bazarr", "Bazarr", cfg.bazarr_url, "/"),
                ("radarr", "Radarr", cfg.radarr_url, "/"),
                ("sonarr", "Sonarr", cfg.sonarr_url, "/"),
                ("prowlarr", "Prowlarr", cfg.prowlarr_url, "/"),
                ("qbittorrent", "qBittorrent", cfg.qbittorrent_url, "/"),
            ]
            with ThreadPoolExecutor(max_workers=len(alvos)) as pool:
                futuros = [
                    pool.submit(probe_http, base, path)
                    for _, _, base, path in alvos
                ]
                resultados = [futuro.result() for futuro in futuros]

            services = [
                {"id": sid, "name": nome, **resultado}
                for (sid, nome, _, _), resultado in zip(alvos, resultados)
            ]
            payload = {
                "ok": True,
                "services": services,
                "generated_at": iso(time.time()),
            }
            with services_cache_lock:
                services_cache["data"] = (now + services_ttl, payload)
            self._send(200, payload)

        def _pc(self) -> None:
            self._identity()
            try:
                client = HttpJson(cfg.gaming_url, timeout=4.0)
                status, _, text = client.request("GET", "/status", timeout=4.0)
            except Exception as exc:
                raise ApiError(
                    503, "pc_unavailable", f"gaming-agent inacessível: {exc}"
                ) from None
            data = parse_json(text)
            if status != 200 or not isinstance(data, dict):
                raise ApiError(503, "pc_unavailable", f"gaming-agent respondeu {status}")
            # Não expõe IP/MAC do PC para o app.
            self._send(200, {
                "ok": True,
                "online": bool(data.get("online")),
                "status": data.get("status"),
                "checked_at": data.get("checked_at"),
            })

        def _wake(self) -> None:
            self._identity()
            try:
                client = HttpJson(cfg.gaming_url, timeout=6.0)
                status, _, text = client.request("POST", "/wake", timeout=6.0)
            except Exception as exc:
                raise ApiError(
                    503, "pc_unavailable", f"gaming-agent inacessível: {exc}"
                ) from None
            data = parse_json(text)
            if status != 200 or not isinstance(data, dict):
                raise ApiError(503, "pc_unavailable", f"gaming-agent respondeu {status}")
            self._send(200, {
                "ok": bool(data.get("ok")),
                "sent": bool(data.get("ok")),
            })

        # ---- Ferramentas da Casa (PhoneBox no PC) -----------------------

        def _tools_allowed(self, identity) -> bool:
            # Admin sempre pode; os demais só se o Id Jellyfin (`sub`) estiver
            # na lista "allowed" de tools_policy.json.
            if identity.get("adm"):
                return True
            sub = str(identity.get("sub") or "").strip()
            return bool(sub) and sub in load_tools_policy(cfg)

        def _tools_access(self) -> None:
            identity = self._identity()
            self._send(200, {"ok": True, "allowed": self._tools_allowed(identity)})

        def _tools_action(self, acao: str) -> None:
            identity = self._identity()
            if not self._tools_allowed(identity):
                raise ApiError(
                    403, "tools_forbidden",
                    "você não tem permissão para usar as ferramentas da casa",
                )
            if acao not in PHONEBOX_ACTIONS:
                raise ApiError(400, "invalid_action", "ação desconhecida")
            try:
                status, _ = services.phonebox.request(
                    "POST", f"/api/aldebaran/{acao}"
                )
            except ApiError:
                # phonebox_not_configured / phonebox_cert_mismatch (503, sem segredos)
                raise
            except Exception as exc:
                log.warning("phonebox %s falhou: %s", acao, type(exc).__name__)
                raise ApiError(
                    503, "pc_unavailable", "não foi possível falar com o PC"
                ) from None
            if status not in (200, 202):
                log.warning("phonebox %s respondeu %s", acao, status)
                raise ApiError(503, "pc_unavailable", "o PC não aceitou a ação")
            self._send(200, {"ok": True, "action": acao})

        def _tools_policy_get(self) -> None:
            self._require_admin()
            self._send(200, {"ok": True, "allowed": load_tools_policy(cfg)})

        def _tools_policy_put(self) -> None:
            self._require_admin()
            body = self._body()
            raw = body.get("allowed")
            if not isinstance(raw, list):
                raise ApiError(
                    400, "invalid_policy",
                    'envie {"allowed": ["<id do usuário>", ...]}',
                )
            if len(raw) > 500:
                raise ApiError(400, "invalid_policy", "lista de permitidos grande demais")
            allowed = []
            seen = set()
            for item in raw:
                if not isinstance(item, str):
                    raise ApiError(
                        400, "invalid_policy", "cada item de allowed precisa ser texto"
                    )
                value = item.strip()
                if not _TOOLS_ID_RE.match(value):
                    raise ApiError(400, "invalid_policy", "identificador inválido em allowed")
                if value not in seen:
                    seen.add(value)
                    allowed.append(value)
            save_tools_policy(cfg, allowed)
            self._send(200, {"ok": True, "allowed": allowed})

        def _vps_status(self) -> None:
            """Consulta o controlador. Nunca chama /wake, mesmo em erro."""
            self._identity_vps()
            if services.vps is None:
                exc = VpsControllerError(
                    "not_configured",
                    "Integração com o controlador da VPS não configurada.",
                    http_status=503,
                )
                return self._send(200, unavailable_payload(exc))
            try:
                payload = services.vps.status()
            except VpsControllerError as exc:
                # 200 com envelope seguro: o app mostra "indisponível" e não
                # confunde isso com Jellyfin online. Sem segredos no corpo.
                log.warning("vps status falhou: %s", exc.code)
                return self._send(200, unavailable_payload(exc))
            self._send(200, payload)

        def _vps_wake(self) -> None:
            """Inicialização só por ação explícita e autenticada do app."""
            self._identity_vps()
            if services.vps is None:
                raise ApiError(
                    503, "vps_controller_not_configured",
                    "Integração com o controlador da VPS não configurada.",
                )
            try:
                payload = services.vps.wake()
            except VpsControllerError as exc:
                log.warning("vps wake falhou: %s", exc.code)
                raise ApiError(
                    exc.http_status,
                    exc.code,
                    exc.message,
                    retry_after=exc.retry_after,
                ) from None
            self._send(200, payload)

        def _subs_quota(self) -> None:
            self._identity()
            data = services.media_agent.get("/subs/quota", timeout=12)
            quota = data.get("data") or {}
            # A conta da OpenSubtitles é compartilhada pela casa; o app não
            # precisa (nem deve) receber username/user_id dela.
            self._send(200, {
                "level": quota.get("level"),
                "allowed_downloads": quota.get("allowed_downloads"),
                "downloads_count": quota.get("downloads_count"),
                "remaining_downloads": quota.get("remaining_downloads"),
                "reset_time": quota.get("reset_time"),
                "reset_time_utc": quota.get("reset_time_utc"),
                "vip": bool(quota.get("vip")),
            })

        def _subs_queue(self) -> None:
            self._identity()
            try:
                movies = services.media_agent.get(
                    "/bazarr?path=/api/movies/wanted", timeout=15
                )
                episodes = services.media_agent.get(
                    "/bazarr?path=/api/episodes/wanted", timeout=15
                )
            except ApiError as exc:
                raise ApiError(503, "bazarr_unavailable", exc.message) from None
            items = []
            for movie in (movies.get("data") or [])[:20]:
                if not isinstance(movie, dict):
                    continue
                items.append({
                    "id": "movie:" + str(movie.get("radarrId") or movie.get("title") or ""),
                    "kind": "movie",
                    "title": movie.get("title") or "",
                    "episode": None,
                    "episodeTitle": movie.get("year"),
                    "languages": [
                        miss.get("name") or miss.get("code2")
                        for miss in movie.get("missing_subtitles") or []
                        if isinstance(miss, dict)
                    ],
                })
            for ep in (episodes.get("data") or [])[:40]:
                if not isinstance(ep, dict):
                    continue
                items.append({
                    "id": "episode:" + str(ep.get("sonarrEpisodeId") or ""),
                    "kind": "episode",
                    "title": ep.get("seriesTitle") or "",
                    "episode": ep.get("episode_number") or "",
                    "episodeTitle": ep.get("episodeTitle") or "",
                    "languages": [
                        miss.get("name") or miss.get("code2")
                        for miss in ep.get("missing_subtitles") or []
                        if isinstance(miss, dict)
                    ],
                })
            self._send(200, {
                "ok": True,
                "items": items,
                "movies_total": movies.get("total") or 0,
                "episodes_total": episodes.get("total") or 0,
            })

        def _subs_sync_start(self) -> None:
            identity = self._identity()
            body = self._body()
            item_id = str(body.get("item_id") or "").strip()
            if not item_id or len(item_id) > 64:
                raise ApiError(400, "item_required", "informe item_id")
            media_source_id = str(body.get("media_source_id") or "").strip() or None
            subtitle_index = to_int(body.get("subtitle_index"))
            if subtitle_index is None or subtitle_index < 0:
                raise ApiError(
                    400,
                    "subtitle_index_required",
                    "informe subtitle_index",
                )
            job = services.subtitle_sync.submit(
                str(identity.get("sub") or ""),
                item_id,
                media_source_id,
                subtitle_index,
            )
            self._send(202, {
                "ok": True,
                "job_id": job["id"],
                "status": job["status"],
                "message": job.get("message"),
            })

        def _subs_sync_status(self, job_id: str) -> None:
            identity = self._identity()
            if not job_id or len(job_id) > 64:
                raise ApiError(404, "job_not_found", "sincronização não encontrada")
            job = services.subtitle_sync.get(
                job_id, str(identity.get("sub") or "")
            )
            if job is None:
                raise ApiError(404, "job_not_found", "sincronização não encontrada")
            self._send(200, {"ok": True, **services.subtitle_sync.public(job)})

        def _require_admin(self):
            if public:
                # No listener público a rota nem existe: não vaza que há admin.
                raise ApiError(404, "not_found", "rota inexistente")
            identity = self._identity()
            if not identity.get("adm"):
                raise ApiError(403, "admin_required", "requer administrador")
            if not self._client_net_ok():
                raise ApiError(
                    403, "admin_lan_only",
                    "administração só a partir da LAN/Tailscale",
                )
            return identity

        def _downloads(self) -> None:
            self._require_admin()
            query = self._query()
            raw = (query.get("status") or ["1"])[0]
            try:
                status_filter = int(raw)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_status", "status precisa ser inteiro") from None
            data = services.media_agent.get(
                f"/arr/pending?status={status_filter}", timeout=45
            )
            items = []
            for item in (data.get("items") or [])[:100]:
                queue = item.get("queue") or {}
                seerr = item.get("seerr") or {}
                items.append({
                    "key": item.get("key"),
                    "kind": item.get("kind"),
                    "title": item.get("title"),
                    "year": item.get("year"),
                    "status": item.get("status"),
                    "profile": item.get("profileName"),
                    "requested_by": seerr.get("requestedBy"),
                    "progress": queue.get("progress"),
                    "eta": queue.get("timeleft"),
                    "error": queue.get("error") or item.get("lastError") or "",
                })
            self._send(200, {
                "ok": True,
                "items": items,
                "seerr_error": data.get("seerrError") or "",
            })

        def _admin_ping(self) -> None:
            identity = self._require_admin()
            self._send(200, {
                "ok": True,
                "user": identity.get("name") or identity["sub"],
                "client": self.client_address[0],
            })

    return Handler


class BffServer(ThreadingHTTPServer):
    """ThreadingHTTPServer que não cospe traceback quando o cliente desiste.

    Cloudflare e o app fecham conexões keep-alive o tempo todo; sem isso o log
    enche de ConnectionResetError sem indicar problema real.
    """

    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def make_server(services: Services, public: bool, host: str = "127.0.0.1", port: int = 8091):
    handler = make_handler(services, public)
    server = BffServer((host, port), handler)
    url = f"http://{host}:{server.server_address[1]}"
    return server, url


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="BFF /api/v1 do app da família")
    parser.add_argument("--host", default=os.getenv("V1_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("V1_PORT", "8091")))
    parser.add_argument(
        "--admin",
        action="store_true",
        help="sobe só o listener de admin em --host/--port",
    )
    parser.add_argument(
        "--admin-host",
        default=os.getenv("V1_ADMIN_HOST", ""),
        help="sobe também o listener de admin preso a este IP da LAN",
    )
    parser.add_argument(
        "--admin-port",
        type=int,
        default=int(os.getenv("V1_ADMIN_PORT", "8092")),
    )
    parser.add_argument(
        "--lan-host",
        default=os.getenv("V1_LAN_HOST", ""),
        help="sobe também o listener de LAN (rotas públicas) neste IP",
    )
    parser.add_argument(
        "--lan-port",
        type=int,
        default=int(os.getenv("V1_LAN_PORT", "8091")),
    )
    parser.add_argument("--log-level", default=os.getenv("V1_LOG_LEVEL", "INFO"))
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    cfg = Config.from_env()
    services = Services(cfg)

    public = not args.admin
    primary, url = make_server(services, public=public, host=args.host, port=args.port)
    log.info("BFF ouvindo em %s (%s)", url, "público" if public else "admin")

    extra = []
    if public and args.admin_host:
        admin_server, admin_url = make_server(
            services, public=False, host=args.admin_host, port=args.admin_port
        )
        thread = threading.Thread(target=admin_server.serve_forever, daemon=True)
        thread.start()
        extra.append((admin_server, thread))
        log.info("admin ouvindo em %s (LAN)", admin_url)

    # Listener de LAN para o app em casa: mesmas rotas públicas (sem admin),
    # para não depender do DNS público nem passar pela Cloudflare no dia a dia.
    if public and args.lan_host:
        lan_server, lan_url = make_server(
            services, public=True, host=args.lan_host, port=args.lan_port
        )
        thread = threading.Thread(target=lan_server.serve_forever, daemon=True)
        thread.start()
        extra.append((lan_server, thread))
        log.info("app na LAN ouvindo em %s", lan_url)

    try:
        primary.serve_forever()
    except KeyboardInterrupt:
        log.info("encerrando")
    finally:
        for server, thread in extra:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        primary.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
