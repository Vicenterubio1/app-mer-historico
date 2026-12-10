import os
import io
import re
import zipfile
import hashlib
from datetime import datetime
import numpy as np
import pandas as pd

from db_mer import (
    obtener_conexion,
    inicializar_esquema_completo,
    ejecutar_sql,
    insertar_lote,
    es_postgres,
    ESQUEMA_PG,
)
from potencia_mer import parsear_y_guardar_reduccion_contratos

MAPA_OSOM_PAIS = {
    "OSO001": "GT",
    "OSO002": "SV",
    "OSO003": "HN",
    "OSO004": "NI",
    "OSO005": "CR",
    "OSO006": "PA",
}

MAPA_OSOM_NOMBRE = {
    "OSO001": "AMM (Guatemala)",
    "OSO002": "UT (El Salvador)",
    "OSO003": "CND (Honduras)",
    "OSO004": "CNDC (Nicaragua)",
    "OSO005": "CENCE (Costa Rica)",
    "OSO006": "CND (Panamá)",
}

PREFIJO_PAIS = {
    "1": "GT",
    "2": "SV",
    "3": "HN",
    "4": "NI",
    "5": "CR",
    "6": "PA",
}


def limpiar_codigo(val):
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "none", "null", "<na>"):
        return ""
    if s.endswith(".0"):
        s = s[:-2]
    return s


def _valor_limpio_sql(val):
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except Exception:
        pass
    if isinstance(val, (np.floating, float)):
        fval = float(val)
        return None if (np.isnan(fval) or np.isinf(fval)) else fval
    if isinstance(val, (np.integer, int)):
        return int(val)
    if isinstance(val, (np.bool_, bool)):
        return bool(val)
    return str(val)


def calcular_hash_bytes(data_bytes):
    return hashlib.sha256(data_bytes).hexdigest()


def _tabla_calificada(conn, tabla: str) -> str:
    if es_postgres(conn) and "." not in tabla:
        return f"{ESQUEMA_PG}.{tabla}"
    return tabla


def _asegurar_sp_cursor(conn, cur):
    if es_postgres(conn):
        cur.execute(f"SET search_path TO {ESQUEMA_PG}, public;")


def asegurar_columnas_extra(conn):
    """Agrega tipo_oferta y punto_medida_contraparte a fact_contratos_tcp si aún no existen."""
    try:
        conn.rollback()
    except Exception:
        pass
    cur = conn.cursor()
    try:
        if es_postgres(conn):
            _asegurar_sp_cursor(conn, cur)
            cur.execute(f"ALTER TABLE {ESQUEMA_PG}.fact_contratos_tcp ADD COLUMN IF NOT EXISTS tipo_oferta TEXT DEFAULT '';")
            cur.execute(f"ALTER TABLE {ESQUEMA_PG}.fact_contratos_tcp ADD COLUMN IF NOT EXISTS punto_medida_contraparte TEXT DEFAULT '';")
        else:
            cur.execute("PRAGMA table_info(fact_contratos_tcp);")
            cols = [r[1].lower() for r in cur.fetchall()]
            if "tipo_oferta" not in cols:
                cur.execute("ALTER TABLE fact_contratos_tcp ADD COLUMN tipo_oferta TEXT DEFAULT '';")
            if "punto_medida_contraparte" not in cols:
                cur.execute("ALTER TABLE fact_contratos_tcp ADD COLUMN punto_medida_contraparte TEXT DEFAULT '';")
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        cur.close()


def inicializar_bd(conn):
    inicializar_esquema_completo(conn)
    asegurar_columnas_extra(conn)
    cur = conn.cursor()
    try:
        if es_postgres(conn):
            _asegurar_sp_cursor(conn, cur)
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {ESQUEMA_PG}.fact_flujos_rtr (
                    id SERIAL PRIMARY KEY,
                    fecha_operacion TEXT NOT NULL,
                    fecha_hora TEXT NOT NULL,
                    bus_i TEXT,
                    bus_j TEXT,
                    ckt TEXT,
                    flujo_mer_mw DOUBLE PRECISION,
                    perdidas_mer_mw DOUBLE PRECISION,
                    flujo_nacional_mw DOUBLE PRECISION
                );
            """)
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS fact_flujos_rtr (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fecha_operacion TEXT NOT NULL,
                    fecha_hora TEXT NOT NULL,
                    bus_i TEXT,
                    bus_j TEXT,
                    ckt TEXT,
                    flujo_mer_mw REAL,
                    perdidas_mer_mw REAL,
                    flujo_nacional_mw REAL
                );
            """)
        conn.commit()
    finally:
        cur.close()


def extraer_metadatos_nombre(nombre_archivo):
    """Extrae fecha_operacion (YYYY-MM-DD), codigo_osom (OSOXXX) y pais del nombre PUB004-PRE-YYYYMMDD-OSOXXX-..."""
    m = re.search(r"PUB004-PRE-(\d{8})-(OSO\d{3})", nombre_archivo, re.IGNORECASE)
    if not m:
        return None, None, None
    f_raw = m.group(1)
    osom = m.group(2).upper()
    fecha_op = f"{f_raw[:4]}-{f_raw[4:6]}-{f_raw[6:8]}"
    pais = MAPA_OSOM_PAIS.get(osom, "OTRO")
    return fecha_op, osom, pais


def obtener_timestamp_real_eor(zip_info, nombre_interno):
    """Obtiene la fecha y hora real de creación/modificación del Excel dentro del ZIP."""
    try:
        dt = datetime(*zip_info.date_time)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def detectar_fila_encabezado(df_raw, palabras_clave):
    for idx in range(min(25, len(df_raw))):
        fila_txt = " ".join(str(x).strip().lower() for x in df_raw.iloc[idx].tolist() if pd.notna(x))
        if all(pk.lower() in fila_txt for pk in palabras_clave):
            return idx
    return None


def normalizar_hora(val):
    if val is None or pd.isna(val):
        return None
    s = str(val).strip()
    if s.endswith(".0"):
        s = s[:-2]
    if ":" in s:
        s = s.split(":")[0]
    try:
        h = int(float(s))
        if 0 <= h <= 23:
            return f"{h:02d}"
    except Exception:
        pass
    return None


def _limpiar_numero_moneda(val):
    """Convierte valores como '$119.58', '1,300.00' o floats a float limpio."""
    if val is None or pd.isna(val):
        return np.nan
    if isinstance(val, (int, float, np.number)):
        return float(val)
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "null", "-"):
        return np.nan
    s = re.sub(r"[^\d.\-]", "", s)
    if not s or s in (".", "-"):
        return np.nan
    return pd.to_numeric(s, errors="coerce")


def _buscar_col_exante(columnas):
    """Busca específicamente la columna de Precio Exante (evitando 'Precio Ofertado')."""
    for c in columnas:
        cl = re.sub(r"\s+", " ", str(c).strip().lower())
        if "exante" in cl or "ex-ante" in cl or "ex ante" in cl:
            return c
    for c in columnas:
        cl = re.sub(r"\s+", " ", str(c).strip().lower())
        if "precio" in cl and "ofert" not in cl:
            return c
    return None


def parsear_hoja_pexante(xl, fecha_op):
    hoja = next((h for h in xl.sheet_names if "PEXANTE" in h.upper()), None)
    if not hoja:
        return pd.DataFrame()

    df_raw = pd.read_excel(xl, sheet_name=hoja, header=None)
    hdr_idx = detectar_fila_encabezado(df_raw, ["nodo"])
    if hdr_idx is None:
        return pd.DataFrame()

    df = pd.read_excel(xl, sheet_name=hoja, header=hdr_idx)
    df.columns = [str(c).strip() for c in df.columns]

    col_nodo = next((c for c in df.columns if "nodo" in c.lower()), None)
    if not col_nodo:
        return pd.DataFrame()

    registros = []
    cols_horas = {}
    for c in df.columns:
        h_norm = normalizar_hora(c)
        if h_norm is not None and c != col_nodo:
            cols_horas[c] = h_norm

    if len(cols_horas) >= 12:
        for _, row in df.iterrows():
            nodo = limpiar_codigo(row[col_nodo])
            if not nodo or not nodo[0].isdigit():
                continue
            for col_orig, h_str in cols_horas.items():
                val = _limpiar_numero_moneda(row[col_orig])
                if pd.notna(val):
                    registros.append({
                        "fecha_operacion": fecha_op,
                        "fecha_hora": f"{fecha_op} {h_str}:00:00",
                        "codigo_nodo": nodo,
                        "precio_exante_usd": float(val),
                    })
    else:
        col_per = next((c for c in df.columns if "periodo" in c.lower() or "hora" in c.lower()), None)
        col_pre = _buscar_col_exante(df.columns)
        if col_per and col_pre:
            for _, row in df.iterrows():
                nodo = limpiar_codigo(row[col_nodo])
                h_str = normalizar_hora(row[col_per])
                val = _limpiar_numero_moneda(row[col_pre])
                if nodo and nodo[0].isdigit() and h_str and pd.notna(val):
                    registros.append({
                        "fecha_operacion": fecha_op,
                        "fecha_hora": f"{fecha_op} {h_str}:00:00",
                        "codigo_nodo": nodo,
                        "precio_exante_usd": float(val),
                    })

    return pd.DataFrame(registros)


def parsear_hoja_tcp(xl, fecha_op, pais):
    hoja = next((h for h in xl.sheet_names if h.strip().upper() == "TCP" or "TCP" in h.upper()), None)
    if not hoja:
        return pd.DataFrame()

    df_raw = pd.read_excel(xl, sheet_name=hoja, header=None)
    hdr_idx = detectar_fila_encabezado(df_raw, ["periodo", "agente"])
    if hdr_idx is None:
        return pd.DataFrame()

    df = pd.read_excel(xl, sheet_name=hoja, header=hdr_idx)
    df.columns = [str(c).strip() for c in df.columns]

    def buscar_col(candidatos):
        for cand in candidatos:
            for c in df.columns:
                if cand in c.lower():
                    return c
        return None

    c_per = buscar_col(["periodo", "hora"])
    c_nodo = buscar_col(["nodo"])
    c_ag = next((c for c in df.columns if "agente" in c.lower() and "contra" not in c.lower()), None)
    c_pm = next((c for c in df.columns if "punto" in c.lower() and "contra" not in c.lower()), None)
    c_cont = buscar_col(["código contrato", "codigo contrato", "contrato"])
    c_cp = next((c for c in df.columns if "agente" in c.lower() and "contra" in c.lower()), None)
    if not c_cp:
        c_cp = next((c for c in df.columns if "contraparte" in c.lower() and "punto" not in c.lower()), None)
    c_pm_cp = next((c for c in df.columns if "punto" in c.lower() and "contra" in c.lower()), None)

    c_tipo_tr = buscar_col(["tipo transa", "transacción", "transaccion"])
    c_tipo_ct = buscar_col(["tipo contrato"])
    c_tipo_of = buscar_col(["tipo oferta", "oferta"])
    if not c_tipo_of and len(df.columns) > 11:
        c_tipo_of = df.columns[11]

    c_req = buscar_col(["requerida"])
    c_dec = buscar_col(["declarada"])
    c_pre = _buscar_col_exante(df.columns)
    c_pred = buscar_col(["predespachad"])

    if not (c_per and c_ag and c_tipo_tr and c_pred):
        return pd.DataFrame()

    registros = []
    for _, row in df.iterrows():
        h_str = normalizar_hora(row[c_per])
        ag = limpiar_codigo(row[c_ag])
        tipo_tr = str(row[c_tipo_tr] or "").strip().lower()
        if not h_str or not ag or tipo_tr not in ("i", "r"):
            continue

        val_of = row[c_tipo_of] if c_tipo_of else ""
        tipo_of_txt = "" if pd.isna(val_of) else str(val_of).strip()

        val_pm = row[c_pm] if c_pm else ""
        pm_txt = "" if pd.isna(val_pm) else str(val_pm).strip()

        val_pm_cp = row[c_pm_cp] if c_pm_cp else ""
        pm_cp_txt = "" if pd.isna(val_pm_cp) else str(val_pm_cp).strip()

        val_cp = row[c_cp] if c_cp else ""
        cp_txt = "" if pd.isna(val_cp) else str(val_cp).strip()

        registros.append({
            "fecha_operacion": fecha_op,
            "fecha_hora": f"{fecha_op} {h_str}:00:00",
            "pais": pais,
            "codigo_nodo": limpiar_codigo(row[c_nodo]) if c_nodo else "",
            "codigo_agente": ag,
            "punto_medida": pm_txt,
            "codigo_contrato": str(row[c_cont] or "").strip() if c_cont else "",
            "tipo_contrato": str(row[c_tipo_ct] or "").strip() if c_tipo_ct else "",
            "tipo_oferta": tipo_of_txt,
            "agente_contraparte": cp_txt,
            "punto_medida_contraparte": pm_cp_txt,
            "tipo_transaccion": tipo_tr,
            "mw_requerida": float(_limpiar_numero_moneda(row[c_req]) if c_req else 0.0) if pd.notna(_limpiar_numero_moneda(row[c_req]) if c_req else 0.0) else 0.0,
            "mw_declarada": float(_limpiar_numero_moneda(row[c_dec]) if c_dec else 0.0) if pd.notna(_limpiar_numero_moneda(row[c_dec]) if c_dec else 0.0) else 0.0,
            "precio_exante": float(_limpiar_numero_moneda(row[c_pre]) if c_pre else 0.0) if pd.notna(_limpiar_numero_moneda(row[c_pre]) if c_pre else 0.0) else 0.0,
            "mw_predespachados": float(_limpiar_numero_moneda(row[c_pred]) if c_pred else 0.0) if pd.notna(_limpiar_numero_moneda(row[c_pred]) if c_pred else 0.0) else 0.0,
        })

    return pd.DataFrame(registros)


def parsear_hoja_top(xl, fecha_op, pais):
    hoja = next((h for h in xl.sheet_names if h.strip().upper() == "TOP" or "TOP" in h.upper()), None)
    if not hoja:
        return pd.DataFrame()

    df_raw = pd.read_excel(xl, sheet_name=hoja, header=None)
    hdr_idx = detectar_fila_encabezado(df_raw, ["periodo", "agente"])
    if hdr_idx is None:
        return pd.DataFrame()

    df = pd.read_excel(xl, sheet_name=hoja, header=hdr_idx)
    df.columns = [str(c).strip() for c in df.columns]

    def buscar_col(candidatos):
        for cand in candidatos:
            for c in df.columns:
                if cand in c.lower():
                    return c
        return None

    c_per = buscar_col(["periodo", "hora"])
    c_nodo = buscar_col(["nodo"])
    c_ag = buscar_col(["agente"])
    c_pm = buscar_col(["punto"])
    c_tipo_tr = buscar_col(["tipo transa", "transacción", "transaccion"])
    c_req = buscar_col(["requerida"])
    c_dec = buscar_col(["declarada"])
    c_pre = _buscar_col_exante(df.columns)
    c_pred = buscar_col(["predespachad"])

    if not (c_per and c_ag and c_tipo_tr and c_pred):
        return pd.DataFrame()

    registros = []
    for _, row in df.iterrows():
        h_str = normalizar_hora(row[c_per])
        ag = limpiar_codigo(row[c_ag])
        tipo_tr = str(row[c_tipo_tr] or "").strip().lower()
        if not h_str or not ag or tipo_tr not in ("i", "r"):
            continue

        val_pm = row[c_pm] if c_pm else ""
        pm_txt = "" if pd.isna(val_pm) else str(val_pm).strip()

        pr_val = _limpiar_numero_moneda(row[c_pre]) if c_pre else np.nan
        req_val = _limpiar_numero_moneda(row[c_req]) if c_req else 0.0
        dec_val = _limpiar_numero_moneda(row[c_dec]) if c_dec else 0.0
        pred_val = _limpiar_numero_moneda(row[c_pred]) if c_pred else 0.0

        registros.append({
            "fecha_operacion": fecha_op,
            "fecha_hora": f"{fecha_op} {h_str}:00:00",
            "pais": pais,
            "codigo_nodo": limpiar_codigo(row[c_nodo]) if c_nodo else "",
            "codigo_agente": ag,
            "punto_medida": pm_txt,
            "tipo_transaccion": tipo_tr,
            "mw_requerida": float(req_val) if pd.notna(req_val) else 0.0,
            "mw_declarada": float(dec_val) if pd.notna(dec_val) else 0.0,
            "precio_exante": float(pr_val) if pd.notna(pr_val) else 0.0,
            "mw_predespachados": float(pred_val) if pd.notna(pred_val) else 0.0,
        })

    return pd.DataFrame(registros)


def parsear_hoja_rtr(xl, fecha_op):
    hoja = next((h for h in xl.sheet_names if "RTR" in h.upper()), None)
    if not hoja:
        return pd.DataFrame()

    df_raw = pd.read_excel(xl, sheet_name=hoja, header=None)
    hdr_idx = detectar_fila_encabezado(df_raw, ["periodo"])
    if hdr_idx is None:
        return pd.DataFrame()

    df = pd.read_excel(xl, sheet_name=hoja, header=hdr_idx)
    df.columns = [str(c).strip() for c in df.columns]

    c_per = next((c for c in df.columns if "periodo" in c.lower() or "hora" in c.lower()), None)
    c_bi = next((c for c in df.columns if "bus_i" in c.lower() or "bus i" in c.lower() or "desde" in c.lower()), None)
    c_bj = next((c for c in df.columns if "bus_j" in c.lower() or "bus j" in c.lower() or "hasta" in c.lower()), None)
    c_ckt = next((c for c in df.columns if "ckt" in c.lower() or "circuito" in c.lower()), None)
    c_fmer = next((c for c in df.columns if "flujo" in c.lower() and "mer" in c.lower()), None)
    c_pmer = next((c for c in df.columns if "perdida" in c.lower() or "pérdida" in c.lower()), None)
    c_fnac = next((c for c in df.columns if "nacional" in c.lower()), None)

    if not (c_per and c_fmer):
        return pd.DataFrame()

    registros = []
    for _, row in df.iterrows():
        h_str = normalizar_hora(row[c_per])
        f_mer = _limpiar_numero_moneda(row[c_fmer])
        if not h_str or pd.isna(f_mer):
            continue

        p_mer = _limpiar_numero_moneda(row[c_pmer]) if c_pmer else 0.0
        f_nac = _limpiar_numero_moneda(row[c_fnac]) if c_fnac else 0.0

        registros.append({
            "fecha_operacion": fecha_op,
            "fecha_hora": f"{fecha_op} {h_str}:00:00",
            "bus_i": limpiar_codigo(row[c_bi]) if c_bi else "",
            "bus_j": limpiar_codigo(row[c_bj]) if c_bj else "",
            "ckt": str(row[c_ckt] or "").strip() if c_ckt else "",
            "flujo_mer_mw": float(f_mer),
            "perdidas_mer_mw": float(p_mer) if pd.notna(p_mer) else 0.0,
            "flujo_nacional_mw": float(f_nac) if pd.notna(f_nac) else 0.0,
        })

    return pd.DataFrame(registros)


def _insertar_df_en_tabla(conn, cur, tabla, df):
    if df.empty:
        return 0
    _asegurar_sp_cursor(conn, cur)
    tabla_obj = _tabla_calificada(conn, tabla)
    cols = list(df.columns)
    filas = [
        tuple(_valor_limpio_sql(x) for x in r)
        for r in df[cols].to_numpy()
    ]
    insertar_lote(cur, tabla_obj, cols, filas)
    return len(filas)


def _asegurar_reduccion_cargada(conn, cur, xl, fecha_op, osom, pais):
    """Sincroniza REDUCCION-CONTRATOS si no hay filas guardadas para esa fecha y OSOM."""
    try:
        _asegurar_sp_cursor(conn, cur)
        tbl_red = _tabla_calificada(conn, "fact_reduccion_contratos")
        ejecutar_sql(
            cur,
            f"SELECT COUNT(*) FROM {tbl_red} WHERE fecha_operacion = ? AND codigo_osom = ?",
            (fecha_op, osom),
        )
        cnt = (cur.fetchone()[0] or 0)
        if cnt == 0:
            n_red = parsear_y_guardar_reduccion_contratos(
                conn=conn,
                xl_file=xl,
                fecha_operacion=fecha_op,
                codigo_osom=osom,
                pais=pais,
            )
            conn.commit()
            if n_red > 0:
                print(f"   -> REDUCCION-CONTRATOS: {n_red} registro(s) guardados para {fecha_op} ({osom})")
    except Exception as e_red:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"   -> Aviso REDUCCION-CONTRATOS ({fecha_op} {osom}): {e_red}")


def procesar_excel_en_memoria(conn, nombre_excel, contenido_bytes, ts_publicacion_eor):
    fecha_op, osom, pais = extraer_metadatos_nombre(nombre_excel)
    if not fecha_op or not osom:
        print(f"[IGNORADO] Nombre no reconocido: {nombre_excel}")
        return

    try:
        conn.rollback()
    except Exception:
        pass

    hash_actual = calcular_hash_bytes(contenido_bytes)
    cur = conn.cursor()
    try:
        _asegurar_sp_cursor(conn, cur)
        tbl_arch = _tabla_calificada(conn, "dim_archivos_cargados")
        tbl_tcp = _tabla_calificada(conn, "fact_contratos_tcp")
        tbl_top = _tabla_calificada(conn, "fact_oportunidad_top")
        tbl_pex = _tabla_calificada(conn, "fact_precios_exante")
        tbl_rtr = _tabla_calificada(conn, "fact_flujos_rtr")

        ejecutar_sql(
            cur,
            f"""
            SELECT archivo_origen, hash_archivo, fecha_publicacion_eor
            FROM {tbl_arch}
            WHERE fecha_operacion = ? AND codigo_osom = ?
            """,
            (fecha_op, osom),
        )
        existente = cur.fetchone()

        xl = None
        df_tcp_pre = None

        if existente:
            arch_prev, hash_prev, ts_prev = existente
            if hash_prev == hash_actual:
                ejecutar_sql(
                    cur,
                    f"""
                    SELECT COUNT(*) FROM {tbl_tcp}
                    WHERE fecha_operacion = ? AND pais = ?
                    """,
                    (fecha_op, pais),
                )
                tiene_tcp = (cur.fetchone()[0] or 0) > 0

                ejecutar_sql(
                    cur,
                    f"""
                    SELECT COUNT(*) FROM {tbl_tcp}
                    WHERE fecha_operacion = ? AND pais = ?
                      AND COALESCE(TRIM(tipo_oferta), '') != ''
                      AND COALESCE(TRIM(punto_medida_contraparte), '') != ''
                    """,
                    (fecha_op, pais),
                )
                tiene_cols = (cur.fetchone()[0] or 0) > 0
                if tiene_tcp and tiene_cols:
                    xl_chk = pd.ExcelFile(io.BytesIO(contenido_bytes))
                    _asegurar_reduccion_cargada(conn, cur, xl_chk, fecha_op, osom, pais)
                    conn.commit()
                    print(f"[SKIP] {nombre_excel} (idéntico al ya cargado)")
                    return
                xl = pd.ExcelFile(io.BytesIO(contenido_bytes))
                df_tcp_pre = parsear_hoja_tcp(xl, fecha_op, pais)
                print(f"[UPDATE - Puntos Medida / Tipo Oferta] Completando columnas en {fecha_op} {pais} ({osom})...")
            elif ts_prev and ts_publicacion_eor and ts_publicacion_eor < ts_prev:
                print(f"[SKIP - Versión antigua] {nombre_excel} ({ts_publicacion_eor}) es anterior a {arch_prev} ({ts_prev})")
                return
            else:
                print(f"[UPDATE] Actualizando {fecha_op} {pais} ({osom}) con versión más reciente ({ts_publicacion_eor})...")
        else:
            print(f"[NUEVO] Cargando {fecha_op} {pais} ({osom}) - Publicación EOR: {ts_publicacion_eor}")

        if xl is None:
            xl = pd.ExcelFile(io.BytesIO(contenido_bytes))

        df_pex = parsear_hoja_pexante(xl, fecha_op)
        df_tcp = df_tcp_pre if df_tcp_pre is not None else parsear_hoja_tcp(xl, fecha_op, pais)
        df_top = parsear_hoja_top(xl, fecha_op, pais)
        df_rtr = parsear_hoja_rtr(xl, fecha_op)

        ejecutar_sql(cur, f"DELETE FROM {tbl_tcp} WHERE fecha_operacion = ? AND pais = ?", (fecha_op, pais))
        ejecutar_sql(cur, f"DELETE FROM {tbl_top} WHERE fecha_operacion = ? AND pais = ?", (fecha_op, pais))

        n_pex = 0
        if not df_pex.empty:
            df_pex = df_pex.drop_duplicates(subset=["fecha_operacion", "fecha_hora", "codigo_nodo"], keep="last")
            nodos_unicos = [n for n in df_pex["codigo_nodo"].unique().tolist() if n]
            if nodos_unicos:
                placeholders = ", ".join(["?"] * len(nodos_unicos))
                ejecutar_sql(
                    cur,
                    f"DELETE FROM {tbl_pex} WHERE fecha_operacion = ? AND codigo_nodo IN ({placeholders})",
                    [fecha_op] + nodos_unicos,
                )
            n_pex = _insertar_df_en_tabla(conn, cur, tbl_pex, df_pex)

        n_tcp = _insertar_df_en_tabla(conn, cur, tbl_tcp, df_tcp) if not df_tcp.empty else 0
        n_top = _insertar_df_en_tabla(conn, cur, tbl_top, df_top) if not df_top.empty else 0

        n_rtr = 0
        if not df_rtr.empty:
            ejecutar_sql(cur, f"DELETE FROM {tbl_rtr} WHERE fecha_operacion = ?", (fecha_op,))
            n_rtr = _insertar_df_en_tabla(conn, cur, tbl_rtr, df_rtr)

        conn.commit()
        print(f"   -> Filas guardadas: PEX={n_pex}, TCP={n_tcp}, TOP={n_top}, RTR={n_rtr}")

        try:
            n_red = parsear_y_guardar_reduccion_contratos(
                conn=conn,
                xl_file=xl,
                fecha_operacion=fecha_op,
                codigo_osom=osom,
                pais=pais,
            )
            conn.commit()
            if n_red > 0:
                print(f"   -> REDUCCION-CONTRATOS: {n_red} registro(s) guardados para {fecha_op} ({osom})")
        except Exception as e_red:
            try:
                conn.rollback()
            except Exception:
                pass
            print(f"   -> Aviso REDUCCION-CONTRATOS ({fecha_op} {osom}): {e_red}")

        ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        nombre_osom = MAPA_OSOM_NOMBRE.get(osom, osom)
        ejecutar_sql(
            cur,
            f"""
            INSERT INTO {tbl_arch} (
                fecha_operacion, codigo_osom, pais, nombre_osom, archivo_origen,
                timestamp_version, fecha_carga, fecha_publicacion_eor, hash_archivo
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(fecha_operacion, codigo_osom) DO UPDATE SET
                nombre_osom = excluded.nombre_osom,
                archivo_origen = excluded.archivo_origen,
                timestamp_version = excluded.timestamp_version,
                fecha_carga = excluded.fecha_carga,
                fecha_publicacion_eor = excluded.fecha_publicacion_eor,
                hash_archivo = excluded.hash_archivo
            """,
            (fecha_op, osom, pais, nombre_osom, nombre_excel, ts_publicacion_eor, ahora, ts_publicacion_eor, hash_actual),
        )

        conn.commit()
    except Exception as e_proc:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[ERROR PROCESANDO] {nombre_excel}: {e_proc}")
    finally:
        cur.close()


def procesar_carpeta(ruta_carpeta="."):
    conn = obtener_conexion()
    try:
        inicializar_bd(conn)

        archivos_zip = sorted([
            os.path.join(ruta_carpeta, f)
            for f in os.listdir(ruta_carpeta)
            if f.lower().endswith(".zip") and "PUB004" in f.upper()
        ])

        if not archivos_zip:
            print(f"[INFO] No se encontraron ZIPs PUB004 en {ruta_carpeta}")
            return

        for ruta_zip in archivos_zip:
            try:
                with zipfile.ZipFile(ruta_zip, "r") as zf:
                    xlsx_entries = [
                        info for info in zf.infolist()
                        if info.filename.lower().endswith(".xlsx") and not info.filename.startswith("__MACOSX")
                    ]
                    if not xlsx_entries:
                        print(f"[AVISO] El ZIP {os.path.basename(ruta_zip)} no contiene archivos .xlsx")
                        continue
                    for info in xlsx_entries:
                        nombre_interno = os.path.basename(info.filename)
                        ts_eor = obtener_timestamp_real_eor(info, nombre_interno)
                        contenido = zf.read(info.filename)
                        procesar_excel_en_memoria(conn, nombre_interno, contenido, ts_eor)
            except Exception as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                print(f"[ERROR] No se pudo procesar {ruta_zip}: {e}")
    finally:
        conn.close()


if __name__ == "__main__":
    procesar_carpeta(".")
