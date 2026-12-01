import os
import calendar
import tempfile
import streamlit as st

from db_mer import get_conn, ejecutar_consulta_df
from catalogo_oficial_mer import DIRECTORIO_AGENTES_MER
from reporte_mensual_agente_pdf import generar_pdf_mensual_agente_cnd

st.set_page_config(
    page_title="Sistema MER - Liquidación de Transacciones Regionales",
    page_icon="⚡",
    layout="wide",
)


@st.cache_resource
def obtener_conexion():
    return get_conn()


def _obtener_lista_meses(conn):
    meses = set()
    try:
        df_m = ejecutar_consulta_df(
            """
            SELECT DISTINCT substr(fecha_operacion, 1, 7) AS ym
            FROM fact_contratos_tcp
            WHERE fecha_operacion IS NOT NULL AND length(fecha_operacion) >= 7
            UNION
            SELECT DISTINCT substr(fecha_operacion, 1, 7) AS ym
            FROM fact_oportunidad_top
            WHERE fecha_operacion IS NOT NULL AND length(fecha_operacion) >= 7
            ORDER BY ym DESC
            """,
            conn,
        )
        for _, r in df_m.iterrows():
            ym = str(r.get("ym") or "").strip()
            if len(ym) == 7 and "-" in ym:
                meses.add(ym)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    meses.add("2026-11")
    return sorted(meses, reverse=True)


def _obtener_lista_agentes(conn):
    agentes = {
        str(cod).strip().upper(): str(nom).strip()
        for cod, (nom, _) in DIRECTORIO_AGENTES_MER.items()
    }
    try:
        df_ag = ejecutar_consulta_df(
            "SELECT codigo_agente, nombre_agente FROM dim_catalogo_agentes ORDER BY codigo_agente",
            conn,
        )
        for _, r in df_ag.iterrows():
            cod = str(r.get("codigo_agente") or "").strip().upper()
            nom = str(r.get("nombre_agente") or "").strip()
            if cod:
                agentes[cod] = nom or cod
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    if "3DENEE" not in agentes:
        agentes["3DENEE"] = "EMPRESA NACIONAL DE ENERGIA ELECTRICA"

    return agentes


def render_informe_mensual_agente(conn):
    st.markdown("### 📅 Informe Mensual de Transacciones Regionales por Agente (Condensado por Día)")
    st.caption(
        "Condensa por día (01 al cierre del mes) las transacciones del agente seleccionado: "
        "contratos por contraparte y punto de medida, más compras y ventas de oportunidad "
        "(MWh, USD/MWh y Total USD), incluyendo Cargo por Potencia por punto de medida."
    )

    meses_disp = _obtener_lista_meses(conn)
    agentes_dict = _obtener_lista_agentes(conn)
    codigos_ag = sorted(agentes_dict.keys())
    default_ag_idx = codigos_ag.index("3DENEE") if "3DENEE" in codigos_ag else 0

    col1, col2, col3, col4 = st.columns([1.4, 1.4, 2.6, 1.6])
    with col1:
        mes_operativo = st.selectbox("Mes Operativo:", options=meses_disp, index=0, key="mer_mes_op")
    with col2:
        pais_sel = st.selectbox(
            "País:",
            options=["HN - Honduras", "CR - Costa Rica", "SV - El Salvador", "GT - Guatemala", "NI - Nicaragua", "PA - Panamá"],
            index=0,
            key="mer_pais_sel",
        )
    with col3:
        agente_sel = st.selectbox(
            "Agente:",
            options=codigos_ag,
            index=default_ag_idx,
            format_func=lambda c: f"{c} - {agentes_dict.get(c, c)}",
            key="mer_agente_sel",
        )
    with col4:
        st.markdown("<div style='height: 28px;'></div>", unsafe_allow_html=True)
        btn_generar = st.button("📄 Generar PDF Mensual Agente", type="primary", use_container_width=True)

    anio_sel, mes_sel = map(int, mes_operativo.split("-"))
    horas_totales_mes = float(calendar.monthrange(anio_sel, mes_sel)[1] * 24)

    col_mw, col_hrs, col_pto1, col_pto2, col_tarifa = st.columns([1.4, 1.6, 1.4, 1.4, 1.5])
    with col_mw:
        mw_base_total = st.number_input(
            "MW Base Cargo Potencia 6GPANAM:",
            min_value=0.0,
            value=50.00,
            step=1.00,
            format="%.2f",
            key="mer_mw_base_pot",
        )
    with col_hrs:
        horas_disp_mes = st.number_input(
            f"Horas Disponibles Mes ({int(horas_totales_mes)}h totales):",
            min_value=0.0,
            max_value=horas_totales_mes,
            value=horas_totales_mes,
            step=1.00,
            format="%.2f",
            key="mer_horas_disp_pot",
        )
    with col_pto1:
        punto_medida_1 = st.selectbox(
            "Punto de Medida Contrato 1 (30 MW):",
            options=["3_3183_012", "3_3310_006"],
            index=0,
            key="mer_pto_medida_1",
        )
    with col_pto2:
        punto_medida_2 = st.selectbox(
            "Punto de Medida Contrato 2 (20 MW):",
            options=["3_3310_006", "3_3183_012"],
            index=0,
            key="mer_pto_medida_2",
        )
    with col_tarifa:
        st.caption("Tarifa Cargo Potencia 6GPANAM")
        st.markdown("**$8,780.00 / MW-mes**")

    elaborado_por = st.text_input(
        "Elaborado por (opcional para firma en PDF):",
        value="",
        placeholder="Nombre del analista / liquidador",
        key="mer_elaborado_por",
    )

    if btn_generar:
        # Proporción 30/50 y 20/50 si se modifica el MW base total; por defecto 30.0 MW y 20.0 MW
        if abs(mw_base_total - 50.0) < 1e-9:
            mw_1 = 30.0
            mw_2 = 20.0
        else:
            mw_1 = mw_base_total * 0.6
            mw_2 = mw_base_total * 0.4

        ruta_logo = "logo_cnd.png" if os.path.exists("logo_cnd.png") else None
        nombre_archivo = f"Informe_Mensual_{agente_sel}_{anio_sel:04d}{mes_sel:02d}.pdf"
        ruta_pdf = os.path.join(tempfile.gettempdir(), nombre_archivo)

        with st.spinner("Generando PDF mensual por agente..."):
            generar_pdf_mensual_agente_cnd(
                conn=conn,
                anio=anio_sel,
                mes=mes_sel,
                codigo_agente=agente_sel,
                ruta_logo=ruta_logo,
                elaborado_por=elaborado_por,
                ruta_salida=ruta_pdf,
                mw_base_3183_012=mw_1,
                horas_disp_3183_012=horas_disp_mes,
                punto_medida_3183_012=punto_medida_1,
                mw_base_3310_006=mw_2,
                horas_disp_3310_006=horas_disp_mes,
                punto_medida_3310_006=punto_medida_2,
            )

        with open(ruta_pdf, "rb") as f_pdf:
            st.success(f"PDF generado correctamente: `{nombre_archivo}` ({pais_sel})")
            st.download_button(
                label="⬇️ Descargar PDF Mensual",
                data=f_pdf.read(),
                file_name=nombre_archivo,
                mime="application/pdf",
                use_container_width=False,
            )


def main():
    st.title("⚡ Plataforma MER — Liquidación de Transacciones")
    conn = obtener_conexion()

    tab_mensual, tab_info = st.tabs([
        "Informe Mensual por Agente",
        "Parámetros y Notas",
    ])

    with tab_mensual:
        render_informe_mensual_agente(conn)

    with tab_info:
        st.write(
            "Configura el mes operativo, agente, horas disponibles del mes y los puntos de medida "
            "para los contratos de potencia (30 MW y 20 MW) antes de generar el PDF."
        )


if __name__ == "__main__":
    main()
