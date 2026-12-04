import os
import calendar
from decimal import Decimal, ROUND_HALF_UP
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

from db_mer import ejecutar_consulta_df, es_postgres, ESQUEMA_PG
from catalogo_oficial_mer import DIRECTORIO_AGENTES_MER
from potencia_mer import (
    TARIFA_POTENCIA_6GPANAM,
    calcular_potencia_mensual_bd,
)
from reporte_diario_agente_pdf import (
    construir_datos_diarios_agente,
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


def _redondear_centavos(val) -> float:
    if val is None or pd.isna(val):
        return 0.0
    return float(Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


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
    return f"US$ {_redondear_centavos(val):,.2f}"


def obtener_potencia_manual_agente(conn, anio, mes, codigo_agente):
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
                "monto_potencia_usd": _redondear_centavos(m_val) if m_val is not None and not pd.isna(m_val) else None,
                "mw_base": float(r.get("mw_base")) if r.get("mw_base") is not None and not pd.isna(r.get("mw_base")) else None,
                "horas_disponibles": float(r.get("horas_disponibles")) if r.get("horas_disponibles") is not None and not pd.isna(r.get("horas_disponibles")) else None,
            }
    return res


def construir_datos_mensuales_agente(conn, anio, mes, codigo_agente):
    anio_i = int(anio)
    mes_i = int(mes)
    ag_cod = _limpiar_str(codigo_agente).upper()
    ultimo_dia = calendar.monthrange(anio_i, mes_i)[1]
    fechas_iso = [f"{anio_i:04d}-{mes_i:02d}-{d:02d}" for d in range(1, ultimo_dia + 1)]
    fechas_cortas = [_formatear_fecha_corta_es(f) for f in fechas_iso]

    nombre_agente = ""
    if ag_cod in DIRECTORIO_AGENTES_MER:
        nombre_agente = DIRECTORIO_AGENTES_MER[ag_cod][0]
    else:
        try:
            df_ag = ejecutar_consulta_df(
                f"SELECT nombre_agente FROM {_tbl(conn, 'dim_catalogo_agentes')} WHERE UPPER(TRIM(codigo_agente)) = ?",
                conn,
                params=[ag_cod],
            )
            if not df_ag.empty:
                nombre_agente = _limpiar_str(df_ag["nombre_agente"].iloc[0])
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

    compras_map = {}
    ventas_map = {}
    op_compra_mwh = {f: 0.0 for f in fechas_iso}
    op_compra_monto = {f: 0.0 for f in fechas_iso}
    op_venta_mwh = {f: 0.0 for f in fechas_iso}
    op_venta_monto = {f: 0.0 for f in fechas_iso}

    for f_iso in fechas_iso:
        datos_d = construir_datos_diarios_agente(conn, f_iso, ag_cod)
        if not nombre_agente and datos_d.get("nombre_agente"):
            nombre_agente = datos_d["nombre_agente"]

        for c_item in datos_d.get("compras_cont", []):
            cp = _limpiar_str(c_item.get("contraparte")).upper()
            pto = _limpiar_str(c_item.get("punto")).upper()
            clave = (cp, pto)
            if clave not in compras_map:
                compras_map[clave] = {
                    "contraparte": cp,
                    "punto": pto,
                    "nodo_oferta": _limpiar_str(c_item.get("nodo_oferta")).upper(),
                    "tipo_transaccion": "r",
                    "valores": {fx: 0.0 for fx in fechas_iso},
                    "montos": {fx: 0.0 for fx in fechas_iso},
                }
            mwh_dia = sum(float(v or 0.0) for v in c_item.get("valores", {}).values())
            usd_dia = sum(float(v or 0.0) for v in c_item.get("montos", {}).values())
            compras_map[clave]["valores"][f_iso] += mwh_dia
            compras_map[clave]["montos"][f_iso] += usd_dia

        for v_item in datos_d.get("ventas_cont", []):
            cp = _limpiar_str(v_item.get("contraparte")).upper()
            pto = _limpiar_str(v_item.get("punto")).upper()
            clave = (cp, pto)
            if clave not in ventas_map:
                ventas_map[clave] = {
                    "contraparte": cp,
                    "punto": pto,
                    "nodo_oferta": _limpiar_str(v_item.get("nodo_oferta")).upper(),
                    "tipo_transaccion": "i",
                    "valores": {fx: 0.0 for fx in fechas_iso},
                    "montos": {fx: 0.0 for fx in fechas_iso},
                }
            mwh_dia = sum(float(v or 0.0) for v in v_item.get("valores", {}).values())
            usd_dia = sum(float(v or 0.0) for v in v_item.get("montos", {}).values())
            ventas_map[clave]["valores"][f_iso] += mwh_dia
            ventas_map[clave]["montos"][f_iso] += usd_dia

        op_compra_mwh[f_iso] = sum(float(v or 0.0) for v in datos_d.get("op_compra_mwh", {}).values())
        op_compra_monto[f_iso] = sum(float(v or 0.0) for v in datos_d.get("op_compra_monto", {}).values())
        op_venta_mwh[f_iso] = sum(float(v or 0.0) for v in datos_d.get("op_venta_mwh", {}).values())
        op_venta_monto[f_iso] = sum(float(v or 0.0) for v in datos_d.get("op_venta_monto", {}).values())

    compras_cont = sorted(compras_map.values(), key=lambda x: (x["contraparte"], x["punto"]))
    ventas_cont = sorted(ventas_map.values(), key=lambda x: (x["contraparte"], x["punto"]))

    filas_df = []
    for f_iso in fechas_iso:
        fila = {"Fecha": f_iso}
        for idx, c_item in enumerate(compras_cont, start=1):
            etq = f"Comp. Cont. {idx} ({c_item['contraparte']}" + (
                f"/{c_item['punto']}" if c_item["punto"] else ""
            ) + ")"
            m_d = float(c_item["valores"].get(f_iso, 0.0) or 0.0)
            u_d = float(c_item["montos"].get(f_iso, 0.0) or 0.0)
            p_d = (u_d / m_d) if abs(m_d) > 1e-9 else 0.0
            fila[f"{etq} [MWh]"] = m_d
            fila[f"{etq} [US$/MWh]"] = p_d
            fila[f"{etq} [Total US$]"] = u_d

        for idx, v_item in enumerate(ventas_cont, start=1):
            etq = f"Vent. Cont. {idx} ({v_item['contraparte']}" + (
                f"/{v_item['punto']}" if v_item["punto"] else ""
            ) + ")"
            m_d = float(v_item["valores"].get(f_iso, 0.0) or 0.0)
            u_d = float(v_item["montos"].get(f_iso, 0.0) or 0.0)
            p_d = (u_d / m_d) if abs(m_d) > 1e-9 else 0.0
            fila[f"{etq} [MWh]"] = m_d
            fila[f"{etq} [US$/MWh]"] = p_d
            fila[f"{etq} [Total US$]"] = u_d

        oc_m = op_compra_mwh[f_iso]
        oc_tot = op_compra_monto[f_iso]
        oc_u = (oc_tot / oc_m) if oc_m > 1e-9 else 0.0

        ov_m = op_venta_mwh[f_iso]
        ov_tot = op_venta_monto[f_iso]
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
        "anio": anio_i,
        "mes": mes_i,
        "mes_nombre": MESES_LARGO_ES[mes_i],
        "codigo_agente": ag_cod,
        "nombre_agente": nombre_agente,
        "fechas_iso": fechas_iso,
        "fechas_cortas": fechas_cortas,
        "compras_cont": compras_cont,
        "ventas_cont": ventas_cont,
        "op_compra_mwh": op_compra_mwh,
        "op_compra_monto": op_compra_monto,
        "op_venta_mwh": op_venta_mwh,
        "op_venta_monto": op_venta_monto,
        "df_resumen": df_resumen,
    }


def _calcular_potencia_nodo_agente(
    conn,
    anio,
    mes,
    codigo_nodo,
    mw_base=0.0,
    horas_disponibles=None,
    monto_manual_usd=None,
):
    anio_i = int(anio)
    mes_i = int(mes)
    horas_tot = float(calendar.monthrange(anio_i, mes_i)[1] * 24)
    mw_b = float(mw_base or 0.0)
    tarifa = float(TARIFA_POTENCIA_6GPANAM)
    pto_u = _limpiar_str(codigo_nodo).upper()

    if monto_manual_usd is not None and float(monto_manual_usd) > 0.0:
        total_usd = _redondear_centavos(monto_manual_usd)
        mw_pagar = (total_usd / tarifa) if tarifa > 0 else 0.0
        return mw_pagar, tarifa, total_usd

    if horas_disponibles is not None:
        horas_disp = max(0.0, min(float(horas_disponibles), horas_tot))
        factor = horas_disp / horas_tot if horas_tot > 0 else 1.0
        mw_pagar = mw_b * factor
        total_usd = _redondear_centavos(mw_pagar * tarifa)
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
        return mw_b, tarifa, _redondear_centavos(mw_b * tarifa)

    mw_pagar = float(info_bd.get("mw_pagar", mw_b) or 0.0)
    tarifa_bd = float(info_bd.get("tarifa_usd_mw", tarifa) or tarifa)
    total_usd = _redondear_centavos(info_bd.get("total_usd", mw_pagar * tarifa_bd) or 0.0)
    return mw_pagar, tarifa_bd, total_usd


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
    datos = construir_datos_mensuales_agente(conn, anio, mes, codigo_agente)
    anio_i = datos["anio"]
    mes_i = datos["mes"]
    ag_cod = datos["codigo_agente"]
    ag_nom = datos["nombre_agente"]

    if not ruta_salida:
        ruta_salida = f"Informe_Mensual_{ag_cod}_{anio_i:04d}{mes_i:02d}.pdf"

    pagesize = landscape(letter)
    doc = SimpleDocTemplate(
        ruta_salida,
        pagesize=pagesize,
        leftMargin=6 * mm,
        rightMargin=6 * mm,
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
        fontSize=8.0,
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
        fontSize=4.8,
        leading=5.8,
        alignment=TA_CENTER,
    )
    st_pot_lbl = ParagraphStyle(
        "PotLblMensualAgCND",
        fontName="Helvetica-Bold",
        fontSize=4.8,
        leading=5.8,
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

    logo_obj = _crear_logo_cnd_ajustado(ruta_logo, alto_objetivo=11.0 * mm, max_ancho=54 * mm)
    col_logo_w = 58 * mm
    col_tit_w = ancho_util - col_logo_w

    titulo_ag = f"AGENTE: {ag_cod} - {ag_nom}" if ag_nom else f"AGENTE: {ag_cod}"
    bloque_titulos = [
        Paragraph("INFORME MENSUAL DE TRANSACCIONES REGIONALES POR AGENTE", st_titulo),
        Paragraph(titulo_ag, st_subtitulo),
        Paragraph(f"Período: {datos['mes_nombre']} de {anio_i:04d}", st_fecha),
    ]
    tbl_encabezado = Table([[logo_obj, bloque_titulos]], colWidths=[col_logo_w, col_tit_w])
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
    elementos.append(Spacer(1, 2.0 * mm))

    c_list = datos["compras_cont"]
    v_list = datos["ventas_cont"]
    n_c = len(c_list)
    n_v = len(v_list)

    fila0 = [Paragraph("FECHA", st_hdr)]
    fila1 = [""]
    fila2 = [""]
    spans = [("SPAN", (0, 0), (0, 2))]
    pesos = [1.35]
    col_idx = 1

    if n_c > 0:
        wc = n_c * 3
        fila0.extend([Paragraph("COMPRAS CONTRATOS", st_hdr)] + [""] * (wc - 1))
        spans.append(("SPAN", (col_idx, 0), (col_idx + wc - 1, 0)))
        for c_item in c_list:
            etq_c = c_item["contraparte"] + (f"\n{c_item['punto']}" if c_item["punto"] else "")
            fila1.extend([Paragraph(etq_c, st_hdr_small), "", ""])
            fila2.extend([
                Paragraph("MWh", st_hdr_small),
                Paragraph("US$/MWh", st_hdr_small),
                Paragraph("Total US$", st_hdr_small),
            ])
            spans.append(("SPAN", (col_idx, 1), (col_idx + 2, 1)))
            pesos.extend([0.95, 0.85, 1.05])
            col_idx += 3

    if n_v > 0:
        wv = n_v * 3
        fila0.extend([Paragraph("VENTAS CONTRATOS", st_hdr)] + [""] * (wv - 1))
        spans.append(("SPAN", (col_idx, 0), (col_idx + wv - 1, 0)))
        for v_item in v_list:
            etq_v = v_item["contraparte"] + (f"\n{v_item['punto']}" if v_item["punto"] else "")
            fila1.extend([Paragraph(etq_v, st_hdr_small), "", ""])
            fila2.extend([
                Paragraph("MWh", st_hdr_small),
                Paragraph("US$/MWh", st_hdr_small),
                Paragraph("Total US$", st_hdr_small),
            ])
            spans.append(("SPAN", (col_idx, 1), (col_idx + 2, 1)))
            pesos.extend([0.95, 0.85, 1.05])
            col_idx += 3

    fila0.extend([
        Paragraph("COMPRAS OPORTUNIDAD", st_hdr),
        "",
        "",
        Paragraph("VENTAS OPORTUNIDAD", st_hdr),
        "",
        "",
    ])
    fila1.extend([
        Paragraph("MWh", st_hdr_small),
        Paragraph("US$/MWh", st_hdr_small),
        Paragraph("Total US$", st_hdr_small),
        Paragraph("MWh", st_hdr_small),
        Paragraph("US$/MWh", st_hdr_small),
        Paragraph("Total US$", st_hdr_small),
    ])
    fila2.extend([""] * 6)
    spans.append(("SPAN", (col_idx, 0), (col_idx + 2, 0)))
    spans.append(("SPAN", (col_idx + 3, 0), (col_idx + 5, 0)))
    for k in range(6):
        spans.append(("SPAN", (col_idx + k, 1), (col_idx + k, 2)))
    pesos.extend([0.95, 0.85, 1.05, 0.95, 0.85, 1.05])

    data_tabla = [fila0, fila1, fila2]

    comp_mwh_tot = [0.0] * n_c
    comp_usd_tot = [0.0] * n_c
    vent_mwh_tot = [0.0] * n_v
    vent_usd_tot = [0.0] * n_v
    oc_mwh_tot = 0.0
    oc_usd_tot = 0.0
    ov_mwh_tot = 0.0
    ov_usd_tot = 0.0

    for f_iso, f_cort in zip(datos["fechas_iso"], datos["fechas_cortas"]):
        fila_d = [f_cort]
        for idx_c, c_item in enumerate(c_list):
            m_d = float(c_item["valores"].get(f_iso, 0.0) or 0.0)
            u_d = float(c_item["montos"].get(f_iso, 0.0) or 0.0)
            p_d = (u_d / m_d) if abs(m_d) > 1e-9 else 0.0
            comp_mwh_tot[idx_c] += m_d
            comp_usd_tot[idx_c] += u_d
            fila_d.extend([f"{m_d:,.3f}", f"{p_d:,.2f}", f"{u_d:,.2f}"])

        for idx_v, v_item in enumerate(v_list):
            m_d = float(v_item["valores"].get(f_iso, 0.0) or 0.0)
            u_d = float(v_item["montos"].get(f_iso, 0.0) or 0.0)
            p_d = (u_d / m_d) if abs(m_d) > 1e-9 else 0.0
            vent_mwh_tot[idx_v] += m_d
            vent_usd_tot[idx_v] += u_d
            fila_d.extend([f"{m_d:,.3f}", f"{p_d:,.2f}", f"{u_d:,.2f}"])

        oc_m = float(datos["op_compra_mwh"].get(f_iso, 0.0) or 0.0)
        oc_tot = float(datos["op_compra_monto"].get(f_iso, 0.0) or 0.0)
        oc_u = (oc_tot / oc_m) if oc_m > 1e-9 else 0.0

        ov_m = float(datos["op_venta_mwh"].get(f_iso, 0.0) or 0.0)
        ov_tot = float(datos["op_venta_monto"].get(f_iso, 0.0) or 0.0)
        ov_u = (ov_tot / ov_m) if ov_m > 1e-9 else 0.0

        oc_mwh_tot += oc_m
        oc_usd_tot += oc_tot
        ov_mwh_tot += ov_m
        ov_usd_tot += ov_tot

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
    for idx_c in range(n_c):
        mc = comp_mwh_tot[idx_c]
        uc = comp_usd_tot[idx_c]
        pc = (uc / mc) if abs(mc) > 1e-9 else 0.0
        fila_tot.extend([f"{mc:,.3f}", f"{pc:,.2f}", f"{uc:,.2f}"])

    for idx_v in range(n_v):
        mv = vent_mwh_tot[idx_v]
        uv = vent_usd_tot[idx_v]
        pv = (uv / mv) if abs(mv) > 1e-9 else 0.0
        fila_tot.extend([f"{mv:,.3f}", f"{pv:,.2f}", f"{uv:,.2f}"])

    prom_oc = (oc_usd_tot / oc_mwh_tot) if oc_mwh_tot > 1e-9 else 0.0
    prom_ov = (ov_usd_tot / ov_mwh_tot) if ov_mwh_tot > 1e-9 else 0.0
    fila_tot.extend([
        f"{oc_mwh_tot:,.3f}",
        f"{prom_oc:,.2f}",
        f"{oc_usd_tot:,.2f}",
        f"{ov_mwh_tot:,.3f}",
        f"{prom_ov:,.2f}",
        f"{ov_usd_tot:,.2f}",
    ])
    data_tabla.append(fila_tot)

    fila_pot = [Paragraph("Cargo por Potencia", st_pot_lbl)] + [""] * (len(fila_tot) - 1)
    pto_1 = _limpiar_str(punto_medida_3183_012).upper() or "3_3183_012"
    pto_2 = _limpiar_str(punto_medida_3310_006).upper() or "3_3310_006"

    overrides_bd = obtener_potencia_manual_agente(conn, anio_i, mes_i, ag_cod)
    man_1_eff = (
        _redondear_centavos(monto_manual_3183_012)
        if monto_manual_3183_012 is not None and float(monto_manual_3183_012) > 0.0
        else (overrides_bd.get(pto_1) or {}).get("monto_potencia_usd")
    )
    man_2_eff = (
        _redondear_centavos(monto_manual_3310_006)
        if monto_manual_3310_006 is not None and float(monto_manual_3310_006) > 0.0
        else (overrides_bd.get(pto_2) or {}).get("monto_potencia_usd")
    )

    nodos_potencia = [
        (mw_base_3183_012, horas_disp_3183_012, pto_1, man_1_eff, ("COPAN", "3_3183_012")),
        (mw_base_3310_006, horas_disp_3310_006, pto_2, man_2_eff, ("PRADOS", "3_3310_006")),
    ]

    cols_usadas = set()
    for mw_b, h_d, cod_nodo, monto_man, aliases in nodos_potencia:
        mw_pagar, valor_unit, total_pot_usd = _calcular_potencia_nodo_agente(
            conn=conn,
            anio=anio_i,
            mes=mes_i,
            codigo_nodo=cod_nodo,
            mw_base=mw_b,
            horas_disponibles=h_d,
            monto_manual_usd=monto_man,
        )

        pistas = [cod_nodo.upper()] + [a.upper() for a in aliases if a]
        base_col = None
        for idx_c, c_item in enumerate(c_list):
            cand = 1 + (idx_c * 3)
            if cand in cols_usadas:
                continue
            pto_c = str(c_item.get("punto", "")).upper()
            nd_c = str(c_item.get("nodo_oferta", "")).upper()
            if any(p in pto_c or p in nd_c for p in pistas):
                base_col = cand
                break
        if base_col is None:
            for idx_c in range(n_c):
                cand = 1 + (idx_c * 3)
                if cand not in cols_usadas:
                    base_col = cand
                    break

        if base_col is not None and (base_col + 2) < len(fila_pot):
            cols_usadas.add(base_col)
            fila_pot[base_col] = _fmt_mw_con_unidad(mw_pagar)
            fila_pot[base_col + 1] = _fmt_tarifa_con_unidad(valor_unit)
            fila_pot[base_col + 2] = _fmt_usd_con_unidad(total_pot_usd)

    data_tabla.append(fila_pot)

    suma_pesos = sum(pesos) or 1.0
    col_widths = [ancho_util * (p / suma_pesos) for p in pesos]
    total_cols = len(fila_tot)
    font_cuerpo = 5.0 if total_cols <= 14 else (4.4 if total_cols <= 20 else 3.8)

    tabla = Table(data_tabla, colWidths=col_widths, repeatRows=3)
    estilo = [
        ("GRID", (0, 0), (-1, -1), 0.45, colors.black),
        ("BOX", (0, 0), (-1, -1), 0.9, colors.black),
        ("BOX", (0, 0), (-1, 2), 0.9, colors.black),
        ("FONTNAME", (0, 0), (-1, 2), "Helvetica-Bold"),
        ("FONTNAME", (0, 3), (-1, -3), "Helvetica"),
        ("FONTNAME", (0, -2), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 3), (-1, -1), font_cuerpo),
        ("ALIGN", (0, 0), (-1, 2), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 3), (0, -2), "CENTER"),
        ("ALIGN", (0, -1), (0, -1), "LEFT"),
        ("ALIGN", (1, 3), (-1, -1), "RIGHT"),
        ("BACKGROUND", (0, 0), (-1, 2), colors.HexColor("#F8FAFC")),
        ("BACKGROUND", (0, -2), (-1, -2), colors.HexColor("#EEF2F6")),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#E2E8F0")),
        ("TOPPADDING", (0, 0), (-1, 2), 1.0),
        ("BOTTOMPADDING", (0, 0), (-1, 2), 1.0),
        ("TOPPADDING", (0, 3), (-1, -1), 0.8),
        ("BOTTOMPADDING", (0, 3), (-1, -1), 0.8),
        ("LEFTPADDING", (0, 0), (-1, -1), 1.2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1.2),
    ]
    estilo.extend(spans)
    tabla.setStyle(TableStyle(estilo))

    elementos.append(tabla)
    elementos.append(Spacer(1, 3.0 * mm))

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
