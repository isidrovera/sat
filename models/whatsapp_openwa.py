# -*- coding: utf-8 -*-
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
    token = fields.Char(required=True, index=True)
    revision = fields.Integer()
    status = fields.Selection([(x, x) for x in ('processing', 'ready', 'reserved', 'sent', 'ignored', 'waiting', 'failed')], required=True, default='processing', index=True)
    message = fields.Text()
    message_type = fields.Char()
    response = fields.Text()
    ack_human = fields.Boolean()
    reserve_at = fields.Datetime(index=True)
    outbound_key = fields.Char(index=True)
    identity_status = fields.Char()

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
        # Mantener la ventana de deduplicación durante 90 días. No borrar envíos pendientes recientes.
        cutoff = fields.Datetime.now() - timedelta(days=90)
        self.sudo().search([('create_date', '<', cutoff)], limit=2000).unlink()
        return True


class TonerSubmission(models.Model):
    _inherit = 'toner.counter.submission'

    openwa_customer_id = fields.Many2one('res.partner', string='Cliente al registrar por OpenWA', readonly=True, copy=False, index=True)

    @api.model_create_multi
    def create(self, vals_list):
        # Snapshot histórico: equipment_id.cliente_id puede cambiar cuando se realquila.
        for vals in vals_list:
            vals.pop('openwa_customer_id', None)
            if self.env.su and self.env.context.get('sat_openwa_verified_partner') and self.env.context.get('sat_openwa_customer_id'):
                vals['openwa_customer_id'] = self.env.context['sat_openwa_customer_id']
        return super().create(vals_list)

    def write(self, vals):
        if 'openwa_customer_id' in vals:
            raise AccessError(_('El cliente histórico de OpenWA no se puede modificar.'))
        return super().write(vals)

    def send_whatsapp_received(self):
        # Evitar el doble acuse: el gateway registra y responde por OpenWA.
        if self.env.su and self.env.context.get('sat_openwa_verified_partner') and self.env.context.get('sat_openwa_customer_id'):
            return False
        return super().send_whatsapp_received()


