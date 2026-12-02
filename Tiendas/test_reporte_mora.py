"""Evolución de la mora (datos ficticios, SQLite, sin red).

Ruta de prueba: crédito diario del 2026-10-01 (total 1200, saldo 1100) con abono de 100 el
2026-10-02. Hoy en la ruta es el sábado 2026-10-10; el 2026-10-04 es domingo.
"""
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Recaudos.models import Recaudo
from Tiendas import test_suscripciones as fixtures
from Tiendas.models import MovimientoCaja
from Ventas.models import Venta

urlpatterns = fixtures.urlpatterns


@override_settings(ROOT_URLCONF=__name__)
class ReporteMoraTests(TestCase):
    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def consultar(self, fecha='2026-10-09', semanas=None, usuario='admin'):
        if usuario != 'admin':
            self.api.force_authenticate(usuario)
        extra = f'?semanas={semanas}' if semanas is not None else ''
        return self.api.get(f'/tiendas/reportes/mora/{fecha}/t/{self.ruta.pk}/{extra}')

    def foto(self, fecha='2026-10-09'):
        res = self.consultar(fecha, semanas=2)
        self.assertEqual(res.status_code, 200, res.data)
        return res.data['fotos'][0]

    def grupo(self, foto, clave):
        return foto['grupos'][clave]

    def test_credito_sin_abonar_es_dejo_de_pagar(self):
        f = self.foto()
        # Del 2026-10-03 al 09 sin abono: 7 días menos el domingo = 6 → dejó de pagar (diario: 3 o más).
        self.assertEqual((self.grupo(f, 'dejo_de_pagar')['creditos'], self.grupo(f, 'dejo_de_pagar')['saldo']), (1, '1100.00'))
        self.assertEqual((f['cartera']['saldo'], self.grupo(f, 'dejo_de_pagar')['pct']), ('1100.00', 100.0))
        self.assertEqual((self.grupo(f, 'al_dia')['creditos'], f['mas_30_sin_abonar']['pct']), (0, 0.0))

    def test_abono_reciente_deja_al_dia_y_la_foto_usa_el_saldo_de_ese_dia(self):
        Recaudo.objects.create(tienda=self.ruta, venta=self.venta, fecha_recaudo=date(2026, 10, 8), valor_recaudo=50)
        Venta.objects.filter(pk=self.venta.pk).update(saldo_actual=1050)
        hoy = self.consultar('2026-10-09', semanas=2).data['fotos']
        self.assertEqual((hoy[0]['grupos']['al_dia']['creditos'], hoy[0]['cartera']['saldo']), (1, '1050.00'))
        # La foto de una semana antes reconstruye el saldo de ese día: 1050 + 50 cobrados después.
        self.assertEqual((hoy[1]['fecha'], hoy[1]['cartera']['saldo']), ('2026-10-02', '1100.00'))

    def test_atrasado_que_sigue_abonando(self):
        # Cuota 60; abona 30 en cada jornada del 1 al 9 (sin domingo) → debe varias cuotas pero abona.
        Recaudo.objects.filter(venta=self.venta).delete()
        dias = [date(2026, 10, d) for d in range(1, 10) if date(2026, 10, d).weekday() != 6]
        for d in dias:
            Recaudo.objects.create(tienda=self.ruta, venta=self.venta, fecha_recaudo=d, valor_recaudo=30)
        Venta.objects.filter(pk=self.venta.pk).update(saldo_actual=1200 - 30 * len(dias))
        f = self.foto()
        self.assertEqual(self.grupo(f, 'atrasado')['creditos'], 1)
        self.assertEqual(self.grupo(f, 'dejo_de_pagar')['creditos'], 0)

    def test_credito_viejo_es_fecha_final_pasada_y_mas_de_30_dias(self):
        viejo = Venta.objects.create(tienda=self.ruta, cliente=self.cliente, fecha_venta=date(2026, 6, 1),
                                     valor_venta=500, interes=20, cuotas=20, saldo_actual=600,
                                     fecha_vencimiento=date(2026, 6, 25))
        f = self.foto()
        self.assertEqual((self.grupo(f, 'vencido')['creditos'], self.grupo(f, 'vencido')['saldo']), (1, '600.00'))
        self.assertEqual((self.grupo(f, 'dejo_de_pagar')['creditos'], f['cartera']['saldo']), (1, '1700.00'))
        self.assertEqual((f['mas_30_sin_abonar']['saldo'], f['mas_30_sin_abonar']['pct']), ('600.00', round(600 / 1700 * 100, 1)))
        suma = sum(float(g['saldo']) for g in f['grupos'].values())
        self.assertEqual(suma, 1700.0)
        self.assertTrue(viejo.pk)

    def test_semanas_y_orden(self):
        res = self.consultar('2026-10-09')
        self.assertEqual(len(res.data['fotos']), 12)
        self.assertEqual([f['fecha'] for f in res.data['fotos'][:3]], ['2026-10-09', '2026-10-02', '2026-09-25'])
        antes = res.data['fotos'][2]
        self.assertEqual((antes['cartera']['creditos'], antes['grupos']['dejo_de_pagar']['pct']), (0, None))  # aún no existía
        self.assertEqual(res.data['version'], 2)

    def test_valida_parametros(self):
        for fecha, semanas in (('2026-10-11', None), ('ayer', None), ('2026-10-09', 1), ('2026-10-09', 27),
                               ('2026-10-09', 'abc'), ('2026-10-09', '²')):
            with self.subTest(fecha=fecha, semanas=semanas):
                self.assertEqual(self.consultar(fecha, semanas).status_code, 400)
        self.assertEqual(self.consultar('2026-10-10', 26).status_code, 200)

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
        antes = (Recaudo.objects.count(), Venta.objects.count(), MovimientoCaja.objects.count())
        self.consultar()
        self.assertEqual((Recaudo.objects.count(), Venta.objects.count(), MovimientoCaja.objects.count()), antes)
