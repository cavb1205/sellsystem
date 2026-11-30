"""Listas de créditos y posibles créditos dobles para el asistente del administrador (Jarvis).

Responden en una sola consulta lo que antes costaba una llamada por cliente:

- ``GET /tiendas/agente/clientes/``: créditos activos con filtros (sin primer abono, días sin
  abonar, vencido o vigente, plazo, saldo mínimo, orden). Totales por ruta completos aunque la
  lista venga recortada.
- ``GET /tiendas/agente/duplicados/``: grupos de créditos activos que parecen de la misma persona.

Misma autenticación, alcance y garantía de solo lectura que ``Tiendas/agente_api.py``. Estado al
momento de la consulta (hoy de cada ruta, con la jornada abierta). Datos mínimos: nombre, ruta,
montos y fechas. Documento y teléfono solo se comparan por dentro, siempre entre rutas del
alcance, y nunca salen en la respuesta.
"""
import re
import unicodedata
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from django.db.models import Max, Q
from rest_framework import status
from rest_framework.response import Response

from Tiendas.agente_api import _alcance, _filtrar_rutas, _n, dias_sin_abono_sin_domingos, endpoint_agente
from Tiendas.agente_informe import _activos_al, _cliente, _con_saldo_al
from Tiendas.fecha_operativa import fecha_operativa
from Ventas.riesgo import INTERVALOS_COBRO

LIMITE_FILAS = 100
LIMITE_GRUPOS = 50
SI = ('1', 'true', 'si', 'sí')
ORDENES = {  # lista blanca: clave de orden de cada fila
    'saldo': lambda f: (-(f['saldo'] or 0), f['cliente']),
    'dias': lambda f: (-f['dias_sin_abonar'], -(f['saldo'] or 0)),
    'fecha': lambda f: (f['fecha_venta'] or '', f['cliente']),
    'nombre': lambda f: (f['cliente'].lower(), f['ruta']),
}
# Un documento, teléfono o nombre repetido en más créditos que esto es un valor de relleno
# (o el teléfono del cobrador), no una persona: no arma grupo.
MAX_POR_CLAVE = 4

INTERPRETACION_CLIENTES = (
    'Créditos activos al momento de la consulta. dias_sin_abonar = días completos desde el último abono '
    'real (sin renovaciones ni visitas) o desde la venta, sin contar domingos y sin contar hoy. '
    'sin_primer_abono excluye los créditos creados hoy. por_ruta trae el total de cada ruta aunque la lista '
    'venga recortada (recortado=true). Los importes de cada ruta están en su propia moneda y escala '
    '(TyA Calama registra en miles): nunca se suman ni se comparan entre rutas.')
INTERPRETACION_DUPLICADOS = (
    'Grupos de créditos activos que parecen de la misma persona, solo entre tus rutas. motivos: mismo_cliente '
    '(el mismo cliente con 2+ créditos activos; no cuenta el original de una renovación), mismo_documento o '
    'mismo_telefono (registrados como clientes distintos, casi siempre en otra ruta) y mismo_nombre (nombre '
    'completo igual en otra ruta). confianza: alta, media o baja según el motivo más fuerte del grupo; un grupo une '
    'créditos en cadena, así que vinculos dice qué une a cada par (un crédito unido solo por nombre es evidencia '
    'baja aunque el grupo sea alta). Son señales para '
    'revisar, no pruebas. Documento y teléfono no se muestran.')


class ParametroInvalido(ValueError):
    pass


def _entero(params, nombre):
    valor = (params.get(nombre) or '').strip()
    if not valor:
        return None
    if not valor.isdecimal() or not valor.isascii():
        raise ParametroInvalido(f'{nombre} debe ser un número entero.')
    return int(valor)


def _decimal(params, nombre):
    valor = (params.get(nombre) or '').strip()
    if not valor:
        return None
    try:
        numero = Decimal(valor)
    except InvalidOperation:
        raise ParametroInvalido(f'{nombre} debe ser un número.')
    if not numero.is_finite() or numero < 0:
        raise ParametroInvalido(f'{nombre} debe ser un número positivo.')
    return numero


def _opcion(params, nombre, opciones):
    valor = (params.get(nombre) or '').strip()
    if valor and valor not in opciones:
        raise ParametroInvalido(f'{nombre} debe ser uno de: {", ".join(opciones)}.')
    return valor or None


def _activos(tienda):
    """Créditos activos hoy (misma definición que el resto del agente), con su último abono real."""
    hoy = fecha_operativa(tienda)
    reales = Q(recaudo__valor_recaudo__gt=0, recaudo__es_renovacion=False, recaudo__fecha_recaudo__lte=hoy)
    ventas = _activos_al(tienda, hoy).annotate(ultimo=Max('recaudo__fecha_recaudo', filter=reales)) \
        .select_related('cliente')
    return hoy, list(_con_saldo_al(ventas))


def _fila(v, tienda, hoy):
    vencido = bool(v.fecha_vencimiento and v.fecha_vencimiento < hoy)
    return {
        'cliente': _cliente(v), 'ruta': tienda.nombre, 'venta_id': v.id, 'plazo': v.plazo,
        'fecha_venta': v.fecha_venta.isoformat() if v.fecha_venta else None,
        'valor_venta': _n(v.valor_venta), 'saldo': _n(v.saldo_actual),
        'ultimo_abono': v.ultimo.isoformat() if v.ultimo else None,
        'dias_sin_abonar': dias_sin_abono_sin_domingos(v.ultimo or v.fecha_venta, hoy),
        'sin_primer_abono': v.ultimo is None, 'vencido': vencido,
        'dias_pasado_el_plazo': (hoy - v.fecha_vencimiento).days if vencido else None,
    }


@endpoint_agente
def clientes(request):
    """Créditos activos con filtros, en una sola consulta por ruta."""
    p = request.query_params
    try:
        sin_primer_abono = (p.get('sin_primer_abono') or '').strip().lower() in SI
        dias_min = _entero(p, 'dias_min')
        estado = _opcion(p, 'estado', ('vencido', 'vigente'))
        plazo = _opcion(p, 'plazo', tuple(INTERVALOS_COBRO))
        saldo_min = _decimal(p, 'saldo_min')
        orden = _opcion(p, 'orden', tuple(ORDENES)) or ('dias' if dias_min is not None else 'saldo')
    except ParametroInvalido as e:
        return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    filas, por_ruta = [], []
    for tienda in _filtrar_rutas(request):
        hoy, ventas = _activos(tienda)
        de_la_ruta = []
        for v in ventas:
            if plazo and v.plazo != plazo:
                continue
            if saldo_min is not None and v.saldo_actual < saldo_min:
                continue
            if sin_primer_abono and (v.ultimo is not None or v.fecha_venta >= hoy):
                continue
            f = _fila(v, tienda, hoy)
            if dias_min is not None and f['dias_sin_abonar'] < dias_min:
                continue
            if estado and f['vencido'] != (estado == 'vencido'):
                continue
            de_la_ruta.append(f)
        if de_la_ruta:
            por_ruta.append({'ruta': tienda.nombre, 'creditos': len(de_la_ruta),
                             'saldo': _n(sum((Decimal(str(f['saldo'] or 0)) for f in de_la_ruta), Decimal('0')))})
        filas.extend(de_la_ruta)
    filas.sort(key=ORDENES[orden])
    return Response({
        'interpretacion': INTERPRETACION_CLIENTES,
        'filtros': {'sin_primer_abono': sin_primer_abono, 'dias_min': dias_min, 'estado': estado, 'plazo': plazo,
                    'saldo_min': _n(saldo_min) if saldo_min is not None else None, 'orden': orden},
        'total': len(filas), 'recortado': len(filas) > LIMITE_FILAS, 'por_ruta': por_ruta,
        'creditos': filas[:LIMITE_FILAS],
    })


# Duplicados --------------------------------------------------------------------

def _sin_tildes(texto):
    texto = unicodedata.normalize('NFKD', texto or '')
    return ''.join(c for c in texto if not unicodedata.combining(c))


def _es_relleno(digitos):
    """Valores que la gente escribe cuando no tiene el dato: 0000…, 1111…, 123456…, 987654…"""
    return (len(set(digitos)) <= 1 or digitos in '01234567890123456789' or digitos in '98765432109876543210')


def _documento(valor):
    doc = re.sub(r'[^0-9A-Za-z]', '', valor or '').upper()
    digitos = re.sub(r'\D', '', doc)
    if len(doc) < 6 or len(digitos) < 6 or _es_relleno(digitos):
        return None
    return doc


def _telefono(valor):
    digitos = re.sub(r'\D', '', valor or '')
    if len(digitos) < 8 or _es_relleno(digitos[-8:]):
        return None
    return digitos[-8:]  # tolera el prefijo de país (+56 9…, +57 3…)


def _nombre(cliente):
    texto = ' '.join(_sin_tildes(f'{cliente.nombres} {cliente.apellidos}').lower().split())
    return texto if len(texto.split()) >= 2 else None  # un solo nombre no identifica a nadie


class _Grupos:
    """Unión de conjuntos sobre los créditos, con los motivos de cada unión."""

    def __init__(self):
        self.padre = {}

    def raiz(self, x):
        self.padre.setdefault(x, x)
        while self.padre[x] != x:
            self.padre[x] = self.padre[self.padre[x]]
            x = self.padre[x]
        return x

    def unir(self, a, b):
        self.padre[self.raiz(a)] = self.raiz(b)


@endpoint_agente
def duplicados(request):
    """Créditos activos que parecen de la misma persona, entre las rutas del alcance."""
    # ``ruta`` solo elige qué grupos mostrar (los que tocan esa ruta); la comparación es con todo el alcance.
    rutas_pedidas = set(_filtrar_rutas(request).values_list('id', flat=True)) \
        if (request.query_params.get('ruta') or '').strip() else None
    creditos = {}  # venta_id -> (venta, tienda, hoy)
    for tienda in _alcance():  # siempre todo el alcance: el doble puede estar en otra ruta
        hoy, ventas = _activos(tienda)
        for v in ventas:
            creditos[v.id] = (v, tienda, hoy)
    # El original de una renovación que sigue activo por desfase no es un crédito doble.
    renovados = {v.origen_renovacion_id for v, _, _ in creditos.values() if v.origen_renovacion_id}
    creditos = {i: c for i, c in creditos.items() if i not in renovados}

    claves = defaultdict(lambda: defaultdict(set))  # motivo -> valor -> {venta_id}
    for venta_id, (v, tienda, _) in creditos.items():
        c = v.cliente
        claves['mismo_cliente'][c.id].add(venta_id)
        if (doc := _documento(c.identificacion)):
            claves['mismo_documento'][doc].add(venta_id)
        for tel in {_telefono(c.telefono_principal), _telefono(c.telefono_opcional)} - {None}:
            claves['mismo_telefono'][tel].add(venta_id)
        if (nombre := _nombre(c)):
            claves['mismo_nombre'][nombre].add(venta_id)

    grupos, motivos = _Grupos(), defaultdict(set)
    for motivo, valores in claves.items():
        for ids in valores.values():
            # El tope de relleno no aplica a mismo_cliente: muchos créditos activos es la señal más fuerte.
            if len(ids) < 2 or (motivo != 'mismo_cliente' and len(ids) > MAX_POR_CLAVE):
                continue
            clientes_distintos = {creditos[i][0].cliente_id for i in ids}
            rutas_distintas = {creditos[i][1].id for i in ids}
            if motivo == 'mismo_cliente' and len(clientes_distintos) != 1:
                continue
            if motivo in ('mismo_documento', 'mismo_telefono') and len(clientes_distintos) < 2:
                continue  # el mismo cliente ya cuenta como mismo_cliente
            if motivo == 'mismo_nombre' and len(rutas_distintas) < 2:
                continue  # en la misma ruta, dos clientes con el mismo nombre suelen ser homónimos
            primero, *resto = sorted(ids)
            for otro in resto:
                grupos.unir(primero, otro)
            motivos[frozenset(ids)].add(motivo)

    por_raiz = defaultdict(set)
    for ids in motivos:
        for i in ids:
            por_raiz[grupos.raiz(i)].add(i)
    resultado = []
    for ids in por_raiz.values():
        vinculos = sorted(({'motivo': m, 'venta_ids': sorted(clave)} for clave, ms in motivos.items()
                           if clave & ids for m in ms), key=lambda x: (x['motivo'], x['venta_ids']))
        del_grupo = sorted({x['motivo'] for x in vinculos})
        filas = sorted((_fila(creditos[i][0], creditos[i][1], creditos[i][2]) for i in ids),
                       key=lambda f: (f['ruta'], f['fecha_venta'] or ''))
        rutas = sorted({f['ruta'] for f in filas})
        if rutas_pedidas is not None and not {creditos[i][1].id for i in ids} & rutas_pedidas:
            continue
        confianza = 'alta' if {'mismo_cliente', 'mismo_documento'} & set(del_grupo) else \
            'media' if 'mismo_telefono' in del_grupo else 'baja'
        resultado.append({'confianza': confianza, 'motivos': del_grupo, 'rutas': rutas,
                          'en_varias_rutas': len(rutas) > 1, 'vinculos': vinculos, 'creditos': filas})
    peso = {'alta': 0, 'media': 1, 'baja': 2}
    resultado.sort(key=lambda g: (peso[g['confianza']], -len(g['creditos']), g['creditos'][0]['cliente']))
    return Response({'interpretacion': INTERPRETACION_DUPLICADOS, 'total': len(resultado),
                     'recortado': len(resultado) > LIMITE_GRUPOS, 'grupos': resultado[:LIMITE_GRUPOS]})
