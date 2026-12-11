import calendar
import os
import re
import unicodedata
import zipfile
from datetime import datetime, time, timedelta
import pandas as pd

try:
    from psycopg2.extras import execute_values
except Exception:
    execute_values = None

from db_mer import ejecutar_consulta_df, ejecutar_sql, es_postgres, _convertir_placeholders
from ofertas_mer import _canonizar_nodo, expandir_alias_nodo, listar_nodos_ofertas_disponibles

TARIFA_POTENCIA_6GPANAM = 8780.0  # US$/MW-mes

DEFAULT_CONTRATOS_6GPANAM = {
    "3_3183_012": 30.0,  # Base Copán
    "3_3310_006": 20.0,  # Base Prados
}

MAPA_PTO_NODO_OFERTA = {
    "3_3183_012": "COPAN",
    "3_3310_006": "PRADOS",
}

_TABLAS_POTENCIA_ASEGURADAS = set()


def _tabla_ofertas_ref(conn):
    return "mer.dim_precios_ofertas_horarios" if es_postgres(conn) else "dim_precios_ofertas_horarios"


def _tabla_reduccion_ref(conn):
    return "mer.fact_reduccion_contratos" if es_postgres(conn) else "fact_reduccion_contratos"


def asegurar_tablas_potencia(conn, forzar: bool = False):
    a_pg = es_postgres(conn)
    clave = ("pg", "mer") if a_pg else ("sqlite", "mer")
    if not forzar and clave in _TABLAS_POTENCIA_ASEGURADAS:
        return

    try:
        conn.rollback()
    except Exception:
        pass

    cur = conn.cursor()
    try:
        tbl_red = _tabla_reduccion_ref(conn)
        tbl_pot = "mer.fact_potencia_horaria_mer" if a_pg else "fact_potencia_horaria_mer"

        if a_pg:
            ejecutar_sql(cur, "CREATE SCHEMA IF NOT EXISTS mer")

        ejecutar_sql(
            cur,
            f"""
            CREATE TABLE IF NOT EXISTS {tbl_red} (
                fecha_operacion TEXT NOT NULL,
                fecha_hora TEXT NOT NULL,
                codigo_osom TEXT NOT NULL,
                pais TEXT,
                codigo_agente TEXT,
                agente_contraparte TEXT,
                codigo_contrato TEXT,
                punto_medida TEXT,
                mw_programados DOUBLE PRECISION DEFAULT 0,
                mw_reducidos DOUBLE PRECISION DEFAULT 0,
                motivo TEXT DEFAULT '',
                PRIMARY KEY (fecha_hora, codigo_osom, codigo_agente, agente_contraparte, codigo_contrato, punto_medida)
            )
            """,
        )
        ejecutar_sql(
            cur,
            f"""
            CREATE TABLE IF NOT EXISTS {tbl_pot} (
                fecha_operacion TEXT NOT NULL,
                fecha_hora TEXT NOT NULL,
                punto_medida TEXT NOT NULL,
                mw_contrato DOUBLE PRECISION DEFAULT 0,
                mw_ofertados DOUBLE PRECISION DEFAULT 0,
                mw_tcp DOUBLE PRECISION DEFAULT 0,
                mw_reducidos DOUBLE PRECISION DEFAULT 0,
                factor_disponibilidad DOUBLE PRECISION DEFAULT 1.0,
                fuente TEXT DEFAULT 'OFERTA',
                PRIMARY KEY (fecha_hora, punto_medida)
            )
            """,
        )
        conn.commit()
        _TABLAS_POTENCIA_ASEGURADAS.add(clave)
    finally:
        cur.close()


def _sin_tildes(texto):
    if not texto:
        return ""
    norm = unicodedata.normalize("NFKD", str(texto))
    return "".join(ch for ch in norm if not unicodedata.combining(ch))


def _limpiar_str(val):
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    if s.endswith(".0"):
        s = s[:-2]
    return "" if s.lower() in ("nan", "none", "null", "<na>") else s


def _normalizar_fecha_iso(val):
    if val is None or pd.isna(val):
        return ""
    if isinstance(val, (datetime, pd.Timestamp)):
        return val.strftime("%Y-%m-%d")
    s = _sin_tildes(_limpiar_str(val)).lower().replace(".", "")
    if not s:
        return ""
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
        return ""
    return ts.strftime("%Y-%m-%d")


def _normalizar_periodo_a_hora(val):
    if val is None or pd.isna(val):
        return None
    if isinstance(val, (datetime, time, pd.Timestamp)):
        return f"{val.hour:02d}:00:00"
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


def _fh_clave(val):
    s = _limpiar_str(val).replace("T", " ")
    if len(s) >= 13 and s[10] == " ":
        h_part = s[11:13]
        if h_part.isdigit() and 0 <= int(h_part) <= 23:
            return f"{s[:10]} {int(h_part):02d}:00:00"
    return s[:19]


def _variantes_compactas(texto):
    base = _sin_tildes(_limpiar_str(texto)).upper()
    if not base:
        return set()
    compacto = re.sub(r"[^A-Z0-9]", "", base)
    return {base, compacto}


def _guardar_lote_reducciones(conn, cur, tbl_red, filas):
    if not filas:
        return 0
    a_pg = es_postgres(conn)
    sql_pg = f"""
        INSERT INTO {tbl_red} (
            fecha_operacion, fecha_hora, codigo_osom, pais,
            codigo_agente, agente_contraparte, codigo_contrato, punto_medida,
            mw_programados, mw_reducidos, motivo
        )
        VALUES %s
        ON CONFLICT (fecha_hora, codigo_osom, codigo_agente, agente_contraparte, codigo_contrato, punto_medida)
        DO UPDATE SET
            mw_programados = EXCLUDED.mw_programados,
            mw_reducidos = EXCLUDED.mw_reducidos,
            motivo = EXCLUDED.motivo
    """
    if a_pg and execute_values is not None:
        execute_values(cur, sql_pg, filas, page_size=1000)
        return len(filas)

    sql_sqlite = _convertir_placeholders(
        f"""
        INSERT INTO {tbl_red} (
            fecha_operacion, fecha_hora, codigo_osom, pais,
            codigo_agente, agente_contraparte, codigo_contrato, punto_medida,
            mw_programados, mw_reducidos, motivo
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (fecha_hora, codigo_osom, codigo_agente, agente_contraparte, codigo_contrato, punto_medida)
        DO UPDATE SET
            mw_programados = excluded.mw_programados,
            mw_reducidos = excluded.mw_reducidos,
            motivo = excluded.motivo
        """,
        a_pg,
    )
    cur.executemany(sql_sqlite, filas)
    return len(filas)


def parsear_y_guardar_reduccion_contratos(conn, xl_file, fecha_operacion, codigo_osom, pais):
    asegurar_tablas_potencia(conn)
    tbl_red = _tabla_reduccion_ref(conn)
    f_op_iso = _normalizar_fecha_iso(fecha_operacion) or str(fecha_operacion)[:10]

    hoja_red = None
    for nombre in xl_file.sheet_names:
        norm = _sin_tildes(nombre).upper().replace(" ", "").replace("_", "-")
        if "REDUCCION" in norm and "CONTRATO" in norm:
            hoja_red = nombre
            break

    cur = conn.cursor()
    try:
        ejecutar_sql(
            cur,
            f"DELETE FROM {tbl_red} WHERE fecha_operacion = ? AND codigo_osom = ?",
            (f_op_iso, codigo_osom),
        )

        if not hoja_red:
            conn.commit()
            return 0

        df_raw = pd.read_excel(xl_file, sheet_name=hoja_red, header=None, engine="openpyxl")
        if df_raw.empty:
            conn.commit()
            return 0

        fila_header = None
        for idx, row in df_raw.iterrows():
            vals = [_sin_tildes(_limpiar_str(v)).upper() for v in row.tolist()]
            if any("PERIODO" in v or "HORA" in v for v in vals) and any(
                "REQUERIDA" in v or "CONTRATO" in v or "REDUC" in v for v in vals
            ):
                fila_header = idx
                break

        if fila_header is None:
            conn.commit()
            return 0

        df = pd.read_excel(xl_file, sheet_name=hoja_red, header=fila_header, engine="openpyxl")
        df.columns = [re.sub(r"\s+", " ", _sin_tildes(_limpiar_str(c)).upper()).strip() for c in df.columns]

        def _buscar_col(patrones):
            for p in patrones:
                for c in df.columns:
                    if p in c:
                        return c
            return None

        col_per = _buscar_col(["PERIODO", "HORA"])
        col_ag_ret = _buscar_col(["AGENTE DE RETIRO", "AGENTE NACIONAL", "AGENTE"])
        col_cp = _buscar_col(["AGENTE TITULAR", "AGENTE DE INYECCION", "CONTRAPARTE"])
        col_cto = _buscar_col(["CODIGO CONTRATO", "CONTRATO"])
        col_pto_ret = _buscar_col(["PUNTO DE MEDIDA RETIRO", "PUNTO RETIRO", "PUNTO DE MEDIDA", "NODO"])
        col_ini = _buscar_col(["MW ENERGIA REQUERIDA INICIAL", "ENERGIA REQUERIDA INICIAL", "INICIAL", "PROGRAMAD"])
        col_fin = _buscar_col(["MW ENERGIA REQUERIDA FINAL", "ENERGIA REQUERIDA FINAL", "FINAL"])
        col_red = _buscar_col(["MW REDUC", "REDUC", "RECORT"])
        col_mot = _buscar_col(["CAUSA DE REDUCCION", "MOTIVO", "CAUSA"])

        if not col_per:
            conn.commit()
            return 0

        dedup_filas = {}
        for r in df.itertuples(index=False):
            hora_str = _normalizar_periodo_a_hora(getattr(r, col_per.replace(" ", "_").replace("-", "_"), None) if hasattr(r, col_per) else r[df.columns.get_loc(col_per)])
            if not hora_str:
                continue

            def _val_col(col_name):
                if not col_name:
                    return None
                return r[df.columns.get_loc(col_name)]

            ag = _limpiar_str(_val_col(col_ag_ret)).upper() if col_ag_ret else ""
            cp = _limpiar_str(_val_col(col_cp)).upper() if col_cp else ""
            cto = _limpiar_str(_val_col(col_cto)).upper() if col_cto else ""
            pto = _limpiar_str(_val_col(col_pto_ret)).upper() if col_pto_ret else ""
            mot = _limpiar_str(_val_col(col_mot)) if col_mot else ""

            mw_ini = pd.to_numeric(_val_col(col_ini), errors="coerce") if col_ini else None
            mw_fin = pd.to_numeric(_val_col(col_fin), errors="coerce") if col_fin else None
            mw_red_col = pd.to_numeric(_val_col(col_red), errors="coerce") if col_red else None

            ini_val = abs(float(mw_ini)) if mw_ini is not None and pd.notna(mw_ini) else 0.0
            if mw_fin is not None and pd.notna(mw_fin):
                fin_val = max(0.0, float(mw_fin))
            elif mw_red_col is not None and pd.notna(mw_red_col) and ini_val > 0:
                fin_val = max(0.0, ini_val - abs(float(mw_red_col)))
            else:
                continue

            if ini_val <= 1e-9 and fin_val <= 1e-9 and not pto:
                continue

            fecha_hora = f"{f_op_iso} {hora_str}"
            clave_pk = (fecha_hora, codigo_osom, ag, cp, cto, pto)
            dedup_filas[clave_pk] = (
                f_op_iso,
                fecha_hora,
                codigo_osom,
                pais,
                ag,
                cp,
                cto,
                pto,
                ini_val,
                fin_val,
                mot,
            )

        filas = list(dedup_filas.values())
        insertados = _guardar_lote_reducciones(conn, cur, tbl_red, filas) if filas else 0
        conn.commit()
        return insertados
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        cur.close()


def sincronizar_reducciones_desde_zip_o_carpeta(conn, origen_path):
    asegurar_tablas_potencia(conn)
    total = 0
    if os.path.isfile(origen_path) and origen_path.lower().endswith(".zip"):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            with zipfile.ZipFile(origen_path, "r") as zf:
                zf.extractall(tmpdir)
            total += sincronizar_reducciones_desde_zip_o_carpeta(conn, tmpdir)
        return total

    for root, _, files in os.walk(origen_path):
        for fn in sorted(files):
            if not fn.lower().endswith((".xlsx", ".xlsm")):
                continue
            m_f = re.search(r"(\d{4}-\d{2}-\d{2}|\d{8})", fn)
            if not m_f:
                continue
            raw_f = m_f.group(1)
            f_op = f"{raw_f[:4]}-{raw_f[4:6]}-{raw_f[6:8]}" if len(raw_f) == 8 else raw_f
            m_oso = re.search(r"PUB\d+-[A-Z]+-([A-Z0-9]+)-", fn.upper())
            oso = m_oso.group(1) if m_oso else "EOR"
            pais = {"HN": "HN", "GT": "GT", "SV": "SV", "NI": "NI", "CR": "CR", "PA": "PA"}.get(oso[:2], "HN")
            try:
                xl = pd.ExcelFile(os.path.join(root, fn), engine="openpyxl")
                total += parsear_y_guardar_reduccion_contratos(conn, xl, f_op, oso, pais)
            except Exception:
                continue
    return total


def calcular_potencia_mensual_bd(conn, anio, mes, punto_medida, mw_base_default=None):
    """
    Calcula el cargo mensual por potencia evaluando hora por hora del mes:
    1. Si existen ofertas horarias en dim_precios_ofertas_horarios, toma esa disponibilidad;
       en horas no cubiertas por oferta cuando sí hay ofertas en el mes, asume 0 MW;
       si no hay ninguna oferta en el mes, parte de mw_base.
    2. Sobre cada hora con disponibilidad > 0, aplica la reducción efectiva de
       fact_reduccion_contratos (mw_programados - mw_reducidos), evitando descontar
       dos veces horas que ya estaban en 0 MW por indisponibilidad de oferta.
    """
    asegurar_tablas_potencia(conn)
    pto = _limpiar_str(punto_medida).upper()

    if mw_base_default is not None:
        mw_base_val = pd.to_numeric(mw_base_default, errors="coerce")
        mw_base = max(0.0, float(mw_base_val)) if pd.notna(mw_base_val) else 0.0
    else:
        mw_base = float(DEFAULT_CONTRATOS_6GPANAM.get(pto, 0.0))

    anio_int = int(anio)
    mes_int = int(mes)
    ultimo_dia = calendar.monthrange(anio_int, mes_int)[1]
    prefijo_mes = f"{anio_int:04d}-{mes_int:02d}"
    fecha_ini = f"{prefijo_mes}-01"
    fecha_fin = f"{prefijo_mes}-{ultimo_dia:02d}"
    horas_totales = float(ultimo_dia * 24)
    potencia_base_mwh = mw_base * horas_totales

    def _safe_rollback():
        try:
            conn.rollback()
        except Exception:
            pass

    def _safe_df(sql, params):
        try:
            df_res = ejecutar_consulta_df(sql, conn, params=list(params))
            return df_res if isinstance(df_res, pd.DataFrame) else pd.DataFrame()
        except Exception:
            _safe_rollback()
            return pd.DataFrame()

    nodo_base = MAPA_PTO_NODO_OFERTA.get(pto, _canonizar_nodo(pto))
    nodos_disp_bd = listar_nodos_ofertas_disponibles(conn)
    candidatos_nodo = expandir_alias_nodo(nodo_base, nodos_disponibles=nodos_disp_bd) or ([nodo_base] if nodo_base else [])
    if pto and pto not in candidatos_nodo:
        candidatos_nodo.append(pto)

    candidatos_norm = set()
    for c in candidatos_nodo:
        candidatos_norm |= _variantes_compactas(c)
    candidatos_norm |= _variantes_compactas(pto)

    # 1. Reducciones de contrato por fecha_hora en el mes consultado
    tbl_red = _tabla_reduccion_ref(conn)
    red_por_fh = {}
    df_red = _safe_df(
        f"""
        SELECT fecha_operacion,
               fecha_hora,
               UPPER(TRIM(COALESCE(punto_medida, ''))) AS punto_medida,
               COALESCE(mw_programados, 0.0) AS mw_programados,
               COALESCE(mw_reducidos, 0.0) AS mw_reducidos
          FROM {tbl_red}
         WHERE fecha_operacion >= ? AND fecha_operacion <= ?
        """,
        (fecha_ini, fecha_fin),
    )
    if not df_red.empty:
        for r in df_red.itertuples(index=False):
            f_op = _normalizar_fecha_iso(r.fecha_operacion) or _fh_clave(r.fecha_hora)[:10]
            if not f_op or not f_op.startswith(prefijo_mes):
                continue

            pto_r = _limpiar_str(r.punto_medida).upper()
            vars_r = _variantes_compactas(pto_r) | _variantes_compactas(_canonizar_nodo(pto_r))
            if not (vars_r & candidatos_norm):
                continue

            ini_v = float(pd.to_numeric(r.mw_programados, errors="coerce") or 0.0)
            fin_v = float(pd.to_numeric(r.mw_reducidos, errors="coerce") or 0.0)
            recorte = max(0.0, ini_v - fin_v)
            if recorte > 1e-9:
                fh_k = _fh_clave(r.fecha_hora) or f"{f_op} 00:00:00"
                red_por_fh[fh_k] = red_por_fh.get(fh_k, 0.0) + recorte

    # 2. Disponibilidad horaria desde ofertas en BD en el mes consultado
    mapa_of = {}
    tbl_of = _tabla_ofertas_ref(conn)
    df_of = _safe_df(
        f"""
        SELECT UPPER(TRIM(COALESCE(nodo, ''))) AS nodo,
               fecha_operacion,
               hora,
               disponibilidad_mw
          FROM {tbl_of}
         WHERE fecha_operacion >= ? AND fecha_operacion <= ?
        """,
        (fecha_ini, fecha_fin),
    )
    if not df_of.empty and "disponibilidad_mw" in df_of.columns:
        for r in df_of.itertuples(index=False):
            nd_raw = _limpiar_str(r.nodo).upper()
            nd_can = _canonizar_nodo(nd_raw)
            vars_nd = _variantes_compactas(nd_raw) | _variantes_compactas(nd_can)
            if not (vars_nd & candidatos_norm):
                continue
            f_op = _normalizar_fecha_iso(r.fecha_operacion)
            if not f_op or not f_op.startswith(prefijo_mes):
                continue
            h_op = _normalizar_periodo_a_hora(r.hora)
            disp = pd.to_numeric(r.disponibilidad_mw, errors="coerce")
            if h_op and pd.notna(disp):
                fh_of = f"{f_op} {h_op}"
                mapa_of[fh_of] = max(mapa_of.get(fh_of, 0.0), max(0.0, float(disp)))

    # 3. Evaluación hora por hora del mes completo
    tiene_ofertas_mes = len(mapa_of) > 0
    suma_col_f = sum(mapa_of.values()) if tiene_ofertas_mes else 0.0
    horas_con_datos = len(mapa_of)

    mwh_netos = 0.0
    mwh_reducidos_aplicados = 0.0
    horas_con_reduccion = 0

    dt_ini = datetime(anio_int, mes_int, 1, 0, 0, 0)
    total_horas_int = int(horas_totales)
    for idx_h in range(total_horas_int):
        fh_actual = (dt_ini + timedelta(hours=idx_h)).strftime("%Y-%m-%d %H:00:00")
        if tiene_ofertas_mes:
            disp_h = float(mapa_of.get(fh_actual, 0.0))
        else:
            disp_h = mw_base

        recorte_h = float(red_por_fh.get(fh_actual, 0.0))
        if disp_h > 1e-9 and recorte_h > 1e-9:
            descuento_real = min(disp_h, recorte_h)
            disp_h = max(0.0, disp_h - descuento_real)
            mwh_reducidos_aplicados += descuento_real
            horas_con_reduccion += 1

        mwh_netos += disp_h

    if potencia_base_mwh > 0:
        fraccion = mwh_netos / potencia_base_mwh
        mw_pagar = fraccion * mw_base
        horas_efectivas = fraccion * horas_totales
        if tiene_ofertas_mes:
            fuente_principal = "OFERTA+REDUCCION" if mwh_reducidos_aplicados > 0 else "OFERTA"
        else:
            fuente_principal = "BASE+REDUCCION" if mwh_reducidos_aplicados > 0 else "BASE"
    else:
        mw_pagar = 0.0
        horas_efectivas = 0.0
        fuente_principal = "SIN_DATOS"

    total_usd = mw_pagar * TARIFA_POTENCIA_6GPANAM

    return {
        "punto_medida": pto,
        "mw_base": mw_base,
        "suma_col_f": round(suma_col_f, 3),
        "potencia_base_mwh": round(potencia_base_mwh, 3),
        "horas_efectivas": round(horas_efectivas, 4),
        "horas_totales": horas_totales,
        "horas_con_datos": horas_con_datos,
        "horas_con_reduccion": horas_con_reduccion,
        "mwh_reducidos_mes": round(mwh_reducidos_aplicados, 3),
        "fuente_principal": fuente_principal,
        "mw_pagar": round(mw_pagar, 4),
        "tarifa_usd_mw": TARIFA_POTENCIA_6GPANAM,
        "total_usd": round(total_usd, 2),
    }
