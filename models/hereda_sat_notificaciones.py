# -*- coding: utf-8 -*-

from odoo import _, models, fields, api
from odoo.exceptions import ValidationError
from dateutil.relativedelta import relativedelta
from datetime import datetime, timedelta
import xml.etree.ElementTree as ET
import logging
_logger = logging.getLogger(__name__)
import xlwt
from io import BytesIO
import base64
import re
from openpyxl import Workbook
from openpyxl.utils import get_column_letter
import tempfile
import os
import io
import pytz
import qrcode

class HeredaSatNotificaciones(models.Model):
    _inherit = 'sat.sat'
    _description = 'Hereda Sat Notificaciones'
    

    def _send_whatsapp_message_boot(self, phone, message):
        """Envía mediante OpenWA; conserva el nombre histórico por compatibilidad."""
        try:
            result = self.env['ticket.alquiler'].send_whatsapp_message(phone, message)
            if isinstance(result, dict) and result.get('success'):
                _logger.info("[SAT OPENWA] Mensaje aceptado por OpenWA.")
                return True

            result = result if isinstance(result, dict) else {}
            _logger.warning(
                "[SAT OPENWA] Envío no confirmado (HTTP %s, resultado incierto=%s)",
                result.get('status_code'),
                bool(result.get('outcome_unknown')),
            )
            return False
        except Exception:
            _logger.error("[SAT OPENWA] Error inesperado enviando WhatsApp.")
            return False

    def _notify_tecnico_guardar_hoja_contometro_snmp(self, old_val, new_val):
        """
        Se dispara cuando SNMP actualiza el contómetro.
        Envía WhatsApp al técnico responsable (si hay reparación activa en_revision).
        Anti-spam: no reenvía si ya notificó el mismo new_val.
        """
        self.ensure_one()

        # Anti-spam por valor notificado
        last_sent = (self.last_snmp_counter_whatsapp or '').strip()
        try:
            if last_sent and int(last_sent) == int(new_val):
                _logger.debug("[SNMP->WA] Ya notificado new_val=%s para sat.sat ID=%s", new_val, self.id)
                return False
        except Exception:
            pass

        rep = self._get_reparacion_activa_para_alerta_snmp()
        if not rep:
            _logger.debug("[SNMP->WA] No hay reparación activa en_revision para sat.sat ID=%s", self.id)
            return False

        if hasattr(rep, '_get_responsable_phone_raw'):
            phone = (rep._get_responsable_phone_raw() or '').strip()
        else:
            phone = (rep.responsable_mobile_clean or '').strip()
        if not phone:
            _logger.warning("[SNMP->WA] Reparación %s sin teléfono de responsable", rep.id)
            return False

        # URL del equipo (si tienes generate_record_url en sat.sat)
        try:
            url_equipo = self.generate_record_url(self)
        except Exception:
            url_equipo = ""

        modelo_txt = self.name.name if self.name and hasattr(self.name, 'name') else (self.name or 'NA')

        msg = (
            f"📌 *ALERTA SNMP (Contómetro actualizado)*\n"
            f"Equipo: *{modelo_txt}*\n"
            f"Serie: *{self.serie_id or 'NA'}*\n"
            f"Contómetro SNMP: *{old_val:,} → {new_val:,}*\n\n"
            f"✅ *Acción requerida:*\n"
            f"Guarda la *hoja / sustento del contómetro* enviado por el proveedor.\n\n"
            f"🔗 Odoo: {url_equipo}"
        )

        ok = self._send_whatsapp_message_boot(phone, msg)

        if ok:
            self.sudo().write({
                'last_snmp_counter_whatsapp': str(int(new_val)),
                'last_snmp_whatsapp_at': fields.Datetime.now(),
            })

            # Registrar nota en chatter de la reparación (opcional pero recomendado)
            try:
                rep.message_post(
                    body=(
                        "📩 WhatsApp enviado al técnico por actualización SNMP del contómetro.<br/>"
                        f"Anterior: <b>{old_val:,}</b> → Nuevo: <b>{new_val:,}</b>"
                    ),
                    subtype_xmlid='mail.mt_note'
                )
            except Exception as e:
                _logger.warning("No se pudo registrar message_post en reparación %s: %s", rep.id, e)

        return ok

    def enviar_mensaje_problema_asesora(self):
        """Envía mensaje WhatsApp (si hay cliente y asesora) y siempre intenta enviar correo electrónico."""
        
        url = self.generate_record_url(self)
        estado_actual = dict(self._fields['estado_ventas_id'].selection).get(self.estado_ventas_id)

        mensaje = f"""*¡Atención! Máquina con problemas*
    *Cliente:* {self.cliente_id.name if self.cliente_id else 'No asignado'}
    *Marca:* {self.marca}
    *Modelo:* {self.name.name}
    *Serie:* {self.serie_id}
    *Estado:* {estado_actual}
    *Descripción:* {self.descripcion or 'Sin descripción'}

    Para ver más detalles, ingrese al siguiente enlace:
    {url}"""

        # Envío mediante OpenWA a través del método central.
        if self.cliente_id and self.asesora_mobile_clean:
            try:
                
                resultado = self._send_whatsapp_message_boot(self.asesora_mobile_clean, mensaje)
                
                if resultado:
                    self.message_post(
                        body=f"✅ WhatsApp enviado exitosamente a la asesora {self.cliente_id.asesora_id.name}",
                        message_type='notification',
                        subtype_xmlid='mail.mt_note'
                    )
                    _logger.info(f"WhatsApp a asesora aceptado por OpenWA para ID {self.id}")
                else:
                    self.message_post(
                        body=f"⚠️ No se pudo enviar WhatsApp a la asesora {self.cliente_id.asesora_id.name}",
                        message_type='notification',
                        subtype_xmlid='mail.mt_note'
                    )
                    _logger.warning(f"WhatsApp a asesora no confirmado para ID {self.id}")
                    
            except Exception as e:
                _logger.error(f"Error al enviar WhatsApp para ID {self.id}: {str(e)}", exc_info=True)
                self.message_post(
                    body=f"❌ Error al enviar WhatsApp: {str(e)}",
                    message_type='notification',
                    subtype_xmlid='mail.mt_note'
                )
        else:
            _logger.warning(
                f"No se envió WhatsApp para ID {self.id}: "
                f"cliente={bool(self.cliente_id)}, asesora_mobile={bool(self.asesora_mobile_clean)}"
            )

        # Enviar correo electrónico siempre
        template = self.env.ref('sat.email_template_maquinas_problema', raise_if_not_found=False)
        if template:
            try:
                template.sudo().send_mail(self.id, force_send=True)
                self.message_post(
                    body="✅ Correo electrónico enviado notificando problema en la máquina.",
                    message_type='notification',
                    subtype_xmlid='mail.mt_note'
                )
            except Exception as e:
                _logger.error(f"Error al enviar correo electrónico para ID {self.id}: {str(e)}")
        else:
            _logger.warning(f"No se encontró la plantilla de correo para ID {self.id}")

        return True

    def enviar_notificacion_disponibilidad(self):
        """Envía notificación de disponibilidad cuando se resuelve un problema de la máquina."""
        # Generar la URL del registro
        url = self.generate_record_url(self)
        estado_actual = dict(self._fields['estado_ventas_id'].selection).get(self.estado_ventas_id)

        # Construcción del mensaje de WhatsApp
        mensaje = f"""*¡Notificación! Problema resuelto en la máquina*
    *Cliente:* {self.cliente_id.name if self.cliente_id else 'No asignado'}
    *Marca:* {self.marca}
    *Modelo:* {self.name.name}
    *Serie:* {self.serie_id}
    *Estado:* {estado_actual}

    ✅ La máquina ya está disponible nuevamente.

    Para ver más detalles, ingrese al siguiente enlace:
    {url}"""

        # Envío mediante OpenWA a través del método central.
        if self.cliente_id and self.asesora_mobile_clean:
            try:
                resultado = self._send_whatsapp_message_boot(self.asesora_mobile_clean, mensaje)
                
                if resultado:
                    self.message_post(
                        body=f"✅ WhatsApp enviado exitosamente a la asesora {self.cliente_id.asesora_id.name} notificando que se corrigió el problema.",
                        message_type='notification',
                        subtype_xmlid='mail.mt_note'
                    )
                    _logger.info(f"WhatsApp de disponibilidad aceptado por OpenWA para ID {self.id}")
                else:
                    self.message_post(
                        body=f"⚠️ No se pudo enviar WhatsApp a la asesora {self.cliente_id.asesora_id.name}",
                        message_type='notification',
                        subtype_xmlid='mail.mt_note'
                    )
                    _logger.warning(f"WhatsApp de disponibilidad no confirmado para ID {self.id}")
                    
            except Exception as e:
                _logger.error(f"Error al enviar WhatsApp de disponibilidad para ID {self.id}: {str(e)}", exc_info=True)
                self.message_post(
                    body=f"❌ Error al enviar WhatsApp: {str(e)}",
                    message_type='notification',
                    subtype_xmlid='mail.mt_note'
                )
        else:
            _logger.warning(
                f"No se envió WhatsApp de disponibilidad para ID {self.id}: "
                f"cliente={bool(self.cliente_id)}, asesora_mobile={bool(self.asesora_mobile_clean)}"
            )

        # Enviar correo electrónico siempre, incluso si no hay cliente
        template = self.env.ref('sat.email_template_maquinas_disponible', raise_if_not_found=False)
        if template:
            try:
                template.sudo().send_mail(self.id, force_send=True)
                self.message_post(
                    body="✅ Correo electrónico enviado indicando que se corrigió el problema.",
                    message_type='notification',
                    subtype_xmlid='mail.mt_note'
                )
                _logger.info(f"Correo de disponibilidad enviado para ID {self.id}")
            except Exception as e:
                _logger.error(f"Error al enviar correo electrónico de disponibilidad para ID {self.id}: {str(e)}")
                self.message_post(
                    body=f"❌ Error al enviar correo electrónico: {str(e)}",
                    message_type='notification',
                    subtype_xmlid='mail.mt_note'
                )
        else:
            _logger.warning(f"No se encontró la plantilla de correo 'sat.email_template_maquinas_disponible' para ID {self.id}")

        return True
    def enviar_mensaje_transportistas(self):
        """Envía notificación a transportistas para traer la máquina."""
        # Ambos transportistas reciben el enlace. Los números se pueden
        # administrar sin modificar código desde Parámetros del sistema.
        ICP = self.env['ir.config_parameter'].sudo()
        configurados = str(ICP.get_param('sat.transportista_whatsapp_numeros') or '')
        country = str(ICP.get_param('sat.openwa_country_code', '51') or '').strip().lstrip('+')
        transportista_numeros = []
        vistos = set()
        invalidos = set()
        # Mantener teléfonos individuales y evitar duplicar un destinatario
        # por diferencias de formato (+51, espacios, 00, o número nacional).
        # El método central valida el destinatario antes de transmitirlo.
        for numero in configurados.split(','):
            numero = numero.strip()
            if not numero:
                continue
            if not re.fullmatch(r'\+?[0-9\s().-]+', numero):
                invalidos.add(numero)
                _logger.warning('[TRANSPORTE] Destinatario de transporte con formato inválido; omitido.')
                continue
            clave = re.sub(r'[^0-9]', '', numero)
            international = numero.startswith('+') or clave.startswith('00')
            if clave.startswith('00'):
                clave = clave[2:]
            if not international and len(clave) == 9:
                if not re.fullmatch(r'[1-9][0-9]{0,2}', country):
                    invalidos.add(numero)
                    _logger.warning('[TRANSPORTE] Código de país inválido.')
                    continue
                clave = country + clave
            if not re.fullmatch(r'[1-9][0-9]{6,14}', clave):
                invalidos.add(numero)
                _logger.warning('[TRANSPORTE] Número inválido; omitido.')
                continue
            if clave not in vistos:
                vistos.add(clave)
                transportista_numeros.append(numero)
        if not transportista_numeros:
            _logger.error('[TRANSPORTE] Configure sat.transportista_whatsapp_numeros con teléfonos válidos.')
            return False
        
        # Obtener el display name de la ubicación
        ubicacion_display = dict(self._fields['ubicacion_id'].selection).get(self.ubicacion_id, self.ubicacion_id)
        
        mensaje = f"""*Solicitud de traslado de máquina*

    📦 *Detalles del equipo:*
    - Modelo: *{self.name.name}*
    - Serie: *{self.serie_id}*
    - Ubicación actual: *{ubicacion_display}*

    📍 *Destino:* Primer piso

    Para registrar el cambio de ubicación cuando llegue la máquina, 
    haga clic en el siguiente enlace:
    {self.crear_url_cambio_ubicacion(self)}"""

        _logger.info(f"Enviando mensaje a transportistas para máquina {self.serie_id}")

        exito_total = not invalidos
        total_destinatarios = len(transportista_numeros) + len(invalidos)
        exitos = 0
        for numero in transportista_numeros:
            try:
                # Enviar mediante OpenWA.
                resultado = self._send_whatsapp_message_boot(numero, mensaje)
                
                if resultado:
                    exitos += 1
                    _logger.info(f"✅ Mensaje a transportista aceptado por OpenWA para máquina {self.serie_id}")
                else:
                    _logger.warning(f"⚠️ Mensaje a transportista no confirmado para máquina {self.serie_id}")
                    exito_total = False
                    
            except Exception as e:
                _logger.error(f"❌ Error al enviar mensaje a transportista para máquina {self.serie_id}")
                exito_total = False
        
        # Registrar en el chatter
        if exito_total:
            self.message_post(
                body=f"✅ Notificación enviada a {exitos} transportistas para traer el equipo desde {ubicacion_display}.",
                message_type='notification',
                subtype_xmlid='mail.mt_note'
            )
        else:
            self.message_post(
                body=f"⚠️ Notificación de transporte: {exitos} de {total_destinatarios} envíos aceptados. Revisar logs.",
                message_type='notification',
                subtype_xmlid='mail.mt_note'
            )
        
        return exito_total



