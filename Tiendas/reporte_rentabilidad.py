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
    """Cuadre de caja y caja ociosa de los 28 días que terminan en ``hasta``, según la bitácora."""
    desde = hasta - datetime.timedelta(days=DIAS_CUADRE - 1)
    zona = zona_horaria_tienda(tienda)
    inicio, fin = _inicio_dia(tienda, desde), _inicio_dia(tienda, hasta + datetime.timedelta(days=1))
    base = MovimientoCaja.objects.filter(tienda=tienda)
    primero = base.filter(creado_en__lt=fin).order_by('creado_en', 'id').values_list('creado_en', flat=True).first()
    salida = {'desde': desde.isoformat(), 'hasta': hasta.isoformat(), 'sin_historial': primero is None}
    if primero is None:
        return salida
    historial_desde = primero.astimezone(zona).date()
    inicial = base.filter(creado_en__lt=inicio).order_by('-creado_en', '-id') \
        .values_list('saldo_posterior', flat=True).first()
    movimientos = list(base.filter(creado_en__gte=inicio, creado_en__lt=fin).order_by('creado_en', 'id')
                       .values_list('creado_en', 'tipo', 'accion', 'delta', 'saldo_anterior', 'saldo_posterior'))
    if inicial is None:  # la bitácora empezó dentro del período
        inicial = movimientos[0][4] if movimientos else CERO
    lineas = {c: CERO for c in (*ENTRADAS.values(), *SALIDAS.values(), 'ajustes')}
    correcciones, n_correcciones, cierre_por_dia = CERO, 0, {}
    for creado, tipo, accion, delta, _antes, despues in movimientos:
        if tipo in ENTRADAS:
            lineas[ENTRADAS[tipo]] += delta
        elif tipo in SALIDAS:
            lineas[SALIDAS[tipo]] -= delta
        else:
            lineas['ajustes'] += delta
        if accion != 'CREACION':
            correcciones += delta
            n_correcciones += 1
        cierre_por_dia[creado.astimezone(zona).date()] = despues
    final = movimientos[-1][5] if movimientos else inicial
    variacion = sum((m[3] for m in movimientos), CERO)
    # Caja al cierre de cada día desde que hay bitácora; días de cobro sin domingos.
    cierres, saldo, dia = [], inicial, max(desde, historial_desde)
    primer_dia = dia
    while dia <= hasta:
        saldo = cierre_por_dia.get(dia, saldo)
        cierres.append(saldo)
        dia += datetime.timedelta(days=1)
    dias_cobro = sum(1 for k in range((hasta - primer_dia).days + 1)
                     if (primer_dia + datetime.timedelta(days=k)).weekday() != DIA_SIN_COBRO)
    cobro_diario = lineas['cobrado'] / dias_cobro if dias_cobro and lineas['cobrado'] > 0 else None
    promedio = sum(cierres, CERO) / len(cierres) if cierres else None
    dias_en_caja = lambda caja: (float((Decimal(caja) / cobro_diario).quantize(Decimal('0.1')))
                                 if cobro_diario and caja is not None else None)
    salida.update({
        'historial_desde': historial_desde.isoformat(), 'parcial': historial_desde > desde,
        'inicial': _n(inicial), 'final': _n(final),
        'entradas': {c: _n(lineas[c]) for c in ENTRADAS.values()},
        'salidas': {c: _n(lineas[c]) for c in SALIDAS.values()},
        'ajustes': _n(lineas['ajustes']), 'variacion': _n(variacion),
        'correcciones': {'movimientos': n_correcciones, 'neto': _n(correcciones)},
        'diferencia': _n(final - inicial - variacion), 'cuadra': final - inicial - variacion == 0,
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
