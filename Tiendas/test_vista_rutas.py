"""Todas mis rutas y semanas de Rentabilidad (datos ficticios, SQLite, sin red). Hoy: sábado 2026-10-10.

Fixture: admin-pruebas administra Ruta A (901, con un crédito del 2026-10-01) y Ruta B (902).
"""
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Recaudos.models import Recaudo
from Tiendas import test_suscripciones as fixtures
from Tiendas.models import MovimientoCaja, Tienda_Administrador, Tienda_Membresia
from Trabajadores.models import Perfil
from Utilidades.models import Utilidad
from Ventas.models import Venta

urlpatterns = fixtures.urlpatterns


@override_settings(ROOT_URLCONF=__name__)
class VistaRutasTests(TestCase):
    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def rutas(self):
        res = self.api.get('/tiendas/reportes/mis-rutas/')
        self.assertEqual(res.status_code, 200, res.data)
        return res.data['rutas']

    def test_una_fila_por_ruta_administrada_con_las_cifras_de_rentabilidad(self):
        filas = self.rutas()
        self.assertEqual([f['nombre'] for f in filas], ['Ruta A', 'Ruta B'])
        a = filas[0]
        self.assertEqual(a['hasta'], '2026-10-09')            # último día completo
        for clave in ('rentabilidad_mensual_pct', 'utilidad_4', 'retiros_8', 'prestado_4', 'capital', 'caja',
                      'con_atraso_pct', 'avisos'):
            self.assertIn(clave, a)
        self.assertEqual(a['capital']['hoy'], 900.0)          # 1000 prestado − 100 abonado (capital primero)
        self.assertEqual(a['con_atraso_pct'], 100.0)          # el crédito del fixture dejó de pagar
        rent = self.api.get(f'/tiendas/reportes/rentabilidad/2026-10-09/t/{self.ruta.pk}/').data
        self.assertEqual(a['rentabilidad_mensual_pct'], rent['rentabilidad']['mensual_pct'])
        self.assertEqual(a['utilidad_4'], rent['ultimas_4_semanas']['utilidad_neta'])

    def test_avisa_cuando_se_retira_mas_de_lo_que_gana(self):
        perfil = Perfil.objects.get(trabajador=self.worker)
        Utilidad.objects.create(fecha=date(2026, 10, 5), valor=500, trabajador=perfil, tienda=self.ruta)
        a = self.rutas()[0]
        self.assertIn('retira_mas', a['avisos'])
        self.assertEqual(a['retiros_8'], 500.0)

    def test_solo_rutas_propias_activas_no_archivadas_ni_bloqueadas(self):
        Tienda_Membresia.objects.filter(tienda=self.otra).update(archivada=True)
        self.assertEqual([f['nombre'] for f in self.rutas()], ['Ruta A'])
        Tienda_Membresia.objects.filter(tienda=self.otra).update(archivada=False, vencida_manualmente=True)
        self.assertEqual([f['nombre'] for f in self.rutas()], ['Ruta A'])
        self.api.force_authenticate(self.worker)
        self.assertEqual(self.rutas(), [])
        self.api.force_authenticate(User.objects.create_user('ajeno', is_staff=True))
        self.assertEqual(self.rutas(), [])
        sin_rol = User.objects.create_user('vinculado-sin-rol')       # vinculado pero no es administrador
        Tienda_Administrador.objects.create(tienda=self.ruta, administrador=sin_rol)
        self.api.force_authenticate(sin_rol)
        self.assertEqual(self.rutas(), [])
        self.api.force_authenticate(None)
        self.assertIn(self.api.get('/tiendas/reportes/mis-rutas/').status_code, (401, 403))

    def test_no_escribe(self):
        antes = (Recaudo.objects.count(), Venta.objects.count(), MovimientoCaja.objects.count())
        self.rutas()
        self.assertEqual((Recaudo.objects.count(), Venta.objects.count(), MovimientoCaja.objects.count()), antes)

    def test_rentabilidad_con_12_y_26_semanas(self):
        url = f'/tiendas/reportes/rentabilidad/2026-10-09/t/{self.ruta.pk}/'
        for semanas in (8, 12, 26):
            with self.subTest(semanas=semanas):
                res = self.api.get(url, {'semanas': semanas})
                self.assertEqual(res.status_code, 200, res.data)
                self.assertEqual((len(res.data['serie']), res.data['contexto']['semanas']), (semanas, semanas))
                self.assertEqual(res.data['serie'][0]['hasta'], '2026-10-09')
                self.assertEqual(res.data['serie'][1]['hasta'], '2026-10-02')
        serie = self.api.get(url, {'semanas': 12}).data['serie']
        self.assertEqual((serie[0]['capital_en_cartera'], serie[-1]['capital_en_cartera']), (900.0, 0.0))
        self.assertEqual(serie[-1]['hasta'], '2026-07-24')
        for malo in ('9', 'abc', '²'):
            self.assertEqual(self.api.get(url, {'semanas': malo}).status_code, 400)
