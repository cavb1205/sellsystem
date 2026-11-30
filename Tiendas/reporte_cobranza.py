"""Reporte de cobranza: cuotas que había que cobrar contra lo cobrado, día por día.

``GET /tiendas/reportes/cobranza/<inicio>/<fin>/t/<tienda_id>/``

Reglas (pedido de Camilo, 2026-11-30):

- El domingo (``DIA_SIN_COBRO``) no tiene cuota. Si el cliente paga ese día, el pago
  queda como adelanto y cubre sus cuotas siguientes.
- Cumplimiento = solo créditos al día (sin pasar su fecha final). Los vencidos se
  informan aparte: siguen con cuota diaria mientras tengan saldo y, mezclados,
  esconderían el desempeño de la cartera vigente.
- Día por día, cada cliente usa primero lo que tiene a favor (adelantos o pagos de
  más desde ``DIAS_PREVIOS`` antes del período). En el total del período se compara lo
  que pagó cada cliente con sus cuotas del período, así que ponerse al día también
  cuenta.

Las cuotas de cada día salen de ``Ventas.cobranza_dia.cuotas_del_dia`` (misma base que
Liquidar), que reconstruye el saldo al inicio del día y excluye créditos en pérdida.
No usa ni modifica ``reporte_rutas.cumplimiento_dia`` (informe de Telegram y Jarvis).
Solo lectura.
"""
import datetime
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Count, Sum
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from Recaudos.models import Recaudo
from Tiendas.agente_api import DIA_SIN_COBRO
from Tiendas.fecha_operativa import fecha_operativa, nombre_zona_horaria
from Tiendas.models import Tienda
from Tiendas.permissions import requiere_administrador_tienda
from Ventas.cobranza_dia import cuotas_del_dia

MAX_DIAS = 31
DIAS_PREVIOS = 7   # para conocer adelantos (p. ej. un pago del domingo anterior al período)
CERO = Decimal('0')


def _dinero(valor):
    return str(Decimal(valor or 0).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def _pct(cubierto, esperado):
    if not esperado:
        return None
    return float((Decimal(cubierto) / Decimal(esperado) * 100).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP))


def _fecha(valor):
    return datetime.datetime.strptime(valor, '%Y-%m-%d').date()


def _vencido(fecha_vencimiento, dia):
    return bool(fecha_vencimiento and fecha_vencimiento < dia)


def _dia_vacio(dia, hoy):
    return {'fecha': dia, 'en_curso': dia == hoy, 'sin_cobro': dia.weekday() == DIA_SIN_COBRO,
            'esperado': CERO, 'cobrado_de_cuotas': CERO, 'recaudo': CERO,
            'programados': 0, 'con_pago': 0, 'adelantados': 0, 'sin_pago': 0, 'no_visitados': 0,
            'vencidos': {'programados': 0, 'con_pago': 0, 'sin_pago': 0, 'no_visitados': 0, 'cobrado': CERO}}


def calcular_cobranza(tienda, desde, hasta, hoy=None, con_detalle=False):
    hoy = hoy or fecha_operativa(tienda)
    inicio_calculo = desde - timedelta(days=DIAS_PREVIOS)

    # Pagos por crédito y día (una consulta). Las visitas sin pago son registros de valor ≤ 0.
    registros = defaultdict(dict)                  # fecha -> {venta_id: registro}
    recaudo_dia = defaultdict(lambda: CERO)
    for r in (Recaudo.objects.filter(tienda=tienda, fecha_recaudo__gte=inicio_calculo, fecha_recaudo__lte=hasta,
                                     es_renovacion=False)
              .values('venta_id', 'fecha_recaudo', 'venta__fecha_vencimiento')
              .annotate(total=Sum('valor_recaudo'), registros=Count('id'))):
        registros[r['fecha_recaudo']][r['venta_id']] = r
        recaudo_dia[r['fecha_recaudo']] += r['total'] or CERO

    a_favor = defaultdict(lambda: CERO)            # adelantos y pagos de más de cada crédito
    a_favor_al_inicio = {}
    cuotas_periodo = defaultdict(lambda: CERO)     # cuotas vigentes del período, por crédito
    pagos_periodo = defaultdict(lambda: CERO)      # pagos mientras estaba vigente, por crédito
    dias, detalle = [], None
    dia = inicio_calculo
    while dia <= hasta:
        en_periodo = dia >= desde
        if dia == desde:
            a_favor_al_inicio = dict(a_favor)
        fila = _dia_vacio(dia, hoy)
        fila['recaudo'] = recaudo_dia[dia]
        cuotas = [] if fila['sin_cobro'] else [(v, c) for v, c in cuotas_del_dia(tienda, dia) if c > 0]
        con_cuota = {v.id for v, _ in cuotas}
        # Pagos de créditos sin cuota ese día (domingo, o aún sin cuota): quedan como adelanto.
        del_dia = registros.get(dia, {})
        for venta_id, r in del_dia.items():
            if venta_id in con_cuota:
                continue
            abono = max(CERO, r['total'] or CERO)
            if _vencido(r['venta__fecha_vencimiento'], dia):
                if en_periodo:
                    fila['vencidos']['cobrado'] += abono
            else:
                a_favor[venta_id] += abono
                if en_periodo:
                    pagos_periodo[venta_id] += abono
        clientes = []
        for venta, cuota in cuotas:
            r = del_dia.get(venta.id)
            abono = max(CERO, (r['total'] or CERO)) if r else CERO
            if _vencido(venta.fecha_vencimiento, dia):
                estado = 'sin_registro' if r is None else 'con_abono' if abono > 0 else 'sin_abono'
                cubierto = min(cuota, abono)
                if en_periodo:
                    v = fila['vencidos']
                    v['programados'] += 1
                    v['cobrado'] += abono
                    v[{'sin_registro': 'no_visitados', 'con_abono': 'con_pago', 'sin_abono': 'sin_pago'}[estado]] += 1
                vencido = True
            else:
                disponible = abono + a_favor[venta.id]
                cubierto = min(cuota, disponible)
                a_favor[venta.id] = disponible - cubierto
                if r is not None and abono > 0:
                    estado = 'con_abono'
                elif cubierto >= cuota:
                    estado = 'adelantado'
                else:
                    estado = 'sin_registro' if r is None else 'sin_abono'
                if en_periodo:
                    fila['esperado'] += cuota
                    fila['cobrado_de_cuotas'] += cubierto
                    fila['programados'] += 1
                    fila[{'sin_registro': 'no_visitados', 'con_abono': 'con_pago', 'sin_abono': 'sin_pago',
                          'adelantado': 'adelantados'}[estado]] += 1
                    cuotas_periodo[venta.id] += cuota
                    pagos_periodo[venta.id] += abono
                vencido = False
            if con_detalle and en_periodo:
                clientes.append({'venta_id': venta.id, 'cliente_id': venta.cliente_id,
                                 'cliente': f'{venta.cliente.nombres} {venta.cliente.apellidos}'.strip(),
                                 'cuota': _dinero(cuota), 'abonado': _dinero(abono),
                                 'pendiente': _dinero(cuota - cubierto), 'estado': estado, 'vencido': vencido})
        if en_periodo:
            dias.append(fila)
            if con_detalle:
                detalle = clientes
        dia += timedelta(days=1)

    # Total del período: por crédito, lo pagado (más lo que tenía a favor) contra sus cuotas.
    esperado = sum(cuotas_periodo.values(), CERO)
    cobrado = sum((min(c, a_favor_al_inicio.get(v, CERO) + pagos_periodo[v]) for v, c in cuotas_periodo.items()), CERO)
    suma = lambda campo: sum(d[campo] for d in dias)
    totales = {
        'esperado': esperado, 'cobrado_de_cuotas': cobrado, 'recaudo': sum((d['recaudo'] for d in dias), CERO),
        'programados': suma('programados'), 'con_pago': suma('con_pago'), 'adelantados': suma('adelantados'),
        'sin_pago': suma('sin_pago'), 'no_visitados': suma('no_visitados'),
        'creditos_con_cuota': len(cuotas_periodo),
        'vencidos': {k: (sum((d['vencidos'][k] for d in dias), CERO) if k == 'cobrado' else sum(d['vencidos'][k] for d in dias))
                     for k in ('programados', 'con_pago', 'sin_pago', 'no_visitados', 'cobrado')},
    }
    return list(reversed(dias)), totales, detalle


def _serializar(fila):
    salida = {k: v for k, v in fila.items() if k not in ('vencidos',)}
    for campo in ('esperado', 'cobrado_de_cuotas', 'recaudo'):
        salida[campo] = _dinero(fila[campo])
    salida['pendiente'] = _dinero(fila['esperado'] - fila['cobrado_de_cuotas'])
    salida['cumplimiento_pct'] = _pct(fila['cobrado_de_cuotas'], fila['esperado'])
    salida['vencidos'] = {**fila['vencidos'], 'cobrado': _dinero(fila['vencidos']['cobrado'])}
    if 'fecha' in salida:
        salida['fecha'] = fila['fecha'].isoformat()
    return salida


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

    dias, totales, detalle = calcular_cobranza(tienda, desde, hasta, hoy, con_detalle=desde == hasta)
    respuesta = {
        'version': 2,
        'contexto': {'tiendaId': tienda.id, 'inicio': desde.isoformat(), 'fin': hasta.isoformat(),
                     'hoy': hoy.isoformat(), 'zonaHoraria': nombre_zona_horaria(tienda),
                     'diaSinCobro': DIA_SIN_COBRO},
        'dias': [_serializar(d) for d in dias],
        'totales': _serializar(totales),
    }
    if detalle is not None:
        respuesta['creditos'] = detalle
    return Response(respuesta)
