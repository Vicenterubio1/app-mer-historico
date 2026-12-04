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
from potencia_mer import (
    TARIFA_POTENCIA_6GPANAM,
    calcular_potencia_mensual_bd,
)
from reporte_mensual_agente_pdf import (
    construir_datos_mensuales_agente,
    obtener_potencia_manual_agente,
    MESES_CORTO_ES,
    MESES_LARGO_ES,
)


def _tbl(conn, nombre_tabla: str) -> str:
    if es_postgres(conn) and "." not in nombre_tabla:
        return f"{ESQUEMA_PG}.{nombre_tabla}"
    return nombre_tabla


def _limpiar_str(val):
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "none", "null", "<na>"):
        return ""
    if s.endswith(".0"):
        s = s[:-2]
    return s


def _formatear_fecha_corta_es(fecha_iso):
    dt = datetime.strptime(str(fecha_iso)[:10], "%Y-%m-%d")
    return f"{dt.day:02d}-{MESES_CORTO_ES[dt.month]}-{str(dt.year)[2:]}"


def _crear_logo_cnd_ajustado(ruta_logo, alto_objetivo=11.0 * mm, max_ancho=54 * mm):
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


def _obtener_agentes_mensual(conn, anio, mes, agentes=None, pais_prefijo="3"):
    if agentes:
        lista = [_limpiar_str(a).upper() for a in agentes if _limpiar_str(a)]
        return list(dict.fromkeys(lista))

    anio_i = int(anio)
    mes_i = int(mes)
    ultimo_dia = calendar.monthrange(anio_i, mes_i)[1]
    f_ini = f"{anio_i:04d}-{mes_i:02d}-01"
    f_fin = f"{anio_i:04d}-{mes_i:02d}-{ultimo_dia:02d}"

    tbl_tcp = _tbl(conn, "fact_contratos_tcp")
    tbl_top = _tbl(conn, "fact_oportunidad_top")

    try:
        df = ejecutar_consulta_df(
            f"""
            SELECT DISTINCT UPPER(TRIM(codigo_agente)) AS ag
            FROM {tbl_tcp}
            WHERE SUBSTR(TRIM(CAST(fecha_operacion AS TEXT)), 1, 10) BETWEEN ? AND ?
              AND TRIM(COALESCE(codigo_agente, '')) != ''
            UNION
            SELECT DISTINCT UPPER(TRIM(codigo_agente)) AS ag
            FROM {tbl_top}
            WHERE SUBSTR(TRIM(CAST(fecha_operacion AS TEXT)), 1, 10) BETWEEN ? AND ?
              AND TRIM(COALESCE(codigo_agente, '')) != ''
            """,
            conn,
            params=[f_ini, f_fin, f_ini, f_fin],
        )
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        df = pd.DataFrame(columns=["ag"])

    ags = []
    if not df.empty:
        for a in df["ag"].tolist():
            ac = _limpiar_str(a).upper()
            if not ac:
                continue
            if pais_prefijo and not ac.startswith(str(pais_prefijo).upper()):
                continue
            ags.append(ac)

    orden_pref = {"3DENEE": 0, "3GENEE": 1}
    return sorted(list(dict.fromkeys(ags)), key=lambda x: (orden_pref.get(x, 99), x))


def _calcular_potencia_consolidado_nodo(
    conn,
    anio,
    mes,
    codigo_nodo,
    mw_base=0.0,
    horas_disponibles=None,
    monto_manual_usd=None,
    agentes_prioridad=None,
):
    anio_i = int(anio)
    mes_i = int(mes)
    horas_tot = float(calendar.monthrange(anio_i, mes_i)[1] * 24)
    mw_b = float(mw_base or 0.0)
    tarifa = float(TARIFA_POTENCIA_6GPANAM)
    pto_u = _limpiar_str(codigo_nodo).upper()

    monto_eff = monto_manual_usd
    if (monto_eff is None or float(monto_eff) <= 0.0) and agentes_prioridad:
        for ag in agentes_prioridad:
            overrides = obtener_potencia_manual_agente(conn, anio_i, mes_i, ag)
            reg_ov = overrides.get(pto_u)
            if reg_ov and reg_ov.get("monto_potencia_usd") and float(reg_ov["monto_potencia_usd"]) > 0.0:
                monto_eff = float(reg_ov["monto_potencia_usd"])
                break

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
            punto_medida=pto_u,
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


def construir_datos_mensuales_todos_agentes(
    conn,
    anio,
    mes,
    agentes=None,
    pais_prefijo="3",
):
    """
    Consolida por día (01 al cierre del mes) las transacciones mensuales de todos los
    agentes nacionales seleccionados en una sola estructura tabular.
    """
    anio_i = int(anio)
    mes_i = int(mes)
    ultimo_dia = calendar.monthrange(anio_i, mes_i)[1]
    fechas_iso = [f"{anio_i:04d}-{mes_i:02d}-{d:02d}" for d in range(1, ultimo_dia + 1)]
    fechas_cortas = [_formatear_fecha_corta_es(f) for f in fechas_iso]

    lista_agentes = _obtener_agentes_mensual(
        conn, anio_i, mes_i, agentes=agentes, pais_prefijo=pais_prefijo
    )

    agentes_data = []
    for ag in lista_agentes:
        datos_ag = construir_datos_mensuales_agente(conn, anio_i, mes_i, ag)
        agentes_data.append(datos_ag)

    filas_df = []
    for f_iso in fechas_iso:
        fila = {"Fecha": f_iso}
        for d_ag in agentes_data:
            ag_cod = d_ag["codigo_agente"]
            for idx, c_item in enumerate(d_ag["compras_cont"], start=1):
                etq = f"{ag_cod} Comp. Cont. {idx} ({c_item['contraparte']}" + (
                    f"/{c_item['punto']}" if c_item["punto"] else ""
                ) + ")"
                m_d = float(c_item["valores"].get(f_iso, 0.0) or 0.0)
                u_d = float(c_item["montos"].get(f_iso, 0.0) or 0.0)
                p_d = (u_d / m_d) if abs(m_d) > 1e-9 else 0.0
                fila[f"{etq} [MWh]"] = m_d
                fila[f"{etq} [US$/MWh]"] = p_d
                fila[f"{etq} [Total US$]"] = u_d

            for idx, v_item in enumerate(d_ag["ventas_cont"], start=1):
                etq = f"{ag_cod} Vent. Cont. {idx} ({v_item['contraparte']}" + (
                    f"/{v_item['punto']}" if v_item["punto"] else ""
                ) + ")"
                m_d = float(v_item["valores"].get(f_iso, 0.0) or 0.0)
                u_d = float(v_item["montos"].get(f_iso, 0.0) or 0.0)
                p_d = (u_d / m_d) if abs(m_d) > 1e-9 else 0.0
                fila[f"{etq} [MWh]"] = m_d
                fila[f"{etq} [US$/MWh]"] = p_d
                fila[f"{etq} [Total US$]"] = u_d

            oc_m = float(d_ag["op_compra_mwh"].get(f_iso, 0.0) or 0.0)
            oc_tot = float(d_ag["op_compra_monto"].get(f_iso, 0.0) or 0.0)
            oc_u = (oc_tot / oc_m) if oc_m > 1e-9 else 0.0

            ov_m = float(d_ag["op_venta_mwh"].get(f_iso, 0.0) or 0.0)
            ov_tot = float(d_ag["op_venta_monto"].get(f_iso, 0.0) or 0.0)
            ov_u = (ov_tot / ov_m) if ov_m > 1e-9 else 0.0

            fila[f"{ag_cod} Compra Op. (MWh)"] = oc_m
            fila[f"{ag_cod} Compra Op. (US$/MWh)"] = oc_u
            fila[f"{ag_cod} Compra Op. (Total US$)"] = oc_tot
            fila[f"{ag_cod} Venta Op. (MWh)"] = ov_m
            fila[f"{ag_cod} Venta Op. (US$/MWh)"] = ov_u
            fila[f"{ag_cod} Venta Op. (Total US$)"] = ov_tot

        filas_df.append(fila)

    df_resumen = pd.DataFrame(filas_df)

    return {
        "anio": anio_i,
        "mes": mes_i,
        "mes_nombre": MESES_LARGO_ES[mes_i],
        "fechas_iso": fechas_iso,
        "fechas_cortas": fechas_cortas,
        "agentes": lista_agentes,
        "agentes_data": agentes_data,
        "df_resumen": df_resumen,
    }


def _buscar_columna_contrato_potencia(agentes_data, cod_nodo, aliases=()):
    """Localiza el índice de columna en la tabla consolidada donde ubicar el Cargo por Potencia."""
    pistas = [cod_nodo.upper()] + [a.upper() for a in aliases if a]
    col_cursor = 1
    primer_bloque_3denee = None
    primer_bloque_general = None

    for d_ag in agentes_data:
        ag_cod = str(d_ag["codigo_agente"]).upper()
        n_c = len(d_ag["compras_cont"])
        n_v = len(d_ag["ventas_cont"])

        for idx_c, c_item in enumerate(d_ag["compras_cont"]):
            base = col_cursor + (idx_c * 3)
            if primer_bloque_general is None:
                primer_bloque_general = base
            if ag_cod == "3DENEE" and primer_bloque_3denee is None:
                primer_bloque_3denee = base
            pto = str(c_item.get("punto", "")).upper()
            nd = str(c_item.get("nodo_oferta", "")).upper()
            if any(p in pto or p in nd for p in pistas):
                return base

        col_cursor += (n_c * 3) + (n_v * 3) + 6

    return primer_bloque_3denee if primer_bloque_3denee is not None else primer_bloque_general


def generar_pdf_mensual_todos_agentes_cnd(
    conn,
    anio,
    mes,
    agentes=None,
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
    Genera en una sola hoja horizontal el informe mensual consolidado de todos los
    agentes nacionales seleccionados, incluyendo fila única de Cargo por Potencia
    (automática desde BD o manual guardada en BD).
    """
    datos = construir_datos_mensuales_todos_agentes(
        conn=conn, anio=anio, mes=mes, agentes=agentes, pais_prefijo="3"
    )
    anio_i = datos["anio"]
    mes_i = datos["mes"]
    lista_agentes = datos["agentes"]
    agentes_data = datos["agentes_data"]

    if not ruta_salida:
        etq_ags = "_".join(lista_agentes) if lista_agentes else "NACIONALES"
        ruta_salida = f"Informe_Mensual_Consolidado_{etq_ags}_{anio_i:04d}{mes_i:02d}.pdf"

    pagesize = landscape(letter)
    doc = SimpleDocTemplate(
        ruta_salida,
        pagesize=pagesize,
        leftMargin=4 * mm,
        rightMargin=4 * mm,
        topMargin=4 * mm,
        bottomMargin=4 * mm,
    )
    ancho_util = doc.width

    st_titulo = ParagraphStyle(
        "TituloConsMensualCND",
        fontName="Helvetica-Bold",
        fontSize=9.5,
        leading=11.0,
        alignment=TA_CENTER,
    )
    st_subtitulo = ParagraphStyle(
        "SubtituloConsMensualCND",
        fontName="Helvetica-Bold",
        fontSize=8.0,
        leading=9.5,
        alignment=TA_CENTER,
    )
    st_fecha = ParagraphStyle(
        "FechaConsMensualCND",
        fontName="Helvetica-Bold",
        fontSize=7.8,
        leading=9.2,
        alignment=TA_CENTER,
    )
    st_hdr = ParagraphStyle(
        "HdrConsMensualCND",
        fontName="Helvetica-Bold",
        fontSize=4.6,
        leading=5.4,
        alignment=TA_CENTER,
    )
    st_hdr_small = ParagraphStyle(
        "HdrConsMensualSmallCND",
        fontName="Helvetica-Bold",
        fontSize=4.1,
        leading=4.8,
        alignment=TA_CENTER,
    )
    st_pot_lbl = ParagraphStyle(
        "PotLblConsMensualCND",
        fontName="Helvetica-Bold",
        fontSize=4.0,
        leading=4.7,
        alignment=TA_LEFT,
    )
    st_firma = ParagraphStyle(
        "FirmaConsMensualCND",
        fontName="Helvetica",
        fontSize=7.2,
        leading=8.8,
        alignment=TA_CENTER,
    )

    elementos = []

    logo_obj = _crear_logo_cnd_ajustado(ruta_logo, alto_objetivo=10.5 * mm, max_ancho=54 * mm)
    col_logo_w = 58 * mm
    col_tit_w = ancho_util - col_logo_w

    ags_txt = ", ".join(lista_agentes) if lista_agentes else "AGENTES NACIONALES"
    bloque_titulos = [
        Paragraph("INFORME MENSUAL CONSOLIDADO DE TRANSACCIONES REGIONALES (AGENTES NACIONALES)", st_titulo),
        Paragraph(f"AGENTES INCLUIDOS: {ags_txt}", st_subtitulo),
        Paragraph(f"Período: {datos['mes_nombre']} de {anio_i:04d}", st_fecha),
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
    elementos.append(Spacer(1, 1.5 * mm))

    fila0 = [Paragraph("FECHA", st_hdr)]
    fila1 = [""]
    fila2 = [""]
    fila3 = [""]
    spans = [("SPAN", (0, 0), (0, 3))]
    pesos = [1.25]
    col_idx = 1

    for d_ag in agentes_data:
        ag_cod = d_ag["codigo_agente"]
        c_list = d_ag["compras_cont"]
        v_list = d_ag["ventas_cont"]
        n_c = len(c_list)
        n_v = len(v_list)
        w_ag = (n_c * 3) + (n_v * 3) + 6

        fila0.extend([Paragraph(f"AGENTE: {ag_cod}", st_hdr)] + [""] * (w_ag - 1))
        spans.append(("SPAN", (col_idx, 0), (col_idx + w_ag - 1, 0)))

        if n_c > 0:
            wc = n_c * 3
            fila1.extend([Paragraph("COMPRAS CONTRATOS", st_hdr_small)] + [""] * (wc - 1))
            spans.append(("SPAN", (col_idx, 1), (col_idx + wc - 1, 1)))
            for c_item in c_list:
                etq_c = c_item["contraparte"] + (f"\n{c_item['punto']}" if c_item["punto"] else "")
                fila2.extend([Paragraph(etq_c, st_hdr_small), "", ""])
                fila3.extend([
                    Paragraph("MWh", st_hdr_small),
                    Paragraph("US$/MWh", st_hdr_small),
                    Paragraph("Total US$", st_hdr_small),
                ])
                spans.append(("SPAN", (col_idx, 2), (col_idx + 2, 2)))
                pesos.extend([0.88, 0.80, 0.98])
                col_idx += 3

        if n_v > 0:
            wv = n_v * 3
            fila1.extend([Paragraph("VENTAS CONTRATOS", st_hdr_small)] + [""] * (wv - 1))
            spans.append(("SPAN", (col_idx, 1), (col_idx + wv - 1, 1)))
            for v_item in v_list:
                etq_v = v_item["contraparte"] + (f"\n{v_item['punto']}" if v_item["punto"] else "")
                fila2.extend([Paragraph(etq_v, st_hdr_small), "", ""])
                fila3.extend([
                    Paragraph("MWh", st_hdr_small),
                    Paragraph("US$/MWh", st_hdr_small),
                    Paragraph("Total US$", st_hdr_small),
                ])
                spans.append(("SPAN", (col_idx, 2), (col_idx + 2, 2)))
                pesos.extend([0.88, 0.80, 0.98])
                col_idx += 3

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
        spans.append(("SPAN", (col_idx, 1), (col_idx + 2, 1)))
        spans.append(("SPAN", (col_idx + 3, 1), (col_idx + 5, 1)))
        for k in range(6):
            spans.append(("SPAN", (col_idx + k, 2), (col_idx + k, 3)))
        pesos.extend([0.88, 0.78, 0.98, 0.88, 0.78, 0.98])
        col_idx += 6

    data_tabla = [fila0, fila1, fila2, fila3]

    totales_ag = []
    for d_ag in agentes_data:
        totales_ag.append({
            "comp_mwh": [0.0] * len(d_ag["compras_cont"]),
            "comp_usd": [0.0] * len(d_ag["compras_cont"]),
            "vent_mwh": [0.0] * len(d_ag["ventas_cont"]),
            "vent_usd": [0.0] * len(d_ag["ventas_cont"]),
            "oc_mwh": 0.0,
            "oc_usd": 0.0,
            "ov_mwh": 0.0,
            "ov_usd": 0.0,
        })

    for f_iso, f_cort in zip(datos["fechas_iso"], datos["fechas_cortas"]):
        fila_d = [f_cort]
        for idx_ag, d_ag in enumerate(agentes_data):
            t_ref = totales_ag[idx_ag]
            for idx_c, c_item in enumerate(d_ag["compras_cont"]):
                m_d = float(c_item["valores"].get(f_iso, 0.0) or 0.0)
                u_d = float(c_item["montos"].get(f_iso, 0.0) or 0.0)
                p_d = (u_d / m_d) if abs(m_d) > 1e-9 else 0.0
                t_ref["comp_mwh"][idx_c] += m_d
                t_ref["comp_usd"][idx_c] += u_d
                fila_d.extend([f"{m_d:,.3f}", f"{p_d:,.2f}", f"{u_d:,.2f}"])

            for idx_v, v_item in enumerate(d_ag["ventas_cont"]):
                m_d = float(v_item["valores"].get(f_iso, 0.0) or 0.0)
                u_d = float(v_item["montos"].get(f_iso, 0.0) or 0.0)
                p_d = (u_d / m_d) if abs(m_d) > 1e-9 else 0.0
                t_ref["vent_mwh"][idx_v] += m_d
                t_ref["vent_usd"][idx_v] += u_d
                fila_d.extend([f"{m_d:,.3f}", f"{p_d:,.2f}", f"{u_d:,.2f}"])

            oc_m = float(d_ag["op_compra_mwh"].get(f_iso, 0.0) or 0.0)
            oc_tot = float(d_ag["op_compra_monto"].get(f_iso, 0.0) or 0.0)
            oc_u = (oc_tot / oc_m) if oc_m > 1e-9 else 0.0

            ov_m = float(d_ag["op_venta_mwh"].get(f_iso, 0.0) or 0.0)
            ov_tot = float(d_ag["op_venta_monto"].get(f_iso, 0.0) or 0.0)
            ov_u = (ov_tot / ov_m) if ov_m > 1e-9 else 0.0

            t_ref["oc_mwh"] += oc_m
            t_ref["oc_usd"] += oc_tot
            t_ref["ov_mwh"] += ov_m
            t_ref["ov_usd"] += ov_tot

            fila_d.extend([
                f"{oc_m:,.3f}",
                f"{oc_u:,.2f}",
                f"{oc_tot:,.2f}",
                f"{ov_m:,.3f}",
                f"{ov_u:,.2f}",
                f"{ov_tot:,.2f}",
            ])
        data_tabla.append(fila_d)

    fila_tot = ["TOTAL"]
    for idx_ag, d_ag in enumerate(agentes_data):
        t_ref = totales_ag[idx_ag]
        for idx_c in range(len(d_ag["compras_cont"])):
            mc = t_ref["comp_mwh"][idx_c]
            uc = t_ref["comp_usd"][idx_c]
            pc = (uc / mc) if abs(mc) > 1e-9 else 0.0
            fila_tot.extend([f"{mc:,.3f}", f"{pc:,.2f}", f"{uc:,.2f}"])

        for idx_v in range(len(d_ag["ventas_cont"])):
            mv = t_ref["vent_mwh"][idx_v]
            uv = t_ref["vent_usd"][idx_v]
            pv = (uv / mv) if abs(mv) > 1e-9 else 0.0
            fila_tot.extend([f"{mv:,.3f}", f"{pv:,.2f}", f"{uv:,.2f}"])

        prom_oc = (t_ref["oc_usd"] / t_ref["oc_mwh"]) if t_ref["oc_mwh"] > 1e-9 else 0.0
        prom_ov = (t_ref["ov_usd"] / t_ref["ov_mwh"]) if t_ref["ov_mwh"] > 1e-9 else 0.0
        fila_tot.extend([
            f"{t_ref['oc_mwh']:,.3f}",
            f"{prom_oc:,.2f}",
            f"{t_ref['oc_usd']:,.2f}",
            f"{t_ref['ov_mwh']:,.3f}",
            f"{prom_ov:,.2f}",
            f"{t_ref['ov_usd']:,.2f}",
        ])
    data_tabla.append(fila_tot)

    fila_pot = [Paragraph("Cargo por Potencia", st_pot_lbl)] + [""] * (len(fila_tot) - 1)
    pto_1 = _limpiar_str(punto_medida_3183_012).upper() or "3_3183_012"
    pto_2 = _limpiar_str(punto_medida_3310_006).upper() or "3_3310_006"

    agentes_prio = sorted(
        list(lista_agentes),
        key=lambda x: ({"3DENEE": 0, "3GENEE": 1}.get(str(x).upper(), 99), str(x)),
    )

    nodos_potencia = [
        (mw_base_3183_012, horas_disp_3183_012, pto_1, monto_manual_3183_012, ("COPAN", "3_3183_012")),
        (mw_base_3310_006, horas_disp_3310_006, pto_2, monto_manual_3310_006, ("PRADOS", "3_3310_006")),
    ]

    cols_usadas = set()
    for idx_n, (mw_b, h_d, cod_nodo, monto_man, aliases) in enumerate(nodos_potencia):
        mw_pagar, valor_unit, total_pot_usd = _calcular_potencia_consolidado_nodo(
            conn=conn,
            anio=anio_i,
            mes=mes_i,
            codigo_nodo=cod_nodo,
            mw_base=mw_b,
            horas_disponibles=h_d,
            monto_manual_usd=monto_man,
            agentes_prioridad=agentes_prio,
        )

        base_col = _buscar_columna_contrato_potencia(agentes_data, cod_nodo, aliases=aliases)
        if base_col is not None and base_col in cols_usadas:
            base_col = base_col + 3 if (base_col + 5) < len(fila_pot) else None

        mw_txt = _fmt_mw_con_unidad(mw_pagar)
        pu_txt = _fmt_tarifa_con_unidad(valor_unit)
        tot_txt = _fmt_usd_con_unidad(total_pot_usd)

        if base_col is not None and (base_col + 2) < len(fila_pot):
            cols_usadas.add(base_col)
            fila_pot[base_col] = mw_txt
            fila_pot[base_col + 1] = pu_txt
            fila_pot[base_col + 2] = tot_txt

    data_tabla.append(fila_pot)

    suma_pesos = sum(pesos) or 1.0
    col_widths = [ancho_util * (p / suma_pesos) for p in pesos]
    total_cols = len(fila_tot)
    font_cuerpo = 4.3 if total_cols <= 18 else (3.8 if total_cols <= 25 else 3.4)

    tabla = Table(data_tabla, colWidths=col_widths, repeatRows=4)

    estilo = [
        ("GRID", (0, 0), (-1, -1), 0.4, colors.black),
        ("BOX", (0, 0), (-1, -1), 0.85, colors.black),
        ("BOX", (0, 0), (-1, 3), 0.85, colors.black),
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
        ("TOPPADDING", (0, 0), (-1, 3), 0.8),
        ("BOTTOMPADDING", (0, 0), (-1, 3), 0.8),
        ("TOPPADDING", (0, 4), (-1, -1), 0.6),
        ("BOTTOMPADDING", (0, 4), (-1, -1), 0.6),
        ("LEFTPADDING", (0, 0), (-1, -1), 0.8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0.8),
    ]
    estilo.extend(spans)
    tabla.setStyle(TableStyle(estilo))

    elementos.append(tabla)
    elementos.append(Spacer(1, 2.5 * mm))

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
