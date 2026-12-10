"""Recuerda por Telegram los comprobantes de membresía que siguen sin confirmar.

Corre cada hora (ops/recordar_comprobantes_cron.sh). No guarda estado: cada
comprobante se recuerda cuando su antigüedad cae dentro de la hora de cada
recordatorio (12 h y 48 h después de subido), así una ejecución por hora lo
envía una sola vez.
"""
import datetime

from django.core.management.base import BaseCommand
from django.utils import timezone

from Tiendas import telegram_bot
from Tiendas.models import SolicitudPago
from Tiendas.views import PLAZO_REVISION, comprobantes_subidos_en

RECORDATORIOS_HORAS = (12, 48)


def comprobantes_por_recordar(ahora=None):
    """Devuelve [(solicitud, horas, vence)] de los comprobantes que toca recordar ahora."""
    ahora = ahora or timezone.now()
    resultado = []
    pendientes = list(SolicitudPago.objects.filter(estado='pendiente_confirmacion').select_related('tienda'))
    subidos = comprobantes_subidos_en(pendientes)
    for solicitud in pendientes:
        subido = subidos[solicitud.pk]
        antiguedad = ahora - subido
        for horas in RECORDATORIOS_HORAS:
            inicio = datetime.timedelta(hours=horas)
            if inicio <= antiguedad < inicio + datetime.timedelta(hours=1) and antiguedad < PLAZO_REVISION:
                resultado.append((solicitud, horas, subido + PLAZO_REVISION))
    return resultado


class Command(BaseCommand):
    help = 'Recuerda por Telegram los comprobantes de membresía sin confirmar'

    def handle(self, *args, **options):
        enviados = 0
        for solicitud, horas, vence in comprobantes_por_recordar():
            if telegram_bot.recordar_comprobante(solicitud, horas, vence):
                enviados += 1
        self.stdout.write(f'{timezone.now():%Y-%m-%d %H:%M} {enviados} recordatorio(s) enviado(s).')
