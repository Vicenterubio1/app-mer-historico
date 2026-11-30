import os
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


def _asegurar_columnas_diario(conn):
    """Garantiza compatibilidad de columnas en fact_contratos_tcp y fact_oportunidad_top."""
    cur = conn.cursor()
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
        pass
    return mapa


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


def construir_datos_diarios_agente(conn, fecha_operacion, codigo_agente):
    """
    Construye la estructura horaria (00:00 a 23:00) de un agente para una fecha operativa:
    - Contratos agrupados por (tipo_transaccion ['r'|'i'], agente_contraparte, punto_medida)
    - Compras y Ventas de Oportunidad (MWh, US$/MWh, Total US$), incluyendo flexibilidad de ENEE
    """
    _asegurar_columnas_diario(conn)

    fecha_str = str(fecha_operacion)[:10]
    ag_cod = _limpiar_str(codigo_agente).upper()
    mapa_ag = _obtener_mapa_agentes(conn)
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
            punto = _limpiar_str(r.get("punto"))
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
            etq = f"Comp. Cont. {idx} ({c_item['contraparte']}" + (
                f"/{c_item['punto']}" if c_item["punto"] else ""
            ) + ") [MWh]"
            fila[etq] = c_item["valores"][h]

        for idx, v_item in enumerate(ventas_cont, start=1):
            etq = f"Vent. Cont. {idx} ({v_item['contraparte']}" + (
                f"/{v_item['punto']}" if v_item["punto"] else ""
            ) + ") [MWh]"
            fila[etq] = v_item["valores"][h]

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
    }


def generar_pdf_diario_agente_cnd(
    conn,
    fecha_operacion,
    codigo_agente,
    ruta_logo="logo_cnd.png",
    elaborado_por="",
    ruta_salida=None,
):
    """
    Genera el PDF institucional diario por agente (00:00 a 23:00),
    estandarizando todas las cantidades de energía (MWh) a 3 cifras decimales.
    """
    datos = construir_datos_diarios_agente(conn, fecha_operacion, codigo_agente)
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
        leftMargin=6 * mm,
        rightMargin=6 * mm,
        topMargin=6 * mm,
        bottomMargin=6 * mm,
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
        fontSize=5.8,
        leading=6.8,
        alignment=TA_CENTER,
    )
    st_hdr_small = ParagraphStyle(
        "HdrDiarioSmallCND",
        fontName="Helvetica-Bold",
        fontSize=5.2,
        leading=6.2,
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
    pesos = [0.95]
    col_idx = 1

    if n_comp > 0:
        fila0.extend([Paragraph("COMPRAS CONTRATOS (MWh)", st_hdr)] + [""] * (n_comp - 1))
        fila1.extend([""] * n_comp)
        spans.append(("SPAN", (col_idx, 0), (col_idx + n_comp - 1, 0)))
        spans.append(("SPAN", (col_idx, 1), (col_idx + n_comp - 1, 1)))
        for c_item in compras_cont:
            etq_c = c_item["contraparte"] + (f"\n{c_item['punto']}" if c_item["punto"] else "")
            fila2.append(Paragraph(etq_c, st_hdr_small))
            fila3.append("")
            spans.append(("SPAN", (col_idx, 2), (col_idx, 3)))
            pesos.append(1.15)
            col_idx += 1

    if n_vent > 0:
        fila0.extend([Paragraph("VENTAS CONTRATOS (MWh)", st_hdr)] + [""] * (n_vent - 1))
        fila1.extend([""] * n_vent)
        spans.append(("SPAN", (col_idx, 0), (col_idx + n_vent - 1, 0)))
        spans.append(("SPAN", (col_idx, 1), (col_idx + n_vent - 1, 1)))
        for v_item in ventas_cont:
            etq_v = v_item["contraparte"] + (f"\n{v_item['punto']}" if v_item["punto"] else "")
            fila2.append(Paragraph(etq_v, st_hdr_small))
            fila3.append("")
            spans.append(("SPAN", (col_idx, 2), (col_idx, 3)))
            pesos.append(1.15)
            col_idx += 1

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

    pesos.extend([1.05, 0.95, 1.15, 1.05, 0.95, 1.15])

    data_tabla = [fila0, fila1, fila2, fila3]

    tot_comp_vals = [0.0] * n_comp
    tot_vent_vals = [0.0] * n_vent
    tot_oc_mwh = 0.0
    tot_oc_monto = 0.0
    tot_ov_mwh = 0.0
    tot_ov_monto = 0.0

    for h in datos["horas"]:
        fila_h = [h]

        for idx_c, c_item in enumerate(compras_cont):
            val_c = float(c_item["valores"][h] or 0.0)
            tot_comp_vals[idx_c] += val_c
            fila_h.append(f"{val_c:,.3f}")

        for idx_v, v_item in enumerate(ventas_cont):
            val_v = float(v_item["valores"][h] or 0.0)
            tot_vent_vals[idx_v] += val_v
            fila_h.append(f"{val_v:,.3f}")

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
    for vc in tot_comp_vals:
        fila_tot.append(f"{vc:,.3f}")
    for vv in tot_vent_vals:
        fila_tot.append(f"{vv:,.3f}")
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

    tabla = Table(data_tabla, colWidths=col_widths, repeatRows=4)

    estilo = [
        ("GRID", (0, 0), (-1, -1), 0.45, colors.black),
        ("BOX", (0, 0), (-1, -1), 0.9, colors.black),
        ("BOX", (0, 0), (-1, 3), 0.9, colors.black),
        ("FONTNAME", (0, 0), (-1, 3), "Helvetica-Bold"),
        ("FONTNAME", (0, 4), (-1, -2), "Helvetica"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 4), (-1, -1), 5.6),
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
        ("LEFTPADDING", (0, 0), (-1, -1), 1.2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1.2),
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
