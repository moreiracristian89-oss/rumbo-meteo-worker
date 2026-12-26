"""
Emisor voluntario de notificaciones push FCM (solo datos) para Rumbo Clima 2.0.1.

Reglas estrictas de seguridad y privacidad:
- Envía únicamente mensajes FCM de SOLO DATOS (`title`, `body`, `uid`, `deviceId`, `sound`, `expiresAt`)
  compatibles con `WeatherNotice.parse` (Android) y `worker.js` (Web).
- Respeta consentimiento (`users/{uid}/weatherDevices/{deviceId}`), estado activo (`blocked == False`),
  nivel elegido (`minLevel`: 1 riesgo+urgencias, 2 solo urgencias), filtro espacial y temporal,
  caducidad (30 min) y deduplicación (45 min para eventos en curso; 3 horas para pronóstico de modelos).
- Con `PUSH_ALLOWLIST_EMAILS=*` habilita automáticamente a todo usuario activo que guarde sus lugares
  en la app (sin carga manual de correos). Si un usuario desactiva avisos, cierra sesión o es bloqueado,
  deja de recibir notificaciones automáticamente.
- Limpia automáticamente tokens FCM revocados/inválidos (`UnregisteredError`).
- Registra como enviado solamente lo que FCM acepta. Es independiente de la entrega al teléfono.
"""

from __future__ import annotations

import hashlib
import math
import os
import random
import re
import time
from collections import Counter
from collections.abc import Iterator
from datetime import timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import requests

SMN_API_URL = os.environ.get(
    "SMN_ALERTS_API_URL",
    "https://rumbo-smn-alerts.c7396763.workers.dev/api/alerts",
)
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
RUMBO_ORIGIN = "https://rumbo-clima-ar.web.app"
HAIL_RE = re.compile(r"granizo", re.IGNORECASE)
STORM_RE = re.compile(r"tormenta|lluvias?\s+intensas?|r[aá]fagas\s+fuertes", re.IGNORECASE)
DEDUPE_WINDOW_MS = 45 * 60_000
OUTLOOK_DEDUPE_MS = 180 * 60_000  # 3 horas para pronóstico de modelos (evita repeticiones)
MODEL_CACHE_MS = 30 * 60_000  # consulta a Open-Meteo como máximo cada 30 min por lugar
NOTICE_TTL_MS = 30 * 60_000
MAX_RETRIES = 2
RETRY_BUDGET_S = 45
SMN_MAX_AGE_MS = 10 * 60_000
MODELS = (("GFS", "gfs_seamless"), ("ECMWF", "ecmwf_ifs025"), ("ICON", "icon_seamless"))


def dist_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    dlat = (lat2 - lat1) * 111.195
    dlon = (lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2.0)) * 111.195
    return math.hypot(dlat, dlon)


def point_in_ring(ring: list[list[float]], lat: float, lon: float) -> bool:
    inside = False
    n = len(ring)
    for i in range(1, n):
        y, x = ring[i - 1][0], ring[i - 1][1]
        v, u = ring[i][0], ring[i][1]
        if (
            min(y, v) <= lat <= max(y, v)
            and min(x, u) <= lon <= max(x, u)
            and abs((lon - x) * (v - y) - (lat - y) * (u - x)) < 1e-12
        ):
            return True
        if (y > lat) != (v > lat) and lon < x + ((lat - y) * (u - x)) / (v - y):
            inside = not inside
    return inside


class IncompleteSmnSnapshot(Exception):
    """Sin todas las páginas no se puede descartar que un boletín haya sido cancelado."""


def fetch_active_smn_storm_zones(session: requests.Session, now_ms: int) -> list[dict[str, Any]]:
    """Solo combina páginas completas y recientes de una misma revisión del índice del SMN."""
    headers = {"Origin": RUMBO_ORIGIN, "Accept": "application/json"}
    r0 = session.get(SMN_API_URL, headers=headers, timeout=15)
    r0.raise_for_status()
    first = r0.json()
    revision = first.get("revision", "")
    pages = int(first.get("pages", 1))
    if not 1 <= pages <= 100 or (pages > 1 and not re.fullmatch(r"[a-f0-9]{32}", revision)):
        raise IncompleteSmnSnapshot()
    docs = []
    retried_partial = False
    for page in range(pages):
        try:
            batch = first
            if page:
                rp = session.get(
                    f"{SMN_API_URL}?page={page}&revision={revision}",
                    headers=headers,
                    timeout=15,
                )
                rp.raise_for_status()
                batch = rp.json()
            # El proxy del SMN recupera boletines faltantes en la consulta siguiente.
            # Un solo reintento por ciclo, siempre bajo la misma revisión.
            if (batch.get("partial") is True and not retried_partial
                    and batch.get("page") == page and batch.get("revision") == revision
                    and re.fullmatch(r"[a-f0-9]{32}", revision)):
                retried_partial = True
                rp = session.get(f"{SMN_API_URL}?page={page}&revision={revision}",
                                 headers=headers, timeout=8)
                rp.raise_for_status()
                batch = rp.json()
            if (
                batch.get("page") != page or batch.get("pages") != pages
                or batch.get("revision", "") != revision or batch.get("partial") is not False
                or not isinstance(batch.get("documents"), list)
                or abs(now_ms - int(batch.get("checkedAt", 0))) > SMN_MAX_AGE_MS
            ):
                raise IncompleteSmnSnapshot()
            docs.extend(batch["documents"])
        except (requests.RequestException, TypeError, ValueError, AttributeError) as exc:
            raise IncompleteSmnSnapshot() from exc

    replaced = {rid for d in docs for rid in d.get("replaces", [])}
    zones: list[dict[str, Any]] = []
    seen: set[str] = set()
    for d in docs:
        if d.get("identifier") in replaced:
            continue
        for alert in d.get("alerts", []):
            starts = int(alert.get("startsAtMs", alert.get("startsAt", 0)))
            expires = int(alert.get("expiresAtMs", alert.get("expiresAt", 0)))
            if starts > now_ms or expires <= now_ms:
                continue
            text = f"{alert.get('title', '')} {alert.get('description', '')}"
            has_hail = bool(HAIL_RE.search(text))
            has_storm = has_hail or bool(STORM_RE.search(text))
            if not has_storm:
                continue
            polys = [ring for ring in alert.get("polygons", []) if len(ring) >= 4]
            if not polys:
                continue
            aid = str(alert.get("id", ""))
            kind = "acp" if "/avisocortoplazo/" in aid else "alert"
            key = f"{kind}|{aid}|{starts}|{expires}"
            if key in seen:
                continue
            seen.add(key)
            zones.append(
                {
                    "id": aid,
                    "startsAt": starts,
                    "expiresAt": expires,
                    "kind": kind,
                    "hasHail": has_hail,
                    "severity": str(alert.get("severity", "")),
                    "title": str(alert.get("title", "")),
                    "polygons": polys,
                }
            )
    return zones


# Alias de compatibilidad
fetch_active_smn_hail_zones = fetch_active_smn_storm_zones


def parse_model_consensus(hourly: dict[str, Any], now_ms: int) -> dict[str, Any] | None:
    """Evalúa consenso de 3 modelos (GFS, ECMWF, ICON) en las próximas 3 horas sin inventar probabilidad."""
    times = hourly.get("time")
    if not isinstance(times, list) or not times:
        return None
    best: dict[str, Any] | None = None
    for idx, t_sec in enumerate(times):
        t_ms = int(t_sec) * 1000
        if t_ms <= now_ms - 3_600_000 or t_ms > now_ms + 10_800_000:
            continue
        available = 0
        storms = 0
        hail = 0
        for _, mid in MODELS:
            codes = hourly.get(f"weather_code_{mid}")
            capes = hourly.get(f"cape_{mid}")
            rains = hourly.get(f"precipitation_{mid}")
            code = codes[idx] if isinstance(codes, list) and idx < len(codes) else None
            cape = capes[idx] if isinstance(capes, list) and idx < len(capes) else None
            rain = rains[idx] if isinstance(rains, list) and idx < len(rains) else None
            if code in (96, 99):
                available += 1
                storms += 1
                hail += 1
            elif code in (95, 97) or (
                cape is not None and rain is not None and float(cape) >= 1500.0 and float(rain) >= 1.5
            ):
                available += 1
                storms += 1
            elif code is not None:
                available += 1
        if available == 0:
            continue
        cand = {"available": available, "storms": storms, "hail": hail, "at": t_ms}
        if best is None or (cand["storms"] >= 2, cand["hail"], cand["storms"], cand["available"]) > (
            best["storms"] >= 2,
            best["hail"],
            best["storms"],
            best["available"],
        ):
            best = cand
    return best


def fetch_model_outlooks(
    session: requests.Session,
    place_coords: list[tuple[str, float, float]],
    cached_outlooks: dict[str, Any],
    now_ms: int,
) -> dict[str, Any]:
    """
    Consulta Open-Meteo (GFS+ECMWF+ICON) en lote como máximo cada 30 min por coordenada única
    para proteger la cuota gratuita (máx. ~48 consultas/día).
    """
    updated = {
        k: v
        for k, v in cached_outlooks.items()
        if isinstance(v, dict) and now_ms - int(v.get("fetchedAt", 0)) < MODEL_CACHE_MS
    }
    missing = [(key, lat, lon) for key, lat, lon in place_coords if key not in updated]
    if not missing:
        return updated

    # Lote de hasta 25 coordenadas por pedido HTTP
    for start in range(0, len(missing), 25):
        batch = missing[start : start + 25]
        params = {
            "latitude": ",".join(f"{lat:.2f}" for _, lat, _ in batch),
            "longitude": ",".join(f"{lon:.2f}" for _, _, lon in batch),
            "models": ",".join(mid for _, mid in MODELS),
            "hourly": "weather_code,cape,precipitation",
            "forecast_hours": "4",
            "timeformat": "unixtime",
        }
        try:
            resp = session.get(OPEN_METEO_URL, params=params, timeout=12)
            if not resp.ok:
                continue
            raw = resp.json()
            rows = raw if isinstance(raw, list) else [raw]
            if len(rows) != len(batch):
                continue
            for (key, _, _), row in zip(batch, rows):
                hourly = row.get("hourly") if isinstance(row, dict) else None
                parsed = parse_model_consensus(hourly, now_ms) if isinstance(hourly, dict) else None
                updated[key] = {
                    "fetchedAt": now_ms,
                    "available": parsed["available"] if parsed else 0,
                    "storms": parsed["storms"] if parsed else 0,
                    "hail": parsed["hail"] if parsed else 0,
                }
        except Exception:
            continue
    return updated


def evaluate_place_event(
    place: dict[str, Any],
    cells: list[dict[str, Any]],
    smn_zones: list[dict[str, Any]],
    reports: list[dict[str, Any]],
    now_ms: int,
    model_outlook: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """El primer candidato tiene la mayor prioridad antes de deduplicar."""
    return next(_place_events(place, cells, smn_zones, reports, now_ms, model_outlook), None)


def _smn_event(zone: dict[str, Any], name: str, now_ms: int) -> dict[str, Any]:
    urgent = zone["kind"] == "acp"
    hail = zone.get("hasHail", False)
    severity = str(zone.get("severity", ""))
    label = {"Extreme": "roja", "Severe": "naranja", "Moderate": "amarilla"}.get(severity)
    headline = "Aviso inmediato SMN" if urgent else "Alerta SMN"
    if label and not urgent:
        headline = f"Alerta {label} del SMN"
    danger = "tormentas con posible granizo" if hail else "tormentas fuertes o lluvias intensas"
    # Un ACP nuevo o un cambio de nivel deben poder pasar aun durante la ventana anterior.
    identity = f"{zone.get('id', '')}|{zone.get('startsAt', 0)}|{severity}"
    return {
        "level": 2 if urgent else 1,
        "eventKey": ("" if hail else "storm_") + ("smn_acp" if urgent else "smn_alert"),
        "bulletin": hashlib.sha256(identity.encode()).hexdigest()[:24],
        "dedupeMs": DEDUPE_WINDOW_MS,
        "expiresAt": zone.get("expiresAt", now_ms + NOTICE_TTL_MS),
        "title": f"{headline} · {name}",
        "body": f"El SMN advierte sobre {danger} en {name}.",
    }


def _place_events(
    place: dict[str, Any],
    cells: list[dict[str, Any]],
    smn_zones: list[dict[str, Any]],
    reports: list[dict[str, Any]],
    now_ms: int,
    model_outlook: dict[str, Any] | None,
) -> Iterator[dict[str, Any]]:
    name = str(place.get("name", "")).strip()[:32]
    lat = float(place["lat"])
    lon = float(place["lon"])
    if not name:
        return
    severity = {"Extreme": 4, "Severe": 3, "Moderate": 2, "Minor": 1}
    local_zones = sorted(
        (z for z in smn_zones
         if z.get("startsAt", 0) <= now_ms < z.get("expiresAt", now_ms + NOTICE_TTL_MS)
         and any(point_in_ring(ring, lat, lon) for ring in z["polygons"])),
        key=lambda z: (severity.get(z.get("severity"), 0), z.get("hasHail", False), z.get("startsAt", 0)),
        reverse=True,
    )
    for zone in local_zones:
        if zone["kind"] == "acp":
            yield _smn_event(zone, name, now_ms)

    # 1. Nivel 2 (Urgente): Reporte comunitario de GRANIZO confirmado por >= 2 personas (confirmCount >= 1) en <= 20 km
    confirmed_hail: list[tuple[float, dict[str, Any]]] = []
    for rep in reports:
        if rep.get("hidden"):
            continue
        if rep.get("kind") not in ("hail_small", "hail_large"):
            continue
        if int(rep.get("expiresAt", 0)) <= now_ms or int(rep.get("createdAt", 0)) > now_ms:
            continue
        if int(rep.get("confirmCount", 0)) < 1:
            continue
        d = dist_km(lat, lon, float(rep["lat"]), float(rep["lon"]))
        if d <= 20.0:
            confirmed_hail.append((d, rep))
    if confirmed_hail:
        confirmed_hail.sort(key=lambda item: (item[0], -int(item[1].get("createdAt", 0))))
        d_km, rep = confirmed_hail[0]
        total_people = int(rep.get("confirmCount", 0)) + 1
        size_txt = "granizo grande" if rep.get("kind") == "hail_large" else "granizo"
        where = "en la zona" if d_km < 2.0 else f"a ~{round(d_km)} km"
        yield {
            "level": 2,
            "eventKey": "report",
            "expiresAt": rep["expiresAt"],
            "dedupeMs": DEDUPE_WINDOW_MS,
            "title": f"Piedra reportada · {name}",
            "body": f"{total_people} usuarios reportaron {size_txt} {where} de {name}. Abrí Rumbo y consultá el SMN.",
        }

    for zone in local_zones:
        if zone["kind"] == "alert":
            yield _smn_event(zone, name, now_ms)

    # 4. Nivel 1 (Riesgo): Célula GOES-19 con tope muy frío (<= -65 °C) y rayos en aumento/intensos en <= 25 km
    near_hail_cells: list[tuple[float, dict[str, Any]]] = []
    near_storm_cells: list[tuple[float, dict[str, Any]]] = []
    for c in cells:
        if not now_ms - 15 * 60_000 < int(c.get("at", 0)) <= now_ms + 30_000:
            continue
        flashes = int(c.get("flashes", 0))
        d = dist_km(lat, lon, float(c["lat"]), float(c["lon"]))
        if d > 25.0:
            continue
        if c.get("cold") and (c.get("trend") == "rising" or flashes >= 15):
            near_hail_cells.append((d, c))
        elif flashes >= 25 or (c.get("trend") == "rising" and flashes >= 12):
            near_storm_cells.append((d, c))

    if near_hail_cells:
        near_hail_cells.sort(key=lambda item: item[0])
        d_km, cell = near_hail_cells[0]
        where = "sobre" if d_km < 3.0 else f"a ~{round(d_km)} km de"
        yield {
            "level": 1,
            "eventKey": "satellite",
            "expiresAt": int(cell["at"]) + 15 * 60_000,
            "dedupeMs": DEDUPE_WINDOW_MS,
            "title": f"Posible granizo · {name}",
            "body": f"Tormenta eléctrica con tope muy frío {where} {name} (estimación satelital, no confirma piedra).",
        }

    # 5. Nivel 1 (Riesgo): Reporte comunitario confirmado de tormenta / lluvia intensa / inundación en <= 15 km
    confirmed_storm_reps: list[tuple[float, dict[str, Any]]] = []
    storm_kind_labels = {
        "storm": "tormenta eléctrica",
        "heavy_rain": "lluvia intensa",
        "flood": "ruta inundada",
    }
    for rep in reports:
        if rep.get("hidden"):
            continue
        if rep.get("kind") not in storm_kind_labels:
            continue
        if int(rep.get("expiresAt", 0)) <= now_ms or int(rep.get("createdAt", 0)) > now_ms:
            continue
        if int(rep.get("confirmCount", 0)) < 1:
            continue
        d = dist_km(lat, lon, float(rep["lat"]), float(rep["lon"]))
        if d <= 15.0:
            confirmed_storm_reps.append((d, rep))
    if confirmed_storm_reps:
        confirmed_storm_reps.sort(key=lambda item: (item[0], -int(item[1].get("createdAt", 0))))
        d_km, rep = confirmed_storm_reps[0]
        total_people = int(rep.get("confirmCount", 0)) + 1
        kind_txt = storm_kind_labels[rep["kind"]]
        where = "en la zona" if d_km < 2.0 else f"a ~{round(d_km)} km"
        yield {
            "level": 1,
            "eventKey": "storm_report",
            "expiresAt": rep["expiresAt"],
            "dedupeMs": DEDUPE_WINDOW_MS,
            "title": f"Tormenta reportada · {name}",
            "body": f"{total_people} usuarios reportaron {kind_txt} {where} de {name}.",
        }

    # 6. Nivel 1 (Riesgo): Célula GOES-19 de tormenta eléctrica fuerte cercana (<= 25 km)
    if near_storm_cells:
        near_storm_cells.sort(key=lambda item: item[0])
        d_km, c = near_storm_cells[0]
        flashes = int(c.get("flashes", 0))
        where = "sobre" if d_km < 3.0 else f"a ~{round(d_km)} km de"
        yield {
            "level": 1,
            "eventKey": "storm_satellite",
            "expiresAt": int(c["at"]) + 15 * 60_000,
            "dedupeMs": DEDUPE_WINDOW_MS,
            "title": f"Tormenta fuerte cerca · {name}",
            "body": f"Alta actividad eléctrica ({flashes} rayos/10 min) {where} {name} según satélite GOES-19.",
        }

    # 7. Nivel 1 (Riesgo): Consenso de 3 modelos (GFS/ECMWF/ICON) para próximas 3 horas (>= 2 modelos coinciden)
    if isinstance(model_outlook, dict):
        avail = int(model_outlook.get("available", 0))
        storms = int(model_outlook.get("storms", 0))
        hail = int(model_outlook.get("hail", 0))
        if avail >= 2 and storms >= 2:
            if hail >= 1:
                yield {
                    "level": 1,
                    "eventKey": "storm_outlook",
                    "dedupeMs": OUTLOOK_DEDUPE_MS,
                    "title": f"Tormenta con posible granizo · {name}",
                    "body": f"{storms} de {avail} modelos prevén tormenta fuerte ({hail} con posible granizo) en las próximas 3 h en {name}.",
                }
                return
            yield {
                "level": 1,
                "eventKey": "storm_outlook",
                "dedupeMs": OUTLOOK_DEDUPE_MS,
                "title": f"Probable tormenta fuerte · {name}",
                "body": f"{storms} de {avail} modelos (GFS, ECMWF, ICON) prevén tormenta fuerte en las próximas 3 h en {name}.",
            }


def build_data_payload(
    uid: str,
    device_id: str,
    event: dict[str, Any],
    sound: bool,
    now_ms: int,
) -> dict[str, str]:
    """Payload FCM estrictamente de solo datos conforme al contrato de Android y Web."""
    return {
        "title": str(event["title"])[:100],
        "body": str(event["body"])[:400],
        "uid": uid,
        "deviceId": device_id,
        "sound": "1" if sound else "0",
        "expiresAt": str(min(now_ms + NOTICE_TTL_MS, int(event.get("expiresAt", now_ms + NOTICE_TTL_MS)))),
    }


def plan_notifications(
    users_by_uid: dict[str, dict[str, Any]],
    devices: list[dict[str, Any]],
    cells: list[dict[str, Any]],
    smn_zones: list[dict[str, Any]],
    reports: list[dict[str, Any]],
    dedupe_map: dict[str, int],
    now_ms: int,
    allowlist_emails: set[str] | None = None,
    model_outlooks: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """
    El segundo valor conserva solo aceptaciones previas vigentes. Cada elemento del plan
    aporta su dedupeKey recién cuando FCM acepta el mensaje.
    """
    accepted: dict[str, int] = {}
    for k, v in dedupe_map.items():
        window = OUTLOOK_DEDUPE_MS if k.endswith("|storm_outlook") else DEDUPE_WINDOW_MS
        if 0 <= now_ms - int(v) < window:
            accepted[k] = int(v)

    planned: list[dict[str, Any]] = []
    pending_places: set[str] = set()
    outlooks = model_outlooks or {}

    for dev in devices:
        uid = str(dev.get("uid", ""))
        device_id = str(dev.get("deviceId", ""))
        token = str(dev.get("token", ""))
        user = users_by_uid.get(uid)
        if not user or user.get("blocked") is not False:
            continue
        email = str(user.get("email", "")).strip().lower()
        if allowlist_emails is not None and "*" not in allowlist_emails and email not in allowlist_emails:
            continue
        if len(token) < 20 or not device_id:
            continue
        min_level = int(dev.get("minLevel", 1))
        sound = bool(dev.get("sound", True))
        places = dev.get("places", [])
        if not isinstance(places, list):
            continue

        for place in places[:3]:
            if not isinstance(place, dict) or "lat" not in place or "lon" not in place:
                continue
            place_key = f"{float(place['lat']):.2f},{float(place['lon']):.2f}"
            target = f"{uid}|{device_id}|{place_key}"
            if target in pending_places:
                continue
            for index, event in enumerate(_place_events(
                place, cells, smn_zones, reports, now_ms, outlooks.get(place_key)
            )):
                if event["level"] < min_level:
                    break
                # Si el evento principal ya se envió, revisar los otros boletines
                # oficiales sin generar una cascada de avisos de menor relevancia.
                bulletin = event.get("bulletin")
                if index and not bulletin and event["level"] < 2:
                    continue
                dedupe_key = f"{target}|{event['eventKey']}"
                if bulletin:
                    dedupe_key += f"|{bulletin}"
                if dedupe_key in accepted:
                    continue
                pending_places.add(target)
                planned.append({
                    "uid": uid,
                    "deviceId": device_id,
                    "token": token,
                    "platform": str(dev.get("platform", "android")),
                    "data": build_data_payload(uid, device_id, event, sound, now_ms),
                    "dedupeKey": dedupe_key,
                })
                break
    return planned, accepted


def _retry_delay(exc: Exception, attempt: int, now_ms: int) -> float | None:
    """Segundos hasta el próximo intento. None indica un error no transitorio."""
    response = getattr(exc, "http_response", None)
    if response is None:
        response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    code = getattr(exc, "code", None)
    quota = status == 429 or code == "RESOURCE_EXHAUSTED"
    network = (TimeoutError, ConnectionError, requests.Timeout, requests.ConnectionError)
    if not (
        quota or status in (408, 500, 502, 503, 504)
        or code in ("ABORTED", "DEADLINE_EXCEEDED", "INTERNAL", "UNAVAILABLE")
        or isinstance(exc, network) or isinstance(getattr(exc, "cause", None), network)
    ):
        return None
    minimum = 60 if quota else 10
    backoff = minimum * 2**attempt + random.uniform(0, 1)
    value = getattr(response, "headers", {}).get("Retry-After")
    if value:
        try:
            if value.isdigit():
                return max(backoff, float(int(value)))
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(backoff, date.timestamp() - now_ms / 1000)
        except (TypeError, ValueError, OverflowError):
            pass
    return backoff


def _send_batch(
    db: Any,
    planned: list[dict[str, Any]],
    snapshots: dict[tuple[str, str], Any],
    accepted: dict[str, int],
    retry_at: dict[str, int],
    now_ms: int,
) -> dict[str, Any]:
    """Una ronda para todos antes de esperar. Solo el SDK confirma la aceptación.

    La espera tiene un límite común por lote. Un Retry-After largo se conserva
    aparte para la próxima corrida, sin bloquear otros boletines del lugar.
    """
    from firebase_admin import messaging
    from google.api_core.exceptions import FailedPrecondition, NotFound

    start = time.monotonic()
    counters: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    revoked: set[tuple[str, str]] = set()
    pending = planned
    for attempt in range(MAX_RETRIES + 1):
        later = []
        for item in pending:
            key = item["dedupeKey"]
            target = (item["uid"], item["deviceId"])
            snap = snapshots[target]
            if target in revoked:
                counters["skipped"] += 1
                continue
            if not attempt and retry_at.get(key, 0) > now_ms:
                counters["deferred"] += 1
                continue
            if attempt:
                # Se pudo revocar el permiso o cambiar la cuenta durante el backoff.
                try:
                    current = snap.reference.get()
                    user = snap.reference.parent.parent.get()
                    if (not current.exists or current.update_time != snap.update_time
                            or not user.exists or (user.to_dict() or {}).get("blocked") is not False):
                        counters["skipped"] += 1
                        continue
                except Exception:
                    errors["subscription_check_failed"] += 1
                    counters["failed"] += 1
                    continue
            current_ms = now_ms + int((time.monotonic() - start) * 1000)
            ttl_ms = int(item["data"]["expiresAt"]) - current_ms
            if ttl_ms < 1000:
                counters["skipped"] += 1
                continue
            if attempt:
                counters["retried"] += 1
            retry_at.pop(key, None)
            try:
                msg = messaging.Message(
                    token=item["token"],
                    data=item["data"],
                    android=messaging.AndroidConfig(priority="high", ttl=timedelta(milliseconds=ttl_ms)),
                    webpush=messaging.WebpushConfig(headers={"TTL": str(ttl_ms // 1000)}),
                )
                messaging.send(msg)
            except messaging.UnregisteredError:
                revoked.add(target)
                # Una precondición atómica impide borrar una inscripción renovada.
                try:
                    snap.reference.delete(option=db.write_option(last_update_time=snap.update_time))
                    counters["prunedTokens"] += 1
                except (FailedPrecondition, NotFound):
                    counters["skipped"] += 1
                except Exception:
                    errors["token_cleanup_failed"] += 1
                    counters["failed"] += 1
            except Exception as exc:
                # Los logs de Actions son públicos. No imprimir jamás el mensaje del SDK.
                elapsed = time.monotonic() - start
                timestamp = now_ms + int(elapsed * 1000)
                delay = _retry_delay(exc, attempt, timestamp)
                if delay is None:
                    errors["fcm_permanent"] += 1
                    counters["failed"] += 1
                    continue
                due = timestamp + math.ceil(delay * 1000)
                retry_at[key] = due
                if (attempt < MAX_RETRIES and elapsed + delay <= RETRY_BUDGET_S
                        and due + 1000 < int(item["data"]["expiresAt"])):
                    later.append(item)
                else:
                    errors["fcm_transient"] += 1
                    counters["failed"] += 1
            else:
                accepted[key] = now_ms + int((time.monotonic() - start) * 1000)
                counters["sent"] += 1
        if not later:
            break
        next_time = max(retry_at[m["dedupeKey"]] for m in later)
        wait = (next_time - now_ms) / 1000 - (time.monotonic() - start)
        if wait > 0:
            time.sleep(wait)
        pending = later
    return {
        **{k: counters[k] for k in ("sent", "retried", "failed", "prunedTokens", "skipped", "deferred")},
        "errors": [f"{key}: {count}" for key, count in sorted(errors.items())],
    }


def dispatch_fcm_alerts(
    db: Any,
    session: requests.Session,
    cells: list[dict[str, Any]],
    now_ms: int,
    allowlist_emails: set[str] | None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Lee suscripciones activas en Firestore, evalúa SMN + reportes + GOES-19 + 3 modelos y despacha FCM solo-datos."""
    from google.cloud.firestore_v1.base_query import FieldFilter

    started_at = time.monotonic()
    smn_status = "ok"
    try:
        smn_zones = fetch_active_smn_storm_zones(session, now_ms)
    except IncompleteSmnSnapshot:
        smn_zones = []
        smn_status = "partial"
    except Exception:
        smn_zones = []
        smn_status = "unavailable"

    reports: list[dict[str, Any]] = []
    # Consulta por índice simple (expiresAt > now_ms) y filtrado de hidden en memoria (sin índice compuesto extra)
    for snap in db.collection("reports").where(filter=FieldFilter("expiresAt", ">", now_ms)).stream():
        d = snap.to_dict() or {}
        if d.get("hidden") is True:
            continue
        d["id"] = snap.id
        reports.append(d)

    devices: list[dict[str, Any]] = []
    user_uids: set[str] = set()
    for snap in db.collection_group("weatherDevices").stream():
        parent_user = snap.reference.parent.parent
        if parent_user is None:
            continue
        uid = parent_user.id
        user_uids.add(uid)
        d = snap.to_dict() or {}
        d["uid"] = uid
        d["deviceId"] = snap.id
        d["_snap"] = snap
        devices.append(d)

    users_by_uid: dict[str, dict[str, Any]] = {}
    for uid in user_uids:
        usnap = db.collection("users").document(uid).get()
        if usnap.exists:
            users_by_uid[uid] = usnap.to_dict() or {}

    state_ref = db.document("weatherFeed/pushState")
    state_snap = state_ref.get()
    state_data = state_snap.to_dict() if state_snap.exists else {}
    dedupe_map = (state_data or {}).get("sent", {})
    retry_at = {k: v for k, v in (state_data or {}).get("retryAt", {}).items() if v > now_ms}
    cached_outlooks = (state_data or {}).get("modelOutlooks", {})

    # Recolectar coordenadas únicas de usuarios activos y permitidos con minLevel == 1 para consulta cada 30 min
    unique_places: dict[str, tuple[float, float]] = {}
    for dev in devices:
        user = users_by_uid.get(dev["uid"])
        if not user or user.get("blocked") is not False:
            continue
        email = str(user.get("email", "")).strip().lower()
        if allowlist_emails is not None and "*" not in allowlist_emails and email not in allowlist_emails:
            continue
        if int(dev.get("minLevel", 1)) > 1:
            continue
        for p in dev.get("places", [])[:3]:
            if isinstance(p, dict) and "lat" in p and "lon" in p:
                lat, lon = float(p["lat"]), float(p["lon"])
                unique_places[f"{lat:.2f},{lon:.2f}"] = (lat, lon)

    model_outlooks = fetch_model_outlooks(
        session=session,
        place_coords=[(k, v[0], v[1]) for k, v in unique_places.items()],
        cached_outlooks=cached_outlooks if isinstance(cached_outlooks, dict) else {},
        now_ms=now_ms,
    )

    # Un ACP puede vencer durante la consulta de modelos y suscripciones.
    now_ms += int((time.monotonic() - started_at) * 1000)
    smn_zones = [z for z in smn_zones if z["expiresAt"] > now_ms]
    planned, accepted = plan_notifications(
        users_by_uid=users_by_uid,
        devices=devices,
        cells=cells,
        smn_zones=smn_zones,
        reports=reports,
        dedupe_map=dedupe_map,
        now_ms=now_ms,
        allowlist_emails=allowlist_emails,
        model_outlooks=model_outlooks,
    )

    snapshots = {(d["uid"], d["deviceId"]): d["_snap"] for d in devices}
    stats = _send_batch(db, [] if dry_run else planned, snapshots, accepted, retry_at, now_ms)
    if not dry_run:
        state_ref.set({
            "updatedAt": now_ms, "sent": accepted, "retryAt": retry_at, "modelOutlooks": model_outlooks,
        })
    coverage = [model_outlooks.get(k, {}).get("available", 0) for k in unique_places]
    missing = sum(n < 2 for n in coverage)
    partial_models = sum(2 <= n < len(MODELS) for n in coverage)
    return {
        **stats,
        "partial": smn_status != "ok" or bool(missing or partial_models or stats["failed"] or stats["deferred"]),
        "smnStatus": smn_status,
        "devicesChecked": len(devices),
        "smnZonesActive": len(smn_zones),
        "liveReportsChecked": len(reports),
        "modelPlacesChecked": len(unique_places),
        "modelPlacesUnavailable": missing,
        "modelPlacesPartial": partial_models,
        "planned": len(planned),
    }


def send_test_push_for_email(
    db: Any,
    target_email: str,
    allowlist_emails: set[str],
    now_ms: int,
) -> dict[str, Any]:
    """
    Envía una notificación FCM solo-datos de prueba únicamente a los dispositivos
    activos de `target_email` (si está autorizado en `allowlist_emails`),
    sin escribir datos falsos en `weatherFeed/latest`.
    """
    from google.cloud.firestore_v1.base_query import FieldFilter

    started_at = time.monotonic()
    clean_email = target_email.strip().lower()
    if not clean_email or ("*" not in allowlist_emails and clean_email not in allowlist_emails):
        return {"matchedUsers": 0, "sent": 0, "errors": ["Correo no autorizado en PUSH_ALLOWLIST_EMAILS"]}

    matched_users = 0
    planned = []
    snapshots = {}

    for usnap in db.collection("users").where(filter=FieldFilter("email", "==", clean_email)).stream():
        udata = usnap.to_dict() or {}
        if udata.get("blocked") is not False:
            continue
        matched_users += 1
        uid = usnap.id
        for dsnap in usnap.reference.collection("weatherDevices").stream():
            dev = dsnap.to_dict() or {}
            token = str(dev.get("token", ""))
            if len(token) < 20:
                continue
            places = [str(p.get("name", "")).strip() for p in dev.get("places", []) if isinstance(p, dict) and p.get("name")]
            places_txt = ", ".join(places[:3])
            body = (
                f"Notificación de prueba recibida con la app cerrada. Lugares activos: {places_txt}."
                if places_txt
                else "Notificación de prueba recibida con la app cerrada. Tus avisos están activos."
            )
            payload = build_data_payload(
                uid=uid,
                device_id=dsnap.id,
                event={"title": "Prueba de aviso · Rumbo Clima", "body": body},
                sound=bool(dev.get("sound", True)),
                now_ms=now_ms,
            )
            payload["expiresAt"] = str(now_ms + 15 * 60_000)
            snapshots[(uid, dsnap.id)] = dsnap
            planned.append({
                "uid": uid, "deviceId": dsnap.id, "token": token,
                "data": payload, "dedupeKey": f"{uid}|{dsnap.id}|test",
            })
    now_ms += int((time.monotonic() - started_at) * 1000)
    return {"matchedUsers": matched_users, **_send_batch(db, planned, snapshots, {}, {}, now_ms)}
