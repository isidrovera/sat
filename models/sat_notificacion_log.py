# -*- coding: utf-8 -*-

import json
import logging
from datetime import datetime, date, time, timedelta

import pytz
import re
from uuid import uuid4, uuid5, NAMESPACE_URL

from odoo import api, fields, models, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class SatNotificacionLog(models.Model):
    _name = 'sat.notificacion.log'
    _description = 'Registro de Notificaciones SAT'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'create_date desc, id desc'

    # ==========================================================
    # CAMPOS PRINCIPALES
    # ==========================================================

    name = fields.Char(
        string='Referencia',
        default=lambda self: _('Nueva notificación'),
        copy=False,
        readonly=True,
        tracking=True,
    )

    event_type = fields.Selection(
        [
            ('para_revision', 'Máquina para revisión'),
            ('revision_iniciada', 'Revisión iniciada'),
            ('demora_jefe', 'Alerta demora al jefe'),
            ('demora_asesora', 'Demora notificada a asesora'),
            ('foto_demora', 'Foto de demora'),
            ('finalizacion', 'Finalización de reparación'),
            ('copia_comercial', 'Copia comercial'),
            ('otro', 'Otro'),
        ],
        string='Evento',
        required=True,
        index=True,
        tracking=True,
    )

    state = fields.Selection(
        [
            ('draft', 'Borrador'),
            ('pending', 'Pendiente'),
            ('pending_out_of_hours', 'Pendiente fuera de horario'),
            ('sending', 'Enviando'),
            ('sent', 'Enviado'),
            ('error', 'Error'),
            ('cancelled', 'Cancelado'),
            ('skipped_duplicate', 'Duplicado omitido'),
        ],
        string='Estado',
        default='draft',
        required=True,
        index=True,
        tracking=True,
    )

    # ==========================================================
    # RELACIONES
    # ==========================================================

    maquina_id = fields.Many2one(
        'sat.sat',
        string='Máquina',
        index=True,
        ondelete='set null',
    )

    reparacion_id = fields.Many2one(
        'reparaciones.reparaciones',
        string='Reparación',
        index=True,
        ondelete='set null',
    )

    avance_id = fields.Many2one(
        'reparacion.avance',
        string='Demora / Avance',
        index=True,
        ondelete='set null',
    )

    avance_linea_id = fields.Many2one(
        'reparacion.avance.linea',
        string='Línea de demora',
        index=True,
        ondelete='set null',
    )

    cliente_id = fields.Many2one(
        'res.partner',
        string='Cliente',
        index=True,
        ondelete='set null',
    )

    asesora_user_id = fields.Many2one(
        'res.users',
        string='Asesora',
        index=True,
        ondelete='set null',
    )

    user_id = fields.Many2one(
        'res.users',
        string='Usuario que generó',
        default=lambda self: self.env.user,
        readonly=True,
        index=True,
    )

    # ==========================================================
    # DESTINATARIO
    # ==========================================================

    recipient_type = fields.Selection(
        [
            ('asesora', 'Asesora'),
            ('jefe_area', 'Jefe de área'),
            ('copia_comercial', 'Copia comercial'),
            ('tecnico', 'Técnico'),
            ('interno', 'Interno'),
            ('otro', 'Otro'),
        ],
        string='Tipo de destinatario',
        default='otro',
        required=True,
        index=True,
    )

    recipient_name = fields.Char(
        string='Nombre destinatario',
        tracking=True,
    )

    phone = fields.Char(
        string='Teléfono',
        required=True,
        index=True,
        tracking=True,
    )

    phone_clean = fields.Char(
        string='Teléfono limpio',
        compute='_compute_phone_clean',
        store=True,
        index=True,
    )

    # ==========================================================
    # MENSAJE / MEDIA
    # ==========================================================

    message = fields.Text(
        string='Mensaje',
    )

    is_media = fields.Boolean(
        string='Es media',
        default=False,
        help='Si está activo, se enviará attachment_id como imagen/media.',
    )

    attachment_id = fields.Many2one(
        'ir.attachment',
        string='Adjunto',
        ondelete='set null',
    )

    caption = fields.Text(
        string='Caption',
        help='Texto opcional para enviar junto con la imagen/media.',
    )

    # ==========================================================
    # HORARIO / PROGRAMACIÓN
    # ==========================================================

    respect_business_hours = fields.Boolean(
        string='Respetar horario laboral',
        default=True,
        help='Si está activo, se enviará solo dentro del horario laboral Perú/Lima.',
    )

    force_send = fields.Boolean(
        string='Forzar envío inmediato',
        default=False,
        help='Si está activo, ignora horario laboral.',
    )

    scheduled_date = fields.Datetime(
        string='Fecha programada',
        index=True,
        tracking=True,
    )

    sent_date = fields.Datetime(
        string='Fecha enviada',
        readonly=True,
        index=True,
        tracking=True,
    )

    lima_scheduled_text = fields.Char(
        string='Programado Lima',
        compute='_compute_lima_texts',
    )

    lima_sent_text = fields.Char(
        string='Enviado Lima',
        compute='_compute_lima_texts',
    )

    business_status = fields.Char(
        string='Estado horario al crear',
        readonly=True,
    )

    business_reason = fields.Char(
        string='Motivo horario',
        readonly=True,
    )

    # ==========================================================
    # RESPUESTA OPENWA (campos técnicos históricos conservados)
    # ==========================================================

    gateway_status_code = fields.Integer(
        string='Código HTTP',
        readonly=True,
    )

    gateway_response = fields.Text(
        string='Respuesta OpenWA',
        readonly=True,
    )

    error_message = fields.Text(
        string='Error',
        readonly=True,
        tracking=True,
    )

    retry_count = fields.Integer(
        string='Reintentos',
        default=0,
        readonly=True,
    )

    max_retries = fields.Integer(
        string='Máximo reintentos',
        default=lambda self: self._get_openwa_queue_config()['max_retries'],
    )

    openwa_outcome_unknown = fields.Boolean(
        string='Resultado de envío incierto', default=False, readonly=True, copy=False, index=True,
    )

    openwa_request_key = fields.Char(
        string='Clave de idempotencia OpenWA', default=lambda self: str(uuid4()), readonly=True, copy=False,
    )

    last_attempt_date = fields.Datetime(
        string='Último intento',
        readonly=True,
    )

    # ==========================================================
    # ORIGEN TÉCNICO
    # ==========================================================

    source_model = fields.Char(
        string='Modelo origen',
        index=True,
    )

    source_res_id = fields.Integer(
        string='ID origen',
        index=True,
    )

    unique_key = fields.Char(
        string='Clave única',
        index=True,
        copy=False,
        help='Sirve para evitar duplicados en eventos que solo deben enviarse una vez.',
    )

    note = fields.Text(
        string='Notas internas',
    )

    
    _unique_sat_notification_unique_key = models.Constraint(
        'UNIQUE(unique_key)',
        'Ya existe una notificación con esta clave única.',
    )


    # ==========================================================
    # COMPUTES
    # ==========================================================

    @api.depends('phone')
    def _compute_phone_clean(self):
        for record in self:
            record.phone_clean = record._clean_phone(record.phone)

    @api.depends('scheduled_date', 'sent_date')
    def _compute_lima_texts(self):
        for record in self:
            record.lima_scheduled_text = record._datetime_utc_to_lima_text(record.scheduled_date)
            record.lima_sent_text = record._datetime_utc_to_lima_text(record.sent_date)

    # ==========================================================
    # CREATE
    # ==========================================================

    @api.model_create_multi
    def create(self, vals_list):
        now = fields.Datetime.now()

        for vals in vals_list:
            if vals.get('name', _('Nueva notificación')) == _('Nueva notificación'):
                vals['name'] = self.env['ir.sequence'].sudo().next_by_code(
                    'sat.notificacion.log'
                ) or _('Nueva notificación')

            if not vals.get('scheduled_date'):
                vals['scheduled_date'] = now

            if not vals.get('state') or vals.get('state') == 'draft':
                vals['state'] = 'pending'

            if vals.get('phone'):
                vals['phone'] = str(vals.get('phone')).strip()

            asesora_user_id = vals.get('asesora_user_id')
            if asesora_user_id and not self.env['res.users'].sudo().browse(asesora_user_id).exists():
                _logger.warning(
                    "[SAT NOTIF] asesora_user_id inválido en create: %s. Se guardará vacío.",
                    asesora_user_id,
                )
                vals['asesora_user_id'] = False

        records = super().create(vals_list)

        for record in records:
            try:
                with record.env.cr.savepoint():
                    record._evaluate_initial_schedule()
            except Exception as e:
                _logger.exception(
                    "[SAT NOTIF] Error evaluando horario inicial log ID %s: %s",
                    record.id,
                    e,
                )

        return records

    # ==========================================================
    # HELPERS TELÉFONO
    # ==========================================================

    def _clean_phone(self, phone):
        """Normalización para mostrar y validar; el transporte usa el original."""
        phone = str(phone or '').strip()
        if not phone:
            return ''
        ICP = self.env['ir.config_parameter'].sudo()
        country = str(ICP.get_param('sat.openwa_country_code', '51') or '').strip().lstrip('+')
        contact_suffix = str(ICP.get_param('sat.openwa_contact_suffix', '@c.us') or '').strip()
        group_suffix = str(ICP.get_param('sat.openwa_group_suffix', '@g.us') or '').strip()
        if '@' in phone:
            local, _, domain = phone.rpartition('@')
            suffix = '@' + domain
            if suffix == group_suffix and re.fullmatch(r'[0-9]+(?:-[0-9]+)?', local):
                return phone
            if suffix in (contact_suffix, '@s.whatsapp.net', '@lid') and re.fullmatch(r'[0-9]+', local):
                return local if suffix != '@lid' else phone
            return ''
        if not re.fullmatch(r'\+?[0-9\s().-]+', phone):
            return ''
        digits = re.sub(r'[^0-9]', '', phone)
        international = phone.startswith('+') or digits.startswith('00')
        if digits.startswith('00'):
            digits = digits[2:]
        if len(digits) == 9 and not international:
            if not re.fullmatch(r'[1-9][0-9]{0,2}', country):
                return ''
            digits = country + digits
        return digits if re.fullmatch(r'[1-9][0-9]{6,14}', digits) else ''

    # ==========================================================
    # HELPERS FECHA / LIMA
    # ==========================================================

    def _get_lima_tz(self):
        return pytz.timezone('America/Lima')

    def _now_lima(self):
        return fields.Datetime.now().replace(tzinfo=pytz.utc).astimezone(self._get_lima_tz())

    def _utc_naive_to_lima(self, dt_value):
        if not dt_value:
            return False

        if isinstance(dt_value, str):
            dt_value = fields.Datetime.from_string(dt_value)

        if not dt_value:
            return False

        utc_dt = pytz.utc.localize(dt_value) if dt_value.tzinfo is None else dt_value.astimezone(pytz.utc)
        return utc_dt.astimezone(self._get_lima_tz())

    def _lima_to_utc_naive(self, lima_dt):
        if not lima_dt:
            return False

        lima_tz = self._get_lima_tz()

        if lima_dt.tzinfo is None:
            lima_dt = lima_tz.localize(lima_dt)

        utc_dt = lima_dt.astimezone(pytz.utc)
        return utc_dt.replace(tzinfo=None)

    def _datetime_utc_to_lima_text(self, dt_value):
        lima_dt = self._utc_naive_to_lima(dt_value)
        if not lima_dt:
            return ''
        return lima_dt.strftime('%d/%m/%Y %H:%M')

    def _float_hour_to_time(self, float_hour):
        hour = int(float_hour)
        minute = int(round((float_hour - hour) * 60))

        if minute == 60:
            hour += 1
            minute = 0

        hour = max(0, min(hour, 23))
        minute = max(0, min(minute, 59))

        return time(hour, minute, 0)

    def _datetime_to_float_hour(self, dt_value):
        return dt_value.hour + (dt_value.minute / 60.0) + (dt_value.second / 3600.0)

    # ==========================================================
    # HORARIO LABORAL
    # ==========================================================

    @api.model
    def _get_business_status_lima(self, lima_dt=False):
        """
        Evalúa si una fecha/hora Lima está dentro del horario laboral.

        Prioridad:
        1. Calendario especial whatsapp.calendar.event
        2. Horario normal whatsapp.business.hours

        Retorna:
        {
            is_open: bool,
            reason: str,
            reason_label: str,
            message: str/False,
            display_hours: str,
            source: calendar/business/default
        }
        """
        lima_dt = lima_dt or self._now_lima()

        current_date = lima_dt.date()
        current_hour_float = self._datetime_to_float_hour(lima_dt)

        CalendarEvent = self.env['whatsapp.calendar.event'].sudo()
        BusinessHours = self.env['whatsapp.business.hours'].sudo()

        # 1) Eventos especiales del día
        event = CalendarEvent.search([
            ('event_date', '=', current_date),
            ('active', '=', True),
        ], order='event_type asc, id asc', limit=1)

        if event:
            status = event.evaluate_status(current_hour_float)
            status['source'] = 'calendar'
            return status

        # 2) Horario normal
        day = str(lima_dt.weekday())
        hours = BusinessHours.search([
            ('day_of_week', '=', day),
            ('active', '=', True),
        ], limit=1)

        if hours:
            status = hours.evaluate_status(current_hour_float)
            status['source'] = 'business_hours'
            return status

        # 3) Fallback si no hay configuración
        return {
            'is_open': True,
            'reason': 'no_business_hours_config',
            'reason_label': 'Sin horario configurado',
            'message': False,
            'template_name': False,
            'display_hours': '',
            'period': 'unknown',
            'source': 'default',
        }

    @api.model
    def _get_next_business_datetime_lima(self, start_lima_dt=False):
        """
        Busca la siguiente fecha/hora laboral en Lima.

        Recorre hasta 14 días para evitar bucles.
        Usa la apertura configurada del día si existe.
        """
        start_lima_dt = start_lima_dt or self._now_lima()

        # Empezar un minuto después para evitar quedar en la misma hora cerrada
        candidate = start_lima_dt + timedelta(minutes=1)

        BusinessHours = self.env['whatsapp.business.hours'].sudo()
        CalendarEvent = self.env['whatsapp.calendar.event'].sudo()

        for day_offset in range(0, 14):
            current_day = candidate.date() + timedelta(days=day_offset)

            # Si hay evento cerrado todo el día, saltar
            closed_event = CalendarEvent.search([
                ('event_date', '=', current_day),
                ('active', '=', True),
                ('is_closed', '=', True),
            ], limit=1)

            if closed_event:
                continue

            weekday = str(current_day.weekday())
            hours = BusinessHours.search([
                ('day_of_week', '=', weekday),
                ('active', '=', True),
            ], limit=1)

            if not hours:
                # Si no existe horario configurado, usar 08:30
                open_dt = datetime.combine(current_day, time(8, 30))
                lima_open_dt = self._get_lima_tz().localize(open_dt)
                status = self._get_business_status_lima(lima_open_dt)
                if status.get('is_open'):
                    return lima_open_dt
                continue

            if not hours.is_workday:
                continue

            open_time = self._float_hour_to_time(hours.open_time)
            close_time = self._float_hour_to_time(hours.close_time)

            open_dt = self._get_lima_tz().localize(datetime.combine(current_day, open_time))
            close_dt = self._get_lima_tz().localize(datetime.combine(current_day, close_time))

            # Si es el mismo día y aún estamos dentro del horario, usar candidate
            if current_day == candidate.date():
                if open_dt <= candidate <= close_dt:
                    status = self._get_business_status_lima(candidate)
                    if status.get('is_open'):
                        return candidate

                # Si todavía no abre, usar hora de apertura
                if candidate < open_dt:
                    status = self._get_business_status_lima(open_dt)
                    if status.get('is_open'):
                        return open_dt

            else:
                status = self._get_business_status_lima(open_dt)
                if status.get('is_open'):
                    return open_dt

        # Fallback extremo: siguiente día 08:30 Lima
        fallback = start_lima_dt + timedelta(days=1)
        fallback_dt = datetime.combine(fallback.date(), time(8, 30))
        return self._get_lima_tz().localize(fallback_dt)

    def _evaluate_initial_schedule(self):
        """
        Si respeta horario y está fuera de horario, deja pendiente.
        Si está en horario o force_send, queda pending para envío inmediato.
        """
        for record in self:
            if record.state not in ('pending', 'draft'):
                continue

            if record.force_send or not record.respect_business_hours:
                record.write({
                    'state': 'pending',
                    'business_status': 'Envío inmediato',
                    'business_reason': 'force_send' if record.force_send else 'no_respect_business_hours',
                })
                continue

            now_lima = record._now_lima()
            status = record._get_business_status_lima(now_lima)

            vals = {
                'business_status': status.get('reason_label') or status.get('reason'),
                'business_reason': status.get('reason'),
            }

            if status.get('is_open'):
                vals['state'] = 'pending'
                vals['scheduled_date'] = fields.Datetime.now()
            else:
                next_lima = record._get_next_business_datetime_lima(now_lima)
                vals['state'] = 'pending_out_of_hours'
                vals['scheduled_date'] = record._lima_to_utc_naive(next_lima)

            record.write(vals)

    # ==========================================================
    # CONFIG OPENWA Y COLA
    # ==========================================================

    @api.model
    def _get_openwa_queue_config(self):
        """Parámetros de la cola SAT (no duplica credenciales o endpoints)."""
        ICP = self.env['ir.config_parameter'].sudo()

        def positive_int(key, default, minimum=1):
            try:
                value = int(ICP.get_param(key, str(default)))
                return value if value >= minimum else default
            except (ValueError, TypeError):
                return default

        return {
            'retry_enabled': str(ICP.get_param('sat.openwa_retry_enabled', 'False')).strip().lower()
                             in ('1', 'true', 'yes', 'on', 'si', 'sí'),
            'retry_interval': positive_int('sat.openwa_retry_interval', 60),
            'max_retries': positive_int('sat.openwa_max_retries', 5, minimum=0),
            'batch_size': positive_int('sat.openwa_batch_size', 20),
        }

    # ==========================================================
    # ENVÍO CENTRALIZADO OPENWA
    # ==========================================================

    def _get_openwa_request_key(self):
        self.ensure_one()
        if self.openwa_request_key:
            return self.openwa_request_key
        # Clave estable para registros históricos anteriores a este campo.
        db = self.env.cr.dbname
        key = str(uuid5(NAMESPACE_URL, f'sat.notificacion.log:{db}:{self.id}'))
        self.write({'openwa_request_key': key})
        return key

    def _send_text_message(self):
        self.ensure_one()
        result = self.env['ticket.alquiler'].send_whatsapp_message(
            self.phone, self.message or '',
            request_key=self._get_openwa_request_key(),
        )
        return self._process_gateway_response(result)

    def _send_media_message(self):
        self.ensure_one()
        if not self.attachment_id:
            return {'success': False, 'error': 'No hay adjunto para enviar.'}

        # bin_size=False asegura que se lean los datos, no el tamaño del archivo.
        attachment = self.attachment_id.with_context(bin_size=False)
        datas = attachment.datas
        if not datas:
            return {'success': False, 'error': 'El adjunto no tiene datos.'}

        result = self.env['ticket.alquiler'].send_whatsapp_message(
            self.phone, self.caption or self.message or '',
            media_base64=datas,
            media_mimetype=attachment.mimetype or 'application/octet-stream',
            media_filename=attachment.name or 'archivo',
            request_key=self._get_openwa_request_key(),
        )
        return self._process_gateway_response(result)

    def _process_gateway_response(self, result):
        """Normaliza el resultado central sin almacenar credenciales o adjuntos."""
        if not isinstance(result, dict):
            return {'success': False, 'outcome_unknown': True,
                    'error': 'Respuesta de OpenWA no válida.'}
        success = bool(result.get('success'))
        return {
            'success': success,
            'status_code': result.get('status_code'),
            'message_id': result.get('message_id'),
            'idempotency_key': result.get('idempotency_key'),
            'outcome_unknown': bool(result.get('outcome_unknown')) and not success,
            'error': False if success else (result.get('error') or 'Error desconocido'),
        }


    def action_send_now(self):
        for record in self:
            record._send_one()
        return True

    def _send_one(self):
        self.ensure_one()

        # Serializar los intentos de un mismo registro (cron y botón manual).
        self.env.cr.execute(
            'SELECT id FROM sat_notificacion_log WHERE id = %s FOR UPDATE SKIP LOCKED',
            (self.id,),
        )
        if not self.env.cr.fetchone():
            return False
        self.invalidate_recordset()

        if self.state in ('sent', 'cancelled', 'skipped_duplicate', 'sending'):
            return False
        if self.openwa_outcome_unknown:
            _logger.warning("[SAT NOTIF] Log %s: resultado incierto, no se reenvía", self.id)
            return False

        if not self._clean_phone(self.phone):
            self.write({
                'state': 'error',
                'error_message': 'No hay teléfono válido para enviar.',
                'last_attempt_date': fields.Datetime.now(),
                'retry_count': self.retry_count + 1,
                'scheduled_date': fields.Datetime.now() + timedelta(seconds=self._get_openwa_queue_config()['retry_interval']),
            })
            return False

        if self.respect_business_hours and not self.force_send:
            now_lima = self._now_lima()
            status = self._get_business_status_lima(now_lima)
            if not status.get('is_open'):
                next_lima = self._get_next_business_datetime_lima(now_lima)
                self.write({
                    'state': 'pending_out_of_hours',
                    'scheduled_date': self._lima_to_utc_naive(next_lima),
                    'business_status': status.get('reason_label') or status.get('reason'),
                    'business_reason': status.get('reason'),
                })
                return False

        self.write({
            'state': 'sending',
            'last_attempt_date': fields.Datetime.now(),
        })

        queue_config = self._get_openwa_queue_config()
        try:
            result = self._send_media_message() if self.is_media else self._send_text_message()
            unknown = bool(result.get('outcome_unknown')) and not result.get('success')
            vals = {
                'gateway_status_code': result.get('status_code') or False,
                'gateway_response': json.dumps({
                    key: result.get(key) for key in
                    ('success', 'status_code', 'message_id', 'idempotency_key', 'outcome_unknown', 'error')
                }, ensure_ascii=False, indent=2),
                'last_attempt_date': fields.Datetime.now(),
                'openwa_outcome_unknown': unknown,
            }

            if result.get('success'):
                vals.update({
                    'state': 'sent',
                    'sent_date': fields.Datetime.now(),
                    'error_message': False,
                })
            else:
                detail = result.get('error') or 'Error desconocido'
                if unknown:
                    detail += (
                        '. Resultado incierto: comprobar el chat antes de restablecer '
                        'manualmente la notificación. No se reintentará automáticamente.'
                    )
                vals.update({
                    'state': 'error',
                    'retry_count': self.retry_count + 1,
                    'error_message': detail,
                    'scheduled_date': fields.Datetime.now() + timedelta(seconds=queue_config['retry_interval']),
                })

            self.write(vals)
            self._post_log_to_related_record()
            return bool(result.get('success'))

        except Exception:
            # Una excepción después de invocar el transporte podría ocurrir
            # tras un envío real. Nunca programar otro intento a ciegas.
            _logger.error("[SAT NOTIF] Resultado no confirmado para log ID %s", self.id)
            self.write({
                'state': 'error',
                'retry_count': self.retry_count + 1,
                'openwa_outcome_unknown': True,
                'error_message': 'Resultado incierto. Compruebe el chat antes de restablecer manualmente la notificación.',
                'last_attempt_date': fields.Datetime.now(),
            })
            self._post_log_to_related_record()
            return False


    # ==========================================================
    # CHATTER
    # ==========================================================

    def _get_related_record_for_chatter(self):
        self.ensure_one()

        if self.reparacion_id:
            return self.reparacion_id

        if self.maquina_id:
            return self.maquina_id

        if self.avance_id:
            return self.avance_id

        return False

    def _post_log_to_related_record(self):
        self.ensure_one()

        record = self._get_related_record_for_chatter()
        if not record:
            return False

        if self.state == 'sent':
            icon = '✅'
            title = _('WhatsApp enviado')
        elif self.state == 'pending_out_of_hours':
            icon = '⏳'
            title = _('WhatsApp pendiente por fuera de horario')
        elif self.state == 'error':
            icon = '⚠️'
            title = _('Error enviando WhatsApp')
        else:
            icon = 'ℹ️'
            title = _('Notificación WhatsApp')

        body = _(
            "%(icon)s <b>%(title)s</b><br/>"
            "<b>Evento:</b> %(event)s<br/>"
            "<b>Destinatario:</b> %(recipient)s<br/>"
            "<b>Teléfono:</b> %(phone)s<br/>"
            "<b>Estado:</b> %(state)s<br/>"
            "<b>Programado Lima:</b> %(scheduled)s<br/>"
            "<b>Enviado Lima:</b> %(sent)s"
        ) % {
            'icon': icon,
            'title': title,
            'event': dict(self._fields['event_type'].selection).get(self.event_type, self.event_type),
            'recipient': self.recipient_name or self.recipient_type,
            'phone': self.phone_clean or self.phone,
            'state': dict(self._fields['state'].selection).get(self.state, self.state),
            'scheduled': self.lima_scheduled_text or '',
            'sent': self.lima_sent_text or '',
        }

        if self.error_message:
            body += _("<br/><b>Error:</b> %s") % self.error_message

        try:
            record.message_post(body=body, subtype_xmlid='mail.mt_note')
        except Exception as e:
            _logger.warning(
                "[SAT NOTIF] No se pudo publicar chatter para log ID %s: %s",
                self.id,
                e,
            )

        return True

    # ==========================================================
    # CREACIÓN CENTRALIZADA
    # ==========================================================

    def _resolve_asesora_user(self, asesora_user=False):
        """
        Normaliza la asesora a res.users.
        Algunos flujos envían el contacto res.partner; el log necesita usuario.
        """
        if not asesora_user:
            return False

        if getattr(asesora_user, '_name', '') == 'res.users':
            return asesora_user if asesora_user.exists() else False

        if getattr(asesora_user, '_name', '') == 'res.partner':
            user = self.env['res.users'].sudo().search([
                ('partner_id', '=', asesora_user.id),
            ], limit=1)
            if user:
                return user

            _logger.warning(
                "[SAT NOTIF] asesora partner ID %s (%s) no tiene usuario asociado.",
                asesora_user.id,
                asesora_user.display_name,
            )
            return False

        partner = getattr(asesora_user, 'partner_id', False)
        if partner:
            user = self.env['res.users'].sudo().search([
                ('partner_id', '=', partner.id),
            ], limit=1)
            if user:
                return user

        return False

    @api.model
    def create_notification(
        self,
        event_type,
        phone,
        message=False,
        recipient_type='otro',
        recipient_name=False,
        maquina=False,
        reparacion=False,
        avance=False,
        avance_linea=False,
        cliente=False,
        asesora_user=False,
        is_media=False,
        attachment=False,
        caption=False,
        respect_business_hours=True,
        force_send=False,
        unique_key=False,
        source_record=False,
        send_immediately=True,
        note=False,
    ):
        """
        Crea una notificación y, opcionalmente, intenta enviarla.

        Si está fuera de horario y respect_business_hours=True,
        quedará como pending_out_of_hours.
        """
        asesora_user = self._resolve_asesora_user(asesora_user)

        vals = {
            'event_type': event_type,
            'phone': phone,
            'message': message or False,
            'recipient_type': recipient_type,
            'recipient_name': recipient_name or False,
            'maquina_id': maquina.id if maquina else False,
            'reparacion_id': reparacion.id if reparacion else False,
            'avance_id': avance.id if avance else False,
            'avance_linea_id': avance_linea.id if avance_linea else False,
            'cliente_id': cliente.id if cliente else False,
            'asesora_user_id': asesora_user.id if asesora_user else False,
            'is_media': bool(is_media),
            'attachment_id': attachment.id if attachment else False,
            'caption': caption or False,
            'respect_business_hours': bool(respect_business_hours),
            'force_send': bool(force_send),
            'unique_key': unique_key or False,
            'note': note or False,
            'state': 'pending',
        }

        if source_record:
            vals.update({
                'source_model': source_record._name,
                'source_res_id': source_record.id,
            })

        try:
            with self.env.cr.savepoint():
                log = self.sudo().create(vals)
        except Exception as e:
            # Si falla por unique_key duplicado, registramos omitido solo en logger.
            _logger.warning(
                "[SAT NOTIF] No se pudo crear notificación event=%s phone=%s unique=%s error=%s",
                event_type,
                phone,
                unique_key,
                e,
            )
            return False

        if send_immediately:
            try:
                with self.env.cr.savepoint():
                    log._send_one()
            except Exception as e:
                _logger.warning(
                    "[SAT NOTIF] No se pudo enviar notificación log ID %s: %s",
                    log.id,
                    e,
                    exc_info=True,
                )

        return log

    # ==========================================================
    # CRON
    # ==========================================================

    @api.model
    def cron_send_pending_notifications(self, limit=None):
        """Procesa la cola y reintenta únicamente fallos confirmados."""
        config = self._get_openwa_queue_config()
        now = fields.Datetime.now()
        limit = max(1, int(limit if limit is not None else config['batch_size']))
        states = ['pending', 'pending_out_of_hours']
        if config['retry_enabled']:
            states.append('error')
        domain = [
            ('state', 'in', states),
            ('scheduled_date', '<=', now),
            ('openwa_outcome_unknown', '=', False),
        ]
        # Paginación previa al envío para que los registros agotados no
        # oculten los siguientes mensajes pendientes del cron.
        selected = []
        offset = 0
        while len(selected) < limit:
            page = self.search(domain, order='scheduled_date asc, id asc', limit=limit, offset=offset)
            if not page:
                break
            for log in page:
                if log.state != 'error' or log.retry_count < log.max_retries:
                    selected.append(log)
                    if len(selected) >= limit:
                        break
            if len(page) < limit:
                break
            offset += len(page)

        _logger.info("[SAT NOTIF] Cron encontró %s notificaciones pendientes", len(selected))
        for log in selected:
            try:
                with self.env.cr.savepoint():
                    log._send_one()
            except Exception:
                _logger.error("[SAT NOTIF] Error cron enviando log ID %s", log.id)
        return True


    # ==========================================================
    # ACCIONES
    # ==========================================================

    def action_cancel(self):
        for record in self:
            if record.state not in ('sent', 'cancelled'):
                record.write({'state': 'cancelled'})
        return True

    def action_reset_to_pending(self):
        for record in self:
            record.write({
                'state': 'pending',
                'error_message': False,
                'gateway_response': False,
                'gateway_status_code': False,
                # Acción manual: el operador debe comprobar el chat antes.
                'openwa_outcome_unknown': False,
            })
        return True

class SatSatNotificacionLog(models.Model):
    _inherit = 'sat.sat'

    notificacion_log_ids = fields.One2many(
        'sat.notificacion.log',
        'maquina_id',
        string='Notificaciones WhatsApp',
        readonly=True,
    )

    notificacion_log_count = fields.Integer(
        string='Notificaciones',
        compute='_compute_notificacion_log_count',
    )

    def _compute_notificacion_log_count(self):
        for record in self:
            record.notificacion_log_count = len(record.notificacion_log_ids)

    def action_open_notificacion_logs(self):
        self.ensure_one()

        return {
            'type': 'ir.actions.act_window',
            'name': _('Notificaciones WhatsApp'),
            'res_model': 'sat.notificacion.log',
            'view_mode': 'list,form',
            'domain': [('maquina_id', '=', self.id)],
            'context': {
                'default_maquina_id': self.id,
                'default_cliente_id': self.cliente_id.id if self.cliente_id else False,
            },
        }
