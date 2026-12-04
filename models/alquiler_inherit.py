# -*- coding: utf-8 -*-

from odoo import models, fields, api, _
from datetime import timedelta
import logging
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class AlquilerMantenimientoPlanificador(models.Model):
    _inherit = 'alquiler'

    # ============================================================
    # CAMPOS DE PLANIFICACIÓN INTELIGENTE
    # ============================================================

    zona_mantenimiento_id = fields.Many2one(
        'mantenimiento.zona',
        string='Zona de mantenimiento',
        tracking=True,
        help='Zona operativa asignada para planificar mantenimientos.'
    )

    tecnico_mantenimiento_id = fields.Many2one(
        'res.users',
        string='Técnico de mantenimiento',
        tracking=True,
        domain=[('share', '=', False)],
        help='Técnico asignado o preferido para el mantenimiento de esta máquina.'
    )

    fecha_programada_mantenimiento = fields.Date(
        string='Fecha programada de mantenimiento',
        tracking=True,
        help='Fecha real asignada por el planificador. Puede ser diferente a la fecha recurrente ideal.'
    )

    hora_programada_mantenimiento = fields.Float(
        string='Hora programada',
        tracking=True,
        help='Hora real asignada por el planificador. Ejemplo: 14.0 = 2:00 pm.'
    )

    duracion_mantenimiento_horas = fields.Float(
        string='Duración estimada mantenimiento',
        default=2.0,
        tracking=True,
        help='Duración estimada del mantenimiento preventivo.'
    )

    cantidad_tecnicos_mantenimiento = fields.Integer(
        string='Técnicos requeridos',
        default=1,
        tracking=True,
        help='Cantidad de técnicos requeridos para este mantenimiento.'
    )

    ignorar_zona_mantenimiento = fields.Boolean(
        string='Ignorar zona al asignar',
        default=False,
        tracking=True,
        help='Permite asignar cualquier técnico disponible sin filtrar por zona.'
    )

    planificador_linea_ids = fields.One2many(
        'mantenimiento.planificador.linea',
        'equipo_id',
        string='Líneas de planificación',
        readonly=True
    )

    planificador_linea_count = fields.Integer(
        string='Planificaciones',
        compute='_compute_planificador_linea_count',
        store=True
    )

    ultima_linea_planificador_id = fields.Many2one(
        'mantenimiento.planificador.linea',
        string='Última planificación',
        help='Última línea no cancelada del cliente y ciclo vigente. El historial se conserva en Planificaciones.',
        compute='_compute_ultima_linea_planificador',
        store=True
    )

    estado_planificacion_mantenimiento = fields.Selection([
        ('sin_planificar', 'Sin planificar'),
        ('pendiente', 'Pendiente'),
        ('confirmado', 'Confirmado sin asignar'),
        ('programado', 'Programado'),
        ('sin_cupo', 'Sin cupo'),
        ('reasignar', 'Requiere reasignación'),
        ('ticket_creado', 'Ticket creado'),
    ], string='Estado planificación',
        compute='_compute_estado_planificacion_mantenimiento',
        store=True
    )

    dias_disponibles_mantenimiento = fields.Html(
        string='Disponibilidad sugerida',
        compute='_compute_dias_disponibles_mantenimiento',
        sanitize=False
    )

    # ============================================================
    # COMPUTES
    # ============================================================

    @api.depends('planificador_linea_ids')
    def _compute_planificador_linea_count(self):
        for rec in self:
            rec.planificador_linea_count = len(rec.planificador_linea_ids)

    @api.depends(
        'fecha_recurrente', 'cliente_id',
        'planificador_linea_ids', 'planificador_linea_ids.create_date',
        'planificador_linea_ids.fecha_ideal', 'planificador_linea_ids.cliente_id',
        'planificador_linea_ids.estado', 'planificador_linea_ids.planificador_id.estado',
    )
    def _compute_ultima_linea_planificador(self):
        for rec in self:
            lineas = rec.planificador_linea_ids.filtered(lambda l:
                rec.fecha_recurrente and rec.cliente_id
                and l.fecha_ideal == rec.fecha_recurrente
                and l.cliente_id == rec.cliente_id
                and l.estado != 'cancelado'
                and l.planificador_id.estado != 'cancelado')
            linea = lineas.sorted(
                lambda l: l.create_date or fields.Datetime.now(),
                reverse=True
            )[:1]
            rec.ultima_linea_planificador_id = linea.id if linea else False

    @api.depends(
        'ultima_linea_planificador_id',
        'ultima_linea_planificador_id.estado'
    )
    def _compute_estado_planificacion_mantenimiento(self):
        for rec in self:
            if rec.ultima_linea_planificador_id:
                rec.estado_planificacion_mantenimiento = rec.ultima_linea_planificador_id.estado
            else:
                rec.estado_planificacion_mantenimiento = 'sin_planificar'

    @api.depends(
        'fecha_recurrente',
        'zona_mantenimiento_id',
        'duracion_mantenimiento_horas',
        'cantidad_tecnicos_mantenimiento',
        'ignorar_zona_mantenimiento', 'cliente_id', 'distrito',
        'ultima_linea_planificador_id', 'ultima_linea_planificador_id.planificador_id.estado',
    )
    def _compute_dias_disponibles_mantenimiento(self):
        for rec in self:
            if not rec.fecha_recurrente:
                rec.dias_disponibles_mantenimiento = """
                    <div style="color:#6b7280;">
                        No hay fecha recurrente calculada.
                    </div>
                """
                continue

            # Utilizar la planificación del ciclo o una compatible con su zona.
            plan = rec._buscar_planificador_ciclo_activo()

            if not plan:
                rec.dias_disponibles_mantenimiento = """
                    <div style="color:#92400e;background:#fef3c7;
                                border:1px solid #fde68a;border-radius:10px;
                                padding:10px;">
                        No existe un planificador activo para esta fecha.
                    </div>
                """
                continue

            zona, _clave = self.env['mantenimiento.zona']._resolver_ubicacion_equipo(rec)
            # Una preferencia explícita se conserva para sugerir horarios si no
            # contradice las zonas incluidas en el plan.
            if not zona and rec.zona_mantenimiento_id and (
                    not plan.zona_ids or rec.zona_mantenimiento_id in plan.zona_ids):
                zona = rec.zona_mantenimiento_id
            if not zona and not rec.ignorar_zona_mantenimiento:
                rec.dias_disponibles_mantenimiento = """
                    <div style="color:#92400e;">No se identificó una zona operativa.
                    Revise el distrito o habilite Ignorar zona.</div>"""
                continue

            sugerencias = []
            fecha_base = rec.fecha_recurrente

            for offset in range(0, 10):
                fecha = fecha_base + fields.Date.to_date('1970-01-01').__class__.resolution * 0
                fecha = fecha_base
                break

            # Búsqueda simple de próximos 10 días usando helper del planificador
            fecha_actual = fecha_base
            encontrados = 0
            intentos = 0

            while encontrados < 5 and intentos < 15:
                slot = plan._buscar_horario_disponible(
                    fecha=fecha_actual,
                    zona=zona,
                    cantidad_tecnicos=rec.cantidad_tecnicos_mantenimiento or 1,
                    duracion_horas=rec.duracion_mantenimiento_horas or 2.0,
                    hora_preferida=False,
                    ignorar_zona=rec.ignorar_zona_mantenimiento,
                )

                if slot:
                    tecnicos = ', '.join([
                        item['tecnico'].name for item in slot.get('tecnicos', [])
                    ])
                    sugerencias.append("""
                        <div style="background:#f0fdf4;border:1px solid #bbf7d0;
                                    border-radius:10px;padding:10px;margin-bottom:8px;">
                            <strong>%s</strong><br/>
                            <span>Horario: %.2f - %.2f</span><br/>
                            <span>Técnicos: %s</span>
                        </div>
                    """ % (
                        fecha_actual.strftime('%d/%m/%Y'),
                        slot.get('hora_inicio'),
                        slot.get('hora_fin'),
                        tecnicos or 'Sin técnico',
                    ))
                    encontrados += 1

                fecha_actual = fecha_actual + timedelta(days=1)
                intentos += 1

            if sugerencias:
                rec.dias_disponibles_mantenimiento = ''.join(sugerencias)
            else:
                rec.dias_disponibles_mantenimiento = """
                    <div style="color:#991b1b;background:#fef2f2;
                                border:1px solid #fecaca;border-radius:10px;
                                padding:10px;">
                        No se encontraron cupos disponibles próximos.
                    </div>
                """

    # ============================================================
    # ONCHANGE
    # ============================================================

    @api.onchange('distrito')
    def _onchange_distrito_detectar_zona(self):
        for rec in self:
            if not rec.distrito:
                continue

            zona = rec._buscar_zona_por_distrito_local(rec.distrito)
            if zona:
                rec.zona_mantenimiento_id = zona.id

    @api.onchange('zona_mantenimiento_id')
    def _onchange_zona_mantenimiento_id(self):
        for rec in self:
            if rec.zona_mantenimiento_id and rec.zona_mantenimiento_id.tecnico_ids:
                if not rec.tecnico_mantenimiento_id:
                    rec.tecnico_mantenimiento_id = rec.zona_mantenimiento_id.tecnico_ids[0].id

    # ============================================================
    # HELPERS
    # ============================================================

    def _buscar_zona_por_distrito_local(self, distrito):
        if not distrito:
            return False

        distrito = distrito.strip()
        ZonaDistrito = self.env['mantenimiento.zona.distrito']

        exacto = ZonaDistrito.search([
            ('name', '=ilike', distrito),
            ('active', '=', True),
            ('zona_id.active', '=', True),
        ], limit=1)

        if exacto:
            return exacto.zona_id

        candidatos = ZonaDistrito.search([
            ('active', '=', True),
            ('zona_id.active', '=', True),
            ('alias', '!=', False),
        ])

        distrito_lower = distrito.lower()

        for item in candidatos:
            alias_list = [
                a.strip().lower()
                for a in (item.alias or '').split(',')
                if a.strip()
            ]

            if distrito_lower in alias_list:
                return item.zona_id

        return False

    def _buscar_planificador_ciclo_activo(self):
        """No seleccionar un plan de otra zona solo por coincidencia de fecha."""
        self.ensure_one()
        Planificador = self.env['mantenimiento.planificador']
        if not self.fecha_recurrente:
            return Planificador.browse()
        linea = self.ultima_linea_planificador_id
        if linea and linea.planificador_id.estado in ('borrador', 'generado', 'en_proceso'):
            return linea.planificador_id
        zona, _clave = self.env['mantenimiento.zona']._resolver_ubicacion_equipo(self)
        planes = Planificador.search([
            ('fecha_inicio', '<=', self.fecha_recurrente),
            ('fecha_fin', '>=', self.fecha_recurrente),
            ('estado', 'in', ['borrador', 'generado', 'en_proceso']),
        ], order='fecha_inicio desc, id desc')
        compatibles = planes.filtered(lambda p: not p.zona_ids or (zona and zona in p.zona_ids))
        # Preferir planes específicos de la zona; conservar el orden original
        # entre planes igualmente compatibles.
        return compatibles.filtered('zona_ids')[:1] or compatibles[:1]

    def _preparar_valores_linea_planificador(self, planificador):
        self.ensure_one()

        zona, _clave = self.env['mantenimiento.zona']._resolver_ubicacion_equipo(self)
        if planificador.zona_ids and (not zona or zona not in planificador.zona_ids):
            raise UserError(_('La máquina no corresponde a las zonas incluidas en la planificación.'))
        confirmada = self.estado_programacion == 'confirmado'
        ticket = self._ticket_ciclo_mantenimiento()
        estado = 'confirmado' if confirmada else 'pendiente'
        nota = False
        if self.estado_programacion == 'reprogramado':
            estado = 'reasignar'
            nota = _('Pendiente de coordinar una nueva fecha con el cliente.')
        elif self.fecha_recurrente < self._mantenimiento_ahora_local().date():
            estado = 'reasignar'
            nota = _('Ciclo vencido: coordinar una nueva fecha sin modificar el ciclo contractual.')
        elif not self.env['whatsapp.calendar.event'].sudo().get_working_intervals(self.fecha_recurrente).get('intervalos'):
            estado = 'reasignar'
            nota = _('Fecha contractual no laborable: coordinar fecha de atención con el cliente.')
        if ticket and ticket.estado != 'nuevo':
            estado = 'ticket_creado'
        return {
            'planificador_id': planificador.id,
            'equipo_id': self.id,
            'cliente_id': self.cliente_id.id if self.cliente_id else False,
            'distrito': self.distrito,
            'zona_id': zona.id if zona else False,
            'fecha_ideal': self.fecha_recurrente,
            'fecha_confirmada': self.fecha_recurrente if confirmada else False,
            'estado': estado,
            'nota': nota,
            'ticket_id': ticket.id if ticket else False,
            'cantidad_tecnicos': self.cantidad_tecnicos_mantenimiento or 1,
            'duracion_horas': self.duracion_mantenimiento_horas or 2.0,
            'ignorar_zona': self.ignorar_zona_mantenimiento,
        }

    def _sincronizar_asignacion_mantenimiento_ticket(self, ticket, cambio_asignacion=True):
        """Delegar en la extensión original del ticket, sin duplicar su write."""
        self.ensure_one()
        ticket.ensure_one()
        if ticket.product_alquiler != self:
            raise UserError(_('El ticket no pertenece a esta máquina.'))
        ticket._sync_linea_planificador_desde_ticket(cambio_asignacion=cambio_asignacion)
        return True

    # ============================================================
    # ACCIONES
    # ============================================================

    def action_detectar_zona_mantenimiento(self):
        for rec in self:
            if not rec.distrito:
                raise UserError(
                    _("La máquina %s no tiene distrito definido.")
                    % (rec.serie or rec.display_name)
                )

            zona = rec._buscar_zona_por_distrito_local(rec.distrito)

            if not zona:
                raise UserError(
                    _("No se encontró zona configurada para el distrito '%s'.")
                    % rec.distrito
                )

            rec.write({
                'zona_mantenimiento_id': zona.id,
            })

            rec.message_post(
                body=_(
                    "📍 Zona de mantenimiento detectada automáticamente: %s"
                ) % zona.name,
                message_type='notification'
            )

        return True

    def action_crear_linea_planificador_activo(self):
        Planificador = self.env['mantenimiento.planificador']
        Planificador._bloquear_planificacion_mantenimiento(esperar=True)

        for rec in self.sorted('id'):
            self.env.cr.execute('SELECT id FROM alquiler WHERE id=%s FOR UPDATE', (rec.id,))
            rec.invalidate_recordset()
            rec._validar_equipo_mantenimiento()
            if not rec.fecha_recurrente:
                raise UserError(
                    _("La máquina %s no tiene fecha recurrente calculada.")
                    % (rec.serie or rec.display_name)
                )

            existente = rec._lineas_ciclo_mantenimiento()
            if len(existente) > 1:
                raise UserError(_('Hay más de una línea activa para el mismo ciclo.'))
            if existente:
                if existente.planificador_id.estado == 'finalizado':
                    raise UserError(_('La línea del ciclo pertenece a una planificación cerrada. Revise el registro existente.'))
                linea = existente
            else:
                plan = rec._buscar_planificador_ciclo_activo()
                if not plan:
                    raise UserError(
                        _("No existe un planificador activo compatible con la fecha %s y la zona de la máquina.")
                        % rec.fecha_recurrente.strftime('%d/%m/%Y')
                    )
                # Reutilizar las reglas centrales de incorporación: fechas,
                # zona, ciclo, cliente y comprobación de duplicados.
                plan._incorporar_equipos_mantenimiento(rec)
                linea = rec._lineas_ciclo_mantenimiento()
                if len(linea) != 1:
                    raise UserError(_('No se pudo incorporar la máquina de forma inequívoca al ciclo. Revise la planificación.'))

            if rec.estado_programacion == 'confirmado':
                ticket = rec._asegurar_ticket_ciclo_mantenimiento()
                if ticket.estado != 'finalizado' and ticket.responsable and ticket.agenda and ticket.estado != 'nuevo':
                    rec._sincronizar_asignacion_mantenimiento_ticket(ticket)

            return {
                'type': 'ir.actions.act_window',
                'name': _('Línea de planificación'),
                'res_model': 'mantenimiento.planificador.linea',
                'res_id': linea.id,
                'view_mode': 'form',
                'target': 'current',
            }

        return True

    def action_auto_programar_mantenimiento(self):
        for rec in self:
            action = rec.action_crear_linea_planificador_activo()

            if isinstance(action, dict) and action.get('res_id'):
                linea = self.env['mantenimiento.planificador.linea'].browse(action['res_id'])
                linea.action_buscar_y_asignar_slot()
                return {
                    'type': 'ir.actions.act_window',
                    'name': _('Mantenimiento programado'),
                    'res_model': 'mantenimiento.planificador.linea',
                    'res_id': linea.id,
                    'view_mode': 'form',
                    'target': 'current',
                }

        return True

    def action_ver_planificaciones_mantenimiento(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Planificaciones de mantenimiento'),
            'res_model': 'mantenimiento.planificador.linea',
            'view_mode': 'list,form,calendar',
            'domain': [('equipo_id', '=', self.id)],
            'context': {
                'default_equipo_id': self.id,
                'default_cliente_id': self.cliente_id.id if self.cliente_id else False,
                'default_distrito': self.distrito,
                'default_zona_id': self.zona_mantenimiento_id.id if self.zona_mantenimiento_id else False,
            }
        }

