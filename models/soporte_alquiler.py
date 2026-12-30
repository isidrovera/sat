# -*- coding: utf-8 -*-
from odoo import _, models, fields, api, exceptions
from dateutil.relativedelta import relativedelta
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.http import request
from datetime import datetime, timedelta
from pytz import timezone, UTC
import requests
import json
import logging
import base64
import re
import hashlib

from odoo.tools import html2plaintext

_logger = logging.getLogger(__name__)

# Marcadores privados de ejecución. Un contexto enviado por RPC no puede
# reproducir la identidad de estos objetos.
_TICKET_INFORME_INTERNO = object()
_TICKET_CIERRE_INTERNO = object()


class TicketAlquiler(models.Model):
    _name = 'ticket.alquiler'
    _description = 'Ticket de Servicio Técnico'
    _inherit = ['mail.thread', 'mail.activity.mixin', 'ticket.informe.mixin']

    name = fields.Char('TICKET N°', default='New', copy=False, required=True, readonly=True)

    url = fields.Char('URL', compute='_compute_url', store=True)
    calendar_event_id = fields.Many2one('calendar.event', string='Evento de Calendario')

    def _compute_url(self):
        base_url = self.env['ir.config_parameter'].sudo().get_param('web.base.url')
        for record in self:
            record.url = f"{base_url}/web#id={record.id}&model=ticket.alquiler&view_type=form"

    # ============================================================
    # CAMPOS NUEVOS — EVALUACIONES DINÁMICAS
    # ============================================================

    ticket_componente_eval_ids = fields.One2many(
        'ticket.componente.evaluacion',
        'ticket_id',
        string='Evaluaciones de Componentes'
    )

    ticket_accesorio_eval_ids = fields.One2many(
        'ticket.accesorio.evaluacion',
        'ticket_id',
        string='Evaluaciones de Accesorios'
    )

    ticket_intervencion_ids = fields.One2many(
        'ticket.componente.intervencion',
        'ticket_id',
        string='Intervenciones'
    )

    ticket_pedido_ids = fields.One2many(
        'ticket.repuesto.pedido',
        'ticket_id',
        string='Pedidos de Repuestos'
    )

    ticket_componente_eval_count = fields.Integer(
        string='Componentes',
        compute='_compute_eval_counts'
    )

    ticket_accesorio_eval_count = fields.Integer(
        string='Accesorios',
        compute='_compute_eval_counts'
    )

    ticket_pedido_count = fields.Integer(
        string='Pedidos',
        compute='_compute_eval_counts'
    )

    @api.depends('ticket_componente_eval_ids', 'ticket_accesorio_eval_ids', 'ticket_pedido_ids')
    def _compute_eval_counts(self):
        for record in self:
            record.ticket_componente_eval_count = len(record.ticket_componente_eval_ids)
            record.ticket_accesorio_eval_count = len(record.ticket_accesorio_eval_ids)
            record.ticket_pedido_count = len(record.ticket_pedido_ids)

    # ============================================================
    # CAMPOS EXISTENTES — SIN CAMBIOS
    # ============================================================
    def action_enviar_informe_administracion(self):
        """
        Envía el informe técnico al área de administración para que
        tomen la decisión sobre el destino del equipo (alquiler o venta).
        Adjunta automáticamente el reporte PDF del ticket.
        """
        self.ensure_one()

        # Validaciones mínimas
        errores = []
        if not self.product_alquiler:
            errores.append("• El equipo (modelo) es requerido")
        if not self.contometrok_id:
            errores.append("• El contómetro K es requerido")

        if errores:
            raise UserError(_(
                "No se puede enviar el informe a administración:\n\n%s"
            ) % "\n".join(errores))

        if self.estado != 'finalizado':
            self._validar_evaluaciones_ticket()
            if (not self.informe_generado or not self.informe_huella_datos
                    or self.informe_huella_datos != self._calcular_huella_datos_informe()):
                self.action_generar_informe()
        if not html2plaintext(self.informe_id or '').strip():
            raise UserError(_('El informe técnico es requerido.'))
        try:
            tmpl = self.env.ref('sat.email_template_ticket_admin_decision')
            tmpl.send_mail(self.id, force_send=False)

            self.message_post(body=_(
                "📤 <b>Informe técnico programado para envío a Administración</b><br/>"
                "Equipo: %s (Serie: %s)<br/>"
                "Pendiente de decisión: alquiler o venta."
            ) % (
                self.product_alquiler.name.name if self.product_alquiler.name else 'N/A',
                self.serie_id_r or 'N/A',
            ))

            _logger.info(
                "[action_enviar_informe_administracion] Informe enviado | ticket=%s | equipo=%s",
                self.name, self.serie_id_r
            )

            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Informe en cola'),
                    'message': _('El informe técnico quedó preparado para envío a Administración.'),
                    'type': 'success',
                    'sticky': False,
                }
            }

        except Exception as e:
            _logger.error(
                "[action_enviar_informe_administracion] Error enviando informe | ticket=%s | error=%s",
                self.name, str(e)
            )
            raise UserError(_(
                "Error al enviar el informe a administración:\n%s"
            ) % str(e))
    reporter_name = fields.Char(string="Nombre de quien reporta")
    reporter_phone = fields.Char(string="Numero de quien reporto")
    problem_photo = fields.Binary(string="Foto del problema")

    responsable = fields.Many2one("res.users", string="Técnico", tracking=True, index=True)
    nombre_responsable = fields.Char(string="Nombre del Técnico", related="responsable.name", store=True)

    priority = fields.Selection([("0", "Low"), ("1", "Medium"), ("2", "High"), ("3", "Very High")],
                                string="Prioridad", default="1")
    partner_id = fields.Many2one("res.partner", string="Empresa", tracking=True)
    nombre_cliente = fields.Char(related='partner_id.name', string='Nombre de cliente', store=True)

    description = fields.Text(tracking=True)
    informe_id = fields.Html(string='Notas de reparación')
    modalidad_atencion = fields.Selection([
        ('cliente', 'Presencial en cliente'),
        ('taller', 'Taller'),
        ('remoto', 'Remoto'),
    ], string='Modalidad de atención', readonly=True, copy=False, index=True,
       help='Se conserva la modalidad del servicio aunque posteriormente cambie el estado de la máquina.')
    requiere_control_externo = fields.Boolean(
        string='Requiere GPS, evidencias y conformidad',
        compute='_compute_requiere_control_externo',
    )
    informe_huella_datos = fields.Char(
        string='Huella de datos del informe', readonly=True, copy=False,
    )

    # ============================================================
    # AUTOMATIZACIÓN SAT — INTEGRACIÓN NO INVASIVA
    # ============================================================
    # Estos campos NO reemplazan el flujo actual del ticket.
    # Sirven únicamente para trazabilidad, idempotencia y correlación
    # con sat.automation.event.
    automation_event_id = fields.Many2one(
        'sat.automation.event',
        string='Evento de automatización origen',
        readonly=True,
        copy=False,
        index=True,
        ondelete='set null',
        tracking=True,
    )
    automation_source = fields.Char(
        string='Origen automático',
        readonly=True,
        copy=False,
        index=True,
        tracking=True,
    )
    automation_event_type = fields.Char(
        string='Tipo de evento automático',
        readonly=True,
        copy=False,
        index=True,
        tracking=True,
    )
    automation_last_event_at = fields.Datetime(
        string='Último evento automático',
        readonly=True,
        copy=False,
        index=True,
    )
    automation_last_event_uuid = fields.Char(
        string='Último UUID de automatización',
        readonly=True,
        copy=False,
        index=True,
    )
    automation_event_count = fields.Integer(
        string='Eventos automáticos relacionados',
        default=0,
        readonly=True,
        copy=False,
    )

    estado = fields.Selection([
        ('nuevo', 'Nuevo'),
        ('proceso', 'Asignado'),
        ('en_ruta', 'En Ruta'),
        ('en_sitio', 'En Sitio'),
        ('en_revision', 'En Revisión'),
        ('finalizado', 'Finalizado'),
    ], tracking=True, default='nuevo')

    # Barra de estados manual: no sustituye al campo estado ni altera los
    # writes automáticos de GPS. La autorización se valida también en servidor.
    estado_manual = fields.Selection([
        ('nuevo', 'Nuevo'),
        ('proceso', 'Asignado'),
        ('en_ruta', 'En Ruta'),
        ('en_sitio', 'En Sitio'),
        ('en_revision', 'En Revisión'),
        ('finalizado', 'Finalizado'),
    ], string='Estado', compute='_compute_estado_manual',
        inverse='_inverse_estado_manual', groups='sat.sat_jefes_group_user')

    @api.depends('estado')
    def _compute_estado_manual(self):
        for ticket in self:
            ticket.estado_manual = ticket.estado

    def _inverse_estado_manual(self):
        if not self.env.user.has_group('sat.sat_jefes_group_user'):
            raise AccessError(_('Solo los jefes del SAT pueden cambiar manualmente el estado.'))
        self.check_access('write')
        cambios = [(ticket, ticket.estado_manual) for ticket in self]
        for ticket, destino in cambios:
            if destino and destino != ticket.estado:
                ticket._aplicar_estado_manual_sat(destino)

    def _aplicar_estado_manual_sat(self, destino):
        self.ensure_one()
        if not self.env.user.has_group('sat.sat_jefes_group_user'):
            raise AccessError(_('Solo los jefes del SAT pueden cambiar manualmente el estado.'))
        self.check_access('write')
        anterior = self.estado
        if destino == anterior:
            return True
        if destino == 'finalizado' or anterior == 'finalizado':
            raise UserError(_('Use el proceso autorizado de finalización.'))
        modalidad = self._get_modalidad_atencion()
        permitidos = {
            'nuevo': ('proceso',),
            'proceso': ('nuevo', 'en_ruta', 'en_revision'),
            'en_ruta': ('en_sitio',),
            'en_sitio': ('en_revision',),
            'en_revision': (),
        }
        if destino not in permitidos.get(anterior, ()):
            raise UserError(_('Cambio de estado no permitido. Siga la secuencia de atención.'))
        if destino in ('nuevo', 'proceso'):
            participante = self._gps_participante_responsable()
            if participante and participante.estado != 'programada':
                raise UserError(_('La visita ya se inició; no se puede volver a Nuevo o Asignado.'))
            if destino == 'proceso':
                if not self.responsable:
                    raise UserError(_('Seleccione un técnico responsable.'))
                self.action_proceso()
            else:
                self.action_nuevo()

        elif modalidad in ('taller', 'remoto'):
            if anterior != 'proceso' or destino != 'en_revision':
                raise UserError(_('Un servicio de taller o remoto debe iniciar revisión desde Asignado.'))
            # No registrar una llegada física ficticia para servicios sin GPS.
            self.write({'estado': 'en_revision'})

        elif modalidad == 'cliente':
            if anterior == 'proceso' and destino == 'en_revision':
                raise UserError(_('Registre primero la ruta y la llegada a la sede.'))
            if not self.gps_visita_id:
                self._gps_vincular_visita_si_corresponde()
                self.invalidate_recordset(['gps_visita_id'])
            visita = self.gps_visita_id
            if not visita:
                raise UserError(_('Vincule una visita física. Revise cliente, técnico, agenda y coordenadas.'))
            self._gps_asegurar_responsable_participante()
            participante = self._gps_participante_responsable()
            if not participante:
                raise UserError(_('El responsable no está vinculado a la visita.'))
            principal = participante.tecnico_id == visita.tecnico_id
            ahora = fields.Datetime.now()
            referencia = 'odoo-user:%s' % self.env.uid

            if destino == 'en_ruta':
                if participante.estado == 'programada':
                    if principal:
                        visita.action_iniciar_ruta()
                    else:
                        participante.registrar_inicio_ruta(ahora, 'manual', referencia)
                if self.estado != destino:
                    self.action_en_ruta()

            elif destino == 'en_sitio':
                nueva_llegada = not participante.fecha_llegada
                if nueva_llegada:
                    if principal:
                        visita.registrar_llegada_verificada(ahora, referencia, 'manual')
                    else:
                        participante.registrar_llegada(ahora, 'manual', referencia)
                participante = self._gps_participante_responsable()
                if participante.estado != 'en_sitio' or participante.fecha_salida:
                    raise UserError(_('El técnico no tiene presencia física activa.'))
                if self.estado != destino:
                    self.action_en_sitio(notificar=False)
                grupo = visita.ticket_ids.filtered(
                    lambda t: t.responsable == self.responsable and t.estado == 'en_sitio'
                )
                for ticket in grupo:
                    ticket._cancelar_tokens_retiro_pendientes()
                # La llegada se registra una sola vez, independientemente
                # del número de tickets atendidos por el mismo participante.
                if nueva_llegada and grupo:
                    try:
                        grupo[0].notificar_en_sitio(tickets_grupo=grupo, ubicacion_actual=None)
                    except Exception:
                        _logger.exception('[SAT-MANUAL] Error notificando llegada visita=%s', visita.id)

            elif destino == 'en_revision':
                self.action_en_revision()

        else:
            raise UserError(_('Indique el equipo y el tipo de servicio.'))

        if self.estado != destino:
            raise UserError(_('No se pudo completar la transición manual. Revise la visita y el participante.'))
        self.message_post(body=_(
            'Cambio manual de estado autorizado por %s: %s → %s.'
        ) % (self.env.user.name, anterior, destino))
        _logger.info('[SAT-MANUAL] ticket=%s usuario=%s anterior=%s destino=%s',
                     self.id, self.env.uid, anterior, destino)
        return True

    product_alquiler = fields.Many2one('alquiler', string='Modelo', tracking=True)

    
    tipo_id = fields.Selection(
        string='Tipo de maquina',
        related='product_alquiler.tipo_maquina_id'
    )

    serie_id_r = fields.Char(related='product_alquiler.serie', string="Serie", store=True, readonly=False)
    marca_id_r = fields.Char(related='product_alquiler.marca', string="Marca", store=True)
    modelo_id_r = fields.Char(related='product_alquiler.name.name', string='Modelo', store=True)
    direccion_id_r = fields.Char(string="Dirección")
    direccion_notificacion = fields.Char(
        string='Dirección completa', compute='_compute_direccion_notificacion',
    )

    @api.depends('product_alquiler', 'product_alquiler.direccion_completa', 'direccion_id_r')
    def _compute_direccion_notificacion(self):
        for ticket in self:
            ticket.direccion_notificacion = ticket.product_alquiler.direccion_completa or False

    @staticmethod
    def _valor_notificacion(valor):
        if valor is None or valor is False:
            return ''
        texto = str(valor).strip()
        return '' if texto.casefold() in ('na', 'n/a', 'no especificado', 'no especificada') else texto

    def _linea_notificacion(self, etiqueta, valor):
        texto = self._valor_notificacion(valor)
        return f'*{etiqueta}:* {texto}' if texto else ''

    def _ubicacion_notificacion(self):
        self.ensure_one()
        equipo = self.product_alquiler
        if equipo and equipo.tiene_coordenadas:
            lat, lng = equipo.latitud, equipo.longitud
            if -90 <= lat <= 90 and -180 <= lng <= 180:
                return f'https://www.google.com/maps/search/?api=1&query={lat},{lng}'
        return ''

    def _datos_contacto_notificacion(self):
        self.ensure_one()
        limpiar = self._valor_notificacion
        nombre, celular = limpiar(self.contacto_id_r), limpiar(self.celular_id_r)
        reportante, telefono = limpiar(self.reporter_name), limpiar(self.reporter_phone)
        if not nombre and not celular:
            nombre, celular = reportante, telefono
        if not nombre and not celular and self.product_alquiler:
            nombre = limpiar(getattr(self.product_alquiler, 'contacto_id', False))
            celular = limpiar(getattr(self.product_alquiler, 'celular', False))
        contacto = ' | '.join(filter(None, (nombre, celular)))
        reporte = ' | '.join(filter(None, (
            reportante if reportante != nombre else '',
            telefono if telefono != celular else '',
        )))
        return '\n'.join(filter(None, (
            self._linea_notificacion('Contacto' if nombre else 'Celular', contacto),
            self._linea_notificacion('Reportado por' if reportante and reportante != nombre else 'Celular del reportante', reporte),
        )))

    def _detalle_ubicacion_notificacion(self):
        self.ensure_one()
        return '\n'.join(filter(None, (
            self._linea_notificacion('Dirección', self.direccion_notificacion),
            self._linea_notificacion('Ubicación', self._ubicacion_notificacion()),
        )))

    def _bloque_visita_notificacion(self, incluir_contacto=False):
        self.ensure_one()
        return '\n'.join(filter(None, (
            self._linea_notificacion('Cliente', self.partner_id.name),
            self._detalle_ubicacion_notificacion(),
            self._datos_contacto_notificacion() if incluir_contacto else '',
            self._linea_notificacion('Técnico', self.responsable.name),
            self._linea_notificacion('Fecha y hora', self.agenda_local),
        )))

    def _bloque_equipo_notificacion(self):
        self.ensure_one()
        return '\n'.join(filter(None, (
            self._linea_notificacion('Ticket', self.name),
            self._linea_notificacion('Servicio', dict(self._fields['tipo_servicio_id'].selection).get(self.tipo_servicio_id)),
            self._linea_notificacion('Modelo', self.modelo_id_r),
            self._linea_notificacion('Serie', self.serie_id_r),
            self._linea_notificacion('Problema', self.description),
        )))

    contacto_id_r = fields.Char(string="Contacto")
    celular_id_r = fields.Char(string="Celular")
    corre_id_r = fields.Char(string="Correo")
    piso_id_r = fields.Char(string="Piso")
    oficina_id_r = fields.Char(string="Oficina")
    area_id_r = fields.Char(string="Área")
    estern_id_r = fields.Boolean(string="Cliente externo", tracking=True)    
    codigo_id = fields.Char(string='Referencia id')
    contometros_id = fields.Char(string="Contometro Scanner", tracking=True)
    contometrok_id = fields.Char(string="Contometro K", tracking=True)
    contometroc_id = fields.Char(string="Contometro Color", tracking=True)
    total_copias_id = fields.Char(
        string="Contometro Total P+C",
        compute="_compute_total_copias"
    )
    @api.depends('contometrok_id', 'contometroc_id')
    def _compute_total_copias(self):
        def _to_int(value):
            if not value:
                return 0

            value = str(value).strip()

            try:
                cleaned = value.replace(',', '')

                if '.' in cleaned:
                    parts = cleaned.split('.')

                    if len(parts) == 2 and len(parts[1]) == 3 and parts[1].isdigit():
                        cleaned = parts[0] + parts[1]
                    else:
                        cleaned = parts[0]

                return int(float(cleaned))

            except (ValueError, TypeError):
                return 0

        for record in self:
            k = _to_int(record.contometrok_id)
            c = _to_int(record.contometroc_id)
            record.total_copias_id = str(k + c)
    pedido_origen_id = fields.Many2one(
        'ticket.repuesto.pedido',
        string='Pedido de repuestos origen',
        readonly=True,
        index=True,
        help="Pedido que originó este ticket de instalación."
    )
    tipo_servicio_id = fields.Selection([
        ("instalacion", "Instalación"),
        ("retiro", "Retiro de maquina"),
        ("mantenimiento_preventivo", "Mantenimiento preventivo"),
        ("mantenimiento_correctivo", "Mantenimiento correctivo"),
        ("cambio_repuestos", "Cambio de repuestos"),
        ("remoto", "Asistencia remoto"),
        ("revision", "Revisión"),
        ("alquiler", "Preparar para alquiler")
    ], string="Tipo de servicio", default="revision", tracking=True)

    # Identidad contractual del mantenimiento recurrente. Los tickets
    # históricos y los servicios fuera de este flujo conservan el valor vacío.
    mantenimiento_ciclo = fields.Date(
        string='Ciclo de mantenimiento', readonly=True, copy=False,
        index=True, tracking=True,
        help='Fecha recurrente confirmada; no se modifica al reprogramar la visita.',
    )
    _mantenimiento_ciclo_unico = models.Constraint(
        'UNIQUE(product_alquiler, mantenimiento_ciclo)',
        'Ya existe un ticket para esta máquina y ciclo de mantenimiento.',
    )
    _mantenimiento_ciclo_valido = models.Constraint(
        "CHECK (mantenimiento_ciclo IS NULL OR (product_alquiler IS NOT NULL "
        "AND partner_id IS NOT NULL AND tipo_servicio_id IS NOT NULL "
        "AND tipo_servicio_id = 'mantenimiento_preventivo'))",
        'El ciclo requiere una máquina, un cliente y un mantenimiento preventivo.',
    )

    retorno_id = fields.Selection([("si", "Si"), ("no", "No")], string="Retorno", default="si", tracking=True)
    asistencia_id = fields.Selection([("no", "No"), ("si", "Si")], string="Asistencia Directa", default="no", tracking=True)
    calidad_id = fields.Selection([("buena", "Buena"), ("regular", "Regular"), ("mala", "Mala")], string="Calidad", tracking=True)
    agenda = fields.Datetime(string='Fecha de visita', tracking=True)
    agenda_local = fields.Char(string='Fecha y Hora Local', compute='_compute_agenda_local')
    mensaje = fields.Text(default='Se le asigno un Ticket de servicio, lea atentamente se le indica todos los detalles del servicio.')
    last_pending_notification = fields.Datetime(string="Última notificación de pendiente", readonly=True)
    color = fields.Integer(string='Índice de Color', default=0)

    pedidos_count = fields.Integer(compute='compute_count_pedidos')
    repuestos_count_ticket = fields.Integer(compute='compute_count_repuestos_ticket')
    responsable_mobile_clean = fields.Char(string='Número de celular (limpio)', compute='_compute_responsable_mobile_clean', store=True)
    cliente_phones_clean = fields.Char(string='Números de contacto limpios', compute='_compute_cliente_phones_clean', store=True)

    sale_order_line_ids = fields.One2many('sale.order.line', 'ticket_ref_id', string='Productos Solicitados', tracking=True)
    line_ids = fields.One2many('ticket.alquiler.line', 'ticket_id', string='Líneas de Productos', copy=True, required=True)
    calendar_event_id = fields.Many2one('calendar.event', string='Evento de Calendario')

    # ============================================================
    # DISPONIBILIDAD DEL TÉCNICO / AUSENCIAS
    # ============================================================

    def _get_timezone_disponibilidad(self):
        """Zona horaria usada para validar agenda, permisos y bloqueos."""
        return timezone('America/Lima')

    def _datetime_utc_to_local_disponibilidad(self, fecha_dt):
        """
        Convierte un Datetime UTC naive de Odoo a hora local naive.

        Odoo almacena los Datetime en UTC. Los permisos y disponibilidades
        se registran por fecha/hora local, por lo que la comparación debe
        hacerse en la zona horaria del usuario (Lima por defecto).
        """
        if not fecha_dt:
            return False

        fecha_dt = fields.Datetime.to_datetime(fecha_dt)
        local_tz = self._get_timezone_disponibilidad()

        if fecha_dt.tzinfo:
            return fecha_dt.astimezone(local_tz).replace(tzinfo=None)

        return UTC.localize(fecha_dt).astimezone(local_tz).replace(tzinfo=None)

    def _get_perfil_tecnico_disponibilidad(self, tecnico):
        """Devuelve el perfil operativo activo asociado al usuario técnico."""
        if not tecnico:
            return self.env['mantenimiento.tecnico.perfil']

        return self.env['mantenimiento.tecnico.perfil'].search([
            ('tecnico_id', '=', tecnico.id),
            ('active', '=', True),
        ], limit=1)

    def _get_bloqueos_tecnico_fecha(self, tecnico, fecha_local):
        """
        Devuelve todos los bloqueos aprobados y no disponibles del técnico
        para la fecha indicada.

        Estos registros son creados por el flujo de permisos/ausencias cuando
        la solicitud es aprobada.
        """
        Disponibilidad = self.env['mantenimiento.tecnico.disponibilidad']

        if not tecnico or not fecha_local:
            return Disponibilidad

        if isinstance(fecha_local, datetime):
            fecha_local = fecha_local.date()

        perfil = self._get_perfil_tecnico_disponibilidad(tecnico)
        if not perfil:
            return Disponibilidad

        return Disponibilidad.search([
            ('perfil_id', '=', perfil.id),
            ('fecha', '=', fecha_local),
            ('estado', '=', 'aprobado'),
            ('disponible', '=', False),
        ], order='sequence desc, id desc')

    def _get_ausencia_tecnico_fecha(self, tecnico, fecha_local):
        """
        Busca la ausencia aprobada/activa del técnico en una fecha.
        Se utiliza para enriquecer el mensaje mostrado al usuario.
        """
        Ausencia = self.env['mantenimiento.tecnico.ausencia']

        if not tecnico or not fecha_local:
            return Ausencia

        if isinstance(fecha_local, datetime):
            fecha_local = fecha_local.date()

        return Ausencia.search([
            ('tecnico_id', '=', tecnico.id),
            ('estado', 'in', ['aprobado', 'ausente_activo']),
            ('fecha_inicio', '<=', fecha_local),
            '|',
            ('fecha_fin', '=', False),
            ('fecha_fin', '>=', fecha_local),
        ], order='fecha_inicio desc, id desc', limit=1)

    def _format_hora_float_disponibilidad(self, value):
        """Convierte una hora Float de Odoo (ej. 13.5) en 13:30."""
        value = float(value or 0.0)
        horas = int(value)
        minutos = int(round((value - horas) * 60))

        if minutos >= 60:
            horas += 1
            minutos = 0

        horas = max(0, min(horas, 24))
        minutos = max(0, min(minutos, 59))
        return "%02d:%02d" % (horas, minutos)

    def _get_intervalo_ticket_local(self, agenda, tipo_servicio=False, duracion_horas=False):
        """
        Devuelve (inicio_local, fin_local) para validar el ticket.
        """
        if not agenda:
            return False, False

        inicio_local = self._datetime_utc_to_local_disponibilidad(agenda)
        if not inicio_local:
            return False, False

        if duracion_horas in (False, None):
            duracion_horas = self._get_duracion_servicio_masivo(
                tipo_servicio or 'revision'
            )

        try:
            duracion_horas = float(duracion_horas or 0.0)
        except (TypeError, ValueError):
            duracion_horas = 0.0

        if duracion_horas <= 0:
            duracion_horas = 1.0

        fin_local = inicio_local + timedelta(hours=duracion_horas)
        return inicio_local, fin_local

    def _evaluar_disponibilidad_tecnico_intervalo(
        self,
        tecnico,
        inicio_local,
        fin_local,
    ):
        """
        Evalúa un intervalo local contra todos los bloqueos aprobados.

        Retorna un diccionario:
            disponible: bool
            bloqueo: registro de disponibilidad o False
            ausencia: registro de ausencia o False
        """
        if not tecnico or not inicio_local or not fin_local:
            return {
                'disponible': True,
                'bloqueo': False,
                'ausencia': False,
            }

        # Los tickets actuales se programan dentro de un mismo día laboral.
        # No obstante, si en el futuro un intervalo cruza medianoche, también
        # revisamos cada fecha implicada para evitar huecos de validación.
        fecha_actual = inicio_local.date()
        fecha_fin = fin_local.date()

        while fecha_actual <= fecha_fin:
            # Consultar también las ausencias reales (incluidas las abiertas).
            Ausencia = self.env['mantenimiento.tecnico.ausencia'].sudo()
            base = datetime.combine(fecha_actual, datetime.min.time())
            for hora_a, hora_b in Ausencia.get_intervalos_ausencia(tecnico.id, fecha_actual):
                if hora_b <= hora_a:
                    hora_a, hora_b = 0.0, 24.0
                if (inicio_local < base + timedelta(hours=hora_b)
                        and fin_local > base + timedelta(hours=hora_a)):
                    return {'disponible': False, 'bloqueo': False,
                            'ausencia': self._get_ausencia_tecnico_fecha(tecnico, fecha_actual),
                            'intervalo_ausencia': (hora_a, hora_b)}
            bloqueos = self._get_bloqueos_tecnico_fecha(
                tecnico,
                fecha_actual,
            )

            for bloqueo in bloqueos:
                dia_completo = bool(
                    getattr(bloqueo, 'dia_completo', False)
                )

                if dia_completo:
                    inicio_dia = datetime.combine(
                        fecha_actual,
                        datetime.min.time(),
                    )
                    fin_dia = inicio_dia + timedelta(days=1)

                    if inicio_local < fin_dia and fin_local > inicio_dia:
                        return {
                            'disponible': False,
                            'bloqueo': bloqueo,
                            'ausencia': self._get_ausencia_tecnico_fecha(
                                tecnico,
                                fecha_actual,
                            ),
                        }
                    continue

                hora_inicio = float(
                    getattr(bloqueo, 'hora_inicio', 0.0) or 0.0
                )
                hora_fin = float(
                    getattr(bloqueo, 'hora_fin', 0.0) or 0.0
                )

                # Un bloqueo parcial sin rango válido se trata como bloqueo
                # fuerte para no permitir una asignación insegura.
                if hora_fin <= hora_inicio:
                    return {
                        'disponible': False,
                        'bloqueo': bloqueo,
                        'ausencia': self._get_ausencia_tecnico_fecha(
                            tecnico,
                            fecha_actual,
                        ),
                    }

                inicio_bloqueo = datetime.combine(
                    fecha_actual,
                    datetime.min.time(),
                ) + timedelta(hours=hora_inicio)

                fin_bloqueo = datetime.combine(
                    fecha_actual,
                    datetime.min.time(),
                ) + timedelta(hours=hora_fin)

                if inicio_local < fin_bloqueo and fin_local > inicio_bloqueo:
                    return {
                        'disponible': False,
                        'bloqueo': bloqueo,
                        'ausencia': self._get_ausencia_tecnico_fecha(
                            tecnico,
                            fecha_actual,
                        ),
                    }

            fecha_actual += timedelta(days=1)

        return {
            'disponible': True,
            'bloqueo': False,
            'ausencia': False,
        }

    def _build_mensaje_tecnico_no_disponible(
        self,
        tecnico,
        inicio_local,
        fin_local,
        resultado,
    ):
        """Construye un mensaje claro para la asignación rechazada."""
        bloqueo = resultado.get('bloqueo') if resultado else False
        ausencia = resultado.get('ausencia') if resultado else False

        motivo = False
        if ausencia:
            tipo_label = dict(ausencia._fields['tipo'].selection).get(
                ausencia.tipo,
                ausencia.tipo,
            )
            motivo = tipo_label
        elif bloqueo:
            motivo = getattr(bloqueo, 'motivo', False)

        intervalo = resultado.get('intervalo_ausencia') if resultado else False
        if (bloqueo and getattr(bloqueo, 'dia_completo', False)) or intervalo == (0.0, 24.0):
            mensaje = _(
                "El técnico %s no está disponible el %s.\n\n"
                "Horario solicitado: %s - %s."
            ) % (
                tecnico.name,
                inicio_local.strftime('%d/%m/%Y'),
                inicio_local.strftime('%H:%M'),
                fin_local.strftime('%H:%M'),
            )
        else:
            hora_inicio = getattr(bloqueo, 'hora_inicio', 0.0) if bloqueo else 0.0
            hora_fin = getattr(bloqueo, 'hora_fin', 0.0) if bloqueo else 0.0
            if intervalo:
                hora_inicio, hora_fin = intervalo

            mensaje = _(
                "El técnico %s no está disponible en ese horario.\n\n"
                "Fecha: %s\n"
                "Horario solicitado: %s - %s\n"
                "Horario bloqueado: %s - %s"
            ) % (
                tecnico.name,
                inicio_local.strftime('%d/%m/%Y'),
                inicio_local.strftime('%H:%M'),
                fin_local.strftime('%H:%M'),
                self._format_hora_float_disponibilidad(hora_inicio),
                self._format_hora_float_disponibilidad(hora_fin),
            )

        if motivo:
            mensaje += _("\nMotivo: %s") % motivo

        mensaje += _(
            "\n\nSeleccione otro técnico o programe el ticket fuera del horario bloqueado."
        )

        return mensaje

    def _validar_disponibilidad_tecnico(
        self,
        tecnico,
        agenda,
        tipo_servicio=False,
        duracion_horas=False,
        raise_error=True,
    ):
        """
        Valida un técnico contra sus permisos/ausencias aprobados.

        Esta es la validación central utilizada por create(), write() y la
        asignación masiva. No depende de la interfaz, por lo que también protege
        API, Flutter, importaciones y automatizaciones.
        """
        if not tecnico or not agenda:
            return True

        inicio_local, fin_local = self._get_intervalo_ticket_local(
            agenda=agenda,
            tipo_servicio=tipo_servicio,
            duracion_horas=duracion_horas,
        )

        if not inicio_local or not fin_local:
            return True

        resultado = self._evaluar_disponibilidad_tecnico_intervalo(
            tecnico=tecnico,
            inicio_local=inicio_local,
            fin_local=fin_local,
        )

        if resultado.get('disponible'):
            return True

        if raise_error:
            raise UserError(
                self._build_mensaje_tecnico_no_disponible(
                    tecnico=tecnico,
                    inicio_local=inicio_local,
                    fin_local=fin_local,
                    resultado=resultado,
                )
            )

        return False

    @api.model
    def _modalidad_segun_equipo(self, equipo, tipo_servicio):
        """Una visita de instalación/retiro sigue siendo externa antes/después
        del cambio de estado de la unidad. El servicio remoto no exige GPS."""
        if tipo_servicio == 'remoto':
            return 'remoto'
        if tipo_servicio in ('instalacion', 'retiro'):
            return 'cliente'
        if equipo:
            return 'cliente' if equipo.estado_alquiler_id in ('alquilada', 'externo') else 'taller'
        return False

    def _get_modalidad_atencion(self):
        self.ensure_one()
        actual = self._modalidad_segun_equipo(self.product_alquiler, self.tipo_servicio_id)
        # Hasta iniciar la atención, el estado vigente puede haber cambiado.
        # Tras iniciar, conservar la modalidad fijada para esta intervención.
        if self.estado in ('nuevo', 'proceso'):
            return actual
        return self.modalidad_atencion or actual

    @api.depends('modalidad_atencion', 'product_alquiler.estado_alquiler_id', 'tipo_servicio_id', 'estado')
    def _compute_requiere_control_externo(self):
        for ticket in self:
            ticket.requiere_control_externo = ticket._get_modalidad_atencion() == 'cliente'

    def _calcular_huella_datos_informe(self):
        """Identifica cambios de checklist, repuestos y datos técnicos sin
        modificar ni eliminar el informe original."""
        self.ensure_one()
        # Usar códigos/IDs y valores de registro en lugar de nombres traducibles.
        hallazgos = sorted(
            (str(f.get('field') or ''), str(f.get('tipo_id') or ''),
             str(f.get('color') or ''), str(f.get('valor') or ''), bool(f.get('accesorio')))
            for f in self._get_checklist_state()
        )
        componentes = sorted(
            (e.id, e.componente_tipo_id.id, e.color_id.id or 0, e.estado_id.id or 0,
             e.observaciones or '')
            for e in self.ticket_componente_eval_ids
        )
        accesorios = sorted(
            (e.id, e.tipo_id.id, e.estado_id.id or 0, e.observaciones or '')
            for e in self.ticket_accesorio_eval_ids
        )
        subpartes = sorted(
            (i.componente_code or '', d.subparte_id.id or 0, d.cantidad, d.observacion or '')
            for i in self.ticket_intervencion_ids for d in i.detalle_ids
        )
        datos = {
            'equipo': self.product_alquiler.id,
            'cliente': self.partner_id.id,
            'servicio': self.tipo_servicio_id,
            'calidad': self.calidad_id,
            'contador_k': self.contometrok_id,
            'contador_color': self.contometroc_id,
            'contador_scanner': self.contometros_id,
            'retorno': self.retorno_id,
            'hallazgos': hallazgos,
            'componentes': componentes,
            'accesorios': accesorios,
            'subpartes': subpartes,
        }
        return hashlib.sha256(json.dumps(datos, sort_keys=True, ensure_ascii=False,
                                         default=str).encode('utf-8')).hexdigest()

    def action_generar_informe(self):
        """Usa el generador unificado y conserva su contrato RPC (True)."""
        self.check_access('write')
        for ticket in self.sorted('id'):
            self.env.cr.execute('SELECT id FROM ticket_alquiler WHERE id = %s FOR UPDATE', (ticket.id,))
            ticket.invalidate_recordset()
            ticket._validar_evaluaciones_ticket()
            interno = ticket.with_context(_sat_ticket_informe_interno=_TICKET_INFORME_INTERNO)
            # Si otro trabajador cierra o firma durante la generación, el
            # generador y write vuelven a comprobar el estado del ticket.
            super(TicketAlquiler, interno).action_generar_informe()
            interno.write({'informe_huella_datos': interno._calcular_huella_datos_informe()})
        return True

    def action_limpiar_informe(self):
        self.check_access('write')
        interno = self.with_context(_sat_ticket_informe_interno=_TICKET_INFORME_INTERNO)
        result = super(TicketAlquiler, interno).action_limpiar_informe()
        interno.write({'informe_huella_datos': False})
        return result

    def _validar_tracking_para_cierre(self):
        """Reutiliza la visita y participante reales de ticket_tracking.py.
        No exige salida GPS previa: la salida puede ocurrir tras finalizar."""
        self.ensure_one()
        if not self.requiere_control_externo:
            return
        participante = self._gps_participante_responsable() if self.gps_visita_id else False
        if not self.gps_visita_id or not participante or not participante.fecha_llegada:
            raise UserError(_('No se puede finalizar: falta una llegada física confirmada del técnico responsable.'))
        if not self.fecha_inicio_revision:
            raise UserError(_('No se puede finalizar: falta iniciar la revisión en cliente.'))

    def _preparar_informe_para_cierre(self):
        """Devuelve False si se debe revisar y firmar un informe recién generado."""
        self.ensure_one()
        tiene_texto = bool(html2plaintext(self.informe_id or '').strip())
        vigente = bool(self.informe_generado and tiene_texto and self.informe_huella_datos
                       and self.informe_huella_datos == self._calcular_huella_datos_informe())
        if vigente:
            return True
        if self.conformidad_registrada:
            raise UserError(_('El informe no está generado o sus datos cambiaron después de la generación. '
                              'Debe revisar el informe y registrar nuevamente la conformidad.'))
        self.action_generar_informe()
        return not self.requiere_control_externo

    # ============================================================
    # CRUD
    # ============================================================

    @api.model_create_multi
    def create(self, vals_list):
        """Crea uno o varios tickets preservando las validaciones y evaluaciones SAT."""
        prepared_vals_list = []

        for vals_originales in vals_list:
            vals = vals_originales.copy()
            # No admitir marcas de generación o cierre directamente por RPC.
            if vals.get('estado', self.default_get(['estado']).get('estado')) == 'finalizado':
                raise UserError(_('Cree el ticket y utilice su acción de finalización.'))
            for campo in ('informe_generado', 'informe_generado_por_ia', 'informe_original',
                          'informe_texto_tecnico_original', 'informe_huella_datos', 'modalidad_atencion'):
                vals[campo] = False

            # Si el reporte trae sus propios datos y no tiene contacto asignado,
            # conservar juntos el nombre y el celular de quien reporta.
            if not vals.get('contacto_id_r') and not vals.get('celular_id_r'):
                if vals.get('reporter_name') or vals.get('reporter_phone'):
                    vals['contacto_id_r'] = vals.get('reporter_name') or False
                    vals['celular_id_r'] = vals.get('reporter_phone') or False


            # ============================================================
            # VALIDAR DISPONIBILIDAD DEL TÉCNICO (POR TICKET)
            # ============================================================
            responsable_id = vals.get('responsable')
            agenda = vals.get('agenda')

            if responsable_id and agenda:
                tecnico = self.env['res.users'].browse(responsable_id)
                if tecnico.exists():
                    self._validar_disponibilidad_tecnico(
                        tecnico=tecnico,
                        agenda=agenda,
                        tipo_servicio=vals.get('tipo_servicio_id', 'revision'),
                        duracion_horas=vals.get('duracion_programada_horas') or self.env.context.get('mantenimiento_duracion_horas', False),
                    )

            # Validar instalación de cada ticket, igual que antes.
            if vals.get('tipo_servicio_id') == 'instalacion' and vals.get('product_alquiler'):
                equipo = self.env['alquiler'].browse(vals['product_alquiler'])
                if equipo.exists() and equipo.estado_alquiler_id != 'por_instalar':
                    raise UserError(_(
                        "No se puede crear un ticket de instalación.\n"
                        "El equipo '%s' no está en estado 'Por instalar'.\n"
                        "Estado actual: %s\n\n"
                        "Primero debe completarse y aprobarse la inspección del sitio."
                    ) % (
                        equipo.serie,
                        dict(equipo._fields['estado_alquiler_id'].selection).get(
                            equipo.estado_alquiler_id, equipo.estado_alquiler_id
                        )
                    ))

            # Mantiene la generación de secuencia por ticket.
            vals['name'] = self.env['ir.sequence'].next_by_code('ticket.alquiler') or 'New'
            if vals['name'] == 'New':
                raise UserError(_("Error: No se pudo generar un número de ticket."))

            prepared_vals_list.append(vals)

        _logger.info(
            "[ticket.alquiler][CREATE] Iniciando creación de %s ticket(s)",
            len(prepared_vals_list),
        )

        records = super(TicketAlquiler, self).create(prepared_vals_list)

        # Mantener el cálculo de URL y la auto-carga por cada ticket creado.
        records._compute_url()
        for record in records:
            modalidad = record._modalidad_segun_equipo(record.product_alquiler, record.tipo_servicio_id)
            if modalidad != record.modalidad_atencion:
                super(TicketAlquiler, record).write({'modalidad_atencion': modalidad})
            try:
                record._seed_evaluaciones_ticket()
                _logger.info(
                    "[ticket.alquiler][CREATE] Evaluaciones auto-cargadas ticket_id=%s",
                    record.id,
                )
            except Exception:
                _logger.exception(
                    "[ticket.alquiler][CREATE] No se pudieron cargar evaluaciones ticket_id=%s",
                    record.id,
                )

        _logger.info(
            "[ticket.alquiler][CREATE] Finalizado: ticket_ids=%s", records.ids
        )
        return records

    def write(self, vals):
        """
        Protege cambios posteriores de técnico, agenda, tipo o duración.

        La validación se ejecuta antes del super().write(), de forma que una
        asignación inválida nunca llega a guardarse aunque provenga de API,
        Flutter, importación, wizard o automatización.
        """
        vals = dict(vals)
        interno = self.env.context.get('_sat_ticket_informe_interno') is _TICKET_INFORME_INTERNO
        cierre = self.env.context.get('_sat_ticket_cierre_interno') is _TICKET_CIERRE_INTERNO
        metadatos = {'informe_generado', 'informe_generado_por_ia', 'informe_original',
                     'informe_texto_tecnico_original', 'informe_huella_datos'}
        if metadatos.intersection(vals) and not interno:
            for record in self:
                if any(record[campo] != vals[campo] for campo in metadatos.intersection(vals)):
                    raise UserError(_('Los datos de generación se actualizan mediante Generar informe.'))
            for campo in metadatos.intersection(vals):
                vals.pop(campo)
        if 'modalidad_atencion' in vals:
            if any(record.modalidad_atencion != vals['modalidad_atencion'] for record in self):
                raise UserError(_('La modalidad se determina por el equipo y el tipo de servicio.'))
            vals.pop('modalidad_atencion')
        if vals.get('estado') == 'finalizado' and not cierre:
            if any(record.estado != 'finalizado' for record in self):
                raise UserError(_('Utilice la acción Finalizar para validar el informe y los requisitos del servicio.'))
        campos_firmados = {'informe_id', 'calidad_id', 'contometrok_id', 'contometroc_id',
                           'contometros_id', 'retorno_id', 'product_alquiler', 'partner_id',
                           'tipo_servicio_id'}
        for record in self:
            if campos_firmados.intersection(vals) and (
                    record.estado == 'finalizado' or record.sudo().conformidad_registrada):
                for campo in campos_firmados.intersection(vals):
                    anterior = record[campo]
                    if record._fields[campo].type == 'many2one':
                        anterior = anterior.id or False
                    if (anterior or False) != (vals[campo] or False):
                        raise UserError(_('No se pueden modificar datos técnicos de un informe finalizado o con conformidad registrada.'))
            if ('product_alquiler' in vals or 'tipo_servicio_id' in vals) and record.estado not in ('nuevo', 'proceso'):
                if (vals.get('product_alquiler', record.product_alquiler.id) != record.product_alquiler.id
                    or vals.get('tipo_servicio_id', record.tipo_servicio_id) != record.tipo_servicio_id):
                    raise UserError(_('No se puede cambiar el equipo o tipo de servicio una vez iniciada la atención.'))

        campos_disponibilidad = {
            'responsable',
            'agenda',
            'tipo_servicio_id',
            'duracion_programada_horas',
        }

        if campos_disponibilidad.intersection(vals.keys()):
            for record in self:
                responsable_id = vals.get(
                    'responsable',
                    record.responsable.id if record.responsable else False,
                )
                agenda = vals.get('agenda', record.agenda)
                tipo_servicio = vals.get(
                    'tipo_servicio_id',
                    record.tipo_servicio_id,
                )

                if 'duracion_programada_horas' in vals:
                    duracion_horas = vals.get('duracion_programada_horas')
                elif 'duracion_programada_horas' in record._fields:
                    duracion_horas = record.duracion_programada_horas
                    if not duracion_horas and record.mantenimiento_ciclo:
                        duracion_horas = record._get_duracion_ticket_calendario()
                else:
                    duracion_horas = record._get_duracion_ticket_calendario() if tipo_servicio == record.tipo_servicio_id else False

                if responsable_id and agenda:
                    tecnico = self.env['res.users'].browse(responsable_id)
                    if tecnico.exists():
                        record._validar_disponibilidad_tecnico(
                            tecnico=tecnico,
                            agenda=agenda,
                            tipo_servicio=tipo_servicio,
                            duracion_horas=duracion_horas,
                        )

        # Un ciclo ya identificado no debe cambiar de máquina, cliente o fecha
        # por una edición ordinaria del ticket. Se admite identificar históricos
        # cuyo ciclo estaba vacío, previa comprobación en el modelo de alquiler.
        identidad = {'mantenimiento_ciclo', 'product_alquiler', 'partner_id', 'tipo_servicio_id'}
        if identidad.intersection(vals):
            for record in self.filtered('mantenimiento_ciclo'):
                if ('mantenimiento_ciclo' in vals and
                        fields.Date.to_date(vals['mantenimiento_ciclo']) != record.mantenimiento_ciclo):
                    raise UserError(_('No se puede modificar el ciclo de un mantenimiento recurrente.'))
                if ('product_alquiler' in vals and vals['product_alquiler'] != record.product_alquiler.id
                        or 'partner_id' in vals and vals['partner_id'] != record.partner_id.id
                        or 'tipo_servicio_id' in vals and vals['tipo_servicio_id'] != record.tipo_servicio_id):
                    raise UserError(_('No se puede cambiar la identidad de un mantenimiento recurrente.'))
        # Actualizar la modalidad solo si cambia la identidad antes de iniciar atención.
        inicio = vals.get('estado') in ('en_ruta', 'en_sitio', 'en_revision')
        if {'product_alquiler', 'tipo_servicio_id'}.intersection(vals) or inicio:
            resultado = True
            for record in self:
                valores = dict(vals)
                equipo_id = valores.get('product_alquiler', record.product_alquiler.id)
                tipo = valores.get('tipo_servicio_id', record.tipo_servicio_id)
                if (equipo_id != record.product_alquiler.id or tipo != record.tipo_servicio_id
                        or (inicio and record.estado in ('nuevo', 'proceso'))):
                    equipo = self.env['alquiler'].browse(equipo_id) if equipo_id else self.env['alquiler']
                    valores['modalidad_atencion'] = record._modalidad_segun_equipo(equipo, tipo)
                resultado = super(TicketAlquiler, record).write(valores) and resultado
            return resultado
        return super(TicketAlquiler, self).write(vals)

    # ============================================================
    # AUTO-CARGA DE EVALUACIONES
    # ============================================================
    pedido_especial = fields.Boolean(
        string='📦 Pedido Especial',
        default=False,
        tracking=True,
        help="Si está activo, el pedido se crea en borrador y NO se envía "
            "automáticamente a Gerencia. El técnico o aprobador agrega "
            "líneas libres y luego envía manualmente."
    )
    def _crear_pedido_repuestos(self):
        self.ensure_one()

        _logger.info(
            "[_crear_pedido_repuestos] INICIO ticket=%s | pedido_especial=%s",
            self.id, self.pedido_especial
        )

        # 1. Detectar pendientes SIN subpartes
        pendientes = self._get_componentes_requieren_cambio_sin_subpartes()

        if pendientes and not self.pedido_especial:
            _logger.warning(
                "[_crear_pedido_repuestos] ticket=%s requiere subpartes → abriendo wizard",
                self.id
            )
            return self._abrir_wizard_subpartes(pendientes)

        # 2. Intervenciones con subpartes
        intervenciones_con_subpartes = self.ticket_intervencion_ids.filtered(
            lambda x: x.detalle_ids
        )

        # 3. Validación final
        if not intervenciones_con_subpartes and not self.pedido_especial:
            raise UserError(_(
                "Debe seleccionar subpartes o activar 'Pedido Especial'."
            ))

        # 4. Crear pedido
        pedido = self.env['ticket.repuesto.pedido'].create({
            'ticket_id': self.id,
        })

        total_lineas = 0

        # 5. Crear líneas
        for intervencion in intervenciones_con_subpartes:
            color_id = False

            m = re.match(r'^t\d+_([kcmy])$', intervencion.componente_code or '')
            if m:
                color_rec = self.env['color.tipo'].search(
                    [('code', '=', m.group(1))], limit=1
                )
                color_id = color_rec.id if color_rec else False

            for detalle in intervencion.detalle_ids:
                self.env['ticket.repuesto.pedido.linea'].create({
                    'pedido_id': pedido.id,
                    'componente_code': intervencion.componente_code,
                    'color_id': color_id,
                    'subparte_id': detalle.subparte_id.id,
                    'cantidad': detalle.cantidad,
                    'observacion': detalle.observacion or '',
                })
                total_lineas += 1

        # 6. Flujo
        if self.pedido_especial:
            _logger.info("Pedido especial creado: %s", pedido.name)

            self.message_post(body=_(
                "📦 <b>Pedido especial creado:</b> %s<br/>"
                "Puede agregar líneas manualmente."
            ) % pedido.name)

        else:
            try:
                pedido.action_enviar_a_gerencia()
                estado = "Enviado a Gerencia"
            except Exception as e:
                _logger.error("Error enviando pedido: %s", e)
                estado = "Error al enviar"

            self.message_post(body=_(
                "📦 <b>Pedido generado:</b> %s<br/>"
                "Líneas: %s<br/>"
                "Estado: %s"
            ) % (pedido.name, total_lineas, estado))

        _logger.info(
            "[_crear_pedido_repuestos] FIN pedido=%s | líneas=%s",
            pedido.name, total_lineas
        )
    
    def _seed_evaluaciones_ticket(self, strict=False):
        """Carga automáticamente componentes y accesorios desde el catálogo del modelo.
        
        Para accesorios: si existe un ticket anterior del mismo equipo, copia los valores
        (estado_id y observaciones) de esa evaluación previa. Si es un accesorio nuevo
        o no hay ticket anterior, usa los valores predeterminados del catálogo.
        """
        self.ensure_one()

        if not self.product_alquiler or not self.product_alquiler.name:
            _logger.info("[_seed_evaluaciones_ticket] Ticket %s sin equipo o modelo asignado", self.id)
            return

        modelo = self.product_alquiler.name
        _logger.info("[_seed_evaluaciones_ticket] Cargando para ticket %s modelo %s", self.id, modelo.name)

        # ---- COMPONENTES ----
        componentes_modelo = self.env['modelo.maquina.componente'].search([
            ('modelo_id', '=', modelo.id)
        ])

        Color = self.env['color.tipo']
        Eval = self.env['ticket.componente.evaluacion']
        componentes_creados = 0

        for comp_line in componentes_modelo:
            color_id = False
            if comp_line.color:
                color_obj = Color.search([('code', '=', comp_line.color)], limit=1)
                if color_obj:
                    color_id = color_obj.id
                else:
                    _logger.warning("[_seed_evaluaciones_ticket] Color '%s' no encontrado en color.tipo", comp_line.color)

            dup_domain = [
                ('ticket_id', '=', self.id),
                ('componente_tipo_id', '=', comp_line.tipo_id.id),
            ]
            dup_domain.append(('color_id', '=', color_id) if color_id else ('color_id', '=', False))

            if Eval.search(dup_domain, limit=1):
                continue

            try:
                Eval.create({
                    'ticket_id': self.id,
                    'componente_tipo_id': comp_line.tipo_id.id,
                    'color_id': color_id,
                    'estado_id': comp_line.estado_sugerido_id.id if comp_line.estado_sugerido_id else False,
                    'observaciones': comp_line.frase_desgaste or '',
                })
                componentes_creados += 1
            except Exception as e:
                _logger.exception(
                    "[_seed_evaluaciones_ticket] Error creando evaluación %s para ticket %s",
                    comp_line.tipo_id.name, self.id,
                )
                if strict:
                    raise UserError(_(
                        "No se pudo crear el componente '%s'.\nDetalle: %s"
                    ) % (comp_line.tipo_id.name, str(e))) from e

        _logger.info("[_seed_evaluaciones_ticket] %s componentes creados para ticket %s", componentes_creados, self.id)

        # ============================================================
        # ---- ACCESORIOS ----
        # Si existe ticket anterior del mismo equipo con evaluaciones,
        # copiar valores de ese ticket. Si no, usar valores del catálogo.
        # ============================================================
        AccEval = self.env['ticket.accesorio.evaluacion']

        ticket_anterior = self.search([
            ('product_alquiler', '=', self.product_alquiler.id),
            ('id', '!=', self.id),
            ('ticket_accesorio_eval_ids', '!=', False),
        ], order='id desc', limit=1)

        # Construir diccionario {tipo_id: (estado_id, observaciones)}
        valores_anteriores = {}
        if ticket_anterior:
            _logger.info(
                "[_seed_evaluaciones_ticket] Ticket anterior encontrado: %s (id=%s) — copiando accesorios",
                ticket_anterior.name, ticket_anterior.id
            )
            for ev in ticket_anterior.ticket_accesorio_eval_ids:
                if ev.tipo_id:
                    valores_anteriores[ev.tipo_id.id] = (
                        ev.estado_id.id if ev.estado_id else False,
                        ev.observaciones or '',
                    )
            _logger.info(
                "[_seed_evaluaciones_ticket] Se copiarán %s accesorios del ticket anterior",
                len(valores_anteriores)
            )
        else:
            _logger.info(
                "[_seed_evaluaciones_ticket] No hay ticket anterior para equipo id=%s — usando valores del catálogo",
                self.product_alquiler.id
            )

        accesorios_modelo = self.env['modelo.maquina.accesorio'].search([
            ('modelo_id', '=', modelo.id)
        ])

        accesorios_creados = 0

        for acc_line in accesorios_modelo:
            if AccEval.search([('ticket_id', '=', self.id), ('tipo_id', '=', acc_line.tipo_id.id)], limit=1):
                continue

            # Decidir origen de valores: ticket anterior o catálogo
            if acc_line.tipo_id.id in valores_anteriores:
                estado_id, observaciones = valores_anteriores[acc_line.tipo_id.id]
                origen = "ticket anterior"
            else:
                estado_id = acc_line.estado_predeterminado_id.id if acc_line.estado_predeterminado_id else False
                observaciones = acc_line.nota or ''
                origen = "catálogo (accesorio nuevo o sin historial)"

            try:
                AccEval.create({
                    'ticket_id': self.id,
                    'tipo_id': acc_line.tipo_id.id,
                    'estado_id': estado_id,
                    'observaciones': observaciones,
                })
                accesorios_creados += 1
                _logger.info(
                    "[_seed_evaluaciones_ticket] Accesorio '%s' creado desde %s (estado_id=%s)",
                    acc_line.tipo_id.name, origen, estado_id
                )
            except Exception as e:
                _logger.exception(
                    "[_seed_evaluaciones_ticket] Error creando accesorio %s para ticket %s",
                    acc_line.tipo_id.name, self.id,
                )
                if strict:
                    raise UserError(_(
                        "No se pudo crear el accesorio '%s'.\nDetalle: %s"
                    ) % (acc_line.tipo_id.name, str(e))) from e

        _logger.info("[_seed_evaluaciones_ticket] %s accesorios creados para ticket %s", accesorios_creados, self.id)
        _logger.info("[_seed_evaluaciones_ticket] Total: %s evaluaciones para ticket %s", componentes_creados + accesorios_creados, self.id)
        return {
            'componentes': componentes_creados,
            'accesorios': accesorios_creados,
        }

    def action_completar_evaluaciones_manualmente(self):
        """Recupera evaluaciones faltantes sin modificar las existentes.

        Pensado para tickets creados antes de corregir errores en el alta
        de componentes y accesorios. Puede ejecutarse repetidamente.
        """
        self.ensure_one()
        if not self.product_alquiler or not self.product_alquiler.name:
            raise UserError(_(
                "Asigne un equipo con modelo al ticket antes de cargar componentes y accesorios."
            ))

        _logger.info(
            "[EVALUACIONES][MANUAL][INICIO] ticket=%s id=%s usuario=%s",
            self.name, self.id, self.env.user.id,
        )
        # En la ejecución manual se muestran los errores. La transacción
        # revierte las altas de este intento si algo falla, sin dejar carga parcial.
        resultados = self._seed_evaluaciones_ticket(strict=True) or {}
        componentes = resultados.get('componentes', 0)
        accesorios = resultados.get('accesorios', 0)

        _logger.info(
            "[EVALUACIONES][MANUAL][FIN] ticket=%s componentes=%s accesorios=%s",
            self.name, componentes, accesorios,
        )
        if componentes or accesorios:
            self.message_post(body=_(
                "Se completaron manualmente las evaluaciones faltantes: "
                "%s componente(s) y %s accesorio(s)."
            ) % (componentes, accesorios))

        mensaje = (_(
            "Se crearon %s componente(s) y %s accesorio(s). "
            "Los registros existentes se conservaron."
        ) % (componentes, accesorios)) if (componentes or accesorios) else _(
            "No se encontraron componentes ni accesorios pendientes según el catálogo "
            "del modelo. No se modificaron las evaluaciones existentes."
        )
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Carga manual de evaluaciones'),
                'message': mensaje,
                'type': 'success' if componentes or accesorios else 'warning',
                'sticky': False,
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }
    # ============================================================
    # DETECCIÓN DE PENDIENTES PARA WIZARD
    # ============================================================

    def _get_componentes_requieren_cambio_sin_subpartes(self):
        """
        Devuelve lista de dicts con componentes y accesorios que tienen
        estado requiere_cambio y NO tienen intervención con subpartes.
        """
        self.ensure_one()
        pendientes = []
        seen = set()

        # --- COMPONENTES ---
        for evaluacion in self.ticket_componente_eval_ids:
            if not evaluacion.estado_id or evaluacion.estado_id.code != 'requiere_cambio':
                continue

            tipo = evaluacion.componente_tipo_id
            if not tipo:
                continue

            # Construir componente_code dinámico
            base_code = f"t{tipo.id}"
            color_code = False

            if tipo.is_color_sensitive:
                if evaluacion.color_id and evaluacion.color_id.code:
                    color_code = evaluacion.color_id.code.lower()
                if not color_code:
                    _logger.warning("[_get_componentes_requieren_cambio_sin_subpartes] Tipo %s color-sensitive sin color en eval %s", tipo.name, evaluacion.id)
                    continue
                componente_code = f"{base_code}_{color_code}"
            else:
                componente_code = base_code

            if componente_code in seen:
                continue
            seen.add(componente_code)

            # Verificar si ya tiene intervención con subpartes
            intervencion = self.ticket_intervencion_ids.filtered(
                lambda x: x.componente_code == componente_code and x.detalle_ids
            )
            if not intervencion:
                pendientes.append({
                    'evaluacion_id': evaluacion.id,
                    'componente_code': componente_code,
                    'tipo_id': tipo.id,
                    'color_code': color_code,
                    'es_accesorio': False,
                })

        # --- ACCESORIOS ---
        for evaluacion in self.ticket_accesorio_eval_ids:
            if not evaluacion.estado_id or evaluacion.estado_id.code != 'requiere_cambio':
                continue

            tipo = evaluacion.tipo_id
            if not tipo:
                continue

            componente_code = f"a{tipo.id}"

            if componente_code in seen:
                continue
            seen.add(componente_code)

            intervencion = self.ticket_intervencion_ids.filtered(
                lambda x: x.componente_code == componente_code and x.detalle_ids
            )
            if not intervencion:
                pendientes.append({
                    'evaluacion_id': evaluacion.id,
                    'componente_code': componente_code,
                    'tipo_id': tipo.id,
                    'color_code': None,
                    'es_accesorio': True,
                })

        _logger.info(
            "[_get_componentes_requieren_cambio_sin_subpartes] ticket=%s pendientes=%s",
            self.id, len(pendientes)
        )
        return pendientes

    def _abrir_wizard_subpartes(self, pendientes):
        """Crea y abre el wizard de subpartes para los componentes pendientes."""
        self.ensure_one()
        _logger.info(
            "[_abrir_wizard_subpartes] ticket=%s | pendientes=%s",
            self.id, [c.get('componente_code') for c in pendientes]
        )

        wizard = self.env['ticket.subpartes.wizard'].create({'ticket_id': self.id})
        modelo = self.product_alquiler.name
        _logger.info(
            "[_abrir_wizard_subpartes] ticket=%s | modelo=%s (id=%s)",
            self.id, modelo.name if modelo else 'None', modelo.id if modelo else 'None'
        )

        mmc_fields = self.env['modelo.maquina.componente']._fields
        _logger.info(
            "[_abrir_wizard_subpartes] campos disponibles en modelo.maquina.componente: %s",
            list(mmc_fields.keys())
        )

        for comp_info in pendientes:
            componente_code = comp_info['componente_code']
            es_accesorio = comp_info['es_accesorio']
            _logger.info(
                "[_abrir_wizard_subpartes] Procesando comp_info=%s | es_accesorio=%s",
                comp_info, es_accesorio
            )

            # Crear o reutilizar intervención
            intervencion = self.env['ticket.componente.intervencion'].search([
                ('ticket_id', '=', self.id),
                ('componente_code', '=', componente_code),
            ], limit=1)
            if not intervencion:
                intervencion = self.env['ticket.componente.intervencion'].create({
                    'ticket_id': self.id,
                    'componente_code': componente_code,
                })
            _logger.info(
                "[_abrir_wizard_subpartes] intervencion id=%s para code=%s",
                intervencion.id, componente_code
            )

            # Mapear sub-partes ya guardadas en la intervención -> sus datos previos
            # Esto permite re-abrir el wizard mostrando todas las sub-partes del catálogo,
            # pero pre-marcando las que ya estaban (con su cantidad y observación previas).
            detalles_previos = {
                d.subparte_id.id: d
                for d in intervencion.detalle_ids
                if d.subparte_id
            }
            agregadas = set()
            total_lineas = 0

            if not es_accesorio:
                color_code = comp_info.get('color_code')
                tipo_id = comp_info['tipo_id']
                _logger.info(
                    "[_abrir_wizard_subpartes] componente | tipo_id=%s | color_code=%s",
                    tipo_id, color_code
                )

                mmc = self.env['modelo.maquina.componente']
                domain = [('modelo_id', '=', modelo.id), ('tipo_id', '=', tipo_id)]

                if color_code:
                    if 'color_id' in mmc_fields:
                        color_rec = self.env['color.tipo'].search(
                            [('code', '=', color_code)], limit=1
                        )
                        if color_rec:
                            domain.append(('color_id', '=', color_rec.id))
                            _logger.info(
                                "[_abrir_wizard_subpartes] filtro color_id=%s (%s) agregado al domain",
                                color_rec.id, color_rec.name
                            )
                        else:
                            _logger.warning(
                                "[_abrir_wizard_subpartes] color_code=%s no encontrado en color.tipo, ignorando filtro",
                                color_code
                            )
                    else:
                        _logger.warning(
                            "[_abrir_wizard_subpartes] modelo.maquina.componente no tiene campo color_id, "
                            "ignorando filtro de color para code=%s",
                            componente_code
                        )

                _logger.info(
                    "[_abrir_wizard_subpartes] domain final para mmc.search: %s",
                    domain
                )
                componentes_modelo = mmc.search(domain)
                _logger.info(
                    "[_abrir_wizard_subpartes] resultado domain completo: %s registros",
                    len(componentes_modelo)
                )

                if not componentes_modelo:
                    domain_sin_color = [('modelo_id', '=', modelo.id), ('tipo_id', '=', tipo_id)]
                    componentes_modelo = mmc.search(domain_sin_color)
                    _logger.info(
                        "[_abrir_wizard_subpartes] fallback sin color: %s registros",
                        len(componentes_modelo)
                    )

                if not componentes_modelo:
                    domain_solo_tipo = [('tipo_id', '=', tipo_id)]
                    componentes_modelo = mmc.search(domain_solo_tipo)
                    _logger.info(
                        "[_abrir_wizard_subpartes] fallback solo tipo_id: %s registros",
                        len(componentes_modelo)
                    )

                for comp_mod in componentes_modelo:
                    detalles = getattr(comp_mod, 'detalle_ids', [])
                    _logger.info(
                        "[_abrir_wizard_subpartes] comp_mod id=%s | detalles=%s",
                        comp_mod.id, len(detalles)
                    )
                    for detalle in detalles:
                        sid = detalle.subparte_id.id
                        if not sid:
                            _logger.warning(
                                "[_abrir_wizard_subpartes] detalle id=%s sin subparte_id, ignorando",
                                detalle.id
                            )
                            continue
                        if sid in agregadas:
                            _logger.info(
                                "[_abrir_wizard_subpartes] subparte_id=%s ya agregada en este pase, ignorando",
                                sid
                            )
                            continue
                        prev = detalles_previos.get(sid)
                        self.env['ticket.subpartes.wizard.linea'].create({
                            'wizard_id': wizard.id,
                            'componente_code': componente_code,
                            'intervencion_id': intervencion.id,
                            'subparte_id': sid,
                            'selected': bool(prev),
                            'cantidad': prev.cantidad if prev else (detalle.cantidad or 1.0),
                            'observacion': prev.observacion if prev else False,
                        })
                        agregadas.add(sid)
                        total_lineas += 1
                        _logger.info(
                            "[_abrir_wizard_subpartes] linea creada: subparte_id=%s | preseleccionada=%s",
                            sid, bool(prev)
                        )

            else:
                # Accesorios: buscar subpartes por tipo en componente.subparte
                tipo_id = comp_info['tipo_id']
                _logger.info(
                    "[_abrir_wizard_subpartes] accesorio | tipo_id=%s",
                    tipo_id
                )
                Subparte = self.env.get('componente.subparte')
                if Subparte is None:
                    _logger.warning(
                        "[_abrir_wizard_subpartes] modelo componente.subparte no existe"
                    )
                elif 'tipo_id' not in Subparte._fields:
                    _logger.warning(
                        "[_abrir_wizard_subpartes] componente.subparte no tiene campo tipo_id"
                    )
                else:
                    subpartes = Subparte.search([('tipo_id', '=', tipo_id)])
                    _logger.info(
                        "[_abrir_wizard_subpartes] subpartes encontradas para accesorio tipo_id=%s: %s",
                        tipo_id, len(subpartes)
                    )
                    for sp in subpartes:
                        if sp.id in agregadas:
                            continue
                        prev = detalles_previos.get(sp.id)
                        self.env['ticket.subpartes.wizard.linea'].create({
                            'wizard_id': wizard.id,
                            'componente_code': componente_code,
                            'intervencion_id': intervencion.id,
                            'subparte_id': sp.id,
                            'selected': bool(prev),
                            'cantidad': prev.cantidad if prev else 1.0,
                            'observacion': prev.observacion if prev else False,
                        })
                        agregadas.add(sp.id)
                        total_lineas += 1
                        _logger.info(
                            "[_abrir_wizard_subpartes] linea accesorio creada: subparte_id=%s | preseleccionada=%s",
                            sp.id, bool(prev)
                        )

            _logger.info(
                "[_abrir_wizard_subpartes] code=%s | total_lineas agregadas=%s",
                componente_code, total_lineas
            )

            if total_lineas == 0:
                _logger.warning(
                    "[_abrir_wizard_subpartes] Sin subpartes para code=%s tipo_id=%s",
                    componente_code, comp_info['tipo_id']
                )
                self.message_post(body=_(
                    "⚠️ No se encontraron subpartes para <b>%s</b>. "
                    "Complete el catálogo en Configuración → Componentes por Modelo."
                ) % componente_code)

        # Título dinámico
        nombres = []
        for comp in pendientes:
            if comp['es_accesorio']:
                tipo = self.env['accesorio.tipo'].browse(comp['tipo_id'])
            else:
                tipo = self.env['componente.tipo'].browse(comp['tipo_id'])
            nombre = tipo.name if tipo.exists() else comp['componente_code']
            if comp.get('color_code'):
                nombre = f"{nombre} ({comp['color_code'].upper()})"
            nombres.append(nombre)

        titulo = f"Subpartes requeridas: {', '.join(nombres)}"
        _logger.info(
            "[_abrir_wizard_subpartes] abriendo wizard id=%s | titulo=%s",
            wizard.id, titulo
        )

        return {
            'type': 'ir.actions.act_window',
            'name': titulo,
            'res_model': 'ticket.subpartes.wizard',
            'res_id': wizard.id,
            'view_mode': 'form',
            'target': 'new',
            'context': {'from_ticket_finalizar': True},
        }

    # ============================================================
    # VALIDACIONES
    # ============================================================

    def _validar_evaluaciones_ticket(self):
        """Valida que todos los componentes y accesorios tengan estado completado."""
        self.ensure_one()

        # Componentes sin estado
        sin_estado_comp = self.ticket_componente_eval_ids.filtered(lambda e: not e.estado_id)
        if sin_estado_comp:
            nombres = []
            for e in sin_estado_comp:
                nombre = e.componente_tipo_id.name
                if e.color_id:
                    nombre += f" ({e.color_id.name})"
                nombres.append(nombre)
            raise ValidationError(_(
                "❗ Evaluación de Componentes Incompleta\n\n"
                "Completa el estado de los siguientes componentes:\n• %s"
            ) % "\n• ".join(nombres))

        # Accesorios sin estado
        sin_estado_acc = self.ticket_accesorio_eval_ids.filtered(lambda e: not e.estado_id)
        if sin_estado_acc:
            nombres = [e.tipo_id.name for e in sin_estado_acc]
            raise ValidationError(_(
                "❗ Evaluación de Accesorios Incompleta\n\n"
                "Completa el estado de los siguientes accesorios:\n• %s"
            ) % "\n• ".join(nombres))

    # ============================================================
    # CREAR PEDIDO AL CERRAR
    # ============================================================

    
    # ============================================================
    # ACTION FINALIZAR — REEMPLAZA AL ANTERIOR
    # ============================================================

    def action_finalizar(self):
        _logger.info("=== Iniciando action_finalizar para tickets %s ===", self.ids)
        tickets = self.sudo()

        # Comprobaciones completas antes de generar pedidos o mutar equipos.
        # La acción trabaja individualmente porque puede devolver un wizard,
        # una vista de informe o una solicitud de conformidad.
        self.ensure_one()
        self.check_access('write')
        ticket = tickets
        # Serializar dos solicitudes de cierre del mismo ticket.
        # Se usa el mismo orden equipo -> ticket que el planificador.
        if ticket.product_alquiler:
            self.env.cr.execute('SELECT id FROM alquiler WHERE id = %s FOR UPDATE',
                                (ticket.product_alquiler.id,))
            ticket.product_alquiler.invalidate_recordset()
        self.env.cr.execute('SELECT id FROM ticket_alquiler WHERE id = %s FOR UPDATE', (ticket.id,))
        ticket.invalidate_recordset()
        if ticket.estado not in ('proceso', 'en_revision', 'en_sitio', 'en_ruta'):
            raise UserError(_('El ticket no está en un estado válido para finalizar.'))
        modalidad = ticket._get_modalidad_atencion()
        if not modalidad:
            raise UserError(_('Indique el equipo para determinar la modalidad del servicio.'))
        if ticket.modalidad_atencion != modalidad:
            # Fijar la modalidad antes de cambiar la unidad.
            super(TicketAlquiler, ticket).write({'modalidad_atencion': modalidad})
        if ticket.tipo_servicio_id == 'instalacion' and (
                not ticket.product_alquiler or ticket.product_alquiler.estado_alquiler_id != 'por_instalar'):
            raise UserError(_('No se puede finalizar la instalación: el equipo debe estar Por instalar.'))

        errors = []
        if not ticket.contometrok_id:
            errors.append("• Contador K es requerido")
        if ticket.tipo_id == 'color' and not ticket.contometroc_id:
            errors.append("• Contador Color es requerido para equipos a color")
        if errors:
            raise UserError(_("No se puede finalizar el ticket:\n") + "\n".join(errors))
        if modalidad == 'cliente':
            ticket._validar_tracking_para_cierre()
            ticket._validar_evidencia_minima_para_finalizar()
        if ticket.estado == 'en_revision':
            ticket._check_contometro_values()
        ticket._validar_evaluaciones_ticket()

        # Las subpartes forman parte del informe: seleccionarlas antes de generar
        # y firmar, no después de la conformidad.
        if not self.env.context.get('skip_subpartes_validation'):
            pendientes = ticket._get_componentes_requieren_cambio_sin_subpartes()
            if pendientes:
                if ticket.conformidad_registrada:
                    raise UserError(_('Complete las subpartes antes de registrar la conformidad del informe.'))
                return ticket._abrir_wizard_subpartes(pendientes)

        if not ticket._preparar_informe_para_cierre():
            # Una excepción revertiría el informe recién generado. Se devuelve
            # aviso y se conserva el ticket abierto para la firma del cliente.
            return {
                'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {
                    'title': _('Informe generado'),
                    'message': _('Revise el informe, guarde la conformidad del cliente y vuelva a finalizar. '
                                 'El ticket aún no está finalizado.'),
                    'type': 'warning', 'sticky': True,
                },
            }
        if modalidad == 'cliente' and not ticket.conformidad_registrada:
            raise ValidationError(_('Debe registrar el visto bueno del cliente con sus datos y firma de conformidad.'))

        for ticket in tickets:
            # ---- LOG DIAGNÓSTICO: COMPONENTES ----
            _logger.info(
                "[action_finalizar] ticket=%s | componentes eval=%s",
                ticket.id, len(ticket.ticket_componente_eval_ids)
            )
            for e in ticket.ticket_componente_eval_ids:
                nombre = e.componente_tipo_id.name if e.componente_tipo_id else "SIN_TIPO"
                if e.color_id:
                    nombre += f" ({e.color_id.name})"
                _logger.info(
                    "[action_finalizar] Componente: %s | estado_id: %r | "
                    "code: %s | requiere_cambio: %s",
                    nombre,
                    e.estado_id,
                    e.estado_id.code if e.estado_id else 'N/A',
                    e.estado_id.code == 'requiere_cambio' if e.estado_id else False,
                )
    
            # ---- LOG DIAGNÓSTICO: ACCESORIOS ----
            _logger.info(
                "[action_finalizar] ticket=%s | accesorios eval=%s",
                ticket.id, len(ticket.ticket_accesorio_eval_ids)
            )
            for e in ticket.ticket_accesorio_eval_ids:
                nombre = e.tipo_id.name if e.tipo_id else "SIN_TIPO"
                _logger.info(
                    "[action_finalizar] Accesorio: %s | estado_id: %r | "
                    "code: %s | requiere_cambio: %s",
                    nombre,
                    e.estado_id,
                    e.estado_id.code if e.estado_id else 'N/A',
                    e.estado_id.code == 'requiere_cambio' if e.estado_id else False,
                )
    
    
            # ================================================================
            # BIFURCACIÓN: ticket de instalación de repuestos vs ticket normal
            # ================================================================
    
            es_instalacion_repuestos = (
                ticket.tipo_servicio_id == 'cambio_repuestos'
                and bool(ticket.pedido_origen_id)
            )
    
            _logger.info(
                "[action_finalizar] ticket=%s | es_instalacion_repuestos=%s",
                ticket.id, es_instalacion_repuestos
            )
    
            if es_instalacion_repuestos:
                # ============================================================
                # FLUJO A — TICKET AUTOMÁTICO CREADO DESDE UN PEDIDO
                #
                # Este ticket instala los repuestos del pedido_origen_id.
                # Si durante la instalación el técnico detecta OTROS
                # componentes/accesorios con "requiere_cambio", se utiliza
                # el mismo wizard de subpartes del flujo normal y se genera
                # un NUEVO pedido solamente con esas nuevas intervenciones.
                # ============================================================
                _logger.info(
                    "[action_finalizar] FLUJO A — ticket automático de cambio de "
                    "repuestos | ticket=%s pedido_origen=%s skip_wizard=%s",
                    ticket.id,
                    ticket.pedido_origen_id.name,
                    self.env.context.get('skip_subpartes_validation', False),
                )

                # ------------------------------------------------------------
                # A1. Verificar nuevas necesidades detectadas durante la
                #     instalación. Esto NO corresponde a los repuestos del
                #     pedido original; esos solo están en pedido_origen_id.
                # ------------------------------------------------------------
                if not self.env.context.get('skip_subpartes_validation'):
                    pendientes = ticket._get_componentes_requieren_cambio_sin_subpartes()

                    _logger.info(
                        "[action_finalizar] ticket automático=%s | nuevas "
                        "necesidades sin subpartes=%s",
                        ticket.id,
                        len(pendientes),
                    )

                    if pendientes:
                        _logger.info(
                            "[action_finalizar] ticket automático=%s → abriendo "
                            "wizard para %s nueva(s) necesidad(es)",
                            ticket.id,
                            len(pendientes),
                        )
                        return ticket._abrir_wizard_subpartes(pendientes)
                else:
                    _logger.info(
                        "[action_finalizar] ticket automático=%s | "
                        "skip_subpartes_validation=True — wizard ya procesado",
                        ticket.id,
                    )

                # ------------------------------------------------------------
                # A2. Si el wizard creó intervenciones con subpartes, generar
                #     un NUEVO pedido. El pedido original NO se copia porque
                #     sus repuestos no existen en ticket_intervencion_ids.
                # ------------------------------------------------------------
                nuevas_intervenciones = ticket.ticket_intervencion_ids.filtered(
                    lambda x: x.detalle_ids
                )

                _logger.info(
                    "[action_finalizar] ticket automático=%s | "
                    "nuevas_intervenciones=%s",
                    ticket.id,
                    len(nuevas_intervenciones),
                )

                if nuevas_intervenciones:
                    _logger.info(
                        "[action_finalizar] ticket automático=%s → creando NUEVO "
                        "pedido por repuestos adicionales detectados en instalación",
                        ticket.id,
                    )
                    ticket._crear_pedido_repuestos()
                else:
                    _logger.info(
                        "[action_finalizar] ticket automático=%s → sin repuestos "
                        "adicionales; no se crea nuevo pedido",
                        ticket.id,
                    )

                # ------------------------------------------------------------
                # A3. Registrar la instalación del pedido original con los
                #     contómetros reales del cierre.
                # ------------------------------------------------------------
                ticket._registrar_historial_instalacion()

                try:
                    ticket.pedido_origen_id.action_marcar_instalado()
                    _logger.info(
                        "[action_finalizar] pedido_origen=%s marcado como instalado",
                        ticket.pedido_origen_id.name
                    )
                except Exception as e:
                    _logger.error(
                        "[action_finalizar] Error marcando pedido original como "
                        "instalado ticket=%s pedido=%s error=%s",
                        ticket.id,
                        ticket.pedido_origen_id.name,
                        str(e),
                    )

            else:
                # ============================================================
                # FLUJO B — TICKET NORMAL
                #
                # Escenarios:
                # B1) sin requiere_cambio + sin pedido_especial
                #     → no hay wizard, no hay pedido, cierra normal
                #
                # B2) sin requiere_cambio + con pedido_especial
                #     → no hay wizard, crea pedido vacío en borrador
                #
                # B3) con requiere_cambio + sin pedido_especial
                #     → abre wizard → al confirmar regresa aquí con
                #       skip_subpartes_validation=True
                #     → crea pedido con subpartes y envía a gerencia
                #
                # B4) con requiere_cambio + con pedido_especial
                #     → abre wizard → al confirmar regresa aquí con
                #       skip_subpartes_validation=True
                #     → crea pedido con subpartes en borrador (no envía)
                #
                # B5) con requiere_cambio ya con subpartes (wizard ya procesado)
                #     → skip_subpartes_validation=True en contexto
                #     → crea pedido con subpartes (envía o no según pedido_especial)
                # ============================================================
    
                _logger.info(
                    "[action_finalizar] FLUJO B — ticket normal | "
                    "ticket=%s pedido_especial=%s skip_wizard=%s",
                    ticket.id,
                    ticket.pedido_especial,
                    self.env.context.get('skip_subpartes_validation', False),
                )
    
                # Verificar subpartes pendientes
                if not self.env.context.get('skip_subpartes_validation'):
                    pendientes = ticket._get_componentes_requieren_cambio_sin_subpartes()
                    _logger.info(
                        "[action_finalizar] ticket=%s | componentes pendientes "
                        "de subpartes=%s",
                        ticket.id, len(pendientes)
                    )
    
                    if pendientes:
                        _logger.info(
                            "[action_finalizar] ticket=%s → abriendo wizard "
                            "para %s componentes | pedido_especial=%s",
                            ticket.id, len(pendientes), ticket.pedido_especial
                        )
                        return ticket._abrir_wizard_subpartes(pendientes)
                else:
                    _logger.info(
                        "[action_finalizar] ticket=%s skip_subpartes_validation=True "
                        "— omitiendo verificación de wizard",
                        ticket.id
                    )
    
                # Determinar si crear pedido
                tiene_intervenciones = bool(
                    ticket.ticket_intervencion_ids.filtered(lambda x: x.detalle_ids)
                )
    
                _logger.info(
                    "[action_finalizar] ticket=%s | tiene_intervenciones=%s | "
                    "pedido_especial=%s",
                    ticket.id, tiene_intervenciones, ticket.pedido_especial
                )
    
                if tiene_intervenciones or ticket.pedido_especial:
                    _logger.info(
                        "[action_finalizar] ticket=%s → creando pedido de repuestos "
                        "(intervenciones=%s, especial=%s)",
                        ticket.id, tiene_intervenciones, ticket.pedido_especial
                    )
                    ticket._crear_pedido_repuestos()
                else:
                    _logger.info(
                        "[action_finalizar] ticket=%s → sin intervenciones y sin "
                        "pedido_especial — no se crea pedido",
                        ticket.id
                    )
    
            # Marcar finalizado en la misma transacción que la cola de correo.
            # Si falla un cambio posterior, ambos se revierten.
            ticket.with_context(_sat_ticket_cierre_interno=_TICKET_CIERRE_INTERNO).write({
                'estado': 'finalizado', 'last_pending_notification': False,
            })
            # Renderizar antes de restablecer la unidad de un retiro, a fin de
            # conservar los datos del cliente anterior. No enviar SMTP directo.
            if modalidad in ('cliente', 'remoto'):
                try:
                    with self.env.cr.savepoint():
                        tmpl_fin = ticket.env.ref('sat.email_template_ticket_cliente_finalizacion')
                        tmpl_fin.send_mail(ticket.id, force_send=False)
                except Exception:
                    _logger.exception("Error preparando correo finalización ticket=%s", ticket.id)
            if ticket.retorno_id == 'no':
                try:
                    with self.env.cr.savepoint():
                        ticket.env.ref('sat.mail_template_retorno').send_mail(ticket.id, force_send=False)
                except Exception:
                    _logger.exception("Error preparando correo retorno ticket=%s", ticket.id)

            # ---- ACTUALIZAR ESTADO DE LA UNIDAD ----
            unidad = ticket.product_alquiler
            if unidad:
                _logger.info(
                    "[action_finalizar] ticket=%s | tipo_servicio=%s | "
                    "estado_alquiler=%s | es_instalacion_repuestos=%s",
                    ticket.id,
                    ticket.tipo_servicio_id,
                    unidad.estado_alquiler_id,
                    es_instalacion_repuestos,
                )
    
                if ticket.tipo_servicio_id == 'alquiler' \
                        and unidad.estado_alquiler_id == 'sin_revisar':
                    unidad.write({'estado_alquiler_id': 'revisada'})
                    _logger.info(
                        "[action_finalizar] unidad=%s → revisada",
                        unidad.serie
                    )
    
                elif ticket.tipo_servicio_id == 'cambio_repuestos' \
                        and unidad.estado_alquiler_id == 'revisada':
                    prev = ticket.search([
                        ('product_alquiler', '=', unidad.id),
                        ('tipo_servicio_id', '=', 'alquiler')
                    ], order="create_date desc", limit=1)
                    if prev:
                        unidad.write({'estado_alquiler_id': 'lista'})
                        _logger.info(
                            "[action_finalizar] unidad=%s → lista",
                            unidad.serie
                        )
    
                elif ticket.tipo_servicio_id == 'instalacion':
                    if unidad.estado_alquiler_id != 'por_instalar':
                        raise UserError(_(
                            "No se puede finalizar la instalación.\n"
                            "El equipo '%s' no está en estado 'Por instalar'.\n"
                            "Estado actual: %s"
                        ) % (
                            unidad.serie,
                            dict(unidad._fields['estado_alquiler_id'].selection).get(
                                unidad.estado_alquiler_id, unidad.estado_alquiler_id
                            )
                        ))
                    unidad.write({'estado_alquiler_id': 'alquilada'})
                    unidad.message_post(
                        body=_(
                            "🏗️ Equipo instalado exitosamente.\n"
                            "Ticket: %s\nTécnico: %s"
                        ) % (ticket.name, ticket.responsable.name or 'N/A'),
                        message_type='notification',
                    )
                    _logger.info(
                        "[action_finalizar] unidad=%s → alquilada",
                        unidad.serie
                    )
    
                elif ticket.tipo_servicio_id == 'retiro':
                    unidad.write({
                        'estado_alquiler_id': 'sin_revisar',
                        'direccion':          'AV Angelica Gamarra 2156',
                        'contacto_id':        'Isidro',
                        'celular':            '975399303',
                        'correo_':            'soporte@andescopiers.com.pe',
                        'cliente_id':         1,
                        'fecha_inicio':       False,
                    })
                    _logger.info(
                        "[action_finalizar] unidad=%s → sin_revisar (retiro)",
                        unidad.serie
                    )
    
            # Cerrar exclusivamente el ciclo preventivo vinculado a este ticket.
            ticket._sincronizar_cierre_mantenimiento_preventivo()
    
            _logger.info(
                "[action_finalizar] ✅ Ticket %s finalizado correctamente | "
                "flujo=%s | pedido_especial=%s | es_instalacion=%s",
                ticket.id,
                'instalacion_repuestos' if es_instalacion_repuestos else 'normal',
                ticket.pedido_especial,
                es_instalacion_repuestos,
            )
    
        _logger.info("=== action_finalizar completado para tickets %s ===", self.ids)
    
        return {
            'type':      'ir.actions.act_window',
            'name':      'Tickets',
            'view_mode': 'list,form',
            'res_model': 'ticket.alquiler',
            'view_id':   False,
            'target':    'main',
        }
    
    
    def _sincronizar_cierre_mantenimiento_preventivo(self):
        """Cierra el ciclo explícito o el vínculo histórico inequívoco.

        No depende de que exista una planificación para los nuevos tickets.
        Los tickets históricos sin identificación no avanzan el ciclo.
        No se usa la fecha de agenda como evidencia de ejecución.
        """
        self.ensure_one()
        if self.estado != 'finalizado' or self.tipo_servicio_id != 'mantenimiento_preventivo':
            return False
        equipo = self.product_alquiler
        if not equipo:
            return False
        # Mismo bloqueo que confirmar_mantenimiento_completado y el planificador.
        self.env.cr.execute(
            'SELECT id FROM alquiler WHERE id = %s FOR UPDATE', (equipo.id,)
        )
        equipo.invalidate_recordset()
        if (not equipo.control_mantenimiento or equipo.estado_alquiler_id != 'alquilada'
                or not equipo.fecha_recurrente or not equipo.cliente_id
                or self.partner_id != equipo.cliente_id):
            _logger.warning('[MANTENIMIENTO] Ticket %s cerrado sin avanzar ciclo: equipo no elegible.', self.id)
            return False
        if self.mantenimiento_ciclo and self.mantenimiento_ciclo != equipo.fecha_recurrente:
            _logger.warning('[MANTENIMIENTO] Ticket %s de ciclo histórico; no se avanza la fecha.', self.id)
            return False
        # Identificación explícita para el flujo nuevo y vínculo de línea para
        # tickets históricos. El helper del alquiler detecta contradicciones.
        vinculado = equipo._ticket_ciclo_mantenimiento()
        if vinculado.id != self.id:
            _logger.warning('[MANTENIMIENTO] Ticket %s sin vínculo único al ciclo vigente; no se avanza la fecha.', self.id)
            return False
        # Reutilizar el método integrado: verifica otros tickets y conserva la periodicidad.
        # Si la validación del ciclo falla, el cierre se revierte con la transacción.
        equipo.with_context(tz='America/Lima').confirmar_mantenimiento_completado()
        _logger.info('[MANTENIMIENTO] Ciclo cerrado por ticket %s; próximo mantenimiento=%s',
                     self.id, equipo.fecha_recurrente)
        return True

    def _registrar_historial_instalacion(self):
        """
        Registra el historial de durabilidad usando los contómetros REALES
        del momento en que el técnico finaliza el ticket de instalación.
    
        Solo se llama desde action_finalizar cuando:
        - tipo_servicio == 'cambio_repuestos'
        - pedido_origen_id está definido
    
        Diferencia clave con el flujo anterior:
        - Antes: historial se creaba al aprobar el pedido (contómetros del ticket original)
        - Ahora: historial se crea al finalizar la instalación (contómetros reales)
    
        Lógica de tipo de contómetro:
        - color_id presente                  → tipo 'color'  (contómetro C)
        - color_id ausente + máquina color   → tipo 'total'  (K + C)
        - color_id ausente + máquina B/N     → tipo 'bn'     (contómetro K)
        """
        self.ensure_one()
    
        def _to_int(val):
            if not val:
                return 0
            digits = re.sub(r'[^\d]', '', str(val))
            return int(digits) if digits else 0
    
        pedido    = self.pedido_origen_id
        Historial = self.env['ticket.repuesto.historial']
    
        # Contómetros REALES del ticket de instalación
        contometro_k_real     = self.contometrok_id
        contometro_color_real = self.contometroc_id
        es_maquina_color      = (self.tipo_id == 'color')
    
        _logger.info(
            "[_registrar_historial_instalacion] ticket=%s | pedido=%s | "
            "contometro_k=%s | contometro_color=%s | es_color=%s | lineas=%s",
            self.name,
            pedido.name,
            contometro_k_real,
            contometro_color_real,
            es_maquina_color,
            len(pedido.linea_ids),
        )
    
        for linea in pedido.linea_ids:
    
            # ---- Determinar tipo y valor de contómetro ----
    
            if linea.color_id and contometro_color_real:
                # Componente de color (IU, drum, etc.) → contómetro Color
                contometro      = contometro_color_real
                tipo_contometro = 'color'
    
            elif not linea.color_id and es_maquina_color:
                # Sin color en máquina a color (fusor, ITB, faja) → K + C
                k     = _to_int(contometro_k_real)
                c     = _to_int(contometro_color_real)
                total = k + c
                if total > 0:
                    contometro = str(total)
                else:
                    contometro = contometro_k_real or '0'
                    _logger.warning(
                        "[_registrar_historial_instalacion] ticket=%s linea=%s "
                        "suma K+C=0, usando K como fallback",
                        self.name, linea.subparte_id.name
                    )
                tipo_contometro = 'total'
    
            else:
                # Máquina monocromática → solo K
                contometro      = contometro_k_real or '0'
                tipo_contometro = 'bn'
    
            _logger.info(
                "[_registrar_historial_instalacion] linea=%s | color=%s | "
                "tipo=%s | contometro=%s",
                linea.subparte_id.name,
                linea.color_id.name if linea.color_id else 'B/N',
                tipo_contometro,
                contometro,
            )
    
            historial = Historial.create({
                'pedido_id':         pedido.id,
                'ticket_id':         self.id,           # ticket de instalación (no el original)
                'equipo_id':         self.product_alquiler.id if self.product_alquiler else False,
                'subparte_id':       linea.subparte_id.id,
                'color_id':          linea.color_id.id if linea.color_id else False,
                'cantidad':          linea.cantidad,
                'contometro_cambio': contometro,
                'tipo_contometro':   tipo_contometro,
                'tecnico_id':        self.responsable.id if self.responsable else False,
                'fecha_cambio':      fields.Datetime.now(),
            })
    
            _logger.info(
                "[_registrar_historial_instalacion] historial creado — "
                "id=%s | subparte=%s | color=%s | tipo=%s | contometro=%s | "
                "copias=%s | meses=%s",
                historial.id,
                historial.subparte_id.name,
                historial.color_id.name if historial.color_id else 'B/N',
                historial.tipo_contometro,
                historial.contometro_cambio,
                historial.copias_duracion,
                historial.meses_duracion,
            )
    
        _logger.info(
            "[_registrar_historial_instalacion] completado — "
            "ticket=%s | pedido=%s | total_historiales=%s",
            self.name,
            pedido.name,
            len(pedido.linea_ids),
        )
    
    def action_ver_pedido_origen(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Pedido de Repuestos',
            'res_model': 'ticket.repuesto.pedido',
            'res_id': self.pedido_origen_id.id,
            'view_mode': 'form',
            'target': 'current',
        }
    
    # ============================================================
    # SMART BUTTONS — VISTAS EVALUACIONES Y PEDIDOS
    # ============================================================

    def action_ver_componentes_ticket(self):
        self.ensure_one()
        return {
            'name': 'Evaluación de Componentes',
            'type': 'ir.actions.act_window',
            'res_model': 'ticket.componente.evaluacion',
            'view_mode': 'list,form',
            'domain': [('ticket_id', '=', self.id)],
            'context': {'default_ticket_id': self.id},
        }

    def action_ver_accesorios_ticket(self):
        self.ensure_one()
        return {
            'name': 'Evaluación de Accesorios',
            'type': 'ir.actions.act_window',
            'res_model': 'ticket.accesorio.evaluacion',
            'view_mode': 'list,form',
            'domain': [('ticket_id', '=', self.id)],
            'context': {'default_ticket_id': self.id},
        }

    def action_ver_pedidos_ticket(self):
        self.ensure_one()
        return {
            'name': 'Pedidos de Repuestos',
            'type': 'ir.actions.act_window',
            'res_model': 'ticket.repuesto.pedido',
            'view_mode': 'list,form',
            'domain': [('ticket_id', '=', self.id)],
            'context': {'default_ticket_id': self.id},
        }

    # ============================================================
    # MÉTODOS EXISTENTES SIN CAMBIOS
    # ============================================================

    def crear_evento_calendario(self):
        self.ensure_one()

        CalendarEvent = self.env['calendar.event']

        if not self.agenda:
            return False

        try:
            start_datetime = fields.Datetime.to_datetime(self.agenda)
            duracion_horas = self._get_duracion_ticket_calendario()
            stop_datetime = start_datetime + timedelta(hours=duracion_horas)

            partner_ids = []

            if self.partner_id:
                partner_ids.append(self.partner_id.id)

            if self.responsable and self.responsable.partner_id:
                partner_ids.append(self.responsable.partner_id.id)

            tipo_servicio_label = dict(self._fields['tipo_servicio_id'].selection).get(
                self.tipo_servicio_id,
                self.tipo_servicio_id or 'NA'
            )

            event_vals = {
                'name': f"Visita Técnica - {self.name or 'NA'} - {self.partner_id.name or 'NA'}",
                'start': start_datetime,
                'stop': stop_datetime,
                'partner_ids': [(6, 0, partner_ids)],
                'user_id': self.responsable.id if self.responsable else None,
                'description': (
                    f"Ticket: {self.name}\n"
                    f"Cliente: {self.partner_id.name or 'NA'}\n"
                    f"Serie: {self.serie_id_r or 'NA'}\n"
                    f"Tipo de servicio: {tipo_servicio_label}\n"
                    f"Duración estimada: {duracion_horas} hora(s)"
                ),
                'location': self.direccion_notificacion or self.direccion_id_r or 'NA',
                'allday': False,
            }

            if self.calendar_event_id:
                self.calendar_event_id.write(event_vals)
            else:
                event = CalendarEvent.create(event_vals)
                self.calendar_event_id = event.id

            return True

        except Exception as e:
            _logger.error(
                "Error creando evento calendario ticket %s: %s",
                self.id,
                str(e)
            )
            self.message_post(
                body=f"Error al gestionar evento de calendario: {str(e)}"
            )
            return False

    def _check_contometro_values(self):
        """
        Validación manual de contómetros.
        NO debe tener @api.constrains para evitar que se ejecute en cada guardado.
        Se llamará solo desde:
        - action_en_revision
        - action_finalizar cuando el estado sea en_revision
        """
        if self.env.context.get('skip_constraints'):
            return

        for record in self:
            if record.estado != 'en_revision':
                continue

            if not record.product_alquiler:
                continue

            previous_record = self.search([
                ('product_alquiler', '=', record.product_alquiler.id),
                ('id', '<', record.id),
                ('estado', '=', 'finalizado'),
            ], limit=1, order='id desc')

            def clean_and_convert(value_str):
                if not value_str:
                    return 0

                value_str = str(value_str).strip()

                try:
                    cleaned = value_str.replace(',', '')

                    if '.' in cleaned:
                        parts = cleaned.split('.')

                        if len(parts) == 2 and len(parts[1]) == 3 and parts[1].isdigit():
                            cleaned = parts[0] + parts[1]
                        else:
                            cleaned = parts[0]

                    return int(float(cleaned))

                except (ValueError, TypeError):
                    return 0

            current_k = clean_and_convert(record.contometrok_id)
            current_color = clean_and_convert(record.contometroc_id)
            current_scanner = clean_and_convert(record.contometros_id)

            prev_k = clean_and_convert(previous_record.contometrok_id) if previous_record else 0
            prev_color = clean_and_convert(previous_record.contometroc_id) if previous_record else 0
            prev_scanner = clean_and_convert(previous_record.contometros_id) if previous_record else 0

            if current_k == 0:
                raise ValidationError(_("❗ El contómetro K no puede ser 0."))

            if previous_record and current_k <= prev_k:
                raise ValidationError(_(
                    "❗ El contómetro K debe ser mayor al último registrado.\n"
                    "Actual: %s | Anterior: %s | Ticket anterior: %s"
                ) % (
                    f"{current_k:,}",
                    f"{prev_k:,}",
                    previous_record.name
                ))

            if record.tipo_id == 'color':
                if current_color == 0:
                    raise ValidationError(_("❗ El contómetro Color no puede ser 0."))

                if previous_record and current_color <= prev_color:
                    raise ValidationError(_(
                        "❗ El contómetro Color debe ser mayor al último registrado.\n"
                        "Actual: %s | Anterior: %s | Ticket anterior: %s"
                    ) % (
                        f"{current_color:,}",
                        f"{prev_color:,}",
                        previous_record.name
                    ))

            if current_scanner and previous_record and prev_scanner and current_scanner < prev_scanner:
                raise ValidationError(_(
                    "❗ El contómetro Scanner no debe ser menor al último registrado.\n"
                    "Actual: %s | Anterior: %s | Ticket anterior: %s"
                ) % (
                    f"{current_scanner:,}",
                    f"{prev_scanner:,}",
                    previous_record.name
                ))
        
    @api.depends('agenda')
    def _compute_agenda_local(self):
        user_tz = self.env.user.tz or 'UTC'
        local_tz = timezone(user_tz)
        for record in self:
            if record.agenda:
                utc_dt = UTC.localize(record.agenda)
                local_dt = utc_dt.astimezone(local_tz)
                record.agenda_local = local_dt.strftime('%d/%m/%Y %I:%M:%S %p')
            else:
                record.agenda_local = ''

    def compute_count_pedidos(self):
        for record in self:
            record.pedidos_count = self.env['sale.order'].search_count([('equipo_id', '=', record.product_alquiler.id)])

    def get_pedidos(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Pedidos',
            'view_mode': 'list,form',
            'res_model': 'sale.order',
            'domain': [('equipo_id', '=', self.product_alquiler.id)],
            'context': "{'create': True}"
        }

    def compute_count_repuestos_ticket(self):
        for record in self:
            record.repuestos_count_ticket = self.env['repuestos.alquiler'].search_count(
                [('modelo_id', '=', self.product_alquiler.id)])

    def get_repuestos_ticket(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Repuestos_ticket',
            'view_mode': 'list,form',
            'res_model': 'repuestos.alquiler',
            'domain': [('modelo_id', '=', self.product_alquiler.id)],
            'context': "{'create': False}"
        }

    def action_view_lines(self):
        return {
            'type': 'ir.actions.act_window',
            'name': 'Líneas de Productos',
            'res_model': 'ticket.alquiler.line',
            'view_mode': 'tree,form',
            'domain': [('ticket_id', '=', self.id)],
            'context': {'create': False}
        }

    def action_add_product_line(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Agregar Producto',
            'res_model': 'ticket.alquiler.line',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_ticket_id': self.id}
        }

    def action_proceso(self):
        self.estado = 'proceso'

    def action_nuevo(self):
        self.estado = 'nuevo'

    @api.depends('responsable.mobile_phone')
    def _compute_responsable_mobile_clean(self):
        for record in self:
            if record.responsable.mobile_phone:
                phone = record.responsable.mobile_phone.replace('+', '')
                phone = ''.join(phone.split())
                if not phone.startswith('51'):
                    phone = '51' + phone
                record.responsable_mobile_clean = phone
            else:
                record.responsable_mobile_clean = 'NA'

    @api.depends('product_alquiler.celular')
    def _compute_cliente_phones_clean(self):
        for record in self:
            if record.product_alquiler.celular:
                phones = record.product_alquiler.celular.split('/')
                cleaned_phones = []
                for phone in phones:
                    phone = ''.join(phone.split())
                    if not phone.startswith('51'):
                        phone = '51' + phone
                    cleaned_phones.append(phone)
                record.cliente_phones_clean = ','.join(cleaned_phones)
            else:
                record.cliente_phones_clean = 'NA'

    def _generate_report_url(self):
        report = self.env.ref('sat.report_template_id')
        pdf_content, _ = report.sudo().render_qweb_pdf([self.id])
        report_name = f'Informe_Tecnico_{self.name}.pdf'
        attachment = self.env['ir.attachment'].create({
            'name': report_name,
            'type': 'binary',
            'datas': base64.b64encode(pdf_content),
            'store_fname': report_name,
            'res_model': self._name,
            'res_id': self.id,
            'mimetype': 'application/pdf'
        })
        base_url = self.env['ir.config_parameter'].sudo().get_param('web.base.url')
        return f'{base_url}/web/content/{attachment.id}?download=true'

    def get_selection_labels(self):
        selection_labels = {}
        for field_name, field in self._fields.items():
            if field.type == 'selection' and hasattr(self, field_name):
                value = getattr(self, field_name)
                if value:
                    selection = field.selection
                    if callable(selection):
                        selection = selection(self)
                    for option_value, option_label in selection:
                        if option_value == value:
                            selection_labels[field_name] = option_label
                            break
                else:
                    selection_labels[field_name] = 'NA'
        return selection_labels

    # ============================================================
    # AUTOMATIZACIÓN SAT — PUENTE CON sat.automation.event
    # ============================================================

    @api.model
    def automation_create_ticket(self, event):
        """
        Crea o relaciona un ticket desde sat.automation.event.

        PRINCIPIOS:
        - No reemplaza create(); usa el CRUD normal de ticket.alquiler.
        - No asigna técnico ni agenda automáticamente.
        - Evita duplicar tickets abiertos del mismo equipo/tipo de evento.
        - Si encuentra un ticket relacionado, agrega evidencia al chatter.
        - Conserva el evento original y registra logs detallados.
        - La IA solamente interpreta/clasifica; este método aplica reglas Odoo.
        """
        if not event or not event.exists():
            raise ValidationError(
                _("No se recibió un evento de automatización válido.")
            )

        event.ensure_one()

        _logger.info(
            "[SAT AUTOMATION][TICKET][START] event_id=%s uuid=%s "
            "source=%s type=%s equipment_id=%s serial=%s",
            event.id,
            event.event_uuid,
            event.source,
            event.event_type,
            event.equipment_id.id if event.equipment_id else False,
            event.serial_number,
        )

        allowed_event_types = {
            'technical_issue',
            'paper_jam',
            'device_error',
            'connectivity_issue',
            'maintenance',
            'equipment_offline',
            'customer_request',
        }

        if event.event_type not in allowed_event_types:
            message = _(
                "El evento %(event)s no corresponde a una incidencia "
                "que deba crear un ticket técnico."
            ) % {'event': event.event_type or 'unknown'}

            _logger.warning(
                "[SAT AUTOMATION][TICKET][SKIP_TYPE] event_id=%s type=%s",
                event.id,
                event.event_type,
            )

            return {
                'description': message,
            }

        # --------------------------------------------------------
        # 1. Idempotencia absoluta por acción ya enlazada
        # --------------------------------------------------------
        if (
            event.action_model == 'ticket.alquiler'
            and event.action_record_id
        ):
            linked_ticket = self.browse(
                event.action_record_id
            ).exists()

            if linked_ticket:
                _logger.info(
                    "[SAT AUTOMATION][TICKET][IDEMPOTENT_ACTION] "
                    "event_id=%s ticket_id=%s",
                    event.id,
                    linked_ticket.id,
                )

                return {
                    'model': 'ticket.alquiler',
                    'record_id': linked_ticket.id,
                    'description': _(
                        "El evento ya estaba relacionado con el ticket %s."
                    ) % linked_ticket.name,
                }

        # --------------------------------------------------------
        # 2. Resolver equipo usando el motor central
        # --------------------------------------------------------
        if not event.equipment_id:
            try:
                event.resolve_equipment()
            except Exception:
                _logger.exception(
                    "[SAT AUTOMATION][TICKET][RESOLVE_EQUIPMENT_ERROR] "
                    "event_id=%s serial=%s",
                    event.id,
                    event.serial_number,
                )

        equipment = event.equipment_id.exists() if event.equipment_id else False

        if not equipment:
            _logger.warning(
                "[SAT AUTOMATION][TICKET][NO_EQUIPMENT] "
                "event_id=%s serial=%s",
                event.id,
                event.serial_number,
            )
            raise ValidationError(
                _(
                    "No se puede crear el ticket porque no se pudo "
                    "identificar el equipo."
                )
            )

        # --------------------------------------------------------
        # 3. Idempotencia por automation_event_id
        # --------------------------------------------------------
        existing_by_event = self.search(
            [('automation_event_id', '=', event.id)],
            limit=1,
        )

        if existing_by_event:
            _logger.info(
                "[SAT AUTOMATION][TICKET][IDEMPOTENT_EVENT] "
                "event_id=%s ticket_id=%s",
                event.id,
                existing_by_event.id,
            )

            return {
                'model': 'ticket.alquiler',
                'record_id': existing_by_event.id,
                'description': _(
                    "El evento ya había creado el ticket %s."
                ) % existing_by_event.name,
            }

        # --------------------------------------------------------
        # 4. Correlación con ticket abierto existente
        # --------------------------------------------------------
        related_ticket = self._automation_find_related_ticket(event)

        if related_ticket:
            self._automation_enrich_ticket(
                related_ticket,
                event,
                relation_reason='same_equipment_event_type',
            )

            _logger.info(
                "[SAT AUTOMATION][TICKET][RELATED] "
                "event_id=%s ticket_id=%s ticket=%s",
                event.id,
                related_ticket.id,
                related_ticket.name,
            )

            return {
                'model': 'ticket.alquiler',
                'record_id': related_ticket.id,
                'description': _(
                    "Evento relacionado con ticket abierto %s; "
                    "se agregó la evidencia al chatter."
                ) % related_ticket.name,
            }

        # --------------------------------------------------------
        # 5. Cliente
        # --------------------------------------------------------
        partner = event.partner_id

        if (
            not partner
            and 'cliente_id' in equipment._fields
            and equipment.cliente_id
        ):
            partner = equipment.cliente_id

        # --------------------------------------------------------
        # 6. Contacto / remitente
        # --------------------------------------------------------
        contact = event.contact_id
        reporter_name = False
        reporter_phone = False
        reporter_email = False

        if contact:
            reporter_name = contact.name or False
            reporter_phone = (
                contact.mobile
                or contact.phone
                or False
            )
            reporter_email = contact.email or False

        if not reporter_name and event.sender:
            reporter_name = self._automation_sender_display_name(
                event.sender
            )

        if not reporter_email and event.sender:
            reporter_email = self._automation_extract_email(
                event.sender
            )

        # --------------------------------------------------------
        # 7. Construir descripción técnica SIN inventar diagnóstico
        # --------------------------------------------------------
        description = self._automation_build_ticket_description(event)

        # El tipo de servicio más conservador para una incidencia
        # automática es "revision". No se fuerza correctivo hasta que
        # la lógica/usuario determine el trabajo a realizar.
        tipo_servicio = 'revision'

        if event.event_type == 'maintenance':
            tipo_servicio = 'mantenimiento_preventivo'

        vals = {
            'product_alquiler': equipment.id,
            'partner_id': partner.id if partner else False,
            'description': description,
            'tipo_servicio_id': tipo_servicio,
            'estado': 'nuevo',
            'priority': '1',
            'reporter_name': reporter_name or False,
            'reporter_phone': reporter_phone or False,
            'corre_id_r': reporter_email or False,
            'automation_event_id': event.id,
            'automation_source': event.source or False,
            'automation_event_type': event.event_type or False,
            'automation_last_event_at': (
                event.event_datetime
                or fields.Datetime.now()
            ),
            'automation_last_event_uuid': event.event_uuid or False,
            'automation_event_count': 1,
        }

        # Datos del equipo que ya existen en alquiler.
        # Solo se copian cuando el campo de destino está vacío/independiente.
        if 'direccion' in equipment._fields and equipment.direccion:
            vals['direccion_id_r'] = equipment.direccion

        if 'contacto_id' in equipment._fields and equipment.contacto_id:
            vals['contacto_id_r'] = equipment.contacto_id

        if 'celular' in equipment._fields and equipment.celular:
            vals['celular_id_r'] = equipment.celular

        if (
            not vals.get('corre_id_r')
            and 'correo_' in equipment._fields
            and equipment.correo_
        ):
            vals['corre_id_r'] = equipment.correo_

        _logger.info(
            "[SAT AUTOMATION][TICKET][CREATE] event_id=%s "
            "equipment_id=%s partner_id=%s tipo_servicio=%s",
            event.id,
            equipment.id,
            partner.id if partner else False,
            tipo_servicio,
        )

        # IMPORTANTE:
        # Se usa create() normal para conservar:
        # - secuencia;
        # - validaciones;
        # - auto-carga de evaluaciones;
        # - cualquier lógica actual/futura del modelo.
        ticket = self.sudo().create(vals)

        self._automation_post_event_chatter(
            ticket,
            event,
            created=True,
        )

        try:
            equipment.message_post(
                body=_(
                    "🤖 <b>Ticket técnico creado automáticamente</b><br/>"
                    "<b>Ticket:</b> %(ticket)s<br/>"
                    "<b>Evento:</b> %(event)s<br/>"
                    "<b>Origen:</b> %(source)s"
                ) % {
                    'ticket': ticket.name,
                    'event': event.event_type or 'unknown',
                    'source': event.source or 'unknown',
                },
                message_type='notification',
                subtype_xmlid='mail.mt_note',
            )
        except Exception:
            # Chatter nunca debe impedir la creación del ticket.
            _logger.exception(
                "[SAT AUTOMATION][TICKET][EQUIPMENT_CHATTER_ERROR] "
                "ticket_id=%s equipment_id=%s",
                ticket.id,
                equipment.id,
            )

        _logger.info(
            "[SAT AUTOMATION][TICKET][CREATED] "
            "event_id=%s ticket_id=%s ticket=%s",
            event.id,
            ticket.id,
            ticket.name,
        )

        return {
            'model': 'ticket.alquiler',
            'record_id': ticket.id,
            'description': _(
                "Ticket %s creado automáticamente."
            ) % ticket.name,
        }

    @api.model
    def _automation_find_related_ticket(self, event):
        """
        Busca un ticket abierto realmente correlacionable.

        No usa solamente "mismo equipo", porque un equipo puede tener
        incidencias diferentes. La correlación automática exige:
        - mismo equipo;
        - ticket no finalizado;
        - mismo automation_event_type;
        - creado/actualizado dentro de una ventana reciente.

        Los tickets legacy sin automation_event_type NO se unen
        automáticamente para evitar falsos positivos.
        """
        if not event or not event.equipment_id:
            return self.browse()

        open_states = [
            'nuevo',
            'proceso',
            'en_ruta',
            'en_sitio',
            'en_revision',
        ]

        cutoff = fields.Datetime.subtract(
            event.event_datetime or fields.Datetime.now(),
            hours=24,
        )

        domain = [
            ('product_alquiler', '=', event.equipment_id.id),
            ('estado', 'in', open_states),
            ('automation_event_type', '=', event.event_type),
            '|',
            ('automation_last_event_at', '>=', cutoff),
            '&',
            ('automation_last_event_at', '=', False),
            ('create_date', '>=', cutoff),
        ]

        ticket = self.search(
            domain,
            order='automation_last_event_at desc, create_date desc, id desc',
            limit=1,
        )

        _logger.info(
            "[SAT AUTOMATION][TICKET][SEARCH_RELATED] "
            "event_id=%s equipment_id=%s type=%s cutoff=%s result=%s",
            event.id,
            event.equipment_id.id,
            event.event_type,
            cutoff,
            ticket.id if ticket else False,
        )

        return ticket

    @api.model
    def _automation_enrich_ticket(
        self,
        ticket,
        event,
        relation_reason=None,
    ):
        """
        Agrega una nueva evidencia a un ticket existente.

        No reemplaza description ni informe_id.
        La evidencia adicional queda en chatter para preservar
        el historial original del ticket.
        """
        if not ticket or not ticket.exists():
            return False

        # Evitar contar dos veces exactamente el mismo UUID.
        if (
            event.event_uuid
            and ticket.automation_last_event_uuid == event.event_uuid
        ):
            _logger.info(
                "[SAT AUTOMATION][TICKET][ENRICH_SKIP_DUPLICATE] "
                "ticket_id=%s event_uuid=%s",
                ticket.id,
                event.event_uuid,
            )
            return True

        ticket.sudo().write({
            'automation_last_event_at': (
                event.event_datetime
                or fields.Datetime.now()
            ),
            'automation_last_event_uuid': event.event_uuid or False,
            'automation_event_count': (
                int(ticket.automation_event_count or 0) + 1
            ),
        })

        self._automation_post_event_chatter(
            ticket,
            event,
            created=False,
            relation_reason=relation_reason,
        )

        _logger.info(
            "[SAT AUTOMATION][TICKET][ENRICHED] "
            "ticket_id=%s event_id=%s count=%s",
            ticket.id,
            event.id,
            ticket.automation_event_count,
        )

        return True

    @api.model
    def _automation_post_event_chatter(
        self,
        ticket,
        event,
        created=False,
        relation_reason=None,
    ):
        """
        Registra la evidencia del evento en chatter.
        Fallar al escribir chatter NO debe revertir el ticket.
        """
        try:
            parts = [
                (
                    "🤖 <b>Ticket creado desde automatización SAT</b>"
                    if created
                    else "🔗 <b>Nuevo evento automático relacionado</b>"
                ),
                "<b>Origen:</b> %s" % (event.source or '—'),
                "<b>Tipo:</b> %s" % (event.event_type or '—'),
                "<b>UUID:</b> %s" % (event.event_uuid or '—'),
            ]

            if event.subject:
                parts.append(
                    "<b>Asunto:</b> %s" % event.subject
                )

            if event.sender:
                parts.append(
                    "<b>Remitente:</b> %s" % event.sender
                )

            if event.issue_description:
                parts.append(
                    "<b>Incidencia:</b> %s"
                    % event.issue_description
                )

            if event.error_code:
                parts.append(
                    "<b>Código:</b> %s"
                    % event.error_code
                )

            if event.location_detected:
                parts.append(
                    "<b>Ubicación detectada:</b> %s"
                    % event.location_detected
                )

            if relation_reason:
                parts.append(
                    "<b>Correlación:</b> %s"
                    % relation_reason
                )

            ticket.message_post(
                body="<br/>".join(parts),
                message_type='notification',
                subtype_xmlid='mail.mt_note',
            )

            return True

        except Exception:
            _logger.exception(
                "[SAT AUTOMATION][TICKET][CHATTER_ERROR] "
                "ticket_id=%s event_id=%s",
                ticket.id if ticket else False,
                event.id if event else False,
            )
            return False

    @api.model
    def _automation_build_ticket_description(self, event):
        """
        Construye una descripción legible usando únicamente datos
        existentes en el evento. No inventa diagnóstico ni solución.
        """
        labels = {
            'technical_issue': 'Incidencia técnica',
            'paper_jam': 'Atasco de papel',
            'device_error': 'Error del equipo',
            'connectivity_issue': 'Problema de conectividad',
            'maintenance': 'Mantenimiento',
            'equipment_offline': 'Equipo sin conexión',
            'customer_request': 'Solicitud del cliente',
        }

        lines = [
            labels.get(
                event.event_type,
                event.event_type or 'Incidencia técnica',
            )
        ]

        if event.issue_description:
            lines.append(event.issue_description)

        if event.error_code:
            lines.append(
                "Código de error: %s" % event.error_code
            )

        if event.location_detected:
            lines.append(
                "Ubicación detectada: %s"
                % event.location_detected
            )

        if event.subject:
            lines.append(
                "Asunto original: %s" % event.subject
            )

        if event.sender:
            lines.append(
                "Reportado por: %s" % event.sender
            )

        lines.append(
            "Origen automático: %s"
            % (event.source or 'unknown')
        )

        lines.append(
            "Evento SAT: %s"
            % (event.event_uuid or event.id)
        )

        return "\n".join(
            line for line in lines if line
        )

    @api.model
    def _automation_extract_email(self, sender):
        if not sender:
            return False

        value = str(sender).strip()

        if '<' in value and '>' in value:
            value = (
                value.split('<', 1)[1]
                .split('>', 1)[0]
                .strip()
            )

        return value if '@' in value else False

    @api.model
    def _automation_sender_display_name(self, sender):
        if not sender:
            return False

        value = str(sender).strip()

        if '<' in value:
            name = value.split('<', 1)[0].strip().strip('"')
            if name:
                return name

        email = self._automation_extract_email(value)
        if email:
            return email.split('@', 1)[0]

        return value

    def create_ticket_wizard(self):
        return {
            'name': 'Crear ticket',
            'type': 'ir.actions.act_window',
            'res_model': 'ticket.alquiler',
            'view_mode': 'form',
            'view_type': 'form',
            'views': [(self.env.ref('sat.view_ticket_wizard').id, 'form')],
            'target': 'new',
        }

    def action_crear_evaluacion(self):
        self.ensure_one()
        if self.estado != 'finalizado':
            raise ValidationError(_("El ticket no está finalizado. No se puede generar la evaluación."))
        evaluation_model = self.env['client.service.evaluation']
        existing_eval = evaluation_model.search([('ticket_id', '=', self.id)], limit=1)
        if existing_eval:
            raise ValidationError(_("Ya existe una evaluación para este ticket."))
        try:
            evaluation = evaluation_model.create({'ticket_id': self.id, 'state': 'draft'})
            template = self.env.ref('sat.email_template_service_evaluation', raise_if_not_found=False)
            if template:
                template.send_mail(evaluation.id, force_send=True)
            return {
                'type': 'ir.actions.act_window',
                'name': 'Evaluación',
                'view_mode': 'form',
                'res_model': 'client.service.evaluation',
                'res_id': evaluation.id,
                'target': 'current',
            }
        except Exception as e:
            raise ValidationError(_("Error al crear la evaluación: {}").format(str(e)))


    # ============================================================
    # NOTIFICACIÓN CLIENTE EXTERNO
    # ============================================================

    def _enviar_correo_cliente_externo(self):
        """
        Envía correo de aviso a Cristian cuando se asigna un ticket
        cuyo equipo está en estado 'externo'.
        Se itera sobre self, por lo que acepta un recordset de uno o varios tickets.
        """
        template = self.env.ref('sat.email_template_ticket_cliente_externo', raise_if_not_found=False)
        if not template:
            _logger.warning(
                "[_enviar_correo_cliente_externo] Plantilla 'email_template_ticket_cliente_externo' "
                "no encontrada en módulo sat. No se enviará correo."
            )
            return

        for ticket in self:
            if ticket.product_alquiler.estado_alquiler_id != 'externo':
                continue

            try:
                template.send_mail(ticket.id, force_send=True)
                _logger.info(
                    "[_enviar_correo_cliente_externo] Correo enviado | ticket=%s | equipo=%s | serie=%s",
                    ticket.name,
                    ticket.product_alquiler.name.name if ticket.product_alquiler.name else 'N/A',
                    ticket.serie_id_r or 'N/A',
                )
            except Exception as e:
                _logger.error(
                    "[_enviar_correo_cliente_externo] Error enviando correo | ticket=%s | error=%s",
                    ticket.name, str(e)
                )

    def action_asignar_masivo(self):
        _logger.info("🎯 [asignar_masivo] records=%s ids=%s", len(self), self.ids)
        tickets_no_nuevos = self.filtered(lambda t: t.estado != 'nuevo')
        if tickets_no_nuevos:
            raise UserError(
                "No se pueden asignar tickets que no están en estado 'nuevo'.\n"
                f"Diferentes: {', '.join(tickets_no_nuevos.mapped('name'))}"
            )
        Wizard = self.env['whatsapp.notification.wizard']
        view = self.env.ref('sat.view_whatsapp_notification_wizard_form_massive')
        wizard = Wizard.create({
            'es_asignacion_masiva': True,
            'tickets_masivos_ids': [(6, 0, self.ids)],
            'notificar_grupos': False,
        })
        return {
            'type': 'ir.actions.act_window',
            'name': f'Asignación Masiva - {len(self)} Tickets',
            'res_model': 'whatsapp.notification.wizard',
            'res_id': wizard.id,
            'view_mode': 'form',
            'view_id': view.id,
            'views': [(view.id, 'form')],
            'target': 'new',
            'context': {
                'default_es_asignacion_masiva': True,
                'default_tickets_masivos_ids': [(6, 0, self.ids)],
            },
        }

    def action_asignar_ticket(self):
        if len(self) > 1:
            return self.action_asignar_masivo()
        self.ensure_one()

        # Notificar si el equipo es cliente externo
        self._enviar_correo_cliente_externo()

        wizard = self.env['whatsapp.notification.wizard'].create({
            'ticket_id': self.id,
            'es_asignacion_masiva': False,
            'notificar_grupos': False,
        })
        return {
            'type': 'ir.actions.act_window',
            'name': 'Confirmar Asignación de Ticket',
            'res_model': 'whatsapp.notification.wizard',
            'res_id': wizard.id,
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_ticket_id': self.id,
                'default_es_asignacion_masiva': False,
                'default_notificar_grupos': False
            }
        }
        # ============================================================
    # ASIGNACIÓN MASIVA INTELIGENTE - HELPERS DE AGENDA
    # ============================================================

    def _get_duracion_servicio_masivo(self, tipo_servicio):
        """
        Devuelve la duración en horas para la asignación masiva.

        Regla principal:
        - Mantenimiento preventivo: 1 hora por máquina.
        - Otros servicios: 2 horas por defecto.
        """
        if tipo_servicio == 'mantenimiento_preventivo':
            return 1.0

        if tipo_servicio == 'remoto':
            return 1.0

        if tipo_servicio in ('revision', 'mantenimiento_correctivo', 'cambio_repuestos'):
            return 2.0

        if tipo_servicio in ('instalacion', 'retiro', 'alquiler'):
            return 2.0

        return 2.0

    def _get_duracion_ticket_calendario(self):
        self.ensure_one()
        if self.tipo_servicio_id == 'mantenimiento_preventivo' and self.mantenimiento_ciclo:
            if 'duracion_programada_horas' in self._fields and self.duracion_programada_horas > 0:
                return self.duracion_programada_horas
            if self.product_alquiler.duracion_mantenimiento_horas > 0:
                return self.product_alquiler.duracion_mantenimiento_horas
        if self.tipo_servicio_id == 'mantenimiento_preventivo':
            linea = self.env['mantenimiento.planificador.linea'].sudo().search([
                ('ticket_id', '=', self.id), ('estado', '!=', 'cancelado')], limit=1)
            if linea and linea.duracion_horas > 0:
                return linea.duracion_horas
        if 'duracion_programada_horas' in self._fields and self.duracion_programada_horas > 0:
            return self.duracion_programada_horas
        return self._get_duracion_servicio_masivo(self.tipo_servicio_id)


    def _get_horarios_laborales_masivo(self, fecha_dt):
        """
        Horarios de búsqueda para asignación masiva.

        Por ahora usamos jornada estándar:
        - Mañana: 09:00 a 13:00
        - Tarde: 14:00 a 18:00

        Si luego quieres usar el perfil del técnico, aquí se puede extender.
        """
        fecha = fecha_dt.date()

        return [
            (
                fecha_dt.replace(hour=9, minute=0, second=0, microsecond=0),
                fecha_dt.replace(hour=13, minute=0, second=0, microsecond=0),
            ),
            (
                fecha_dt.replace(hour=14, minute=0, second=0, microsecond=0),
                fecha_dt.replace(hour=18, minute=0, second=0, microsecond=0),
            ),
        ]

    def _normalizar_inicio_bloque_masivo(self, fecha_dt):
        """
        Normaliza la hora inicial.
        Si el usuario coloca 09:15, se redondea a 10:00.
        Si coloca 09:00, se mantiene 09:00.
        """
        fecha_dt = fields.Datetime.to_datetime(fecha_dt)

        if fecha_dt.minute == 0 and fecha_dt.second == 0:
            return fecha_dt.replace(second=0, microsecond=0)

        fecha_dt = fecha_dt.replace(second=0, microsecond=0)
        return fecha_dt.replace(minute=0) + timedelta(hours=1)

    def _get_user_timezone_masivo(self):
        """Devuelve la zona horaria usada para cálculos locales de asignación masiva."""
        return timezone(self.env.user.tz or 'America/Lima')

    def _datetime_utc_to_local_naive_masivo(self, fecha_dt):
        """
        Convierte un Datetime almacenado/recibido en UTC naive a hora local naive.

        En Odoo los campos Datetime se almacenan en UTC. Para validar horarios
        laborales y disponibilidad del técnico debemos trabajar en hora local.
        """
        if not fecha_dt:
            return False

        fecha_dt = fields.Datetime.to_datetime(fecha_dt)
        local_tz = self._get_user_timezone_masivo()

        if fecha_dt.tzinfo:
            return fecha_dt.astimezone(local_tz).replace(tzinfo=None)

        return UTC.localize(fecha_dt).astimezone(local_tz).replace(tzinfo=None)

    def _datetime_local_naive_to_utc_masivo(self, fecha_dt):
        """
        Convierte una fecha/hora local naive a UTC naive para escribir en Odoo.
        """
        if not fecha_dt:
            return False

        fecha_dt = fields.Datetime.to_datetime(fecha_dt)
        local_tz = self._get_user_timezone_masivo()

        if fecha_dt.tzinfo:
            return fecha_dt.astimezone(UTC).replace(tzinfo=None)

        return local_tz.localize(fecha_dt).astimezone(UTC).replace(tzinfo=None)

    def _get_disponibilidad_tecnico_fecha_masiva(self, tecnico, fecha_dt):
        """
        Obtiene la disponibilidad aprobada del técnico para la fecha local indicada.
        """
        if not tecnico or not fecha_dt:
            return False

        fecha_local = fields.Datetime.to_datetime(fecha_dt).date()

        perfil = self.env['mantenimiento.tecnico.perfil'].search([
            ('tecnico_id', '=', tecnico.id),
            ('active', '=', True),
        ], limit=1)

        if not perfil:
            return False

        return self.env['mantenimiento.tecnico.disponibilidad'].search([
            ('perfil_id', '=', perfil.id),
            ('fecha', '=', fecha_local),
            ('estado', '=', 'aprobado'),
        ], order='sequence desc, id desc', limit=1)

    def _permite_asignaciones_multiples_masiva(self, tecnico, fecha_dt):
        """
        Indica si el técnico tiene activada la excepción manual para permitir
        varias asignaciones en la misma fecha y horario.

        Los bloqueos por permiso/ausencia se validan por intervalo mediante
        _validar_disponibilidad_tecnico(). De esta manera un permiso parcial
        (por ejemplo 09:00-13:00) no bloquea indebidamente toda la tarde.
        """
        if not tecnico or not fecha_dt:
            return False

        fecha_local = fields.Datetime.to_datetime(fecha_dt).date()
        perfil = self._get_perfil_tecnico_disponibilidad(tecnico)

        if not perfil:
            return False

        Disponibilidad = self.env['mantenimiento.tecnico.disponibilidad']

        # Un bloqueo de día completo sí impide cualquier asignación del día.
        bloqueo_dia_completo = Disponibilidad.search([
            ('perfil_id', '=', perfil.id),
            ('fecha', '=', fecha_local),
            ('estado', '=', 'aprobado'),
            ('disponible', '=', False),
            ('dia_completo', '=', True),
        ], limit=1)

        if bloqueo_dia_completo:
            inicio_local = fields.Datetime.to_datetime(fecha_dt)
            if not isinstance(inicio_local, datetime):
                inicio_local = datetime.combine(fecha_local, datetime.min.time())

            fin_local = inicio_local + timedelta(hours=1)
            resultado = {
                'disponible': False,
                'bloqueo': bloqueo_dia_completo,
                'ausencia': self._get_ausencia_tecnico_fecha(tecnico, fecha_local),
            }
            raise UserError(
                self._build_mensaje_tecnico_no_disponible(
                    tecnico=tecnico,
                    inicio_local=inicio_local,
                    fin_local=fin_local,
                    resultado=resultado,
                )
            )

        # Para la excepción de múltiples asignaciones solo consideramos
        # registros explícitamente disponibles.
        disponibilidad = Disponibilidad.search([
            ('perfil_id', '=', perfil.id),
            ('fecha', '=', fecha_local),
            ('estado', '=', 'aprobado'),
            ('disponible', '=', True),
        ], order='sequence desc, id desc', limit=1)

        if not disponibilidad:
            return False

        if 'permite_asignaciones_multiples' not in disponibilidad._fields:
            return False

        return bool(disponibilidad.permite_asignaciones_multiples)

    def _ticket_cruza_horario_masivo(
        self,
        tecnico_id,
        inicio_dt,
        fin_dt,
        excluir_ticket_id=False,
        ocupaciones_temporales=None,
    ):
        """
        Valida si el técnico tiene un cruce real en ese rango.

        Revisa:
        1. Tickets existentes en BD.
        2. Tickets del mismo lote que aún no se han escrito, mediante ocupaciones_temporales.
        """
        ocupaciones_temporales = ocupaciones_temporales or []

        # 1. Revisar cruces temporales del mismo lote
        for ocupacion in ocupaciones_temporales:
            if ocupacion.get('tecnico_id') != tecnico_id:
                continue

            ocupado_inicio = ocupacion.get('inicio')
            ocupado_fin = ocupacion.get('fin')

            if ocupado_inicio and ocupado_fin:
                if ocupado_inicio < fin_dt and ocupado_fin > inicio_dt:
                    return True

        # 2. Revisar tickets existentes en BD
        domain = [
            ('responsable', '=', tecnico_id),
            ('agenda', '!=', False),
            ('estado', 'not in', ['finalizado']),
        ]

        if excluir_ticket_id:
            domain.append(('id', '!=', excluir_ticket_id))

        tickets = self.search(domain)

        for ticket in tickets:
            if not ticket.agenda:
                continue

            # ticket.agenda está almacenado en UTC; para comparar con los bloques
            # de asignación masiva se convierte primero a hora local naive.
            ticket_inicio = self._datetime_utc_to_local_naive_masivo(ticket.agenda)
            duracion = ticket._get_duracion_ticket_calendario()
            ticket_fin = ticket_inicio + timedelta(hours=duracion)

            if ticket_inicio < fin_dt and ticket_fin > inicio_dt:
                return True

        return False

    def _buscar_siguiente_agenda_libre_masiva(
        self,
        tecnico,
        fecha_inicio,
        duracion_horas,
        excluir_ticket_id=False,
        ocupaciones_temporales=None,
        dias_busqueda=10,
    ):
        """
        Busca el siguiente horario libre para el técnico.

        Ejemplo:
        - Si empieza 09:00 y mantenimiento dura 1 hora:
          09:00, 10:00, 11:00, 12:00, 14:00, 15:00...

        Si un bloque está ocupado, salta al siguiente.
        Si no alcanza el día, pasa al siguiente día.
        """
        if not tecnico:
            raise UserError(_("Debe indicar un técnico para buscar agenda libre."))

        if not fecha_inicio:
            raise UserError(_("Debe indicar fecha de visita para la asignación masiva."))

        fecha_inicio = self._normalizar_inicio_bloque_masivo(fecha_inicio)
        ocupaciones_temporales = ocupaciones_temporales or []

        paso_minutos = int(duracion_horas * 60)
        if paso_minutos <= 0:
            paso_minutos = 60

        for dia_offset in range(0, dias_busqueda + 1):
            fecha_base = fecha_inicio + timedelta(days=dia_offset)
            ventanas = self._get_horarios_laborales_masivo(fecha_base)

            for ventana_inicio, ventana_fin in ventanas:
                # El primer día respetamos la hora indicada por el usuario.
                # Los siguientes días empezamos desde la ventana laboral.
                if dia_offset == 0:
                    cursor = max(fecha_inicio, ventana_inicio)
                else:
                    cursor = ventana_inicio

                while cursor + timedelta(hours=duracion_horas) <= ventana_fin:
                    inicio_dt = cursor
                    fin_dt = cursor + timedelta(hours=duracion_horas)

                    ocupado = self._ticket_cruza_horario_masivo(
                        tecnico_id=tecnico.id,
                        inicio_dt=inicio_dt,
                        fin_dt=fin_dt,
                        excluir_ticket_id=excluir_ticket_id,
                        ocupaciones_temporales=ocupaciones_temporales,
                    )

                    # También tratar permisos/ausencias como ocupación del
                    # intervalo. Así un permiso parcial hace que el planificador
                    # salte al siguiente horario libre en lugar de asignarlo.
                    if not ocupado:
                        resultado_disponibilidad = self._evaluar_disponibilidad_tecnico_intervalo(
                            tecnico=tecnico,
                            inicio_local=inicio_dt,
                            fin_local=fin_dt,
                        )
                        ocupado = not resultado_disponibilidad.get('disponible')

                    if not ocupado:
                        return inicio_dt

                    cursor += timedelta(minutes=paso_minutos)

        raise UserError(_(
            "No se encontró horario libre para el técnico %s desde %s "
            "en los próximos %s días."
        ) % (
            tecnico.name,
            fecha_inicio.strftime('%d/%m/%Y %H:%M'),
            dias_busqueda,
        ))

    def _ordenar_ticket_lines_masivo(self, ticket_lines):
        """
        Ordena los tickets para que la ruta quede más lógica:
        1. Cliente
        2. Dirección
        3. Distrito aproximado desde el equipo
        4. Serie
        5. Ticket

        ticket_lines es una lista de diccionarios recibida desde wizard_data.
        """
        def _key(line_data):
            ticket = self.browse(line_data.get('ticket_id'))

            cliente = ticket.partner_id.name or ''
            direccion = ticket.direccion_id_r or ''

            distrito = ''
            if ticket.product_alquiler:
                distrito = getattr(ticket.product_alquiler, 'distrito', '') or ''

            serie = ticket.serie_id_r or ''
            name = ticket.name or ''

            return (
                cliente.lower(),
                direccion.lower(),
                distrito.lower(),
                serie.lower(),
                name.lower(),
            )

        return sorted(ticket_lines, key=_key)
    def _procesar_asignacion_masiva(self, wizard_data):
        """
        Procesa la asignación masiva con agenda inteligente y logs completos.

        Objetivo:
        - Evitar que todos los tickets reciban la misma hora.
        - Asignar horarios consecutivos.
        - Detectar exactamente dónde falla:
          cálculo de horarios, write del ticket, eventos, WhatsApp, correos o consolidado.
        """
        _logger.warning(
            "🟣 [ASIGNACION MASIVA][INICIO] self_ids=%s wizard_keys=%s",
            self.ids,
            list(wizard_data.keys()) if wizard_data else [],
        )

        tecnico = wizard_data.get('tecnico_asignado')
        fecha_visita = wizard_data.get('fecha_visita')
        asistencia_directa = wizard_data.get('asistencia_directa', 'no')
        ticket_lines = wizard_data.get('ticket_lines', [])

        _logger.warning(
            "🟣 [ASIGNACION MASIVA][DATA] tecnico=%s tecnico_id=%s fecha_visita=%s asistencia=%s total_ticket_lines=%s self_count=%s",
            tecnico.name if tecnico else False,
            tecnico.id if tecnico else False,
            fecha_visita,
            asistencia_directa,
            len(ticket_lines),
            len(self),
        )

        if not tecnico:
            _logger.error("🔴 [ASIGNACION MASIVA] No se recibió técnico.")
            raise UserError(_("Debe asignar un técnico responsable para todos los tickets."))

        if not fecha_visita:
            _logger.error("🔴 [ASIGNACION MASIVA] No se recibió fecha_visita.")
            raise UserError(_("Debe asignar una fecha de visita para todos los tickets."))

        if not ticket_lines:
            _logger.error("🔴 [ASIGNACION MASIVA] No se recibieron ticket_lines.")
            raise UserError(_("No se encontraron tickets para procesar."))

        # ============================================================
        # 1. ORDENAR TICKETS
        # ============================================================
        try:
            ticket_lines_ordenadas = self._ordenar_ticket_lines_masivo(ticket_lines)
            _logger.warning(
                "🟣 [ASIGNACION MASIVA][ORDEN] líneas ordenadas=%s",
                ticket_lines_ordenadas,
            )
        except Exception as e:
            _logger.error(
                "🔴 [ASIGNACION MASIVA][ORDEN] Error ordenando tickets: %s",
                str(e),
                exc_info=True,
            )
            raise

        ocupaciones_temporales = []
        asignaciones = []

        # El valor del wizard llega como Datetime UTC naive desde Odoo.
        # Para asignación masiva trabajamos en hora local, así evitamos casos
        # donde 09:00 Lima se evalúa erróneamente como 04:00.
        fecha_cursor = self._datetime_utc_to_local_naive_masivo(fecha_visita)

        permite_asignaciones_multiples = self._permite_asignaciones_multiples_masiva(
            tecnico,
            fecha_cursor,
        )

        _logger.warning(
            "🟣 [ASIGNACION MASIVA][CURSOR_INICIAL] fecha_cursor_local=%s permite_asignaciones_multiples=%s",
            fecha_cursor,
            permite_asignaciones_multiples,
        )

        # ============================================================
        # 2. CALCULAR AGENDA LIBRE POR TICKET
        # ============================================================
        for index, ticket_data in enumerate(ticket_lines_ordenadas, start=1):
            ticket = self.browse(ticket_data.get('ticket_id'))

            _logger.warning(
                "🟣 [ASIGNACION MASIVA][CALCULO][%s] ticket_data=%s ticket_exists=%s",
                index,
                ticket_data,
                ticket.exists(),
            )

            if not ticket.exists():
                _logger.warning(
                    "🟡 [ASIGNACION MASIVA][CALCULO][%s] Ticket no existe, se omite. data=%s",
                    index,
                    ticket_data,
                )
                continue

            tipo_servicio = ticket_data.get('tipo_servicio_id') or ticket.tipo_servicio_id or 'revision'
            duracion_horas = (
                ticket._get_duracion_ticket_calendario()
                if tipo_servicio == 'mantenimiento_preventivo' and ticket.mantenimiento_ciclo
                else self._get_duracion_servicio_masivo(tipo_servicio)
            )

            _logger.warning(
                "🟣 [ASIGNACION MASIVA][CALCULO][%s] ticket=%s tipo=%s duracion=%s fecha_cursor=%s responsable_actual=%s agenda_actual=%s estado_actual=%s",
                index,
                ticket.name,
                tipo_servicio,
                duracion_horas,
                fecha_cursor,
                ticket.responsable.name if ticket.responsable else False,
                ticket.agenda,
                ticket.estado,
            )

            try:
                if permite_asignaciones_multiples:
                    # Modo excepcional manual:
                    # todos los tickets quedan el mismo día y a la misma hora.
                    # No se busca siguiente cupo ni se bloquea por cruce.
                    agenda_libre = fecha_cursor
                else:
                    agenda_libre = self._buscar_siguiente_agenda_libre_masiva(
                        tecnico=tecnico,
                        fecha_inicio=fecha_cursor,
                        duracion_horas=duracion_horas,
                        excluir_ticket_id=ticket.id,
                        ocupaciones_temporales=ocupaciones_temporales,
                        dias_busqueda=0,
                    )
            except Exception as e:
                _logger.error(
                    "🔴 [ASIGNACION MASIVA][CALCULO][%s] Error buscando agenda libre para ticket=%s tecnico=%s fecha_cursor=%s duracion=%s error=%s",
                    index,
                    ticket.name,
                    tecnico.name,
                    fecha_cursor,
                    duracion_horas,
                    str(e),
                    exc_info=True,
                )
                raise

            # Validación definitiva del permiso/ausencia para el slot calculado.
            # Es obligatoria también cuando se permite la excepción de múltiples
            # asignaciones, porque esa excepción nunca debe saltarse una ausencia.
            agenda_libre_utc = self._datetime_local_naive_to_utc_masivo(agenda_libre)
            self._validar_disponibilidad_tecnico(
                tecnico=tecnico,
                agenda=agenda_libre_utc,
                tipo_servicio=tipo_servicio,
                duracion_horas=duracion_horas,
            )

            agenda_fin = agenda_libre + timedelta(hours=duracion_horas)

            ocupaciones_temporales.append({
                'ticket_id': ticket.id,
                'ticket_name': ticket.name,
                'tecnico_id': tecnico.id,
                'inicio': agenda_libre,
                'fin': agenda_fin,
                'tipo_servicio_id': tipo_servicio,
                'duracion_horas': duracion_horas,
            })

            asignaciones.append({
                'ticket': ticket,
                'tipo_servicio_id': tipo_servicio,
                'agenda': agenda_libre,
                'agenda_fin': agenda_fin,
                'duracion_horas': duracion_horas,
                'observaciones': ticket_data.get('observaciones') or '',
            })

            if not permite_asignaciones_multiples:
                fecha_cursor = agenda_fin

            _logger.warning(
                "🟢 [ASIGNACION MASIVA][SLOT][%s] ticket=%s tecnico=%s inicio=%s fin=%s tipo=%s duracion=%s",
                index,
                ticket.name,
                tecnico.name,
                agenda_libre.strftime('%d/%m/%Y %H:%M'),
                agenda_fin.strftime('%d/%m/%Y %H:%M'),
                tipo_servicio,
                duracion_horas,
            )

        _logger.warning(
            "🟣 [ASIGNACION MASIVA][RESUMEN_SLOTS] total_asignaciones=%s ocupaciones_temporales=%s",
            len(asignaciones),
            ocupaciones_temporales,
        )

        if not asignaciones:
            _logger.error("🔴 [ASIGNACION MASIVA] No se pudo preparar ninguna asignación.")
            raise UserError(_("No se pudo preparar ninguna asignación."))

        # ============================================================
        # 3. ESCRIBIR TICKETS UNO POR UNO
        # ============================================================
        tickets_escritos = self.env['ticket.alquiler']

        for index, item in enumerate(asignaciones, start=1):
            ticket = item['ticket']

            valores_ticket = {
                'responsable': tecnico.id,
                'agenda': self._datetime_local_naive_to_utc_masivo(item['agenda']),
                'asistencia_id': asistencia_directa,
                'tipo_servicio_id': item['tipo_servicio_id'],
                'duracion_programada_horas': item['duracion_horas'],
                'estado': 'proceso',
            }

            _logger.warning(
                "🟣 [ASIGNACION MASIVA][WRITE][%s][ANTES] ticket=%s id=%s vals=%s",
                index,
                ticket.name,
                ticket.id,
                valores_ticket,
            )

            try:
                if permite_asignaciones_multiples:
                    ticket.with_context(skip_planificador_validation=True).write(valores_ticket)
                else:
                    ticket.write(valores_ticket)

                tickets_escritos |= ticket

                _logger.warning(
                    "🟢 [ASIGNACION MASIVA][WRITE][%s][OK] ticket=%s nueva_agenda=%s responsable=%s estado=%s",
                    index,
                    ticket.name,
                    ticket.agenda,
                    ticket.responsable.name if ticket.responsable else False,
                    ticket.estado,
                )

            except Exception as e:
                _logger.error(
                    "🔴 [ASIGNACION MASIVA][WRITE][%s][ERROR] ticket=%s id=%s vals=%s error=%s",
                    index,
                    ticket.name,
                    ticket.id,
                    valores_ticket,
                    str(e),
                    exc_info=True,
                )
                raise

            # Chatter individual
            try:
                tipo_label = dict(ticket._fields['tipo_servicio_id'].selection).get(
                    item['tipo_servicio_id'],
                    item['tipo_servicio_id']
                )

                mensaje = _(
                    "📅 <b>Agenda asignada automáticamente por asignación masiva</b><br/>"
                    "👨‍🔧 <b>Técnico:</b> %s<br/>"
                    "🕒 <b>Horario:</b> %s - %s<br/>"
                    "🔧 <b>Tipo de servicio:</b> %s<br/>"
                    "⏱️ <b>Duración estimada:</b> %s hora(s)"
                ) % (
                    tecnico.name,
                    item['agenda'].strftime('%d/%m/%Y %H:%M'),
                    item['agenda_fin'].strftime('%H:%M'),
                    tipo_label,
                    item['duracion_horas'],
                )

                if item.get('observaciones'):
                    mensaje += _("<br/>📝 <b>Observaciones:</b> %s") % item['observaciones']

                ticket.message_post(
                    body=mensaje,
                    message_type='notification'
                )

                _logger.warning(
                    "🟢 [ASIGNACION MASIVA][CHATTER][%s][OK] ticket=%s",
                    index,
                    ticket.name,
                )

            except Exception as e:
                _logger.error(
                    "🔴 [ASIGNACION MASIVA][CHATTER][%s][ERROR] ticket=%s error=%s",
                    index,
                    ticket.name,
                    str(e),
                    exc_info=True,
                )
                # No detenemos el proceso solo por chatter.

        # ============================================================
        # 4. AGRUPAR TICKETS YA ESCRITOS
        # ============================================================
        grupos = {}

        _logger.warning(
            "🟣 [ASIGNACION MASIVA][AGRUPAR] tickets_escritos=%s",
            tickets_escritos.ids,
        )

        for ticket in tickets_escritos:
            key = (
                ticket.partner_id.id if ticket.partner_id else 0,
                ticket.responsable.id if ticket.responsable else 0,
            )

            if key not in grupos:
                grupos[key] = {
                    'cliente': ticket.partner_id,
                    'tecnico': ticket.responsable,
                    'tickets': self.env['ticket.alquiler'],
                }

            grupos[key]['tickets'] |= ticket

            _logger.warning(
                "🟣 [ASIGNACION MASIVA][AGRUPAR] ticket=%s key=%s cliente=%s tecnico=%s agenda=%s",
                ticket.name,
                key,
                ticket.partner_id.name if ticket.partner_id else False,
                ticket.responsable.name if ticket.responsable else False,
                ticket.agenda,
            )

        _logger.warning(
            "🟣 [ASIGNACION MASIVA][GRUPOS] total_grupos=%s keys=%s",
            len(grupos),
            list(grupos.keys()),
        )

        # ============================================================
        # 5. PROCESAR FLUJO CONSOLIDADO
        # Aquí puede entrar WhatsApp, correos, calendario, gerente, etc.
        # Si falla aquí, ya sabremos que los writes sí pasaron.
        # ============================================================
        for index, grupo_data in enumerate(grupos.values(), start=1):
            _logger.warning(
                "🟣 [ASIGNACION MASIVA][GRUPO][%s][ANTES] cliente=%s tecnico=%s tickets=%s",
                index,
                grupo_data['cliente'].name if grupo_data.get('cliente') else False,
                grupo_data['tecnico'].name if grupo_data.get('tecnico') else False,
                grupo_data['tickets'].ids,
            )

            try:
                self._procesar_grupo_tickets_consolidado(grupo_data, wizard_data)

                _logger.warning(
                    "🟢 [ASIGNACION MASIVA][GRUPO][%s][OK] tickets=%s",
                    index,
                    grupo_data['tickets'].ids,
                )

            except Exception as e:
                _logger.error(
                    "🔴 [ASIGNACION MASIVA][GRUPO][%s][ERROR] cliente=%s tecnico=%s tickets=%s error=%s",
                    index,
                    grupo_data['cliente'].name if grupo_data.get('cliente') else False,
                    grupo_data['tecnico'].name if grupo_data.get('tecnico') else False,
                    grupo_data['tickets'].ids,
                    str(e),
                    exc_info=True,
                )
                raise

        _logger.warning(
            "🟢 [ASIGNACION MASIVA][FIN] completado tecnico=%s tickets_escritos=%s total=%s",
            tecnico.name,
            tickets_escritos.ids,
            len(tickets_escritos),
        )

        return True
    
    def _procesar_grupo_tickets_consolidado(self, grupo_data, wizard_data):
        tickets = grupo_data['tickets']
        for ticket in tickets:
            try:
                ticket.crear_evento_calendario()
            except Exception as e:
                _logger.warning(f"Error creando evento para ticket {ticket.name}: {e}")
        if wizard_data.get('notificar_grupos') and wizard_data.get('grupo_seleccionado'):
            self._enviar_notificacion_grupo_consolidada(tickets, wizard_data)
        self._enviar_whatsapp_consolidado(tickets, grupo_data['cliente'], grupo_data['tecnico'])
        self._enviar_correos_consolidados(tickets, grupo_data['cliente'], grupo_data['tecnico'])
        tickets_directos = tickets.filtered(lambda t: t.asistencia_id == 'si')
        if tickets_directos:
            self._notificar_gerente_asistencia_directa_consolidada(tickets_directos)

    def _agrupar_tickets_por_tipo_servicio(self, tickets):
        agrupados = {}
        for ticket in tickets:
            tipo = ticket.tipo_servicio_id
            if tipo not in agrupados:
                agrupados[tipo] = []
            agrupados[tipo].append(ticket)
        return agrupados

    @api.model
    def _cron_notificar_tickets_pendientes(self):
        tickets_pendientes = self.search([
            ('estado', 'in', ['proceso', 'en_ruta', 'en_sitio', 'en_revision']),
            ('agenda', '<', fields.Datetime.now())
        ])
        if not self.env['alquiler']._mantenimiento_horario_abierto():
            tickets_pendientes = tickets_pendientes.filtered(lambda t: t.tipo_servicio_id != 'mantenimiento_preventivo')
        tecnicos_con_tickets = {}
        for ticket in tickets_pendientes:
            if not ticket.responsable:
                continue
            tech_id = ticket.responsable.id
            if tech_id not in tecnicos_con_tickets:
                tecnicos_con_tickets[tech_id] = {'tecnico': ticket.responsable, 'tickets': []}
            tecnicos_con_tickets[tech_id]['tickets'].append(ticket)
        for tech_data in tecnicos_con_tickets.values():
            self._enviar_notificacion_pendientes(tech_data['tecnico'], tech_data['tickets'])
        return True
    
    def action_crear_pedido_manual(self):
        self.ensure_one()

        if not self.product_alquiler:
            raise UserError(_("Debe seleccionar un equipo antes de crear el pedido manual."))

        if not self.responsable:
            raise UserError(_("Debe asignar un técnico antes de crear el pedido manual."))

        pedido = self.env['ticket.repuesto.pedido'].create({
            'ticket_id': self.id,
            'observaciones': _(
                "Pedido manual creado desde el ticket %s.\n"
                "Agregue las líneas manualmente y luego envíelo a Gerencia."
            ) % (self.name or ''),
        })

        self.message_post(body=_(
            "📦 <b>Pedido manual creado:</b> %s<br/>"
            "Estado: Borrador<br/>"
            "Técnico: %s<br/>"
            "Contómetro K: %s<br/>"
            "Contómetro Color: %s<br/>"
            "Agregue las líneas manualmente y luego envíelo a Gerencia."
        ) % (
            pedido.name,
            self.responsable.name or '—',
            self.contometrok_id or '—',
            self.contometroc_id or '—',
        ))

        return {
            'type': 'ir.actions.act_window',
            'name': _('Pedido Manual de Repuestos'),
            'res_model': 'ticket.repuesto.pedido',
            'res_id': pedido.id,
            'view_mode': 'form',
            'target': 'current',
            'context': {
                'default_ticket_id': self.id,
            },
        }


class ReportTicketAlquiler(models.AbstractModel):
    _name = 'report.sat.ticket_alquiler'
    _description = 'Reporte de Ticket de Alquiler'

 
    @api.model
    def _get_report_values(self, docids, data=None):
        docs = self.env['ticket.alquiler'].browse(docids)
 
        selection_labels = {}
        # subpartes_por_eval: { eval_id: [{'nombre': str, 'cantidad': float}] }
        subpartes_por_eval = {}
 
        for doc in docs:
            selection_labels[doc.id] = doc.get_selection_labels() if doc else {}
 
            # Construir índice de intervenciones por componente_code para este ticket
            intervencion_por_code = {}
            for intervencion in doc.ticket_intervencion_ids:
                if intervencion.detalle_ids:
                    intervencion_por_code[intervencion.componente_code] = intervencion
 
            # Para cada evaluación de componente con estado requiere_cambio
            for eval_comp in doc.ticket_componente_eval_ids:
                if not eval_comp.estado_id or eval_comp.estado_id.code != 'requiere_cambio':
                    subpartes_por_eval[eval_comp.id] = []
                    continue
 
                tipo = eval_comp.componente_tipo_id
                if not tipo:
                    subpartes_por_eval[eval_comp.id] = []
                    continue
 
                # Construir el mismo código dinámico que usa el wizard
                base_code = f"t{tipo.id}"
                color_code = False
                if getattr(tipo, 'is_color_sensitive', False):
                    if eval_comp.color_id and eval_comp.color_id.code:
                        color_code = eval_comp.color_id.code.lower()
                componente_code = f"{base_code}_{color_code}" if color_code else base_code
 
                intervencion = intervencion_por_code.get(componente_code)
                if intervencion:
                    subpartes_por_eval[eval_comp.id] = [
                        {
                            'nombre': d.subparte_id.name,
                            'cantidad': d.cantidad,
                            'observacion': d.observacion or '',
                        }
                        for d in intervencion.detalle_ids
                        if d.subparte_id
                    ]
                else:
                    subpartes_por_eval[eval_comp.id] = []
 
            # Accesorios con requiere_cambio
            for eval_acc in doc.ticket_accesorio_eval_ids:
                if not eval_acc.estado_id or eval_acc.estado_id.code != 'requiere_cambio':
                    subpartes_por_eval[eval_acc.id] = []
                    continue
 
                tipo = eval_acc.tipo_id
                if not tipo:
                    subpartes_por_eval[eval_acc.id] = []
                    continue
 
                componente_code = f"a{tipo.id}"
                intervencion = intervencion_por_code.get(componente_code)
                if intervencion:
                    subpartes_por_eval[eval_acc.id] = [
                        {
                            'nombre': d.subparte_id.name,
                            'cantidad': d.cantidad,
                            'observacion': d.observacion or '',
                        }
                        for d in intervencion.detalle_ids
                        if d.subparte_id
                    ]
                else:
                    subpartes_por_eval[eval_acc.id] = []
 
        return {
            'doc_ids': docids,
            'doc_model': 'ticket.alquiler',
            'docs': docs,
            'selection_labels': selection_labels,
            'subpartes_por_eval': subpartes_por_eval,
        }


class TicketAlquilerLine(models.Model):
    _name = 'ticket.alquiler.line'
    _description = 'Línea de Ticket de Alquiler'

    ticket_id = fields.Many2one('ticket.alquiler', string='Ticket', required=True)
    product_id = fields.Many2one('product.product', string='Producto', required=True)
    product_uom_qty = fields.Float(string='Cantidad', required=True, default=1.0)
    price_unit = fields.Float(string='Precio Unitario', required=True)
    price_subtotal = fields.Float(string='Subtotal', compute='_compute_price_subtotal', store=True)

    @api.depends('product_uom_qty', 'price_unit')
    def _compute_price_subtotal(self):
        for line in self:
            line.price_subtotal = line.product_uom_qty * line.price_unit

    def action_add_product_line(self):
        return self.env['ticket.alquiler'].browse(self.ticket_id.id).action_add_product_line()