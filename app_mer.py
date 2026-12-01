import os
import calendar
from datetime import date, datetime
import pandas as pd
import streamlit as st

from db_mer import (
    obtener_conexion,
    ejecutar_consulta_df,
    es_postgres,
)
from catalogo_oficial_mer import DIRECTORIO_AGENTES_MER
from potencia_mer import (
    TARIFA_POTENCIA_6GPANAM,
    asegurar_tablas_potencia,
    parsear_predespacho_semanal,
    parsear_disponibilidad_semanal,
    guardar_potencia_horaria_semana,
    calcular_potencia_mensual_bd,
)
from reporte_mensual_agente_pdf import (
    construir_datos_mensuales_agente,
    generar_pdf_mensual_agente_cnd,
)
from reporte_mensual_todos_agentes_pdf import (
    construir_datos_mensuales_todos_agentes,
    generar_pdf_mensual_todos_agentes_cnd,
)

MESES_ES = {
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


def _limpiar_texto(val):
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "none", "null", "<na>"):
        return ""
    return s


def _inicializar_entorno(conn):
    """Prepara tablas de potencia y limpia cualquier transacción pendiente."""
    try:
        conn.rollback()
    except Exception:
        pass
    asegurar_tablas_potencia(conn)


def _obtener_agentes_disponibles(conn):
    agentes = {
        _limpiar_texto(cod).upper(): _limpiar_texto(nom)
        for cod, (nom, _) in DIRECTORIO_AGENTES_MER.items()
        if _limpiar_texto(cod)
    }
    try:
        df_cat = ejecutar_consulta_df(
            "SELECT codigo_agente, nombre_agente FROM dim_catalogo_agentes",
            conn,
        )
        for _, r in df_cat.iterrows():
            cod = _limpiar_texto(r.get("codigo_agente")).upper()
            nom = _limpiar_texto(r.get("nombre_agente"))
            if cod:
                agentes[cod] = nom or agentes.get(cod, cod)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    if not agentes:
        agentes = {
            "3DENEE": "ENEE Distribuidora",
            "3GENEE": "ENEE Generación",
        }
    return dict(sorted(agentes.items(), key=lambda x: x[0]))


def _lunes_semana_actual(ref_date=None):
    d = ref_date or date.today()
    offset = d.weekday()  # Lunes = 0
    return date.fromordinal(d.toordinal() - offset)


def main():
    st.set_page_config(
        page_title="MER — Liquidación y Potencia 6GPANAM",
        layout="wide",
    )

    st.title("Mercado Eléctrico Regional (MER) — Reportes Mensuales y Potencia")
    st.caption(
        "Cálculo automático de cargo por potencia por periodo horario con penalización "
        "proporcional a los MW cuando hay despacho programado."
    )

    conn = None
    try:
        conn = obtener_conexion()
        _inicializar_entorno(conn)
    except Exception as e:
        st.error(f"Error al inicializar la conexión con la base de datos: {e}")
        st.stop()

    agentes_dict = _obtener_agentes_disponibles(conn)
    codigos_agentes = list(agentes_dict.keys())

    # Barra lateral: selección de periodo y firma
    with st.sidebar:
        st.header("Parámetros del Reporte")
        hoy = date.today()
        anio_sel = st.number_input(
            "Año",
            min_value=2020,
            max_value=2035,
            value=hoy.year,
            step=1,
            key="anio_mensual_sel",
        )
        mes_sel = st.selectbox(
            "Mes",
            options=list(MESES_ES.keys()),
            format_func=lambda m: f"{m:02d} - {MESES_ES[m]}",
            index=hoy.month - 1,
            key="mes_mensual_sel",
        )

        default_ag_idx = (
            codigos_agentes.index("3DENEE")
            if "3DENEE" in codigos_agentes
            else 0
        )
        agente_sel = st.selectbox(
            "Agente (Reporte individual)",
            options=codigos_agentes,
            format_func=lambda c: f"{c} - {agentes_dict.get(c, c)}",
            index=default_ag_idx,
            key="agente_mensual_sel",
        )

        elaborado_por = st.text_input(
            "Elaborado por (firma en PDF)",
            value=st.session_state.get("elaborado_por_mer", ""),
            key="elaborado_por_mer",
        )
        ruta_logo = "logo_cnd.png" if os.path.exists("logo_cnd.png") else ""

        st.divider()
        st.subheader("Potencia Mensual en BD")
        res_3183 = calcular_potencia_mensual_bd(
            conn, int(anio_sel), int(mes_sel), "3_3183_012", mw_base_default=30.0
        )
        res_3310 = calcular_potencia_mensual_bd(
            conn, int(anio_sel), int(mes_sel), "3_3310_006", mw_base_default=20.0
        )
        st.metric(
            "6GPANAM 3_3183_012 (Copán)",
            f"US$ {res_3183['total_usd']:,.2f}",
            delta=f"{res_3183['mw_pagar']:,.3f} MW (Factor {res_3183['factor_mes']:.4f})",
        )
        st.metric(
            "6GPANAM 3_3310_006 (Prados)",
            f"US$ {res_3310['total_usd']:,.2f}",
            delta=f"{res_3310['mw_pagar']:,.3f} MW (Factor {res_3310['factor_mes']:.4f})",
        )

    tab_pot, tab_ag, tab_todos = st.tabs([
        "1. Carga Semanal Potencia (BD)",
        "2. Informe Mensual por Agente",
        "3. Consolidado Agentes Nacionales",
    ])

    # Pestaña 1: Carga semanal de Predespacho y Disponibilidad hacia BD
    with tab_pot:
        st.subheader("Registro Semanal de Predespacho y Disponibilidad en Base de Datos")
        st.markdown(
            "Sube el **Predespacho Semanal** (`Predes. Semanal`, de lunes a domingo) y los "
            "archivos de **Disponibilidad** (`FORMATO SEMANAL`). Las horas sin despacho programado "
            "(`MW = 0`) no penalizan; las horas con despacho (`MW > 0`) penalizan proporcionalmente "
            "si la disponibilidad es menor a lo predespachado."
        )

        col_f, _ = st.columns([1, 2])
        with col_f:
            lunes_def = _lunes_semana_actual(date(int(anio_sel), int(mes_sel), 1))
            fecha_lunes = st.date_input(
                "Lunes de inicio de la semana",
                value=lunes_def,
                key="fecha_lunes_potencia",
            )

        arch_pred = st.file_uploader(
            "Predespacho Semanal (.xlsx — hoja 'Predes. Semanal')",
            type=["xlsx", "xls"],
            key="uploader_pred_semanal",
        )

        c1, c2 = st.columns(2)
        with c1:
            arch_disp_prados = st.file_uploader(
                "Disponibilidad Prados / 3_3310_006 (.xlsx — 'FORMATO SEMANAL')",
                type=["xlsx", "xls"],
                key="uploader_disp_prados",
            )
        with c2:
            arch_disp_copan = st.file_uploader(
                "Disponibilidad Copán / 3_3183_012 (.xlsx — 'FORMATO SEMANAL')",
                type=["xlsx", "xls"],
                key="uploader_disp_copan",
            )

        if st.button("Guardar en Base de Datos y Recalcular", type="primary", key="btn_guardar_pot_bd"):
            if arch_pred is None:
                st.warning("Debes seleccionar el archivo de Predespacho Semanal antes de guardar.")
            else:
                try:
                    df_pred = parsear_predespacho_semanal(arch_pred, fecha_lunes.strftime("%Y-%m-%d"))
                    df_dp = (
                        parsear_disponibilidad_semanal(arch_disp_prados)
                        if arch_disp_prados is not None
                        else None
                    )
                    df_dc = (
                        parsear_disponibilidad_semanal(arch_disp_copan)
                        if arch_disp_copan is not None
                        else None
                    )
                    guardar_potencia_horaria_semana(conn, df_pred, df_dp, df_dc)
                    st.success(
                        f"Semana iniciando el {fecha_lunes.strftime('%Y-%m-%d')} guardada en BD "
                        f"({len(df_pred)} horas procesadas por nodo)."
                    )
                    st.rerun()
                except Exception as exc:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    st.error(f"Error al procesar o guardar en BD: {exc}")

        st.divider()
        st.subheader(f"Resumen Automático del Mes — {MESES_ES[int(mes_sel)]} {int(anio_sel)}")

        ultimo_dia = calendar.monthrange(int(anio_sel), int(mes_sel))[1]
        f_ini = f"{int(anio_sel):04d}-{int(mes_sel):02d}-01"
        f_fin = f"{int(anio_sel):04d}-{int(mes_sel):02d}-{ultimo_dia:02d}"

        res_c = calcular_potencia_mensual_bd(conn, int(anio_sel), int(mes_sel), "3_3183_012", mw_base_default=30.0)
        res_p = calcular_potencia_mensual_bd(conn, int(anio_sel), int(mes_sel), "3_3310_006", mw_base_default=20.0)

        df_res_pot = pd.DataFrame([
            {
                "Nodo / Punto": "3_3183_012 (6GPANAM COPÁN)",
                "MW Base": f"{res_c['mw_base']:,.3f} MW",
                "Horas Efectivas / Mes": f"{res_c['horas_efectivas']:,.2f} / {res_c['horas_totales']:,.0f}",
                "Factor Mes": f"{res_c['factor_mes']:.6f}",
                "MW a Pagar": f"{res_c['mw_pagar']:,.3f} MW",
                "Tarifa": f"{res_c['tarifa']:,.2f} US$/MW",
                "Cargo Potencia (US$)": f"US$ {res_c['total_usd']:,.2f}",
            },
            {
                "Nodo / Punto": "3_3310_006 (6GPANAM PRADOS)",
                "MW Base": f"{res_p['mw_base']:,.3f} MW",
                "Horas Efectivas / Mes": f"{res_p['horas_efectivas']:,.2f} / {res_p['horas_totales']:,.0f}",
                "Factor Mes": f"{res_p['factor_mes']:.6f}",
                "MW a Pagar": f"{res_p['mw_pagar']:,.3f} MW",
                "Tarifa": f"{res_p['tarifa']:,.2f} US$/MW",
                "Cargo Potencia (US$)": f"US$ {res_p['total_usd']:,.2f}",
            },
        ])
        st.dataframe(df_res_pot, width="stretch", hide_index=True)

        try:
            df_h_mes = ejecutar_consulta_df(
                """
                SELECT fecha_operacion, hora_str, codigo_nodo, mw_predespacho, mw_disponible, factor_hora
                FROM fact_potencia_horaria_mer
                WHERE fecha_operacion BETWEEN ? AND ?
                ORDER BY fecha_operacion, hora_str, codigo_nodo
                """,
                conn,
                params=[f_ini, f_fin],
            )
            if not df_h_mes.empty:
                with st.expander(f"Ver detalle horario registrado en BD ({len(df_h_mes)} filas)"):
                    st.dataframe(df_h_mes, width="stretch", hide_index=True)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

    # Pestaña 2: Informe Mensual por Agente
    with tab_ag:
        st.subheader(f"Informe Mensual por Agente — {agente_sel}")
        try:
            datos_ag = construir_datos_mensuales_agente(
                conn, int(anio_sel), int(mes_sel), agente_sel
            )
            st.dataframe(datos_ag["df_resumen"], width="stretch", hide_index=True)

            if st.button("Generar PDF Mensual del Agente", key="btn_pdf_agente"):
                os.makedirs("reportes_generados", exist_ok=True)
                salida_pdf = os.path.join(
                    "reportes_generados",
                    f"Informe_Mensual_{agente_sel}_{int(anio_sel):04d}{int(mes_sel):02d}.pdf",
                )
                generar_pdf_mensual_agente_cnd(
                    conn=conn,
                    anio=int(anio_sel),
                    mes=int(mes_sel),
                    codigo_agente=agente_sel,
                    ruta_logo=ruta_logo,
                    elaborado_por=elaborado_por,
                    ruta_salida=salida_pdf,
                )
                with open(salida_pdf, "rb") as f_pdf:
                    st.download_button(
                        label="Descargar PDF Mensual del Agente",
                        data=f_pdf.read(),
                        file_name=os.path.basename(salida_pdf),
                        mime="application/pdf",
                        key="dl_pdf_agente",
                    )
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            st.error(f"Error al construir el informe mensual del agente: {exc}")

    # Pestaña 3: Consolidado Mensual de Agentes Nacionales
    with tab_todos:
        st.subheader("Informe Mensual Consolidado — Agentes Nacionales")
        try:
            datos_todos = construir_datos_mensuales_todos_agentes(
                conn, int(anio_sel), int(mes_sel), pais_prefijo="3"
            )
            st.dataframe(datos_todos["df_resumen"], width="stretch", hide_index=True)

            if st.button("Generar PDF Consolidado Nacional", key="btn_pdf_todos"):
                os.makedirs("reportes_generados", exist_ok=True)
                salida_todos = os.path.join(
                    "reportes_generados",
                    f"Informe_Mensual_Nacionales_{int(anio_sel):04d}{int(mes_sel):02d}.pdf",
                )
                generar_pdf_mensual_todos_agentes_cnd(
                    conn=conn,
                    anio=int(anio_sel),
                    mes=int(mes_sel),
                    pais_prefijo="3",
                    ruta_logo=ruta_logo,
                    elaborado_por=elaborado_por,
                    ruta_salida=salida_todos,
                )
                with open(salida_todos, "rb") as f_pdf:
                    st.download_button(
                        label="Descargar PDF Consolidado Nacional",
                        data=f_pdf.read(),
                        file_name=os.path.basename(salida_todos),
                        mime="application/pdf",
                        key="dl_pdf_todos",
                    )
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            st.error(f"Error al construir el informe consolidado: {exc}")


if __name__ == "__main__":
    main()
