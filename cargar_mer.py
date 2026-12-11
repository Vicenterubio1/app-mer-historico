import os
import io
import re
import zipfile
import hashlib
import traceback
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

_BD_INICIALIZADA = set()
_RE_LIMPIA_NUM = re.compile(r"[^\d.\-]")


def limpiar_codigo(val):
    if val is None:
        return ""
    try:
        if pd.isna(val):
            return ""
    except Exception:
        pass
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "null", "<na>"):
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


def _leer_hoja_con_encabezado(xl, nombre_hoja, palabras_clave):
    """Lee una hoja una sola vez y aplica la fila de encabezado detectada."""
    df_raw = pd.read_excel(xl, sheet_name=nombre_hoja, header=None, engine="openpyxl")
    if df_raw.empty:
        return None
    hdr_idx = detectar_fila_encabezado(df_raw, palabras_clave)
    if hdr_idx is None:
        return None
    headers = [str(c).strip() for c in df_raw.iloc[hdr_idx].tolist()]
    df = df_raw.iloc[hdr_idx + 1 :].copy()
    df.columns = headers
    df.reset_index(drop=True, inplace=True)
    return df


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


def inicializar_bd(conn, forzar: bool = False):
    clave = ("pg", ESQUEMA_PG) if es_postgres(conn) else ("sqlite", "mer")
    if not forzar and clave in _BD_INICIALIZADA:
        return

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
        _BD_INICIALIZADA.add(clave)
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
    pks = [pk.lower() for pk in palabras_clave]
    limite = min(25, len(df_raw))
    for idx in range(limite):
        fila_txt = " ".join(str(x).strip().lower() for x in df_raw.iloc[idx].tolist() if pd.notna(x))
        if all(pk in fila_txt for pk in pks):
            return idx
    return None


def normalizar_hora(val):
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except Exception:
        pass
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
    if val is None:
        return np.nan
    try:
        if pd.isna(val):
            return np.nan
    except Exception:
        pass
    if isinstance(val, (int, float, np.number)):
        return float(val)
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "null", "-"):
        return np.nan
    s = _RE_LIMPIA_NUM.sub("", s)
    if not s or s in (".", "-"):
        return np.nan
    return pd.to_numeric(s, errors="coerce")


def _limpiar_serie_numerica(serie: pd.Series) -> pd.Series:
    """Limpia una columna numérica aprovechando pandas antes de caer a regex celda a celda."""
    if serie.empty:
        return pd.Series(dtype=float, index=serie.index)
    if pd.api.types.is_numeric_dtype(serie):
        return pd.to_numeric(serie, errors="coerce").astype(float)
    directa = pd.to_numeric(serie, errors="coerce")
    mask_falta = directa.isna() & serie.notna()
    if mask_falta.any():
        directa.loc[mask_falta] = serie.loc[mask_falta].map(_limpiar_numero_moneda)
    return directa.astype(float)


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

    df = _leer_hoja_con_encabezado(xl, hoja, ["nodo"])
    if df is None or df.empty:
        return pd.DataFrame()

    col_nodo = next((c for c in df.columns if "nodo" in c.lower()), None)
    if not col_nodo:
        return pd.DataFrame()

    cols_horas = {}
    for c in df.columns:
        h_norm = normalizar_hora(c)
        if h_norm is not None and c != col_nodo:
            cols_horas[c] = h_norm

    if len(cols_horas) >= 12:
        nodos_s = df[col_nodo].map(limpiar_codigo)
        mask_nodo = nodos_s.str.len().gt(0) & nodos_s.str[0].str.isdigit()
        df_sub = df.loc[mask_nodo].copy()
        if df_sub.empty:
            return pd.DataFrame()
        df_sub["_nodo"] = nodos_s.loc[mask_nodo].values
        melted = df_sub.melt(
            id_vars=["_nodo"],
            value_vars=list(cols_horas.keys()),
            var_name="_col_h",
            value_name="_raw_val",
        )
        melted["_val"] = _limpiar_serie_numerica(melted["_raw_val"])
        melted["_h"] = melted["_col_h"].map(cols_horas)
        melted = melted.dropna(subset=["_val", "_h"])
        if melted.empty:
            return pd.DataFrame()
        return pd.DataFrame({
            "fecha_operacion": fecha_op,
            "fecha_hora": fecha_op + " " + melted["_h"].astype(str) + ":00:00",
            "codigo_nodo": melted["_nodo"].astype(str),
            "precio_exante_usd": melted["_val"].astype(float),
        }).reset_index(drop=True)

    col_per = next((c for c in df.columns if "periodo" in c.lower() or "hora" in c.lower()), None)
    col_pre = _buscar_col_exante(df.columns)
    if not (col_per and col_pre):
        return pd.DataFrame()

    nodos_s = df[col_nodo].map(limpiar_codigo)
    horas_s = df[col_per].map(normalizar_hora)
    vals_s = _limpiar_serie_numerica(df[col_pre])
    mask = nodos_s.str.len().gt(0) & nodos_s.str[0].str.isdigit() & horas_s.notna() & vals_s.notna()
    if not mask.any():
        return pd.DataFrame()

    return pd.DataFrame({
        "fecha_operacion": fecha_op,
        "fecha_hora": fecha_op + " " + horas_s.loc[mask].astype(str) + ":00:00",
        "codigo_nodo": nodos_s.loc[mask].astype(str),
        "precio_exante_usd": vals_s.loc[mask].astype(float),
    }).reset_index(drop=True)


def parsear_hoja_tcp(xl, fecha_op, pais):
    hoja = next((h for h in xl.sheet_names if h.strip().upper() == "TCP" or "TCP" in h.upper()), None)
    if not hoja:
        return pd.DataFrame()

    df = _leer_hoja_con_encabezado(xl, hoja, ["periodo", "agente"])
    if df is None or df.empty:
        return pd.DataFrame()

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

    horas_s = df[c_per].map(normalizar_hora)
    ag_s = df[c_ag].map(limpiar_codigo)
    tipo_s = df[c_tipo_tr].fillna("").astype(str).str.strip().str.lower()
    mask = horas_s.notna() & ag_s.str.len().gt(0) & tipo_s.isin(["i", "r"])
    if not mask.any():
        return pd.DataFrame()

    sub = df.loc[mask]
    req_num = _limpiar_serie_numerica(sub[c_req]).fillna(0.0) if c_req else pd.Series(0.0, index=sub.index)
    dec_num = _limpiar_serie_numerica(sub[c_dec]).fillna(0.0) if c_dec else pd.Series(0.0, index=sub.index)
    pre_num = _limpiar_serie_numerica(sub[c_pre]).fillna(0.0) if c_pre else pd.Series(0.0, index=sub.index)
    pred_num = _limpiar_serie_numerica(sub[c_pred]).fillna(0.0) if c_pred else pd.Series(0.0, index=sub.index)

    return pd.DataFrame({
        "fecha_operacion": fecha_op,
        "fecha_hora": fecha_op + " " + horas_s.loc[mask].astype(str) + ":00:00",
        "pais": pais,
        "codigo_nodo": sub[c_nodo].map(limpiar_codigo).astype(str) if c_nodo else "",
        "codigo_agente": ag_s.loc[mask].astype(str),
        "punto_medida": sub[c_pm].fillna("").astype(str).str.strip() if c_pm else "",
        "codigo_contrato": sub[c_cont].fillna("").astype(str).str.strip() if c_cont else "",
        "tipo_contrato": sub[c_tipo_ct].fillna("").astype(str).str.strip() if c_tipo_ct else "",
        "tipo_oferta": sub[c_tipo_of].fillna("").astype(str).str.strip() if c_tipo_of else "",
        "agente_contraparte": sub[c_cp].fillna("").astype(str).str.strip() if c_cp else "",
        "punto_medida_contraparte": sub[c_pm_cp].fillna("").astype(str).str.strip() if c_pm_cp else "",
        "tipo_transaccion": tipo_s.loc[mask].values,
        "mw_requerida": req_num.values,
        "mw_declarada": dec_num.values,
        "precio_exante": pre_num.values,
        "mw_predespachados": pred_num.values,
    }).reset_index(drop=True)


def parsear_hoja_top(xl, fecha_op, pais):
    hoja = next((h for h in xl.sheet_names if h.strip().upper() == "TOP" or "TOP" in h.upper()), None)
    if not hoja:
        return pd.DataFrame()

    df = _leer_hoja_con_encabezado(xl, hoja, ["periodo", "agente"])
    if df is None or df.empty:
        return pd.DataFrame()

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

    horas_s = df[c_per].map(normalizar_hora)
    ag_s = df[c_ag].map(limpiar_codigo)
    tipo_s = df[c_tipo_tr].fillna("").astype(str).str.strip().str.lower()
    mask = horas_s.notna() & ag_s.str.len().gt(0) & tipo_s.isin(["i", "r"])
    if not mask.any():
        return pd.DataFrame()

    sub = df.loc[mask]
    req_num = _limpiar_serie_numerica(sub[c_req]).fillna(0.0) if c_req else pd.Series(0.0, index=sub.index)
    dec_num = _limpiar_serie_numerica(sub[c_dec]).fillna(0.0) if c_dec else pd.Series(0.0, index=sub.index)
    pre_num = _limpiar_serie_numerica(sub[c_pre]).fillna(0.0) if c_pre else pd.Series(0.0, index=sub.index)
    pred_num = _limpiar_serie_numerica(sub[c_pred]).fillna(0.0) if c_pred else pd.Series(0.0, index=sub.index)

    return pd.DataFrame({
        "fecha_operacion": fecha_op,
        "fecha_hora": fecha_op + " " + horas_s.loc[mask].astype(str) + ":00:00",
        "pais": pais,
        "codigo_nodo": sub[c_nodo].map(limpiar_codigo).astype(str) if c_nodo else "",
        "codigo_agente": ag_s.loc[mask].astype(str),
        "punto_medida": sub[c_pm].fillna("").astype(str).str.strip() if c_pm else "",
        "tipo_transaccion": tipo_s.loc[mask].values,
        "mw_requerida": req_num.values,
        "mw_declarada": dec_num.values,
        "precio_exante": pre_num.values,
        "mw_predespachados": pred_num.values,
    }).reset_index(drop=True)


def parsear_hoja_rtr(xl, fecha_op):
    hoja = next((h for h in xl.sheet_names if "RTR" in h.upper()), None)
    if not hoja:
        return pd.DataFrame()

    df = _leer_hoja_con_encabezado(xl, hoja, ["periodo"])
    if df is None or df.empty:
        return pd.DataFrame()

    c_per = next((c for c in df.columns if "periodo" in c.lower() or "hora" in c.lower()), None)
    c_bi = next((c for c in df.columns if "bus_i" in c.lower() or "bus i" in c.lower() or "desde" in c.lower()), None)
    c_bj = next((c for c in df.columns if "bus_j" in c.lower() or "bus j" in c.lower() or "hasta" in c.lower()), None)
    c_ckt = next((c for c in df.columns if "ckt" in c.lower() or "circuito" in c.lower()), None)
    c_fmer = next((c for c in df.columns if "flujo" in c.lower() and "mer" in c.lower()), None)
    c_pmer = next((c for c in df.columns if "perdida" in c.lower() or "pérdida" in c.lower()), None)
    c_fnac = next((c for c in df.columns if "nacional" in c.lower()), None)

    if not (c_per and c_fmer):
        return pd.DataFrame()

    horas_s = df[c_per].map(normalizar_hora)
    fmer_num = _limpiar_serie_numerica(df[c_fmer])
    mask = horas_s.notna() & fmer_num.notna()
    if not mask.any():
        return pd.DataFrame()

    sub = df.loc[mask]
    pmer_num = _limpiar_serie_numerica(sub[c_pmer]).fillna(0.0) if c_pmer else pd.Series(0.0, index=sub.index)
    fnac_num = _limpiar_serie_numerica(sub[c_fnac]).fillna(0.0) if c_fnac else pd.Series(0.0, index=sub.index)

    return pd.DataFrame({
        "fecha_operacion": fecha_op,
        "fecha_hora": fecha_op + " " + horas_s.loc[mask].astype(str) + ":00:00",
        "bus_i": sub[c_bi].map(limpiar_codigo).astype(str) if c_bi else "",
        "bus_j": sub[c_bj].map(limpiar_codigo).astype(str) if c_bj else "",
        "ckt": sub[c_ckt].fillna("").astype(str).str.strip() if c_ckt else "",
        "flujo_mer_mw": fmer_num.loc[mask].astype(float).values,
        "perdidas_mer_mw": pmer_num.values,
        "flujo_nacional_mw": fnac_num.values,
    }).reset_index(drop=True)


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
    return insertar_lote(conn, tabla_obj, cols, filas, page_size=2000)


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
                print(f"   -> REDUCCION-CONTRATOS: {n_red} registro(s) guardados para {fecha_op} ({osom})", flush=True)
    except Exception as e_red:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"   -> Aviso REDUCCION-CONTRATOS ({fecha_op} {osom}): {e_red}", flush=True)


def _registrar_archivo_cargado(conn, cur, tbl_arch, fecha_op, osom, pais, nombre_excel, ts_publicacion_eor, hash_actual):
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    nombre_osom = MAPA_OSOM_NOMBRE.get(osom, osom)
    params = (fecha_op, osom, pais, nombre_osom, nombre_excel, ts_publicacion_eor, ahora, ts_publicacion_eor, hash_actual)
    try:
        ejecutar_sql(
            cur,
            f"""
            INSERT INTO {tbl_arch} (
                fecha_operacion, codigo_osom, pais, nombre_osom, archivo_origen,
                timestamp_version, fecha_carga, fecha_publicacion_eor, hash_archivo
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(hash_archivo) DO UPDATE SET
                fecha_operacion = excluded.fecha_operacion,
                codigo_osom = excluded.codigo_osom,
                pais = excluded.pais,
                nombre_osom = excluded.nombre_osom,
                archivo_origen = excluded.archivo_origen,
                timestamp_version = excluded.timestamp_version,
                fecha_carga = excluded.fecha_carga,
                fecha_publicacion_eor = excluded.fecha_publicacion_eor
            """,
            params,
        )
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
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
            params,
        )


def procesar_excel_en_memoria(conn, nombre_excel, contenido_bytes, ts_publicacion_eor):
    fecha_op, osom, pais = extraer_metadatos_nombre(nombre_excel)
    if not fecha_op or not osom:
        print(f"[IGNORADO] Nombre no reconocido: {nombre_excel}", flush=True)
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
                    SELECT
                        COUNT(*),
                        COALESCE(SUM(CASE WHEN COALESCE(TRIM(tipo_oferta), '') != '' AND COALESCE(TRIM(punto_medida_contraparte), '') != '' THEN 1 ELSE 0 END), 0)
                    FROM {tbl_tcp}
                    WHERE fecha_operacion = ? AND pais = ?
                    """,
                    (fecha_op, pais),
                )
                cnt_tcp, cnt_cols = cur.fetchone()
                tiene_tcp = (cnt_tcp or 0) > 0
                tiene_cols = tiene_tcp and ((cnt_cols or 0) > 0)

                if tiene_tcp and tiene_cols:
                    try:
                        tbl_red = _tabla_calificada(conn, "fact_reduccion_contratos")
                        ejecutar_sql(
                            cur,
                            f"SELECT COUNT(*) FROM {tbl_red} WHERE fecha_operacion = ? AND codigo_osom = ?",
                            (fecha_op, osom),
                        )
                        if (cur.fetchone()[0] or 0) > 0:
                            print(f"[SKIP] {nombre_excel} (idéntico al ya cargado; vigente: {arch_prev})", flush=True)
                            return
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass

                    xl_chk = pd.ExcelFile(io.BytesIO(contenido_bytes), engine="openpyxl")
                    _asegurar_reduccion_cargada(conn, cur, xl_chk, fecha_op, osom, pais)
                    conn.commit()
                    print(f"[SKIP] {nombre_excel} (idéntico al ya cargado; vigente: {arch_prev})", flush=True)
                    return

                xl = pd.ExcelFile(io.BytesIO(contenido_bytes), engine="openpyxl")
                df_tcp_pre = parsear_hoja_tcp(xl, fecha_op, pais)
                print(f"[UPDATE - Puntos Medida / Tipo Oferta] Completando columnas en {fecha_op} {pais} ({osom})...", flush=True)
            elif ts_prev and ts_publicacion_eor and ts_publicacion_eor < ts_prev:
                print(
                    f"[SKIP - Versión antigua] {nombre_excel} ({ts_publicacion_eor}) es anterior a {arch_prev} ({ts_prev})",
                    flush=True,
                )
                return
            else:
                print(
                    f"[UPDATE] Actualizando {fecha_op} {pais} ({osom}) con versión más reciente ({ts_publicacion_eor})...",
                    flush=True,
                )
        else:
            print(f"[NUEVO] Cargando {fecha_op} {pais} ({osom}) - Publicación EOR: {ts_publicacion_eor}", flush=True)

        if xl is None:
            xl = pd.ExcelFile(io.BytesIO(contenido_bytes), engine="openpyxl")

        print(f"   -> Hojas detectadas en {nombre_excel}: {xl.sheet_names}", flush=True)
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
        print(f"   -> Filas guardadas: PEX={n_pex}, TCP={n_tcp}, TOP={n_top}, RTR={n_rtr}", flush=True)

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
                print(f"   -> REDUCCION-CONTRATOS: {n_red} registro(s) guardados para {fecha_op} ({osom})", flush=True)
        except Exception as e_red:
            try:
                conn.rollback()
            except Exception:
                pass
            print(f"   -> Aviso REDUCCION-CONTRATOS ({fecha_op} {osom}): {e_red}", flush=True)

        _registrar_archivo_cargado(
            conn, cur, tbl_arch, fecha_op, osom, pais, nombre_excel, ts_publicacion_eor, hash_actual
        )
        conn.commit()
    except Exception as e_proc:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[ERROR PROCESANDO] {nombre_excel}: {e_proc}", flush=True)
        print(traceback.format_exc(), flush=True)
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
