#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
scraper_cjf.py
==============
Recorre los expedientes que ya existen en la tabla `asuntos` de Supabase,
entra al portal del CJF de cada uno y extrae del ÚLTIMO acuerdo:
  - cuaderno
  - fecha del auto
  - fecha de publicación
  - síntesis (intenta la completa; si no, usa el resumen de la tabla)

Guarda esos 4 datos de vuelta en la misma fila de `asuntos`.
Solo escribe esas 4 columnas: nunca toca nombre, status, obs, etc.

Variables de entorno (se configuran como Secrets en GitHub):
  SUPABASE_URL   -> https://xxxx.supabase.co
  SUPABASE_KEY   -> la service_role key
"""


import json
import os
import re
import sys
import time
import warnings
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import urlparse, parse_qs

import requests
from bs4 import BeautifulSoup
from urllib3.exceptions import InsecureRequestWarning

# El portal del CJF tiene el certificado SSL mal configurado.
# Se ignora la verificación (igual que en el notebook) y se silencia el aviso.
warnings.simplefilter("ignore", InsecureRequestWarning)

# ─────────────────────────────────────────────────────────────────────────────
#  Configuración
# ─────────────────────────────────────────────────────────────────────────────
# Las credenciales SIEMPRE se leen de los Secrets de GitHub.
# Nunca deben escribirse aquí, porque este archivo es público.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
if not SUPABASE_URL or not SUPABASE_KEY:
    print("ERROR: faltan las variables SUPABASE_URL o SUPABASE_KEY.")
    sys.exit(1)

CJF_CAPTURA = "https://www.dgej.cjf.gob.mx/siseinternet/reportes/vercaptura.aspx"
CJF_ACUERDO = "https://www.dgej.cjf.gob.mx/siseinternet/Actuaria/VerAcuerdo.aspx"

SB_HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json",
}

WEB_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0 Safari/537.36"),
    "Accept-Language": "es-MX,es;q=0.9",
}

PAUSA = 2.0          # segundos entre expedientes, para no saturar el portal
TIMEOUT = 45


# ─────────────────────────────────────────────────────────────────────────────
#  Utilidades
# ─────────────────────────────────────────────────────────────────────────────
def fecha_a_iso(f: str) -> str:
    """'03-07-2026' o '03/07/2026'  ->  '2026-07-03'.  Vacío si no coincide."""
    if not f:
        return ""
    m = re.match(r"(\d{2})[-/](\d{2})[-/](\d{4})", f.strip())
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else ""


def fecha_a_barras(f: str) -> str:
    """'03-07-2026' -> '03/07/2026' (formato que pide la URL de síntesis)."""
    return (f or "").strip().replace("-", "/")


def datos_de_url(asunto: dict):
    """
    Saca organismo / expediente / tipoasunto / tipoprocedimiento de la columna
    `url` del asunto. Devuelve dict o None si no es una URL del CJF.
    """
    url = (asunto.get("url") or "").strip()
    if "dgej.cjf.gob.mx" not in url:
        return None
    try:
        q = parse_qs(urlparse(url).query)
        organismo  = q.get("organismo", [""])[0]
        expediente = q.get("expediente", [""])[0]
        if not organismo or not expediente:
            return None
        return {
            "organismo":  organismo,
            "expediente": expediente,
            "tipoasunto": q.get("tipoasunto", ["1"])[0],
            "tipoproc":   q.get("tipoprocedimiento", ["0"])[0],
        }
    except Exception as e:
        print(f"    ! URL no interpretable: {e}")
        return None


# ─────────────────────────────────────────────────────────────────────────────
#  Scraping
# ─────────────────────────────────────────────────────────────────────────────

# link "Ver síntesis" tiene href de esta forma:
#   javascript:DoVerAcuerdo(76,13,38599146,1,"18/12/2025 12:00:00 a.m.","19/12/2025 12:00:00 a.m.","981/2025")
# En orden: organismo, no. de acuerdo, NEUN, listaAsuId, fecha de auto,
# fecha de publicación, expediente. El id de ese <a> cambia según cuántos
# acuerdos tenga la tabla, así que NO se busca por id: se busca por el
# patrón del href, que es estable.

PATRON_DOVERACUERDO = re.compile(
    r"DoVerAcuerdo\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,"
    r"\s*\"([^\"]+)\"\s*,\s*\"([^\"]+)\"\s*,\s*\"([^\"]+)\"\s*\)"
)


def leer_ultimo_acuerdo(sesion, d: dict):
    """
    Abre la página de captura del expediente y devuelve los datos del acuerdo
    MÁS RECIENTE (comparando fechas reales, no la posición en la tabla).

    Los parámetros para armar la liga de la síntesis completa (organismo,
    no. de acuerdo, NEUN, tipoasunto, expediente y fechas) se sacan
    directamente del href "Ver síntesis" del renglón elegido, no de un
    <span id="lblNEUN"> global de la página. Así queda garantizado que el
    NEUN y las fechas correspondan exactamente a ese acuerdo.
    """
    url = (f"{CJF_CAPTURA}?tipoasunto={d['tipoasunto']}&organismo={d['organismo']}"
           f"&expediente={d['expediente']}&tipoprocedimiento={d['tipoproc']}")

    r = sesion.get(url, timeout=TIMEOUT, verify=False)
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"

    soup  = BeautifulSoup(r.content, "html.parser")
    tabla = soup.find("table", id="grvAcuerdos")
    if not tabla:
        return None, "sin tabla de acuerdos"

    filas = tabla.find_all("tr")
    if len(filas) < 2:
        return None, "tabla vacía"

    def fecha_orden(f):
        # '18/12/2025' o '18-12-2025' -> '20251218' (para comparar como texto)
        m = re.match(r"(\d{2})[-/](\d{2})[-/](\d{4})", (f or "").strip())
        return f"{m.group(3)}{m.group(2)}{m.group(1)}" if m else "00000000"

    candidatos = []
    for fila in filas[1:]:               # saltar encabezado
        celdas = fila.find_all("td")
        if len(celdas) < 5:
            continue

        link = fila.find("a", href=re.compile(r"DoVerAcuerdo"))
        if not link:
            continue
        m = PATRON_DOVERACUERDO.search(link.get("href", ""))
        if not m:
            continue

        (organismo_row, no_row, neun_row, listaasuid_row,
         fauto_full, fpub_full, exped_row) = m.groups()

        # '18/12/2025 12:00:00 a.m.' -> '18/12/2025'
        fecha_auto = fauto_full.split(" ")[0]
        fecha_pub  = fpub_full.split(" ")[0]

        clave = fecha_orden(fecha_pub) or fecha_orden(fecha_auto)
        candidatos.append((clave, {
            "no":         no_row,
            "fecha_auto": fecha_auto,
            "fecha_pub":  fecha_pub,
            "cuaderno":   celdas[2].get_text(strip=True),
            "resumen":    celdas[4].get_text(" ", strip=True),
            "neun":       neun_row,
            "organismo":  organismo_row,
            "expediente": exped_row,
            # OJO: esto es listaAsuId (4º valor de DoVerAcuerdo), NO el
            # "tipoasunto" de la URL de captura. Ver nota arriba.
            "listaasuid": listaasuid_row,
        }))

    if not candidatos:
        return None, "renglón incompleto"

    # El más reciente es el de la clave de fecha más alta
    candidatos.sort(key=lambda x: x[0])
    return candidatos[-1][1], None


def leer_sintesis_completa(sesion, d: dict, ac: dict) -> str:
    """
    Abre la página VerAcuerdo.aspx del acuerdo y devuelve el texto completo.
    Si algo falla, devuelve cadena vacía (el caller usará el resumen corto).
    """
    if not ac.get("neun") or not ac.get("no"):
        return ""

    # Preferir los valores sacados del propio renglón (ac); si por alguna
    # razón no vinieran, usar los de la URL original (d) como respaldo
    # (respaldo imperfecto: d["tipoasunto"] no es lo mismo que listaAsuId,
    # ver la nota junto a PATRON_DOVERACUERDO más arriba; solo se usa si
    # de plano no se pudo leer el listaAsuId real del renglón).
    organismo  = ac.get("organismo")  or d["organismo"]
    expediente = ac.get("expediente") or d["expediente"]
    listaasuid = ac.get("listaasuid") or d["tipoasunto"]

    url = (f"{CJF_ACUERDO}?listaAcOrd={ac['no']}&listaCatOrg={organismo}"
           f"&listaNeun={ac['neun']}&listaAsuId={listaasuid}"
           f"&listaExped={expediente}"
           f"&listaFAuto={fecha_a_barras(ac['fecha_auto'])}"
           f"&listaFPublicacion={fecha_a_barras(ac['fecha_pub'])}")

    try:
        r = sesion.get(url, timeout=TIMEOUT, verify=False)
        if r.status_code != 200:
            return ""
        soup = BeautifulSoup(r.content, "html.parser")

        # El texto del acuerdo suele venir en un <span>/<div> largo.
        # Se toma el bloque de texto más extenso de la página.
        candidatos = []
        for tag in soup.find_all(["span", "div", "td", "pre"]):
            txt = tag.get_text("\n", strip=True)
            if txt and len(txt) > 120:
                candidatos.append(txt)
        if not candidatos:
            return ""
        texto = max(candidatos, key=len)

        # Limpieza ligera de espacios repetidos
        texto = re.sub(r"[ \t]+", " ", texto)
        texto = re.sub(r"\n{3,}", "\n\n", texto).strip()
        # Quitar caracteres de control que Supabase rechaza (causaban error 400)
        texto = "".join(ch for ch in texto if ch == "\n" or ch >= " ")
        # Recortar si es larguísimo, para no reventar la petición
        if len(texto) > 20000:
            texto = texto[:20000] + "…"
        return texto
    except Exception:
        return ""


# ─────────────────────────────────────────────────────────────────────────────
#  Supabase
# ─────────────────────────────────────────────────────────────────────────────
def obtener_asuntos():
    r = requests.get(f"{SUPABASE_URL}/rest/v1/asuntos",
                     headers=SB_HEADERS,
                     params={"select": "id,exp,nombre,circuito,tipo,url"},
                     timeout=30)
    r.raise_for_status()
    return r.json()


def actualizar_asunto(asunto_id: str, datos: dict):
    r = requests.patch(f"{SUPABASE_URL}/rest/v1/asuntos",
                       headers={**SB_HEADERS, "Prefer": "return=minimal"},
                       params={"id": f"eq.{asunto_id}"},
                       json=datos,
                       timeout=30)
    r.raise_for_status()


# ─────────────────────────────────────────────────────────────────────────────
#  Monitoreo del día
# ─────────────────────────────────────────────────────────────────────────────
def obtener_monitoreo(fecha: str):
    """Devuelve el registro de double-check de esa fecha, o None si no existe."""
    r = requests.get(f"{SUPABASE_URL}/rest/v1/doublecheck",
                     headers=SB_HEADERS,
                     params={"fecha": f"eq.{fecha}", "select": "*",
                             "order": "created_at.desc", "limit": "1"},
                     timeout=30)
    r.raise_for_status()
    filas = r.json()
    return filas[0] if filas else None


def guardar_monitoreo(fecha: str, data_dict: dict, existe: bool):
    """Crea o actualiza el double-check del día con el diccionario dado."""
    cuerpo = {"fecha": fecha, "data": json.dumps(data_dict, ensure_ascii=False)}
    if existe:
        r = requests.patch(f"{SUPABASE_URL}/rest/v1/doublecheck",
                           headers={**SB_HEADERS, "Prefer": "return=minimal"},
                           params={"fecha": f"eq.{fecha}"},
                           json={"data": cuerpo["data"]},
                           timeout=30)
    else:
        r = requests.post(f"{SUPABASE_URL}/rest/v1/doublecheck",
                          headers={**SB_HEADERS, "Prefer": "return=minimal"},
                          json=cuerpo, timeout=30)
    r.raise_for_status()


def armar_monitoreo(hoy: str, publicados_hoy: list):
    """
    Agrega al monitoreo del día los asuntos cuya fecha de publicación es hoy.

    Reglas acordadas:
      · Todos van a la sección "amparo" (el operador mueve los que no).
      · Nunca pisa lo que ya existe: si un expediente ya está en el
        monitoreo, se respeta tal cual y no se toca.
      · Si no hay monitoreo del día, lo crea.
    """
    if not publicados_hoy:
        print("\nNingún asunto se publicó hoy: no se toca el double check.")
        return

    print(f"\n{len(publicados_hoy)} asunto(s) publicados hoy. "
          f"Armando el double check…")

    registro = obtener_monitoreo(hoy)
    existe = registro is not None

    if existe:
        try:
            data = json.loads(registro["data"]) if isinstance(registro["data"], str) \
                   else registro["data"]
        except Exception:
            data = {}
        print("  · Ya había double check hoy: solo se agregan los que falten.")
    else:
        data = {}
        print("  · No había double check hoy: se crea uno nuevo.")

    # Estructura mínima que espera la página
    data.setdefault("scjn_lista", "")
    data.setdefault("otro_notas", "")
    data.setdefault("resumen", {})
    for sec in ("electoral", "scjn", "amparo"):
        data.setdefault(sec + "_asuntos", [])

    # Expedientes que YA están en el monitoreo (en cualquier sección)
    ya_estan = set()
    for sec in ("electoral", "scjn", "amparo"):
        for a in data.get(sec + "_asuntos", []):
            e = (a.get("exp") or "").strip().lower()
            if e:
                ya_estan.add(e)

    agregados = 0
    for c in publicados_hoy:
        exp = (c.get("exp") or "").strip()
        if not exp or exp.lower() in ya_estan:
            continue   # ya lo tiene el operador: se respeta

        # uid único, con marca de que vino del scraper
        uid = f"amparo_bot_{int(time.time()*1000)}_{agregados}"
        data["amparo_asuntos"].append({
            "uid":      uid,
            "asunto":   c.get("nombre") or "",
            "tipo":     c.get("tipo") or "",
            "juzgado":  c.get("circuito") or "",
            "cuaderno": c.get("cuaderno") or "",
            "exp":      exp,
            "fauto":    c.get("fecha_auto") or "",
            "fpub":     c.get("fecha_pub") or "",
            "sintesis": c.get("sintesis") or "",
            "notas":    "",
        })
        # Deja el espacio del resumen vacío, para que el operador lo escriba
        data["resumen"][uid] = ""
        agregados += 1
        print(f"    + {exp} — {c.get('nombre') or ''}")

    if agregados == 0:
        print("  · Todos ya estaban en el monitoreo: nada que agregar.")
        return

    guardar_monitoreo(hoy, data, existe)
    print(f"  ✓ Monitoreo actualizado con {agregados} asunto(s).")


# ─────────────────────────────────────────────────────────────────────────────
#  Principal
# ─────────────────────────────────────────────────────────────────────────────
def main():
    print("Iniciando scraper del CJF…\n")
    # Diagnóstico: mostrar a qué proyecto de Supabase se está conectando.
    # (No imprime la key completa, solo el proyecto de la URL.)
    print(f">>> Conectando a: {SUPABASE_URL}")
    asuntos = obtener_asuntos()
    print(f">>> {len(asuntos)} asuntos leídos de esa base.\n")
    print(f"{len(asuntos)} asuntos en la base de datos.\n")

    # Fecha de hoy en hora de México, usando la zona horaria real
    # (así coincide exactamente con lo que muestra la página web).
    hoy = datetime.now(ZoneInfo("America/Mexico_City")).strftime("%Y-%m-%d")
    print(f"Fecha de hoy (hora de México): {hoy}\n")

    sesion = requests.Session()
    sesion.headers.update(WEB_HEADERS)

    ok = sin_url = sin_datos = errores = 0
    completas = 0
    publicados_hoy = []      # asuntos cuya publicación es de hoy

    for a in asuntos:
        exp = a.get("exp") or "(sin exp)"
        d = datos_de_url(a)
        if not d:
            sin_url += 1
            continue

        print(f"• {exp}")
        try:
            ac, err = leer_ultimo_acuerdo(sesion, d)
            if err:
                print(f"    · {err}, se omite.")
                sin_datos += 1
                time.sleep(PAUSA)
                continue

            # Intentar la síntesis completa; si falla, usar la recortada
            sintesis = leer_sintesis_completa(sesion, d, ac)
            if sintesis:
                completas += 1
            else:
                sintesis = ac["resumen"]

            datos = {
                "cuaderno":   ac["cuaderno"],
                "fecha_auto": fecha_a_iso(ac["fecha_auto"]),
                "fecha_pub":  fecha_a_iso(ac["fecha_pub"]),
                "sintesis":   sintesis,
            }
            try:
                actualizar_asunto(a["id"], datos)
            except Exception:
                # Si falla con la síntesis completa, reintentar con la corta.
                # Así nunca se pierde el registro por un texto problemático.
                datos["sintesis"] = ac["resumen"]
                actualizar_asunto(a["id"], datos)
                sintesis = ac["resumen"]
                datos["sintesis"] = sintesis
            marca = "completa" if sintesis != ac["resumen"] else "resumen"
            nuevo = "  ← PUBLICADO HOY" if datos["fecha_pub"] == hoy else ""
            print(f"    ✓ {datos['cuaderno']} | auto {datos['fecha_auto']} | "
                  f"pub {datos['fecha_pub']} | síntesis {marca}{nuevo}")
            ok += 1

            # Si se publicó hoy, guardarlo para el monitoreo
            if datos["fecha_pub"] == hoy:
                publicados_hoy.append({**a, **datos})

        except Exception as e:
            print(f"    ! Error: {e}")
            errores += 1

        time.sleep(PAUSA)

    # ── Armar el borrador del monitoreo del día ──
    try:
        armar_monitoreo(hoy, publicados_hoy)
    except Exception as e:
        print(f"\n! No se pudo armar el monitoreo: {e}")

    print("\n─────────── Resumen ───────────")
    print(f"  Actualizados      : {ok}")
    print(f"    · con síntesis completa : {completas}")
    print(f"  Sin URL del CJF   : {sin_url}")
    print(f"  Sin acuerdos      : {sin_datos}")
    print(f"  Errores           : {errores}")
    print(f"  Publicados hoy    : {len(publicados_hoy)}")
    print("Listo.")


if __name__ == "__main__":
    main()