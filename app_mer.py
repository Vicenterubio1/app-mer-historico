import calendar


def dias_del_mes(fecha_operacion) -> int:
    """Devuelve los días reales del mes (30 en noviembre, 31 en meses de 31 días, etc.)."""
    anio = int(fecha_operacion.year)
    mes = int(fecha_operacion.month)
    return calendar.monthrange(anio, mes)[1]


def calcular_pago_potencia_hora(
    contrato: str,
    mw_predespachados: float,
    hay_reduccion: bool,
    fecha_operacion,
    tarifa_potencia: float = 8.78,
) -> float:
    """
    Calcula el pago por potencia horario (US$) para Copán o Prados.
    - Con reducción: usa MW Predespachados.
    - Sin reducción: usa 30 MW para Copán y 20 MW para Prados.
    """
    dias_mes = dias_del_mes(fecha_operacion)
    mw_pred = float(mw_predespachados or 0.0)

    if hay_reduccion:
        mw_calculo = mw_pred
    else:
        clave = (contrato or "").strip().upper()
        if "COPAN" in clave:
            mw_calculo = 30.0
        elif "PRADOS" in clave:
            mw_calculo = 20.0
        else:
            mw_calculo = mw_pred

    return (mw_calculo * tarifa_potencia * 1000.0) / (24.0 * dias_mes)
