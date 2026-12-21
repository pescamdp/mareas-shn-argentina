#!/usr/bin/env python3
"""Descarga las predicciones de pleamares y bajamares de los puertos patrones
del Servicio de Hidrografía Naval (SHN) de la República Argentina.

Fuente: la página de tablas de marea del SHN
  https://www.hidro.gov.ar/oceanografia/Tmareas/tabla-mareas.asp?op=1
arma la tabla en el navegador con los datos públicos de
  https://api.shn.gob.ar/tablas-marea   (/anios-disponibles, /puertos?ambito=continental,
                                          /<PUERTO>/<AÑO>?mes=<MES>)
y este programa lee esos mismos datos.

La lista de puertos (con su código) y los años publicados se leen del SHN. El sitio del SHN se cae seguido: con --faltantes se baja solo lo que
falta, lo bajado se guarda puerto por puerto y, si el SHN deja de responder, la
corrida termina ordenada (código 3) y la próxima sigue desde ahí. Antes de guardar una tabla se verifica que el título de la respuesta
corresponda al puerto, mes y año pedidos: si no coincide, no se guarda nada.

Salidas (carpeta data/):
  puertos/<slug>.json   serie acumulada de cada puerto (con posición si el SHN la publica)
  index.json            listado de puertos y rango de fechas disponible
  mareas.csv            todas las mareas de todos los puertos
  estado.json           resumen de la última corrida (incluye fallas)
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import sys
import time
import unicodedata
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE = "https://www.hidro.gov.ar"
PAGINA = os.environ.get("SHN_TABLA_URL", f"{BASE}/oceanografia/Tmareas/tabla-mareas.asp")
OP = "1"  # Puertos del Río de la Plata y Litoral Marítimo Argentino Sudamericano
FUENTE = f"{PAGINA}?op={OP}"
API = os.environ.get("SHN_API", "https://api.shn.gob.ar/tablas-marea").rstrip("/")
AMBITO = "continental"  # Puertos del Río de la Plata y Litoral Marítimo Argentino Sudamericano
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
AR_TZ = timezone(timedelta(hours=-3))  # el SHN publica en huso +3 (UTC-3)

MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]

log = logging.getLogger("shn")
DEBUG_DIR: Path | None = None  # si se indica --debug-dir, ahí se guardan páginas para diagnosticar

# Puertos que (según el SHN) solo tienen alturas horarias, sin tabla de pleamares/bajamares:
# si devuelven cero mareas se informan como "omitidos" en estado.json, no como falla.
SOLO_HORARIOS = ("canal punta indio (km 201.6)", "pilote norden")

# Lista de puertos del SHN (página de diciembre de 2026). Se usa cuando la página principal no responde:
# a veces la portada del SHN no carga pero las tablas por dirección directa sí.
PUERTOS_CONOCIDOS = [
    ("ATAL", "Atalaya"),
    ("AGUI", "Bahía Aguirre"),
    ("SUCE", "Bahía Buen Suceso"),
    ("CROS", "Bahía Crossley (Isla De Los Estados)"),
    ("SANB", "Bahía San Blas"),
    ("SSEB", "Bahía San Sebastián"),
    ("THET", "Bahía Thetis"),
    ("USHU", "Bahía Ushuaia"),
    ("CBRE", "Caleta Brent (Isla De Los Estados)"),
    ("LAMI", "Caleta La Misión"),
    ("CPAU", "Caleta Paula"),
    ("SPAB", "Caleta San Pablo"),
    ("BBLA", "Canal Principal A Bahía Blanca (Par 12 A 16)"),
    ("PIND", "Canal Punta Indio (Km 201.6)"),
    ("OYAR", "Canal Punta Indio (Oyarvide - Km 133)"),
    ("PCOL", "Cargadero De Punta Colorada"),
    ("EMAG", "Estrecho De Magallanes (Boca Oriental)"),
    ("SROM", "Fondeadero San Román (Golfo San José)"),
    ("MAGA", "Isla Martín García"),
    ("ANUE", "Islas De Año Nuevo (Isla Observatorio)"),
    ("MAJO", "Mar De Ajó"),
    ("MHER", "Monte Hermoso"),
    ("TURB", "Muelle El Turbio (Puerto Río Gallegos)"),
    ("NORD", "Pilote Norden - Administración Binacional"),
    ("PINA", "Pinamar"),
    ("PARG", "Puerto Argentino (Isla Soledad, Islas Malvinas)"),
    ("BELG", "Puerto Belgrano"),
    ("COMO", "Puerto Comodoro Rivadavia"),
    ("BSAS", "Puerto De Buenos Aires (Muelle De Pescadores)"),
    ("PDES", "Puerto Deseado"),
    ("IWHI", "Puerto Ingeniero White"),
    ("LPLA", "Puerto La Plata"),
    ("MADR", "Puerto Madryn"),
    ("MARD", "Puerto Mar Del Plata"),
    ("QUEQ", "Puerto Quequén"),
    ("RAWS", "Puerto Rawson"),
    ("RIOG", "Puerto Río Grande (Exterior)"),
    ("ROSA", "Puerto Rosales"),
    ("SANT", "Puerto San Antonio (Muelle De Ultramar)"),
    ("SJUA", "Puerto San Juan Del Salvamento (Isla De Los Estados)"),
    ("SJUL", "Puerto San Julián (Punta Peña)"),
    ("SELE", "Puerto Santa Elena"),
    ("VANC", "Puerto Vancouver (Isla De Los Estados)"),
    ("LOYO", "Punta Loyola (Muelle Presidente Illia)"),
    ("QUIL", "Punta Quilla (Puerto Santa Cruz)"),
    ("RION", "Río Negro (Punta Redonda)"),
    ("SCLE", "San Clemente Del Tuyú (Muelle)"),
    ("SANF", "San Fernando"),
    ("STER", "Santa Teresita")
]
ANIOS_CONOCIDOS = [2025, 2026, 2027]

USER_AGENT = ("mareas-shn-argentina/2.0 (+https://github.com/pescamdp/mareas-shn-argentina; "
              "descarga moderada de tablas públicas)")


# --------------------------------------------------------------------------
# utilidades
# --------------------------------------------------------------------------
def fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s).strip().lower()


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", fold(s)).strip("-")


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def guardar(nombre: str, texto: str) -> None:
    """Guarda una página del SHN en --debug-dir (para diagnosticar cambios del sitio)."""
    if DEBUG_DIR is not None:
        try:
            (DEBUG_DIR / nombre).write_text(texto or "", encoding="utf-8")
        except OSError:
            pass


def nueva_sesion() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def request(session: requests.Session, url: str, retries: int = 2, **kw):
    kw.setdefault("timeout", (20, 60))  # 20 s para conectar, 60 s para responder
    kw.setdefault("verify", os.environ.get("SHN_VERIFY_SSL", "1") != "0")
    last = None
    for n in range(1, retries + 1):
        try:
            r = session.get(url, **kw)
            r.raise_for_status()
            if "charset" not in r.headers.get("content-type", "").lower():
                r.encoding = r.apparent_encoding
            return r
        except requests.RequestException as e:  # noqa: PERF203
            last = e
            log.warning("intento %d/%d falló (%s): %s", n, retries, url, e)
            resp = getattr(e, "response", None)
            if resp is not None:
                guardar(f"error_{resp.status_code}.html", resp.text)
            if n < retries:
                time.sleep(5 * n)
    raise RuntimeError(f"no se pudo obtener {url}: {last}")


# --------------------------------------------------------------------------
# página del SHN
# --------------------------------------------------------------------------
def leer_portada(session) -> tuple[list[tuple[str, str]], list[int]]:
    """Lista de puertos [(código, nombre)] y años publicados, leídos de la página."""
    r = request(session, PAGINA, retries=1, params={"op": OP}, timeout=(15, 30))
    guardar("portada.html", r.text)
    soup = BeautifulSoup(r.text, "html.parser")
    sel_p = soup.find("select", attrs={"name": "puerto"})
    sel_a = soup.find("select", attrs={"name": "anio"})
    if sel_p is None or sel_a is None:
        raise RuntimeError("La página del SHN no trae la lista de puertos o de años: cambió el sitio. "
                           "Revisá debug/portada.html.")
    puertos = []
    for o in sel_p.find_all("option"):
        cod, nom = (o.get("value") or "").strip(), clean(o.get_text(" "))
        if cod and nom and not fold(nom).startswith("seleccion"):
            puertos.append((cod, nom))
    anios = []
    for o in sel_a.find_all("option"):
        m = re.search(r"\b(20\d{2})\b", (o.get("value") or "") + " " + o.get_text(" "))
        if m:
            anios.append(int(m[1]))
    if not puertos or not anios:
        raise RuntimeError("La lista de puertos o de años del SHN vino vacía. Revisá debug/portada.html.")
    anios = sorted(set(anios))
    try:  # se guarda para poder calcular el avance aunque, la próxima vez, el SHN no responda
        cache = {"puertos": puertos, "anios": anios}
        f = DATA / "shn_portada.json"
        if not f.exists() or json.loads(f.read_text(encoding="utf-8")) != json.loads(json.dumps(cache)):
            DATA.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(cache, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    except (OSError, ValueError):
        pass
    return puertos, anios


class SinDatos(ValueError):
    """El SHN respondió, pero sin la tabla pedida (puerto o mes sin predicción, error del pedido)."""


def api_get(session, ruta: str, retries: int = 2, timeout=(20, 60)):
    """GET a la API del SHN. Devuelve el JSON. Si el SHN no responde: RuntimeError (se reintenta
    más tarde). Si responde con un error del pedido (4xx) o algo que no es JSON: SinDatos."""
    url = API + ruta
    last = None
    for n in range(1, retries + 1):
        try:
            r = session.get(url, timeout=timeout, headers={"Accept": "application/json"},
                            verify=os.environ.get("SHN_VERIFY_SSL", "1") != "0")
        except requests.RequestException as e:
            last = e
            log.warning("intento %d/%d falló (%s): %s", n, retries, url, e)
            if n < retries:
                time.sleep(5 * n)
            continue
        if r.status_code >= 500:
            last = f"HTTP {r.status_code}"
            log.warning("intento %d/%d: el SHN respondió %s (%s)", n, retries, r.status_code, url)
            if n < retries:
                time.sleep(5 * n)
            continue
        try:
            data = r.json()
        except ValueError:
            guardar(f"no_json_{re.sub(r'[^A-Za-z0-9]+', '_', ruta).strip('_')}.html", r.text)
            raise SinDatos(f"el SHN devolvió algo que no es una tabla (HTTP {r.status_code})")
        if not r.ok:
            msg = ""
            errs = data.get("errors") if isinstance(data, dict) else None
            if isinstance(errs, dict):
                for v in errs.values():
                    if v:
                        msg = v[0] if isinstance(v, list) else str(v)
                        break
            raise SinDatos(msg or f"el SHN respondió HTTP {r.status_code}")
        return data
    raise RuntimeError(f"no se pudo obtener {url}: {last}")


def leer_listas_api(session) -> tuple[list[tuple[str, str]], list[int]]:
    """Puertos [(código, nombre)] y años publicados, de la API del SHN."""
    anios_raw = api_get(session, "/anios-disponibles", retries=1, timeout=(15, 30))
    puertos_raw = api_get(session, f"/puertos?ambito={AMBITO}", retries=1, timeout=(15, 30))
    anios = sorted({int(a) for a in (anios_raw or []) if str(a).strip().isdigit()})
    puertos = [(str(p.get("codigo", "")).strip().upper(), clean(str(p.get("nombre", ""))))
               for p in (puertos_raw or []) if isinstance(p, dict)]
    puertos = [(c, n) for c, n in puertos if c and n]
    if not puertos or not anios:
        raise RuntimeError("la lista de puertos o de años del SHN vino vacía")
    try:  # se guarda para poder seguir aunque, la próxima vez, la lista no responda
        cache = {"puertos": puertos, "anios": anios}
        f = DATA / "shn_portada.json"
        if not f.exists() or json.loads(f.read_text(encoding="utf-8")) != json.loads(json.dumps(cache)):
            DATA.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(cache, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    except (OSError, ValueError):
        pass
    return puertos, anios


def coord(v, hemis: str) -> float | None:
    """Latitud/longitud del SHN: número decimal o texto en grados (38° 02,5' S)."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return round(float(v), 5)
    t = str(v).strip()
    if re.fullmatch(r"[-−]?\d+(?:[.,]\d+)?", t):
        return round(float(t.replace(",", ".").replace("−", "-")), 5)
    return grados(t, hemis)


def eventos_api(d: dict, y: int, m: int) -> dict[tuple[int, int], list[dict]]:
    """Pleamares y bajamares que trae una respuesta de la API, agrupadas por (año, mes).
    El SHN no rotula cada marea: como en su página, es pleamar si supera a la altura anterior
    (o a la siguiente, para la primera)."""
    if not isinstance(d, dict):
        return {}
    if (d.get("puerto") or {}).get("antartida") is True:
        return {}  # puertos antárticos: solo alturas horarias
    lista = []
    for a in d.get("alturas") or []:
        fh, h = (a or {}).get("fechaHora"), (a or {}).get("altura")
        if not isinstance(fh, str) or h in (None, "") or not re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", fh):
            continue
        try:
            h = float(str(h).replace(",", "."))
        except ValueError:
            continue
        lista.append((fh[:10], fh[11:16], h))
    lista.sort()
    out: dict[tuple[int, int], list[dict]] = {}
    vistos = set()
    for i, (f, hh, h) in enumerate(lista):
        if (f, hh) in vistos:
            continue
        vistos.add((f, hh))
        prev = lista[i - 1][2] if i > 0 else None
        nxt = lista[i + 1][2] if i < len(lista) - 1 else None
        up = h > prev if prev is not None else (nxt is not None and h > nxt)
        out.setdefault((int(f[:4]), int(f[5:7])), []).append(
            {"fecha": f, "hora": hh, "altura_m": h, "tipo": "pleamar" if up else "bajamar"})
    return out


def ficha_api(d: dict) -> dict:
    p, nm = (d.get("puerto") or {}), (d.get("nivelMedio") or {})
    out = {}
    lat, lng = coord(p.get("latitud"), "lat"), coord(p.get("longitud"), "lng")
    if lat is not None and lng is not None and -90 <= lat <= 90 and -180 <= lng <= 180:
        out["lat"], out["lng"] = lat, lng
    mh = re.search(r"([+-]?)\s*(\d{1,2})", str(p.get("husoHorario") or ""))
    if mh:  # el SHN escribe "+3" para la hora argentina (UTC-3)
        out["huso_horario"] = f"UTC{'+' if mh[1] == '-' else '-'}{int(mh[2])}"
    try:
        if nm.get("nivelMedio") not in (None, ""):
            out["nivel_medio_m"] = float(str(nm["nivelMedio"]).replace(",", "."))
    except ValueError:
        pass
    return out


def mes_entero(evs: list[dict], y: int, m: int) -> bool:
    dias = {e["fecha"] for e in evs}
    return len(dias) >= monthrange(y, m)[1]


def consultar_api(session, codigo: str, nombre: str, y: int, m: int) -> dict:
    d = api_get(session, f"/{codigo}/{y}?mes={m}")
    p = (d or {}).get("puerto") or {} if isinstance(d, dict) else {}
    cod_r, nom_r = str(p.get("codigo") or "").upper(), fold(str(p.get("nombre") or ""))
    if (cod_r and cod_r != codigo.upper()) or (not cod_r and nom_r and nom_r != fold(nombre)):
        raise SinDatos(f"la respuesta corresponde a otro puerto ({p.get('nombre') or cod_r})")
    return d


def consultar(session, codigo: str, y: int, m: int) -> str:
    r = request(session, PAGINA, params={"op": OP, "anio": y, "puerto": codigo, "mes": m})
    return r.text


HORA_RE = re.compile(r"\b(\d{1,2}):(\d{2})\b")
ALT_RE = re.compile(r"(?<![\d:])([-−]?\d+[.,]\d{1,3})(?![\d:])")


def verificar_titulo(soup, nombre: str, y: int, m: int) -> None:
    """La respuesta tiene que ser del puerto, mes y año pedidos (si no, no se guarda nada)."""
    h = soup.find(class_="tm-titulo")
    if h is None:
        raise ValueError("la respuesta no trae el título con puerto y mes")
    t = fold(h.get_text(" "))
    mes = f"{MESES[m - 1]}/{y}"
    if mes not in t.replace("setiembre", "septiembre") or fold(nombre) not in t:
        raise ValueError(f"la respuesta es de otro puerto o mes ({clean(h.get_text(' '))!r})")


def parse_tabla(html: str, nombre: str, y: int, m: int) -> list[dict]:
    """Pleamares y bajamares del mes. El SHN rotula cada marea, así que 'tipo' viene de la tabla."""
    soup = BeautifulSoup(html, "html.parser")
    tabla = soup.find("table", class_="tm-pleas")
    if tabla is None:
        for t in soup.find_all("table"):
            enc = fold(t.get_text(" "))[:80]
            if "dia" in enc and ("pleamar" in fold(t.get_text(" ")) or "bajamar" in fold(t.get_text(" "))):
                tabla = t
                break
    if tabla is None:
        return []
    verificar_titulo(soup, nombre, y, m)
    ultimo = monthrange(y, m)[1]
    out, vistos = [], set()
    for tr in (tabla.find("tbody") or tabla).find_all("tr"):
        celdas = tr.find_all("td")
        if not celdas:
            continue
        d = clean(celdas[0].get_text(" "))
        if not d.isdigit() or not 1 <= int(d) <= ultimo:
            continue
        dia = int(d)
        for c in celdas[1:]:
            tx = clean(c.get_text(" "))
            mh, ma = HORA_RE.search(tx), None
            if not mh:
                continue
            ma = ALT_RE.search(tx[mh.end():])
            if not ma:
                continue
            h, mi = int(mh[1]), int(mh[2])
            if h > 23 or mi > 59:
                continue
            f = fold(tx)
            tipo = "pleamar" if "pleamar" in f else "bajamar" if "bajamar" in f else None
            clave = (dia, h, mi)
            if clave in vistos:
                continue
            vistos.add(clave)
            out.append({"fecha": date(y, m, dia).isoformat(), "hora": f"{h:02d}:{mi:02d}",
                        "altura_m": float(ma[1].replace(",", ".").replace("−", "-")), "tipo": tipo})
    out.sort(key=lambda e: (e["fecha"], e["hora"]))
    return out


def grados(txt: str, hemis: str) -> float | None:
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*°\s*(?:(\d+(?:[.,]\d+)?)\s*['′])?\s*(?:(\d+(?:[.,]\d+)?)\s*[\"″])?\s*([NSEWO])",
                  txt, re.I)
    if not m:
        return None
    g = float(m[1].replace(",", ".")) + float((m[2] or "0").replace(",", ".")) / 60 \
        + float((m[3] or "0").replace(",", ".")) / 3600
    return round(-g if m[4].upper() in ("S", "W", "O") else g, 5)


def parse_ficha(html: str) -> dict:
    """Datos del puerto que publica el SHN: posición, huso horario y nivel medio."""
    soup = BeautifulSoup(html, "html.parser")
    dl = soup.find("dl", class_="tm-ficha")
    if dl is None:
        return {}
    datos = {fold(dt.get_text(" ")): clean(dd.get_text(" "))
             for dt, dd in zip(dl.find_all("dt"), dl.find_all("dd"))}
    return ficha_de_datos(datos)


def ficha_de_datos(datos: dict) -> dict:
    datos = {fold(k): clean(v) for k, v in datos.items()}
    out = {}
    pos = datos.get("posicion", "")
    if pos:
        lat_txt, _, lng_txt = pos.upper().partition("LONG")
        lat, lng = grados(lat_txt, "lat"), grados(lng_txt, "lng")
        if lat is not None and lng is not None:
            out["lat"], out["lng"] = lat, lng
    huso = datos.get("huso horario", "")
    mh = re.search(r"([+-]?)\s*(\d{1,2})", huso)
    if mh:  # el SHN escribe "+3" para la hora argentina (UTC-3)
        out["huso_horario"] = f"UTC{'+' if mh[1] == '-' else '-'}{int(mh[2])}"
    mn = re.search(r"([-−]?\d+[.,]\d+)", datos.get("nivel medio", ""))
    if mn:
        out["nivel_medio_m"] = float(mn[1].replace(",", ".").replace("−", "-"))
    return out


def guardar_scripts(session, html: str) -> None:
    """Si la tabla no viene en la página (la arma JavaScript), guarda los scripts del SHN
    en la carpeta debug para ver de dónde salen los datos."""
    if DEBUG_DIR is None:
        return
    soup = BeautifulSoup(html, "html.parser")
    for i, s in enumerate(soup.find_all("script")):
        src = s.get("src")
        if not src:
            guardar(f"script_en_pagina_{i}.js", s.string or "")
            continue
        url = urljoin(PAGINA, src)
        if urlparse(url).netloc == urlparse(PAGINA).netloc or urlparse(url).netloc.endswith("hidro.gov.ar"):
            try:
                guardar(f"script_{i}_{Path(urlparse(url).path).name}", request(session, url, retries=1).text)
            except RuntimeError:
                pass


# --------------------------------------------------------------------------
# persistencia
# --------------------------------------------------------------------------
def label_extremes(events: list[dict]) -> None:
    """Completa 'tipo' donde falta (datos viejos), comparando con los vecinos.
    Las mareas que el SHN ya rotula como pleamar o bajamar no se tocan."""
    events.sort(key=lambda e: (e["fecha"], e["hora"]))
    n = len(events)
    for i, e in enumerate(events):
        if e.get("tipo_shn"):
            e["tipo"] = e.pop("tipo_shn")
            continue
        h = e["altura_m"]
        if i == 0 or i == n - 1:
            e["tipo"] = e.get("tipo")
            continue
        a, b = events[i - 1]["altura_m"], events[i + 1]["altura_m"]
        e["tipo"] = "pleamar" if h > a and h > b else "bajamar" if h < a and h < b else None


def merge_port(path: Path, codigo: str, nombre: str, new_events: list[dict], ficha: dict, now_iso: str) -> dict:
    doc = {"puerto": nombre.upper(), "slug": slugify(nombre), "huso_horario": "UTC-3", "mareas": []}
    if path.exists():
        doc.update(json.loads(path.read_text(encoding="utf-8")))
    doc["fuente"] = f"{API}/{codigo}"
    doc["codigo_shn"] = codigo
    doc.update(ficha)
    # los días que llegan de nuevo reemplazan completos a los guardados (evita duplicados si cambia un minuto)
    dias_nuevos = {e["fecha"] for e in new_events}
    merged = {(e["fecha"], e["hora"]): {k: e.get(k) for k in ("fecha", "hora", "altura_m", "tipo")}
              for e in doc["mareas"] if e["fecha"] not in dias_nuevos}
    for e in new_events:
        merged[(e["fecha"], e["hora"])] = {"fecha": e["fecha"], "hora": e["hora"],
                                           "altura_m": e["altura_m"], "tipo": None, "tipo_shn": e["tipo"]}
    doc["mareas"] = list(merged.values())
    label_extremes(doc["mareas"])
    for e in doc["mareas"]:
        e.pop("tipo_shn", None)
    doc["actualizado"] = now_iso
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return doc


def write_aggregates(now_iso: str, failures: list[dict], skipped: list[dict]) -> None:
    index, rows = [], []
    for p in sorted((DATA / "puertos").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        fechas = [e["fecha"] for e in d["mareas"]]
        item = {"puerto": d["puerto"], "slug": d["slug"], "archivo": f"puertos/{p.name}",
                "desde": min(fechas, default=None), "hasta": max(fechas, default=None),
                "registros": len(fechas)}
        for k in ("codigo_shn", "lat", "lng"):
            if d.get(k) is not None:
                item[k] = d[k]
        index.append(item)
        rows += [(d["puerto"], e["fecha"], e["hora"], e["altura_m"], e.get("tipo") or "")
                 for e in d["mareas"]]
    (DATA / "index.json").write_text(json.dumps(
        {"actualizado": now_iso, "puertos": index}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8")
    with open(DATA / "mareas.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["puerto", "fecha", "hora", "altura_m", "tipo"])
        w.writerows(rows)
    (DATA / "estado.json").write_text(json.dumps(
        {"ultima_corrida": now_iso, "puertos": len(index), "fallas": failures, "omitidos": skipped},
        ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def months_to_fetch(start: date, n: int) -> list[tuple[int, int]]:
    y, m, out = start.year, start.month, []
    for _ in range(n):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


class Avance:
    """Porcentaje completado (meses de puerto ya bajados sobre el total pedido).
    Se muestra en cada línea y, en Windows, también en el título de la ventana."""
    def __init__(self, total: int, hechos: int):
        self.total, self.hechos = max(total, 1), hechos

    def sumar(self, n: int = 1) -> None:
        self.hechos = min(self.total, self.hechos + n)
        self.titulo()

    @property
    def pct(self) -> int:
        return int(100 * self.hechos / self.total)

    def texto(self) -> str:
        return f"{self.pct}% ({self.hechos} de {self.total} meses)"

    def titulo(self) -> None:
        if os.name == "nt":
            try:
                import ctypes
                ctypes.windll.kernel32.SetConsoleTitleW(f"Mareas SHN - {self.pct}% completado")
            except Exception:  # noqa: BLE001
                pass


def avance_guardado(periods: list[tuple[int, int]]) -> tuple[int, int, str | None]:
    """Cuánto ya está bajado en data/ (sin conectarse al SHN): (meses completos, total, última descarga)."""
    cache = {}
    try:
        cache = json.loads((DATA / "shn_portada.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    anios = set(cache.get("anios") or [y for y, _ in periods])
    validos = [(y, m) for y, m in periods if y in anios]
    nombres = [n for _, n in cache.get("puertos") or []]
    archivos = {p.stem: p for p in (DATA / "puertos").glob("*.json")} if (DATA / "puertos").exists() else {}
    slugs = [slugify(n) for n in nombres] or list(archivos)
    hechos, ultima = 0, None
    for sl in slugs:
        p = archivos.get(sl)
        if not p:
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        hechos += sum(1 for y, m in validos if mes_completo(doc, y, m))
        if doc.get("actualizado") and (ultima is None or doc["actualizado"] > ultima):
            ultima = doc["actualizado"]
    return hechos, max(len(slugs) * len(validos), 1), ultima


def hora_ar(iso: str | None) -> str:
    if not iso:
        return "nunca"
    try:
        d = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(AR_TZ)
        return d.strftime("%d/%m a las %H:%M")
    except ValueError:
        return iso


def cartel(*lineas: str) -> None:
    """Cartel bien visible en la ventana (va por la salida normal, no por el registro)."""
    print("", flush=True)
    print("  " + "=" * 62, flush=True)
    for l in lineas:
        print("   " + l, flush=True)
    print("  " + "=" * 62, flush=True)


def eventos_de_filas(filas: list[list[str]], y: int, m: int) -> list[dict]:
    """Filas de la tabla tal como las copia el navegador: [día, día de semana, "Pleamar 04:20 2,37", …]."""
    ultimo, out, vistos = monthrange(y, m)[1], [], set()
    for f in filas:
        if not f or not f[0].strip().isdigit() or not 1 <= int(f[0]) <= ultimo:
            continue
        dia = int(f[0])
        for tx in f[1:]:
            mh = HORA_RE.search(tx)
            ma = ALT_RE.search(tx[mh.end():]) if mh else None
            if not mh or not ma or int(mh[1]) > 23 or int(mh[2]) > 59 or (dia, mh[1], mh[2]) in vistos:
                continue
            vistos.add((dia, mh[1], mh[2]))
            ff = fold(tx)
            out.append({"fecha": date(y, m, dia).isoformat(), "hora": f"{int(mh[1]):02d}:{mh[2]}",
                        "altura_m": float(ma[1].replace(",", ".").replace("−", "-")),
                        "tipo": "pleamar" if "pleamar" in ff else "bajamar" if "bajamar" in ff else None})
    return sorted(out, key=lambda e: (e["fecha"], e["hora"]))


def importar(archivo: str) -> int:
    """Incorpora el archivo que baja el navegador (bajar_mareas_navegador.js) a data/."""
    try:
        doc = json.loads(Path(archivo).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log.error("no pude leer %s: %s", archivo, e)
        return 2
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (DATA / "puertos").mkdir(parents=True, exist_ok=True)
    por_puerto: dict[str, dict] = {}
    ok = mal = 0
    failures = []
    for t in doc.get("tablas", []):
        cod, nom, y, m = t.get("codigo"), t.get("puerto") or "", int(t.get("anio") or 0), int(t.get("mes") or 0)
        if t.get("error") or not (cod and nom and y and m):
            mal += 1
            continue
        if isinstance(t.get("data"), dict):  # formato nuevo: la respuesta de la API del SHN tal cual
            d = t["data"]
            p = d.get("puerto") or {}
            cod_r, nom_r = str(p.get("codigo") or "").upper(), fold(str(p.get("nombre") or ""))
            if (cod_r and cod_r != str(cod).upper()) or (not cod_r and nom_r and nom_r != fold(nom)):
                mal += 1
                failures.append({"puerto": nom.upper(), "periodo": f"{y}-{m:02d}", "error": "la respuesta corresponde a otro puerto"})
                continue
            evs = eventos_api(d, y, m).get((y, m), [])
            if not evs:
                mal += 1
                continue
            x = por_puerto.setdefault(cod, {"nom": nom, "ev": [], "ficha": {}})
            x["ev"] += evs
            if not x["ficha"]:
                x["ficha"] = ficha_api(d)
            ok += 1
            continue
        tit = fold(t.get("titulo", "")).replace("setiembre", "septiembre")
        if f"{MESES[m - 1]}/{y}" not in tit or fold(nom) not in tit:  # tiene que ser el puerto, mes y año pedidos
            mal += 1
            failures.append({"puerto": nom.upper(), "periodo": f"{y}-{m:02d}", "error": "el título no coincide con lo pedido"})
            continue
        evs = eventos_de_filas(t.get("filas") or [], y, m)
        if not evs:
            mal += 1
            continue
        x = por_puerto.setdefault(cod, {"nom": nom, "ev": [], "ficha": {}})
        x["ev"] += evs
        if not x["ficha"] and t.get("ficha"):
            x["ficha"] = ficha_de_datos(t["ficha"])
        ok += 1
    for cod, x in por_puerto.items():
        merge_port(DATA / "puertos" / f"{slugify(x['nom'])}.json", cod, x["nom"], x["ev"], x["ficha"], now_iso)
    if ok:
        write_aggregates(now_iso, failures, [])
    cartel(f"[IMPORTADO] {ok} meses de puerto incorporados a la carpeta data" + (f" ({mal} venían vacíos o con error)." if mal else "."),
           "Ahora subí la carpeta data al repositorio en GitHub." if ok else "No había nada para incorporar.")
    return 0 if ok else 2


def mes_completo(doc: dict | None, y: int, m: int) -> bool:
    """True si el archivo del puerto ya tiene mareas para todos los días de ese mes."""
    if not doc:
        return False
    pref = f"{y}-{m:02d}-"
    dias = {e["fecha"] for e in doc.get("mareas", []) if e.get("fecha", "").startswith(pref)}
    return len(dias) >= monthrange(y, m)[1]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--meses", type=int, default=3, help="cantidad de meses a bajar desde el mes inicial (def. 3)")
    ap.add_argument("--desde", help="mes inicial AAAA-MM (def. mes actual en Argentina)")
    ap.add_argument("--puertos", help="filtro por texto o código, separado por comas (ej. 'mar del plata,QUEQ')")
    ap.add_argument("--pausa", type=float, default=1.0, help="segundos entre consultas (def. 1)")
    ap.add_argument("--faltantes", action="store_true", help="baja solo los meses que todavía no están completos en data/")
    ap.add_argument("--max-minutos", type=float, default=0, help="corta ordenadamente pasado este tiempo (0 = sin límite)")
    ap.add_argument("--debug-dir", help="carpeta para guardar páginas del SHN cuando algo falla")
    ap.add_argument("--listar", action="store_true", help="muestra los puertos y años publicados y sale")
    ap.add_argument("--importar", metavar="ARCHIVO", help="incorpora el .json que baja el navegador (bajar_mareas_navegador.js)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    t0 = time.monotonic()
    if args.importar:
        return importar(args.importar)

    global DEBUG_DIR
    if args.debug_dir:
        DEBUG_DIR = Path(args.debug_dir)
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)

    start = (datetime.strptime(args.desde + "-01", "%Y-%m-%d").date() if args.desde
             else datetime.now(AR_TZ).date())
    periods = months_to_fetch(start, args.meses)

    h0, t0_, ult = avance_guardado(periods)
    cartel(f"YA GUARDADO: {int(100 * h0 / t0_)}% ({h0} de {t0_} meses de puerto)",
           f"Última vez que se bajaron mareas: {hora_ar(ult)}",
           "Conectando con el SHN...")
    session = nueva_sesion()
    try:
        puertos, anios = leer_listas_api(session)
        print("   [OK] El SHN respondió.", flush=True)
    except (RuntimeError, ValueError) as e:
        log.warning("%s", e)
        # A veces la portada no carga pero las tablas por dirección directa sí: se sigue con la lista guardada.
        cache = {}
        try:
            cache = json.loads((DATA / "shn_portada.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        puertos = [tuple(x) for x in cache.get("puertos") or PUERTOS_CONOCIDOS]
        anios = cache.get("anios") or ANIOS_CONOCIDOS
        print(f"   [!] La lista de puertos del SHN no responde: sigo con la guardada ({len(puertos)} puertos).", flush=True)
    log.info("SHN: %d puertos, años publicados %s", len(puertos), ", ".join(map(str, anios)))
    if args.listar:
        for cod, nom in puertos:
            print(f"{cod}\t{nom}")
        return 0
    if args.puertos:
        wanted = [fold(x) for x in args.puertos.split(",") if x.strip()]
        puertos = [(c, n) for c, n in puertos if any(w == fold(c) or w in fold(n) for w in wanted)]
    if not puertos:
        log.error("ningún puerto coincide")
        return 2

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (DATA / "puertos").mkdir(parents=True, exist_ok=True)
    validos = [(y, m) for y, m in periods if y in anios]
    for y in sorted({y for y, _ in periods if y not in anios}):
        log.info("el SHN aún no publica %d: se omiten esos meses", y)
    if not validos:
        log.info("el SHN no publica ninguno de los meses pedidos")
        return 0

    # qué falta bajar de cada puerto
    plan: list[tuple[str, str, list[tuple[int, int]]]] = []
    for cod, nom in puertos:
        path = DATA / "puertos" / f"{slugify(nom)}.json"
        doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        meses = [(y, m) for y, m in validos if not (args.faltantes and mes_completo(doc, y, m))]
        if meses:
            plan.append((cod, nom, meses))
    pendientes = sum(len(x[2]) for x in plan)
    av = Avance(len(puertos) * len(validos), len(puertos) * len(validos) - pendientes)
    bajados = 0
    av.titulo()
    if not pendientes:
        log.info("AVANCE: 100%% - no falta nada: %d puertos completos de %d-%02d a %d-%02d", len(puertos), *validos[0], *validos[-1])
        cartel("[COMPLETO] Ya están todas las mareas: no falta nada.", "Subí la carpeta data a GitHub si todavía no lo hiciste.")
        return 0
    print(f"   Bajando lo que falta: {pendientes} meses de puerto...", flush=True)
    log.info("AVANCE: %s. Faltan %d meses de %d puertos (%d-%02d a %d-%02d)",
             av.texto(), pendientes, len(plan), *validos[0], *validos[-1])

    failures, skipped, total, muestra, scripts_vistos = [], [], 0, False, False
    caidas_seguidas, corte = 0, None
    for n_p, (cod, nom, meses) in enumerate(plan, 1):
        events: list[dict] = []
        ficha: dict = {}
        ya_venidos: dict[tuple[int, int], list[dict]] = {}  # meses enteros que vinieron en otra respuesta
        for (y, m) in meses:
            if args.max_minutos and time.monotonic() - t0 > args.max_minutos * 60:
                corte = f"se llegó al límite de {args.max_minutos:g} minutos"
                break
            html = None
            try:
                if (y, m) in ya_venidos:
                    evs = ya_venidos.pop((y, m))
                else:
                    d = consultar_api(session, cod, nom, y, m)
                    html = json.dumps(d, ensure_ascii=False)
                    caidas_seguidas = 0
                    if not muestra:
                        guardar("muestra.json", html)
                        muestra = True
                    por_mes = eventos_api(d, y, m)
                    evs = por_mes.pop((y, m), [])
                    for k, v in por_mes.items():  # si la respuesta trae otros meses enteros, se aprovechan
                        if k in meses and mes_entero(v, *k):
                            ya_venidos[k] = v
                    if not ficha:
                        ficha = ficha_api(d)
                if not evs:
                    raise SinDatos("la respuesta no contiene pleamares ni bajamares")
                events += evs
                av.sumar()
                bajados += 1
                log.info("%3d%% | %-48s %d-%02d  %3d mareas", av.pct, nom, y, m, len(evs))
            except RuntimeError as e:  # el SHN no respondió
                caidas_seguidas += 1
                log.warning("%s %d-%02d: el SHN no respondió (%d seguidas)", nom, y, m, caidas_seguidas)
                if caidas_seguidas >= 3:
                    corte = "el SHN dejó de responder"
                    break
            except Exception as e:  # noqa: BLE001
                if html is not None and isinstance(e, ValueError):
                    guardar(f"{cod}_{y}-{m:02d}.json", html)  # se guarda la respuesta para ver qué cambió
                if any(k in fold(nom) for k in SOLO_HORARIOS) and isinstance(e, ValueError):
                    log.info("%s: sin tabla de pleamares/bajamares (solo alturas horarias), se omite", nom)
                    skipped.append({"puerto": nom.upper(), "periodo": f"{y}-{m:02d}",
                                    "motivo": "sin pleamares/bajamares reconocibles"})
                    if not events:
                        av.sumar(len(meses) - meses.index((y, m)))  # este puerto no tiene tabla: cuenta como resuelto
                        break  # no se consultan los otros meses de este puerto
                else:
                    log.error("%s %d-%02d: %s", nom, y, m, e)
                    failures.append({"puerto": nom.upper(), "periodo": f"{y}-{m:02d}", "error": str(e)})
            if html is not None:
                time.sleep(args.pausa)
        if events:  # lo bajado se guarda aunque la corrida se corte
            merge_port(DATA / "puertos" / f"{slugify(nom)}.json", cod, nom, events, ficha, now_iso)
            total += len(events)
        if corte:
            break

    if total or failures:
        write_aggregates(now_iso, failures, skipped)
    if corte:
        log.warning("corrida cortada: %s. Se guardaron %d mareas; la próxima corrida sigue desde ahí.", corte, total)
        log.warning("AVANCE: %s", av.texto())
        cartel(("[PARCIAL] En este intento se bajaron " + str(bajados) + " meses de puerto." if bajados else
                "[SIN DATOS] En este intento NO se bajó nada: el SHN dejó de responder."),
               f"Guardado en total: {av.texto()}")
        return 3
    log.info("listo: %d mareas, %d fallas, %d omitidos. AVANCE: %s", total, len(failures), len(skipped), av.texto())
    cartel(f"[OK] En este intento se bajaron {bajados} meses de puerto." + (f" {len(failures)} dieron error." if failures else ""),
           f"Guardado en total: {av.texto()}")
    if failures:
        return 1
    return 0 if total or skipped else 2


if __name__ == "__main__":
    sys.exit(main())
