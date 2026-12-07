# -*- coding: utf-8 -*-
"""Persistencia de OpenWA integrada en SAT, para Odoo 19.
Importar exclusivamente desde sat/models/__init__.py.
El controlador usa estos modelos con sudo después de validar identidad y permisos.
"""
from datetime import timedelta
from odoo import api, fields, models, _
from odoo.exceptions import AccessError

# Modelos técnicos de persistencia de OpenWA
class OpenWAChat(models.Model):
    _name = 'sat.openwa.chat'
    _description = 'Conversación OpenWA'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'last_activity desc, id desc'
    _rec_name = 'address'

    session_key = fields.Char(required=True, index=True, readonly=True)
    address = fields.Char(required=True, index=True, readonly=True)
    phone = fields.Char(index=True, readonly=True)
    lid = fields.Char(index=True, readonly=True)
    partner_id = fields.Many2one('res.partner', readonly=True, index=True, ondelete='set null')
    anonymous_human = fields.Boolean(readonly=True, default=False)
    human_active = fields.Boolean(compute='_compute_human_active')
    last_activity = fields.Datetime(readonly=True, index=True)
    reason = fields.Char(readonly=True, tracking=True)
    revision = fields.Integer(default=0, readonly=True)

    @api.depends('anonymous_human', 'partner_id.whatsapp_human_mode')
    def _compute_human_active(self):
        for rec in self:
            rec.human_active = bool(rec.anonymous_human or rec.partner_id.whatsapp_human_mode)

    @api.model
    def _gateway_lock(self):
        # Misma llave que la identificación estricta existente. Mantener orden.
        self.env.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', (193576, 19001))

    @api.model
    def _minutes(self):
        value = self.env['ir.config_parameter'].sudo().get_param('sat.whatsapp_human_auto_release_minutes', '60')
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 60

    def action_release(self):
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_('No autorizado para liberar atención humana.'))
        self.check_access('read') if hasattr(self, 'check_access') else self.check_access_rights('read')
        self._gateway_lock()
        for rec in self.sudo():
            rec.invalidate_recordset()
            if rec.partner_id:
                rec.partner_id.action_whatsapp_release_human_mode()
            rec.write({'anonymous_human': False, 'reason': 'Liberación manual', 'revision': rec.revision + 1})
        return True

    @api.model
    def cron_release_anonymous(self):
        if not self.env.su and not self.env.user.has_group('base.group_system'):
            raise AccessError(_('No autorizado para ejecutar la liberación automática.'))
        minutes = self._minutes()
        if not minutes:
            return True
        self._gateway_lock()
        cutoff = fields.Datetime.now() - timedelta(minutes=minutes)
        for chat in self.sudo().search([('anonymous_human', '=', True), ('last_activity', '<=', cutoff)]):
            chat.write({'anonymous_human': False, 'reason': 'Liberación automática por inactividad', 'revision': chat.revision + 1})
        return True


class OpenWAEvent(models.Model):
    _name = 'sat.openwa.event'
    _description = 'Control de eventos y envíos OpenWA'
    _order = 'id desc'

    session_key = fields.Char(required=True, index=True)
    message_key = fields.Char(required=True, index=True)
    direction = fields.Selection([('in', 'Entrante'), ('out', 'Saliente')], required=True, index=True)
    chat_id = fields.Many2one('sat.openwa.chat', required=True, index=True, ondelete='cascade')
    address = fields.Char(required=True)
    token = fields.Char(required=True, index=True, copy=False, groups='base.group_system')
    revision = fields.Integer()
    status = fields.Selection([(x, x) for x in ('processing', 'ready', 'reserved', 'sent', 'ignored', 'waiting', 'failed')], required=True, default='processing', index=True)
    message = fields.Text()
    message_type = fields.Char()
    response = fields.Text()
    ack_human = fields.Boolean()
    reserve_at = fields.Datetime(index=True)
    outbound_key = fields.Char(index=True)
    identity_status = fields.Char()

    # Memoria conversacional independiente de whatsapp.session. Los snapshots
    # se escriben exclusivamente desde el gateway, tras verificar identidad.
    # Los eventos anteriores a esta actualización no se exponen a Gemini por
    # defecto: podrían contener datos de registro o conexión remota.
    context_partner_id = fields.Many2one('res.partner', index=True, readonly=True,
                                         ondelete='set null', copy=False)
    context_company_id = fields.Many2one('res.partner', index=True, readonly=True,
                                         ondelete='set null', copy=False)
    flow_before = fields.Char(readonly=True, copy=False)
    step_before = fields.Char(readonly=True, copy=False)
    flow_after = fields.Char(readonly=True, copy=False)
    step_after = fields.Char(readonly=True, copy=False)
    ai_intent = fields.Char(readonly=True, copy=False)
    media_summary = fields.Text(readonly=True, copy=False, groups='base.group_system')
    history_safe = fields.Boolean(default=False, readonly=True, copy=False,
                                  groups='base.group_system')

    @api.model
    def _agent_history(self, chat, partner, company, before_id, limit=16):
        """Historial confirmado, limitado al chat y a la empresa vigente.

        El gateway debe comprobar nuevamente que la empresa está autorizada
        y marcar history_safe solo después de excluir secretos y registro.
        No devolver tokens, payloads originales, adjuntos ni IDs internos.
        Un estado sent confirma el registro del ID de salida, no su lectura.
        """
        if not self.env.su:
            raise AccessError(_('Historial reservado al gateway autorizado.'))
        if (not chat or not partner or not company or not before_id
                or chat.partner_id != partner
                or partner.whatsapp_active_company_id != company):
            return []
        limit = max(1, min(int(limit), 24))
        records = self.search([
            ('chat_id', '=', chat.id),
            ('session_key', '=', chat.session_key),
            ('direction', '=', 'in'),
            ('id', '<', before_id),
            ('status', '=', 'sent'),
            ('outbound_key', '!=', False),
            ('identity_status', '=', 'registered'),
            ('context_partner_id', '=', partner.id),
            ('context_company_id', '=', company.id),
            ('history_safe', '=', True),
        ], order='id desc', limit=limit)
        history = []
        for event in reversed(records):
            if (event.flow_before in ('registration', 'remote')
                    or event.flow_after in ('registration', 'remote')
                    or event.ai_intent == 'remote_service'):
                continue
            history.append({
                'message': (event.message or '')[:2000],
                'messageType': event.message_type or 'text',
                'mediaSummary': (event.media_summary or '')[:650],
                'response': (event.response or '')[:12000],
                'intent': event.ai_intent or '',
                'flowBefore': event.flow_before or 'none',
                'stepBefore': event.step_before or 'idle',
                'flowAfter': event.flow_after or 'none',
                'stepAfter': event.step_after or 'idle',
            })
        return history

    # Odoo 19 usa Constraint; conservar compatibilidad con Odoo 18.
    if hasattr(models, 'Constraint'):
        _event_unique = models.Constraint('UNIQUE(session_key, direction, message_key)', 'Evento duplicado.')
        _event_token_unique = models.Constraint('UNIQUE(token)', 'Token duplicado.')
    else:
        _sql_constraints = [
            ('event_unique', 'unique(session_key, direction, message_key)', 'Evento duplicado.'),
            ('event_token_unique', 'unique(token)', 'Token duplicado.'),
        ]

    @api.model
    def cron_cleanup(self):
        if not self.env.su and not self.env.user.has_group('base.group_system'):
            raise AccessError(_('No autorizado para depurar eventos OpenWA.'))
        # Conservar eventos no resueltos y la ventana de deduplicación.
        self.env['sat.openwa.chat']._gateway_lock()
        cutoff = fields.Datetime.now() - timedelta(days=90)
        self.sudo().search([
            ('write_date', '<', cutoff),
            ('status', 'in', ['sent', 'ignored', 'failed']),
        ], order='id asc', limit=2000).unlink()
        return True


class TonerSubmission(models.Model):
    _inherit = 'toner.counter.submission'

    openwa_customer_id = fields.Many2one('res.partner', string='Cliente al registrar por OpenWA', readonly=True, copy=False, index=True)

    @api.model_create_multi
    def create(self, vals_list):
        # Snapshot histórico: equipment_id.cliente_id puede cambiar cuando se realquila.
        vals_list = [dict(vals) for vals in vals_list]
        verified = self.env.su and self.env.context.get('sat_openwa_verified_partner')
        customer_id = self.env.context.get('sat_openwa_customer_id')
        for vals in vals_list:
            vals.pop('openwa_customer_id', None)
            if verified and customer_id:
                equipment = self.env['alquiler'].browse(vals.get('equipment_id') or []).exists()
                if not equipment or equipment.cliente_id.id != customer_id or equipment.estado_alquiler_id != 'alquilada':
                    raise AccessError(_('El equipo no pertenece al cliente autorizado de OpenWA.'))
                vals['openwa_customer_id'] = customer_id
        return super().create(vals_list)

    def write(self, vals):
        if 'openwa_customer_id' in vals:
            raise AccessError(_('El cliente histórico de OpenWA no se puede modificar.'))
        return super().write(vals)

    def send_whatsapp_received(self):
        # Evitar el doble acuse: el gateway registra y responde por OpenWA.
        if self.env.su and self.env.context.get('sat_openwa_verified_partner') and self.env.context.get('sat_openwa_customer_id'):
            customer_id = self.env.context['sat_openwa_customer_id']
            remaining = self.filtered(lambda rec: rec.openwa_customer_id.id != customer_id)
            if not remaining:
                return False
            return super(TonerSubmission, remaining).send_whatsapp_received()
        return super().send_whatsapp_received()


