"""Reporte de cobranza por período (datos ficticios, SQLite, sin red).

Ruta de prueba: crédito diario del 2026-10-01, 20 cuotas de 60 (total 1200), abono de
100 el 2026-10-02. Hoy en la ruta es el sábado 2026-10-10; el 2026-10-04 es domingo.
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
class ReporteCobranzaTests(TestCase):
    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def consultar(self, inicio, fin=None, ruta=None, usuario='admin'):
        if usuario != 'admin':
            self.api.force_authenticate(usuario)
        return self.api.get(f'/tiendas/reportes/cobranza/{inicio}/{fin or inicio}/t/{(ruta or self.ruta).pk}/')

    def dia(self, fecha):
        res = self.consultar(fecha)
        self.assertEqual(res.status_code, 200, res.data)
        return res.data['dias'][0], res.data.get('creditos'), res.data['totales']

    def abonar(self, fecha, valor):
        Recaudo.objects.create(tienda=self.ruta, venta=self.venta, fecha_recaudo=fecha, valor_recaudo=valor)

    def test_el_domingo_no_tiene_cuota(self):
        domingo, creditos, _ = self.dia('2026-10-04')
        self.assertTrue(domingo['sin_cobro'])
        self.assertEqual((domingo['esperado'], domingo['programados'], domingo['cumplimiento_pct']), ('0.00', 0, None))
        self.assertEqual(creditos, [])
        lunes, _, _ = self.dia('2026-10-05')
        self.assertFalse(lunes['sin_cobro'])
        self.assertEqual(lunes['esperado'], '60.00')

    def test_pago_del_domingo_cuenta_como_adelanto(self):
        self.abonar(date(2026, 10, 4), 60)
        domingo, _, _ = self.dia('2026-10-04')
        self.assertEqual(domingo['recaudo'], '60.00')
        lunes, [credito], _ = self.dia('2026-10-05')
        self.assertEqual((lunes['cobrado_de_cuotas'], lunes['cumplimiento_pct'], lunes['adelantados'], lunes['no_visitados']),
                         ('60.00', 100.0, 1, 0))
        self.assertEqual((credito['estado'], credito['pendiente']), ('adelantado', '0.00'))

    def test_lo_pagado_de_mas_cubre_el_dia_siguiente(self):
        # 2026-10-02 pagó 100 con cuota de 60: quedan 40 a favor para el 2026-10-03.
        viernes, [credito], _ = self.dia('2026-10-03')
        self.assertEqual((viernes['cobrado_de_cuotas'], viernes['pendiente'], credito['estado']), ('40.00', '20.00', 'sin_registro'))

    def test_el_periodo_cuenta_cuando_el_cliente_se_pone_al_dia(self):
        self.abonar(date(2026, 10, 6), 120)   # no pagó el lunes 5 y el martes pagó dos cuotas
        res = self.consultar('2026-10-05', '2026-10-06')
        dias = {d['fecha']: d for d in res.data['dias']}
        self.assertEqual(dias['2026-10-05']['cumplimiento_pct'], 0.0)
        self.assertEqual(dias['2026-10-06']['cumplimiento_pct'], 100.0)
        self.assertEqual((res.data['totales']['esperado'], res.data['totales']['cobrado_de_cuotas'],
                          res.data['totales']['cumplimiento_pct']), ('120.00', '120.00', 100.0))

    def test_los_vencidos_van_aparte(self):
        Venta.objects.filter(pk=self.venta.pk).update(fecha_vencimiento=date(2026, 10, 5))
        self.abonar(date(2026, 10, 7), 30)
        miercoles, [credito], totales = self.dia('2026-10-07')
        self.assertEqual((miercoles['esperado'], miercoles['programados'], miercoles['cumplimiento_pct']), ('0.00', 0, None))
        self.assertEqual(miercoles['vencidos'], {'programados': 1, 'con_pago': 1, 'sin_pago': 0, 'no_visitados': 0, 'cobrado': '30.00'})
        self.assertTrue(credito['vencido'])
        self.assertEqual(totales['vencidos']['cobrado'], '30.00')
        jueves, _, _ = self.dia('2026-10-08')
        self.assertEqual(jueves['vencidos']['no_visitados'], 1)

    def test_visita_sin_pago(self):
        self.abonar(date(2026, 10, 6), 0)
        martes, [credito], _ = self.dia('2026-10-06')
        self.assertEqual((martes['sin_pago'], credito['estado']), (1, 'sin_abono'))

    def test_credito_pagado_despues_sigue_contando_en_su_dia(self):
        antes = self.dia('2026-10-06')[0]['esperado']
        self.abonar(date(2026, 10, 9), 1100)
        Venta.objects.filter(pk=self.venta.pk).update(saldo_actual=0, estado_venta='Pagado')
        self.assertEqual(self.dia('2026-10-06')[0]['esperado'], antes)

    def test_periodo_ordenado_y_dia_en_curso(self):
        res = self.consultar('2026-10-02', '2026-10-10')
        self.assertEqual([d['fecha'] for d in res.data['dias']][:2], ['2026-10-10', '2026-10-09'])
        self.assertTrue(res.data['dias'][0]['en_curso'])
        self.assertNotIn('creditos', res.data)
        self.assertEqual(res.data['totales']['programados'], 8)   # 9 días menos el domingo

    def test_valida_fechas_y_largo_del_periodo(self):
        for inicio, fin in (('2026-10-05', '2026-10-01'), ('2026-10-01', '2026-10-11'),
                            ('2026-09-01', '2026-10-02'), ('2026-13-01', '2026-10-02'), ('ayer', '2026-10-02')):
            with self.subTest(inicio=inicio, fin=fin):
                self.assertEqual(self.consultar(inicio, fin).status_code, 400)
        self.assertEqual(self.consultar('2026-09-10', '2026-10-10').status_code, 200)  # 31 días

    def test_solo_administradores_de_la_ruta(self):
        ajeno = User.objects.create_user('admin-ajeno', is_staff=True)
        self.assertEqual(self.consultar('2026-10-02', usuario=self.worker).status_code, 403)
        self.assertEqual(self.consultar('2026-10-02', usuario=ajeno).status_code, 403)
        self.assertEqual(self.consultar('2026-10-02', usuario=self.root).status_code, 200)
        self.api.force_authenticate(None)
        self.assertIn(self.consultar('2026-10-02', usuario=None).status_code, (401, 403))

    def test_ruta_vencida_por_correccion_no_consulta(self):
        self.tm.vencida_manualmente = True
        self.tm.save(update_fields=['vencida_manualmente'])
        res = self.consultar('2026-10-02')
        self.assertEqual((res.status_code, res.data['code']), (403, 'membresia_vencida_manual'))

    def test_no_escribe(self):
        antes = (Recaudo.objects.count(), Venta.objects.count(), MovimientoCaja.objects.count())
        self.consultar('2026-10-01', '2026-10-10')
        self.assertEqual((Recaudo.objects.count(), Venta.objects.count(), MovimientoCaja.objects.count()), antes)
