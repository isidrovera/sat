# -*- coding: utf-8 -*-
"""Integración OpenWA dentro de SAT (sin módulo adicional).

Importar desde sat/controllers/__init__.py y actualizar sat.
Los modelos técnicos se importan exclusivamente desde sat/models/whatsapp_openwa.py.
No instalar simultáneamente sat_openwa_ai.
Configurar ACL administrativas y crons desde Odoo según las instrucciones.
"""
import logging
import base64
import binascii
import re
import secrets
import unicodedata
import time
from datetime import timedelta
from odoo import fields, http
from odoo.http import request
from .whatsapp_api_controller import WhatsAppPartnerApiController

_logger = logging.getLogger(__name__)
ROUTE = '/sat/ai/openwa/dispatch'
# Sesiones conocidas: anterior y producción andessolution. El parámetro
# sat.openwa.session_ids, si está configurado, conserva prioridad.
SESSION_DEFAULT = ('6091d625-0a8b-4250-890b-3622df730976,'
                   '28e052b9-1fce-4856-bf43-41dc3d220891')
INTENTS = {'chat', 'human', 'toner', 'onsite_service', 'remote_service', 'equipment', 'counters', 'status', 'business_hours', 'billing', 'sales', 'cancel', 'menu', 'select_company', 'flow_input', 'resume', 'thanks', 'goodbye', 'back'}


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
            if isinstance(kwargs.get('payload'), dict):
                kwargs['payload'] = {k: v for k, v in kwargs['payload'].items()
                                     if k not in ('media_type', 'media_id', 'external_media_id', 'media_url',
                                                  'url', 'media_mimetype', 'mimetype', 'caption', 'filename', 'file_name')}
                kwargs['payload']['message_type'] = 'text'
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
        # WhatsApp es una solicitud expresa del cliente, no un evento de monitoreo.
        # El modelo conserva el stock real/desconocido en el análisis y aplica
        # las mismas reglas que al portal. No duplicar el bloqueo del motor automático.
        result = Toner.validate_web_toner_request(machine.id, {c: c in colors for c in ('black','cyan','magenta','yellow')}, current_counters={'bn': int(context.get('counter_bn') or 0), 'color': int(context.get('counter_color') or 0)})
        if not result.get('can_create'):
            return str(result.get('message') or 'La solicitud no supera las validaciones de Odoo.')[:1200]
        return None

    def _create_toner_request(self, partner, session, context):
        # Solo OpenWA utiliza esta adaptación; los demás canales conservan su API.
        if not self._gateway_context():
            return super()._create_toner_request(partner, session, context)
        machine = self._get_context_machine(context)
        error = self._toner_guard(partner, context)
        if error:
            return False, error
        colors = context.get('toner_colors') or []
        if isinstance(colors, str):
            colors = [colors]
        if machine.tipo_maquina_id != 'color':
            colors = ['black']
        quantity = max(1, int(context.get('toner_quantity') or 1))
        notes = context.get('observations') or 'Solicitud generada desde WhatsApp'
        if context.get('counter_source') == 'alquiler':
            notes += '\nContadores automáticos desde alquiler. Fecha: ' + str(context.get('counter_date_text') or 'sin fecha')
        web_data = {
            'equipment_id': machine.id,
            'source': 'api',
            'client_name': partner.name or 'Cliente WhatsApp',
            'client_email': partner.email or 'soporte@andescopiers.com.pe',
            'client_phone': partner.whatsapp_number or partner.phone or '',
            'counter_bn': int(context.get('counter_bn') or 0),
            'counter_color': int(context.get('counter_color') or 0) if machine.tipo_maquina_id == 'color' else 0,
            'notes': notes,
        }
        for color in ('black', 'cyan', 'magenta', 'yellow'):
            web_data['requires_' + color] = color in colors
            web_data['quantity_' + color] = quantity if color in colors else 0
        Toner = request.env['toner.counter.submission'].sudo().with_context(
            sat_openwa_verified_partner=partner.id,
            sat_openwa_customer_id=machine.cliente_id.id,
        )
        # La API existente puede capturar errores y devolver success=False.
        # Forzar rollback del savepoint si no terminó correctamente.
        failure = None
        try:
            with request.env.cr.savepoint():
                result = Toner.create_from_web_request(web_data)
                if not isinstance(result, dict) or result.get('success') is not True:
                    if isinstance(result, dict) and result.get('blocked'):
                        failure = str(result.get('error') or 'La solicitud no supera las validaciones.')[:1200]
                    raise RuntimeError('create_from_web_request no completado')
                rec = Toner.browse(int(result['submission_id'])).exists()
                if not rec or rec.equipment_id != machine:
                    raise RuntimeError('Solicitud creada sin registro válido')
        except Exception:
            _logger.exception('[SAT-OPENWA-AI] No se completó el registro de tóner equipo=%s', machine.id)
            return False, failure or 'No pudimos registrar la solicitud. Inténtalo nuevamente o solicita atención humana.'
        request.update_context(sat_openwa_created_toner=rec.id)
        return rec, False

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

    # ==========================================================
    # Registro OpenWA: entradas deterministas, sin agente ni acceso a equipos.
    # ==========================================================
    def _registration_reply(self, event, text):
        # Esta marca solo la escribe el gateway; no procede del webhook.
        # No se reutiliza para autorizar dispatch de operaciones de negocio.
        event.write({'identity_status': 'registration_reply',
                     'message': '[Mensaje de registro recibido]'})
        return self._ready(event, text)

    def _registration_document_matches(self, value, company=False):
        Partner = request.env['res.partner'].sudo().with_context(active_test=False)
        Partner.flush_model(['vat', 'is_company'])
        request.env.cr.execute(
            """SELECT id FROM res_partner
               WHERE regexp_replace(coalesce(vat, ''), '[^0-9]', '', 'g') = %s
                 AND is_company = %s ORDER BY id""",
            (value, company))
        return Partner.browse([row[0] for row in request.env.cr.fetchall()]).exists()

    def _registration_valid_ruc(self, value):
        if not re.fullmatch(r'[0-9]{11}', value or ''):
            return False
        if value == '00000000000':
            return False
        weights = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)
        check = (11 - sum(int(digit) * weight for digit, weight in
                          zip(value[:10], weights)) % 11) % 10
        return int(value[-1]) == check

    def _registration_email_available(self, partner, email):
        Partner = request.env['res.partner'].sudo()
        Partner.flush_model(['email'])
        request.env.cr.execute(
            """SELECT 1 FROM res_partner
               WHERE lower(trim(coalesce(email, ''))) = lower(%s)
                 AND id <> %s LIMIT 1""", (email, partner.id))
        return not bool(request.env.cr.fetchone())

    def _registration_review(self, event, partner, session, ruc=False, company=False):
        # El RUC indicado no se convierte en una relación de autorización.
        # Se conserva como solicitud, visible para el responsable de Odoo.
        if partner:
            vals = {'whatsapp_registration_state': 'manual_review'}
            if ruc:
                note = 'Registro WhatsApp: RUC solicitado %s (vinculación pendiente de validar).' % ruc
                existing = partner.whatsapp_notes or ''
                if note not in existing.splitlines():
                    vals['whatsapp_notes'] = (existing + '\n' + note).strip()
            partner.write(vals)
            if session and session.current_flow == 'registration':
                session.complete_flow(close_reason='completed_registration')
            if partner.whatsapp_allow_human_transfer:
                Handoff = request.env['whatsapp.handoff'].sudo()
                reason = 'Validación de registro WhatsApp y empresa'
                try:
                    with request.env.cr.savepoint():
                        if not Handoff.search_count([
                            ('partner_id', '=', partner.id),
                            ('handoff_type', '=', 'manual'),
                            ('reason', '=', reason),
                            ('state', 'in', ['pending', 'assigned', 'open', 'escalated']),
                        ]):
                            Handoff.create({
                                'partner_id': partner.id,
                                'session_id': session.id if session else False,
                                'company_id': company.id if company else False,
                                'handoff_type': 'manual',
                                'state': 'pending',
                                'reason': reason,
                                'initial_message': (
                                    'RUC solicitado: %s' % ruc if ruc
                                    else 'Identificación pendiente de validar'
                                ),
                            })
                except Exception as exc:
                    _logger.warning(
                        '[SAT-OPENWA-REG] No se pudo crear revisión partner=%s tipo=%s',
                        partner.id, type(exc).__name__)
        return self._registration_reply(
            event, self._render_template(
                'registration_pending_review', partner=partner, session=session,
                fallback='Recibimos tu solicitud de registro. Falta verificar la asociación con tu empresa antes de habilitar los servicios.'))

    def _registration_finish(self, event, partner, session, ruc=False):
        companies = self._ai_authorized_companies(partner)
        selected = self._registration_document_matches(ruc, company=True) if ruc else companies
        if len(selected) != 1 or not selected.active:
            session.start_flow('registration', 'awaiting_ruc')
            partner.write({'whatsapp_registration_state': 'waiting_ruc'})
            return self._registration_reply(event,
                'No encontramos una empresa activa y única con ese RUC. Verifica el número e inténtalo nuevamente.')
        # Política de registro automático solicitada: asociar una empresa existente.
        # No modificar los identificadores ni permisos de otros contactos.
        partner.write({'whatsapp_company_ids': [(4, selected.id)],
                       'whatsapp_registration_state': 'registered',
                       'whatsapp_active_company_id': selected.id})
        session.write({'active_company_id': selected.id})
        session.complete_flow(close_reason='completed_registration')
        # Retirar exclusivamente revisiones de registro pendientes del flujo anterior.
        pending = request.env['whatsapp.handoff'].sudo().search([
            ('partner_id', '=', partner.id), ('company_id', '=', selected.id),
            ('handoff_type', '=', 'manual'), ('state', '=', 'pending'),
            ('reason', '=', 'Validación de registro WhatsApp y empresa'),
        ])
        if pending:
            pending.action_cancel(reason='Registro automático completado')
        return self._registration_reply(event,
            self._render_template('registration_completed', partner=partner,
                session=session, company=selected,
                fallback='Registro completado. La empresa quedó asociada. Escribe MENU para continuar.'))

    def _registration_without_dni(self, event, partner, identity, session, text):
        """Captura el nombre declarado cuando no hay DNI peruano; continúa con RUC y correo."""
        chat = event.chat_id
        phone, jid, lid = identity
        ask_name = ('Entiendo, no hay problema. Podemos registrarte sin DNI peruano.\n\n'
                    'Por favor, indícame tus *nombres y apellidos completos*.')
        retry_name = ('Para completar tu registro, necesito tus *nombres y apellidos completos*. '
                      'Escríbelos tal como aparecen en tu documento.')
        # Compatibilidad con las preguntas enviadas antes de esta actualización.
        legacy_name_prompts = (
            'Entiendo, no hay problema. Podemos realizar tu registro manualmente.\n\n'
            'Por favor, indícame tus *nombres y apellidos completos*.',
            'Para ayudarte con el registro manual, necesito tus *nombres y apellidos completos*. '
            'Escríbelos tal como aparecen en tu documento.',
        )
        previous = request.env['sat.openwa.event'].sudo().search([
            ('chat_id', '=', chat.id), ('direction', '=', 'in'), ('id', '<', event.id),
            ('identity_status', '=', 'registration_reply'), ('status', '=', 'sent'),
        ], order='id desc', limit=1)
        recent = bool(previous and previous.write_date and
                      previous.write_date >= fields.Datetime.now() - timedelta(minutes=15))
        normalized = ''.join(c for c in unicodedata.normalize('NFKD', text.casefold())
                             if not unicodedata.combining(c))
        normalized = re.sub(r'[^a-z0-9 ]+', ' ', normalized)
        normalized = ' '.join(normalized.split())
        manual = bool(session and session.current_flow == 'registration' and
                      session.get_context().get('registration_without_dni'))
        # Un número válido siempre puede retomar el registro ordinario antes de crear el contacto.
        if re.fullmatch(r'[0-9]{8}', text) and text != '00000000':
            if manual:
                session.reset_conversation(reason='registration_dni_provided')
            return None
        no_dni = bool(re.search(
            r'\b(?:no tengo(?: (?:el |un |mi )?dni)?|no cuento con(?: (?:el |un |mi )?dni)?|'
            r'no poseo(?: (?:el |un |mi )?dni)?|sin dni|no tengo documento|'
            r'soy (?:extranjero|extranjera|venezolano|venezolana|colombiano|colombiana|'
            r'ecuatoriano|ecuatoriana|chileno|chilena|argentino|argentina|boliviano|boliviana)|'
            r'carnet de extranjeria|carne de extranjeria|pasaporte)\b', normalized))
        if no_dni:
            return self._registration_reply(event, ask_name)
        if not (recent and previous.response in (ask_name, retry_name) + legacy_name_prompts):
            return None
        name = ' '.join(text.split())
        words = name.split()
        if (not 2 <= len(words) <= 12 or not 5 <= len(name) <= 120
                or not all(c.isalpha() or c in " -'’" for c in name)
                or sum(c.isalpha() for c in name) < 5
                or normalized in ('buenos dias', 'buenas tardes', 'buenas noches', 'no se', 'no quiero', 'muchas gracias')):
            return self._registration_reply(event, retry_name)
        identifiers = {'phone': phone or chat.phone or '', 'jid': jid or '',
                       'lid': lid or chat.lid or '', 'raw_jid': event.address}
        if not partner:
            vals = self._prepare_partner_whatsapp_values(identifiers)
            vals.update({'name': name, 'whatsapp_registration_state': 'waiting_ruc'})
            partner = request.env['res.partner'].sudo().create(vals)
            chat.write({'partner_id': partner.id})
            found, status = self._strict_partner(chat, identity)
            if status != 'ok' or found != partner:
                raise ValueError('registration_identity_conflict')
        # No sobrescribir nombres de contactos que ya existían.
        else:
            note = 'Registro manual WhatsApp: nombre declarado: ' + name
            existing = partner.whatsapp_notes or ''
            if note not in existing.splitlines():
                partner.write({'whatsapp_notes': (existing + '\n' + note).strip()})
        # El nombre declarado sustituye únicamente la captura del DNI.
        # El RUC y el correo se procesan mediante el registro automático existente.
        partner.write({'whatsapp_registration_state': 'waiting_ruc'})
        session = self._get_or_create_session(partner, identifiers, intent='registration')
        session.start_flow('registration', 'awaiting_ruc', context={'registration_without_dni': True})
        return self._registration_reply(event,
            'Gracias. Ahora envíame el *RUC de 11 dígitos* de la empresa donde trabajas.')

    def _registration_input(self, event, partner, identity):
        chat = event.chat_id
        phone, jid, lid = identity
        identifiers = {'phone': phone or chat.phone or '',
                       'jid': jid or (partner.whatsapp_jid if partner else ''),
                       'lid': lid or chat.lid or '', 'raw_jid': event.address}
        text = (event.message or '').strip() if event.message_type == 'text' else ''
        # No aceptar datos de documentos, audios, imágenes ni respuestas de IA.
        ask_dni = 'Bienvenido a *ANDES SOLUTION COPIERS*.\n\nPara iniciar tu registro, envíanos tu *DNI de 8 dígitos*.'
        ask_ruc = 'Gracias. Ahora envíanos el *RUC de 11 dígitos* de tu empresa.'
        ask_email = 'Por último, envíanos tu *correo electrónico*, preferentemente corporativo.\n\nSi no tienes correo, escribe *OMITIR*.'
        def prompt(name, fallback, session=False):
            return self._registration_reply(
                event, self._render_template(name, partner=partner, session=session, fallback=fallback))

        if partner and not self._permissions(partner):
            event.write({'status': 'ignored'})
            return {'ok': True, 'route': 'stop'}
        if partner and partner.whatsapp_registration_state == 'manual_review':
            # Recuperar solo registros de empresa del flujo anterior, no otras revisiones.
            previous = re.findall(r'^Registro WhatsApp: RUC solicitado ([0-9]{11}) \(vinculación pendiente de validar\)\.$',
                                  partner.whatsapp_notes or '', re.MULTILINE)
            pending = request.env['whatsapp.handoff'].sudo().search([
                ('partner_id', '=', partner.id), ('handoff_type', '=', 'manual'),
                ('state', '=', 'pending'),
                ('reason', '=', 'Validación de registro WhatsApp y empresa'),
            ])
            if (not previous or not pending or partner.whatsapp_human_mode
                    or not re.fullmatch(r'[0-9]{8}', self._only_digits(partner.vat or ''))):
                return prompt('registration_pending_review',
                              'Tu solicitud de registro está pendiente de validación.')
            # Solicitar nuevamente el RUC, sin borrar el DNI o correo guardados.
            partner.write({'whatsapp_registration_state': 'waiting_ruc'})

        # No crear contactos al recibir un saludo. Primero obtener un DNI.
        companies = self._ai_authorized_companies(partner) if partner else False
        has_dni = bool(partner and re.fullmatch(r'[0-9]{8}', self._only_digits(partner.vat or '')))
        session = self._current_session(partner) if partner else False
        if session and session.current_flow not in ('none', 'registration'):
            return self._registration_reply(event, 'Tu registro requiere revisión. No se modificó tu solicitud en curso.')
        if session and session.current_flow == 'registration' and session.is_conversation_expired():
            session.reset_conversation(reason='expired')
        if partner and (partner.whatsapp_human_mode or (session and session.state == 'human')):
            event.write({'status': 'ignored'})
            return {'ok': True, 'route': 'stop'}

        # Recuperar un registro sin DNI iniciado con la versión anterior,
        # siempre que no exista una intervención humana activa.
        if (partner and not has_dni and not companies and session
                and session.current_flow == 'registration'
                and session.get_context().get('registration_without_dni')
                and partner.whatsapp_registration_state == 'waiting_dni'):
            partner.write({'whatsapp_registration_state': 'waiting_ruc'})
            session.start_flow('registration', 'awaiting_ruc', context={'registration_without_dni': True})
            return prompt('registration_ask_ruc', ask_ruc, session)

        name_registered = bool(partner and not partner.vat
                               and partner.whatsapp_registration_state == 'waiting_ruc')
        if not has_dni and not companies and not name_registered:
            manual_result = self._registration_without_dni(event, partner, identity, session, text)
            if manual_result is not None:
                return manual_result
            if not re.fullmatch(r'[0-9]{8}', text) or text == '00000000':
                if partner and not partner.vat:
                    partner.write({'whatsapp_registration_state': 'waiting_dni'})
                previous = request.env['sat.openwa.event'].sudo().search([
                    ('chat_id', '=', chat.id), ('direction', '=', 'in'), ('id', '<', event.id),
                    ('identity_status', '=', 'registration_reply'), ('status', '=', 'sent'),
                ], order='id desc', limit=1)
                reminder_dni = (
                    'Para continuar con tu registro, necesito tu *DNI de 8 dígitos*. '
                    '¿Podrías enviármelo, por favor?\n\n'
                    'Si no tienes DNI peruano, indícame que no tienes DNI y podemos registrarte con tus nombres y apellidos.'
                )
                welcome_dni = self._render_template(
                    'ask_dni', partner=partner, session=session, fallback=ask_dni)
                now = fields.Datetime.now()

                # Evitar repetir únicamente las solicitudes de DNI cuando
                # llegan varios mensajes no válidos en una misma ráfaga.
                # Usar la fecha de recepción, no la de procesamiento:
                # los mensajes pueden haber permanecido en la cola FIFO.
                received_at = event.create_date or now
                dni_prompts = {
                    value.strip()[:12000] for value in (welcome_dni, reminder_dni)
                    if isinstance(value, str) and value.strip()
                }
                if (previous and previous.write_date
                        and (previous.response or '').strip() in dni_prompts
                        and received_at <= previous.write_date + timedelta(seconds=30)):
                    # No generar una reserva ni un envío. Mantener el mismo
                    # criterio de privacidad que _registration_reply().
                    event.write({
                        'status': 'ignored',
                        'identity_status': 'registration_suppressed',
                        'message': '[Mensaje de registro recibido]',
                    })
                    _logger.info(
                        '[SAT-OPENWA-REG] Solicitud DNI repetida omitida event=%s previous=%s',
                        event.id, previous.id)
                    return {'ok': True, 'route': 'stop', 'code': 'registration_dni_throttled'}

                if previous and previous.write_date and previous.write_date >= now - timedelta(minutes=15):
                    return self._registration_reply(event, reminder_dni)
                return self._registration_reply(event, welcome_dni)
            matches = self._registration_document_matches(text)
            if (partner and partner.vat and self._only_digits(partner.vat) != text) or any(
                    not partner or rec.id != partner.id for rec in matches):
                # No transferir ni duplicar un DNI registrado en otro contacto.
                return self._registration_reply(event,
                    '⚠️ *DNI ya registrado o no disponible*\n\n'
                    'Este DNI no puede asociarse a este número de WhatsApp. '
                    'Verifica tu DNI e inténtalo nuevamente. Si cambiaste de número, '
                    'comunícate con nuestro equipo para actualizarlo.')

            Partner = request.env['res.partner'].sudo()
            vals = {'vat': text, 'whatsapp_registration_state': 'waiting_ruc'}
            dni_type = self._get_dni_type()
            if dni_type and 'l10n_latam_identification_type_id' in Partner._fields:
                vals['l10n_latam_identification_type_id'] = dni_type.id
            if not partner:
                vals.update(self._prepare_partner_whatsapp_values(identifiers))
                vals['name'] = 'DNI %s' % text
                partner = Partner.create(vals)
                chat.write({'partner_id': partner.id})
                # Confirmar nuevamente que el número solo corresponde a este contacto.
                found, status = self._strict_partner(chat, identity)
                if status != 'ok' or found != partner:
                    raise ValueError('registration_identity_conflict')
                try:
                    with request.env.cr.savepoint():
                        self._run_partner_document_autoload(partner)
                except Exception as exc:
                    _logger.warning('[SAT-OPENWA-REG] Consulta DNI no completada tipo=%s',
                                    type(exc).__name__)
            else:
                partner.write(vals)
            session = self._get_or_create_session(partner, identifiers, intent='registration')
            session.start_flow('registration', 'awaiting_ruc')
            return prompt('registration_ask_ruc', ask_ruc, session)

        session = self._get_or_create_session(partner, identifiers, intent='registration')
        if session.current_flow == 'registration' and session.conversation_state == 'awaiting_email':
            ctx = session.get_context()
            ruc = ctx.get('registration_requested_ruc') or False
            if not ruc and not companies:
                session.start_flow('registration', 'awaiting_ruc')
                return prompt('registration_ask_ruc', ask_ruc, session)
            if not partner.email:
                if text.casefold() == 'omitir':
                    pass
                elif (len(text) > 254 or not re.fullmatch(
                        r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+", text)
                        or '..' in text or text.startswith('.') or '.@' in text
                        or len(text.split('@')[0]) > 64):
                    return prompt('registration_email_invalid', 'El correo no tiene un formato válido. Envíalo nuevamente o escribe OMITIR.', session)
                elif not self._registration_email_available(partner, text):
                    return self._registration_reply(event,
                        'No pudimos asociar ese correo. Ingresa otro correo o escribe OMITIR.')
                else:
                    partner.write({'email': text})
            return self._registration_finish(event, partner, session, ruc)

        # Un contacto previamente asociado a una sola empresa no debe repetir el RUC.
        if companies and len(companies) == 1:
            ruc = False
        else:
            if not self._registration_valid_ruc(text):
                partner.write({'whatsapp_registration_state': 'waiting_ruc'})
                session.start_flow('registration', 'awaiting_ruc')
                if re.fullmatch(r'[0-9]{11}', text):
                    return prompt('ruc_error', 'El RUC no es válido. Verifica los 11 dígitos.', session)
                return prompt('registration_ask_ruc', ask_ruc, session)
            ruc = text
            requested = self._registration_document_matches(ruc, company=True)
            if len(requested) != 1 or not requested.active:
                partner.write({'whatsapp_registration_state': 'waiting_ruc'})
                session.start_flow('registration', 'awaiting_ruc')
                return self._registration_reply(event,
                    'No encontramos una empresa activa y única con ese RUC. Verifica el número e inténtalo nuevamente.')

        if partner.email:
            return self._registration_finish(event, partner, session, ruc)
        partner.write({'whatsapp_registration_state': 'waiting_ruc'})
        session.start_flow('registration', 'awaiting_email',
                           context={'registration_requested_ruc': ruc})
        return prompt('registration_ask_email', ask_email, session)

    def _conversation_queue_scope(self, chat, partner=False):
        # Una sesión SAT se comparte por contacto, incluso si escribe a dos
        # números OpenWA. No ejecutar dos operaciones sobre esa sesión a la vez.
        if partner:
            return ['|', ('chat_id', '=', chat.id),
                    ('chat_id.partner_id', '=', partner.id)]
        return [('chat_id', '=', chat.id)]

    def _wait_for_previous_event(self, event, partner=False):
        """Cola FIFO por orden de registro en Odoo; no por orden de reintento.

        El endpoint ya posee _gateway_lock. No esperar dentro de la transacción:
        n8n conserva el payload y reconsulta mediante su ruta retry existente.
        Los eventos de negocio vencidos nunca se ejecutan otra vez automáticamente.
        """
        Event = request.env['sat.openwa.event'].sudo()
        scope = self._conversation_queue_scope(event.chat_id, partner)
        now = fields.Datetime.now()
        limits = {'processing': 180, 'ready': 120, 'reserved': 90, 'waiting': 600}
        for status, seconds in limits.items():
            stale = Event.search(scope + [
                ('direction', '=', 'in'), ('status', '=', status),
                ('write_date', '<=', now - timedelta(seconds=seconds)),
            ])
            if stale:
                _logger.warning('[SAT-OPENWA-QUEUE] Eventos vencidos estado=%s ids=%s',
                                status, stale.ids)
                stale.write({'status': 'failed'})
        event.invalidate_recordset()
        if event.status != 'waiting':
            return 'stop'
        busy = Event.search_count(scope + [
            ('direction', '=', 'in'), ('id', '!=', event.id),
            ('status', 'in', ['processing', 'ready', 'reserved']),
        ])
        older = Event.search_count(scope + [
            ('direction', '=', 'in'), ('status', '=', 'waiting'),
            ('id', '<', event.id),
        ])
        # Esperar la correlación de un eco saliente que puede ser intervención
        # humana, sin confundirlo con un mensaje entrante en cola.
        outgoing = Event.search_count(scope + [
            ('direction', '=', 'out'), ('status', '=', 'waiting'),
            ('write_date', '>', now - timedelta(seconds=90)),
        ])
        return 'retry' if busy or older or outgoing else 'process'

    def _begin(self, payload):
        event = self._event(payload, 'in')
        if event and event.status != 'waiting':
            return {'ok': True, 'route': 'stop', 'code': 'duplicate'}
        chat, identity = self._chat(payload)
        if not chat:
            return {'ok':True,'route':'stop','code':'identity_conflict'}
        message = str(payload.get('message') or '')[:8000]
        message_type = str(payload.get('messageType') or 'text')[:30]
        if event and (event.chat_id != chat or event.address != payload['chatId']
                      or (event.message or '') != message
                      or (event.message_type or '') != message_type):
            return {'ok': True, 'route': 'stop', 'code': 'event_conflict'}
        partner, state = self._strict_partner(chat,identity)
        # Capturar la última actividad antes de tocarla; no prorrogar una sesión ya vencida por cron tardío.
        now = fields.Datetime.now()
        minutes = chat._minutes()
        if chat.anonymous_human and minutes and chat.last_activity and chat.last_activity <= now-timedelta(minutes=minutes):
            chat.write({'anonymous_human':False})
        if not event:
            chat.write({'last_activity': now})
            event = self._new_event(payload, chat, 'in', message=message,
                                    message_type=message_type, status='waiting')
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
        queue = self._wait_for_previous_event(event, partner)
        if queue == 'retry':
            return {'ok': True, 'route': 'retry', 'code': 'conversation_busy'}
        if queue != 'process':
            return {'ok': True, 'route': 'stop', 'code': 'queue_expired'}
        # Solo el evento que obtiene el turno invalida decisiones anteriores.
        # Recibir otro mensaje no invalida una respuesta aún no enviada.
        chat.write({'revision': chat.revision + 1, 'last_activity': now})
        event.write({'status': 'processing', 'revision': chat.revision})
        # Identificación/sincronización existente, sin registrar DNI/RUC por inferencia.
        profile = self._ai_identify_and_sync(payload['chatId'], payload.get('resolved_phone'), payload.get('resolved_lid'))
        state = profile.get('status')
        event.write({'identity_status':state})
        if state in ('not_found','incomplete','verification_required','no_company'):
            # Registro independiente del agente. No habilita consultas ni tickets.
            try:
                with request.env.cr.savepoint():
                    return self._registration_input(event, partner, identity)
            except Exception as exc:
                _logger.warning('[SAT-OPENWA-REG] Registro no completado event=%s tipo=%s',
                                event.id, type(exc).__name__)
                event.invalidate_recordset()
                return self._registration_reply(event,
                    'No pudimos procesar este paso del registro. Inténtalo nuevamente.')
        if state != 'registered' or not partner or not self._permissions(partner):
            event.write({'status':'ignored'})
            return {'ok':True,'route':'stop','code':state}
        # En caso de contacto registrado, comprobar que el motor estricto devolvió el mismo partner.
        if (profile.get('contact') or {}).get('id') != partner.id:
            event.write({'status':'ignored'})
            return {'ok':True,'route':'stop','code':'identity_conflict'}
        active = self._current_session(partner)
        if (active and active.current_flow in ('onsite', 'toner', 'remote')
                and active.active_company_id != partner.whatsapp_active_company_id):
            # Una empresa cambiada desde Odoo no puede heredar un borrador ajeno.
            active.reset_conversation(reason='abandoned')
        if active and active.current_flow != 'none' and active.is_conversation_expired():
            active.reset_conversation(reason='expired')
        context = self._get_session_context_safe(active)
        route = self._conversation_route(event, active)
        if event.message_type == 'text' and route['route'] in ('command', 'menu_option', 'social', 'flow_input'):
            try:
                with request.env.cr.savepoint():
                    return self._business(event, partner, route.get('intent') if route['route'] != 'flow_input' else 'flow_input', '', '')
            except Exception:
                _logger.exception('[SAT-OPENWA-AI] Error en ruta directa event=%s', event.id)
                event.invalidate_recordset()
                if self._validate_event(event):
                    return self._ready(event, 'No pude procesar este paso. Inténtalo nuevamente.')
                event.write({'status':'ignored'})
                return {'ok':True,'route':'stop'}
        return {'ok':True,'route':'agent','token':event.token,
                'profile':{'name':partner.name,'companies':[c.name for c in self._ai_authorized_companies(partner)]},
                'flow':active.current_flow if active else 'none',
                'step':active.conversation_state if active else 'idle',
                'pendingConfirmation':bool(context.get('pending_human_confirmation')),
                 'remoteRustdesk':bool(active and active.current_flow=='remote' and active.conversation_state=='awaiting_anydesk_code' and context.get('remote_provider')=='rustdesk'),
                'referenceNow':self._now_lima().isoformat(), 'timezone':'America/Lima',
                'businessStatus':self._compute_business_status(),
                'memoryKey':payload['sessionId']+':partner:'+str(partner.id)+':company:'
                            +str(partner.whatsapp_active_company_id.id if partner.whatsapp_active_company_id and partner.whatsapp_active_company_id in self._ai_authorized_companies(partner) else 0),
                'conversationContext': self._agent_conversation_context(partner, active, event)}

    @staticmethod
    def _is_main_attention_menu(text):
        # Recognize actual numbered menu options, not a particular heading.
        labels = {1: r'\btoner\b', 2: r'\bservicio tecnico\b',
                  3: r'\basistencia remota\b', 4: r'\bhablar\b.*\btecnico\b',
                  5: r'\bempresa\b'}
        found = set()
        for line in str(text or '').splitlines():
            line = ''.join(c for c in unicodedata.normalize('NFKD', line.casefold())
                           if not unicodedata.combining(c))
            match = re.match(r'^\s*\*?([1-5])[.)]?\*?\s+(.+)$', line)
            if match and re.search(labels[int(match.group(1))], match.group(2)):
                found.add(int(match.group(1)))
        return found == set(labels)

    def _conversation_route(self, event, session):
        previous = request.env['sat.openwa.event'].sudo().search([
            ('chat_id','=',event.chat_id.id), ('direction','=','in'),
            ('id','<',event.id), ('status','=','sent')], order='id desc', limit=1)
        menu_active = bool(previous and previous.identity_status == 'registered'
                           and previous.session_key == event.session_key
                           and previous.outbound_key
                           and (not previous.context_partner_id or previous.context_partner_id == event.chat_id.partner_id)
                           and (not previous.context_company_id or previous.context_company_id == event.chat_id.partner_id.whatsapp_active_company_id)
                           and self._is_main_attention_menu(previous.response)
                           and previous.write_date and previous.write_date >= fields.Datetime.now()-timedelta(minutes=15))
        context = self._get_session_context_safe(session)
        result = request.env['whatsapp.intent.rule'].sudo()._conversation_route(
            event.message or '', current_flow=session.current_flow if session else 'none',
            step=session.conversation_state if session else 'idle', menu_active=menu_active,
            pending_confirmation=bool(context.get('pending_human_confirmation')))
        # Una lista de números no es un único índice ni un contómetro.
        # En selección de equipo dejar que Gemini comprenda el mensaje;
        # el motor solo acepta una selección individual validada.
        if (session and session.conversation_state in (
                'awaiting_machine_selection_toner', 'awaiting_machine_selection_onsite')
                and result.get('route') == 'flow_input'
                and not re.fullmatch(r'[0-9]{1,5}', (event.message or '').strip())):
            return dict(result, route='ai', intent=False)
        # Los datos de conexión y las dificultades de RustDesk son entradas
        # del flujo, no consultas generales para la memoria del agente.
        if (session and session.current_flow == 'remote'
                and result['route'] not in ('command', 'menu_option', 'social')
                and event.message_type == 'text'):
            if self._remote_help_action(event.message or '') or self._remote_extract_text(event.message or '', context):
                return dict(result, route='flow_input', intent='flow_input')
        return result

    def _calendar_answer(self, calendar):
        if not isinstance(calendar, dict):
            return '¿Qué fecha u horario deseas consultar?'
        try:
            with request.env.cr.savepoint():
                data = self._get_conversation_calendar_context(
                    dates=calendar.get('dates'), check_dt=calendar.get('check_dt'),
                    include_next=calendar.get('include_next') is True)
                return self._format_conversation_calendar(data)
        except (ValueError, TypeError, OverflowError):
            return '¿Me confirmas la fecha o la hora que deseas consultar?'

    def _machine_selection_options(self, partner, session):
        """Respeta la numeración guardada, sin reordenar ni exponer IDs internos."""
        context = self._get_session_context_safe(session)
        options = context.get('machine_options') or []
        if not isinstance(options, list):
            return []
        result = []
        for index, option in enumerate(options[:20], 1):
            if not isinstance(option, dict):
                continue
            try:
                machine_id = int(option.get('id') or 0)
            except (TypeError, ValueError):
                continue
            if machine_id <= 0:
                continue
            machine = request.env['alquiler'].sudo().browse(machine_id).exists()
            if not self._machine_allowed(partner, machine):
                continue
            model, serie, area = self._get_machine_label_parts(machine)
            result.append({'number': index, 'model': str(model or '')[:200],
                           'serial': str(serie or '')[:100], 'area': str(area or '')[:200]})
        return result

    def _contextual_machine_index(self, partner, session, text):
        # Resolver solamente una referencia textual única de las opciones autorizadas.
        # Una predicción de Gemini nunca sustituye la selección real del cliente.
        def normalize(value):
            value = ''.join(c for c in unicodedata.normalize('NFKD', str(value or '').casefold())
                            if not unicodedata.combining(c))
            value = ' '.join(re.sub(r'[^a-z0-9 ]+', ' ', value).split())
            for pattern, canonical in ((r'\b(?:primer[oa]?|1er|1ro|1ra)\b', '1'),
                                       (r'\b(?:segund[oa]|2do|2da)\b', '2'),
                                       (r'\b(?:tercer[oa]?|3er|3ro|3ra)\b', '3'),
                                       (r'\b(?:cuart[oa]|4to|4ta)\b', '4')):
                value = re.sub(pattern, canonical, value)
            return value
        raw = normalize(text)
        if not raw or raw.isdigit() or re.search(r'\b(?:no|excepto|o|ambos|varios)\b', raw):
            return False
        matches = []
        for opt in self._machine_selection_options(partner, session):
            labels = [normalize(opt.get(k)) for k in ('model','serial','area')]
            if any(len(label) >= 4 and re.search(r'(?<!\w)' + re.escape(label) + r'(?!\w)', raw)
                   for label in labels):
                matches.append(opt['number'])
        return matches[0] if len(matches) == 1 else False

    def _agent_conversation_context(self, partner, session, event=None):
        # Proyección mínima y explícita. Nunca enviar conversation_context
        # completo: contiene enlaces, identificadores y datos de otros flujos.
        company = partner.whatsapp_active_company_id
        authorized = self._ai_authorized_companies(partner)
        result = {'activeCompany': company.name if company and company in authorized else None,
                  'companySelectionRequired': bool(partner.whatsapp_requires_company_selection),
                  'canCreateRequest': bool(partner.whatsapp_can_create_ticket_effective),
                  'canRequestHuman': bool(partner.whatsapp_allow_human_transfer)}
        if (session and event and session.partner_id == partner
                and session.conversation_state == 'awaiting_company_selection'
                and not session.is_conversation_expired()):
            pending = self._get_session_context_safe(session).get('openwa_pending_company_operation') or {}
            if (pending.get('chat_id') == event.chat_id.id and pending.get('partner_id') == partner.id
                    and pending.get('session_id') == session.id
                    and pending.get('intent') in ('onsite_service', 'toner')):
                pending_description = pending.get('description') or ''
                result['pendingRequest'] = {
                    'flow': 'onsite' if pending['intent'] == 'onsite_service' else 'toner',
                    'step': 'awaiting_company_selection',
                    'description': pending_description[:600] if self._history_text_safe(pending_description) else '',
                    'hasPhoto': bool(pending.get('media_id')),
                }
        if company and company in authorized:
            if event:
                result['history'] = request.env['sat.openwa.event'].sudo()._agent_history(
                    event.chat_id, partner, company, event.id)
            if session:
                snapshot = session._agent_last_operation(partner, company)
                if snapshot:
                    result['lastOperation'] = snapshot
        if event and company and company in authorized:
            pending = self._recent_service_offer(event, partner)
            if pending:
                result['pendingStart'] = 'onsite_service'
        if not session or session.current_flow == 'none' or session.is_conversation_expired():
            return result
        if session.active_company_id != company:
            return result
        context = self._get_session_context_safe(session)
        if session.conversation_state in ('awaiting_machine_selection_toner',
                                          'awaiting_machine_selection_onsite'):
            result['machineOptions'] = self._machine_selection_options(partner, session)
        if session.current_flow in ('toner', 'onsite'):
            draft = {'flow': session.current_flow, 'step': session.conversation_state}
            if session.current_flow == 'onsite':
                text = context.get('service_description') or context.get('openwa_draft_description') or ''
                if self._history_text_safe(text):
                    draft['description'] = str(text)[:600]
                draft['hasPhoto'] = bool(context.get('media_id') or context.get('openwa_draft_media_id'))
            result['pendingRequest'] = draft
            machine = self._get_context_machine(context)
            if self._machine_allowed(partner, machine):
                model, serie, area = self._get_machine_label_parts(machine)
                result['selectedMachine'] = {'model': str(model or '')[:200],
                                             'serial': str(serie or '')[:100],
                                             'area': str(area or '')[:200]}
        return result

    def _pending_prompt(self, session, event, partner=False):
        if not session or session.current_flow == 'none':
            return 'No tienes una solicitud en curso. ¿En qué puedo ayudarte?'
        partner = partner or event.chat_id.partner_id
        step = session.conversation_state
        if step == 'awaiting_company_selection' and partner and session.partner_id == partner:
            options = self._get_session_context_safe(session).get('company_options') or []
            allowed = self._ai_authorized_companies(partner)
            lines = ['🏢 *Seleccionar empresa*', 'Elige la empresa para continuar:']
            for idx, option in enumerate(options, 1):
                if isinstance(option, dict) and option.get('id') in allowed.ids:
                    lines.append('*%s.* %s' % (idx, option.get('name') or 'Empresa'))
            lines.append('Responde con el número correspondiente o escribe CANCELAR.')
            return '\n'.join(lines)
        if step in ('awaiting_machine_selection_toner', 'awaiting_machine_selection_onsite'):
            options = self._machine_selection_options(partner, session) if partner else []
            if not options:
                return ('No encuentro equipos disponibles en la selección actual. '
                        'Escribe ATRÁS para revisar la solicitud o CANCELAR para salir.')
            title = ('🖨️ *Solicitud de tóner*' if session.current_flow == 'toner'
                     else '🛠️ *Servicio técnico*')
            lines = [title, '', 'Selecciona el número del equipo que necesitas atender:', '']
            for option in options:
                line = '*%s. %s*' % (option['number'], option['model'] or 'Equipo')
                if option['serial']:
                    line += ' | Serie: ' + option['serial']
                lines.append(line)
                if option['area']:
                    lines.append('📍 ' + option['area'])
                lines.append('')
            lines.append(self._flow_navigation_footer(include_back=True))
            return '\n'.join(lines)
        if (step == 'awaiting_service_photo' and session.current_flow == 'onsite'
                and self._get_session_context_safe(session).get('openwa_preloaded_photo')):
            return ('Ya recibimos una fotografía del problema. Escribe *SÍ* para registrar el servicio '
                    'con la foto, *NO* para registrarlo sin foto, o envía otra imagen.')
        # El helper exige contexto interno autenticado. Restaurarlo incluso
        # si la reconstrucción falla; nunca avanzar el estado en esta ruta.
        if partner and session.partner_id == partner and session.active_company_id == partner.whatsapp_active_company_id and partner.whatsapp_active_company_id in self._ai_authorized_companies(partner):
            old = {key: request.env.context.get(key, False) for key in
                   ('sat_openwa_conversation', 'sat_openwa_verified_partner')}
            request.update_context(sat_openwa_conversation=True, sat_openwa_verified_partner=partner.id)
            try:
                prompt = self._flow_pending_step_reply(partner, session)
                if prompt:
                    return prompt
            finally:
                request.update_context(**old)
        return 'Tu solicitud sigue pendiente. Puedes continuar con el paso anterior, escribir ATRÁS o CANCELAR.'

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

    @staticmethod
    def _history_text_safe(text):
        # Conservative exclusion: do not expose links, personal documents,
        # connection credentials or long numbers through the agent history.
        text = str(text or '')
        return not re.search(
            r'https?://|www\.|@|\b\d{6,}\b|'
            r'contrase[ñn]a|password|rustdesk|anydesk|credencial|\bdni\b|\bruc\b|token',
            text, re.I)

    def _business(self,event,partner,intent,answer,analysis,photo=None,calendar=None,rustdesk=None):
        before = self._current_session(partner)
        company = partner.whatsapp_active_company_id
        flow_before = before.current_flow if before else 'none'
        step_before = before.conversation_state if before else 'idle'
        result = self._business_operation(event,partner,intent,answer,analysis,photo,calendar,rustdesk)
        after = self._current_session(partner)
        flow_after = after.current_flow if after else 'none'
        step_after = after.conversation_state if after else 'idle'
        safe_scope = bool(company and company == partner.whatsapp_active_company_id
                          and company in self._ai_authorized_companies(partner)
                          and event.chat_id.partner_id == partner
                          and event.identity_status == 'registered'
                          and (not before or not before.active_company_id or before.active_company_id == company)
                          and (not after or not after.active_company_id or after.active_company_id == company))
        summary = str(analysis or '')[:650] if event.message_type != 'text' else ''
        safe = bool(safe_scope and event.status == 'ready' and not event.ack_human
                    and intent not in ('remote_service', 'human', 'select_company')
                    and not rustdesk and flow_before not in ('remote', 'registration')
                    and flow_after not in ('remote', 'registration')
                    and all(self._history_text_safe(t) for t in (event.message, event.response, summary)))
        effective_intent = intent
        if flow_before == 'none' and flow_after in ('onsite', 'toner', 'remote'):
            effective_intent = {'onsite': 'onsite_service', 'toner': 'toner', 'remote': 'remote_service'}[flow_after]
        event.write({'context_partner_id': partner.id if safe_scope else False,
                     'context_company_id': company.id if safe_scope else False,
                     'flow_before': flow_before, 'step_before': step_before,
                     'flow_after': flow_after, 'step_after': step_after,
                     'ai_intent': effective_intent or 'chat', 'history_safe': safe,
                     'media_summary': summary if safe else False})
        return result

    def _operation_confirmation_is_contextual(self, event, partner, session):
        # Si el cliente hizo otra consulta entre la pregunta operativa y su
        # respuesta SÍ/NO, no ejecutar una confirmación de manera accidental.
        previous = request.env['sat.openwa.event'].sudo().search([
            ('chat_id', '=', event.chat_id.id), ('direction', '=', 'in'),
            ('id', '<', event.id), ('status', '=', 'sent'),
        ], order='id desc', limit=1)
        if not previous:
            return False
        if (previous.context_partner_id != partner
                or previous.context_company_id != partner.whatsapp_active_company_id
                or previous.step_after != session.conversation_state):
            return False
        if previous.ai_intent in ('business_hours', 'billing', 'sales', 'equipment',
                                  'counters', 'status', 'thanks', 'goodbye', 'chat'):
            response = (previous.response or '').casefold()
            # Una re-pregunta explícita del paso actual sí habilita la respuesta.
            return bool(re.search(r'\b(?:responde|escribe|confirmas|confirmar)\b[^.\n]{0,100}\b(?:s[ií]|no)\b', response))
        return True

    def _recent_service_offer(self, event, partner):
        # Solo una oferta inmediatamente anterior, confirmada y de la misma empresa.
        company = partner.whatsapp_active_company_id
        if not company or company not in self._ai_authorized_companies(partner):
            return False
        previous = request.env['sat.openwa.event'].sudo().search([
            ('chat_id', '=', event.chat_id.id), ('direction', '=', 'in'),
            ('id', '<', event.id), ('status', '=', 'sent'),
        ], order='id desc', limit=1)
        return bool(previous and previous.context_partner_id == partner
                    and previous.context_company_id == company
                    and previous.identity_status == 'registered'
                    and previous.write_date and previous.write_date >= fields.Datetime.now()-timedelta(minutes=30)
                    and previous.ai_intent == 'onsite_service'
                    and (previous.response or '').startswith('Recibí tu archivo. ¿Deseas solicitar un servicio técnico?'))

    def _onsite_customer_description(self, text):
        # Texto original del cliente; no usar OCR ni inventar diagnósticos.
        # La clasificación semántica decide si es un reporte; este helper solo
        # Evita guardar órdenes, saludos, confirmaciones o texto vacío como falla.
        original = str(text or '').strip()
        normalized = ''.join(c for c in unicodedata.normalize('NFKD', original.casefold())
                             if not unicodedata.combining(c))
        normalized = re.sub(r'[^a-z0-9 ]+', ' ', normalized)
        normalized = ' '.join(normalized.split())
        if not (4 <= len(original) <= 1500) or not re.search(r'[a-z]', normalized):
            return False
        if original.startswith('[') or self._is_navigation_command_safe(original):
            return False
        if normalized in {'si', 'no', 'gracias', 'hola', 'buenos dias', 'buenas tardes',
                          'buenas noches', 'area tecnica', 'servicio tecnico', 'soporte tecnico',
                          'tecnico', 'confirmo', 'continuar', 'retomar', 'continuemos'}:
            return False
        if re.fullmatch(r'(?:por favor |quiero |necesito |quisiera |solicito |deseo |me gustaria )?(?:registrar |solicitar |pedir )?(?:un |una |el |la )?(?:servicio tecnico|visita tecnica|tecnico|mantenimiento|soporte tecnico)(?: por favor)?', normalized):
            return False
        if re.match(r'^(?:no quiero|no necesito|no deseo|no solicito|no registrar)\b', normalized):
            return False
        return original

    def _onsite_issue_description(self, text):
        """Reconoce una falla explícita declarada por el cliente, no por OCR."""
        original = str(text or '').strip()
        if not (4 <= len(original) <= 1500):
            return False
        normalized = ''.join(c for c in unicodedata.normalize('NFKD', original.casefold())
                             if not unicodedata.combining(c))
        print_topic = re.search(r'\b(?:impresion(?:es)?|imprim\w*|impresora\w*|fotocopia\w*|copia\w*|hoja\w*|papel|equipo|maquina)\b', normalized)
        defect = re.search(r'\b(?:manch\w*|ray\w*|borros\w*|suci\w*|lineas?|bandas?|palid\w*|atasc\w*|arrug\w*|defect\w*|falla\w*|error\w*|no funciona|no sale\w*)\b', normalized)
        direct = re.search(r'\b(?:no imprime|no copia|no escanea|atasco de papel|atasca papel|impresiones manchadas)\b', normalized)
        quality = re.search(r'\b(?:negro|color|colores|toner|impresion(?:es)?)\b.{0,50}\b(?:palid\w*|muy clar\w*|mas clar\w*|desvanecid\w*|tenue\w*|sin intensidad|no sale\w*)\b', normalized)
        if (direct or (print_topic and defect) or quality) and self._onsite_customer_description(original):
            return original
        return False

    def _business_operation(self,event,partner,intent,answer,analysis,photo=None,calendar=None,rustdesk=None):
        chat=event.chat_id
        companies = self._ai_authorized_companies(partner)
        if partner.whatsapp_active_company_id and partner.whatsapp_active_company_id not in companies:
            return self._ready(event, 'La empresa activa no está autorizada para este contacto. Solicita atención para verificar tu registro.')
        current=self._current_session(partner)
        if current and current.current_flow!='none' and current.is_conversation_expired():
            current.reset_conversation(reason='expired')
        route = self._conversation_route(event, current)
        active = bool(current and current.current_flow != 'none' and current.conversation_state != 'idle')
        context = self._get_session_context_safe(current)
        pending_human = bool(context.get('pending_human_confirmation'))
        # Es una intención declarada en el texto/caption original del evento,
        # no una sugerencia de Gemini ni texto visible dentro de la imagen.
        original_description = self._onsite_customer_description(event.message)
        explicit_issue = self._onsite_issue_description(event.message)
        can_start = bool(not active and not pending_human
                         and event.message_type in ('text', 'image')
                         and (event.message_type != 'text' or route['route'] not in ('command','menu_option','social'))
                         and partner.whatsapp_can_create_ticket_effective
                         and partner.whatsapp_active_company_id
                         and partner.whatsapp_active_company_id in companies
                         and not partner.whatsapp_requires_company_selection)
        # Gemini puede identificar una falla expresada con cualquier vocabulario.
        # Iniciar el borrador no equivale a confirmar/crear un ticket.
        offered = bool(can_start and event.message_type == 'text'
                       and self._is_yes(event.message or '') and self._recent_service_offer(event, partner))
        initial_issue = original_description if (explicit_issue or intent == 'onsite_service') else False
        initial_onsite = bool(can_start and (initial_issue or offered))
        company_wait = bool(active and current.current_flow == 'registration'
                            and current.conversation_state == 'awaiting_company_selection')
        needs_company = bool(company_wait or partner.whatsapp_requires_company_selection
                             or not partner.whatsapp_active_company_id)
        deferred_intent = False
        if (needs_company and (not active or company_wait) and not pending_human
                and partner.whatsapp_can_create_ticket_effective
                and event.message_type in ('text', 'image')):
            if initial_issue and route['route'] not in ('command','menu_option','social'):
                deferred_intent = 'onsite_service'
            elif event.message_type == 'text':
                candidate = route.get('intent') if route['route'] == 'menu_option' else intent
                if candidate in ('onsite_service','toner') and route['route'] not in ('command','social'):
                    deferred_intent = candidate
            pending = context.get('openwa_pending_company_operation') or {}
            if (deferred_intent and pending.get('intent') and pending['intent'] != deferred_intent
                    and pending.get('chat_id') == chat.id):
                return self._ready(event, 'Tenemos una solicitud pendiente de selección de empresa. Elige la empresa o escribe CANCELAR para iniciar otra.')
        if initial_onsite:
            intent = 'onsite_service'
        elif deferred_intent:
            intent = deferred_intent
        if (active and current.current_flow in ('onsite', 'toner')
                and current.active_company_id == partner.whatsapp_active_company_id
                and partner.whatsapp_active_company_id in companies
                and partner.whatsapp_can_create_ticket_effective):
            # También las preguntas independientes mantienen vivo el borrador.
            current.touch()
        selection_index = False
        if event.message_type == 'text':
            if (active and current.current_flow in ('onsite', 'toner')
                    and (current.conversation_state.endswith('confirmation')
                         or current.conversation_state == 'awaiting_service_photo')
                    and (self._is_yes(event.message or '') or self._is_no(event.message or ''))
                    and not self._operation_confirmation_is_contextual(event, partner, current)):
                return self._ready(event, 'Antes de registrar tu solicitud, confirmemos el paso pendiente.\n\n'
                                   + self._pending_prompt(current, event, partner))
            if (active and route['route'] not in ('command','menu_option','social')
                    and current.conversation_state in ('awaiting_machine_selection_toner', 'awaiting_machine_selection_onsite')
                    and not pending_human and intent in (
                        'flow_input', 'onsite_service' if current.current_flow == 'onsite' else 'toner')):
                selection_index = self._contextual_machine_index(partner, current, event.message)
                if selection_index:
                    intent = 'flow_input'
            if (active and current.current_flow == 'onsite'
                    and current.conversation_state == 'awaiting_service_description'
                    and (explicit_issue or (intent == 'onsite_service' and original_description))
                    and route['route'] not in ('command','menu_option','social')):
                intent = 'flow_input'
            elif (active and current.current_flow == 'onsite'
                    and current.conversation_state == 'awaiting_service_photo'
                    and context.get('openwa_preloaded_photo')
                    and (self._is_yes(event.message or '') or self._is_no(event.message or ''))):
                intent = 'flow_input'
            elif initial_onsite or deferred_intent:
                intent = deferred_intent or 'onsite_service'
            elif route['route'] in ('command','menu_option','social'):
                intent = route['intent']
            elif route['route'] == 'flow_input':
                intent = 'flow_input'
            elif (active or pending_human) and (self._is_yes(event.message) or self._is_no(event.message)):
                intent = 'flow_input'
            if intent == 'menu':
                if company_wait:
                    intent = 'flow_input'
                elif active or pending_human:
                    return self._ready(event, 'Tienes una solicitud pendiente. Puedes continuarla, escribir CANCELAR o preguntar directamente por otro tema.')
                else:
                    return self._ready(event, '*Menú de atención*\n\n*1.* 🖨️ Solicitar tóner\n*2.* 🛠️ Servicio técnico\n*3.* 💻 Asistencia remota\n*4.* 👨‍🔧 Hablar con un técnico\n*5.* 🏢 Consultar o cambiar empresa\n\nSelecciona una opción o cuéntame qué necesitas.')
            if intent == 'business_hours':
                return self._ready(event, self._calendar_answer(calendar))
            if intent in ('sales','billing'):
                name = 'sales_contact' if intent == 'sales' else 'billing_contact'
                label = 'ventas' if intent == 'sales' else 'facturación'
                text = self._render_template(name, partner=partner, session=current,
                    fallback='Por el momento no tengo confirmado el contacto de '+label+'. Puedo orientarte para comunicarte con un asesor.')
                return self._ready(event, text)
            if intent in ('equipment','counters','status'):
                return self._ready(event, self._query(partner,intent))
            if intent in ('thanks','goodbye'):
                candidate = request.env['whatsapp.auto.response'].sudo()._conversation_auto_candidate(
                    event.message, partner=partner, session=current, pending_confirmation=pending_human)
                return self._ready(event, candidate.get('response') or ('¡Con mucho gusto!' if intent=='thanks' else '¡Hasta pronto!'))
            if intent == 'resume':
                return self._ready(event, self._pending_prompt(current,event,partner))
            if intent == 'select_company':
                if active or pending_human:
                    return self._ready(event, 'Para cambiar de empresa, termina o cancela primero la solicitud pendiente.')
                companies = self._ai_authorized_companies(partner)
                if len(companies) == 1:
                    return self._ready(event, 'Tu empresa autorizada es: '+companies.name)
                identifiers = {'phone':chat.phone or partner.whatsapp_number,'jid':partner.whatsapp_jid,'lid':chat.lid or partner.whatsapp_lid,'raw_jid':event.address}
                session = self._get_or_create_session(partner, identifiers)
                return self._ready(event, self._company_selection_message(partner,session))
            if intent in ('human','remote_service') and not self._compute_business_status().get('is_open'):
                calendar_now = self._get_conversation_calendar_context(include_next=True)
                return self._ready(event, 'Por el momento no contamos con atención inmediata. Puedes registrar una solicitud de servicio técnico.\n\n'+self._format_conversation_calendar(calendar_now))
            if intent == 'remote_service' and active and current.current_flow == 'remote':
                return self._ready(event, self._remote_missing_reply(context))
            if intent in ('toner','onsite_service','remote_service') and (active or pending_human) and not deferred_intent:
                same_flow = {'toner': 'toner', 'onsite_service': 'onsite',
                             'remote_service': 'remote'}.get(intent)
                if active and current.current_flow == same_flow and not pending_human:
                    return self._ready(event, self._pending_prompt(current, event, partner))
                return self._ready(event, 'Tienes una solicitud en curso. Si deseas iniciar otra, escribe CANCELAR primero. Puedes seguir consultándome otros temas sin perder tu solicitud.')
            if intent == 'chat' and partner.whatsapp_requires_company_selection and re.fullmatch(r'[0-9]+', (event.message or '').strip()):
                intent = 'flow_input'
            if intent == 'chat' and not self._is_navigation_command_safe(event.message or ''):
                if active and not pending_human and (not answer or answer.strip() in
                        ('¿En qué puedo ayudarte?', '¿En qué podemos ayudarte?', 'Tu solicitud sigue pendiente. Podemos continuarla o puedo ayudarte con otra consulta.')):
                    return self._ready(event, self._pending_prompt(current, event, partner))
                # Las preguntas no son entradas del flujo; no afirmar datos operativos sin consulta.
                if not answer or re.search(r'https?://|\b(?:ticket|solicitud|pedido)\s+(?:cread[oa]|registrad[oa]|confirmad[oa])',answer,re.I):
                    answer = '¿En qué puedo ayudarte?'
                return self._ready(event,answer)
            if intent == 'back' and not self._is_flow_back_command(event.message or ''):
                return self._ready(event, 'Escribe ATRÁS para regresar al paso anterior.')
            if intent == 'cancel' and not self._is_flow_cancel_command(event.message or ''):
                return self._ready(event, 'Para cancelar la solicitud en curso, escribe CANCELAR.')
            if intent == 'flow_input' and (pending_human or (active and current.conversation_state.endswith('confirmation'))) and not (self._is_yes(event.message) or self._is_no(event.message)):
                return self._ready(event, 'Para confirmar este paso responde SÍ o NO.')
            if intent == 'flow_input' and not (active or pending_human or partner.whatsapp_requires_company_selection):
                return self._ready(event, '¿A qué solicitud u opción te refieres? Puedes escribir MENU para ver las opciones.')
            if (intent == 'flow_input' and active and not pending_human
                    and current.conversation_state in ('awaiting_machine_selection_toner',
                                                       'awaiting_machine_selection_onsite')
                    and not self._is_no(event.message or '')
                    and (event.message or '').strip().lower() not in ('link', 'enlace', 'url', 'formulario')):
                raw = str(selection_index) if selection_index else (event.message or '').strip()
                indices = self._parse_menu_indices(raw)
                options = self._machine_selection_options(partner, current)
                if not indices or not set(indices).issubset({opt['number'] for opt in options}):
                    return self._ready(event, 'Para evitar registrar una solicitud en el equipo equivocado, selecciona un equipo a la vez.\n\n'
                                       + self._pending_prompt(current, event, partner))
        # No tratar una transcripción/imagen/archivo como consentimiento de registro.
        photo_step=bool(current and current.current_flow=='onsite' and current.conversation_state=='awaiting_service_photo' and not current.is_conversation_expired())
        remote_photo_step=bool(current and current.current_flow=='remote' and current.conversation_state=='awaiting_anydesk_code' and context.get('remote_provider')=='rustdesk' and not current.is_conversation_expired())
        photo_ok=False
        mime=encoded=None
        if (photo_step or remote_photo_step or initial_onsite or deferred_intent == 'onsite_service') and event.message_type=='image' and isinstance(photo,dict):
            mime=photo.get('mime'); encoded=photo.get('data')
            if mime in ('image/jpeg','image/png','image/webp') and isinstance(encoded,str) and len(encoded)<=7_000_000:
                try:
                    raw=base64.b64decode(encoded,validate=True)
                    photo_ok=bool(raw and (mime=='image/jpeg' and raw.startswith(b'\xff\xd8\xff') or mime=='image/png' and raw.startswith(b'\x89PNG\r\n\x1a\n') or mime=='image/webp' and raw[:4]==b'RIFF' and raw[8:12]==b'WEBP'))
                except (ValueError,binascii.Error): pass
        # El estado de Odoo prevalece sobre la clasificación visual de Gemini.
        # Una fotografía solicitada es evidencia, no una consulta de facturación.
        if photo_step and event.message_type != 'text':
            if event.message_type != 'image' or not photo_ok:
                return self._ready(event, '📷 No pude recuperar una imagen válida del problema. Reenvíala o escribe *NO* para continuar sin foto.')
            intent = 'flow_input'
        if remote_photo_step and event.message_type != 'text':
            if not partner.whatsapp_allow_human_transfer:
                return self._ready(event, 'Tu contacto no tiene autorización para solicitar soporte remoto.')
            if not self._compute_business_status().get('is_open'):
                return self._ready(event, self._remote_unavailable_reply(partner, current))
            if not photo_ok:
                return self._ready(event, '📷 Envíanos una captura legible de RustDesk o escribe los datos de conexión.')
            # Un archivo no autoriza otras operaciones; solo continúa el flujo remoto activo.
            intent = 'flow_input'
        if event.message_type != 'text' and not photo_ok and not initial_onsite and not deferred_intent:
            info = analysis.strip()[:650] if isinstance(analysis,str) else ''
            if active and current.current_flow == 'onsite':
                return self._ready(event, self._pending_prompt(current, event, partner))
            if event.message_type == 'image' and (intent == 'billing' or re.search(r'facturaci[oó]n', answer or '', re.I)):
                caption = (event.message or '').lower()
                if not re.search(r'\b(?:facturaci[oó]n|factura\w*|boleta\w*|comprobante\w*|pago\w*)\b', caption):
                    return self._ready(event, 'Recibí tu imagen. ¿La envías por un problema de impresión o necesitas consultar sobre el documento?')
            if intent == 'chat' and answer and self._history_text_safe(answer) and not re.search(r'\b(?:registrad[oa]|cread[oa]|confirmad[oa]|enviad[oa]|programad[oa])\b', answer, re.I):
                return self._ready(event, answer)
            if intent in ('toner', 'onsite_service', 'remote_service') and not active and not pending_human:
                label = {'toner': 'una solicitud de tóner', 'onsite_service': 'un servicio técnico', 'remote_service': 'asistencia remota'}[intent]
                return self._ready(event, 'Recibí tu archivo. ¿Deseas solicitar ' + label + '? Indícamelo por texto para continuar.')
            prompt = self._pending_prompt(current, event, partner) if active else '¿En qué puedo ayudarte con este archivo?'
            return self._ready(event, 'Recibí tu archivo. ' + ('Interpretación automática: '+info+'\n\n' if info and self._history_text_safe(info) else '') + prompt)
        if photo_step and not photo_ok and not self._is_no(event.message or '') and not (
                context.get('openwa_preloaded_photo') and self._is_yes(event.message or '')
                ) and not self._is_navigation_command_safe(event.message or '') and intent!='human':
            return self._ready(event,'Envía una foto del problema o escribe NO si deseas registrar el servicio sin foto.')
        if intent=='human':
            if not partner.whatsapp_allow_human_transfer:
                return self._ready(event,'Tu perfil no tiene habilitada la derivación automática. Comunícate con el responsable de tu empresa.')
            self._take(chat,partner,'Solicitud de atención humana')
            return self._ready(event,'Tu conversación quedó derivada al equipo de atención. El asistente automático queda en pausa; un trabajador podrá continuar según disponibilidad.',True)
        if current and current.current_flow!='none' and self._is_flow_cancel_command(event.message or ''):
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
                    current.touch(intent='toner')
                    return self._ready(event, error + '\n\nEscribe *ATRÁS* para corregir los datos o *CANCELAR* para salir.')
        elif intent in ('equipment','counters','status'):
            return self._ready(event,self._query(partner,intent))
        elif intent in ('toner','onsite_service') and not partner.whatsapp_can_create_ticket_effective:
            return self._ready(event,'Tu contacto no tiene autorización para registrar solicitudes.')
        elif intent=='remote_service' and not partner.whatsapp_allow_human_transfer:
            return self._ready(event,'Tu contacto no tiene autorización para solicitar soporte remoto.')
        elif intent in ('chat','cancel') and not self._is_navigation_command_safe(event.message or '') and not (current and self._get_session_context_safe(current).get('pending_human_confirmation')) and not partner.whatsapp_requires_company_selection:
            # No confiar en el modelo para ejecutar acciones. Solo redacta conversación general.
            if not answer or re.search(r'https?://|\b(?:ticket|solicitud|pedido)\s+(?:cread[oa]|registrad[oa]|confirmad[oa])',answer,re.I):
                answer='¿En qué podemos ayudarte? Puedo orientarte sobre tóner, servicio técnico, equipos alquilados o atención humana.'
            return self._ready(event,answer)
        # Motor SAT existente: empresa, menús, colores, contómetros, evidencias y confirmación.
        identifiers={'phone':chat.phone or partner.whatsapp_number,'jid':partner.whatsapp_jid,'lid':chat.lid or partner.whatsapp_lid,'raw_jid':event.address}
        payload={'message':event.message or '', 'message_type':'text', 'external_message_id':'openwa:'+event.session_key+':'+event.message_key,'ai_provider':'gemini','ai_intent':intent if intent in ('toner','onsite_service','remote_service','business_hours','billing','sales') else False,'ai_confidence':1.0}
        verified_rustdesk = False
        if photo_ok:
            payload.update({'message_type':'image','media_type':'image','media_mimetype':mime,'filename':'evidencia-whatsapp','media_id':event.message_key})
            if remote_photo_step and isinstance(rustdesk, dict):
                # Contrato del analizador autenticado, vinculado al evento por token.
                # Nunca aceptar estos datos desde el texto o caption del cliente.
                if rustdesk.get('is_rustdesk') is True and rustdesk.get('readable') is True:
                    verified_rustdesk = {'is_rustdesk': True, 'readable': True,
                                         'id': self._remote_valid_id(rustdesk.get('id')) or None,
                                         'password': self._remote_valid_password(rustdesk.get('password')) or None}
        request.update_context(sat_openwa_conversation=True, sat_openwa_verified_partner=partner.id, sat_openwa_photo_data=encoded if photo_ok else False, sat_openwa_photo_mime=mime if photo_ok else False, sat_openwa_rustdesk_analysis=verified_rustdesk, sat_openwa_created_toner=False, sat_openwa_customer_id=False, sat_openwa_initial_onsite=bool(initial_onsite or deferred_intent == 'onsite_service'), sat_openwa_deferred_intent=deferred_intent, sat_openwa_chat_id=chat.id, sat_openwa_verified_operation=(intent if route['route'] == 'menu_option' and intent in ('toner','onsite_service','remote_service') else False), sat_openwa_selection_index=selection_index if intent == "flow_input" else False)
        created_toner=False
        try:
            result=self._process_whatsapp_conversation('/sat/whatsapp/process',payload,identifiers,start_ts=time.time())
            created_toner=request.env.context.get('sat_openwa_created_toner')
        finally:
            request.update_context(sat_openwa_conversation=False, sat_openwa_verified_partner=False, sat_openwa_photo_data=False, sat_openwa_photo_mime=False, sat_openwa_rustdesk_analysis=False, sat_openwa_customer_id=False, sat_openwa_created_toner=False, sat_openwa_initial_onsite=False, sat_openwa_deferred_intent=False, sat_openwa_chat_id=False, sat_openwa_verified_operation=False, sat_openwa_selection_index=False)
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
            if rec and enabled:
                try:
                    with request.env.cr.savepoint():
                        url = rec.get_customer_tracking_url()
                    if url:
                        reply += '\n\nSeguimiento: ' + url
                except Exception:
                    _logger.exception('[SAT-OPENWA-AI] No se pudo generar enlace de seguimiento solicitud=%s', rec.id)
        return self._ready(event,reply,ack)

    def _reserve(self,event):
        if event.status!='ready' or event.revision!=event.chat_id.revision:
            return {'ok':True,'route':'stop'}
        chat=event.chat_id
        partner,state=self._strict_partner(chat,(chat.phone or '',chat.phone+'@c.us' if chat.phone else '',chat.lid or ''))
        if event.ack_human:
            allowed=(state=='not_found' and not chat.partner_id and chat.anonymous_human and bool(chat.phone)) or (state=='ok' and partner==chat.partner_id and self._permissions(partner) and partner.whatsapp_human_mode and not partner.whatsapp_human_by_id)
        elif event.identity_status == 'registration_reply':
            # Excepción limitada a respuestas deterministas de registro.
            # La identidad se vuelve a validar antes de cada envío.
            allowed = bool(not chat.anonymous_human and (
                (state == 'not_found' and not chat.partner_id and bool(chat.phone))
                or (state == 'ok' and partner and partner == chat.partner_id
                    and self._permissions(partner) and not partner.whatsapp_human_mode)
            ))
        else:
            allowed=bool(self._validate_event(event))
        Event=request.env['sat.openwa.event'].sudo()
        cutoff=fields.Datetime.now()-timedelta(seconds=90)
        pending=Event.search_count([('chat_id','=',chat.id),('direction','=','in'),
                                    ('status','=','reserved'),('write_date','>',cutoff)])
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
                            intent=data.get('intent') if isinstance(data.get('intent'), str) and data['intent'] in INTENTS else 'chat'
                            answer=data.get('answer') if isinstance(data.get('answer'),str) else ''
                            analysis=data.get('analysis') if isinstance(data.get('analysis'),str) else ''
                            try:
                                with request.env.cr.savepoint():
                                    result = self._business(event, partner, intent, answer[:2000], analysis[:2000], data.get('photo'), data.get('calendar'), data.get('rustdesk'))
                            except Exception:
                                _logger.exception('[SAT-OPENWA-AI] Operación fallida: dispatch | event=%s intent=%s', event.id, intent)
                                # Se ha revertido el negocio; comprobar nuevamente identidad y permisos.
                                event.invalidate_recordset()
                                if self._validate_event(event):
                                    result = self._ready(event, '⚠️ En este momento no pudimos procesar tu solicitud. Por favor, inténtalo nuevamente o solicita atención con un asesor.')
                                else:
                                    event.write({'status': 'ignored'})
                                    result = {'ok': True, 'route': 'stop'}
                else:
                    raise ValueError('invalid_operation')
                return self._ai_response(result)
        except ValueError as e:
            return self._ai_response({'ok':False,'route':'stop','code':str(e)},400)
        except Exception:
            _logger.exception('[SAT-OPENWA-AI] Operación fallida: %s',op)
            return self._ai_response({'ok':False,'route':'stop','code':'INTERNAL_ERROR'},500)
