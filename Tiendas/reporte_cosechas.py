"""Resultado por mes de origen (cosechas) de una ruta (Reportes → Cosechas).

``GET /tiendas/reportes/cosechas/t/<tienda_id>/?meses=12``: agrupa los créditos por el mes de
su ``fecha_venta`` (el mes actual y los ``meses`` − 1 anteriores) y muestra, a hoy, qué pasó
con el capital de cada cosecha:

- recuperado: cobros reales (sin el recaudo de renovación) aplicados primero al capital, igual
  que el reporte de Utilidad; lo que pasa del capital es interés cobrado (tope: el pactado).
- renovado: capital aún no recuperado cuando el crédito se cerró por renovación. Ese saldo
  sigue vivo en un crédito nuevo, de la cosecha del mes en que se renovó.
- perdido: capital no recuperado de los créditos declarados en pérdida.
- otros cerrados: capital no recuperado de créditos marcados pagados sin renovación (descuentos).
- pendiente: capital por recuperar de los créditos activos, separado con la clasificación única de
  la app (``Tiendas/clasificacion_cartera.py``, igual que el dashboard, Cartera y Evolución de la
  mora): al día, van atrasados, dejaron de pagar y fecha final pasada.

Resultado = interés cobrado − capital perdido − otros cerrados. Cada cosecha se reporta
separada en nuevos (dinero que salió de caja) y renovaciones (saldo refinanciado, que incluye
interés no cobrado del crédito anterior). Solo lectura.
"""
import datetime
from decimal import Decimal

from django.db.models import Q, Sum
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from Tiendas.agente_informe import ESTADOS_ACTIVOS
from Tiendas.clasificacion_cartera import clasificar_cartera
from Tiendas.fecha_operativa import fecha_operativa, nombre_zona_horaria
from Tiendas.models import Tienda
from Tiendas.permissions import requiere_administrador_tienda
from Ventas.models import Venta

MESES_DEFECTO = 12
MESES_MIN, MESES_MAX = 3, 24
CERO = Decimal('0')
GRUPOS = ('nuevos', 'renovaciones', 'total')
CAPITAL = ('capital', 'capital_recuperado', 'capital_renovado', 'capital_perdido', 'capital_otros_cerrados',
           'capital_al_dia', 'capital_atrasado', 'capital_dejo_de_pagar', 'capital_vencido')
DINERO = CAPITAL + ('interes_pactado', 'cobrado', 'interes_cobrado', 'saldo_activo')
CONTEOS = ('creditos', 'pagados', 'renovados', 'perdidos', 'activos')


def _dinero(valor):
    return str(Decimal(valor or 0).quantize(Decimal('0.01')))


def _pct(parte, total):
    return float((Decimal(parte) / Decimal(total) * 100).quantize(Decimal('0.1'))) if total else None


def _mes(fecha, atras):
    """Primer día del mes ``atras`` meses antes del de ``fecha``."""
    indice = fecha.year * 12 + fecha.month - 1 - atras
    return datetime.date(indice // 12, indice % 12 + 1, 1)


def _es_renovacion(venta):
    return venta.tipo_origen == 'Renovacion' or venta.origen_renovacion_id is not None


def _vacio():
    return {**{c: CERO for c in DINERO}, **{c: 0 for c in CONTEOS}}


def _sumar_credito(grupo, venta, clasificacion):
    capital = Decimal(venta.valor_venta or 0)
    interes = capital * Decimal(venta.interes or 0) / Decimal(100)
    cobrado = Decimal(venta._cobrado or 0)
    recuperado = min(max(cobrado, CERO), capital)
    interes_cobrado = min(max(cobrado - capital, CERO), interes)
    pendiente = capital - recuperado
    grupo['creditos'] += 1
    grupo['capital'] += capital
    grupo['interes_pactado'] += interes
    grupo['cobrado'] += cobrado
    grupo['capital_recuperado'] += recuperado
    grupo['interes_cobrado'] += interes_cobrado
    if venta.estado_venta == 'Perdida':
        grupo['perdidos'] += 1
        grupo['capital_perdido'] += pendiente
    elif venta._renovado:
        grupo['renovados'] += 1
        grupo['capital_renovado'] += pendiente
    elif venta.estado_venta in ESTADOS_ACTIVOS and Decimal(venta.saldo_actual or 0) > 0:
        grupo['activos'] += 1
        grupo['saldo_activo'] += Decimal(venta.saldo_actual)
        grupo[f"capital_{clasificacion.get(venta.id, 'al_dia')}"] += pendiente
    else:
        grupo['pagados'] += 1
        grupo['capital_otros_cerrados'] += pendiente


def _cerrar(grupo):
    capital = grupo['capital']
    # Con atraso = todo lo pendiente que no va al día (atrasados + dejaron de pagar + fecha final pasada).
    riesgo = grupo['capital_atrasado'] + grupo['capital_dejo_de_pagar'] + grupo['capital_vencido']
    pendiente = riesgo + grupo['capital_al_dia']
    resultado = grupo['interes_cobrado'] - grupo['capital_perdido'] - grupo['capital_otros_cerrados']
    salida = {c: grupo[c] for c in CONTEOS}
    salida.update({c: _dinero(grupo[c]) for c in DINERO})
    salida.update({
        'capital_pendiente': _dinero(pendiente),
        'resultado': _dinero(resultado),
        'pct': {
            'recuperado': _pct(grupo['capital_recuperado'], capital),
            'renovado': _pct(grupo['capital_renovado'], capital),
            'perdido': _pct(grupo['capital_perdido'] + grupo['capital_otros_cerrados'], capital),
            'pendiente': _pct(pendiente, capital),
            'con_atraso': _pct(riesgo, capital),
            'interes_cobrado': _pct(grupo['interes_cobrado'], grupo['interes_pactado']),
            'resultado': _pct(resultado, capital),
        },
    })
    return salida


def calcular_cosechas(tienda, hoy, meses):
    """Cosechas del mes de ``hoy`` y los ``meses`` − 1 anteriores, de la más reciente a la más antigua."""
    desde = _mes(hoy, meses - 1)
    reales = Q(recaudo__es_renovacion=False, recaudo__fecha_recaudo__lte=hoy)
    ventas = (Venta.objects.filter(tienda=tienda, fecha_venta__gte=desde, fecha_venta__lte=hoy)
              .annotate(_cobrado=Sum('recaudo__valor_recaudo', filter=reales),
                        _renovado=Sum('recaudo__valor_recaudo', filter=Q(recaudo__es_renovacion=True)))
              .only('id', 'fecha_venta', 'valor_venta', 'interes', 'estado_venta', 'saldo_actual',
                    'tipo_origen', 'origen_renovacion_id'))
    ventas = list(ventas)
    clasificacion = {}
    if any(v.estado_venta in ESTADOS_ACTIVOS for v in ventas):
        clasificacion = {f['venta_id']: f['grupo'] for f in clasificar_cartera(tienda, hoy)}
    acumulado = {_mes(hoy, k): {g: _vacio() for g in GRUPOS} for k in range(meses)}
    for v in ventas:
        grupos = acumulado[v.fecha_venta.replace(day=1)]
        for g in ('renovaciones' if _es_renovacion(v) else 'nuevos', 'total'):
            _sumar_credito(grupos[g], v, clasificacion)
    return [{'mes': mes.strftime('%Y-%m'), 'en_curso': k == 0,
             **{g: _cerrar(grupos[g]) for g in GRUPOS}}
            for k, (mes, grupos) in enumerate(acumulado.items())]


@api_view(['GET'])
@requiere_administrador_tienda
def reporte_cosechas(request, tienda_id=None):
    texto = (request.query_params.get('meses') or str(MESES_DEFECTO)).strip()
    if not texto.isdecimal() or not texto.isascii() or not MESES_MIN <= int(texto) <= MESES_MAX:
        return Response({'message': f'meses debe ser un número entre {MESES_MIN} y {MESES_MAX}.'},
                        status=status.HTTP_400_BAD_REQUEST)
    meses = int(texto)
    tienda = Tienda.objects.filter(id=tienda_id).first()
    if not tienda:
        return Response({'message': 'No se encontró la ruta.'}, status=status.HTTP_404_NOT_FOUND)
    hoy = fecha_operativa(tienda)
    return Response({
        'version': 2,
        'contexto': {'tiendaId': tienda.id, 'hoy': hoy.isoformat(), 'meses': meses,
                     'zonaHoraria': nombre_zona_horaria(tienda)},
        'cosechas': calcular_cosechas(tienda, hoy, meses),
    })
