import os
import re
from datetime import datetime
import pandas as pd

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.units import mm
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.enums import TA_CENTER
from reportlab.platypus import (
    SimpleDocTemplate,
    Table,
    TableStyle,
    Paragraph,
    Spacer,
    Image,
)
from reportlab.lib.utils import ImageReader

from db_mer import ejecutar_consulta_df, ejecutar_sql, es_postgres
from catalogo_oficial_mer import DIRECTORIO_AGENTES_MER
from ofertas_mer import obtener_mapa_precios_ofertas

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


def _limpiar_str(val):
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "none", "null", "<na>"):
        return ""
    if s.endswith(".0"):
        s = s[:-2]
    return s


def _variantes_nodo(codigo):
    """Genera variantes normalizadas de un nodo/punto para facilitar el cruce con ofertas."""
    c = _limpiar_str(codigo).upper()
    if not c:
        return []
    variantes = [c]
    sin_sep = re.sub(r"[^A-Z0-9]", "", c)
    if sin_sep and sin_sep not in variantes:
        variantes.append(sin_sep)
    con_guion_bajo = re.sub(r"[^A-Z0-9]+", "_", c).strip("_")
    if con_guion_bajo and con_guion_bajo not in variantes:
        variantes.append(con_guion_bajo)
    if "_" in c:
        partes = [p for p in c.split("_") if p]
        if partes and partes[-1] not in variantes:
            variantes.append(partes[-1])
        if len(partes) >= 2:
            cola = "_".join(partes[1:])
            if cola not in variantes:
                variantes.append(cola)
    return variantes


def _asegurar_columnas_diario(conn):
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
                ejecutar_sql(cur, "ALTER TABLE fact_contratos_tcp ADD COLUMN punto_medida TEXT DEFAULT ''")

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
                ejecutar_sql(cur, "ALTER TABLE fact_oportunidad_top ADD COLUMN precio_exante REAL DEFAULT 0.0")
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


def _obtener_mapa_agentes(conn):
    mapa = {
        _limpiar_str(cod).upper(): _limpiar_str(nom)
        for cod, (nom, _) in DIRECTORIO_AGENTES_MER.items()
    }
    try:
        df_ag = ejecutar_consulta_df(
            "SELECT codigo_agente, nombre_agente FROM dim_catalogo_agentes",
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


def _indexar_ofertas(por_fh_raw, por_h_raw):
    """Expande los diccionarios de ofertas y construye promedios horarios generales de respaldo."""
    por_fh = {}
    por_h = {}
    agrup_n = {}
    agrup_fh_global = {}
    agrup_h_global = {}
    agrup_global = []
    nodos_detectados = set()

    if isinstance(por_fh_raw, dict):
        for (nodo, f_op, h_str), pr in por_fh_raw.items():
            try:
                val = float(pr or 0.0)
            except Exception:
                continue
            nodo_u = _limpiar_str(nodo).upper()
            if nodo_u:
                nodos_detectados.add(nodo_u)
            f_clean = _limpiar_str(f_op)[:10]
            h_clean = _limpiar_str(h_str)
            if len(h_clean) == 2 and h_clean.isdigit():
                h_clean = f"{h_clean}:00"

            if f_clean and h_clean:
                agrup_fh_global.setdefault((f_clean, h_clean), []).append(val)
            if h_clean:
                agrup_h_global.setdefault(h_clean, []).append(val)
            agrup_global.append(val)

            for var in _variantes_nodo(nodo_u):
                if f_clean and h_clean:
                    por_fh[(var, f_clean, h_clean)] = val
                if h_clean:
                    por_h[(var, h_clean)] = val
                agrup_n.setdefault(var, []).append(val)

    if isinstance(por_h_raw, dict):
        for (nodo, h_str), pr in por_h_raw.items():
            try:
                val = float(pr or 0.0)
            except Exception:
                continue
            nodo_u = _limpiar_str(nodo).upper()
            if nodo_u:
                nodos_detectados.add(nodo_u)
            h_clean = _limpiar_str(h_str)
            if len(h_clean) == 2 and h_clean.isdigit():
                h_clean = f"{h_clean}:00"

            if h_clean:
                agrup_h_global.setdefault(h_clean, []).append(val)
            agrup_global.append(val)

            for var in _variantes_nodo(nodo_u):
                if h_clean and (var, h_clean) not in por_h:
                    por_h[(var, h_clean)] = val
                agrup_n.setdefault(var, []).append(val)

    por_n = {n: (sum(vals) / len(vals)) for n, vals in agrup_n.items() if vals}
    global_fh = {k: (sum(v) / len(v)) for k, v in agrup_fh_global.items() if v}
    global_h = {k: (sum(v) / len(v)) for k, v in agrup_h_global.items() if v}
    global_prom = (sum(agrup_global) / len(agrup_global)) if agrup_global else 0.0

    return {
        "por_fh": por_fh,
        "por_h": por_h,
        "por_n": por_n,
        "global_fh": global_fh,
        "global_h": global_h,
        "global_prom": global_prom,
        "nodos": sorted(nodos_detectados),
    }


def _obtener_mapa_precios_ofertas_diario(conn, fecha_str):
    """Consulta dim_precios_ofertas_horarios mediante obtener_mapa_precios_ofertas."""
    try:
        por_fh_raw, por_h_raw = obtener_mapa_precios_ofertas(
            conn, fecha_inicio=fecha_str, fecha_fin=fecha_str
        )
        if not por_fh_raw and not por_h_raw:
            por_fh_raw, por_h_raw = obtener_mapa_precios_ofertas(conn)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        por_fh_raw, por_h_raw = {}, {}

    return _indexar_ofertas(por_fh_raw, por_h_raw)


def _resolver_precio_item(item, hora_str, fecha_str, precios_contratos, mapa_ofertas_bd):
    """
    Resuelve el precio en US$/MWh para un contrato en una hora dada (ej. '00:00'..'23:00').
    """
    h_raw = str(hora_str or "00").replace(":00", "").strip().zfill(2)[:2]
    h_full = f"{h_raw}:00"
    tipo = _limpiar_str(item.get("tipo")).lower()
    cp = _limpiar_str(item.get("contraparte")).upper()
    pto = _limpiar_str(item.get("punto")).upper()
    vars_pto = _variantes_nodo(pto) or ([pto] if pto else [])

    # 1. Precio explícito por hora dentro del item si existe
    precios_hora_item = item.get("precios_hora")
    if isinstance(precios_hora_item, dict):
        for k_h in (h_full, h_raw):
            if k_h in precios_hora_item and precios_hora_item[k_h] is not None:
                val = float(precios_hora_item[k_h] or 0.0)
                if val > 0.0:
                    return val

    # 2. Mapa externo pasado a construir_datos_diarios_agente
    if isinstance(precios_contratos, dict):
        if "por_fh" in precios_contratos or "por_h" in precios_contratos or "por_n" in precios_contratos:
            p_fh = precios_contratos.get("por_fh") or {}
            p_h = precios_contratos.get("por_h") or {}
            p_n = precios_contratos.get("por_n") or {}
            for v in vars_pto:
                if fecha_str and (v, fecha_str, h_full) in p_fh:
                    return float(p_fh[(v, fecha_str, h_full)] or 0.0)
                if fecha_str and (v, fecha_str, h_raw) in p_fh:
                    return float(p_fh[(v, fecha_str, h_raw)] or 0.0)
            for v in vars_pto:
                if (v, h_full) in p_h:
                    return float(p_h[(v, h_full)] or 0.0)
                if (v, h_raw) in p_h:
                    return float(p_h[(v, h_raw)] or 0.0)
            for v in vars_pto:
                if v in p_n:
                    return float(p_n[v] or 0.0)
        else:
            for v in vars_pto:
                for clave in (
                    (tipo, cp, v, h_raw),
                    (tipo, v, h_raw),
                    (v, h_raw),
                    (tipo, cp, v, h_full),
                    (tipo, v, h_full),
                    (v, h_full),
                    (tipo, cp, v),
                    (tipo, v),
                    (cp, v),
                    (v,),
                ):
                    if clave in precios_contratos and precios_contratos[clave] is not None:
                        return float(precios_contratos[clave] or 0.0)

    # 3. Ofertas cargadas en BD (dim_precios_ofertas_horarios)
    if isinstance(mapa_ofertas_bd, dict):
        p_fh = mapa_ofertas_bd.get("por_fh") or {}
        p_h = mapa_ofertas_bd.get("por_h") or {}
        p_n = mapa_ofertas_bd.get("por_n") or {}
        g_fh = mapa_ofertas_bd.get("global_fh") or {}
        g_h = mapa_ofertas_bd.get("global_h") or {}
        g_prom = float(mapa_ofertas_bd.get("global_prom") or 0.0)

        for v in vars_pto:
            if fecha_str and (v, fecha_str, h_full) in p_fh:
                return float(p_fh[(v, fecha_str, h_full)] or 0.0)
            if fecha_str and (v, fecha_str, h_raw) in p_fh:
                return float(p_fh[(v, fecha_str, h_raw)] or 0.0)
        for v in vars_pto:
            if (v, h_full) in p_h:
                return float(p_h[(v, h_full)] or 0.0)
            if (v, h_raw) in p_h:
                return float(p_h[(v, h_raw)] or 0.0)
        for v in vars_pto:
            if v in p_n:
                return float(p_n[v] or 0.0)

        # Respaldo con las ofertas cargadas en BD cuando el código del punto no coincide con el nombre del archivo de oferta
        if fecha_str and (fecha_str, h_full) in g_fh:
            return float(g_fh[(fecha_str, h_full)] or 0.0)
        if h_full in g_h:
            return float(g_h[h_full] or 0.0)
        if h_raw in g_h:
            return float(g_h[h_raw] or 0.0)
        if g_prom > 0.0:
            return g_prom

    if item.get("precio_usd_mwh") is not None:
        return float(item.get("precio_usd_mwh") or 0.0)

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


def _formatear_fecha_larga_es(fecha_iso):
    dt = datetime.strptime(str(fecha_iso)[:10], "%Y-%m-%d")
    return f"{dt.day:02d} de {MESES_LARGO_ES[dt.month]} de {dt.year}"


def construir_datos_diarios_agente(conn, fecha_operacion, codigo_agente, precios_contratos=None):
    """
    Construye la estructura horaria (00:00 a 23:00) de un agente para una fecha operativa:
    - Contratos agrupados por (tipo_transaccion ['r'|'i'], agente_contraparte, punto_medida),
      incluyendo MWh, precio (US$/MWh) y monto (Total US$) por hora
    - Compras y Ventas de Oportunidad (MWh, US$/MWh, Total US$), incluyendo flexibilidad de ENEE
    """
    _asegurar_columnas_diario(conn)

    fecha_str = str(fecha_operacion)[:10]
    ag_cod = _limpiar_str(codigo_agente).upper()
    mapa_ag = _obtener_mapa_agentes(conn)
    mapa_ofertas_bd = _obtener_mapa_precios_ofertas_diario(conn, fecha_str)
    nombre_agente = mapa_ag.get(ag_cod) or ag_cod
    es_enee = "ENEE" in ag_cod

    horas = [f"{h:02d}:00" for h in range(24)]

    try:
        df_tcp = ejecutar_consulta_df(
            """
            SELECT strftime('%H', fecha_hora) AS hora_str,
                   LOWER(TRIM(COALESCE(tipo_transaccion, ''))) AS tipo,
                   UPPER(TRIM(COALESCE(agente_contraparte, ''))) AS contraparte,
                   TRIM(COALESCE(punto_medida, '')) AS punto,
                   UPPER(TRIM(COALESCE(tipo_contrato, ''))) AS tipo_contrato,
                   LOWER(TRIM(COALESCE(tipo_oferta, ''))) AS tipo_oferta,
                   COALESCE(mw_predespachados, 0.0) AS mwh
            FROM fact_contratos_tcp
            WHERE fecha_operacion = ?
              AND UPPER(TRIM(codigo_agente)) = ?
              AND ABS(COALESCE(mw_predespachados, 0.0)) > 1e-9
            """,
            conn,
            params=[fecha_str, ag_cod],
        )
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        df_tcp = pd.DataFrame(
            columns=["hora_str", "tipo", "contraparte", "punto", "tipo_contrato", "tipo_oferta", "mwh"]
        )

    try:
        df_top = ejecutar_consulta_df(
            """
            SELECT strftime('%H', fecha_hora) AS hora_str,
                   LOWER(TRIM(COALESCE(tipo_transaccion, ''))) AS tipo,
                   COALESCE(precio_exante, 0.0) AS precio,
                   COALESCE(mw_predespachados, 0.0) AS mwh
            FROM fact_oportunidad_top
            WHERE fecha_operacion = ?
              AND UPPER(TRIM(codigo_agente)) = ?
              AND ABS(COALESCE(mw_predespachados, 0.0)) > 1e-9
            """,
            conn,
            params=[fecha_str, ag_cod],
        )
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        df_top = pd.DataFrame(columns=["hora_str", "tipo", "precio", "mwh"])

    contratos_map = {}
    op_compra_mwh = {h: 0.0 for h in horas}
    op_compra_monto = {h: 0.0 for h in horas}
    op_venta_mwh = {h: 0.0 for h in horas}
    op_venta_monto = {h: 0.0 for h in horas}

    if not df_tcp.empty:
        for _, r in df_tcp.iterrows():
            h_raw = _limpiar_str(r.get("hora_str")).zfill(2)[:2]
            hora = f"{h_raw}:00" if h_raw.isdigit() else "00:00"
            if hora not in op_compra_mwh:
                continue

            tipo = _limpiar_str(r.get("tipo")).lower()
            cp = _limpiar_str(r.get("contraparte")).upper() or "SIN_CP"
            punto = _limpiar_str(r.get("punto")).upper()
            t_cont = _limpiar_str(r.get("tipo_contrato")).upper()
            t_of = _limpiar_str(r.get("tipo_oferta")).lower()
            mwh = float(r.get("mwh") or 0.0)

            es_flex = es_enee and tipo == "i" and t_cont == "CNFFF" and t_of == "o.i. flexibilidad"
            if es_flex:
                op_venta_mwh[hora] += abs(mwh)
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
                    "valores": {hh: 0.0 for hh in horas},
                    "precios": {hh: 0.0 for hh in horas},
                    "montos": {hh: 0.0 for hh in horas},
                }
            contratos_map[clave]["valores"][hora] += mwh

    if not df_top.empty:
        for _, r in df_top.iterrows():
            h_raw = _limpiar_str(r.get("hora_str")).zfill(2)[:2]
            hora = f"{h_raw}:00" if h_raw.isdigit() else "00:00"
            if hora not in op_compra_mwh:
                continue

            tipo = _limpiar_str(r.get("tipo")).lower()
            mwh = float(r.get("mwh") or 0.0)
            precio = float(r.get("precio") or 0.0)
            monto = mwh * precio

            if tipo == "r":
                op_compra_mwh[hora] += mwh
                op_compra_monto[hora] += monto
            elif tipo == "i":
                op_venta_mwh[hora] += mwh
                op_venta_monto[hora] += monto

    for item in contratos_map.values():
        for h in horas:
            mwh_h = float(item["valores"].get(h, 0.0) or 0.0)
            pr_h = _resolver_precio_item(
                item=item,
                hora_str=h,
                fecha_str=fecha_str,
                precios_contratos=precios_contratos,
                mapa_ofertas_bd=mapa_ofertas_bd,
            )
            item["precios"][h] = pr_h
            item["montos"][h] = mwh_h * pr_h

        tot_m = sum(float(v or 0.0) for v in item["valores"].values())
        tot_u = sum(float(v or 0.0) for v in item["montos"].values())
        item["precio_usd_mwh"] = (tot_u / tot_m) if abs(tot_m) > 1e-9 else 0.0

    compras_cont = sorted(
        [v for k, v in contratos_map.items() if k[0] == "r"],
        key=lambda x: (x["contraparte"], x["punto"]),
    )
    ventas_cont = sorted(
        [v for k, v in contratos_map.items() if k[0] == "i"],
        key=lambda x: (x["contraparte"], x["punto"]),
    )

    filas_df = []
    for h in horas:
        fila = {"Hora": h}
        for idx, c_item in enumerate(compras_cont, start=1):
            base = f"Comp. Cont. {idx} ({c_item['contraparte']}" + (
                f"/{c_item['punto']}" if c_item["punto"] else ""
            ) + ")"
            mwh_h = float(c_item["valores"].get(h, 0.0) or 0.0)
            pr_h = float(c_item["precios"].get(h, 0.0) or 0.0)
            usd_h = float(c_item["montos"].get(h, mwh_h * pr_h) or 0.0)
            fila[f"{base} (MWh)"] = mwh_h
            fila[f"{base} (US$/MWh)"] = pr_h
            fila[f"{base} (Total US$)"] = usd_h

        for idx, v_item in enumerate(ventas_cont, start=1):
            base = f"Vent. Cont. {idx} ({v_item['contraparte']}" + (
                f"/{v_item['punto']}" if v_item["punto"] else ""
            ) + ")"
            mwh_h = float(v_item["valores"].get(h, 0.0) or 0.0)
            pr_h = float(v_item["precios"].get(h, 0.0) or 0.0)
            usd_h = float(v_item["montos"].get(h, mwh_h * pr_h) or 0.0)
            fila[f"{base} (MWh)"] = mwh_h
            fila[f"{base} (US$/MWh)"] = pr_h
            fila[f"{base} (Total US$)"] = usd_h

        oc_m = op_compra_mwh[h]
        oc_tot = op_compra_monto[h]
        oc_u = (oc_tot / oc_m) if oc_m > 1e-9 else 0.0

        ov_m = op_venta_mwh[h]
        ov_tot = op_venta_monto[h]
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
        "fecha_iso": fecha_str,
        "fecha_corta": _formatear_fecha_corta_es(fecha_str),
        "fecha_larga": _formatear_fecha_larga_es(fecha_str),
        "codigo_agente": ag_cod,
        "nombre_agente": nombre_agente,
        "horas": horas,
        "compras_cont": compras_cont,
        "ventas_cont": ventas_cont,
        "op_compra_mwh": op_compra_mwh,
        "op_compra_monto": op_compra_monto,
        "op_venta_mwh": op_venta_mwh,
        "op_venta_monto": op_venta_monto,
        "df_resumen": df_resumen,
        "nodos_oferta": mapa_ofertas_bd.get("nodos", []),
    }


def generar_pdf_diario_agente_cnd(
    conn,
    fecha_operacion,
    codigo_agente,
    ruta_logo="logo_cnd.png",
    elaborado_por="",
    ruta_salida=None,
    precios_contratos=None,
):
    """
    Genera el PDF institucional diario por agente (00:00 a 23:00),
    mostrando MWh, US$/MWh y Total US$ tanto en contratos como en oportunidad.
    """
    datos = construir_datos_diarios_agente(
        conn, fecha_operacion, codigo_agente, precios_contratos=precios_contratos
    )
    fecha_str = datos["fecha_iso"]
    ag_cod = datos["codigo_agente"]
    nombre_ag = datos["nombre_agente"]

    if not ruta_salida:
        fecha_compacta = fecha_str.replace("-", "")
        ruta_salida = f"Informe_Diario_{ag_cod}_{fecha_compacta}.pdf"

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
        "TituloDiarioCND",
        fontName="Helvetica-Bold",
        fontSize=10.0,
        leading=12.0,
        alignment=TA_CENTER,
    )
    st_subtitulo = ParagraphStyle(
        "SubtituloDiarioCND",
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=10.5,
        alignment=TA_CENTER,
    )
    st_fecha = ParagraphStyle(
        "FechaDiarioCND",
        fontName="Helvetica-Bold",
        fontSize=8.2,
        leading=10.0,
        alignment=TA_CENTER,
    )
    st_hdr = ParagraphStyle(
        "HdrDiarioCND",
        fontName="Helvetica-Bold",
        fontSize=5.5,
        leading=6.5,
        alignment=TA_CENTER,
    )
    st_hdr_small = ParagraphStyle(
        "HdrDiarioSmallCND",
        fontName="Helvetica-Bold",
        fontSize=4.9,
        leading=5.8,
        alignment=TA_CENTER,
    )
    st_firma = ParagraphStyle(
        "FirmaDiarioCND",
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
        Paragraph("INFORME DIARIO DE TRANSACCIONES REGIONALES POR AGENTE", st_titulo),
        Paragraph(f"AGENTE: {ag_cod} - {nombre_ag}", st_subtitulo),
        Paragraph(f"Fecha de Operación: {datos['fecha_larga']}", st_fecha),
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

    fila0 = [Paragraph("HORA", st_hdr)]
    fila1 = [""]
    fila2 = [""]
    fila3 = [""]
    spans = [("SPAN", (0, 0), (0, 3))]
    pesos = [0.85]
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
            pesos.extend([0.95, 0.85, 1.00])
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
            pesos.extend([0.95, 0.85, 1.00])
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

    for h in datos["horas"]:
        fila_h = [h]

        for idx_c, c_item in enumerate(compras_cont):
            mwh_c = float(c_item["valores"].get(h, 0.0) or 0.0)
            pr_c = float(c_item.get("precios", {}).get(h, 0.0) or 0.0)
            usd_c = float(c_item.get("montos", {}).get(h, mwh_c * pr_c) or 0.0)
            tot_comp_mwh[idx_c] += mwh_c
            tot_comp_usd[idx_c] += usd_c
            fila_h.extend([f"{mwh_c:,.3f}", f"{pr_c:,.2f}", f"{usd_c:,.2f}"])

        for idx_v, v_item in enumerate(ventas_cont):
            mwh_v = float(v_item["valores"].get(h, 0.0) or 0.0)
            pr_v = float(v_item.get("precios", {}).get(h, 0.0) or 0.0)
            usd_v = float(v_item.get("montos", {}).get(h, mwh_v * pr_v) or 0.0)
            tot_vent_mwh[idx_v] += mwh_v
            tot_vent_usd[idx_v] += usd_v
            fila_h.extend([f"{mwh_v:,.3f}", f"{pr_v:,.2f}", f"{usd_v:,.2f}"])

        oc_m = float(datos["op_compra_mwh"][h] or 0.0)
        oc_tot = float(datos["op_compra_monto"][h] or 0.0)
        oc_u = (oc_tot / oc_m) if oc_m > 1e-9 else 0.0

        ov_m = float(datos["op_venta_mwh"][h] or 0.0)
        ov_tot = float(datos["op_venta_monto"][h] or 0.0)
        ov_u = (ov_tot / ov_m) if ov_m > 1e-9 else 0.0

        tot_oc_mwh += oc_m
        tot_oc_monto += oc_tot
        tot_ov_mwh += ov_m
        tot_ov_monto += ov_tot

        fila_h.extend([
            f"{oc_m:,.3f}",
            f"{oc_u:,.2f}",
            f"{oc_tot:,.2f}",
            f"{ov_m:,.3f}",
            f"{ov_u:,.2f}",
            f"{ov_tot:,.2f}",
        ])
        data_tabla.append(fila_h)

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

    suma_pesos = sum(pesos) or 1.0
    col_widths = [ancho_util * (p / suma_pesos) for p in pesos]
    font_cuerpo = 5.4 if (n_comp + n_vent) <= 4 else 4.6

    tabla = Table(data_tabla, colWidths=col_widths, repeatRows=4)

    estilo = [
        ("GRID", (0, 0), (-1, -1), 0.45, colors.black),
        ("BOX", (0, 0), (-1, -1), 0.9, colors.black),
        ("BOX", (0, 0), (-1, 3), 0.9, colors.black),
        ("FONTNAME", (0, 0), (-1, 3), "Helvetica-Bold"),
        ("FONTNAME", (0, 4), (-1, -2), "Helvetica"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 4), (-1, -1), font_cuerpo),
        ("ALIGN", (0, 0), (-1, 3), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 4), (0, -1), "CENTER"),
        ("ALIGN", (1, 4), (-1, -1), "RIGHT"),
        ("BACKGROUND", (0, 0), (-1, 3), colors.HexColor("#F8FAFC")),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#EEF2F6")),
        ("TOPPADDING", (0, 0), (-1, 3), 1.0),
        ("BOTTOMPADDING", (0, 0), (-1, 3), 1.0),
        ("TOPPADDING", (0, 4), (-1, -1), 0.8),
        ("BOTTOMPADDING", (0, 4), (-1, -1), 0.8),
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
