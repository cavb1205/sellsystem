"""Reporte de cobranza: cuotas que había que cobrar contra lo cobrado, día por día.

``GET /tiendas/reportes/cobranza/<inicio>/<fin>/t/<tienda_id>/``

Reutiliza ``reporte_rutas.cumplimiento_dia`` (la misma cifra del informe diario de
Telegram y de las alertas), sin modificarlo. Solo lectura. El cálculo reconstruye
el saldo de cada crédito al inicio del día, así que un crédito pagado después sigue
contando en los días en que debía pagar. Los créditos que hoy están en pérdida no
entran (``cuotas_del_dia`` los excluye).
"""
import datetime
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from Tiendas.fecha_operativa import fecha_operativa, nombre_zona_horaria
from Tiendas.models import Tienda
from Tiendas.permissions import requiere_administrador_tienda
from Tiendas.reporte_rutas import cumplimiento_dia

MAX_DIAS = 31
CERO = Decimal('0')
# Campos de dinero y de conteo que se suman en los totales del período.
DINERO = ('esperado', 'cobrado_de_cuotas', 'pendiente', 'cobros_adicionales', 'recaudo')
CONTEOS = ('programados', 'con_pago', 'sin_pago', 'no_visitados', 'fallas')


def _dinero(valor):
    return str(Decimal(valor or 0).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def _pct(cubierto, esperado):
    if not esperado:
        return None
    return float((Decimal(cubierto) / Decimal(esperado) * 100).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP))


def _fecha(valor):
    return datetime.datetime.strptime(valor, '%Y-%m-%d').date()


def _resumen_dia(c):
    return {
        'esperado': c['esperado'], 'cobrado_de_cuotas': c['cobertura_recaudo'],
        'pendiente': c['pendiente_recaudo'], 'cobros_adicionales': c['cobros_adicionales'],
        'recaudo': c['recaudo'], 'programados': c['programadas'], 'con_pago': c['con_abono'],
        'sin_pago': c['sin_abono'], 'no_visitados': c['sin_gestion'], 'fallas': c['fallas'],
    }


def _serializar(resumen):
    fila = {campo: _dinero(resumen[campo]) for campo in DINERO}
    fila.update({campo: resumen[campo] for campo in CONTEOS})
    fila['cumplimiento_pct'] = _pct(resumen['cobrado_de_cuotas'], resumen['esperado'])
    return fila


@api_view(['GET'])
@requiere_administrador_tienda
def reporte_cobranza(request, inicio, fin, tienda_id=None):
    """Cumplimiento de cobro por día y total del período (máximo ``MAX_DIAS``)."""
    try:
        desde, hasta = _fecha(inicio), _fecha(fin)
    except (TypeError, ValueError):
        return Response({'message': 'Fechas inválidas. Use el formato YYYY-MM-DD.'},
                        status=status.HTTP_400_BAD_REQUEST)
    tienda = Tienda.objects.filter(id=tienda_id).first()
    if not tienda:
        return Response({'message': 'No se encontró la ruta.'}, status=status.HTTP_404_NOT_FOUND)
    hoy = fecha_operativa(tienda)
    if desde > hasta:
        return Response({'message': 'La fecha de inicio no puede ser mayor que la fecha de fin.'},
                        status=status.HTTP_400_BAD_REQUEST)
    if hasta > hoy:
        return Response({'message': 'La fecha final no puede ser posterior a hoy.'},
                        status=status.HTTP_400_BAD_REQUEST)
    if (hasta - desde).days + 1 > MAX_DIAS:
        return Response({'message': f'El período no puede superar {MAX_DIAS} días.'},
                        status=status.HTTP_400_BAD_REQUEST)

    dias, totales, detalle = [], {campo: CERO for campo in DINERO} | {campo: 0 for campo in CONTEOS}, None
    dia = hasta
    while dia >= desde:
        c = cumplimiento_dia(tienda, dia)
        resumen = _resumen_dia(c)
        for campo in totales:
            totales[campo] += resumen[campo]
        dias.append({'fecha': dia.isoformat(), 'en_curso': dia == hoy, **_serializar(resumen)})
        if desde == hasta:
            # Un solo día: lista de clientes que debían pagar, para actuar sobre ellos.
            detalle = [{**d, 'cuota': _dinero(d['cuota']), 'abonado': _dinero(d['abonado']),
                        'pendiente': _dinero(d['pendiente'])} for d in c['creditos_detalle']]
        dia -= timedelta(days=1)

    respuesta = {
        'version': 1,
        'contexto': {'tiendaId': tienda.id, 'inicio': desde.isoformat(), 'fin': hasta.isoformat(),
                     'hoy': hoy.isoformat(), 'zonaHoraria': nombre_zona_horaria(tienda)},
        'dias': dias,
        'totales': _serializar(totales),
    }
    if detalle is not None:
        respuesta['creditos'] = detalle
    return Response(respuesta)
