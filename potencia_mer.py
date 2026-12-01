import calendar
import os
import re
import unicodedata
import zipfile
from datetime import datetime, time
import pandas as pd

from db_mer import ejecutar_consulta_df, ejecutar_sql, es_postgres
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


def _tabla_ofertas_ref(conn):
    return "mer.dim_precios_ofertas_horarios" if es_postgres(conn) else "dim_precios_ofertas_horarios"


def asegurar_tablas_potencia(conn):
    """Garantiza las tablas para el cálculo de cargo por potencia desde REDUCCION-CONTRATOS, TCP y Ofertas."""
    cur = conn.cursor()
    ejecutar_sql(
        cur,
        """
        CREATE TABLE IF NOT EXISTS fact_reduccion_contratos (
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
        """
        CREATE TABLE IF NOT EXISTS fact_potencia_horaria_mer (
            fecha_operacion TEXT NOT NULL,
            fecha_hora TEXT NOT NULL,
            punto_medida TEXT NOT NULL,
            mw_contrato DOUBLE PRECISION DEFAULT 0,
            mw_ofertados DOUBLE PRECISION DEFAULT 0,
            mw_tcp DOUBLE PRECISION DEFAULT 0,
            mw_reducidos DOUBLE PRECISION DEFAULT 0,
            factor_disponibilidad DOUBLE PRECISION DEFAULT 1.0,
            fuente TEXT DEFAULT 'TCP',
            PRIMARY KEY (fecha_hora, punto_medida)
        )
        """,
    )
    conn.commit()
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
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    s = _limpiar_str(val)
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


def _normalizar_periodo_a_hora(val):
    """
    Convierte 'Periodo' (1..24 o '00:00'..'23:00') a 'HH:00:00'.
    """
    if val is None or pd.isna(val):
        return None
    if isinstance(val, (datetime, time)):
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
    if 1 <= p <= 24:
        return f"{p - 1:02d}:00:00"
    if p == 0:
        return "00:00:00"
    return None


def _fh_clave(val):
    s = _limpiar_str(val).replace("T", " ")
    if len(s) >= 13 and s[10] == " ":
        h_part = s[11:13]
        if h_part.isdigit() and 0 <= int(h_part) <= 23:
            return f"{s[:10]} {int(h_part):02d}:00:00"
    return s[:19]


def parsear_y_guardar_reduccion_contratos(conn, xl_file, fecha_operacion, codigo_osom, pais):
    """
    Lee la hoja 'REDUCCION-CONTRATOS' de un archivo PUB004-*.xlsx y guarda:
    - mw_programados = MW Energía Requerida Inicial
    - mw_reducidos   = MW Energía Requerida Final (cuando existe; si no, reducción)
    """
    asegurar_tablas_potencia(conn)
    hoja_red = None
    for nombre in xl_file.sheet_names:
        norm = nombre.upper().replace(" ", "").replace("_", "-")
        if "REDUCCION" in norm and "CONTRATO" in norm:
            hoja_red = nombre
            break

    cur = conn.cursor()
    ejecutar_sql(
        cur,
        "DELETE FROM fact_reduccion_contratos WHERE fecha_operacion = ? AND codigo_osom = ?",
        (fecha_operacion, codigo_osom),
    )

    if not hoja_red:
        conn.commit()
        cur.close()
        return 0

    df_raw = pd.read_excel(xl_file, sheet_name=hoja_red, header=None)
    if df_raw.empty:
        conn.commit()
        cur.close()
        return 0

    fila_header = None
    for idx, row in df_raw.iterrows():
        vals = [_limpiar_str(v).upper() for v in row.tolist()]
        if any("PERIODO" in v or "HORA" in v for v in vals) and any(
            "REQUERIDA" in v or "CONTRATO" in v or "REDUC" in v for v in vals
        ):
            fila_header = idx
            break

    if fila_header is None:
        conn.commit()
        cur.close()
        return 0

    df = pd.read_excel(xl_file, sheet_name=hoja_red, header=fila_header)
    df.columns = [re.sub(r"\s+", " ", _limpiar_str(c).upper()).strip() for c in df.columns]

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
        cur.close()
        return 0

    insertados = 0
    for _, r in df.iterrows():
        hora_str = _normalizar_periodo_a_hora(r.get(col_per))
        if not hora_str:
            continue

        ag = _limpiar_str(r.get(col_ag_ret)).upper() if col_ag_ret else ""
        cp = _limpiar_str(r.get(col_cp)).upper() if col_cp else ""
        cto = _limpiar_str(r.get(col_cto)).upper() if col_cto else ""
        pto = _limpiar_str(r.get(col_pto_ret)).upper() if col_pto_ret else ""
        mot = _limpiar_str(r.get(col_mot)) if col_mot else ""

        mw_ini = pd.to_numeric(r.get(col_ini), errors="coerce") if col_ini else None
        mw_fin = pd.to_numeric(r.get(col_fin), errors="coerce") if col_fin else None
        mw_red_col = pd.to_numeric(r.get(col_red), errors="coerce") if col_red else None

        ini_val = abs(float(mw_ini)) if mw_ini is not None and pd.notna(mw_ini) else 0.0
        if mw_fin is not None and pd.notna(mw_fin):
            fin_val = max(0.0, float(mw_fin))
        elif mw_red_col is not None and pd.notna(mw_red_col) and ini_val > 0:
            fin_val = max(0.0, ini_val - abs(float(mw_red_col)))
        else:
            continue

        if ini_val <= 1e-9 and fin_val <= 1e-9 and not pto:
            continue

        fecha_hora = f"{fecha_operacion} {hora_str}"
        ejecutar_sql(
            cur,
            """
            INSERT INTO fact_reduccion_contratos (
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
            (
                fecha_operacion,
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
            ),
        )
        insertados += 1

    conn.commit()
    cur.close()
    return insertados


def sincronizar_reducciones_desde_zip_o_carpeta(conn, origen_path):
    """
    Permite poblar `fact_reduccion_contratos` desde un archivo .zip o carpeta de PUB004-*.xlsx
    sin necesidad de reingestar todo si ya está cargado.
    """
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
                xl = pd.ExcelFile(os.path.join(root, fn))
                total += parsear_y_guardar_reduccion_contratos(conn, xl, f_op, oso, pais)
            except Exception:
                continue
    return total


def calcular_potencia_mensual_bd(conn, anio, mes, punto_medida, mw_base_default=None):
    """
    Calcula automáticamente las horas disponibles/efectivas y los MW a pagar sobre la potencia base:
    1. Si existen ofertas horarias en `dim_precios_ofertas_horarios` para el nodo/punto del mes,
       toma la disponibilidad horaria ofertada (`min(1.0, disponibilidad_mw / mw_base)`),
       aplicando penalización si hubo reducción en `fact_reduccion_contratos`.
    2. Si no hay ofertas cargadas para ese mes, evalúa `fact_reduccion_contratos` (`mw_reducidos / mw_programados`)
       y `fact_contratos_tcp` (retiros 'r' de `6GPANAM` en ese punto de medida: `mw_predespachados / mw_requerida`
       o `mw_declarada / mw_base`).
    3. Las horas sin registros en ninguna fuente del mes aportan 0.0 horas (no asume 720h por defecto).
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
    f_ini = f"{anio_int:04d}-{mes_int:02d}-01"
    f_fin = f"{anio_int:04d}-{mes_int:02d}-{ultimo_dia:02d}"
    prefijo_mes = f"{anio_int:04d}-{mes_int:02d}"
    horas_totales = float(ultimo_dia * 24)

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

    # 1. Reducciones de contrato (MW Energía Requerida Inicial y Final)
    like_pto = f"%{pto}%" if pto else "%"
    df_red = _safe_df(
        """
        SELECT fecha_hora,
               SUM(ABS(COALESCE(mw_programados, 0))) AS mw_ini,
               SUM(ABS(COALESCE(mw_reducidos, 0))) AS mw_fin
          FROM fact_reduccion_contratos
         WHERE SUBSTR(TRIM(CAST(fecha_operacion AS TEXT)), 1, 10) BETWEEN ? AND ?
           AND (
               UPPER(TRIM(COALESCE(punto_medida, ''))) = ?
               OR UPPER(TRIM(COALESCE(punto_medida, ''))) LIKE ?
           )
           AND (
               UPPER(TRIM(COALESCE(agente_contraparte, ''))) = '6GPANAM'
               OR COALESCE(TRIM(agente_contraparte), '') = ''
           )
         GROUP BY fecha_hora
        """,
        [f_ini, f_fin, pto, like_pto],
    )
    mapa_red = {}
    if not df_red.empty:
        for _, r in df_red.iterrows():
            fh = _fh_clave(r.get("fecha_hora"))
            if fh:
                ini_h = float(pd.to_numeric(r.get("mw_ini"), errors="coerce") or 0.0)
                fin_h = float(pd.to_numeric(r.get("mw_fin"), errors="coerce") or 0.0)
                mapa_red[fh] = {"mw_ini": ini_h, "mw_fin": fin_h}

    # 2. Registros de TCP (MW Energía Requerida, Declarada y Predespachada para retiros 'r')
    df_tcp = _safe_df(
        """
        SELECT fecha_hora,
               SUM(ABS(COALESCE(mw_requerida, 0))) AS mw_req,
               SUM(ABS(COALESCE(mw_declarada, 0))) AS mw_decl,
               SUM(ABS(COALESCE(mw_predespachados, 0))) AS mw_pred
          FROM fact_contratos_tcp
         WHERE SUBSTR(TRIM(CAST(fecha_operacion AS TEXT)), 1, 10) BETWEEN ? AND ?
           AND LOWER(TRIM(COALESCE(tipo_transaccion, ''))) = 'r'
           AND UPPER(TRIM(COALESCE(agente_contraparte, ''))) = '6GPANAM'
           AND (
               UPPER(TRIM(COALESCE(punto_medida, ''))) = ?
               OR UPPER(TRIM(COALESCE(punto_medida, ''))) LIKE ?
               OR UPPER(TRIM(COALESCE(codigo_nodo, ''))) = ?
               OR UPPER(TRIM(COALESCE(punto_medida_contraparte, ''))) = ?
           )
         GROUP BY fecha_hora
        """,
        [f_ini, f_fin, pto, like_pto, pto, pto],
    )
    mapa_tcp = {}
    if not df_tcp.empty:
        for _, r in df_tcp.iterrows():
            fh = _fh_clave(r.get("fecha_hora"))
            if fh:
                prev = mapa_tcp.get(fh, {"mw_req": 0.0, "mw_decl": 0.0, "mw_pred": 0.0})
                mapa_tcp[fh] = {
                    "mw_req": prev["mw_req"] + float(pd.to_numeric(r.get("mw_req"), errors="coerce") or 0.0),
                    "mw_decl": prev["mw_decl"] + float(pd.to_numeric(r.get("mw_decl"), errors="coerce") or 0.0),
                    "mw_pred": prev["mw_pred"] + float(pd.to_numeric(r.get("mw_pred"), errors="coerce") or 0.0),
                }

    # 3. Disponibilidad horaria en dim_precios_ofertas_horarios
    nodo_base = MAPA_PTO_NODO_OFERTA.get(pto, _canonizar_nodo(pto))
    nodos_disp_bd = listar_nodos_ofertas_disponibles(conn)
    candidatos_nodo = expandir_alias_nodo(nodo_base, nodos_disponibles=nodos_disp_bd) or ([nodo_base] if nodo_base else [])
    if pto and pto not in candidatos_nodo:
        candidatos_nodo.append(pto)

    candidatos_norm = {_sin_tildes(c).upper() for c in candidatos_nodo if c}
    mapa_of = {}
    tbl_of = _tabla_ofertas_ref(conn)
    df_of = _safe_df(
        f"""
        SELECT UPPER(TRIM(COALESCE(nodo, ''))) AS nodo,
               fecha_operacion,
               hora,
               disponibilidad_mw
          FROM {tbl_of}
        """,
        [],
    )
    if not df_of.empty and "disponibilidad_mw" in df_of.columns:
        for _, r in df_of.iterrows():
            nd_raw = _sin_tildes(_limpiar_str(r.get("nodo"))).upper()
            nd_can = _canonizar_nodo(nd_raw)
            if nd_raw not in candidatos_norm and nd_can not in candidatos_norm:
                continue
            f_op = _normalizar_fecha_iso(r.get("fecha_operacion"))
            if not f_op or not f_op.startswith(prefijo_mes):
                continue
            h_op = _normalizar_periodo_a_hora(r.get("hora"))
            disp = pd.to_numeric(r.get("disponibilidad_mw"), errors="coerce")
            if h_op and pd.notna(disp):
                fh_of = f"{f_op} {h_op}"
                mapa_of[fh_of] = max(mapa_of.get(fh_of, 0.0), max(0.0, float(disp)))

    # 4. Evaluación hora por hora (00:00:00 a 23:00:00) del mes completo
    horas_efectivas = 0.0
    horas_con_reduccion = 0
    horas_con_datos = 0
    mwh_reducidos_mes = 0.0
    conteo_fuentes = {}
    cur = conn.cursor()

    try:
        for dia in range(1, ultimo_dia + 1):
            fecha_dia = f"{anio_int:04d}-{mes_int:02d}-{dia:02d}"
            for h in range(24):
                fh = f"{fecha_dia} {h:02d}:00:00"
                tiene_red = fh in mapa_red
                tiene_tcp = fh in mapa_tcp
                tiene_of = fh in mapa_of

                mw_ini_h = mapa_red[fh]["mw_ini"] if tiene_red else 0.0
                mw_fin_h = mapa_red[fh]["mw_fin"] if tiene_red else 0.0
                mw_req_h = mapa_tcp[fh]["mw_req"] if tiene_tcp else 0.0
                mw_decl_h = mapa_tcp[fh]["mw_decl"] if tiene_tcp else 0.0
                mw_pred_h = mapa_tcp[fh]["mw_pred"] if tiene_tcp else 0.0
                mw_of_h = mapa_of[fh] if tiene_of else 0.0

                if tiene_red and mw_ini_h > 1e-9:
                    factor = max(0.0, min(1.0, mw_fin_h / mw_ini_h))
                    if factor < 1.0 - 1e-9:
                        horas_con_reduccion += 1
                        mwh_reducidos_mes += max(0.0, mw_ini_h - mw_fin_h)
                    fuente = "REDUCCION-CONTRATOS"
                    horas_con_datos += 1
                elif tiene_of and mw_base > 0:
                    factor = max(0.0, min(1.0, mw_of_h / mw_base))
                    fuente = "OFERTA"
                    horas_con_datos += 1
                elif tiene_tcp and mw_base > 0:
                    if mw_req_h > 1e-9:
                        factor = max(0.0, min(1.0, mw_pred_h / mw_req_h))
                    elif mw_decl_h > 1e-9:
                        factor = max(0.0, min(1.0, mw_decl_h / mw_base))
                    else:
                        factor = max(0.0, min(1.0, mw_pred_h / mw_base))
                    fuente = "TCP"
                    horas_con_datos += 1
                else:
                    factor = 0.0
                    fuente = "SIN_DATOS"

                horas_efectivas += factor
                if fuente != "SIN_DATOS":
                    conteo_fuentes[fuente] = conteo_fuentes.get(fuente, 0) + 1

                if tiene_red or tiene_tcp or tiene_of:
                    ejecutar_sql(
                        cur,
                        """
                        INSERT INTO fact_potencia_horaria_mer (
                            fecha_operacion, fecha_hora, punto_medida,
                            mw_contrato, mw_ofertados, mw_tcp, mw_reducidos,
                            factor_disponibilidad, fuente
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (fecha_hora, punto_medida) DO UPDATE SET
                            mw_contrato = excluded.mw_contrato,
                            mw_ofertados = excluded.mw_ofertados,
                            mw_tcp = excluded.mw_tcp,
                            mw_reducidos = excluded.mw_reducidos,
                            factor_disponibilidad = excluded.factor_disponibilidad,
                            fuente = excluded.fuente
                        """,
                        (
                            fecha_dia,
                            fh,
                            pto,
                            mw_base,
                            mw_of_h,
                            mw_pred_h,
                            mw_fin_h if tiene_red else 0.0,
                            factor,
                            fuente,
                        ),
                    )
        conn.commit()
    except Exception:
        _safe_rollback()
    finally:
        cur.close()

    fuente_principal = (
        max(conteo_fuentes.items(), key=lambda kv: kv[1])[0]
        if conteo_fuentes
        else "SIN_DATOS"
    )
    mw_pagar = mw_base * (horas_efectivas / horas_totales) if horas_totales > 0 else 0.0
    total_usd = mw_pagar * TARIFA_POTENCIA_6GPANAM

    return {
        "punto_medida": pto,
        "mw_base": mw_base,
        "horas_efectivas": round(horas_efectivas, 4),
        "horas_totales": horas_totales,
        "horas_con_datos": horas_con_datos,
        "horas_con_reduccion": horas_con_reduccion,
        "mwh_reducidos_mes": round(mwh_reducidos_mes, 3),
        "fuente_principal": fuente_principal,
        "mw_pagar": round(mw_pagar, 4),
        "tarifa_usd_mw": TARIFA_POTENCIA_6GPANAM,
        "total_usd": round(total_usd, 2),
    }
