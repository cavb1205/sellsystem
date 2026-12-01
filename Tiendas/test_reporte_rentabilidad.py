"""Reporte de rentabilidad de la app (datos ficticios, SQLite, sin red). Hoy en la ruta: 2026-10-10."""
import json
from datetime import date, datetime, timedelta, timezone

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Gastos.models import Gasto, Tipo_Gasto
from Recaudos.models import Recaudo
from Tiendas import test_suscripciones as fixtures
from Tiendas.agente_rentabilidad import rentabilidad_ruta
from Tiendas.models import MovimientoCaja
from Trabajadores.models import Perfil
from Utilidades.models import Utilidad
from Ventas.models import Venta

urlpatterns = fixtures.urlpatterns
HASTA = date(2026, 10, 9)


@override_settings(ROOT_URLCONF=__name__)
class ReporteRentabilidadTests(TestCase):
    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)
        perfil = Perfil.objects.get(trabajador=self.worker)
        # Crédito de 1000 al 20 % ya recuperado en capital y con interés cobrado en el período.
        venta = Venta.objects.create(tienda=self.ruta, cliente=self.cliente, fecha_venta=date(2026, 8, 20),
                                     valor_venta=1000, interes=20, cuotas=20, saldo_actual=50)
        for fecha, valor in ((date(2026, 9, 1), 900), (date(2026, 9, 20), 150), (date(2026, 10, 6), 100)):
            Recaudo.objects.create(tienda=self.ruta, venta=venta, fecha_recaudo=fecha, valor_recaudo=valor)
        tipo, _ = Tipo_Gasto.objects.get_or_create(tipo_gasto='Arriendo')  # nunca extraordinario
        Gasto.objects.create(fecha=date(2026, 10, 5), tipo_gasto=tipo, valor=30, comentario='', trabajador=perfil,
                             tienda=self.ruta)
        Utilidad.objects.create(fecha=date(2026, 10, 7), valor=40, trabajador=perfil, tienda=self.ruta)

    def consultar(self, fecha='2026-10-09', ruta=None, usuario='admin'):
        if usuario != 'admin':
            self.api.force_authenticate(usuario)
        return self.api.get(f'/tiendas/reportes/rentabilidad/{fecha}/t/{(ruta or self.ruta).pk}/')

    def test_mismas_cifras_que_el_informe_de_rentabilidad(self):
        res = self.consultar()
        self.assertEqual(res.status_code, 200, res.data)
        agente = rentabilidad_ruta(self.ruta, HASTA, None)
        for clave in ('interes_cobrado', 'gastos_operacion', 'utilidad_operativa', 'utilidad_neta', 'retiros', 'flujo_caja'):
            self.assertEqual(res.data['ultimas_4_semanas'][clave], agente['ultimas_4_semanas'][clave], clave)
        self.assertEqual(res.data['capital'], agente['capital'])
        self.assertEqual(res.data['rentabilidad']['mensual_pct'], agente['rentabilidad']['mensual_pct'])
        self.assertEqual(len(res.data['serie']), 8)
        self.assertEqual(res.data['serie'][0]['hasta'], '2026-10-09')
        self.assertEqual(res.data['contexto']['desde'], '2026-08-15')

    def test_interes_cobrado_es_el_del_reporte_de_utilidad(self):
        r = self.consultar().data['ultimas_4_semanas']
        desde = HASTA - timedelta(weeks=4) + timedelta(days=1)
        filas = self.api.get(f'/tiendas/reportes/utilidad/{desde}/{HASTA}/t/{self.ruta.pk}/').data
        self.assertEqual(r['interes_cobrado'], sum(f['interesesCobrados'] for f in filas))
        self.assertEqual((r['interes_cobrado'], r['gastos_operacion'], r['utilidad_operativa'], r['retiros']),
                         (150, 30, 120, 40), 'los retiros no restan utilidad')

    def test_no_expone_criterios_personales(self):
        cuerpo = json.dumps(self.consultar().data)
        for clave in ('retiro', 'sugerido', 'veredicto', 'senales', 'minima_esperada_pct', 'meta', 'registra_administrador'):
            self.assertNotIn(f'"{clave}"', cuerpo, clave)

    def test_valida_fecha(self):
        self.assertEqual(self.consultar('2026-10-11').status_code, 400)
        self.assertEqual(self.consultar('ayer').status_code, 400)
        self.assertEqual(self.consultar('2026-10-10').status_code, 200)

    def test_solo_administradores_de_la_ruta(self):
        ajeno = User.objects.create_user('admin-ajeno', is_staff=True)
        self.assertEqual(self.consultar(usuario=self.worker).status_code, 403)
        self.assertEqual(self.consultar(usuario=ajeno).status_code, 403)
        self.assertEqual(self.consultar(usuario=self.root).status_code, 200)
        self.api.force_authenticate(None)
        self.assertIn(self.consultar(usuario=None).status_code, (401, 403))

    def test_ruta_vencida_por_correccion_no_consulta(self):
        self.tm.vencida_manualmente = True
        self.tm.save(update_fields=['vencida_manualmente'])
        res = self.consultar()
        self.assertEqual((res.status_code, res.data['code']), (403, 'membresia_vencida_manual'))

    def test_no_escribe(self):
        antes = (Recaudo.objects.count(), Venta.objects.count(), MovimientoCaja.objects.count(), Gasto.objects.count())
        self.consultar()
        self.assertEqual((Recaudo.objects.count(), Venta.objects.count(), MovimientoCaja.objects.count(),
                          Gasto.objects.count()), antes)


@override_settings(ROOT_URLCONF=__name__)
class CuadreCajaTests(TestCase):
    """Bitácora ficticia; ventana 2026-09-12 → 2026-10-09 en America/Santiago (UTC−3 en esas fechas)."""

    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)
        self.saldo = 0
        for cuando, tipo, accion, delta in (
            ('2026-09-01T15:00Z', 'RECAUDO', 'CREACION', 1000),   # antes del período
            ('2026-09-15T15:00Z', 'VENTA', 'CREACION', -600),
            ('2026-09-20T15:00Z', 'RECAUDO', 'CREACION', 480),    # domingo: entra igual a la caja
            ('2026-09-20T16:00Z', 'RECAUDO', 'REVERSA', -30),
            ('2026-10-05T15:00Z', 'GASTO', 'CREACION', -30),
            ('2026-10-07T15:00Z', 'UTILIDAD', 'CREACION', -40),
            ('2026-10-08T15:00Z', 'APORTE', 'CREACION', 100),
            ('2026-10-10T02:30Z', 'AJUSTE', 'AJUSTE', 5),         # 9 de octubre, 23:30 en la ruta
            ('2026-10-10T15:00Z', 'RECAUDO', 'CREACION', 50),     # después del período
        ):
            self.mover(cuando, tipo, accion, delta)

    def mover(self, cuando, tipo, accion, delta):
        m = MovimientoCaja.objects.create(tienda=self.ruta, tienda_nombre='Ruta A', tipo=tipo, accion=accion, delta=delta,
                                          saldo_anterior=self.saldo, saldo_posterior=self.saldo + delta)
        self.saldo += delta
        MovimientoCaja.objects.filter(pk=m.pk).update(creado_en=datetime.fromisoformat(cuando.replace('Z', '+00:00')))

    def caja(self):
        res = self.api.get(f'/tiendas/reportes/rentabilidad/2026-10-09/t/{self.ruta.pk}/')
        self.assertEqual(res.status_code, 200, res.data)
        return res.data['caja']

    def test_cuadra_inicio_entradas_salidas_y_final(self):
        c = self.caja()
        self.assertEqual((c['desde'], c['hasta'], c['parcial'], c['sin_historial']), ('2026-09-12', '2026-10-09', False, False))
        self.assertEqual((c['inicial'], c['final'], c['variacion']), (1000, 885, -115))
        self.assertEqual(c['entradas'], {'cobrado': 450, 'aportes': 100})
        self.assertEqual(c['salidas'], {'prestado': 600, 'gastos': 30, 'retiros': 40})
        self.assertEqual((c['ajustes'], c['correcciones']), (5, {'movimientos': 2, 'neto': -25}))
        self.assertEqual((c['cuadra'], c['diferencia']), (True, 0))

    def test_caja_ociosa_en_dias_de_cobro_sin_domingos(self):
        o = self.caja()['ociosa']
        self.assertEqual((o['dias_de_cobro'], o['cobro_diario_promedio']), (24, 18.75))
        self.assertEqual(o['dias_de_cobro_en_caja_al_final'], 47.2)          # 885 / 18,75
        self.assertEqual(o['caja_promedio_al_cierre'], 783.39)               # 21.935 / 28 días
        self.assertEqual(o['dias_de_cobro_en_caja_promedio'], 41.8)

    def test_historial_que_empieza_dentro_del_periodo(self):
        MovimientoCaja.objects.filter(creado_en__lt=datetime(2026, 9, 12, tzinfo=timezone.utc)).delete()
        c = self.caja()
        self.assertEqual((c['parcial'], c['historial_desde'], c['inicial'], c['final']), (True, '2026-09-15', 1000, 885))
        self.assertEqual(c['ociosa']['dias_de_cobro'], 22)

    def test_ruta_sin_bitacora(self):
        MovimientoCaja.objects.all().delete()
        self.assertEqual(self.caja(), {'desde': '2026-09-12', 'hasta': '2026-10-09', 'sin_historial': True})
