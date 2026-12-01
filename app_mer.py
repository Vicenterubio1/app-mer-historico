def _construir_filas_cargo_potencia_6gpanam(
    columnas,
    col_etiqueta,
    mw_base_1,
    horas_disponibles_1,
    punto_medida_1,
    mw_base_2,
    horas_disponibles_2,
    punto_medida_2,
    horas_totales_mes,
    prefijo_agente=None,
):
    """Construye dos filas de 'Cargo por Potencia' (una por punto de medida) con unidades."""
    horas_tot = max(float(horas_totales_mes or 1.0), 1.0)
    valor_unitario = TARIFA_POTENCIA_6GPANAM_USD_MW_MES

    def _fmt_mw(val):
        return f"{int(round(val)):,} MW" if abs(val - round(val)) < 1e-9 else f"{val:,.3f} MW"

    def _fmt_pu(val):
        return f"{int(round(val)):,} US$/MW" if abs(val - round(val)) < 1e-9 else f"{val:,.2f} US$/MW"

    def _fmt_usd(val):
        return f"US$ {val:,.2f}"

    configs = [
        (mw_base_1, horas_disponibles_1, punto_medida_1),
        (mw_base_2, horas_disponibles_2, punto_medida_2),
    ]

    candidatos_mwh = []
    candidatos_precio = []
    candidatos_total = []
    for col in columnas:
        if col == col_etiqueta:
            continue
        if prefijo_agente and not col.startswith(prefijo_agente):
            continue
        col_low = col.lower()
        if "[mwh]" in col_low or "(mwh)" in col_low:
            candidatos_mwh.append(col)
        elif "[us$/mwh]" in col_low or "(us$/mwh)" in col_low or "us$/mwh" in col_low:
            candidatos_precio.append(col)
        elif "[total us$]" in col_low or "(total us$)" in col_low or "total us$" in col_low:
            candidatos_total.append(col)

    filas = []
    for mw_b, h_d, pto in configs:
        h_disp = max(0.0, min(float(h_d or 0.0), horas_tot))
        pot_pagar = float(mw_b or 0.0) * (h_disp / horas_tot)
        tot_usd = pot_pagar * valor_unitario

        fila = {col: "" for col in columnas}
        pto_limpio = str(pto or "").strip()
        fila[col_etiqueta] = f"Cargo por Potencia ({pto_limpio})" if pto_limpio else "Cargo por Potencia"

        if candidatos_mwh:
            fila[candidatos_mwh[0]] = _fmt_mw(pot_pagar)
        if candidatos_precio:
            fila[candidatos_precio[0]] = _fmt_pu(valor_unitario)
        if candidatos_total:
            fila[candidatos_total[0]] = _fmt_usd(tot_usd)

        filas.append(fila)

    return filas
