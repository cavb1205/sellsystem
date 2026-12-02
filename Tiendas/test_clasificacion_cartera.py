"""Clasificación única de la cartera (datos ficticios, SQLite, sin red). Hoy en la ruta: sábado 2026-10-10."""
from datetime import date

from django.test import TestCase

from Recaudos.models import Recaudo
from Tiendas import test_suscripciones as fixtures
from Tiendas.clasificacion_cartera import clasificar_cartera, resumen_grupos
from Ventas.models import Venta

HOY = date(2026, 10, 10)


class ClasificacionCarteraTests(TestCase):
    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)

    def credito(self, fecha, saldo=1200, **extra):
        return Venta.objects.create(tienda=self.ruta, cliente=self.cliente, fecha_venta=fecha, valor_venta=1000,
                                    interes=20, cuotas=20, saldo_actual=saldo, **extra)

    def grupo_de(self, venta, fecha):
        return next(f['grupo'] for f in clasificar_cartera(self.ruta, fecha) if f['venta_id'] == venta.pk)

    def test_hoy_la_jornada_sigue_abierta(self):
        ayer = self.credito(date(2026, 10, 9))
        # Prestado ayer y sin abono: su primera cuota vence hoy, que todavía no termina.
        self.assertEqual(self.grupo_de(ayer, HOY), 'al_dia')
        anterior = self.credito(date(2026, 10, 7))
        # Al cierre del jueves 8 ya debía su primera cuota (miércoles 7 → jueves 8 cerrado).
        self.assertEqual(self.grupo_de(anterior, date(2026, 10, 8)), 'atrasado')

    def test_menos_de_una_cuota_no_es_atraso(self):
        v = self.credito(date(2026, 10, 7), saldo=1200 - 100)
        for d, valor in ((date(2026, 10, 8), 60), (date(2026, 10, 9), 40)):   # debe 0,33 cuotas
            Recaudo.objects.create(tienda=self.ruta, venta=v, fecha_recaudo=d, valor_recaudo=valor)
        self.assertEqual(self.grupo_de(v, HOY), 'al_dia')

    def test_cada_credito_en_un_grupo_y_suman_la_cartera(self):
        self.credito(date(2026, 8, 1), saldo=600, fecha_vencimiento=date(2026, 9, 1))
        filas = clasificar_cartera(self.ruta, HOY)
        r = resumen_grupos(filas)
        self.assertEqual(len({f['venta_id'] for f in filas}), len(filas))
        self.assertEqual(sum(r[g]['saldo'] for g in ('al_dia', 'atrasado', 'dejo_de_pagar', 'vencido')), r['cartera']['saldo'])
        self.assertEqual((r['vencido']['creditos'], r['dejo_de_pagar']['creditos']), (1, 1))
