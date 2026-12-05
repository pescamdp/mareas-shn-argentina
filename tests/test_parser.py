"""Pruebas con HTML SINTÉTICO (no es una copia de la página del SHN)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import shn_mareas as s  # noqa: E402

TABLA_COLONES = """<table>
<tr><th>Día</th><th>Hora</th><th>Alt</th><th>Hora</th><th>Alt</th></tr>
<tr><td>1</td><td>03:10</td><td>1,52</td><td>09:25</td><td>0,48</td></tr>
<tr><td>2</td><td>15:40</td><td>1,60</td><td>21:50</td><td>0,40</td></tr>
<tr><td>31</td><td>04:00</td><td>1,00</td></tr></table>"""

TABLA_HM_SEPARADOS = """<table>
<tr><td>Sáb 1</td><td>03 10</td><td>1,52</td><td>09 25</td><td>0,48</td></tr>
<tr><td>2</td><td>15 40</td><td>1,60</td><td>21 50</td><td>0,40</td></tr></table>"""

TEXTO = "<pre>\n 1  03 10 1,52  09 25 0,48\n 2  15 40 1,60  21 50 0,40\n</pre>"


def test_colones_y_mes_corto():
    ev = s.parse_month(TABLA_COLONES, 2026, 11)  # noviembre: el día 31 no existe
    assert [(e["fecha"], e["hora"], e["altura_m"]) for e in ev] == [
        ("2026-11-01", "03:10", 1.52), ("2026-11-01", "09:25", 0.48),
        ("2026-11-02", "15:40", 1.60), ("2026-11-02", "21:50", 0.40)]


def test_hora_minuto_separados():
    assert len(s.parse_month(TABLA_HM_SEPARADOS, 2026, 12)) == 4


def test_texto_plano():
    assert len(s.parse_month(TEXTO, 2026, 12)) == 4


def test_etiquetado():
    ev = s.parse_month(TABLA_COLONES, 2026, 12)
    s.label_extremes(ev)
    assert ev[1]["tipo"] == "bajamar" and ev[2]["tipo"] == "pleamar"


def test_meses():
    assert s.months_to_fetch(__import__("datetime").date(2026, 12, 5), 2) == [(2026, 12), (2027, 1)]


def test_formato_real_shn_una_marea_por_fila():
    """Estructura real del SHN: una marea por fila, día solo en la primera del día."""
    html = (Path(__file__).parent / "fixtures" / "mar_del_plata_2026-12_recorte.html").read_text(encoding="utf-8")
    ev = s.parse_month(html, 2026, 12)
    assert len(ev) == 11  # 4 + 4 + 3; la tabla de estadísticas no genera mareas
    dia1 = [(e["hora"], e["altura_m"]) for e in ev if e["fecha"] == "2026-12-01"]
    assert dia1 == [("00:57", 1.04), ("05:59", 0.69), ("12:00", 1.64), ("20:31", 0.26)]
    assert sum(e["fecha"] == "2026-12-16" for e in ev) == 3
    s.label_extremes(ev)
    tipos = [e["tipo"] for e in ev if e["fecha"] == "2026-12-01"]
    assert tipos == [None, "bajamar", "pleamar", "bajamar"]  # el primero de la serie queda sin etiqueta
