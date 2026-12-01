"""Cifras del dashboard alineadas con los reportes (Utilidad v2, Rentabilidad, Evolución de la mora).

- ``interes_cobrado_periodos``: interés efectivamente cobrado con la regla de la app (cada abono
  paga primero el capital). Como esa regla solo depende de lo abonado acumulado por crédito, el
  interés de un período es f(acumulado al cierre) − f(acumulado antes del período), con
  f(a) = min(max(a − capital, 0), interés pactado). Una sola consulta agrupada por crédito.
- ``perdidas_capital``: capital no recuperado. Mes y año por fecha de declaración (como
  Rentabilidad); el total, de todos los créditos en pérdida con su saldo de capital actual.
- ``dashboard_alertas``: vencidos y en mora con las mismas funciones del informe diario que usa
  Evolución de la mora (días sin abono sin domingos, tramos de la app). Los grupos no se cruzan:
  un crédito vencido no se cuenta además en mora.
Solo lectura.
"""
from decimal import Decimal

from django.db.models import Q, Sum
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from Tiendas.agente_informe import _activos_al, _con_saldo_al, _sin_abonar, _vencidos
from Tiendas.fecha_operativa import fecha_operativa
from Tiendas.models import Tienda
from Tiendas.permissions import requiere_acceso_tienda
from Ventas.models import DeclaracionPerdidaVenta, Venta
from Ventas.perdidas import desglose_pendiente

CERO = Decimal('0')
MAS_DE = 30  # días sin abonar para el subgrupo "más de 30 días"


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


def alertas_cartera(tienda, hoy):
    vencidos = _vencidos(tienda, hoy)
    ids_vencidos = {f['venta_id'] for f in vencidos}
    en_mora = [f for f in _sin_abonar(tienda, hoy) if f['venta_id'] not in ids_vencidos]
    cartera = list(_con_saldo_al(_activos_al(tienda, hoy)))
    saldo_cartera = sum((Decimal(v.saldo_actual) for v in cartera), CERO)
    pct = lambda saldo: float((saldo / saldo_cartera * 100).quantize(Decimal('0.1'))) if saldo_cartera else None
    v, m = _medida(vencidos), _medida(en_mora)
    m30 = _medida([f for f in en_mora if f['dias_sin_abonar'] > MAS_DE])
    return {
        'version': 1, 'hoy': hoy.isoformat(),
        'cartera': {'creditos': len(cartera), 'saldo': saldo_cartera},
        'vencidos': {**v, 'pct': pct(v['saldo'])},
        'en_mora': {**m, 'pct': pct(m['saldo']), 'mas_30': m30},
    }


@api_view(['GET'])
@requiere_acceso_tienda
def dashboard_alertas(request, tienda_id=None):
    tienda = Tienda.objects.filter(id=tienda_id).first()
    if not tienda:
        return Response({'message': 'No se encontró la ruta.'}, status=status.HTTP_404_NOT_FOUND)
    return Response(alertas_cartera(tienda, fecha_operativa(tienda)))
