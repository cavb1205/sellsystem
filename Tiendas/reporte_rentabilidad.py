"""Reporte de rentabilidad de una ruta para la app (Reportes → Rentabilidad).

``GET /tiendas/reportes/rentabilidad/<fecha>/t/<tienda_id>/?semanas=8``: las 4 últimas semanas
que terminan en ``fecha`` (incluida) frente a las 4 anteriores, y una serie semanal de 8, 12 o 26
semanas con el capital en la calle al cierre de cada una (para ver si la ruta crece o se achica).

Reutiliza ``agente_rentabilidad.rentabilidad_ruta`` (el mismo cálculo del informe semanal de
Jarvis): interés cobrado con la regla de la app (capital primero), gastos de operación,
extraordinarios detectados, pérdidas declaradas, capital en cartera y caja. Devuelve solo las
cifras: NO expone el retiro sugerido, la rentabilidad mínima, el veredicto ni las señales, que
son criterios personales del dueño de la plataforma y no recomendaciones para los clientes.

``caja`` cuadra las últimas 4 semanas con la bitácora de caja (``MovimientoCaja``): caja al
inicio + entradas − salidas = caja al final, por el día en que el dinero se movió (puede diferir
un poco de ``flujo_caja``, que usa la fecha de cada registro). Incluye la caja ociosa: cuántos
días de cobro (sin domingos) hay en caja al final y en promedio al cierre de cada día.
Solo lectura.
"""
import datetime
from decimal import Decimal

from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from Tiendas.agente_api import DIA_SIN_COBRO
from Tiendas.agente_rentabilidad import SEMANAS_SERIE, _capital_expuesto, rentabilidad_ruta
from Tiendas.caja_por_fecha import CajaPorFecha, efecto
from Tiendas.fecha_operativa import fecha_operativa, nombre_zona_horaria, zona_horaria_tienda
from Tiendas.models import MovimientoCaja, Tienda
from Tiendas.permissions import requiere_administrador_tienda

CAMPOS_PERIODO = ('cobrado', 'interes_cobrado', 'capital_recuperado', 'gastos_operacion', 'gastos_extraordinarios',
                  'ajustes_caja_como_gasto', 'perdidas_declaradas', 'utilidad_operativa', 'utilidad_neta',
                  'retiros', 'aportes', 'prestado_nuevo', 'creditos_nuevos', 'renovaciones', 'flujo_caja',
                  'margen_pct', 'retiros_pct_de_la_utilidad')
CAMPOS_SERIE = ('hasta', 'interes_cobrado', 'gastos_operacion', 'gastos_extraordinarios', 'utilidad_operativa')


DIAS_CUADRE = 28
CERO = Decimal('0')
# tipo de la bitácora → línea del cuadre (las salidas se informan en positivo).
ENTRADAS = {'RECAUDO': 'cobrado', 'APORTE': 'aportes'}
SALIDAS = {'VENTA': 'prestado', 'GASTO': 'gastos', 'UTILIDAD': 'retiros'}


def _periodo(datos):
    return {campo: datos.get(campo) for campo in CAMPOS_PERIODO}


def _n(valor):
    return None if valor is None else float(Decimal(valor).quantize(Decimal('0.01')))


def _inicio_dia(tienda, fecha):
    return datetime.datetime.combine(fecha, datetime.time.min, tzinfo=zona_horaria_tienda(tienda))


def cuadre_caja(tienda, hasta):
    """Cuadre de caja y caja ociosa de los 28 días que terminan en ``hasta``.

    Cada cobro, préstamo, gasto, retiro y aporte cuenta en su FECHA, aunque se haya registrado
    días después (``caja_por_fecha``): la caja al cierre de un día es la caja actual menos lo que
    tiene fecha posterior. ``cuadra`` indica que la caja de la ruta coincide con su bitácora.
    """
    desde = hasta - datetime.timedelta(days=DIAS_CUADRE - 1)
    salida = {'desde': desde.isoformat(), 'hasta': hasta.isoformat()}
    caja = CajaPorFecha(tienda, desde - datetime.timedelta(days=1))
    if caja.sin_historial or caja.historial_desde > hasta:
        return {**salida, 'sin_historial': True}
    historial_desde = caja.historial_desde
    primer_dia = max(desde, historial_desde)
    inicial = caja.al_cierre(primer_dia - datetime.timedelta(days=1))
    final = caja.al_cierre(hasta)
    lineas = caja.lineas(primer_dia, hasta)
    # Correcciones y reversas hechas en el período (ya incluidas en los importes vigentes).
    correcciones = MovimientoCaja.objects.filter(
        tienda=tienda, creado_en__gte=_inicio_dia(tienda, primer_dia),
        creado_en__lt=_inicio_dia(tienda, hasta + datetime.timedelta(days=1))).exclude(accion='CREACION') \
        .exclude(accion='AJUSTE').values_list('delta', flat=True)
    correcciones = list(correcciones)
    # Caja al cierre de cada día; días de cobro sin domingos.
    cierres, saldo, dia = [], inicial, primer_dia
    while dia <= hasta:
        saldo += efecto(caja.por_dia.get(dia, {}))
        cierres.append(saldo)
        dia += datetime.timedelta(days=1)
    dias_cobro = sum(1 for k in range((hasta - primer_dia).days + 1)
                     if (primer_dia + datetime.timedelta(days=k)).weekday() != DIA_SIN_COBRO)
    cobrado = lineas.get('cobrado', CERO)
    cobro_diario = cobrado / dias_cobro if dias_cobro and cobrado > 0 else None
    promedio = sum(cierres, CERO) / len(cierres) if cierres else None
    dias_en_caja = lambda valor: (float((Decimal(valor) / cobro_diario).quantize(Decimal('0.1')))
                                  if cobro_diario and valor is not None else None)
    caja_ruta = Decimal(str(tienda.caja_inicial or 0))
    salida.update({
        'sin_historial': False,
        'historial_desde': historial_desde.isoformat(), 'parcial': historial_desde > desde,
        'inicial': _n(inicial), 'final': _n(final),
        'entradas': {c: _n(lineas.get(c, CERO)) for c in ENTRADAS.values()},
        'salidas': {c: _n(lineas.get(c, CERO)) for c in SALIDAS.values()},
        'ajustes': _n(lineas.get('ajustes', CERO)), 'variacion': _n(final - inicial),
        'correcciones': {'movimientos': len(correcciones), 'neto': _n(sum(correcciones, CERO))},
        'diferencia': _n(caja_ruta - caja.actual), 'cuadra': caja_ruta == caja.actual,
        'ociosa': {'dias_de_cobro': dias_cobro, 'cobro_diario_promedio': _n(cobro_diario),
                   'caja_promedio_al_cierre': _n(promedio),
                   'dias_de_cobro_en_caja_al_final': dias_en_caja(final),
                   'dias_de_cobro_en_caja_promedio': dias_en_caja(promedio)},
    })
    return salida


OPCIONES_SEMANAS = (8, 12, 26)


def _serie(tienda, hasta, r, semanas):
    """Semanas de la serie (la primera termina en ``hasta``) con el capital en la calle al cierre.

    Más de 8 semanas se arman con ventanas consecutivas de 8 del mismo cálculo (rentabilidad_ruta).
    """
    filas = list(r['serie'])
    k = 1
    while len(filas) < semanas:
        filas += rentabilidad_ruta(tienda, hasta - datetime.timedelta(weeks=SEMANAS_SERIE * k), None)['serie']
        k += 1
    salida = []
    for s in filas[:semanas]:
        fila = {campo: s.get(campo) for campo in CAMPOS_SERIE}
        fecha = datetime.date.fromisoformat(s['hasta'])
        fila['capital_en_cartera'] = _n(_capital_expuesto(tienda, fecha))
        salida.append(fila)
    return salida


def construir_reporte(tienda, hasta, hoy, semanas=SEMANAS_SERIE):
    r = rentabilidad_ruta(tienda, hasta, None)
    return {
        'version': 1,
        'contexto': {'tiendaId': tienda.id, 'hasta': hasta.isoformat(), 'hoy': hoy.isoformat(),
                     'desde': (hasta - datetime.timedelta(weeks=semanas) + datetime.timedelta(days=1)).isoformat(),
                     'semanas': semanas, 'zonaHoraria': nombre_zona_horaria(tienda)},
        'ultimas_4_semanas': _periodo(r['ultimas_4_semanas']),
        'cuatro_semanas_anteriores': _periodo(r['cuatro_semanas_anteriores']),
        'serie': _serie(tienda, hasta, r, semanas),
        'capital': dict(r['capital']),
        'rentabilidad': {'mensual_pct': r['rentabilidad']['mensual_pct'],
                         'neta_mensual_pct': r['rentabilidad']['neta_mensual_pct']},
        'riesgo': {'capital_en_riesgo': r['riesgo']['capital_en_riesgo'],
                   'capital_en_posible_perdida': r['riesgo']['capital_en_posible_perdida'],
                   'creditos_en_posible_perdida': r['riesgo']['creditos_en_posible_perdida']},
        'gastos_extraordinarios': r['gastos_extraordinarios'],
        'ajustes_caja_como_gasto': r['ajustes_caja_como_gasto'],
        'gastos_operacion_por_tipo': r['gastos_operacion_por_tipo'],
        'caja': cuadre_caja(tienda, hasta),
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
    texto = (request.query_params.get('semanas') or str(SEMANAS_SERIE)).strip()
    if not texto.isdecimal() or not texto.isascii() or int(texto) not in OPCIONES_SEMANAS:
        return Response({'message': 'semanas debe ser 8, 12 o 26.'}, status=status.HTTP_400_BAD_REQUEST)
    return Response(construir_reporte(tienda, hasta, hoy, int(texto)))
