import os
import re
import unicodedata
from datetime import datetime, time, timedelta
import pandas as pd

from db_mer import ejecutar_consulta_df, ejecutar_sql, es_postgres

ALIAS_NODOS_OFERTA = {
    "COPAN": ["COPAN", "3_3183_012", "3_3183_006", "3183_012", "3183_006", "3183"],
    "PRADOS": ["PRADOS", "LOS PRADOS", "3_3310_006", "3310_006", "3310"],
    "3_3183_012": ["COPAN", "3_3183_012", "3_3183_006", "3183_012", "3183_006", "3183"],
    "3_3310_006": ["PRADOS", "LOS PRADOS", "3_3310_006", "3310_006", "3310"],
}

MAPA_NODO_A_PUNTOS = {
    "COPAN": ["3_3183_012", "3_3183_006"],
    "PRADOS": ["3_3310_006"],
}


def _tabla_ofertas(conn):
    return "mer.dim_precios_ofertas_horarios" if es_postgres(conn) else "dim_precios_ofertas_horarios"


def _sin_tildes(texto):
    if not texto:
        return ""
    norm = unicodedata.normalize("NFKD", str(texto))
    return "".join(ch for ch in norm if not unicodedata.combining(ch))


def _canonizar_nodo(texto):
    s = _sin_tildes(str(texto or "")).upper().strip()
    s = re.sub(r"\.(XLSX|XLSM|XLS)$", "", s)
    if "COPAN" in s or "3183" in s:
        return "COPAN"
    if "PRADOS" in s or "3310" in s:
        return "PRADOS"
    return s


def canonizar_nodo_oferta(texto):
    return _canonizar_nodo(texto)


def expandir_alias_nodo(nodo, nodos_disponibles=None):
    can = _canonizar_nodo(nodo)
    lista = list(ALIAS_NODOS_OFERTA.get(can, [can] if can else []))
    if nodos_disponibles:
        for nd in nodos_disponibles:
            if _canonizar_nodo(nd) == can and nd not in lista:
                lista.append(nd)
    return lista


def asegurar_tabla_ofertas(conn):
    try:
        conn.rollback()
    except Exception:
        pass

    cur = conn.cursor()
    tbl = _tabla_ofertas(conn)

    if es_postgres(conn):
        ejecutar_sql(cur, "CREATE SCHEMA IF NOT EXISTS mer")

    ejecutar_sql(
        cur,
        f"""
        CREATE TABLE IF NOT EXISTS {tbl} (
            nodo TEXT NOT NULL,
            fecha_operacion TEXT NOT NULL,
            hora TEXT NOT NULL,
            unidad TEXT DEFAULT '',
            precio_usd_mwh DOUBLE PRECISION NOT NULL,
            disponibilidad_mw DOUBLE PRECISION DEFAULT 0,
            archivo_origen TEXT DEFAULT '',
            PRIMARY KEY (nodo, fecha_operacion, hora)
        )
        """,
    )

    if es_postgres(conn):
        cur.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'mer'
              AND table_name = 'dim_precios_ofertas_horarios'
            """
        )
        cols_existentes = {str(r[0]).lower() for r in cur.fetchall()}
        for col_name, ddl in (
            ("unidad", "ALTER TABLE mer.dim_precios_ofertas_horarios ADD COLUMN unidad TEXT DEFAULT ''"),
            ("precio_usd_mwh", "ALTER TABLE mer.dim_precios_ofertas_horarios ADD COLUMN precio_usd_mwh DOUBLE PRECISION DEFAULT 0"),
            ("disponibilidad_mw", "ALTER TABLE mer.dim_precios_ofertas_horarios ADD COLUMN disponibilidad_mw DOUBLE PRECISION DEFAULT 0"),
            ("archivo_origen", "ALTER TABLE mer.dim_precios_ofertas_horarios ADD COLUMN archivo_origen TEXT DEFAULT ''"),
        ):
            if col_name not in cols_existentes:
                ejecutar_sql(cur, ddl)
    else:
        cur.execute("PRAGMA table_info(dim_precios_ofertas_horarios)")
        cols_existentes = {str(r[1]).lower() for r in cur.fetchall()}
        for col_name, ddl in (
            ("unidad", "ALTER TABLE dim_precios_ofertas_horarios ADD COLUMN unidad TEXT DEFAULT ''"),
            ("precio_usd_mwh", "ALTER TABLE dim_precios_ofertas_horarios ADD COLUMN precio_usd_mwh REAL DEFAULT 0"),
            ("disponibilidad_mw", "ALTER TABLE dim_precios_ofertas_horarios ADD COLUMN disponibilidad_mw REAL DEFAULT 0"),
            ("archivo_origen", "ALTER TABLE dim_precios_ofertas_horarios ADD COLUMN archivo_origen TEXT DEFAULT ''"),
        ):
            if col_name not in cols_existentes:
                ejecutar_sql(cur, ddl)

    conn.commit()
    cur.close()


def _limpiar_str(val):
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    if s.endswith(".0"):
        s = s[:-2]
    return "" if s.lower() in ("nan", "none", "null", "<na>") else s


def _normalizar_fecha_oferta(val):
    if val is None or pd.isna(val):
        return None
    if isinstance(val, (datetime, pd.Timestamp)):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if 20000 < float(val) < 60000:
            base = datetime(1899, 12, 30) + timedelta(days=float(val))
            return base.strftime("%Y-%m-%d")

    s = _sin_tildes(_limpiar_str(val)).lower().replace(".", "")
    if not s:
        return None

    meses_es = {
        "ene": "01", "enero": "01",
        "feb": "02", "febrero": "02",
        "mar": "03", "marzo": "03",
        "abr": "04", "abril": "04",
        "may": "05", "mayo": "05",
        "jun": "06", "junio": "06",
        "jul": "07", "julio": "07",
        "ago": "08", "agosto": "08",
        "sep": "09", "sept": "09", "set": "09", "septiembre": "09",
        "oct": "10", "octubre": "10",
        "nov": "11", "noviembre": "11",
        "dic": "12", "diciembre": "12",
    }
    m_es = re.match(r"^(\d{1,2})[-/\s]+([a-z]+)[-/\s]+(\d{2,4})$", s)
    if m_es and m_es.group(2) in meses_es:
        d = int(m_es.group(1))
        m_num = meses_es[m_es.group(2)]
        y = int(m_es.group(3))
        if y < 100:
            y += 2000
        return f"{y:04d}-{m_num}-{d:02d}"

    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue

    ts = pd.to_datetime(s, errors="coerce", dayfirst=True)
    if pd.isna(ts):
        return None
    return ts.strftime("%Y-%m-%d")


def _normalizar_hora_oferta(val):
    if val is None or pd.isna(val):
        return None
    if isinstance(val, (datetime, time, pd.Timestamp)):
        return f"{val.hour:02d}:00:00"
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if 0.0 <= float(val) < 1.0:
            h = int(round(float(val) * 24)) % 24
            return f"{h:02d}:00:00"
    s = _limpiar_str(val)
    if not s:
        return None
    m_hm = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", s)
    if m_hm:
        h = int(m_hm.group(1))
        if h == 24:
            h = 0
        return f"{h:02d}:00:00" if 0 <= h <= 23 else None
    m = re.search(r"(\d{1,2})", s)
    if not m:
        return None
    p = int(m.group(1))
    if 0 <= p <= 23:
        return f"{p:02d}:00:00"
    if p == 24:
        return "00:00:00"
    return None


def _detectar_nodo_archivo(nombre_archivo, df_raw):
    nodo = _canonizar_nodo(os.path.basename(nombre_archivo))
    if nodo in ("COPAN", "PRADOS"):
        return nodo
    for _, row in df_raw.head(15).iterrows():
        for cell in row.tolist():
            txt = _sin_tildes(_limpiar_str(cell)).upper()
            if "COPAN" in txt:
                return "COPAN"
            if "PRADOS" in txt:
                return "PRADOS"
    return nodo or "OFERTA"


def cargar_ofertas_excel(conn, archivos_subidos):
    """Lee archivos Excel de ofertas (FECHA, HORA, UNIDAD, COSTO VG [$/MWh], POTENCIA (MW))."""
    asegurar_tabla_ofertas(conn)
    tbl = _tabla_ofertas(conn)
    cur = conn.cursor()
    filas_cargadas = 0
    nodos_detectados = set()

    for archivo in archivos_subidos:
        nombre_arch = getattr(archivo, "name", str(archivo))
        xl = pd.ExcelFile(archivo)

        for sheet in xl.sheet_names:
            df_raw = pd.read_excel(xl, sheet_name=sheet, header=None)
            if df_raw.empty:
                continue

            nodo_arch = _detectar_nodo_archivo(nombre_arch, df_raw)

            fila_hdr = None
            for idx, row in df_raw.iterrows():
                vals = [_sin_tildes(_limpiar_str(v)).upper() for v in row.tolist()]
                if any("FECHA" in v for v in vals) and any("HORA" in v for v in vals):
                    fila_hdr = idx
                    break

            if fila_hdr is None:
                continue

            df = pd.read_excel(xl, sheet_name=sheet, header=fila_hdr)
            cols_norm = {
                c: re.sub(r"\s+", " ", _sin_tildes(_limpiar_str(c)).upper()).strip()
                for c in df.columns
            }

            col_fecha = next((c for c, u in cols_norm.items() if "FECHA" in u), None)
            col_hora = next((c for c, u in cols_norm.items() if "HORA" in u), None)
            col_unidad = next((c for c, u in cols_norm.items() if "UNIDAD" in u), None)
            col_precio = next(
                (c for c, u in cols_norm.items() if "COSTO" in u or "PRECIO" in u or "$/MWH" in u),
                None,
            )
            col_pot = next(
                (
                    c
                    for c, u in cols_norm.items()
                    if ("POTENCIA" in u or "DISPONIBILIDAD" in u or "(MW)" in u or "[MW]" in u)
                    and "MWH" not in u
                ),
                None,
            )

            if col_pot is None and len(df.columns) >= 6:
                col_pot = df.columns[5]

            if not col_fecha or not col_hora:
                continue

            for _, r in df.iterrows():
                f_iso = _normalizar_fecha_oferta(r.get(col_fecha))
                h_iso = _normalizar_hora_oferta(r.get(col_hora))
                if not f_iso or not h_iso:
                    continue

                unidad_val = _limpiar_str(r.get(col_unidad)) if col_unidad else ""
                precio_num = pd.to_numeric(r.get(col_precio), errors="coerce") if col_precio else None
                pot_num = pd.to_numeric(r.get(col_pot), errors="coerce") if col_pot else None

                if (precio_num is None or pd.isna(precio_num)) and (pot_num is None or pd.isna(pot_num)):
                    continue

                precio_val = float(precio_num) if precio_num is not None and pd.notna(precio_num) else 0.0
                pot_val = max(0.0, float(pot_num)) if pot_num is not None and pd.notna(pot_num) else 0.0

                try:
                    ejecutar_sql(
                        cur,
                        f"""
                        INSERT INTO {tbl} (
                            nodo, fecha_operacion, hora, unidad,
                            precio_usd_mwh, disponibilidad_mw, archivo_origen
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (nodo, fecha_operacion, hora) DO UPDATE SET
                            unidad = excluded.unidad,
                            precio_usd_mwh = excluded.precio_usd_mwh,
                            disponibilidad_mw = excluded.disponibilidad_mw,
                            archivo_origen = excluded.archivo_origen
                        """,
                        (nodo_arch, f_iso, h_iso, unidad_val, precio_val, pot_val, nombre_arch),
                    )
                    filas_cargadas += 1
                    nodos_detectados.add(nodo_arch)
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    continue

    conn.commit()
    cur.close()
    return {
        "filas_cargadas": filas_cargadas,
        "nodos": sorted(list(nodos_detectados)),
    }


def listar_nodos_ofertas_disponibles(conn):
    try:
        asegurar_tabla_ofertas(conn)
        tbl = _tabla_ofertas(conn)
        df = ejecutar_consulta_df(f"SELECT DISTINCT UPPER(TRIM(nodo)) AS nodo FROM {tbl}", conn)
        return df["nodo"].dropna().tolist() if not df.empty else []
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return []


def obtener_mapa_precios_ofertas(conn, fecha_inicio=None, fecha_fin=None):
    asegurar_tabla_ofertas(conn)
    tbl = _tabla_ofertas(conn)
    sql = f"SELECT nodo, fecha_operacion, hora, precio_usd_mwh FROM {tbl}"
    params = []
    if fecha_inicio and fecha_fin:
        sql += " WHERE fecha_operacion BETWEEN ? AND ?"
        params = [str(fecha_inicio)[:10], str(fecha_fin)[:10]]

    df = ejecutar_consulta_df(sql, conn, params=params)
    por_fh = {}
    por_h_acum = {}
    if df.empty:
        return por_fh, {}

    for _, r in df.iterrows():
        nd = _canonizar_nodo(r.get("nodo"))
        f_op = str(r.get("fecha_operacion") or "")[:10]
        h_op = str(r.get("hora") or "")[:8]
        pr = pd.to_numeric(r.get("precio_usd_mwh"), errors="coerce")
        if nd and f_op and h_op and pd.notna(pr):
            pr_f = float(pr)
            por_fh[(nd, f_op, h_op)] = pr_f
            por_h_acum.setdefault((nd, h_op), []).append(pr_f)

    por_h = {k: sum(v) / len(v) for k, v in por_h_acum.items() if v}
    return por_fh, por_h


def obtener_disponibilidad_ofertas(conn, fecha_inicio=None, fecha_fin=None):
    """Devuelve {(nodo_canonico, fecha_operacion, hora): disponibilidad_mw}."""
    asegurar_tabla_ofertas(conn)
    tbl = _tabla_ofertas(conn)
    sql = f"SELECT nodo, fecha_operacion, hora, disponibilidad_mw FROM {tbl}"
    params = []
    if fecha_inicio and fecha_fin:
        sql += " WHERE fecha_operacion BETWEEN ? AND ?"
        params = [str(fecha_inicio)[:10], str(fecha_fin)[:10]]

    df = ejecutar_consulta_df(sql, conn, params=params)
    disp_map = {}
    if df.empty:
        return disp_map

    for _, r in df.iterrows():
        nd = _canonizar_nodo(r.get("nodo"))
        f_op = str(r.get("fecha_operacion") or "")[:10]
        h_op = str(r.get("hora") or "")[:8]
        mw = pd.to_numeric(r.get("disponibilidad_mw"), errors="coerce")
        if nd and f_op and h_op and pd.notna(mw):
            disp_map[(nd, f_op, h_op)] = float(mw)
    return disp_map
