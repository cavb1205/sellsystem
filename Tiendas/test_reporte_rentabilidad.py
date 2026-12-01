"""Reporte de rentabilidad de la app (datos ficticios, SQLite, sin red). Hoy en la ruta: 2026-10-10."""
import json
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Gastos.models import Gasto, Tipo_Gasto
from Recaudos.models import Recaudo
from Tiendas import test_suscripciones as fixtures
from Tiendas.agente_rentabilidad import rentabilidad_ruta
from Tiendas.models import MovimientoCaja
from Trabajadores.models import Perfil
from Utilidades.models import Utilidad
from Ventas.models import Venta

urlpatterns = fixtures.urlpatterns
HASTA = date(2026, 10, 9)


@override_settings(ROOT_URLCONF=__name__)
class ReporteRentabilidadTests(TestCase):
    def setUp(self):
        fixtures.SuscripcionesTests.setUp(self)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)
        perfil = Perfil.objects.get(trabajador=self.worker)
        # Crédito de 1000 al 20 % ya recuperado en capital y con interés cobrado en el período.
        venta = Venta.objects.create(tienda=self.ruta, cliente=self.cliente, fecha_venta=date(2026, 8, 20),
                                     valor_venta=1000, interes=20, cuotas=20, saldo_actual=50)
        for fecha, valor in ((date(2026, 9, 1), 900), (date(2026, 9, 20), 150), (date(2026, 10, 6), 100)):
            Recaudo.objects.create(tienda=self.ruta, venta=venta, fecha_recaudo=fecha, valor_recaudo=valor)
        tipo, _ = Tipo_Gasto.objects.get_or_create(tipo_gasto='Arriendo')  # nunca extraordinario
        Gasto.objects.create(fecha=date(2026, 10, 5), tipo_gasto=tipo, valor=30, comentario='', trabajador=perfil,
                             tienda=self.ruta)
        Utilidad.objects.create(fecha=date(2026, 10, 7), valor=40, trabajador=perfil, tienda=self.ruta)

    def consultar(self, fecha='2026-10-09', ruta=None, usuario='admin'):
        if usuario != 'admin':
            self.api.force_authenticate(usuario)
        return self.api.get(f'/tiendas/reportes/rentabilidad/{fecha}/t/{(ruta or self.ruta).pk}/')

    def test_mismas_cifras_que_el_informe_de_rentabilidad(self):
        res = self.consultar()
        self.assertEqual(res.status_code, 200, res.data)
        agente = rentabilidad_ruta(self.ruta, HASTA, None)
        for clave in ('interes_cobrado', 'gastos_operacion', 'utilidad_operativa', 'utilidad_neta', 'retiros', 'flujo_caja'):
            self.assertEqual(res.data['ultimas_4_semanas'][clave], agente['ultimas_4_semanas'][clave], clave)
        self.assertEqual(res.data['capital'], agente['capital'])
        self.assertEqual(res.data['rentabilidad']['mensual_pct'], agente['rentabilidad']['mensual_pct'])
        self.assertEqual(len(res.data['serie']), 8)
        self.assertEqual(res.data['serie'][0]['hasta'], '2026-10-09')
        self.assertEqual(res.data['contexto']['desde'], '2026-08-15')

    def test_interes_cobrado_es_el_del_reporte_de_utilidad(self):
        r = self.consultar().data['ultimas_4_semanas']
        desde = HASTA - timedelta(weeks=4) + timedelta(days=1)
        filas = self.api.get(f'/tiendas/reportes/utilidad/{desde}/{HASTA}/t/{self.ruta.pk}/').data
        self.assertEqual(r['interes_cobrado'], sum(f['interesesCobrados'] for f in filas))
        self.assertEqual((r['interes_cobrado'], r['gastos_operacion'], r['utilidad_operativa'], r['retiros']),
                         (150, 30, 120, 40), 'los retiros no restan utilidad')

    def test_no_expone_criterios_personales(self):
        cuerpo = json.dumps(self.consultar().data)
        for clave in ('retiro', 'sugerido', 'veredicto', 'senales', 'minima_esperada_pct', 'meta', 'registra_administrador'):
            self.assertNotIn(f'"{clave}"', cuerpo, clave)

    def test_valida_fecha(self):
        self.assertEqual(self.consultar('2026-10-11').status_code, 400)
        self.assertEqual(self.consultar('ayer').status_code, 400)
        self.assertEqual(self.consultar('2026-10-10').status_code, 200)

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
        antes = (Recaudo.objects.count(), Venta.objects.count(), MovimientoCaja.objects.count(), Gasto.objects.count())
        self.consultar()
        self.assertEqual((Recaudo.objects.count(), Venta.objects.count(), MovimientoCaja.objects.count(),
                          Gasto.objects.count()), antes)
