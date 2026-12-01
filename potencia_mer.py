import calendar
import re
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
    """Garantiza las tablas para el cálculo de cargo por potencia desde TCP, Ofertas y REDUCCION-CONTRATOS."""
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
            fuente TEXT DEFAULT 'TCP+OFERTAS',
            PRIMARY KEY (fecha_hora, punto_medida)
        )
        """,
    )
    conn.commit()
    cur.close()


def _limpiar_str(val):
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    if s.endswith(".0"):
        s = s[:-2]
    return "" if s.lower() in ("nan", "none", "null", "<na>") else s


def _normalizar_hora(val):
    s = _limpiar_str(val)
    if not s:
        return None
    m = re.search(r"(\d{1,2})", s)
    if not m:
        return None
    h = int(m.group(1))
    if h == 24:
        h = 23
    return f"{h:02d}:00:00" if 0 <= h <= 23 else None


def _fh_clave(val):
    s = _limpiar_str(val).replace("T", " ")
    if len(s) >= 13 and s[10] == " ":
        h_part = s[11:13]
        if h_part.isdigit() and 0 <= int(h_part) <= 23:
            return f"{s[:10]} {int(h_part):02d}:00:00"
    return s[:19]


def parsear_y_guardar_reduccion_contratos(conn, xl_file, fecha_operacion, codigo_osom, pais):
    """
    Lee la hoja 'REDUCCION-CONTRATOS' de un archivo PUB004-*.xlsx si existe y actualiza
    fact_reduccion_contratos para la fecha operativa y OSO dado.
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
        if any("HORA" in v or "PERIODO" in v for v in vals) and any(
            "CONTRATO" in v or "AGENTE" in v or "REDUC" in v for v in vals
        ):
            fila_header = idx
            break

    if fila_header is None:
        conn.commit()
        cur.close()
        return 0

    df = pd.read_excel(xl_file, sheet_name=hoja_red, header=fila_header)
    df.columns = [_limpiar_str(c).upper() for c in df.columns]

    def _buscar_col(patrones):
        for c in df.columns:
            for p in patrones:
                if p in c:
                    return c
        return None

    col_hora = _buscar_col(["HORA", "PERIODO"])
    col_ag = _buscar_col(["AGENTE NACIONAL", "AGENTE", "COMPRADOR", "RECEPTOR"])
    col_cp = _buscar_col(["CONTRAPARTE", "VENDEDOR", "SUMINISTRADOR"])
    col_cto = _buscar_col(["CONTRATO", "CODIGO CF", "CF"])
    col_pto = _buscar_col(["NODO", "PUNTO", "MEDIDA"])
    col_prog = _buscar_col(["PROGRAMAD", "DECLARAD", "INICIAL"])
    col_red = _buscar_col(["REDUC", "RECORT", "LIMITA", "MW RED"])
    col_mot = _buscar_col(["MOTIVO", "CAUSA", "OBSERV"])

    if not col_hora:
        conn.commit()
        cur.close()
        return 0

    insertados = 0
    for _, r in df.iterrows():
        hora_str = _normalizar_hora(r.get(col_hora))
        if not hora_str:
            continue

        ag = _limpiar_str(r.get(col_ag)).upper() if col_ag else ""
        cp = _limpiar_str(r.get(col_cp)).upper() if col_cp else ""
        cto = _limpiar_str(r.get(col_cto)).upper() if col_cto else ""
        pto = _limpiar_str(r.get(col_pto)).upper() if col_pto else ""
        mot = _limpiar_str(r.get(col_mot)) if col_mot else ""

        mw_prog = pd.to_numeric(r.get(col_prog), errors="coerce") if col_prog else 0.0
        mw_red = pd.to_numeric(r.get(col_red), errors="coerce") if col_red else 0.0
        mw_prog = 0.0 if pd.isna(mw_prog) else abs(float(mw_prog))
        mw_red = 0.0 if pd.isna(mw_red) else abs(float(mw_red))

        if mw_red <= 1e-9 and not cto and not cp:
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
                mw_prog,
                mw_red,
                mot,
            ),
        )
        insertados += 1

    conn.commit()
    cur.close()
    return insertados


def calcular_potencia_mensual_bd(conn, anio, mes, punto_medida, mw_base_default=None):
    """
    Calcula las horas efectivas y los MW a pagar (a partir de la potencia base `mw_base`,
    nunca asignando 30 o 20 como valor fijo a pagar) integrando:
      1. Disponibilidad horaria en ofertas (dim_precios_ofertas_horarios).
      2. Registros de TCP para 6GPANAM (fact_contratos_tcp).
      3. Reducciones horarias en REDUCCION-CONTRATOS (fact_reduccion_contratos).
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

    # 1. Disponibilidad cargada en dim_precios_ofertas_horarios
    nodo_base = MAPA_PTO_NODO_OFERTA.get(pto, _canonizar_nodo(pto))
    nodos_disp_bd = listar_nodos_ofertas_disponibles(conn)
    candidatos_nodo = expandir_alias_nodo(nodo_base, nodos_disponibles=nodos_disp_bd) or [nodo_base]

    mapa_of = {}
    if candidatos_nodo:
        tbl_of = _tabla_ofertas_ref(conn)
        placeholders = ", ".join(["?"] * len(candidatos_nodo))
        df_of = _safe_df(
            f"""
            SELECT fecha_operacion, hora, disponibilidad_mw
              FROM {tbl_of}
             WHERE UPPER(TRIM(COALESCE(nodo, ''))) IN ({placeholders})
               AND SUBSTR(TRIM(CAST(fecha_operacion AS TEXT)), 1, 10) BETWEEN ? AND ?
            """,
            candidatos_nodo + [f_ini, f_fin],
        )
        if not df_of.empty and "disponibilidad_mw" in df_of.columns:
            for _, r in df_of.iterrows():
                f_op = _limpiar_str(r.get("fecha_operacion"))[:10]
                h_op = _normalizar_hora(r.get("hora"))
                disp = pd.to_numeric(r.get("disponibilidad_mw"), errors="coerce")
                if f_op and h_op and pd.notna(disp):
                    mapa_of[f"{f_op} {h_op}"] = max(0.0, float(disp))

    # 2. Registros de TCP para 6GPANAM asociados al punto/nodo del contrato
    like_pto = f"%{pto}%" if pto else "%"
    df_tcp = _safe_df(
        """
        SELECT fecha_hora,
               SUM(ABS(COALESCE(mw_requerida, 0))) AS mw_req,
               SUM(ABS(COALESCE(mw_declarada, 0))) AS mw_decl,
               SUM(ABS(COALESCE(mw_predespachados, 0))) AS mw_pred
          FROM fact_contratos_tcp
         WHERE SUBSTR(TRIM(CAST(fecha_hora AS TEXT)), 1, 10) BETWEEN ? AND ?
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

    # 3. Reducciones de contrato en REDUCCION-CONTRATOS para el punto/contraparte
    df_red = _safe_df(
        """
        SELECT fecha_hora,
               SUM(ABS(COALESCE(mw_reducidos, 0))) AS mw_red
          FROM fact_reduccion_contratos
         WHERE SUBSTR(TRIM(CAST(fecha_operacion AS TEXT)), 1, 10) BETWEEN ? AND ?
           AND (
               UPPER(TRIM(COALESCE(punto_medida, ''))) = ?
               OR UPPER(TRIM(COALESCE(punto_medida, ''))) LIKE ?
               OR (
                   UPPER(TRIM(COALESCE(agente_contraparte, ''))) = '6GPANAM'
                   AND COALESCE(TRIM(punto_medida), '') = ''
               )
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
                val_red = pd.to_numeric(r.get("mw_red"), errors="coerce")
                red_num = float(val_red) if pd.notna(val_red) else 0.0
                mapa_red[fh] = mapa_red.get(fh, 0.0) + red_num

    # 4. Cálculo hora por hora del mes completo sobre la potencia base (`mw_base`)
    horas_efectivas = 0.0
    horas_con_reduccion = 0
    mwh_reducidos_mes = 0.0
    cur = conn.cursor()

    try:
        for dia in range(1, ultimo_dia + 1):
            fecha_dia = f"{anio_int:04d}-{mes_int:02d}-{dia:02d}"
            for h in range(24):
                fh = f"{fecha_dia} {h:02d}:00:00"
                mw_red_h = float(mapa_red.get(fh, 0.0) or 0.0)
                tiene_tcp = fh in mapa_tcp
                mw_tcp_h = float(mapa_tcp[fh]["mw_pred"] or 0.0) if tiene_tcp else 0.0

                if fh in mapa_of:
                    disp_of = float(mapa_of[fh] or 0.0)
                    disp_h = min(disp_of, mw_base) if mw_base > 0 else disp_of
                    disp_neta = max(0.0, disp_h - mw_red_h)
                    factor = (disp_neta / mw_base) if mw_base > 0 else 0.0
                    fuente = "OFERTA+REDUCCION" if mw_red_h > 0 else "OFERTA"
                else:
                    disp_neta = max(0.0, mw_base - mw_red_h) if mw_base > 0 else 0.0
                    factor = (disp_neta / mw_base) if mw_base > 0 else 0.0
                    if mw_red_h > 0 and tiene_tcp:
                        fuente = "TCP+REDUCCION"
                    elif mw_red_h > 0:
                        fuente = "REDUCCION"
                    elif tiene_tcp:
                        fuente = "TCP"
                    else:
                        fuente = "BASE"

                factor = max(0.0, min(1.0, float(factor)))
                horas_efectivas += factor
                if mw_red_h > 1e-9:
                    horas_con_reduccion += 1
                    mwh_reducidos_mes += mw_red_h

                if fh in mapa_of or tiene_tcp or mw_red_h > 1e-9:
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
                            float(mapa_of.get(fh, 0.0) or 0.0),
                            mw_tcp_h,
                            mw_red_h,
                            factor,
                            fuente,
                        ),
                    )
        conn.commit()
    except Exception:
        _safe_rollback()
    finally:
        cur.close()

    # MW calculados a pagar a partir de la potencia base y las horas efectivas
    mw_pagar = mw_base * (horas_efectivas / horas_totales) if horas_totales > 0 else 0.0
    total_usd = mw_pagar * TARIFA_POTENCIA_6GPANAM

    return {
        "punto_medida": pto,
        "mw_base": mw_base,
        "horas_efectivas": round(horas_efectivas, 4),
        "horas_totales": horas_totales,
        "horas_con_reduccion": horas_con_reduccion,
        "mwh_reducidos_mes": round(mwh_reducidos_mes, 3),
        "mw_pagar": round(mw_pagar, 4),
        "tarifa_usd_mw": TARIFA_POTENCIA_6GPANAM,
        "total_usd": round(total_usd, 2),
    }
