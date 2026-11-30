import os
import tempfile
from datetime import date, datetime
import pandas as pd
import streamlit as st

from db_mer import (
    obtener_conexion,
    ejecutar_consulta_df,
    ejecutar_sql,
    es_postgres,
)
from ofertas_mer import (
    asegurar_tabla_ofertas,
    cargar_ofertas_excel,
    obtener_mapa_precios_ofertas,
)
from reporte_diario_agente_pdf import (
    construir_datos_diarios_agente,
    generar_pdf_diario_agente_cnd,
    _obtener_mapa_agentes,
)
from reporte_mensual_agente_pdf import (
    construir_datos_mensuales_agente,
    generar_pdf_mensual_agente_cnd,
)

st.set_page_config(
    page_title="MER - Predespacho, Ofertas y Reportes",
    page_icon="⚡",
    layout="wide",
)


def _asegurar_tablas_base(conn):
    asegurar_tabla_ofertas(conn)
    cur = conn.cursor()
    if es_postgres(conn):
        ejecutar_sql(
            cur,
            """
            CREATE TABLE IF NOT EXISTS fact_contratos_tcp (
                fecha_operacion TEXT NOT NULL,
                fecha_hora TEXT NOT NULL,
                codigo_agente TEXT NOT NULL,
                tipo_transaccion TEXT NOT NULL,
                agente_contraparte TEXT DEFAULT '',
                punto_medida TEXT DEFAULT '',
                tipo_contrato TEXT DEFAULT '',
                tipo_oferta TEXT DEFAULT '',
                mw_predespachados REAL DEFAULT 0.0
            )
            """,
        )
        ejecutar_sql(
            cur,
            """
            CREATE TABLE IF NOT EXISTS fact_oportunidad_top (
                fecha_operacion TEXT NOT NULL,
                fecha_hora TEXT NOT NULL,
                codigo_agente TEXT NOT NULL,
                tipo_transaccion TEXT NOT NULL,
                precio_exante REAL DEFAULT 0.0,
                mw_predespachados REAL DEFAULT 0.0
            )
            """,
        )
    else:
        ejecutar_sql(
            cur,
            """
            CREATE TABLE IF NOT EXISTS fact_contratos_tcp (
                fecha_operacion TEXT NOT NULL,
                fecha_hora TEXT NOT NULL,
                codigo_agente TEXT NOT NULL,
                tipo_transaccion TEXT NOT NULL,
                agente_contraparte TEXT DEFAULT '',
                punto_medida TEXT DEFAULT '',
                tipo_contrato TEXT DEFAULT '',
                tipo_oferta TEXT DEFAULT '',
                mw_predespachados REAL DEFAULT 0.0
            )
            """,
        )
        ejecutar_sql(
            cur,
            """
            CREATE TABLE IF NOT EXISTS fact_oportunidad_top (
                fecha_operacion TEXT NOT NULL,
                fecha_hora TEXT NOT NULL,
                codigo_agente TEXT NOT NULL,
                tipo_transaccion TEXT NOT NULL,
                precio_exante REAL DEFAULT 0.0,
                mw_predespachados REAL DEFAULT 0.0
            )
            """,
        )
    conn.commit()
    cur.close()


def _cargar_predespachos_csv_xlsx(conn, archivos):
    """
    Carga archivos de predespacho (CSV o XLSX) con columnas flexibles:
    - Contratos: fecha_operacion, fecha_hora (o hora), codigo_agente, tipo_transaccion,
      agente_contraparte, punto_medida, tipo_contrato, tipo_oferta, mw_predespachados (o mwh)
    - Oportunidad: fecha_operacion, fecha_hora (o hora), codigo_agente, tipo_transaccion,
      precio_exante (o precio), mw_predespachados (o mwh)
    """
    _asegurar_tablas_base(conn)
    if not isinstance(archivos, (list, tuple)):
        archivos = [archivos]

    cur = conn.cursor()
    pg = es_postgres(conn)
    ph = "%s" if pg else "?"

    n_tcp = 0
    n_top = 0

    for arch in archivos:
        nombre = getattr(arch, "name", "") if not isinstance(arch, str) else arch
        ext = os.path.splitext(nombre.lower())[1]
        df = pd.read_csv(arch) if ext == ".csv" else pd.read_excel(arch)
        if df.empty:
            continue

        cols_map = {str(c).strip().lower(): c for c in df.columns}

        def pick(*candidates):
            for cand in candidates:
                if cand in cols_map:
                    return cols_map[cand]
            return None

        c_fecha = pick("fecha_operacion", "fecha")
        c_fh = pick("fecha_hora", "datetime")
        c_hora = pick("hora")
        c_ag = pick("codigo_agente", "agente", "cod_agente")
        c_tipo = pick("tipo_transaccion", "tipo", "trx")
        c_cp = pick("agente_contraparte", "contraparte")
        c_punto = pick("punto_medida", "nodo", "punto")
        c_tcont = pick("tipo_contrato")
        c_tof = pick("tipo_oferta")
        c_mw = pick("mw_predespachados", "mwh", "mw", "energia_mwh")
        c_pr = pick("precio_exante", "precio_usd_mwh", "precio")

        if not c_fecha or not c_ag or not c_tipo or not c_mw:
            continue

        for _, r in df.iterrows():
            f_raw = r.get(c_fecha)
            if pd.isna(f_raw):
                continue
            f_iso = pd.to_datetime(f_raw, errors="coerce")
            if pd.isna(f_iso):
                continue
            f_str = f_iso.strftime("%Y-%m-%d")

            if c_fh and pd.notna(r.get(c_fh)):
                fh_dt = pd.to_datetime(r.get(c_fh), errors="coerce")
                fh_str = fh_dt.strftime("%Y-%m-%d %H:%M:%S") if pd.notna(fh_dt) else f"{f_str} 00:00:00"
            elif c_hora and pd.notna(r.get(c_hora)):
                h_txt = str(r.get(c_hora)).strip()
                if ":" in h_txt:
                    partes_h = h_txt.split(":")
                    hh = int(partes_h[0])
                    mm_val = int(partes_h[1]) if len(partes_h) > 1 and partes_h[1].isdigit() else 0
                else:
                    hh = int(float(h_txt))
                    mm_val = 0
                fh_str = f"{f_str} {hh:02d}:{mm_val:02d}:00"
            else:
                fh_str = f"{f_str} 00:00:00"

            ag = str(r.get(c_ag) or "").strip().upper()
            tipo = str(r.get(c_tipo) or "").strip().lower()
            mw_val = float(r.get(c_mw) or 0.0)
            if not ag or tipo not in ("r", "i"):
                continue

            if c_pr and pd.notna(r.get(c_pr)) and not (c_cp and pd.notna(r.get(c_cp)) and str(r.get(c_cp)).strip()):
                pr_val = float(r.get(c_pr) or 0.0)
                ejecutar_sql(
                    cur,
                    f"""
                    INSERT INTO fact_oportunidad_top
                        (fecha_operacion, fecha_hora, codigo_agente, tipo_transaccion, precio_exante, mw_predespachados)
                    VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph})
                    """,
                    (f_str, fh_str, ag, tipo, pr_val, mw_val),
                )
                n_top += 1
            else:
                cp = str(r.get(c_cp) or "").strip().upper() if c_cp else ""
                punto = str(r.get(c_punto) or "").strip().upper() if c_punto else ""
                tcont = str(r.get(c_tcont) or "").strip().upper() if c_tcont else ""
                tof = str(r.get(c_tof) or "").strip().lower() if c_tof else ""
                ejecutar_sql(
                    cur,
                    f"""
                    INSERT INTO fact_contratos_tcp
                        (fecha_operacion, fecha_hora, codigo_agente, tipo_transaccion,
                         agente_contraparte, punto_medida, tipo_contrato, tipo_oferta, mw_predespachados)
                    VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
                    """,
                    (f_str, fh_str, ag, tipo, cp, punto, tcont, tof, mw_val),
                )
                n_tcp += 1

    conn.commit()
    cur.close()
    return {"contratos_cargados": n_tcp, "oportunidad_cargada": n_top}


def _construir_dict_precios_para_fecha(conn, fecha_operacion):
    """
    Construye el diccionario de precios {(tipo, contraparte, punto): precio_usd_mwh}
    a partir de las ofertas cargadas (nodo + precio horario), tomando el promedio
    o precio horario del nodo para la fecha operativa.
    """
    por_fh, por_h = obtener_mapa_precios_ofertas(conn, fecha_inicio=fecha_operacion, fecha_fin=fecha_operacion)
    mapa_nodos = {}

    if por_fh:
        agrupado = {}
        for (nodo, f_iso, _hora), pr in por_fh.items():
            if f_iso == str(fecha_operacion)[:10]:
                agrupado.setdefault(nodo, []).append(float(pr))
        for nodo, vals in agrupado.items():
            if vals:
                mapa_nodos[nodo] = sum(vals) / len(vals)

    if not mapa_nodos and por_h:
        agrupado_h = {}
        for (nodo, _hora), pr in por_h.items():
            agrupado_h.setdefault(nodo, []).append(float(pr))
        for nodo, vals in agrupado_h.items():
            if vals:
                mapa_nodos[nodo] = sum(vals) / len(vals)

    # También devolver mapeo horario exacto por nodo para uso en reportes
    precios_dict = {}
    for nodo, pr in mapa_nodos.items():
        for tipo in ("r", "i"):
            precios_dict[(tipo, "6GPANAM", nodo)] = pr
            precios_dict[(tipo, nodo)] = pr
    return precios_dict, por_fh, por_h


def _aplicar_precios_horarios_a_datos(datos, por_fh, por_h, es_mensual=False):
    """
    Recalcula hora por hora (o día por día en mensual) el monto en US$ usando
    el precio horario del nodo correspondiente cuando exista en dim_precios_ofertas_horarios.
    """
    if not por_fh and not por_h:
        return datos

    for lista_key in ("compras_cont", "ventas_cont"):
        for item in datos.get(lista_key, []):
            nodo = str(item.get("punto") or "").strip().upper()
            if not nodo:
                continue
            if not es_mensual:
                f_iso = datos["fecha_iso"]
                for h in datos["horas"]:
                    mwh_val = float(item["valores"].get(h, 0.0) or 0.0)
                    precio_h = por_fh.get((nodo, f_iso, h), por_h.get((nodo, h), item.get("precio_usd_mwh", 0.0)))
                    item["montos"][h] = mwh_val * float(precio_h or 0.0)
            else:
                for f_iso in datos["fechas"]:
                    mwh_dia = float(item["valores"].get(f_iso, 0.0) or 0.0)
                    precios_dia = [
                        por_fh.get((nodo, f_iso, f"{hh:02d}:00"), por_h.get((nodo, f"{hh:02d}:00")))
                        for hh in range(24)
                    ]
                    precios_validos = [float(p) for p in precios_dia if p is not None]
                    if precios_validos:
                        pr_prom_dia = sum(precios_validos) / len(precios_validos)
                        item["montos"][f_iso] = mwh_dia * pr_prom_dia
    return datos


def main():
    st.title("⚡ Mercado Eléctrico Regional (MER) — Predespacho, Ofertas y Reportes")

    try:
        conn = obtener_conexion()
        _asegurar_tablas_base(conn)
    except Exception as exc:
        st.error(f"Error de conexión a la base de datos: {exc}")
        return

    mapa_agentes = _obtener_mapa_agentes(conn)

    tab_carga, tab_diario, tab_mensual, tab_ofertas = st.tabs(
        [
            "📥 Cargar Predespachos y Ofertas",
            "📄 Reporte Diario por Agente",
            "📅 Reporte Mensual por Agente",
            "🏷️ Precios de Ofertas (Nodo / Precio)",
        ]
    )

    with tab_carga:
        col1, col2 = st.columns(2)

        with col1:
            st.subheader("1. Cargar Predespachos (Contratos / Oportunidad)")
            archivos_pred = st.file_uploader(
                "Selecciona archivos de predespacho (.xlsx o .csv)",
                type=["xlsx", "csv"],
                accept_multiple_files=True,
                key="uploader_predespachos",
            )
            if archivos_pred and st.button("Procesar Predespachos", key="btn_proc_pred"):
                with st.spinner("Cargando predespachos..."):
                    res_p = _cargar_predespachos_csv_xlsx(conn, archivos_pred)
                st.success(
                    f"Listo: {res_p['contratos_cargados']} registros de contratos y "
                    f"{res_p['oportunidad_cargada']} de oportunidad."
                )

        with col2:
            st.subheader("2. Cargar Ofertas (Nodo y Costo VG)")
            archivos_of = st.file_uploader(
                "Selecciona archivos de oferta (.xlsx)",
                type=["xlsx"],
                accept_multiple_files=True,
                key="uploader_ofertas",
            )
            nodos_custom = {}
            if archivos_of:
                with st.expander("Ajustar nodo manualmente si aplica"):
                    for f_up in archivos_of:
                        sugerido = os.path.splitext(f_up.name)[0].split("_")[-1].upper()
                        val_nodo = st.text_input(
                            f"Nodo para {f_up.name}",
                            value=sugerido,
                            key=f"nodo_input_{f_up.name}",
                        )
                        nodos_custom[f_up.name] = val_nodo.strip().upper()

            if archivos_of and st.button("Procesar Ofertas", key="btn_proc_ofertas"):
                with st.spinner("Extrayendo nodo y precio horario..."):
                    res_o = cargar_ofertas_excel(conn, archivos_of, nodos_por_archivo=nodos_custom)
                st.success(
                    f"Ofertas cargadas: {res_o['filas_cargadas']} registros horarios | "
                    f"Nodos: {', '.join(res_o['nodos'])}"
                )

    with tab_diario:
        st.subheader("Reporte Diario por Agente (MWh, US$/MWh y Total US$)")
        c1, c2, c3, c4 = st.columns([1.4, 2.0, 1.8, 1.4])

        try:
            df_ag_disp = ejecutar_consulta_df(
                """
                SELECT DISTINCT UPPER(TRIM(codigo_agente)) AS cod
                FROM fact_contratos_tcp
                UNION
                SELECT DISTINCT UPPER(TRIM(codigo_agente)) AS cod
                FROM fact_oportunidad_top
                """,
                conn,
            )
            codigos_bd = sorted([str(x).strip().upper() for x in df_ag_disp["cod"].dropna() if str(x).strip()])
        except Exception:
            codigos_bd = []

        if not codigos_bd:
            codigos_bd = sorted(mapa_agentes.keys()) or ["3DENEE", "3GENEE"]

        with c1:
            fecha_diaria = st.date_input("Fecha de operación", value=date(2026, 11, 2), key="fecha_diaria_mer")
        with c2:
            agente_diario = st.selectbox(
                "Agente",
                options=codigos_bd,
                format_func=lambda x: f"{x} - {mapa_agentes.get(x, x)}",
                key="agente_diario_mer",
            )
        with c3:
            elaborado_diario = st.text_input("Elaborado por", value="", key="elab_diario_mer")
        with c4:
            logo_diario = st.text_input("Ruta logo", value="logo_cnd.png", key="logo_diario_mer")

        if st.button("Generar Reporte Diario", key="btn_gen_diario"):
            f_iso = fecha_diaria.strftime("%Y-%m-%d")
            precios_dict, por_fh, por_h = _construir_dict_precios_para_fecha(conn, f_iso)
            datos_d = construir_datos_diarios_agente(
                conn, f_iso, agente_diario, precios_contratos=precios_dict
            )
            datos_d = _aplicar_precios_horarios_a_datos(datos_d, por_fh, por_h, es_mensual=False)

            st.markdown("#### Vista previa horaria")
            st.dataframe(datos_d["df_resumen"], use_container_width=True)

            with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp_pdf:
                ruta_tmp = tmp_pdf.name

            generar_pdf_diario_agente_cnd(
                conn=conn,
                fecha_operacion=f_iso,
                codigo_agente=agente_diario,
                ruta_logo=logo_diario,
                elaborado_por=elaborado_diario,
                ruta_salida=ruta_tmp,
                precios_contratos=precios_dict,
            )

            with open(ruta_tmp, "rb") as f_pdf:
                st.download_button(
                    label="⬇️ Descargar PDF Diario",
                    data=f_pdf.read(),
                    file_name=f"Informe_Diario_{agente_diario}_{f_iso.replace('-', '')}.pdf",
                    mime="application/pdf",
                    key="dl_pdf_diario",
                )
            if os.path.exists(ruta_tmp):
                os.remove(ruta_tmp)

    with tab_mensual:
        st.subheader("Reporte Mensual por Agente (MWh, US$/MWh y Total US$)")
        m1, m2, m3, m4 = st.columns([1.1, 1.1, 2.2, 1.8])

        with m1:
            anio_sel = st.number_input("Año", min_value=2020, max_value=2035, value=2026, step=1, key="anio_mensual_mer")
        with m2:
            mes_sel = st.selectbox(
                "Mes",
                options=list(range(1, 13)),
                index=10,
                format_func=lambda m: f"{m:02d}",
                key="mes_mensual_mer",
            )
        with m3:
            agente_mensual = st.selectbox(
                "Agente",
                options=codigos_bd,
                format_func=lambda x: f"{x} - {mapa_agentes.get(x, x)}",
                key="agente_mensual_mer",
            )
        with m4:
            elaborado_mensual = st.text_input("Elaborado por", value="", key="elab_mensual_mer")

        if st.button("Generar Reporte Mensual", key="btn_gen_mensual"):
            _, por_fh_all, por_h_all = obtener_mapa_precios_ofertas(conn)
            precios_prom = {}
            if por_fh_all:
                agrup = {}
                for (nodo, _f, _h), pr in por_fh_all.items():
                    agrup.setdefault(nodo, []).append(float(pr))
                for nodo, vals in agrup.items():
                    if vals:
                        for tipo in ("r", "i"):
                            precios_prom[(tipo, "6GPANAM", nodo)] = sum(vals) / len(vals)
                            precios_prom[(tipo, nodo)] = sum(vals) / len(vals)

            datos_m = construir_datos_mensuales_agente(
                conn, int(anio_sel), int(mes_sel), agente_mensual, precios_contratos=precios_prom
            )
            datos_m = _aplicar_precios_horarios_a_datos(datos_m, por_fh_all, por_h_all, es_mensual=True)

            st.markdown("#### Vista previa diaria del mes")
            st.dataframe(datos_m["df_resumen"], use_container_width=True)

            with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp_pdf_m:
                ruta_tmp_m = tmp_pdf_m.name

            generar_pdf_mensual_agente_cnd(
                conn=conn,
                anio=int(anio_sel),
                mes=int(mes_sel),
                codigo_agente=agente_mensual,
                ruta_logo="logo_cnd.png",
                elaborado_por=elaborado_mensual,
                ruta_salida=ruta_tmp_m,
                precios_contratos=precios_prom,
            )

            with open(ruta_tmp_m, "rb") as f_pdf_m:
                st.download_button(
                    label="⬇️ Descargar PDF Mensual",
                    data=f_pdf_m.read(),
                    file_name=f"Informe_Mensual_{agente_mensual}_{int(anio_sel):04d}{int(mes_sel):02d}.pdf",
                    mime="application/pdf",
                    key="dl_pdf_mensual",
                )
            if os.path.exists(ruta_tmp_m):
                os.remove(ruta_tmp_m)

    with tab_ofertas:
        st.subheader("Precios de Ofertas Cargados (Nodo y Precio US$/MWh)")
        try:
            df_of_view = ejecutar_consulta_df(
                """
                SELECT nodo, fecha_operacion, hora, precio_usd_mwh, archivo_origen
                FROM dim_precios_ofertas_horarios
                ORDER BY fecha_operacion, nodo, hora
                """,
                conn,
            )
            st.dataframe(df_of_view, use_container_width=True)
        except Exception as exc:
            st.warning(f"No se pudo consultar la tabla de ofertas: {exc}")


if __name__ == "__main__":
    main()
