"""El cobrador solo registra, corrige o borra pagos y fallas de hoy (sábado 2026-10-10)."""
from datetime import date
from decimal import Decimal

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Recaudos.models import Recaudo
from Tiendas import test_suscripciones as fixtures
from Tiendas.models import MovimientoCaja

urlpatterns = fixtures.urlpatterns


@override_settings(ROOT_URLCONF=__name__)
class CobradorSoloHoyTests(TestCase):
    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.worker)

    def pagar(self, fecha, valor=60):
        return self.api.post(f'/recaudos/create/t/{self.ruta.pk}/',
                             {'venta': self.venta.pk, 'fecha_recaudo': fecha, 'valor_recaudo': valor}, format='json')

    def falla(self, fecha):
        return self.api.post(f'/recaudos/create/nopay/t/{self.ruta.pk}/', {
            'venta': self.venta.pk, 'fecha_recaudo': fecha,
            'visita_blanco': {'tipo_falla': 'Casa o Local Cerrado', 'comentario': ''}}, format='json')

    def assertRechazado(self, r):
        self.assertEqual((r.status_code, r.data.get('code')), (403, 'solo_hoy_cobrador'), r.data)
        self.assertIn('del día de hoy (10/10/2026)', r.data['error'])

    def test_pago_y_falla_solo_de_hoy(self):
        antes = (Recaudo.objects.count(), MovimientoCaja.objects.count())
        self.assertRechazado(self.pagar('2026-10-09'))
        self.assertRechazado(self.falla('2026-10-09'))
        self.assertEqual((Recaudo.objects.count(), MovimientoCaja.objects.count()), antes)
        self.assertEqual(self.pagar('2026-10-10').status_code, 200)
        self.assertEqual(self.falla('2026-10-10').status_code, 200)

    def test_no_corrige_ni_borra_dias_anteriores_ni_mueve_la_fecha(self):
        viejo = Recaudo.objects.create(tienda=self.ruta, venta=self.venta, fecha_recaudo=date(2026, 10, 9), valor_recaudo=Decimal('60'))
        self.assertRechazado(self.api.put(f'/recaudos/{viejo.pk}/update/', {'fecha_recaudo': '2026-10-10', 'valor_recaudo': 50}, format='json'))
        self.assertRechazado(self.api.delete(f'/recaudos/{viejo.pk}/delete/'))
        self.assertTrue(Recaudo.objects.filter(pk=viejo.pk, valor_recaudo=60).exists())
        hoy = Recaudo.objects.get(pk=self.pagar('2026-10-10').data['id'])
        self.assertRechazado(self.api.put(f'/recaudos/{hoy.pk}/update/', {'fecha_recaudo': '2026-10-09', 'valor_recaudo': 60}, format='json'))
        self.assertEqual(self.api.put(f'/recaudos/{hoy.pk}/update/', {'fecha_recaudo': '2026-10-10', 'valor_recaudo': 50}, format='json').status_code, 200)
        self.assertEqual(self.api.delete(f'/recaudos/{hoy.pk}/delete/').status_code, 200)

    def test_el_administrador_sigue_registrando_dias_anteriores(self):
        self.api.force_authenticate(self.admin)
        self.assertEqual(self.pagar('2026-10-09').status_code, 200)
        self.assertEqual(self.falla('2026-10-08').status_code, 200)
