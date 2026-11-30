"""Reporte de cobranza por período (datos ficticios, SQLite, sin red)."""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Recaudos.models import Recaudo
from Tiendas import test_suscripciones as fixtures
from Tiendas.models import MovimientoCaja
from Tiendas.reporte_rutas import cumplimiento_dia
from Ventas.models import Venta

urlpatterns = fixtures.urlpatterns


@override_settings(ROOT_URLCONF=__name__)
class ReporteCobranzaTests(TestCase):
    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)  # hoy = 2026-10-10 en la ruta
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def consultar(self, inicio, fin, ruta=None, usuario='admin'):
        if usuario != 'admin':
            self.api.force_authenticate(usuario)
        return self.api.get(f'/tiendas/reportes/cobranza/{inicio}/{fin}/t/{(ruta or self.ruta).pk}/')

    def test_totales_y_dias_coinciden_con_cumplimiento_dia(self):
        res = self.consultar('2026-10-02', '2026-10-10')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual([d['fecha'] for d in res.data['dias']][:2], ['2026-10-10', '2026-10-09'])
        self.assertEqual(len(res.data['dias']), 9)
        self.assertTrue(res.data['dias'][0]['en_curso'])
        self.assertNotIn('creditos', res.data)
        esperado = cobrado = Decimal('0')
        no_visitados = 0
        for dia in res.data['dias']:
            c = cumplimiento_dia(self.ruta, date.fromisoformat(dia['fecha']))
            self.assertEqual(Decimal(dia['esperado']), c['esperado'])
            self.assertEqual(Decimal(dia['cobrado_de_cuotas']), c['cobertura_recaudo'])
            self.assertEqual(dia['no_visitados'], c['sin_gestion'])
            esperado += c['esperado']
            cobrado += c['cobertura_recaudo']
            no_visitados += c['sin_gestion']
        t = res.data['totales']
        self.assertEqual((Decimal(t['esperado']), Decimal(t['cobrado_de_cuotas']), t['no_visitados']),
                         (esperado, cobrado, no_visitados))
        self.assertGreater(esperado, 0)
        self.assertEqual(t['cumplimiento_pct'], round(float(cobrado / esperado * 100), 1))

    def test_un_dia_trae_los_clientes_y_separa_cobros_adicionales(self):
        res = self.consultar('2026-10-02', '2026-10-02')
        self.assertEqual(res.status_code, 200, res.data)
        dia = res.data['dias'][0]
        cuota = Decimal(dia['esperado'])
        self.assertGreater(cuota, 0)
        self.assertEqual(Decimal(dia['cobrado_de_cuotas']), min(cuota, Decimal('100')))
        self.assertEqual(Decimal(dia['cobros_adicionales']), Decimal('100') - min(cuota, Decimal('100')))
        self.assertEqual((dia['con_pago'], dia['no_visitados']), (1, 0))
        [credito] = res.data['creditos']
        self.assertEqual((credito['venta_id'], credito['estado'], credito['cliente']),
                         (self.venta.pk, 'con_abono', 'Cliente Prueba'))

    def test_dia_sin_gestion_y_dia_con_falla(self):
        Recaudo.objects.create(tienda=self.ruta, venta=self.venta, fecha_recaudo=date(2026, 10, 5), valor_recaudo=0)
        falla = self.consultar('2026-10-05', '2026-10-05').data
        sin_visita = self.consultar('2026-10-06', '2026-10-06').data
        self.assertEqual((falla['dias'][0]['sin_pago'], falla['dias'][0]['cumplimiento_pct']), (1, 0.0))
        self.assertEqual(falla['creditos'][0]['estado'], 'sin_abono')
        self.assertEqual((sin_visita['dias'][0]['no_visitados'], sin_visita['creditos'][0]['estado']), (1, 'sin_registro'))

    def test_credito_pagado_despues_sigue_contando_en_su_dia(self):
        antes = self.consultar('2026-10-06', '2026-10-06').data['dias'][0]['esperado']
        Recaudo.objects.create(tienda=self.ruta, venta=self.venta, fecha_recaudo=date(2026, 10, 9), valor_recaudo=1100)
        Venta.objects.filter(pk=self.venta.pk).update(saldo_actual=0, estado_venta='Pagado')
        self.assertEqual(self.consultar('2026-10-06', '2026-10-06').data['dias'][0]['esperado'], antes)

    def test_sin_cuotas_el_cumplimiento_queda_vacio(self):
        res = self.consultar('2026-10-01', '2026-10-01', ruta=self.otra)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data['totales']['esperado'], res.data['totales']['cumplimiento_pct']), ('0.00', None))

    def test_valida_fechas_y_largo_del_periodo(self):
        for inicio, fin in (('2026-10-05', '2026-10-01'), ('2026-10-01', '2026-10-11'),
                            ('2026-09-01', '2026-10-02'), ('2026-13-01', '2026-10-02'), ('ayer', '2026-10-02')):
            with self.subTest(inicio=inicio, fin=fin):
                self.assertEqual(self.consultar(inicio, fin).status_code, 400)
        self.assertEqual(self.consultar('2026-09-10', '2026-10-10').status_code, 200)  # 31 días

    def test_solo_administradores_de_la_ruta(self):
        ajeno = User.objects.create_user('admin-ajeno', is_staff=True)
        self.assertEqual(self.consultar('2026-10-02', '2026-10-02', usuario=self.worker).status_code, 403)
        self.assertEqual(self.consultar('2026-10-02', '2026-10-02', usuario=ajeno).status_code, 403)
        self.assertEqual(self.consultar('2026-10-02', '2026-10-02', usuario=self.root).status_code, 200)
        self.api.force_authenticate(None)
        self.assertIn(self.consultar('2026-10-02', '2026-10-02', usuario=None).status_code, (401, 403))

    def test_ruta_vencida_por_correccion_no_consulta(self):
        self.tm.vencida_manualmente = True
        self.tm.save(update_fields=['vencida_manualmente'])
        res = self.consultar('2026-10-02', '2026-10-02')
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data['code'], 'membresia_vencida_manual')

    def test_no_escribe(self):
        antes = (Recaudo.objects.count(), Venta.objects.count(), MovimientoCaja.objects.count())
        self.consultar('2026-10-01', '2026-10-10')
        self.assertEqual((Recaudo.objects.count(), Venta.objects.count(), MovimientoCaja.objects.count()), antes)
