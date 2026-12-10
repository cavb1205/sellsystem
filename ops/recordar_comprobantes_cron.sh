#!/bin/sh

# Cada hora: recuerda por Telegram los comprobantes de membresía sin confirmar.
set -eu
cd /home/cavb1205/sellsystem/sellsystem
exec /home/cavb1205/sellsystem/venv/bin/python manage.py recordar_comprobantes
