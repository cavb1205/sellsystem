"""Evolución de la mora de una ruta, semana a semana (Reportes → Mora).

``GET /tiendas/reportes/mora/<fecha>/t/<tienda_id>/?semanas=12``: una foto de la cartera al
cierre de ``fecha`` y de cada semana anterior (``fecha`` − 7, − 14, …).

Cada foto reconstruye la cartera de ese día con las funciones del informe diario
(``agente_informe._activos_al`` / ``_con_saldo_al`` / ``_sin_abonar`` / ``_vencidos``): saldo al
cierre del día (saldo actual + cobros posteriores) y días sin abono real sin contar domingos
(diario: desde el último abono; semanal y mensual: días de mora desde la primera cuota impaga).
Un crédito entra en mora desde el primer tramo de la app para su plazo (3 días diario, 9 semanal,
35 mensual). Importes en saldo (capital + interés pendiente), como el reporte de Cartera.
Solo lectura.
"""
import datetime
from decimal import Decimal

from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from Tiendas.agente_informe import _activos_al, _con_saldo_al, _sin_abonar, _vencidos
from Tiendas.fecha_operativa import fecha_operativa, nombre_zona_horaria
from Tiendas.models import Tienda
from Tiendas.permissions import requiere_administrador_tienda

SEMANAS_DEFECTO = 12
SEMANAS_MAX = 26
CERO = Decimal('0')
# (clave, desde, hasta) en días sin abono; hasta None = sin tope.
TRAMOS = (('hasta_7', 1, 7), ('8_15', 8, 15), ('16_30', 16, 30), ('31_60', 31, 60), ('mas_60', 61, None))


def _dinero(valor):
    return str(Decimal(valor or 0).quantize(Decimal('0.01')))


def _pct(parte, total):
    return float((Decimal(parte) / Decimal(total) * 100).quantize(Decimal('0.1'))) if total else None


def _tramo(dias):
    for clave, desde, hasta in TRAMOS:
        if dias >= desde and (hasta is None or dias <= hasta):
            return clave
    return TRAMOS[0][0]


def foto_mora(tienda, fecha):
    """Cartera y mora por tramos al cierre de ``fecha``."""
    cartera, creditos = CERO, 0
    for venta in _con_saldo_al(_activos_al(tienda, fecha)):
        cartera += Decimal(venta.saldo_actual)
        creditos += 1
    tramos = {clave: {'creditos': 0, 'saldo': CERO} for clave, _, _ in TRAMOS}
    for f in _sin_abonar(tienda, fecha):
        t = tramos[_tramo(f['dias_sin_abonar'])]
        t['creditos'] += 1
        t['saldo'] += Decimal(str(f['saldo'] or 0))
    en_mora = sum((t['saldo'] for t in tramos.values()), CERO)
    mas_30 = tramos['31_60']['saldo'] + tramos['mas_60']['saldo']
    vencidos = _vencidos(tienda, fecha)
    saldo_vencidos = sum((Decimal(str(f['saldo'] or 0)) for f in vencidos), CERO)
    n_mora = sum(t['creditos'] for t in tramos.values())
    return {
        'fecha': fecha.isoformat(),
        'cartera': {'creditos': creditos, 'saldo': _dinero(cartera)},
        'al_dia': {'creditos': creditos - n_mora, 'saldo': _dinero(cartera - en_mora)},
        'en_mora': {'creditos': n_mora, 'saldo': _dinero(en_mora), 'pct': _pct(en_mora, cartera)},
        'mas_30': {'creditos': tramos['31_60']['creditos'] + tramos['mas_60']['creditos'],
                   'saldo': _dinero(mas_30), 'pct': _pct(mas_30, cartera)},
        'vencidos': {'creditos': len(vencidos), 'saldo': _dinero(saldo_vencidos), 'pct': _pct(saldo_vencidos, cartera)},
        'tramos': [{'clave': clave, 'desde': desde, 'hasta': hasta, 'creditos': tramos[clave]['creditos'],
                    'saldo': _dinero(tramos[clave]['saldo']), 'pct': _pct(tramos[clave]['saldo'], cartera)}
                   for clave, desde, hasta in TRAMOS],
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
        'version': 1,
        'contexto': {'tiendaId': tienda.id, 'hasta': hasta.isoformat(), 'hoy': hoy.isoformat(), 'semanas': semanas,
                     'zonaHoraria': nombre_zona_horaria(tienda),
                     'tramos': [{'clave': c, 'desde': d, 'hasta': h} for c, d, h in TRAMOS]},
        'fotos': fotos,   # de la más reciente a la más antigua
    })
