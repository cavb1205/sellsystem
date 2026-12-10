"""Plazos del pago de membresía: 7 días para el comprobante, 3 de revisión desde
que se sube, y recordatorios por Telegram de comprobantes sin confirmar."""
import datetime
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from Tiendas import test_renovacion_mensual as base
from Tiendas.management.commands.recordar_comprobantes import comprobantes_por_recordar
from Tiendas.models import CambioSuscripcion, SolicitudPago
from Tiendas import telegram_bot
from Tiendas.views import PLAZO_REVISION, _solicitud_fuera_plazo, comprobante_subido_en



@override_settings(ROOT_URLCONF='Tiendas.test_suscripciones')
class PlazosMembresiaTests(TestCase):
    setUp = base.RenovacionMensualTests.setUp
    iniciar = base.RenovacionMensualTests.iniciar
    actual = base.RenovacionMensualTests.actual
    enviar_imagen = base.RenovacionMensualTests.enviar_imagen

    def test_codigo_dura_siete_dias_para_subir_comprobante(self):
        r = self.iniciar()
        self.assertEqual(r.status_code, 201, r.data)
        s = SolicitudPago.objects.get(codigo=r.data['codigo'])
        self.assertAlmostEqual((s.expira - s.creada).total_seconds(), 7 * 86400, delta=60)

    def test_comprobante_subido_el_dia_seis_queda_en_revision_tres_dias(self):
        codigo = self.iniciar().data['codigo']
        hace6 = timezone.now() - datetime.timedelta(days=6)
        SolicitudPago.objects.filter(codigo=codigo).update(creada=hace6, expira=hace6 + datetime.timedelta(days=7))
        r = self.enviar_imagen(codigo)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.actual().data['solicitud']['estado'], 'pendiente_confirmacion')
        s = SolicitudPago.objects.get(codigo=codigo)
        registro = CambioSuscripcion.objects.get(solicitud_codigo=codigo, accion='comprobante_recibido')
        self.assertEqual(comprobante_subido_en(s), registro.fecha)
        CambioSuscripcion.objects.filter(pk=registro.pk).update(fecha=timezone.now())
        self.assertFalse(_solicitud_fuera_plazo(s))
        # Pasados los 3 días desde el comprobante sí queda fuera de plazo.
        CambioSuscripcion.objects.filter(solicitud_codigo=codigo, accion='comprobante_recibido').update(
            fecha=timezone.now() - PLAZO_REVISION - datetime.timedelta(minutes=1))
        self.assertTrue(_solicitud_fuera_plazo(s))

    def test_codigo_vencido_sigue_sin_aceptar_comprobante(self):
        codigo = self.iniciar().data['codigo']
        SolicitudPago.objects.filter(codigo=codigo).update(expira=timezone.now() - datetime.timedelta(minutes=1))
        self.assertEqual(self.enviar_imagen(codigo).status_code, 409)

    def test_recordatorios_a_las_12_y_48_horas_una_sola_vez(self):
        subido = timezone.now() - datetime.timedelta(days=1)
        s = SolicitudPago.objects.create(tienda=self.ruta, membresia=self.mensual, monto_acordado=12000,
            codigo='MM-REC1', estado='pendiente_confirmacion', expira=subido)
        CambioSuscripcion.objects.create(tienda=self.ruta, tienda_nombre='Ruta A', version=1,
            accion='comprobante_recibido', solicitud_codigo='MM-REC1', fecha=subido)
        def en(horas, minutos=0):
            return [h for sol, h, _ in comprobantes_por_recordar(subido + datetime.timedelta(hours=horas, minutes=minutos)) if sol.pk == s.pk]
        self.assertEqual(en(11, 59), [])
        self.assertEqual(en(12, 0), [12])
        self.assertEqual(en(12, 59), [12])
        self.assertEqual(en(13, 0), [])
        self.assertEqual(en(48, 30), [48])
        self.assertEqual(en(72, 30), [])
        s.estado = 'confirmada'; s.save()
        self.assertEqual(en(12, 30), [])

    @override_settings(TELEGRAM_BOT_TOKEN='x', TELEGRAM_ADMIN_CHAT_ID='1')
    def test_recordatorio_responde_al_mensaje_del_comprobante(self):
        s = SolicitudPago.objects.create(tienda=self.ruta, membresia=self.mensual, monto_acordado=12000,
            codigo='MM-REC2', estado='pendiente_confirmacion', expira=timezone.now() + datetime.timedelta(days=2),
            telegram_message_id='55')
        respuesta = {'ok': True, 'result': {'message_id': 77}}
        with patch('Tiendas.telegram_bot.requests.post') as post:
            post.return_value.json.return_value = respuesta
            self.assertEqual(telegram_bot.recordar_comprobante(s, 12, timezone.now()), '77')
            payload = post.call_args.kwargs['json']
            self.assertEqual(payload['reply_parameters']['message_id'], 55)
            self.assertNotIn('reply_markup', payload)
            self.assertIn('hace 12 h', payload['text'])
            self.assertIn('Ruta A', payload['text'])
            s.telegram_message_id = ''
            telegram_bot.recordar_comprobante(s, 48, timezone.now())
            payload = post.call_args.kwargs['json']
            self.assertNotIn('reply_parameters', payload)
            self.assertEqual(payload['reply_markup']['inline_keyboard'][0][0]['callback_data'], 'confirmar:MM-REC2')


@override_settings(ROOT_URLCONF='Tiendas.test_suscripciones')
class UltimoResultadoTests(TestCase):
    """La pantalla de membresía solo muestra resultados recientes."""
    setUp = base.RenovacionMensualTests.setUp
    actual = base.RenovacionMensualTests.actual

    def crear(self, estado, hace_dias, **extra):
        momento = timezone.now() - datetime.timedelta(days=hace_dias)
        s = SolicitudPago.objects.create(tienda=self.ruta, membresia=self.mensual, monto_acordado=12000,
            codigo=f'MM-{estado[:3].upper()}{hace_dias}', estado=estado, expira=momento, procesada=momento, **extra)
        SolicitudPago.objects.filter(pk=s.pk).update(creada=momento - datetime.timedelta(hours=1))
        return s

    def test_confirmacion_antigua_no_se_muestra(self):
        self.crear('confirmada', 40)
        self.assertIsNone(self.actual().data['solicitud'])

    def test_confirmacion_reciente_se_muestra_con_fecha(self):
        s = self.crear('confirmada', 1)
        r = self.actual().data['solicitud']
        self.assertEqual(r['estado'], 'confirmada')
        self.assertIsNotNone(r['procesada'])

    def test_rechazo_antiguo_no_bloquea_un_pago_nuevo(self):
        self.crear('rechazada', 20, comprobante='ficticio.jpg')
        self.assertIsNone(self.actual().data['solicitud'])

    def test_rechazo_reciente_se_muestra_salvo_pago_posterior(self):
        from Tiendas.models import PagoMembresia
        # El pago del setUp es de antes del rechazo.
        PagoMembresia.objects.filter(pk=self.pago.pk).update(creado=timezone.now() - datetime.timedelta(days=30))
        self.crear('rechazada', 1, comprobante='ficticio.jpg')
        self.assertEqual(self.actual().data['solicitud']['estado'], 'rechazada')
        # Una activación manual posterior deja atrás el rechazo.
        PagoMembresia.objects.create(tienda=self.ruta, membresia=self.mensual, fecha=timezone.localdate(),
            origen='manual', monto=12000, registrado_por=self.root)
        self.assertIsNone(self.actual().data['solicitud'])

    def test_codigo_viejo_sin_usar_no_aparece_como_vencido(self):
        s = self.crear('pendiente', 30)
        self.assertIsNone(self.actual().data['solicitud'])
        s.refresh_from_db(); self.assertEqual(s.estado, 'expirada')
