"""Evolución de la mora de una ruta, semana a semana (Reportes → Evolución de la mora).

``GET /tiendas/reportes/mora/<fecha>/t/<tienda_id>/?semanas=12``: una foto de la cartera al
cierre de ``fecha`` y de cada semana anterior (``fecha`` − 7, − 14, …).

Cada foto usa la clasificación única de la cartera (``Tiendas/clasificacion_cartera.py``, la misma
del dashboard, Cartera y Cosechas): al día, van atrasados (deben 1 cuota o más pero siguen
abonando), dejaron de pagar (días seguidos sin abonar desde el primer tramo de su plazo, sin
domingos) y fecha final pasada. Los grupos no se cruzan y suman el saldo de la cartera. Además,
``mas_30_sin_abonar``: saldo de los que llevan más de 30 días sin abonar (envejecimiento).
Importes en saldo (capital + interés pendiente). Solo lectura.
"""
import datetime
from decimal import Decimal

from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from Tiendas.clasificacion_cartera import GRUPOS, clasificar_cartera, resumen_grupos
from Tiendas.fecha_operativa import fecha_operativa, nombre_zona_horaria
from Tiendas.models import Tienda
from Tiendas.permissions import requiere_administrador_tienda

SEMANAS_DEFECTO = 12
SEMANAS_MAX = 26
CERO = Decimal('0')
DIAS_ENVEJECIDO = 30


def _dinero(valor):
    return str(Decimal(valor or 0).quantize(Decimal('0.01')))


def _pct(parte, total):
    return float((Decimal(parte) / Decimal(total) * 100).quantize(Decimal('0.1'))) if total else None


def foto_mora(tienda, fecha):
    """Cartera al cierre de ``fecha`` en los cuatro grupos de la app."""
    filas = clasificar_cartera(tienda, fecha)
    r = resumen_grupos(filas)
    total = r['cartera']['saldo']
    viejos = [f for f in filas if f['grupo'] in ('dejo_de_pagar', 'vencido') and f['dias_sin_abonar'] > DIAS_ENVEJECIDO]
    saldo_viejos = sum((f['saldo'] for f in viejos), CERO)
    medida = lambda m: {'creditos': m['creditos'], 'saldo': _dinero(m['saldo']), 'pct': m['pct']}
    return {
        'fecha': fecha.isoformat(),
        'cartera': {'creditos': r['cartera']['creditos'], 'saldo': _dinero(total)},
        'grupos': {g: medida(r[g]) for g in GRUPOS},
        'mas_30_sin_abonar': {'creditos': len(viejos), 'saldo': _dinero(saldo_viejos), 'pct': _pct(saldo_viejos, total)},
    }


@api_view(['GET'])
@requiere_administrador_tienda
def reporte_mora(request, fecha, tienda_id=None):
    try:
        hasta = datetime.datetime.strptime(fecha, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return Response({'message': 'Fecha inválida. Use el formato YYYY-MM-DD.'}, status=status.HTTP_400_BAD_REQUEST)
    texto = (request.query_params.get('semanas') or str(SEMANAS_DEFECTO)).strip()
    if not texto.isdecimal() or not texto.isascii() or not 2 <= int(texto) <= SEMANAS_MAX:
        return Response({'message': f'semanas debe ser un número entre 2 y {SEMANAS_MAX}.'},
                        status=status.HTTP_400_BAD_REQUEST)
    semanas = int(texto)
    tienda = Tienda.objects.filter(id=tienda_id).first()
    if not tienda:
        return Response({'message': 'No se encontró la ruta.'}, status=status.HTTP_404_NOT_FOUND)
    hoy = fecha_operativa(tienda)
    if hasta > hoy:
        return Response({'message': 'La fecha no puede ser posterior a hoy.'}, status=status.HTTP_400_BAD_REQUEST)
    fotos = [foto_mora(tienda, hasta - datetime.timedelta(weeks=k)) for k in range(semanas)]
    return Response({
        'version': 2,
        'contexto': {'tiendaId': tienda.id, 'hasta': hasta.isoformat(), 'hoy': hoy.isoformat(), 'semanas': semanas,
                     'zonaHoraria': nombre_zona_horaria(tienda)},
        'fotos': fotos,   # de la más reciente a la más antigua
    })
