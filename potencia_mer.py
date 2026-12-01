import calendar
from datetime import datetime, timedelta
import pandas as pd
from db_mer import ejecutar_consulta_df, ejecutar_sql, es_postgres

TARIFA_POTENCIA_6GPANAM = 8780.00

DIAS_SEMANA_MAP = {
    "LUNES": 0,
    "MARTES": 1,
    "MIERCOLES": 2,
    "MIÉRCOLES": 2,
    "JUEVES": 3,
    "VIERNES": 4,
    "SABADO": 5,
    "SÁBADO": 5,
    "DOMINGO": 6,
}


def asegurar_tablas_potencia(conn):
    """Crea tablas de parámetros y registros horarios de predespacho/disponibilidad en BD."""
    try:
        conn.rollback()
    except Exception:
        pass

    cur = conn.cursor()
    try:
        if es_postgres(conn):
            ejecutar_sql(
                cur,
                """
                CREATE TABLE IF NOT EXISTS dim_contratos_potencia (
                    codigo_nodo TEXT PRIMARY KEY,
                    nombre_nodo TEXT,
                    agente_contraparte TEXT DEFAULT '6GPANAM',
                    mw_base DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    tarifa_usd_mw_mes DOUBLE PRECISION NOT NULL DEFAULT 8780.0
                )
                """,
            )
            ejecutar_sql(
                cur,
                """
                CREATE TABLE IF NOT EXISTS fact_potencia_horaria_mer (
                    fecha_operacion TEXT NOT NULL,
                    hora_str TEXT NOT NULL,
                    codigo_nodo TEXT NOT NULL,
                    mw_predespacho DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    mw_disponible DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    factor_hora DOUBLE PRECISION NOT NULL DEFAULT 1.0,
                    PRIMARY KEY (fecha_operacion, hora_str, codigo_nodo)
                )
                """,
            )
            for cod, nom, mw in [
                ("3_3183_012", "6GPANAM COPÁN", 30.0),
                ("3_3310_006", "6GPANAM PRADOS", 20.0),
            ]:
                ejecutar_sql(
                    cur,
                    """
                    INSERT INTO dim_contratos_potencia (codigo_nodo, nombre_nodo, agente_contraparte, mw_base, tarifa_usd_mw_mes)
                    VALUES (?, ?, '6GPANAM', ?, ?)
                    ON CONFLICT (codigo_nodo) DO NOTHING
                    """,
                    [cod, nom, mw, TARIFA_POTENCIA_6GPANAM],
                )
        else:
            ejecutar_sql(
                cur,
                """
                CREATE TABLE IF NOT EXISTS dim_contratos_potencia (
                    codigo_nodo TEXT PRIMARY KEY,
                    nombre_nodo TEXT,
                    agente_contraparte TEXT DEFAULT '6GPANAM',
                    mw_base REAL NOT NULL DEFAULT 0.0,
                    tarifa_usd_mw_mes REAL NOT NULL DEFAULT 8780.0
                )
                """,
            )
            ejecutar_sql(
                cur,
                """
                CREATE TABLE IF NOT EXISTS fact_potencia_horaria_mer (
                    fecha_operacion TEXT NOT NULL,
                    hora_str TEXT NOT NULL,
                    codigo_nodo TEXT NOT NULL,
                    mw_predespacho REAL NOT NULL DEFAULT 0.0,
                    mw_disponible REAL NOT NULL DEFAULT 0.0,
                    factor_hora REAL NOT NULL DEFAULT 1.0,
                    PRIMARY KEY (fecha_operacion, hora_str, codigo_nodo)
                )
                """,
            )
            for cod, nom, mw in [
                ("3_3183_012", "6GPANAM COPÁN", 30.0),
                ("3_3310_006", "6GPANAM PRADOS", 20.0),
            ]:
                ejecutar_sql(
                    cur,
                    """
                    INSERT OR IGNORE INTO dim_contratos_potencia
                    (codigo_nodo, nombre_nodo, agente_contraparte, mw_base, tarifa_usd_mw_mes)
                    VALUES (?, ?, '6GPANAM', ?, ?)
                    """,
                    [cod, nom, mw, TARIFA_POTENCIA_6GPANAM],
                )
        conn.commit()
    finally:
        cur.close()


def calcular_factor_hora_proporcional(mw_predespacho, mw_disponible):
    pred = float(mw_predespacho or 0.0)
    disp = float(mw_disponible or 0.0)
    if pred <= 1e-9:
        return 1.0
    return max(0.0, min(1.0, disp / pred))


def parsear_predespacho_semanal(excel_file, fecha_lunes_iso):
    """Lee Predes. Semanal y devuelve DataFrame (fecha_operacion, hora_str, prados_mw, copan_mw)."""
    df = pd.read_excel(excel_file, sheet_name="Predes. Semanal")
    lunes_dt = datetime.strptime(str(fecha_lunes_iso)[:10], "%Y-%m-%d")
    filas = df.iloc[9:, [0, 1, 2, 3]].copy()
    filas.columns = ["dia_raw", "hora", "prados_mw", "copan_mw"]
    filas["dia"] = filas["dia_raw"].ffill().astype(str).str.strip().str.upper()
    filas = filas.dropna(subset=["hora"])

    out = []
    for _, r in filas.iterrows():
        offset = DIAS_SEMANA_MAP.get(r["dia"])
        if offset is None:
            continue
        f_op = (lunes_dt + timedelta(days=offset)).strftime("%Y-%m-%d")
        h_str = str(r["hora"]).strip()[:5]
        out.append({
            "fecha_operacion": f_op,
            "hora_str": h_str,
            "prados_mw": float(pd.to_numeric(r["prados_mw"], errors="coerce") or 0.0),
            "copan_mw": float(pd.to_numeric(r["copan_mw"], errors="coerce") or 0.0),
        })
    return pd.DataFrame(out)


def parsear_disponibilidad_semanal(excel_file):
    """Lee FORMATO SEMANAL de disponibilidad y devuelve DataFrame (fecha_operacion, hora_str, mw_disponible)."""
    df = pd.read_excel(excel_file, sheet_name="FORMATO SEMANAL")
    filas = df.iloc[12:, [1, 2, 5]].copy()
    filas.columns = ["fecha", "hora", "mw_disponible"]
    filas = filas.dropna(subset=["fecha", "hora"])
    filas["fecha_operacion"] = pd.to_datetime(filas["fecha"]).dt.strftime("%Y-%m-%d")
    filas["hora_str"] = filas["hora"].astype(str).str.strip().str.slice(0, 5)
    filas["mw_disponible"] = pd.to_numeric(filas["mw_disponible"], errors="coerce").fillna(0.0)
    return filas.groupby(["fecha_operacion", "hora_str"], as_index=False)["mw_disponible"].sum()


def guardar_potencia_horaria_semana(conn, df_pred, df_disp_prados, df_disp_copan):
    """Guarda en BD los registros horarios y su factor proporcional por nodo."""
    asegurar_tablas_potencia(conn)
    nodos_cfg = [
        ("3_3310_006", "prados_mw", df_disp_prados),
        ("3_3183_012", "copan_mw", df_disp_copan),
    ]

    cur = conn.cursor()
    try:
        for cod_nodo, col_pred, df_disp in nodos_cfg:
            base = df_pred[["fecha_operacion", "hora_str", col_pred]].rename(columns={col_pred: "mw_predespacho"})
            if df_disp is not None and not df_disp.empty:
                m = pd.merge(base, df_disp, on=["fecha_operacion", "hora_str"], how="left")
                m["mw_disponible"] = m["mw_disponible"].fillna(0.0)
            else:
                # Si no se subió disponibilidad del nodo, se asume sin reducción respecto a lo predespachado
                m = base.copy()
                m["mw_disponible"] = m["mw_predespacho"]

            for _, r in m.iterrows():
                f_op = str(r["fecha_operacion"])[:10]
                h_str = str(r["hora_str"])[:5]
                mw_p = float(r["mw_predespacho"] or 0.0)
                mw_d = float(r["mw_disponible"] or 0.0)
                fac = calcular_factor_hora_proporcional(mw_p, mw_d)

                if es_postgres(conn):
                    ejecutar_sql(
                        cur,
                        """
                        INSERT INTO fact_potencia_horaria_mer
                        (fecha_operacion, hora_str, codigo_nodo, mw_predespacho, mw_disponible, factor_hora)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT (fecha_operacion, hora_str, codigo_nodo)
                        DO UPDATE SET
                            mw_predespacho = EXCLUDED.mw_predespacho,
                            mw_disponible = EXCLUDED.mw_disponible,
                            factor_hora = EXCLUDED.factor_hora
                        """,
                        [f_op, h_str, cod_nodo, mw_p, mw_d, fac],
                    )
                else:
                    ejecutar_sql(
                        cur,
                        """
                        INSERT OR REPLACE INTO fact_potencia_horaria_mer
                        (fecha_operacion, hora_str, codigo_nodo, mw_predespacho, mw_disponible, factor_hora)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        [f_op, h_str, cod_nodo, mw_p, mw_d, fac],
                    )
        conn.commit()
    finally:
        cur.close()


def calcular_potencia_mensual_bd(conn, anio, mes, codigo_nodo, mw_base_default=0.0, tarifa_default=TARIFA_POTENCIA_6GPANAM):
    """
    Calcula automáticamente el cargo por potencia del mes a partir de fact_potencia_horaria_mer.
    Las horas no registradas en el mes conservan factor_hora = 1.0 (sin penalización).
    """
    asegurar_tablas_potencia(conn)
    anio_i = int(anio)
    mes_i = int(mes)
    ultimo_dia = calendar.monthrange(anio_i, mes_i)[1]
    horas_tot = float(ultimo_dia * 24)
    f_ini = f"{anio_i:04d}-{mes_i:02d}-01"
    f_fin = f"{anio_i:04d}-{mes_i:02d}-{ultimo_dia:02d}"

    mw_base = float(mw_base_default or 0.0)
    tarifa = float(tarifa_default or TARIFA_POTENCIA_6GPANAM)

    try:
        df_par = ejecutar_consulta_df(
            "SELECT mw_base, tarifa_usd_mw_mes FROM dim_contratos_potencia WHERE UPPER(TRIM(codigo_nodo)) = ?",
            conn,
            params=[str(codigo_nodo).strip().upper()],
        )
        if not df_par.empty:
            mw_base = float(df_par.iloc[0]["mw_base"] or mw_base)
            tarifa = float(df_par.iloc[0]["tarifa_usd_mw_mes"] or tarifa)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    suma_factores_registrados = 0.0
    horas_registradas = 0
    try:
        df_h = ejecutar_consulta_df(
            """
            SELECT COALESCE(factor_hora, 1.0) AS factor_hora
            FROM fact_potencia_horaria_mer
            WHERE fecha_operacion BETWEEN ? AND ?
              AND UPPER(TRIM(codigo_nodo)) = ?
            """,
            conn,
            params=[f_ini, f_fin, str(codigo_nodo).strip().upper()],
        )
        if not df_h.empty:
            horas_registradas = len(df_h)
            suma_factores_registrados = float(pd.to_numeric(df_h["factor_hora"], errors="coerce").fillna(1.0).sum())
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    horas_no_registradas = max(0.0, horas_tot - float(horas_registradas))
    horas_efectivas = suma_factores_registrados + horas_no_registradas
    factor_mes = (horas_efectivas / horas_tot) if horas_tot > 0 else 1.0
    mw_pagar = mw_base * factor_mes
    total_usd = mw_pagar * tarifa

    return {
        "mw_base": mw_base,
        "horas_totales": horas_tot,
        "horas_efectivas": horas_efectivas,
        "factor_mes": factor_mes,
        "mw_pagar": mw_pagar,
        "tarifa": tarifa,
        "total_usd": total_usd,
    }
