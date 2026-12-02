"""Cifras del dashboard alineadas con los reportes (datos ficticios, SQLite, sin red).

Fixture: ruta 901; crédito diario del 2026-10-01 (1000 al 20 %, saldo 1100) con abono de 100 el
2026-10-02. Hoy en la ruta es el sábado 2026-10-10.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Recaudos.models import Recaudo
from Tiendas import test_suscripciones as fixtures
from Tiendas.agente_rentabilidad import _interes_cobrado
from Tiendas.dashboard_datos import interes_cobrado_periodos, perdidas_capital
from Ventas.models import Venta
from Ventas.perdidas import declarar_perdida

urlpatterns = fixtures.urlpatterns
HOY = date(2026, 10, 10)


@override_settings(ROOT_URLCONF=__name__)
class DashboardDatosTests(TestCase):
    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)
        # Capital 1000 al 20 %: el interés empieza a contar después de cobrar 1000.
        self.pagado = self.credito(date(2026, 8, 20), 1000, 0, 'Pagado')
        for fecha, valor in ((date(2026, 9, 1), 900), (date(2026, 9, 20), 150), (date(2026, 10, 6), 100),
                             (date(2026, 10, 10), 50)):
            self.abonar(self.pagado, fecha, valor)
        self.abonar(self.pagado, date(2026, 10, 7), -30)                      # ajuste negativo: no es cobro
        self.abonar(self.pagado, date(2026, 10, 8), 500, renovacion=True)     # cierre por renovación: no es cobro

    def credito(self, fecha, valor, saldo, estado='Vigente', **extra):
        datos = {'interes': 20, 'cuotas': 20, **extra}
        return Venta.objects.create(tienda=self.ruta, cliente=self.cliente, fecha_venta=fecha, valor_venta=valor,
                                    saldo_actual=saldo, estado_venta=estado, **datos)

    def abonar(self, venta, fecha, valor, renovacion=False):
        Recaudo.objects.create(tienda=self.ruta, venta=venta, fecha_recaudo=fecha, valor_recaudo=valor,
                               es_renovacion=renovacion)

    def detalle(self):
        res = self.api.get(f'/tiendas/detail/admin/{self.ruta.pk}/')
        self.assertEqual(res.status_code, 200, res.data)
        return res.data['tienda']

    def test_interes_cobrado_es_el_del_reporte_de_utilidad(self):
        r = interes_cobrado_periodos(self.ruta.pk, HOY)
        self.assertEqual((r['dia'], r['mes'], r['ano'], r['total']), (50, 150, 200, 200))
        # Mismo resultado que el cálculo abono por abono que usa Rentabilidad / Utilidad.
        for clave, desde in (('dia', HOY), ('mes', date(2026, 10, 1)), ('ano', date(2026, 1, 1)), ('total', date(2000, 1, 1))):
            esperado = sum((i for _f, _v, _c, i in _interes_cobrado(self.ruta, desde, HOY)), Decimal('0'))
            self.assertEqual(r[clave], esperado, clave)

    def test_detalle_separa_renovaciones_y_no_cuenta_su_recaudo_como_cobro(self):
        renovada = self.credito(date(2026, 10, 10), 400, 480, origen_renovacion=self.pagado, tipo_origen='Renovacion')
        self.abonar(renovada, HOY, 400, renovacion=True)
        t = self.detalle()
        self.assertEqual((t['ventas_netas_mes'], t['ventas_nuevas_mes'], t['renovaciones_mes']), (1400, 1000, 400))
        self.assertEqual((t['ventas_nuevas_dia'], t['renovaciones_dia']), (0, 400))
        self.assertEqual(t['recaudos_dia'], 50)                     # sin los 400 de la renovación
        self.assertEqual((t['interes_cobrado_mes'], t['interes_cobrado_ano'], t['interes_cobrado_total']), (150, 200, 200))
        self.assertEqual(t['fecha_operativa'], '2026-10-10')

    def test_perdidas_en_capital_por_fecha_de_declaracion(self):
        perdida = self.credito(date(2026, 9, 1), 400, 380)
        self.abonar(perdida, date(2026, 9, 2), 100)
        declarar_perdida(perdida.pk, self.admin)
        self.assertEqual(perdidas_capital(self.ruta.pk, HOY), {'mes': 300, 'ano': 300, 'total': 300})
        t = self.detalle()
        self.assertEqual((t['perdidas_capital_mes'], t['perdidas_capital_total']), (300, 300))
        self.assertEqual(t['perdidas_mes'], 0)   # la cifra vieja usa el mes de la venta y el saldo con interés

    def test_alertas_sin_cruces_y_con_las_reglas_de_los_reportes(self):
        self.credito(date(2026, 8, 1), 500, 600, fecha_vencimiento=date(2026, 9, 1))           # vencido
        self.credito(date(2026, 8, 3), 800, 960, cuotas=100, fecha_vencimiento=date(2026, 12, 31))  # 60+ días sin abonar
        res = self.api.get(f'/tiendas/dashboard/alertas/t/{self.ruta.pk}/')
        self.assertEqual(res.status_code, 200, res.data)
        a = res.data
        self.assertEqual((a['vencidos']['creditos'], a['vencidos']['saldo']), (1, 600))
        # El del fixture (7 días sin abonar sin contar el domingo) y el de 60+ días; el vencido no se repite.
        self.assertEqual((a['en_mora']['creditos'], a['en_mora']['saldo']), (2, 2060))
        self.assertEqual((a['en_mora']['mas_30']['creditos'], a['en_mora']['mas_30']['saldo']), (1, 960))
        self.assertEqual((a['cartera']['creditos'], a['cartera']['saldo']), (3, 2660))
        self.assertEqual((a['vencidos']['pct'], a['en_mora']['pct']), (22.6, 77.4))

    def test_movimientos_marcan_renovaciones_y_agrupan_abonos_por_dia(self):
        self.credito(date(2026, 10, 8), 400, 480, origen_renovacion=self.pagado, tipo_origen='Renovacion')
        res = self.api.get(f'/tiendas/dashboard/movimientos/2026-10-04/2026-10-10/t/{self.ruta.pk}/')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual([(v['valor_venta'], v['es_renovacion']) for v in res.data['ventas']], [(400, True)])
        abonos = {str(a['fecha']): (a['total'], a['cantidad']) for a in res.data['abonos']}
        self.assertEqual(abonos, {'2026-10-06': (100, 1), '2026-10-10': (50, 1)})   # sin ajustes ni renovaciones

    def test_acceso_a_las_alertas(self):
        url = f'/tiendas/dashboard/alertas/t/{self.ruta.pk}/'
        self.api.force_authenticate(self.worker)
        self.assertEqual(self.api.get(url).status_code, 200)        # el cobrador de la ruta ve su dashboard
        self.api.force_authenticate(User.objects.create_user('ajeno'))
        self.assertEqual(self.api.get(url).status_code, 403)
        self.api.force_authenticate(None)
        self.assertIn(self.api.get(url).status_code, (401, 403))
        self.tm.vencida_manualmente = True
        self.tm.save(update_fields=['vencida_manualmente'])
        self.api.force_authenticate(self.admin)
        self.assertEqual(self.api.get(url).status_code, 403)


@override_settings(ROOT_URLCONF=__name__)
class GruposAtencionTests(TestCase):
    """Un crédito por grupo. Fixture: el diario del 2026-10-01 sin abonos desde el 10-02 (dejó de pagar)."""

    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)
        c = DashboardDatosTests.credito
        # Vencido: terminó el 2026-09-01, sin abonos.
        self.vencido = c(self, date(2026, 8, 1), 500, 600, fecha_vencimiento=date(2026, 9, 1))
        # Atrasado: cuota 60; abona 30 en cada una de 10 jornadas hasta ayer → debe 5 cuotas, sigue abonando.
        self.atrasado = c(self, date(2026, 9, 27), 1000, 900, fecha_vencimiento=date(2026, 10, 30))
        # Al día y por terminar: 18 cuotas de 60 en 18 jornadas → le quedan 2.
        self.por_terminar = c(self, date(2026, 9, 21), 1000, 120, fecha_vencimiento=date(2026, 10, 20))
        dias = [d for d in (date(2026, 9, 22) + timedelta(days=k) for k in range(19)) if d.weekday() != 6]
        for d in dias[:18]:
            DashboardDatosTests.abonar(self, self.por_terminar, d, 60)
        for d in [d for d in dias if d <= date(2026, 10, 9)][-10:]:
            DashboardDatosTests.abonar(self, self.atrasado, d, 30)

    def grupos(self):
        res = self.api.get(f'/tiendas/dashboard/alertas/t/{self.ruta.pk}/')
        self.assertEqual(res.status_code, 200, res.data)
        return res.data['grupos']

    def test_cada_credito_en_un_solo_grupo_y_con_su_lista(self):
        g = self.grupos()
        ids = lambda k: [x['venta_id'] for x in g[k]['items']]
        self.assertEqual(ids('vencidos'), [self.vencido.pk])
        self.assertEqual(ids('dejaron_de_pagar'), [self.venta.pk])
        self.assertEqual(ids('atrasados'), [self.atrasado.pk])
        self.assertEqual(ids('por_terminar'), [self.por_terminar.pk])
        for k in ('vencidos', 'dejaron_de_pagar', 'atrasados', 'por_terminar'):
            self.assertEqual(g[k]['creditos'], len(g[k]['items']), k)
        self.assertEqual((g['creditos_activos'], g['con_seguimiento']), (4, 3))
        self.assertEqual(g['por_terminar']['items'][0]['cuotas_restantes'], 2)
        self.assertGreater(g['atrasados']['items'][0]['cuotas_atrasadas'], 0)
        self.assertEqual(g['vencidos']['items'][0]['sin_abonar'], True)
        self.assertEqual(g['vencidos']['sin_abonar'], 1)
        self.assertEqual((g['ultimo_registro'], g['dias_sin_registros']), ('2026-10-10', 0))

    def test_dias_sin_registros_de_cobro_en_la_ruta(self):
        Recaudo.objects.filter(fecha_recaudo__gt=date(2026, 10, 6)).delete()
        g = self.grupos()
        # Último registro el martes 6: miércoles 7, jueves 8 y viernes 9 cerrados sin registros (hoy sábado sigue abierto).
        self.assertEqual((g['ultimo_registro'], g['dias_sin_registros']), ('2026-10-06', 3))

    def test_coincide_con_los_creditos_en_mora_de_la_cartera(self):
        g = self.grupos()
        activas = self.api.get(f'/ventas/activas/t/{self.ruta.pk}/').data
        en_mora = {v['id'] for v in activas if v['riesgo_cartera']['en_mora']}
        en_grupos = {x['venta_id'] for k in ('vencidos', 'dejaron_de_pagar', 'atrasados') for x in g[k]['items']}
        self.assertEqual(en_grupos, en_mora)

    def test_un_atrasado_cerca_del_final_no_es_por_terminar(self):
        # Dos visitas sin pago más: ahora debe cuotas aunque le queden 2 → va con los atrasados.
        for d in (date(2026, 9, 27), date(2026, 10, 4), date(2026, 10, 9)):
            DashboardDatosTests.abonar(self, self.por_terminar, d, 0)
        g = self.grupos()
        self.assertNotIn(self.por_terminar.pk, [x['venta_id'] for x in g['por_terminar']['items']])
        self.assertIn(self.por_terminar.pk, [x['venta_id'] for x in g['atrasados']['items']])
