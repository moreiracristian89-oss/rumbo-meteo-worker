#!/usr/bin/env python3
"""
Procesador de tormentas GOES-19 (GLM-L2-LCFA + ABI-L2-ACHAF + ABI-L2-ACHTF) para Rumbo Clima 2.0.

Por defecto corre en modo solo lectura (--dry-run):
- Consulta el bucket público anónimo de NOAA GOES-19 en AWS S3 (sin credenciales ni cargos).
- Agrupa rayos GLM (cada 20 s) de los últimos 30 minutos dentro de Argentina (-59..-18, -78..-49).
- Estima trayectoria, velocidad, tendencia y calidad de cada célula eléctrica (rechaza saltos > 140 km/h).
- Cruza altura (ACHAF) y temperatura de tope nuboso (ACHTF) usando proyección geostacionaria + DQF == 0.
- Genera el payload exacto del contrato `weatherFeed/latest` (pushActive = false).
- NO escribe en Firestore ni envía notificaciones FCM salvo uso explícito de --publish.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import multiprocessing
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any

import h5py
import numpy as np
import requests
from pyproj import CRS, Transformer

GOES_BUCKET = "https://noaa-goes19.s3.amazonaws.com"
ARG_LAT_MIN, ARG_LAT_MAX = -59.0, -18.0
ARG_LON_MIN, ARG_LON_MAX = -78.0, -49.0
CLUSTER_RADIUS_KM = 25.0
COLD_TOP_KELVIN = 208.15  # -65 °C
S3_NS = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
START_RE = re.compile(r"_s(\d{4})(\d{3})(\d{2})(\d{2})(\d{2})\d_")


def parse_goes_start_ms(key: str) -> int | None:
    m = START_RE.search(key)
    if not m:
        return None
    year, doy, hh, mm, ss = map(int, m.groups())
    dt = datetime(year, 1, 1, tzinfo=timezone.utc) + timedelta(
        days=doy - 1, hours=hh, minutes=mm, seconds=ss
    )
    return int(dt.timestamp() * 1000)


def _get_with_retry(session: requests.Session, url: str, params: dict[str, Any] | None = None, timeout: int = 20) -> requests.Response:
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            resp = session.get(url, params=params, timeout=timeout, headers={"Connection": "close"} if attempt > 0 else None)
            resp.raise_for_status()
            return resp
        except Exception as exc:
            last_exc = exc
            time.sleep(0.4)
    assert last_exc is not None
    raise last_exc


def list_s3_keys(session: requests.Session, product: str, dt_utc: datetime) -> list[str]:
    prefix = f"{product}/{dt_utc.year:04d}/{dt_utc.timetuple().tm_yday:03d}/{dt_utc.hour:02d}/"
    keys: list[str] = []
    token: str | None = None
    while True:
        params = {"list-type": "2", "prefix": prefix}
        if token:
            params["continuation-token"] = token
        resp = _get_with_retry(session, GOES_BUCKET, params=params, timeout=15)
        root = ET.fromstring(resp.text)
        for content in root.findall("s3:Contents", S3_NS):
            key_el = content.find("s3:Key", S3_NS)
            if key_el is not None and key_el.text and key_el.text.endswith(".nc"):
                keys.append(key_el.text)
        truncated = root.findtext("s3:IsTruncated", default="false", namespaces=S3_NS)
        if truncated.lower() != "true":
            break
        token = root.findtext("s3:NextContinuationToken", default=None, namespaces=S3_NS)
        if not token:
            break
    return keys


def list_recent_keys(
    session: requests.Session, product: str, now_utc: datetime, minutes: int
) -> list[tuple[int, str]]:
    cutoff_ms = int((now_utc - timedelta(minutes=minutes)).timestamp() * 1000)
    hours = {
        now_utc.replace(minute=0, second=0, microsecond=0),
        (now_utc - timedelta(hours=1)).replace(minute=0, second=0, microsecond=0),
    }
    matched: list[tuple[int, str]] = []
    for hour_dt in sorted(hours):
        for key in list_s3_keys(session, product, hour_dt):
            ts = parse_goes_start_ms(key)
            if ts is not None and cutoff_ms <= ts <= int(now_utc.timestamp() * 1000):
                matched.append((ts, key))
    # Una retransmisión no es otra observación.
    return sorted(dict(sorted(matched)).items())


def fetch_nc_bytes(session: requests.Session, key: str, timeout: int = 25) -> bytes:
    return _get_with_retry(session, f"{GOES_BUCKET}/{key}", timeout=timeout).content


def read_glm_flashes(raw: bytes, file_ts_ms: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    with h5py.File(io.BytesIO(raw), "r") as ds:
        if not all(k in ds for k in ("flash_lat", "flash_lon", "flash_quality_flag")):
            raise ValueError("GLM incompleto")
        lat = np.asarray(ds["flash_lat"][:], dtype=np.float64)
        lon = np.asarray(ds["flash_lon"][:], dtype=np.float64)
        valid = np.asarray(ds["flash_quality_flag"][:]) == 0
        in_ar = (
            valid
            & np.isfinite(lat)
            & np.isfinite(lon)
            & (lat >= ARG_LAT_MIN)
            & (lat <= ARG_LAT_MAX)
            & (lon >= ARG_LON_MIN)
            & (lon <= ARG_LON_MAX)
        )
        lat = lat[in_ar]
        lon = lon[in_ar]
        ts = np.full(lat.shape, file_ts_ms, dtype=np.int64)
        return lat, lon, ts


def dist_bearing_km(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, float]:
    dlat = (lat2 - lat1) * 111.195
    dlon = (lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2.0)) * 111.195
    dist = math.hypot(dlat, dlon)
    bearing = (math.degrees(math.atan2(dlon, dlat)) + 360.0) % 360.0
    return dist, bearing


def cluster_flashes(
    lats: np.ndarray, lons: np.ndarray, times: np.ndarray, radius_km: float = CLUSTER_RADIUS_KM
) -> list[dict[str, Any]]:
    n = len(lats)
    if n == 0:
        return []
    # Agrupación eficiente mediante celdas de grilla de ~25 km + componentes conexas
    cell_deg_lat = radius_km / 111.195
    buckets: dict[tuple[int, int], list[int]] = {}
    for i in range(n):
        cos_lat = max(0.25, math.cos(math.radians(float(lats[i]))))
        cell_deg_lon = radius_km / (111.195 * cos_lat)
        gx = int(math.floor(float(lons[i]) / cell_deg_lon))
        gy = int(math.floor(float(lats[i]) / cell_deg_lat))
        buckets.setdefault((gx, gy), []).append(i)

    visited: set[tuple[int, int]] = set()
    clusters: list[dict[str, Any]] = []
    for key in buckets:
        if key in visited:
            continue
        stack = [key]
        visited.add(key)
        indices: list[int] = []
        while stack:
            cx, cy = stack.pop()
            indices.extend(buckets[(cx, cy)])
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nb = (cx + dx, cy + dy)
                    if nb in buckets and nb not in visited:
                        visited.add(nb)
                        stack.append(nb)
        if not indices:
            continue
        sub_lat = lats[indices]
        sub_lon = lons[indices]
        sub_t = times[indices]
        c_lat = float(np.mean(sub_lat))
        c_lon = float(np.mean(sub_lon))
        dists = [dist_bearing_km(c_lat, c_lon, float(a), float(b))[0] for a, b in zip(sub_lat, sub_lon)]
        rad = float(np.clip(max(6.0, float(np.percentile(dists, 85)) + 4.0), 4.0, 45.0))
        clusters.append(
            {
                "lat": c_lat,
                "lon": c_lon,
                "at": int(np.max(sub_t)),
                "flashes": len(indices),
                "radius": round(rad, 1),
            }
        )
    clusters.sort(key=lambda c: c["flashes"], reverse=True)
    return clusters[:150]


def _scalar_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    arr = np.asarray(val)
    return float(arr.reshape(-1)[0]) if arr.size else default


def _scalar_str(val: Any) -> str:
    arr = np.asarray(val)
    item = arr.reshape(-1)[0] if arr.size else val
    return item.decode("utf-8", "ignore") if isinstance(item, (bytes, bytearray, np.bytes_)) else str(item)


def load_abi_sampler(raw: bytes, var_name: str):
    """Devuelve un lector (lat, lon) -> (min_val, max_val) válido usando DQF == 0 y proyección GOES."""
    ds = h5py.File(io.BytesIO(raw), "r")
    proj = ds["goes_imager_projection"]
    h_sat = _scalar_float(proj.attrs["perspective_point_height"])
    lon_0 = _scalar_float(proj.attrs["longitude_of_projection_origin"])
    a = _scalar_float(proj.attrs["semi_major_axis"])
    b = _scalar_float(proj.attrs["semi_minor_axis"])
    sweep = _scalar_str(proj.attrs["sweep_angle_axis"])

    crs_geos = CRS.from_proj4(
        f"+proj=geos +h={h_sat} +lon_0={lon_0} +sweep={sweep} +a={a} +b={b} +units=m +no_defs"
    )
    to_geos = Transformer.from_crs("EPSG:4326", crs_geos, always_xy=True)

    x_var = ds["x"]
    y_var = ds["y"]
    x_scale = _scalar_float(x_var.attrs.get("scale_factor"), 1.0)
    x_offset = _scalar_float(x_var.attrs.get("add_offset"), 0.0)
    y_scale = _scalar_float(y_var.attrs.get("scale_factor"), 1.0)
    y_offset = _scalar_float(y_var.attrs.get("add_offset"), 0.0)
    xs = (np.asarray(x_var[:], dtype=np.float64) * x_scale + x_offset) * h_sat
    ys = (np.asarray(y_var[:], dtype=np.float64) * y_scale + y_offset) * h_sat

    v = ds[var_name]
    v_scale = _scalar_float(v.attrs.get("scale_factor"), 1.0)
    v_offset = _scalar_float(v.attrs.get("add_offset"), 0.0)
    v_fill_raw = v.attrs.get("_FillValue", None)
    v_fill = np.asarray(v_fill_raw).reshape(-1)[0] if v_fill_raw is not None else None
    dqf = ds["DQF"] if "DQF" in ds else None

    def sample(lat: float, lon: float, half_px: int = 3) -> tuple[float | None, float | None]:
        gx, gy = to_geos.transform(lon, lat)
        if not (math.isfinite(gx) and math.isfinite(gy)):
            return None, None
        ix = int(np.argmin(np.abs(xs - gx)))
        iy = int(np.argmin(np.abs(ys - gy)))
        if abs(xs[ix] - gx) > 35_000 or abs(ys[iy] - gy) > 35_000:
            return None, None
        y0, y1 = max(0, iy - half_px), min(len(ys), iy + half_px + 1)
        x0, x1 = max(0, ix - half_px), min(len(xs), ix + half_px + 1)
        patch = np.asarray(v[y0:y1, x0:x1])
        mask = np.ones(patch.shape, dtype=bool)
        if v_fill is not None:
            mask &= patch != v_fill
        if dqf is not None:
            mask &= np.asarray(dqf[y0:y1, x0:x1]) == 0
        if not np.any(mask):
            return None, None
        vals = patch[mask].astype(np.float64) * v_scale + v_offset
        vals = vals[np.isfinite(vals)]
        if vals.size == 0:
            return None, None
        return float(np.min(vals)), float(np.max(vals))

    return ds, sample


def angle_diff_deg(a: float, b: float) -> float:
    return abs(((a - b) + 180.0) % 360.0 - 180.0)


def build_weather_feed(
    window_minutes: int = 30,
    max_glm_files: int = 90,
    force_abi: bool = False,
    checkpoint=None,
) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    now_ms = int(now_utc.timestamp() * 1000)
    session = requests.Session()
    session.headers["User-Agent"] = "RumboClima-GOES19-Worker/2.0.1 (+https://rumbo-clima-ar.web.app)"

    glm_keys = list_recent_keys(session, "GLM-L2-LCFA", now_utc, minutes=window_minutes)
    if len(glm_keys) > max_glm_files:
        glm_keys = glm_keys[-max_glm_files:]

    partial = False
    observed: set[int] = set()
    lat_parts: list[np.ndarray] = []
    lon_parts: list[np.ndarray] = []
    ts_parts: list[np.ndarray] = []

    if glm_keys:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = {pool.submit(fetch_nc_bytes, session, key, 15): (ts, key) for ts, key in glm_keys}
            for fut in as_completed(futs):
                ts, _ = futs[fut]
                try:
                    raw = fut.result()
                    la, lo, ti = read_glm_flashes(raw, ts)
                    observed.add(ts)
                    if len(la):
                        lat_parts.append(la)
                        lon_parts.append(lo)
                        ts_parts.append(ti)
                except Exception:
                    partial = True

    if lat_parts:
        all_lat = np.concatenate(lat_parts)
        all_lon = np.concatenate(lon_parts)
        all_ts = np.concatenate(ts_parts)
    else:
        all_lat = np.empty(0, dtype=np.float64)
        all_lon = np.empty(0, dtype=np.float64)
        all_ts = np.empty(0, dtype=np.int64)

    latest_ts = max(observed, default=0)
    # GLM genera un archivo cada 20 s. Toleramos la latencia de publicación,
    # pero no interpolamos trayectorias si faltan muestras dentro de la serie.
    gaps = (not observed or len(observed) < 3 * window_minutes - 9
            or now_ms - latest_ts > 180_000
            or latest_ts - min(observed) > (len(observed) - 1) * 20_000 + 1000)
    partial = partial or gaps
    reliable_motion = not partial and window_minutes >= 30
    w0_start = latest_ts - 10 * 60_000
    w1_start = latest_ts - 20 * 60_000
    w2_start = latest_ts - 30 * 60_000

    m0 = (all_ts > w0_start) & (all_ts <= latest_ts)
    m1 = (all_ts > w1_start) & (all_ts <= w0_start)
    m2 = (all_ts > w2_start) & (all_ts <= w1_start)

    c0 = cluster_flashes(all_lat[m0], all_lon[m0], all_ts[m0])
    c1 = cluster_flashes(all_lat[m1], all_lon[m1], all_ts[m1])
    c2 = cluster_flashes(all_lat[m2], all_lon[m2], all_ts[m2])

    abi_meta: dict[str, Any] = {"achtfKey": None, "achafKey": None, "achafPrevKey": None, "errors": []}
    cells: list[dict[str, Any]] = []
    for idx, cur in enumerate(c0):
        # Emparejar célula con ventana t-10..-20 (máx. 28 km por 10 min => ~168 km/h tope bruto)
        prev1 = min(
            (p for p in c1 if dist_bearing_km(p["lat"], p["lon"], cur["lat"], cur["lon"])[0] <= 28.0),
            key=lambda p: dist_bearing_km(p["lat"], p["lon"], cur["lat"], cur["lon"])[0],
            default=None,
        )
        prev2 = None
        if prev1 is not None:
            prev2 = min(
                (p for p in c2 if dist_bearing_km(p["lat"], p["lon"], prev1["lat"], prev1["lon"])[0] <= 28.0),
                key=lambda p: dist_bearing_km(p["lat"], p["lon"], prev1["lat"], prev1["lon"])[0],
                default=None,
            )

        heading: float | None = None
        speed: float | None = None
        quality = "low"
        trend = "steady" if reliable_motion else "unknown"

        if reliable_motion and prev1 is not None:
            ratio = cur["flashes"] / max(1, prev1["flashes"])
            if cur["flashes"] >= prev1["flashes"] + 3 and ratio >= 1.25:
                trend = "rising"
            elif prev1["flashes"] >= cur["flashes"] + 3 and ratio <= 0.75:
                trend = "falling"

            dt1_hr = (cur["at"] - prev1["at"]) / 3_600_000.0
            if dt1_hr >= 0.08:
                d1, b1 = dist_bearing_km(prev1["lat"], prev1["lon"], cur["lat"], cur["lon"])
                v1 = d1 / dt1_hr
                if 3.0 <= v1 <= 140.0:
                    heading = round(b1, 1)
                    speed = round(v1, 1)
                    quality = "medium"
                    if prev2 is not None:
                        dt2_hr = (prev1["at"] - prev2["at"]) / 3_600_000.0
                        if dt2_hr >= 0.08:
                            d2, b2 = dist_bearing_km(prev2["lat"], prev2["lon"], prev1["lat"], prev1["lon"])
                            v2 = d2 / dt2_hr
                            # Solo alta calidad si la trayectoria de 30 min es consistente (sin saltos)
                            if 3.0 <= v2 <= 140.0 and angle_diff_deg(b1, b2) <= 45.0 and abs(v1 - v2) <= 35.0 and cur["flashes"] >= 4:
                                dt_tot_hr = (cur["at"] - prev2["at"]) / 3_600_000.0
                                dtot, btot = dist_bearing_km(prev2["lat"], prev2["lon"], cur["lat"], cur["lon"])
                                vtot = dtot / dt_tot_hr
                                if 3.0 <= vtot <= 140.0:
                                    heading = round(btot, 1)
                                    speed = round(vtot, 1)
                                    quality = "high"

        cells.append(
            {
                "id": f"glm-{latest_ts // 60000}-{idx}",
                "lat": round(cur["lat"], 3),
                "lon": round(cur["lon"], 3),
                "at": cur["at"],
                "flashes": cur["flashes"],
                "trend": trend,
                "cold": False,
                "heading": heading,
                "speed": speed,
                "radius": cur["radius"],
                "quality": quality,
                "heightKm": None,
                "growthKm": None,
            }
        )

    result = {
        "feed": {
            "updatedAt": latest_ts,
            "pushActive": False,
            "glmAvailable": bool(observed),
            "partial": partial,
            "cells": cells,
        },
        "diagnostics": {
            "checkedAtUtc": now_utc.isoformat(),
            "glmFilesRead": len(observed),
            "glmFilesListed": len(glm_keys),
            "argentinaFlashes30m": int(len(all_lat)),
            "argentinaFlashes10m": int(np.sum(m0)),
            "cellsDetected": len(cells),
            "abi": abi_meta,
        },
    }

    # Cargar ABI ACHTF (temperatura) y ACHAF (altura) solo si hay células en Argentina o --force-abi
    temp_ds = height_ds = prev_height_ds = None
    sample_temp = sample_height = sample_prev_height = None

    if not (cells or force_abi):
        return result
    if checkpoint is not None:
        result["feed"]["partial"] = True
        checkpoint(result)
    try:
        try:
            achtf = list_recent_keys(session, "ABI-L2-ACHTF", now_utc, minutes=30)
            if achtf:
                abi_meta["achtfKey"] = achtf[-1][1]
                temp_ds, sample_temp = load_abi_sampler(fetch_nc_bytes(session, achtf[-1][1], 45), "TEMP")
        except Exception as exc:
            partial = True
            abi_meta["errors"].append(f"ACHTF: {type(exc).__name__}")
        try:
            achaf = list_recent_keys(session, "ABI-L2-ACHAF", now_utc, minutes=40)
            if achaf:
                abi_meta["achafKey"] = achaf[-1][1]
                height_ds, sample_height = load_abi_sampler(fetch_nc_bytes(session, achaf[-1][1], 45), "HT")
                if len(achaf) >= 2:
                    abi_meta["achafPrevKey"] = achaf[-2][1]
                    prev_height_ds, sample_prev_height = load_abi_sampler(
                        fetch_nc_bytes(session, achaf[-2][1], 45), "HT"
                    )
        except Exception as exc:
            partial = True
            abi_meta["errors"].append(f"ACHAF: {type(exc).__name__}")
        if sample_temp is None or sample_height is None or sample_prev_height is None:
            partial = True

        for cell, cur in zip(cells, c0):
            cold = False
            height_km: float | None = None
            growth_km: float | None = None

            if sample_temp is not None:
                tmin, _ = sample_temp(cur["lat"], cur["lon"])
                if tmin is not None:
                    cold = tmin <= COLD_TOP_KELVIN
            if sample_height is not None:
                _, hmax = sample_height(cur["lat"], cur["lon"])
                if hmax is not None and 0.0 <= hmax <= 25_000.0:
                    height_km = round(hmax / 1000.0, 2)
                    if sample_prev_height is not None:
                        _, prev_hmax = sample_prev_height(cur["lat"], cur["lon"])
                        if prev_hmax is not None and 0.0 <= prev_hmax <= 25_000.0:
                            growth_km = round((hmax - prev_hmax) / 1000.0, 2)

            cell.update(cold=cold, heightKm=height_km, growthKm=growth_km)
    finally:
        for handle in (temp_ds, height_ds, prev_height_ds):
            if handle is not None:
                handle.close()

    result["feed"]["partial"] = partial
    return result


def unavailable(reason: str) -> dict[str, Any]:
    return {
        "feed": {"updatedAt": 0, "glmAvailable": False, "partial": True, "cells": [], "pushActive": False},
        "diagnostics": {"glmFilesRead": 0, "satelliteError": reason},
    }


def _satellite_job(pipe, options):
    try:
        def save(partial):
            pipe.send(("progress", partial))
        pipe.send(("done", build_weather_feed(checkpoint=save, **options)))
    except Exception as exc:
        pipe.send(("error", type(exc).__name__))
    finally:
        pipe.close()


def bounded_feed(timeout: float = 95, **options) -> dict[str, Any]:
    # Limitar también las descargas en curso. Un timeout en un Future no
    # interrumpe requests y podría consumir todo el tiempo de los avisos.
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    job = ctx.Process(target=_satellite_job, args=(writer, options))
    job.start()
    writer.close()
    snapshot = None
    deadline = time.monotonic() + timeout
    reason = "timeout"
    try:
        while reader.poll(max(0, deadline - time.monotonic())):
            state, payload = reader.recv()
            if state == "done":
                return payload
            if state == "error":
                reason = payload
                break
            snapshot = payload
    except EOFError:
        reason = "interrupted"
    finally:
        reader.close()
        job.join(0.5)
        if job.is_alive():
            job.terminate()
            job.join(2)
        if job.is_alive():
            job.kill()
            job.join()
    if snapshot is None:
        return unavailable(reason)
    snapshot["diagnostics"]["abi"]["errors"].append(reason)
    return snapshot


def publish(client, result, allowlist: set[str]) -> None:
    feed = result["feed"]
    diagnostics = result["diagnostics"]
    feed.update(pushActive=False, pushCheckedAt=0, pushPartial=True, smnStatus="unavailable")
    if allowlist:
        try:
            from fcm_notifier import dispatch_fcm_alerts

            now = int(time.time() * 1000)
            current = feed["glmAvailable"] and 0 <= now - feed["updatedAt"] <= 900_000
            with requests.Session() as session:
                session.headers["User-Agent"] = "RumboClima-GOES19-Worker/2.0.1 (+https://rumbo-clima-ar.web.app)"
                stats = dispatch_fcm_alerts(
                    db=client, session=session, cells=feed["cells"] if current else [],
                    now_ms=now, allowlist_emails=allowlist, dry_run=False,
                )
            diagnostics["push"] = stats
            feed.update(pushActive=True, pushCheckedAt=now, smnStatus=stats["smnStatus"],
                        pushPartial=bool(stats["partial"] or feed["partial"] or not current))
        except Exception as exc:
            diagnostics["pushError"] = type(exc).__name__
    client.document("weatherFeed/latest").set(feed)
    diagnostics["published"] = True


def main() -> int:
    parser = argparse.ArgumentParser(description="Procesador GOES-19 para Rumbo Clima 2.0")
    parser.add_argument("--dry-run", action="store_true", help="Solo lectura (default, no escribe en Firestore)")
    parser.add_argument("--publish", action="store_true", help="Escribe weatherFeed/latest en Firestore (requiere GOOGLE_APPLICATION_CREDENTIALS)")
    parser.add_argument("--enable-push", action="store_true", help="Habilita pushActive y despacha avisos FCM voluntarios según PUSH_ALLOWLIST_EMAILS")
    parser.add_argument("--test-push-email", default="", help="Envía una notificación FCM de prueba solo al correo indicado (si está en PUSH_ALLOWLIST_EMAILS) sin alterar weatherFeed/latest")
    parser.add_argument("--force-abi", action="store_true", help="Verifica también lectura de ABI-L2-ACHTF y ACHAF aunque no haya rayos en Argentina")
    parser.add_argument("--max-glm-files", type=int, default=90, help="Máximo de archivos GLM 20s a leer (default 90 = 30 min)")
    args = parser.parse_args()
    if args.dry_run and (args.publish or args.test_push_email.strip() or args.enable_push):
        parser.error("--dry-run es incompatible con publicación o envío")

    if args.test_push_email.strip():
        import firebase_admin
        from firebase_admin import firestore
        from fcm_notifier import send_test_push_for_email

        if not firebase_admin._apps:
            firebase_admin.initialize_app()
        client = firestore.client()
        raw_allow = os.environ.get("PUSH_ALLOWLIST_EMAILS", "").strip()
        allowlist = {e.strip().lower() for e in raw_allow.split(",") if e.strip()}
        res = send_test_push_for_email(
            db=client,
            target_email=args.test_push_email.strip(),
            allowlist_emails=allowlist,
            now_ms=int(time.time() * 1000),
        )
        print(json.dumps({"testPush": res}, ensure_ascii=False, indent=2))
        return 0 if res.get("sent", 0) > 0 and not res.get("errors") else 1

    t0 = time.monotonic()
    result = bounded_feed(max_glm_files=args.max_glm_files, force_abi=args.force_abi)
    elapsed = round(time.monotonic() - t0, 2)
    result["diagnostics"]["elapsedSeconds"] = elapsed

    if args.publish:
        import firebase_admin
        from firebase_admin import firestore

        if not firebase_admin._apps:
            firebase_admin.initialize_app(options={"httpTimeout": 10})
        client = firestore.client()
        raw_allow = os.environ.get("PUSH_ALLOWLIST_EMAILS", "") if args.enable_push else ""
        publish(client, result, {e.strip().lower() for e in raw_allow.split(",") if e.strip()})
    else:
        result["diagnostics"]["published"] = False

    print(json.dumps(result["diagnostics"] if args.publish else result, ensure_ascii=False, indent=2))
    return int(bool(result["diagnostics"].get("pushError") or result["diagnostics"].get("satelliteError")))


if __name__ == "__main__":
    sys.exit(main())
