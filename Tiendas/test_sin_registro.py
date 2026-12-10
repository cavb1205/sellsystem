"""Créditos sin registro de un día (datos ficticios, SQLite, sin red). Hoy: sábado 2026-10-10.

Fixture: Ruta A con un crédito diario del 2026-10-01 (1000 al 20 % en 20 cuotas → cuota 60) y un
abono de 100 el 2-oct (queda 40 a favor).
"""
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Recaudos.models import Recaudo, Visita_Blanco
from Tiendas import test_suscripciones as fixtures
from Tiendas.models import Cierre_Caja
from Tiendas.sin_registro import ultimo_dia_de_cobro

urlpatterns = fixtures.urlpatterns


@override_settings(ROOT_URLCONF=__name__)
class SinRegistroTests(TestCase):
    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def consultar(self, fecha='2026-10-09', usuario=None):
        if usuario:
            self.api.force_authenticate(usuario)
        return self.api.get(f'/tiendas/sin-registro/{fecha}/t/{self.ruta.pk}/')

    def registrar(self, fecha, valor):
        falla = None if valor else Visita_Blanco.objects.create(tipo_falla='Casa o Local Cerrado')
        Recaudo.objects.create(tienda=self.ruta, venta=self.venta, fecha_recaudo=fecha, valor_recaudo=valor, visita_blanco=falla)

    def test_credito_con_cuota_sin_pago_ni_falla(self):
        r = self.consultar()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['fecha'], r.data['cantidad'], r.data['pendiente']), ('2026-10-09', 1, '60.00'))
        self.assertEqual(r.data['creditos'][0]['venta_id'], self.venta.pk)
        self.assertEqual(r.data['creditos'][0]['cliente'], 'Cliente Prueba')

    def test_un_pago_o_una_falla_lo_sacan_de_la_lista(self):
        self.registrar(date(2026, 10, 9), 0)
        self.assertEqual(self.consultar().data['cantidad'], 0)
        self.assertEqual(self.consultar('2026-10-08').data['cantidad'], 1)
        self.registrar(date(2026, 10, 8), 60)
        self.assertEqual(self.consultar('2026-10-08').data['cantidad'], 0)

    def test_domingo_y_credito_adelantado_no_cuentan(self):
        domingo = self.consultar('2026-10-04').data
        self.assertEqual((domingo['cantidad'], domingo['dia_sin_cobro']), (0, True))
        self.assertFalse(self.consultar().data['dia_sin_cobro'])
        self.registrar(date(2026, 10, 8), 500)                                       # pagó varias cuotas
        self.assertEqual(self.consultar().data['cantidad'], 0)

    def test_permisos_y_fechas(self):
        self.assertEqual(self.consultar('2026-10-11').status_code, 400)
        self.assertEqual(self.consultar('ayer').status_code, 400)
        self.assertEqual(self.consultar(usuario=self.worker).status_code, 200)       # el cobrador de la ruta
        self.assertEqual(self.consultar(usuario=User.objects.create_user('ajeno', is_staff=True)).status_code, 403)

    def test_resumen_del_cierre_trae_los_sin_registro(self):
        r = self.api.get(f'/tiendas/cierre/resumen/2026-10-09/t/{self.ruta.pk}/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['sin_registro']['fecha'], r.data['sin_registro']['cantidad']), ('2026-10-09', 1))

    def test_dashboard_avisa_del_ultimo_dia_de_cobro(self):
        r = self.api.get(f'/tiendas/dashboard/alertas/t/{self.ruta.pk}/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['sin_registro']['fecha'], r.data['sin_registro']['cantidad']), ('2026-10-09', 1))
        self.assertIn('grupos', r.data)
        self.assertEqual(ultimo_dia_de_cobro(date(2026, 10, 12)), date(2026, 10, 10))  # lunes → sábado
        self.assertEqual(ultimo_dia_de_cobro(date(2026, 10, 10)), date(2026, 10, 9))

    def test_no_escribe(self):
        antes = (Recaudo.objects.count(), self.venta.__class__.objects.count())
        self.consultar()
        self.api.get(f'/tiendas/dashboard/alertas/t/{self.ruta.pk}/')
        self.assertEqual((Recaudo.objects.count(), self.venta.__class__.objects.count()), antes)


@override_settings(ROOT_URLCONF=__name__)
class CierreCobradorTests(TestCase):
    """El cobrador no cierra la caja de hoy (sábado 2026-10-10) con clientes sin pago ni falla."""
    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)
        self.api = APIClient()

    def cerrar(self, usuario):
        self.api.force_authenticate(usuario)
        return self.api.post(f'/tiendas/cierre/post/2026-10-10/t/{self.ruta.pk}/')

    def test_cobrador_bloqueado_con_mensaje_claro(self):
        resumen = self.api
        resumen.force_authenticate(self.worker)
        info = resumen.get(f'/tiendas/cierre/resumen/2026-10-10/t/{self.ruta.pk}/').data['validacion_cierre']
        self.assertEqual((info['puede_registrar'], info['codigo'], info['pendientes_por_liquidar']), (False, 'pendientes_por_liquidar', 1))
        self.assertIn('falta 1 cliente por liquidar hoy', info['mensaje'])
        r = self.cerrar(self.worker)
        self.assertEqual((r.status_code, r.data['code']), (409, 'pendientes_por_liquidar'))
        self.assertIn('Registra en Liquidar el pago o la falla', r.data['error'])
        self.assertFalse(Cierre_Caja.objects.filter(tienda=self.ruta).exists())

    def test_con_la_falla_registrada_el_cobrador_cierra(self):
        falla = Visita_Blanco.objects.create(tipo_falla='Casa o Local Cerrado')
        Recaudo.objects.create(tienda=self.ruta, venta=self.venta, fecha_recaudo=date(2026, 10, 10), valor_recaudo=0, visita_blanco=falla)
        self.assertEqual(self.cerrar(self.worker).status_code, 200)

    def test_el_administrador_no_queda_bloqueado(self):
        self.assertEqual(self.cerrar(self.admin).status_code, 200)
