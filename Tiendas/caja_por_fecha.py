"""Caja al cierre de un día según la FECHA de cada registro, no según cuándo se ingresó.

Muchas rutas registran los cobros (y a veces gastos o préstamos) al día siguiente. Si la caja de
un día se toma de la bitácora por hora de registro, esos cobros quedan en el día equivocado y la
caja «al cierre de ayer» sale más baja de lo real. Aquí se usa la misma regla que los cierres de
fechas anteriores (``Tiendas/cierres.py``):

    caja al cierre de D = caja actual − efecto de los registros vigentes con fecha posterior a D

La caja actual es el último saldo de la bitácora ``MovimientoCaja``. Los registros son cobros
(sin renovaciones), créditos nuevos (sin renovaciones), gastos, retiros y aportes con su importe
vigente (las correcciones y reversas ya están aplicadas). Los ajustes de caja, que no tienen un
registro con fecha, cuentan el día en que se hicieron. Solo se reconstruyen días desde que la
ruta tiene bitácora. Solo lectura.
"""
import datetime
from collections import defaultdict
from decimal import Decimal

from django.db.models import Sum

from Tiendas.cierres import _filtros_vigentes, _origenes_de_caja
from Tiendas.fecha_operativa import zona_horaria_tienda
from Tiendas.models import MovimientoCaja

CERO = Decimal('0')
LINEAS = {'RECAUDO': 'cobrado', 'APORTE': 'aportes', 'VENTA': 'prestado', 'GASTO': 'gastos', 'UTILIDAD': 'retiros'}
SIGNO = {'cobrado': 1, 'aportes': 1, 'prestado': -1, 'gastos': -1, 'retiros': -1, 'ajustes': 1}


def _inicio_dia(tienda, fecha):
    return datetime.datetime.combine(fecha, datetime.time.min, tzinfo=zona_horaria_tienda(tienda))


def efecto(lineas):
    """Cambio de caja de un día a partir de sus líneas (importes positivos por concepto)."""
    return sum((SIGNO[k] * v for k, v in lineas.items()), CERO)


class CajaPorFecha:
    """Caja al cierre de cualquier día posterior a ``desde`` (incluido ``desde``)."""

    def __init__(self, tienda, desde):
        self.tienda, self.desde = tienda, desde
        base = MovimientoCaja.objects.filter(tienda=tienda)
        primero = base.order_by('creado_en', 'id').values_list('creado_en', flat=True).first()
        ultimo = base.order_by('-creado_en', '-id').values_list('saldo_posterior', flat=True).first()
        zona = zona_horaria_tienda(tienda)
        self.historial_desde = primero.astimezone(zona).date() if primero else None
        self.actual = Decimal(ultimo) if ultimo is not None else None
        self.por_dia = defaultdict(lambda: defaultdict(Decimal))
        if primero is None:
            return
        for tipo, (modelo, campo_fecha, campo_valor, _signo, filtros) in _origenes_de_caja().items():
            filas = modelo.objects.filter(
                tienda_id=tienda.pk, **{campo_fecha + '__gt': desde}, **_filtros_vigentes(tipo, filtros, tienda.pk),
            ).order_by().values(campo_fecha).annotate(total=Sum(campo_valor)).values_list(campo_fecha, 'total')
            for dia, total in filas:
                self.por_dia[dia][LINEAS[tipo]] += Decimal(str(total or 0))
        ajustes = base.filter(creado_en__gte=_inicio_dia(tienda, desde + datetime.timedelta(days=1))) \
            .exclude(tipo__in=LINEAS).values_list('creado_en', 'delta')
        for creado, delta in ajustes:
            self.por_dia[creado.astimezone(zona).date()]['ajustes'] += delta

    @property
    def sin_historial(self):
        return self.actual is None

    def al_cierre(self, fecha):
        """Caja al cierre de ``fecha`` (None sin bitácora o antes de que empezara)."""
        if self.sin_historial or fecha < self.historial_desde - datetime.timedelta(days=1):
            return None
        if fecha < self.desde:
            raise ValueError('fecha anterior al rango cargado')
        return self.actual - sum((efecto(l) for d, l in self.por_dia.items() if d > fecha), CERO)

    def lineas(self, desde, hasta):
        """Suma por concepto de los registros con fecha entre ``desde`` y ``hasta`` (incluidos)."""
        total = defaultdict(Decimal)
        for d, l in self.por_dia.items():
            if desde <= d <= hasta:
                for k, v in l.items():
                    total[k] += v
        return total


def caja_al_cierre(tienda, fecha):
    """Caja al cierre de ``fecha`` por la fecha de cada registro (None si aún no había bitácora)."""
    caja = CajaPorFecha(tienda, fecha)
    if caja.sin_historial or caja.historial_desde > fecha:
        return None
    return caja.al_cierre(fecha)
