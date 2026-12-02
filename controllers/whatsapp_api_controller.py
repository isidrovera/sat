# -*- coding: utf-8 -*-

import json
import logging
import time

from odoo import http
from odoo.http import request

from .whatsapp_partner_mixin import WhatsAppPartnerMixin
from .whatsapp_context_mixin import WhatsAppContextMixin
from .whatsapp_message_mixin import WhatsAppMessageMixin
from .whatsapp_machine_mixin import WhatsAppMachineMixin
from .whatsapp_intent_mixin import WhatsAppIntentMixin
from .whatsapp_flow_mixin import WhatsAppFlowMixin
from .whatsapp_toner_mixin import WhatsAppTonerMixin
from .whatsapp_onsite_mixin import WhatsAppOnsiteMixin
from .whatsapp_remote_mixin import WhatsAppRemoteMixin
from .whatsapp_endpoint_mixin import WhatsAppEndpointMixin
from .whatsapp_process_mixin import WhatsAppProcessMixin


_logger = logging.getLogger(__name__)


class WhatsAppPartnerApiController(
    WhatsAppPartnerMixin,
    WhatsAppContextMixin,
    WhatsAppMessageMixin,
    WhatsAppMachineMixin,
    WhatsAppIntentMixin,
    WhatsAppFlowMixin,
    WhatsAppTonerMixin,
    WhatsAppOnsiteMixin,
    WhatsAppRemoteMixin,
    WhatsAppEndpointMixin,
    WhatsAppProcessMixin,
    http.Controller,
):
    """
    API central WhatsApp para n8n / Baileys.

    Este archivo queda como controlador principal y orquestador.

    No debe contener lógica pesada de:
    - Identificación avanzada de contacto.
    - Registro DNI/RUC.
    - Horario/calendario/saludos.
    - Sesiones, mensajes, media, outbox.
    - Intenciones.
    - Flujos de tóner, servicio presencial o remoto.

    Esa lógica se divide en mixins dentro de controllers/.

    Archivos usados por este controlador:

    1) whatsapp_partner_mixin.py
       Maneja:
       - _only_digits
       - _clean_phone
       - _normalize_jid
       - _is_lid
       - _is_normal_whatsapp_jid
       - _phone_from_jid
       - _resolve_identifier_phone
       - _resolve_identifier_jid
       - _resolve_identifier_lid
       - _resolve_identifier_raw_jid
       - _extract_identifiers
       - _has_any_identifier
       - _get_latam_doc_type
       - _get_dni_type
       - _get_ruc_type
       - _run_partner_document_autoload
       - _prepare_partner_whatsapp_values
       - _find_partner_by_phone
       - _find_partner_by_identifiers
       - _update_partner_identifiers
       - _register_dni_inline
       - _register_ruc_inline
       - _company_selection_message
       - _continue_company_selection

    2) whatsapp_context_mixin.py
       Maneja:
       - _render_template
       - _get_status_template_name
       - _build_suggested_message
       - _get_greeting_message
       - _now_lima
       - _get_today_business_hours
       - _compute_business_status
       - _get_applies_to

    3) whatsapp_message_mixin.py
       Maneja:
       - _get_or_create_session
       - _create_media_from_payload
       - _record_whatsapp_message
       - _create_outbox
       - _emit_bot_reply
       - _safe_json_dict

    4) whatsapp_machine_mixin.py
       Maneja:
       - _get_base_url
       - _get_toner_url
       - _get_service_url
       - _field_exists
       - _get_machine_label
       - _record_matches_partner_company
       - _get_partner_machines
       - _build_machine_menu
       - _get_context_machine
       - _parse_menu_index
       - _is_yes
       - _is_no
       - _looks_like_dni
       - _looks_like_ruc
       - _looks_like_anydesk
       - _safe_model_create

    5) whatsapp_intent_mixin.py
       Maneja:
       - _detect_intent
       - _execute_intent_action
       - _build_main_menu_text

    6) whatsapp_flow_mixin.py
       Maneja:
       - _continue_active_flow

    7) whatsapp_toner_mixin.py
       Maneja:
       - _start_toner_flow
       - _continue_toner_flow
       - helpers internos de tóner

    8) whatsapp_onsite_mixin.py
       Maneja:
       - _start_onsite_flow
       - _continue_onsite_flow
       - _create_service_ticket

    9) whatsapp_remote_mixin.py
       Maneja:
       - _start_remote_flow
       - _continue_remote_flow

    10) whatsapp_endpoint_mixin.py
        Maneja endpoints auxiliares existentes:
        - /sat/whatsapp/profile
        - /sat/whatsapp/intent
        - /sat/whatsapp/template/render
        - /sat/whatsapp/message/out
        - /sat/whatsapp/outbox/pending
        - /sat/whatsapp/human/take
        - /sat/whatsapp/human/release

    11) whatsapp_process_mixin.py
        Maneja:
        - _process_whatsapp_conversation

        Esta función contiene el cuerpo interno del proceso central
        de /sat/whatsapp/process.
    """

    # ==========================================================
    # Helpers base del controlador principal
    # ==========================================================
    def _get_json_payload(self):
        try:
            if hasattr(request, "get_json_data"):
                return request.get_json_data() or {}
        except Exception:
            pass

        try:
            return request.jsonrequest or {}
        except Exception:
            return {}

    def _json_error(self, message, code="ERROR", status=200, extra=None):
        data = {
            "ok": False,
            "code": code,
            "status": status,
            "message": message,
        }
        if extra:
            data.update(extra)
        return data

    def _check_token(self):
        token = request.env["ir.config_parameter"].sudo().get_param(
            "sat.whatsapp_api_token"
        )

        if not token:
            _logger.warning(
                "[SAT-WHATSAPP-API] Falta configurar ir.config_parameter: sat.whatsapp_api_token"
            )
            return False

        auth_header = request.httprequest.headers.get("Authorization", "")
        expected = "Bearer %s" % token

        if auth_header != expected:
            _logger.warning("[SAT-WHATSAPP-API] Token inválido o ausente")
            return False

        return True

    def _safe_log_api(
        self,
        endpoint,
        payload,
        response,
        identifiers=None,
        partner=False,
        session=False,
        start_ts=False,
        status="success",
        error_code=False,
        error_message=False,
        source="api",
    ):
        try:
            identifiers = identifiers or {}
            duration_ms = 0
            if start_ts:
                duration_ms = int((time.time() - start_ts) * 1000)

            if "whatsapp.api.log" not in request.env:
                return

            try:
                safe_payload = json.loads(json.dumps(payload or {}, default=str))
            except Exception:
                safe_payload = {}

            try:
                safe_response = json.loads(json.dumps(response or {}, default=str))
            except Exception:
                safe_response = {}

            request.env["whatsapp.api.log"].sudo().create({
                "name": endpoint,
                "endpoint": endpoint,
                "method": request.httprequest.method,
                "phone": identifiers.get("phone") or False,
                "jid": identifiers.get("jid") or False,
                "lid": identifiers.get("lid") or False,
                "raw_jid": identifiers.get("raw_jid") or False,
                "partner_id": partner.id if partner else False,
                "session_id": session.id if session else False,
                "request_payload": safe_payload,
                "response_payload": safe_response,
                "status": status,
                "error_code": error_code or False,
                "error_message": error_message or False,
                "duration_ms": duration_ms,
                "source": source or "api",
            })
        except Exception:
            _logger.exception("[SAT-WHATSAPP-API] No se pudo guardar whatsapp.api.log")

    # ==========================================================
    # Endpoint central: procesar conversación completa
    # ==========================================================
    @http.route("/sat/whatsapp/process", type="jsonrpc", auth="public", methods=["POST"], csrf=False)
    def whatsapp_process(self, **kwargs):
        start_ts = time.time()
        endpoint = "/sat/whatsapp/process"
        payload = self._get_json_payload()
        identifiers = self._extract_identifiers(payload)

        _logger.info(
            "[WA-PROCESS] INICIO | endpoint=%s phone=%s jid=%s lid=%s raw_jid=%s message=%s ai_provider=%s ai_intent=%s ai_confidence=%s",
            endpoint,
            identifiers.get("phone") or False,
            identifiers.get("jid") or False,
            identifiers.get("lid") or False,
            identifiers.get("raw_jid") or False,
            (payload.get("message") or payload.get("text") or payload.get("content") or "")[:300],
            payload.get("ai_provider") or False,
            payload.get("ai_intent") or False,
            payload.get("ai_confidence") or 0,
        )

        if not self._check_token():
            response = self._json_error("No autorizado", "UNAUTHORIZED", 401)

            _logger.warning(
                "[WA-PROCESS] Token inválido | phone=%s jid=%s lid=%s raw_jid=%s",
                identifiers.get("phone") or False,
                identifiers.get("jid") or False,
                identifiers.get("lid") or False,
                identifiers.get("raw_jid") or False,
            )

            self._safe_log_api(
                endpoint,
                payload,
                response,
                identifiers,
                status="unauthorized",
                start_ts=start_ts,
            )
            return response

        if not self._has_any_identifier(identifiers):
            response = self._json_error(
                "Número, JID o LID requerido",
                "IDENTIFIER_REQUIRED",
                400,
            )

            _logger.warning(
                "[WA-PROCESS] Sin identificador válido | identifiers=%s payload_keys=%s",
                identifiers,
                list((payload or {}).keys()),
            )

            self._safe_log_api(
                endpoint,
                payload,
                response,
                identifiers,
                status="error",
                error_code="IDENTIFIER_REQUIRED",
                start_ts=start_ts,
            )
            return response

        try:
            return self._process_whatsapp_conversation(
                endpoint=endpoint,
                payload=payload,
                identifiers=identifiers,
                start_ts=start_ts,
            )
        except Exception as e:
            _logger.exception("[WA-PROCESS] Error general procesando conversación")

            response = self._json_error(
                "Error interno procesando WhatsApp.",
                "PROCESS_ERROR",
                500,
                extra={
                    "error": str(e),
                },
            )

            self._safe_log_api(
                endpoint,
                payload,
                response,
                identifiers,
                status="error",
                error_code="PROCESS_ERROR",
                error_message=str(e),
                start_ts=start_ts,
            )
            return response
    # ==========================================================
    # API empresarial para AI Agent / n8n (consulta y sincronización)
    # No crea sesiones, mensajes ni outbox de WhatsApp.
    # ==========================================================
    def _ai_check_token(self):
        import hmac

        token = request.env['ir.config_parameter'].sudo().get_param('sat.ai_api_token') or ''
        supplied = request.httprequest.headers.get('Authorization', '')
        expected = 'Bearer ' + token
        valid = bool(token and hmac.compare_digest(supplied.encode(), expected.encode()))

        _logger.info(
            '[SAT-AI-AUTH] db=%s | authorization_present=%s | '
            'bearer_present=%s | received_length=%s | expected_length=%s | '
            'configured_token_length=%s | valid=%s | user_agent=%r',
            request.env.cr.dbname,
            bool(supplied),
            supplied.startswith('Bearer '),
            len(supplied),
            len(expected),
            len(token),
            valid,
            request.httprequest.headers.get('User-Agent', '')[:200],
        )
        return valid

    def _ai_response(self, data, status=200):
        return request.make_json_response(data, status=status, headers=[('Cache-Control', 'no-store')])

    def _ai_find_contact(self, chat_id):
        """Consulta estricta, sin modificar el contacto."""
        Partner = request.env['res.partner'].sudo()
        jid, lid = self._ai_identity_jid(chat_id)
        if not jid and not lid:
            return Partner.browse(), 'INVALID_CHAT_ID'
        phone = jid.split('@')[0] if jid else ''
        matches = self._ai_identity_candidates(phone, jid, lid)
        if len(matches) != 1:
            return Partner.browse(), 'AMBIGUOUS_CONTACT' if matches else 'CONTACT_NOT_FOUND'
        matches._whatsapp_lock_human_state()
        matches.invalidate_recordset()
        if not matches.active:
            return Partner.browse(), 'CONTACT_ARCHIVED'
        if matches.whatsapp_blocked or matches.whatsapp_access_level == 'blocked':
            return Partner.browse(), 'CONTACT_BLOCKED'
        stored_number = self._ai_identity_phone(matches.whatsapp_number or '', local_pe=True)
        stored_jid, _ = self._ai_identity_jid(matches.whatsapp_jid or '')
        _, stored_lid = self._ai_identity_jid(matches.whatsapp_lid or '')
        if (matches.whatsapp_number and not stored_number or
                matches.whatsapp_jid and not stored_jid or
                matches.whatsapp_lid and not stored_lid or
                lid and stored_lid and lid != stored_lid or
                stored_number and stored_jid and stored_number != stored_jid.split('@')[0] or
                phone and stored_number and phone != stored_number or
                jid and stored_jid and jid != stored_jid):
            return Partner.browse(), 'IDENTITY_CONFLICT'
        return matches, None

    def _ai_identify(self):
        """Sincronización exclusiva del backend autenticado de n8n.

        resolved_phone/resolved_lid deben provenir de OpenWA para el mismo
        remitente. No exponer este endpoint como herramienta libre de IA.
        """
        if not self._ai_check_token():
            return self._ai_response({'ok': False, 'status': 'error', 'code': 'UNAUTHORIZED'}, 401)
        payload = request.httprequest.get_json(silent=True)
        if not isinstance(payload, dict):
            return self._ai_response({'ok': False, 'status': 'error', 'code': 'INVALID_JSON'}, 400)
        allowed = {'chat_id', 'resolved_phone', 'resolved_lid'}
        if set(payload) - allowed:
            return self._ai_response({'ok': False, 'status': 'error', 'code': 'UNEXPECTED_FIELDS'}, 400)
        if not isinstance(payload.get('chat_id'), str) or any(
                value is not None and (not isinstance(value, str) or len(value) > 80)
                for value in payload.values()):
            return self._ai_response({'ok': False, 'status': 'invalid_identity', 'code': 'INVALID_IDENTITY'}, 400)
        try:
            with request.env.cr.savepoint():
                result = self._ai_identify_and_sync(
                    chat_id=payload['chat_id'],
                    resolved_phone=payload.get('resolved_phone'),
                    resolved_lid=payload.get('resolved_lid'),
                )
            status = result['status']
            http_status = {
                'invalid_identity': 400,
                'identity_conflict': 409,
                'ambiguous': 409,
                'archived': 403,
                'blocked': 403,
                'identity_unresolved': 422,
            }.get(status, 200)
            if http_status != 200:
                result['code'] = status.upper()
            _logger.info('[SAT-AI-IDENTIFY] status=%s updated=%s', status, result.get('updated', False))
            return self._ai_response(result, http_status)
        except Exception:
            _logger.exception('[SAT-AI-IDENTIFY] Error sincronizando contacto')
            return self._ai_response({'ok': False, 'status': 'error', 'code': 'INTERNAL_ERROR'}, 500)

    def _ai_authorized_companies(self, partner):
        # Explicit relationships only; never infer authorization from a name,
        # RUC supplied in chat, or the old active company alone.
        companies = partner.whatsapp_company_ids
        if partner.parent_id and partner.parent_id.is_company:
            companies |= partner.parent_id
        if partner.is_company:
            companies |= partner
        return companies.filtered(lambda p: p.active and p.is_company)

    def _ai_read(self, operation):
        if not self._ai_check_token():
            return self._ai_response({'ok': False, 'code': 'UNAUTHORIZED'}, 401)
        payload = request.httprequest.get_json(silent=True)
        if not isinstance(payload, dict):
            return self._ai_response({'ok': False, 'code': 'INVALID_JSON'}, 400)
        try:
            partner, error = self._ai_find_contact(payload.get('chat_id'))
            if error:
                return self._ai_response({'ok': False, 'code': error}, {
                    'INVALID_CHAT_ID': 400, 'CONTACT_BLOCKED': 403,
                    'CONTACT_ARCHIVED': 403, 'AMBIGUOUS_CONTACT': 409,
                    'IDENTITY_CONFLICT': 409,
                }.get(error, 404))
            companies = self._ai_authorized_companies(partner)
            registered = partner.whatsapp_registration_state == 'registered'
            if operation == 'profile':
                status = ('human_mode' if partner.whatsapp_human_mode else
                          'blocked' if not self._ai_bot_allowed(partner) else
                          'registered' if registered else
                          'incomplete' if partner.whatsapp_registration_state in ('waiting_dni', 'waiting_ruc') else
                          'verification_required')
                result = self._ai_identity_result(status, partner)
                return self._ai_response(result, 403 if status == 'blocked' else 200)
            if partner.whatsapp_human_mode:
                return self._ai_response({'ok': False, 'code': 'HUMAN_MODE'}, 403)
            if not self._ai_bot_allowed(partner):
                return self._ai_response({'ok': False, 'code': 'CONTACT_BLOCKED'}, 403)
            if not registered:
                return self._ai_response({'ok': False, 'code': 'VERIFICATION_REQUIRED'}, 403)
            if operation == 'companies':
                return self._ai_response({'ok': True, 'companies': [{'id': c.id, 'name': c.name} for c in companies]})
            company_id = payload.get('company_id')
            if type(company_id) is not int or company_id not in companies.ids:
                return self._ai_response({'ok': False, 'code': 'COMPANY_SELECTION_REQUIRED' if company_id is None else 'COMPANY_NOT_AUTHORIZED'}, 400 if company_id is None else 403)
            domain = [('cliente_id', '=', company_id), ('estado_alquiler_id', '=', 'alquilada')]
            offset = payload.get('offset', 0)
            if type(offset) is not int or offset < 0 or offset > 10000:
                return self._ai_response({'ok': False, 'code': 'INVALID_OFFSET'}, 400)
            records = request.env['alquiler'].sudo().search(domain, order='id asc', offset=offset, limit=51)
            return self._ai_response({'ok': True, 'equipment': [{
                'id': rec.id, 'model': rec.name.name or '', 'brand': rec.marca or '',
                'serial': rec.serie or '', 'location': rec.ubicacion_instalacion or '',
                'type': rec.tipo_maquina_id or '',
            } for rec in records[:50]], 'has_more': len(records) > 50, 'next_offset': offset + 50 if len(records) > 50 else None})
        except Exception:
            _logger.exception('[SAT-AI] Error en consulta %s', operation)
            return self._ai_response({'ok': False, 'code': 'INTERNAL_ERROR'}, 500)

    @http.route('/sat/ai/identify', type='http', auth='public', methods=['POST'], csrf=False)
    def sat_ai_identify(self, **kwargs):
        return self._ai_identify()

    @http.route('/sat/ai/profile', type='http', auth='public', methods=['POST'], csrf=False)
    def sat_ai_profile(self, **kwargs):
        return self._ai_read('profile')

    @http.route('/sat/ai/companies', type='http', auth='public', methods=['POST'], csrf=False)
    def sat_ai_companies(self, **kwargs):
        return self._ai_read('companies')

    @http.route('/sat/ai/equipment', type='http', auth='public', methods=['POST'], csrf=False)
    def sat_ai_equipment(self, **kwargs):
        return self._ai_read('equipment')


    # ==========================================================
    # Atención humana OpenWA / n8n. Solo backend autenticado.
    # No exponer estas rutas como herramientas libres de Gemini.
    # ==========================================================
    def _ai_bot_allowed(self, partner):
        return bool(partner.active and partner.whatsapp_enabled
                    and not partner.whatsapp_blocked
                    and partner.whatsapp_access_level != 'blocked'
                    and not partner.whatsapp_human_mode
                    and partner.whatsapp_can_use_ai_effective
                    and partner.whatsapp_can_auto_response_effective
                    and partner.whatsapp_allow_odoo_lookup)

    def _ai_human_operation(self, operation):
        if not self._ai_check_token():
            return self._ai_response({'ok': False, 'can_send': False,
                                      'code': 'UNAUTHORIZED'}, 401)
        payload = request.httprequest.get_json(silent=True)
        allowed = {'chat_id', 'reason'} if operation == 'take' else {'chat_id'}
        if (not isinstance(payload, dict) or set(payload) - allowed
                or not isinstance(payload.get('chat_id'), str)
                or len(payload['chat_id']) > 80):
            return self._ai_response({'ok': False, 'can_send': False,
                                      'code': 'INVALID_PAYLOAD'}, 400)
        reason = payload.get('reason')
        if operation == 'take' and reason not in ('customer_request', 'manual_message'):
            return self._ai_response({'ok': False, 'can_send': False,
                                      'code': 'INVALID_REASON'}, 400)
        try:
            with request.env.cr.savepoint():
                # Comparte el orden de bloqueo con /identify y el cron.
                partner, error = self._ai_find_contact(payload['chat_id'])
                if error:
                    return self._ai_response({'ok': False, 'can_send': False,
                                              'code': error}, {
                        'INVALID_CHAT_ID': 400, 'CONTACT_BLOCKED': 403,
                        'CONTACT_ARCHIVED': 403, 'AMBIGUOUS_CONTACT': 409,
                        'IDENTITY_CONFLICT': 409,
                    }.get(error, 404))
                if operation == 'take':
                    if reason == 'customer_request' and not partner.whatsapp_human_mode and (
                            not self._ai_bot_allowed(partner)
                            or not partner.whatsapp_allow_human_transfer):
                        return self._ai_response({'ok': False, 'can_send': False,
                                                  'code': 'TRANSFER_NOT_ALLOWED'}, 403)
                    was_active = bool(partner.whatsapp_human_mode)
                    label = ('Intervención manual WhatsApp' if reason == 'manual_message'
                             else 'Solicitud de atención humana')
                    # La activación es persistente incluso sin un flujo de IA activo.
                    partner.whatsapp_enable_human_mode_api(taken_by_name=label)
                    # Usar los identificadores del contacto ya validado.
                    session = self._get_or_create_session(partner, {
                        'phone': partner.whatsapp_number or False,
                        'jid': partner.whatsapp_jid or False,
                        'lid': partner.whatsapp_lid or False,
                        'raw_jid': payload['chat_id'],
                    })
                    if session.state != 'human':
                        session.action_set_human()
                    Handoff = request.env['whatsapp.handoff'].sudo()
                    handoff = Handoff.search([
                        ('partner_id', '=', partner.id),
                        ('session_id', '=', session.id),
                        ('state', 'in', ['pending', 'assigned', 'open', 'escalated']),
                    ], limit=1)
                    if not handoff:
                        Handoff.create({
                            'partner_id': partner.id,
                            'session_id': session.id,
                            'company_id': partner.whatsapp_active_company_id.id or False,
                            'state': 'open',
                            'taken_by_name': label,
                            'reason': label,
                            'handoff_type': 'manual',
                        })
                    return self._ai_response({'ok': True, 'status': 'human_mode',
                                              'human_mode': True, 'can_send': False,
                                              'newly_activated': not was_active})
                if operation == 'release':
                    partner.action_whatsapp_release_human_mode()
                # Consulta pura: no prolonga el temporizador y no crea sesiones.
                # Por ahora solo se autoriza envío normal a registrados.
                can_send = bool(self._ai_bot_allowed(partner)
                                and partner.whatsapp_registration_state == 'registered')
                status = ('human_mode' if partner.whatsapp_human_mode else
                          'allowed' if can_send else 'blocked')
                return self._ai_response({'ok': True, 'status': status,
                                          'human_mode': bool(partner.whatsapp_human_mode),
                                          'can_send': can_send})
        except Exception:
            _logger.exception('[SAT-AI-HUMAN] Error en operación %s', operation)
            return self._ai_response({'ok': False, 'can_send': False,
                                      'code': 'INTERNAL_ERROR'}, 500)

    @http.route('/sat/ai/human/take', type='http', auth='public', methods=['POST'], csrf=False)
    def sat_ai_human_take(self, **kwargs):
        return self._ai_human_operation('take')

    @http.route('/sat/ai/human/release', type='http', auth='public', methods=['POST'], csrf=False)
    def sat_ai_human_release(self, **kwargs):
        return self._ai_human_operation('release')

    @http.route('/sat/ai/human/status', type='http', auth='public', methods=['POST'], csrf=False)
    def sat_ai_human_status(self, **kwargs):
        return self._ai_human_operation('status')
