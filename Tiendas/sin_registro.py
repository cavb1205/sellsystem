"""Créditos sin registro de un día: les tocaba cuota y no tienen pago ni falla ese día.

Es el mismo criterio que «No visitados» del reporte de Cobranza (``calcular_cobranza``):
los domingos no tienen cuota y un crédito que va adelantado no cuenta. Sirve para avisar
antes de cerrar el día (Liquidar y Cierre de Caja) y, en el dashboard, sobre el último día
de cobro ya cerrado. Solo lectura.

``GET /tiendas/sin-registro/<fecha>/t/<tienda_id>/``
"""
import datetime
from datetime import timedelta
from decimal import Decimal

from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from Tiendas.agente_api import DIA_SIN_COBRO
from Tiendas.fecha_operativa import fecha_operativa
from Tiendas.models import Tienda
from Tiendas.permissions import requiere_acceso_tienda
from Tiendas.reporte_cobranza import _dinero, calcular_cobranza


def creditos_sin_registro(tienda, fecha, hoy=None):
    if fecha.weekday() == DIA_SIN_COBRO:
        return []
    _, _, detalle = calcular_cobranza(tienda, fecha, fecha, hoy=hoy, con_detalle=True)
    return [{'venta_id': c['venta_id'], 'cliente_id': c['cliente_id'], 'cliente': c['cliente'],
             'cuota': c['cuota'], 'vencido': c['vencido']}
            for c in (detalle or []) if c['estado'] == 'sin_registro']


def resumen_sin_registro(tienda, fecha, hoy=None):
    creditos = creditos_sin_registro(tienda, fecha, hoy)
    return {'fecha': fecha.isoformat(), 'dia_sin_cobro': fecha.weekday() == DIA_SIN_COBRO, 'cantidad': len(creditos),
            'pendiente': _dinero(sum((Decimal(c['cuota']) for c in creditos), Decimal('0'))),
            'creditos': creditos}


def ultimo_dia_de_cobro(hoy):
    """Último día cerrado con cobro: ayer, o el sábado si ayer fue domingo."""
    dia = hoy - timedelta(days=1)
    return dia - timedelta(days=1) if dia.weekday() == DIA_SIN_COBRO else dia


@api_view(['GET'])
@requiere_acceso_tienda
def sin_registro(request, fecha, tienda_id=None):
    try:
        dia = datetime.datetime.strptime(fecha, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return Response({'message': 'Fecha inválida. Use el formato YYYY-MM-DD.'}, status=status.HTTP_400_BAD_REQUEST)
    tienda = Tienda.objects.filter(id=tienda_id).first()
    if not tienda:
        return Response({'message': 'No se encontró la ruta.'}, status=status.HTTP_404_NOT_FOUND)
    hoy = fecha_operativa(tienda)
    if dia > hoy:
        return Response({'message': 'La fecha no puede ser posterior a hoy.'}, status=status.HTTP_400_BAD_REQUEST)
    return Response(resumen_sin_registro(tienda, dia, hoy))
