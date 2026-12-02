"""Cosechas por mes de origen (datos ficticios, SQLite, sin red).

Fixture: crédito diario del 2026-10-01 (capital 1000, 20 %, saldo 1100) con abono de 100 el
2026-10-02. Hoy en la ruta es el sábado 2026-10-10.
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Recaudos.models import Recaudo
from Tiendas import test_suscripciones as fixtures
from Tiendas.models import MovimientoCaja
from Tiendas.reporte_cosechas import CAPITAL
from Ventas.models import Venta

urlpatterns = fixtures.urlpatterns


@override_settings(ROOT_URLCONF=__name__)
class ReporteCosechasTests(TestCase):
    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def consultar(self, meses=None, usuario='admin'):
        if usuario != 'admin':
            self.api.force_authenticate(usuario)
        extra = f'?meses={meses}' if meses is not None else ''
        return self.api.get(f'/tiendas/reportes/cosechas/t/{self.ruta.pk}/{extra}')

    def cosechas(self, meses=3):
        res = self.consultar(meses)
        self.assertEqual(res.status_code, 200, res.data)
        return {c['mes']: c for c in res.data['cosechas']}

    def credito(self, fecha, valor, saldo, estado='Vigente', **extra):
        return Venta.objects.create(tienda=self.ruta, cliente=self.cliente, fecha_venta=fecha, valor_venta=valor,
                                    interes=20, cuotas=20, saldo_actual=saldo, estado_venta=estado, **extra)

    def abonar(self, venta, fecha, valor, renovacion=False):
        Recaudo.objects.create(tienda=self.ruta, venta=venta, fecha_recaudo=fecha, valor_recaudo=valor,
                               es_renovacion=renovacion)

    def test_credito_activo_en_mora(self):
        c = self.cosechas()['2026-10']
        n = c['nuevos']
        self.assertTrue(c['en_curso'])
        self.assertEqual((n['creditos'], n['capital'], n['cobrado'], n['capital_recuperado'], n['capital_dejo_de_pagar']),
                         (1, '1000.00', '100.00', '100.00', '900.00'))
        self.assertEqual((n['pct']['recuperado'], n['pct']['con_atraso'], n['pct']['pendiente']), (10.0, 90.0, 90.0))
        self.assertEqual((n['interes_cobrado'], n['resultado'], n['saldo_activo']), ('0.00', '0.00', '1100.00'))
        self.assertEqual(c['renovaciones']['creditos'], 0)
        self.assertIsNone(c['renovaciones']['pct']['recuperado'])
        self.assertEqual(c['total']['capital'], '1000.00')

    def test_renovacion_cierra_la_cosecha_vieja_y_cuenta_aparte_en_la_nueva(self):
        vieja = self.credito(date(2026, 9, 1), 500, 0, 'Pagado')
        self.abonar(vieja, date(2026, 9, 10), 300)
        self.abonar(vieja, date(2026, 10, 5), 300, renovacion=True)
        nueva = self.credito(date(2026, 10, 5), 300, 0, 'Pagado', origen_renovacion=vieja, tipo_origen='Renovacion')
        self.abonar(nueva, date(2026, 10, 9), 360)
        c = self.cosechas()
        sep = c['2026-09']['nuevos']
        self.assertEqual((sep['renovados'], sep['capital_recuperado'], sep['capital_renovado'], sep['cobrado']),
                         (1, '300.00', '200.00', '300.00'))
        self.assertEqual((sep['pct']['renovado'], sep['pct']['perdido']), (40.0, 0.0))
        ren = c['2026-10']['renovaciones']
        self.assertEqual((ren['creditos'], ren['pagados'], ren['capital'], ren['interes_cobrado'], ren['resultado']),
                         (1, 1, '300.00', '60.00', '60.00'))
        self.assertEqual(ren['pct']['interes_cobrado'], 100.0)
        self.assertEqual(c['2026-10']['total']['capital'], '1300.00')
        self.assertFalse(c['2026-09']['en_curso'])

    def test_perdida_resta_el_capital_no_recuperado(self):
        perdida = self.credito(date(2026, 9, 3), 400, 380, 'Perdida')
        self.abonar(perdida, date(2026, 9, 4), 100)
        n = self.cosechas()['2026-09']['nuevos']
        self.assertEqual((n['perdidos'], n['capital_perdido'], n['resultado']), (1, '300.00', '-300.00'))
        self.assertEqual((n['pct']['perdido'], n['pct']['resultado']), (75.0, -75.0))

    def test_vencido_y_pagado_con_descuento(self):
        self.credito(date(2026, 8, 1), 500, 600, fecha_vencimiento=date(2026, 9, 1))
        descuento = self.credito(date(2026, 8, 2), 1000, 0, 'Pagado')
        self.abonar(descuento, date(2026, 8, 20), 800)
        n = self.cosechas()['2026-08']['nuevos']
        self.assertEqual((n['capital_vencido'], n['capital_dejo_de_pagar'], n['capital_otros_cerrados']),
                         ('500.00', '0.00', '200.00'))
        self.assertEqual((n['pct']['con_atraso'], n['pct']['perdido'], n['resultado']), (33.3, 13.3, '-200.00'))

    def test_el_capital_se_reparte_completo(self):
        self.test_renovacion_cierra_la_cosecha_vieja_y_cuenta_aparte_en_la_nueva()
        self.credito(date(2026, 9, 3), 400, 380, 'Perdida')
        self.credito(date(2026, 8, 1), 500, 600, fecha_vencimiento=date(2026, 9, 1))
        for c in self.consultar(3).data['cosechas']:
            for grupo in ('nuevos', 'renovaciones', 'total'):
                g = c[grupo]
                partes = sum(Decimal(g[k]) for k in CAPITAL[1:])
                self.assertEqual(partes, Decimal(g['capital']), (c['mes'], grupo))

    def test_meses_y_orden(self):
        res = self.consultar()
        meses = [c['mes'] for c in res.data['cosechas']]
        self.assertEqual((len(meses), meses[0], meses[-1]), (12, '2026-10', '2025-11'))
        self.assertEqual(res.data['contexto']['hoy'], '2026-10-10')
        for meses in (2, 25, 'abc', '²', '-3'):
            with self.subTest(meses=meses):
                self.assertEqual(self.consultar(meses).status_code, 400)
        self.assertEqual(len(self.consultar(24).data['cosechas']), 24)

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
