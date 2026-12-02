"""Cifras del dashboard alineadas con los reportes (Utilidad v2, Rentabilidad, Evolución de la mora).

- ``interes_cobrado_periodos``: interés efectivamente cobrado con la regla de la app (cada abono
  paga primero el capital). Como esa regla solo depende de lo abonado acumulado por crédito, el
  interés de un período es f(acumulado al cierre) − f(acumulado antes del período), con
  f(a) = min(max(a − capital, 0), interés pactado). Una sola consulta agrupada por crédito.
- ``perdidas_capital``: capital no recuperado. Mes y año por fecha de declaración (como
  Rentabilidad); el total, de todos los créditos en pérdida con su saldo de capital actual.
- ``dashboard_alertas``: la lista "Atención" del dashboard en cuatro grupos que no se cruzan:
  vencidos (pasaron su fecha final), dejaron de pagar (días sin abono, sin domingos, desde el
  primer tramo de la app), atrasados (van atrasados en cuotas pero siguen abonando, con la misma
  regla ``riesgo_cartera`` de /ventas/activas y del reporte de Cartera) y por terminar (al día, con
  3 cuotas o menos). Vencidos + dejaron de pagar + atrasados = créditos en mora de Cartera.
  Cada grupo trae la lista exacta de créditos para que el número siempre coincida.
Solo lectura.
"""
import math
from decimal import Decimal

from django.db.models import Q, Sum
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from Recaudos.models import Recaudo
from Tiendas.agente_api import dias_sin_abono_sin_domingos
from Tiendas.agente_informe import _activos_al, _con_saldo_al, _sin_abonar, _vencidos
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


def _dec(valor):
    return Decimal(str(valor if valor not in (None, '') else 0))


def _nombre(cliente):
    if isinstance(cliente, dict):
        return f"{cliente.get('nombres') or ''} {cliente.get('apellidos') or ''}".strip() or 'Sin nombre'
    return cliente or 'Sin nombre'


def grupos_cartera(tienda, hoy):
    """Los cuatro grupos de "Atención" con sus créditos (ver docstring del módulo)."""
    from Ventas.serializers import VentaListaSerializer
    from Ventas.views import _anotar_ventas_lista

    vencidos = _vencidos(tienda, hoy)
    ids_vencidos = {f['venta_id'] for f in vencidos}
    dejaron = [f for f in _sin_abonar(tienda, hoy) if f['venta_id'] not in ids_vencidos]
    ids_dejaron = {f['venta_id'] for f in dejaron}
    activas = _anotar_ventas_lista(
        Venta.objects.filter(tienda=tienda).exclude(estado_venta__in=('Pagado', 'Perdida')), consulta=hoy)
    atrasados, por_terminar, con_saldo = [], [], 0
    for f in VentaListaSerializer(activas, many=True).data:
        saldo = _dec(f['saldo_actual'])
        if saldo <= 0:
            continue
        con_saldo += 1
        if f['id'] in ids_vencidos or f['id'] in ids_dejaron:
            continue
        riesgo = f['riesgo_cartera'] or {}
        base = {'venta_id': f['id'], 'cliente': _nombre(f['cliente']), 'saldo': saldo, 'plazo': f['plazo']}
        if riesgo.get('en_mora'):
            calendario = f.get('calendario_pago') or {}
            importe = f.get('importe_atrasado_estimado')
            if importe is None:
                importe = calendario.get('importe_vencido')
            atrasados.append({**base, 'cuotas_atrasadas': float(riesgo.get('cuotas_atrasadas') or 0),
                              'importe_atrasado': _dec(importe), 'sin_primer_abono': _dec(f['total_abonado']) <= 0,
                              'dias_sin_abono': riesgo.get('dias_sin_abono') or 0})
            continue
        cuota = _dec(f['valor_cuota'])
        fin = f.get('fecha_vencimiento')
        restantes = math.ceil(saldo / cuota) if cuota > 0 else None
        if restantes is not None and restantes <= CUOTAS_POR_TERMINAR and (not fin or str(fin) >= hoy.isoformat()):
            por_terminar.append({**base, 'cuotas_restantes': restantes, 'fecha_final': str(fin) if fin else None})

    def grupo(filas, **extra):
        return {**_medida(filas), **extra, 'items': filas}

    vencidos_items = sorted(({'venta_id': f['venta_id'], 'cliente': _nombre(f['cliente']), 'saldo': _dec(f['saldo']),
                              'plazo': f['plazo'], 'dias_desde_el_final': f['dias_pasado_el_plazo'],
                              'dias_sin_abonar': f['dias_sin_abonar'], 'sin_abonar': bool(f['posible_perdida'])}
                             for f in vencidos), key=lambda x: (not x['sin_abonar'], -x['saldo']))
    dejaron_items = sorted(({'venta_id': f['venta_id'], 'cliente': _nombre(f['cliente']), 'saldo': _dec(f['saldo']),
                             'plazo': f['plazo'], 'dias_sin_abonar': f['dias_sin_abonar'],
                             'sin_primer_abono': bool(f['sin_primer_abono'])}
                            for f in dejaron), key=lambda x: -x['dias_sin_abonar'])
    atrasados.sort(key=lambda x: (-x['cuotas_atrasadas'], -x['saldo']))
    por_terminar.sort(key=lambda x: (x['cuotas_restantes'], -x['saldo']))
    # Último día con algún registro de cobro (abono o visita) en la ruta: si pasan días sin
    # registros, "dejaron de pagar" puede ser solo cobros sin registrar.
    ultimo = Recaudo.objects.filter(tienda=tienda, es_renovacion=False, fecha_recaudo__lte=hoy) \
        .order_by('-fecha_recaudo').values_list('fecha_recaudo', flat=True).first()
    return {
        'ultimo_registro': ultimo.isoformat() if ultimo else None,
        # Días de cobro completos (sin domingos) sin ningún registro; hoy no cuenta porque sigue abierto.
        'dias_sin_registros': dias_sin_abono_sin_domingos(ultimo, hoy) if ultimo else None,
        'creditos_activos': con_saldo,
        'con_seguimiento': len(vencidos_items) + len(dejaron_items) + len(atrasados),
        'vencidos': grupo(vencidos_items, sin_abonar=sum(1 for x in vencidos_items if x['sin_abonar'])),
        'dejaron_de_pagar': grupo(dejaron_items),
        'atrasados': grupo(atrasados, importe_atrasado=sum((x['importe_atrasado'] for x in atrasados), CERO)),
        'por_terminar': grupo(por_terminar),
    }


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
        # Resumen anterior (vencidos / dejaron de pagar), se conserva por compatibilidad.
        'vencidos': {**v, 'pct': pct(v['saldo'])},
        'en_mora': {**m, 'pct': pct(m['saldo']), 'mas_30': m30},
        'grupos': grupos_cartera(tienda, hoy),
    }


@api_view(['GET'])
@requiere_acceso_tienda
def dashboard_alertas(request, tienda_id=None):
    tienda = Tienda.objects.filter(id=tienda_id).first()
    if not tienda:
        return Response({'message': 'No se encontró la ruta.'}, status=status.HTTP_404_NOT_FOUND)
    return Response(alertas_cartera(tienda, fecha_operativa(tienda)))
