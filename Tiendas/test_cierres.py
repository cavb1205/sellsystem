"""Cierres anteriores: API real, SQLite desechable y caja auditada."""
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.db import transaction
from django.contrib.auth.models import User
from Tiendas.test_suscripciones import SuscripcionesTests
from Tiendas.models import Tienda, Cierre_Caja, MovimientoCaja
from Tiendas.caja import registrar_movimiento_caja
from Aportes.models import Aporte
from Gastos.models import Gasto, Tipo_Gasto
from Utilidades.models import Utilidad
from Ventas.models import Venta
from Recaudos.models import Recaudo
from Trabajadores.models import Perfil


@override_settings(ROOT_URLCONF='Tiendas.test_suscripciones')
class CierresAnterioresTests(TestCase):
    def setUp(self):
        SuscripcionesTests.setUp(self)
        clock = patch('Tiendas.fecha_operativa.timezone.now', return_value=datetime(2026,11,2,15,tzinfo=timezone.utc))
        clock.start(); self.addCleanup(clock.stop)
        self.api.force_authenticate(self.admin)
        Tienda.objects.filter(pk__in=[self.ruta.pk, self.otra.pk]).update(fecha_registro=date(2026,10,10))
        self.ruta.refresh_from_db(); self.otra.refresh_from_db()
        self.movimiento(datetime(2026,10,29,15,tzinfo=timezone.utc), 0)

    def movimiento(self, cuando, valor, tipo='AJUSTE', accion='CREACION', **origen):
        with patch('Tiendas.fecha_operativa.timezone.now', return_value=cuando), transaction.atomic():
            t = Tienda.objects.select_for_update().get(pk=self.ruta.pk)
            return registrar_movimiento_caja(t, valor, tipo=tipo, accion=accion, usuario=self.admin, **origen)

    def abono_tardio(self, valor=100, fecha='2026-10-30', cuando=None):
        cuando = cuando or datetime(2026,10,31,15,tzinfo=timezone.utc)
        with patch('Tiendas.fecha_operativa.timezone.now', return_value=cuando):
            r = self.api.post(f'/recaudos/create/t/{self.ruta.pk}/', {
                'venta': self.venta.pk, 'fecha_recaudo': fecha, 'valor_recaudo': valor,
            }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        return Recaudo.objects.get(pk=r.data['id'])

    def cerrar(self, fecha='2026-10-30', ruta=None):
        return self.api.post(f'/tiendas/cierre/post/{fecha}/t/{ruta or self.ruta.pk}/')

    def resumen(self, fecha='2026-10-30'):
        r = self.api.get(f'/tiendas/cierre/resumen/{fecha}/t/{self.ruta.pk}/')
        self.assertEqual(r.status_code, 200, r.data)
        return r.data['validacion_cierre']

    def test_lunes_cierra_viernes_sin_actividad_sabado_domingo_ni_lunes(self):
        info = self.resumen()
        self.assertTrue(info['puede_registrar']); self.assertEqual(Decimal(info['saldo_a_registrar']), 10000)
        r = self.cerrar(); self.assertEqual(r.status_code, 200, r.data)
        cierre = Cierre_Caja.objects.get(tienda=self.ruta)
        self.assertEqual(cierre.fecha_cierre, date(2026,10,30)); self.assertEqual(cierre.valor, 10000)
        self.assertEqual(self.resumen()['codigo'], 'cierre_existente')
        self.ruta.refresh_from_db(); self.venta.refresh_from_db()
        self.assertEqual(self.ruta.caja_inicial, 10000); self.assertEqual(self.venta.saldo_actual, 1100)
        self.assertEqual(MovimientoCaja.objects.count(), 1)

    def test_no_hay_limite_de_un_dia_si_el_historial_cubre_la_fecha(self):
        with patch('Tiendas.fecha_operativa.timezone.now', return_value=datetime(2026,12,20,15,tzinfo=timezone.utc)):
            self.assertEqual(self.cerrar().status_code, 200)

    def test_abonos_del_viernes_ingresados_el_sabado_permiten_cerrar_el_viernes(self):
        # Reproduce los importes y horas de R4 con datos exclusivamente locales.
        self.venta.valor_venta = 1000000
        self.venta.saldo_actual = 1200000
        self.venta.save(update_fields=['valor_venta', 'saldo_actual'])
        self.abono_tardio(100000, cuando=datetime(2026,10,31,3,26,tzinfo=timezone.utc))
        self.abono_tardio(30000, cuando=datetime(2026,10,31,17,27,tzinfo=timezone.utc))
        auditoria = list(MovimientoCaja.objects.values())
        info = self.resumen()
        self.assertTrue(info['puede_registrar'], info)
        self.assertEqual(Decimal(info['saldo_a_registrar']), 140000)
        self.assertFalse(Cierre_Caja.objects.exists())
        self.assertEqual(self.cerrar().status_code, 200)
        self.assertEqual(Cierre_Caja.objects.get().valor, 140000)
        self.assertEqual(list(MovimientoCaja.objects.values()), auditoria)
        self.ruta.refresh_from_db(); self.venta.refresh_from_db()
        self.assertEqual(self.ruta.caja_inicial, 140000)
        self.assertEqual(self.venta.saldo_actual, 1070000)

    def test_gasto_del_sabado_ingresado_despues_permite_cerrar_el_sabado(self):
        categoria = Tipo_Gasto.objects.create(tipo_gasto='Prueba')
        self.api.force_authenticate(self.worker)
        r = self.api.post(f'/gastos/create/t/{self.ruta.pk}/', {
            'fecha': '2026-10-31', 'valor': '1500', 'tipo_gasto': categoria.pk,
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Gasto.objects.get().fecha, date(2026, 10, 31))
        self.api.force_authenticate(self.admin)
        viernes = self.resumen()
        self.assertEqual(viernes['codigo'], 'saldo_reconstruido')
        self.assertEqual(Decimal(viernes['saldo_a_registrar']), 10000)
        self.assertEqual(Decimal(viernes['efecto_posterior']), -1500)
        self.assertEqual(Decimal(self.resumen('2026-10-31')['saldo_a_registrar']), 8500)
        r = self.cerrar('2026-10-31')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Cierre_Caja.objects.get().valor, 8500)

    def test_fecha_operativa_de_aporte_utilidad_y_credito_ingresados_tarde(self):
        datos = {'tienda': self.ruta, 'fecha': date(2026, 10, 30),
                 'trabajador': self.worker.perfil, 'valor': 100}
        aporte = Aporte.objects.create(**datos)
        utilidad = Utilidad.objects.create(**datos)
        venta = Venta.objects.create(
            tienda=self.ruta, cliente=self.cliente, fecha_venta=datos['fecha'],
            valor_venta=500, saldo_actual=600, interes=20, cuotas=20,
        )
        for tipo, origen, delta in [('APORTE', aporte, 100), ('UTILIDAD', utilidad, -100),
                                    ('VENTA', venta, -500)]:
            self.movimiento(datetime(2026, 11, 1, 15, tzinfo=timezone.utc),
                            delta, tipo, origen=origen)
        self.assertEqual(Decimal(self.resumen()['saldo_a_registrar']), 9500)
        self.assertEqual(self.cerrar().status_code, 200)

    def test_editar_fecha_de_gasto_conserva_auditoria_y_usa_la_fecha_elegida(self):
        gasto = Gasto.objects.create(
            tienda=self.ruta, trabajador=self.worker.perfil, fecha=date(2026, 10, 31),
            tipo_gasto=Tipo_Gasto.objects.create(tipo_gasto='Prueba'), valor=1500,
        )
        self.movimiento(datetime(2026, 11, 1, 15, tzinfo=timezone.utc),
                        -1500, 'GASTO', origen=gasto)
        r = self.api.put(f'/gastos/{gasto.pk}/update/', {
            'fecha': '2026-10-30', 'valor': '1500',
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(MovimientoCaja.objects.get(accion='CORRECCION').delta, 0)
        self.assertEqual(Decimal(self.resumen()['saldo_a_registrar']), 8500)
        self.assertEqual(self.cerrar().status_code, 200)

    def test_renovacion_sin_entrega_de_efectivo_no_bloquea(self):
        Venta.objects.create(
            tienda=self.ruta, cliente=self.cliente, fecha_venta=date(2026, 10, 31),
            valor_venta=500, saldo_actual=600, interes=20, cuotas=20,
            tipo_origen='Renovacion', origen_renovacion=self.venta,
        )
        self.assertEqual(self.cerrar().status_code, 200)

    def test_correccion_administrativa_de_fecha_de_credito_no_es_una_salida_nueva(self):
        venta = Venta.objects.create(
            tienda=self.ruta, cliente=self.cliente, fecha_venta=date(2026, 10, 31),
            valor_venta=500, saldo_actual=600, interes=20, cuotas=20,
        )
        self.movimiento(datetime(2026, 10, 31, 15, tzinfo=timezone.utc), -500, 'VENTA', origen=venta)
        Recaudo.objects.create(tienda=self.ruta, venta=venta, fecha_recaudo=date(2026, 10, 31),
                               valor_recaudo=0)
        antes = self.resumen()
        self.assertEqual(antes['codigo'], 'saldo_reconstruido')
        self.assertEqual(Decimal(antes['saldo_a_registrar']), 10000)
        r = self.api.patch(f'/ventas/{venta.pk}/correccion-administrativa/t/{self.ruta.pk}/', {
            'fecha_venta': '2026-10-30', 'cuotas': 20, 'motivo': 'Corregir fecha contable',
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Decimal(self.resumen()['saldo_a_registrar']), 9500)
        self.assertEqual(self.cerrar().status_code, 200)

    def test_abono_tardio_de_un_dia_anterior_al_cierre_tambien_esta_incluido(self):
        self.abono_tardio(fecha='2026-10-29')
        self.assertTrue(self.resumen()['puede_registrar'])
        self.assertEqual(self.cerrar().status_code, 200)

    def test_abono_que_corresponde_al_sabado_se_descuenta_al_cerrar_viernes(self):
        self.abono_tardio(fecha='2026-10-31')
        info = self.resumen()
        self.assertEqual(info['codigo'], 'saldo_reconstruido')
        self.assertEqual(Decimal(info['saldo_actual']), 10100)
        self.assertEqual(Decimal(info['saldo_a_registrar']), 10000)
        r = self.cerrar(); self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Cierre_Caja.objects.get().valor, 10000)
        self.ruta.refresh_from_db(); self.assertEqual(self.ruta.caja_inicial, 10100)

    def test_correccion_de_importe_y_abonos_tardios_de_r2_iquique(self):
        self.venta.valor_venta = 1000000
        self.venta.saldo_actual = 1200000
        self.venta.save(update_fields=['valor_venta', 'saldo_actual'])
        fecha = '2026-11-09'
        pago = self.abono_tardio(60000, fecha, datetime(2026, 11, 10, 2, 55, tzinfo=timezone.utc))
        with patch('Tiendas.fecha_operativa.timezone.now',
                   return_value=datetime(2026, 11, 10, 3, 1, tzinfo=timezone.utc)):
            r = self.api.put(f'/recaudos/{pago.pk}/update/', {
                'fecha_recaudo': fecha, 'valor_recaudo': 80000,
            }, format='json')
            self.assertEqual(r.status_code, 200, r.data)
        for hora, minuto, monto in [(3, 3, 40000), (18, 33, 60000), (18, 40, 30000), (22, 22, 50000)]:
            self.abono_tardio(monto, fecha, datetime(2026, 11, 10, hora, minuto, tzinfo=timezone.utc))

        with patch('Tiendas.fecha_operativa.timezone.now',
                   return_value=datetime(2026, 11, 10, 23, tzinfo=timezone.utc)):
            self.assertEqual(Decimal(self.resumen(fecha)['saldo_a_registrar']), 270000)
            self.assertFalse(Cierre_Caja.objects.exists())
            self.assertEqual(self.cerrar(fecha).status_code, 200)
        self.assertEqual(Cierre_Caja.objects.get().valor, 270000)
        self.assertEqual(MovimientoCaja.objects.get(accion='CORRECCION').delta, 20000)

    def test_correccion_posterior_de_abono_tardio_concilia_el_importe_final(self):
        pago = self.abono_tardio()
        self.assertTrue(self.resumen()['puede_registrar'])
        r = self.api.put(f'/recaudos/{pago.pk}/update/', {
            'fecha_recaudo': '2026-10-30', 'valor_recaudo': 50,
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Decimal(self.resumen()['saldo_a_registrar']), 10050)
        self.assertEqual(self.cerrar().status_code, 200)

    def test_correccion_de_abono_de_jornada_posterior_se_descuenta_con_su_importe_final(self):
        pago = self.abono_tardio(fecha='2026-10-31')
        r = self.api.put(f'/recaudos/{pago.pk}/update/', {
            'fecha_recaudo': '2026-10-31', 'valor_recaudo': 50,
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.ruta.refresh_from_db(); self.assertEqual(self.ruta.caja_inicial, 10050)
        r = self.cerrar(); self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Cierre_Caja.objects.get().valor, 10000)

    def test_correccion_sin_alta_auditada_no_se_considera_conciliada(self):
        r = self.api.put(f'/recaudos/{self.recaudo.pk}/update/', {
            'fecha_recaudo': self.recaudo.fecha_recaudo.isoformat(), 'valor_recaudo': 120,
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.cerrar().data['code'], 'historial_no_conciliado')

    def test_cambiar_solo_la_fecha_de_un_pago_usa_la_jornada_corregida(self):
        pago = self.abono_tardio(fecha='2026-10-31')
        self.ruta.refresh_from_db(); saldo = self.ruta.caja_inicial
        r = self.api.put(f'/recaudos/{pago.pk}/update/', {
            'fecha_recaudo': '2026-10-30', 'valor_recaudo': 100,
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        correccion = MovimientoCaja.objects.get(accion='CORRECCION')
        self.assertEqual(correccion.delta, 0)
        self.assertEqual(correccion.origen_id, pago.pk)
        self.assertEqual(correccion.saldo_anterior, saldo)
        self.assertEqual(correccion.saldo_posterior, saldo)
        self.ruta.refresh_from_db(); self.assertEqual(self.ruta.caja_inicial, saldo)
        self.assertEqual(Decimal(self.resumen()['saldo_a_registrar']), saldo)
        self.assertEqual(self.cerrar().status_code, 200)

    def test_guardar_abono_sin_cambios_no_crea_una_correccion_ni_bloquea(self):
        pago = self.abono_tardio()
        r = self.api.put(f'/recaudos/{pago.pk}/update/', {
            'fecha_recaudo': '2026-10-30', 'valor_recaudo': 100,
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(MovimientoCaja.objects.filter(accion='CORRECCION').exists())
        self.assertTrue(self.resumen()['puede_registrar'])

    def test_anular_y_reemplazar_abono_de_la_jornada_que_se_esta_cerrando(self):
        self.venta.valor_venta = 1000000
        self.venta.saldo_actual = 1200000
        self.venta.save(update_fields=['valor_venta', 'saldo_actual'])
        fecha = '2026-11-12'
        original = self.abono_tardio(150000, fecha, datetime(2026, 11, 13, 2, 13, tzinfo=timezone.utc))
        for monto, minuto in ((25000, 23), (30000, 25), (60000, 26)):
            self.abono_tardio(monto, fecha, datetime(2026, 11, 13, 17, minuto, tzinfo=timezone.utc))
        with patch('Tiendas.fecha_operativa.timezone.now',
                   return_value=datetime(2026, 11, 13, 17, 32, tzinfo=timezone.utc)):
            r = self.api.delete(f'/recaudos/{original.pk}/delete/')
            self.assertEqual(r.status_code, 200, r.data)
        self.abono_tardio(100000, fecha, datetime(2026, 11, 13, 17, 33, tzinfo=timezone.utc))

        with patch('Tiendas.fecha_operativa.timezone.now',
                   return_value=datetime(2026, 11, 13, 18, tzinfo=timezone.utc)):
            self.assertEqual(Decimal(self.resumen(fecha)['saldo_a_registrar']), 225000)
            self.assertEqual(self.cerrar(fecha).status_code, 200)
        self.assertEqual(Cierre_Caja.objects.get().valor, 225000)
        self.assertEqual(MovimientoCaja.objects.get(accion='REVERSA').delta, -150000)

    def test_correcciones_y_anulacion_del_mismo_abono_dejan_efecto_cero(self):
        pago = self.abono_tardio()
        r = self.api.put(f'/recaudos/{pago.pk}/update/', {
            'fecha_recaudo': '2026-10-30', 'valor_recaudo': 150,
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        r = self.api.delete(f'/recaudos/{pago.pk}/delete/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Decimal(self.resumen()['saldo_a_registrar']), 10000)
        self.assertEqual(self.cerrar().status_code, 200)

    def test_abono_corregido_a_cero_y_eliminado_no_necesita_reversa(self):
        pago = self.abono_tardio()
        r = self.api.put(f'/recaudos/{pago.pk}/update/', {
            'fecha_recaudo': '2026-10-30', 'valor_recaudo': 0,
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.api.delete(f'/recaudos/{pago.pk}/delete/').status_code, 200)
        self.assertFalse(MovimientoCaja.objects.filter(accion='REVERSA').exists())
        self.assertEqual(Decimal(self.resumen()['saldo_a_registrar']), 10000)
        self.assertEqual(self.cerrar().status_code, 200)

    def test_anular_un_abono_no_oculta_otro_abono_con_fecha_posterior(self):
        pago = self.abono_tardio()
        self.abono_tardio(fecha='2026-10-31')
        self.assertEqual(self.api.delete(f'/recaudos/{pago.pk}/delete/').status_code, 200)
        self.ruta.refresh_from_db(); self.assertEqual(self.ruta.caja_inicial, 10100)
        r = self.cerrar(); self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Cierre_Caja.objects.get().valor, 10000)

    def test_reversa_incompleta_o_con_origen_vigente_no_se_concilia(self):
        for importe, eliminado in ((-80, True), (-100, False)):
            with self.subTest(importe=importe, eliminado=eliminado), transaction.atomic():
                pago = self.abono_tardio()
                self.movimiento(datetime(2026, 11, 1, 15, tzinfo=timezone.utc),
                                importe, 'RECAUDO', 'REVERSA', origen=pago)
                if eliminado:
                    pago.delete()
                self.assertEqual(self.cerrar().data['code'], 'historial_no_conciliado')
                transaction.set_rollback(True)

    def test_anular_gasto_tardio_restaura_el_saldo_del_cierre(self):
        gasto = Gasto.objects.create(
            tienda=self.ruta, trabajador=self.worker.perfil, fecha=date(2026, 10, 30),
            tipo_gasto=Tipo_Gasto.objects.create(tipo_gasto='Prueba'), valor=1500,
        )
        self.movimiento(datetime(2026, 10, 31, 15, tzinfo=timezone.utc), -1500, 'GASTO', origen=gasto)
        self.assertEqual(self.api.delete(f'/gastos/{gasto.pk}/delete/').status_code, 200)
        self.assertEqual(Decimal(self.resumen()['saldo_a_registrar']), 10000)
        self.assertEqual(self.cerrar().status_code, 200)

    def test_alta_correccion_y_anulacion_tardias_en_cada_flujo_de_caja(self):
        Perfil.objects.create(trabajador=self.admin, tienda=self.ruta, identificacion='admin-caja')
        categoria = Tipo_Gasto.objects.create(tipo_gasto='Prueba')
        fecha = '2026-10-30'
        rutas = (
            ('aportes', 'APORTE', {'fecha': fecha}, 'valor', 1),
            ('gastos', 'GASTO', {'fecha': fecha, 'tipo_gasto': categoria.pk}, 'valor', -1),
            ('utilidades', 'UTILIDAD', {'fecha': fecha}, 'valor', -1),
            ('recaudos', 'RECAUDO', {'fecha_recaudo': fecha, 'venta': self.venta.pk}, 'valor_recaudo', 1),
            ('ventas', 'VENTA', {'fecha_venta': fecha, 'cliente': self.cliente.pk,
                                 'interes': 20, 'cuotas': 20, 'plazo': 'Diario'}, 'valor_venta', -1),
        )
        for recurso, tipo, datos, campo_importe, signo in rutas:
            with self.subTest(recurso=recurso):
                alta = self.api.post(f'/{recurso}/create/t/{self.ruta.pk}/', {
                    **datos, campo_importe: 100,
                }, format='json')
                self.assertEqual(alta.status_code, 200, alta.data)
                base = f'/{recurso}/{alta.data["id"]}'
                self.assertEqual(Decimal(self.resumen()['saldo_a_registrar']), 10000 + signo * 100)
                cambio = self.api.put(f'{base}/update/', {**datos, campo_importe: 125}, format='json')
                self.assertEqual(cambio.status_code, 200, cambio.data)
                self.assertEqual(Decimal(self.resumen()['saldo_a_registrar']), 10000 + signo * 125)
                baja = self.api.delete(f'{base}/delete/')
                self.assertEqual(baja.status_code, 200, baja.data)
                self.assertEqual(Decimal(self.resumen()['saldo_a_registrar']), 10000)
                self.assertEqual(list(MovimientoCaja.objects.filter(tipo=tipo).order_by('pk').values_list(
                    'accion', 'delta')), [('CREACION', signo * 100), ('CORRECCION', signo * 25),
                                         ('REVERSA', -signo * 125)])
        self.assertEqual(self.cerrar().status_code, 200)
        self.assertEqual(Cierre_Caja.objects.get().valor, 10000)

    def test_abono_tardio_sin_origen_verificable_no_se_acepta(self):
        pago = self.abono_tardio()
        Recaudo.objects.filter(pk=pago.pk).delete()
        self.assertEqual(self.cerrar().data['code'], 'historial_no_conciliado')

    def test_origen_de_otra_ruta_importe_distinto_o_renovacion_no_se_aceptan(self):
        pago = self.abono_tardio()
        for campos in ({'tienda': self.otra}, {'valor_recaudo': 99}, {'es_renovacion': True}):
            with self.subTest(campos=campos):
                with transaction.atomic():
                    Recaudo.objects.filter(pk=pago.pk).update(**campos)
                    self.assertEqual(self.cerrar().data['code'], 'historial_no_conciliado')
                    transaction.set_rollback(True)
        self.assertTrue(self.resumen()['puede_registrar'])

    def test_asientos_duplicados_del_mismo_abono_tardio_no_se_aceptan(self):
        pago = self.abono_tardio()
        self.movimiento(datetime(2026,11,1,15,tzinfo=timezone.utc), 100, 'RECAUDO', origen=pago)
        self.assertEqual(self.cerrar().data['code'], 'historial_no_conciliado')

    def test_abono_tardio_no_reemplaza_historial_anterior_al_dia_solicitado(self):
        self.abono_tardio(fecha='2026-10-27')
        self.assertEqual(self.cerrar('2026-10-28').data['code'], 'historial_insuficiente')

    def test_abono_tardio_no_oculta_otro_movimiento_posterior(self):
        self.abono_tardio()
        self.assertTrue(self.resumen()['puede_registrar'])
        self.movimiento(datetime(2026,11,1,15,tzinfo=timezone.utc), 50, 'APORTE')
        self.assertEqual(self.cerrar().data['code'], 'historial_no_conciliado')

    def test_movimiento_intermedio_bloquea_aunque_lunes_no_tenga_actividad(self):
        self.movimiento(datetime(2026,11,1,15,tzinfo=timezone.utc), 100, 'APORTE')
        info = self.resumen(); self.assertEqual(info['codigo'], 'historial_no_conciliado')
        r = self.cerrar(); self.assertEqual(r.status_code, 409, r.data)
        self.assertFalse(Cierre_Caja.objects.exists())

    def test_entradas_y_salidas_posteriores_se_descuentan_una_por_una(self):
        datos = {'tienda': self.ruta, 'trabajador': self.worker.perfil,
                 'fecha': date(2026, 10, 31), 'valor': 100}
        aporte = Aporte.objects.create(**datos)
        gasto = Gasto.objects.create(**datos, tipo_gasto=Tipo_Gasto.objects.create(tipo_gasto='Prueba'))
        self.movimiento(datetime(2026, 10, 31, 15, tzinfo=timezone.utc), 100, 'APORTE', origen=aporte)
        self.movimiento(datetime(2026, 10, 31, 16, tzinfo=timezone.utc), -100, 'GASTO', origen=gasto)
        self.ruta.refresh_from_db(); self.assertEqual(self.ruta.caja_inicial, 10000)
        self.assertEqual(self.resumen()['codigo'], 'saldo_reconstruido')
        r = self.cerrar(); self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Cierre_Caja.objects.get().valor, 10000)
        # Si uno de los dos no tiene respaldo exacto en la bitácora, no se compensa.
        Cierre_Caja.objects.all().delete()
        Gasto.objects.filter(pk=gasto.pk).update(valor=150)
        self.assertEqual(self.cerrar().data['code'], 'historial_no_conciliado')

    def test_correccion_o_anulacion_posterior_no_se_pierde_aunque_no_quede_registro_original(self):
        for accion in ('CORRECCION', 'REVERSA'):
            with self.subTest(accion=accion):
                self.movimiento(datetime(2026,11,1,15,tzinfo=timezone.utc), -50, 'RECAUDO', accion)
                self.assertEqual(self.cerrar().data['code'], 'historial_no_conciliado')
        self.assertFalse(Cierre_Caja.objects.exists())

    def test_registro_con_fecha_posterior_sin_auditoria_no_se_ignora(self):
        Aporte.objects.create(tienda=self.ruta, trabajador=self.worker.perfil, fecha=date(2026,11,1), valor=100)
        self.assertEqual(self.cerrar().data['code'], 'historial_no_conciliado')
        self.assertFalse(Cierre_Caja.objects.exists())

    def _operar(self, cuando, metodo, url, datos, usuario=None):
        self.api.force_authenticate(usuario or self.admin)
        with patch('Tiendas.fecha_operativa.timezone.now', return_value=cuando):
            r = getattr(self.api, metodo)(url, datos, format='json')
        self.api.force_authenticate(self.admin)
        self.assertEqual(r.status_code, 200, r.data)
        return r

    def test_admin_cierra_dias_anteriores_aunque_hoy_ya_haya_cobros_y_gastos(self):
        # Caso reportado: la ruta ya trabaja hoy (2026-11-02) y el administrador
        # cuadra varios días atrás. Cada cierre debe guardar el saldo real de
        # ESA jornada, igual al que tenía la caja al terminar ese día.
        tid = self.ruta.pk
        categoria = Tipo_Gasto.objects.create(tipo_gasto='Prueba')
        self.venta.valor_venta = 100000; self.venta.saldo_actual = 120000
        self.venta.save(update_fields=['valor_venta', 'saldo_actual'])
        jornada = {  # día -> hora UTC (mediodía en Chile)
            '2026-10-30': datetime(2026,10,30,15,tzinfo=timezone.utc),
            '2026-10-31': datetime(2026,10,31,15,tzinfo=timezone.utc),
            '2026-11-01': datetime(2026,11,1,15,tzinfo=timezone.utc),
            '2026-11-02': datetime(2026,11,2,14,tzinfo=timezone.utc),
        }
        fin_de_dia = {}
        for dia, cuando in jornada.items():
            self._operar(cuando, 'post', f'/recaudos/create/t/{tid}/',
                         {'venta': self.venta.pk, 'fecha_recaudo': dia, 'valor_recaudo': 7000})
            self._operar(cuando, 'post', f'/gastos/create/t/{tid}/',
                         {'fecha': dia, 'valor': '1200', 'tipo_gasto': categoria.pk}, self.worker)
            self.ruta.refresh_from_db(); fin_de_dia[dia] = self.ruta.caja_inicial
        # Un abono del 31 ingresado hoy también pertenece al 31.
        self._operar(jornada['2026-11-02'], 'post', f'/recaudos/create/t/{tid}/',
                     {'venta': self.venta.pk, 'fecha_recaudo': '2026-10-31', 'valor_recaudo': 300})
        fin_de_dia['2026-10-31'] += 300; fin_de_dia['2026-11-01'] += 300
        self.ruta.refresh_from_db(); caja_hoy = self.ruta.caja_inicial

        for dia in ('2026-11-01', '2026-10-30', '2026-10-31'):
            with self.subTest(dia=dia):
                info = self.resumen(dia)
                self.assertTrue(info['puede_registrar'], info)
                self.assertEqual(info['codigo'], 'saldo_reconstruido')
                self.assertEqual(Decimal(info['saldo_a_registrar']), fin_de_dia[dia])
                r = self.cerrar(dia); self.assertEqual(r.status_code, 200, r.data)
                self.assertEqual(Decimal(r.data['valor']), fin_de_dia[dia])
        r = self.cerrar('2026-11-02'); self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Decimal(r.data['valor']), caja_hoy)
        self.ruta.refresh_from_db(); self.assertEqual(self.ruta.caja_inicial, caja_hoy)
        self.assertEqual(Cierre_Caja.objects.filter(tienda=self.ruta).count(), 4)

    def test_registro_de_jornada_posterior_hecho_antes_del_corte_tambien_se_descuenta(self):
        # Un aporte cargado el 30 y luego reasignado a la jornada del 31 queda
        # fuera del saldo del 30, aunque su asiento sea anterior al corte.
        aporte = Aporte.objects.create(tienda=self.ruta, trabajador=self.worker.perfil,
                                       fecha=date(2026, 10, 31), valor=250)
        self.movimiento(datetime(2026, 10, 30, 20, tzinfo=timezone.utc), 250, 'APORTE', origen=aporte)
        info = self.resumen()
        self.assertEqual(info['codigo'], 'saldo_reconstruido')
        self.assertEqual(Decimal(info['saldo_a_registrar']), 10000)

    def test_trabajador_sigue_sin_poder_cerrar_dias_anteriores_con_movimientos_de_hoy(self):
        self.abono_tardio(fecha='2026-11-02', cuando=datetime(2026,11,2,14,tzinfo=timezone.utc))
        self.api.force_authenticate(self.worker)
        r = self.cerrar('2026-11-01'); self.assertEqual(r.status_code, 403, r.data)
        self.assertEqual(r.data['code'], 'solo_hoy_trabajador')
        self.assertFalse(Cierre_Caja.objects.exists())

    def _visita_sin_abono(self, fecha, cuando):
        with patch('Tiendas.fecha_operativa.timezone.now', return_value=cuando):
            r = self.api.post(f'/recaudos/create/nopay/t/{self.ruta.pk}/', {
                'venta': self.venta.pk, 'fecha_recaudo': fecha,
                'visita_blanco': {'tipo_falla': 'Casa o Local Cerrado', 'comentario': ''},
            }, format='json')
        self.assertIn(r.status_code, (200, 201), r.data)
        return Recaudo.objects.get(venta=self.venta, fecha_recaudo=fecha, visita_blanco__isnull=False)

    def _editar_abono(self, recaudo, valor, cuando):
        with patch('Tiendas.fecha_operativa.timezone.now', return_value=cuando):
            r = self.api.put(f'/recaudos/{recaudo.pk}/update/', {
                'fecha_recaudo': recaudo.fecha_recaudo.isoformat(), 'valor_recaudo': valor,
            }, format='json')
        self.assertEqual(r.status_code, 200, r.data)

    def test_visita_sin_abono_editada_a_abono_no_bloquea_los_cierres_anteriores(self):
        # Caso real (ruta Finanzas): falla del 31 editada hoy a un abono de 600.
        hoy = datetime(2026, 11, 2, 14, tzinfo=timezone.utc)
        visita = self._visita_sin_abono('2026-10-31', datetime(2026, 10, 31, 15, tzinfo=timezone.utc))
        self._editar_abono(visita, 600, hoy)
        self.ruta.refresh_from_db(); self.assertEqual(self.ruta.caja_inicial, 10600)
        viernes = self.resumen('2026-10-30')
        self.assertTrue(viernes['puede_registrar'], viernes)
        self.assertEqual(Decimal(viernes['saldo_a_registrar']), 10000)
        sabado = self.resumen('2026-10-31')
        self.assertTrue(sabado['puede_registrar'], sabado)
        self.assertEqual(Decimal(sabado['saldo_a_registrar']), 10600)
        self.assertEqual(self.cerrar('2026-10-31').status_code, 200)
        self.assertEqual(Cierre_Caja.objects.get().valor, 10600)

    def test_visita_editada_a_abono_y_luego_eliminada_tambien_concilia(self):
        hoy = datetime(2026, 11, 2, 14, tzinfo=timezone.utc)
        visita = self._visita_sin_abono('2026-10-31', datetime(2026, 10, 31, 15, tzinfo=timezone.utc))
        self._editar_abono(visita, 600, hoy)
        with patch('Tiendas.fecha_operativa.timezone.now', return_value=hoy):
            self.assertEqual(self.api.delete(f'/recaudos/{visita.pk}/delete/').status_code, 200)
        self.ruta.refresh_from_db(); self.assertEqual(self.ruta.caja_inicial, 10000)
        info = self.resumen('2026-10-31')
        self.assertTrue(info['puede_registrar'], info)
        self.assertEqual(Decimal(info['saldo_a_registrar']), 10000)

    def test_correccion_sin_alta_que_no_parte_de_cero_sigue_bloqueando(self):
        # Un abono con importe previo sin auditar no se puede reconstruir.
        aporte = Aporte.objects.create(tienda=self.ruta, trabajador=self.worker.perfil,
                                       fecha=date(2026, 10, 31), valor=120)
        self.movimiento(datetime(2026, 11, 1, 15, tzinfo=timezone.utc), 20, 'APORTE', 'CORRECCION', origen=aporte)
        self.assertEqual(self.cerrar().data['code'], 'historial_no_conciliado')

    def _lista_cierres(self):
        r = self.api.get(f'/tiendas/cierres/t/{self.ruta.pk}/')
        self.assertEqual(r.status_code, 200, r.data)
        return {c['fecha_cierre']: c for c in r.data}

    def test_cierre_hecho_a_media_jornada_se_marca_desactualizado(self):
        # Se cierra hoy a mediodía y después entra otro abono del mismo día.
        r = self.cerrar('2026-11-02'); self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self._lista_cierres()['2026-11-02']['verificacion']['estado'], 'coincide')
        self.abono_tardio(250, fecha='2026-11-02', cuando=datetime(2026, 11, 2, 20, tzinfo=timezone.utc))
        v = self._lista_cierres()['2026-11-02']['verificacion']
        self.assertEqual(v['estado'], 'desactualizado')
        self.assertEqual(Decimal(v['saldo_del_dia']), 10250)
        self.assertEqual(Decimal(v['diferencia']), 250)
        # El aviso es informativo: no cambia el cierre ni la caja.
        self.assertEqual(Cierre_Caja.objects.get().valor, 10000)
        self.ruta.refresh_from_db(); self.assertEqual(self.ruta.caja_inicial, 10250)

    def test_abono_tardio_de_un_dia_ya_cerrado_lo_desactualiza_y_rehacerlo_lo_corrige(self):
        self.assertEqual(self.cerrar().status_code, 200)               # 30-10 = 10000
        self.abono_tardio(fecha='2026-11-01', cuando=datetime(2026, 11, 1, 15, tzinfo=timezone.utc))
        self.assertEqual(self._lista_cierres()['2026-10-30']['verificacion']['estado'], 'coincide')
        self.abono_tardio(300, fecha='2026-10-30',                      # tarde, para el 30
                          cuando=datetime(2026, 11, 2, 12, tzinfo=timezone.utc))
        info = self.resumen()
        self.assertEqual(info['codigo'], 'cierre_existente')
        v = info['cierre_existente']['verificacion']
        self.assertEqual((v['estado'], Decimal(v['diferencia'])), ('desactualizado', 300))
        cierre = Cierre_Caja.objects.get()
        self.assertEqual(self.api.delete(f'/tiendas/cierre/delete/{cierre.pk}/').status_code, 200)
        r = self.cerrar(); self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Decimal(r.data['valor']), 10300)
        self.assertEqual(self._lista_cierres()['2026-10-30']['verificacion']['estado'], 'coincide')

    def test_cierre_anterior_a_la_bitacora_o_caja_sin_respaldo_no_se_verifica(self):
        Cierre_Caja.objects.create(tienda=self.ruta, fecha_cierre=date(2026, 10, 20), valor=1)
        self.assertEqual(self.cerrar().status_code, 200)
        lista = self._lista_cierres()
        self.assertEqual(lista['2026-10-20']['verificacion'],
                         {'estado': 'sin_verificacion', 'saldo_del_dia': None, 'diferencia': None})
        self.assertEqual(lista['2026-10-30']['verificacion']['estado'], 'coincide')
        Tienda.objects.filter(pk=self.ruta.pk).update(caja_inicial=15000)
        self.assertEqual(self._lista_cierres()['2026-10-30']['verificacion']['estado'], 'sin_verificacion')

    def test_fallas_y_movimientos_de_delta_cero_no_bloquean_el_cierre(self):
        Recaudo.objects.create(tienda=self.ruta, venta=self.venta, fecha_recaudo=date(2026,11,1), valor_recaudo=0)
        self.movimiento(datetime(2026,11,1,15,tzinfo=timezone.utc), 0, 'RECAUDO')
        self.assertTrue(self.resumen()['puede_registrar'])
        self.assertEqual(self.cerrar().status_code, 200)

    def test_no_inventa_historia_para_una_fecha_anterior_al_primer_movimiento_auditado(self):
        self.assertEqual(self.cerrar('2026-10-28').data['code'], 'historial_insuficiente')
        self.assertFalse(Cierre_Caja.objects.exists())

    def test_ruta_sin_historial_no_habilita_un_cierre_antiguo_pero_si_hoy(self):
        self.assertEqual(self.cerrar(ruta=self.otra.pk).data['code'], 'historial_insuficiente')
        self.assertEqual(self.cerrar('2026-11-02', ruta=self.otra.pk).status_code, 200)

    def test_saldo_sin_respaldo_de_la_bitacora_no_se_cierra_historicamente(self):
        Tienda.objects.filter(pk=self.ruta.pk).update(caja_inicial=15000)
        self.assertEqual(self.cerrar().data['code'], 'saldo_sin_respaldo')
        self.assertFalse(Cierre_Caja.objects.exists())

    def test_no_acepta_futuro_fecha_invalida_ni_antes_de_crear_la_ruta(self):
        for fecha, codigo in [('2026-11-03', 'fecha_futura'), ('2026-10-09', 'fecha_anterior_ruta')]:
            r = self.cerrar(fecha); self.assertEqual(r.status_code, 400, r.data); self.assertEqual(r.data['code'], codigo)
        self.assertEqual(self.cerrar('2026-02-30').status_code, 400)
        self.assertFalse(Cierre_Caja.objects.exists())

    def test_trabajador_solo_hoy_incluso_llamando_directamente_a_api(self):
        self.api.force_authenticate(self.worker)
        self.assertEqual(self.resumen()['codigo'], 'solo_hoy_trabajador')
        self.assertEqual(self.cerrar().status_code, 403)
        # Hoy el crédito de prueba tiene cuota sin pago ni falla: primero hay que liquidarlo.
        self.assertEqual(self.cerrar('2026-11-02').data['code'], 'pendientes_por_liquidar')
        from Recaudos.models import Visita_Blanco
        Recaudo.objects.create(tienda=self.ruta, venta=self.venta, fecha_recaudo=date(2026,11,2), valor_recaudo=0,
                               visita_blanco=Visita_Blanco.objects.create(tipo_falla='Casa o Local Cerrado'))
        self.assertEqual(self.cerrar('2026-11-02').status_code, 200)

    def test_root_puede_hacer_el_cierre_anterior_y_otra_persona_no_accede_a_la_ruta(self):
        self.api.force_authenticate(self.root); self.assertEqual(self.cerrar().status_code, 200)
        otro = User.objects.create_user('otro-admin-cierres', is_staff=True)
        self.api.force_authenticate(otro); self.assertEqual(self.cerrar('2026-10-31').status_code, 403)
        self.assertEqual(Cierre_Caja.objects.count(), 1)

    def test_doble_envio_no_duplica_y_la_consulta_no_escribe(self):
        before = MovimientoCaja.objects.count()
        self.resumen(); self.assertFalse(Cierre_Caja.objects.exists())
        self.assertEqual(self.cerrar().status_code, 200)
        self.assertEqual(self.cerrar().status_code, 409)
        self.assertEqual(Cierre_Caja.objects.count(), 1)
        self.assertEqual(MovimientoCaja.objects.count(), before)

    def test_movimiento_entre_consulta_y_guardado_obliga_a_revalidar(self):
        self.assertTrue(self.resumen()['puede_registrar'])
        self.movimiento(datetime(2026,11,2,15,tzinfo=timezone.utc), 25, 'GASTO')
        self.assertEqual(self.cerrar().status_code, 409)
        self.assertFalse(Cierre_Caja.objects.exists())

    def test_corte_por_zona_de_ruta_no_por_fecha_utc(self):
        # 02:30 UTC del sábado aún es viernes en Santiago (UTC-3).
        self.movimiento(datetime(2026,10,31,2,30,tzinfo=timezone.utc), 100)
        self.assertEqual(self.cerrar().status_code, 200)
        # El sábado local comienza a las 03:00 UTC.
        self.movimiento(datetime(2026,10,31,3,30,tzinfo=timezone.utc), 25)
        r = self.cerrar('2026-10-29'); self.assertEqual(r.status_code, 409)

    def test_hoy_y_fechas_futuras_respetan_la_zona_de_la_ruta(self):
        with patch('Tiendas.fecha_operativa.timezone.now', return_value=datetime(2026,11,2,1,tzinfo=timezone.utc)):
            self.assertEqual(self.resumen()['hoy'], '2026-11-01')
            self.assertEqual(self.cerrar('2026-11-02').data['code'], 'fecha_futura')

    def test_hoy_se_puede_cerrar_aunque_el_registro_de_creacion_sea_del_dia_utc_siguiente(self):
        Tienda.objects.filter(pk=self.ruta.pk).update(fecha_registro=date(2026,11,3))
        with patch('Tiendas.fecha_operativa.timezone.now', return_value=datetime(2026,11,3,1,tzinfo=timezone.utc)):
            self.assertEqual(self.cerrar('2026-11-02').status_code, 200)
