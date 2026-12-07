# -*- coding: utf-8 -*-

import logging
from datetime import timedelta

from odoo import fields
from odoo.http import request


_logger = logging.getLogger(__name__)


class WhatsAppTonerMixin:
    """
    Flujo conversacional para solicitudes de tóner.

    La lógica de negocio existente se conserva:
    - selección de equipo;
    - selección de color;
    - cantidad;
    - lectura automática/manual de contadores;
    - observaciones;
    - confirmación;
    - creación de toner.counter.submission.

    Este mixin también presenta cada paso con mensajes consistentes
    y navegación clara para WhatsApp.
    """

    # ==========================================================
    # Presentación / navegación
    # ==========================================================
    def _toner_navigation_footer(self, include_back=True):
        # Navegación compacta: conserva los comandos existentes.
        commands = ["↩️ *ATRÁS*"] if include_back else []
        commands.extend(["🏠 *MENU*", "❌ *CANCELAR*"])
        return " | ".join(commands)

    def _toner_business_status_safe(self):
        try:
            status = self._compute_business_status()
            return status if isinstance(status, dict) else {}
        except Exception:
            _logger.exception(
                "[WA-TONER] No se pudo evaluar horario para derivación"
            )
            return {}

    def _toner_create_handoff_safe(
        self,
        partner,
        session,
        initial_message,
        reason,
        context=None,
    ):
        """
        Crea el handoff de respaldo sin prometer atención inmediata
        cuando estamos en refrigerio o fuera de horario.

        En horario abierto conserva el comportamiento existente:
        activa modo humano y sesión humana.

        Fuera de horario deja la solicitud pendiente para revisión y
        no activa una conversación humana inmediata.
        """
        context = context if isinstance(context, dict) else {}
        business_status = self._toner_business_status_safe()
        realtime_available = bool(business_status.get("is_open"))

        handoff = False
        try:
            handoff = (
                request.env["whatsapp.handoff"]
                .sudo()
                .create_unknown_intent_handoff(
                    partner,
                    session=session,
                    initial_message=initial_message or "",
                    context={
                        "reason": reason,
                        "flow_context": context,
                        "business_status": business_status,
                        "pending_until_business_hours": not realtime_available,
                    },
                )
            )
        except Exception:
            _logger.exception(
                "[WA-TONER] Error creando handoff de respaldo | "
                "partner_id=%s session_id=%s reason=%s",
                partner.id if partner else False,
                session.id if session else False,
                reason,
            )

        if not handoff:
            return False, False, business_status

        if realtime_available:
            try:
                partner.whatsapp_enable_human_mode_api(
                    taken_by_name="Bot WhatsApp"
                )
                session.action_set_human()
            except Exception:
                _logger.exception(
                    "[WA-TONER] Error activando modo humano | "
                    "partner_id=%s session_id=%s",
                    partner.id if partner else False,
                    session.id if session else False,
                )

            return handoff, True, business_status

        # No dejamos un flujo roto esperando una respuesta humana
        # que no puede llegar inmediatamente.
        try:
            if session and session.current_flow != "none":
                session.reset_conversation(
                    reason="toner_pending_handoff_after_hours"
                )
        except Exception:
            _logger.exception(
                "[WA-TONER] No se pudo cerrar flujo pendiente fuera de horario | "
                "session_id=%s",
                session.id if session else False,
            )

        return handoff, False, business_status

    # ==========================================================
    # Tóner WhatsApp: helpers de máquina, color y contadores
    # ==========================================================
    def _toner_is_color_machine(self, machine):
        """True si el equipo es color."""
        try:
            return bool(machine and getattr(machine, "tipo_maquina_id", False) == "color")
        except Exception:
            return False

    def _toner_counter_valid_hours(self):
        """Ventana fija aceptada para contadores automáticos."""
        return 48

    def _toner_get_machine_counter_date(self, machine):
        """
        Devuelve la fecha más confiable de actualización de contadores.
        Prioridad:
        1) fecha_ultima_actualizacion
        2) pt_last_sync
        """
        if not machine:
            return False

        date_value = False

        try:
            if "fecha_ultima_actualizacion" in machine._fields and machine.fecha_ultima_actualizacion:
                date_value = machine.fecha_ultima_actualizacion
        except Exception:
            date_value = False

        try:
            if not date_value and "pt_last_sync" in machine._fields and machine.pt_last_sync:
                date_value = machine.pt_last_sync
        except Exception:
            pass

        return date_value

    def _toner_format_datetime(self, value):
        if not value:
            return "sin fecha"

        try:
            return fields.Datetime.to_string(value)
        except Exception:
            return str(value)

    def _toner_get_machine_counters(self, machine):
        """
        Obtiene los contadores actuales desde alquiler.
        En el modelo alquiler estos campos son los actuales del equipo:
        - contador_bn
        - contador_color
        """
        if not machine:
            return {
                "counter_bn": 0,
                "counter_color": 0,
                "counter_date": False,
                "counter_date_text": "sin fecha",
            }

        counter_bn = 0
        counter_color = 0

        try:
            counter_bn = int(machine.contador_bn or 0)
        except Exception:
            counter_bn = 0

        try:
            counter_color = int(machine.contador_color or 0)
        except Exception:
            counter_color = 0

        counter_date = self._toner_get_machine_counter_date(machine)

        return {
            "counter_bn": counter_bn,
            "counter_color": counter_color,
            "counter_date": counter_date,
            "counter_date_text": self._toner_format_datetime(counter_date),
        }

    def _toner_has_recent_counters(self, machine):
        """
        Contadores válidos si:
        - La fecha está dentro de las últimas 48 horas.
        - Monocromática: contador_bn > 0.
        - Color: contador_bn > 0 y contador_color > 0.
        """
        if not machine:
            return False, "machine_not_found"

        is_color = self._toner_is_color_machine(machine)
        data = self._toner_get_machine_counters(machine)
        counter_date = data.get("counter_date")

        if not counter_date:
            return False, "counter_date_missing"

        try:
            now = fields.Datetime.now()
            age = now - counter_date
            max_age = timedelta(hours=self._toner_counter_valid_hours())
            if age < timedelta(0) or age > max_age:
                return False, "counter_date_expired"
        except Exception:
            _logger.exception(
                "[WA-TONER] Error validando fecha de contadores machine=%s",
                machine.id if machine else False,
            )
            return False, "counter_date_error"

        if not data.get("counter_bn"):
            return False, "counter_bn_missing"

        if is_color and not data.get("counter_color"):
            return False, "counter_color_missing"

        return True, "recent"

    def _toner_counter_reference_text(self, machine):
        """Texto para mostrar al cliente los contadores actuales cargados desde alquiler."""
        if not machine:
            return ""

        data = self._toner_get_machine_counters(machine)
        is_color = self._toner_is_color_machine(machine)
        recent, reason = self._toner_has_recent_counters(machine)

        lines = [
            "📊 *Contadores registrados del equipo*",
            "",
            "• B/N: *%s*" % (data.get("counter_bn") or 0),
        ]

        if is_color:
            lines.append(
                "• Color: *%s*" % (data.get("counter_color") or 0)
            )

        lines.append(
            "• Última actualización: %s"
            % (data.get("counter_date_text") or "sin fecha")
        )
        lines.append("")

        if recent:
            lines.append(
                "Usaré estas lecturas automáticamente (actualizadas en las últimas 48 horas)."
            )
        else:
            lines.append(
                "Necesito una lectura actual porque los datos registrados no están actualizados o están incompletos."
            )

        return "\n".join(lines)

    def _toner_get_selected_machine_from_context(self, context):
        machine = self._get_context_machine(context)
        if not machine:
            _logger.warning("[WA-TONER] No se pudo obtener máquina desde context=%s", context)
        return machine

    def _toner_build_color_menu(self, machine):
        """
        Menú de colores.
        Monocromática: auto negro.
        Color: negro, cyan, magenta, yellow, kit completo, otro.
        """
        is_color = self._toner_is_color_machine(machine)

        if not is_color:
            return {
                "auto_select": True,
                "options": [
                    {
                        "position": 1,
                        "code": "black",
                        "label": "Negro",
                        "colors": ["black"],
                    }
                ],
                "menu_text": "",
            }

        options = [
            {
                "position": 1,
                "code": "black",
                "label": "Negro",
                "colors": ["black"],
            },
            {
                "position": 2,
                "code": "cyan",
                "label": "Cyan",
                "colors": ["cyan"],
            },
            {
                "position": 3,
                "code": "magenta",
                "label": "Magenta",
                "colors": ["magenta"],
            },
            {
                "position": 4,
                "code": "yellow",
                "label": "Yellow",
                "colors": ["yellow"],
            },
            {
                "position": 5,
                "code": "cmyk",
                "label": "Kit completo CMYK / los 4 colores",
                "colors": ["black", "cyan", "magenta", "yellow"],
            },
            {
                "position": 6,
                "code": "other",
                "label": "Otro / no estoy seguro",
                "colors": [],
            },
        ]

        lines = ["🎨 *¿Qué color de tóner necesitas?*", ""]
        icons = {"black": "⚫", "cyan": "🔵", "magenta": "🟣",
                 "yellow": "🟡", "cmyk": "📦", "other": "❔"}
        display = {"cyan": "Cian", "yellow": "Amarillo",
                   "cmyk": "Kit completo CMYK", "other": "No estoy seguro"}
        for option in options:
            code = option["code"]
            lines.append("*%s.* %s %s" % (
                option["position"], icons.get(code, ""),
                display.get(code, option["label"]),
            ))

        lines.extend([
            "",
            "Responde con un número o varios separados por coma: *1,3*.",
            "*5*: los cuatro colores. *6*: solo esa opción.",
        ])

        return {
            "auto_select": False,
            "options": options,
            "menu_text": "\n".join(lines),
        }

    def _toner_resolve_color_selection(self, text, options):
        """
        Resuelve una o varias opciones de tóner.

        Para selección múltiple el separador oficial es la coma:
        1,3 / 3,4,2 / 1, 3.
        Conserva también la selección individual por número o sinónimo.
        """
        raw = (text or "").strip().lower()

        def _result_from_options(selected_options):
            selected_options = selected_options or []

            # 5 = kit completo. Tiene prioridad porque ya incluye CMYK.
            cmyk = next(
                (item for item in selected_options if item.get("code") == "cmyk"),
                False,
            )
            if cmyk:
                colors = list(cmyk.get("colors") or [])
                return {
                    "valid": True,
                    "option": cmyk,
                    "options": [cmyk],
                    "colors": colors,
                    "code": "cmyk",
                    "label": self._toner_colors_label(
                        colors,
                        fallback_label=cmyk.get("label"),
                    ),
                }

            other = next(
                (item for item in selected_options if item.get("code") == "other"),
                False,
            )
            if other and len(selected_options) > 1:
                return {
                    "valid": False,
                    "message": (
                        "⚠️ *Selección no válida*\n\n"
                        "La opción *Otro / no estoy seguro* no puede combinarse "
                        "con colores específicos. Responde *6* solamente o "
                        "elige los colores que necesitas."
                    ),
                }

            colors = []
            for item in selected_options:
                for color in item.get("colors") or []:
                    if color not in colors:
                        colors.append(color)

            if not selected_options:
                return {"valid": False}

            first = selected_options[0]
            return {
                "valid": True,
                "option": first if len(selected_options) == 1 else False,
                "options": selected_options,
                "colors": colors,
                "code": (
                    first.get("code")
                    if len(selected_options) == 1
                    else "multiple"
                ),
                "label": self._toner_colors_label(
                    colors,
                    fallback_label=first.get("label") or raw,
                ),
            }

        # ----------------------------------------------------------
        # Selección numérica: una opción o varias separadas por coma
        # ----------------------------------------------------------
        if "," in raw:
            parts = [part.strip() for part in raw.split(",")]
            if not parts or any(not part or not part.isdigit() for part in parts):
                return {
                    "valid": False,
                    "message": (
                        "⚠️ *Selección no válida*\n\n"
                        "Para elegir varios colores usa números separados por coma.\n"
                        "Ejemplo: *1,3* o *3,4,2*."
                    ),
                }

            positions = []
            for part in parts:
                value = int(part)
                if value not in positions:
                    positions.append(value)

            selected_options = []
            invalid = []
            for position in positions:
                option = next(
                    (item for item in options if item.get("position") == position),
                    False,
                )
                if option:
                    selected_options.append(option)
                else:
                    invalid.append(position)

            if invalid:
                return {
                    "valid": False,
                    "message": (
                        "⚠️ *Opción no válida*\n\n"
                        "Las opciones *%s* no existen. Usa únicamente los números "
                        "mostrados en el menú."
                    ) % ", ".join(str(value) for value in invalid),
                }

            return _result_from_options(selected_options)

        # Una sola opción numérica. No usamos _only_digits aquí para evitar
        # que una entrada con caracteres extra se convierta silenciosamente.
        if raw.isdigit():
            position = int(raw)
            option = next(
                (item for item in options if item.get("position") == position),
                False,
            )
            if option:
                return _result_from_options([option])

        synonyms = {
            "negro": "black",
            "black": "black",
            "k": "black",
            "bn": "black",
            "b/n": "black",
            "cyan": "cyan",
            "cian": "cyan",
            "c": "cyan",
            "celeste": "cyan",
            "magenta": "magenta",
            "m": "magenta",
            "rosa": "magenta",
            "rosado": "magenta",
            "yellow": "yellow",
            "amarillo": "yellow",
            "y": "yellow",
            "kit": "cmyk",
            "kit completo": "cmyk",
            "cmyk": "cmyk",
            "los 4": "cmyk",
            "los cuatro": "cmyk",
            "todos": "cmyk",
            "todo": "cmyk",
            "4 colores": "cmyk",
            "cuatro colores": "cmyk",
            "otro": "other",
            "no se": "other",
            "no sé": "other",
            "no estoy seguro": "other",
        }

        target = synonyms.get(raw)
        if not target:
            for key, value in synonyms.items():
                if key in raw:
                    target = value
                    break

        if target:
            option = next(
                (item for item in options if item.get("code") == target),
                False,
            )
            if option:
                return _result_from_options([option])

        for option in options:
            label = (option.get("label") or "").strip().lower()
            code = (option.get("code") or "").strip().lower()
            if raw == label or raw == code:
                return _result_from_options([option])

        return {
            "valid": False,
            "message": (
                "⚠️ *Opción no válida*\n\n"
                "No pude relacionar tu respuesta con los colores disponibles. "
                "Responde con un número o con varios números separados por coma."
            ),
        }

    def _toner_find_open_duplicates(self, machine, colors):
        """Devuelve solicitudes activas encontradas por equipo y color."""
        duplicates = {}
        if not machine or not colors:
            return duplicates

        submission_model = request.env["toner.counter.submission"].sudo()
        for color in colors:
            try:
                duplicate = submission_model._find_open_duplicate(
                    machine.id,
                    color,
                )
            except Exception:
                _logger.exception(
                    "[WA-TONER] Error validando duplicado machine=%s color=%s",
                    machine.id,
                    color,
                )
                duplicate = False

            if duplicate:
                duplicates[color] = duplicate

        return duplicates

    def _toner_duplicate_message(self, duplicates, available_colors=None):
        labels = {
            "black": "Negro",
            "cyan": "Cyan",
            "magenta": "Magenta",
            "yellow": "Yellow",
        }
        available_colors = available_colors or []

        lines = [
            "⚠️ *Ya existe una solicitud en proceso*",
            "",
            "Para este equipo ya se encuentran solicitados:",
        ]

        for color, duplicate in duplicates.items():
            sequence = (
                getattr(duplicate, "secuencia", False)
                or duplicate.display_name
                or duplicate.id
            )
            lines.append(
                "• *%s* — solicitud *%s*"
                % (labels.get(color, color), sequence)
            )

        if available_colors:
            lines.extend([
                "",
                "Los siguientes colores sí están disponibles:",
            ])
            for color in available_colors:
                lines.append("• *%s*" % labels.get(color, color))
            lines.extend([
                "",
                "¿Deseas continuar únicamente con esos colores?",
                "Responde *SI* para continuar o *NO* para volver a elegir.",
            ])
        else:
            lines.extend([
                "",
                "Todos los colores seleccionados ya tienen una solicitud activa.",
                "Elige otro color o espera a que finalice la solicitud existente.",
            ])

        return "\n".join(lines)

    def _toner_colors_label(self, colors, fallback_label=False):
        labels = {
            "black": "Negro",
            "cyan": "Cyan",
            "magenta": "Magenta",
            "yellow": "Yellow",
        }

        colors = colors or []

        if colors:
            return ", ".join([labels.get(color, color) for color in colors])

        return fallback_label or "Otro / no estoy seguro"

    def _toner_next_counter_or_observation(self, session, machine, context_update=None):
        """
        Luego de cantidad:
        - Si contadores recientes: cargar automáticamente y pasar a observaciones.
        - Si no recientes: pedir B/N.
        """
        context_update = context_update or {}
        recent, reason = self._toner_has_recent_counters(machine)
        counters = self._toner_get_machine_counters(machine)
        is_color = self._toner_is_color_machine(machine)

        _logger.info(
            "[WA-TONER] Evaluando contadores machine=%s is_color=%s recent=%s reason=%s bn=%s color=%s date=%s",
            machine.id if machine else False,
            is_color,
            recent,
            reason,
            counters.get("counter_bn"),
            counters.get("counter_color"),
            counters.get("counter_date_text"),
        )

        if recent:
            vals = dict(context_update)
            vals.update({
                "counter_recent": True,
                "counter_recent_reason": reason,
                "counter_bn": str(counters.get("counter_bn") or 0),
                "counter_color": str(counters.get("counter_color") or 0) if is_color else "0",
                "counter_source": "alquiler",
                "counter_date_text": counters.get("counter_date_text") or "",
            })
            session.advance_state("awaiting_toner_observations", vals)

            msg = [
                "📊 *Contadores verificados*",
                "",
                "Usaré las últimas lecturas registradas:",
                "• B/N: *%s*" % vals["counter_bn"],
            ]
            if is_color:
                msg.append(
                    "• Color: *%s*" % vals["counter_color"]
                )
            msg.append(
                "• Actualización: %s"
                % (vals.get("counter_date_text") or "sin fecha")
            )
            msg.extend([
                "",
                "📝 *Observaciones*",
                "Escribe una observación o responde *NO* para continuar.",
                "",
                self._toner_navigation_footer(include_back=True),
            ])
            return "\n".join(msg)

        vals = dict(context_update)
        vals.update({
            "counter_recent": False,
            "counter_recent_reason": reason,
            "counter_source": "manual_whatsapp",
        })
        session.advance_state("awaiting_toner_counter_bn", vals)

        reference = self._toner_counter_reference_text(machine)
        return (
            "%s\n\n"
            "🧮 *Contador B/N*\n\n"
            "Envíame el contador B/N actual del equipo utilizando solo números.\n\n"
            "%s"
        ) % (
            reference,
            self._toner_navigation_footer(include_back=True),
        )

    def _toner_build_confirmation_summary(self, context):
        is_color = bool(context.get("machine_is_color"))
        colors_label = context.get("toner_color_label") or self._toner_colors_label(
            context.get("toner_colors") or [],
            fallback_label=context.get("toner_color") or "",
        )

        lines = ["📋 *Confirma tu solicitud de tóner*", ""]
        if context.get("machine_label"):
            lines.append("🖨️ %s" % context["machine_label"])
        lines.extend(["", "*Tóner solicitado*"])
        icons = {"black": "⚫ Negro", "cyan": "🔵 Cian",
                 "magenta": "🟣 Magenta", "yellow": "🟡 Amarillo"}
        quantity = context.get("toner_quantity") or "1"
        colors = context.get("toner_colors") or []
        if isinstance(colors, str):
            colors = [colors]
        if colors:
            for color in colors:
                lines.append("%s: *%s* unidad(es)" % (
                    icons.get(color, color), quantity))
        else:
            lines.append("%s: *%s* unidad(es)" % (colors_label, quantity))
        lines.extend([
            "", "📊 *Contómetros*",
            "B/N: *%s*" % (context.get("counter_bn") or ""),
        ])
        if is_color:
            lines.append("Color: *%s*" % (context.get("counter_color") or ""))
        if context.get("counter_source") == "alquiler":
            lines.append("Lecturas automáticas")
            if context.get("counter_date_text"):
                lines.append("Actualización: %s" % context["counter_date_text"])
        if context.get("observations"):
            lines.extend(["", "📝 Observaciones: %s" % context["observations"]])
        lines.extend([
            "", "¿Los datos son correctos?",
            "✅ *SI* — Registrar",
            "↩️ *ATRÁS* — Corregir",
            "❌ *NO* o *CANCELAR* — Cancelar",
        ])

        return "\n".join(lines)

    def _create_toner_request(self, partner, session, context):
        """API oficial del modelo. OpenWA conserva su override de seguridad.

        No se inventa stock ni se escribe un campo de urgencia inexistente.
        Los demás canales mantienen las excepciones comerciales de la API.
        """
        machine = self._get_context_machine(context)
        if not partner or not machine:
            return False, "No se encontró el contacto o equipo seleccionado."
        if machine.estado_alquiler_id != "alquilada":
            return False, "El equipo ya no se encuentra alquilado."
        if machine not in self._get_partner_machines(partner, limit=2000):
            return False, "El equipo no se encuentra autorizado para este contacto."
        is_color = self._toner_is_color_machine(machine)
        colors = context.get("toner_colors") or []
        if isinstance(colors, str):
            colors = [colors]
        if not is_color:
            colors = ["black"]
        if not colors or set(colors) - {"black", "cyan", "magenta", "yellow"}:
            return False, "Selecciona un color de tóner válido."
        try:
            quantity = int(context.get("toner_quantity") or 0)
            counter_bn = int(context.get("counter_bn") or 0)
            counter_color = int(context.get("counter_color") or 0) if is_color else 0
        except (ValueError, TypeError):
            return False, "La cantidad o los contadores no son válidos."
        if not 1 <= quantity <= 10 or counter_bn <= 0 or (is_color and counter_color <= 0):
            return False, "Revisa la cantidad y los contadores antes de confirmar."
        notes = context.get("observations") or "Solicitud generada desde WhatsApp"
        if context.get("counter_source") == "alquiler":
            notes += "\nContadores automáticos desde alquiler. Fecha: %s" % (context.get("counter_date_text") or "sin fecha")
        web_data = {
            "equipment_id": machine.id,
            "source": "api",
            "client_name": partner.name or "Cliente WhatsApp",
            "client_email": partner.email or "soporte@andescopiers.com.pe",
            "client_phone": partner.whatsapp_number or partner.phone or "",
            "counter_bn": counter_bn,
            "counter_color": counter_color,
            "notes": notes,
        }
        for color in ("black", "cyan", "magenta", "yellow"):
            web_data["requires_%s" % color] = color in colors
            web_data["quantity_%s" % color] = quantity if color in colors else 0
        Toner = request.env["toner.counter.submission"].sudo()
        failure = False
        try:
            with request.env.cr.savepoint():
                request.env.cr.execute("SELECT pg_advisory_xact_lock(%s, %s)", (193577, machine.id))
                duplicates = self._toner_find_open_duplicates(machine, colors)
                if duplicates:
                    return False, {"code": "duplicate_active", "duplicates": duplicates,
                                   "message": self._toner_duplicate_message(duplicates)}
                result = Toner.create_from_web_request(web_data)
                if not isinstance(result, dict) or result.get("success") is not True:
                    if isinstance(result, dict) and result.get("blocked"):
                        failure = str(result.get("error") or "La solicitud no supera las validaciones.")
                    raise RuntimeError("Registro de tóner no completado")
                rec = Toner.browse(int(result["submission_id"])).exists()
                if not rec or rec.equipment_id != machine:
                    raise RuntimeError("Registro de tóner no válido")
            _logger.info("[WA-TONER] Solicitud registrada id=%s equipo=%s", rec.id, machine.id)
            return rec, False
        except Exception:
            _logger.exception("[WA-TONER] Error registrando solicitud equipo=%s", machine.id)
            return False, failure or "No pudimos completar el registro de tóner."

    # ==========================================================
    # Flujo tóner: iniciar
    # ==========================================================
    def _start_toner_flow(self, partner, session, identifiers, payload=False):
        company = partner.whatsapp_active_company_id if partner and partner.whatsapp_active_company_id else False
        machines = self._get_partner_machines(partner)

        _logger.info(
            "[WA-TONER] Iniciando flujo toner partner=%s company=%s machines=%s",
            partner.id if partner else False,
            company.id if company else False,
            len(machines) if machines else 0,
        )

        if not machines:
            initial_message = (
                (payload or {}).get("message")
                or (payload or {}).get("text")
                or ""
            )

            handoff, human_active, business_status = (
                self._toner_create_handoff_safe(
                    partner=partner,
                    session=session,
                    initial_message=initial_message,
                    reason=(
                        "No se encontraron equipos alquilados "
                        "para la solicitud de tóner."
                    ),
                    context={
                        "company_id": company.id if company else False,
                    },
                )
            )

            _logger.warning(
                "[WA-TONER] Sin máquinas | partner=%s company=%s "
                "handoff_id=%s human_active=%s business_reason=%s",
                partner.id if partner else False,
                company.id if company else False,
                handoff.id if handoff else False,
                human_active,
                business_status.get("reason") if business_status else False,
            )

            if not handoff:
                return "⚠️ No encontré equipos autorizados y no pude registrar la derivación. Solicita atención con un asesor."

            if human_active:
                return (
                    "🖨️ *Solicitud de tóner*\n\n"
                    "No encontré equipos alquilados asociados a la empresa "
                    "activa. He derivado el caso a nuestro equipo para que "
                    "pueda ayudarte a identificar el equipo y continuar "
                    "la solicitud.\n\n"
                    "Por favor mantente atento(a) a este chat."
                )

            return (
                "🖨️ *Solicitud de tóner*\n\n"
                "No encontré equipos alquilados asociados a la empresa "
                "activa. Dejé el caso registrado para revisión de nuestro "
                "equipo al retomar el horario de atención.\n\n"
                "🏠 Escribe *MENU* para volver al menú principal."
            )

        options = []

        for machine in machines:
            counters = self._toner_get_machine_counters(machine)
            recent, reason = self._toner_has_recent_counters(machine)

            machine_link = self._get_toner_url(
                partner=partner,
                company=company,
                machine=machine,
            )

            options.append({
                "id": machine.id,
                "label": self._get_machine_label(machine),
                "is_color": self._toner_is_color_machine(machine),
                "tipo_maquina_id": machine.tipo_maquina_id or "",
                "counter_recent": recent,
                "counter_recent_reason": reason,
                "counter_bn": counters.get("counter_bn") or 0,
                "counter_color": counters.get("counter_color") or 0,
                "counter_date_text": counters.get("counter_date_text") or "",
                "form_url": machine_link,
            })

            _logger.info(
                "[WA-TONER] Opción máquina id=%s serie=%s is_color=%s counter_recent=%s reason=%s bn=%s color=%s date=%s link=%s",
                machine.id,
                machine.serie or "",
                self._toner_is_color_machine(machine),
                recent,
                reason,
                counters.get("counter_bn"),
                counters.get("counter_color"),
                counters.get("counter_date_text"),
                machine_link,
            )

        session.start_flow(
            "toner",
            "awaiting_machine_selection_toner",
            context={
                "intent": "toner",
                "machine_options": options,
                "form_url": False,
            },
        )

        return self._build_machine_menu(
            machines,
            (
                "🖨️ *Solicitud de tóner · Paso 1*\n\n"
                "¿Para qué equipo necesitas tóner?"
            ),
            footer=(
                "Responde con el *número* del equipo.\n\n"
                + self._toner_navigation_footer(include_back=True)
            ),
            include_link=False,
            link=False,
        )

    # ==========================================================
    # Flujo tóner: continuación
    # ==========================================================
    def _toner_gateway_verified(self, partner):
        gateway = getattr(self, "_gateway_context", None)
        return bool(partner and callable(gateway) and gateway() == partner.id)

    def _toner_repeat_machine_options(self, partner, options):
        """Recupera la lista autorizada conservando los índices originales."""
        lines = []
        for position, option in enumerate(options, start=1):
            if not isinstance(option, dict) or type(option.get("id")) is not int:
                continue
            machine = request.env["alquiler"].sudo().browse(option["id"]).exists()
            if not machine or not self._machine_allowed(partner, machine):
                continue
            lines.append("*%s.* %s" % (position, self._get_machine_label(machine)))
        if not lines:
            return ("No hay equipos autorizados en esta lista. Escribe *CANCELAR* "
                    "y vuelve a solicitar tóner para actualizarla.")
        return ("🖨️ *Equipos disponibles para solicitar tóner*\n\n"
                + "\n\n".join(lines)
                + "\n\nIndica el número del equipo para el que necesitas tóner.\n\n"
                + self._toner_navigation_footer(include_back=True))

    def _continue_toner_flow(self, partner, session, identifiers, text, payload=False):
        context = session.get_context()
        text_clean = (text or "").strip()
        state = session.conversation_state
        verified_gateway = self._toner_gateway_verified(partner)
        if verified_gateway and state != "awaiting_machine_selection_toner":
            machine = self._toner_get_selected_machine_from_context(context)
            if not self._machine_allowed(partner, machine):
                return ("El equipo seleccionado ya no está autorizado. "
                        "Escribe *CANCELAR* para iniciar otra solicitud.")

        _logger.info(
            "[WA-TONER] Continuando flujo partner=%s session=%s state=%s text=%r context=%s",
            partner.id if partner else False,
            session.id if session else False,
            state,
            text_clean,
            context,
        )

        # ==========================================================
        # LINK / FORMULARIO
        # ==========================================================
        if text_clean.lower() in ["link", "enlace", "url", "formulario"]:
            link = context.get("form_url")

            if not link:
                return (
                    "ℹ️ Primero selecciona el equipo de la lista. "
                    "Después podré enviarte el enlace correcto del formulario "
                    "de tóner.\n\n"
                    + self._toner_navigation_footer(include_back=True)
                )

            _logger.info(
                "[WA-TONER] Cliente pidió link session=%s link=%s",
                session.id,
                link,
            )
            return (
                "🔗 *Formulario de solicitud de tóner*\n\n"
                "%s\n\n"
                "%s"
            ) % (
                link,
                self._toner_navigation_footer(include_back=True),
            )

        # ==========================================================
        # CANCELAR FLUJO
        # ==========================================================
        if self._is_no(text_clean) and state not in [
            "awaiting_toner_duplicate_confirmation",
            "awaiting_toner_counter_bn",
            "awaiting_toner_counter_color",
            "awaiting_toner_observations",
            "awaiting_toner_confirmation",
        ]:
            session.reset_conversation(reason="abandoned")
            return (
                "✅ *Solicitud de tóner cancelada*\n\n"
                "La operación actual fue cancelada.\n\n"
                "Escribe *MENU* para volver al menú principal."
            )

        # ==========================================================
        # 1) SELECCIÓN DE EQUIPO
        # ==========================================================
        if state == "awaiting_machine_selection_toner":
            index = int(text_clean) if text_clean.isascii() and text_clean.isdigit() and len(text_clean) <= 5 else False
            options = context.get("machine_options") or []
            if verified_gateway:
                indices = self._parse_menu_indices(text_clean, option_count=len(options))
                if len(indices) > 1:
                    return ("Entiendo que necesitas tóner para varios equipos. "
                            "Por ahora registraremos una solicitud por equipo. "
                            "Indica cuál deseas atender primero.\n\n"
                            + self._toner_repeat_machine_options(partner, options))
                if not indices:
                    return self._toner_repeat_machine_options(partner, options)
                index = indices[0]
                option = options[index - 1]
                if not isinstance(option, dict) or type(option.get("id")) is not int:
                    return self._toner_repeat_machine_options(partner, options)

            if not index or index < 1 or index > len(options):
                _logger.info(
                    "[WA-TONER] Selección inválida de equipo input=%r index=%s total=%s session=%s",
                    text_clean,
                    index,
                    len(options),
                    session.id,
                )
                return (
                    "⚠️ *No pude identificar ese equipo*\n\n"
                    "Responde con el *número* de uno de los equipos mostrados.\n\n"
                    + self._toner_navigation_footer(include_back=True)
                )

            selected = options[index - 1]
            machine = request.env["alquiler"].sudo().browse(int(selected.get("id"))).exists()

            if verified_gateway and not self._machine_allowed(partner, machine):
                return self._toner_repeat_machine_options(partner, options)

            if not machine:
                _logger.warning(
                    "[WA-TONER] Máquina seleccionada no existe selected=%s session=%s",
                    selected,
                    session.id,
                )
                return (
                    "⚠️ El equipo seleccionado ya no se encuentra disponible. "
                    "Selecciona nuevamente uno de los equipos de la lista.\n\n"
                    + self._toner_navigation_footer(include_back=True)
                )

            # Revalidar antes de mostrar datos de un equipo de una lista antigua.
            if machine not in self._get_partner_machines(partner, limit=20) or machine.estado_alquiler_id != "alquilada":
                if verified_gateway:
                    return self._toner_repeat_machine_options(partner, options)
                return self._start_toner_flow(partner, session, identifiers, payload=payload)
            machine_label = self._get_machine_label(machine)
            is_color = self._toner_is_color_machine(machine)

            form_url = selected.get("form_url") or self._get_toner_url(
                partner=partner,
                company=partner.whatsapp_active_company_id if partner else False,
                machine=machine,
            )

            color_menu = self._toner_build_color_menu(machine)

            context_update = {
                "machine_id": machine.id,
                "machine_label": machine_label,
                "machine_is_color": is_color,
                "form_url": form_url,
            }

            if color_menu.get("auto_select"):
                option = color_menu["options"][0]

                context_update.update({
                    "toner_color": option.get("code"),
                    "toner_colors": option.get("colors") or [],
                    "toner_color_label": option.get("label") or "Negro",
                })

                session.advance_state(
                    "awaiting_toner_quantity",
                    context_update,
                )

                _logger.info(
                    "[WA-TONER] Máquina monocromática seleccionada machine=%s session=%s",
                    machine.id,
                    session.id,
                )

                return (
                    "✅ *Equipo seleccionado*\n"
                    "%s\n\n"
                    "⚫ Este equipo es monocromático, por lo que se "
                    "seleccionó automáticamente *tóner negro*.\n\n"
                    "📦 *Solicitud de tóner · Cantidad*\n"
                    "¿Cuántas unidades necesitas? Responde con un número del 1 al 10.\n\n"
                    "%s"
                ) % (
                    machine_label,
                    self._toner_navigation_footer(include_back=True),
                )

            context_update.update({
                "toner_color_options": color_menu.get("options") or [],
            })

            session.advance_state(
                "awaiting_toner_color",
                context_update,
            )

            _logger.info(
                "[WA-TONER] Máquina color seleccionada machine=%s session=%s",
                machine.id,
                session.id,
            )

            return (
                "✅ *Equipo seleccionado*\n"
                "%s\n\n"
                "%s\n\n"
                "%s"
            ) % (
                machine_label,
                color_menu.get("menu_text")
                or "¿Qué color de tóner necesitas?",
                self._toner_navigation_footer(include_back=True),
            )

        # ==========================================================
        # 2) COLOR
        # ==========================================================
        if state == "awaiting_toner_color":
            options = context.get("toner_color_options") or []
            result = self._toner_resolve_color_selection(text_clean, options)

            if not result.get("valid"):
                return (
                    result.get("message")
                    or "⚠️ No pude identificar ese color."
                ) + "\n\n" + self._toner_navigation_footer(include_back=True)

            colors = result.get("colors") or []
            color_label = result.get("label") or self._toner_colors_label(
                colors,
                fallback_label=text_clean,
            )

            # Otro no identifica un cartucho: no registrar un pedido sin color.
            if not colors:
                return (
                    "⚠️ Necesitamos identificar el color del tóner antes de registrar el pedido.\n\n"
                    "Selecciona un color de la lista o solicita atención humana.\n\n"
                    + self._toner_navigation_footer(include_back=True)
                )

            machine = self._toner_get_selected_machine_from_context(context)
            if not machine:
                return (
                    "⚠️ No pude recuperar el equipo seleccionado. "
                    "Escribe *MENU* para iniciar nuevamente."
                )

            duplicates = self._toner_find_open_duplicates(machine, colors)
            available_colors = [
                color for color in colors if color not in duplicates
            ]

            if duplicates and not available_colors:
                # No avanzamos de estado; el cliente puede elegir otro color.
                return (
                    self._toner_duplicate_message(duplicates)
                    + "\n\n"
                    + self._toner_navigation_footer(include_back=True)
                )

            if duplicates:
                available_label = self._toner_colors_label(available_colors)
                session.advance_state(
                    "awaiting_toner_duplicate_confirmation",
                    {
                        "toner_pending_colors": available_colors,
                        "toner_pending_color_label": available_label,
                        "toner_duplicate_colors": list(duplicates.keys()),
                    },
                )
                return (
                    self._toner_duplicate_message(
                        duplicates,
                        available_colors=available_colors,
                    )
                    + "\n\n"
                    + self._toner_navigation_footer(include_back=True)
                )

            session.advance_state(
                "awaiting_toner_quantity",
                {
                    "toner_color": result.get("code") or "multiple",
                    "toner_colors": colors,
                    "toner_color_label": color_label,
                },
            )

            _logger.info(
                "[WA-TONER] Colores seleccionados session=%s colors=%s",
                session.id,
                colors,
            )

            return (
                "✅ Tóner seleccionado: *%s*\n\n"
                "📦 *Solicitud de tóner · Cantidad*\n"
                "¿Cuántas unidades necesitas? Responde con un número del 1 al 10.\n"
                "Cantidad por cada color seleccionado.\n\n"
                "%s"
            ) % (
                color_label,
                self._toner_navigation_footer(include_back=True),
            )

        # ==========================================================
        # 2.1) CONFIRMACIÓN DE COLORES DISPONIBLES
        # ==========================================================
        if state == "awaiting_toner_duplicate_confirmation":
            if self._is_yes(text_clean):
                colors = context.get("toner_pending_colors") or []
                if not colors:
                    session.advance_state("awaiting_toner_color")
                    return (
                        "⚠️ No quedan colores disponibles para continuar.\n\n"
                        + self._toner_navigation_footer(include_back=True)
                    )

                color_label = (
                    context.get("toner_pending_color_label")
                    or self._toner_colors_label(colors)
                )
                session.advance_state(
                    "awaiting_toner_quantity",
                    {
                        "toner_color": "multiple" if len(colors) > 1 else colors[0],
                        "toner_colors": colors,
                        "toner_color_label": color_label,
                        "toner_pending_colors": [],
                        "toner_pending_color_label": False,
                    },
                )
                return (
                    "✅ Continuaremos con: *%s*\n\n"
                    "📦 *Solicitud de tóner · Cantidad*\n"
                    "¿Cuántas unidades necesitas? Responde con un número del 1 al 10.\n"
                    "Cantidad por cada color seleccionado.\n\n"
                    "%s"
                ) % (
                    color_label,
                    self._toner_navigation_footer(include_back=True),
                )

            if self._is_no(text_clean):
                session.advance_state(
                    "awaiting_toner_color",
                    {
                        "toner_pending_colors": [],
                        "toner_pending_color_label": False,
                        "toner_duplicate_colors": [],
                    },
                )
                machine = self._toner_get_selected_machine_from_context(context)
                color_menu = self._toner_build_color_menu(machine) if machine else {}
                return (
                    "🔄 *Selecciona nuevamente los colores*\n\n"
                    "%s\n\n%s"
                ) % (
                    color_menu.get("menu_text") or "Selecciona otro color.",
                    self._toner_navigation_footer(include_back=True),
                )

            return (
                "Responde *SI* para continuar únicamente con los colores disponibles "
                "o *NO* para volver a elegir.\n\n"
                + self._toner_navigation_footer(include_back=True)
            )

        # ==========================================================
        # 3) CANTIDAD
        # ==========================================================
        if state == "awaiting_toner_quantity":
            qty_raw = text_clean if text_clean.isascii() and text_clean.isdigit() and len(text_clean) <= 2 else ""

            if not qty_raw:
                return (
                    "⚠️ *Cantidad no válida*\n\n"
                    "Indica la cantidad utilizando solo números. "
                    "Ejemplo: *1*.\n\n"
                    + self._toner_navigation_footer(include_back=True)
                )

            try:
                qty = int(qty_raw)
            except Exception:
                qty = 0

            if qty <= 0:
                return (
                    "⚠️ La cantidad debe ser mayor a cero. "
                    "Indica nuevamente la cantidad en números.\n\n"
                    + self._toner_navigation_footer(include_back=True)
                )

            if qty > 10:
                return (
                    "⚠️ *Cantidad fuera del rango habitual*\n\n"
                    "La cantidad indicada es mayor a 10 unidades. "
                    "Revisa el dato e ingresa nuevamente una cantidad válida.\n\n"
                    + self._toner_navigation_footer(include_back=True)
                )

            machine = self._toner_get_selected_machine_from_context(context)

            if not machine:
                handoff, human_active, business_status = (
                    self._toner_create_handoff_safe(
                        partner=partner,
                        session=session,
                        initial_message=text_clean,
                        reason=(
                            "No se encontró la máquina seleccionada "
                            "al solicitar la cantidad de tóner."
                        ),
                        context=context,
                    )
                )

                _logger.warning(
                    "[WA-TONER] Equipo perdido durante flujo | "
                    "session=%s handoff_id=%s human_active=%s reason=%s",
                    session.id if session else False,
                    handoff.id if handoff else False,
                    human_active,
                    business_status.get("reason") if business_status else False,
                )

                if not handoff:
                    return "⚠️ No pude recuperar el equipo ni registrar la derivación. Escribe MENU para comenzar nuevamente."

                if human_active:
                    return (
                        "⚠️ No pude recuperar el equipo seleccionado. "
                        "He derivado la conversación a nuestro equipo para "
                        "continuar la solicitud."
                    )

                return (
                    "⚠️ No pude recuperar el equipo seleccionado. "
                    "El caso quedó registrado para revisión al retomar el "
                    "horario de atención.\n\n"
                    "Escribe *MENU* para iniciar una nueva gestión."
                )

            _logger.info(
                "[WA-TONER] Cantidad recibida qty=%s machine=%s session=%s",
                qty,
                machine.id,
                session.id,
            )

            return self._toner_next_counter_or_observation(
                session,
                machine,
                context_update={
                    "toner_quantity": str(qty),
                },
            )

        # ==========================================================
        # 4) CONTADOR B/N
        # ==========================================================
        if state == "awaiting_toner_counter_bn":
            value = text_clean if text_clean.isascii() and text_clean.isdigit() and len(text_clean) <= 10 else ""

            if not value or not 0 < int(value) <= 2147483647:
                return (
                    "⚠️ *Contador B/N no válido*\n\n"
                    "Envía la lectura actual utilizando solo números. "
                    "Este dato es obligatorio.\n\n"
                    + self._toner_navigation_footer(include_back=True)
                )

            machine = self._toner_get_selected_machine_from_context(context)
            is_color = self._toner_is_color_machine(machine)

            if is_color:
                session.advance_state(
                    "awaiting_toner_counter_color",
                    {
                        "counter_bn": value,
                        "counter_source": "manual_whatsapp",
                    },
                )

                _logger.info(
                    "[WA-TONER] Contador BN recibido para equipo color bn=%s session=%s",
                    value,
                    session.id,
                )

                return (
                    "✅ Contador B/N recibido.\n\n"
                    "🎨 *Contador color*\n"
                    "Ahora envía el contador color actual utilizando solo números. "
                    "Este dato es obligatorio para equipos color.\n\n"
                    + self._toner_navigation_footer(include_back=True)
                )

            session.advance_state(
                "awaiting_toner_observations",
                {
                    "counter_bn": value,
                    "counter_color": "0",
                    "counter_source": "manual_whatsapp",
                },
            )

            _logger.info(
                "[WA-TONER] Contador BN recibido para monocromática bn=%s session=%s",
                value,
                session.id,
            )

            return (
                "📝 *Observaciones*\n\n"
                "Escribe una observación o responde *NO* para continuar.\n\n"
                + self._toner_navigation_footer(include_back=True)
            )

        # ==========================================================
        # 5) CONTADOR COLOR
        # ==========================================================
        if state == "awaiting_toner_counter_color":
            value = text_clean if text_clean.isascii() and text_clean.isdigit() and len(text_clean) <= 10 else ""

            if not value or not 0 < int(value) <= 2147483647:
                _logger.info(
                    "[WA-TONER] Contador color inválido input=%r session=%s",
                    text_clean,
                    session.id,
                )
                return (
                    "⚠️ *Contador color no válido*\n\n"
                    "Envía la lectura actual utilizando solo números. "
                    "Este dato es obligatorio para equipos color.\n\n"
                    + self._toner_navigation_footer(include_back=True)
                )

            session.advance_state(
                "awaiting_toner_observations",
                {
                    "counter_color": value,
                    "counter_source": "manual_whatsapp",
                },
            )

            _logger.info(
                "[WA-TONER] Contador color recibido color=%s session=%s",
                value,
                session.id,
            )

            return (
                "📝 *Observaciones*\n\n"
                "Escribe una observación o responde *NO* para continuar.\n\n"
                + self._toner_navigation_footer(include_back=True)
            )

        # ==========================================================
        # 6) OBSERVACIONES
        # ==========================================================
        if state == "awaiting_toner_observations":
            observations = "" if self._is_no(text_clean) else text_clean

            context = session.update_context({
                "observations": observations,
            })

            summary = self._toner_build_confirmation_summary(context)

            session.advance_state("awaiting_toner_confirmation")

            _logger.info(
                "[WA-TONER] Resumen generado session=%s context=%s",
                session.id,
                context,
            )

            return summary

        # ==========================================================
        # 7) CONFIRMACIÓN FINAL
        # ==========================================================
        if state == "awaiting_toner_confirmation":
            if not self._is_yes(text_clean):
                if self._is_no(text_clean):
                    session.reset_conversation(reason="abandoned")
                    _logger.info(
                        "[WA-TONER] Confirmación cancelada session=%s",
                        session.id,
                    )
                    return (
                        "✅ *Solicitud de tóner cancelada*\n\n"
                        "No se registró ninguna solicitud.\n\n"
                        "Escribe *MENU* para volver al menú principal."
                    )

                return (
                    "⚠️ Para finalizar, responde *SI* para registrar la solicitud, "
                    "*ATRÁS* para modificarla o *CANCELAR* para salir."
                )

            context = session.get_context()
            rec, error = self._create_toner_request(partner, session, context)

            if not rec and isinstance(error, dict) and error.get("code") == "duplicate_active":
                machine = self._toner_get_selected_machine_from_context(context)
                if machine and not self._toner_is_color_machine(machine):
                    session.reset_conversation(reason="abandoned")
                    return (error.get("message") or "Ya existe una solicitud activa.") + "\n\nEscribe MENU para otra gestión."
                # Se creó otra solicitud mientras el cliente completaba el flujo.
                # Volvemos a selección de color y no generamos un duplicado.
                session.advance_state(
                    "awaiting_toner_color",
                    {
                        "toner_colors": [],
                        "toner_color": False,
                        "toner_color_label": False,
                    },
                )
                machine = self._toner_get_selected_machine_from_context(context)
                color_menu = self._toner_build_color_menu(machine) if machine else {}
                return (
                    "%s\n\n"
                    "Mientras completabas la solicitud se registró otra solicitud "
                    "para uno de esos colores. No se creó ningún duplicado.\n\n"
                    "%s\n\n%s"
                ) % (
                    error.get("message") or "Ya existe una solicitud activa.",
                    color_menu.get("menu_text") or "Selecciona nuevamente los colores.",
                    self._toner_navigation_footer(include_back=True),
                )

            if rec:
                session.complete_flow(close_reason="completed_toner")

                _logger.info(
                    "[WA-TONER] Flujo completado session=%s rec=%s",
                    session.id,
                    rec.id,
                )

                lines = [
                    "✅ *¡Solicitud de tóner registrada!*",
                    "",
                    "📋 Referencia: *%s*" % (rec.display_name or rec.id),
                ]
                if context.get("machine_label"):
                    lines.extend(["", "🖨️ %s" % context["machine_label"]])
                colors = context.get("toner_colors") or []
                if isinstance(colors, str):
                    colors = [colors]
                if colors:
                    lines.extend([
                        "🎨 Tóner: %s" % self._toner_colors_label(colors),
                        "📦 Cantidad por color: *%s*" % (context.get("toner_quantity") or "1"),
                    ])
                lines.extend([
                    "",
                    "Nuestro equipo continuará con la atención de tu solicitud.",
                    "¡Gracias por comunicarte con nosotros!",
                ])
                return "\n".join(lines)

            handoff, human_active, business_status = (
                self._toner_create_handoff_safe(
                    partner=partner,
                    session=session,
                    initial_message=text_clean,
                    reason=(
                        "No se pudo crear la solicitud de tóner "
                        "automáticamente."
                    ),
                    context={
                        "error": error,
                        "flow_context": context,
                    },
                )
            )

            _logger.error(
                "[WA-TONER] No se pudo crear solicitud | "
                "session=%s error=%s handoff_id=%s human_active=%s "
                "business_reason=%s context=%s",
                session.id,
                error,
                handoff.id if handoff else False,
                human_active,
                business_status.get("reason") if business_status else False,
                context,
            )

            if not handoff:
                return "⚠️ No pudimos completar el registro ni la derivación. No se creó una solicitud. Inténtalo nuevamente o contacta a un asesor."

            if human_active:
                return (
                    "⚠️ *No pudimos completar el registro automáticamente*\n\n"
                    "Recibimos toda la información de la solicitud y el caso "
                    "fue derivado a nuestro equipo para completarlo.\n\n"
                    "Por favor mantente atento(a) a este chat."
                )

            return (
                "⚠️ *No pudimos completar el registro automáticamente*\n\n"
                "Recibimos la información y dejamos el caso pendiente para "
                "revisión de nuestro equipo al retomar el horario de atención.\n\n"
                "Escribe *MENU* si deseas realizar otra gestión."
            )

        # ==========================================================
        # ESTADO DESCONOCIDO
        # ==========================================================
        _logger.warning(
            "[WA-TONER] Estado no reconocido state=%s session=%s",
            state,
            session.id if session else False,
        )

        return (
            "⚠️ No pude determinar en qué paso de la solicitud te encuentras.\n\n"
            "Para continuar de forma segura, escribe *MENU* y selecciona "
            "nuevamente la opción de tóner."
        )