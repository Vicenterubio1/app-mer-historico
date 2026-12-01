def calcular_potencia_mensual_bd(conn, anio, mes, punto_medida, mw_base_default=None):
    """
    Calcula las horas efectivas disponibles y el cargo por potencia mensual para un punto de medida
    de 6GPANAM integrando:
      1. Disponibilidad declarada en ofertas de contratos (dim_precios_ofertas_horarios).
      2. Vigencia/despacho en la hoja TCP (fact_contratos_tcp) para 6GPANAM.
      3. Recortes horarios registrados en la hoja REDUCCION-CONTRATOS (fact_reduccion_contratos).
    """
    asegurar_tablas_potencia(conn)
    pto = _limpiar_str(punto_medida).upper()
    mw_base = float(
        mw_base_default
        if mw_base_default is not None
        else DEFAULT_CONTRATOS_6GPANAM.get(pto, 0.0)
    )

    anio_int = int(anio)
    mes_int = int(mes)
    ultimo_dia = calendar.monthrange(anio_int, mes_int)[1]
    f_ini = f"{anio_int:04d}-{mes_int:02d}-01"
    f_fin = f"{anio_int:04d}-{mes_int:02d}-{ultimo_dia:02d}"
    horas_totales = float(ultimo_dia * 24)

    def _safe_df(sql, params):
        try:
            df_res = ejecutar_consulta_df(sql, conn, params=list(params))
            return df_res if isinstance(df_res, pd.DataFrame) else pd.DataFrame()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            return pd.DataFrame()

    # 1. Disponibilidad cargada en dim_precios_ofertas_horarios
    nodo_base = MAPA_PTO_NODO_OFERTA.get(pto, _canonizar_nodo(pto))
    nodos_disp_bd = listar_nodos_ofertas_disponibles(conn)
    candidatos_nodo = expandir_alias_nodo(nodo_base, nodos_disponibles=nodos_disp_bd) or [nodo_base]

    mapa_of = {}
    if candidatos_nodo:
        tbl_of = _tabla_ofertas_ref(conn)
        placeholders = ", ".join(["?"] * len(candidatos_nodo))
        df_of = _safe_df(
            f"""
            SELECT fecha_operacion, hora, disponibilidad_mw
              FROM {tbl_of}
             WHERE UPPER(TRIM(COALESCE(nodo, ''))) IN ({placeholders})
               AND SUBSTR(TRIM(CAST(fecha_operacion AS TEXT)), 1, 10) BETWEEN ? AND ?
            """,
            candidatos_nodo + [f_ini, f_fin],
        )
        if not df_of.empty and "disponibilidad_mw" in df_of.columns:
            for _, r in df_of.iterrows():
                f_op = _limpiar_str(r.get("fecha_operacion"))[:10]
                h_op = _normalizar_hora(r.get("hora"))
                disp = pd.to_numeric(r.get("disponibilidad_mw"), errors="coerce")
                if f_op and h_op and pd.notna(disp):
                    mapa_of[f"{f_op} {h_op}"] = max(0.0, float(disp))

    # 2. Registros de TCP para 6GPANAM
    df_tcp = _safe_df(
        """
        SELECT SUBSTR(TRIM(CAST(fecha_hora AS TEXT)), 1, 19) AS fh_norm,
               SUM(ABS(COALESCE(mw_requerida, 0))) AS mw_req,
               SUM(ABS(COALESCE(mw_declarada, 0))) AS mw_decl,
               SUM(ABS(COALESCE(mw_predespachados, 0))) AS mw_pred
          FROM fact_contratos_tcp
         WHERE SUBSTR(TRIM(CAST(fecha_hora AS TEXT)), 1, 10) BETWEEN ? AND ?
           AND UPPER(TRIM(COALESCE(agente_contraparte, ''))) = '6GPANAM'
           AND (
               UPPER(TRIM(COALESCE(punto_medida, ''))) = ?
               OR UPPER(TRIM(COALESCE(codigo_nodo, ''))) = ?
               OR UPPER(TRIM(COALESCE(tipo_contrato, ''))) = 'CF'
           )
         GROUP BY SUBSTR(TRIM(CAST(fecha_hora AS TEXT)), 1, 19)
        """,
        [f_ini, f_fin, pto, pto],
    )
    mapa_tcp = {}
    if not df_tcp.empty:
        for _, r in df_tcp.iterrows():
            fh = _limpiar_str(r.get("fh_norm"))
            if fh:
                mapa_tcp[fh] = {
                    "mw_req": float(pd.to_numeric(r.get("mw_req"), errors="coerce") or 0.0),
                    "mw_decl": float(pd.to_numeric(r.get("mw_decl"), errors="coerce") or 0.0),
                    "mw_pred": float(pd.to_numeric(r.get("mw_pred"), errors="coerce") or 0.0),
                }

    # 3. Reducciones de contrato en REDUCCION-CONTRATOS
    df_red = _safe_df(
        """
        SELECT SUBSTR(TRIM(CAST(fecha_hora AS TEXT)), 1, 19) AS fh_norm,
               SUM(ABS(COALESCE(mw_reducidos, 0))) AS mw_red
          FROM fact_reduccion_contratos
         WHERE SUBSTR(TRIM(CAST(fecha_operacion AS TEXT)), 1, 10) BETWEEN ? AND ?
           AND (
               UPPER(TRIM(COALESCE(agente_contraparte, ''))) = '6GPANAM'
               OR UPPER(TRIM(COALESCE(punto_medida, ''))) = ?
               OR UPPER(TRIM(COALESCE(codigo_contrato, ''))) LIKE 'CF%'
           )
         GROUP BY SUBSTR(TRIM(CAST(fecha_hora AS TEXT)), 1, 19)
        """,
        [f_ini, f_fin, pto],
    )
    mapa_red = {}
    if not df_red.empty:
        for _, r in df_red.iterrows():
            fh = _limpiar_str(r.get("fh_norm"))
            if fh:
                val_red = pd.to_numeric(r.get("mw_red"), errors="coerce")
                mapa_red[fh] = float(val_red) if pd.notna(val_red) else 0.0

    # 4. Horas efectivas previamente guardadas en fact_potencia_horaria_mer
    df_pot_hist = _safe_df(
        """
        SELECT SUBSTR(TRIM(CAST(fecha_hora AS TEXT)), 1, 19) AS fh_norm,
               factor_disponibilidad
          FROM fact_potencia_horaria_mer
         WHERE SUBSTR(TRIM(CAST(fecha_operacion AS TEXT)), 1, 10) BETWEEN ? AND ?
           AND UPPER(TRIM(COALESCE(punto_medida, ''))) = ?
        """,
        [f_ini, f_fin, pto],
    )
    mapa_pot_hist = {}
    if not df_pot_hist.empty:
        for _, r in df_pot_hist.iterrows():
            fh = _limpiar_str(r.get("fh_norm"))
            if fh:
                val_f = pd.to_numeric(r.get("factor_disponibilidad"), errors="coerce")
                mapa_pot_hist[fh] = float(val_f) if pd.notna(val_f) else 1.0

    # 5. Evaluación hora por hora del mes completo
    horas_efectivas = 0.0
    horas_con_reduccion = 0
    mwh_reducidos_mes = 0.0
    cur = conn.cursor()

    try:
        for dia in range(1, ultimo_dia + 1):
            fecha_dia = f"{anio_int:04d}-{mes_int:02d}-{dia:02d}"
            for h in range(24):
                fh = f"{fecha_dia} {h:02d}:00:00"
                mw_red_h = float(mapa_red.get(fh, 0.0) or 0.0)

                if fh in mapa_of:
                    disp_of = float(mapa_of[fh] or 0.0)
                    disp_h = min(disp_of, mw_base) if mw_base > 0 else disp_of
                    disp_neta = max(0.0, disp_h - mw_red_h)
                    factor = (disp_neta / mw_base) if mw_base > 0 else 1.0
                    fuente = "OFERTA+REDUCCION" if mw_red_h > 0 else "OFERTA"
                elif fh in mapa_tcp:
                    info_t = mapa_tcp[fh]
                    ref_tcp = max(info_t["mw_req"], info_t["mw_decl"], info_t["mw_pred"])
                    if mw_base > 0:
                        disp_tcp = min(ref_tcp, mw_base) if ref_tcp > 0 else mw_base
                        disp_neta = max(0.0, disp_tcp - mw_red_h)
                        factor = disp_neta / mw_base
                    else:
                        factor = 1.0
                    fuente = "TCP+REDUCCION" if mw_red_h > 0 else "TCP"
                elif fh in mapa_pot_hist:
                    factor = max(0.0, min(1.0, float(mapa_pot_hist[fh] or 0.0)))
                    fuente = "HISTORICO"
                else:
                    disp_neta = max(0.0, mw_base - mw_red_h) if mw_base > 0 else 0.0
                    factor = (disp_neta / mw_base) if mw_base > 0 else 1.0
                    fuente = "REDUCCION" if mw_red_h > 0 else "BASE"

                factor = max(0.0, min(1.0, float(factor)))
                horas_efectivas += factor
                if mw_red_h > 1e-9:
                    horas_con_reduccion += 1
                    mwh_reducidos_mes += mw_red_h

                if fh in mapa_of or fh in mapa_tcp or mw_red_h > 1e-9:
                    ejecutar_sql(
                        cur,
                        """
                        INSERT INTO fact_potencia_horaria_mer (
                            fecha_operacion, fecha_hora, punto_medida,
                            mw_contrato, mw_ofertados, mw_tcp, mw_reducidos,
                            factor_disponibilidad, fuente
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (fecha_hora, punto_medida) DO UPDATE SET
                            mw_contrato = excluded.mw_contrato,
                            mw_ofertados = excluded.mw_ofertados,
                            mw_tcp = excluded.mw_tcp,
                            mw_reducidos = excluded.mw_reducidos,
                            factor_disponibilidad = excluded.factor_disponibilidad,
                            fuente = excluded.fuente
                        """,
                        (
                            fecha_dia,
                            fh,
                            pto,
                            mw_base,
                            float(mapa_of.get(fh, 0.0) or 0.0),
                            float(mapa_tcp.get(fh, {}).get("mw_pred", 0.0) or 0.0),
                            mw_red_h,
                            factor,
                            fuente,
                        ),
                    )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        cur.close()

    mw_pagar = mw_base * (horas_efectivas / horas_totales) if horas_totales > 0 else 0.0
    total_usd = mw_pagar * TARIFA_POTENCIA_6GPANAM

    return {
        "punto_medida": pto,
        "mw_base": mw_base,
        "horas_efectivas": round(horas_efectivas, 4),
        "horas_totales": horas_totales,
        "horas_con_reduccion": horas_con_reduccion,
        "mwh_reducidos_mes": round(mwh_reducidos_mes, 3),
        "mw_pagar": round(mw_pagar, 4),
        "tarifa_usd_mw": TARIFA_POTENCIA_6GPANAM,
        "total_usd": round(total_usd, 2),
    }
