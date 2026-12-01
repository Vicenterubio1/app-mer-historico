import os
import re
import unicodedata
from datetime import datetime, time
import pandas as pd

from db_mer import ejecutar_sql, ejecutar_consulta_df, es_postgres

# Mapeo por defecto entre punto de medida / contrato y el nodo canónico de oferta.
MAPEO_NODO_OFERTA_DEFAULT = {
    "3_3183_012": "COPAN",
    "6GPANAM|3_3183_012": "COPAN",
    "3_3310_006": "PRADOS",
    "6GPANAM|3_3310_006": "PRADOS",
}

# Posibles nombres o variantes con las que puede aparecer cada nodo en BD.
ALIAS_NODOS_OFERTA = {
    "COPAN": [
        "COPAN",
        "COPAN U1",
        "COPAN_U1",
        "COPAN 1",
        "COPAN_1",
    ],
    "PRADOS": [
        "PRADOS",
        "PNM",
        "PNM U1",
        "PNM_U1",
        "PNM PRADOS",
        "PNM_PRADOS",
        "PRADOS U1",
        "PRADOS_U1",
    ],
}


def _sin_tildes(texto):
    if not texto:
        return ""
    norm = unicodedata.normalize("NFKD", str(texto))
    return "".join(ch for ch in norm if not unicodedata.combining(ch))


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
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d-%b-%y", "%d-%b-%Y", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    ts = pd.to_datetime(s, errors="coerce", dayfirst=True)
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


def _canonizar_nodo(raw_nodo):
    n = _sin_tildes(_limpiar_texto(raw_nodo)).upper()
    if not n:
        return ""
    if n in ("PNM", "PNM U1", "PNM_U1", "PRADOS", "PRADOS U1", "PRADOS_U1", "PNM PRADOS", "PNM_PRADOS"):
        return "PRADOS"
    if n in ("COPAN", "COPAN U1", "COPAN_U1", "COPAN 1", "COPAN_1"):
        return "COPAN"
    return n


def _detectar_nodo(nombre_archivo, nodo_override=None, codigo_central=""):
    if nodo_override and _limpiar_texto(nodo_override):
        return _canonizar_nodo(nodo_override)
    base_up = _sin_tildes(os.path.splitext(os.path.basename(nombre_archivo or ""))[0]).upper()
    if "PRADO" in base_up:
        return "PRADOS"
    if "COPAN" in base_up:
        return "COPAN"
    cod_c = _canonizar_nodo(codigo_central)
    if cod_c:
        return cod_c
    partes = base_up.split("_")
    if len(partes) >= 2 and partes[-1].strip():
        return _canonizar_nodo(partes[-1].strip())
    return _canonizar_nodo(base_up.strip()) or "SIN_NODO"


def _tabla_ofertas_ref(conn):
    return "mer.dim_precios_ofertas_horarios" if es_postgres(conn) else "dim_precios_ofertas_horarios"


def _tabla_mapeo_ref(conn):
    return "mer.dim_mapeo_contratos_ofertas" if es_postgres(conn) else "dim_mapeo_contratos_ofertas"


def asegurar_tabla_ofertas(conn):
    cur = conn.cursor()
    tbl = _tabla_ofertas_ref(conn)
    pg = es_postgres(conn)
    if pg:
        ejecutar_sql(cur, "CREATE SCHEMA IF NOT EXISTS mer")
    ejecutar_sql(
        cur,
        f"""
        CREATE TABLE IF NOT EXISTS {tbl} (
            nodo TEXT NOT NULL,
            fecha_operacion TEXT NOT NULL,
            hora TEXT NOT NULL,
            precio_usd_mwh REAL NOT NULL DEFAULT 0.0,
            disponibilidad_mw REAL NOT NULL DEFAULT 0.0,
            archivo_origen TEXT DEFAULT '',
            PRIMARY KEY (nodo, fecha_operacion, hora)
        )
        """,
    )
    try:
        if pg:
            ejecutar_sql(
                cur,
                f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS disponibilidad_mw REAL NOT NULL DEFAULT 0.0",
            )
        else:
            cur.execute(f"PRAGMA table_info({tbl})")
            cols = [str(r[1]).lower() for r in cur.fetchall()]
            if "disponibilidad_mw" not in cols:
                ejecutar_sql(
                    cur,
                    f"ALTER TABLE {tbl} ADD COLUMN disponibilidad_mw REAL NOT NULL DEFAULT 0.0",
                )
    except Exception:
        pass
    conn.commit()
    cur.close()


def asegurar_tabla_mapeo_ofertas(conn):
    cur = conn.cursor()
    tbl = _tabla_mapeo_ref(conn)
    if es_postgres(conn):
        ejecutar_sql(cur, "CREATE SCHEMA IF NOT EXISTS mer")
    ejecutar_sql(
        cur,
        f"""
        CREATE TABLE IF NOT EXISTS {tbl} (
            clave_contrato TEXT PRIMARY KEY,
            nodo_oferta TEXT NOT NULL,
            actualizado_en TEXT DEFAULT ''
        )
        """,
    )
    conn.commit()
    cur.close()


def guardar_mapeo_contrato_oferta(conn, clave_contrato, nodo_oferta):
    """Guarda o actualiza la asociación entre un contrato/punto/contraparte y un nodo de oferta."""
    asegurar_tabla_mapeo_ofertas(conn)
    clave_clean = _sin_tildes(_limpiar_texto(clave_contrato)).upper()
    nodo_clean = _canonizar_nodo(nodo_oferta)
    if not clave_clean or not nodo_clean:
        return False

    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tbl = _tabla_mapeo_ref(conn)
    cur = conn.cursor()
    if es_postgres(conn):
        ejecutar_sql(
            cur,
            f"""
            INSERT INTO {tbl} (clave_contrato, nodo_oferta, actualizado_en)
            VALUES (%s, %s, %s)
            ON CONFLICT (clave_contrato)
            DO UPDATE SET
                nodo_oferta = EXCLUDED.nodo_oferta,
                actualizado_en = EXCLUDED.actualizado_en
            """,
            (clave_clean, nodo_clean, ahora),
        )
    else:
        ejecutar_sql(
            cur,
            f"""
            INSERT OR REPLACE INTO {tbl} (clave_contrato, nodo_oferta, actualizado_en)
            VALUES (?, ?, ?)
            """,
            (clave_clean, nodo_clean, ahora),
        )
    conn.commit()
    cur.close()
    return True


def obtener_mapa_asociaciones_ofertas(conn):
    """Devuelve dict {clave_contrato_upper: nodo_oferta_upper} combinando default y BD."""
    mapa = {
        _sin_tildes(_limpiar_texto(k)).upper(): _canonizar_nodo(v)
        for k, v in (MAPEO_NODO_OFERTA_DEFAULT or {}).items()
        if _limpiar_texto(k) and _limpiar_texto(v)
    }
    try:
        asegurar_tabla_mapeo_ofertas(conn)
        tbl = _tabla_mapeo_ref(conn)
        df = ejecutar_consulta_df(
            f"SELECT clave_contrato, nodo_oferta FROM {tbl}",
            conn,
        )
        if not df.empty:
            for _, r in df.iterrows():
                k = _sin_tildes(_limpiar_texto(r.get("clave_contrato"))).upper()
                v = _canonizar_nodo(r.get("nodo_oferta"))
                if k and v:
                    mapa[k] = v
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    return mapa


def listar_nodos_ofertas_disponibles(conn):
    """Lista los nodos distintos cargados en dim_precios_ofertas_horarios."""
    try:
        asegurar_tabla_ofertas(conn)
        tbl = _tabla_ofertas_ref(conn)
        df = ejecutar_consulta_df(
            f"SELECT DISTINCT UPPER(TRIM(nodo)) AS nodo FROM {tbl} ORDER BY 1",
            conn,
        )
        if not df.empty:
            return [_canonizar_nodo(x) for x in df["nodo"].tolist() if _limpiar_texto(x)]
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    return []


def expandir_alias_nodo(nodo_objetivo, nodos_disponibles=None):
    """
    Expande un nodo objetivo (ej. 'COPAN' o 'PRADOS') a todos sus alias configurados
    y, si hay nodos disponibles en BD, incluye cualquier nodo que contenga el nombre base.
    """
    base = _canonizar_nodo(nodo_objetivo)
    if not base:
        return []

    candidatos = []
    for canon, aliases in ALIAS_NODOS_OFERTA.items():
        c_norm = _sin_tildes(canon).upper()
        a_norms = [_sin_tildes(a).upper() for a in aliases if _limpiar_texto(a)]
        if base == c_norm or base in a_norms:
            for item in [c_norm] + a_norms:
                if item and item not in candidatos:
                    candidatos.append(item)

    if base not in candidatos:
        candidatos.insert(0, base)

    if nodos_disponibles:
        for nd in nodos_disponibles:
            nd_norm = _sin_tildes(_limpiar_texto(nd)).upper()
            if nd_norm and base in nd_norm and nd_norm not in candidatos:
                candidatos.append(nd_norm)

    return candidatos


def _extraer_codigo_central_encabezado(df_raw):
    for idx in range(min(12, len(df_raw))):
        for c_i in range(len(df_raw.columns)):
            txt = _sin_tildes(_limpiar_texto(df_raw.iloc[idx, c_i])).upper()
            if "CODIGO DE LA CENTRAL" in txt:
                for nxt in range(c_i + 1, min(c_i + 4, len(df_raw.columns))):
                    val = _limpiar_texto(df_raw.iloc[idx, nxt])
                    if val:
                        return val
    return ""


def parsear_oferta_excel(archivo_o_bytes, nombre_archivo="", nodo_override=None):
    """
    Lee el archivo de oferta (ej. PNM02112026S_Prados.xlsx) y devuelve un DataFrame
    con: nodo, fecha_operacion, hora, precio_usd_mwh, disponibilidad_mw, archivo_origen.
    """
    nombre_ref = nombre_archivo or (
        archivo_o_bytes if isinstance(archivo_o_bytes, str) else getattr(archivo_o_bytes, "name", "")
    )

    xls = pd.ExcelFile(archivo_o_bytes)
    hoja = "FORMATO SEMANAL" if "FORMATO SEMANAL" in xls.sheet_names else xls.sheet_names[0]
    df_raw = pd.read_excel(xls, sheet_name=hoja, header=None)

    cod_central = _extraer_codigo_central_encabezado(df_raw)
    nodo = _detectar_nodo(nombre_ref, nodo_override=nodo_override, codigo_central=cod_central)

    fila_hdr = None
    col_fecha = col_hora = col_precio = col_disp = None
    for idx, row in df_raw.iterrows():
        textos = [_sin_tildes(_limpiar_texto(v)).upper() for v in row.tolist()]
        if "FECHA" in textos and "HORA" in textos:
            fila_hdr = idx
            col_fecha = textos.index("FECHA")
            col_hora = textos.index("HORA")
            for c_i, t in enumerate(textos):
                if col_precio is None and ("COSTO VG" in t or "PRECIO" in t):
                    col_precio = c_i
                if col_disp is None and ("POTENCIA" in t or "DISPONIBILIDAD" in t or "DISP" in t):
                    col_disp = c_i
            break

    if fila_hdr is None or col_fecha is None or col_hora is None:
        col_fecha, col_hora, col_precio, col_disp = 1, 2, 4, 5
        datos = df_raw.iloc[13:]
    else:
        if col_precio is None:
            col_precio = 4
        if col_disp is None:
            col_disp = 5
        datos = df_raw.iloc[fila_hdr + 1 :]

    registros = []
    for _, r in datos.iterrows():
        f_iso = _normalizar_fecha(r.iloc[col_fecha] if col_fecha < len(r) else None)
        h_str = _normalizar_hora(r.iloc[col_hora] if col_hora < len(r) else None)
        p_raw = r.iloc[col_precio] if (col_precio is not None and col_precio < len(r)) else None
        d_raw = r.iloc[col_disp] if (col_disp is not None and col_disp < len(r)) else None

        if not f_iso or not h_str:
            continue

        precio = 0.0
        if p_raw is not None and not pd.isna(p_raw):
            try:
                precio = float(p_raw)
            except (ValueError, TypeError):
                precio = 0.0

        disp = 0.0
        if d_raw is not None and not pd.isna(d_raw):
            try:
                disp = max(0.0, float(d_raw))
            except (ValueError, TypeError):
                disp = 0.0

        registros.append(
            {
                "nodo": nodo,
                "fecha_operacion": f_iso,
                "hora": h_str,
                "precio_usd_mwh": precio,
                "disponibilidad_mw": disp,
                "archivo_origen": os.path.basename(nombre_ref or ""),
            }
        )

    if not registros:
        return pd.DataFrame(
            columns=["nodo", "fecha_operacion", "hora", "precio_usd_mwh", "disponibilidad_mw", "archivo_origen"]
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

    tbl = _tabla_ofertas_ref(conn)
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
                    f"""
                    INSERT INTO {tbl}
                        (nodo, fecha_operacion, hora, precio_usd_mwh, disponibilidad_mw, archivo_origen)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (nodo, fecha_operacion, hora)
                    DO UPDATE SET
                        precio_usd_mwh = EXCLUDED.precio_usd_mwh,
                        disponibilidad_mw = EXCLUDED.disponibilidad_mw,
                        archivo_origen = EXCLUDED.archivo_origen
                    """,
                    (
                        row["nodo"],
                        row["fecha_operacion"],
                        row["hora"],
                        float(row["precio_usd_mwh"]),
                        float(row["disponibilidad_mw"]),
                        row["archivo_origen"],
                    ),
                )
            else:
                ejecutar_sql(
                    cur,
                    f"""
                    INSERT OR REPLACE INTO {tbl}
                        (nodo, fecha_operacion, hora, precio_usd_mwh, disponibilidad_mw, archivo_origen)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["nodo"],
                        row["fecha_operacion"],
                        row["hora"],
                        float(row["precio_usd_mwh"]),
                        float(row["disponibilidad_mw"]),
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
    tbl = _tabla_ofertas_ref(conn)
    sql = f"""
        SELECT UPPER(TRIM(nodo)) AS nodo,
               fecha_operacion,
               hora,
               precio_usd_mwh
        FROM {tbl}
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
            nodo = _canonizar_nodo(r.get("nodo"))
            f_iso = _normalizar_fecha(r.get("fecha_operacion"))
            h_str = _normalizar_hora(r.get("hora"))
            pr = float(r.get("precio_usd_mwh") or 0.0)
            if nodo and h_str:
                if f_iso:
                    por_fecha_hora[(nodo, f_iso, h_str)] = pr
                por_hora[(nodo, h_str)] = pr
    return por_fecha_hora, por_hora


def obtener_mapa_disponibilidad_ofertas(conn, fecha_inicio=None, fecha_fin=None):
    """
    Devuelve dict {(NODO_UPPER, 'YYYY-MM-DD', 'HH:00'): disponibilidad_mw}
    y fallback por nodo {(NODO_UPPER, 'HH:00'): disponibilidad_mw}.
    """
    asegurar_tabla_ofertas(conn)
    tbl = _tabla_ofertas_ref(conn)
    sql = f"""
        SELECT UPPER(TRIM(nodo)) AS nodo,
               fecha_operacion,
               hora,
               disponibilidad_mw
        FROM {tbl}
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
            nodo = _canonizar_nodo(r.get("nodo"))
            f_iso = _normalizar_fecha(r.get("fecha_operacion"))
            h_str = _normalizar_hora(r.get("hora"))
            disp = max(0.0, float(r.get("disponibilidad_mw") or 0.0))
            if nodo and h_str:
                if f_iso:
                    por_fecha_hora[(nodo, f_iso, h_str)] = disp
                por_hora[(nodo, h_str)] = disp
    return por_fecha_hora, por_hora
