# -*- coding: utf-8 -*-

import logging
from datetime import datetime, timedelta

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None

from odoo.http import request


_logger = logging.getLogger(__name__)


class WhatsAppContextMixin:
    """
    Contexto conversacional compartido para WhatsApp.

    Responsabilidades:
    - renderizar plantillas;
    - construir mensajes sugeridos;
    - seleccionar saludo;
    - calcular horario/calendario;
    - clasificar el contexto funcional del contacto.

    Principio importante:
    el estado del contacto y el estado del horario son conceptos distintos.
    """

    # ==========================================================
    # Templates / textos
    # ==========================================================
    def _render_template(
        self,
        template_name,
        partner=False,
        session=False,
        company=False,
        extra=None,
        fallback=False,
    ):
        if not template_name:
            _logger.warning(
                "[WA-TEMPLATE] Render solicitado sin nombre | "
                "partner_id=%s session_id=%s",
                partner.id if partner else False,
                session.id if session else False,
            )
            return fallback

        try:
            text = request.env["whatsapp.template"].sudo().get_rendered(
                name=template_name,
                partner=partner if partner else False,
                session=session if session else False,
                company=company if company else False,
                extra=extra or {},
            )

            if text:
                _logger.debug(
                    "[WA-TEMPLATE] Plantilla renderizada | "
                    "template=%s partner_id=%s session_id=%s",
                    template_name,
                    partner.id if partner else False,
                    session.id if session else False,
                )
                return text

            _logger.warning(
                "[WA-TEMPLATE] Plantilla vacía/no disponible; usando fallback | "
                "template=%s partner_id=%s session_id=%s",
                template_name,
                partner.id if partner else False,
                session.id if session else False,
            )
            return fallback

        except Exception:
            _logger.exception(
                "[WA-TEMPLATE] Error renderizando plantilla | "
                "template=%s partner_id=%s session_id=%s",
                template_name,
                partner.id if partner else False,
                session.id if session else False,
            )
            return fallback

    def _get_status_template_name(self, partner=False, business_status=False):
        if not partner:
            return "ask_dni"

        if partner.whatsapp_blocked or partner.whatsapp_access_level == "blocked":
            return "blocked_contact"

        if partner.whatsapp_human_mode:
            return "human_mode_active"

        if business_status and not business_status.get("is_open"):
            if business_status.get("template_name"):
                return business_status.get("template_name")

            if business_status.get("reason") in ("break", "special_hours_break"):
                return "in_break"

            return "after_hours"

        registration_state = getattr(partner, "whatsapp_registration_state", "none")

        if registration_state in ("none", "waiting_dni"):
            return "ask_dni"

        if registration_state == "waiting_ruc":
            return "ask_ruc"

        if partner.whatsapp_requires_company_selection:
            return "select_company"

        return "greeting_registered"

    def _build_suggested_message(self, partner=False, session=False, business_status=False, extra=None):
        template_name = self._get_status_template_name(
            partner=partner,
            business_status=business_status,
        )

        fallback_map = {
            "ask_dni": (
                "👋 *Identificación*\n\n"
                "Para continuar, envíanos tu *DNI de 8 dígitos*."
            ),
            "ask_ruc": (
                "🏢 *Identificación de empresa*\n\n"
                "Envíanos el *RUC de 11 dígitos* de la empresa."
            ),
            "blocked_contact": (
                "⚠️ Este número no se encuentra habilitado actualmente "
                "para recibir atención mediante este canal."
            ),
            "human_mode_active": (
                "👨‍💼 *Atención personalizada*\n\n"
                "Un integrante de nuestro equipo continuará la atención por este chat."
            ),
            "after_hours": (
                business_status.get("message")
                if business_status
                else "En este momento nos encontramos fuera del horario de atención."
            ),
            "in_break": (
                business_status.get("message")
                if business_status
                else "En este momento nuestro equipo se encuentra en horario de refrigerio."
            ),
            "select_company": (
                "🏢 *Selecciona tu empresa*\n\n"
                "¿Con qué empresa deseas realizar la atención?"
            ),
            "greeting_registered": "¿En qué podemos ayudarte?",
        }

        if business_status and business_status.get("template_name"):
            fallback_map[template_name] = business_status.get("message") or fallback_map.get(
                template_name,
                "En este momento no contamos con atención en tiempo real.",
            )

        company = (
            partner.whatsapp_active_company_id
            if partner and partner.whatsapp_active_company_id
            else False
        )

        return {
            "template": template_name,
            "message": self._render_template(
                template_name,
                partner=partner,
                session=session,
                company=company,
                extra=extra or {},
                fallback=fallback_map.get(template_name, ""),
            ),
        }

    def _get_greeting_message(self, partner=False, session=False, business_status=False):
        now_lima = self._now_lima()
        hour = now_lima.hour + (now_lima.minute / 60.0)

        template_name = "greeting_morning"
        fallback = "Buenos días"

        hours = self._get_today_business_hours(now_lima)

        if hours:
            try:
                template_name = hours.get_greeting_template_name(hour)
            except Exception:
                _logger.exception(
                    "[WA-CONTEXT] Error obteniendo template saludo desde horario id=%s",
                    hours.id if hours else False,
                )
                template_name = False

            if not template_name:
                if hour >= 12 and hour < 19:
                    template_name = "greeting_afternoon"
                elif hour >= 19 or hour < 5:
                    template_name = "greeting_evening"
                else:
                    template_name = "greeting_morning"
        else:
            if hour >= 12 and hour < 19:
                template_name = "greeting_afternoon"
            elif hour >= 19 or hour < 5:
                template_name = "greeting_evening"
            else:
                template_name = "greeting_morning"

        if template_name == "greeting_afternoon":
            fallback = "Buenas tardes"
        elif template_name == "greeting_evening":
            fallback = "Buenas noches"
        else:
            fallback = "Buenos días"

        name = ""
        if partner and partner.name:
            name = ", %s" % partner.name.split()[0]

        fallback = (
            "👋 ¡%s%s!\n\n"
            "Te saluda el asistente virtual de *ANDES SOLUTION COPIERS*.\n\n"
            "¿En qué podemos ayudarte?"
        ) % (
            fallback,
            name,
        )

        company = (
            partner.whatsapp_active_company_id
            if partner and partner.whatsapp_active_company_id
            else False
        )

        return self._render_template(
            template_name,
            partner=partner,
            session=session,
            company=company,
            fallback=fallback,
        )

    # ==========================================================
    # Horario / calendario
    # ==========================================================
    def _now_lima(self):
        if ZoneInfo:
            return datetime.now(ZoneInfo("America/Lima"))
        return datetime.utcnow() - timedelta(hours=5)

    def _get_today_business_hours(self, check_dt=False):
        check_dt = check_dt or self._now_lima()
        day_of_week = str(check_dt.weekday())

        return request.env["whatsapp.business.hours"].sudo().search([
            ("active", "=", True),
            ("day_of_week", "=", day_of_week),
        ], limit=1)

    def _compute_business_status(self, check_dt=False):
        """Conservar el contrato histórico usando el calendario efectivo.

        No utilizar una fecha consultada por el cliente para autorizar atención
        inmediata: los llamadores de negocio deben invocar sin check_dt.
        """
        Hours = request.env["whatsapp.business.hours"].sudo()
        check_dt = check_dt or self._now_lima()
        if ZoneInfo and isinstance(check_dt, datetime):
            zone = ZoneInfo("America/Lima")
            check_dt = (check_dt.replace(tzinfo=zone) if check_dt.tzinfo is None
                        else check_dt.astimezone(zone))
        status = Hours.get_conversation_status(check_dt)
        reason = status["reason"]
        status.update({"message": False, "template_name": False})
        # Los modelos antiguos conservan mensajes y plantillas administrativas;
        # nunca pueden sobreescribir la decisión del calendario efectivo.
        if status["configured"]:
            hour = check_dt.hour + check_dt.minute / 60 + check_dt.second / 3600
            source = (request.env["whatsapp.calendar.event"].sudo().browse(
                status["event_id"]).exists() if status.get("event_id")
                else self._get_today_business_hours(check_dt))
            if source:
                details = source.evaluate_status(hour) or {}
                if details.get("reason") == reason:
                    status.update({key: details[key] for key in
                                   ("message", "template_name", "reason_label", "period")
                                   if key in details})
        else:
            status["message"] = (
                "⚪ *Disponibilidad no confirmada*\n\n"
                "Puedes registrar solicitudes de tóner o servicio técnico."
            )
        if status["is_open"]:
            status.update(message=False, template_name=False)
        elif not status["message"]:
            status["message"] = (
                "🕒 *Atención no disponible en este momento*\n\n"
                "Puedes registrar solicitudes de tóner o servicio técnico."
            )
        _logger.info("[WA-HOURS] Calendario efectivo | date=%s is_open=%s reason=%s",
                     status["date"], status["is_open"], reason)
        return status

    def _get_conversation_calendar_context(self, dates=None, check_dt=None,
                                           include_next=False):
        """Datos verificados para una consulta del agente, no para autorizar acciones.

        dates: lista de fechas ISO explícitamente interpretadas por el agente.
        check_dt: instante local solicitado; None significa no consultar una hora.
        Sin fechas ni instante, consultar disponibilidad actual.
        """
        Hours = request.env["whatsapp.business.hours"].sudo()
        now = self._now_lima()
        if dates is not None:
            if not isinstance(dates, (list, tuple)) or not 1 <= len(dates) <= 31:
                raise ValueError("Se requieren entre 1 y 31 fechas ISO.")
            normalized = []
            for value in dates:
                if not isinstance(value, str):
                    raise ValueError("La fecha debe usar YYYY-MM-DD.")
                day = datetime.strptime(value, "%Y-%m-%d").date().isoformat()
                if day != value:
                    raise ValueError("La fecha debe usar YYYY-MM-DD.")
                if day not in normalized:
                    normalized.append(day)
            dates = normalized
        if isinstance(check_dt, str):
            if "T" not in check_dt:
                raise ValueError("Indique fecha y hora ISO.")
            check_dt = datetime.fromisoformat(check_dt)
        if check_dt is not None and not isinstance(check_dt, datetime):
            raise ValueError("Instante de consulta inválido.")
        if check_dt is not None and ZoneInfo:
            zone = ZoneInfo("America/Lima")
            check_dt = (check_dt.replace(tzinfo=zone) if check_dt.tzinfo is None
                        else check_dt.astimezone(zone))
        if dates is None and check_dt is None:
            check_dt = now
        if check_dt is not None:
            day = check_dt.date().isoformat()
            if dates is not None and day not in dates:
                raise ValueError("El instante no corresponde a las fechas solicitadas.")
            dates = dates or [day]
        schedule = Hours.get_conversation_schedule(dates)
        # No adjuntar el estado de hoy a una pregunta sobre otro día.
        status = Hours.get_conversation_status(check_dt) if check_dt is not None else {}
        next_opening = {}
        if include_next:
            if check_dt is not None:
                anchor = check_dt
            elif len(dates) == 1:
                anchor = datetime.fromisoformat(dates[0] + "T00:00:00")
            else:
                raise ValueError("Indique una sola fecha o instante para próxima apertura.")
            next_opening = Hours.get_next_conversation_opening(anchor)
        return {
            "business_schedule": schedule,
            "business_status": status,
            "business_next_opening": next_opening,
            "business_timezone": "America/Lima",
            "reference_now": now.isoformat(),
        }

    def _calendar_date_label(self, value, include_weekday=True):
        """Fecha legible en español, independiente del locale del servidor."""
        try:
            day = datetime.strptime(str(value), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return str(value or "")
        weekdays = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes",
                    "Sábado", "Domingo")
        months = ("enero", "febrero", "marzo", "abril", "mayo", "junio",
                  "julio", "agosto", "septiembre", "octubre", "noviembre",
                  "diciembre")
        label = "%s de %s de %s" % (day.day, months[day.month - 1], day.year)
        return "%s %s" % (weekdays[day.weekday()], label) if include_weekday else label

    def _format_conversation_calendar(self, calendar_context):
        """Presentación WhatsApp basada únicamente en el calendario efectivo."""
        days = calendar_context.get("business_schedule") or []
        status = calendar_context.get("business_status") or {}
        next_open = calendar_context.get("business_next_opening") or {}
        lines = ["📅 *Horario de atención*"]
        for day in days:
            label = self._calendar_date_label(day["date"])
            lines.append("")
            if not day["configured"]:
                lines.extend(["⚪ *%s*" % label, "Horario no confirmado."])
            elif not day["is_workday"]:
                reason = day.get("reason_label")
                lines.extend(["🔴 *%s*" % label,
                              "Cerrado%s." % (" · " + reason if reason else "")])
            else:
                lines.append("🟢 *%s*" % label)
                if day.get("opening") and day.get("closing"):
                    lines.append("Atención: *%s a %s*" % (day["opening"], day["closing"]))
                    if day.get("break_start") and day.get("break_end"):
                        lines.append("🍴 Refrigerio: %s a %s" % (day["break_start"], day["break_end"]))
                else:
                    lines.append(day["display_hours"])
                if day.get("origin") == "horario_especial" and day.get("reason_label"):
                    lines.append("Horario especial · %s" % day["reason_label"])
        if status:
            checked_at = status["checked_at"]
            try:
                checked = datetime.fromisoformat(checked_at)
                checked_at = "%s, %s" % (self._calendar_date_label(
                    checked.date().isoformat(), include_weekday=False), checked.strftime("%H:%M"))
            except (TypeError, ValueError):
                pass
            state = ("⚪ Horario no confirmado" if not status["configured"] else
                     "🟡 En refrigerio" if status["in_break"] else
                     "🟢 Abierto" if status["is_open"] else "🔴 Cerrado")
            lines.extend(["", "*Disponibilidad a la hora consultada*",
                          "%s · %s" % (state, checked_at)])
        if next_open.get("found"):
            lines.extend(["", "🕒 *Próximo inicio de atención*",
                          "%s a las %s" % (self._calendar_date_label(next_open["date"]),
                                               next_open["time"])])
        elif next_open:
            lines.extend(["", "No podemos confirmar la próxima apertura con el calendario disponible."])
        return "\n".join(lines)

    def _get_applies_to(
        self,
        partner,
        business_status=False,
        session=False,
    ):
        """
        Devuelve únicamente el contexto funcional del contacto.

        ``business_status`` se conserva como argumento por compatibilidad,
        pero ya no cambia el valor de applies_to.

        Ejemplos correctos:
            registered + break
            registered + after_hours
            registered + open

        La disponibilidad horaria se evalúa por separado después de detectar
        la intención.
        """
        if not partner:
            applies_to = "new"

        elif (
            partner.whatsapp_blocked
            or partner.whatsapp_access_level == "blocked"
        ):
            applies_to = "blocked"

        elif partner.whatsapp_human_mode:
            applies_to = "human"

        else:
            registration_state = getattr(
                partner,
                "whatsapp_registration_state",
                "none",
            )

            applies_to = (
                "registered"
                if registration_state == "registered"
                else "new"
            )

        _logger.info(
            "[WA-CONTEXT] Contexto funcional resuelto | "
            "partner_id=%s session_id=%s applies_to=%s "
            "business_is_open=%s business_reason=%s",
            partner.id if partner else False,
            session.id if session else False,
            applies_to,
            (
                business_status.get("is_open")
                if isinstance(business_status, dict)
                else False
            ),
            (
                business_status.get("reason")
                if isinstance(business_status, dict)
                else False
            ),
        )

        return applies_to
