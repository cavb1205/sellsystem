"""Cifras del dashboard alineadas con los reportes (Utilidad v2, Rentabilidad, Evolución de la mora).

- ``interes_cobrado_periodos``: interés efectivamente cobrado con la regla de la app (cada abono
  paga primero el capital). Como esa regla solo depende de lo abonado acumulado por crédito, el
  interés de un período es f(acumulado al cierre) − f(acumulado antes del período), con
  f(a) = min(max(a − capital, 0), interés pactado). Una sola consulta agrupada por crédito.
- ``perdidas_capital``: capital no recuperado. Mes y año por fecha de declaración (como
  Rentabilidad); el total, de todos los créditos en pérdida con su saldo de capital actual.
- ``dashboard_alertas``: la lista "Atención" del dashboard con los grupos de
  ``Tiendas/clasificacion_cartera.py`` (la misma clasificación de Cartera, Evolución de la mora y
  Cosechas): vencidos, dejaron de pagar, atrasados (deben 1 cuota o más pero siguen abonando), al
  día y, dentro de al día, por terminar (3 cuotas o menos). Cada grupo trae sus créditos exactos.
Solo lectura.
"""
from decimal import Decimal

from django.db.models import Q, Sum
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from Recaudos.models import Recaudo
from Tiendas.agente_api import dias_sin_abono_sin_domingos
from Tiendas.clasificacion_cartera import clasificar_cartera
from Tiendas.fecha_operativa import fecha_operativa
from Tiendas.models import Tienda
from Tiendas.permissions import requiere_acceso_tienda
from Ventas.models import DeclaracionPerdidaVenta, Venta
from Ventas.perdidas import desglose_pendiente

CERO = Decimal('0')
MAS_DE = 30  # días sin abonar para el subgrupo "más de 30 días"
CUOTAS_POR_TERMINAR = 3


def _interes_de(acumulado, capital, interes):
    return min(max(Decimal(acumulado or 0) - capital, CERO), interes)


def interes_cobrado_periodos(tienda_id, hoy):
    """Interés cobrado hoy, en el mes, en el año y en toda la historia de la ruta (hasta ``hoy``)."""
    inicio_mes, inicio_ano = hoy.replace(day=1), hoy.replace(month=1, day=1)
    reales = Q(recaudo__valor_recaudo__gt=0, recaudo__es_renovacion=False, recaudo__fecha_recaudo__lte=hoy)
    filas = (Venta.objects.filter(tienda_id=tienda_id)
             .annotate(_total=Sum('recaudo__valor_recaudo', filter=reales),
                       _antes_hoy=Sum('recaudo__valor_recaudo', filter=reales & Q(recaudo__fecha_recaudo__lt=hoy)),
                       _antes_mes=Sum('recaudo__valor_recaudo', filter=reales & Q(recaudo__fecha_recaudo__lt=inicio_mes)),
                       _antes_ano=Sum('recaudo__valor_recaudo', filter=reales & Q(recaudo__fecha_recaudo__lt=inicio_ano)))
             .filter(_total__gt=0)
             .values_list('valor_venta', 'interes', '_total', '_antes_hoy', '_antes_mes', '_antes_ano'))
    total = dia = mes = ano = CERO
    for capital, tasa, a_total, a_hoy, a_mes, a_ano in filas:
        pactado = capital * Decimal(tasa) / Decimal(100)
        final = _interes_de(a_total, capital, pactado)
        total += final
        dia += final - _interes_de(a_hoy, capital, pactado)
        mes += final - _interes_de(a_mes, capital, pactado)
        ano += final - _interes_de(a_ano, capital, pactado)
    return {'dia': dia, 'mes': mes, 'ano': ano, 'total': total}


def perdidas_capital(tienda_id, hoy):
    """Capital perdido: declarado en el mes y en el año, y total de los créditos en pérdida."""
    declaradas = DeclaracionPerdidaVenta.objects.filter(tienda_id_ref=tienda_id, fecha_declaracion__lte=hoy)
    mes = declaradas.filter(fecha_declaracion__year=hoy.year, fecha_declaracion__month=hoy.month) \
        .aggregate(s=Sum('capital_no_recuperado'))['s'] or CERO
    ano = declaradas.filter(fecha_declaracion__year=hoy.year).aggregate(s=Sum('capital_no_recuperado'))['s'] or CERO
    total = CERO
    for capital, tasa, netos in (Venta.objects.filter(tienda_id=tienda_id, estado_venta='Perdida')
                                 .annotate(_netos=Sum('recaudo__valor_recaudo', filter=Q(recaudo__es_renovacion=False)))
                                 .values_list('valor_venta', 'interes', '_netos')):
        total += desglose_pendiente(capital, tasa, netos)[0]
    return {'mes': mes, 'ano': ano, 'total': total}


def _medida(filas):
    return {'creditos': len(filas), 'saldo': sum((Decimal(str(f['saldo'] or 0)) for f in filas), CERO)}


def grupos_cartera(tienda, hoy):
    """Los grupos de "Atención" con sus créditos, desde la clasificación única de la cartera."""
    filas = clasificar_cartera(tienda, hoy)
    del_grupo = lambda g: [f for f in filas if f['grupo'] == g]
    vencidos = sorted(del_grupo('vencido'), key=lambda x: (not x['sin_abonar'], -x['saldo']))
    dejaron = sorted(del_grupo('dejo_de_pagar'), key=lambda x: -x['dias_sin_abonar'])
    atrasados = sorted(del_grupo('atrasado'), key=lambda x: (-x['cuotas_atrasadas'], -x['saldo']))
    al_dia = sorted(del_grupo('al_dia'), key=lambda x: -x['saldo'])
    por_terminar = sorted((f for f in al_dia if f['cuotas_restantes'] is not None
                           and f['cuotas_restantes'] <= CUOTAS_POR_TERMINAR
                           and (not f['fecha_final'] or f['fecha_final'] >= hoy.isoformat())),
                          key=lambda x: (x['cuotas_restantes'], -x['saldo']))
    # Último día con algún registro de cobro (abono o visita) en la ruta: si pasan días sin
    # registros, "dejaron de pagar" puede ser solo cobros sin registrar.
    ultimo = Recaudo.objects.filter(tienda=tienda, es_renovacion=False, fecha_recaudo__lte=hoy) \
        .order_by('-fecha_recaudo').values_list('fecha_recaudo', flat=True).first()

    def grupo(items, **extra):
        return {**_medida(items), **extra, 'items': items}

    return {
        'ultimo_registro': ultimo.isoformat() if ultimo else None,
        # Días de cobro completos (sin domingos) sin ningún registro; hoy no cuenta porque sigue abierto.
        'dias_sin_registros': dias_sin_abono_sin_domingos(ultimo, hoy) if ultimo else None,
        'creditos_activos': len(filas),
        'con_seguimiento': len(vencidos) + len(dejaron) + len(atrasados),
        'vencidos': grupo(vencidos, sin_abonar=sum(1 for x in vencidos if x['sin_abonar'])),
        'dejaron_de_pagar': grupo(dejaron),
        'atrasados': grupo(atrasados, importe_atrasado=sum((x['importe_atrasado'] for x in atrasados), CERO)),
        'por_terminar': grupo(por_terminar),
        'al_dia': grupo(al_dia),
    }


def alertas_cartera(tienda, hoy):
    grupos = grupos_cartera(tienda, hoy)
    total = sum((grupos[k]['saldo'] for k in ('vencidos', 'dejaron_de_pagar', 'atrasados', 'al_dia')), CERO)
    pct = lambda saldo: float((saldo / total * 100).quantize(Decimal('0.1'))) if total else None
    v, m = grupos['vencidos'], grupos['dejaron_de_pagar']
    m30 = _medida([f for f in m['items'] if f['dias_sin_abonar'] > MAS_DE])
    return {
        'version': 1, 'hoy': hoy.isoformat(),
        'cartera': {'creditos': grupos['creditos_activos'], 'saldo': total},
        # Resumen anterior (vencidos / dejaron de pagar), se conserva por compatibilidad.
        'vencidos': {'creditos': v['creditos'], 'saldo': v['saldo'], 'pct': pct(v['saldo'])},
        'en_mora': {'creditos': m['creditos'], 'saldo': m['saldo'], 'pct': pct(m['saldo']), 'mas_30': m30},
        'grupos': grupos,
    }


@api_view(['GET'])
@requiere_acceso_tienda
def dashboard_alertas(request, tienda_id=None):
    tienda = Tienda.objects.filter(id=tienda_id).first()
    if not tienda:
        return Response({'message': 'No se encontró la ruta.'}, status=status.HTTP_404_NOT_FOUND)
    from Tiendas.sin_registro import resumen_sin_registro, ultimo_dia_de_cobro
    hoy = fecha_operativa(tienda)
    datos = alertas_cartera(tienda, hoy)
    # Créditos que el último día de cobro cerrado quedaron sin pago ni falla.
    datos['sin_registro'] = resumen_sin_registro(tienda, ultimo_dia_de_cobro(hoy), hoy)
    return Response(datos)
