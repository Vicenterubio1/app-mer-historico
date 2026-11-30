# ==========================================
        # SECCIÓN: REPORTE MENSUAL CONSOLIDADO TODOS LOS AGENTES NACIONALES (1 HOJA)
        # ==========================================
        st.subheader("🌐 Reporte Mensual Consolidado de Agentes Nacionales (Una Sola Hoja)")
        st.caption(
            "Condensa por día (01 al cierre del mes) en una sola hoja las transacciones de contratos y oportunidad (MWh, USD/MWh y Total USD) para los agentes nacionales seleccionados (ej. 3DENEE y 3GENEE)."
        )

        if not agentes_activos_diario:
            st.info("Aún no hay agentes registrados para generar el consolidado mensual.")
        else:
            meses_disp_todos = sorted(list({str(f)[:7] for f in fechas_disp}), reverse=True)
            agentes_hn_disp = sorted(
                [a for a in agentes_activos_diario if limpiar_codigo(a).upper().startswith("3")],
                key=lambda x: ({"3DENEE": 0, "3GENEE": 1}.get(limpiar_codigo(x).upper(), 99), x),
            )
            opciones_ags_cons = agentes_hn_disp if agentes_hn_disp else agentes_activos_diario
            default_ags_cons = [a for a in ["3DENEE", "3GENEE"] if a in opciones_ags_cons]
            if not default_ags_cons:
                default_ags_cons = opciones_ags_cons[:2]

            def _fmt_ag_cons(cod):
                cod_c = limpiar_codigo(cod).upper()
                nom = limpiar_texto_catalogo(mapa_agentes.get(cod_c, ""))
                if not nom:
                    return cod_c
                if len(nom) > 34:
                    nom = nom[:31].rstrip() + "..."
                return f"{cod_c} · {nom}"

            col_ta1, col_ta3, col_ta4 = st.columns([1.0, 1.1, 1.1])
            with col_ta1:
                mes_todos_sel = st.selectbox(
                    "Mes Operativo:",
                    options=meses_disp_todos,
                    index=0,
                    key="todos_ag_mes",
                    on_change=limpiar_descarga,
                    args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
                )
                anio_t_ag = int(mes_todos_sel.split("-")[0])
                mes_t_ag = int(mes_todos_sel.split("-")[1])

            with col_ta3:
                st.markdown("<br>", unsafe_allow_html=True)
                if st.button(
                    "📄 Generar PDF Consolidado",
                    type="primary",
                    use_container_width=True,
                    disabled=not bool(st.session_state.get("todos_ag_lista", default_ags_cons)),
                    key="btn_pdf_todos_ag",
                ):
                    ags_a_generar = st.session_state.get("todos_ag_lista", default_ags_cons)
                    c_ta_pdf = obtener_conexion()
                    try:
                        asegurar_esquema(c_ta_pdf)
                        ruta_pdf_ta = generar_pdf_mensual_todos_agentes_cnd(
                            conn=c_ta_pdf,
                            anio=anio_t_ag,
                            mes=mes_t_ag,
                            agentes=ags_a_generar,
                            ruta_logo="logo_cnd.png",
                            elaborado_por=usuario_actual.get("nombre", ""),
                        )
                    finally:
                        c_ta_pdf.close()

                    if os.path.exists(ruta_pdf_ta):
                        with open(ruta_pdf_ta, "rb") as f_ta:
                            st.session_state["pdf_todos_ag_bytes"] = f_ta.read()
                            st.session_state["pdf_todos_ag_nombre"] = os.path.basename(ruta_pdf_ta)

            with col_ta4:
                st.markdown("<br>", unsafe_allow_html=True)
                if "pdf_todos_ag_bytes" in st.session_state:
                    st.download_button(
                        label=f"⬇️ Descargar {st.session_state['pdf_todos_ag_nombre']}",
                        data=st.session_state["pdf_todos_ag_bytes"],
                        file_name=st.session_state["pdf_todos_ag_nombre"],
                        mime="application/pdf",
                        use_container_width=True,
                        key="dl_pdf_todos_ag",
                        on_click=limpiar_descarga,
                        args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
                    )

            ags_cons_sel = st.multiselect(
                "Agentes Nacionales a Incluir:",
                options=opciones_ags_cons,
                default=default_ags_cons,
                format_func=_fmt_ag_cons,
                key="todos_ag_lista",
                on_change=limpiar_descarga,
                args=("pdf_todos_ag_bytes", "pdf_todos_ag_nombre"),
            )

            if ags_cons_sel:
                datos_todos_prev = cargar_datos_mensuales_todos_agentes_cache(
                    anio_t_ag, mes_t_ag, tuple(ags_cons_sel), "3"
                )
                df_t_prev = datos_todos_prev["df_resumen"].copy()
                if not df_t_prev.empty:
                    fila_tot_t = {"Fecha": "TOTAL"}
                    for col_t in df_t_prev.columns:
                        if col_t == "Fecha":
                            continue
                        if "(US$/MWh)" in col_t:
                            col_mwh_ref = col_t.replace("(US$/MWh)", "(MWh)")
                            tot_m_ref = df_t_prev[col_mwh_ref].sum() if col_mwh_ref in df_t_prev.columns else 0.0
                            fila_tot_t[col_t] = (
                                float((df_t_prev[col_t] * df_t_prev[col_mwh_ref]).sum() / tot_m_ref)
                                if tot_m_ref > 1e-9
                                else 0.0
                            )
                        else:
                            fila_tot_t[col_t] = float(df_t_prev[col_t].sum())
                    df_t_prev = pd.concat([df_t_prev, pd.DataFrame([fila_tot_t])], ignore_index=True)

                    fmt_t_cols = {}
                    for col_t in df_t_prev.columns:
                        if col_t == "Fecha":
                            continue
                        if "Op." in col_t:
                            fmt_t_cols[col_t] = "{:,.2f}"
                        else:
                            fmt_t_cols[col_t] = "{:,.3f}"

                    st.dataframe(
                        df_t_prev.style.format(fmt_t_cols),
                        use_container_width=True,
                        hide_index=True,
                        height=310,
                    )

        st.divider()
