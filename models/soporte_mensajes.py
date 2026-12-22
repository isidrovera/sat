# -*- coding: utf-8 -*-

from odoo import _, models, fields, api, exceptions

from dateutil.relativedelta import relativedelta

from odoo.exceptions import ValidationError

from odoo.http import request

from datetime import datetime, timedelta

from odoo.exceptions import UserError

from pytz import timezone, UTC

import requests

import logging
import math
import base64
import binascii
import os
import re
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID, uuid4

_logger = logging.getLogger(__name__)

class SoporteMensajes(models.Model):

    _inherit = 'ticket.alquiler'

    _description = 'Mensajes de Soporte'

    def _enviar_whatsapp_consolidado(self, tickets, cliente, tecnico):

        """

        Envía un solo mensaje WhatsApp consolidado por grupo

        """

        try:

            # Mensaje consolidado para el técnico

            if tecnico and tickets[0].responsable_mobile_clean and tickets[0].responsable_mobile_clean != 'NA':

                msg_tecnico = self._generar_mensaje_tecnico_consolidado(tickets, tecnico)

                resultado = tickets[0].send_whatsapp_message(tickets[0].responsable_mobile_clean, msg_tecnico)
                if resultado and resultado.get("success"):
                    _logger.info("WhatsApp consolidado aceptado para el técnico %s", tecnico.name)
                else:
                    _logger.warning("No se confirmó WhatsApp consolidado para el técnico %s", tecnico.name)

            # Mensaje consolidado para el cliente

            if cliente and tickets[0].cliente_phones_clean and tickets[0].cliente_phones_clean != 'NA':

                msg_cliente = self._generar_mensaje_cliente_consolidado(tickets, cliente, tecnico)

                phone_numbers = tickets[0].cliente_phones_clean.split(',')

                resultados = []
                for phone_number in phone_numbers:
                    if phone_number.strip():
                        resultados.append(tickets[0].send_whatsapp_message(phone_number, msg_cliente))
                if resultados and all(r and r.get("success") for r in resultados):
                    _logger.info("WhatsApp consolidado aceptado para el cliente %s", cliente.name)
                else:
                    _logger.warning("WhatsApp consolidado no confirmado para todos los destinatarios de %s", cliente.name)

        except Exception as e:

            _logger.error(f" Error enviando WhatsApp consolidado: {e}")

    def _generar_mensaje_tecnico_consolidado(self, tickets, tecnico):
        mensaje = ['*ASIGNACIÓN DE SERVICIOS TÉCNICOS*', f'*Servicios asignados:* {len(tickets)}']
        grupos = {}
        for ticket in tickets:
            clave = ticket._bloque_visita_notificacion(incluir_contacto=True)
            grupos.setdefault(clave, []).append(ticket)
        for visita, agrupados in grupos.items():
            mensaje.extend(['', visita])
            for ticket in agrupados:
                mensaje.extend(['', ticket._bloque_equipo_notificacion()])
        return '\n'.join(mensaje)

    def _generar_mensaje_cliente_consolidado(self, tickets, cliente, tecnico):
        mensaje = ['*VISITA TÉCNICA PROGRAMADA*', f'Atenderemos {len(tickets)} requerimiento(s).']
        grupos = {}
        for ticket in tickets:
            grupos.setdefault(ticket._bloque_visita_notificacion(), []).append(ticket)
        for visita, agrupados in grupos.items():
            mensaje.extend(['', visita])
            if tecnico and tecnico.vat:
                mensaje.append(self._linea_notificacion('DNI', tecnico.vat))
            for ticket in agrupados:
                mensaje.extend(['', ticket._bloque_equipo_notificacion()])
        mensaje.extend(['', 'Por favor, autorice el ingreso de nuestro personal y facilite el espacio para la atención.', 'Gracias por su atención.'])
        return '\n'.join(mensaje)

    def _enviar_correos_consolidados(self, tickets, cliente, tecnico):

        """

        Envía correos consolidados usando las nuevas plantillas

        """

        try:

            contexto_consolidado = {

                'tickets_grupo': tickets,

                'cantidad_tickets': len(tickets),

                'cliente_principal': cliente,

                'tecnico_principal': tecnico,

                'es_asignacion_masiva': True,

                'tickets_por_tipo_servicio': self._agrupar_tickets_por_tipo_servicio(tickets),

            }

            primer_ticket = tickets[0]

            # Correo consolidado al cliente

            template_cliente = self.env.ref('sat.email_template_ticket_cliente_consolidado')

            template_cliente.with_context(**contexto_consolidado).send_mail(primer_ticket.id, force_send=True)

            # Correo consolidado al técnico

            template_tecnico = self.env.ref('sat.email_template_ticket_tecnico_consolidado')

            template_tecnico.with_context(**contexto_consolidado).send_mail(primer_ticket.id, force_send=True)

            # Correo consolidado de asistencia directa si aplica

            tickets_directos = tickets.filtered(lambda t: t.asistencia_id == 'si')

            if tickets_directos:

                contexto_directo = contexto_consolidado.copy()

                contexto_directo['tickets_asistencia_directa'] = tickets_directos

                template_directo = self.env.ref('sat.mail_template_asistencia_directa_consolidado')

                template_directo.with_context(**contexto_directo).send_mail(primer_ticket.id, force_send=True)

        except Exception as e:

            _logger.error(f"Error enviando correos consolidados: {e}")

    def _notificar_gerente_asistencia_directa_consolidada(self, tickets_directos):

        """

        Notifica al gerente sobre tickets con asistencia directa (mensaje consolidado)

        """

        try:

            if not tickets_directos:

                return

            cantidad = len(tickets_directos)

            tecnico = tickets_directos[0].responsable

            cliente = tickets_directos[0].partner_id

            mensaje = '*VISITAS TÉCNICAS DIRECTAS*\n' + f'*Cantidad:* {cantidad}\n'
            for ticket in tickets_directos:
                mensaje += '\n' + ticket._bloque_visita_notificacion(True) + '\n' + ticket._bloque_equipo_notificacion() + '\n'

            # Enviar al gerente

            resultado = tickets_directos[0].send_whatsapp_message(self.env["ir.config_parameter"].sudo().get_param("sat.openwa_manager_phone"), mensaje)

            if resultado and resultado.get("success"):
                _logger.info("Notificación consolidada de asistencia directa aceptada para %s tickets", cantidad)
            else:
                _logger.warning("No se confirmó notificación consolidada de asistencia directa para %s tickets", cantidad)

        except Exception as e:

            _logger.error(f" Error notificando al gerente de forma consolidada: {e}")

    def _enviar_notificacion_grupo_consolidada(self, tickets, wizard_data):
        """Envía a logística el aviso breve de la visita, sin datos técnicos."""
        try:
            if not tickets:
                return False
            grupo_id = wizard_data.get('grupo_seleccionado')
            if not grupo_id:
                return False
            visitas = {}
            for ticket in tickets:
                clave = (ticket.partner_id.id if ticket.partner_id else False,
                         ticket.direccion_notificacion or '',
                         ticket.responsable.id if ticket.responsable else False,
                         ticket.agenda_local or '',
                         ticket._ubicacion_notificacion(),
                         ticket._datos_contacto_notificacion())
                visitas.setdefault(clave, ticket)
            # Se envía un mensaje por cada visita distinta para evitar agrupar
            # incorrectamente clientes, direcciones o fechas diferentes.
            for ticket in visitas.values():
                texto = '\n\n'.join(filter(None, (
                    '*VISITA TÉCNICA PROGRAMADA*',
                    ticket._bloque_visita_notificacion(True),
                    'Aprovechar la visita para evaluar pedidos pendientes de tóner.',
                )))
                resultado = ticket.send_whatsapp_message(grupo_id, texto)
                if not resultado or not resultado.get('success'):
                    _logger.error('No se pudo confirmar notificación al grupo %s', grupo_id)
                    return False
            _logger.info('Notificadas %s visitas al grupo %s', len(visitas), grupo_id)
            return True
        except Exception:
            _logger.exception('Error enviando notificación consolidada a logística')
            return False

    def enviar_mensaje_whatsapp_reporter(self):

        """Enviar mensaje de WhatsApp con los datos proporcionados por el cliente."""

        if self.reporter_phone:

            # Datos del reporte del cliente

            message = '\n\n'.join(filter(None, (
                'Hemos recibido su reporte de incidente.',
                self._bloque_visita_notificacion(),
                self._bloque_equipo_notificacion(),
            ))) + '\n'

            if self.problem_photo:

                message += "Foto del problema: Se adjuntará en un correo."

            message += (

                "\nNuestro equipo de soporte programará la asistencia técnica en función de la disponibilidad. "

                "Nos pondremos en contacto con usted para confirmar la fecha y hora."

            )

            # Enviar mensaje de WhatsApp con los detalles del cliente

            self.send_whatsapp_message(self.reporter_phone, message)

    def _enviar_notificacion_pendientes(self, tecnico, tickets):

        """

        Envía notificación por WhatsApp al técnico sobre sus tickets pendientes.

        Args:

            tecnico: objeto res.users del técnico

            tickets: lista de tickets pendientes

        """

        if not tecnico or not tickets:

            return False

        # Verificar si el técnico tiene número de teléfono limpio

        phone_number = None

        for ticket in tickets:

            if ticket.responsable_mobile_clean and ticket.responsable_mobile_clean != 'NA':

                phone_number = ticket.responsable_mobile_clean

                break

        if not phone_number:

            _logger.warning(f"No se encontró número de teléfono válido para el técnico {tecnico.name}")

            return False

        # Construir mensaje

        cantidad_tickets = len(tickets)

        lista_tickets = "\n".join([

            "• " + " | ".join(filter(None, (t._linea_notificacion("Ticket", t.name), t._linea_notificacion("Cliente", t.partner_id.name), t._linea_notificacion("Fecha", t.agenda_local))))

            for t in tickets[:5]  # Mostrar máximo 5 tickets para no hacer el mensaje muy largo

        ])

        if cantidad_tickets > 5:

            lista_tickets += f"\n... y {cantidad_tickets - 5} tickets más."

        mensaje = f"""

 *ALERTA DE TICKETS PENDIENTES* 

Hola *{tecnico.name}*,

Tienes *{cantidad_tickets} tickets* en proceso que necesitan ser finalizados:

{lista_tickets}

Por favor, finaliza estos tickets lo antes posible.

*IMPORTANTE:* Si no cierras estos tickets a tiempo, se notificará a gerencia y no podrás solicitar movilidad hasta regularizar tu situación.

Para finalizar rápidamente un ticket, ingresa a Odoo y usa la opción "Finalizar".

"""

        # Enviar mensaje por WhatsApp

        try:

            for ticket in tickets:

                # Usar el primer ticket para enviar el mensaje

                resultado = ticket.send_whatsapp_message(phone_number, mensaje)
                if not resultado or not resultado.get("success"):
                    _logger.warning("No se confirmó la alerta de tickets pendientes para %s", tecnico.name)
                    return False

                # Registrar la notificación en el log de los tickets

                for t in tickets:

                    t.write({'last_pending_notification': fields.Datetime.now()})

                    t.message_post(

                        body=f"Notificación automática enviada al técnico sobre tickets pendientes por finalizar. "

                             f"Total: {cantidad_tickets} ticket(s)."

                    )

                _logger.info(f"Mensaje de alerta enviado al técnico {tecnico.name} sobre {cantidad_tickets} tickets pendientes")

                break

            return True

        except Exception as e:

            _logger.error(f"Error al enviar notificación de tickets pendientes: {str(e)}")

            return False

    def send_whatsapp_message(
        self, phone, message, file_url=None, *,
        media_base64=None, media_mimetype=None,
        media_filename=None, request_key=None,
    ):
        """Envía texto o archivo desde OpenWA conservando el contrato de SAT."""
        def failure(error, status_code=None, **extra):
            # No registrar el contenido, las credenciales ni URLs de informes.
            _logger.warning("OpenWA: %s (HTTP %s)", error, status_code)
            result = {"success": False, "error": error}
            if status_code is not None:
                result["status_code"] = status_code
            result.update(extra)
            return result

        def as_bool(value):
            return str(value).strip().lower() in ("true", "1", "yes", "on", "si", "sí")

        ICP = self.env["ir.config_parameter"].sudo()

        def param(key, default=""):
            return str(ICP.get_param("sat.openwa_" + key, default) or "").strip()

        def endpoint(key, default, session_id):
            # Solo se permiten rutas del servidor configurado, no URLs externas.
            path = param(key, default).format(session_id=quote(session_id, safe=""))
            parsed = urlsplit(path)
            if (not path.startswith("/") or path.startswith("//")
                    or parsed.scheme or parsed.netloc or parsed.fragment
                    or "\\" in path or any(c.isspace() for c in path)):
                raise ValueError("Endpoint OpenWA inválido")
            return base_url + path

        operation = "configuración"
        idempotency_key = None
        try:
            if not as_bool(param("enabled", "True")):
                return failure("El envío por OpenWA está deshabilitado")

            base_url = param("base_url").rstrip("/")
            api_key = param("api_key")
            session_id = param("session_id")
            if (not base_url or not api_key or not session_id
                    or api_key == "TU_API_KEY_REAL"
                    or session_id == "TU_SESSION_ID_COMPLETO"
                    or "TU-DOMINIO-OPENWA" in base_url.upper()):
                return failure("Configure sat.openwa_base_url, sat.openwa_api_key y sat.openwa_session_id")

            base = urlsplit(base_url)
            if (base.scheme not in ("http", "https") or not base.hostname
                    or base.username or base.password or base.query or base.fragment
                    or "\\" in base_url or any(c.isspace() for c in base_url)):
                return failure("La URL base de OpenWA no es válida")
            # v0.x del Gateway usa el UUID interno, no el nombre de la sesión.
            try:
                session_id = str(UUID(session_id))
            except (ValueError, AttributeError):
                return failure("sat.openwa_session_id debe contener el UUID completo de OpenWA")

            timeout = float(param("timeout", "30"))
            if not math.isfinite(timeout) or timeout <= 0:
                return failure("sat.openwa_timeout debe ser mayor que cero")
            verify_ssl = as_bool(param("verify_ssl", "True"))
            if not verify_ssl:
                _logger.warning("OpenWA: validación TLS deshabilitada por configuración")
            api_key_header = param("api_key_header", "X-API-Key")
            if not re.fullmatch(r"[A-Za-z0-9-]+", api_key_header):
                return failure("Nombre de cabecera API Key inválido")
            headers = {api_key_header: api_key, "Content-Type": "application/json"}
            status_codes = {int(v.strip()) for v in
                            param("success_status_codes", "200,201").split(",") if v.strip()}
            if not status_codes or any(not 200 <= code < 300 for code in status_codes):
                return failure("Configure códigos HTTP exitosos válidos (2xx)")
            message_id_field = param("message_id_field", "messageId")
            if not message_id_field:
                return failure("Configure sat.openwa_message_id_field")

            # Conservar los JID de grupos y contactos; no añadir prefijos a
            # números internacionales que ya incluyen código de país.
            contact_suffix = param("contact_suffix", "@c.us")
            group_suffix = param("group_suffix", "@g.us")
            country_code = param("country_code", "51").lstrip("+")
            if (not re.fullmatch(r"[1-9][0-9]{0,2}", country_code)
                    or not re.fullmatch(r"@[A-Za-z0-9.-]+", contact_suffix)
                    or not re.fullmatch(r"@[A-Za-z0-9.-]+", group_suffix)):
                return failure("Código de país o sufijos de WhatsApp inválidos")

            raw_phone = str(phone or "").strip()
            if not raw_phone or raw_phone.upper() == "NA":
                return failure("Destinatario WhatsApp vacío o inválido")
            if "@" in raw_phone:
                chat_id = raw_phone
                local, _, suffix = chat_id.rpartition("@")
                suffix = "@" + suffix
                if suffix == group_suffix:
                    valid = bool(re.fullmatch(r"[0-9]+(?:-[0-9]+)?", local))
                elif suffix in (contact_suffix, "@lid"):
                    valid = bool(re.fullmatch(r"[0-9]+", local))
                elif suffix == "@s.whatsapp.net":
                    valid = bool(re.fullmatch(r"[0-9]+", local))
                    chat_id = local + contact_suffix
                else:
                    valid = False
                if not valid:
                    return failure("Identificador de chat de WhatsApp inválido")
            else:
                if not re.fullmatch(r"\+?[0-9\s().-]+", raw_phone):
                    return failure("Número de WhatsApp inválido")
                number = re.sub(r"[^0-9]", "", raw_phone)
                international = raw_phone.startswith("+") or number.startswith("00")
                if number.startswith("00"):
                    number = number[2:]
                # Los números peruanos locales de móvil tienen nueve dígitos.
                if not international and len(number) == 9:
                    number = country_code + number
                if not re.fullmatch(r"[1-9][0-9]{6,14}", number):
                    return failure("Número internacional de WhatsApp inválido")
                chat_id = number + contact_suffix

            text = "" if message is None or message is False else str(message)
            payload = {"chatId": chat_id}

            if file_url and media_base64 is not None:
                return failure("Seleccione una sola fuente de archivo: URL o Base64")

            if media_base64 is not None:
                # Adjuntos privados de Odoo: no es necesario publicarlos.
                if isinstance(media_base64, bytes):
                    media_base64 = media_base64.decode("ascii")
                if not isinstance(media_base64, str) or not media_base64:
                    return failure("El adjunto Base64 está vacío o no es válido")
                try:
                    if not base64.b64decode(media_base64, validate=True):
                        return failure("El adjunto Base64 está vacío")
                except (ValueError, binascii.Error):
                    return failure("El adjunto Base64 no es válido")

                mimetype = str(media_mimetype or "").split(";", 1)[0].strip().lower()
                if not re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", mimetype):
                    return failure("Debe indicar un tipo MIME válido para el adjunto")

                filename = str(media_filename or "archivo").replace("\\", "/").rsplit("/", 1)[-1]
                filename = re.sub(r"[^\w. -]", "_", filename).strip(" .") or "archivo"
                if mimetype.startswith("image/"):
                    kind = "image"
                elif mimetype.startswith("video/"):
                    kind = "video"
                elif mimetype.startswith("audio/") and not text:
                    kind = "audio"
                else:
                    kind = "document"

                if len(text) > 1024:
                    return failure("El texto del archivo excede 1024 caracteres; no se envió")

                payload.update({
                    "base64": media_base64,
                    "mimetype": mimetype,
                    "filename": filename[:255],
                })
                if kind != "audio":
                    payload["caption"] = text
                url = endpoint("endpoint_" + kind,
                               "/api/sessions/{session_id}/messages/send-" + kind,
                               session_id)

            elif file_url:
                # El gateway descargará el archivo; debe poder acceder a la URL
                # sin cookies de Odoo. No exponer tokens ni la URL en los logs.
                media_url = str(file_url).strip()
                parsed = urlsplit(media_url)
                if (parsed.scheme not in ("http", "https") or not parsed.hostname
                        or parsed.username or parsed.password):
                    return failure("La URL del archivo adjunto no es válida")
                filename = unquote(parsed.path.rsplit("/", 1)[-1])
                filename = re.sub(r"[^\w. -]", "_", filename).strip(" .")
                ext = os.path.splitext(filename)[1].lower()
                media_types = {
                    ".jpg": ("image", "image/jpeg"),
                    ".jpeg": ("image", "image/jpeg"),
                    ".png": ("image", "image/png"),
                    ".webp": ("image", "image/webp"),
                    ".gif": ("image", "image/gif"),
                    ".mp4": ("video", "video/mp4"),
                    ".mov": ("video", "video/quicktime"),
                    ".mp3": ("audio", "audio/mpeg"),
                    ".ogg": ("audio", "audio/ogg"),
                    ".wav": ("audio", "audio/wav"),
                    ".pdf": ("document", "application/pdf"),
                }
                kind, mimetype = media_types.get(ext, ("document", None))
                if kind == "audio" and text:
                    # OpenWA no admite caption en audio: como documento se
                    # conserva el texto que los llamantes actuales suministran.
                    kind = "document"
                if not ext:
                    # Los enlaces de informes SAT pueden no acabar en .pdf.
                    filename = "Informe_Tecnico.pdf"
                    mimetype = "application/pdf"
                if len(text) > 1024:
                    return failure("El texto del archivo excede 1024 caracteres; no se envió")
                payload.update({"url": media_url, "caption": text,
                                "filename": (filename or "Archivo")[:255]})
                if mimetype:
                    payload["mimetype"] = mimetype
                url = endpoint("endpoint_" + kind,
                               "/api/sessions/{session_id}/messages/send-" + kind,
                               session_id)
            else:
                if not text.strip():
                    return failure("El mensaje de WhatsApp está vacío")
                if len(text) > 4096:
                    return failure("El mensaje supera 4096 caracteres; no se envió")
                payload["text"] = text
                url = endpoint("endpoint_text",
                               "/api/sessions/{session_id}/messages/send-text", session_id)

            send_timeout = timeout
            if file_url or media_base64 is not None:
                send_timeout = float(param("media_timeout", str(timeout)))
                if not math.isfinite(send_timeout) or send_timeout <= 0:
                    return failure("sat.openwa_media_timeout debe ser mayor que cero")

            if as_bool(param("check_session", "True")):
                operation = "consulta de sesión"
                session_url = endpoint("endpoint_session",
                                       "/api/sessions/{session_id}", session_id)
                response = requests.get(session_url, headers=headers,
                                        timeout=timeout, verify=verify_ssl,
                                        allow_redirects=False)
                if response.status_code != 200:
                    return failure("No se pudo consultar la sesión OpenWA", response.status_code)
                session_data = response.json()
                required = param("required_session_status", "ready")
                if not isinstance(session_data, dict) or session_data.get("status") != required:
                    return failure("La sesión OpenWA no está lista para enviar", response.status_code)

            if as_bool(param("idempotency_enabled", "False")):
                idempotency_header = param("idempotency_header", "Idempotency-Key")
                if (not re.fullmatch(r"[A-Za-z0-9-]+", idempotency_header)
                        or idempotency_header.lower() in (api_key_header.lower(), "content-type")):
                    return failure("Cabecera de idempotencia inválida")
                # Reutilizar la clave persistida por sat.notificacion.log.
                # Los llamantes antiguos pueden omitirla y conservan su comportamiento.
                idempotency_key = str(request_key or uuid4())
                if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", idempotency_key):
                    return failure("Clave de idempotencia inválida")
                headers[idempotency_header] = idempotency_key

            operation = "envío"
            response = requests.post(url, headers=headers, json=payload,
                                     timeout=send_timeout, verify=verify_ssl,
                                     allow_redirects=False)
            if response.status_code not in status_codes:
                # Una caída durante el envío puede dejar el resultado incierto.
                uncertain = response.status_code == 409 or response.status_code >= 500
                return failure("OpenWA rechazó el envío o no confirmó su resultado",
                               response.status_code, outcome_unknown=uncertain,
                               idempotency_key=idempotency_key)

            result = response.json()
            if not isinstance(result, dict) or not result.get(message_id_field):
                return failure("OpenWA respondió sin identificador de mensaje",
                               response.status_code, outcome_unknown=True,
                               idempotency_key=idempotency_key)

            _logger.info("OpenWA: mensaje aceptado por la API (HTTP %s)", response.status_code)
            # Mantener el contrato success que esperan los métodos de SAT.
            return dict(result, success=True, status_code=response.status_code,
                        message_id=result[message_id_field],
                        idempotency_key=idempotency_key)

        except requests.exceptions.Timeout:
            return failure("Tiempo de espera agotado en " + operation,
                           outcome_unknown=(operation == "envío"),
                           idempotency_key=idempotency_key)
        except requests.exceptions.RequestException:
            return failure("Error de comunicación con OpenWA durante " + operation,
                           outcome_unknown=(operation == "envío"),
                           idempotency_key=idempotency_key)
        except (ValueError, TypeError, KeyError, IndexError):
            return failure("Configuración inválida o respuesta inesperada de OpenWA en " + operation,
                           outcome_unknown=(operation == "envío"),
                           idempotency_key=idempotency_key)
        except Exception:
            return failure("Error inesperado en OpenWA durante " + operation,
                           outcome_unknown=(operation == "envío"),
                           idempotency_key=idempotency_key)


    def enviar_mensaje_whatsapp_finalizacion(self):

        msg_cliente_finalizacion = '\n\n'.join(filter(None, (
            '*VISITA TÉCNICA FINALIZADA*',
            self._bloque_visita_notificacion(),
            self._linea_notificacion('DNI', self.responsable.vat),
            self._bloque_equipo_notificacion(),
            '\n'.join(filter(None, (
                self._linea_notificacion('Contómetro K', self.contometrok_id),
                self._linea_notificacion('Contómetro color', self.contometroc_id),
                self._linea_notificacion('Contómetro scanner', self.contometros_id),
                self._linea_notificacion('Informe técnico', self.informe_id),
            ))),
            'Gracias por su confianza.',
        )))

        # Generar URL del informe

        file_url = self._generate_report_url()

        # Enviar mensaje al cliente

        if self.cliente_phones_clean:

            phone_numbers = self.cliente_phones_clean.split(',')

            for phone_number in phone_numbers:

                self.send_whatsapp_message(phone_number, msg_cliente_finalizacion, file_url)

        # Enviando el correo de finalización al cliente

        template4 = self.env.ref('sat.email_template_ticket_cliente_finalizacion')

        template4.send_mail(self.id, force_send=True)

        # Verificar el valor de asistencia_id

        if self.retorno_id == 'no':

            # Enviar el correo de retorno si asistencia_id es 'no'

            template5 = self.env.ref('sat.ticket_alquiler')

            template5.send_mail(self.id, force_send=True)

    def _enviar_mensaje_whatsapp_original(self):

        """

        Envía las notificaciones individuales y conserva el flujo de asignación.

        """

        import logging

        _logger = logging.getLogger(__name__)

        _logger.info("Iniciando el proceso de envío de mensaje de WhatsApp para el registro ID: %s", self.id)

        # Crear evento en calendario

        try:

            _logger.info("Intentando crear un evento en el calendario...")

            evento_creado = self.crear_evento_calendario()

            if not evento_creado:

                _logger.warning("No se pudo crear el evento en el calendario para el registro ID: %s", self.id)

                self.message_post(body="No se pudo crear el evento en el calendario.")

            else:

                _logger.info("Evento creado/actualizado exitosamente para el registro ID: %s", self.id)

        except Exception as e:

            _logger.error("Error al intentar crear el evento en el calendario para el registro ID: %s. Detalles: %s", self.id, str(e))

            self.message_post(body=f"Error al intentar crear el evento en el calendario: {str(e)}")

        # Obtener etiquetas de selección

        try:

            selection_labels = self.get_selection_labels()

            _logger.debug("Etiquetas de selección obtenidas: %s", selection_labels)

        except Exception as e:

            _logger.error("Error al obtener etiquetas de selección para el registro ID: %s. Detalles: %s", self.id, str(e))

            selection_labels = {}

        # Mensaje para el técnico

        try:

            msg_tecnico = '\n\n'.join(filter(None, (
                '*ASIGNACIÓN DE SERVICIO TÉCNICO*',
                self._bloque_visita_notificacion(True),
                self._bloque_equipo_notificacion(),
                '*Asistencia directa:* Sí' if self.asistencia_id == 'si' else '',
            )))

            _logger.debug("Mensaje para técnico generado")

        except Exception as e:

            _logger.error("Error al generar mensaje para el técnico. Detalles: %s", str(e))

            msg_tecnico = ""

        # Mensaje para el cliente

        try:

            msg_cliente = '\n\n'.join(filter(None, (
                '*VISITA TÉCNICA PROGRAMADA*',
                self._bloque_visita_notificacion(),
                self._linea_notificacion('DNI', self.responsable.vat),
                self._bloque_equipo_notificacion(),
                'Por favor, autorice el ingreso de nuestro personal y facilite el espacio para la atención. Gracias.',
            )))

            _logger.debug("Mensaje para cliente generado")

        except Exception as e:

            _logger.error("Error al generar mensaje para el cliente. Detalles: %s", str(e))

            msg_cliente = ""

        # Enviar mensaje al técnico

        if self.responsable and self.responsable_mobile_clean:

            try:

                phone_number = self.responsable_mobile_clean

                _logger.info("Enviando mensaje de WhatsApp al técnico: %s", phone_number)

                self.send_whatsapp_message(phone_number, msg_tecnico)

            except Exception as e:

                _logger.error("Error al enviar mensaje de WhatsApp al técnico. Detalles: %s", str(e))

        # Enviar mensaje al cliente

        if self.cliente_phones_clean:

            try:

                phone_numbers = self.cliente_phones_clean.split(',')

                for phone_number in phone_numbers:

                    _logger.info("Enviando mensaje de WhatsApp al cliente: %s", phone_number)

                    self.send_whatsapp_message(phone_number, msg_cliente)

            except Exception as e:

                _logger.error("Error al enviar mensaje de WhatsApp al cliente. Detalles: %s", str(e))

        # Añadir notificación al gerente si es asistencia directa

        if self.asistencia_id == 'si':

            msg_gerente = '\n\n'.join(filter(None, (
                '*VISITA TÉCNICA DIRECTA*', self._bloque_visita_notificacion(True),
                self._bloque_equipo_notificacion(),
            )))

            try:

                _logger.info("Enviando notificación de visita directa al gerente")

                self.send_whatsapp_message(self.env["ir.config_parameter"].sudo().get_param("sat.openwa_manager_phone"), msg_gerente)

            except Exception as e:

                _logger.error("Error al enviar mensaje al gerente. Detalles: %s", str(e))

        # Enviar correos electrónicos

        try:

            template1 = self.env.ref('sat.email_template_ticket_cliente')

            template1.with_context(selection_labels=selection_labels).send_mail(self.id, force_send=True)

            _logger.info("Correo enviado al cliente.")

            template2 = self.env.ref('sat.email_template_ticket_tecnico')

            template2.with_context(selection_labels=selection_labels).send_mail(self.id, force_send=True)

            _logger.info("Correo enviado al técnico.")

            if self.asistencia_id == 'si':

                template3 = self.env.ref('sat.mail_template_asistencia_directa')

                template3.with_context(selection_labels=selection_labels).send_mail(self.id, force_send=True)

                _logger.info("Correo adicional enviado por asistencia directa.")

        except Exception as e:

            _logger.error("Error al enviar correos electrónicos. Detalles: %s", str(e))

        # Cambiar estado

        self.estado = 'proceso'

        _logger.info("Estado del registro ID: %s cambiado a 'proceso'.", self.id)

        return {

            'type': 'ir.actions.act_window_close'

        }