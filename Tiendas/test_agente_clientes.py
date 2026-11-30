"""Listas de clientes y créditos dobles del asistente: filtros, alcance, privacidad y solo lectura."""
import json
from datetime import date, timedelta
from unittest import mock

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Clientes.models import Cliente
from Recaudos.models import Recaudo
from Tiendas import agente_clientes
from Tiendas.models import MovimientoCaja, Tienda
from Tiendas import test_agente_informe as informe  # módulo, para no volver a correr sus pruebas
from Tiendas.test_agente_informe import DIA, TOKEN, hace
from Ventas.models import Venta

HOY = DIA + timedelta(days=1)  # reloj fijo de las pruebas (sábado)


@override_settings(ROOT_URLCONF='Tiendas.test_agente_api', AGENTE_JARVIS_TOKEN=TOKEN,
                   TELEGRAM_ALERTAS_USERNAME='admin-pruebas')
class ClientesTests(TestCase):
    # Mismo fixture y utilidades que el informe, sin heredar sus pruebas.
    setUp = informe.InformeTests.setUp
    nueva_venta = informe.InformeTests.nueva_venta
    nuevo_recaudo = informe.InformeTests.nuevo_recaudo

    def clientes(self, status=200, **params):
        respuesta = self.api_agente.get('/tiendas/agente/clientes/', params)
        self.assertEqual(respuesta.status_code, status, respuesta.content)
        return respuesta.json()

    def duplicados(self, **params):
        respuesta = self.api_agente.get('/tiendas/agente/duplicados/', params)
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        return respuesta.json()

    def cliente_en(self, tienda, nombre, identificacion, telefono='955550000', apellidos='Prueba'):
        self.n += 1
        return Cliente.objects.create(tienda=tienda, identificacion=identificacion, nombres=nombre, apellidos=apellidos,
                                      telefono_principal=telefono, direccion='Dirección de prueba')

    def credito(self, cliente, valor=1000, fecha=date(2026, 9, 1), **extra):
        extra.setdefault('saldo_actual', valor * 1.2)
        return Venta.objects.create(tienda=cliente.tienda, cliente=cliente, fecha_venta=fecha, valor_venta=valor,
                                    interes=20, cuotas=20, **extra)

    # Lista de clientes -----------------------------------------------------------
    def test_clientes_requiere_token_y_solo_get(self):
        self.assertEqual(APIClient().get('/tiendas/agente/clientes/').status_code, 401)
        self.assertEqual(APIClient().get('/tiendas/agente/duplicados/').status_code, 401)
        self.assertEqual(self.api_agente.post('/tiendas/agente/clientes/', {}).status_code, 405)

    def test_filtros_sin_primer_abono_dias_y_vencidos(self):
        nuevo = self.nueva_venta(fecha=DIA - timedelta(days=2))        # nunca abonó: miércoles → 2 días
        self.nueva_venta(fecha=HOY)                                      # creado hoy: no cuenta
        abona = self.nueva_venta(fecha=date(2026, 9, 1))
        self.nuevo_recaudo(abona, hace(5))
        self.nuevo_recaudo(abona, DIA - timedelta(days=1), valor=0)      # una visita no es abono
        vencido = self.nueva_venta(fecha=date(2026, 6, 1), fecha_vencimiento=DIA - timedelta(days=3))
        self.nuevo_recaudo(vencido, DIA)

        ids = lambda datos: [f['venta_id'] for f in datos['creditos']]
        sin_pago = self.clientes(sin_primer_abono=1)
        self.assertIn(nuevo.id, ids(sin_pago))
        self.assertTrue(all(f['sin_primer_abono'] for f in sin_pago['creditos']))
        self.assertEqual(next(f for f in sin_pago['creditos'] if f['venta_id'] == nuevo.id)['dias_sin_abonar'], 2)

        atrasados = self.clientes(dias_min=4)
        fila = next(f for f in atrasados['creditos'] if f['venta_id'] == abona.id)
        self.assertEqual((fila['dias_sin_abonar'], fila['ultimo_abono']), (5, hace(5).isoformat()))
        self.assertNotIn(nuevo.id, ids(atrasados))
        self.assertEqual(atrasados['filtros']['orden'], 'dias')

        vencidos = self.clientes(estado='vencido')
        self.assertEqual(ids(vencidos), [vencido.id])
        self.assertEqual(vencidos['creditos'][0]['dias_pasado_el_plazo'], 4)
        self.assertNotIn(vencido.id, ids(self.clientes(estado='vigente')))
        self.assertEqual(ids(self.clientes(ruta='Ruta B', sin_primer_abono=1)), [])

    def test_parametros_invalidos_dan_400(self):
        for params in ({'dias_min': 'x'}, {'dias_min': '²'}, {'dias_min': '-1'}, {'saldo_min': 'abc'}, {'saldo_min': '-5'},
                       {'saldo_min': 'NaN'}, {'orden': 'drop'}, {'estado': 'todos'}, {'plazo': 'Anual'}):
            self.assertIn('error', self.clientes(status=400, **params), params)

    def test_recorte_mantiene_los_totales_por_ruta(self):
        for k in range(3):
            self.nueva_venta(valor=1000 * (k + 1), fecha=DIA - timedelta(days=2))
        with mock.patch.object(agente_clientes, 'LIMITE_FILAS', 2):
            datos = self.clientes(sin_primer_abono=1)
        ruta_a = next(r for r in datos['por_ruta'] if r['ruta'] == 'Ruta A')
        self.assertEqual((datos['recortado'], len(datos['creditos'])), (True, 2))
        self.assertEqual(ruta_a['creditos'], datos['total'])
        self.assertEqual(ruta_a['saldo'], 1200 + 2400 + 3600)
        self.assertEqual([f['saldo'] for f in datos['creditos']], [3600, 2400], 'ordenado por saldo')

    # Créditos dobles -------------------------------------------------------------
    def test_duplicados_por_motivo_y_solo_dentro_del_alcance(self):
        ruta_b = Tienda.objects.get(nombre='Ruta B')
        # Mismo cliente con dos créditos activos.
        dos = self.cliente_en(self.ruta, 'Rosa Pérez', '11111222-3', telefono='956781234')
        doble_1, doble_2 = self.credito(dos), self.credito(dos, fecha=date(2026, 9, 20))
        # La misma persona en otra ruta, con otro nombre: mismo documento.
        en_a = self.cliente_en(self.ruta, 'Hugo Díaz', '15.555.666-7', telefono='944441111')
        en_b = self.cliente_en(ruta_b, 'Hugo Andrés', '155556667', telefono='933332222')
        doc_a, doc_b = self.credito(en_a), self.credito(en_b)
        # Renovación cuyo original sigue activo por desfase: no es doble.
        ren = self.cliente_en(self.ruta, 'Ana Soto', '17777888-9', telefono='922223333')
        original = self.credito(ren)
        self.credito(ren, fecha=date(2026, 9, 25), origen_renovacion=original)
        # Teléfono de relleno compartido: no arma grupo.
        r1 = self.cliente_en(self.ruta, 'Luis Mora', '18888999-0', telefono='00000000')
        r2 = self.cliente_en(ruta_b, 'Pedro Vega', '19999000-1', telefono='+56 0000 0000')
        self.credito(r1), self.credito(r2)
        # Ruta de otro administrador con el mismo documento y teléfono: nunca se compara.
        ajeno = self.cliente_en(self.ruta_ajena, 'Rosa Pérez', '11111222-3', telefono='956781234')
        ajeno_credito = self.credito(ajeno)
        solo = self.cliente_en(self.ruta, 'Marta Gil', '12121212-5', telefono='977778888')
        self.credito(solo)
        self.cliente_en(self.ruta_ajena, 'Marta Gil', '12121212-5', telefono='977778888')

        datos = self.duplicados()
        grupos = {frozenset(f['venta_id'] for f in g['creditos']): g for g in datos['grupos']}
        self.assertEqual(grupos[frozenset({doble_1.id, doble_2.id})]['motivos'], ['mismo_cliente'])
        self.assertEqual(grupos[frozenset({doble_1.id, doble_2.id})]['confianza'], 'alta')
        self.assertEqual(grupos[frozenset({doble_1.id, doble_2.id})]['vinculos'],
                         [{'motivo': 'mismo_cliente', 'venta_ids': sorted([doble_1.id, doble_2.id])}])
        g = grupos[frozenset({doc_a.id, doc_b.id})]
        self.assertEqual((g['motivos'], g['confianza'], g['en_varias_rutas']), (['mismo_documento'], 'alta', True))
        todos = {i for ids in grupos for i in ids}
        self.assertNotIn(original.id, todos, 'el original de una renovación no es un doble')
        self.assertNotIn(ajeno_credito.id, todos)
        self.assertEqual(len(datos['grupos']), 2, [g['motivos'] for g in datos['grupos']])
        # Filtro por ruta: solo los grupos que tocan Ruta B.
        self.assertEqual([frozenset(f['venta_id'] for f in g['creditos']) for g in self.duplicados(ruta='Ruta B')['grupos']],
                         [frozenset({doc_a.id, doc_b.id})])

    def test_mismo_telefono_y_mismo_nombre(self):
        ruta_b = Tienda.objects.get(nombre='Ruta B')
        a = self.cliente_en(self.ruta, 'Carla Ruiz', '13131313-1', telefono='+56 9 6123 4567')
        b = self.cliente_en(ruta_b, 'Karla Ruiz', '14141414-2', telefono='961234567')
        c = self.cliente_en(self.ruta, 'José  Núñez', '16161616-3', telefono='955551111')
        d = self.cliente_en(ruta_b, 'Jose Nunez', '16262626-4', telefono='944442222')
        e = self.cliente_en(self.ruta, 'Mario', '17171717-5', telefono='933331111', apellidos='')  # un solo nombre: no
        f = self.cliente_en(ruta_b, 'Mario', '17272727-6', telefono='922221111', apellidos='')
        ids = {x: self.credito(x).id for x in (a, b, c, d, e, f)}
        grupos = {frozenset(x['venta_id'] for x in g['creditos']): g for g in self.duplicados()['grupos']}
        self.assertEqual(grupos[frozenset({ids[a], ids[b]})]['motivos'], ['mismo_telefono'])
        self.assertEqual(grupos[frozenset({ids[a], ids[b]})]['confianza'], 'media')
        self.assertEqual(grupos[frozenset({ids[c], ids[d]})]['confianza'], 'baja')
        self.assertNotIn(frozenset({ids[e], ids[f]}), grupos)

    def test_no_expone_documento_ni_telefono_ni_escribe(self):
        x = self.cliente_en(self.ruta, 'Rosa Pérez', '11111222-3', telefono='956781234')
        self.credito(x), self.credito(x)
        antes = (Venta.objects.count(), Recaudo.objects.count(), MovimientoCaja.objects.count())
        cuerpo = json.dumps([self.clientes(), self.duplicados()])
        for dato in ('11111222', '956781234', '"identificacion"', '"telefono_principal"', 'Ruta Ajena',
                     json.dumps('Dirección de prueba')):
            self.assertNotIn(dato, cuerpo)
        self.assertEqual(antes, (Venta.objects.count(), Recaudo.objects.count(), MovimientoCaja.objects.count()))

    def test_consultas_no_crecen_con_los_creditos(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def contar():
            with CaptureQueriesContext(connection) as q:
                self.clientes(), self.duplicados()
            return len(q)
        pocas = contar()
        for k in range(20):
            v = self.nueva_venta(fecha=DIA - timedelta(days=k + 2))
            self.nuevo_recaudo(v, DIA - timedelta(days=1))
        self.assertEqual(contar(), pocas, 'sin consultas por crédito')

    def test_cliente_con_muchos_creditos_activos_no_se_pierde(self):
        x = self.cliente_en(self.ruta, 'Rosa Pérez', '11111222-3', telefono='956781234')
        ids = {self.credito(x, fecha=date(2026, 9, k + 1)).id for k in range(6)}
        grupo = next(g for g in self.duplicados()['grupos'] if g['motivos'] == ['mismo_cliente'])
        self.assertEqual({f['venta_id'] for f in grupo['creditos']}, ids)
