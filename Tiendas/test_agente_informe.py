"""Informe diario del asistente: detectores, alcance, privacidad y solo lectura."""
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from Clientes.models import Cliente
from Gastos.models import Gasto, Tipo_Gasto
from Recaudos.models import Recaudo, Visita_Blanco
from Tiendas import agente_informe, test_suscripciones as base
from Tiendas.models import AlertaOperativa, MovimientoCaja, Tienda, Tienda_Administrador
from Trabajadores.models import Perfil
from Ventas.models import Venta

TOKEN = 'k' * 48
CHILE = ZoneInfo('America/Santiago')
DIA = date(2026, 10, 9)  # "ayer" según el reloj fijo de las pruebas (viernes)


def hace(dias, hasta=DIA):
    """Fecha del último abono para que a ``hasta`` lleve ``dias`` días sin abonar sin contar domingos."""
    fecha, contados = hasta, 0
    while contados < dias:
        if fecha.weekday() != 6:
            contados += 1
        fecha -= timedelta(days=1)
    return fecha


@override_settings(ROOT_URLCONF='Tiendas.test_agente_api', AGENTE_JARVIS_TOKEN=TOKEN,
                   TELEGRAM_ALERTAS_USERNAME='admin-pruebas')
class InformeTests(TestCase):
    def setUp(self):
        base.SuscripcionesTests.setUp(self)
        cache.clear()
        self.api_agente = APIClient()
        self.api_agente.credentials(HTTP_AUTHORIZATION=f'Bearer {TOKEN}')
        self.perfil = Perfil.objects.get(trabajador=self.worker)
        ajeno = base.User.objects.create_user('otro-admin')
        self.ruta_ajena = Tienda.objects.create(id=903, nombre='Ruta Ajena', administrador=ajeno)
        Tienda_Administrador.objects.create(tienda=self.ruta_ajena, administrador=ajeno)
        self.n = 0

    # Utilidades -------------------------------------------------------------
    def informe(self, **params):
        respuesta = self.api_agente.get('/tiendas/agente/informe/', params)
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        return respuesta.json()

    def ruta_a(self, **params):
        return next(r for r in self.informe(**params)['rutas'] if r['nombre'] == 'Ruta A')

    def codigos(self, ruta):
        return {h['codigo']: h for h in ruta['hallazgos']}

    def nueva_venta(self, valor=1000, fecha=date(2026, 7, 1), cliente=None, **extra):
        self.n += 1
        cliente = cliente or Cliente.objects.create(
            tienda=self.ruta, identificacion=f'x{self.n}', nombres=f'Cliente{self.n}', apellidos='Prueba',
            telefono_principal='000', direccion='Dirección de prueba')
        extra.setdefault('saldo_actual', valor * 1.2)
        return Venta.objects.create(tienda=self.ruta, cliente=cliente, fecha_venta=fecha, valor_venta=valor,
                                    interes=20, cuotas=20, **extra)

    def nuevo_recaudo(self, venta, fecha, valor=100, gps=True):
        return Recaudo.objects.create(
            tienda=self.ruta, venta=venta, fecha_recaudo=fecha, valor_recaudo=valor,
            visita_blanco=None if valor else Visita_Blanco.objects.create(tipo_falla='Casa o Local Cerrado'),
            latitud=-22.45 if gps and valor else None, longitud=-68.92 if gps and valor else None)

    def movimiento(self, cuando, usuario, accion='CREACION', tipo='RECAUDO', delta=100, origen_id=1):
        m = MovimientoCaja.objects.create(
            tienda=self.ruta, tienda_nombre=self.ruta.nombre, tipo=tipo, accion=accion, delta=delta,
            saldo_anterior=0, saldo_posterior=delta, usuario=usuario, origen_tipo='recaudos.recaudo',
            origen_id=origen_id)
        MovimientoCaja.objects.filter(pk=m.pk).update(creado_en=cuando)
        return m

    def viernes_previos(self):
        return [DIA - timedelta(weeks=k) for k in range(1, 9)]

    # Acceso -----------------------------------------------------------------
    def test_requiere_token_y_solo_get(self):
        self.assertEqual(APIClient().get('/tiendas/agente/informe/').status_code, 401)
        self.assertEqual(self.api_agente.post('/tiendas/agente/informe/', {}).status_code, 405)

    def test_alcance_fecha_por_defecto_y_semaforo(self):
        datos = self.informe()
        self.assertEqual({r['nombre'] for r in datos['rutas']}, {'Ruta A', 'Ruta B'})
        self.assertTrue(all(r['fecha'] == DIA.isoformat() for r in datos['rutas']))
        ruta_b = next(r for r in datos['rutas'] if r['nombre'] == 'Ruta B')
        self.assertEqual((ruta_b['semaforo'], ruta_b['hallazgos']), ('verde', []))
        self.assertEqual(sum(datos['resumen'].values()), 2)
        self.assertEqual(self.api_agente.get('/tiendas/agente/informe/', {'fecha': '2026-13-01'}).status_code, 400)

    # Jornada ----------------------------------------------------------------
    def test_fallas_muy_por_encima_de_lo_normal(self):
        v = self.nueva_venta()
        for dia in self.viernes_previos():
            for _ in range(9):
                self.nuevo_recaudo(v, dia)
            self.nuevo_recaudo(v, dia, valor=0)
        for _ in range(3):
            self.nuevo_recaudo(v, DIA)
        for _ in range(7):
            self.nuevo_recaudo(v, DIA, valor=0)
        h = self.codigos(self.ruta_a())
        self.assertEqual(h['FALLAS_ALTAS']['severidad'], 'alta')
        self.assertEqual((h['FALLAS_ALTAS']['datos']['tasa_fallas'], h['FALLAS_ALTAS']['datos']['tasa_normal']), (70, 10))
        self.assertIn('RECAUDO_BAJO', h)

    def test_dia_sin_actividad_cuando_normalmente_se_trabaja(self):
        v = self.nueva_venta()
        for dia in self.viernes_previos():
            self.nuevo_recaudo(v, dia)
        ruta = self.ruta_a()
        self.assertEqual(self.codigos(ruta)['SIN_ACTIVIDAD']['severidad'], 'alta')
        self.assertEqual(ruta['semaforo'], 'rojo')

    def test_domingo_sin_trabajo_no_es_anomalia(self):
        v = self.nueva_venta()
        for k in range(1, 9):  # se trabaja de lunes a sábado, nunca el viernes de prueba
            self.nuevo_recaudo(v, DIA - timedelta(days=7 * k - 1))
        self.assertNotIn('SIN_ACTIVIDAD', self.codigos(self.ruta_a()))

    def test_abonos_sin_gps_solo_si_no_es_lo_habitual(self):
        v = self.nueva_venta()
        for dia in self.viernes_previos():
            for _ in range(5):
                self.nuevo_recaudo(v, dia)
        for _ in range(6):
            self.nuevo_recaudo(v, DIA, gps=False)
        self.assertEqual(self.codigos(self.ruta_a())['ABONOS_SIN_GPS']['severidad'], 'media')
        Recaudo.objects.update(latitud=None, longitud=None)
        h = self.codigos(self.ruta_a())
        self.assertNotIn('ABONOS_SIN_GPS', h)
        self.assertEqual(h['RUTA_SIN_GPS']['severidad'], 'info')

    # Bitácora de caja -------------------------------------------------------
    def test_abono_eliminado_por_trabajador_dias_despues(self):
        self.movimiento(datetime(2026, 10, 5, 20, tzinfo=CHILE), self.worker, origen_id=77)
        self.movimiento(datetime(2026, 10, 9, 22, tzinfo=CHILE), self.worker, accion='REVERSA', delta=-100, origen_id=77)
        self.movimiento(datetime(2026, 10, 10, 1, tzinfo=CHILE), self.worker, accion='REVERSA', delta=-50, origen_id=78)
        ruta = self.ruta_a()
        correcciones = [h for h in ruta['hallazgos'] if h['codigo'] == 'CORRECCION_CAJA']
        self.assertEqual(len(correcciones), 1, 'solo cuenta lo ocurrido en la jornada local')
        h = correcciones[0]
        self.assertEqual((h['severidad'], h['titulo']), ('alta', 'Abono eliminado'))
        self.assertEqual((h['datos']['dias_despues'], h['datos']['monto_original'], h['datos']['hora']), (4, 100, '22:00'))
        self.assertEqual(h['datos']['hecho_por'], 'worker-pruebas')

    def test_sin_creacion_en_el_ledger_no_inventa_original(self):
        self.movimiento(datetime(2026, 10, 3, 20, tzinfo=CHILE), self.worker, accion='CORRECCION', origen_id=55)
        self.movimiento(datetime(2026, 10, 9, 20, tzinfo=CHILE), self.worker, accion='REVERSA', delta=-100, origen_id=55)
        h = self.codigos(self.ruta_a())['CORRECCION_CAJA']
        self.assertNotIn('monto_original', h['datos'])

    def test_correcciones_del_administrador_son_contexto(self):
        self.nuevo_recaudo(self.venta, DIA)
        for k in range(10):
            self.movimiento(datetime(2026, 10, 1 + k % 8, 10, tzinfo=CHILE), self.admin, origen_id=100 + k)
        self.movimiento(datetime(2026, 10, 9, 10, tzinfo=CHILE), self.admin, accion='REVERSA', delta=-100, origen_id=100)
        ruta = self.ruta_a()
        self.assertTrue(ruta['registra_administrador'])
        self.assertEqual(self.codigos(ruta)['CORRECCION_CAJA']['severidad'], 'info')
        self.assertEqual(ruta['semaforo'], 'verde')

    # Gastos -----------------------------------------------------------------
    def test_gasto_muy_alto_y_tipo_nuevo(self):
        comun, raro = Tipo_Gasto.objects.create(tipo_gasto='Gasolina'), Tipo_Gasto.objects.create(tipo_gasto='Reparación')
        for k in range(10):
            Gasto.objects.create(fecha=DIA - timedelta(days=3 + k * 5), tipo_gasto=comun, valor=100,
                                 trabajador=self.perfil, tienda=self.ruta)
        Gasto.objects.create(fecha=DIA, tipo_gasto=comun, valor=1000, trabajador=self.perfil, tienda=self.ruta)
        Gasto.objects.create(fecha=DIA, tipo_gasto=raro, valor=90, trabajador=self.perfil, tienda=self.ruta)
        ruta = self.ruta_a()
        h = self.codigos(ruta)
        self.assertEqual((h['GASTO_ALTO']['severidad'], h['GASTO_ALTO']['datos']['valor']), ('alta', 1000))
        self.assertEqual(h['GASTO_TIPO_NUEVO']['datos']['tipo'], 'Reparación')
        self.assertIn('GASTO_SIN_ACTIVIDAD', h)
        self.assertEqual(ruta['gastos']['del_dia'], 1090)

    def test_gastos_semanales_altos_solo_el_dia_que_cruzan(self):
        tipo = Tipo_Gasto.objects.create(tipo_gasto='Gasolina')
        for k in range(8, 64):
            Gasto.objects.create(fecha=DIA - timedelta(days=k), tipo_gasto=tipo, valor=100,
                                 trabajador=self.perfil, tienda=self.ruta)
        for k in (3, 2, 1, 0):  # normal: 700 por semana; umbral 1.050
            Gasto.objects.create(fecha=DIA - timedelta(days=k), tipo_gasto=tipo, valor=400,
                                 trabajador=self.perfil, tienda=self.ruta)
        # La semana móvil vale 900 el día -2, 1.200 el día -1 (cruza) y 1.600 el día 0 (ya avisado).
        self.assertIn('GASTOS_SEMANA_ALTOS', self.codigos(self.ruta_a(fecha=(DIA - timedelta(days=1)).isoformat())))
        self.assertNotIn('GASTOS_SEMANA_ALTOS', self.codigos(self.ruta_a()))

    def test_senales_de_venta_muestran_su_texto(self):
        v = self.nueva_venta(fecha=DIA)
        AlertaOperativa.objects.create(
            tipo='VENTA_CON_ALERTAS', severidad='critica', clave_dedupe='v9', titulo=f'Venta #{v.id} con señales operativas',
            detalle='x', tienda_id_ref=self.ruta.id, venta_id_ref=v.id, datos={'senales': [
                {'codigo': 'EXCESO_CUPO', 'severidad': 'alta', 'texto': 'Excede el cupo disponible en $500'},
                {'codigo': 'ACTIVO_OTRA_RUTA', 'severidad': 'critica', 'texto': 'Posible doble financiación por misma identificación'}]})
        h = self.codigos(self.ruta_a())
        self.assertEqual(h['CREDITO_CON_SENALES']['severidad'], 'alta')
        self.assertEqual(h['CREDITO_CON_SENALES']['datos']['senales'], ['Posible doble financiación por misma identificación'])
        self.assertEqual(len(self.ruta_a()['creditos_sobre_cupo']), 1)

    def test_correccion_sin_efecto_en_caja_es_contexto(self):
        self.movimiento(datetime(2026, 10, 9, 13, tzinfo=CHILE), self.worker, accion='CORRECCION', tipo='GASTO', delta=0)
        self.assertEqual(self.codigos(self.ruta_a())['CORRECCION_CAJA']['severidad'], 'info')

    def test_senales_de_venta_heredan_gravedad_reducida(self):
        v = self.nueva_venta(fecha=DIA)
        AlertaOperativa.objects.create(tipo='VENTA_CON_ALERTAS', severidad='media', clave_dedupe='v1',
                                       titulo='Cliente con crédito en otra ruta', detalle='x',
                                       tienda_id_ref=self.ruta.id, venta_id_ref=v.id)
        self.assertEqual(self.codigos(self.ruta_a())['CREDITO_CON_SENALES']['severidad'], 'info')
        AlertaOperativa.objects.create(tipo='VENTA_CON_ALERTAS', severidad='critica', clave_dedupe='v2',
                                       titulo='Documento repetido', detalle='x',
                                       tienda_id_ref=self.ruta.id, venta_id_ref=v.id)
        self.assertEqual(self.codigos(self.ruta_a())['CREDITO_CON_SENALES']['severidad'], 'alta')

    # Créditos ---------------------------------------------------------------
    def test_credito_alto_para_cliente_nuevo(self):
        for k in range(8):
            self.nueva_venta(fecha=DIA - timedelta(days=5 + k))
        self.nueva_venta(valor=5000, fecha=DIA, creado_por=self.worker)
        ruta = self.ruta_a()
        h = self.codigos(ruta)['CREDITO_ALTO']
        self.assertEqual((h['severidad'], h['datos']['cliente_nuevo'], h['datos']['registrado_por']),
                         ('alta', True, 'worker-pruebas'))
        self.assertEqual(len(ruta['creditos_nuevos']), 1)

    def test_renovacion_sobre_credito_con_mora(self):
        original = self.nueva_venta(fecha=date(2026, 8, 1))
        self.nuevo_recaudo(original, DIA - timedelta(days=20))
        self.nueva_venta(fecha=DIA, cliente=original.cliente, origen_renovacion=original)
        h = self.codigos(self.ruta_a())['RENOVACION_CON_MORA']
        self.assertEqual((h['severidad'], h['datos']['dias_sin_abono_al_renovar']), ('alta', 16),
                         '19 días calendario menos 3 domingos')

    def test_renovacion_mensual_usa_los_tramos_de_la_app(self):
        original = self.nueva_venta(fecha=date(2026, 6, 1), plazo='Mensual')
        self.nuevo_recaudo(original, DIA - timedelta(days=31))
        self.nueva_venta(fecha=DIA, cliente=original.cliente, origen_renovacion=original, plazo='Mensual')
        self.assertNotIn('RENOVACION_CON_MORA', self.codigos(self.ruta_a()), 'pagar una vez al mes es normal')
        Recaudo.objects.filter(venta=original).update(fecha_recaudo=hace(50, DIA - timedelta(days=1)))
        self.assertEqual(self.codigos(self.ruta_a())['RENOVACION_CON_MORA']['severidad'], 'media')

    def test_mensual_en_mora_se_mide_por_cuota_vencida(self):
        self.nuevo_recaudo(self.venta, DIA)
        moroso = self.nueva_venta(fecha=date(2026, 6, 1), plazo='Mensual')
        fila = next(f for f in self.ruta_a()['clientes']['sin_abonar'] if f['venta_id'] == moroso.id)
        self.assertEqual(fila['cuenta'], 'dias_con_cuota_vencida')
        self.assertEqual(fila['tramo'], 3)
        self.assertTrue(fila['sin_primer_abono'])

    def test_aumento_de_monto_de_credito(self):
        self.movimiento(datetime(2026, 10, 9, 18, tzinfo=CHILE), self.worker, accion='CORRECCION', tipo='VENTA', delta=-500)
        h = self.codigos(self.ruta_a())['CORRECCION_CAJA']
        self.assertEqual((h['severidad'], h['titulo']), ('alta', 'Monto del crédito aumentado (sin control de cupo)'))

    def test_credito_sobre_el_cupo_de_la_calificacion(self):
        self.nuevo_recaudo(self.venta, DIA)  # el crédito del fixture queda al día
        v = self.nueva_venta(valor=300, fecha=DIA, creado_por=self.worker)
        AlertaOperativa.objects.create(
            tipo='VENTA_CON_ALERTAS', severidad='alta', clave_dedupe='c1', titulo='x', detalle='x',
            tienda_id_ref=self.ruta.id, venta_id_ref=v.id, datos={
                'score_previo': {'score': 55, 'nivel': 'Regular', 'cupo_disponible': 250,
                                 'justificacion': {'razon': 'Basado en 2 crédito(s) pagado(s).', 'bloqueado': False}},
                'senales': [{'codigo': 'EXCESO_CUPO', 'severidad': 'alta', 'texto': 'Excede el cupo disponible en $50',
                             'datos': {'cupo_disponible': 250, 'exceso': 50}}]})
        ruta = self.ruta_a()
        h = self.codigos(ruta)
        self.assertNotIn('CREDITO_CON_SENALES', h, 'el exceso de cupo es su propia alerta')
        self.assertNotIn('CREDITO_SOBRE_CUPO', h, 'es informativo: no cambia el semáforo')
        self.assertEqual(ruta['semaforo'], 'verde')
        d = ruta['creditos_sobre_cupo'][0]
        self.assertEqual((d['cupo_disponible'], d['exceso'], d['calificacion'], d['nivel'], d['valor'],
                          d['registrado_por'], d['veces_del_trabajador_ultimos_7_dias']),
                         (250, 50, 55, 'Regular', 300, 'worker-pruebas', 1))

    # Clientes ---------------------------------------------------------------
    def test_clientes_sin_abonar_por_tramos(self):
        self.nuevo_recaudo(self.venta, DIA)  # el crédito del fixture queda al día
        siete = self.nueva_venta(fecha=date(2026, 9, 1))
        self.nuevo_recaudo(siete, hace(7))  # los domingos no cuentan
        self.nuevo_recaudo(siete, DIA - timedelta(days=3), valor=0)
        self.nuevo_recaudo(siete, DIA - timedelta(days=1), valor=0)
        cinco = self.nueva_venta(fecha=date(2026, 9, 1))
        self.nuevo_recaudo(cinco, hace(5))
        al_dia = self.nueva_venta(fecha=date(2026, 6, 1), plazo='Mensual')
        self.nuevo_recaudo(al_dia, date(2026, 6, 5), valor=1200)  # pagó por adelantado
        ruta = self.ruta_a()
        lista = {f['venta_id']: f for f in ruta['clientes']['sin_abonar']}
        self.assertEqual(set(lista), {siete.id, cinco.id}, 'un mensual con anticipo está al día aunque no abone hace meses')
        self.assertEqual((lista[siete.id]['dias_sin_abonar'], lista[siete.id]['tramo'], lista[siete.id]['cruzo_hoy'],
                          lista[siete.id]['visitas_sin_pago_desde_ultimo_abono']), (7, 2, True, 2))
        self.assertEqual((lista[cinco.id]['tramo'], lista[cinco.id]['cruzo_hoy'],
                          lista[cinco.id]['visitas_sin_pago_desde_ultimo_abono']), (1, False, 0))
        self.assertEqual(ruta['clientes']['sin_abonar'][0]['venta_id'], siete.id)
        tres = self.nueva_venta(fecha=date(2026, 9, 1))
        self.nuevo_recaudo(tres, hace(3))
        otra = self.ruta_a()
        self.assertEqual(otra['clientes']['llegaron_al_primer_tramo'], 1)
        self.assertEqual(self.codigos(otra)['SIN_ABONAR']['datos']['cantidad'], 1, 'el de 3 días no entra al hallazgo')
        self.assertEqual((ruta['clientes']['total_sin_abonar'], ruta['clientes']['sin_abonar_sin_visitas']), (2, 1))
        self.assertEqual(ruta['clientes']['llegaron_al_primer_tramo'], 0)
        h = self.codigos(ruta)['SIN_ABONAR']
        self.assertEqual((h['severidad'], h['datos']['cantidad'], h['datos']['clientes'][0]['venta_id']), ('alta', 1, siete.id))

    def test_modo_resumido_recorta_listas_sin_cambiar_totales(self):
        self.nuevo_recaudo(self.venta, DIA)
        siete = self.nueva_venta(fecha=date(2026, 9, 1))
        self.nuevo_recaudo(siete, hace(7))
        cinco = self.nueva_venta(fecha=date(2026, 9, 1))
        self.nuevo_recaudo(cinco, hace(5))
        completo = self.informe()
        resumen = self.informe(resumido='1')
        self.assertFalse(completo['resumido'])
        self.assertTrue(resumen['resumido'])
        self.assertIn('resumido=true', resumen['interpretacion'])
        a_completo = next(r for r in completo['rutas'] if r['nombre'] == 'Ruta A')
        a_resumen = next(r for r in resumen['rutas'] if r['nombre'] == 'Ruta A')
        self.assertEqual({f['venta_id'] for f in a_completo['clientes']['sin_abonar']}, {siete.id, cinco.id})
        self.assertEqual([f['venta_id'] for f in a_resumen['clientes']['sin_abonar']], [siete.id],
                         'solo los que cruzaron un tramo hoy')
        self.assertEqual(set(a_resumen['clientes']['sin_abonar'][0]), set(agente_informe.RESUMEN_CAMPOS_SIN_ABONAR))
        for clave in ('total_sin_abonar', 'sin_abonar_sin_visitas', 'llegaron_al_primer_tramo', 'total_criticos',
                      'total_abonan_poco', 'total_vencidos'):
            self.assertEqual(a_resumen['clientes'][clave], a_completo['clientes'][clave], clave)
        for clave in ('semaforo', 'puntaje', 'hallazgos', 'jornada', 'caja', 'gastos', 'creditos_nuevos'):
            self.assertEqual(a_resumen[clave], a_completo[clave], clave)
        self.assertEqual(resumen['resumen'], completo['resumen'])


    def test_buen_pagador_que_deja_de_pagar(self):
        v = self.nueva_venta(fecha=date(2026, 8, 20))
        for k in range(8, 21):
            self.nuevo_recaudo(v, DIA - timedelta(days=k))
        for k in range(0, 3):
            self.nuevo_recaudo(v, DIA - timedelta(days=k), valor=0)
        ruta = self.ruta_a()
        self.assertEqual(self.codigos(ruta)['DEJO_DE_PAGAR']['severidad'], 'media')
        cliente = ruta['clientes']['dejaron_de_pagar_de_golpe'][0]
        self.assertEqual((cliente['venta_id'], cliente['visitas_sin_pago_ultima_semana']), (v.id, 3))

    def test_clientes_que_entraron_en_riesgo(self):
        alerta = AlertaOperativa.objects.create(
            tipo='RIESGO_CARTERA', severidad='alta', clave_dedupe='r1', titulo='x', detalle='x',
            tienda_id_ref=self.ruta.id, venta_id_ref=self.venta.id, datos={'dias_sin_abono': 7})
        AlertaOperativa.objects.filter(pk=alerta.pk).update(creada=datetime(2026, 10, 9, 21, tzinfo=CHILE))
        clientes = self.ruta_a()['clientes']
        self.assertEqual(clientes['entraron_en_riesgo'], [], 'ya figura en sin_abonar: no se repite')
        self.assertEqual(clientes['sin_abonar'][0]['venta_id'], self.venta.id)
        self.nuevo_recaudo(self.venta, DIA)
        fila = self.ruta_a()['clientes']['entraron_en_riesgo'][0]
        self.assertEqual((fila['cliente'], fila['motivo'], fila['dias_sin_abono']), ('Cliente Prueba', 'mora', 0),
                         'los días no salen de la alerta (calendario): se cuentan sin domingos desde el último abono')

    def test_recaudo_bajo_varios_dias_seguidos_sube_a_alta(self):
        v = self.nueva_venta()
        for k in range(2, 70):
            self.nuevo_recaudo(v, DIA - timedelta(days=k), valor=1000)
        self.nuevo_recaudo(v, DIA - timedelta(days=1), valor=100)
        self.nuevo_recaudo(v, DIA, valor=100)
        h = self.codigos(self.ruta_a())['RECAUDO_BAJO']
        self.assertEqual((h['severidad'], h['datos']['dias_seguidos']), ('alta', 2))
        ayer = self.codigos(self.ruta_a(fecha=(DIA - timedelta(days=1)).isoformat()))['RECAUDO_BAJO']
        self.assertEqual((ayer['severidad'], ayer['datos']['dias_seguidos']), ('media', 1))

    def test_abonos_registrados_dias_despues(self):
        cuando = datetime(2026, 10, 9, 18, tzinfo=CHILE)
        tarde = [self.nuevo_recaudo(self.venta, DIA - timedelta(days=d)) for d in (4, 3)]
        for r in tarde:
            self.movimiento(cuando, self.worker, origen_id=r.id)
        del_admin = self.nuevo_recaudo(self.venta, DIA - timedelta(days=6))
        self.movimiento(cuando, self.admin, origen_id=del_admin.id)
        a_tiempo = self.nuevo_recaudo(self.venta, DIA - timedelta(days=1))
        self.movimiento(cuando, self.worker, origen_id=a_tiempo.id)
        renovacion = self.nuevo_recaudo(self.venta, DIA - timedelta(days=9))
        Recaudo.objects.filter(pk=renovacion.pk).update(es_renovacion=True)
        self.movimiento(cuando, self.worker, origen_id=renovacion.id)
        h = [x for x in self.ruta_a()['hallazgos'] if x['codigo'] == 'ABONOS_REGISTRADOS_TARDE']
        self.assertEqual(len(h), 1, 'lo del dueño y las renovaciones no cuentan')
        self.assertEqual((h[0]['severidad'], h[0]['datos']['registrado_por'], h[0]['datos']['cantidad'],
                          h[0]['datos']['dias_atraso_max'], h[0]['datos']['monto']),
                         ('media', 'worker-pruebas', 2, 4, 200))

    def test_coadministrador_remoto_si_se_evalua(self):
        coadmin = base.User.objects.create_user('coadmin-remoto', is_staff=True)
        Tienda_Administrador.objects.create(tienda=self.ruta, administrador=coadmin)
        r = self.nuevo_recaudo(self.venta, DIA - timedelta(days=5))
        self.movimiento(datetime(2026, 10, 9, 18, tzinfo=CHILE), coadmin, origen_id=r.id)
        h = self.codigos(self.ruta_a())['ABONOS_REGISTRADOS_TARDE']
        self.assertEqual((h['severidad'], h['datos']['registrado_por']), ('alta', 'coadmin-remoto'))
        self.assertEqual([t['nombre'] for t in self.semana()['trabajadores']], ['coadmin-remoto'])

    def mensual_con_mora(self, dias):
        from Ventas.calendario import calcular_calendario
        from Tiendas.agente_api import dias_sin_abono_sin_domingos
        mora = lambda k: dias_sin_abono_sin_domingos(date.fromisoformat(calcular_calendario(
            fecha_venta=DIA - timedelta(days=k), cuotas=20, plazo='Mensual', total=1200, abonado=0,
            consulta=DIA, version=0)['proxima_cuota']), DIA + timedelta(days=1))  # mora sin domingos
        k = next(k for k in range(30, 400) if mora(k) == dias)
        return self.nueva_venta(fecha=DIA - timedelta(days=k), plazo='Mensual')

    def test_mensual_respeta_los_tramos_de_la_app(self):
        self.nuevo_recaudo(self.venta, DIA)
        cuarenta_y_cinco = self.mensual_con_mora(45)
        h = self.codigos(self.ruta_a())
        self.assertNotIn('POSIBLE_PERDIDA', h, 'un mensual en 45 días es su 2.º tramo, no una posible pérdida')
        self.assertEqual(h['SIN_ABONAR']['datos']['clientes'][0]['venta_id'], cuarenta_y_cinco.id)
        sesenta = self.mensual_con_mora(60)
        lista = {p['venta_id'] for p in self.semana()['posibles_perdidas']['lista']}
        self.assertNotIn(sesenta.id, lista, 'el crítico mensual de la app es 75, no 60')
        noventa = self.mensual_con_mora(90)
        self.assertEqual(self.codigos(self.ruta_a())['POSIBLE_PERDIDA']['datos']['clientes'][0]['venta_id'], noventa.id)
        self.assertIn(noventa.id, {p['venta_id'] for p in self.semana()['posibles_perdidas']['lista']})

    def test_posible_perdida_a_los_30_y_90_dias(self):
        self.nuevo_recaudo(self.venta, DIA)
        treinta = self.nueva_venta(fecha=date(2026, 6, 1))
        self.nuevo_recaudo(treinta, hace(30))
        h = self.codigos(self.ruta_a())
        self.assertNotIn('SIN_ABONAR', h, 'el de 30 días es una posible pérdida, no "una semana sin abonar"')
        self.assertEqual((h['POSIBLE_PERDIDA']['severidad'], h['POSIBLE_PERDIDA']['datos']['clientes'][0]['dias_sin_abonar']),
                         ('alta', 30))
        noventa = self.nueva_venta(fecha=date(2026, 6, 1))
        self.nuevo_recaudo(noventa, hace(90))
        h = self.codigos(self.ruta_a())['POSIBLE_PERDIDA']
        self.assertEqual((h['severidad'], h['datos']['cantidad']), ('critica', 2))
        self.assertTrue(h['datos']['clientes'][0]['candidato_castigo'] or h['datos']['clientes'][1]['candidato_castigo'])

    def test_abonan_poco_y_adelantados(self):
        self.nuevo_recaudo(self.venta, DIA)
        goteo = self.nueva_venta(fecha=date(2026, 9, 1))  # cuota 60
        for k in range(11):
            self.nuevo_recaudo(goteo, DIA - timedelta(days=k), valor=20)
        Venta.objects.filter(pk=goteo.pk).update(saldo_actual=1200 - 220)
        adelantado = self.nueva_venta(fecha=date(2026, 9, 1))
        for k in range(3):
            self.nuevo_recaudo(adelantado, DIA - timedelta(days=k), valor=120)
        Venta.objects.filter(pk=adelantado.pk).update(saldo_actual=1200 - 360)
        ruta = self.ruta_a()
        lista = ruta['clientes']['abonan_poco']
        self.assertEqual([f['venta_id'] for f in lista], [goteo.id], 'quien paga adelantado no se marca')
        self.assertEqual((lista[0]['cuotas_atrasadas'], lista[0]['cruzo_hoy'], lista[0]['saldo']), (7.33, True, 980))
        self.assertEqual(self.codigos(ruta)['ABONAN_POCO']['severidad'], 'media')
        self.assertNotIn('ABONAN_POCO', self.codigos(self.ruta_a(fecha=(DIA - timedelta(days=1)).isoformat())))

    def test_vencidos_con_saldo(self):
        self.nuevo_recaudo(self.venta, DIA)
        ayer = self.nueva_venta(fecha=date(2026, 9, 1), fecha_vencimiento=DIA - timedelta(days=1))
        self.nuevo_recaudo(ayer, DIA)
        viejo = self.nueva_venta(fecha=date(2026, 6, 1), fecha_vencimiento=DIA - timedelta(days=30))
        self.nuevo_recaudo(viejo, DIA)
        self.nueva_venta(fecha=date(2026, 6, 1), fecha_vencimiento=DIA - timedelta(days=30), estado_venta='Perdida')
        self.nueva_venta(fecha=date(2026, 6, 1), fecha_vencimiento=DIA - timedelta(days=30), estado_venta='Pagado',
                         saldo_actual=0)
        ruta = self.ruta_a()
        self.assertEqual({f['venta_id'] for f in ruta['clientes']['vencidos_con_saldo']}, {ayer.id, viejo.id})
        self.assertEqual(ruta['clientes']['total_vencidos'], 2, 'pérdidas sin declaración y pagados no cuentan')
        self.assertEqual(self.codigos(ruta)['VENCIDO_CON_SALDO']['severidad'], 'alta')

    def test_vencido_con_3_dias_sin_abonar_es_posible_perdida_prioritaria(self):
        self.nuevo_recaudo(self.venta, DIA)
        hoy = self.nueva_venta(fecha=date(2026, 6, 1), fecha_vencimiento=DIA - timedelta(days=30), valor=2000)
        self.nuevo_recaudo(hoy, DIA - timedelta(days=3))           # hoy cumple 3 días completos sin abonar
        self.nuevo_recaudo(hoy, DIA - timedelta(days=1), valor=0)  # una visita sin pago no es abono
        abona = self.nueva_venta(fecha=date(2026, 6, 1), fecha_vencimiento=DIA - timedelta(days=5))
        self.nuevo_recaudo(abona, DIA - timedelta(days=1))         # vencido, pero sigue abonando
        antiguo = self.nueva_venta(fecha=date(2026, 6, 1), fecha_vencimiento=DIA - timedelta(days=20))
        self.nuevo_recaudo(antiguo, DIA - timedelta(days=10))      # ya estaba en posible pérdida
        ruta = self.ruta_a()
        c = ruta['clientes']
        self.assertEqual([f['venta_id'] for f in c['vencidos_sin_abonar']], [hoy.id])
        self.assertEqual((c['total_vencidos_sin_abonar'], c['saldo_vencidos_sin_abonar']), (2, 2400 + 1200))
        h = self.codigos(ruta)
        self.assertEqual((h['VENCIDO_SIN_ABONAR']['severidad'], h['VENCIDO_SIN_ABONAR']['datos']['cantidad']), ('alta', 1))
        self.assertEqual(h['VENCIDO_SIN_ABONAR']['datos']['clientes'][0]['dias_sin_abonar'], 3)
        # El mismo día no se repite como vencido de 30 días ni en el primer tramo sin abonar.
        self.assertNotIn(hoy.id, {f['venta_id'] for f in c['vencidos_con_saldo']})
        self.assertEqual(c['llegaron_al_primer_tramo'], 0)
        resumido = next(r for r in self.informe(resumido=1)['rutas'] if r['nombre'] == 'Ruta A')['clientes']
        self.assertNotIn(hoy.id, {f['venta_id'] for f in resumido['sin_abonar']})
        # Semanal: entran a posibles pérdidas y van primero; quien sigue abonando no.
        perdidas = self.semana()['posibles_perdidas']
        self.assertEqual(perdidas['vencidos_sin_abonar'], 2)
        self.assertEqual({p['venta_id'] for p in perdidas['lista'][:2]}, {hoy.id, antiguo.id})
        self.assertNotIn(abona.id, {p['venta_id'] for p in perdidas['lista']})

    def test_vencidos_sin_abonar_no_cuentan_domingos(self):
        jueves, sabado, domingo, lunes = date(2026, 10, 1), date(2026, 10, 3), date(2026, 10, 4), date(2026, 10, 5)
        self.assertEqual((jueves.weekday(), domingo.weekday()), (3, 6))
        v = self.nueva_venta(fecha=date(2026, 6, 1), fecha_vencimiento=date(2026, 9, 20))
        self.nuevo_recaudo(v, jueves)
        fila = lambda f: next(x for x in agente_informe._vencidos(self.ruta, f) if x['venta_id'] == v.id)
        self.assertEqual((fila(domingo)['dias_sin_abonar'], fila(domingo)['posible_perdida']), (2, False),
                         'viernes y sábado; el domingo no suma')
        self.assertEqual((fila(lunes)['dias_sin_abonar'], fila(lunes)['entro_hoy_a_posible_perdida']), (3, True))
        llega_sabado = self.nueva_venta(fecha=date(2026, 6, 1), fecha_vencimiento=date(2026, 9, 20))
        self.nuevo_recaudo(llega_sabado, date(2026, 9, 30))  # miércoles: jueves, viernes y sábado
        fila = lambda f: next(x for x in agente_informe._vencidos(self.ruta, f) if x['venta_id'] == llega_sabado.id)
        self.assertEqual((fila(sabado)['dias_sin_abonar'], fila(sabado)['entro_hoy_a_posible_perdida']), (3, True))
        self.assertEqual((fila(domingo)['dias_sin_abonar'], fila(domingo)['entro_hoy_a_posible_perdida']), (3, False),
                         'el domingo no se repite el aviso')
        self.assertEqual((fila(lunes)['dias_sin_abonar'], fila(lunes)['entro_hoy_a_posible_perdida']), (4, False))
        # Varias semanas: se descuenta un domingo por semana.
        self.assertEqual(agente_informe._dias_sin_abono_sin_domingos(date(2026, 9, 29), date(2026, 10, 10)), 9)

    def test_tramos_sin_abonar_no_cuentan_ni_repiten_el_domingo(self):
        sabado, domingo, lunes = date(2026, 10, 3), date(2026, 10, 4), date(2026, 10, 5)
        v = self.nueva_venta(fecha=date(2026, 9, 1))
        self.nuevo_recaudo(v, hace(7, sabado))  # llega a 7 el sábado
        fila = lambda f: next(x for x in agente_informe._sin_abonar(self.ruta, f) if x['venta_id'] == v.id)
        self.assertEqual((fila(sabado)['dias_sin_abonar'], fila(sabado)['tramo'], fila(sabado)['cruzo_hoy']), (7, 2, True))
        self.assertEqual((fila(domingo)['dias_sin_abonar'], fila(domingo)['cruzo_hoy']), (7, False),
                         'el domingo no suma ni repite el aviso del sábado')
        self.assertEqual((fila(lunes)['dias_sin_abonar'], fila(lunes)['cruzo_hoy']), (8, False))

    def test_ficha_de_cliente_cuenta_sin_domingos(self):
        hoy = DIA + timedelta(days=1)  # reloj fijo de las pruebas
        v = self.nueva_venta(fecha=date(2026, 9, 1))
        self.nuevo_recaudo(v, hace(8))
        respuesta = self.api_agente.get('/tiendas/agente/cliente/', {'buscar': v.cliente.nombres})
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        fila = next(c for c in respuesta.json()['creditos'] if c['venta_id'] == v.id)
        # Igual que la app (hoy sigue abierto: cuenta hasta ayer, el viernes DIA), menos los domingos.
        self.assertEqual(fila['dias_sin_abono'], 8)
        self.assertLess(fila['dias_sin_abono'], (hoy - hace(8)).days - 1, 'descuenta al menos un domingo')

    def test_vencido_semanal_sin_domingos_igual(self):
        semanal = self.nueva_venta(fecha=date(2026, 6, 1), fecha_vencimiento=date(2026, 9, 20), plazo='Semanal')
        self.nuevo_recaudo(semanal, date(2026, 10, 1))
        fila = next(x for x in agente_informe._vencidos(self.ruta, date(2026, 10, 5)) if x['venta_id'] == semanal.id)
        self.assertEqual((fila['dias_sin_abonar'], fila['posible_perdida']), (3, True))

    def test_vencido_semanal_tambien_cuenta_3_dias(self):
        self.nuevo_recaudo(self.venta, DIA)
        semanal = self.nueva_venta(fecha=date(2026, 6, 1), fecha_vencimiento=DIA - timedelta(days=2), plazo='Semanal')
        self.nuevo_recaudo(semanal, DIA - timedelta(days=4))
        fila = next(p for p in self.semana()['posibles_perdidas']['lista'] if p['venta_id'] == semanal.id)
        self.assertTrue(fila['vencido_sin_abonar'], 'vencido ya no tiene cuotas: aplica a todos los plazos')

    def test_saldo_historico_cuenta_lo_pagado_despues(self):
        pagado_hoy = self.nueva_venta(fecha=date(2026, 9, 1), estado_venta='Pagado', saldo_actual=0)
        self.nuevo_recaudo(pagado_hoy, hace(8))
        self.nuevo_recaudo(pagado_hoy, DIA + timedelta(days=1), valor=1100)
        fila = next(f for f in self.ruta_a()['clientes']['sin_abonar'] if f['venta_id'] == pagado_hoy.id)
        self.assertEqual((fila['saldo'], fila['dias_sin_abonar']), (1100, 8))

    # Informe semanal -----------------------------------------------------------
    def semana(self, **params):
        respuesta = self.api_agente.get('/tiendas/agente/semana/', params)
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        return next(r for r in respuesta.json()['rutas'] if r['nombre'] == 'Ruta A')

    def test_semana_requiere_token(self):
        self.assertEqual(APIClient().get('/tiendas/agente/semana/').status_code, 401)
        self.assertEqual(self.api_agente.post('/tiendas/agente/semana/', {}).status_code, 405)

    def test_semana_riesgo_deduplicado_y_posibles_perdidas(self):
        self.nuevo_recaudo(self.venta, DIA)
        perdida = self.nueva_venta(fecha=date(2026, 5, 1), fecha_vencimiento=DIA - timedelta(days=40))
        self.nuevo_recaudo(perdida, hace(61))  # 61 días sin abonar y vencido: una sola vez
        ruta = self.semana()
        riesgo = ruta['riesgo']['actual']
        self.assertEqual((riesgo['sin_abonar_30_o_mas']['creditos'], riesgo['vencidos_con_saldo']['creditos'],
                          riesgo['en_riesgo']['creditos'], riesgo['en_riesgo']['saldo']), (1, 1, 1, 1200))
        self.assertEqual(riesgo['en_riesgo']['pct_cartera'], round(1200 / (1200 + 1100) * 100, 1))
        self.assertEqual(ruta['riesgo']['hace_7_dias']['sin_abonar_30_o_mas']['creditos'], 1)
        p = ruta['posibles_perdidas']['lista'][0]
        self.assertEqual((p['venta_id'], p['dias_sin_abonar'], p['dias_pasado_el_plazo']), (perdida.id, 61, 40))
        self.assertEqual((ruta['desde'], ruta['hasta']), ((DIA - timedelta(days=6)).isoformat(), DIA.isoformat()))

    def test_semana_trabajadores_y_supervision(self):
        cuando = datetime(2026, 10, 8, 18, tzinfo=CHILE)
        r = self.nuevo_recaudo(self.venta, DIA - timedelta(days=4))
        self.movimiento(cuando, self.worker, origen_id=r.id)
        self.movimiento(cuando, self.worker, accion='REVERSA', delta=-100, origen_id=r.id)
        self.movimiento(cuando, self.admin, origen_id=999)
        moroso = self.nueva_venta(fecha=date(2026, 8, 1))
        self.nuevo_recaudo(moroso, DIA - timedelta(days=20))
        AlertaOperativa.objects.create(tipo='RIESGO_CARTERA', severidad='alta', clave_dedupe='s1', titulo='x',
                                       detalle='x', tienda_id_ref=self.ruta.id, venta_id_ref=moroso.id)
        ruta = self.semana()
        self.assertEqual([t['nombre'] for t in ruta['trabajadores']], ['worker-pruebas'], 'el admin no se evalúa')
        t = ruta['trabajadores'][0]
        self.assertEqual((t['abonos'], t['abonos_eliminados_o_rebajados'], t['monto_eliminado_o_rebajado'],
                          t['abonos_registrados_tarde']), (1, 1, 100, 1))
        s = ruta['supervision']
        self.assertEqual((s['alertas_sin_revisar'], s['morosos_sin_visita_en_la_semana']), (1, 1))
        self.assertEqual(ruta['cosecha_sin_dato_de_quien_presto']['creditos'], 1, 'creado_por nulo no se atribuye')

    def test_semana_no_cuenta_como_atendidas_las_cerradas_por_credito_pagado(self):
        from Tiendas.alertas_operativas import MOTIVO_CREDITO_PAGADO
        cuando = datetime(2026, 10, 8, 18, tzinfo=CHILE)
        revisada = AlertaOperativa.objects.create(tipo='VENTA_CON_ALERTAS', severidad='alta', clave_dedupe='a1',
            titulo='x', detalle='x', tienda_id_ref=self.ruta.id, venta_id_ref=self.venta.id, estado='revisada')
        sola = AlertaOperativa.objects.create(tipo='VENTA_CON_ALERTAS', severidad='alta', clave_dedupe='a2',
            titulo='x', detalle='x', tienda_id_ref=self.ruta.id, venta_id_ref=self.venta.id, estado='resuelta',
            datos={'resolucion': {'automatica': True, 'motivo': MOTIVO_CREDITO_PAGADO}})
        AlertaOperativa.objects.filter(pk__in=[revisada.pk, sola.pk]).update(actualizada=cuando)
        self.assertEqual(self.semana()['supervision']['alertas_atendidas_semana'], 1)

    def test_semana_no_escribe_ni_expone_datos(self):
        antes = (Venta.objects.count(), Recaudo.objects.count(), MovimientoCaja.objects.count())
        cuerpo = json.dumps(self.api_agente.get('/tiendas/agente/semana/').json())
        for dato in ('Dirección de prueba', 'telefono', 'identificacion', 'Ruta Ajena'):
            self.assertNotIn(dato, cuerpo)
        self.assertEqual(antes, (Venta.objects.count(), Recaudo.objects.count(), MovimientoCaja.objects.count()))

    # Rentabilidad ----------------------------------------------------------------
    def rentabilidad(self, **params):
        respuesta = self.api_agente.get('/tiendas/agente/rentabilidad/', params)
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        return next(r for r in respuesta.json()['rutas'] if r['nombre'] == 'Ruta A')

    def gasto(self, valor, tipo='Gasolina', fecha=DIA, comentario=''):
        tipo, _ = Tipo_Gasto.objects.get_or_create(tipo_gasto=tipo)
        return Gasto.objects.create(fecha=fecha, tipo_gasto=tipo, valor=valor, comentario=comentario,
                                    trabajador=self.perfil, tienda=self.ruta)

    def test_rentabilidad_requiere_token(self):
        self.assertEqual(APIClient().get('/tiendas/agente/rentabilidad/').status_code, 401)
        self.assertEqual(self.api_agente.post('/tiendas/agente/rentabilidad/', {}).status_code, 405)

    def test_interes_cobrado_cuadra_con_el_reporte_de_utilidad_de_la_app(self):
        v = self.nueva_venta(valor=1000, fecha=DIA - timedelta(days=20))  # interés pactado 200
        self.nuevo_recaudo(v, DIA - timedelta(days=10), valor=900)       # todo capital
        self.nuevo_recaudo(v, DIA - timedelta(days=3), valor=200)        # 100 capital + 100 interés
        self.nuevo_recaudo(v, DIA, valor=50)                             # interés
        self.nuevo_recaudo(v, DIA - timedelta(days=2), valor=0)          # visita: no suma
        ruta = self.rentabilidad()
        desde, hasta = DIA - timedelta(days=6), DIA
        app = self.api.get(f'/tiendas/reportes/utilidad/{desde}/{hasta}/t/{self.ruta.id}/')
        self.assertEqual(app.status_code, 200, app.content)
        filas = app.json() if isinstance(app.json(), list) else app.json().get('datos') or app.json().get('filas') or []
        interes_app = sum(f['interesesCobrados'] for f in filas)
        self.assertEqual((ruta['semana']['interes_cobrado'], ruta['semana']['capital_recuperado']), (150, 100))
        self.assertEqual(ruta['semana']['interes_cobrado'], interes_app)
        # Capital expuesto = valor - abonos reales, con piso 0: este crédito ya no expone capital;
        # el del fixture (1000 con 100 abonado) expone 900.
        self.assertEqual(ruta['capital']['en_cartera'], 900)

    def test_gastos_extraordinarios_ajustes_y_retiros(self):
        from Utilidades.models import Utilidad
        v = self.nueva_venta(valor=10000, fecha=DIA - timedelta(days=60))
        self.nuevo_recaudo(v, DIA - timedelta(days=50), valor=10000)    # recupera el capital
        for k in range(8):
            self.nuevo_recaudo(v, DIA - timedelta(weeks=k), valor=200)  # 200 de interés por semana
        for k in range(4):
            self.gasto(20, fecha=DIA - timedelta(weeks=k + 1))
        self.gasto(20)
        self.gasto(500, tipo='Sueldo Vendedor')                         # fijo: nunca extraordinario
        self.gasto(3000, tipo='Gastos Varios', comentario='inicial carro')
        self.gasto(400, tipo='Gastos Varios', comentario='Cuadre caja')
        Utilidad.objects.create(fecha=DIA, valor=100, trabajador=self.perfil, tienda=self.ruta)
        r = self.rentabilidad()
        s = r['semana']
        self.assertEqual((s['interes_cobrado'], s['gastos_operacion'], s['gastos_extraordinarios'],
                          s['ajustes_caja_como_gasto'], s['utilidad_operativa'], s['utilidad_neta'], s['retiros']),
                         (200, 520, 3000, 400, -320, -3320, 100), 'los retiros no restan utilidad')
        self.assertEqual(s['flujo_caja'], 200 - 520 - 3000 - 400 - 100)
        self.assertEqual([g['comentario'] for g in r['gastos_extraordinarios']], ['inicial carro'])
        self.assertEqual([g['comentario'] for g in r['ajustes_caja_como_gasto']], ['Cuadre caja'])
        codigos = {h['codigo'] for h in r['senales']}
        self.assertTrue({'SEMANA_EN_PERDIDA', 'GASTOS_EXTRAORDINARIOS', 'AJUSTE_CAJA_COMO_GASTO'} <= codigos, codigos)
        self.assertEqual(r['ultimas_4_semanas']['interes_cobrado'], 800)

    def test_caja_negativa_solo_cuando_pasa_a_negativa_o_empeora(self):
        def ajustes(*pasos):  # (cuando, delta) con saldos encadenados, como la bitácora real
            MovimientoCaja.objects.filter(tienda=self.ruta).delete()
            saldo = 0
            for cuando, delta in pasos:
                m = MovimientoCaja.objects.create(tienda=self.ruta, tienda_nombre='Ruta A', tipo='AJUSTE', accion='AJUSTE',
                                                  delta=delta, saldo_anterior=saldo, saldo_posterior=saldo + delta,
                                                  usuario=self.admin)
                MovimientoCaja.objects.filter(pk=m.pk).update(creado_en=cuando)
                saldo += delta
        # Hace una semana 500, ahora −200: pasa a negativa.
        ajustes((datetime(2026, 10, 1, 12, tzinfo=CHILE), 500), (datetime(2026, 10, 8, 12, tzinfo=CHILE), -700))
        codigos = {h['codigo']: h for h in self.rentabilidad()['senales']}
        self.assertEqual(codigos['CAJA_NEGATIVA']['severidad'], 'alta')
        # Ya era −100 y ahora −200: empeora.
        ajustes((datetime(2026, 9, 29, 12, tzinfo=CHILE), -100), (datetime(2026, 10, 8, 12, tzinfo=CHILE), -100))
        codigos = {h['codigo'] for h in self.rentabilidad()['senales']}
        self.assertIn('CAJA_NEGATIVA_EMPEORA', codigos)

    def test_caja_cuenta_cobros_por_su_fecha_aunque_se_registren_despues(self):
        from Tiendas.agente_rentabilidad import _caja_al
        v = self.nueva_venta(valor=1000, fecha=DIA - timedelta(days=20))
        r = self.nuevo_recaudo(v, DIA, valor=300)                     # cobro del 9, registrado el 10
        MovimientoCaja.objects.filter(tienda=self.ruta).delete()
        for cuando, delta, origen in ((datetime(2026, 10, 5, 12, tzinfo=CHILE), 1000, None),
                                      (datetime(2026, 10, 10, 9, tzinfo=CHILE), 300, r.pk)):
            saldo = MovimientoCaja.objects.filter(tienda=self.ruta).count() and 1000
            m = MovimientoCaja.objects.create(tienda=self.ruta, tienda_nombre='Ruta A',
                                              tipo='AJUSTE' if origen is None else 'RECAUDO', accion='AJUSTE' if origen is None else 'CREACION',
                                              delta=delta, saldo_anterior=saldo, saldo_posterior=saldo + delta,
                                              origen_tipo='' if origen is None else 'recaudos.recaudo', origen_id=origen)
            MovimientoCaja.objects.filter(pk=m.pk).update(creado_en=cuando)
        self.assertEqual(_caja_al(self.ruta, DIA), 1300)              # al cierre del 9 ya incluye el cobro
        self.assertEqual(_caja_al(self.ruta, DIA - timedelta(days=1)), 1000)
        self.assertIsNone(_caja_al(self.ruta, date(2026, 10, 3)))      # antes de la bitácora

    def test_retiros_mayores_a_la_utilidad(self):
        from Utilidades.models import Utilidad
        v = self.nueva_venta(valor=100, fecha=DIA - timedelta(days=40))
        self.nuevo_recaudo(v, DIA - timedelta(days=30), valor=100)
        self.nuevo_recaudo(v, DIA - timedelta(days=2), valor=20)
        Utilidad.objects.create(fecha=DIA - timedelta(days=1), valor=500, trabajador=self.perfil, tienda=self.ruta)
        r = self.rentabilidad()
        h = {x['codigo']: x for x in r['senales']}['RETIROS_SUPERAN_UTILIDAD']
        self.assertEqual((h['datos']['retiros'], h['datos']['utilidad_operativa']), (500, 20))
        self.assertEqual(r['semana']['utilidad_operativa'], 20, 'el retiro no resta utilidad')

    def test_ruta_en_perdida(self):
        v = self.nueva_venta(valor=100, fecha=DIA - timedelta(days=40))
        self.nuevo_recaudo(v, DIA - timedelta(days=30), valor=100)
        self.nuevo_recaudo(v, DIA - timedelta(days=2), valor=20)
        for k in range(4):
            self.gasto(50, tipo='Arriendo', fecha=DIA - timedelta(weeks=k))
        r = self.rentabilidad()
        self.assertEqual(r['veredicto'], 'en_perdida')
        self.assertEqual(r['senales'][0]['codigo'], 'RUTA_EN_PERDIDA')

    def caja_al(self, cuando, saldo):
        m = MovimientoCaja.objects.create(tienda=self.ruta, tienda_nombre='Ruta A', tipo='AJUSTE', accion='AJUSTE',
                                          delta=0, saldo_anterior=0, saldo_posterior=saldo, usuario=self.admin)
        MovimientoCaja.objects.filter(pk=m.pk).update(creado_en=cuando)

    def ruta_que_gana_200_por_semana(self):
        from Utilidades.models import Utilidad
        v = self.nueva_venta(valor=10000, fecha=DIA - timedelta(days=60), fecha_vencimiento=DIA + timedelta(days=30))
        self.nuevo_recaudo(v, DIA - timedelta(days=58), valor=10000)    # recupera el capital
        for k in range(8):
            self.nuevo_recaudo(v, DIA - timedelta(weeks=k), valor=200)  # 200 de interés por semana
        Utilidad.objects.create(fecha=DIA - timedelta(days=20), valor=300, trabajador=self.perfil, tienda=self.ruta)

    def test_retiro_sugerido_segun_meta_utilidad_retiros_y_caja(self):
        self.ruta_que_gana_200_por_semana()
        self.caja_al(datetime(2026, 10, 9, 12, tzinfo=CHILE), 100000)
        with self.settings(AGENTE_METAS_RETIRO={self.ruta.id: 1}):  # meta alcanzada: 75 %
            r = self.rentabilidad()['retiro']
        self.assertEqual((r['llego_a_la_meta'], r['pct_de_la_utilidad'], r['utilidad_8_semanas'],
                          r['retirado_8_semanas'], r['cupo_acumulado']), (True, 75, 1600, 300, 900))
        self.assertEqual((r['sugerido'], r['motivo']), (900, 'disponible'))
        r = self.rentabilidad()['retiro']                              # meta por defecto: 14 M, 50 %
        self.assertEqual((r['meta'], r['llego_a_la_meta'], r['pct_de_la_utilidad'], r['cupo_acumulado'], r['sugerido']),
                         (14000000, False, 50, 500, 500))

    def test_retiro_con_tope_de_caja_y_caja_negativa(self):
        self.ruta_que_gana_200_por_semana()
        self.caja_al(datetime(2026, 10, 9, 12, tzinfo=CHILE), 1000)
        r = self.rentabilidad()['retiro']
        self.assertEqual(r['caja_disponible'], 1000 - r['colchon_caja'])
        self.assertEqual((r['sugerido'], r['motivo']), (min(500, r['caja_disponible']), 'limitado_por_caja'))
        self.caja_al(datetime(2026, 10, 9, 13, tzinfo=CHILE), -50)
        r = self.rentabilidad()['retiro']
        self.assertEqual((r['sugerido'], r['motivo'], r['caja_disponible']), (0, 'caja_negativa', 0))

    def test_sin_retiro_si_la_ruta_no_gana_o_ya_se_retiro_de_mas(self):
        from Utilidades.models import Utilidad
        self.ruta_que_gana_200_por_semana()
        self.caja_al(datetime(2026, 10, 9, 12, tzinfo=CHILE), 100000)
        Utilidad.objects.create(fecha=DIA - timedelta(days=2), valor=2000, trabajador=self.perfil, tienda=self.ruta)
        r = self.rentabilidad()['retiro']
        self.assertEqual((r['sugerido'], r['cupo_acumulado'], r['semanas_para_recuperar_cupo']), (0, 800 - 2300, 15))
        self.assertEqual(r['motivo'], 'ya_se_retiro_el_cupo', 'la cartera no cayó más de 10 %: no es descapitalización')
        for k in range(4):
            self.gasto(500, tipo='Arriendo', fecha=DIA - timedelta(weeks=k))
        r = self.rentabilidad()['retiro']
        self.assertEqual((r['sugerido'], r['pct_de_la_utilidad'], r['motivo']), (0, 0, 'ruta_sin_utilidad'))

    def test_sin_retiro_si_un_extraordinario_se_comio_la_utilidad(self):
        self.ruta_que_gana_200_por_semana()
        self.caja_al(datetime(2026, 10, 9, 12, tzinfo=CHILE), 100000)
        self.gasto(5000, tipo='Gastos Varios', fecha=DIA - timedelta(weeks=6), comentario='compra carro')
        r = self.rentabilidad()['retiro']
        self.assertEqual((r['utilidad_8_semanas'], r['cupo_acumulado'], r['sugerido'], r['motivo']),
                         (1600 - 5000, -300, 0, 'sin_utilidad_8_semanas'))

    # Privacidad, solo lectura y costo ----------------------------------------
    def test_no_expone_datos_personales_ni_escribe(self):
        v = self.nueva_venta(valor=5000, fecha=DIA)
        self.nuevo_recaudo(v, DIA)
        antes = (Venta.objects.count(), Recaudo.objects.count(), MovimientoCaja.objects.count(),
                 AlertaOperativa.objects.count())
        cuerpo = json.dumps(self.informe())
        for dato in ('Dirección de prueba', 'telefono', 'identificacion', 'direccion', 'Ruta Ajena'):
            self.assertNotIn(dato, cuerpo)
        self.assertEqual(antes, (Venta.objects.count(), Recaudo.objects.count(), MovimientoCaja.objects.count(),
                                 AlertaOperativa.objects.count()))

    def test_consultas_acotadas_por_ruta(self):
        for k in range(15):
            v = self.nueva_venta(fecha=DIA - timedelta(days=k))
            self.nuevo_recaudo(v, DIA)
            self.nuevo_recaudo(v, DIA - timedelta(days=7))
        with CaptureQueriesContext(connection) as consultas:
            self.informe()
        self.assertLess(len(consultas), 80, f'{len(consultas)} consultas para 2 rutas')
