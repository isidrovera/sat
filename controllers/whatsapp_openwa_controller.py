# -*- coding: utf-8 -*-
"""Integración OpenWA dentro de SAT (sin módulo adicional).

Importar desde sat/controllers/__init__.py y actualizar sat.
Incluye los modelos técnicos necesarios; no instalar simultáneamente sat_openwa_ai.
Los modelos se registran durante la importación de SAT.
Configurar ACL administrativas y crons desde Odoo según las instrucciones.
"""
import logging
import base64
import binascii
import re
import secrets
import time
from datetime import timedelta
from odoo import api, fields, http, models, _
from odoo.exceptions import AccessError
from odoo.http import request
from .whatsapp_api_controller import WhatsAppPartnerApiController

_logger = logging.getLogger(__name__)
ROUTE = '/sat/ai/openwa/dispatch'
SESSION_DEFAULT = '6091d625-0a8b-4250-890b-3622df730976'
INTENTS = {'chat', 'human', 'toner', 'onsite_service', 'remote_service', 'equipment', 'counters', 'status', 'business_hours', 'billing', 'sales', 'cancel'}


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


# Controlador integral
class OpenWAGateway(WhatsAppPartnerApiController):
    def _gateway_context(self):
        return request.httprequest.path == ROUTE and request.env.context.get('sat_openwa_verified_partner')

    def _find_partner_by_identifiers(self, identifiers):
        verified = self._gateway_context()
        if verified:
            return request.env['res.partner'].sudo().browse(verified).exists()
        return super()._find_partner_by_identifiers(identifiers)

    def _update_partner_identifiers(self, partner, identifiers):
        if self._gateway_context():
            return  # Ya se sincronizó con identificación estricta, no con el fallback anterior.
        return super()._update_partner_identifiers(partner, identifiers)

    def _emit_bot_reply(self, *args, **kwargs):
        if self._gateway_context():
            kwargs['create_outbox'] = False  # Un único emisor: n8n, nunca el outbox anterior.
        return super()._emit_bot_reply(*args, **kwargs)

    def _allowed_machines(self, partner):
        companies = self._ai_authorized_companies(partner)
        return request.env['alquiler'].sudo().search([('cliente_id', 'in', companies.ids), ('estado_alquiler_id', '=', 'alquilada')])

    def _machine_allowed(self, partner, machine):
        return bool(machine and machine.estado_alquiler_id == 'alquilada' and machine.cliente_id in self._ai_authorized_companies(partner) and machine.cliente_id == partner.whatsapp_active_company_id)

    def _get_partner_machines(self, partner, limit=20):
        if not self._gateway_context():
            return super()._get_partner_machines(partner, limit=limit)
        # Devuelve el tipo de recordset que usan los flujos SAT existentes.
        company = partner.whatsapp_active_company_id
        if not company or company not in self._ai_authorized_companies(partner):
            return request.env['alquiler'].sudo().browse()
        return request.env['alquiler'].sudo().search([('cliente_id', '=', company.id), ('estado_alquiler_id', '=', 'alquilada')], order='id asc', limit=limit)

    def _toner_guard(self, partner, context):
        machine = self._get_context_machine(context)
        if not self._machine_allowed(partner, machine):
            return 'El equipo seleccionado ya no está autorizado. Solicita atención para revisar el registro.'
        if not partner.whatsapp_can_create_ticket_effective:
            return 'Tu contacto no tiene permiso para registrar solicitudes.'
        colors = context.get('toner_colors') or []
        if isinstance(colors, str):
            colors = [colors]
        if machine.tipo_maquina_id != 'color':
            colors = ['black']
        if not colors or set(colors) - {'black', 'cyan', 'magenta', 'yellow'}:
            return 'Necesitamos verificar los colores solicitados.'
        # Serializar solicitudes WhatsApp por equipo, incluso desde distintos contactos.
        request.env.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', (193577, machine.id))
        Toner = request.env['toner.counter.submission'].sudo()
        stock = Toner._get_stock_replenishment_context(machine, colors)
        if any(stock.get(c, {}).get('stock_known') is not True for c in colors):
            return 'No tenemos un saldo de tóner confirmado para ese equipo. No se registró una reposición. El equipo de atención debe verificar el stock.'
        if any(int(stock[c].get('stock_reserve') or 0) > 0 for c in colors):
            return 'Todavía existe tóner de respaldo registrado para uno o más colores solicitados. No se creó una reposición; utiliza primero el stock disponible o solicita una revisión de tu caso.'
        result = Toner.validate_web_toner_request(machine.id, {c: c in colors for c in ('black','cyan','magenta','yellow')}, current_counters={'bn': int(context.get('counter_bn') or 0), 'color': int(context.get('counter_color') or 0)})
        if not result.get('can_create'):
            return str(result.get('message') or 'La solicitud no supera las validaciones de Odoo.')[:1200]
        return None

    def _create_toner_request(self, partner, session, context):
        if self._gateway_context():
            error = self._toner_guard(partner, context)
            if error:
                return False, error
        if self._gateway_context():
            request.update_context(sat_openwa_customer_id=partner.whatsapp_active_company_id.id)
            rec, error = super()._create_toner_request(partner, session, context)
            if rec:
                request.update_context(sat_openwa_created_toner=rec.id)
            return rec, error
        return super()._create_toner_request(partner, session, context)

    def _create_media_from_payload(self, session=False, partner=False, message=False, payload=False):
        media = super()._create_media_from_payload(session=session, partner=partner, message=message, payload=payload)
        if self._gateway_context() and media and request.env.context.get('sat_openwa_photo_data'):
            if not media.attachment_id:
                attachment = request.env['ir.attachment'].sudo().create({'name':'Evidencia WhatsApp', 'type':'binary', 'datas':request.env.context['sat_openwa_photo_data'], 'mimetype':request.env.context['sat_openwa_photo_mime'], 'res_model':'whatsapp.media', 'res_id':media.id})
                media.write({'attachment_id':attachment.id})
        return media

    def _create_service_ticket(self, partner, session, context, payload=False):
        if self._gateway_context() and (not partner.whatsapp_can_create_ticket_effective or not self._machine_allowed(partner, self._get_context_machine(context))):
            return False, 'Equipo o permiso no autorizado.'
        return super()._create_service_ticket(partner, session, context, payload=payload)

    def _event(self, payload, direction):
        return request.env['sat.openwa.event'].sudo().search([('session_key','=',payload['sessionId']), ('direction','=',direction), ('message_key','=',payload['messageId'])], limit=1)

    def _new_event(self, payload, chat, direction, **extra):
        return request.env['sat.openwa.event'].sudo().create(dict(session_key=payload['sessionId'], message_key=payload['messageId'], direction=direction, chat_id=chat.id, address=payload['chatId'], token=secrets.token_urlsafe(32), revision=chat.revision, **extra))

    def _identity(self, payload):
        jid, lid = self._ai_identity_jid(payload['chatId'])
        if not jid and not lid:
            raise ValueError('invalid_chat')
        phone = jid.split('@')[0] if jid else ''
        supplied = payload.get('resolved_phone')
        if supplied:
            resolved = self._ai_identity_phone(supplied)
            if not resolved or (phone and phone != resolved):
                raise ValueError('phone_conflict')
            phone, jid = resolved, resolved+'@c.us'
        supplied_lid = payload.get('resolved_lid')
        if supplied_lid:
            other_jid, other_lid = self._ai_identity_jid(supplied_lid)
            if other_jid or not other_lid or (lid and lid != other_lid):
                raise ValueError('lid_conflict')
            lid = other_lid
        return phone, jid, lid

    def _chat(self, payload):
        phone, jid, lid = self._identity(payload)
        Chat = request.env['sat.openwa.chat'].sudo()
        chats = Chat.search([('session_key','=',payload['sessionId']), ('address','=',payload['chatId'])])
        if phone:
            chats |= Chat.search([('session_key','=',payload['sessionId']), ('phone','=',phone)])
        if lid:
            chats |= Chat.search([('session_key','=',payload['sessionId']), ('lid','=',lid)])
        if len(chats) > 1:
            # Conservar el bloqueo ante aliases inconsistentes, revisión manual.
            chats.write({'anonymous_human': True, 'reason': 'Conflicto de identidad; revisión manual', 'last_activity': fields.Datetime.now()})
            return False, (phone, jid, lid)
        if chats:
            if (phone and chats.phone and chats.phone != phone) or (lid and chats.lid and chats.lid != lid):
                chats.write({'anonymous_human': True, 'reason': 'Conflicto de identidad', 'last_activity': fields.Datetime.now()})
                return False, (phone,jid,lid)
            chats.write({'phone': phone or chats.phone, 'lid': lid or chats.lid})
            return chats, (phone,jid,lid)
        return Chat.create({'session_key':payload['sessionId'], 'address':payload['chatId'], 'phone':phone, 'lid':lid}), (phone,jid,lid)

    def _strict_partner(self, chat, identity):
        phone,jid,lid = identity
        matches = self._ai_identity_candidates(phone,jid,lid)
        if len(matches) != 1:
            return False, 'ambiguous' if matches else 'not_found'
        partner = matches
        partner._whatsapp_lock_human_state()
        partner.invalidate_recordset()
        stored_number = self._ai_identity_phone(partner.whatsapp_number or '', local_pe=True)
        stored_jid, _ = self._ai_identity_jid(partner.whatsapp_jid or '')
        _, stored_lid = self._ai_identity_jid(partner.whatsapp_lid or '')
        if (chat.partner_id and chat.partner_id != partner or
            partner.whatsapp_number and not stored_number or partner.whatsapp_jid and not stored_jid or partner.whatsapp_lid and not stored_lid or
            phone and stored_number and phone != stored_number or jid and stored_jid and jid != stored_jid or lid and stored_lid and lid != stored_lid or
            stored_number and stored_jid and stored_number != stored_jid.split('@')[0]):
            return False, 'identity_conflict'
        if not partner.active or not partner.whatsapp_enabled or partner.whatsapp_blocked or partner.whatsapp_access_level == 'blocked':
            return partner, 'blocked'
        return partner, 'ok'

    def _permissions(self, partner):
        # No usa permisos efectivos dependientes de human_mode para el acuse de derivación.
        return bool(partner and partner.active and partner.whatsapp_enabled and not partner.whatsapp_blocked and partner.whatsapp_access_level in ('standard','vip','info_only') and partner.whatsapp_allow_ai and partner.whatsapp_allow_auto_response and partner.whatsapp_allow_odoo_lookup)

    def _take(self, chat, partner, reason):
        now = fields.Datetime.now()
        chat.write({'last_activity': now, 'reason': reason, 'revision': chat.revision + 1, 'anonymous_human': not bool(partner)})
        if partner:
            partner.whatsapp_enable_human_mode_api(taken_by_name=reason)
            session = self._get_or_create_session(partner, {'phone':chat.phone or partner.whatsapp_number, 'jid':partner.whatsapp_jid, 'lid':chat.lid or partner.whatsapp_lid, 'raw_jid':chat.address})
            if session.state != 'human':
                session.action_set_human()
            Handoff = request.env['whatsapp.handoff'].sudo()
            if not Handoff.search([('partner_id','=',partner.id),('state','in',['pending','assigned','open','escalated'])], limit=1):
                Handoff.create({'partner_id':partner.id,'session_id':session.id,'company_id':partner.whatsapp_active_company_id.id or False,'state':'open','taken_by_name':reason,'reason':reason,'handoff_type':'manual'})
        # Registro visible en la bandeja. Actividad opcional para un responsable configurado.
        user_id = request.env['ir.config_parameter'].sudo().get_param('sat.openwa.handoff_user_id','')
        if str(user_id).isdigit():
            user = request.env['res.users'].sudo().browse(int(user_id)).exists()
            if user and user.active and not user.share and not chat.activity_ids.filtered(lambda a: a.user_id == user):
                chat.activity_schedule('mail.mail_activity_data_todo', user_id=user.id, summary='Atención WhatsApp pendiente', note='Revisar la conversación en WhatsApp y liberar al terminar.')

    def _ready(self, event, text, ack=False):
        if not isinstance(text,str) or not text.strip():
            event.write({'status':'ignored'})
            return {'ok':True,'route':'stop'}
        event.write({'response':text.strip()[:12000], 'ack_human':ack, 'revision':event.chat_id.revision, 'status':'ready'})
        return {'ok':True,'route':'reply','token':event.token}

    def _begin(self, payload):
        if self._event(payload,'in'):
            return {'ok':True,'route':'stop','code':'duplicate'}
        chat, identity = self._chat(payload)
        if not chat:
            return {'ok':True,'route':'stop','code':'identity_conflict'}
        partner, state = self._strict_partner(chat,identity)
        # Capturar la última actividad antes de tocarla; no prorrogar una sesión ya vencida por cron tardío.
        now = fields.Datetime.now()
        minutes = chat._minutes()
        if chat.anonymous_human and minutes and chat.last_activity and chat.last_activity <= now-timedelta(minutes=minutes):
            chat.write({'anonymous_human':False})
        chat.write({'revision':chat.revision+1,'last_activity':now})
        event = self._new_event(payload,chat,'in',message=str(payload.get('message') or '')[:8000], message_type=str(payload.get('messageType') or 'text')[:30])
        if state in ('blocked','ambiguous','identity_conflict') or (chat.partner_id and not partner):
            event.write({'status':'ignored'})
            return {'ok':True,'route':'stop','code':state}
        if partner:
            chat.write({'partner_id':partner.id})
            if chat.anonymous_human:
                self._take(chat,partner,'Atención humana previa a identificación')
            if partner.whatsapp_human_mode:
                partner._whatsapp_touch_human_activity()
                event.write({'status':'ignored'})
                return {'ok':True,'route':'stop','code':'human_mode'}
        elif chat.anonymous_human:
            event.write({'status':'ignored'})
            return {'ok':True,'route':'stop','code':'human_mode'}
        # Sin un teléfono resuelto no se puede descartar otro contacto bloqueado.
        if not partner and (not identity[0] or payload.get('lookupOk') is not True):
            event.write({'status':'ignored'})
            return {'ok':True,'route':'stop','code':'unresolved_identity'}
        # Identificación/sincronización existente, sin registrar DNI/RUC por inferencia.
        profile = self._ai_identify_and_sync(payload['chatId'], payload.get('resolved_phone'), payload.get('resolved_lid'))
        state = profile.get('status')
        event.write({'identity_status':state})
        if state in ('not_found','incomplete','verification_required','no_company'):
            if partner and (not self._permissions(partner) or not partner.whatsapp_allow_human_transfer):
                event.write({'status':'ignored'})
                return {'ok':True,'route':'stop'}
            self._take(chat,partner,'Verificación de identidad pendiente')
            return self._ready(event,'Hola. Necesitamos verificar tu registro con nuestro equipo antes de consultar información o registrar solicitudes. Tu conversación quedó en revisión. Por seguridad, no envíes documentos de identidad ni contraseñas por aquí.',True)
        if state != 'registered' or not partner or not self._permissions(partner):
            event.write({'status':'ignored'})
            return {'ok':True,'route':'stop','code':state}
        # En caso de contacto registrado, comprobar que el motor estricto devolvió el mismo partner.
        if (profile.get('contact') or {}).get('id') != partner.id:
            event.write({'status':'ignored'})
            return {'ok':True,'route':'stop','code':'identity_conflict'}
        active = self._current_session(partner)
        return {'ok':True,'route':'agent','token':event.token,'profile':{'name':partner.name,'companies':[c.name for c in self._ai_authorized_companies(partner)]},'flow':active.current_flow if active else 'none','step':active.conversation_state if active else 'idle','memoryKey':payload['sessionId']+':partner:'+str(partner.id)}

    def _current_session(self, partner):
        return request.env['whatsapp.session'].sudo().search([('partner_id','=',partner.id),('state','in',['open','human'])],order='last_message_at desc,id desc',limit=1)

    def _validate_event(self,event):
        chat=event.chat_id
        partner,state=self._strict_partner(chat,(chat.phone or '', (chat.phone+'@c.us') if chat.phone else '',chat.lid or ''))
        if state != 'ok' or not partner or partner != chat.partner_id or not self._permissions(partner) or partner.whatsapp_registration_state!='registered' or not self._ai_authorized_companies(partner) or partner.whatsapp_human_mode or chat.anonymous_human or chat.revision!=event.revision:
            return False
        return partner

    def _query(self, partner, intent):
        companies = self._ai_authorized_companies(partner)
        if intent in ('equipment','counters'):
            machines = self._allowed_machines(partner)
            if not machines:
                return 'No encontramos equipos actualmente alquilados a tus empresas autorizadas.'
            lines = ['*Equipos alquilados*' if intent=='equipment' else '*Últimos contómetros registrados*']
            for rec in machines[:20]:
                line = f'• {rec.cliente_id.name} — {rec.name.name or "Equipo"} | Serie: {rec.serie or "Sin serie"}'
                if intent=='counters':
                    line += f' | B/N: {rec.contador_bn or 0}'
                    if rec.tipo_maquina_id=='color': line += f' | Color: {rec.contador_color or 0}'
                    line += f' | Actualización: {self._toner_format_datetime(rec.fecha_ultima_actualizacion) if rec.fecha_ultima_actualizacion else "Sin fecha"}'
                lines.append(line)
            if len(machines)>20: lines.append(f'Mostramos 20 de {len(machines)} equipos. Solicita al asesor el listado completo.')
            return '\n'.join(lines)
        if intent=='status':
            # Verificar también el cliente del ticket, no solamente la máquina actual.
            Ticket=request.env['ticket.alquiler'].sudo()
            lines=['*Últimas solicitudes registradas*']
            if 'partner_id' in Ticket._fields and Ticket._fields['partner_id'].type=='many2one' and Ticket._fields['partner_id'].comodel_name=='res.partner':
                tickets=Ticket.search([('partner_id','in',companies.ids)],order='id desc',limit=8)
                labels=dict(Ticket.fields_get(['estado'])['estado']['selection'])
                lines.extend(f'• Servicio {r.name}: {labels.get(r.estado,r.estado or "Sin estado")}' for r in tickets)
            Toner=request.env['toner.counter.submission'].sudo()
            # Solo utilizar una relación de cliente histórica almacenada; no inferir cliente histórico por el alquiler actual.
            company_field=next((n for n in ('openwa_customer_id',) if n in Toner._fields and Toner._fields[n].type=='many2one' and Toner._fields[n].comodel_name=='res.partner' and not Toner._fields[n].related),None)
            if company_field:
                toners=Toner.search([(company_field,'in',companies.ids)],order='id desc',limit=8)
                labels=dict(Toner.fields_get(['state'])['state']['selection'])
                lines.extend(f'• Tóner {r.secuencia}: {labels.get(r.state,r.state or "Sin estado")}' for r in toners)
                if not toners: lines.append('• No hay solicitudes de tóner nuevas vinculadas a esta integración; un asesor puede revisar las anteriores.')
            else:
                lines.append('• Para verificar el estado de una solicitud de tóner, solicita atención humana.')
            return '\n'.join(lines) if len(lines)>1 else 'No encontramos solicitudes recientes autorizadas.'
        return None

    def _business(self,event,partner,intent,answer,analysis,photo=None):
        chat=event.chat_id
        current=self._current_session(partner)
        if current and current.current_flow!='none' and current.is_conversation_expired():
            current.reset_conversation(reason='expired')
        # No tratar una transcripción/imagen/archivo como consentimiento de registro.
        photo_step=bool(current and current.current_flow=='onsite' and current.conversation_state=='awaiting_service_photo' and not current.is_conversation_expired())
        photo_ok=False
        if photo_step and event.message_type=='image' and isinstance(photo,dict):
            mime=photo.get('mime'); encoded=photo.get('data')
            if mime in ('image/jpeg','image/png','image/webp') and isinstance(encoded,str) and len(encoded)<=7_000_000:
                try:
                    raw=base64.b64decode(encoded,validate=True)
                    photo_ok=bool(raw and (mime=='image/jpeg' and raw.startswith(b'\xff\xd8\xff') or mime=='image/png' and raw.startswith(b'\x89PNG\r\n\x1a\n') or mime=='image/webp' and raw[:4]==b'RIFF' and raw[8:12]==b'WEBP'))
                except (ValueError,binascii.Error): pass
        if event.message_type != 'text' and not photo_ok:
            info = analysis.strip()[:650] if isinstance(analysis,str) else ''
            return self._ready(event, ('Recibí tu archivo. ' + ('Interpretación automática: '+info+'\n\n' if info else '') + 'Para continuar, escribe tu solicitud o responde por texto al paso pendiente. No se registró ninguna operación a partir del archivo.'))
        if photo_step and not photo_ok and not self._is_no(event.message or '') and not self._is_navigation_command_safe(event.message or '') and intent!='human':
            return self._ready(event,'Envía una foto del problema o escribe NO si deseas registrar el servicio sin foto.')
        if intent=='human':
            if not partner.whatsapp_allow_human_transfer:
                return self._ready(event,'Tu perfil no tiene habilitada la derivación automática. Comunícate con el responsable de tu empresa.')
            self._take(chat,partner,'Solicitud de atención humana')
            return self._ready(event,'Tu conversación quedó derivada al equipo de atención. El asistente automático queda en pausa; un trabajador podrá continuar según disponibilidad.',True)
        if intent=='cancel' and current and current.current_flow!='none' and not (photo_step and (event.message or '').strip().lower()=='no'):
            current.reset_conversation(reason='abandoned')
            return self._ready(event,'De acuerdo. Cancelé el flujo en curso. No se ha generado una nueva solicitud por esta cancelación.')
        if current and current.current_flow in ('toner','onsite') and not partner.whatsapp_can_create_ticket_effective:
            current.reset_conversation(reason='abandoned')
            return self._ready(event,'Tu contacto no tiene autorización para registrar solicitudes.')
        if current and current.current_flow=='remote' and not partner.whatsapp_allow_human_transfer:
            current.reset_conversation(reason='abandoned')
            return self._ready(event,'Tu contacto no tiene autorización para solicitar soporte remoto.')
        if current and current.current_flow!='none':
            context=current.get_context()
            machine=self._get_context_machine(context)
            if context.get('machine_id') and not self._machine_allowed(partner,machine):
                current.reset_conversation(reason='abandoned')
                return self._ready(event,'La autorización del equipo cambió. Inicia una nueva solicitud.')
            if current.conversation_state=='awaiting_toner_confirmation' and self._is_yes(event.message or ''):
                error=self._toner_guard(partner,context)
                if error:
                    current.reset_conversation(reason='abandoned')
                    return self._ready(event,error)
        elif intent in ('equipment','counters','status'):
            return self._ready(event,self._query(partner,intent))
        elif intent in ('toner','onsite_service') and not partner.whatsapp_can_create_ticket_effective:
            return self._ready(event,'Tu contacto no tiene autorización para registrar solicitudes.')
        elif intent=='remote_service' and not partner.whatsapp_allow_human_transfer:
            return self._ready(event,'Tu contacto no tiene autorización para solicitar soporte remoto.')
        elif intent in ('chat','cancel'):
            # No confiar en el modelo para ejecutar acciones. Solo redacta conversación general.
            if not answer or re.search(r'https?://|\b(?:ticket|solicitud|pedido)\s+(?:cread[oa]|registrad[oa]|confirmad[oa])',answer,re.I):
                answer='¿En qué podemos ayudarte? Puedo orientarte sobre tóner, servicio técnico, equipos alquilados o atención humana.'
            return self._ready(event,answer)
        # Motor SAT existente: empresa, menús, colores, contómetros, evidencias y confirmación.
        identifiers={'phone':chat.phone or partner.whatsapp_number,'jid':partner.whatsapp_jid,'lid':chat.lid or partner.whatsapp_lid,'raw_jid':event.address}
        payload={'message':event.message or '', 'message_type':'text', 'external_message_id':'openwa:'+event.session_key+':'+event.message_key,'ai_provider':'gemini','ai_intent':intent if intent in ('toner','onsite_service','remote_service','business_hours','billing','sales') else False,'ai_confidence':1.0}
        if photo_ok:
            payload.update({'message_type':'image','media_type':'image','media_mimetype':mime,'filename':'evidencia-whatsapp','media_id':event.message_key})
        request.update_context(sat_openwa_verified_partner=partner.id, sat_openwa_photo_data=encoded if photo_ok else False, sat_openwa_photo_mime=mime if photo_ok else False, sat_openwa_created_toner=False, sat_openwa_customer_id=False)
        created_toner=False
        try:
            result=self._process_whatsapp_conversation(ROUTE,payload,identifiers,start_ts=time.time())
            created_toner=request.env.context.get('sat_openwa_created_toner')
        finally:
            request.update_context(sat_openwa_verified_partner=False, sat_openwa_photo_data=False, sat_openwa_photo_mime=False, sat_openwa_customer_id=False, sat_openwa_created_toner=False)
        if not isinstance(result,dict) or result.get('ok') is not True or result.get('duplicate') or result.get('blocked'):
            event.write({'status':'ignored'})
            return {'ok':True,'route':'stop'}
        # Derivaciones creadas por el motor (por ejemplo, soporte remoto).
        ack=bool(partner.whatsapp_human_mode and result.get('message'))
        if ack:
            chat.write({'revision':chat.revision+1,'last_activity':fields.Datetime.now(),'reason':'Derivación del motor SAT'})
        reply=result.get('message')
        if created_toner and reply:
            rec=request.env['toner.counter.submission'].sudo().browse(created_toner).exists()
            enabled=request.env['ir.config_parameter'].sudo().get_param('sat.toner_tracking_enabled','False').lower() in ('1','true','yes')
            if rec and enabled: reply += '\n\nSeguimiento: '+rec.get_customer_tracking_url()
        return self._ready(event,reply,ack)

    def _reserve(self,event):
        if event.status!='ready' or event.revision!=event.chat_id.revision:
            return {'ok':True,'route':'stop'}
        chat=event.chat_id
        partner,state=self._strict_partner(chat,(chat.phone or '',chat.phone+'@c.us' if chat.phone else '',chat.lid or ''))
        if event.ack_human:
            allowed=(state=='not_found' and not chat.partner_id and chat.anonymous_human and bool(chat.phone)) or (state=='ok' and partner==chat.partner_id and self._permissions(partner) and partner.whatsapp_human_mode and not partner.whatsapp_human_by_id)
        else:
            allowed=bool(self._validate_event(event))
        Event=request.env['sat.openwa.event'].sudo()
        cutoff=fields.Datetime.now()-timedelta(seconds=90)
        pending=Event.search_count([('chat_id','=',chat.id),('status','in',['reserved','waiting']),('write_date','>',cutoff)])
        if not allowed or pending:
            event.write({'status':'ignored'})
            return {'ok':True,'route':'stop'}
        event.write({'status':'reserved','reserve_at':fields.Datetime.now()})
        return {'ok':True,'route':'send','token':event.token,'sessionId':event.session_key,'chatId':event.address,'text':event.response,'idempotencyKey':'openwa-ai-'+event.token}

    def _sent(self,payload):
        Event=request.env['sat.openwa.event'].sudo()
        previous=self._event(payload,'out')
        if previous and previous.status!='waiting':
            return {'ok':True,'route':'stop'}
        bot=Event.search([('session_key','=',payload['sessionId']),('direction','=','in'),('outbound_key','=',payload['messageId']),('status','=','sent')],limit=1)
        if bot:
            if previous: previous.write({'status':'ignored'})
            else: self._new_event(payload,bot.chat_id,'out',status='ignored')
            return {'ok':True,'route':'stop','code':'bot_echo'}
        chat,identity=self._chat(payload)
        if not chat:
            return {'ok':True,'route':'stop','code':'identity_conflict'}
        # El webhook de eco puede llegar antes de la respuesta HTTP del envío.
        # Esperar por ID exacto, nunca comparar texto ni confiar en fromMe como origen.
        cutoff=fields.Datetime.now()-timedelta(seconds=75)
        pending=Event.search_count([('session_key','=',payload['sessionId']),('chat_id','=',chat.id),('direction','=','in'),('status','=','reserved'),('reserve_at','>',cutoff)])
        if pending:
            if not previous: self._new_event(payload,chat,'out',status='waiting')
            return {'ok':True,'route':'retry'}
        if previous: previous.write({'status':'ignored'})
        else: self._new_event(payload,chat,'out',status='ignored')
        partner,state=self._strict_partner(chat,identity)
        if state=='ok':
            chat.write({'partner_id':partner.id})
            self._take(chat,partner,'Intervención manual WhatsApp')
        elif state=='not_found':
            self._take(chat,False,'Intervención manual WhatsApp')
        else:
            chat.write({'revision':chat.revision+1,'last_activity':fields.Datetime.now(),'reason':'Salida con identidad no autorizada','anonymous_human':True})
        return {'ok':True,'route':'stop','code':'manual_or_unknown'}

    @http.route(ROUTE,type='http',auth='public',methods=['POST'],csrf=False)
    def sat_openwa_dispatch(self,**kwargs):
        if not self._ai_check_token():
            return self._ai_response({'ok':False,'route':'stop','code':'UNAUTHORIZED'},401)
        data=request.httprequest.get_json(silent=True)
        if not isinstance(data,dict):
            return self._ai_response({'ok':False,'route':'stop','code':'INVALID_JSON'},400)
        op=data.get('op')
        try:
            with request.env.cr.savepoint():
                request.env['sat.openwa.chat']._gateway_lock()
                allowed_sessions={s.strip() for s in request.env['ir.config_parameter'].sudo().get_param('sat.openwa.session_ids',SESSION_DEFAULT).split(',') if s.strip()}
                if op in ('begin','sent'):
                    if data.get('sessionId') not in allowed_sessions or not isinstance(data.get('chatId'),str) or not re.fullmatch(r'[0-9]{6,20}@(lid|c\.us|s\.whatsapp\.net)',data['chatId']) or not isinstance(data.get('messageId'),str) or not 1<=len(data['messageId'])<=250:
                        raise ValueError('invalid_event')
                    result=self._begin(data) if op=='begin' else self._sent(data)
                elif op in ('dispatch','reserve','record'):
                    token=data.get('token')
                    if not isinstance(token,str) or not re.fullmatch(r'[A-Za-z0-9_-]{40,50}',token):
                        raise ValueError('invalid_token')
                    event=request.env['sat.openwa.event'].sudo().search([('token','=',token),('direction','=','in')],limit=1)
                    if not event or event.session_key not in allowed_sessions:
                        raise ValueError('unknown_event')
                    if op=='reserve':
                        result=self._reserve(event)
                    elif op=='record':
                        if event.status!='reserved':
                            result={'ok':True,'route':'stop'}
                        else:
                            outbound=data.get('outboundId')
                            valid=isinstance(outbound,str) and 1<=len(outbound)<=250
                            event.write({'status':'sent' if valid else 'failed','outbound_key':outbound if valid else False})
                            result={'ok':True,'route':'stop','code':'sent' if valid else 'send_unconfirmed'}
                    else:
                        partner=self._validate_event(event) if event.status=='processing' else False
                        if not partner:
                            if event.status=='processing':event.write({'status':'ignored'})
                            result={'ok':True,'route':'stop'}
                        else:
                            intent=data.get('intent') if data.get('intent') in INTENTS else 'chat'
                            answer=data.get('answer') if isinstance(data.get('answer'),str) else ''
                            analysis=data.get('analysis') if isinstance(data.get('analysis'),str) else ''
                            result=self._business(event,partner,intent,answer[:2000],analysis[:2000],data.get('photo'))
                else:
                    raise ValueError('invalid_operation')
                return self._ai_response(result)
        except ValueError as e:
            return self._ai_response({'ok':False,'route':'stop','code':str(e)},400)
        except Exception:
            _logger.exception('[SAT-OPENWA-AI] Operación fallida: %s',op)
            return self._ai_response({'ok':False,'route':'stop','code':'INTERNAL_ERROR'},500)
