"""Todas mis rutas (Reportes → Todas mis rutas): una fila por ruta para compararlas de un vistazo.

``GET /tiendas/reportes/mis-rutas/``: las rutas que el usuario administra (``Tienda_Administrador``,
activas, no archivadas ni bloqueadas por corrección administrativa; solo administradores). Cada fila usa los mismos cálculos que los reportes de la ruta, al cierre
del último día completo (ayer en la zona horaria de cada ruta):

- Rentabilidad: ``agente_rentabilidad.rentabilidad_ruta`` (igual que Reportes → Rentabilidad):
  utilidad de las últimas 4 semanas y de las 4 anteriores, retiros, lo prestado y el capital.
- Capital en la calle hoy, hace 4 y hace 12 semanas (``_capital_expuesto``).
- Caja y días de cobro quietos en caja (``reporte_rentabilidad.cuadre_caja``).
- % con atraso hoy y hace 4 semanas (``clasificacion_cartera``, igual que el dashboard).
- ``avisos``: códigos simples (se retira más de lo que gana, la cartera se achica, ...).

Los importes de cada ruta van en su propia moneda y escala: no se suman entre rutas. Solo lectura.
"""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Q
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from Tiendas.agente_rentabilidad import _capital_expuesto, rentabilidad_ruta
from Tiendas.alertas_operativas import rutas_del_usuario
from Tiendas.clasificacion_cartera import clasificar_cartera, resumen_grupos
from Tiendas.fecha_operativa import fecha_operativa, nombre_zona_horaria
from Tiendas.models import Tienda_Membresia
from Tiendas.permissions import usuario_es_administrador_tienda
from Tiendas.reporte_rentabilidad import cuadre_caja

CERO = Decimal('0')
SE_ACHICA_PCT = -10       # cambio del capital en la calle en 4 semanas
PRESTA_POCO = Decimal('0.5')  # prestado últimas 4 semanas / 4 anteriores
CAJA_QUIETA_DIAS = 5      # días de cobro quietos en caja
ATRASO_SUBE_PP = 5        # puntos de % con atraso en 4 semanas


def _d(valor):
    return Decimal(str(valor or 0))


def _pct(parte, total):
    return float((Decimal(parte) / Decimal(total) * 100).quantize(Decimal('0.1'))) if total else None


def _con_atraso(tienda, fecha):
    r = resumen_grupos(clasificar_cartera(tienda, fecha))
    total = r['cartera']['saldo']
    return _pct(total - r['al_dia']['saldo'], total)


def fila_ruta(tienda):
    hasta = fecha_operativa(tienda) - timedelta(days=1)
    r = rentabilidad_ruta(tienda, hasta, None)
    u4, u4a, cap = r['ultimas_4_semanas'], r['cuatro_semanas_anteriores'], r['capital']
    capital_hoy = _d(cap['en_cartera'])
    capital_4 = _d(cap['en_cartera_hace_4_semanas'])
    capital_12 = _capital_expuesto(tienda, hasta - timedelta(weeks=12))
    caja = cuadre_caja(tienda, hasta)
    caja_final = None if caja.get('sin_historial') else caja['final']
    dias_caja = None if caja.get('sin_historial') else caja['ociosa']['dias_de_cobro_en_caja_al_final']
    atraso_hoy, atraso_4 = _con_atraso(tienda, hasta), _con_atraso(tienda, hasta - timedelta(weeks=4))
    retiros_8, utilidad_8 = _d(u4['retiros']) + _d(u4a['retiros']), _d(u4['utilidad_neta']) + _d(u4a['utilidad_neta'])
    prestado_4, prestado_4a = _d(u4['prestado_nuevo']), _d(u4a['prestado_nuevo'])

    avisos = []
    if _d(u4['utilidad_neta']) < 0:
        avisos.append('pierde')
    if retiros_8 > 0 and retiros_8 > max(utilidad_8, CERO):
        avisos.append('retira_mas')
    if cap['cambio_cartera_pct'] is not None and cap['cambio_cartera_pct'] <= SE_ACHICA_PCT:
        avisos.append('se_achica')
    if prestado_4a > 0 and prestado_4 < prestado_4a * PRESTA_POCO:
        avisos.append('presta_poco')
    if caja_final is not None and caja_final < 0:
        avisos.append('caja_negativa')
    elif dias_caja is not None and dias_caja >= CAJA_QUIETA_DIAS:
        avisos.append('caja_quieta')
    if atraso_hoy is not None and atraso_4 is not None and atraso_hoy - atraso_4 >= ATRASO_SUBE_PP:
        avisos.append('atraso_sube')

    return {
        'id': tienda.id, 'nombre': tienda.nombre, 'hasta': hasta.isoformat(), 'zonaHoraria': nombre_zona_horaria(tienda),
        'rentabilidad_mensual_pct': r['rentabilidad']['mensual_pct'],
        'rentabilidad_neta_pct': r['rentabilidad']['neta_mensual_pct'],
        'utilidad_4': u4['utilidad_neta'], 'utilidad_4_anterior': u4a['utilidad_neta'],
        'interes_4': u4['interes_cobrado'], 'gastos_4': u4['gastos_operacion'],
        'retiros_8': float(retiros_8), 'utilidad_8': float(utilidad_8),
        'retiros_sobre_utilidad_pct': _pct(retiros_8, utilidad_8) if utilidad_8 > 0 else None,
        'prestado_4': float(prestado_4), 'prestado_4_anterior': float(prestado_4a),
        'capital': {'hoy': float(capital_hoy), 'hace_4': float(capital_4), 'hace_12': float(capital_12),
                    'cambio_4_pct': _pct(capital_hoy - capital_4, capital_4),
                    'cambio_12_pct': _pct(capital_hoy - capital_12, capital_12)},
        'caja': caja_final, 'caja_dias_de_cobro': dias_caja,
        'con_atraso_pct': atraso_hoy, 'con_atraso_pct_hace_4': atraso_4,
        'avisos': avisos,
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def mis_rutas(request):
    # Mismo alcance que Reportes → Rentabilidad: solo administradores de la ruta, y sin las rutas
    # bloqueadas por corrección administrativa (salvo root). Las archivadas no se muestran.
    ocultas = Q(archivada=True) if request.user.is_superuser else Q(archivada=True) | Q(vencida_manualmente=True)
    excluir = set(Tienda_Membresia.objects.filter(ocultas).values_list('tienda_id', flat=True))
    rutas = [t for t in rutas_del_usuario(request.user).order_by('nombre')
             if t.id not in excluir and usuario_es_administrador_tienda(request.user, t.id)]
    return Response({'version': 1, 'rutas': [fila_ruta(t) for t in rutas]})
