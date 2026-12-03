# -*- coding: utf-8 -*-

import logging
import traceback
import re
import unicodedata
from urllib.parse import urlsplit

from odoo.http import request


_logger = logging.getLogger(__name__)


class WhatsAppRemoteMixin:
    """Asistencia remota RustDesk, con el estado histórico de sesión.

    La recepción de imágenes analizadas requiere que el controlador OpenWA
    entregue datos verificados en el contexto interno de la petición.
    No guarda contraseñas completas en el contexto ni en el handoff.
    """

    # ==========================================================
    # Navegación
    # ==========================================================
    def _remote_navigation_footer(self, include_back=True):
        """
        Devuelve la navegación estándar para WhatsApp.
        """
        if hasattr(self, "_flow_navigation_footer"):
            try:
                return self._flow_navigation_footer(
                    include_back=include_back
                )
            except Exception:
                pass

        lines = []

        if include_back:
            lines.append(
                "↩️ Escribe *ATRÁS* para regresar al paso anterior."
            )

        lines.append(
            "🏠 Escribe *MENU* para volver al menú principal."
        )
        lines.append(
            "❌ Escribe *CANCELAR* para cancelar la solicitud."
        )

        return "\n".join(lines)

    # ==========================================================
    # Disponibilidad horaria
    # ==========================================================
    def _remote_business_status_safe(self):
        """
        Obtiene el estado del horario sin romper el flujo si existe
        algún problema con calendario/configuración.
        """
        try:
            status = self._compute_business_status()
            return status if isinstance(status, dict) else {}
        except Exception:
            _logger.exception(
                "[WA-REMOTE] Error evaluando horario"
            )
            return {}

    def _remote_is_available(self, business_status=None):
        """
        La asistencia remota solo está disponible cuando is_open=True.
        """
        business_status = (
            business_status
            if isinstance(business_status, dict)
            else self._remote_business_status_safe()
        )

        return bool(
            business_status.get("is_open")
        )

    def _remote_unavailable_reply(
        self,
        partner,
        session,
        business_status=None,
    ):
        """
        Devuelve el mensaje profesional configurado para remoto no disponible.
        """
        business_status = (
            business_status
            if isinstance(business_status, dict)
            else self._remote_business_status_safe()
        )

        return self._render_template(
            "remote_unavailable",
            partner=partner,
            session=session,
            extra={
                "business_reason": (
                    business_status.get("reason_label")
                    or business_status.get("reason")
                    or "Fuera de horario"
                ),
                "business_message": (
                    business_status.get("message")
                    or ""
                ),
                "display_hours": (
                    business_status.get("display_hours")
                    or ""
                ),
            },
            fallback=(
                "💻 *Asistencia remota*\n\n"
                "En este momento no contamos con asistencia remota.\n\n"
                "Puedes registrar un *servicio técnico* para que "
                "nuestro equipo continúe la atención al retomar "
                "el horario correspondiente.\n\n"
                "🏠 Escribe *MENU* para volver al menú principal."
            ),
        )


    # ==========================================================
    # RustDesk: configuración, mensajes y extracción conservadora
    # ==========================================================
    def _remote_download_url(self):
        value = (request.env["ir.config_parameter"].sudo().get_param(
            "sat.whatsapp_rustdesk_download_url", ""
        ) or "").strip()
        try:
            parts = urlsplit(value)
            if (parts.scheme == "https" and parts.hostname and
                    not parts.username and not parts.password and
                    not any(ch.isspace() for ch in value)):
                return value
        except ValueError:
            pass
        return False

    def _remote_prompt(self):
        return (
            "💻 *Asistencia remota*\n\n"
            "Utilizamos *RustDesk*. Envíanos una foto o captura donde se vean "
            "tu ID y contraseña temporal, o escríbelos por este chat.\n\n"
            "También puedes autorizar la conexión desde RustDesk cuando el técnico te lo indique. "
            "Si no tienes el programa, avísanos.\n\n"
            "↩️ *ATRÁS* | 🏠 *MENU* | ❌ *CANCELAR*"
        )

    def _remote_download_reply(self):
        url = self._remote_download_url()
        if not url:
            return (
                "📥 *Descarga de RustDesk*\n\n"
                "El enlace de descarga todavía no está disponible en este canal. "
                "Solicita a tu área de Sistemas que habilite RustDesk en tu computadora. "
                "Cuando esté disponible, envíanos tus datos de conexión."
            )
        return (
            "📥 *Descarga de RustDesk*\n\n%s\n\n"
            "Abre el programa y envíanos una captura de pantalla o tus datos de conexión. "
            "Si tu empresa restringe la instalación o ejecución, solicita apoyo a tu área de Sistemas."
        ) % url

    def _remote_permission_reply(self):
        return (
            "🔒 *Permisos de instalación*\n\n"
            "Si tu computadora tiene restricciones para instalar o ejecutar RustDesk, "
            "solicita el apoyo del área de Sistemas de tu empresa. "
            "Nuestro equipo no puede modificar esos permisos.\n\n"
            "Cuando tengas RustDesk disponible, envíanos tus datos de conexión."
        )

    def _remote_normalize(self, text):
        return "".join(c for c in unicodedata.normalize("NFKD", (text or "").lower())
                       if not unicodedata.combining(c)).strip()

    def _remote_help_action(self, text):
        text = self._remote_normalize(text)
        if re.search(r"\b(?:permisos?|administrador|restriccion(?:es)?|bloquead[oa]|politicas? de seguridad)\b", text) or re.search(
            r"\b(?:no puedo|no me deja|no me permite|no se puede|no logro)\b.{0,70}\b(?:instalar|ejecutar|abrir|descargar)\w*\b", text
        ) or re.search(r"\b(?:no (?:me )?abre|no (?:me )?funciona|error (?:al|de) instalacion)\b", text):
            return "permissions"
        if re.search(r"\b(?:no tengo|no contamos con|no lo tengo|no esta instalado|no lo he instalado|no tengo instalado|donde (?:lo )?descargo|como (?:lo )?descargo|link|enlace|descarga|descargar|como (?:lo )?instalo|como instalar)\b", text):
            return "download"
        if re.search(r"\b(?:ya (?:lo )?instale|ya (?:lo )?tengo|ya me instalaron|ya esta instalado|ya lo abri)\b", text):
            return "ready"
        if re.search(r"\b(?:ya (?:te |les )?(?:envie|mande) (?:la |una )?(?:foto|imagen|captura)|recibiste (?:la |mi )?(?:foto|imagen|captura))\b", text):
            return "check_photo"
        if re.search(r"\banydesk\b", text):
            return "download"
        return False

    def _remote_valid_id(self, value):
        if not isinstance(value, str):
            return False
        value = re.sub(r"[ \t-]", "", value.strip())
        return value if re.fullmatch(r"[0-9]{6,12}", value) else False

    def _remote_valid_password(self, value):
        # No imponer que la contraseña temporal sea exclusivamente numérica.
        if not isinstance(value, str):
            return False
        value = value.strip()
        return value if (4 <= len(value) <= 64 and
                         all(c.isprintable() and not c.isspace() for c in value)) else False

    def _remote_password_mask(self, value):
        return "•" * max(4, min(12, len(value) - 2)) + value[-2:]

    def _remote_extract_text(self, text, context):
        text = (text or "").strip()
        result = {}
        id_match = re.search(r"\b(?:id(?:\s+(?:de\s+)?rustdesk)?|identificador)\s*[:=]?\s*([0-9][0-9 \t-]{4,30}[0-9])\b", text, re.I)
        password_match = re.search(r"\b(?:contrase(?:ñ|n)a(?:\s+temporal)?|password|clave(?:\s+temporal)?)\s*[:=]?\s*([^\s,;]+)", text, re.I)
        if id_match:
            result["id"] = self._remote_valid_id(id_match.group(1))
        if password_match:
            password = self._remote_valid_password(password_match.group(1))
            if password:
                result["password_mask"] = self._remote_password_mask(password)
        if not id_match and not password_match:
            if not context.get("rustdesk_id"):
                result["id"] = self._remote_valid_id(text)
            elif not context.get("rustdesk_password_mask"):
                # Un texto normal no se debe interpretar como contraseña.
                if re.fullmatch(r"[0-9]{4,64}", text) or (
                    re.fullmatch(r"[^\s]{4,64}", text) and
                    re.search(r"[0-9]", text) and re.search(r"[A-Za-z]", text)
                ):
                    password = self._remote_valid_password(text)
                    if password:
                        result["password_mask"] = self._remote_password_mask(password)
        if re.search(r"\b(?:autorizare|aceptare|confirmare) (?:la )?conexion\b", self._remote_normalize(text)):
            result["manual_authorization"] = True
        return {k: v for k, v in result.items() if v}

    def _remote_extract_verified_image(self, payload):
        # Contrato INTERNO pendiente de integrar en el gateway OpenWA:
        # sat_openwa_rustdesk_analysis = {is_rustdesk: True, id: str,
        # password: str|None, readable: True}. Nunca confiar en un campo
        # de extracción enviado directamente por el cliente.
        env_context = request.env.context
        if not env_context.get("sat_openwa_conversation"):
            return {}
        data = env_context.get("sat_openwa_rustdesk_analysis")
        if not isinstance(data, dict) or data.get("is_rustdesk") is not True or data.get("readable") is not True:
            return {}
        result = {}
        identifier = self._remote_valid_id(data.get("id"))
        password = self._remote_valid_password(data.get("password"))
        if identifier:
            result["id"] = identifier
        if password:
            result["password_mask"] = self._remote_password_mask(password)
        return result

    def _remote_existing_media(self, partner, session, payload):
        # El motor ya registró el mensaje y su media. Reutilizar ese registro.
        external_id = payload.get("external_message_id")
        if not external_id:
            return False
        message = request.env["whatsapp.message"].sudo().search([
            ("external_message_id", "=", external_id),
            ("session_id", "=", session.id),
            ("partner_id", "=", partner.id),
            ("direction", "=", "in"),
        ], limit=1)
        if not message:
            return False
        return request.env["whatsapp.media"].sudo().search([
            ("message_id", "=", message.id),
            ("session_id", "=", session.id),
            ("partner_id", "=", partner.id),
            ("media_type", "=", "image"),
        ], limit=1)

    # ==========================================================
    # Handoff: conservar API histórica y no utilizar el campo AnyDesk
    # ==========================================================
    def _create_remote_support_handoff_safe(
        self, partner, session, anydesk_code=False, initial_message=False,
        media=False, context=None,
    ):
        context = context if isinstance(context, dict) else {}
        business_status = self._remote_business_status_safe()
        realtime_available = self._remote_is_available(business_status)
        if not realtime_available:
            return False, False, business_status
        if not partner.whatsapp_allow_human_transfer:
            return False, False, business_status
        stage = "savepoint"
        try:
            # Una derivación incompleta no debe activar modo humano.
            with request.env.cr.savepoint():
                stage = "create_handoff"
                handoff = request.env["whatsapp.handoff"].sudo().create_remote_support_handoff(
                    partner, session=session, anydesk_code=False,
                    initial_message=initial_message or "Solicitud de asistencia remota RustDesk.",
                    media=media or False,
                    context={
                        "reason": "Solicitud de asistencia remota RustDesk.",
                        "remote_provider": "rustdesk",
                        "flow_context": context,
                        "business_status": business_status,
                        "pending_until_business_hours": False,
                    },
                )
                if not handoff:
                    raise RuntimeError("Handoff remoto no creado")
                stage = "enable_partner_human_mode"
                partner.whatsapp_enable_human_mode_api(taken_by_name="Bot WhatsApp")
                stage = "set_session_human"
                session.action_set_human()
                stage = "verify_human_mode"
                if not partner.whatsapp_human_mode or session.state != "human":
                    raise RuntimeError("Modo humano no activado")
                stage = "flush_savepoint"
        except Exception as exc:
            # Diagnóstico sin mensaje de excepción, SQL ni variables locales:
            # pueden contener credenciales, capturas o datos del cliente.
            frames = traceback.extract_tb(exc.__traceback__)
            location = " > ".join(
                "%s:%s:%s" % (frame.filename.rsplit("/", 1)[-1],
                               frame.lineno, frame.name)
                for frame in frames
            )
            diag = getattr(exc, "diag", None)
            sqlstate = getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None)
            _logger.error(
                "[WA-REMOTE] No se completó la derivación | "
                "partner=%s session=%s stage=%s exception=%s sqlstate=%s "
                "column=%s location=%s",
                partner.id, session.id, stage, type(exc).__name__,
                sqlstate or "-", getattr(diag, "column_name", None) or "-",
                location or "-",
            )
            return False, False, business_status
        _logger.info("[WA-REMOTE] Derivación RustDesk registrada | handoff=%s session=%s",
                     handoff.id, session.id)
        return handoff, True, business_status

    # ==========================================================
    # Flujo remoto: iniciar y continuar
    # ==========================================================
    def _start_remote_flow(self, partner, session, identifiers, payload=False):
        business_status = self._remote_business_status_safe()
        if not self._remote_is_available(business_status):
            if session and session.current_flow == "remote":
                session.reset_conversation(reason="remote_unavailable_at_start")
            return self._remote_unavailable_reply(partner, session, business_status)
        if not partner.whatsapp_allow_human_transfer:
            return "Tu contacto no tiene habilitada la asistencia remota."
        # Se conserva el nombre interno para compatibilidad con la Selection
        # actual de whatsapp.session. Se renombrará con la migración completa.
        session.start_flow("remote", "awaiting_anydesk_code", context={
            "intent": "remote_service", "remote_provider": "rustdesk",
        })
        payload = payload or {}
        text = payload.get("message") or payload.get("text") or ""
        if self._remote_help_action(text) or self._remote_extract_text(text, {}):
            return self._continue_remote_flow(partner, session, identifiers, text, payload)
        return self._remote_prompt()

    def _continue_remote_flow(self, partner, session, identifiers, text, payload=False):
        payload = payload or {}
        text = (text or "").strip()
        context = session.get_context()
        context = context if isinstance(context, dict) else {}
        business_status = self._remote_business_status_safe()
        if not self._remote_is_available(business_status):
            session.reset_conversation(reason="remote_unavailable_during_flow")
            return self._remote_unavailable_reply(partner, session, business_status)
        if not partner.whatsapp_allow_human_transfer:
            session.reset_conversation(reason="remote_not_authorized")
            return "Tu contacto no tiene habilitada la asistencia remota."
        if context.get("remote_provider") != "rustdesk" or session.conversation_state != "awaiting_anydesk_code":
            # Las sesiones antiguas no deben tratar un código AnyDesk como ID RustDesk.
            session.start_flow("remote", "awaiting_anydesk_code", context={
                "intent": "remote_service", "remote_provider": "rustdesk",
            })
            context = session.get_context()
            return self._remote_prompt()
        media_type = payload.get("media_type") or payload.get("message_type") or "text"
        if media_type == "image":
            media = self._remote_existing_media(partner, session, payload)
            if not media or not media.attachment_id or not media.attachment_id.datas:
                return "📷 No pude recuperar la imagen. Envíala nuevamente o escribe tus datos de RustDesk."
            data = self._remote_extract_verified_image(payload)
            if not data:
                session.update_context({"rustdesk_photo_received": True})
                return "📷 Recibí tu imagen, pero no pude verificar los datos de RustDesk. Envía una captura legible o escríbelos."
            context = session.update_context({"rustdesk_photo_received": True,
                                              "rustdesk_media_id": media.id})
        elif media_type != "text":
            return "Para la asistencia remota, envía una captura de RustDesk o escribe el ID y la contraseña temporal."
        else:
            action = self._remote_help_action(text)
            if action == "permissions":
                return self._remote_permission_reply()
            if action == "download":
                return self._remote_download_reply()
            if action == "ready":
                return self._remote_prompt()
            if action == "check_photo":
                if context.get("rustdesk_photo_received"):
                    return "📷 Sí, recibí una imagen. " + self._remote_missing_reply(context)
                return "Todavía no tengo una imagen registrada en esta solicitud. Envíala nuevamente o escribe tus datos."
            data = self._remote_extract_text(text, context)
        updates = {}
        if data.get("id"):
            if context.get("rustdesk_id") and context["rustdesk_id"] != data["id"]:
                updates.update(rustdesk_password_mask=False, rustdesk_manual_authorization=False,
                               rustdesk_password_message_id=False)
            updates["rustdesk_id"] = data["id"]
        if data.get("password_mask"):
            updates["rustdesk_password_mask"] = data["password_mask"]
            updates["rustdesk_password_message_id"] = payload.get("external_message_id") or False
        if data.get("manual_authorization"):
            updates["rustdesk_manual_authorization"] = True
        if updates:
            context = session.update_context(updates)
        if not context.get("rustdesk_id") or not (context.get("rustdesk_password_mask") or context.get("rustdesk_manual_authorization")):
            return self._remote_missing_reply(context)
        # El técnico consulta el mensaje/captura original de WhatsApp cuando
        # se utiliza una contraseña temporal. No copiar el secreto al handoff.
        safe_context = {key: context[key] for key in (
            "remote_provider", "rustdesk_id", "rustdesk_password_mask",
            "rustdesk_manual_authorization", "rustdesk_password_message_id",
            "rustdesk_media_id",
        ) if context.get(key)}
        media = False
        if safe_context.get("rustdesk_media_id"):
            media = request.env["whatsapp.media"].sudo().search([
                ("id", "=", safe_context["rustdesk_media_id"]),
                ("session_id", "=", session.id), ("partner_id", "=", partner.id),
                ("media_type", "=", "image"),
            ], limit=1)
        handoff, active, status = self._create_remote_support_handoff_safe(
            partner, session, media=media, context=safe_context,
            initial_message="Asistencia remota RustDesk | ID: %s" % context["rustdesk_id"],
        )
        if not handoff or not active:
            if not self._remote_is_available(status):
                return self._remote_unavailable_reply(partner, session, status)
            return "No pude completar la derivación en este momento. Tus datos siguen en la solicitud; intenta nuevamente."
        lines = ["✅ *Datos de acceso recibidos*", "", "💻 RustDesk",
                 "🔢 ID: *%s*" % context["rustdesk_id"]]
        if context.get("rustdesk_password_mask"):
            lines.append("🔑 Contraseña temporal: *%s*" % context["rustdesk_password_mask"])
        else:
            lines.append("🔑 Autorización manual de conexión")
        lines.extend(["", "Un técnico se pondrá en contacto contigo por este mismo chat.", "",
                      "Mientras tanto, indícanos qué configuración o inconveniente necesitas resolver.",
                      "Por favor, mantén RustDesk abierto."])
        return "\n".join(lines)

    def _remote_missing_reply(self, context):
        if context.get("rustdesk_id"):
            return ("✅ ID recibido: *%s*.\n\n"
                    "Envíanos la contraseña temporal o indica que autorizarás la conexión manualmente "
                    "(por ejemplo: *Autorizaré la conexión*).") % context["rustdesk_id"]
        if context.get("rustdesk_password_mask") or context.get("rustdesk_manual_authorization"):
            return "✅ Recibí tu información. Solo falta el *ID de RustDesk*."
        return self._remote_prompt()
