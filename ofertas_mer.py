import os
import re
from datetime import datetime, time
import pandas as pd

from db_mer import ejecutar_sql, ejecutar_consulta_df, es_postgres


def _limpiar_texto(val):
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "none", "null", "<na>"):
        return ""
    if s.endswith(".0"):
        s = s[:-2]
    return s.strip()


def _normalizar_fecha(val):
    if val is None or pd.isna(val):
        return ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    s = _limpiar_texto(val)
    if not s:
        return ""
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    ts = pd.to_datetime(s, errors="coerce")
    if pd.isna(ts):
        return ""
    return ts.strftime("%Y-%m-%d")


def _normalizar_hora(val):
    if val is None or pd.isna(val):
        return ""
    if isinstance(val, (datetime, time)):
        return f"{val.hour:02d}:00"
    s = _limpiar_texto(val)
    if not s:
        return ""
    m = re.match(r"^(\d{1,2})(?::(\d{1,2}))?(?::(\d{1,2}))?$", s)
    if m:
        h = int(m.group(1))
        if 0 <= h <= 23:
            return f"{h:02d}:00"
    ts = pd.to_datetime(s, errors="coerce")
    if pd.isna(ts):
        return ""
    return f"{ts.hour:02d}:00"


def _detectar_nodo(nombre_archivo, nodo_override=None):
    if nodo_override and _limpiar_texto(nodo_override):
        return _limpiar_texto(nodo_override).upper()
    base = os.path.splitext(os.path.basename(nombre_archivo or ""))[0]
    partes = base.split("_")
    if len(partes) >= 2 and partes[-1].strip():
        return partes[-1].strip().upper()
    return base.strip().upper() or "SIN_NODO"


def asegurar_tabla_ofertas(conn):
    cur = conn.cursor()
    if es_postgres(conn):
        ejecutar_sql(
            cur,
            """
            CREATE TABLE IF NOT EXISTS dim_precios_ofertas_horarios (
                nodo TEXT NOT NULL,
                fecha_operacion TEXT NOT NULL,
                hora TEXT NOT NULL,
                precio_usd_mwh REAL NOT NULL DEFAULT 0.0,
                archivo_origen TEXT DEFAULT '',
                PRIMARY KEY (nodo, fecha_operacion, hora)
            )
            """,
        )
    else:
        ejecutar_sql(
            cur,
            """
            CREATE TABLE IF NOT EXISTS dim_precios_ofertas_horarios (
                nodo TEXT NOT NULL,
                fecha_operacion TEXT NOT NULL,
                hora TEXT NOT NULL,
                precio_usd_mwh REAL NOT NULL DEFAULT 0.0,
                archivo_origen TEXT DEFAULT '',
                PRIMARY KEY (nodo, fecha_operacion, hora)
            )
            """,
        )
    conn.commit()
    cur.close()


def parsear_oferta_excel(archivo_o_bytes, nombre_archivo="", nodo_override=None):
    """
    Lee el archivo de oferta (ej. PNM02112026S_Prados.xlsx) y devuelve un DataFrame
    limpio solo con: nodo, fecha_operacion, hora, precio_usd_mwh, archivo_origen.
    """
    nombre_ref = nombre_archivo or (
        archivo_o_bytes if isinstance(archivo_o_bytes, str) else getattr(archivo_o_bytes, "name", "")
    )
    nodo = _detectar_nodo(nombre_ref, nodo_override=nodo_override)

    xls = pd.ExcelFile(archivo_o_bytes)
    hoja = "FORMATO SEMANAL" if "FORMATO SEMANAL" in xls.sheet_names else xls.sheet_names[0]
    df_raw = pd.read_excel(xls, sheet_name=hoja, header=None)

    # Localizar fila de encabezados (FECHA / HORA / COSTO VG)
    fila_hdr = None
    col_fecha = col_hora = col_precio = None
    for idx, row in df_raw.iterrows():
        textos = [_limpiar_texto(v).upper() for v in row.tolist()]
        if "FECHA" in textos and "HORA" in textos:
            fila_hdr = idx
            col_fecha = textos.index("FECHA")
            col_hora = textos.index("HORA")
            for c_i, t in enumerate(textos):
                if "COSTO VG" in t or "PRECIO" in t:
                    col_precio = c_i
                    break
            break

    if fila_hdr is None or col_fecha is None or col_hora is None or col_precio is None:
        # Estructura estándar de FORMATO SEMANAL (encabezado en fila 12, datos desde fila 13)
        col_fecha, col_hora, col_precio = 1, 2, 4
        datos = df_raw.iloc[13:]
    else:
        datos = df_raw.iloc[fila_hdr + 1 :]

    registros = []
    for _, r in datos.iterrows():
        f_iso = _normalizar_fecha(r.iloc[col_fecha] if col_fecha < len(r) else None)
        h_str = _normalizar_hora(r.iloc[col_hora] if col_hora < len(r) else None)
        p_raw = r.iloc[col_precio] if col_precio < len(r) else None
        if not f_iso or not h_str or p_raw is None or pd.isna(p_raw):
            continue
        try:
            precio = float(p_raw)
        except (ValueError, TypeError):
            continue
        registros.append(
            {
                "nodo": nodo,
                "fecha_operacion": f_iso,
                "hora": h_str,
                "precio_usd_mwh": precio,
                "archivo_origen": os.path.basename(nombre_ref or ""),
            }
        )

    if not registros:
        return pd.DataFrame(
            columns=["nodo", "fecha_operacion", "hora", "precio_usd_mwh", "archivo_origen"]
        )

    df_out = pd.DataFrame(registros)
    df_out = df_out.drop_duplicates(subset=["nodo", "fecha_operacion", "hora"], keep="last")
    return df_out.reset_index(drop=True)


def cargar_ofertas_excel(conn, archivos, nodos_por_archivo=None):
    """
    Carga uno o varios archivos de ofertas en dim_precios_ofertas_horarios.
    Retorna un resumen con cantidad de filas cargadas y nodos actualizados.
    """
    asegurar_tabla_ofertas(conn)
    if not isinstance(archivos, (list, tuple)):
        archivos = [archivos]

    nodos_por_archivo = nodos_por_archivo or {}
    total_filas = 0
    nodos_cargados = set()

    cur = conn.cursor()
    pg = es_postgres(conn)

    for arch in archivos:
        nombre = getattr(arch, "name", "") if not isinstance(arch, str) else arch
        nodo_ov = nodos_por_archivo.get(nombre)
        df_of = parsear_oferta_excel(arch, nombre_archivo=nombre, nodo_override=nodo_ov)
        if df_of.empty:
            continue

        for _, row in df_of.iterrows():
            if pg:
                ejecutar_sql(
                    cur,
                    """
                    INSERT INTO dim_precios_ofertas_horarios
                        (nodo, fecha_operacion, hora, precio_usd_mwh, archivo_origen)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (nodo, fecha_operacion, hora)
                    DO UPDATE SET
                        precio_usd_mwh = EXCLUDED.precio_usd_mwh,
                        archivo_origen = EXCLUDED.archivo_origen
                    """,
                    (
                        row["nodo"],
                        row["fecha_operacion"],
                        row["hora"],
                        float(row["precio_usd_mwh"]),
                        row["archivo_origen"],
                    ),
                )
            else:
                ejecutar_sql(
                    cur,
                    """
                    INSERT OR REPLACE INTO dim_precios_ofertas_horarios
                        (nodo, fecha_operacion, hora, precio_usd_mwh, archivo_origen)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        row["nodo"],
                        row["fecha_operacion"],
                        row["hora"],
                        float(row["precio_usd_mwh"]),
                        row["archivo_origen"],
                    ),
                )
            total_filas += 1
            nodos_cargados.add(row["nodo"])

    conn.commit()
    cur.close()
    return {
        "filas_cargadas": total_filas,
        "nodos": sorted(nodos_cargados),
    }


def obtener_mapa_precios_ofertas(conn, fecha_inicio=None, fecha_fin=None):
    """
    Devuelve dict {(NODO_UPPER, 'YYYY-MM-DD', 'HH:00'): precio_usd_mwh}
    y fallback por nodo {(NODO_UPPER, 'HH:00'): precio_usd_mwh}.
    """
    asegurar_tabla_ofertas(conn)
    sql = """
        SELECT UPPER(TRIM(nodo)) AS nodo,
               fecha_operacion,
               hora,
               precio_usd_mwh
        FROM dim_precios_ofertas_horarios
        WHERE 1=1
    """
    params = []
    if fecha_inicio and fecha_fin:
        sql += " AND fecha_operacion BETWEEN ? AND ?"
        params.extend([str(fecha_inicio)[:10], str(fecha_fin)[:10]])
    elif fecha_inicio:
        sql += " AND fecha_operacion = ?"
        params.append(str(fecha_inicio)[:10])

    df = ejecutar_consulta_df(sql, conn, params=params)
    por_fecha_hora = {}
    por_hora = {}
    if not df.empty:
        for _, r in df.iterrows():
            nodo = _limpiar_texto(r.get("nodo")).upper()
            f_iso = _limpiar_texto(r.get("fecha_operacion"))[:10]
            h_str = _normalizar_hora(r.get("hora"))
            pr = float(r.get("precio_usd_mwh") or 0.0)
            if nodo and h_str:
                if f_iso:
                    por_fecha_hora[(nodo, f_iso, h_str)] = pr
                por_hora[(nodo, h_str)] = pr
    return por_fecha_hora, por_hora
