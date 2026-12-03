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

from db_mer import ejecutar_consulta_df, es_postgres, ESQUEMA_PG
from potencia_mer import (
    TARIFA_POTENCIA_6GPANAM,
    calcular_potencia_mensual_bd,
)
from reporte_diario_agente_pdf import (
    _limpiar_str,
    _asegurar_columnas_diario,
    _obtener_mapa_agentes,
    _crear_logo_cnd_ajustado,
    MESES_LARGO_ES,
)


def _tbl(conn, nombre_tabla: str) -> str:
    if es_postgres(conn) and "." not in nombre_tabla:
        return f"{ESQUEMA_PG}.{nombre_tabla}"
    return nombre_tabla


def _obtener_codigos_agentes_nacionales(conn, anio, mes, pais_prefijo="3"):
    """Obtiene los códigos de agentes nacionales (por defecto '3' = HN) presentes en el mes o en catálogo."""
    anio_int = int(anio)
    mes_int = int(mes)
    ultimo_dia = calendar.monthrange(anio_int, mes_int)[1]
    f_ini = f"{anio_int:04d}-{mes_int:02d}-01"
    f_fin = f"{anio_int:04d}-{mes_int:02d}-{ultimo_dia:02d}"

    tbl_tcp = _tbl(conn, "fact_contratos_tcp")
    tbl_top = _tbl(conn, "fact_oportunidad_top")
    tbl_nac = _tbl(conn, "dim_agentes_nacionales")

    codigos = set()
    try:
        df_bd = ejecutar_consulta_df(
            f"""
            SELECT DISTINCT UPPER(TRIM(codigo_agente)) AS cod
            FROM {tbl_tcp}
            WHERE fecha_operacion BETWEEN ? AND ?
              AND TRIM(COALESCE(codigo_agente, '')) != ''
            UNION
            SELECT DISTINCT UPPER(TRIM(codigo_agente)) AS cod
            FROM {tbl_top}
            WHERE fecha_operacion BETWEEN ? AND ?
              AND TRIM(COALESCE(codigo_agente, '')) != ''
            """,
            conn,
            params=[f_ini, f_fin, f_ini, f_fin],
        )
        for c in df_bd["cod"].tolist():
            limpio = _limpiar_str(c).upper()
            if limpio and (not pais_prefijo or limpio.startswith(pais_prefijo)):
                codigos.add(limpio)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    try:
        df_nac = ejecutar_consulta_df(
            f"""
            SELECT UPPER(TRIM(codigo_agente)) AS cod
            FROM {tbl_nac}
            WHERE COALESCE(activo, 1) = 1
            """,
            conn,
        )
        for c in df_nac["cod"].tolist():
            limpio = _limpiar_str(c).upper()
            if limpio and (not pais_prefijo or limpio.startswith(pais_prefijo)):
                codigos.add(limpio)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    if not codigos and pais_prefijo == "3":
        codigos.update(["3DENEE", "3GENEE"])

    orden_prioridad = {"3DENEE": 0, "3GENEE": 1}
    return sorted(codigos, key=lambda x: (orden_prioridad.get(x, 99), x))


def _calcular_potencia_nodo(conn, anio, mes, codigo_nodo, mw_base=0.0, horas_disponibles=None):
    """
    Calcula automáticamente el cargo por potencia del mes desde BD (fact_potencia_horaria_mer).
    Si se pasa `horas_disponibles` explícitamente, respeta ese override manual.
    """
    mw_b_fallback = float(mw_base or 0.0)
    tarifa_fallback = float(TARIFA_POTENCIA_6GPANAM or 8780.0)
    horas_tot_fallback = float(calendar.monthrange(int(anio), int(mes))[1] * 24)

    info_bd = None
    try:
        info_bd = calcular_potencia_mensual_bd(
            conn=conn,
            anio=int(anio),
            mes=int(mes),
            codigo_nodo=codigo_nodo,
            mw_base_default=mw_b_fallback,
            tarifa_default=tarifa_fallback,
        )
    except TypeError:
        try:
            info_bd = calcular_potencia_mensual_bd(
                conn, int(anio), int(mes), codigo_nodo, mw_b_fallback, tarifa_fallback
            )
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            info_bd = None
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        info_bd = None

    if isinstance(info_bd, dict):
        mw_b = float(info_bd.get("mw_base", mw_b_fallback) or mw_b_fallback)
        tarifa = float(info_bd.get("tarifa", tarifa_fallback) or tarifa_fallback)
        horas_tot = float(info_bd.get("horas_totales", horas_tot_fallback) or horas_tot_fallback)
        mw_pagar_bd = float(info_bd.get("mw_pagar", mw_b) or 0.0)
        total_usd_bd = float(info_bd.get("total_usd", mw_pagar_bd * tarifa) or 0.0)
    elif isinstance(info_bd, (tuple, list)) and len(info_bd) >= 3:
        mw_pagar_bd = float(info_bd[0] or 0.0)
        tarifa = float(info_bd[1] or tarifa_fallback)
        total_usd_bd = float(info_bd[2] or 0.0)
        mw_b = mw_b_fallback
        horas_tot = horas_tot_fallback
    else:
        mw_b = mw_b_fallback
        tarifa = tarifa_fallback
        horas_tot = horas_tot_fallback
        mw_pagar_bd = mw_b
        total_usd_bd = mw_pagar_bd * tarifa

    if horas_disponibles is not None:
        horas_disp = max(0.0, min(float(horas_disponibles), horas_tot))
        factor = (horas_disp / horas_tot) if horas_tot > 0 else 1.0
        mw_pagar = mw_b * factor
        total_usd = mw_pagar * tarifa
        return mw_pagar, tarifa, total_usd

    return mw_pagar_bd, tarifa, total_usd_bd


def construir_datos_mensuales_todos_agentes(conn, anio, mes, agentes=None, pais_prefijo="3"):
    """
    Condensa por día (01 al último día del mes) las transacciones de todos los agentes
    nacionales (ej. 3DENEE, 3GENEE) en una estructura lista para tabla y PDF en 1 hoja.
    """
    _asegurar_columnas_diario(conn)

    anio_int = int(anio)
    mes_int = int(mes)
    mapa_ag = _obtener_mapa_agentes(conn)

    ultimo_dia = calendar.monthrange(anio_int, mes_int)[1]
    fechas_mes = [f"{anio_int:04d}-{mes_int:02d}-{d:02d}" for d in range(1, ultimo_dia + 1)]
    f_ini = fechas_mes[0]
    f_fin = fechas_mes[-1]

    if agentes:
        lista_ag = [_limpiar_str(a).upper() for a in agentes if _limpiar_str(a)]
    else:
        lista_ag = _obtener_codigos_agentes_nacionales(conn, anio_int, mes_int, pais_prefijo=pais_prefijo)

    if not lista_ag:
        lista_ag = ["3DENEE", "3GENEE"]

    placeholders = ", ".join(["?"] * len(lista_ag))
    params_base = [f_ini, f_fin] + lista_ag
    tbl_tcp = _tbl(conn, "fact_contratos_tcp")
    tbl_top = _tbl(conn, "fact_oportunidad_top")

    try:
        df_tcp = ejecutar_consulta_df(
            f"""
            SELECT fecha_operacion AS fecha,
                   UPPER(TRIM(COALESCE(codigo_agente, ''))) AS agente,
                   LOWER(TRIM(COALESCE(tipo_transaccion, ''))) AS tipo,
                   UPPER(TRIM(COALESCE(tipo_contrato, ''))) AS tipo_contrato,
                   LOWER(TRIM(COALESCE(tipo_oferta, ''))) AS tipo_oferta,
                   COALESCE(mw_predespachados, 0.0) AS mwh
            FROM {tbl_tcp}
            WHERE fecha_operacion BETWEEN ? AND ?
              AND UPPER(TRIM(codigo_agente)) IN ({placeholders})
              AND ABS(COALESCE(mw_predespachados, 0.0)) > 1e-9
            """,
            conn,
            params=params_base,
        )
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        df_tcp = pd.DataFrame(columns=["fecha", "agente", "tipo", "tipo_contrato", "tipo_oferta", "mwh"])

    try:
        df_top = ejecutar_consulta_df(
            f"""
            SELECT fecha_operacion AS fecha,
                   UPPER(TRIM(COALESCE(codigo_agente, ''))) AS agente,
                   LOWER(TRIM(COALESCE(tipo_transaccion, ''))) AS tipo,
                   COALESCE(precio_exante, 0.0) AS precio,
                   COALESCE(mw_predespachados, 0.0) AS mwh
            FROM {tbl_top}
            WHERE fecha_operacion BETWEEN ? AND ?
              AND UPPER(TRIM(codigo_agente)) IN ({placeholders})
              AND ABS(COALESCE(mw_predespachados, 0.0)) > 1e-9
            """,
            conn,
            params=params_base,
        )
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        df_top = pd.DataFrame(columns=["fecha", "agente", "tipo", "precio", "mwh"])

    resumen_agentes = {}
    for ag in lista_ag:
        resumen_agentes[ag] = {
            "nombre": mapa_ag.get(ag) or ag,
            "tcp_compra": {f: 0.0 for f in fechas_mes},
            "tcp_venta": {f: 0.0 for f in fechas_mes},
            "op_compra_mwh": {f: 0.0 for f in fechas_mes},
            "op_compra_monto": {f: 0.0 for f in fechas_mes},
            "op_venta_mwh": {f: 0.0 for f in fechas_mes},
            "op_venta_monto": {f: 0.0 for f in fechas_mes},
        }

    if not df_tcp.empty:
        df_tcp["fecha"] = df_tcp["fecha"].astype(str).str[:10]
        df_tcp["agente"] = df_tcp["agente"].apply(lambda x: _limpiar_str(x).upper())

        for _, r in df_tcp.iterrows():
            f = r["fecha"]
            ag = r["agente"]
            if f not in fechas_mes or ag not in resumen_agentes:
                continue
            tipo = r["tipo"]
            t_cont = r["tipo_contrato"]
            t_of = r["tipo_oferta"]
            mwh = float(r["mwh"] or 0.0)

            es_enee = "ENEE" in ag
            es_flex = es_enee and tipo == "i" and t_cont == "CNFFF" and t_of == "o.i. flexibilidad"
            if es_flex:
                resumen_agentes[ag]["op_venta_mwh"][f] += abs(mwh)
            elif tipo == "r":
                resumen_agentes[ag]["tcp_compra"][f] += mwh
            elif tipo == "i":
                resumen_agentes[ag]["tcp_venta"][f] += mwh

    if not df_top.empty:
        df_top["fecha"] = df_top["fecha"].astype(str).str[:10]
        df_top["agente"] = df_top["agente"].apply(lambda x: _limpiar_str(x).upper())

        for _, r in df_top.iterrows():
            f = r["fecha"]
            ag = r["agente"]
            if f not in fechas_mes or ag not in resumen_agentes:
                continue
            tipo = r["tipo"]
            mwh = float(r["mwh"] or 0.0)
            precio = float(r["precio"] or 0.0)
            monto = mwh * precio

            if tipo == "r":
                resumen_agentes[ag]["op_compra_mwh"][f] += mwh
                resumen_agentes[ag]["op_compra_monto"][f] += monto
            elif tipo == "i":
                resumen_agentes[ag]["op_venta_mwh"][f] += mwh
                resumen_agentes[ag]["op_venta_monto"][f] += monto

    filas_df = []
    for f in fechas_mes:
        fila = {"Fecha": f}
        for ag in lista_ag:
            d_ag = resumen_agentes[ag]
            tc = d_ag["tcp_compra"][f]
            tv = d_ag["tcp_venta"][f]
            oc_m = d_ag["op_compra_mwh"][f]
            oc_tot = d_ag["op_compra_monto"][f]
            oc_u = (oc_tot / oc_m) if oc_m > 1e-9 else 0.0

            ov_m = d_ag["op_venta_mwh"][f]
            ov_tot = d_ag["op_venta_monto"][f]
            ov_u = (ov_tot / ov_m) if ov_m > 1e-9 else 0.0

            fila[f"{ag} Compra Cont. (MWh)"] = tc
            fila[f"{ag} Venta Cont. (MWh)"] = tv
            fila[f"{ag} Compra Op. (MWh)"] = oc_m
            fila[f"{ag} Compra Op. (US$/MWh)"] = oc_u
            fila[f"{ag} Compra Op. (Total US$)"] = oc_tot
            fila[f"{ag} Venta Op. (MWh)"] = ov_m
            fila[f"{ag} Venta Op. (US$/MWh)"] = ov_u
            fila[f"{ag} Venta Op. (Total US$)"] = ov_tot
        filas_df.append(fila)

    df_resumen = pd.DataFrame(filas_df)
    nombre_mes = MESES_LARGO_ES.get(mes_int, f"{mes_int:02d}").upper()

    return {
        "anio": anio_int,
        "mes": mes_int,
        "mes_titulo": f"{nombre_mes} {anio_int}",
        "fechas": fechas_mes,
        "agentes": lista_ag,
        "resumen_agentes": resumen_agentes,
        "df_resumen": df_resumen,
    }


def generar_pdf_mensual_todos_agentes_cnd(
    conn,
    anio,
    mes,
    agentes=None,
    pais_prefijo="3",
    ruta_logo="logo_cnd.png",
    elaborado_por="",
    ruta_salida=None,
    mw_base_3183_012=30.0,
    horas_disp_3183_012=None,
    mw_base_3310_006=20.0,
    horas_disp_3310_006=None,
):
    """
    Genera el PDF institucional en UNA SOLA HOJA condensando por día las transacciones
    de todos los agentes nacionales (ej. 3DENEE y 3GENEE), leyendo automáticamente desde BD
    el cálculo por periodo horario con penalización proporcional a MW.
    """
    datos = construir_datos_mensuales_todos_agentes(
        conn, anio, mes, agentes=agentes, pais_prefijo=pais_prefijo
    )
    anio_int = datos["anio"]
    mes_int = datos["mes"]
    lista_ag = datos["agentes"]
    resumen_ag = datos["resumen_agentes"]
    fechas_mes = datos["fechas"]

    etiqueta_ags = "_".join(lista_ag[:4]) if lista_ag else "NACIONALES"
    if not ruta_salida:
        ruta_salida = f"Informe_Mensual_Agentes_{etiqueta_ags}_{anio_int:04d}{mes_int:02d}.pdf"

    pagesize = landscape(letter)
    doc = SimpleDocTemplate(
        ruta_salida,
        pagesize=pagesize,
        leftMargin=5.5 * mm,
        rightMargin=5.5 * mm,
        topMargin=5.5 * mm,
        bottomMargin=5.5 * mm,
    )
    ancho_util = doc.width

    st_titulo = ParagraphStyle(
        "TituloTodosAgCND",
        fontName="Helvetica-Bold",
        fontSize=9.5,
        leading=11.5,
        alignment=TA_CENTER,
    )
    st_subtitulo = ParagraphStyle(
        "SubtituloTodosAgCND",
        fontName="Helvetica-Bold",
        fontSize=8.0,
        leading=9.8,
        alignment=TA_CENTER,
    )
    st_fecha = ParagraphStyle(
        "FechaTodosAgCND",
        fontName="Helvetica-Bold",
        fontSize=7.6,
        leading=9.2,
        alignment=TA_CENTER,
    )
    st_hdr = ParagraphStyle(
        "HdrTodosAg",
        fontName="Helvetica-Bold",
        fontSize=5.6,
        leading=6.6,
        alignment=TA_CENTER,
    )
    st_hdr_small = ParagraphStyle(
        "HdrTodosAgSmall",
        fontName="Helvetica-Bold",
        fontSize=5.1,
        leading=6.0,
        alignment=TA_CENTER,
    )
    st_firma = ParagraphStyle(
        "FirmaTodosAgCND",
        fontName="Helvetica",
        fontSize=7.2,
        leading=8.8,
        alignment=TA_CENTER,
    )

    elementos = []

    logo_obj = _crear_logo_cnd_ajustado(ruta_logo, alto_objetivo=10.5 * mm, max_ancho=54 * mm)
    col_logo_w = 58 * mm
    col_tit_w = ancho_util - col_logo_w

    bloque_titulos = [
        Paragraph("INFORME MENSUAL DE TRANSACCIONES POR AGENTE NACIONAL", st_titulo),
        Paragraph(f"AGENTES: {', '.join(lista_ag)}", st_subtitulo),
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
    elementos.append(Spacer(1, 1.4 * mm))

    fila0 = [Paragraph("FECHA", st_hdr)]
    fila1 = [""]
    fila2 = [""]
    fila3 = [""]

    spans = [("SPAN", (0, 0), (0, 3))]
    pesos = [0.85]
    col_idx = 1

    for ag in lista_ag:
        nom_ag = resumen_ag[ag]["nombre"]
        fila0.extend([Paragraph(f"{ag} - {nom_ag}", st_hdr)] + [""] * 7)
        fila1.extend([
            Paragraph("CONTRATOS (MWh)", st_hdr_small),
            "",
            Paragraph("COMPRAS OPORTUNIDAD", st_hdr_small),
            "",
            "",
            Paragraph("VENTAS OPORTUNIDAD", st_hdr_small),
            "",
            "",
        ])
        fila2.extend([
            Paragraph("Compra", st_hdr_small),
            Paragraph("Venta", st_hdr_small),
            Paragraph("MWh", st_hdr_small),
            Paragraph("US$/MWh", st_hdr_small),
            Paragraph("Total US$", st_hdr_small),
            Paragraph("MWh", st_hdr_small),
            Paragraph("US$/MWh", st_hdr_small),
            Paragraph("Total US$", st_hdr_small),
        ])
        fila3.extend([""] * 8)

        spans.append(("SPAN", (col_idx, 0), (col_idx + 7, 0)))
        spans.append(("SPAN", (col_idx, 1), (col_idx + 1, 1)))
        spans.append(("SPAN", (col_idx + 2, 1), (col_idx + 4, 1)))
        spans.append(("SPAN", (col_idx + 5, 1), (col_idx + 7, 1)))
        for k in range(8):
            spans.append(("SPAN", (col_idx + k, 2), (col_idx + k, 3)))

        pesos.extend([0.92, 0.92, 0.88, 0.80, 0.94, 0.88, 0.80, 0.94])
        col_idx += 8

    data_tabla = [fila0, fila1, fila2, fila3]

    totales_ag = {
        ag: {
            "tc": 0.0,
            "tv": 0.0,
            "oc_m": 0.0,
            "oc_tot": 0.0,
            "ov_m": 0.0,
            "ov_tot": 0.0,
        }
        for ag in lista_ag
    }

    for f in fechas_mes:
        dt_f = datetime.strptime(f, "%Y-%m-%d")
        fila_f = [f"{dt_f.day:02d}/{dt_f.month:02d}/{dt_f.year}"]

        for ag in lista_ag:
            d_ag = resumen_ag[ag]
            tc = d_ag["tcp_compra"][f]
            tv = d_ag["tcp_venta"][f]
            oc_m = d_ag["op_compra_mwh"][f]
            oc_tot = d_ag["op_compra_monto"][f]
            oc_u = (oc_tot / oc_m) if oc_m > 1e-9 else 0.0

            ov_m = d_ag["op_venta_mwh"][f]
            ov_tot = d_ag["op_venta_monto"][f]
            ov_u = (ov_tot / ov_m) if ov_m > 1e-9 else 0.0

            totales_ag[ag]["tc"] += tc
            totales_ag[ag]["tv"] += tv
            totales_ag[ag]["oc_m"] += oc_m
            totales_ag[ag]["oc_tot"] += oc_tot
            totales_ag[ag]["ov_m"] += ov_m
            totales_ag[ag]["ov_tot"] += ov_tot

            fila_f.extend([
                f"{tc:,.3f}",
                f"{tv:,.3f}",
                f"{oc_m:,.3f}",
                f"{oc_u:,.2f}",
                f"{oc_tot:,.2f}",
                f"{ov_m:,.3f}",
                f"{ov_u:,.2f}",
                f"{ov_tot:,.2f}",
            ])

        data_tabla.append(fila_f)

    fila_tot = ["TOTAL"]
    for ag in lista_ag:
        t = totales_ag[ag]
        prom_c = (t["oc_tot"] / t["oc_m"]) if t["oc_m"] > 1e-9 else 0.0
        prom_v = (t["ov_tot"] / t["ov_m"]) if t["ov_m"] > 1e-9 else 0.0
        fila_tot.extend([
            f"{t['tc']:,.3f}",
            f"{t['tv']:,.3f}",
            f"{t['oc_m']:,.3f}",
            f"{prom_c:,.2f}",
            f"{t['oc_tot']:,.2f}",
            f"{t['ov_m']:,.3f}",
            f"{prom_v:,.2f}",
            f"{t['ov_tot']:,.2f}",
        ])
    data_tabla.append(fila_tot)

    idx_ag_pot = next((i for i, a in enumerate(lista_ag) if "3DENEE" in a), 0)
    base_ag_col = 1 + (idx_ag_pot * 8)

    slots_potencia = [
        (
            "Cargo por Potencia 6GPANAM 3_3183_012",
            "3_3183_012",
            mw_base_3183_012,
            horas_disp_3183_012,
            base_ag_col + 2,
            base_ag_col + 3,
            base_ag_col + 4,
        ),
        (
            "Cargo por Potencia 6GPANAM 3_3310_006",
            "3_3310_006",
            mw_base_3310_006,
            horas_disp_3310_006,
            base_ag_col + 5,
            base_ag_col + 6,
            base_ag_col + 7,
        ),
    ]

    for etiqueta_pot, cod_nodo, mw_b, h_d, col_mw, col_pu, col_tot in slots_potencia:
        mw_pagar, valor_unit, total_pot_usd = _calcular_potencia_nodo(
            conn=conn,
            anio=anio_int,
            mes=mes_int,
            codigo_nodo=cod_nodo,
            mw_base=mw_b,
            horas_disponibles=h_d,
        )
        fila_pot = [etiqueta_pot] + [""] * (len(fila_tot) - 1)
        fila_pot[col_mw] = f"{mw_pagar:,.3f}"
        fila_pot[col_pu] = f"{valor_unit:,.2f}"
        fila_pot[col_tot] = f"{total_pot_usd:,.2f}"
        data_tabla.append(fila_pot)

    suma_pesos = sum(pesos) or 1.0
    col_widths = [ancho_util * (p / suma_pesos) for p in pesos]

    tabla = Table(data_tabla, colWidths=col_widths, repeatRows=4)

    estilo = [
        ("GRID", (0, 0), (-1, -1), 0.45, colors.black),
        ("BOX", (0, 0), (-1, -1), 0.9, colors.black),
        ("BOX", (0, 0), (-1, 3), 0.9, colors.black),
        ("FONTNAME", (0, 0), (-1, 3), "Helvetica-Bold"),
        ("FONTNAME", (0, 4), (-1, -4), "Helvetica"),
        ("FONTNAME", (0, -3), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 4), (-1, -1), 5.2),
        ("ALIGN", (0, 0), (-1, 3), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 4), (0, -1), "CENTER"),
        ("ALIGN", (1, 4), (-1, -1), "RIGHT"),
        ("BACKGROUND", (0, 0), (-1, 3), colors.HexColor("#F8FAFC")),
        ("BACKGROUND", (0, -3), (-1, -3), colors.HexColor("#EEF2F6")),
        ("BACKGROUND", (0, -2), (-1, -1), colors.HexColor("#E2E8F0")),
        ("TOPPADDING", (0, 0), (-1, 3), 0.8),
        ("BOTTOMPADDING", (0, 0), (-1, 3), 0.8),
        ("TOPPADDING", (0, 4), (-1, -1), 0.55),
        ("BOTTOMPADDING", (0, 4), (-1, -1), 0.55),
        ("LEFTPADDING", (0, 0), (-1, -1), 1.0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1.0),
    ]
    estilo.extend(spans)
    tabla.setStyle(TableStyle(estilo))

    elementos.append(tabla)
    elementos.append(Spacer(1, 2.2 * mm))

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
            ("TOPPADDING", (0, 0), (-1, -1), 0.3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0.3),
        ])
    )
    elementos.append(tbl_firma)

    doc.build(elementos)
    return ruta_salida
