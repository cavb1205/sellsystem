"""Clasificación única de la cartera, a cualquier fecha.

La usan el dashboard (Atención y Cartera), el reporte de Cartera, Evolución de la mora y Cosechas,
para que toda la app hable el mismo idioma y el dato de "hoy" de cada reporte coincida con el
dashboard. Cada crédito con saldo al cierre de ``fecha`` cae en UN solo grupo:

- ``vencido``: pasó su fecha final y todavía debe (``agente_informe._vencidos``).
- ``dejo_de_pagar``: varios días de cobro seguidos sin abonar, desde el primer tramo de la app
  para su plazo (3 diario, 9 semanal, 35 mensual; domingos no cuentan) (``_sin_abonar``).
- ``atrasado``: debe 1 cuota o más de lo que le tocaba hasta ``fecha`` pero sigue abonando.
  Diario: cuotas por jornada registrada contra lo abonado (``calcular_cuotas_atrasadas``, regla
  de la app); sin primer abono, una cuota por día de cobro desde el préstamo. Semanal y mensual:
  el calendario de cuotas (``calendario_venta``).
- ``al_dia``: el resto.

Todo se reconstruye al cierre de ``fecha`` (saldo de ese día = saldo actual + cobros posteriores),
así sirve hacia atrás. Si ``fecha`` es hoy, la jornada sigue abierta: los días propios (sin primer
abono, días sin abonar de la ficha) solo cuentan días ya cerrados. Solo lectura.
"""
import math
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Max, Q, Sum

from Tiendas.agente_api import dias_sin_abono_sin_domingos
from Tiendas.agente_informe import _activos_al, _con_saldo_al, _sin_abonar, _vencidos
from Tiendas.fecha_operativa import fecha_operativa
from Ventas.calendario import calendario_venta
from Ventas.riesgo import calcular_cuotas_atrasadas, intervalo_cobro, normalizar_plazo

CERO = Decimal('0')
CUOTAS_PARA_ATRASO = Decimal('1')
GRUPOS = ('al_dia', 'atrasado', 'dejo_de_pagar', 'vencido')


def _nombre(cliente):
    if cliente is None:
        return 'Sin nombre'
    return f'{cliente.nombres or ""} {cliente.apellidos or ""}'.strip() or 'Sin nombre'


def clasificar_cartera(tienda, fecha):
    """Lista de créditos con saldo al cierre de ``fecha``, cada uno con su ``grupo`` y datos para explicarlo."""
    # Fin (abierto) del conteo de días: hoy no cuenta mientras la jornada sigue abierta.
    fin_conteo = fecha if fecha >= fecha_operativa(tienda) else fecha + timedelta(days=1)
    vencidos = {f['venta_id']: f for f in _vencidos(tienda, fecha)}
    dejaron = {f['venta_id']: f for f in _sin_abonar(tienda, fecha) if f['venta_id'] not in vencidos}
    reales = Q(recaudo__es_renovacion=False, recaudo__fecha_recaudo__lte=fecha)
    del_dia = Q(recaudo__es_renovacion=False, recaudo__fecha_recaudo=fecha)
    ventas = _activos_al(tienda, fecha).annotate(
        _ciclos=Count('recaudo__fecha_recaudo', distinct=True, filter=reales),
        _registros=Count('recaudo', filter=reales),
        # Atributos que calendario_venta lee si existen (evita una consulta por crédito).
        _abonos_calendario=Sum('recaudo__valor_recaudo', filter=reales),
        _gestiones_calendario=Count('recaudo', filter=del_dia),
        _fallas_calendario=Count('recaudo', filter=del_dia & Q(recaudo__visita_blanco__isnull=False)),
        _ultimo=Max('recaudo__fecha_recaudo', filter=reales & Q(recaudo__valor_recaudo__gt=0)),
    ).select_related('cliente')
    filas = []
    for v in _con_saldo_al(ventas):
        saldo = Decimal(v.saldo_actual)
        total = v.total_a_pagar()
        cuota = total / v.cuotas if v.cuotas else CERO
        abonado = total - saldo
        capital = Decimal(v.valor_venta)
        calendario = calendario_venta(v, consulta=fecha)
        if calendario is not None:
            cuotas_atrasadas = Decimal(str(calendario['cuotas_atrasadas']))
            importe = Decimal(str(calendario['importe_vencido']))
        else:
            ciclos = v._ciclos if normalizar_plazo(v.plazo) == 'Diario' else v._registros
            cuotas_atrasadas = calcular_cuotas_atrasadas(cuota, ciclos, abonado)
            if abonado <= 0:  # sin primer abono: una cuota por intervalo de cobro desde el préstamo
                dias = dias_sin_abono_sin_domingos(v.fecha_venta, fin_conteo)
                cuotas_atrasadas = max(cuotas_atrasadas, Decimal(dias // intervalo_cobro(v.plazo)))
            importe = min(cuotas_atrasadas * cuota, saldo)
        referencia = v._ultimo or v.fecha_venta
        fila = {
            'venta_id': v.id, 'cliente': _nombre(v.cliente), 'cliente_id': v.cliente_id, 'plazo': v.plazo,
            'saldo': saldo, 'capital_pendiente': max(capital - max(abonado, CERO), CERO),
            'cuota': cuota.quantize(Decimal('0.01')),
            'cuotas_atrasadas': float(cuotas_atrasadas), 'importe_atrasado': importe.quantize(Decimal('0.01')),
            'sin_primer_abono': abonado <= 0,
            'dias_sin_abonar': dias_sin_abono_sin_domingos(referencia, fin_conteo),
            'cuotas_restantes': math.ceil(saldo / cuota) if cuota > 0 else None,
            'fecha_final': v.fecha_vencimiento.isoformat() if v.fecha_vencimiento else None,
        }
        if v.id in vencidos:
            f = vencidos[v.id]
            fila.update(grupo='vencido', dias_desde_el_final=f['dias_pasado_el_plazo'],
                        dias_sin_abonar=f['dias_sin_abonar'], sin_abonar=bool(f['posible_perdida']))
        elif v.id in dejaron:
            fila.update(grupo='dejo_de_pagar', dias_sin_abonar=dejaron[v.id]['dias_sin_abonar'])
        elif cuotas_atrasadas >= CUOTAS_PARA_ATRASO:
            fila['grupo'] = 'atrasado'
        else:
            fila['grupo'] = 'al_dia'
        filas.append(fila)
    return filas


def resumen_grupos(filas):
    """Créditos, saldo y % del saldo de la cartera por grupo."""
    total = sum((f['saldo'] for f in filas), CERO)
    salida = {'cartera': {'creditos': len(filas), 'saldo': total}}
    for g in GRUPOS:
        del_grupo = [f for f in filas if f['grupo'] == g]
        saldo = sum((f['saldo'] for f in del_grupo), CERO)
        salida[g] = {'creditos': len(del_grupo), 'saldo': saldo,
                     'pct': float((saldo / total * 100).quantize(Decimal('0.1'))) if total else None}
    return salida
