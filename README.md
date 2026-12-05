# mareas-shn-argentina

Descarga automáticamente las **predicciones de pleamares y bajamares** de los **48 puertos patrones**
del [Servicio de Hidrografía Naval (SHN)](https://www.hidro.gov.ar/oceanografia/tmareas/Form_TMareas.asp?op=1)
y las publica como JSON/CSV en este repositorio. Corre en GitHub Actions **una vez cada 7 días** (lunes).

> ⚠️ Datos del SHN, no oficiales en esta copia. **No usar para navegación**: para eso están las
> Tablas de Marea oficiales (H-610). Verificá los términos de uso de datos del SHN antes de redistribuir.

## Datos

| Archivo | Contenido |
|---|---|
| `data/puertos/<slug>.json` | Serie acumulada de un puerto (`fecha`, `hora`, `altura_m`, `tipo`) |
| `data/index.json` | Listado de puertos y rango de fechas disponible |
| `data/mareas.csv` | Todas las mareas de todos los puertos |
| `data/estado.json` | Resumen de la última corrida y fallas |

- Horas en **huso +3 (UTC-3)**; alturas en metros sobre el plano de reducción de cada puerto (LAT).
- `tipo` (`pleamar`/`bajamar`) se **deriva** comparando cada altura con sus vecinas; queda `null` si es ambiguo.
- Cada corrida baja **3 meses** por puerto (el actual y los dos siguientes) y **acumula** (no borra lo anterior).

URL para consumir desde otra app (reemplazá usuario/repo):
`https://raw.githubusercontent.com/USUARIO/mareas-shn-argentina/main/data/puertos/puerto-mar-del-plata.json`

## Cómo corre cada 7 días

El workflow usa un cron semanal (`17 9 * * 1`: lunes, 06:17 hora de Argentina), que equivale a un
intervalo exacto de 7 días. Podés forzar una corrida desde **Actions → Actualizar mareas SHN → Run workflow**.

Cada corrida cubre el mes actual + 2 siguientes (~144 consultas con 1 s de pausa, pocos minutos), así que
siempre hay al menos 2 meses de pronóstico por delante.

## Uso local

```bash
pip install -r requirements.txt
python scripts/shn_mareas.py --dump-form                      # ver cómo detecta el formulario del SHN
python scripts/shn_mareas.py --puertos "mar del plata" -v --debug-dir debug
python scripts/shn_mareas.py                                  # todos los puertos, 3 meses (default)
```

## Si el SHN cambia su página

El script descubre solo los campos del formulario (puerto/año/mes) y parsea la respuesta de forma
tolerante (tablas o texto). Si falla, el workflow queda en rojo, **igual commitea lo que sí pudo bajar**,
y sube el HTML crudo como artefacto `debug-html` para ajustar `parse_month()`.

## Alcance

Incluye los 48 puertos patrones. **No** incluye los puertos secundarios (se calculan con diferencias
sobre un patrón), el suplemento antártico ni las predicciones horarias.

## Licencia

Código: MIT. Datos: Servicio de Hidrografía Naval, República Argentina.
