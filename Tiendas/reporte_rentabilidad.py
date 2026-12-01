"""Reporte de rentabilidad de una ruta para la app (Reportes → Rentabilidad).

``GET /tiendas/reportes/rentabilidad/<fecha>/t/<tienda_id>/``: las 8 semanas que terminan en
``fecha`` (incluida), con las 4 últimas frente a las 4 anteriores.

Reutiliza ``agente_rentabilidad.rentabilidad_ruta`` (el mismo cálculo del informe semanal de
Jarvis): interés cobrado con la regla de la app (capital primero), gastos de operación,
extraordinarios detectados, pérdidas declaradas, capital en cartera y caja. Devuelve solo las
cifras: NO expone el retiro sugerido, la rentabilidad mínima, el veredicto ni las señales, que
son criterios personales del dueño de la plataforma y no recomendaciones para los clientes.
Solo lectura.
"""
import datetime

from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from Tiendas.agente_rentabilidad import SEMANAS_SERIE, rentabilidad_ruta
from Tiendas.fecha_operativa import fecha_operativa, nombre_zona_horaria
from Tiendas.models import Tienda
from Tiendas.permissions import requiere_administrador_tienda

CAMPOS_PERIODO = ('cobrado', 'interes_cobrado', 'capital_recuperado', 'gastos_operacion', 'gastos_extraordinarios',
                  'ajustes_caja_como_gasto', 'perdidas_declaradas', 'utilidad_operativa', 'utilidad_neta',
                  'retiros', 'aportes', 'prestado_nuevo', 'creditos_nuevos', 'renovaciones', 'flujo_caja',
                  'margen_pct', 'retiros_pct_de_la_utilidad')
CAMPOS_SERIE = ('hasta', 'interes_cobrado', 'gastos_operacion', 'gastos_extraordinarios', 'utilidad_operativa')


def _periodo(datos):
    return {campo: datos.get(campo) for campo in CAMPOS_PERIODO}


def construir_reporte(tienda, hasta, hoy):
    r = rentabilidad_ruta(tienda, hasta, None)
    return {
        'version': 1,
        'contexto': {'tiendaId': tienda.id, 'hasta': hasta.isoformat(), 'hoy': hoy.isoformat(),
                     'desde': (hasta - datetime.timedelta(weeks=SEMANAS_SERIE) + datetime.timedelta(days=1)).isoformat(),
                     'semanas': SEMANAS_SERIE, 'zonaHoraria': nombre_zona_horaria(tienda)},
        'ultimas_4_semanas': _periodo(r['ultimas_4_semanas']),
        'cuatro_semanas_anteriores': _periodo(r['cuatro_semanas_anteriores']),
        'serie': [{campo: s.get(campo) for campo in CAMPOS_SERIE} for s in r['serie']],
        'capital': dict(r['capital']),
        'rentabilidad': {'mensual_pct': r['rentabilidad']['mensual_pct'],
                         'neta_mensual_pct': r['rentabilidad']['neta_mensual_pct']},
        'riesgo': {'capital_en_riesgo': r['riesgo']['capital_en_riesgo'],
                   'capital_en_posible_perdida': r['riesgo']['capital_en_posible_perdida'],
                   'creditos_en_posible_perdida': r['riesgo']['creditos_en_posible_perdida']},
        'gastos_extraordinarios': r['gastos_extraordinarios'],
        'ajustes_caja_como_gasto': r['ajustes_caja_como_gasto'],
        'gastos_operacion_por_tipo': r['gastos_operacion_por_tipo'],
    }


@api_view(['GET'])
@requiere_administrador_tienda
def reporte_rentabilidad(request, fecha, tienda_id=None):
    try:
        hasta = datetime.datetime.strptime(fecha, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return Response({'message': 'Fecha inválida. Use el formato YYYY-MM-DD.'}, status=status.HTTP_400_BAD_REQUEST)
    tienda = Tienda.objects.filter(id=tienda_id).first()
    if not tienda:
        return Response({'message': 'No se encontró la ruta.'}, status=status.HTTP_404_NOT_FOUND)
    hoy = fecha_operativa(tienda)
    if hasta > hoy:
        return Response({'message': 'La fecha no puede ser posterior a hoy.'}, status=status.HTTP_400_BAD_REQUEST)
    return Response(construir_reporte(tienda, hasta, hoy))
