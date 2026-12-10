from django.urls import path
from . import agente_api, agente_clientes, agente_informe, dashboard_datos, sin_registro, vista_rutas, agente_rentabilidad, agente_semana, reporte_cobranza, reporte_cosechas, reporte_mora, reporte_rentabilidad, views
from .orden_visita import recorrido_ruta
from .suscripciones import vencer_suscripcion

urlpatterns = [
    path('recorrido/t/<int:tienda_id>/', recorrido_ruta, name='recorrido_ruta'),

    ###AGENTE (solo lectura, token propio; ver Tiendas/agente_api.py)###
    path('agente/rutas/', agente_api.rutas, name='agente_rutas'),
    path('agente/jornada/', agente_api.jornada, name='agente_jornada'),
    path('agente/cartera/', agente_api.cartera, name='agente_cartera'),
    path('agente/alertas/', agente_api.alertas, name='agente_alertas'),
    path('agente/cliente/', agente_api.cliente, name='agente_cliente'),
    path('agente/informe/', agente_informe.informe, name='agente_informe'),
    path('agente/semana/', agente_semana.semana, name='agente_semana'),
    path('agente/rentabilidad/', agente_rentabilidad.rentabilidad, name='agente_rentabilidad'),
    path('agente/clientes/', agente_clientes.clientes, name='agente_clientes'),
    path('agente/duplicados/', agente_clientes.duplicados, name='agente_duplicados'),

    
    ###TIENDA###
    path('list/', views.list_all_tiendas , name='list_tiendas'),
    path('list/admin/', views.list_tiendas_admin, name='list_tiendas_admin'),
    path('detail/', views.get_tienda_membresia, name='detail_tienda'),
    path('detail/admin/<str:pk>/', views.get_tienda_membresia_admin, name='tienda_membresia_admin'),
    path('dashboard/movimientos/<str:date1>/<str:date2>/t/<str:tienda_id>/', views.dashboard_movimientos, name='dashboard_movimientos'),
    path('dashboard/alertas/t/<str:tienda_id>/', dashboard_datos.dashboard_alertas, name='dashboard_alertas'),
    path('cierre/resumen/<str:fecha>/t/<str:tienda_id>/', views.cierre_resumen_movimientos, name='cierre_resumen_movimientos'),
    path('reportes/utilidad/<str:date1>/<str:date2>/t/<str:tienda_id>/', views.reporte_utilidad_diario, name='reporte_utilidad_diario'),
    path('reportes/cobranza/<str:inicio>/<str:fin>/t/<str:tienda_id>/', reporte_cobranza.reporte_cobranza, name='reporte_cobranza'),
    path('reportes/rentabilidad/<str:fecha>/t/<str:tienda_id>/', reporte_rentabilidad.reporte_rentabilidad, name='reporte_rentabilidad'),
    path('reportes/mora/<str:fecha>/t/<str:tienda_id>/', reporte_mora.reporte_mora, name='reporte_mora'),
    path('reportes/cosechas/t/<str:tienda_id>/', reporte_cosechas.reporte_cosechas, name='reporte_cosechas'),
    path('reportes/mis-rutas/', vista_rutas.mis_rutas, name='mis_rutas'),
    path('sin-registro/<str:fecha>/t/<str:tienda_id>/', sin_registro.sin_registro, name='sin_registro'),
    path('create/', views.post_tienda, name='create_tienda'),
    path('<int:pk>/update/', views.put_tienda, name='update_tienda'),
    path('<int:pk>/settings/', views.patch_tienda_settings, name='patch_tienda_settings'),
    path('<int:pk>/delete/', views.delete_tienda, name='delete_tienda'),
    path('<int:pk>/admin/delete/', views.delete_tienda_root, name='delete_tienda_root'),
    path('<int:pk>/admin/remove/', views.remove_tienda_admin, name='remove_tienda_admin'),
    path('list/tiendas/admin/', views.get_tiendas_admin, name='get_tiendas_admin'),

    # Alertas operativas — alcance del usuario autenticado
    path('alertas/', views.listar_alertas_operativas, name='listar_alertas_operativas'),
    path('alertas/pendientes/', views.listar_pendientes_alertas, name='listar_pendientes_alertas'),
    path('alertas/<int:pk>/estado/', views.cambiar_estado_alerta_operativa, name='cambiar_estado_alerta_operativa'),
    path('controles/inconsistencias/t/<str:tienda_id>/', views.auditoria_inconsistencias_tienda, name='auditoria_inconsistencias_tienda'),

    path('cierres/', views.get_cierres_caja, name='get_cierres_caja'),
    path('cierres/t/<str:tienda_id>/', views.get_cierres_caja, name='get_cierres_caja_admin'),
    path('caja/movimientos/', views.list_movimientos_caja, name='list_movimientos_caja'),
    path('caja/movimientos/t/<str:tienda_id>/', views.list_movimientos_caja, name='list_movimientos_caja_admin'),
    path('cierre/<str:fecha>/', views.get_caja_anterior , name='get_caja_anterior'),
    path('cierre/<str:fecha>/t/<str:tienda_id>/', views.get_caja_anterior , name='get_caja_anterior_admin'),
    path('cierre/post/<str:fecha>/', views.post_cierre_caja, name='post_cierre_caja'),
    path('cierre/post/<str:fecha>/t/<str:tienda_id>/', views.post_cierre_caja, name='post_cierre_caja_admin'),
    path('cierre/delete/<int:pk>/', views.delete_cierre_caja, name='delete_cierre_caja'),

    path('activate/mounth/<str:pk>/', views.activar_membresia_mensual, name='activar_membresia_mensual'),
    path('activate/year/<str:pk>/', views.activar_membresia_ano, name='activar_membresia_ano'),

    # Membresías — solicitud de pago + bot de Telegram
    path('solicitar-pago/', views.solicitar_pago, name='solicitar_pago'),
    path('solicitud-pago/actual/t/<str:tienda_id>/', views.solicitud_pago_actual, name='solicitud_pago_actual'),
    path('solicitud-pago/<str:codigo>/cancelar/', views.cancelar_solicitud_pago, name='cancelar_solicitud_pago'),
    path('solicitud-pago/<str:codigo>/', views.consultar_solicitud, name='consultar_solicitud'),
    path('solicitud-pago/<str:codigo>/comprobante/', views.adjuntar_comprobante, name='adjuntar_comprobante'),
    path('telegram/webhook/', views.telegram_webhook, name='telegram_webhook'),
    path('solicitudes/revision/', views.listar_solicitudes_revision, name='listar_solicitudes_revision'),
    path('solicitud/<str:codigo>/revisar/', views.revisar_solicitud_admin, name='revisar_solicitud_admin'),
    path('solicitud/<str:codigo>/comprobante/ver/', views.ver_comprobante, name='ver_comprobante'),
    path('cuenta-destino/', views.cuenta_destino, name='cuenta_destino'),
    path('configuracion/historial/', views.configuracion_historial, name='configuracion_historial'),

    # Informe de ingresos por membresías (solo root)
    path('ingresos/', views.ingresos_membresias, name='ingresos_membresias'),

    # Planes de membresía y precios (solo root)
    path('planes/', views.planes, name='planes'),

    # Panel de administración del root — KPIs globales
    path('admin/resumen/', views.admin_resumen, name='admin_resumen'),

    # Drill-down de una ruta (contacto, pagos, actividad) — solo root
    path('<int:pk>/admin/detalle/', views.admin_detalle_ruta, name='admin_detalle_ruta'),
    path('<int:pk>/admin/vencer/', vencer_suscripcion, name='vencer_suscripcion'),

    # Archivar / desarchivar una ruta (solo root)
    path('<int:pk>/archivar/', views.archivar_ruta, name='archivar_ruta'),
]
