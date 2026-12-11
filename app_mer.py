import streamlit as st
import pandas as pd
import os
import io
import hmac
import hashlib
import tempfile
import contextlib
import traceback
import calendar
import zipfile
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

try:
    from psycopg2.extras import execute_values
except Exception:
    execute_values = None

from db_mer import (
    obtener_conexion,
    ejecutar_consulta_df,
    ejecutar_sql,
    es_postgres,
    ESQUEMA_PG,
)
from cargar_mer import (
    inicializar_bd,
    obtener_timestamp_real_eor,
    procesar_excel_en_memoria,
)
from ofertas_mer import (
    asegurar_tabla_ofertas,
    cargar_ofertas_excel,
    obtener_mapa_precios_ofertas,
)
from potencia_mer import (
    TARIFA_POTENCIA_6GPANAM,
    asegurar_tablas_potencia,
    calcular_potencia_mensual_bd,
)
from consultar_mer import (
    exportar_reporte_mer,
    construir_df_balance_horario,
    construir_df_tcp_agente_contraparte,
    construir_df_top_agente_hora,
    construir_df_mensual_cnd,
    generar_pdf_reporte_cnd,
    obtener_diccionario_agentes,
    formatear_fecha_corta_es,
    PREFIJO_PAIS,
)
from reporte_compra_venta_pdf import generar_pdf_informe_compra_venta
from reporte_anual_cnd_pdf import (
    construir_df_anual_mer,
    generar_pdf_transacciones_anuales_mer,
)
from reporte_diario_agente_pdf import (
    construir_datos_diarios_agente,
    generar_pdf_diario_agente_cnd,
)
import reporte_mensual_agente_pdf as _rep_mensual_mod
import reporte_mensual_todos_agentes_pdf as _rep_todos_mod
from declaraciones_contratos import (
    evaluar_semaforo_declaracion,
    parsear_archivo_declaracion,
    validar_declaracion_contratos,
    guardar_declaracion_agente,
    obtener_envios_fecha,
    obtener_detalle_consolidado_fecha,
    generar_excel_consolidado_eor,
    generar_xml_consolidado_eor,
    ZONA_HN,
)
from catalogo_oficial_mer import DIRECTORIO_AGENTES_MER

construir_datos_mensuales_agente = _rep_mensual_mod.construir_datos_mensuales_agente
generar_pdf_mensual_agente_cnd = _rep_mensual_mod.generar_pdf_mensual_agente_cnd
construir_datos_mensuales_todos_agentes = _rep_todos_mod.construir_datos_mensuales_todos_agentes
generar_pdf_mensual_todos_agentes_cnd = _rep_todos_mod.generar_pdf_mensual_todos_agentes_cnd

st.set_page_config(page_title="Gestión Histórica MER", page_icon="⚡", layout="wide")

MAX_BYTES_DECL = 10 * 1024 * 1024  # 10 MB para declaraciones (.xlsx, .xlsm, .xml)
MAX_BYTES_ZIP = 25 * 1024 * 1024   # 25 MB por archivo ZIP en ingesta
MAX_UNZIP_BYTES = 150 * 1024 * 1024  # 150 MB límite total descomprimido por ZIP
MAX_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 60

TARIFA_POTENCIA_6GPANAM_USD_MW_MES = TARIFA_POTENCIA_6GPANAM

CLAVES_SESION_LIMPIABLES = [
    "pdf_diario_ag_bytes",
    "pdf_diario_ag_nombre",
    "pdf_mensual_ag_bytes",
    "pdf_mensual_ag_nombre",
    "pdf_todos_ag_bytes",
    "pdf_todos_ag_nombre",
    "pdf_cnd_bytes",
    "pdf_cnd_nombre",
    "pdf_anual_bytes",
    "pdf_anual_nombre",
    "pdf_cv_bytes",
    "pdf_cv_nombre",
    "xlsx_bytes",
    "xlsx_nombre",
    "ultimo_log_ingesta",
    "ultimo_error_ingesta",
]


def limpiar_estado_sesion_usuario():
    for clave in CLAVES_SESION_LIMPIABLES:
        st.session_state.pop(clave, None)


def limpiar_codigo(val):
    if pd.isna(val):
        return ""
    s = str(val).strip()
    if s.endswith(".0"):
        s = s[:-2]
    return s


def limpiar_texto_catalogo(val):
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "none", "null", "<na>"):
        return ""
    return s


def asegurar_esquema(conn):
    """Garantiza que PostgreSQL apunte al esquema configurado (mer) en cada conexión."""
    if es_postgres(conn):
        if hasattr(conn, "asegurar_search_path"):
            conn.asegurar_search_path()
            return
        cur_sp = conn.cursor()
        try:
            cur_sp.execute(f"SET search_path TO {ESQUEMA_PG}, public")
            conn.commit()
        finally:
            cur_sp.close()


def _cerrar_conexion_segura(conn):
    if conn is None:
        return
    try:
        conn.rollback()
    except Exception:
        pass
    try:
        conn.close()
    except Exception:
        pass


def limpiar_descarga(clave_bytes, clave_nombre):
    """Elimina de session_state el archivo generado una vez que el usuario hace clic en Descargar."""
    st.session_state.pop(clave_bytes, None)
    st.session_state.pop(clave_nombre, None)


def leer_y_borrar_temporal(ruta_archivo):
    """Lee bytes de un archivo temporal y lo elimina de forma segura."""
    if not ruta_archivo or not os.path.exists(ruta_archivo):
        return None
    try:
        with open(ruta_archivo, "rb") as f:
            return f.read()
    finally:
        try:
            os.remove(ruta_archivo)
        except Exception:
            pass


def validar_zip_seguro(raw_zip_bytes):
    """Verifica que el ZIP no contenga rutas de escape (Zip Slip) ni expansión excesiva (Zip Bomb)."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip_bytes), "r") as zf:
            total_uncompressed = 0
            for info in zf.infolist():
                nombre_norm = os.path.normpath(info.filename)
                if nombre_norm.startswith("..") or os.path.isabs(nombre_norm) or ".." in nombre_norm.split(os.sep):
                    return False, "Ruta inválida o sospechosa dentro del archivo ZIP."
                total_uncompressed += max(0, int(info.file_size))
                if total_uncompressed > MAX_UNZIP_BYTES:
                    return False, "El contenido descomprimido del ZIP excede el límite permitido."
        return True, ""
    except zipfile.BadZipFile:
        return False, "El archivo no es un ZIP válido."
    except Exception:
        return False, "No se pudo validar la integridad del archivo ZIP."


def asegurar_tabla_potencia_manual(conn):
    """Crea o migra a DOUBLE PRECISION la tabla de ajustes manuales de Cargo por Potencia."""
    try:
        conn.rollback()
    except Exception:
        pass
    tbl_pot = f"{ESQUEMA_PG}.config_potencia_mensual_agente" if es_postgres(conn) else "config_potencia_mensual_agente"
    cur = conn.cursor()
    try:
        ejecutar_sql(
            cur,
            f"""
            CREATE TABLE IF NOT EXISTS {tbl_pot} (
                anio INTEGER NOT NULL,
                mes INTEGER NOT NULL,
                codigo_agente TEXT NOT NULL,
                punto_medida TEXT NOT NULL,
                monto_potencia_usd DOUBLE PRECISION,
                mw_base DOUBLE PRECISION,
                horas_disponibles DOUBLE PRECISION,
                actualizado_en TEXT,
                PRIMARY KEY (anio, mes, codigo_agente, punto_medida)
            )
            """,
        )
        if es_postgres(conn):
            ejecutar_sql(
                cur,
                f"""
                ALTER TABLE {tbl_pot}
                ALTER COLUMN monto_potencia_usd TYPE DOUBLE PRECISION,
                ALTER COLUMN mw_base TYPE DOUBLE PRECISION,
                ALTER COLUMN horas_disponibles TYPE DOUBLE PRECISION
                """,
            )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        cur.close()


def obtener_potencia_manual_agente(conn, anio, mes, codigo_agente):
    """Devuelve {punto_medida: {'monto_potencia_usd': ..., 'mw_base': ..., 'horas_disponibles': ...}}."""
    tbl_pot = f"{ESQUEMA_PG}.config_potencia_mensual_agente" if es_postgres(conn) else "config_potencia_mensual_agente"
    ag_cod = limpiar_texto_catalogo(codigo_agente).upper()
    if not ag_cod:
        return {}
    try:
        df = ejecutar_consulta_df(
            f"""
            SELECT UPPER(TRIM(punto_medida)) AS punto_medida,
                   monto_potencia_usd,
                   mw_base,
                   horas_disponibles
            FROM {tbl_pot}
            WHERE anio = ? AND mes = ? AND UPPER(TRIM(codigo_agente)) = ?
            """,
            conn,
            params=[int(anio), int(mes), ag_cod],
        )
    except Exception:
        try:
            conn.rollback()
            asegurar_tabla_potencia_manual(conn)
            df = ejecutar_consulta_df(
                f"""
                SELECT UPPER(TRIM(punto_medida)) AS punto_medida,
                       monto_potencia_usd,
                       mw_base,
                       horas_disponibles
                FROM {tbl_pot}
                WHERE anio = ? AND mes = ? AND UPPER(TRIM(codigo_agente)) = ?
                """,
                conn,
                params=[int(anio), int(mes), ag_cod],
            )
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            return {}

    res = {}
    if not df.empty:
        for _, r in df.iterrows():
            pto = limpiar_texto_catalogo(r.get("punto_medida")).upper()
            if not pto:
                continue
            m_val = r.get("monto_potencia_usd")
            res[pto] = {
                "monto_potencia_usd": round(float(m_val), 2) if m_val is not None and not pd.isna(m_val) else None,
                "mw_base": float(r.get("mw_base")) if r.get("mw_base") is not None and not pd.isna(r.get("mw_base")) else None,
                "horas_disponibles": float(r.get("horas_disponibles")) if r.get("horas_disponibles") is not None and not pd.isna(r.get("horas_disponibles")) else None,
            }
    return res


@st.cache_data(ttl=600, show_spinner=False)
def cargar_potencia_manual_cache(anio, mes, codigo_agente):
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        return obtener_potencia_manual_agente(c, int(anio), int(mes), codigo_agente)
    except Exception:
        return {}
    finally:
        _cerrar_conexion_segura(c)


def guardar_potencia_manual_agente(
    conn,
    anio,
    mes,
    codigo_agente,
    punto_medida,
    monto_potencia_usd=None,
    mw_base=None,
    horas_disponibles=None,
):
    """Guarda o actualiza en BD el monto manual de potencia; si es None o <= 0 elimina el override."""
    asegurar_tabla_potencia_manual(conn)
    tbl_pot = f"{ESQUEMA_PG}.config_potencia_mensual_agente" if es_postgres(conn) else "config_potencia_mensual_agente"
    ag_cod = limpiar_texto_catalogo(codigo_agente).upper()
    pto = limpiar_texto_catalogo(punto_medida).upper()
    if not ag_cod or not pto:
        return

    cur = conn.cursor()
    try:
        if monto_potencia_usd is None or float(monto_potencia_usd) <= 0.0:
            ejecutar_sql(
                cur,
                f"""
                DELETE FROM {tbl_pot}
                WHERE anio = ? AND mes = ? AND UPPER(TRIM(codigo_agente)) = ? AND UPPER(TRIM(punto_medida)) = ?
                """,
                (int(anio), int(mes), ag_cod, pto),
            )
        else:
            ahora_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ejecutar_sql(
                cur,
                f"""
                INSERT INTO {tbl_pot} (
                    anio, mes, codigo_agente, punto_medida,
                    monto_potencia_usd, mw_base, horas_disponibles, actualizado_en
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (anio, mes, codigo_agente, punto_medida) DO UPDATE SET
                    monto_potencia_usd = excluded.monto_potencia_usd,
                    mw_base = excluded.mw_base,
                    horas_disponibles = excluded.horas_disponibles,
                    actualizado_en = excluded.actualizado_en
                """,
                (
                    int(anio),
                    int(mes),
                    ag_cod,
                    pto,
                    round(float(monto_potencia_usd), 2),
                    float(mw_base) if mw_base is not None else None,
                    float(horas_disponibles) if horas_disponibles is not None else None,
                    ahora_str,
                ),
            )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        cur.close()


def _llamar_pdf_mensual_agente_seguro(
    conn,
    anio,
    mes,
    codigo_agente,
    ruta_logo,
    elaborado_por,
    mw_base_1,
    horas_disp_1,
    pto_1,
    mw_base_2,
    horas_disp_2,
    pto_2,
    monto_manual_1=None,
    monto_manual_2=None,
):
    m1 = round(float(monto_manual_1), 2) if monto_manual_1 is not None and float(monto_manual_1) > 0.0 else None
    m2 = round(float(monto_manual_2), 2) if monto_manual_2 is not None and float(monto_manual_2) > 0.0 else None
    return generar_pdf_mensual_agente_cnd(
        conn=conn,
        anio=anio,
        mes=mes,
        codigo_agente=codigo_agente,
        ruta_logo=ruta_logo,
        elaborado_por=elaborado_por,
        mw_base_3183_012=float(mw_base_1),
        horas_disp_3183_012=float(horas_disp_1),
        punto_medida_3183_012=pto_1,
        monto_manual_3183_012=m1,
        mw_base_3310_006=float(mw_base_2),
        horas_disp_3310_006=float(horas_disp_2),
        punto_medida_3310_006=pto_2,
        monto_manual_3310_006=m2,
    )


def _llamar_pdf_mensual_todos_seguro(
    conn,
    anio,
    mes,
    agentes,
    ruta_logo,
    elaborado_por,
    mw_base_1,
    horas_disp_1,
    pto_1,
    mw_base_2,
    horas_disp_2,
    pto_2,
    monto_manual_1=None,
    monto_manual_2=None,
):
    m1 = round(float(monto_manual_1), 2) if monto_manual_1 is not None and float(monto_manual_1) > 0.0 else None
    m2 = round(float(monto_manual_2), 2) if monto_manual_2 is not None and float(monto_manual_2) > 0.0 else None
    return generar_pdf_mensual_todos_agentes_cnd(
        conn=conn,
        anio=anio,
        mes=mes,
        agentes=agentes,
        ruta_logo=ruta_logo,
        elaborado_por=elaborado_por,
        mw_base_3183_012=float(mw_base_1),
        horas_disp_3183_012=float(horas_disp_1),
        punto_medida_3183_012=pto_1,
        monto_manual_3183_012=m1,
        mw_base_3310_006=float(mw_base_2),
        horas_disp_3310_006=float(horas_disp_2),
        punto_medida_3310_006=pto_2,
        monto_manual_3310_006=m2,
    )


def _formato_preview_3dec_mwh(df_prev, col_etiqueta):
    return {
        col: ("{:,.3f}" if "(MWh)" in col or "[MWh]" in col else "{:,.2f}")
        for col in df_prev.columns
        if col != col_etiqueta
    }


def _fmt_mw_unidad(val):
    return f"{int(round(val)):,} MW" if abs(val - round(val)) < 1e-9 else f"{val:,.5f} MW"


def _fmt_tarifa_unidad(val):
    return f"{int(round(val)):,} US$/MW" if abs(val - round(val)) < 1e-9 else f"{val:,.2f} US$/MW"


def _fmt_usd_unidad(val):
    return f"US$ {round(float(val), 2):,.2f}"


def _construir_filas_cargo_potencia_6gpanam(
    columnas,
    col_etiqueta,
    mw_base_1,
    horas_disponibles_1,
    punto_medida_1,
    mw_base_2,
    horas_disponibles_2,
    punto_medida_2,
    horas_totales_mes,
    prefijo_agente=None,
    monto_manual_1=None,
    monto_manual_2=None,
):
    horas_tot = max(float(horas_totales_mes or 1.0), 1.0)
    valor_unitario = TARIFA_POTENCIA_6GPANAM_USD_MW_MES

    candidatos_mwh = []
    candidatos_precio = []
    candidatos_total = []

    for col in columnas:
        if col == col_etiqueta:
            continue
        if prefijo_agente and not col.startswith(prefijo_agente):
            continue
        col_low = col.lower()
        if "6gpanam" in col_low or not prefijo_agente:
            if "[mwh]" in col_low or "(mwh)" in col_low:
                candidatos_mwh.append(col)
            elif "[us$/mwh]" in col_low or "(us$/mwh)" in col_low or "us$/mwh" in col_low:
                candidatos_precio.append(col)
            elif "[total us$]" in col_low or "(total us$)" in col_low or "total us$" in col_low:
                candidatos_total.append(col)

    if not candidatos_mwh:
        candidatos_mwh = [c for c in columnas if c != col_etiqueta and ("[mwh]" in c.lower() or "(mwh)" in c.lower())]
    if not candidatos_precio:
        candidatos_precio = [c for c in columnas if c != col_etiqueta and ("us$/mwh" in c.lower())]
    if not candidatos_total:
        candidatos_total = [c for c in columnas if c != col_etiqueta and ("total us$" in c.lower())]

    configs = [
        (mw_base_1, horas_disponibles_1, punto_medida_1, monto_manual_1),
        (mw_base_2, horas_disponibles_2, punto_medida_2, monto_manual_2),
    ]

    filas = []
    for idx_cfg, (mw_b, h_d, pto, m_man) in enumerate(configs):
        if m_man is not None and float(m_man) > 0.0:
            total_usd = round(float(m_man), 2)
            potencia_a_pagar = (total_usd / valor_unitario) if valor_unitario > 0 else 0.0
        else:
            horas_disp = max(0.0, min(float(h_d or 0.0), horas_tot))
            potencia_a_pagar = float(mw_b or 0.0) * (horas_disp / horas_tot)
            total_usd = round(potencia_a_pagar * valor_unitario, 2)

        fila = {col: "" for col in columnas}
        pto_clean = limpiar_texto_catalogo(pto).upper()
        fila[col_etiqueta] = f"Cargo por Potencia {pto_clean}" if pto_clean else "Cargo por Potencia"

        idx_col_match = None
        if pto_clean:
            for i_c, c_m in enumerate(candidatos_mwh):
                if pto_clean in c_m.upper():
                    idx_col_match = i_c
                    break
        if idx_col_match is None:
            idx_col_match = idx_cfg if idx_cfg < len(candidatos_mwh) else (0 if candidatos_mwh else None)

        if idx_col_match is not None:
            if idx_col_match < len(candidatos_mwh):
                fila[candidatos_mwh[idx_col_match]] = _fmt_mw_unidad(potencia_a_pagar)
            if idx_col_match < len(candidatos_precio):
                fila[candidatos_precio[idx_col_match]] = _fmt_tarifa_unidad(valor_unitario)
            if idx_col_match < len(candidatos_total):
                fila[candidatos_total[idx_col_match]] = _fmt_usd_unidad(total_usd)

        filas.append(fila)

    return filas


@st.cache_data(ttl=600, show_spinner=False)
def cargar_horas_potencia_bd_cache(anio, mes, pto_1, mw_1, pto_2, mw_2):
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        r1 = calcular_potencia_mensual_bd(c, int(anio), int(mes), pto_1, mw_base_default=float(mw_1))
        r2 = calcular_potencia_mensual_bd(c, int(anio), int(mes), pto_2, mw_base_default=float(mw_2))
        if isinstance(r1, dict):
            r1["_error"] = None
        if isinstance(r2, dict):
            r2["_error"] = None
        return r1, r2
    except Exception:
        horas_tot = float(calendar.monthrange(int(anio), int(mes))[1] * 24)
        err_msg = "No fue posible calcular horas automáticamente desde la base de datos."
        return (
            {
                "horas_efectivas": 0.0,
                "horas_totales": horas_tot,
                "fuente_principal": "SIN_DATOS",
                "mw_pagar": 0.0,
                "total_usd": 0.0,
                "_error": err_msg,
            },
            {
                "horas_efectivas": 0.0,
                "horas_totales": horas_tot,
                "fuente_principal": "SIN_DATOS",
                "mw_pagar": 0.0,
                "total_usd": 0.0,
                "_error": err_msg,
            },
        )
    finally:
        _cerrar_conexion_segura(c)


def _sincronizar_horas_input(clave_widget, horas_bd):
    val_bd = round(float(horas_bd or 0.0), 4)
    if clave_widget not in st.session_state:
        st.session_state[clave_widget] = val_bd


def _obtener_precios_contratos_desde_ofertas(conn, fecha_inicio=None, fecha_fin=None):
    try:
        asegurar_esquema(conn)
        por_fh, por_h = obtener_mapa_precios_ofertas(conn, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin)
    except Exception:
        try:
            conn.rollback()
            asegurar_esquema(conn)
        except Exception:
            pass
        return {}

    agrup = {}
    if por_fh:
        for (nodo, _f, _h), pr in por_fh.items():
            agrup.setdefault(nodo, []).append(float(pr))
    elif por_h:
        for (nodo, _h), pr in por_h.items():
            agrup.setdefault(nodo, []).append(float(pr))

    precios_dict = {}
    for nodo, vals in agrup.items():
        if vals:
            prom = sum(vals) / len(vals)
            for tipo in ("r", "i"):
                precios_dict[(tipo, "6GPANAM", nodo)] = prom
                precios_dict[(tipo, nodo)] = prom
    return precios_dict


def _cruzar_precios_en_datos(datos, precios_of):
    if not precios_of or not isinstance(datos, dict):
        return datos
    for lista_key in ("compras_cont", "ventas_cont"):
        for item in datos.get(lista_key, []):
            tipo = str(item.get("tipo_transaccion") or ("r" if lista_key == "compras_cont" else "i")).strip().lower()
            cp = str(item.get("contraparte") or "").strip().upper()
            punto = str(item.get("punto") or "").strip().upper()
            pr = precios_of.get((tipo, cp, punto))
            if pr is None:
                pr = precios_of.get((tipo, punto))
            if pr is not None:
                item["precio_usd_mwh"] = float(pr)
                if "montos" in item and isinstance(item["montos"], dict):
                    for clave_k, mwh_v in item.get("valores", {}).items():
                        item["montos"][clave_k] = float(mwh_v or 0.0) * float(pr)
    return datos


@st.cache_data(ttl=1800, show_spinner=False)
def obtener_plantilla_base_cache(fecha_decl_iso):
    return generar_excel_consolidado_eor(
        df_detalle=pd.DataFrame(),
        fecha_operacion=fecha_decl_iso,
        ruta_plantilla="HON20261129.xlsm",
    )


@st.cache_data(ttl=300, show_spinner=False)
def construir_libro_catalogo_cache():
    c_xl_cat = obtener_conexion()
    try:
        asegurar_esquema(c_xl_cat)
        buffer_cat = io.BytesIO()
        with pd.ExcelWriter(buffer_cat, engine="openpyxl") as writer:
            df_n_xl = ejecutar_consulta_df("SELECT * FROM dim_catalogo_nodos ORDER BY codigo_nodo", c_xl_cat)
            for col_n in ("nombre_nodo", "subestacion", "nivel_kv"):
                if col_n in df_n_xl.columns:
                    df_n_xl[col_n] = df_n_xl[col_n].apply(limpiar_texto_catalogo)
            df_n_xl.to_excel(writer, sheet_name="Nodos", index=False)

            df_a_xl = ejecutar_consulta_df("SELECT * FROM dim_catalogo_agentes ORDER BY pais, codigo_agente", c_xl_cat)
            for col_a in ("nombre_agente", "tipo_agente"):
                if col_a in df_a_xl.columns:
                    df_a_xl[col_a] = df_a_xl[col_a].apply(limpiar_texto_catalogo)
            df_a_xl.to_excel(writer, sheet_name="Agentes", index=False)
        return buffer_cat.getvalue()
    finally:
        _cerrar_conexion_segura(c_xl_cat)


# ==========================================
# CONTROL DE ACCESO PERSONALIZADO (st.secrets)
# ==========================================
def obtener_secreto(nombre_clave):
    try:
        if nombre_clave in st.secrets:
            return str(st.secrets[nombre_clave]).strip()
    except Exception:
        pass
    return os.environ.get(nombre_clave, "").strip()


def obtener_usuarios_configurados():
    try:
        if "usuarios" in st.secrets:
            return dict(st.secrets["usuarios"])
    except Exception:
        pass
    return {}


def verificar_clave(clave_ingresada, clave_almacenada):
    """Verifica contraseña en texto plano o formato hash ('pbkdf2_sha256$iter$salt$hex' o 'sha256$salt$hex')."""
    if not clave_almacenada or clave_ingresada is None:
        return False
    almacenada = str(clave_almacenada).strip()
    ingresada = str(clave_ingresada)

    if almacenada.startswith("pbkdf2_sha256$"):
        try:
            _, iter_s, salt, digest_hex = almacenada.split("$", 3)
            dk = hashlib.pbkdf2_hmac(
                "sha256",
                ingresada.encode("utf-8"),
                salt.encode("utf-8"),
                int(iter_s),
            )
            return hmac.compare_digest(dk.hex(), digest_hex)
        except Exception:
            return False

    if almacenada.startswith("sha256$"):
        try:
            _, salt, digest_hex = almacenada.split("$", 2)
            calc = hashlib.sha256((salt + ingresada).encode("utf-8")).hexdigest()
            return hmac.compare_digest(calc, digest_hex)
        except Exception:
            return False

    return hmac.compare_digest(ingresada, almacenada)


if "usuario_activo" not in st.session_state:
    st.session_state["usuario_activo"] = None
if "login_failed_attempts" not in st.session_state:
    st.session_state["login_failed_attempts"] = 0
if "login_lock_until" not in st.session_state:
    st.session_state["login_lock_until"] = 0.0


def pantalla_login():
    usuarios_cfg = obtener_usuarios_configurados()
    clave_admin_legacy = obtener_secreto("ADMIN_PASSWORD")
    clave_visitante_legacy = obtener_secreto("VISITOR_PASSWORD")

    if not usuarios_cfg and not clave_admin_legacy and not clave_visitante_legacy:
        limpiar_estado_sesion_usuario()
        st.session_state["usuario_activo"] = {
            "usuario": "local",
            "nombre": "Administrador Local",
            "rol": "admin",
            "agente": "",
        }
        return True

    if st.session_state["usuario_activo"] is not None:
        return True

    st.markdown("<br>", unsafe_allow_html=True)
    col_izq, col_centro, col_der = st.columns([1, 1.4, 1])
    with col_centro:
        st.title("⚡ Sistema Histórico MER")
        st.caption("Mercado Eléctrico Regional · Acceso Personalizado")

        ahora_ts = time.time()
        bloqueado_hasta = float(st.session_state.get("login_lock_until", 0.0))
        esta_bloqueado = ahora_ts < bloqueado_hasta
        if esta_bloqueado:
            restante = int(bloqueado_hasta - ahora_ts) + 1
            st.warning(f"Demasiados intentos fallidos. Espera {restante} segundos antes de intentar nuevamente.")

        with st.form("form_login_personal", clear_on_submit=True):
            usr_in = st.text_input("Usuario:", placeholder="Ej. vicente").strip().lower()
            pwd_in = st.text_input("Contraseña:", type="password", placeholder="Ingresa tu contraseña...")
            ingresar = st.form_submit_button(
                "🔓 Ingresar al Sistema",
                type="primary",
                width="stretch",
                disabled=esta_bloqueado,
            )

            if ingresar and not esta_bloqueado:
                autenticado = False
                perfil_usuario = None

                if usr_in and usr_in in usuarios_cfg:
                    datos_u = usuarios_cfg[usr_in]
                    pwd_real = str(datos_u.get("password", "")).strip()
                    if verificar_clave(pwd_in, pwd_real):
                        rol_u = str(datos_u.get("rol", "visitante")).strip().lower()
                        if rol_u not in ("admin", "visitante", "agente"):
                            rol_u = "visitante"
                        ag_u = str(datos_u.get("agente", datos_u.get("codigo_agente", ""))).strip().upper()
                        perfil_usuario = {
                            "usuario": usr_in,
                            "nombre": str(datos_u.get("nombre", usr_in)).strip(),
                            "rol": rol_u,
                            "agente": ag_u,
                        }
                        autenticado = True
                elif not usr_in and verificar_clave(pwd_in, clave_admin_legacy):
                    perfil_usuario = {
                        "usuario": "admin",
                        "nombre": "Administrador",
                        "rol": "admin",
                        "agente": "",
                    }
                    autenticado = True
                elif not usr_in and verificar_clave(pwd_in, clave_visitante_legacy):
                    perfil_usuario = {
                        "usuario": "visitante",
                        "nombre": "Usuario Consulta",
                        "rol": "visitante",
                        "agente": "",
                    }
                    autenticado = True

                if autenticado and perfil_usuario:
                    st.session_state["login_failed_attempts"] = 0
                    st.session_state["login_lock_until"] = 0.0
                    limpiar_estado_sesion_usuario()
                    st.session_state["usuario_activo"] = perfil_usuario
                    st.rerun()
                else:
                    fallos = int(st.session_state.get("login_failed_attempts", 0)) + 1
                    st.session_state["login_failed_attempts"] = fallos
                    if fallos >= MAX_LOGIN_ATTEMPTS:
                        st.session_state["login_lock_until"] = time.time() + LOGIN_LOCKOUT_SECONDS
                        st.session_state["login_failed_attempts"] = 0
                        st.error("Se superó el límite de intentos. Acceso pausado temporalmente.")
                    else:
                        st.error("Usuario o contraseña incorrectos. Verifica tus credenciales.")
    return False


if not pantalla_login():
    st.stop()

usuario_actual = st.session_state["usuario_activo"]
es_admin = usuario_actual["rol"] == "admin"
es_agente = usuario_actual["rol"] == "agente"


# ==========================================
# FUNCIONES DE CATÁLOGO MAESTRO E INICIALIZACIÓN
# ==========================================
def inicializar_y_sincronizar_catalogo(conn):
    t_cat0 = time.perf_counter()
    asegurar_esquema(conn)
    asegurar_tabla_ofertas(conn)
    asegurar_tablas_potencia(conn)
    asegurar_tabla_potencia_manual(conn)
    cur = conn.cursor()
    try:
        if es_postgres(conn):
            cur.execute("SET LOCAL statement_timeout = '15s'")

        print("[CAT] 1. Creando tablas catálogo...", flush=True)
        ejecutar_sql(
            cur,
            """
            CREATE TABLE IF NOT EXISTS dim_catalogo_nodos (
                codigo_nodo TEXT PRIMARY KEY,
                pais TEXT,
                nombre_nodo TEXT DEFAULT '',
                subestacion TEXT DEFAULT '',
                nivel_kv TEXT DEFAULT ''
            )
            """,
        )
        ejecutar_sql(
            cur,
            """
            CREATE TABLE IF NOT EXISTS dim_catalogo_agentes (
                codigo_agente TEXT PRIMARY KEY,
                pais TEXT,
                nombre_agente TEXT DEFAULT '',
                tipo_agente TEXT DEFAULT ''
            )
            """,
        )
        ejecutar_sql(
            cur,
            """
            CREATE TABLE IF NOT EXISTS dim_agentes_nacionales (
                codigo_agente TEXT PRIMARY KEY,
                nombre_agente TEXT,
                activo INTEGER DEFAULT 1
            )
            """,
        )
        ejecutar_sql(
            cur,
            """
            CREATE TABLE IF NOT EXISTS dim_contratos_firmes (
                codigo_contrato_firme TEXT PRIMARY KEY,
                agente_autorizado TEXT NOT NULL,
                agente_contraparte TEXT DEFAULT '',
                descripcion TEXT DEFAULT '',
                activo INTEGER DEFAULT 1
            )
            """,
        )
        print(f"[CAT] 1. OK ({time.perf_counter() - t_cat0:.2f}s)", flush=True)

        t_s = time.perf_counter()
        print("[CAT] 2. Limpiando textos nulos...", flush=True)
        ejecutar_sql(
            cur,
            """
            UPDATE dim_catalogo_agentes
            SET nombre_agente = ''
            WHERE LOWER(TRIM(COALESCE(nombre_agente, ''))) IN ('nan', 'none', 'null', '<na>')
            """,
        )
        ejecutar_sql(
            cur,
            """
            UPDATE dim_catalogo_agentes
            SET tipo_agente = ''
            WHERE LOWER(TRIM(COALESCE(tipo_agente, ''))) IN ('nan', 'none', 'null', '<na>')
            """,
        )
        ejecutar_sql(
            cur,
            """
            UPDATE dim_catalogo_nodos
            SET nombre_nodo = ''
            WHERE LOWER(TRIM(COALESCE(nombre_nodo, ''))) IN ('nan', 'none', 'null', '<na>')
            """,
        )
        print(f"[CAT] 2. OK ({time.perf_counter() - t_s:.2f}s)", flush=True)

        t_s = time.perf_counter()
        print("[CAT] 3. Sincronizando nodos desde fact_precios_exante...", flush=True)
        ejecutar_sql(
            cur,
            """
            INSERT INTO dim_catalogo_nodos (codigo_nodo, pais)
            SELECT DISTINCT
                TRIM(codigo_nodo) AS cod,
                CASE SUBSTR(TRIM(codigo_nodo), 1, 1)
                    WHEN '1' THEN 'GT' WHEN '2' THEN 'SV' WHEN '3' THEN 'HN'
                    WHEN '4' THEN 'NI' WHEN '5' THEN 'CR' WHEN '6' THEN 'PA'
                    ELSE 'OTRO'
                END AS pais
            FROM fact_precios_exante
            WHERE codigo_nodo IS NOT NULL AND TRIM(codigo_nodo) != ''
            ON CONFLICT (codigo_nodo) DO NOTHING
            """,
        )
        print(f"[CAT] 3. OK ({time.perf_counter() - t_s:.2f}s)", flush=True)

        t_s = time.perf_counter()
        print("[CAT] 4. Sincronizando agentes desde fact_oportunidad_top y fact_contratos_tcp...", flush=True)
        ejecutar_sql(
            cur,
            """
            INSERT INTO dim_catalogo_agentes (codigo_agente, pais)
            SELECT DISTINCT cod, pais FROM (
                SELECT TRIM(codigo_agente) AS cod, pais
                FROM fact_oportunidad_top
                WHERE codigo_agente IS NOT NULL AND TRIM(codigo_agente) != ''
                UNION
                SELECT TRIM(codigo_agente) AS cod, pais
                FROM fact_contratos_tcp
                WHERE codigo_agente IS NOT NULL AND TRIM(codigo_agente) != ''
                UNION
                SELECT TRIM(agente_contraparte) AS cod,
                       CASE SUBSTR(TRIM(agente_contraparte), 1, 1)
                           WHEN '1' THEN 'GT' WHEN '2' THEN 'SV' WHEN '3' THEN 'HN'
                           WHEN '4' THEN 'NI' WHEN '5' THEN 'CR' WHEN '6' THEN 'PA'
                           ELSE 'OTRO'
                       END AS pais
                FROM fact_contratos_tcp
                WHERE agente_contraparte IS NOT NULL AND TRIM(agente_contraparte) != ''
            ) sub
            WHERE cod != ''
            ON CONFLICT (codigo_agente) DO NOTHING
            """,
        )
        print(f"[CAT] 4. OK ({time.perf_counter() - t_s:.2f}s)", flush=True)

        t_s = time.perf_counter()
        print("[CAT] 5. Upsert directorio oficial MER...", flush=True)
        filas_dir = []
        for cod_reg, (razon_social, actividad) in DIRECTORIO_AGENTES_MER.items():
            cod_clean = limpiar_codigo(cod_reg)
            if cod_clean:
                pais_reg = PREFIJO_PAIS.get(cod_clean[0], "OTRO")
                filas_dir.append((cod_clean, pais_reg, razon_social.strip(), actividad.strip()))

        if filas_dir:
            if es_postgres(conn) and execute_values is not None:
                execute_values(
                    cur,
                    f"""
                    INSERT INTO {ESQUEMA_PG}.dim_catalogo_agentes (codigo_agente, pais, nombre_agente, tipo_agente)
                    VALUES %s
                    ON CONFLICT (codigo_agente) DO UPDATE SET
                        pais = COALESCE(NULLIF({ESQUEMA_PG}.dim_catalogo_agentes.pais, ''), EXCLUDED.pais),
                        nombre_agente = CASE
                            WHEN LOWER(TRIM(COALESCE({ESQUEMA_PG}.dim_catalogo_agentes.nombre_agente, ''))) IN ('', 'nan', 'none', 'null', '<na>')
                            THEN EXCLUDED.nombre_agente
                            ELSE {ESQUEMA_PG}.dim_catalogo_agentes.nombre_agente
                        END,
                        tipo_agente = CASE
                            WHEN LOWER(TRIM(COALESCE({ESQUEMA_PG}.dim_catalogo_agentes.tipo_agente, ''))) IN ('', 'nan', 'none', 'null', '<na>')
                            THEN EXCLUDED.tipo_agente
                            ELSE {ESQUEMA_PG}.dim_catalogo_agentes.tipo_agente
                        END
                    """,
                    filas_dir,
                    page_size=500,
                )
            else:
                cur.executemany(
                    """
                    INSERT INTO dim_catalogo_agentes (codigo_agente, pais, nombre_agente, tipo_agente)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT (codigo_agente) DO UPDATE SET
                        pais = COALESCE(NULLIF(dim_catalogo_agentes.pais, ''), excluded.pais),
                        nombre_agente = CASE
                            WHEN LOWER(TRIM(COALESCE(dim_catalogo_agentes.nombre_agente, ''))) IN ('', 'nan', 'none', 'null', '<na>')
                            THEN excluded.nombre_agente
                            ELSE dim_catalogo_agentes.nombre_agente
                        END,
                        tipo_agente = CASE
                            WHEN LOWER(TRIM(COALESCE(dim_catalogo_agentes.tipo_agente, ''))) IN ('', 'nan', 'none', 'null', '<na>')
                            THEN excluded.tipo_agente
                            ELSE dim_catalogo_agentes.tipo_agente
                        END
                    """,
                    filas_dir,
                )
        print(f"[CAT] 5. OK ({time.perf_counter() - t_s:.2f}s)", flush=True)

        t_s = time.perf_counter()
        print("[CAT] 6. Sincronizando dim_agentes_nacionales y commit...", flush=True)
        ejecutar_sql(
            cur,
            """
            INSERT INTO dim_agentes_nacionales (codigo_agente, nombre_agente, activo)
            SELECT UPPER(TRIM(codigo_agente)), TRIM(COALESCE(nombre_agente, '')), 1
            FROM dim_catalogo_agentes
            WHERE UPPER(TRIM(COALESCE(pais, ''))) = 'HN'
               OR UPPER(TRIM(codigo_agente)) LIKE '3%'
            ON CONFLICT (codigo_agente) DO UPDATE SET
                nombre_agente = CASE
                    WHEN TRIM(COALESCE(dim_agentes_nacionales.nombre_agente, '')) = ''
                         AND TRIM(COALESCE(excluded.nombre_agente, '')) != ''
                    THEN excluded.nombre_agente
                    ELSE dim_agentes_nacionales.nombre_agente
                END
            """,
        )

        conn.commit()
        print(f"[CAT] 6. OK ({time.perf_counter() - t_s:.2f}s) | TOTAL: {time.perf_counter() - t_cat0:.2f}s", flush=True)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        cur.close()


@st.cache_resource
def preparar_entorno_bd():
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        inicializar_bd(c)
        inicializar_y_sincronizar_catalogo(c)
        return es_postgres(c)
    finally:
        _cerrar_conexion_segura(c)


# ==========================================
# CONSULTAS CACHEADAS
# ==========================================
@st.cache_data(ttl=300, show_spinner=False)
def cargar_metadatos_fechas():
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        rango_df = ejecutar_consulta_df(
            "SELECT MIN(fecha_operacion) AS min_f, MAX(fecha_operacion) AS max_f FROM dim_archivos_cargados",
            c,
        )
        tiene = pd.notna(rango_df["min_f"][0])
        if not tiene:
            return False, None, None, []
        fechas = ejecutar_consulta_df(
            "SELECT DISTINCT fecha_operacion FROM dim_archivos_cargados ORDER BY fecha_operacion DESC",
            c,
        )["fecha_operacion"].tolist()
        return True, str(rango_df["min_f"][0])[:10], str(rango_df["max_f"][0])[:10], fechas
    except Exception:
        return False, None, None, []
    finally:
        _cerrar_conexion_segura(c)


@st.cache_data(ttl=300, show_spinner=False)
def cargar_mapa_etiquetas_nodos():
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        df_cat = ejecutar_consulta_df("SELECT codigo_nodo, pais, nombre_nodo FROM dim_catalogo_nodos", c)
        mapa = {}
        for _, r in df_cat.iterrows():
            cod = limpiar_codigo(r["codigo_nodo"])
            nom = limpiar_texto_catalogo(r["nombre_nodo"])
            pais = limpiar_texto_catalogo(r["pais"])
            mapa[cod] = f"{cod} - {nom} ({pais})" if nom else f"{cod} ({pais})"
        return mapa
    except Exception:
        return {}
    finally:
        _cerrar_conexion_segura(c)


@st.cache_data(ttl=300, show_spinner=False)
def cargar_diccionario_agentes_cache():
    mapa = {
        limpiar_codigo(cod): limpiar_texto_catalogo(nom)
        for cod, (nom, _) in DIRECTORIO_AGENTES_MER.items()
    }
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        mapa_bd = obtener_diccionario_agentes(c)
        for cod, nom in mapa_bd.items():
            nom_clean = limpiar_texto_catalogo(nom)
            if nom_clean:
                mapa[limpiar_codigo(cod)] = nom_clean
        return mapa
    except Exception:
        return mapa
    finally:
        _cerrar_conexion_segura(c)


@st.cache_data(ttl=300, show_spinner=False)
def cargar_datos_indicadores_y_precios(f_ini, f_fin, pais_cod):
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        mapa_nodos = cargar_mapa_etiquetas_nodos()
        es_pg = es_postgres(c)

        expr_hora = (
            "LPAD(EXTRACT(HOUR FROM fecha_hora::timestamp)::text, 2, '0')"
            if es_pg
            else "strftime('%H', fecha_hora)"
        )
        expr_fecha = (
            "TO_CHAR(fecha_hora::timestamp, 'YYYY-MM-DD')"
            if es_pg
            else "date(fecha_hora)"
        )

        df_pex = ejecutar_consulta_df(
            f"""
            SELECT fecha_operacion AS fecha,
                   {expr_hora} AS hora,
                   codigo_nodo AS nodo_raw,
                   precio_exante_usd AS precio_usd
            FROM fact_precios_exante
            WHERE fecha_operacion BETWEEN ? AND ?
            """,
            c,
            params=[f_ini, f_fin],
        )

        if not df_pex.empty:
            df_pex = df_pex.rename(columns={
                "fecha": "Fecha",
                "hora": "Hora",
                "nodo_raw": "Nodo_Raw",
                "precio_usd": "Precio_USD",
            })
            df_pex["Nodo"] = df_pex["Nodo_Raw"].apply(limpiar_codigo)
            df_pex["Pais"] = df_pex["Nodo"].str[0].map(PREFIJO_PAIS).fillna("OTRO")
            if pais_cod:
                df_pex = df_pex[df_pex["Pais"] == pais_cod]
            df_pex["Etiqueta_Nodo"] = df_pex["Nodo"].map(mapa_nodos).fillna(df_pex["Nodo"])

        params_filtro = [f_ini, f_fin]
        cond_pais = ""
        if pais_cod:
            cond_pais = " AND pais = ?"
            params_filtro.append(pais_cod)

        df_top_res = ejecutar_consulta_df(
            f"""
            SELECT LOWER(TRIM(tipo_transaccion)) AS tipo,
                   SUM(mw_declarada) AS declarada,
                   SUM(mw_predespachados) AS predespachada
            FROM fact_oportunidad_top
            WHERE {expr_fecha} BETWEEN ? AND ? {cond_pais}
            GROUP BY LOWER(TRIM(tipo_transaccion))
            """,
            c,
            params=params_filtro,
        )

        df_flex_res = ejecutar_consulta_df(
            f"""
            SELECT SUM(ABS(mw_predespachados)) AS mwh
            FROM fact_contratos_tcp
            WHERE {expr_fecha} BETWEEN ? AND ? {cond_pais}
              AND UPPER(TRIM(COALESCE(tipo_contrato, ''))) = 'CNFFF'
              AND LOWER(TRIM(COALESCE(tipo_oferta, ''))) = 'o.i. flexibilidad'
              AND ABS(COALESCE(mw_predespachados, 0)) > 1e-9
            """,
            c,
            params=params_filtro,
        )
        flex_ventas_kpi = (
            float(df_flex_res["mwh"].iloc[0] or 0.0)
            if not df_flex_res.empty and pd.notna(df_flex_res["mwh"].iloc[0])
            else 0.0
        )
        if flex_ventas_kpi > 0:
            if not df_top_res.empty and "i" in df_top_res["tipo"].values:
                df_top_res.loc[df_top_res["tipo"] == "i", "predespachada"] += flex_ventas_kpi
            else:
                df_top_res = pd.concat(
                    [df_top_res, pd.DataFrame([{"tipo": "i", "declarada": 0.0, "predespachada": flex_ventas_kpi}])],
                    ignore_index=True,
                )

        df_tcp_res = ejecutar_consulta_df(
            f"""
            SELECT LOWER(TRIM(tipo_transaccion)) AS tipo,
                   SUM(mw_declarada) AS declarada,
                   SUM(mw_predespachados) AS predespachada
            FROM fact_contratos_tcp
            WHERE {expr_fecha} BETWEEN ? AND ? {cond_pais}
              AND NOT (
                  LOWER(TRIM(tipo_transaccion)) = 'i'
                  AND UPPER(TRIM(COALESCE(tipo_contrato, ''))) = 'CNFFF'
                  AND LOWER(TRIM(COALESCE(tipo_oferta, ''))) = 'o.i. flexibilidad'
                  AND ABS(COALESCE(mw_predespachados, 0)) > 1e-9
              )
            GROUP BY LOWER(TRIM(tipo_transaccion))
            """,
            c,
            params=params_filtro,
        )
        return df_pex, df_top_res, df_tcp_res, None
    except Exception:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), "No fue posible consultar los indicadores del periodo seleccionado."
    finally:
        _cerrar_conexion_segura(c)


@st.cache_data(ttl=300, show_spinner=False)
def cargar_pares_tcp():
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        return ejecutar_consulta_df(
            """
            SELECT DISTINCT TRIM(codigo_agente) AS agente_nac,
                            TRIM(agente_contraparte) AS contraparte
            FROM fact_contratos_tcp
            WHERE TRIM(codigo_agente) != '' AND TRIM(agente_contraparte) != ''
            ORDER BY agente_nac, contraparte
            """,
            c,
        )
    except Exception:
        return pd.DataFrame()
    finally:
        _cerrar_conexion_segura(c)


@st.cache_data(ttl=300, show_spinner=False)
def cargar_agentes_nacionales_activos():
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        df = ejecutar_consulta_df(
            """
            SELECT DISTINCT TRIM(codigo_agente) AS agente_nac FROM fact_contratos_tcp WHERE TRIM(codigo_agente) != ''
            UNION
            SELECT DISTINCT TRIM(codigo_agente) AS agente_nac FROM fact_oportunidad_top WHERE TRIM(codigo_agente) != ''
            ORDER BY agente_nac
            """,
            c,
        )
        return df["agente_nac"].tolist() if not df.empty else []
    except Exception:
        return []
    finally:
        _cerrar_conexion_segura(c)


@st.cache_data(ttl=300, show_spinner=False)
def cargar_datos_diarios_agente_cache(fecha_op, ag_cod):
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        precios_of = _obtener_precios_contratos_desde_ofertas(c, fecha_inicio=fecha_op, fecha_fin=fecha_op)
        datos = construir_datos_diarios_agente(c, fecha_op, ag_cod, precios_contratos=precios_of)
        return _cruzar_precios_en_datos(datos, precios_of)
    finally:
        _cerrar_conexion_segura(c)


@st.cache_data(ttl=300, show_spinner=False)
def cargar_datos_mensuales_agente_cache(anio_op, mes_op, ag_cod):
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        datos = construir_datos_mensuales_agente(c, int(anio_op), int(mes_op), ag_cod)
        precios_of = _obtener_precios_contratos_desde_ofertas(c)
        return _cruzar_precios_en_datos(datos, precios_of)
    finally:
        _cerrar_conexion_segura(c)


@st.cache_data(ttl=300, show_spinner=False)
def cargar_datos_mensuales_todos_agentes_cache(anio_op, mes_op, agentes_tuple, pais_pref):
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        return construir_datos_mensuales_todos_agentes(
            c, int(anio_op), int(mes_op), agentes=list(agentes_tuple) if agentes_tuple else None, pais_prefijo=pais_pref
        )
    finally:
        _cerrar_conexion_segura(c)


@st.cache_data(ttl=300, show_spinner=False)
def cargar_df_mensual_cnd_cache(anio_cnd, mes_num_cnd, ag_nac_sel, cp_sel, tipo_tr_cnd):
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        return construir_df_mensual_cnd(c, int(anio_cnd), int(mes_num_cnd), ag_nac_sel, cp_sel, tipo_tr_cnd)
    finally:
        _cerrar_conexion_segura(c)


@st.cache_data(ttl=300, show_spinner=False)
def cargar_df_anual_mer_cache(anio_sel, pais_cod, mes_hasta):
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        return construir_df_anual_mer(c, int(anio_sel), pais_cod, mes_hasta=int(mes_hasta))
    finally:
        _cerrar_conexion_segura(c)


@st.cache_data(ttl=300, show_spinner=False)
def cargar_tablas_horarias_cache(f_ini, f_fin, pais_cod):
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        df_bal = construir_df_balance_horario(c, f_ini, f_fin, pais_cod)
        df_tcp_ag = construir_df_tcp_agente_contraparte(c, f_ini, f_fin, pais_cod)
        df_top_ag = construir_df_top_agente_hora(c, f_ini, f_fin, pais_cod)
        return df_bal, df_tcp_ag, df_top_ag
    finally:
        _cerrar_conexion_segura(c)


@st.cache_data(ttl=300, show_spinner=False)
def cargar_auditoria_cache():
    c = obtener_conexion()
    try:
        asegurar_esquema(c)
        agg_paises = "STRING_AGG(pais, ', ' ORDER BY pais)" if es_postgres(c) else "GROUP_CONCAT(pais, ', ')"
        df_resumen = ejecutar_consulta_df(
            f"""
            SELECT fecha_operacion AS fecha_operativa,
                   COUNT(*) AS paises_cargados,
                   {agg_paises} AS lista_paises,
                   MAX(fecha_carga) AS ultima_actualizacion
            FROM dim_archivos_cargados
            GROUP BY fecha_operacion
            ORDER BY fecha_operacion DESC
            """,
            c,
        ).rename(columns={
            "fecha_operativa": "Fecha_Operativa",
            "paises_cargados": "Paises_Cargados",
            "lista_paises": "Lista_Paises",
            "ultima_actualizacion": "Ultima_Actualizacion",
        })

        df_detalle = ejecutar_consulta_df(
            """
            SELECT fecha_operacion AS fecha, codigo_osom AS oso, pais AS pais,
                   archivo_origen AS archivo_vigente, fecha_publicacion_eor AS publicacion_eor,
                   fecha_carga AS fecha_ingesta
            FROM dim_archivos_cargados
            ORDER BY fecha_operacion DESC, codigo_osom
            """,
            c,
        ).rename(columns={
            "fecha": "Fecha",
            "oso": "OSO",
            "pais": "Pais",
            "archivo_vigente": "Archivo_Vigente",
            "publicacion_eor": "Publicacion_EOR",
            "fecha_ingesta": "Fecha_Ingesta",
        })
        return df_resumen, df_detalle
    except Exception:
        return pd.DataFrame(), pd.DataFrame()
    finally:
        _cerrar_conexion_segura(c)


def renderizar_modulo_declaraciones_contratos(mapa_agentes_dict):
    if es_admin:
        st.subheader("🚦 Declaración de Contratos Regionales (Agentes → EOR)")
        st.caption(
            "Recepción diaria de contratos para integrar en la plantilla y archivo XML del EOR. "
            "Regla de horario (Hora Honduras): declaraciones para **mañana** habilitadas hasta las **09:00 AM**; "
            "declaraciones para **después de mañana** habilitadas sin restricción."
        )
def dias_del_mes(fecha_operacion) -> int:
    """Devuelve los días reales del mes (30 en noviembre, 31 en meses de 31 días, etc.)."""
    anio = int(fecha_operacion.year)
    mes = int(fecha_operacion.month)
    return calendar.monthrange(anio, mes)[1]


def calcular_pago_potencia_hora(
    contrato: str,
    mw_predespachados: float,
    hay_reduccion: bool,
    fecha_operacion,
    tarifa_potencia: float = 8.78,
) -> float:
    """
    Calcula el pago por potencia horario (US$) para Copán o Prados.
    - Con reducción: usa MW Predespachados.
    - Sin reducción: usa 30 MW para Copán y 20 MW para Prados.
    """
    dias_mes = dias_del_mes(fecha_operacion)
    mw_pred = float(mw_predespachados or 0.0)

    if hay_reduccion:
        mw_calculo = mw_pred
    else:
        st.subheader("📤 Carga de Declaración de Contratos Regionales")
        st.caption(
            "Sube tu archivo de declaración de contratos (`.xlsm`, `.xlsx` o `.xml`). "
            "Horario de recepción (Hora Honduras): para **mañana** hasta las **09:00 AM**; "
            "para fechas **posteriores a mañana** sin restricción."
        )

    def _fmt_ag_decl(cod):
        nom = limpiar_texto_catalogo(mapa_agentes_dict.get(limpiar_codigo(cod), ""))
        return f"{cod} - {nom}" if nom else cod

    fecha_defecto = datetime.now(ZONA_HN).date() + timedelta(days=1)
    lista_agentes_hn = sorted([c for c in DIRECTORIO_AGENTES_MER.keys() if str(c).startswith("3")])
    lista_todos_ag = sorted(list(DIRECTORIO_AGENTES_MER.keys()))
    opciones_ag_decl = lista_agentes_hn if lista_agentes_hn else lista_todos_ag

    col_f, col_ag, col_plantilla = st.columns([1.0, 1.8, 1.2])
    with col_f:
        fecha_decl_sel = st.date_input(
            "Fecha Operativa a Declarar:",
            value=fecha_defecto,
            key="decl_fecha_op",
        )
    with col_ag:
        if es_admin:
            idx_def = opciones_ag_decl.index("3DENEE") if "3DENEE" in opciones_ag_decl else 0
            agente_decl_sel = st.selectbox(
                "Agente Nacional Declarante:",
                options=opciones_ag_decl,
                index=idx_def,
                format_func=_fmt_ag_decl,
                key="decl_agente_sel",
            )
        else:
            ag_asignado = limpiar_codigo(usuario_actual.get("agente", "")).upper()
            if not ag_asignado or not ag_asignado.startswith("3"):
                st.error(
                    "Tu usuario no tiene un código de agente nacional válido asignado (debe iniciar con '3'). "
                    "Contacta al administrador."
                )
                return
            agente_decl_sel = ag_asignado
            st.text_input(
                "Agente Nacional Autorizado:",
                value=_fmt_ag_decl(agente_decl_sel),
                disabled=True,
                key="decl_agente_fijo",
            )

    fecha_decl_iso = fecha_decl_sel.strftime("%Y-%m-%d")

    with col_plantilla:
        st.markdown("<br>", unsafe_allow_html=True)
        plantilla_vacia_bytes = obtener_plantilla_base_cache(fecha_decl_iso)
        st.download_button(
            label="📥 Plantilla Base Excel (.xlsx)",
            data=plantilla_vacia_bytes,
            file_name=f"Plantilla_Contratos_EOR_{fecha_decl_iso.replace('-', '')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
            key="dl_plantilla_vacia_decl",
        )

    semaforo = evaluar_semaforo_declaracion(fecha_decl_iso)
    if semaforo["color"] == "VERDE":
        st.success(f"**{semaforo['estado_texto']}** — {semaforo['detalle']}")
    else:
        st.error(f"**{semaforo['estado_texto']}** — {semaforo['detalle']}")

    permitir_envio = bool(semaforo["habilitado"])
    uso_excepcional_admin = False
    if not permitir_envio and es_admin:
        uso_excepcional_admin = st.checkbox(
            "🔓 Habilitar carga administrativa excepcional (fuera de horario/ventana)",
            value=False,
            key="decl_override_admin",
        )
        permitir_envio = bool(uso_excepcional_admin)

    if "uploader_decl_key" not in st.session_state:
        st.session_state["uploader_decl_key"] = 0

    archivo_decl = st.file_uploader(
        "Subir archivo de declaración de contratos (.xlsm, .xlsx o .xml) — máx. 10 MB:",
        type=["xlsm", "xlsx", "xml"],
        disabled=not permitir_envio,
        key=f"decl_uploader_{st.session_state['uploader_decl_key']}",
    )

    if archivo_decl is not None:
        raw_bytes = archivo_decl.getvalue()
        if len(raw_bytes) > MAX_BYTES_DECL:
            st.error("⛔ El archivo supera el límite máximo permitido de 10 MB.")
            st.stop()

        c_val = obtener_conexion()
        try:
            asegurar_esquema(c_val)
            meta_p, regs_p, hall_p = parsear_archivo_declaracion(raw_bytes, archivo_decl.name)
            regs_limpios, df_hallazgos, bloqueado = validar_declaracion_contratos(
                meta=meta_p,
                registros=regs_p,
                fecha_operacion_esperada=fecha_decl_iso,
                codigo_agente_autorizado=agente_decl_sel,
                es_admin=bool(es_admin),
                conn=c_val,
                hallazgos_previos=hall_p,
            )
        finally:
            _cerrar_conexion_segura(c_val)

        n_err = int((df_hallazgos["severidad"] == "ERROR").sum()) if not df_hallazgos.empty else 0
        n_adv = int((df_hallazgos["severidad"] == "ADVERTENCIA").sum()) if not df_hallazgos.empty else 0

        m1, m2, m3 = st.columns(3)
        m1.metric("Filas de contrato detectadas", len(regs_limpios))
        m2.metric("Errores bloqueantes", n_err)
        m3.metric("Advertencias", n_adv)

        if not df_hallazgos.empty:
            st.markdown("**Resultado de Validación del Archivo:**")
            st.dataframe(df_hallazgos, width="stretch", hide_index=True)

        if regs_limpios:
            with st.expander("👁️ Vista previa de tus registros detectados", expanded=False):
                st.dataframe(pd.DataFrame(regs_limpios), width="stretch", hide_index=True)

        if bloqueado:
            st.error("⛔ El archivo contiene **ERRORES bloqueantes** (o filas/contratos de otro agente). Corrígelos y vuelve a subirlo.")
        else:
            if n_adv == 0:
                st.success("✅ Validación exitosa sin errores ni advertencias.")
            confirmar_adv = True
            if n_adv > 0:
                confirmar_adv = st.checkbox(
                    "Confirmo que revisé las advertencias y deseo registrar esta declaración.",
                    value=False,
                    key="decl_conf_adv",
                )

            if st.button(
                "💾 Enviar y Registrar Declaración",
                type="primary",
                disabled=not (permitir_envio and confirmar_adv),
                key="btn_guardar_decl",
            ):
                usuario_traza = usuario_actual.get("usuario", "usuario")
                if es_admin and uso_excepcional_admin and not semaforo["habilitado"]:
                    usuario_traza = f"{usuario_traza} [EXCEPCIONAL]"

                c_save = obtener_conexion()
                try:
                    asegurar_esquema(c_save)
                    id_nv = guardar_declaracion_agente(
                        conn=c_save,
                        fecha_operacion=fecha_decl_iso,
                        codigo_agente=agente_decl_sel,
                        usuario_envio=usuario_traza,
                        rol_envio=usuario_actual.get("rol", "agente"),
                        nombre_archivo=archivo_decl.name,
                        meta=meta_p,
                        registros_limpios=regs_limpios,
                        total_errores=n_err,
                        total_advertencias=n_adv,
                    )
                finally:
                    _cerrar_conexion_segura(c_save)

                st.session_state["uploader_decl_key"] += 1
                st.success(
                    f"✅ Declaración **#{id_nv}** registrada como **VIGENTE** para `{agente_decl_sel}` "
                    f"(Fecha operativa: `{fecha_decl_iso}`)."
                )
                st.rerun()

    st.divider()
    st.markdown(
        f"### 📋 {'Historial de Declaraciones Recibidas' if es_admin else 'Mis Envíos Registrados'} ({fecha_decl_iso})"
    )
    c_hist = obtener_conexion()
    try:
        asegurar_esquema(c_hist)
        df_envios = obtener_envios_fecha(c_hist, fecha_decl_iso, None if es_admin else agente_decl_sel)
        df_cons = obtener_detalle_consolidado_fecha(c_hist, fecha_decl_iso) if es_admin else pd.DataFrame()
    finally:
        _cerrar_conexion_segura(c_hist)

    if not df_envios.empty:
        if not es_admin:
            cols_agente_vista = [
                c for c in [
                    "id_envio",
                    "fecha_operacion",
                    "codigo_agente",
                    "nombre_archivo",
                    "estado_vigencia",
                    "total_filas",
                    "total_advertencias",
                    "enviado_en",
                ]
                if c in df_envios.columns
            ]
            st.dataframe(df_envios[cols_agente_vista], width="stretch", hide_index=True)
        clave = (contrato or "").strip().upper()
        if "COPAN" in clave:
            mw_calculo = 30.0
        elif "PRADOS" in clave:
            mw_calculo = 20.0
        else:
            st.dataframe(df_envios, width="stretch", hide_index=True)
    else:
        st.info(f"Aún no hay declaraciones registradas para `{fecha_decl_iso}`.")

    if es_admin:
        st.divider()
        st.markdown(f"### 🧩 Integración Consolidada para EOR (`{fecha_decl_iso}`)")
        st.caption(
            "Incluye únicamente la **última declaración vigente** de cada agente para esta fecha operativa."
        )

        if df_cons.empty:
            st.info("No hay declaraciones vigentes para consolidar en esta fecha.")
        else:
            agentes_incluidos = sorted(df_cons["codigo_agente"].unique().tolist())
            st.success(
                f"**{len(agentes_incluidos)} agente(s)** integrados ({', '.join(agentes_incluidos)}) · "
                f"**{len(df_cons)} fila(s)** vigentes listas para el EOR."
            )
            st.dataframe(df_cons, width="stretch", hide_index=True)

            col_ex1, col_ex2 = st.columns(2)
            with col_ex1:
                xlsx_cons_bytes = generar_excel_consolidado_eor(
                    df_detalle=df_cons,
                    fecha_operacion=fecha_decl_iso,
                    ruta_plantilla="HON20261129.xlsm",
                )
                st.download_button(
                    label="📊 Descargar Plantilla Excel Integrada (.xlsx)",
                    data=xlsx_cons_bytes,
                    file_name=f"HON{fecha_decl_iso.replace('-', '')}_integrada.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    type="primary",
                    width="stretch",
                    key="dl_decl_xlsx_eor",
                )
            with col_ex2:
                xml_cons_bytes = generar_xml_consolidado_eor(
                    df_detalle=df_cons,
                    fecha_operacion=fecha_decl_iso,
                    operador="ENEE-HN",
                )
                st.download_button(
                    label=f"📄 Descargar XML EOR (HON{fecha_decl_iso.replace('-', '')}con.xml)",
                    data=xml_cons_bytes,
                    file_name=f"HON{fecha_decl_iso.replace('-', '')}con.xml",
                    mime="application/xml",
                    type="primary",
                    width="stretch",
                    key="dl_decl_xml_eor",
                )


usa_pg = preparar_entorno_bd()

if "uploader_zip_key" not in st.session_state:
    st.session_state["uploader_zip_key"] = 0

if "uploader_ofertas_key" not in st.session_state:
    st.session_state["uploader_ofertas_key"] = 0

# ==========================================
# ENCABEZADO Y BARRA LATERAL
# ==========================================
if es_agente:
    st.title("⚡ Portal de Declaración de Contratos MER")
    st.caption("Carga y validación de contratos regionales para integración con el Operador de Mercado")
else:
    st.title("⚡ Sistema Histórico del Mercado Eléctrico Regional (MER)")
    st.caption("Ingesta de Predespachos (PUB004), Declaración de Contratos EOR, Catálogo y Reportería Horaria / CND")

if es_admin:
    rol_badge = "Administrador"
elif es_agente:
    rol_badge = f"Agente ({usuario_actual.get('agente') or 'Autorizado'})"
else:
    rol_badge = "Consulta"

st.sidebar.markdown(f"### 👋 Hola, **{usuario_actual['nombre']}**")
st.sidebar.caption(f"Usuario: `{usuario_actual['usuario']}` · Rol: **{rol_badge}**")

if st.sidebar.button("🚪 Cerrar sesión", width="stretch"):
    limpiar_estado_sesion_usuario()
    st.session_state["usuario_activo"] = None
    st.rerun()

mapa_agentes_global = cargar_diccionario_agentes_cache()

if es_agente:
    renderizar_modulo_declaraciones_contratos(mapa_agentes_global)
    st.stop()

st.sidebar.divider()

if usa_pg:
    st.sidebar.success(f"☁️ Conectado a Supabase (Esquema `{ESQUEMA_PG}`)")
else:
    st.sidebar.info("💻 Conectado a SQLite Local")

st.sidebar.header("🔍 Filtros de Consulta")

tiene_datos, min_f_str, max_f_str, fechas_disp = cargar_metadatos_fechas()

if tiene_datos:
    modo_fecha = st.sidebar.radio(
        "Modo de Selección de Fecha:",
        options=["Un solo día", "Rango de fechas"],
        horizontal=True,
    )

    if modo_fecha == "Un solo día":
        dia_sel = st.sidebar.selectbox("Fecha Operativa:", options=fechas_disp, index=0)
        f_ini = dia_sel
        f_fin = dia_sel
    else:
        min_date = datetime.strptime(min_f_str, "%Y-%m-%d").date()
        max_date = datetime.strptime(max_f_str, "%Y-%m-%d").date()
        fechas_sel = st.sidebar.date_input(
            "Rango de Fechas Operativas:",
            value=(min_date, max_date),
            min_value=min_date,
            max_value=max_date,
        )
        f_ini = str(fechas_sel[0]) if isinstance(fechas_sel, tuple) and len(fechas_sel) > 0 else str(min_date)
        f_fin = str(fechas_sel[1]) if isinstance(fechas_sel, tuple) and len(fechas_sel) > 1 else f_ini

    pais_opcion = st.sidebar.selectbox(
        "País / Área de Control:",
        options=["TODOS (Regional)", "HN - Honduras", "GT - Guatemala", "SV - El Salvador", "NI - Nicaragua", "CR - Costa Rica", "PA - Panamá"],
    )
    pais_cod = None if pais_opcion.startswith("TODOS") else pais_opcion.split(" - ")[0]
else:
    st.sidebar.info("Aún no hay datos cargados.")
    f_ini, f_fin, pais_cod = None, None, None

if es_admin:
    tab_reportes, tab_declaraciones, tab_catalogo, tab_ingesta, tab_auditoria = st.tabs([
        "📊 Reportería y Balance MER",
        "🚦 Declaración Contratos EOR",
        "🏷️ Catálogo de Nodos y Agentes",
        "📥 Ingreso de Archivos (ZIP)",
        "🗂️ Auditoría de Base de Datos",
    ])
else:
    tab_reportes, tab_catalogo, tab_auditoria = st.tabs([
        "📊 Reportería y Balance MER",
        "🏷️ Catálogo de Nodos y Agentes",
        "🗂️ Auditoría de Base de Datos",
    ])
    tab_declaraciones = None
    tab_ingesta = None
            mw_calculo = mw_pred

if tab_declaraciones is not None:
    with tab_declaraciones:
        renderizar_modulo_declaraciones_contratos(mapa_agentes_global)

with tab_reportes:
    if not tiene_datos:
        st.warning("No hay registros disponibles para mostrar.")
    else:
        df_pex, df_top_res, df_tcp_res, err_ind = cargar_datos_indicadores_y_precios(f_ini, f_fin, pais_cod)
        if err_ind:
            st.warning(err_ind)

        def extraer_val(df, tipo, col):
            if df.empty or "tipo" not in df.columns:
                return 0.0
            fila = df[df["tipo"] == tipo]
            return float(fila[col].iloc[0]) if not fila.empty and pd.notna(fila[col].iloc[0]) else 0.0

        tcp_iny_pred = extraer_val(df_tcp_res, "i", "predespachada")
        tcp_iny_decl = extraer_val(df_tcp_res, "i", "declarada")
        tcp_ret_pred = extraer_val(df_tcp_res, "r", "predespachada")
        tcp_ret_decl = extraer_val(df_tcp_res, "r", "declarada")

        top_iny_pred = extraer_val(df_top_res, "i", "predespachada")
        top_ret_pred = extraer_val(df_top_res, "r", "predespachada")

        st.markdown("#### 📌 Indicadores de Precios y Despacho Predespachado")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Precio Ex-Ante Promedio", f"${df_pex['Precio_USD'].mean():.2f} /MWh" if not df_pex.empty else "$0.00")
        c2.metric("Precio Ex-Ante Máximo", f"${df_pex['Precio_USD'].max():.2f} /MWh" if not df_pex.empty else "$0.00")
        c3.metric(
            "Contratos TCP - Ventas (Iny. 'i')",
            f"{tcp_iny_pred:,.3f} MWh",
            delta=f"Declarada: {tcp_iny_decl:,.3f} MWh",
            delta_color="off",
        )
        c4.metric(
            "Contratos TCP - Compras (Ret. 'r')",
            f"{tcp_ret_pred:,.3f} MWh",
            delta=f"Declarada: {tcp_ret_decl:,.3f} MWh",
            delta_color="off",
        )

        c5, c6, c7, c8 = st.columns(4)
        c5.metric("Oportunidad TOP - Ventas (Iny. 'i')", f"{top_iny_pred:,.3f} MWh")
        c6.metric("Oportunidad TOP - Compras (Ret. 'r')", f"{top_ret_pred:,.3f} MWh")
        total_ventas = tcp_iny_pred + top_iny_pred
        total_compras = tcp_ret_pred + top_ret_pred
        c7.metric("Total Exportación / Ventas (TCP+TOP)", f"{total_ventas:,.3f} MWh")
        c8.metric("Intercambio Neto (Ventas - Compras)", f"{(total_ventas - total_compras):+,.3f} MWh")

        st.divider()

        mapa_agentes = mapa_agentes_global

        def fmt_ag(cod):
            nom = limpiar_texto_catalogo(mapa_agentes.get(limpiar_codigo(cod), ""))
            return f"{cod} - {nom}" if nom else cod

        agentes_activos_diario = cargar_agentes_nacionales_activos()

        # ==========================================
        # SECCIÓN: INFORME DIARIO DE TRANSACCIONES REGIONALES POR AGENTE (PDF CND)
        # ==========================================
        st.subheader("📑 Informe Diario de Transacciones Regionales por Agente (PDF CND)")
        st.caption(
            "Genera el cuadro diario horario (00:00 a 23:00) por agente desglosando cada contrato por contraparte y punto de medida, más compras y ventas de oportunidad."
        )

        if not agentes_activos_diario:
            st.info("Aún no hay agentes registrados para generar el informe diario.")
        else:
            opciones_pais_diario = [
                "TODOS (Regional)",
                "HN - Honduras",
                "GT - Guatemala",
                "SV - El Salvador",
                "NI - Nicaragua",
                "CR - Costa Rica",
                "PA - Panamá",
            ]
            col_d1, col_dpais, col_d2, col_d3, col_d4 = st.columns([0.9, 1.0, 1.6, 1.1, 1.1])
            with col_d1:
                fecha_diario_sel = st.selectbox(
                    "Fecha Operativa:",
                    options=fechas_disp,
                    index=0,
                    key="diario_ag_fecha",
                    on_change=limpiar_descarga,
                    args=("pdf_diario_ag_bytes", "pdf_diario_ag_nombre"),
                )
            with col_dpais:
                pais_diario_opt = st.selectbox(
                    "País:",
                    options=opciones_pais_diario,
                    index=1,
                    key="diario_ag_pais",
                    on_change=limpiar_descarga,
                    args=("pdf_diario_ag_bytes", "pdf_diario_ag_nombre"),
                )
                pais_diario_cod = (
                    None
                    if pais_diario_opt.startswith("TODOS")
                    else pais_diario_opt.split(" - ")[0]
                )

            agentes_diario_filtrados = [
                ag
                for ag in agentes_activos_diario
                if not pais_diario_cod
                or PREFIJO_PAIS.get(limpiar_codigo(ag)[:1], "OTRO") == pais_diario_cod
            ]

            with col_d2:
                if agentes_diario_filtrados:
                    idx_def_ag = (
                        agentes_diario_filtrados.index("3DENEE")
                        if "3DENEE" in agentes_diario_filtrados
                        else 0
                    )
                    ag_diario_sel = st.selectbox(
                        "Agente:",
                        options=agentes_diario_filtrados,
                        index=idx_def_ag,
                        format_func=fmt_ag,
                        key="diario_ag_cod",
                        on_change=limpiar_descarga,
                        args=("pdf_diario_ag_bytes", "pdf_diario_ag_nombre"),
                    )
                else:
                    ag_diario_sel = None
                    st.selectbox(
                        "Agente:",
                        options=["Sin agentes en el país seleccionado"],
                        disabled=True,
                        key="diario_ag_cod_vacio",
                    )

            with col_d3:
                st.markdown("<br>", unsafe_allow_html=True)
                if st.button(
                    "📄 Generar PDF Diario Agente",
                    type="primary",
                    width="stretch",
                    disabled=not bool(ag_diario_sel),
                    key="btn_pdf_diario_ag",
                ):
                    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf_d:
                        tmp_pdf_d = tf_d.name
                    c_d_pdf = obtener_conexion()
                    try:
                        asegurar_esquema(c_d_pdf)
                        precios_d_pdf = _obtener_precios_contratos_desde_ofertas(
                            c_d_pdf, fecha_inicio=fecha_diario_sel, fecha_fin=fecha_diario_sel
                        )
                        ruta_pdf_d = generar_pdf_diario_agente_cnd(
                            conn=c_d_pdf,
                            fecha_operacion=fecha_diario_sel,
                            codigo_agente=ag_diario_sel,
                            ruta_logo="logo_cnd.png",
                            elaborado_por=usuario_actual.get("nombre", ""),
                            precios_contratos=precios_d_pdf,
                        )
                    finally:
                        _cerrar_conexion_segura(c_d_pdf)

                    bytes_d = leer_y_borrar_temporal(ruta_pdf_d)
                    if os.path.exists(tmp_pdf_d):
                        try:
                            os.remove(tmp_pdf_d)
                        except Exception:
                            pass
                    if bytes_d:
                        st.session_state["pdf_diario_ag_bytes"] = bytes_d
                        st.session_state["pdf_diario_ag_nombre"] = os.path.basename(ruta_pdf_d)

            with col_d4:
                st.markdown("<br>", unsafe_allow_html=True)
                if "pdf_diario_ag_bytes" in st.session_state:
                    st.download_button(
                        label=f"⬇️ Descargar {st.session_state['pdf_diario_ag_nombre']}",
                        data=st.session_state["pdf_diario_ag_bytes"],
                        file_name=st.session_state["pdf_diario_ag_nombre"],
                        mime="application/pdf",
                        width="stretch",
                        key="dl_pdf_diario_ag",
                        on_click=limpiar_descarga,
                        args=("pdf_diario_ag_bytes", "pdf_diario_ag_nombre"),
                    )

            if ag_diario_sel:
                try:
                    datos_diario_prev = cargar_datos_diarios_agente_cache(fecha_diario_sel, ag_diario_sel)
                    df_d_prev = datos_diario_prev["df_resumen"].copy()
                    if not df_d_prev.empty:
                        fila_tot_d = {"Hora": "TOTAL"}
                        for col_d in df_d_prev.columns:
                            if col_d == "Hora":
                                continue
                            if "(US$/MWh)" in col_d:
                                col_mwh_ref = col_d.replace("(US$/MWh)", "(MWh)")
                                tot_m = df_d_prev[col_mwh_ref].sum() if col_mwh_ref in df_d_prev.columns else 0.0
                                fila_tot_d[col_d] = (
                                    float((df_d_prev[col_d] * df_d_prev[col_mwh_ref]).sum() / tot_m)
                                    if tot_m > 1e-9
                                    else 0.0
                                )
                            else:
                                fila_tot_d[col_d] = float(df_d_prev[col_d].sum())
                        df_d_prev = pd.concat([df_d_prev, pd.DataFrame([fila_tot_d])], ignore_index=True)

                        st.dataframe(
                            df_d_prev.style.format(_formato_preview_3dec_mwh(df_d_prev, "Hora")),
                            width="stretch",
                            hide_index=True,
                            height=310,
                        )
                except Exception:
                    st.warning("No fue posible cargar la vista previa diaria del agente seleccionado.")
            else:
                st.info("No hay agentes con registros para el país seleccionado.")

        st.divider()

        # ==========================================
        # SECCIÓN: INFORME MENSUAL CONDENSADO POR DÍA POR AGENTE (PDF CND)
        # ==========================================
        st.subheader("🗓️ Informe Mensual de Transacciones Regionales por Agente (Condensado por Día)")
        st.caption(
            "Condensa por día (01 al cierre del mes) las transacciones del agente seleccionado: contratos por contraparte y punto de medida, más compras y ventas de oportunidad (MWh, USD/MWh y Total USD)."
        )

        if not agentes_activos_diario:
            st.info("Aún no hay agentes registrados para generar el informe mensual por agente.")
        else:
            meses_disp_ag = sorted(list({str(f)[:7] for f in fechas_disp}), reverse=True)
            opciones_pais_mensual = [
                "TODOS (Regional)",
                "HN - Honduras",
                "GT - Guatemala",
                "SV - El Salvador",
                "NI - Nicaragua",
                "CR - Costa Rica",
                "PA - Panamá",
            ]
            col_m1, col_mpais, col_m2, col_m3, col_m4 = st.columns([0.9, 1.0, 1.6, 1.1, 1.1])
            with col_m1:
                mes_ag_sel = st.selectbox(
                    "Mes Operativo:",
                    options=meses_disp_ag,
                    index=0,
                    key="mensual_ag_mes",
                    on_change=limpiar_descarga,
                    args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
                )
                anio_m_ag = int(mes_ag_sel.split("-")[0])
                mes_m_ag = int(mes_ag_sel.split("-")[1])

            with col_mpais:
                pais_m_opt = st.selectbox(
                    "País:",
                    options=opciones_pais_mensual,
                    index=1,
                    key="mensual_ag_pais",
                    on_change=limpiar_descarga,
                    args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
                )
                pais_m_cod = (
                    None
                    if pais_m_opt.startswith("TODOS")
                    else pais_m_opt.split(" - ")[0]
                )

            agentes_m_filtrados = [
                ag
                for ag in agentes_activos_diario
                if not pais_m_cod
                or PREFIJO_PAIS.get(limpiar_codigo(ag)[:1], "OTRO") == pais_m_cod
            ]

            with col_m2:
                if agentes_m_filtrados:
                    idx_def_m_ag = (
                        agentes_m_filtrados.index("3DENEE")
                        if "3DENEE" in agentes_m_filtrados
                        else 0
                    )
                    ag_mensual_sel = st.selectbox(
                        "Agente:",
                        options=agentes_m_filtrados,
                        index=idx_def_m_ag,
                        format_func=fmt_ag,
                        key="mensual_ag_cod",
                        on_change=limpiar_descarga,
                        args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
                    )
                else:
                    ag_mensual_sel = None
                    st.selectbox(
                        "Agente:",
                        options=["Sin agentes en el país seleccionado"],
                        disabled=True,
                        key="mensual_ag_cod_vacio",
                    )

            horas_tot_m_ag = float(calendar.monthrange(anio_m_ag, mes_m_ag)[1] * 24)
            pto_ini_1_m = st.session_state.get("pot_pto_1_mensual_ag", "3_3183_012")
            pto_ini_2_m = st.session_state.get("pot_pto_2_mensual_ag", "3_3310_006")
            mw_ini_1_m = float(st.session_state.get("pot_mw_base_1_mensual_ag", 30.0))
            mw_ini_2_m = float(st.session_state.get("pot_mw_base_2_mensual_ag", 20.0))

            info_pot_m1, info_pot_m2 = cargar_horas_potencia_bd_cache(
                anio_m_ag, mes_m_ag, pto_ini_1_m, mw_ini_1_m, pto_ini_2_m, mw_ini_2_m
            )
            h_def_1_m = min(float(info_pot_m1.get("horas_efectivas", 0.0)), horas_tot_m_ag)
            h_def_2_m = min(float(info_pot_m2.get("horas_efectivas", 0.0)), horas_tot_m_ag)

            key_h1_m = f"pot_horas_disp_1_mensual_ag_{mes_ag_sel}_{pto_ini_1_m}_{mw_ini_1_m:.2f}"
            key_h2_m = f"pot_horas_disp_2_mensual_ag_{mes_ag_sel}_{pto_ini_2_m}_{mw_ini_2_m:.2f}"
            _sincronizar_horas_input(key_h1_m, h_def_1_m)
            _sincronizar_horas_input(key_h2_m, h_def_2_m)

            if info_pot_m1.get("_error") or info_pot_m2.get("_error"):
                st.warning(info_pot_m1.get("_error") or info_pot_m2.get("_error"))
            else:
                f1_src = info_pot_m1.get("fuente_principal", "SIN_DATOS")
                f2_src = info_pot_m2.get("fuente_principal", "SIN_DATOS")
                st.caption(
                    f"⚙️ Cálculo automático BD ({mes_ag_sel}): "
                    f"**{pto_ini_1_m}** = `{h_def_1_m:,.2f} h` (fuente: `{f1_src}`) · "
                    f"**{pto_ini_2_m}** = `{h_def_2_m:,.2f} h` (fuente: `{f2_src}`)."
                )

            overrides_pot_m = (
                cargar_potencia_manual_cache(anio_m_ag, mes_m_ag, ag_mensual_sel)
                if ag_mensual_sel
                else {}
            )
            ov_pto1_val = round(
                float((overrides_pot_m.get(pto_ini_1_m.upper()) or {}).get("monto_potencia_usd") or 0.0),
                2,
            )
            ov_pto2_val = round(
                float((overrides_pot_m.get(pto_ini_2_m.upper()) or {}).get("monto_potencia_usd") or 0.0),
                2,
            )

            firma_pot_m = f"{mes_ag_sel}_{ag_mensual_sel}_{pto_ini_1_m}_{pto_ini_2_m}"
            key_man1_m = f"pot_man1_val_{firma_pot_m}"
            key_man2_m = f"pot_man2_val_{firma_pot_m}"

            forzar_m = st.session_state.pop("_forzar_man_m", None)
            if forzar_m is not None:
                st.session_state["_ultima_firma_pot_m"] = firma_pot_m
                st.session_state[key_man1_m] = float(forzar_m[0])
                st.session_state[key_man2_m] = float(forzar_m[1])
            elif st.session_state.get("_ultima_firma_pot_m") != firma_pot_m:
                st.session_state["_ultima_firma_pot_m"] = firma_pot_m
                st.session_state[key_man1_m] = ov_pto1_val
                st.session_state[key_man2_m] = ov_pto2_val
            else:
                if key_man1_m not in st.session_state:
                    st.session_state[key_man1_m] = ov_pto1_val
                if key_man2_m not in st.session_state:
                    st.session_state[key_man2_m] = ov_pto2_val

            usar_manual_m_ag = st.toggle(
                "Habilitar edición de Monto Potencia Manual (US$)",
                value=False,
                key=f"toggle_pot_manual_m_ag_{mes_ag_sel}_{ag_mensual_sel}",
                on_change=limpiar_descarga,
                args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
            )

            col_pot_m1, col_pot_m2, col_pot_m3, col_pot_m4, col_pot_m5 = st.columns([1.0, 1.15, 1.05, 1.25, 1.15])
            with col_pot_m1:
                mw_base_1_m_ag = st.number_input(
                    "MW Base Contrato 1 (6GPANAM):",
                    min_value=0.0,
                    value=30.0,
                    step=1.0,
                    key="pot_mw_base_1_mensual_ag",
                    on_change=limpiar_descarga,
                    args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
                )
            with col_pot_m2:
                horas_disp_1_m_ag = st.number_input(
                    f"Horas Disponibles Mes ({int(horas_tot_m_ag)}h totales):",
                    min_value=0.0,
                    max_value=horas_tot_m_ag,
                    step=0.01,
                    format="%.2f",
                    key=key_h1_m,
                    on_change=limpiar_descarga,
                    args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
                )
            with col_pot_m3:
                pto_medida_1_m_ag = st.selectbox(
                    "Punto de Medida Contrato 1:",
                    options=["3_3183_012", "3_3310_006"],
                    index=0,
                    key="pot_pto_1_mensual_ag",
                    on_change=limpiar_descarga,
                    args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
                )
            with col_pot_m4:
                monto_manual_1_m_ag = st.number_input(
                    "Monto Potencia Manual Cto. 1 (US$):",
                    min_value=0.0,
                    step=0.01,
                    format="%.2f",
                    disabled=not usar_manual_m_ag,
                    key=key_man1_m,
                    on_change=limpiar_descarga,
                    args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
                )
            with col_pot_m5:
                st.metric("Tarifa Cargo Potencia 6GPANAM", f"${TARIFA_POTENCIA_6GPANAM_USD_MW_MES:,.2f} / MW-mes")

            col_pot2_m1, col_pot2_m2, col_pot2_m3, col_pot2_m4, col_pot2_m5 = st.columns([1.0, 1.15, 1.05, 1.25, 1.15])
            with col_pot2_m1:
                mw_base_2_m_ag = st.number_input(
                    "MW Base Contrato 2 (6GPANAM):",
                    min_value=0.0,
                    value=20.0,
                    step=1.0,
                    key="pot_mw_base_2_mensual_ag",
                    on_change=limpiar_descarga,
                    args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
                )
            with col_pot2_m2:
                horas_disp_2_m_ag = st.number_input(
                    f"Horas Disponibles Mes Cto. 2 ({int(horas_tot_m_ag)}h totales):",
                    min_value=0.0,
                    max_value=horas_tot_m_ag,
                    step=0.01,
                    format="%.2f",
                    key=key_h2_m,
                    on_change=limpiar_descarga,
                    args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
                )
            with col_pot2_m3:
                pto_medida_2_m_ag = st.selectbox(
                    "Punto de Medida Contrato 2:",
                    options=["3_3310_006", "3_3183_012"],
                    index=0,
                    key="pot_pto_2_mensual_ag",
                    on_change=limpiar_descarga,
                    args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
                )
            with col_pot2_m4:
                monto_manual_2_m_ag = st.number_input(
                    "Monto Potencia Manual Cto. 2 (US$):",
                    min_value=0.0,
                    step=0.01,
                    format="%.2f",
                    disabled=not usar_manual_m_ag,
                    key=key_man2_m,
                    on_change=limpiar_descarga,
                    args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
                )
            with col_pot2_m5:
                st.markdown("<br>", unsafe_allow_html=True)
                if usar_manual_m_ag and st.button(
                    "💾 Guardar Potencia en BD",
                    key="btn_guardar_pot_manual_m_ag",
                    width="stretch",
                    disabled=not bool(ag_mensual_sel),
                ):
                    val1_g = round(float(st.session_state.get(key_man1_m, monto_manual_1_m_ag) or 0.0), 2)
                    val2_g = round(float(st.session_state.get(key_man2_m, monto_manual_2_m_ag) or 0.0), 2)
                    c_save_pot = obtener_conexion()
                    try:
                        asegurar_esquema(c_save_pot)
                        guardar_potencia_manual_agente(
                            conn=c_save_pot,
                            anio=anio_m_ag,
                            mes=mes_m_ag,
                            codigo_agente=ag_mensual_sel,
                            punto_medida=pto_medida_1_m_ag,
                            monto_potencia_usd=val1_g if val1_g > 0 else None,
                            mw_base=mw_base_1_m_ag,
                            horas_disponibles=horas_disp_1_m_ag,
                        )
                        guardar_potencia_manual_agente(
                            conn=c_save_pot,
                            anio=anio_m_ag,
                            mes=mes_m_ag,
                            codigo_agente=ag_mensual_sel,
                            punto_medida=pto_medida_2_m_ag,
                            monto_potencia_usd=val2_g if val2_g > 0 else None,
                            mw_base=mw_base_2_m_ag,
                            horas_disponibles=horas_disp_2_m_ag,
                        )
                    finally:
                        _cerrar_conexion_segura(c_save_pot)
                    cargar_potencia_manual_cache.clear()
                    st.session_state["_forzar_man_m"] = (val1_g, val2_g)
                    st.session_state["_msg_pot_guardado"] = (
                        f"✅ Guardado en BD: Cto. 1 = US$ {val1_g:,.2f} · Cto. 2 = US$ {val2_g:,.2f}"
                    )
                    limpiar_descarga("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre")
                    limpiar_descarga("pdf_todos_ag_bytes", "pdf_todos_ag_nombre")
                    st.rerun()

                if st.button("🔄 Recalcular Horas BD", key="btn_recalc_horas_m_ag", width="stretch"):
                    cargar_horas_potencia_bd_cache.clear()
                    st.session_state.pop(key_h1_m, None)
                    st.session_state.pop(key_h2_m, None)
                    st.rerun()

            if "_msg_pot_guardado" in st.session_state:
                st.success(st.session_state.pop("_msg_pot_guardado"))

            monto_man_1_m_eff = (
                round(float(monto_manual_1_m_ag or 0.0), 2)
                if usar_manual_m_ag and float(monto_manual_1_m_ag or 0.0) > 0.0
                else (ov_pto1_val if ov_pto1_val > 0.0 else None)
            )
            monto_man_2_m_eff = (
                round(float(monto_manual_2_m_ag or 0.0), 2)
                if usar_manual_m_ag and float(monto_manual_2_m_ag or 0.0) > 0.0
                else (ov_pto2_val if ov_pto2_val > 0.0 else None)
            )

            with col_m3:
                st.markdown("<br>", unsafe_allow_html=True)
                if st.button(
                    "📄 Generar PDF Mensual Agente",
                    type="primary",
                    width="stretch",
                    disabled=not bool(ag_mensual_sel),
                    key="btn_pdf_mensual_ag",
                ):
                    c_m_pdf = obtener_conexion()
                    try:
                        asegurar_esquema(c_m_pdf)
                        if usar_manual_m_ag:
                            guardar_potencia_manual_agente(
                                conn=c_m_pdf,
                                anio=anio_m_ag,
                                mes=mes_m_ag,
                                codigo_agente=ag_mensual_sel,
                                punto_medida=pto_medida_1_m_ag,
                                monto_potencia_usd=monto_manual_1_m_ag if float(monto_manual_1_m_ag or 0.0) > 0 else None,
                                mw_base=mw_base_1_m_ag,
                                horas_disponibles=horas_disp_1_m_ag,
                            )
                            guardar_potencia_manual_agente(
                                conn=c_m_pdf,
                                anio=anio_m_ag,
                                mes=mes_m_ag,
                                codigo_agente=ag_mensual_sel,
                                punto_medida=pto_medida_2_m_ag,
                                monto_potencia_usd=monto_manual_2_m_ag if float(monto_manual_2_m_ag or 0.0) > 0 else None,
                                mw_base=mw_base_2_m_ag,
                                horas_disponibles=horas_disp_2_m_ag,
                            )
                            cargar_potencia_manual_cache.clear()
                        ruta_pdf_m = _llamar_pdf_mensual_agente_seguro(
                            conn=c_m_pdf,
                            anio=anio_m_ag,
                            mes=mes_m_ag,
                            codigo_agente=ag_mensual_sel,
                            ruta_logo="logo_cnd.png",
                            elaborado_por=usuario_actual.get("nombre", ""),
                            mw_base_1=mw_base_1_m_ag,
                            horas_disp_1=horas_disp_1_m_ag,
                            pto_1=pto_medida_1_m_ag,
                            mw_base_2=mw_base_2_m_ag,
                            horas_disp_2=horas_disp_2_m_ag,
                            pto_2=pto_medida_2_m_ag,
                            monto_manual_1=monto_man_1_m_eff,
                            monto_manual_2=monto_man_2_m_eff,
                        )
                    finally:
                        _cerrar_conexion_segura(c_m_pdf)

                    bytes_m = leer_y_borrar_temporal(ruta_pdf_m)
                    if bytes_m:
                        st.session_state["pdf_mensual_ag_bytes"] = bytes_m
                        st.session_state["pdf_mensual_ag_nombre"] = os.path.basename(ruta_pdf_m)

            with col_m4:
                st.markdown("<br>", unsafe_allow_html=True)
                if "pdf_mensual_ag_bytes" in st.session_state:
                    st.download_button(
                        label=f"⬇️ Descargar {st.session_state['pdf_mensual_ag_nombre']}",
                        data=st.session_state["pdf_mensual_ag_bytes"],
                        file_name=st.session_state["pdf_mensual_ag_nombre"],
                        mime="application/pdf",
                        width="stretch",
                        key="dl_pdf_mensual_ag",
                        on_click=limpiar_descarga,
                        args=("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre"),
                    )

            if ag_mensual_sel:
                try:
                    datos_mensual_prev = cargar_datos_mensuales_agente_cache(anio_m_ag, mes_m_ag, ag_mensual_sel)
                    df_m_prev = datos_mensual_prev["df_resumen"].copy()
                    if not df_m_prev.empty:
                        fila_tot_m = {"Fecha": "TOTAL"}
                        for col_m in df_m_prev.columns:
                            if col_m == "Fecha":
                                continue
                            if "(US$/MWh)" in col_m or "[US$/MWh]" in col_m:
                                col_mwh_ref = col_m.replace("(US$/MWh)", "(MWh)").replace("[US$/MWh]", "[MWh]")
                                tot_m_ref = df_m_prev[col_mwh_ref].sum() if col_mwh_ref in df_m_prev.columns else 0.0
                                fila_tot_m[col_m] = (
                                    float((df_m_prev[col_m] * df_m_prev[col_mwh_ref]).sum() / tot_m_ref)
                                    if tot_m_ref > 1e-9
                                    else 0.0
                                )
                            else:
                                fila_tot_m[col_m] = float(df_m_prev[col_m].sum())

                        filas_pot_m = _construir_filas_cargo_potencia_6gpanam(
                            columnas=df_m_prev.columns.tolist(),
                            col_etiqueta="Fecha",
                            mw_base_1=mw_base_1_m_ag,
                            horas_disponibles_1=horas_disp_1_m_ag,
                            punto_medida_1=pto_medida_1_m_ag,
                            mw_base_2=mw_base_2_m_ag,
                            horas_disponibles_2=horas_disp_2_m_ag,
                            punto_medida_2=pto_medida_2_m_ag,
                            horas_totales_mes=horas_tot_m_ag,
                            prefijo_agente=None,
                            monto_manual_1=monto_man_1_m_eff,
                            monto_manual_2=monto_man_2_m_eff,
                        )

                        df_m_prev = pd.concat(
                            [df_m_prev, pd.DataFrame([fila_tot_m]), pd.DataFrame(filas_pot_m)],
                            ignore_index=True,
                        )

                        fmt_dict_m = {
                            col_m: (
                                (lambda v: v if isinstance(v, str) else ("" if v is None or pd.isna(v) or v == "" else f"{float(v):,.3f}"))
                                if ("(MWh)" in col_m or "[MWh]" in col_m)
                                else (lambda v: v if isinstance(v, str) else ("" if v is None or pd.isna(v) or v == "" else f"{float(v):,.2f}"))
                            )
                            for col_m in df_m_prev.columns
                            if col_m != "Fecha"
                        }

                        st.dataframe(
                            df_m_prev.style.format(fmt_dict_m),
                            width="stretch",
                            hide_index=True,
                            height=340,
                        )
                except Exception:
                    st.warning("No fue posible cargar la vista previa mensual del agente seleccionado.")
            else:
                st.info("No hay agentes con registros para el país seleccionado.")

        st.divider()

        # ==========================================
        # SECCIÓN: REPORTE MENSUAL CONSOLIDADO TODOS LOS AGENTES NACIONALES (1 HOJA)
        # ==========================================
        st.subheader("🌐 Reporte Mensual Consolidado de Agentes Nacionales (Una Sola Hoja)")
        st.caption(
            "Condensa por día (01 al cierre del mes) en una sola hoja las transacciones de contratos y oportunidad (MWh, USD/MWh y Total USD) para los agentes nacionales seleccionados (ej. 3DENEE y 3GENEE)."
        )

        if not agentes_activos_diario:
            st.info("Aún no hay agentes registrados para generar el consolidado mensual.")
        else:
            meses_disp_todos = sorted(list({str(f)[:7] for f in fechas_disp}), reverse=True)
            agentes_hn_disp = sorted(
                [a for a in agentes_activos_diario if limpiar_codigo(a).upper().startswith("3")],
                key=lambda x: ({"3DENEE": 0, "3GENEE": 1}.get(limpiar_codigo(x).upper(), 99), x),
            )
            opciones_ags_cons = agentes_hn_disp if agentes_hn_disp else agentes_activos_diario
            default_ags_cons = [a for a in ["3DENEE", "3GENEE"] if a in opciones_ags_cons]
            if not default_ags_cons:
                default_ags_cons = opciones_ags_cons[:2]

            def _fmt_ag_cons(cod):
                cod_c = limpiar_codigo(cod).upper()
                nom = limpiar_texto_catalogo(mapa_agentes.get(cod_c, ""))
                if not nom:
                    return cod_c
                if len(nom) > 34:
                    nom = nom[:31].rstrip() + "..."
                return f"{cod_c} · {nom}"

            col_ta1, col_ta3, col_ta4 = st.columns([1.0, 1.1, 1.1])
            with col_ta1:
                mes_todos_sel = st.selectbox(
                    "Mes Operativo:",
                    options=meses_disp_todos,
                    index=0,
                    key="todos_ag_mes",
                    on_change=limpiar_descarga,
                    args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
                )
                anio_t_ag = int(mes_todos_sel.split("-")[0])
                mes_t_ag = int(mes_todos_sel.split("-")[1])

            horas_tot_t_ag = float(calendar.monthrange(anio_t_ag, mes_t_ag)[1] * 24)
            pto_ini_1_t = st.session_state.get("pot_pto_1_todos_ag", "3_3183_012")
            pto_ini_2_t = st.session_state.get("pot_pto_2_todos_ag", "3_3310_006")
            mw_ini_1_t = float(st.session_state.get("pot_mw_base_1_todos_ag", 30.0))
            mw_ini_2_t = float(st.session_state.get("pot_mw_base_2_todos_ag", 20.0))

            info_pot_t1, info_pot_t2 = cargar_horas_potencia_bd_cache(
                anio_t_ag, mes_t_ag, pto_ini_1_t, mw_ini_1_t, pto_ini_2_t, mw_ini_2_t
            )
            h_def_1_t = min(float(info_pot_t1.get("horas_efectivas", 0.0)), horas_tot_t_ag)
            h_def_2_t = min(float(info_pot_t2.get("horas_efectivas", 0.0)), horas_tot_t_ag)

            key_h1_t = f"pot_horas_disp_1_todos_ag_{mes_todos_sel}_{pto_ini_1_t}_{mw_ini_1_t:.2f}"
            key_h2_t = f"pot_horas_disp_2_todos_ag_{mes_todos_sel}_{pto_ini_2_t}_{mw_ini_2_t:.2f}"
            _sincronizar_horas_input(key_h1_t, h_def_1_t)
            _sincronizar_horas_input(key_h2_t, h_def_2_t)

            if info_pot_t1.get("_error") or info_pot_t2.get("_error"):
                st.warning(info_pot_t1.get("_error") or info_pot_t2.get("_error"))
            else:
                f1_t_src = info_pot_t1.get("fuente_principal", "SIN_DATOS")
                f2_t_src = info_pot_t2.get("fuente_principal", "SIN_DATOS")
                st.caption(
                    f"⚙️ Cálculo automático BD ({mes_todos_sel}): "
                    f"**{pto_ini_1_t}** = `{h_def_1_t:,.2f} h` (fuente: `{f1_t_src}`) · "
                    f"**{pto_ini_2_t}** = `{h_def_2_t:,.2f} h` (fuente: `{f2_t_src}`)."
                )

            ags_cons_actuales = st.session_state.get("todos_ag_lista", default_ags_cons)
            ags_cons_orden = sorted(
                [limpiar_codigo(a).upper() for a in ags_cons_actuales if limpiar_codigo(a)],
                key=lambda x: ({"3DENEE": 0, "3GENEE": 1}.get(x, 99), x),
            )
            ag_pot_cons_ref = ags_cons_orden[0] if ags_cons_orden else "3DENEE"

            overrides_pot_t = {}
            for ag_chk in ags_cons_orden:
                ov_tmp = cargar_potencia_manual_cache(anio_t_ag, mes_t_ag, ag_chk)
                if ov_tmp:
                    overrides_pot_t = ov_tmp
                    ag_pot_cons_ref = ag_chk
                    break

            ov_t_pto1_val = round(
                float((overrides_pot_t.get(pto_ini_1_t.upper()) or {}).get("monto_potencia_usd") or 0.0),
                2,
            )
            ov_t_pto2_val = round(
                float((overrides_pot_t.get(pto_ini_2_t.upper()) or {}).get("monto_potencia_usd") or 0.0),
                2,
            )

            firma_pot_t = f"{mes_todos_sel}_{ag_pot_cons_ref}_{pto_ini_1_t}_{pto_ini_2_t}"
            key_man1_t = f"pot_man1_t_val_{firma_pot_t}"
            key_man2_t = f"pot_man2_t_val_{firma_pot_t}"

            forzar_t = st.session_state.pop("_forzar_man_t", None)
            if forzar_t is not None:
                st.session_state["_ultima_firma_pot_t"] = firma_pot_t
                st.session_state[key_man1_t] = float(forzar_t[0])
                st.session_state[key_man2_t] = float(forzar_t[1])
            elif st.session_state.get("_ultima_firma_pot_t") != firma_pot_t:
                st.session_state["_ultima_firma_pot_t"] = firma_pot_t
                st.session_state[key_man1_t] = ov_t_pto1_val
                st.session_state[key_man2_t] = ov_t_pto2_val
            else:
                if key_man1_t not in st.session_state:
                    st.session_state[key_man1_t] = ov_t_pto1_val
                if key_man2_t not in st.session_state:
                    st.session_state[key_man2_t] = ov_t_pto2_val

            usar_manual_t_ag = st.toggle(
                "Habilitar edición de Monto Potencia Manual (US$)",
                value=False,
                key=f"toggle_pot_manual_t_ag_{mes_todos_sel}",
                on_change=limpiar_descarga,
                args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
            )

            col_pot_t1, col_pot_t2, col_pot_t3, col_pot_t4, col_pot_t5 = st.columns([1.0, 1.15, 1.05, 1.25, 1.15])
            with col_pot_t1:
                mw_base_1_t_ag = st.number_input(
                    "MW Base Contrato 1 (6GPANAM):",
                    min_value=0.0,
                    value=30.0,
                    step=1.0,
                    key="pot_mw_base_1_todos_ag",
                    on_change=limpiar_descarga,
                    args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
                )
            with col_pot_t2:
                horas_disp_1_t_ag = st.number_input(
                    f"Horas Disponibles Mes ({int(horas_tot_t_ag)}h totales):",
                    min_value=0.0,
                    max_value=horas_tot_t_ag,
                    step=0.01,
                    format="%.2f",
                    key=key_h1_t,
                    on_change=limpiar_descarga,
                    args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
                )
            with col_pot_t3:
                pto_medida_1_t_ag = st.selectbox(
                    "Punto de Medida Contrato 1:",
                    options=["3_3183_012", "3_3310_006"],
                    index=0,
                    key="pot_pto_1_todos_ag",
                    on_change=limpiar_descarga,
                    args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
                )
            with col_pot_t4:
                monto_manual_1_t_ag = st.number_input(
                    "Monto Potencia Manual Cto. 1 (US$):",
                    min_value=0.0,
                    step=0.01,
                    format="%.2f",
                    disabled=not usar_manual_t_ag,
                    key=key_man1_t,
                    on_change=limpiar_descarga,
                    args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
                )
            with col_pot_t5:
                st.metric("Tarifa Cargo Potencia 6GPANAM", f"${TARIFA_POTENCIA_6GPANAM_USD_MW_MES:,.2f} / MW-mes")

            col_pot2_t1, col_pot2_t2, col_pot2_t3, col_pot2_t4, col_pot2_t5 = st.columns([1.0, 1.15, 1.05, 1.25, 1.15])
            with col_pot2_t1:
                mw_base_2_t_ag = st.number_input(
                    "MW Base Contrato 2 (6GPANAM):",
                    min_value=0.0,
                    value=20.0,
                    step=1.0,
                    key="pot_mw_base_2_todos_ag",
                    on_change=limpiar_descarga,
                    args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
                )
            with col_pot2_t2:
                horas_disp_2_t_ag = st.number_input(
                    f"Horas Disponibles Mes Cto. 2 ({int(horas_tot_t_ag)}h totales):",
                    min_value=0.0,
                    max_value=horas_tot_t_ag,
                    step=0.01,
                    format="%.2f",
                    key=key_h2_t,
                    on_change=limpiar_descarga,
                    args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
                )
            with col_pot2_t3:
                pto_medida_2_t_ag = st.selectbox(
                    "Punto de Medida Contrato 2:",
                    options=["3_3310_006", "3_3183_012"],
                    index=0,
                    key="pot_pto_2_todos_ag",
                    on_change=limpiar_descarga,
                    args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
                )
            with col_pot2_t4:
                monto_manual_2_t_ag = st.number_input(
                    "Monto Potencia Manual Cto. 2 (US$):",
                    min_value=0.0,
                    step=0.01,
                    format="%.2f",
                    disabled=not usar_manual_t_ag,
                    key=key_man2_t,
                    on_change=limpiar_descarga,
                    args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
                )
            with col_pot2_t5:
                st.markdown("<br>", unsafe_allow_html=True)
                if usar_manual_t_ag and st.button(
                    "💾 Guardar Potencia en BD",
                    key="btn_guardar_pot_manual_t_ag",
                    width="stretch",
                ):
                    val1_tg = round(float(st.session_state.get(key_man1_t, monto_manual_1_t_ag) or 0.0), 2)
                    val2_tg = round(float(st.session_state.get(key_man2_t, monto_manual_2_t_ag) or 0.0), 2)
                    c_save_pot_t = obtener_conexion()
                    try:
                        asegurar_esquema(c_save_pot_t)
                        guardar_potencia_manual_agente(
                            conn=c_save_pot_t,
                            anio=anio_t_ag,
                            mes=mes_t_ag,
                            codigo_agente=ag_pot_cons_ref,
                            punto_medida=pto_medida_1_t_ag,
                            monto_potencia_usd=val1_tg if val1_tg > 0 else None,
                            mw_base=mw_base_1_t_ag,
                            horas_disponibles=horas_disp_1_t_ag,
                        )
                        guardar_potencia_manual_agente(
                            conn=c_save_pot_t,
                            anio=anio_t_ag,
                            mes=mes_t_ag,
                            codigo_agente=ag_pot_cons_ref,
                            punto_medida=pto_medida_2_t_ag,
                            monto_potencia_usd=val2_tg if val2_tg > 0 else None,
                            mw_base=mw_base_2_t_ag,
                            horas_disponibles=horas_disp_2_t_ag,
                        )
                    finally:
                        _cerrar_conexion_segura(c_save_pot_t)
                    cargar_potencia_manual_cache.clear()
                    st.session_state["_forzar_man_t"] = (val1_tg, val2_tg)
                    st.session_state["_msg_pot_t_guardado"] = (
                        f"✅ Guardado en BD: Cto. 1 = US$ {val1_tg:,.2f} · Cto. 2 = US$ {val2_tg:,.2f}"
                    )
                    limpiar_descarga("pdf_todos_ag_bytes", "pdf_todos_ag_nombre")
                    limpiar_descarga("pdf_mensual_ag_bytes", "pdf_mensual_ag_nombre")
                    st.rerun()

                if st.button("🔄 Recalcular Horas BD", key="btn_recalc_horas_t_ag", width="stretch"):
                    cargar_horas_potencia_bd_cache.clear()
                    st.session_state.pop(key_h1_t, None)
                    st.session_state.pop(key_h2_t, None)
                    st.rerun()

            if "_msg_pot_t_guardado" in st.session_state:
                st.success(st.session_state.pop("_msg_pot_t_guardado"))

            monto_man_1_t_eff = (
                round(float(monto_manual_1_t_ag or 0.0), 2)
                if usar_manual_t_ag and float(monto_manual_1_t_ag or 0.0) > 0.0
                else (ov_t_pto1_val if ov_t_pto1_val > 0.0 else None)
            )
            monto_man_2_t_eff = (
                round(float(monto_manual_2_t_ag or 0.0), 2)
                if usar_manual_t_ag and float(monto_manual_2_t_ag or 0.0) > 0.0
                else (ov_t_pto2_val if ov_t_pto2_val > 0.0 else None)
            )

            with col_ta3:
                st.markdown("<br>", unsafe_allow_html=True)
                if st.button(
                    "📄 Generar PDF Consolidado",
                    type="primary",
                    width="stretch",
                    disabled=not bool(st.session_state.get("todos_ag_lista", default_ags_cons)),
                    key="btn_pdf_todos_ag",
                ):
                    ags_a_generar = st.session_state.get("todos_ag_lista", default_ags_cons)
                    c_ta_pdf = obtener_conexion()
                    try:
                        asegurar_esquema(c_ta_pdf)
                        if usar_manual_t_ag:
                            guardar_potencia_manual_agente(
                                conn=c_ta_pdf,
                                anio=anio_t_ag,
                                mes=mes_t_ag,
                                codigo_agente=ag_pot_cons_ref,
                                punto_medida=pto_medida_1_t_ag,
                                monto_potencia_usd=monto_manual_1_t_ag if float(monto_manual_1_t_ag or 0.0) > 0 else None,
                                mw_base=mw_base_1_t_ag,
                                horas_disponibles=horas_disp_1_t_ag,
                            )
                            guardar_potencia_manual_agente(
                                conn=c_ta_pdf,
                                anio=anio_t_ag,
                                mes=mes_t_ag,
                                codigo_agente=ag_pot_cons_ref,
                                punto_medida=pto_medida_2_t_ag,
                                monto_potencia_usd=monto_manual_2_t_ag if float(monto_manual_2_t_ag or 0.0) > 0 else None,
                                mw_base=mw_base_2_t_ag,
                                horas_disponibles=horas_disp_2_t_ag,
                            )
                            cargar_potencia_manual_cache.clear()
                        ruta_pdf_ta = _llamar_pdf_mensual_todos_seguro(
                            conn=c_ta_pdf,
                            anio=anio_t_ag,
                            mes=mes_t_ag,
                            agentes=ags_a_generar,
                            ruta_logo="logo_cnd.png",
                            elaborado_por=usuario_actual.get("nombre", ""),
                            mw_base_1=mw_base_1_t_ag,
                            horas_disp_1=horas_disp_1_t_ag,
                            pto_1=pto_medida_1_t_ag,
                            mw_base_2=mw_base_2_t_ag,
                            horas_disp_2=horas_disp_2_t_ag,
                            pto_2=pto_medida_2_t_ag,
                            monto_manual_1=monto_man_1_t_eff,
                            monto_manual_2=monto_man_2_t_eff,
                        )
                    finally:
                        _cerrar_conexion_segura(c_ta_pdf)

                    bytes_ta = leer_y_borrar_temporal(ruta_pdf_ta)
                    if bytes_ta:
                        st.session_state["pdf_todos_ag_bytes"] = bytes_ta
                        st.session_state["pdf_todos_ag_nombre"] = os.path.basename(ruta_pdf_ta)

            with col_ta4:
                st.markdown("<br>", unsafe_allow_html=True)
                if "pdf_todos_ag_bytes" in st.session_state:
                    st.download_button(
                        label=f"⬇️ Descargar {st.session_state['pdf_todos_ag_nombre']}",
                        data=st.session_state["pdf_todos_ag_bytes"],
                        file_name=st.session_state["pdf_todos_ag_nombre"],
                        mime="application/pdf",
                        width="stretch",
                        key="dl_pdf_todos_ag",
                        on_click=limpiar_descarga,
                        args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
                    )

            ags_cons_sel = st.multiselect(
                "Agentes Nacionales a Incluir:",
                options=opciones_ags_cons,
                default=default_ags_cons,
                format_func=_fmt_ag_cons,
                key="todos_ag_lista",
                on_change=limpiar_descarga,
                args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
            )

            if ags_cons_sel:
                try:
                    datos_todos_prev = cargar_datos_mensuales_todos_agentes_cache(
                        anio_t_ag, mes_t_ag, tuple(sorted(ags_cons_sel)), "3"
                    )
                    df_t_prev = datos_todos_prev["df_resumen"].copy()
                    if not df_t_prev.empty:
                        fila_tot_t = {"Fecha": "TOTAL"}
                        for col_t in df_t_prev.columns:
                            if col_t == "Fecha":
                                continue
                            if "(US$/MWh)" in col_t or "[US$/MWh]" in col_t:
                                col_mwh_ref = col_t.replace("(US$/MWh)", "(MWh)").replace("[US$/MWh]", "[MWh]")
                                tot_m_ref = df_t_prev[col_mwh_ref].sum() if col_mwh_ref in df_t_prev.columns else 0.0
                                fila_tot_t[col_t] = (
                                    float((df_t_prev[col_t] * df_t_prev[col_mwh_ref]).sum() / tot_m_ref)
                                    if tot_m_ref > 1e-9
                                    else 0.0
                                )
                            else:
                                fila_tot_t[col_t] = float(df_t_prev[col_t].sum())

                        filas_pot_t = _construir_filas_cargo_potencia_6gpanam(
                            columnas=df_t_prev.columns.tolist(),
                            col_etiqueta="Fecha",
                            mw_base_1=mw_base_1_t_ag,
                            horas_disponibles_1=horas_disp_1_t_ag,
                            punto_medida_1=pto_medida_1_t_ag,
                            mw_base_2=mw_base_2_t_ag,
                            horas_disponibles_2=horas_disp_2_t_ag,
                            punto_medida_2=pto_medida_2_t_ag,
                            horas_totales_mes=horas_tot_t_ag,
                            prefijo_agente="3DENEE" if "3DENEE" in [limpiar_codigo(a).upper() for a in ags_cons_sel] else None,
                            monto_manual_1=monto_man_1_t_eff,
                            monto_manual_2=monto_man_2_t_eff,
                        )

                        df_t_prev = pd.concat(
                            [df_t_prev, pd.DataFrame([fila_tot_t]), pd.DataFrame(filas_pot_t)],
                            ignore_index=True,
                        )

                        fmt_dict_t = {
                            col_t: (
                                (lambda v: v if isinstance(v, str) else ("" if v is None or pd.isna(v) or v == "" else f"{float(v):,.3f}"))
                                if ("(MWh)" in col_t or "[MWh]" in col_t)
                                else (lambda v: v if isinstance(v, str) else ("" if v is None or pd.isna(v) or v == "" else f"{float(v):,.2f}"))
                            )
                            for col_t in df_t_prev.columns
                            if col_t != "Fecha"
                        }

                        st.dataframe(
                            df_t_prev.style.format(fmt_dict_t),
                            width="stretch",
                            hide_index=True,
                            height=340,
                        )
                except Exception:
                    st.warning("No fue posible cargar la vista previa consolidada de agentes nacionales.")

        st.divider()

        # ==========================================
        # SECCIÓN: REPORTE MENSUAL OFICIAL CND (PDF CON LOGO)
        # ==========================================
        st.subheader("📄 Reporte Mensual Oficial CND (Impresión PDF con Logo)")
        st.caption("Genera el cuadro diario mensual de energía suministrada por contrato (CF / CNFFF) entre un Agente Nacional y su Contraparte, listo para imprimir en PDF.")

        pares_tcp = cargar_pares_tcp()

        if pares_tcp.empty:
            st.info("Aún no hay registros con Agente Contraparte en `fact_contratos_tcp` para generar el reporte mensual CND.")
        else:
            meses_disponibles = sorted(list({str(f)[:7] for f in fechas_disp}), reverse=True)

            col_cnd1, col_cnd2, col_cnd3, col_cnd4 = st.columns([1.1, 1.4, 1.4, 1.1])
            with col_cnd1:
                mes_sel = st.selectbox("Mes del Reporte (AAAA-MM):", options=meses_disponibles, key="cnd_mes")
                anio_cnd = int(mes_sel.split("-")[0])
                mes_num_cnd = int(mes_sel.split("-")[1])

            with col_cnd2:
                lista_ag_nac = sorted([
                    ag for ag in pares_tcp["agente_nac"].unique().tolist()
                    if limpiar_codigo(ag).upper().startswith("3")
                ])
                if not lista_ag_nac:
                    lista_ag_nac = sorted(pares_tcp["agente_nac"].unique().tolist())
                idx_def_cnd = lista_ag_nac.index("3DENEE") if "3DENEE" in lista_ag_nac else 0
                ag_nac_sel = st.selectbox(
                    "Agente Nacional (Receptor):",
                    options=lista_ag_nac,
                    index=idx_def_cnd,
                    format_func=fmt_ag,
                    key="cnd_ag_nac",
                )

            with col_cnd3:
                lista_cp = sorted(
                    pares_tcp[pares_tcp["agente_nac"] == ag_nac_sel]["contraparte"].unique().tolist()
                )
                cp_sel = st.selectbox(
                    "Agente Contraparte (Suministrador):",
                    options=lista_cp,
                    format_func=fmt_ag,
                    key="cnd_cp",
                )

            with col_cnd4:
                sentido_cnd = st.selectbox(
                    "Sentido:",
                    options=["r - Compra / Suministro Recibido", "i - Venta / Suministro Entregado"],
                    key="cnd_sentido",
                )
                tipo_tr_cnd = sentido_cnd.split(" - ")[0]

            col_nom1, col_nom2, col_nom3 = st.columns(3)
            cp_clean = limpiar_codigo(cp_sel)
            ag_nac_clean = limpiar_codigo(ag_nac_sel)

            nom_default_sumin = limpiar_texto_catalogo(mapa_agentes.get(cp_clean)) or cp_clean
            nom_default_recep = (
                "ENEE"
                if "ENEE" in ag_nac_clean
                else (limpiar_texto_catalogo(mapa_agentes.get(ag_nac_clean)) or ag_nac_clean)
            )
            nom_default_elab = usuario_actual.get("nombre", "")

            with col_nom1:
                nombre_sumin_pdf = st.text_input(
                    "Nombre del Suministrador en el Título PDF:",
                    value=nom_default_sumin,
                    key=f"txt_sumin_{cp_clean}",
                )
            with col_nom2:
                nombre_recep_pdf = st.text_input(
                    "Nombre del Receptor en el Título PDF:",
                    value=nom_default_recep,
                    key=f"txt_recep_{ag_nac_clean}",
                )
            with col_nom3:
                elaborado_por_pdf = st.text_input(
                    "Elaborado por:",
                    value=nom_default_elab,
                    key="txt_elaborado_por_cnd",
                )

            try:
                df_preview_cnd = cargar_df_mensual_cnd_cache(
                    anio_cnd, mes_num_cnd, ag_nac_sel, cp_sel, tipo_tr_cnd
                )
            except Exception:
                df_preview_cnd = pd.DataFrame(columns=["Fecha", "CF_MWh", "CNFFF_MWh", "Total_MWh"])

            col_prev_tbl, col_prev_acc = st.columns([2.3, 1])
            with col_prev_tbl:
                df_prev_show = df_preview_cnd[["Fecha", "CF_MWh", "CNFFF_MWh", "Total_MWh"]].copy()
                fila_tot_cnd = pd.DataFrame([{
                    "Fecha": "Total MWh",
                    "CF_MWh": df_prev_show["CF_MWh"].sum(),
                    "CNFFF_MWh": df_prev_show["CNFFF_MWh"].sum(),
                    "Total_MWh": df_prev_show["Total_MWh"].sum(),
                }])
                df_prev_show = pd.concat([df_prev_show, fila_tot_cnd], ignore_index=True)

                def fmt_dash(v):
                    return f"{v:,.3f}" if v > 0.0004 else "-"

                st.dataframe(
                    df_prev_show.style.format({
                        "CF_MWh": fmt_dash,
                        "CNFFF_MWh": fmt_dash,
                        "Total_MWh": "{:,.3f}",
                    }),
                    width="stretch",
                    hide_index=True,
                    height=310,
                )

            with col_prev_acc:
                st.markdown("**🖨️ Exportar a PDF Institucional**")
                if os.path.exists("logo_cnd.png"):
                    st.success("Logo `logo_cnd.png` detectado en el repositorio.")
                else:
                    st.info("Tip: Sube el logo como `logo_cnd.png` para incluirlo en la esquina superior izquierda.")

                if st.button("📄 Generar PDF Oficial CND", type="primary", width="stretch"):
                    c_pdf = obtener_conexion()
                    try:
                        asegurar_esquema(c_pdf)
                        ruta_pdf = generar_pdf_reporte_cnd(
                            conn=c_pdf,
                            anio=anio_cnd,
                            mes=mes_num_cnd,
                            agente_nacional=ag_nac_sel,
                            agente_contraparte=cp_sel,
                            nombre_suministrador=nombre_sumin_pdf,
                            nombre_receptor=nombre_recep_pdf,
                            tipo_transaccion=tipo_tr_cnd,
                            ruta_logo="logo_cnd.png",
                            elaborado_por=elaborado_por_pdf,
                        )
                    finally:
                        _cerrar_conexion_segura(c_pdf)

                    bytes_cnd = leer_y_borrar_temporal(ruta_pdf)
                    if bytes_cnd:
                        st.session_state["pdf_cnd_bytes"] = bytes_cnd
                        st.session_state["pdf_cnd_nombre"] = os.path.basename(ruta_pdf)

                if "pdf_cnd_bytes" in st.session_state:
                    st.download_button(
                        label=f"⬇️ Descargar {st.session_state['pdf_cnd_nombre']}",
                        data=st.session_state["pdf_cnd_bytes"],
                        file_name=st.session_state["pdf_cnd_nombre"],
                        mime="application/pdf",
                        width="stretch",
                        on_click=limpiar_descarga,
                        args=("pdf_cnd_bytes", "pdf_cnd_nombre"),
                    )

        st.divider()

        # ==========================================
        # REPORTE ANUAL CND: TRANSACCIONES MER (TABLA + GRÁFICAS PDF)
        # ==========================================
        st.subheader("📊 Reporte Anual CND: Transacciones de Energía en el MER (PDF con Gráficas)")
        st.caption(
            f"Consolida de enero hasta el mes seleccionado las compras y ventas (Contratos y Oportunidad) para el área seleccionada ({pais_cod or 'REGIONAL MER'})."
        )

        anios_disponibles = sorted(list({int(str(f)[:4]) for f in fechas_disp}), reverse=True)
        opciones_meses_corte = [
            (1, "01 - Enero"),
            (2, "02 - Febrero"),
            (3, "03 - Marzo"),
            (4, "04 - Abril"),
            (5, "05 - Mayo"),
            (6, "06 - Junio"),
            (7, "07 - Julio"),
            (8, "08 - Agosto"),
            (9, "09 - Septiembre"),
            (10, "10 - Octubre"),
            (11, "11 - Noviembre"),
            (12, "12 - Diciembre"),
        ]

        col_an_sel, col_mes_corte, col_an_btn, col_an_dl = st.columns([0.9, 1.2, 1.2, 1.5])

        with col_an_sel:
            anio_sel_cnd = st.selectbox(
                "Año del Reporte:",
                options=anios_disponibles,
                key="sel_anio_cnd_anual",
                on_change=limpiar_descarga,
                args=("pdf_anual_bytes", "pdf_anual_nombre"),
            )

        with col_mes_corte:
            hoy = datetime.now()
            if anio_sel_cnd == hoy.year and hoy.month > 1:
                idx_mes_default = hoy.month - 2
            else:
                idx_mes_default = 11

            mes_corte_opcion = st.selectbox(
                "Cubrir hasta el mes de:",
                options=opciones_meses_corte,
                index=idx_mes_default,
                format_func=lambda x: x[1],
                key="sel_mes_corte_anual",
                on_change=limpiar_descarga,
                args=("pdf_anual_bytes", "pdf_anual_nombre"),
            )
            mes_hasta_cnd = mes_corte_opcion[0]

        with col_an_btn:
            st.markdown("<br>", unsafe_allow_html=True)
            if st.button("📄 Generar PDF Anual MER", type="primary", width="stretch", key="btn_pdf_anual_mer"):
                c_an = obtener_conexion()
                try:
                    asegurar_esquema(c_an)
                    ruta_pdf_an = generar_pdf_transacciones_anuales_mer(
                        conn=c_an,
                        anio=anio_sel_cnd,
                        pais_filtro=pais_cod,
                        mes_hasta=mes_hasta_cnd,
                        ruta_logo="logo_cnd.png",
                    )
                finally:
                    _cerrar_conexion_segura(c_an)

                bytes_an = leer_y_borrar_temporal(ruta_pdf_an)
                if bytes_an:
                    st.session_state["pdf_anual_bytes"] = bytes_an
                    st.session_state["pdf_anual_nombre"] = os.path.basename(ruta_pdf_an)

        with col_an_dl:
            st.markdown("<br>", unsafe_allow_html=True)
            if "pdf_anual_bytes" in st.session_state:
                st.download_button(
                    label=f"⬇️ Descargar {st.session_state['pdf_anual_nombre']}",
                    data=st.session_state["pdf_anual_bytes"],
                    file_name=st.session_state["pdf_anual_nombre"],
                    mime="application/pdf",
                    width="stretch",
                    key="dl_pdf_anual_mer",
                    on_click=limpiar_descarga,
                    args=("pdf_anual_bytes", "pdf_anual_nombre"),
                )

        try:
            df_anual_prev = cargar_df_anual_mer_cache(anio_sel_cnd, pais_cod, mes_hasta_cnd)
        except Exception:
            df_anual_prev = pd.DataFrame()

        if not df_anual_prev.empty:
            df_anual_show = df_anual_prev[[
                "Fecha",
                "Compras_Contratos",
                "Compras_Oportunidad",
                "Ventas_Contratos",
                "Ventas_Oportunidad",
                "Total_Compras",
                "Total_Ventas",
            ]].rename(columns={
                "Compras_Contratos": "COMPRAS CONTRATOS (MWh)",
                "Compras_Oportunidad": "COMPRAS OPORTUNIDAD (MWh)",
                "Ventas_Contratos": "VENTAS CONTRATOS (MWh)",
                "Ventas_Oportunidad": "VENTAS OPORTUNIDAD (MWh)",
                "Total_Compras": "TOTAL COMPRAS (MWh)",
                "Total_Ventas": "TOTAL VENTAS (MWh)",
            })
            fila_tot_an = pd.DataFrame([{
                "Fecha": "Total",
                "COMPRAS CONTRATOS (MWh)": df_anual_show["COMPRAS CONTRATOS (MWh)"].dropna().sum(),
                "COMPRAS OPORTUNIDAD (MWh)": df_anual_show["COMPRAS OPORTUNIDAD (MWh)"].dropna().sum(),
                "VENTAS CONTRATOS (MWh)": df_anual_show["VENTAS CONTRATOS (MWh)"].dropna().sum(),
                "VENTAS OPORTUNIDAD (MWh)": df_anual_show["VENTAS OPORTUNIDAD (MWh)"].dropna().sum(),
                "TOTAL COMPRAS (MWh)": df_anual_show["TOTAL COMPRAS (MWh)"].dropna().sum(),
                "TOTAL VENTAS (MWh)": df_anual_show["TOTAL VENTAS (MWh)"].dropna().sum(),
            }])
            df_anual_show = pd.concat([df_anual_show, fila_tot_an], ignore_index=True)

            def _fmt_an_web(v):
                if v is None or pd.isna(v):
                    return ""
                if abs(float(v)) < 0.0005:
                    return "-"
                return f"{float(v):,.3f}"

            cols_an_num = [c for c in df_anual_show.columns if c != "Fecha"]
            st.dataframe(
                df_anual_show.style.format({c: _fmt_an_web for c in cols_an_num}),
                width="stretch",
                hide_index=True,
            )

        st.divider()

        # ==========================================
        # TABLA 1: BALANCE HORARIO DE RETIROS E INYECCIONES (3 DECIMALES)
        # ==========================================
        st.subheader(f"📋 Balance Horario de Transacciones ({pais_cod or 'REGIONAL MER'})")
        try:
            df_bal_web, df_tcp_ag, df_top_ag = cargar_tablas_horarias_cache(f_ini, f_fin, pais_cod)
        except Exception:
            df_bal_web = pd.DataFrame(columns=["fecha", "hora", "ret_contratos", "ret_oportunidad", "iny_contratos", "iny_oportunidad"])
            df_tcp_ag = pd.DataFrame()
            df_top_ag = pd.DataFrame()

        df_tabla_web = pd.DataFrame({
            "FECHA": df_bal_web["fecha"].apply(formatear_fecha_corta_es) if not df_bal_web.empty else [],
            "HORA": (df_bal_web["hora"] + ":00") if not df_bal_web.empty else [],
            "RETIROS CONTRATOS (MWh)": df_bal_web["ret_contratos"] if not df_bal_web.empty else [],
            "RETIROS OPORTUNIDAD (MWh)": df_bal_web["ret_oportunidad"] if not df_bal_web.empty else [],
            "TOTAL COMPRAS (MWh)": (df_bal_web["ret_contratos"] + df_bal_web["ret_oportunidad"]) if not df_bal_web.empty else [],
            "INYECCIONES CONTRATOS (MWh)": df_bal_web["iny_contratos"] if not df_bal_web.empty else [],
            "INYECCIONES OPORTUNIDAD (MWh)": df_bal_web["iny_oportunidad"] if not df_bal_web.empty else [],
            "TOTAL VENTAS (MWh)": (df_bal_web["iny_contratos"] + df_bal_web["iny_oportunidad"]) if not df_bal_web.empty else [],
        })

        if not df_tabla_web.empty:
            fila_tot_web = pd.DataFrame([{
                "FECHA": "TOTAL",
                "HORA": "",
                "RETIROS CONTRATOS (MWh)": df_tabla_web["RETIROS CONTRATOS (MWh)"].sum(),
                "RETIROS OPORTUNIDAD (MWh)": df_tabla_web["RETIROS OPORTUNIDAD (MWh)"].sum(),
                "TOTAL COMPRAS (MWh)": df_tabla_web["TOTAL COMPRAS (MWh)"].sum(),
                "INYECCIONES CONTRATOS (MWh)": df_tabla_web["INYECCIONES CONTRATOS (MWh)"].sum(),
                "INYECCIONES OPORTUNIDAD (MWh)": df_tabla_web["INYECCIONES OPORTUNIDAD (MWh)"].sum(),
                "TOTAL VENTAS (MWh)": df_tabla_web["TOTAL VENTAS (MWh)"].sum(),
            }])
            df_tabla_web = pd.concat([df_tabla_web, fila_tot_web], ignore_index=True)

        cols_mwh = [c for c in df_tabla_web.columns if "(MWh)" in c]
        st.dataframe(
            df_tabla_web.style.format({c: "{:,.3f}" for c in cols_mwh}),
            width="stretch",
            hide_index=True,
        )

        col_cv1, col_cv2 = st.columns([1.2, 2.8])
        with col_cv1:
            if st.button("📄 Generar PDF Compra y Venta Regional", type="primary", width="stretch", key="btn_pdf_compra_venta"):
                c_cv = obtener_conexion()
                try:
                    asegurar_esquema(c_cv)
                    ruta_pdf_cv = generar_pdf_informe_compra_venta(
                        conn=c_cv,
                        fecha_inicio=f_ini,
                        fecha_fin=f_fin,
                        pais_filtro=pais_cod,
                        ruta_logo="logo_cnd.png",
                    )
                finally:
                    _cerrar_conexion_segura(c_cv)

                bytes_cv = leer_y_borrar_temporal(ruta_pdf_cv)
                if bytes_cv:
                    st.session_state["pdf_cv_bytes"] = bytes_cv
                    st.session_state["pdf_cv_nombre"] = os.path.basename(ruta_pdf_cv)

        with col_cv2:
            if "pdf_cv_bytes" in st.session_state:
                st.download_button(
                    label=f"⬇️ Descargar {st.session_state['pdf_cv_nombre']}",
                    data=st.session_state["pdf_cv_bytes"],
                    file_name=st.session_state["pdf_cv_nombre"],
                    mime="application/pdf",
                    key="dl_pdf_compra_venta",
                    on_click=limpiar_descarga,
                    args=("pdf_cv_bytes", "pdf_cv_nombre"),
                )

        st.divider()

        # ==========================================
        # TABLA 2: REPORTERÍA HORARIA POR AGENTE Y CONTRAPARTE (TCP Y TOP)
        # ==========================================
        st.subheader(f"🤝 Reportería Horaria por Agente y Contraparte ({pais_cod or 'REGIONAL MER'})")
        tab_ag_tcp_hora, tab_ag_top_hora = st.tabs([
            "📄 Contratos (TCP) - Agente y Contraparte por Hora",
            "⚡ Oportunidad (TOP) - Agente por Hora",
        ])

        with tab_ag_tcp_hora:
            if not df_tcp_ag.empty:
                for col_nom in ("Nombre_Agente", "Nombre_Contraparte"):
                    if col_nom in df_tcp_ag.columns:
                        df_tcp_ag[col_nom] = df_tcp_ag[col_nom].apply(limpiar_texto_catalogo)

                f_col1, f_col2, f_col3 = st.columns(3)
                with f_col1:
                    agentes_tcp_opts = ["TODOS"] + sorted(df_tcp_ag["Agente_Nacional"].unique().tolist())
                    sel_ag_tcp = st.selectbox("Filtrar por Agente Nacional (Col. D):", options=agentes_tcp_opts, key="f_ag_tcp")
                with f_col2:
                    contrapartes_opts = ["TODAS"] + sorted(df_tcp_ag["Agente_Contraparte"].unique().tolist())
                    sel_cp_tcp = st.selectbox("Filtrar por Agente Contraparte (Col. I):", options=contrapartes_opts, key="f_cp_tcp")
                with f_col3:
                    op_tcp_opts = ["TODAS"] + sorted(df_tcp_ag["Operacion"].unique().tolist())
                    sel_op_tcp = st.selectbox("Tipo de Operación:", options=op_tcp_opts, key="f_op_tcp")

                df_tcp_filtrado = df_tcp_ag.copy()
                if sel_ag_tcp != "TODOS":
                    df_tcp_filtrado = df_tcp_filtrado[df_tcp_filtrado["Agente_Nacional"] == sel_ag_tcp]
                if sel_cp_tcp != "TODAS":
                    df_tcp_filtrado = df_tcp_filtrado[df_tcp_filtrado["Agente_Contraparte"] == sel_cp_tcp]
                if sel_op_tcp != "TODAS":
                    df_tcp_filtrado = df_tcp_filtrado[df_tcp_filtrado["Operacion"] == sel_op_tcp]

                if not df_tcp_filtrado.empty:
                    fila_tot_tcp = pd.DataFrame([{
                        "Fecha": "TOTAL",
                        "Hora": "",
                        "Pais": "",
                        "Agente_Nacional": "",
                        "Nombre_Agente": "",
                        "Agente_Contraparte": "",
                        "Nombre_Contraparte": "",
                        "Tipo_Contrato": "",
                        "Tipo_Oferta": "",
                        "Operacion": "",
                        "MWh_Requeridos": df_tcp_filtrado["MWh_Requeridos"].sum(),
                        "MWh_Declarados": df_tcp_filtrado["MWh_Declarados"].sum(),
                        "Precio_ExAnte_USD": df_tcp_filtrado["Precio_ExAnte_USD"].mean(),
                        "MWh_Predespachados": df_tcp_filtrado["MWh_Predespachados"].sum(),
                    }])
                    df_tcp_mostrar = pd.concat([df_tcp_filtrado, fila_tot_tcp], ignore_index=True)

                    st.dataframe(
                        df_tcp_mostrar.style.format({
                            "MWh_Requeridos": "{:,.3f}",
                            "MWh_Declarados": "{:,.3f}",
                            "Precio_ExAnte_USD": "${:,.2f}",
                            "MWh_Predespachados": "{:,.3f}",
                        }),
                        width="stretch",
                        hide_index=True,
                    )
                else:
                    st.info("No hay contratos con esa combinación de filtros.")
            else:
                st.info("No hay registros de contratos (TCP) para la fecha y país seleccionados.")

        with tab_ag_top_hora:
            if not df_top_ag.empty:
                if "Nombre_Agente" in df_top_ag.columns:
                    df_top_ag["Nombre_Agente"] = df_top_ag["Nombre_Agente"].apply(limpiar_texto_catalogo)

                t_col1, t_col2 = st.columns(2)
                with t_col1:
                    agentes_top_opts = ["TODOS"] + sorted(df_top_ag["Agente_Nacional"].unique().tolist())
                    sel_ag_top = st.selectbox("Filtrar por Agente Nacional (Col. D):", options=agentes_top_opts, key="f_ag_top")
                with t_col2:
                    op_top_opts = ["TODAS"] + sorted(df_top_ag["Operacion"].unique().tolist())
                    sel_op_top = st.selectbox("Tipo de Operación:", options=op_top_opts, key="f_op_top")

                df_top_filtrado = df_top_ag.copy()
                if sel_ag_top != "TODOS":
                    df_top_filtrado = df_top_filtrado[df_top_filtrado["Agente_Nacional"] == sel_ag_top]
                if sel_op_top != "TODAS":
                    df_top_filtrado = df_top_filtrado[df_top_filtrado["Operacion"] == sel_op_top]

                if not df_top_filtrado.empty:
                    fila_tot_top = pd.DataFrame([{
                        "Fecha": "TOTAL",
                        "Hora": "",
                        "Pais": "",
                        "Agente_Nacional": "",
                        "Nombre_Agente": "",
                        "Operacion": "",
                        "MWh_Requeridos": df_top_filtrado["MWh_Requeridos"].sum(),
                        "MWh_Declarados": df_top_filtrado["MWh_Declarados"].sum(),
                        "Precio_ExAnte_USD": df_top_filtrado["Precio_ExAnte_USD"].mean(),
                        "MWh_Predespachados": df_top_filtrado["MWh_Predespachados"].sum(),
                    }])
                    df_top_mostrar = pd.concat([df_top_filtrado, fila_tot_top], ignore_index=True)

                    st.dataframe(
                        df_top_mostrar.style.format({
                            "MWh_Requeridos": "{:,.3f}",
                            "MWh_Declarados": "{:,.3f}",
                            "Precio_ExAnte_USD": "${:,.2f}",
                            "MWh_Predespachados": "{:,.3f}",
                        }),
                        width="stretch",
                        hide_index=True,
                    )
                else:
                    st.info("No hay transacciones de oportunidad con esa combinación de filtros.")
            else:
                st.info("No hay registros de oportunidad (TOP) para la fecha y país seleccionados.")

        st.divider()

        # ==========================================
        # CURVA HORARIA DE PRECIOS EX-ANTE
        # ==========================================
        st.subheader("Curva Horaria de Precios Ex-Ante (USD/MWh)")
        if not df_pex.empty:
            etiquetas_disp = sorted(df_pex["Etiqueta_Nodo"].unique().tolist())
            col_sel1, col_sel2 = st.columns([3, 1])
            with col_sel1:
                etiquetas_sel = st.multiselect(
                    "Selecciona uno o varios nodos (deja vacío para ver el promedio del país/región):",
                    options=etiquetas_disp,
                    default=etiquetas_disp[:3] if len(etiquetas_disp) >= 3 else etiquetas_disp,
                    key=f"ms_nodos_{pais_cod or 'ALL'}",
                )
            with col_sel2:
                incluir_prom_graf = st.checkbox("Incluir Promedio País/Región en curva", value=True)

            df_graf = df_pex[df_pex["Etiqueta_Nodo"].isin(etiquetas_sel)] if etiquetas_sel else df_pex

            if df_graf["Fecha"].nunique() > 1 and etiquetas_sel:
                df_graf = df_graf.copy()
                df_graf["Serie"] = df_graf["Fecha"] + " | " + df_graf["Etiqueta_Nodo"]
                curva = df_graf.groupby(["Hora", "Serie"])["Precio_USD"].mean().unstack()
            elif etiquetas_sel:
                curva = df_graf.groupby(["Hora", "Etiqueta_Nodo"])["Precio_USD"].mean().unstack()
            else:
                curva = df_graf.groupby(["Hora", "Fecha"])["Precio_USD"].mean().unstack()

            etiqueta_prom = f"Promedio Todos los Nodos ({pais_cod or 'MER'})"
            if incluir_prom_graf and etiquetas_sel:
                prom_horario_serie = df_pex.groupby("Hora")["Precio_USD"].mean()
                curva[etiqueta_prom] = prom_horario_serie

            st.line_chart(curva)

            with st.expander("🕒 Ver Tabla Detallada de Precios por Hora (Promedio, Mínimo, Máximo y Nodos)", expanded=False):
                resumen_hora = df_pex.groupby("Hora")["Precio_USD"].agg(
                    Nodos_Activos="count",
                    Promedio_General="mean",
                    Minimo_Nodal="min",
                    Maximo_Nodal="max",
                )
                resumen_hora["Nodos_Activos"] = df_pex.groupby("Hora")["Nodo"].nunique()

                if etiquetas_sel:
                    piv_nodos = df_pex[df_pex["Etiqueta_Nodo"].isin(etiquetas_sel)].groupby(["Hora", "Etiqueta_Nodo"])["Precio_USD"].mean().unstack()
                    tabla_horaria = pd.concat([resumen_hora, piv_nodos], axis=1)
                else:
                    tabla_horaria = resumen_hora

                tabla_horaria = tabla_horaria.reset_index().rename(columns={
                    "Hora": "Periodo (Hora)",
                    "Nodos_Activos": "Cant. Nodos",
                    "Promedio_General": f"Promedio {pais_cod or 'MER'} ($/MWh)",
                    "Minimo_Nodal": "Mínimo ($/MWh)",
                    "Maximo_Nodal": "Máximo ($/MWh)",
                })

                fila_prom = {"Periodo (Hora)": "PROMEDIO DÍA", "Cant. Nodos": int(tabla_horaria["Cant. Nodos"].mean())}
                for col_num in tabla_horaria.columns[2:]:
                    fila_prom[col_num] = tabla_horaria[col_num].mean()
                tabla_horaria = pd.concat([tabla_horaria, pd.DataFrame([fila_prom])], ignore_index=True)

                cols_moneda = [c for c in tabla_horaria.columns if c not in ["Periodo (Hora)", "Cant. Nodos"]]
                formato_cols = {c: "${:,.3f}" for c in cols_moneda}
                st.dataframe(
                    tabla_horaria.style.format(formato_cols),
                    width="stretch",
                    hide_index=True,
                )
        else:
            st.warning(f"No se encontraron precios en PEXANTE para el filtro seleccionado ({pais_cod or 'REGIONAL'}).")

        st.divider()

        st.subheader("📥 Exportar Reporte Ejecutivo a Excel")
        col_btn1, col_btn2 = st.columns([1, 2])
        with col_btn1:
            if st.button("Generar Archivo Excel (.xlsx)", type="primary", width="stretch"):
                with st.spinner("Construyendo libro de Excel multi-hoja..."):
                    archivo_xlsx = exportar_reporte_mer(fecha_inicio=f_ini, fecha_fin=f_fin, pais_filtro=pais_cod)
                    bytes_xl = leer_y_borrar_temporal(archivo_xlsx)
                    if bytes_xl:
                        st.session_state["xlsx_bytes"] = bytes_xl
                        st.session_state["xlsx_nombre"] = os.path.basename(archivo_xlsx)

        with col_btn2:
            if "xlsx_bytes" in st.session_state:
                st.download_button(
                    label=f"⬇️ Descargar {st.session_state['xlsx_nombre']}",
                    data=st.session_state["xlsx_bytes"],
                    file_name=st.session_state["xlsx_nombre"],
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    width="stretch",
                    on_click=limpiar_descarga,
                    args=("xlsx_bytes", "xlsx_nombre"),
                )

# ------------------------------------------
# PESTAÑA 2: CATÁLOGO DE NODOS Y AGENTES
# ------------------------------------------
with tab_catalogo:
    st.subheader("🏷️ Catálogo de Nombres Reales (Nodos y Agentes)")
    st.markdown("Los códigos se detectan automáticamente de los archivos `PUB004` y se vinculan con el directorio oficial del MER.")

    if not es_admin:
        st.info(f"🔒 Sesión de **{usuario_actual['nombre']}** (Solo Consulta). Únicamente usuarios administradores pueden editar nombres.")

    subtab_nodos, subtab_agentes, subtab_nac, subtab_cf, subtab_excel_cat = st.tabs([
        "🔌 Catálogo de Nodos Eléctricos",
        "🏢 Catálogo de Agentes MER",
        "🇭🇳 Agentes Nacionales",
        "📜 Contratos Firmes",
        "📤 Importar / Exportar Catálogo Excel",
    ])

    with subtab_nodos:
        filtro_pais_cat = st.selectbox(
            "Filtrar nodos por país:",
            options=["TODOS", "HN", "GT", "SV", "NI", "CR", "PA"],
            index=1 if pais_cod == "HN" else 0,
            key="cat_pais_nodos",
        )
        c_cat_n = obtener_conexion()
        try:
            asegurar_esquema(c_cat_n)
            q_nodos = "SELECT codigo_nodo, pais, nombre_nodo, subestacion, nivel_kv FROM dim_catalogo_nodos"
            p_nodos = []
            if filtro_pais_cat != "TODOS":
                q_nodos += " WHERE pais = ?"
                p_nodos.append(filtro_pais_cat)
            q_nodos += " ORDER BY codigo_nodo"
            df_nodos_cat = ejecutar_consulta_df(q_nodos, c_cat_n, params=p_nodos)
        finally:
            _cerrar_conexion_segura(c_cat_n)

        for col_n in ("nombre_nodo", "subestacion", "nivel_kv"):
            if col_n in df_nodos_cat.columns:
                df_nodos_cat[col_n] = df_nodos_cat[col_n].apply(limpiar_texto_catalogo)

        if es_admin:
            edited_nodos = st.data_editor(
                df_nodos_cat,
                width="stretch",
                hide_index=True,
                disabled=["codigo_nodo", "pais"],
                column_config={
                    "codigo_nodo": st.column_config.TextColumn("Código Nodo EOR"),
                    "pais": st.column_config.TextColumn("País"),
                    "nombre_nodo": st.column_config.TextColumn("Nombre Descriptivo (Ej. Amarateca 230kV)", width="large"),
                    "subestacion": st.column_config.TextColumn("Subestación"),
                    "nivel_kv": st.column_config.TextColumn("Tensión (kV)"),
                },
                key="editor_nodos",
            )

            if st.button("💾 Guardar Cambios en Nodos", type="primary"):
                c_save_n = obtener_conexion()
                try:
                    asegurar_esquema(c_save_n)
                    cur = c_save_n.cursor()
                    for _, row in edited_nodos.iterrows():
                        ejecutar_sql(
                            cur,
                            """
                            UPDATE dim_catalogo_nodos
                            SET nombre_nodo = ?, subestacion = ?, nivel_kv = ?
                            WHERE codigo_nodo = ?
                            """,
                            (
                                limpiar_texto_catalogo(row["nombre_nodo"]),
                                limpiar_texto_catalogo(row["subestacion"]),
                                limpiar_texto_catalogo(row["nivel_kv"]),
                                row["codigo_nodo"],
                            ),
                        )
                    c_save_n.commit()
                    cur.close()
                finally:
                    _cerrar_conexion_segura(c_save_n)
                st.cache_data.clear()
                st.success("✅ Catálogo de nodos actualizado correctamente.")
                st.rerun()
        else:
            st.dataframe(df_nodos_cat, width="stretch", hide_index=True)

    with subtab_agentes:
        c_cat_a = obtener_conexion()
        try:
            asegurar_esquema(c_cat_a)
            df_agentes_cat = ejecutar_consulta_df(
                "SELECT codigo_agente, pais, nombre_agente, tipo_agente FROM dim_catalogo_agentes ORDER BY pais, codigo_agente",
                c_cat_a,
            )
        finally:
            _cerrar_conexion_segura(c_cat_a)

        for col_a in ("nombre_agente", "tipo_agente"):
            if col_a in df_agentes_cat.columns:
                df_agentes_cat[col_a] = df_agentes_cat[col_a].apply(limpiar_texto_catalogo)

        if es_admin:
            edited_agentes = st.data_editor(
                df_agentes_cat,
                width="stretch",
                hide_index=True,
                disabled=["codigo_agente", "pais"],
                column_config={
                    "codigo_agente": st.column_config.TextColumn("Código Agente EOR"),
                    "pais": st.column_config.TextColumn("País"),
                    "nombre_agente": st.column_config.TextColumn("Nombre Empresa / Planta (Ej. PAN-AM GENERATING LIMITED)", width="large"),
                    "tipo_agente": st.column_config.SelectboxColumn("Tipo", options=["", "Generador", "Distribuidor", "Comercializador", "Gran Usuario"]),
                },
                key="editor_agentes",
            )

            if st.button("💾 Guardar Cambios en Agentes", type="primary"):
                c_save_a = obtener_conexion()
                try:
                    asegurar_esquema(c_save_a)
                    cur = c_save_a.cursor()
                    for _, row in edited_agentes.iterrows():
                        ejecutar_sql(
                            cur,
                            """
                            UPDATE dim_catalogo_agentes
                            SET nombre_agente = ?, tipo_agente = ?
                            WHERE codigo_agente = ?
                            """,
                            (
                                limpiar_texto_catalogo(row["nombre_agente"]),
                                limpiar_texto_catalogo(row["tipo_agente"]),
                                row["codigo_agente"],
                            ),
                        )
                    c_save_a.commit()
                    cur.close()
                finally:
                    _cerrar_conexion_segura(c_save_a)
                st.cache_data.clear()
                st.success("✅ Catálogo de agentes actualizado correctamente.")
                st.rerun()
        else:
            st.dataframe(df_agentes_cat, width="stretch", hide_index=True)

    with subtab_nac:
        st.markdown("Agentes nacionales sincronizados automáticamente desde el catálogo del MER (código iniciado con **3**).")
        c_cat_nac = obtener_conexion()
        try:
            asegurar_esquema(c_cat_nac)
            df_nac_cat = ejecutar_consulta_df(
                "SELECT codigo_agente, nombre_agente, COALESCE(activo, 1) AS activo FROM dim_agentes_nacionales ORDER BY codigo_agente",
                c_cat_nac,
            )
            if df_nac_cat.empty:
                inicializar_y_sincronizar_catalogo(c_cat_nac)
                df_nac_cat = ejecutar_consulta_df(
                    "SELECT codigo_agente, nombre_agente, COALESCE(activo, 1) AS activo FROM dim_agentes_nacionales ORDER BY codigo_agente",
                    c_cat_nac,
                )
        finally:
            _cerrar_conexion_segura(c_cat_nac)

        if df_nac_cat.empty:
            df_nac_cat = pd.DataFrame(columns=["codigo_agente", "nombre_agente", "activo"])
        else:
            df_nac_cat["codigo_agente"] = df_nac_cat["codigo_agente"].apply(lambda x: limpiar_codigo(x).upper())
            df_nac_cat["nombre_agente"] = df_nac_cat["nombre_agente"].apply(limpiar_texto_catalogo)
            df_nac_cat["activo"] = df_nac_cat["activo"].apply(lambda x: bool(int(x)) if pd.notna(x) else True)

        if es_admin:
            edited_nac = st.data_editor(
                df_nac_cat,
                width="stretch",
                hide_index=True,
                num_rows="dynamic",
                column_config={
                    "codigo_agente": st.column_config.TextColumn("Código Agente Nacional (Ej. 3DENEE)", required=True),
                    "nombre_agente": st.column_config.TextColumn("Nombre / Razón Social", width="large"),
                    "activo": st.column_config.CheckboxColumn("Activo", default=True),
                },
                key="editor_agentes_nacionales",
            )

            if st.button("💾 Guardar Agentes Nacionales", type="primary", key="btn_save_nac"):
                c_save_nac = obtener_conexion()
                try:
                    asegurar_esquema(c_save_nac)
                    cur = c_save_nac.cursor()
                    codigos_en_tabla = []
                    invalidos = []
                    for _, row in edited_nac.iterrows():
                        cod = limpiar_codigo(row.get("codigo_agente")).upper()
                        if not cod:
                            continue
                        if not cod.startswith("3"):
                            invalidos.append(cod)
                            continue
                        codigos_en_tabla.append(cod)
                        nom = limpiar_texto_catalogo(row.get("nombre_agente"))
                        act_val = 1 if bool(row.get("activo", True)) else 0
                        ejecutar_sql(
                            cur,
                            """
                            INSERT INTO dim_agentes_nacionales (codigo_agente, nombre_agente, activo)
                            VALUES (?, ?, ?)
                            ON CONFLICT (codigo_agente) DO UPDATE SET
                                nombre_agente = excluded.nombre_agente,
                                activo = excluded.activo
                            """,
                            (cod, nom, act_val),
                        )
                    if codigos_en_tabla:
                        placeholders = ", ".join(["?"] * len(codigos_en_tabla))
                        ejecutar_sql(
                            cur,
                            f"DELETE FROM dim_agentes_nacionales WHERE codigo_agente NOT IN ({placeholders})",
                            tuple(codigos_en_tabla),
                        )
                    else:
                        ejecutar_sql(cur, "DELETE FROM dim_agentes_nacionales")
                    c_save_nac.commit()
                    cur.close()
                finally:
                    _cerrar_conexion_segura(c_save_nac)
                st.cache_data.clear()
                if invalidos:
                    st.warning(f"Se omitieron códigos que no inician con '3': {', '.join(invalidos)}")
                st.success("✅ Tabla de agentes nacionales actualizada.")
                st.rerun()
        else:
            st.dataframe(df_nac_cat, width="stretch", hide_index=True)

    with subtab_cf:
        st.markdown("Asigna cada **Código Contrato Firme** (ej. `CF13M0000704`) a su agente nacional titular para evitar declaraciones cruzadas.")
        c_cat_cf = obtener_conexion()
        try:
            asegurar_esquema(c_cat_cf)
            df_cf_cat = ejecutar_consulta_df(
                """
                SELECT codigo_contrato_firme, agente_autorizado,
                       COALESCE(agente_contraparte, '') AS agente_contraparte,
                       COALESCE(descripcion, '') AS descripcion,
                       COALESCE(activo, 1) AS activo
                  FROM dim_contratos_firmes
                 ORDER BY codigo_contrato_firme
                """,
                c_cat_cf,
            )
        finally:
            _cerrar_conexion_segura(c_cat_cf)

        if df_cf_cat.empty:
            df_cf_cat = pd.DataFrame(columns=["codigo_contrato_firme", "agente_autorizado", "agente_contraparte", "descripcion", "activo"])
        else:
            df_cf_cat["codigo_contrato_firme"] = df_cf_cat["codigo_contrato_firme"].apply(lambda x: limpiar_codigo(x).upper())
            df_cf_cat["agente_autorizado"] = df_cf_cat["agente_autorizado"].apply(lambda x: limpiar_codigo(x).upper())
            df_cf_cat["agente_contraparte"] = df_cf_cat["agente_contraparte"].apply(lambda x: limpiar_codigo(x).upper())
            df_cf_cat["descripcion"] = df_cf_cat["descripcion"].apply(limpiar_texto_catalogo)
            df_cf_cat["activo"] = df_cf_cat["activo"].apply(lambda x: bool(int(x)) if pd.notna(x) else True)

        if es_admin:
            edited_cf = st.data_editor(
                df_cf_cat,
                width="stretch",
                hide_index=True,
                num_rows="dynamic",
                column_config={
                    "codigo_contrato_firme": st.column_config.TextColumn("Código Contrato Firme", required=True),
                    "agente_autorizado": st.column_config.TextColumn("Agente Titular (Ej. 3DENEE)", required=True),
                    "agente_contraparte": st.column_config.TextColumn("Contraparte (Opcional)"),
                    "descripcion": st.column_config.TextColumn("Descripción", width="large"),
                    "activo": st.column_config.CheckboxColumn("Activo", default=True),
                },
                key="editor_contratos_firmes",
            )

            if st.button("💾 Guardar Contratos Firmes", type="primary", key="btn_save_cf"):
                c_save_cf = obtener_conexion()
                try:
                    asegurar_esquema(c_save_cf)
                    cur = c_save_cf.cursor()
                    cods_cf = []
                    for _, row in edited_cf.iterrows():
                        cod_cf = limpiar_codigo(row.get("codigo_contrato_firme")).upper()
                        ag_tit = limpiar_codigo(row.get("agente_autorizado")).upper()
                        if not cod_cf or not ag_tit:
                            continue
                        cods_cf.append(cod_cf)
                        ag_cp = limpiar_codigo(row.get("agente_contraparte")).upper()
                        desc = limpiar_texto_catalogo(row.get("descripcion"))
                        act_val = 1 if bool(row.get("activo", True)) else 0
                        ejecutar_sql(
                            cur,
                            """
                            INSERT INTO dim_contratos_firmes (codigo_contrato_firme, agente_autorizado, agente_contraparte, descripcion, activo)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT (codigo_contrato_firme) DO UPDATE SET
                                agente_autorizado = excluded.agente_autorizado,
                                agente_contraparte = excluded.agente_contraparte,
                                descripcion = excluded.descripcion,
                                activo = excluded.activo
                            """,
                            (cod_cf, ag_tit, ag_cp, desc, act_val),
                        )
                    if cods_cf:
                        placeholders_cf = ", ".join(["?"] * len(cods_cf))
                        ejecutar_sql(
                            cur,
                            f"DELETE FROM dim_contratos_firmes WHERE codigo_contrato_firme NOT IN ({placeholders_cf})",
                            tuple(cods_cf),
                        )
                    else:
                        ejecutar_sql(cur, "DELETE FROM dim_contratos_firmes")
                    c_save_cf.commit()
                    cur.close()
                finally:
                    _cerrar_conexion_segura(c_save_cf)
                st.cache_data.clear()
                st.success("✅ Catálogo de contratos firmes actualizado.")
                st.rerun()
        else:
            st.dataframe(df_cf_cat, width="stretch", hide_index=True)

    with subtab_excel_cat:
        st.markdown("Descarga el catálogo actual a Excel para consulta o edición.")
        cat_bytes = construir_libro_catalogo_cache()

        st.download_button(
            label="⬇️ Descargar Plantilla_Catalogo_MER.xlsx",
            data=cat_bytes,
            file_name="Plantilla_Catalogo_MER.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        if es_admin:
            archivo_cat_up = st.file_uploader("Subir Plantilla_Catalogo_MER.xlsx completada", type=["xlsx"])
            if archivo_cat_up and st.button("⬆️ Actualizar Catálogo desde Excel"):
                if len(archivo_cat_up.getvalue()) > MAX_BYTES_DECL:
                    st.error("⛔ El archivo supera el límite de 10 MB.")
                    st.stop()
                xl_cat = pd.ExcelFile(archivo_cat_up, engine="openpyxl")
                c_up_cat = obtener_conexion()
                try:
                    asegurar_esquema(c_up_cat)
                    cur = c_up_cat.cursor()
                    if "Nodos" in xl_cat.sheet_names:
                        df_n_up = pd.read_excel(xl_cat, sheet_name="Nodos", engine="openpyxl").fillna("")
                        for _, r in df_n_up.iterrows():
                            ejecutar_sql(
                                cur,
                                """
                                INSERT INTO dim_catalogo_nodos (codigo_nodo, pais, nombre_nodo, subestacion, nivel_kv)
                                VALUES (?, ?, ?, ?, ?)
                                ON CONFLICT(codigo_nodo) DO UPDATE SET
                                    nombre_nodo=excluded.nombre_nodo,
                                    subestacion=excluded.subestacion,
                                    nivel_kv=excluded.nivel_kv
                                """,
                                (
                                    limpiar_codigo(r["codigo_nodo"]),
                                    limpiar_texto_catalogo(r["pais"]),
                                    limpiar_texto_catalogo(r["nombre_nodo"]),
                                    limpiar_texto_catalogo(r["subestacion"]),
                                    limpiar_texto_catalogo(r["nivel_kv"]),
                                ),
                            )
                    if "Agentes" in xl_cat.sheet_names:
                        df_a_up = pd.read_excel(xl_cat, sheet_name="Agentes", engine="openpyxl").fillna("")
                        for _, r in df_a_up.iterrows():
                            ejecutar_sql(
                                cur,
                                """
                                INSERT INTO dim_catalogo_agentes (codigo_agente, pais, nombre_agente, tipo_agente)
                                VALUES (?, ?, ?, ?)
                                ON CONFLICT(codigo_agente) DO UPDATE SET
                                    nombre_agente=excluded.nombre_agente,
                                    tipo_agente=excluded.tipo_agente
                                """,
                                (
                                    limpiar_codigo(r["codigo_agente"]),
                                    limpiar_texto_catalogo(r["pais"]),
                                    limpiar_texto_catalogo(r["nombre_agente"]),
                                    limpiar_texto_catalogo(r["tipo_agente"]),
                                ),
                            )
                    c_up_cat.commit()
                    cur.close()
                finally:
                    _cerrar_conexion_segura(c_up_cat)
                st.cache_data.clear()
                st.success("✅ Catálogo importado exitosamente desde Excel.")
                st.rerun()

# ------------------------------------------
# PESTAÑA 3: INGRESO DE ARCHIVOS (SOLO ADMIN)
# ------------------------------------------
if es_admin and tab_ingesta is not None:
    with tab_ingesta:
        st.subheader("Cargar Predespachos Regionales (PUB004-*.zip)")
        st.markdown("""
        Arrastra aquí los archivos `.zip` descargados del EOR (máx. 25 MB por archivo). El sistema detectará automáticamente:
- **Nuevos días operativos** (`[NUEVO]`)
- **Modificaciones o redespachos** publicados más tarde (`[UPDATE]`), reemplazando las versiones obsoletas.
- **Archivos ya existentes o más antiguos** (`[SKIP]`), omitiéndolos para proteger las versiones vigentes.
        """)

        archivos_subidos = st.file_uploader(
            "Selecciona o arrastra tus archivos PUB004-PRE-*.zip",
            type=["zip"],
            accept_multiple_files=True,
            key=f"uploader_zip_{st.session_state['uploader_zip_key']}",
        )

        if archivos_subidos:
            archivos_validos = []
            for up_file in archivos_subidos:
                raw_z = bytes(up_file.getbuffer())
                if len(raw_z) > MAX_BYTES_ZIP:
                    st.error(f"⛔ '{up_file.name}' supera el límite de 25 MB y fue omitido.")
                    continue
                ok_zip, motivo_zip = validar_zip_seguro(raw_z)
                if not ok_zip:
                    st.error(f"⛔ '{up_file.name}' rechazado: {motivo_zip}")
                    continue
                archivos_validos.append((up_file.name, raw_z))

            if archivos_validos:
                st.info(f"{len(archivos_validos)} archivo(s) listo(s) para procesar.")
                if st.button("🚀 Procesar y Guardar en Base de Datos", type="primary"):
                    log_buffer = io.StringIO()
                    barra = st.progress(0, text="Iniciando procesamiento...")
                    t0 = time.perf_counter()

                    entradas_xlsx = []
                    for _fname, raw_z in archivos_validos:
                        with zipfile.ZipFile(io.BytesIO(raw_z), "r") as zf:
                            for info in zf.infolist():
                                if info.filename.lower().endswith(".xlsx") and not info.filename.startswith("__MACOSX"):
                                    nombre_interno = os.path.basename(info.filename)
                                    ts_eor = obtener_timestamp_real_eor(info, nombre_interno)
                                    entradas_xlsx.append((nombre_interno, zf.read(info.filename), ts_eor))

                    total_xl = max(len(entradas_xlsx), 1)
                    c_ing = obtener_conexion()
                    error_ing = None
                    try:
                        asegurar_esquema(c_ing)
                        inicializar_bd(c_ing)
                        asegurar_tablas_potencia(c_ing)
                        with contextlib.redirect_stdout(log_buffer):
                            if not entradas_xlsx:
                                print("[AVISO] Los ZIP seleccionados no contienen archivos .xlsx")
                            for idx_xl, (nom_xl, bytes_xl, ts_eor) in enumerate(entradas_xlsx, start=1):
                                barra.progress(
                                    min(0.85, idx_xl / total_xl * 0.85),
                                    text=f"Procesando ({idx_xl}/{len(entradas_xlsx)}): {nom_xl}...",
                                )
                                procesar_excel_en_memoria(c_ing, nom_xl, bytes_xl, ts_eor)

                            barra.progress(0.90, text="Sincronizando catálogo de nodos y agentes...")
                            inicializar_y_sincronizar_catalogo(c_ing)
                            elapsed = time.perf_counter() - t0
                            print(f"[TIEMPO TOTAL] {elapsed:.2f} s")
                    except Exception:
                        try:
                            c_ing.rollback()
                        except Exception:
                            pass
                        error_ing = traceback.format_exc()
                        print(f"[ERROR INGESTA]\n{error_ing}", flush=True)
                    finally:
                        _cerrar_conexion_segura(c_ing)

                    barra.progress(1.0, text="¡Completado!")
                    st.session_state["ultimo_log_ingesta"] = log_buffer.getvalue().strip()
                    if error_ing:
                        st.session_state["ultimo_error_ingesta"] = error_ing
                    else:
                        st.session_state.pop("ultimo_error_ingesta", None)
                    st.cache_data.clear()
                    st.session_state["uploader_zip_key"] += 1
                    st.rerun()

        if "ultimo_error_ingesta" in st.session_state:
            st.error("❌ Ocurrió un error al procesar el archivo ZIP:")
            st.code(st.session_state["ultimo_error_ingesta"], language="text")

        if "ultimo_log_ingesta" in st.session_state:
            if "ultimo_error_ingesta" not in st.session_state:
                st.success("✅ ¡Sincronización completada y catálogo actualizado!")
            if st.session_state["ultimo_log_ingesta"]:
                st.code(st.session_state["ultimo_log_ingesta"], language="text")
            elif "ultimo_error_ingesta" not in st.session_state:
                st.warning("No se encontraron archivos válidos con patrón PUB004-*.xlsx dentro del ZIP.")

        st.divider()

        st.subheader("Cargar Ofertas de Contratos (Nodo, Disponibilidad y Precio US$/MWh)")
        st.caption(
            "Sube aquí los archivos semanales de oferta (.xlsx, ej. `PNM02112026S_Prados.xlsx`, `PNM02112026S_Copan.xlsx`), donde ya viene la disponibilidad junto con el nodo y el precio horario (`COSTO VG`)."
        )
        archivos_ofertas = st.file_uploader(
            "Selecciona o arrastra los archivos de oferta (.xlsx)",
            type=["xlsx"],
            accept_multiple_files=True,
            key=f"uploader_ofertas_{st.session_state['uploader_ofertas_key']}",
        )
        if archivos_ofertas:
            if st.button("🏷️ Procesar y Guardar Ofertas", type="primary", key="btn_procesar_ofertas_mer"):
                c_of = obtener_conexion()
                try:
                    asegurar_esquema(c_of)
                    res_of = cargar_ofertas_excel(c_of, archivos_ofertas)
                finally:
                    _cerrar_conexion_segura(c_of)
                st.cache_data.clear()
                st.session_state["uploader_ofertas_key"] += 1
                st.success(
                    f"✅ Ofertas guardadas: {res_of['filas_cargadas']} registros horarios | "
                    f"Nodos: {', '.join(res_of['nodos'])}"
                )
                st.rerun()

# ------------------------------------------
# PESTAÑA 4: AUDITORÍA DEL HISTORIAL
# ------------------------------------------
if tab_auditoria is not None:
    with tab_auditoria:
        st.subheader("Estado Actual de la Base de Datos Histórica")
        if tiene_datos:
            df_resumen_dias, df_detalle = cargar_auditoria_cache()
            st.dataframe(df_resumen_dias, width="stretch", hide_index=True)

            st.markdown("#### Detalle de Archivos Oficiales Vigentes")
            st.dataframe(df_detalle, width="stretch", hide_index=True)
        else:
            st.info("No hay archivos registrados en la auditoría todavía.")
    return (mw_calculo * tarifa_potencia * 1000.0) / (24.0 * dias_mes)
