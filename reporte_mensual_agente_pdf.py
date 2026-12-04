import os
import re
import calendar
import unicodedata
from datetime import datetime
import pandas as pd

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.units import mm
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.platypus import (
    SimpleDocTemplate,
    Table,
    TableStyle,
    Paragraph,
    Spacer,
    Image,
)
from reportlab.lib.utils import ImageReader

from db_mer import ejecutar_consulta_df, ejecutar_sql, es_postgres, ESQUEMA_PG
from catalogo_oficial_mer import DIRECTORIO_AGENTES_MER
import ofertas_mer as _ofertas_mod
from potencia_mer import (
    TARIFA_POTENCIA_6GPANAM,
    calcular_potencia_mensual_bd,
)

obtener_mapa_precios_ofertas = getattr(
    _ofertas_mod,
    "obtener_mapa_precios_ofertas",
    lambda conn, fecha_inicio=None, fecha_fin=None: ({}, {}),
)
obtener_mapa_asociaciones_ofertas = getattr(
    _ofertas_mod,
    "obtener_mapa_asociaciones_ofertas",
    lambda conn: {},
)
expandir_alias_nodo = getattr(
    _ofertas_mod,
    "expandir_alias_nodo",
    lambda nodo, nodos_disponibles=None: [nodo] if nodo else [],
)
canonizar_nodo_oferta = getattr(
    _ofertas_mod,
    "canonizar_nodo_oferta",
    lambda nodo: str(nodo or "").upper().strip(),
)

MESES_CORTO_ES = {
    1: "Ene",
    2: "Feb",
    3: "Mar",
    4: "Abr",
    5: "May",
    6: "Jun",
    7: "Jul",
    8: "Ago",
    9: "Sep",
    10: "Oct",
    11: "Nov",
    12: "Dic",
}

MESES_LARGO_ES = {
    1: "Enero",
    2: "Febrero",
    3: "Marzo",
    4: "Abril",
    5: "Mayo",
    6: "Junio",
    7: "Julio",
    8: "Agosto",
    9: "Septiembre",
    10: "Octubre",
    11: "Noviembre",
    12: "Diciembre",
}


def _tbl(conn, nombre_tabla: str) -> str:
    if es_postgres(conn) and "." not in nombre_tabla:
        return f"{ESQUEMA_PG}.{nombre_tabla}"
    return nombre_tabla


def _sin_tildes(texto):
    if not texto:
        return ""
    norm = unicodedata.normalize("NFKD", str(texto))
    return "".join(ch for ch in norm if not unicodedata.combining(ch))


def _limpiar_str(val):
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "none", "null", "<na>"):
        return ""
    if s.endswith(".0"):
        s = s[:-2]
    return s


def _normalizar_hora_corta(val):
    """Extrae la hora (00..23) evitando capturar el año en cadenas 'YYYY-MM-DD HH:MM:SS'."""
    if isinstance(val, (datetime, pd.Timestamp)):
        return f"{val.hour:02d}"
    s = _limpiar_str(val)
    if not s:
        return "00"
    s_sin_fecha = re.sub(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}[\sT]*", "", s)
    s_sin_fecha = re.sub(r"^\d{1,2}[-/]\d{1,2}[-/]\d{2,4}[\sT]*", "", s_sin_fecha).strip()

    m_hm = re.search(r"(\d{1,2}):\d{2}", s_sin_fecha)
    if m_hm:
        h = int(m_hm.group(1))
        if h == 24:
            h = 0
        if 0 <= h <= 23:
            return f"{h:02d}"

    m = re.match(r"^(\d{1,2})$", s_sin_fecha)
    if m:
        h = int(m.group(1))
        if h == 24:
            h = 0
        if 0 <= h <= 23:
            return f"{h:02d}"
    return "00"


def _claves_hora(val):
    """Genera las tres variantes de hora ('HH', 'HH:00', 'HH:00:00') para cruce seguro."""
    h_raw = _normalizar_hora_corta(val)
    return (h_raw, f"{h_raw}:00", f"{h_raw}:00:00")


def _variantes_nodo_estricto(codigo):
    """Variantes normalizadas (sin tildes) de un nodo/punto sin promediar distintos nodos."""
    c = _sin_tildes(_limpiar_str(codigo)).upper()
    if not c:
        return []
    variantes = [c]
    can = _sin_tildes(_limpiar_str(canonizar_nodo_oferta(c))).upper()
    if can and can not in variantes:
        variantes.append(can)
    sin_sep = re.sub(r"[^A-Z0-9]", "", c)
    if sin_sep and sin_sep not in variantes:
        variantes.append(sin_sep)
    con_guion = re.sub(r"[^A-Z0-9]+", "_", c).strip("_")
    if con_guion and con_guion not in variantes:
        variantes.append(con_guion)
    for tramo in re.split(r"[^A-Z0-9]+", c):
        if len(tramo) >= 3 and tramo not in variantes:
            variantes.append(tramo)
    return variantes


def _candidatos_nodo_mensual(nodo_objetivo, nodos_disponibles=None):
    can = canonizar_nodo_oferta(nodo_objetivo)
    expandidos = expandir_alias_nodo(nodo_objetivo, nodos_disponibles=nodos_disponibles)
    base_lista = [can, nodo_objetivo] + (list(expandidos) if expandidos else [])
    out = []
    for nd in base_lista:
        if not nd:
            continue
        for var in _variantes_nodo_estricto(nd):
            if var and var not in out:
                out.append(var)
    return out


def _resolver_nodo_objetivo(tipo, contraparte, punto, mapa_asociaciones):
    """Resuelve el nodo de oferta asociado a un registro de contrato."""
    t_low = _sin_tildes(_limpiar_str(tipo)).lower()
    cp = _sin_tildes(_limpiar_str(contraparte)).upper()
    pto = _sin_tildes(_limpiar_str(punto)).upper()

    candidatos = [
        f"{t_low}|{cp}|{pto}".upper(),
        f"{cp}|{pto}".upper(),
        pto,
        cp,
    ]
    if isinstance(mapa_asociaciones, dict):
        for k in candidatos:
            if k and k in mapa_asociaciones and mapa_asociaciones[k]:
                return _sin_tildes(_limpiar_str(mapa_asociaciones[k])).upper()
    return canonizar_nodo_oferta(pto) or pto


def _asegurar_columnas_mensual(conn):
    """Garantiza compatibilidad de columnas en fact_contratos_tcp y fact_oportunidad_top."""
    try:
        conn.rollback()
    except Exception:
        pass

    cur = conn.cursor()
    try:
        if es_postgres(conn):
            cur.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'mer'
                  AND table_name = 'fact_contratos_tcp'
                """
            )
            cols_tcp = {r[0].lower() for r in cur.fetchall()}
            if "punto_medida" not in cols_tcp:
                ejecutar_sql(cur, "ALTER TABLE mer.fact_contratos_tcp ADD COLUMN punto_medida TEXT DEFAULT ''")

            cur.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'mer'
                  AND table_name = 'fact_oportunidad_top'
                """
            )
            cols_top = {r[0].lower() for r in cur.fetchall()}
            if "precio_exante" not in cols_top:
                ejecutar_sql(cur, "ALTER TABLE mer.fact_oportunidad_top ADD COLUMN precio_exante REAL DEFAULT 0.0")
        else:
            cur.execute("PRAGMA table_info(fact_contratos_tcp)")
            cols_tcp = {str(r[1]).lower() for r in cur.fetchall()}
            if "punto_medida" not in cols_tcp:
                ejecutar_sql(cur, "ALTER TABLE fact_contratos_tcp ADD COLUMN punto_medida TEXT DEFAULT ''")

            cur.execute("PRAGMA table_info(fact_oportunidad_top)")
            cols_top = {str(r[1]).lower() for r in cur.fetchall()}
            if "precio_exante" not in cols_top:
                ejecutar_sql(cur, "ALTER TABLE fact_oportunidad_top ADD COLUMN precio_exante REAL DEFAULT 0.0")

        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        cur.close()


def asegurar_tabla_potencia_manual(conn):
    """Crea la tabla para guardar ajustes manuales de Cargo por Potencia por mes, agente y nodo."""
    try:
        conn.rollback()
    except Exception:
        pass
    tbl_pot = _tbl(conn, "config_potencia_mensual_agente")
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
                monto_potencia_usd REAL,
                mw_base REAL,
                horas_disponibles REAL,
                actualizado_en TEXT,
                PRIMARY KEY (anio, mes, codigo_agente, punto_medida)
            )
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
    asegurar_tabla_potencia_manual(conn)
    tbl_pot = _tbl(conn, "config_potencia_mensual_agente")
    ag_cod = _limpiar_str(codigo_agente).upper()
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
        except Exception:
            pass
        return {}

    res = {}
    if not df.empty:
        for _, r in df.iterrows():
            pto = _limpiar_str(r.get("punto_medida")).upper()
            if not pto:
                continue
            m_val = r.get("monto_potencia_usd")
            res[pto] = {
                "monto_potencia_usd": float(m_val) if m_val is not None and not pd.isna(m_val) else None,
                "mw_base": float(r.get("mw_base")) if r.get("mw_base") is not None and not pd.isna(r.get("mw_base")) else None,
                "horas_disponibles": float(r.get("horas_disponibles")) if r.get("horas_disponibles") is not None and not pd.isna(r.get("horas_disponibles")) else None,
            }
    return res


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
    tbl_pot = _tbl(conn, "config_potencia_mensual_agente")
    ag_cod = _limpiar_str(codigo_agente).upper()
    pto = _limpiar_str(punto_medida).upper()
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
                    float(monto_potencia_usd),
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


def _obtener_mapa_agentes(conn):
    mapa = {
        _limpiar_str(cod).upper(): _limpiar_str(nom)
        for cod, (nom, _) in DIRECTORIO_AGENTES_MER.items()
    }
    try:
        tbl_ag = _tbl(conn, "dim_catalogo_agentes")
        df_ag = ejecutar_consulta_df(
            f"SELECT codigo_agente, nombre_agente FROM {tbl_ag}",
            conn,
        )
        for _, r in df_ag.iterrows():
            cod = _limpiar_str(r.get("codigo_agente")).upper()
            nom = _limpiar_str(r.get("nombre_agente"))
            if cod and nom:
                mapa[cod] = nom
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    return mapa


def _indexar_ofertas_mensual(por_fh_raw, por_h_raw):
    """Indexa ofertas por variante de nodo y formato horario ('HH', 'HH:00', 'HH:00:00')."""
    por_fh = {}
    por_h = {}
    nodos_detectados = set()
    fechas_por_nodo = {}

    if isinstance(por_fh_raw, dict):
        for (nodo, f_op, h_str), pr in por_fh_raw.items():
            try:
                val = float(pr or 0.0)
            except Exception:
                continue
            nodo_u = _sin_tildes(_limpiar_str(nodo)).upper()
            if nodo_u:
                nodos_detectados.add(nodo_u)
            f_clean = _limpiar_str(f_op)[:10]
            horas_k = _claves_hora(h_str)
            for var in _variantes_nodo_estricto(nodo_u):
                if f_clean:
                    fechas_por_nodo.setdefault(var, set()).add(f_clean)
                for hk in horas_k:
                    if f_clean:
                        por_fh[(var, f_clean, hk)] = val
                    if (var, hk) not in por_h:
                        por_h[(var, hk)] = val

    if isinstance(por_h_raw, dict):
        for (nodo, h_str), pr in por_h_raw.items():
            try:
                val = float(pr or 0.0)
            except Exception:
                continue
            nodo_u = _sin_tildes(_limpiar_str(nodo)).upper()
            if nodo_u:
                nodos_detectados.add(nodo_u)
            horas_k = _claves_hora(h_str)
            for var in _variantes_nodo_estricto(nodo_u):
                for hk in horas_k:
                    if (var, hk) not in por_h:
                        por_h[(var, hk)] = val

    return {
        "por_fh": por_fh,
        "por_h": por_h,
        "nodos": sorted(nodos_detectados),
        "fechas_por_nodo": fechas_por_nodo,
    }


def _obtener_mapa_precios_ofertas_mensual(conn, f_ini, f_fin):
    """Consulta dim_precios_ofertas_horarios para el rango mensual."""
    try:
        por_fh_raw, por_h_raw = obtener_mapa_precios_ofertas(
            conn, fecha_inicio=f_ini, fecha_fin=f_fin
        )
        if not por_fh_raw and not por_h_raw:
            por_fh_raw, por_h_raw = obtener_mapa_precios_ofertas(conn)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        por_fh_raw, por_h_raw = {}, {}

    return _indexar_ofertas_mensual(por_fh_raw, por_h_raw)


def _resolver_precio_registro_mensual(tipo, contraparte, punto, fecha_str, hora_str, mapa_ofertas, mapa_asociaciones):
    """Resuelve el precio en US$/MWh para un registro diario/horario usando el nodo asociado."""
    horas_k = _claves_hora(hora_str)
    nodo_obj = _resolver_nodo_objetivo(tipo, contraparte, punto, mapa_asociaciones)
    nodos_bd = mapa_ofertas.get("nodos", []) if isinstance(mapa_ofertas, dict) else []
    vars_nodo = _candidatos_nodo_mensual(nodo_obj, nodos_disponibles=nodos_bd)
    for extra in _candidatos_nodo_mensual(punto, nodos_disponibles=nodos_bd):
        if extra not in vars_nodo:
            vars_nodo.append(extra)

    p_fh = mapa_ofertas.get("por_fh") or {}
    p_h = mapa_ofertas.get("por_h") or {}
    fechas_nodo = mapa_ofertas.get("fechas_por_nodo") or {}

    for v in vars_nodo:
        if fecha_str:
            for hk in horas_k:
                if (v, fecha_str, hk) in p_fh:
                    return float(p_fh[(v, fecha_str, hk)] or 0.0)

    tiene_fecha_explicita = any(fecha_str in fechas_nodo.get(v, ()) for v in vars_nodo)
    if not tiene_fecha_explicita:
        for v in vars_nodo:
            for hk in horas_k:
                if (v, hk) in p_h:
                    return float(p_h[(v, hk)] or 0.0)

    return 0.0


def _crear_logo_cnd_ajustado(ruta_logo, alto_objetivo=11.5 * mm, max_ancho=56 * mm):
    if not ruta_logo or not os.path.exists(ruta_logo):
        return ""
    try:
        ir = ImageReader(ruta_logo)
        iw, ih = ir.getSize()
        if not iw or not ih:
            return ""
        aspecto = float(iw) / float(ih)
        h = float(alto_objetivo)
        w = h * aspecto
        if w > float(max_ancho):
            w = float(max_ancho)
            h = w / aspecto
        img = Image(ruta_logo, width=w, height=h)
        img.hAlign = "LEFT"
        return img
    except Exception:
        return ""


def _formatear_fecha_corta_es(fecha_iso):
    dt = datetime.strptime(str(fecha_iso)[:10], "%Y-%m-%d")
    return f"{dt.day:02d}-{MESES_CORTO_ES[dt.month]}-{str(dt.year)[2:]}"


def _calcular_potencia_nodo(
    conn,
    anio,
    mes,
    codigo_nodo,
    mw_base=0.0,
    horas_disponibles=None,
    monto_manual_usd=None,
    codigo_agente=None,
):
    """
    Calcula el cargo por potencia del mes:
    1. Si existe `monto_manual_usd > 0` (por parámetro o guardado en BD), usa ese monto exacto.
    2. Si se especifica `horas_disponibles`, calcula con esas horas.
    3. Caso contrario, calcula automáticamente desde BD.
    """
    anio_i = int(anio)
    mes_i = int(mes)
    horas_tot = float(calendar.monthrange(anio_i, mes_i)[1] * 24)
    mw_b = float(mw_base or 0.0)
    tarifa = float(TARIFA_POTENCIA_6GPANAM)

    monto_eff = monto_manual_usd
    if (monto_eff is None or float(monto_eff) <= 0.0) and codigo_agente:
        overrides = obtener_potencia_manual_agente(conn, anio_i, mes_i, codigo_agente)
        reg_ov = overrides.get(_limpiar_str(codigo_nodo).upper())
        if reg_ov and reg_ov.get("monto_potencia_usd") and float(reg_ov["monto_potencia_usd"]) > 0.0:
            monto_eff = float(reg_ov["monto_potencia_usd"])

    if monto_eff is not None and float(monto_eff) > 0.0:
        total_usd = float(monto_eff)
        mw_pagar = (total_usd / tarifa) if tarifa > 0 else 0.0
        return mw_pagar, tarifa, total_usd

    if horas_disponibles is not None:
        horas_disp = max(0.0, min(float(horas_disponibles), horas_tot))
        factor = horas_disp / horas_tot if horas_tot > 0 else 1.0
        mw_pagar = mw_b * factor
        total_usd = mw_pagar * tarifa
        return mw_pagar, tarifa, total_usd

    try:
        info_bd = calcular_potencia_mensual_bd(
            conn=conn,
            anio=anio_i,
            mes=mes_i,
            punto_medida=codigo_nodo,
            mw_base_default=mw_b,
        )
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        info_bd = {}

    if not isinstance(info_bd, dict):
        return mw_b, tarifa, mw_b * tarifa

    mw_pagar = float(info_bd.get("mw_pagar", mw_b) or 0.0)
    tarifa_bd = float(info_bd.get("tarifa_usd_mw", tarifa) or tarifa)
    total_usd = float(info_bd.get("total_usd", mw_pagar * tarifa_bd) or 0.0)
    return mw_pagar, tarifa_bd, total_usd


def _fmt_mw_con_unidad(val):
    if abs(val - round(val)) < 1e-9:
        return f"{int(round(val)):,} MW"
    return f"{val:,.3f} MW"


def _fmt_tarifa_con_unidad(val):
    if abs(val - round(val)) < 1e-9:
        return f"{int(round(val)):,} US$/MW"
    return f"{val:,.2f} US$/MW"


def _fmt_usd_con_unidad(val):
    return f"US$ {val:,.2f}"


def construir_datos_mensuales_agente(conn, anio, mes, codigo_agente):
    """
    Construye la estructura condensada por día (01 al último día del mes) de un agente:
    - Contratos agrupados por (tipo_transaccion ['r'|'i'], agente_contraparte, punto_medida),
      incluyendo MWh, US$/MWh y Total US$ por día.
    - Compras y Ventas de Oportunidad (MWh, US$/MWh, Total US$), incluyendo flexibilidad de ENEE.
    """
    _asegurar_columnas_mensual(conn)

    anio = int(anio)
    mes = int(mes)
    ag_cod = _limpiar_str(codigo_agente).upper()
    mapa_ag = _obtener_mapa_agentes(conn)
    nombre_agente = mapa_ag.get(ag_cod) or ag_cod
    es_enee = "ENEE" in ag_cod

    ultimo_dia = calendar.monthrange(anio, mes)[1]
    fechas_iso = [f"{anio:04d}-{mes:02d}-{d:02d}" for d in range(1, ultimo_dia + 1)]
    f_ini = fechas_iso[0]
    f_fin = fechas_iso[-1]

    mapa_ofertas = _obtener_mapa_precios_ofertas_mensual(conn, f_ini, f_fin)
    mapa_asociaciones = obtener_mapa_asociaciones_ofertas(conn)

    tbl_tcp = _tbl(conn, "fact_contratos_tcp")
    tbl_top = _tbl(conn, "fact_oportunidad_top")

    try:
        df_tcp = ejecutar_consulta_df(
            f"""
            SELECT fecha_operacion,
                   fecha_hora,
                   LOWER(TRIM(COALESCE(tipo_transaccion, ''))) AS tipo,
                   UPPER(TRIM(COALESCE(agente_contraparte, ''))) AS contraparte,
                   TRIM(COALESCE(punto_medida, '')) AS punto,
                   UPPER(TRIM(COALESCE(tipo_contrato, ''))) AS tipo_contrato,
                   LOWER(TRIM(COALESCE(tipo_oferta, ''))) AS tipo_oferta,
                   COALESCE(mw_predespachados, 0.0) AS mwh
            FROM {tbl_tcp}
            WHERE SUBSTR(TRIM(CAST(fecha_operacion AS TEXT)), 1, 10) BETWEEN ? AND ?
              AND UPPER(TRIM(codigo_agente)) = ?
              AND ABS(COALESCE(mw_predespachados, 0.0)) > 1e-9
            """,
            conn,
            params=[f_ini, f_fin, ag_cod],
        )
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        df_tcp = pd.DataFrame(
            columns=[
                "fecha_operacion",
                "fecha_hora",
                "tipo",
                "contraparte",
                "punto",
                "tipo_contrato",
                "tipo_oferta",
                "mwh",
            ]
        )

    try:
        df_top = ejecutar_consulta_df(
            f"""
            SELECT fecha_operacion,
                   LOWER(TRIM(COALESCE(tipo_transaccion, ''))) AS tipo,
                   COALESCE(precio_exante, 0.0) AS precio,
                   COALESCE(mw_predespachados, 0.0) AS mwh
            FROM {tbl_top}
            WHERE SUBSTR(TRIM(CAST(fecha_operacion AS TEXT)), 1, 10) BETWEEN ? AND ?
              AND UPPER(TRIM(codigo_agente)) = ?
              AND ABS(COALESCE(mw_predespachados, 0.0)) > 1e-9
            """,
            conn,
            params=[f_ini, f_fin, ag_cod],
        )
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        df_top = pd.DataFrame(columns=["fecha_operacion", "tipo", "precio", "mwh"])

    contratos_map = {}
    op_compra_mwh = {f: 0.0 for f in fechas_iso}
    op_compra_monto = {f: 0.0 for f in fechas_iso}
    op_venta_mwh = {f: 0.0 for f in fechas_iso}
    op_venta_monto = {f: 0.0 for f in fechas_iso}

    if not df_tcp.empty:
        for _, r in df_tcp.iterrows():
            f_str = _limpiar_str(r.get("fecha_operacion"))[:10]
            if f_str not in op_compra_mwh:
                continue

            h_raw = _normalizar_hora_corta(r.get("fecha_hora"))
            tipo = _limpiar_str(r.get("tipo")).lower()
            cp = _limpiar_str(r.get("contraparte")).upper() or "SIN_CP"
            punto = _limpiar_str(r.get("punto")).upper()
            t_cont = _limpiar_str(r.get("tipo_contrato")).upper()
            t_of = _limpiar_str(r.get("tipo_oferta")).lower()
            mwh = float(r.get("mwh") or 0.0)

            es_flex = es_enee and tipo == "i" and t_cont == "CNFFF" and t_of == "o.i. flexibilidad"
            if es_flex:
                op_venta_mwh[f_str] += abs(mwh)
                continue

            if tipo not in ("r", "i"):
                continue

            clave = (tipo, cp, punto)
            if clave not in contratos_map:
                contratos_map[clave] = {
                    "tipo": tipo,
                    "contraparte": cp,
                    "nombre_contraparte": mapa_ag.get(cp) or cp,
                    "punto": punto,
                    "nodo_oferta": _resolver_nodo_objetivo(tipo, cp, punto, mapa_asociaciones),
                    "valores": {ff: 0.0 for ff in fechas_iso},
                    "montos": {ff: 0.0 for ff in fechas_iso},
                }

            pr_reg = _resolver_precio_registro_mensual(
                tipo=tipo,
                contraparte=cp,
                punto=punto,
                fecha_str=f_str,
                hora_str=h_raw,
                mapa_ofertas=mapa_ofertas,
                mapa_asociaciones=mapa_asociaciones,
            )
            contratos_map[clave]["valores"][f_str] += mwh
            contratos_map[clave]["montos"][f_str] += mwh * pr_reg

    if not df_top.empty:
        for _, r in df_top.iterrows():
            f_str = _limpiar_str(r.get("fecha_operacion"))[:10]
            if f_str not in op_compra_mwh:
                continue

            tipo = _limpiar_str(r.get("tipo")).lower()
            mwh = float(r.get("mwh") or 0.0)
            precio = float(r.get("precio") or 0.0)
            monto = mwh * precio

            if tipo == "r":
                op_compra_mwh[f_str] += mwh
                op_compra_monto[f_str] += monto
            elif tipo == "i":
                op_venta_mwh[f_str] += mwh
                op_venta_monto[f_str] += monto

    compras_cont = sorted(
        [v for k, v in contratos_map.items() if k[0] == "r"],
        key=lambda x: (x["contraparte"], x["punto"]),
    )
    ventas_cont = sorted(
        [v for k, v in contratos_map.items() if k[0] == "i"],
        key=lambda x: (x["contraparte"], x["punto"]),
    )

    filas_df = []
    for f_str in fechas_iso:
        fila = {"Fecha": f_str}
        for idx, c_item in enumerate(compras_cont, start=1):
            base = f"Comp. Cont. {idx} ({c_item['contraparte']}" + (
                f"/{c_item['punto']}" if c_item["punto"] else ""
            ) + ")"
            m_d = float(c_item["valores"].get(f_str, 0.0) or 0.0)
            u_d = float(c_item["montos"].get(f_str, 0.0) or 0.0)
            p_d = (u_d / m_d) if abs(m_d) > 1e-9 else 0.0
            fila[f"{base} [MWh]"] = m_d
            fila[f"{base} [US$/MWh]"] = p_d
            fila[f"{base} [Total US$]"] = u_d

        for idx, v_item in enumerate(ventas_cont, start=1):
            base = f"Vent. Cont. {idx} ({v_item['contraparte']}" + (
                f"/{v_item['punto']}" if v_item["punto"] else ""
            ) + ")"
            m_d = float(v_item["valores"].get(f_str, 0.0) or 0.0)
            u_d = float(v_item["montos"].get(f_str, 0.0) or 0.0)
            p_d = (u_d / m_d) if abs(m_d) > 1e-9 else 0.0
            fila[f"{base} [MWh]"] = m_d
            fila[f"{base} [US$/MWh]"] = p_d
            fila[f"{base} [Total US$]"] = u_d

        oc_m = op_compra_mwh[f_str]
        oc_tot = op_compra_monto[f_str]
        oc_u = (oc_tot / oc_m) if oc_m > 1e-9 else 0.0

        ov_m = op_venta_mwh[f_str]
        ov_tot = op_venta_monto[f_str]
        ov_u = (ov_tot / ov_m) if ov_m > 1e-9 else 0.0

        fila["Compra Op. (MWh)"] = oc_m
        fila["Compra Op. (US$/MWh)"] = oc_u
        fila["Compra Op. (Total US$)"] = oc_tot
        fila["Venta Op. (MWh)"] = ov_m
        fila["Venta Op. (US$/MWh)"] = ov_u
        fila["Venta Op. (Total US$)"] = ov_tot
        filas_df.append(fila)

    df_resumen = pd.DataFrame(filas_df)

    return {
        "anio": anio,
        "mes": mes,
        "mes_nombre": MESES_LARGO_ES[mes],
        "fechas_iso": fechas_iso,
        "fechas_cortas": [_formatear_fecha_corta_es(f) for f in fechas_iso],
        "codigo_agente": ag_cod,
        "nombre_agente": nombre_agente,
        "compras_cont": compras_cont,
        "ventas_cont": ventas_cont,
        "op_compra_mwh": op_compra_mwh,
        "op_compra_monto": op_compra_monto,
        "op_venta_mwh": op_venta_mwh,
        "op_venta_monto": op_venta_monto,
        "df_resumen": df_resumen,
    }


def _buscar_indice_contrato_nodo(compras_cont, cod_nodo, aliases=()):
    pistas = [cod_nodo.upper()] + [a.upper() for a in aliases if a]
    for i, c_item in enumerate(compras_cont):
        pto = str(c_item.get("punto", "")).upper()
        nd = str(c_item.get("nodo_oferta", "")).upper()
        if any(p in pto or p in nd for p in pistas):
            return i
    return None


def generar_pdf_mensual_agente_cnd(
    conn,
    anio,
    mes,
    codigo_agente,
    ruta_logo="logo_cnd.png",
    elaborado_por="",
    ruta_salida=None,
    mw_base_3183_012=30.0,
    horas_disp_3183_012=None,
    punto_medida_3183_012="3_3183_012",
    monto_manual_3183_012=None,
    mw_base_3310_006=20.0,
    horas_disp_3310_006=None,
    punto_medida_3310_006="3_3310_006",
    monto_manual_3310_006=None,
):
    """
    Genera el PDF institucional mensual condensado por día (01 al cierre del mes)
    para el agente seleccionado, con fila única de Cargo por Potencia y unidades
    explícitas calculadas desde BD o con monto manual guardado.
    """
    datos = construir_datos_mensuales_agente(conn, anio, mes, codigo_agente)
    anio = datos["anio"]
    mes = datos["mes"]
    ag_cod = datos["codigo_agente"]
    nombre_ag = datos["nombre_agente"]

    if not ruta_salida:
        ruta_salida = f"Informe_Mensual_{ag_cod}_{anio:04d}{mes:02d}.pdf"

    pagesize = landscape(letter)
    doc = SimpleDocTemplate(
        ruta_salida,
        pagesize=pagesize,
        leftMargin=5 * mm,
        rightMargin=5 * mm,
        topMargin=5 * mm,
        bottomMargin=5 * mm,
    )
    ancho_util = doc.width

    st_titulo = ParagraphStyle(
        "TituloMensualAgCND",
        fontName="Helvetica-Bold",
        fontSize=10.0,
        leading=12.0,
        alignment=TA_CENTER,
    )
    st_subtitulo = ParagraphStyle(
        "SubtituloMensualAgCND",
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=10.5,
        alignment=TA_CENTER,
    )
    st_fecha = ParagraphStyle(
        "FechaMensualAgCND",
        fontName="Helvetica-Bold",
        fontSize=8.2,
        leading=10.0,
        alignment=TA_CENTER,
    )
    st_hdr = ParagraphStyle(
        "HdrMensualAgCND",
        fontName="Helvetica-Bold",
        fontSize=5.5,
        leading=6.5,
        alignment=TA_CENTER,
    )
    st_hdr_small = ParagraphStyle(
        "HdrMensualAgSmallCND",
        fontName="Helvetica-Bold",
        fontSize=4.9,
        leading=5.8,
        alignment=TA_CENTER,
    )
    st_pot_lbl = ParagraphStyle(
        "PotLblMensualAgCND",
        fontName="Helvetica-Bold",
        fontSize=4.6,
        leading=5.4,
        alignment=TA_LEFT,
    )
    st_firma = ParagraphStyle(
        "FirmaMensualAgCND",
        fontName="Helvetica",
        fontSize=7.5,
        leading=9.2,
        alignment=TA_CENTER,
    )

    elementos = []

    logo_obj = _crear_logo_cnd_ajustado(ruta_logo, alto_objetivo=11.5 * mm, max_ancho=58 * mm)
    col_logo_w = 62 * mm
    col_tit_w = ancho_util - col_logo_w

    bloque_titulos = [
        Paragraph("INFORME MENSUAL DE TRANSACCIONES REGIONALES POR AGENTE", st_titulo),
        Paragraph(f"AGENTE: {ag_cod} - {nombre_ag}", st_subtitulo),
        Paragraph(f"Período: {datos['mes_nombre']} de {anio:04d}", st_fecha),
    ]
    tbl_encabezado = Table(
        [[logo_obj, bloque_titulos]],
        colWidths=[col_logo_w, col_tit_w],
    )
    tbl_encabezado.setStyle(
        TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (0, 0), (0, 0), "LEFT"),
            ("ALIGN", (1, 0), (1, 0), "CENTER"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ])
    )
    elementos.append(tbl_encabezado)
    elementos.append(Spacer(1, 2 * mm))

    compras_cont = datos["compras_cont"]
    ventas_cont = datos["ventas_cont"]
    n_comp = len(compras_cont)
    n_vent = len(ventas_cont)

    fila0 = [Paragraph("FECHA", st_hdr)]
    fila1 = [""]
    fila2 = [""]
    fila3 = [""]
    spans = [("SPAN", (0, 0), (0, 3))]
    pesos = [1.30]
    col_idx = 1

    if n_comp > 0:
        w_comp = n_comp * 3
        fila0.extend([Paragraph("COMPRAS CONTRATOS", st_hdr)] + [""] * (w_comp - 1))
        fila1.extend([""] * w_comp)
        spans.append(("SPAN", (col_idx, 0), (col_idx + w_comp - 1, 0)))
        spans.append(("SPAN", (col_idx, 1), (col_idx + w_comp - 1, 1)))
        for c_item in compras_cont:
            etq_c = c_item["contraparte"] + (f"\n{c_item['punto']}" if c_item["punto"] else "")
            fila2.extend([Paragraph(etq_c, st_hdr_small), "", ""])
            fila3.extend([
                Paragraph("MWh", st_hdr_small),
                Paragraph("US$/MWh", st_hdr_small),
                Paragraph("Total US$", st_hdr_small),
            ])
            spans.append(("SPAN", (col_idx, 2), (col_idx + 2, 2)))
            pesos.extend([0.95, 0.90, 1.05])
            col_idx += 3

    if n_vent > 0:
        w_vent = n_vent * 3
        fila0.extend([Paragraph("VENTAS CONTRATOS", st_hdr)] + [""] * (w_vent - 1))
        fila1.extend([""] * w_vent)
        spans.append(("SPAN", (col_idx, 0), (col_idx + w_vent - 1, 0)))
        spans.append(("SPAN", (col_idx, 1), (col_idx + w_vent - 1, 1)))
        for v_item in ventas_cont:
            etq_v = v_item["contraparte"] + (f"\n{v_item['punto']}" if v_item["punto"] else "")
            fila2.extend([Paragraph(etq_v, st_hdr_small), "", ""])
            fila3.extend([
                Paragraph("MWh", st_hdr_small),
                Paragraph("US$/MWh", st_hdr_small),
                Paragraph("Total US$", st_hdr_small),
            ])
            spans.append(("SPAN", (col_idx, 2), (col_idx + 2, 2)))
            pesos.extend([0.95, 0.90, 1.05])
            col_idx += 3

    fila0.extend([Paragraph("TRANSACCIONES DE OPORTUNIDAD", st_hdr)] + [""] * 5)
    fila1.extend([
        Paragraph("COMPRAS OPORTUNIDAD", st_hdr_small),
        "",
        "",
        Paragraph("VENTAS OPORTUNIDAD", st_hdr_small),
        "",
        "",
    ])
    fila2.extend([
        Paragraph("MWh", st_hdr_small),
        Paragraph("US$/MWh", st_hdr_small),
        Paragraph("Total US$", st_hdr_small),
        Paragraph("MWh", st_hdr_small),
        Paragraph("US$/MWh", st_hdr_small),
        Paragraph("Total US$", st_hdr_small),
    ])
    fila3.extend([""] * 6)

    spans.append(("SPAN", (col_idx, 0), (col_idx + 5, 0)))
    spans.append(("SPAN", (col_idx, 1), (col_idx + 2, 1)))
    spans.append(("SPAN", (col_idx + 3, 1), (col_idx + 5, 1)))
    for k in range(6):
        spans.append(("SPAN", (col_idx + k, 2), (col_idx + k, 3)))

    pesos.extend([0.95, 0.85, 1.05, 0.95, 0.85, 1.05])

    data_tabla = [fila0, fila1, fila2, fila3]

    tot_comp_mwh = [0.0] * n_comp
    tot_comp_usd = [0.0] * n_comp
    tot_vent_mwh = [0.0] * n_vent
    tot_vent_usd = [0.0] * n_vent
    tot_oc_mwh = 0.0
    tot_oc_monto = 0.0
    tot_ov_mwh = 0.0
    tot_ov_monto = 0.0

    for f_iso, f_cort in zip(datos["fechas_iso"], datos["fechas_cortas"]):
        fila_d = [f_cort]

        for idx_c, c_item in enumerate(compras_cont):
            m_d = float(c_item["valores"].get(f_iso, 0.0) or 0.0)
            u_d = float(c_item["montos"].get(f_iso, 0.0) or 0.0)
            p_d = (u_d / m_d) if abs(m_d) > 1e-9 else 0.0
            tot_comp_mwh[idx_c] += m_d
            tot_comp_usd[idx_c] += u_d
            fila_d.extend([f"{m_d:,.3f}", f"{p_d:,.2f}", f"{u_d:,.2f}"])

        for idx_v, v_item in enumerate(ventas_cont):
            m_d = float(v_item["valores"].get(f_iso, 0.0) or 0.0)
            u_d = float(v_item["montos"].get(f_iso, 0.0) or 0.0)
            p_d = (u_d / m_d) if abs(m_d) > 1e-9 else 0.0
            tot_vent_mwh[idx_v] += m_d
            tot_vent_usd[idx_v] += u_d
            fila_d.extend([f"{m_d:,.3f}", f"{p_d:,.2f}", f"{u_d:,.2f}"])

        oc_m = float(datos["op_compra_mwh"][f_iso] or 0.0)
        oc_tot = float(datos["op_compra_monto"][f_iso] or 0.0)
        oc_u = (oc_tot / oc_m) if oc_m > 1e-9 else 0.0

        ov_m = float(datos["op_venta_mwh"][f_iso] or 0.0)
        ov_tot = float(datos["op_venta_monto"][f_iso] or 0.0)
        ov_u = (ov_tot / ov_m) if ov_m > 1e-9 else 0.0

        tot_oc_mwh += oc_m
        tot_oc_monto += oc_tot
        tot_ov_mwh += ov_m
        tot_ov_monto += ov_tot

        fila_d.extend([
            f"{oc_m:,.3f}",
            f"{oc_u:,.2f}",
            f"{oc_tot:,.2f}",
            f"{ov_m:,.3f}",
            f"{ov_u:,.2f}",
            f"{ov_tot:,.2f}",
        ])
        data_tabla.append(fila_d)

    prom_oc = (tot_oc_monto / tot_oc_mwh) if tot_oc_mwh > 1e-9 else 0.0
    prom_ov = (tot_ov_monto / tot_ov_mwh) if tot_ov_mwh > 1e-9 else 0.0

    fila_tot = ["TOTAL"]
    for idx_c in range(n_comp):
        mc = tot_comp_mwh[idx_c]
        uc = tot_comp_usd[idx_c]
        pc = (uc / mc) if abs(mc) > 1e-9 else 0.0
        fila_tot.extend([f"{mc:,.3f}", f"{pc:,.2f}", f"{uc:,.2f}"])

    for idx_v in range(n_vent):
        mv = tot_vent_mwh[idx_v]
        uv = tot_vent_usd[idx_v]
        pv = (uv / mv) if abs(mv) > 1e-9 else 0.0
        fila_tot.extend([f"{mv:,.3f}", f"{pv:,.2f}", f"{uv:,.2f}"])

    fila_tot.extend([
        f"{tot_oc_mwh:,.3f}",
        f"{prom_oc:,.2f}",
        f"{tot_oc_monto:,.2f}",
        f"{tot_ov_mwh:,.3f}",
        f"{prom_ov:,.2f}",
        f"{tot_ov_monto:,.2f}",
    ])
    data_tabla.append(fila_tot)

    fila_pot = [Paragraph("Cargo por Potencia", st_pot_lbl)] + [""] * (len(fila_tot) - 1)

    pto_1 = _limpiar_str(punto_medida_3183_012).upper() or "3_3183_012"
    pto_2 = _limpiar_str(punto_medida_3310_006).upper() or "3_3310_006"

    nodos_potencia = [
        (mw_base_3183_012, horas_disp_3183_012, pto_1, monto_manual_3183_012, ("COPAN", "3_3183_012")),
        (mw_base_3310_006, horas_disp_3310_006, pto_2, monto_manual_3310_006, ("PRADOS", "3_3310_006")),
    ]

    indices_usados = set()
    for idx_n, (mw_b, h_d, cod_nodo, monto_man, aliases) in enumerate(nodos_potencia):
        mw_pagar, valor_unit, total_pot_usd = _calcular_potencia_nodo(
            conn=conn,
            anio=anio,
            mes=mes,
            codigo_nodo=cod_nodo,
            mw_base=mw_b,
            horas_disponibles=h_d,
            monto_manual_usd=monto_man,
            codigo_agente=ag_cod,
        )

        idx_match = _buscar_indice_contrato_nodo(compras_cont, cod_nodo, aliases=aliases)
        if idx_match is None or idx_match in indices_usados:
            disponibles = [i for i in range(n_comp) if i not in indices_usados]
            idx_match = disponibles[0] if disponibles else None

        mw_txt = _fmt_mw_con_unidad(mw_pagar)
        pu_txt = _fmt_tarifa_con_unidad(valor_unit)
        tot_txt = _fmt_usd_con_unidad(total_pot_usd)

        if idx_match is not None:
            indices_usados.add(idx_match)
            base_col = 1 + (idx_match * 3)
            fila_pot[base_col] = mw_txt
            fila_pot[base_col + 1] = pu_txt
            fila_pot[base_col + 2] = tot_txt
        else:
            base_col = 1 + (idx_n * 3)
            if base_col + 2 < len(fila_pot):
                fila_pot[base_col] = mw_txt
                fila_pot[base_col + 1] = pu_txt
                fila_pot[base_col + 2] = tot_txt

    data_tabla.append(fila_pot)

    suma_pesos = sum(pesos) or 1.0
    col_widths = [ancho_util * (p / suma_pesos) for p in pesos]
    font_cuerpo = 5.2 if (n_comp + n_vent) <= 4 else 4.5

    tabla = Table(data_tabla, colWidths=col_widths, repeatRows=4)

    estilo = [
        ("GRID", (0, 0), (-1, -1), 0.45, colors.black),
        ("BOX", (0, 0), (-1, -1), 0.9, colors.black),
        ("BOX", (0, 0), (-1, 3), 0.9, colors.black),
        ("FONTNAME", (0, 0), (-1, 3), "Helvetica-Bold"),
        ("FONTNAME", (0, 4), (-1, -3), "Helvetica"),
        ("FONTNAME", (0, -2), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 4), (-1, -1), font_cuerpo),
        ("ALIGN", (0, 0), (-1, 3), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 4), (0, -2), "CENTER"),
        ("ALIGN", (0, -1), (0, -1), "LEFT"),
        ("ALIGN", (1, 4), (-1, -1), "RIGHT"),
        ("BACKGROUND", (0, 0), (-1, 3), colors.HexColor("#F8FAFC")),
        ("BACKGROUND", (0, -2), (-1, -2), colors.HexColor("#EEF2F6")),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#E2E8F0")),
        ("TOPPADDING", (0, 0), (-1, 3), 0.9),
        ("BOTTOMPADDING", (0, 0), (-1, 3), 0.9),
        ("TOPPADDING", (0, 4), (-1, -1), 0.7),
        ("BOTTOMPADDING", (0, 4), (-1, -1), 0.7),
        ("LEFTPADDING", (0, 0), (-1, -1), 1.0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1.0),
    ]
    estilo.extend(spans)
    tabla.setStyle(TableStyle(estilo))

    elementos.append(tabla)
    elementos.append(Spacer(1, 3 * mm))

    nombre_firma = _limpiar_str(elaborado_por) or "____________________________________"
    lineas_firma = [
        [Paragraph("________________________________________", st_firma)],
        [Paragraph(f"<b>Elaborado por:</b> {nombre_firma}", st_firma)],
        [Paragraph("Departamento Liquidación de Transacciones de Mercado", st_firma)],
    ]
    tbl_firma = Table(lineas_firma, colWidths=[110 * mm])
    tbl_firma.hAlign = "CENTER"
    tbl_firma.setStyle(
        TableStyle([
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("TOPPADDING", (0, 0), (-1, -1), 0.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0.5),
        ])
    )
    elementos.append(tbl_firma)

    doc.build(elementos)
    return ruta_salida
