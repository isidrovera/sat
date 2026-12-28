# -*- coding: utf-8 -*-

import logging
import mimetypes
import re

from odoo import api, fields, models, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class ReparacionesWhatsapp(models.Model):
    _inherit = 'reparaciones.reparaciones'

    responsable_mobile_clean = fields.Char(
        string='Número de celular responsable limpio',
        compute='_compute_responsable_mobile_clean',
        store=True,
    )

    asesora_mobile_clean = fields.Char(
        string='Número de celular asesora limpio',
        compute='_compute_asesora_mobile_clean',
        store=True,
    )

    # -------------------------------------------------------------------------
    # UTILIDADES
    # -------------------------------------------------------------------------

    def _whatsapp_clean_phone(self, phone):
        """Normaliza teléfonos usando el país configurado para OpenWA."""
        phone = str(phone or '').strip()
        if not phone:
            return ''
        ICP = self.env['ir.config_parameter'].sudo()
        country = str(ICP.get_param('sat.openwa_country_code', '51') or '').strip().lstrip('+')
        suffix = str(ICP.get_param('sat.openwa_contact_suffix', '@c.us') or '').strip()
        if suffix and phone.endswith(suffix):
            phone = phone[:-len(suffix)]
            international = True
        elif phone.endswith('@s.whatsapp.net'):
            phone = phone[:-len('@s.whatsapp.net')]
            international = True
        else:
            international = phone.startswith('+') or phone.startswith('00')
        if not re.fullmatch(r'\+?[0-9\s().-]+', phone):
            return ''
        digits = re.sub(r'[^0-9]', '', phone)
        if digits.startswith('00'):
            digits = digits[2:]
        if not international and len(digits) == 9:
            if not re.fullmatch(r'[1-9][0-9]{0,2}', country):
                return ''
            digits = country + digits
        return digits if re.fullmatch(r'[1-9][0-9]{6,14}', digits) else ''

    def _get_responsable_phone_raw(self):
        """
        Obtiene el teléfono del responsable sin romper instalaciones existentes.

        Primero intenta usar mobile_phone si existe en res.users,
        porque tu código actual usa responsable_id.mobile_phone.

        Luego usa partner_id.mobile / partner_id.phone como respaldo.
        """
        self.ensure_one()

        responsable = self.responsable_id
        if not responsable:
            return ''

        phone = ''

        if 'mobile_phone' in responsable._fields:
            phone = responsable.mobile_phone

        if not phone and responsable.partner_id:
            partner = responsable.partner_id
            if 'mobile' in partner._fields:
                phone = partner.mobile or ''
            if not phone and 'phone' in partner._fields:
                phone = partner.phone or ''

        return phone or ''

    def _get_asesora_phone_raw(self):
        """
        Obtiene el teléfono de la asesora según la lógica actual del modelo.

        Actualmente se usa:
        maquina_id.cliente_id.asesora_id.mobile
        """
        self.ensure_one()

        asesora = self.maquina_id.cliente_id.asesora_id if self.maquina_id and self.maquina_id.cliente_id else False
        if not asesora:
            return ''

        phone = ''
        if 'mobile' in asesora._fields:
            phone = asesora.mobile

        if not phone and 'phone' in asesora._fields:
            phone = asesora.phone

        return phone or ''

    def _safe_text(self, value, default='NA'):
        """
        Devuelve texto seguro para mensajes.
        """
        if not value:
            return default

        if hasattr(value, 'display_name'):
            return value.display_name or default

        return str(value)

    def _get_action_record_url(self):
        """
        Genera URL del formulario de reparación.
        """
        self.ensure_one()

        base_url = self.env['ir.config_parameter'].sudo().get_param('web.base.url')
        action_id = self.env.ref('sat.action_reparaciones_window').id
        menu_id = self.env.ref('sat.reparaciones').id

        return (
            f"{base_url}/web#id={self.id}"
            f"&view_type=form"
            f"&model=reparaciones.reparaciones"
            f"&action={action_id}"
            f"&menu_id={menu_id}"
        )

    def _get_gallery_url(self):
        """
        Genera URL de la galería de fotos.
        """
        self.ensure_one()

        base_url = self.env['ir.config_parameter'].sudo().get_param('web.base.url')
        return f"{base_url}/gallery/{self.id}"

    # -------------------------------------------------------------------------
    # COMPUTES
    # -------------------------------------------------------------------------

    @api.depends(
        'responsable_id',        
        'responsable_id.partner_id.phone',
    )
    def _compute_responsable_mobile_clean(self):
        for record in self:
            try:
                phone = record._get_responsable_phone_raw()
                record.responsable_mobile_clean = record._whatsapp_clean_phone(phone)
            except Exception as e:
                _logger.warning(
                    "[WHATSAPP REPARACIONES] No se pudo limpiar teléfono del responsable en reparación ID %s: %s",
                    record.id,
                    e,
                )
                record.responsable_mobile_clean = ''

    
    @api.depends(
        'maquina_id',
        'maquina_id.cliente_id',
        'maquina_id.cliente_id.asesora_id',
        'maquina_id.cliente_id.asesora_id.phone',
    )
    def _compute_asesora_mobile_clean(self):
        for record in self:
            try:
                phone = record._get_asesora_phone_raw()
                record.asesora_mobile_clean = record._whatsapp_clean_phone(phone)
            except Exception as e:
                _logger.warning(
                    "[WHATSAPP REPARACIONES] No se pudo limpiar teléfono de asesora en reparación ID %s: %s",
                    record.id,
                    e,
                )
                record.asesora_mobile_clean = ''

    # -------------------------------------------------------------------------
    # OPENWA - ENVÍO CENTRALIZADO
    # -------------------------------------------------------------------------

    def _normalize_openwa_result(self, result):
        """Mantiene el contrato success/error y advierte resultados inciertos."""
        if not isinstance(result, dict):
            return {
                'success': False,
                'error': 'OpenWA no confirmó el resultado del envío.',
                'outcome_unknown': True,
            }
        if result.get('success'):
            return result
        result = dict(result, success=False)
        error = result.get('error') or 'OpenWA no confirmó el envío.'
        if result.get('outcome_unknown'):
            error += ' Resultado incierto: compruebe el chat antes de reenviar.'
        result['error'] = error
        return result

    def send_whatsapp_message(self, phone, message):
        """Envía texto por el transporte central de OpenWA del SAT."""
        try:
            result = self.env['ticket.alquiler'].send_whatsapp_message(phone, message)
            return self._normalize_openwa_result(result)
        except Exception:
            _logger.error("[WHATSAPP REPARACIONES] Error enviando texto mediante OpenWA")
            return self._normalize_openwa_result({
                'success': False,
                'error': 'Error inesperado enviando WhatsApp mediante OpenWA.',
                'outcome_unknown': True,
            })

    def send_whatsapp_media_message(self, phone, attachment, caption=False):
        """Envía un adjunto privado de Odoo por Base64 mediante OpenWA."""
        try:
            if not attachment:
                return {'success': False, 'error': 'Adjunto vacío o sin datos'}
            attachment = attachment.with_context(bin_size=False)
            datas = attachment.datas
            if not datas:
                return {'success': False, 'error': 'Adjunto vacío o sin datos'}

            filename = attachment.name or 'foto_avance.jpg'
            mimetype = (
                attachment.mimetype
                or mimetypes.guess_type(filename)[0]
                or 'application/octet-stream'
            )
            result = self.env['ticket.alquiler'].send_whatsapp_message(
                phone, caption or '',
                media_base64=datas,
                media_mimetype=mimetype,
                media_filename=filename,
            )
            return self._normalize_openwa_result(result)
        except Exception:
            _logger.error("[WHATSAPP REPARACIONES] Error enviando adjunto mediante OpenWA")
            return self._normalize_openwa_result({
                'success': False,
                'error': 'Error inesperado enviando adjunto mediante OpenWA.',
                'outcome_unknown': True,
            })

    # -------------------------------------------------------------------------
    # SELECTION LABELS
    # -------------------------------------------------------------------------

    def get_selection_labels(self):
        """
        Devuelve etiquetas legibles de todos los campos selection del registro.
        Mantiene tu lógica actual para usarla en plantillas y mensajes.
        """
        self.ensure_one()

        selection_labels = {}

        for field_name, field in self._fields.items():
            if field.type != 'selection':
                continue

            if not hasattr(self, field_name):
                continue

            value = getattr(self, field_name)

            if not value:
                selection_labels[field_name] = 'NA'
                continue

            selection = field.selection
            if callable(selection):
                selection = selection(self)

            label = 'NA'
            for option_value, option_label in selection:
                if option_value == value:
                    label = option_label
                    break

            selection_labels[field_name] = label

        return selection_labels

    # -------------------------------------------------------------------------
    # MENSAJE A TÉCNICO / RESPONSABLE
    # -------------------------------------------------------------------------

    def _build_whatsapp_msg_reparacion_asignada(self, selection_labels):
        """
        Construye el mensaje de WhatsApp para el técnico.
        Mantiene la misma información que tu mensaje actual.
        """
        self.ensure_one()

        record_url = self._get_action_record_url()
        gallery_url = self._get_gallery_url()

        responsable = self.responsable_id.name if self.responsable_id else 'NA'
        cliente = self.cliente_id.name if self.cliente_id else 'NA'

        modelo = 'NA'
        if self.maquina_id and self.maquina_id.name and self.maquina_id.name.name:
            modelo = self.maquina_id.name.name
        elif self.nombre_maquina:
            modelo = self.nombre_maquina

        asesora = self.asesora_id or 'NA'

        msg = f"""Hola;
*{responsable}*

Se te ha asignado la inspección y elaboración del informe de la máquina que se encuentra en el taller.

*REPARACIÓN N°:* {self.name or 'NA'}
*Cliente:* {cliente}
*Importación:* {self.importacion or 'NA'}
*Tipo de equipo:* {self.tipo_machine or 'NA'}
*Marca:* {self.marca or 'NA'}
*Modelo:* {modelo}
*Serie:* {self.serie_id or 'NA'}
*Estado:* {selection_labels.get('estado_id', 'NA')}
*Ubicación:* {selection_labels.get('ubicacion_id', 'NA')}
*Asesora:* {asesora}

*Enlaces:*
- Acceso al registro: {record_url}
- Galería de fotos: {gallery_url}"""

        return msg

    def enviar_mensaje_whatsapp_reparaciones(self):
        """Confirmar la asignación antes de enviar correo o WhatsApp."""
        self.ensure_one()
        self.estado_id = 'en_revision'
        if not self.responsable_id:
            _logger.warning('[REPARACIONES] Sin responsable al asignar reparación %s', self.id)
            return {'type': 'ir.actions.act_window_close'}

        registry = self.env.registry
        uid = self.env.uid
        contexto = dict(self.env.context)
        reparacion_id = self.id
        responsable_id = self.responsable_id.id
        maquina_id = self.maquina_id.id

        def notificar_asignacion():
            try:
                with registry.cursor() as cr:
                    env = api.Environment(cr, uid, contexto)
                    rec = env['reparaciones.reparaciones'].sudo().browse(reparacion_id).exists()
                    # Un savepoint revertido puede dejar una función programada:
                    # no enviar si la asignación no existe o ya fue reemplazada.
                    if (not rec or rec.responsable_id.id != responsable_id
                            or rec.maquina_id.id != maquina_id
                            or rec.estado_id != 'en_revision'):
                        _logger.info('[REPARACIONES] Notificación omitida: asignación no vigente %s', reparacion_id)
                        return

                    selection_labels = rec.get_selection_labels()
                    context = dict(rec.env.context)
                    context.update({'selection_labels': selection_labels})
                    try:
                        with cr.savepoint():
                            env.ref('sat.email_template_reparaciones').sudo().with_context(
                                **context
                            ).send_mail(rec.id, force_send=False)
                    except Exception:
                        _logger.exception('[REPARACIONES] Error encolando correo de asignación %s', reparacion_id)

                    msg = rec._build_whatsapp_msg_reparacion_asignada(selection_labels)
                    phone_number = rec._get_responsable_phone_raw()
                    if rec._whatsapp_clean_phone(phone_number):
                        result = rec.send_whatsapp_message(phone_number, msg)
                        if not result.get('success'):
                            rec.message_post(body=_(
                                "⚠️ No se pudo enviar WhatsApp al responsable.<br/>"
                                "<b>Número:</b> %(phone)s<br/>"
                                "<b>Error:</b> %(error)s"
                            ) % {
                                'phone': phone_number,
                                'error': result.get('error', 'Error desconocido'),
                            })
                    else:
                        rec.message_post(body=_(
                            "⚠️ No se envió WhatsApp al responsable porque no tiene número móvil configurado."
                        ))
                    _logger.info('[REPARACIONES] Notificación de asignación confirmada procesada: %s', reparacion_id)
            except Exception:
                _logger.exception('[REPARACIONES] Error notificando asignación confirmada %s', reparacion_id)

        self.env.cr.postcommit.add(notificar_asignacion)
        return {'type': 'ir.actions.act_window_close'}

    # -------------------------------------------------------------------------
    # MENSAJE FINAL A ASESORA
    # -------------------------------------------------------------------------

    def _get_estado_legible_safe(self):
        """
        Obtiene estado legible sin romper si el método no existe.
        """
        self.ensure_one()

        if hasattr(self, 'obtener_estado_legible'):
            try:
                return self.obtener_estado_legible() or 'NA'
            except Exception as e:
                _logger.warning(
                    "[WHATSAPP REPARACIONES] No se pudo obtener estado legible para reparación ID %s: %s",
                    self.id,
                    e,
                )

        selection_labels = self.get_selection_labels()
        return selection_labels.get('estado_id', 'NA')

    def _build_whatsapp_msg_finalizacion_asesora(self):
        """
        Construye el mensaje final para la asesora.
        Mantiene la misma información que tu mensaje actual.
        """
        self.ensure_one()

        pdf_url = self.generate_pdf_report_url()
        gallery_url = self._get_gallery_url()

        cliente = self.cliente_id.name if self.cliente_id else 'NA'
        tecnico = self.responsable_id.name if self.responsable_id else 'NA'

        msg = f"""*Reparación Finalizada*

*Cliente:* {cliente}
*Marca:* {self.marca or 'NA'}
*Modelo:* {self.nombre_maquina or 'NA'}
*Serie:* {self.serie_id or 'NA'}
*Contómetro:* {self.contometrok_id or 'NA'}
*Estado:* {self._get_estado_legible_safe()}
*Técnico:* {tecnico}

*Enlaces:*
Reporte: {pdf_url}
Fotos: {gallery_url}
"""

        return msg

    def enviar_mensaje_finalizacion_asesora(self):
        """
        Envía WhatsApp final a asesora.
        Mantiene la lógica original: solo envía si la asesora tiene un teléfono válido.
        """
        self.ensure_one()

        msg = self._build_whatsapp_msg_finalizacion_asesora()

        phone_number = self._get_asesora_phone_raw()
        if self._whatsapp_clean_phone(phone_number):
            result = self.send_whatsapp_message(phone_number, msg)

            if not result.get('success'):
                self.message_post(
                    body=_(
                        "⚠️ No se pudo enviar WhatsApp de finalización a la asesora.<br/>"
                        "<b>Número:</b> %(phone)s<br/>"
                        "<b>Error:</b> %(error)s"
                    ) % {
                        'phone': phone_number,
                        'error': result.get('error', 'Error desconocido'),
                    }
                )
        else:
            self.message_post(
                body=_(
                    "⚠️ No se envió WhatsApp de finalización porque la asesora no tiene número móvil configurado."
                )
            )