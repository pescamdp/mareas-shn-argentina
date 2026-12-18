#!/usr/bin/env python3
"""Descarga las predicciones de pleamares y bajamares de los puertos patrones
del Servicio de Hidrografía Naval (SHN) de la República Argentina.

Fuente: https://www.hidro.gov.ar/oceanografia/tmareas/Form_TMareas.asp?op=1

El script NO tiene hardcodeados los nombres de los campos del formulario del
SHN: los descubre leyendo la propia página, para tolerar cambios menores.

Salidas (carpeta data/):
  puertos/<slug>.json   serie acumulada de cada puerto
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

import requests
from bs4 import BeautifulSoup

BASE = "https://www.hidro.gov.ar"
FORM_URL = os.environ.get("SHN_FORM_URL", f"{BASE}/oceanografia/tmareas/Form_TMareas.asp?op=1")
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
AR_TZ = timezone(timedelta(hours=-3))  # el SHN publica en huso +3 (UTC-3)

MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "setiembre", "octubre", "noviembre", "diciembre"]

log = logging.getLogger("shn")
DEBUG_DIR: Path | None = None  # si se indica --debug-dir, ahí se guardan las páginas del SHN

# Puertos que (según el SHN) solo tienen alturas horarias, sin tabla de pleamares/bajamares.
# SUPUESTO a confirmar con el HTML crudo de esos puertos: si devuelven cero mareas se
# informan como "omitidos" en estado.json en lugar de contarse como falla.
SOLO_HORARIOS = ("canal punta indio (km 201.6)", "pilote norden")

USER_AGENT = ("mareas-shn-argentina/1.0 (+https://github.com; "
              "descarga periódica y moderada de tablas públicas)")


# --------------------------------------------------------------------------
# utilidades
# --------------------------------------------------------------------------
def fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s).strip().lower()


def guardar(nombre: str, texto: str) -> None:
    """Guarda una página del SHN en --debug-dir (para diagnosticar cambios del sitio)."""
    if DEBUG_DIR is not None:
        try:
            (DEBUG_DIR / nombre).write_text(texto or "", encoding="utf-8")
        except OSError:
            pass


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", fold(s)).strip("-")


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def request(session: requests.Session, method: str, url: str, retries: int = 3, **kw):
    kw.setdefault("timeout", 60)
    kw.setdefault("verify", os.environ.get("SHN_VERIFY_SSL", "1") != "0")
    last = None
    for n in range(1, retries + 1):
        try:
            r = session.request(method, url, **kw)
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
            time.sleep(2 * n)
    raise RuntimeError(f"no se pudo obtener {url}: {last}")


# --------------------------------------------------------------------------
# descubrimiento del formulario
# --------------------------------------------------------------------------
def collect_choices(container) -> dict[str, list[tuple[str, str]]]:
    """name -> [(texto visible, value)] para <select> y grupos de radios."""
    out: dict[str, list[tuple[str, str]]] = {}
    for sel in container.find_all("select"):
        name = sel.get("name")
        if not name:
            continue
        out[name] = [(clean(o.get_text(" ")), o.get("value", clean(o.get_text(" "))))
                     for o in sel.find_all("option")]
    for inp in container.find_all("input", attrs={"type": "radio"}):
        name = inp.get("name")
        if not name:
            continue
        label = ""
        if inp.get("id"):
            lab = container.find("label", attrs={"for": inp["id"]})
            if lab:
                label = clean(lab.get_text(" "))
        if not label:
            sib = inp.next_sibling
            label = clean(sib if isinstance(sib, str) else (sib.get_text(" ") if sib else ""))
        out.setdefault(name, []).append((label, inp.get("value", label)))
    return out


ANIO_RE = re.compile(r"\b(20\d{2})\b")


def anio_de(text: str, value: str) -> int | None:
    """Año (2000-2099) que representa una opción, por su texto o su valor."""
    m = ANIO_RE.search(text or "")
    if m:
        return int(m[1])
    v = (value or "").strip()
    return int(v) if re.fullmatch(r"20\d{2}", v) else None


def es_lista_de_anios(opts: list[tuple[str, str]]) -> bool:
    """Lista de años, tolerando opciones vacías o "Seleccione el año"."""
    anios = [o for o in opts if anio_de(*o) is not None]
    resto = [o for o in opts if anio_de(*o) is None]
    return bool(anios) and all(not re.search(r"\d", o[0]) for o in resto)


def es_opcion_vacia(text: str, value: str) -> bool:
    t = fold(text)
    return not t or not (value or "").strip() or t.startswith(("seleccion", "elegi", "-"))


def clasificar(choices: dict) -> tuple:
    """(puerto, año, mes) dentro de los campos de un formulario; None si falta."""
    port = year = month = None
    for name, opts in choices.items():
        texts = [fold(t) for t, _ in opts]
        if any("buenos aires" in t or "mar del plata" in t for t in texts):
            port = (name, opts)
        elif any("enero" in t for t in texts):
            month = (name, opts)
        elif es_lista_de_anios(opts):
            year = (name, opts)
    return port, year, month


def campos_ocultos(form) -> dict:
    hidden = {}
    for inp in form.find_all("input"):
        t = (inp.get("type") or "text").lower()
        if inp.get("name") and t in ("hidden", "submit"):
            hidden[inp["name"]] = inp.get("value", "")
    return hidden


def armar_form(form, page_url, port, year, month, session) -> dict:
    return {
        "action": urljoin_safe(page_url, form.get("action") or "RE_TablasDeMarea.asp"),
        "method": (form.get("method") or "post").upper(),
        "hidden": campos_ocultos(form),
        "port": port, "year": year, "month": month,
        "session": session,
    }


def discover_forms(session: requests.Session) -> dict[int, dict]:
    """Formulario de consulta para cada año publicado: {2026: form, 2027: form}.

    Soporta dos esquemas del SHN:
      1) puerto, año y mes en el mismo formulario (esquema usado hasta 2026);
      2) el año se elige aparte (menú que recarga la página) y después aparece
         el formulario de puerto y mes de ese año.
    """
    r = request(session, "GET", FORM_URL)
    guardar("formulario.html", r.text)
    soup = BeautifulSoup(r.text, "html.parser")
    forms = soup.find_all("form") or [soup]

    for form in forms:  # 1) todo en un mismo formulario
        port, year, month = clasificar(collect_choices(form))
        if port and year and month:
            base = armar_form(form, r.url, port, year, month, session)
            out = {a: base for a in (anio_de(t, v) for t, v in year[1]) if a}
            if out:
                return out

    candidatos = forms + ([soup] if forms[0] is not soup else [])
    for cont in candidatos:  # 2) el año se elige aparte
        _, year, _ = clasificar(collect_choices(cont))
        if year:
            out = formularios_por_anio(cont, r, year)
            if out:
                return out
            break

    raise RuntimeError(
        "No pude identificar el formulario del SHN (puerto/año/mes). "
        "Revisá debug/formulario.html (artefacto debug-html) o corré con --dump-form.")


def nueva_sesion() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def intentos_anio(cont, page_url: str, yname: str, val: str) -> list[tuple]:
    """Formas razonables de elegir el año en la página (en orden de preferencia)."""
    out = []
    if cont.name == "form":
        payload = campos_ocultos(cont)
        payload[yname] = val
        action = urljoin_safe(page_url, cont.get("action") or page_url)
        if (cont.get("method") or "get").lower() == "post":
            out.append(("POST", action, {"data": payload, "headers": {"Referer": page_url}}))
        else:
            out.append(("GET", action, {"params": payload}))
    campo = cont.find(["select", "input"], attrs={"name": yname})
    js = (campo.get("onchange") or "") if campo else ""
    m = re.search(r"['\"]([^'\"]*\.asp[^'\"]*)['\"]", js)
    if m:
        url = m[1] + (val if m[1].endswith("=") else "")
        out.append(("GET", urljoin_safe(page_url, url), {}))
    out.append(("GET", page_url, {"params": {yname: val}}))
    out.append(("POST", page_url, {"data": {yname: val}, "headers": {"Referer": page_url}}))
    return out


def anio_marcado(soup, yname: str, val: str) -> bool:
    """True si la página muestra elegido ese año (opción seleccionada o campo oculto)."""
    for tag in soup.find_all(attrs={"name": yname}):
        if tag.name == "select":
            o = tag.find("option", selected=True)
            if o is not None and o.get("value", clean(o.get_text(" "))) == val:
                return True
        elif tag.name == "input":
            t = (tag.get("type") or "text").lower()
            if tag.get("value") == val and (t == "hidden" or tag.has_attr("checked")):
                return True
    return False


def formularios_por_anio(cont, r0, year) -> dict[int, dict]:
    yname, yopts = year
    out: dict[int, dict] = {}
    for text, val in yopts:
        anio = anio_de(text, val)
        if anio is None:
            continue
        # Una sesión por año, por si el SHN recuerda el año elegido en la sesión.
        s = nueva_sesion()
        try:
            request(s, "GET", FORM_URL, retries=2)
        except RuntimeError:
            pass
        for method, url, kw in intentos_anio(cont, r0.url, yname, val):
            try:
                rr = request(s, method, url, retries=2, **kw)
            except RuntimeError:
                continue
            guardar(f"formulario_{anio}.html", rr.text)
            sub = formulario_del_anio(rr, yname, val, anio, s)
            if sub:
                log.info("formulario del año %d: %s %s", anio, method, rr.url)
                out[anio] = sub
                break
        else:
            log.warning("no pude abrir el formulario del año %d", anio)
    return out


def formulario_del_anio(rr, yname: str, val: str, anio: int, session) -> dict | None:
    soup = BeautifulSoup(rr.text, "html.parser")
    for form in (soup.find_all("form") or [soup]):
        port, year, month = clasificar(collect_choices(form))
        if not (port and month):
            continue
        if year is not None:
            # trae su propio campo de año: la consulta lo manda explícito
            if any(anio_de(t, v) == anio for t, v in year[1]):
                return armar_form(form, rr.url, port, year, month, session)
            continue
        # Sin campo de año: solo se acepta si la página muestra ese año elegido.
        # Si no, podríamos guardar mareas de un año con la fecha de otro.
        if not anio_marcado(soup, yname, val):
            continue
        f = armar_form(form, rr.url, port, None, month, session)
        f["hidden"].setdefault(yname, val)
        return f
    return None


def urljoin_safe(base: str, ref: str) -> str:
    from urllib.parse import urljoin
    return urljoin(base, ref)


def option_for_year(form, year: int):
    if form["year"] is None:  # el año ya quedó elegido en la página del formulario
        return ""
    for text, val in form["year"][1]:
        if anio_de(text, val) == year:
            return val
    return None


def option_for_month(form, month: int):
    names = {MESES[month - 1]} | ({"septiembre"} if month == 9 else set())
    for text, val in form["month"][1]:
        if fold(text).lstrip("* ") in names:
            return val
    return None


def port_value(form, label: str):
    for text, val in form["port"][1]:
        if fold(text) == fold(label):
            return val
    return None


def query_port_month(form, port_value, year_value, month_value) -> str:
    session = form["session"]
    payload = dict(form["hidden"])
    payload[form["port"][0]] = port_value
    if form["year"] is not None:
        payload[form["year"][0]] = year_value
    payload[form["month"][0]] = month_value
    if form["method"] == "GET":
        r = request(session, "GET", form["action"], params=payload)
    else:
        r = request(session, "POST", form["action"], data=payload,
                    headers={"Referer": FORM_URL})
    return r.text


# --------------------------------------------------------------------------
# parser de la respuesta
# --------------------------------------------------------------------------
TIME_RE = re.compile(r"^(\d{1,2})[:hH.](\d{2})$")
HEIGHT_RE = re.compile(r"^[-−+]?\d+[.,]\d{1,3}$")
INT_RE = re.compile(r"^\d{1,2}$")
MIN_RE = re.compile(r"^\d{2}$")


def parse_row_tokens(tokens: list[str]):
    """[día, hora, altura, ...] -> (día | None, [(h, m, altura), ...]).

    Formatos soportados: una marea por fila con el día solo en la primera fila
    del día (formato actual del SHN), o varias mareas en la misma fila.
    """
    tokens = [t for t in tokens if t]
    while tokens and re.fullmatch(r"[^\W\d_]+\.?", tokens[0]):  # descarta "Lu", "Sáb"
        tokens.pop(0)
    if not tokens:
        return None
    if TIME_RE.match(tokens[0]):
        # Fila sin día: el SHN pone el día solo en la primera marea de cada día.
        day, rest = None, tokens
    else:
        if not INT_RE.match(tokens[0]):
            return None
        day = int(tokens[0])
        if not 1 <= day <= 31:
            return None
        rest = tokens[1:]
    i, events = 0, []
    while i < len(rest):
        t, step, h, mi = rest[i], 0, None, None
        mt = TIME_RE.match(t)
        if mt:
            h, mi, step = int(mt[1]), int(mt[2]), 1
        elif INT_RE.match(t) and i + 1 < len(rest) and MIN_RE.match(rest[i + 1]):
            h, mi, step = int(t), int(rest[i + 1]), 2
        if (step and h <= 23 and mi <= 59 and i + step < len(rest)
                and HEIGHT_RE.match(rest[i + step])):
            val = float(rest[i + step].replace(",", ".").replace("−", "-"))
            events.append((h, mi, val))
            i += step + 1
        else:
            i += 1
    return (day, events) if events else None


def parse_month(html: str, year: int, month: int) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    rows: list[list[str]] = []
    for tr in soup.find_all("tr"):
        if tr.find("table"):
            continue
        toks = []
        for c in tr.find_all(["td", "th"]):
            toks.extend(clean(c.get_text(" ")).split(" "))
        rows.append(toks)
    parsed = [p for p in (parse_row_tokens(r) for r in rows) if p]
    if not parsed:  # respaldo: texto plano línea por línea
        for line in soup.get_text("\n").splitlines():
            p = parse_row_tokens(clean(line).split(" "))
            if p:
                parsed.append(p)

    last_day = monthrange(year, month)[1]
    seen, out, current = set(), [], None
    for day, evs in parsed:
        if day is not None:
            current = day
        if current is None or current > last_day:
            continue
        for h, mi, alt in evs:
            key = (current, h, mi)
            if key in seen:
                continue
            seen.add(key)
            out.append({"fecha": date(year, month, current).isoformat(),
                        "hora": f"{h:02d}:{mi:02d}", "altura_m": alt})
    out.sort(key=lambda e: (e["fecha"], e["hora"]))
    return out


def label_extremes(events: list[dict]) -> None:
    """Marca pleamar/bajamar comparando con los vecinos (máximos y mínimos locales).

    La respuesta del SHN no siempre rotula cada columna, así que 'tipo' es
    derivado; queda en null cuando es ambiguo.
    """
    events.sort(key=lambda e: (e["fecha"], e["hora"]))
    n = len(events)
    for i, e in enumerate(events):
        h = e["altura_m"]
        if i == 0 or i == n - 1:  # sin vecino a un lado no hay forma confiable de saberlo
            e["tipo"] = None
            continue
        a, b = events[i - 1]["altura_m"], events[i + 1]["altura_m"]
        if h > a and h > b:
            e["tipo"] = "pleamar"
        elif h < a and h < b:
            e["tipo"] = "bajamar"
        else:
            e["tipo"] = None


# --------------------------------------------------------------------------
# persistencia
# --------------------------------------------------------------------------
def merge_port(path: Path, label: str, new_events: list[dict], now_iso: str) -> dict:
    doc = {"puerto": label, "slug": slugify(label), "huso_horario": "UTC-3",
           "fuente": FORM_URL, "mareas": []}
    if path.exists():
        doc.update(json.loads(path.read_text(encoding="utf-8")))
    merged = {(e["fecha"], e["hora"]): e for e in doc["mareas"]}
    for e in new_events:
        merged[(e["fecha"], e["hora"])] = {k: e[k] for k in ("fecha", "hora", "altura_m")}
    doc["mareas"] = list(merged.values())
    label_extremes(doc["mareas"])
    doc["actualizado"] = now_iso
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return doc


def write_aggregates(now_iso: str, failures: list[dict], skipped: list[dict]) -> None:
    index, rows = [], []
    for p in sorted((DATA / "puertos").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        fechas = [e["fecha"] for e in d["mareas"]]
        index.append({"puerto": d["puerto"], "slug": d["slug"], "archivo": f"puertos/{p.name}",
                      "desde": min(fechas, default=None), "hasta": max(fechas, default=None),
                      "registros": len(fechas)})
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--meses", type=int, default=3, help="cantidad de meses a bajar desde el mes actual (def. 3)")
    ap.add_argument("--desde", help="mes inicial AAAA-MM (def. mes actual en Argentina)")
    ap.add_argument("--puertos", help="filtro por texto, separado por comas (ej. 'mar del plata,quequen')")
    ap.add_argument("--pausa", type=float, default=1.0, help="segundos entre consultas (def. 1)")
    ap.add_argument("--debug-dir", help="guarda el HTML crudo de cada consulta en esta carpeta")
    ap.add_argument("--dump-form", action="store_true", help="muestra el formulario detectado y sale")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    global DEBUG_DIR
    debug = Path(args.debug_dir) if args.debug_dir else None
    if debug:
        debug.mkdir(parents=True, exist_ok=True)
        DEBUG_DIR = debug

    start = (datetime.strptime(args.desde + "-01", "%Y-%m-%d").date() if args.desde
             else datetime.now(AR_TZ).date())
    periods = months_to_fetch(start, args.meses)

    session = nueva_sesion()
    forms = discover_forms(session)
    log.info("años publicados por el SHN: %s", ", ".join(str(a) for a in sorted(forms)))
    if args.dump_form:
        print(json.dumps({str(a): {k: (v if k in ("action", "method", "hidden") else
                                      ({"campo": v[0], "opciones": v[1]} if v else None))
                                  for k, v in f.items() if k != "session"}
                          for a, f in sorted(forms.items())},
                         ensure_ascii=False, indent=1))
        return 0

    ref = forms.get(start.year) or forms[min(forms)]
    ports = [(t, v) for t, v in ref["port"][1] if not es_opcion_vacia(t, v)]
    if args.puertos:
        wanted = [fold(x) for x in args.puertos.split(",") if x.strip()]
        ports = [(t, v) for t, v in ports if any(w in fold(t) for w in wanted)]
    if not ports:
        log.error("ningún puerto coincide")
        return 2

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (DATA / "puertos").mkdir(parents=True, exist_ok=True)

    failures, skipped, total = [], [], 0
    log.info("%d puertos x %d meses", len(ports), len(periods))
    for label, _ in ports:
        events: list[dict] = []
        for (y, m) in periods:
            form = forms.get(y)
            yv = option_for_year(form, y) if form else None
            mv = option_for_month(form, m) if form else None
            if yv is None or mv is None:
                log.warning("%s: el SHN aún no publica %d-%02d, se omite", label, y, m)
                continue
            pval = port_value(form, label)
            if pval is None:
                log.warning("%s: no figura en las tablas %d, se omite", label, y)
                skipped.append({"puerto": label, "periodo": f"{y}-{m:02d}",
                                "motivo": f"el puerto no figura en las tablas {y}"})
                continue
            try:
                html = query_port_month(form, pval, yv, mv)
                guardar(f"{slugify(label)}_{y}-{m:02d}.html", html)
                evs = parse_month(html, y, m)
                if not evs:
                    raise ValueError("la respuesta no contiene mareas reconocibles")
                events += evs
                log.info("%-55s %d-%02d  %3d mareas", label, y, m, len(evs))
            except Exception as e:  # noqa: BLE001
                if any(k in fold(label) for k in SOLO_HORARIOS) and isinstance(e, ValueError):
                    log.warning("%s %d-%02d: sin pleamares/bajamares (¿solo alturas horarias?), se omite", label, y, m)
                    skipped.append({"puerto": label, "periodo": f"{y}-{m:02d}",
                                    "motivo": "sin pleamares/bajamares reconocibles"})
                else:
                    log.error("%s %d-%02d: %s", label, y, m, e)
                    failures.append({"puerto": label, "periodo": f"{y}-{m:02d}", "error": str(e)})
            time.sleep(args.pausa)
        if events:
            merge_port(DATA / "puertos" / f"{slugify(label)}.json", label, events, now_iso)
            total += len(events)

    write_aggregates(now_iso, failures, skipped)
    log.info("listo: %d mareas, %d fallas, %d omitidos", total, len(failures), len(skipped))
    if total == 0:
        return 2
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
