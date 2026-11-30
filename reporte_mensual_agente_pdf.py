import calendar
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
)

from db_mer import ejecutar_consulta_df
from reporte_diario_agente_pdf import (
    _limpiar_str,
    _asegurar_columnas_diario,
    _obtener_mapa_agentes,
    _crear_logo_cnd_ajustado,
    MESES_LARGO_ES,
)


def _completar_pm_cp_por_relacion(df_tcp):
    """
    Si para una misma contraparte y punto de medida nacional existen filas con
    punto_medida_contraparte poblado y otras vacías (por ejemplo en fechas anteriores),
    completa las vacías con el punto de medida de contraparte conocido más frecuente.
    """
    if df_tcp.empty:
        return df_tcp

    df_out = df_tcp.copy()
    df_out["contraparte"] = df_out["contraparte"].apply(_limpiar_str)
    df_out["pm_cp"] = df_out["pm_cp"].apply(_limpiar_str)
    df_out["pm_nac"] = df_out["pm_nac"].apply(_limpiar_str)

    validas = df_out[df_out["pm_cp"] != ""]
    if validas.empty:
        return df_out

    mapa_pm_cp = {}
    for (cp, pm_nac), grp in validas.groupby(["contraparte", "pm_nac"]):
        moda = grp["pm_cp"].mode()
        if not moda.empty:
            mapa_pm_cp[(cp, pm_nac)] = _limpiar_str(moda.iloc[0])

    def _resolver_pm_cp(row):
        if row["pm_cp"]:
            return row["pm_cp"]
        return mapa_pm_cp.get((row["contraparte"], row["pm_nac"]), "")

    df_out["pm_cp"] = df_out.apply(_resolver_pm_cp, axis=1)
    return df_out


def construir_datos_mensuales_agente(conn, anio, mes, codigo_agente):
    """
    Condensa por día (01 al último día del mes) las transacciones de un agente nacional:
    - Contratos (TCP) agrupados por contraparte y puntos de medida (compra 'r' y venta 'i')
    - Oportunidad (TOP) en MWh, US$/MWh y Total US$ (suma diaria de MWh * US$/MWh)
    """
    _asegurar_columnas_diario(conn)

    anio_int = int(anio)
    mes_int = int(mes)
    ag_clean = _limpiar_str(codigo_agente)
    mapa_ag = _obtener_mapa_agentes(conn)

    ultimo_dia = calendar.monthrange(anio_int, mes_int)[1]
    fechas_mes = [f"{anio_int:04d}-{mes_int:02d}-{d:02d}" for d in range(1, ultimo_dia + 1)]
    f_ini = fechas_mes[0]
    f_fin = fechas_mes[-1]

    try:
        df_tcp = ejecutar_consulta_df(
            """
            SELECT fecha_operacion AS fecha,
                   strftime('%H', fecha_hora) AS hora,
                   TRIM(COALESCE(agente_contraparte, '')) AS contraparte,
                   TRIM(COALESCE(punto_medida_contraparte, '')) AS pm_cp,
                   TRIM(COALESCE(punto_medida, '')) AS pm_nac,
                   LOWER(TRIM(COALESCE(tipo_transaccion, ''))) AS tipo,
                   UPPER(TRIM(COALESCE(tipo_contrato, ''))) AS tipo_contrato,
                   LOWER(TRIM(COALESCE(tipo_oferta, ''))) AS tipo_oferta,
                   COALESCE(mw_predespachados, 0.0) AS mwh
            FROM fact_contratos_tcp
            WHERE fecha_operacion BETWEEN ? AND ?
              AND TRIM(codigo_agente) = ?
              AND ABS(COALESCE(mw_predespachados, 0.0)) > 1e-9
            """,
            conn,
            params=[f_ini, f_fin, ag_clean],
        )
    except Exception:
        df_tcp = ejecutar_consulta_df(
            """
            SELECT fecha_operacion AS fecha,
                   strftime('%H', fecha_hora) AS hora,
                   TRIM(COALESCE(agente_contraparte, '')) AS contraparte,
                   '' AS pm_cp,
                   '' AS pm_nac,
                   LOWER(TRIM(COALESCE(tipo_transaccion, ''))) AS tipo,
                   UPPER(TRIM(COALESCE(tipo_contrato, ''))) AS tipo_contrato,
                   LOWER(TRIM(COALESCE(tipo_oferta, ''))) AS tipo_oferta,
                   COALESCE(mw_predespachados, 0.0) AS mwh
            FROM fact_contratos_tcp
            WHERE fecha_operacion BETWEEN ? AND ?
              AND TRIM(codigo_agente) = ?
              AND ABS(COALESCE(mw_predespachados, 0.0)) > 1e-9
            """,
            conn,
            params=[f_ini, f_fin, ag_clean],
        )

    try:
        df_top = ejecutar_consulta_df(
            """
            SELECT fecha_operacion AS fecha,
                   strftime('%H', fecha_hora) AS hora,
                   TRIM(COALESCE(punto_medida, '')) AS pm_nac,
                   LOWER(TRIM(COALESCE(tipo_transaccion, ''))) AS tipo,
                   COALESCE(precio_exante, 0.0) AS precio,
                   COALESCE(mw_predespachados, 0.0) AS mwh
            FROM fact_oportunidad_top
            WHERE fecha_operacion BETWEEN ? AND ?
              AND TRIM(codigo_agente) = ?
              AND ABS(COALESCE(mw_predespachados, 0.0)) > 1e-9
            """,
            conn,
            params=[f_ini, f_fin, ag_clean],
        )
    except Exception:
        df_top = ejecutar_consulta_df(
            """
            SELECT fecha_operacion AS fecha,
                   strftime('%H', fecha_hora) AS hora,
                   '' AS pm_nac,
                   LOWER(TRIM(COALESCE(tipo_transaccion, ''))) AS tipo,
                   COALESCE(precio_exante, 0.0) AS precio,
                   COALESCE(mw_predespachados, 0.0) AS mwh
            FROM fact_oportunidad_top
            WHERE fecha_operacion BETWEEN ? AND ?
              AND TRIM(codigo_agente) = ?
              AND ABS(COALESCE(mw_predespachados, 0.0)) > 1e-9
            """,
            conn,
            params=[f_ini, f_fin, ag_clean],
        )

    es_enee = "ENEE" in ag_clean.upper()
    df_flex = pd.DataFrame()
    if not df_tcp.empty and es_enee:
        mask_flex = (
            (df_tcp["tipo"] == "i")
            & (df_tcp["tipo_contrato"] == "CNFFF")
            & (df_tcp["tipo_oferta"] == "o.i. flexibilidad")
        )
        df_flex = df_tcp[mask_flex].copy()
        df_tcp = df_tcp[~mask_flex].copy()

    compras_cols = []
    ventas_cols = []

    if not df_tcp.empty:
        df_tcp["fecha"] = df_tcp["fecha"].astype(str).str[:10]
        df_tcp = _completar_pm_cp_por_relacion(df_tcp)

        for tipo_tr, destino in [("r", compras_cols), ("i", ventas_cols)]:
            sub = df_tcp[df_tcp["tipo"] == tipo_tr]
            if sub.empty:
                continue
            pares = (
                sub[["contraparte", "pm_cp", "pm_nac"]]
                .drop_duplicates()
                .sort_values(["contraparte", "pm_cp", "pm_nac"])
            )
            for _, par in pares.iterrows():
                cp = par["contraparte"]
                pm_cp = par["pm_cp"]
                pm_nac = par["pm_nac"]
                grp = (
                    sub[
                        (sub["contraparte"] == cp)
                        & (sub["pm_cp"] == pm_cp)
                        & (sub["pm_nac"] == pm_nac)
                    ]
                    .groupby("fecha")["mwh"]
                    .sum()
                    .to_dict()
                )
                destino.append({
                    "cp": cp,
                    "nombre_cp": mapa_ag.get(cp) or cp,
                    "pm_cp": pm_cp or "-",
                    "pm_nac": pm_nac or "-",
                    "valores": {f: float(grp.get(f, 0.0)) for f in fechas_mes},
                })

    op_compra_pm = ""
    op_venta_pm = ""
    op_compra_mwh = {f: 0.0 for f in fechas_mes}
    op_compra_usd = {f: 0.0 for f in fechas_mes}
    op_compra_monto = {f: 0.0 for f in fechas_mes}
    op_venta_mwh = {f: 0.0 for f in fechas_mes}
    op_venta_usd = {f: 0.0 for f in fechas_mes}
    op_venta_monto = {f: 0.0 for f in fechas_mes}

    if not df_top.empty:
        df_top["fecha"] = df_top["fecha"].astype(str).str[:10]
        df_top["pm_nac"] = df_top["pm_nac"].apply(_limpiar_str)
        df_top["monto_fila"] = df_top["mwh"] * df_top["precio"]

        for tipo_tr, dict_mwh, dict_usd, dict_monto, is_compra in [
            ("r", op_compra_mwh, op_compra_usd, op_compra_monto, True),
            ("i", op_venta_mwh, op_venta_usd, op_venta_monto, False),
        ]:
            sub_op = df_top[df_top["tipo"] == tipo_tr]
            if not sub_op.empty:
                pms = [p for p in sub_op["pm_nac"].unique().tolist() if p]
                pm_txt = " / ".join(sorted(pms))
                if is_compra:
                    op_compra_pm = pm_txt
                else:
                    op_venta_pm = pm_txt

                for f, grp in sub_op.groupby("fecha"):
                    if f not in dict_mwh:
                        continue
                    tot_m = float(grp["mwh"].sum())
                    tot_monto = float(grp["monto_fila"].sum())
                    dict_mwh[f] = tot_m
                    dict_monto[f] = tot_monto
                    if tot_m > 1e-9:
                        dict_usd[f] = tot_monto / tot_m
                    else:
                        dict_usd[f] = float(grp["precio"].mean())

    if not df_flex.empty:
        df_flex["fecha"] = df_flex["fecha"].astype(str).str[:10]
        for f, grp in df_flex.groupby("fecha"):
            if f in op_venta_mwh:
                op_venta_mwh[f] += float(grp["mwh"].abs().sum())

    filas_df = []
    for f in fechas_mes:
        fila = {"Fecha": f}
        tot_comp = 0.0
        for idx, c_info in enumerate(compras_cols, 1):
            val = c_info["valores"][f]
            tot_comp += val
            etiq = f"{c_info['cp']} ({c_info['pm_nac']})"
            if etiq in fila:
                etiq = f"{etiq} #{idx}"
            fila[etiq] = val
        if compras_cols:
            fila["Total Compra (MWh)"] = tot_comp

        tot_vent = 0.0
        for idx, v_info in enumerate(ventas_cols, 1):
            val = v_info["valores"][f]
            tot_vent += val
            etiq = f"Venta {v_info['cp']} ({v_info['pm_nac']})"
            if etiq in fila:
                etiq = f"{etiq} #{idx}"
            fila[etiq] = val
        if ventas_cols:
            fila["Total Venta (MWh)"] = tot_vent

        oc_m = op_compra_mwh[f]
        oc_u = op_compra_usd[f]
        oc_tot = op_compra_monto[f]

        ov_m = op_venta_mwh[f]
        ov_u = op_venta_usd[f]
        ov_tot = op_venta_monto[f]

        fila["Compras Op. (MWh)"] = oc_m
        fila["Compras Op. (US$/MWh)"] = oc_u
        fila["Compras Op. (Total US$)"] = oc_tot
        fila["Ventas Op. (MWh)"] = ov_m
        fila["Ventas Op. (US$/MWh)"] = ov_u
        fila["Ventas Op. (Total US$)"] = ov_tot
        filas_df.append(fila)

    df_resumen = pd.DataFrame(filas_df)
    nombre_mes = MESES_LARGO_ES.get(mes_int, f"{mes_int:02d}").upper()

    return {
        "anio": anio_int,
        "mes": mes_int,
        "mes_titulo": f"{nombre_mes} {anio_int}",
        "fechas": fechas_mes,
        "codigo_agente": ag_clean,
        "nombre_agente": mapa_ag.get(ag_clean) or ag_clean,
        "compras_cols": compras_cols,
        "ventas_cols": ventas_cols,
        "op_compra_pm": op_compra_pm,
        "op_venta_pm": op_venta_pm,
        "op_compra_mwh": op_compra_mwh,
        "op_compra_usd": op_compra_usd,
        "op_compra_monto": op_compra_monto,
        "op_venta_mwh": op_venta_mwh,
        "op_venta_usd": op_venta_usd,
        "op_venta_monto": op_venta_monto,
        "df_resumen": df_resumen,
    }


def generar_pdf_mensual_agente_cnd(
    conn,
    anio,
    mes,
    codigo_agente,
    ruta_logo="logo_cnd.png",
    elaborado_por="",
    ruta_salida=None,
):
    """
    Genera el PDF institucional 'INFORME MENSUAL DE TRANSACCIONES REGIONALES'
    condensado por día para un agente nacional.
    """
    datos = construir_datos_mensuales_agente(conn, anio, mes, codigo_agente)
    ag_clean = datos["codigo_agente"]
    anio_int = datos["anio"]
    mes_int = datos["mes"]

    if not ruta_salida:
        ruta_salida = f"Informe_Mensual_Transacciones_{ag_clean}_{anio_int:04d}{mes_int:02d}.pdf"

    compras_cols = datos["compras_cols"]
    ventas_cols = datos["ventas_cols"]
    n_comp = len(compras_cols)
    n_vent = len(ventas_cols)

    total_cols = 1 + (n_comp + 1 if n_comp > 0 else 0) + (n_vent + 1 if n_vent > 0 else 0) + 6
    pagesize = landscape(letter) if total_cols > 6 else letter

    doc = SimpleDocTemplate(
        ruta_salida,
        pagesize=pagesize,
        leftMargin=6.5 * mm,
        rightMargin=6.5 * mm,
        topMargin=6.5 * mm,
        bottomMargin=6.5 * mm,
    )
    ancho_util = doc.width

    st_titulo = ParagraphStyle(
        "TituloMensualCND",
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=12,
        alignment=TA_CENTER,
    )
    st_subtitulo = ParagraphStyle(
        "SubtituloMensualCND",
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=10.5,
        alignment=TA_CENTER,
    )
    st_fecha = ParagraphStyle(
        "FechaMensualCND",
        fontName="Helvetica-Bold",
        fontSize=8.0,
        leading=10.0,
        alignment=TA_CENTER,
    )
    st_hdr = ParagraphStyle(
        "HdrMensualTabla",
        fontName="Helvetica-Bold",
        fontSize=6.1,
        leading=7.3,
        alignment=TA_CENTER,
    )
    st_hdr_small = ParagraphStyle(
        "HdrMensualTablaSmall",
        fontName="Helvetica-Bold",
        fontSize=5.7,
        leading=6.8,
        alignment=TA_CENTER,
    )
    st_firma = ParagraphStyle(
        "FirmaMensualCND",
        fontName="Helvetica",
        fontSize=7.8,
        leading=9.5,
        alignment=TA_CENTER,
    )

    elementos = []

    logo_obj = _crear_logo_cnd_ajustado(ruta_logo, alto_objetivo=12 * mm, max_ancho=60 * mm)
    col_logo_w = 64 * mm
    col_tit_w = ancho_util - col_logo_w

    bloque_titulos = [
        Paragraph("INFORME MENSUAL DE TRANSACCIONES REGIONALES", st_titulo),
        Paragraph(f"AGENTE {ag_clean}", st_subtitulo),
        Paragraph(datos["mes_titulo"], st_fecha),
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
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
        ])
    )
    elementos.append(tbl_encabezado)
    elementos.append(Spacer(1, 1.8 * mm))

    mostrar_bloque_compra = n_comp > 0 or (n_comp == 0 and n_vent == 0)
    cols_bloque_venta = n_vent

    pesos_columnas = [0.95]

    fila0 = [Paragraph("FECHA", st_hdr)]
    fila1 = [""]
    fila2 = [""]
    fila3 = [""]
    fila4 = [""]
    fila5 = [""]

    spans = [("SPAN", (0, 0), (0, 5))]
    col_idx = 1

    if mostrar_bloque_compra:
        if n_comp > 0:
            for c_info in compras_cols:
                fila0.append(Paragraph(c_info["nombre_cp"], st_hdr))
                fila1.append(Paragraph(c_info["cp"], st_hdr))
                fila2.append(Paragraph("Compra de Energía (MWh)", st_hdr_small))
                fila3.append(Paragraph("Punto Medida Contraparte /<br/>Punto de Medida Agente Nacional", st_hdr_small))
                fila4.append(Paragraph(f"{c_info['pm_cp']}<br/>{c_info['pm_nac']}", st_hdr_small))
                fila5.append("")
                spans.append(("SPAN", (col_idx, 4), (col_idx, 5)))
                pesos_columnas.append(1.18)
                col_idx += 1
        else:
            fila0.append(Paragraph("SIN CONTRATOS", st_hdr))
            fila1.append(Paragraph("-", st_hdr))
            fila2.append(Paragraph("Compra de Energía (MWh)", st_hdr_small))
            fila3.append(Paragraph("Punto de Medida Agente Nacional", st_hdr_small))
            fila4.append(Paragraph("-", st_hdr_small))
            fila5.append("")
            spans.append(("SPAN", (col_idx, 4), (col_idx, 5)))
            pesos_columnas.append(1.10)
            col_idx += 1

        fila0.append(Paragraph("Total Compra de Energía (MWh)", st_hdr))
        fila1.append("")
        fila2.append("")
        fila3.append("")
        fila4.append("")
        fila5.append("")
        spans.append(("SPAN", (col_idx, 0), (col_idx, 5)))
        pesos_columnas.append(1.00)
        col_idx += 1

    if cols_bloque_venta > 0:
        for v_info in ventas_cols:
            fila0.append(Paragraph(v_info["nombre_cp"], st_hdr))
            fila1.append(Paragraph(v_info["cp"], st_hdr))
            fila2.append(Paragraph("Venta de Energía (MWh)", st_hdr_small))
            fila3.append(Paragraph("Punto Medida Contraparte /<br/>Punto de Medida Agente Nacional", st_hdr_small))
            fila4.append(Paragraph(f"{v_info['pm_cp']}<br/>{v_info['pm_nac']}", st_hdr_small))
            fila5.append("")
            spans.append(("SPAN", (col_idx, 4), (col_idx, 5)))
            pesos_columnas.append(1.18)
            col_idx += 1

        fila0.append(Paragraph("Total Venta de Energía (MWh)", st_hdr))
        fila1.append("")
        fila2.append("")
        fila3.append("")
        fila4.append("")
        fila5.append("")
        spans.append(("SPAN", (col_idx, 0), (col_idx, 5)))
        pesos_columnas.append(1.00)
        col_idx += 1

    c_op_comp_ini = col_idx
    fila0.extend([Paragraph("COMPRAS OPORTUNIDAD", st_hdr), "", ""])
    fila1.extend(["", "", ""])
    fila2.extend(["", "", ""])
    fila3.extend([Paragraph("Punto de Medida Agente Nacional", st_hdr_small), "", ""])
    fila4.extend([Paragraph(datos["op_compra_pm"] or "-", st_hdr_small), "", ""])
    fila5.extend([
        Paragraph("MWh", st_hdr_small),
        Paragraph("US$/MWh", st_hdr_small),
        Paragraph("Total US$", st_hdr_small),
    ])
    spans.append(("SPAN", (c_op_comp_ini, 0), (c_op_comp_ini + 2, 2)))
    spans.append(("SPAN", (c_op_comp_ini, 3), (c_op_comp_ini + 2, 3)))
    spans.append(("SPAN", (c_op_comp_ini, 4), (c_op_comp_ini + 2, 4)))
    pesos_columnas.extend([0.85, 0.85, 0.95])
    col_idx += 3

    c_op_vent_ini = col_idx
    fila0.extend([Paragraph("VENTAS OPORTUNIDAD", st_hdr), "", ""])
    fila1.extend(["", "", ""])
    fila2.extend(["", "", ""])
    fila3.extend([Paragraph("Punto de Medida Agente Nacional", st_hdr_small), "", ""])
    fila4.extend([Paragraph(datos["op_venta_pm"] or "-", st_hdr_small), "", ""])
    fila5.extend([
        Paragraph("MWh", st_hdr_small),
        Paragraph("US$/MWh", st_hdr_small),
        Paragraph("Total US$", st_hdr_small),
    ])
    spans.append(("SPAN", (c_op_vent_ini, 0), (c_op_vent_ini + 2, 2)))
    spans.append(("SPAN", (c_op_vent_ini, 3), (c_op_vent_ini + 2, 3)))
    spans.append(("SPAN", (c_op_vent_ini, 4), (c_op_vent_ini + 2, 4)))
    pesos_columnas.extend([0.85, 0.85, 0.95])
    col_idx += 3

    data_tabla = [fila0, fila1, fila2, fila3, fila4, fila5]

    totales_comp_cols = [0.0] * max(n_comp, 1)
    totales_vent_cols = [0.0] * n_vent
    tot_op_comp_mwh = 0.0
    tot_op_comp_monto = 0.0
    tot_op_vent_mwh = 0.0
    tot_op_vent_monto = 0.0

    for f in datos["fechas"]:
        dt_f = datetime.strptime(f, "%Y-%m-%d")
        fila_f = [f"{dt_f.day:02d}/{dt_f.month:02d}/{dt_f.year}"]

        if mostrar_bloque_compra:
            if n_comp > 0:
                suma_f_comp = 0.0
                for idx, c_info in enumerate(compras_cols):
                    v = c_info["valores"][f]
                    totales_comp_cols[idx] += v
                    suma_f_comp += v
                    fila_f.append(f"{v:,.3f}")
                fila_f.append(f"{suma_f_comp:,.3f}")
            else:
                fila_f.extend(["0.000", "0.000"])

        if cols_bloque_venta > 0:
            suma_f_vent = 0.0
            for idx, v_info in enumerate(ventas_cols):
                v = v_info["valores"][f]
                totales_vent_cols[idx] += v
                suma_f_vent += v
                fila_f.append(f"{v:,.3f}")
            fila_f.append(f"{suma_f_vent:,.3f}")

        oc_m = datos["op_compra_mwh"][f]
        oc_u = datos["op_compra_usd"][f]
        oc_tot = datos["op_compra_monto"][f]

        ov_m = datos["op_venta_mwh"][f]
        ov_u = datos["op_venta_usd"][f]
        ov_tot = datos["op_venta_monto"][f]

        tot_op_comp_mwh += oc_m
        tot_op_comp_monto += oc_tot
        tot_op_vent_mwh += ov_m
        tot_op_vent_monto += ov_tot

        fila_f.extend([
            f"{oc_m:,.2f}",
            f"{oc_u:,.2f}",
            f"{oc_tot:,.2f}",
            f"{ov_m:,.2f}",
            f"{ov_u:,.2f}",
            f"{ov_tot:,.2f}",
        ])
        data_tabla.append(fila_f)

    fila_tot = ["TOTAL"]
    if mostrar_bloque_compra:
        if n_comp > 0:
            for t_c in totales_comp_cols:
                fila_tot.append(f"{t_c:,.3f}")
            fila_tot.append(f"{sum(totales_comp_cols):,.3f}")
        else:
            fila_tot.extend(["0.000", "0.000"])

    if cols_bloque_venta > 0:
        for t_v in totales_vent_cols:
            fila_tot.append(f"{t_v:,.3f}")
        fila_tot.append(f"{sum(totales_vent_cols):,.3f}")

    prom_pond_comp = (tot_op_comp_monto / tot_op_comp_mwh) if tot_op_comp_mwh > 1e-9 else 0.0
    prom_pond_vent = (tot_op_vent_monto / tot_op_vent_mwh) if tot_op_vent_mwh > 1e-9 else 0.0
    fila_tot.extend([
        f"{tot_op_comp_mwh:,.2f}",
        f"{prom_pond_comp:,.2f}",
        f"{tot_op_comp_monto:,.2f}",
        f"{tot_op_vent_mwh:,.2f}",
        f"{prom_pond_vent:,.2f}",
        f"{tot_op_vent_monto:,.2f}",
    ])
    data_tabla.append(fila_tot)

    suma_pesos = sum(pesos_columnas) or 1.0
    col_widths = [ancho_util * (p / suma_pesos) for p in pesos_columnas]

    tabla = Table(data_tabla, colWidths=col_widths, repeatRows=6)

    estilo = [
        ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
        ("BOX", (0, 0), (-1, -1), 1.0, colors.black),
        ("BOX", (0, 0), (-1, 5), 1.0, colors.black),
        ("FONTNAME", (0, 0), (-1, 5), "Helvetica-Bold"),
        ("FONTNAME", (0, 6), (-1, -2), "Helvetica"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 6), (-1, -1), 6.0),
        ("ALIGN", (0, 0), (-1, 5), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 6), (0, -1), "CENTER"),
        ("ALIGN", (1, 6), (-1, -1), "RIGHT"),
        ("BACKGROUND", (0, 0), (-1, 5), colors.HexColor("#F8FAFC")),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#EEF2F6")),
        ("TOPPADDING", (0, 0), (-1, 5), 1.0),
        ("BOTTOMPADDING", (0, 0), (-1, 5), 1.0),
        ("TOPPADDING", (0, 6), (-1, -1), 0.8),
        ("BOTTOMPADDING", (0, 6), (-1, -1), 0.8),
        ("LEFTPADDING", (0, 0), (-1, -1), 1.3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1.3),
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
