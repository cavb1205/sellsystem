from decimal import Decimal, InvalidOperation
from datetime import date, datetime, timedelta
from uuid import uuid4
import Ventas

from rest_framework.decorators import api_view, permission_classes
from Tiendas.permission_suscripcion import IsAuthenticatedOperativo as IsAuthenticated
from rest_framework.response import Response
from rest_framework import status

from django.db import transaction
from django.db.models import Count, Max, Q, OuterRef, Subquery, Sum, Value, DateField
from django.utils import timezone

from Ventas.models import Venta, AjusteVentaAdministrativo
from Ventas.serializers import (
    VentaSerializer,
    VentaDetailSerializer,
    VentaListaSerializer,
    VentaReporteSerializer,
    VentaUpdateSerializer,
    VentaCorreccionAdministrativaSerializer,
)
from Tiendas.models import Tienda
from Recaudos.models import Recaudo
from Clientes.models import Cliente
from Tiendas.permissions import (
    requiere_acceso_tienda,
    usuario_puede_acceder_tienda,
    usuario_es_administrador_tienda,
    respuesta_sin_permiso,
)
from Tiendas.alertas_operativas import registrar_alerta_venta
from Tiendas.caja import registrar_movimiento_caja
from Clientes.views import _calcular_score
from Clientes.telegram_eventos import registrar_evento
from Ventas.riesgo import calcular_fecha_vencimiento, normalizar_plazo
from Tiendas.fecha_operativa import fecha_operativa
from Ventas.perdidas import declarar_perdida
from Ventas.calendario import calendario_venta
from Ventas.cobranza_dia import cuotas_del_dia
from Tiendas.orden_visita import ordenar_ventas_recorrido


def _anotar_ventas_lista(queryset, consulta=None, abonos_hasta=None):
    """Prepara ventas para listados sin consultas por cada fila."""
    if consulta is None:
        ruta = Tienda.objects.filter(pk__in=queryset.values('tienda_id')[:1]).first()
        consulta = fecha_operativa(ruta) if ruta else timezone.localdate()
    limite_abonos = abonos_hasta or consulta
    renovacion = Venta.objects.filter(
        origen_renovacion_id=OuterRef('pk'),
    ).order_by('id')
    return queryset.select_related('cliente', 'tienda').annotate(
        _fecha_calendario=Value(consulta, output_field=DateField()),
        _abonos_calendario=Sum('recaudo__valor_recaudo', filter=Q(recaudo__es_renovacion=False, recaudo__fecha_recaudo__lte=limite_abonos)),
        _gestiones_calendario=Count('recaudo', filter=Q(recaudo__es_renovacion=False, recaudo__fecha_recaudo=consulta, recaudo__fecha_recaudo__lte=limite_abonos)),
        _fallas_calendario=Count('recaudo', filter=Q(recaudo__es_renovacion=False,
            recaudo__fecha_recaudo=consulta, recaudo__fecha_recaudo__lte=limite_abonos,
            recaudo__visita_blanco__isnull=False)),
        # Cantidad histórica de recibos/visitas para el promedio por registro;
        # el cierre automático por renovación no es un recibo real.
        _recaudos_count=Count(
            'recaudo',
            filter=Q(recaudo__es_renovacion=False),
        ),
        # Una fecha de gestión diaria es un ciclo, aunque contenga varios
        # abonos parciales o una visita seguida de pago. Conservar por separado
        # el número de recibos usado por el promedio histórico de pagos.
        _jornadas_recaudo=Count(
            'recaudo__fecha_recaudo', distinct=True,
            filter=Q(recaudo__es_renovacion=False),
        ),
        _ultimo_abono_real=Max(
            'recaudo__fecha_recaudo',
            filter=Q(
                recaudo__valor_recaudo__gt=0,
                recaudo__es_renovacion=False,
            ),
        ),
        # La pérdida real de capital debe considerar todos los recaudos
        # asociados al crédito, aunque alguno haya sido registrado desde otra
        # ruta. La ruta se toma de la venta, no del recaudo.
        _recaudos_total=Sum(
            'recaudo__valor_recaudo',
            filter=Q(
                recaudo__valor_recaudo__gt=0,
                recaudo__es_renovacion=False,
            ),
        ),
        _renovacion_id=Subquery(renovacion.values('id')[:1]),
    )


@api_view(['GET'])
@requiere_acceso_tienda
def list_ventas_activas(request, tienda_id=None):
    '''obtenemos todas las ventas'''

    user = request.user
    if tienda_id:
        tienda = Tienda.objects.filter(id=tienda_id).first()
    else:
        tienda = Tienda.objects.filter(id=user.perfil.tienda.id).first()
    ventas = Venta.objects.filter(tienda=tienda.id).exclude(
        estado_venta='Pagado').exclude(estado_venta='Perdida')
    ventas = _anotar_ventas_lista(ventas)

    if ventas.exists():
        venta_serializer = VentaListaSerializer(ventas, many=True)
        return Response(venta_serializer.data, status=status.HTTP_200_OK)
    return Response({'message': 'No se han creado ventas'}, status=status.HTTP_200_OK)


@api_view(['GET'])
@requiere_acceso_tienda
def list_ventas_a_liquidar(request, date, tienda_id=None):
    '''obtenemos todas las ventas'''

    user = request.user
    if tienda_id:
        tienda = Tienda.objects.filter(id=tienda_id).first()
    else:
        tienda = Tienda.objects.filter(id=user.perfil.tienda.id).first()

    ventas = Venta.objects.filter(tienda=tienda.id).exclude(
        estado_venta='Pagado').exclude(estado_venta='Perdida')

    try:
        parsed_date = datetime.strptime(date, '%Y-%m-%d').date()
    except ValueError:
        return Response({'error': 'Fecha inválida.'}, status=status.HTTP_400_BAD_REQUEST)
    hoy = fecha_operativa(tienda)
    previa = parsed_date > hoy and request.query_params.get('vista') == 'previa'
    if previa and not usuario_es_administrador_tienda(user, tienda.id):
        return respuesta_sin_permiso()
    if parsed_date > hoy and not previa:
        return Response({'error': 'No se puede liquidar una fecha futura.'}, status=status.HTTP_400_BAD_REQUEST)
    resumen = None
    if request.query_params.get('resumen') == '1':
        # No partir de las filas pendientes: las ventas pagadas/gestionadas
        # durante el día también pertenecen a su base original de cobranza.
        total_programado = sum((importe for _, importe in cuotas_del_dia(
            tienda, parsed_date, fecha_maxima=hoy if previa else None)), Decimal('0.00'))
        resumen = {'criterio': 'cuotas_del_dia', 'fecha_consulta': parsed_date.isoformat(),
                   'total_a_cobrar': format(total_programado, '.2f')}
    ventas = ventas.filter(fecha_venta__lt=parsed_date)
    if previa:
        ventas = ventas.filter(fecha_venta__lte=hoy)
    ventas = _anotar_ventas_lista(ventas.order_by('id'), parsed_date, abonos_hasta=hoy if previa else None)
    ventas = ventas.annotate(
        _abonos_jornada=Sum('recaudo__valor_recaudo', filter=Q(
            recaudo__es_renovacion=False, recaudo__fecha_recaudo=parsed_date,
            recaudo__fecha_recaudo__lte=hoy if previa else parsed_date)),
        _pagos_desde_jornada=Sum('recaudo__valor_recaudo', filter=Q(recaudo__fecha_recaudo__gte=parsed_date)))
    incluir_gestionados = request.query_params.get('incluir_gestionados') == '1'
    visibles = []
    for venta in ventas:
        calendario = calendario_venta(venta)
        if calendario and calendario['visible_liquidar']:
            visibles.append(venta)
        elif calendario is None and (incluir_gestionados or not venta._gestiones_calendario):
            visibles.append(venta)
    visibles = ordenar_ventas_recorrido(visibles, tienda.id)
    from Ventas.serializers import VentaLiquidacionSerializer
    datos = VentaLiquidacionSerializer(visibles, many=True).data
    if previa or resumen is not None:
        # Solo proyección: no persistir estados ni asumir abonos futuros.
        respuesta = {'vista_previa': previa, 'fecha_operativa': hoy.isoformat(),
                     'fecha_consulta': parsed_date.isoformat(), 'creditos': datos}
        if resumen is not None:
            respuesta['resumen_cobranza'] = resumen
        return Response(respuesta,
                        status=status.HTTP_200_OK)
    return Response(datos, status=status.HTTP_200_OK)


@api_view(['GET'])
@requiere_acceso_tienda
def list_ventas_x_fecha(request, date, tienda_id=None):
    """obtenemos lista de ventas ingresadas en una fecha determinada"""

    user = request.user
    if tienda_id:
        tienda = Tienda.objects.filter(id=tienda_id).first()
    else:
        tienda = Tienda.objects.filter(id=user.perfil.tienda.id).first()
    ventas = Venta.objects.filter(tienda=tienda).filter(fecha_venta=date)
    reporte_compacto = request.query_params.get('vista') == 'reporte'
    if not reporte_compacto:
        ventas = _anotar_ventas_lista(ventas)
    if ventas.exists():
        serializer_class = VentaReporteSerializer if reporte_compacto else VentaListaSerializer
        venta_serializer = serializer_class(ventas, many=True)
        return Response(venta_serializer.data, status=status.HTTP_200_OK)
    return Response({'message': 'No se encontraron ventas'}, status=status.HTTP_200_OK)

@api_view(['GET'])
@requiere_acceso_tienda
def list_ventas_x_fecha_range(request, date1, date2, tienda_id=None):
    """obtenemos lista de ventas ingresadas en un rango de fechas determinado"""

    user = request.user
    if tienda_id:
        tienda = Tienda.objects.filter(id=tienda_id).first()
    else:
        tienda = Tienda.objects.filter(id=user.perfil.tienda.id).first()
    ventas = Venta.objects.filter(tienda=tienda).filter(fecha_venta__range=[date1, date2])
    reporte_compacto = request.query_params.get('vista') == 'reporte'
    if not reporte_compacto:
        ventas = _anotar_ventas_lista(ventas)
    if ventas.exists():
        serializer_class = VentaReporteSerializer if reporte_compacto else VentaListaSerializer
        venta_serializer = serializer_class(ventas, many=True)
        return Response(venta_serializer.data, status=status.HTTP_200_OK)
    return Response({'message': 'No se encontraron ventas'}, status=status.HTTP_200_OK)


@api_view(['GET'])
@requiere_acceso_tienda
def list_ventas_activas_cliente(request, pk, tienda_id=None):
    user = request.user
    if tienda_id:
        tienda = Tienda.objects.filter(id=tienda_id).first()
    else:
        tienda = Tienda.objects.filter(id=user.perfil.tienda.id).first()
    ventas = Venta.objects.filter(tienda=tienda.id).filter(
        cliente=pk).order_by('-id')
    ventas = _anotar_ventas_lista(ventas)
    if ventas.exists():
        venta_serializer = VentaListaSerializer(ventas, many=True)
        return Response(venta_serializer.data, status=status.HTTP_200_OK)
    return Response({'message': 'No se han creado ventas'}, status=status.HTTP_200_OK)


@api_view(['GET'])
@requiere_acceso_tienda
def list_ventas_perdidas(request, tienda_id=None):
    user = request.user
    if tienda_id:
        tienda = Tienda.objects.filter(id=tienda_id).first()
    else:
        tienda = Tienda.objects.filter(id=user.perfil.tienda.id).first()
    ventas = Venta.objects.filter(
        tienda=tienda.id).filter(estado_venta='Perdida')
    ventas = _anotar_ventas_lista(ventas)
    if ventas.exists():
        venta_serializer = VentaListaSerializer(ventas, many=True)
        return Response(venta_serializer.data, status=status.HTTP_200_OK)
    return Response({'message': 'No se encontraron ventas'}, status=status.HTTP_200_OK)


@api_view(['GET'])
def get_venta(request, pk):
    venta = Venta.objects.filter(id=pk).first()
    if venta:
        if not usuario_puede_acceder_tienda(request.user, venta.tienda_id):
            return respuesta_sin_permiso()
        venta_serializer = VentaDetailSerializer(venta, many=False, context={'con_cronograma': True})
        return Response(venta_serializer.data, status=status.HTTP_200_OK)
    else:
        return Response({'message': 'No se encontro la venta'}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def put_venta(request, pk, tienda_id=None):
    venta = Venta.objects.filter(id=pk).first()
    if venta and not usuario_puede_acceder_tienda(request.user, venta.tienda_id):
        return respuesta_sin_permiso()
    if venta and not usuario_es_administrador_tienda(request.user, venta.tienda_id):
        return Response(
            {'error': 'Solo un administrador puede editar una venta.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if venta and tienda_id is not None and str(venta.tienda_id) != str(tienda_id):
        return Response({'error': 'La venta no pertenece a la ruta indicada.'}, status=404)
    if venta and Recaudo.objects.filter(venta=venta).exists():
        return Response(
            {
                'error': (
                    'Esta venta tiene recaudos. Use la corrección administrativa '
                    'para ajustar únicamente fecha, cuotas y motivo.'
                ),
            },
            status=status.HTTP_409_CONFLICT,
        )
    if venta:
        new_data = request.data.copy()
        try:
            fecha_venta = datetime.strptime(new_data['fecha_venta'], '%Y-%m-%d').date()
            cuotas = int(new_data['cuotas'])
        except (KeyError, TypeError, ValueError):
            return Response(
                {'error': 'fecha_venta y cuotas deben tener un formato válido.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if cuotas < 1 or cuotas > 120:
            return Response(
                {'cuotas': 'Las cuotas deben estar entre 1 y 120.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if fecha_venta > fecha_operativa(venta.tienda):
            return Response(
                {'fecha_venta': 'La fecha de venta no puede quedar en el futuro.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        plazo_recibido = new_data.get('plazo', venta.plazo)
        plazo = normalizar_plazo(plazo_recibido) if isinstance(plazo_recibido, str) else None
        if not plazo:
            return Response(
                {'plazo': 'El plazo debe ser Diario, Semanal o Mensual.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        new_data['plazo'] = plazo
        new_data['fecha_vencimiento'] = str(
            calcular_fecha_vencimiento(fecha_venta, new_data['cuotas'], plazo)
        )

        venta_serializer = VentaUpdateSerializer(venta, data=new_data)

        if venta_serializer.is_valid():
            with transaction.atomic():
                # La venta y la caja se leen dentro del mismo bloqueo para que
                # una corrección no sobrescriba otro movimiento concurrente.
                tienda = Tienda.objects.select_for_update().get(pk=venta.tienda_id)
                venta = Venta.objects.select_for_update().get(pk=pk)
                if venta.tienda_id != tienda.pk:
                    return Response({'error': 'La ruta del crédito cambió. Actualiza antes de guardar.'}, status=409)
                if Recaudo.objects.filter(venta=venta).exists():
                    return Response(
                        {
                            'error': (
                                'Esta venta tiene recaudos. Use la corrección administrativa '
                                'para ajustar únicamente fecha, cuotas y motivo.'
                            ),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                venta_serializer = VentaUpdateSerializer(venta, data=new_data)
                if not venta_serializer.is_valid():
                    return Response(venta_serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                vv = venta_serializer.validated_data['valor_venta']
                interes = venta_serializer.validated_data['interes']
                venta_serializer.validated_data['saldo_actual'] = vv + (Decimal(interes) / Decimal(100)) * vv
                diferencia = vv - venta.valor_venta
                campos_aviso = ('fecha_venta', 'valor_venta', 'interes', 'cuotas', 'plazo')
                cambiado = any(
                    campo in venta_serializer.validated_data
                    and getattr(venta, campo) != venta_serializer.validated_data[campo]
                    for campo in campos_aviso
                )
                cambio_fecha = fecha_venta != venta.fecha_venta
                venta_serializer.save()
                if diferencia or cambio_fecha:
                    registrar_movimiento_caja(
                        tienda,
                        -diferencia,
                        tipo='VENTA',
                        accion='CORRECCION',
                        usuario=request.user,
                        origen=venta,
                        detalle='Corrección del capital o la fecha del crédito',
                    )
                if cambiado:
                    registrar_evento(venta, accion='edicion_credito', operacion_id=uuid4())
            return Response(venta_serializer.data, status=status.HTTP_200_OK)
        return Response(venta_serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    return Response({'message': 'No se encontró la venta'}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated])
@requiere_acceso_tienda
def corregir_venta_administrativamente(request, pk, tienda_id=None):
    """Corrige fecha y cuotas sin alterar el estado financiero del crédito.

    Es la única vía para editar la cronología de una venta que ya tiene
    recaudos. Exige administrador, motivo y deja un registro auditable.
    """
    venta = Venta.objects.filter(pk=pk).first()
    if not venta:
        return Response(
            {'error': 'No se encontró la venta.'},
            status=status.HTTP_404_NOT_FOUND,
        )

    if tienda_id is not None and str(venta.tienda_id) != str(tienda_id):
        return Response(
            {'error': 'La venta no pertenece a la ruta indicada.'},
            status=status.HTTP_404_NOT_FOUND,
        )
    if not usuario_puede_acceder_tienda(request.user, venta.tienda_id):
        return respuesta_sin_permiso()
    if not usuario_es_administrador_tienda(request.user, venta.tienda_id):
        return Response(
            {'error': 'Solo los administradores pueden hacer esta corrección.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if not Recaudo.objects.filter(venta=venta).exists():
        return Response(
            {
                'error': (
                    'Esta venta no tiene recaudos. Use la edición normal para '
                    'corregirla.'
                ),
            },
            status=status.HTTP_409_CONFLICT,
        )

    serializer = VentaCorreccionAdministrativaSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    fecha_nueva = serializer.validated_data['fecha_venta']
    cuotas_nuevas = serializer.validated_data['cuotas']
    motivo = serializer.validated_data['motivo']

    if fecha_nueva > fecha_operativa(venta.tienda):
        return Response(
            {'error': 'La fecha de venta no puede quedar en el futuro para la zona horaria de la ruta.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if venta.estado_venta in ('Pagado', 'Perdida'):
        return Response(
            {'error': 'No se pueden corregir ventas pagadas o enviadas a pérdida.'},
            status=status.HTTP_409_CONFLICT,
        )
    if venta.origen_renovacion_id or venta.renovacion.exists():
        return Response(
            {'error': 'No se pueden corregir ventas relacionadas con una renovación.'},
            status=status.HTTP_409_CONFLICT,
        )

    primer_abono = (
        Recaudo.objects.filter(
            venta=venta,
            valor_recaudo__gt=0,
            es_renovacion=False,
        )
        .order_by('fecha_recaudo', 'id')
        .first()
    )
    if primer_abono and fecha_nueva > primer_abono.fecha_recaudo:
        return Response(
            {
                'error': (
                    'La fecha no puede ser posterior al primer abono real '
                    f'({primer_abono.fecha_recaudo:%d/%m/%Y}).'
                ),
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    fecha_vencimiento_nueva = calcular_fecha_vencimiento(
        fecha_nueva,
        cuotas_nuevas,
        venta.plazo,
        version=venta.calendario_version,
    )
    total_a_pagar = venta.total_a_pagar()
    valor_cuota_nueva = (total_a_pagar / cuotas_nuevas).quantize(Decimal('0.01'))
    valor_cuota_anterior = venta.valor_cuota()
    if valor_cuota_anterior:
        valor_cuota_anterior = valor_cuota_anterior.quantize(Decimal('0.01'))
    else:
        valor_cuota_anterior = Decimal('0.00')

    with transaction.atomic():
        Tienda.objects.select_for_update().get(pk=venta.tienda_id)
        venta = Venta.objects.select_for_update().get(pk=venta.pk)
        ajuste = AjusteVentaAdministrativo.objects.create(
            venta=venta,
            usuario=request.user,
            motivo=motivo,
            fecha_venta_anterior=venta.fecha_venta,
            fecha_venta_nueva=fecha_nueva,
            cuotas_anteriores=venta.cuotas,
            cuotas_nuevas=cuotas_nuevas,
            fecha_vencimiento_anterior=venta.fecha_vencimiento,
            fecha_vencimiento_nueva=fecha_vencimiento_nueva,
            valor_cuota_anterior=valor_cuota_anterior,
            valor_cuota_nueva=valor_cuota_nueva,
        )
        venta.fecha_venta = fecha_nueva
        venta.cuotas = cuotas_nuevas
        venta.fecha_vencimiento = fecha_vencimiento_nueva
        # saldo_actual, estado, capital, intereses y recaudos se preservan.
        venta.save(update_fields=['fecha_venta', 'cuotas', 'fecha_vencimiento'])
        registrar_evento(venta, ajuste=ajuste)

        try:
            from Tiendas.telegram_bot import notificar_correccion_venta
            transaction.on_commit(
                lambda: notificar_correccion_venta(
                    venta,
                    request.user,
                    ajuste,
                )
            )
        except Exception:
            # Telegram es una notificación secundaria; nunca debe deshacer la
            # corrección ni esconder un cambio que quedó auditado.
            pass

    return Response(
        {
            'venta': VentaDetailSerializer(venta).data,
            'ajuste': {
                'id': ajuste.id,
                'motivo': ajuste.motivo,
                'fecha_venta_anterior': ajuste.fecha_venta_anterior,
                'fecha_venta_nueva': ajuste.fecha_venta_nueva,
                'cuotas_anteriores': ajuste.cuotas_anteriores,
                'cuotas_nuevas': ajuste.cuotas_nuevas,
            },
        },
        status=status.HTTP_200_OK,
    )


MENSAJE_INTERES_RUTA = 'Solo un administrador puede usar un interés distinto al de la ruta.'


def _interes_distinto_de_ruta(tienda, valor):
    """True si la ruta tiene tasa declarada y el valor recibido no coincide.

    Las rutas sin tasa por defecto (anteriores a esta regla) no se restringen.
    """
    if tienda.interes_defecto is None:
        return False
    try:
        return Decimal(str(valor).strip()) != Decimal(tienda.interes_defecto)
    except (InvalidOperation, ValueError):
        return True


@api_view(['POST'])
@requiere_acceso_tienda
def post_venta(request, tienda_id=None):
    '''creamos una venta'''
    if request.method == 'POST':
        if tienda_id:
            tienda = Tienda.objects.filter(id=tienda_id).first()
        else:
            tienda = Tienda.objects.filter(
                id=request.user.perfil.tienda.id).first()
        if not tienda:
            return Response({'error': 'Ruta no encontrada'}, status=status.HTTP_404_NOT_FOUND)
        new_data = request.data.copy()
        new_data['tienda'] = tienda.id
        new_data['creado_por'] = request.user.id
        plazo_recibido = new_data.get('plazo') or 'Diario'
        plazo = normalizar_plazo(plazo_recibido)
        if not plazo:
            return Response(
                {'plazo': 'El plazo debe ser Diario, Semanal o Mensual.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not usuario_es_administrador_tienda(request.user, tienda.id):
            if plazo != 'Diario':
                return Response(
                    {'error': 'Solo un administrador puede seleccionar un plazo distinto de Diario.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            plazo = 'Diario'
            if tienda.interes_defecto is not None:
                if new_data.get('interes') in (None, ''):
                    new_data['interes'] = tienda.interes_defecto
                elif _interes_distinto_de_ruta(tienda, new_data.get('interes')):
                    return Response({'error': MENSAJE_INTERES_RUTA}, status=status.HTTP_403_FORBIDDEN)
        new_data['plazo'] = plazo
        try:
            score_previo = _calcular_score(new_data['cliente'], tienda.id)
        except (TypeError, ValueError, Cliente.DoesNotExist):
            score_previo = None
        venta_serializer = VentaSerializer(
            data=new_data,
            context={'tienda': tienda},
        )
        if venta_serializer.is_valid():
            with transaction.atomic():
                tienda = Tienda.objects.select_for_update().get(pk=tienda.pk)
                venta_nueva = venta_serializer.save(creado_por=request.user, tipo_origen='Nuevo')
                registrar_movimiento_caja(
                    tienda,
                    -venta_nueva.valor_venta,
                    tipo='VENTA',
                    usuario=request.user,
                    origen=venta_nueva,
                    detalle='Capital entregado para nuevo crédito',
                )
                # La alerta se programa después del commit. Si Telegram está
                # caído, la venta igualmente se completa sin error.
                registrar_alerta_venta(
                    venta_nueva,
                    score_previo=score_previo,
                    usuario=request.user,
                )
                registrar_evento(venta_nueva)
            return Response(venta_serializer.data, status=status.HTTP_200_OK)
        return Response(venta_serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['DELETE'])
def delete_venta(request, pk, tienda_id=None):
    venta = Venta.objects.filter(id=pk).first()
    if not venta:
        return Response({'message': 'No se encontró la venta'}, status=status.HTTP_400_BAD_REQUEST)
    if not usuario_puede_acceder_tienda(request.user, venta.tienda_id):
        return respuesta_sin_permiso()
    with transaction.atomic():
        tienda = Tienda.objects.select_for_update().get(pk=venta.tienda_id)
        venta = Venta.objects.select_for_update().get(pk=pk)
        if Recaudo.objects.filter(venta=venta.id).exists():
            return Response({'message': 'No se puede eliminar la venta por que ya se realizaron pagos a la misma.'}, status=status.HTTP_406_NOT_ACCEPTABLE)
        valor_venta = venta.valor_venta
        origen_id = venta.pk
        origen_tipo = venta._meta.label_lower
        # Capturar antes de eliminar: conserva referencia y saldo histórico.
        # Si la eliminación o la caja fallan, también se revierte el aviso.
        registrar_evento(venta, accion='eliminacion_credito', operacion_id=uuid4())
        venta.delete()
        registrar_movimiento_caja(
            tienda,
            valor_venta,
            tipo='VENTA',
            accion='REVERSA',
            usuario=request.user,
            origen_tipo=origen_tipo,
            origen_id=origen_id,
            detalle='Reversa por eliminación del crédito',
        )
    return Response({'message': 'Venta eliminada correctamente'}, status=status.HTTP_200_OK)


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def perdida_venta(request, pk):
    declaracion, creada = declarar_perdida(pk, request.user)
    return Response({
        'message': 'Venta enviada como pérdida.',
        'declaracion_creada': creada,
        'declaracion_id': declaracion.pk if declaracion else None,
        'fecha_declaracion': declaracion.fecha_declaracion if declaracion else None,
        'advertencia': None if declaracion else 'Pérdida histórica sin fecha de declaración conocida.',
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@requiere_acceso_tienda
def renovar_venta(request, pk, tienda_id=None):
    """Renueva un crédito atómicamente:
    1) Cierra el crédito vencido con un Recaudo marcado es_renovacion=True
    2) Crea un crédito nuevo apuntando al viejo (origen_renovacion)
    Caja no se mueve (entra el saldo y sale como nuevo capital → neto 0).
    El recaudo de renovación NO cuenta como pago en el score crediticio.
    """
    if tienda_id:
        tienda = Tienda.objects.filter(id=tienda_id).first()
    else:
        tienda = Tienda.objects.filter(id=request.user.perfil.tienda.id).first()
    if not tienda:
        return Response({'error': 'Tienda no encontrada'}, status=status.HTTP_404_NOT_FOUND)

    venta_vieja = Venta.objects.filter(id=pk, tienda=tienda).first()
    if not venta_vieja:
        return Response({'error': 'Crédito no encontrado'}, status=status.HTTP_404_NOT_FOUND)
    if venta_vieja.estado_venta == 'Pagado':
        return Response({'error': 'El crédito ya está pagado'}, status=status.HTTP_409_CONFLICT)
    if venta_vieja.estado_venta == 'Perdida':
        return Response({'error': 'No se puede renovar un crédito en pérdida'}, status=status.HTTP_409_CONFLICT)

    try:
        fecha_venta = datetime.strptime(request.data.get('fecha_venta'), '%Y-%m-%d').date()
        interes = int(request.data.get('interes'))
        cuotas = int(request.data.get('cuotas'))
    except (TypeError, ValueError):
        return Response({'error': 'fecha_venta, interes y cuotas son requeridos'}, status=status.HTTP_400_BAD_REQUEST)
    if cuotas < 1 or cuotas > 120 or interes < 0:
        return Response({'error': 'interes y cuotas inválidos'}, status=status.HTTP_400_BAD_REQUEST)
    if (not usuario_es_administrador_tienda(request.user, tienda.id)
            and _interes_distinto_de_ruta(tienda, interes)):
        return Response({'error': MENSAJE_INTERES_RUTA}, status=status.HTTP_403_FORBIDDEN)

    saldo = venta_vieja.saldo_actual or Decimal('0')
    if saldo <= 0:
        return Response({'error': 'No hay saldo pendiente para renovar'}, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        # 1. Recaudo que cierra el viejo (marcado como renovación)
        tienda = Tienda.objects.select_for_update().get(pk=tienda.pk)
        venta_vieja = Venta.objects.select_for_update().get(pk=venta_vieja.pk)
        saldo = venta_vieja.saldo_actual or Decimal('0')
        if venta_vieja.estado_venta in ('Pagado', 'Perdida') or saldo <= 0 or venta_vieja.renovacion.exists():
            return Response({'error': 'El crédito ya no está disponible para renovar'}, status=status.HTTP_409_CONFLICT)
        recaudo_renovacion = Recaudo.objects.create(
            fecha_recaudo=fecha_venta,
            valor_recaudo=saldo,
            venta=venta_vieja,
            tienda=tienda,
            es_renovacion=True,
        )
        venta_vieja.saldo_actual = 0
        venta_vieja.estado_venta = 'Pagado'
        venta_vieja.save()

        # 2. Nueva venta vinculada al original
        nuevo_total = saldo + (Decimal(interes) / Decimal(100)) * saldo
        fecha_vencimiento = calcular_fecha_vencimiento(
            fecha_venta,
            cuotas,
            venta_vieja.plazo,
            version=1 if venta_vieja.plazo in ('Semanal', 'Mensual') else 0,
        )
        nueva_venta = Venta.objects.create(
            fecha_venta=fecha_venta,
            cliente=venta_vieja.cliente,
            valor_venta=saldo,
            interes=interes,
            cuotas=cuotas,
            plazo=venta_vieja.plazo,
            calendario_version=1 if venta_vieja.plazo in ('Semanal', 'Mensual') else 0,
            comentario=f'Renovación de crédito #{venta_vieja.id}',
            creado_por=request.user,
            estado_venta='Vigente',
            saldo_actual=nuevo_total,
            fecha_vencimiento=fecha_vencimiento,
            tienda=tienda,
            origen_renovacion=venta_vieja,
            tipo_origen='Renovacion',
        )
        # Caja: +saldo (recaudo) -saldo (capital nuevo) = neto 0. No tocar.
        registrar_evento(venta_vieja, recaudo_renovacion, accion='renovacion', operacion_id=uuid4())
        registrar_evento(nueva_venta)

    return Response({
        'venta_anterior_id': venta_vieja.id,
        'nueva_venta_id': nueva_venta.id,
        'saldo_renovado': str(saldo),
    }, status=status.HTTP_201_CREATED)
