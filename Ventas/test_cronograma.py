"""Calendario cuota por cuota de créditos semanales y mensuales (detalle de la venta).

Hoy: 2026-10-15. Semanal de 4 cuotas desde el 8-oct: 1.200.000 → 300.000 los días 15, 22, 29-oct y 5-nov.
"""
from datetime import date

from django.test import TestCase

from Recaudos.models import Recaudo
from Ventas.calendario import cronograma_venta
from Ventas.serializers import VentaDetailSerializer
from Ventas import test_calendario as base
from Ventas.views import get_venta


class CronogramaTests(TestCase):
    def setUp(self):
        base.CalendarioAPITests.setUp(self)

    crear = base.CalendarioAPITests.crear
    request = base.CalendarioAPITests.request

    def abono(self, venta, valor, fecha=date(2026, 10, 15)):
        Recaudo.objects.create(tienda=self.ruta, venta=venta, fecha_recaudo=fecha, valor_recaudo=valor)

    def filas(self, venta, consulta=None):
        return [(c['numero'], c['fecha'], c['valor'], c['abonado'], c['estado'], c['pagada_el'])
                for c in cronograma_venta(venta, consulta)['cuotas']]

    def test_fechas_valores_y_cuota_de_hoy(self):
        self.assertEqual(self.filas(self.crear()), [
            (1, '2026-10-15', '300000.00', '0.00', 'hoy', None),
            (2, '2026-10-22', '300000.00', '0.00', 'pendiente', None),
            (3, '2026-10-29', '300000.00', '0.00', 'pendiente', None),
            (4, '2026-11-05', '300000.00', '0.00', 'pendiente', None)])

    def test_abonos_se_aplican_en_orden_y_dicen_cuando_quedo_pagada(self):
        venta = self.crear()
        self.abono(venta, 200000, date(2026, 10, 14))
        self.abono(venta, 250000)
        filas = self.filas(venta)
        self.assertEqual(filas[0], (1, '2026-10-15', '300000.00', '300000.00', 'pagada', '2026-10-15'))
        self.assertEqual(filas[1], (2, '2026-10-22', '300000.00', '150000.00', 'parcial', None))
        self.assertEqual(filas[2][4], 'pendiente')

    def test_cuotas_pasadas_sin_pagar_quedan_vencidas(self):
        venta = self.crear()
        self.abono(venta, 100000)
        filas = self.filas(venta, date(2026, 10, 23))
        self.assertEqual([f[4] for f in filas], ['vencida', 'vencida', 'pendiente', 'pendiente'])
        self.assertEqual(filas[0][3], '100000.00')

    def test_mensual_respeta_fin_de_mes_y_diario_no_tiene(self):
        mensual = self.crear(plazo='Mensual', fecha_venta=date(2026, 1, 31), cuotas=3, fecha_vencimiento=date(2026, 4, 30))
        self.assertEqual([f[1] for f in self.filas(mensual)], ['2026-02-28', '2026-03-31', '2026-04-30'])
        self.assertIsNone(cronograma_venta(self.crear(plazo='Diario', calendario_version=0)))

    def test_pagado_muestra_todo_pagado(self):
        venta = self.crear(estado_venta='Pagado', saldo_actual=0)
        self.abono(venta, 1200000)
        self.assertEqual({f[4] for f in self.filas(venta)}, {'pagada'})

    def test_solo_el_detalle_trae_el_calendario(self):
        venta = self.crear()
        r = self.request('get', get_venta, pk=venta.pk)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.data['cronograma']['cuotas']), 4)
        self.assertEqual(r.data['cronograma']['plazo'], 'Semanal')
        self.assertIsNone(VentaDetailSerializer(venta).data['cronograma'])
