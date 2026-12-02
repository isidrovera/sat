# -*- coding: utf-8 -*-

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from odoo import api, fields, models, _
from odoo.exceptions import ValidationError


_logger = logging.getLogger(__name__)


class WhatsappBusinessHours(models.Model):
    _name = "whatsapp.business.hours"
    _description = "Horario de atención WhatsApp"
    _order = "day_of_week asc"

    # ==========================================================
    # Identificación
    # ==========================================================
    name = fields.Char(
        string="Nombre",
        compute="_compute_name",
        store=True,
    )

    day_of_week = fields.Selection(
        selection=[
            ("0", "Lunes"),
            ("1", "Martes"),
            ("2", "Miércoles"),
            ("3", "Jueves"),
            ("4", "Viernes"),
            ("5", "Sábado"),
            ("6", "Domingo"),
        ],
        string="Día",
        required=True,
        index=True,
    )

    active = fields.Boolean(
        string="Activo",
        default=True,
        help="Permite habilitar o deshabilitar esta configuración de horario.",
    )

    is_workday = fields.Boolean(
        string="Día laboral",
        default=True,
        help=(
            "Si está desmarcado, el día se considera cerrado para atención "
            "en tiempo real."
        ),
    )

    # ==========================================================
    # Horario laboral
    # ==========================================================
    open_time = fields.Float(
        string="Hora apertura",
        default=8.5,
        help="Usar formato decimal. Ejemplo: 8.5 = 08:30.",
    )

    close_time = fields.Float(
        string="Hora cierre",
        default=18.0,
        help="Usar formato decimal. Ejemplo: 18.5 = 18:30.",
    )

    has_break = fields.Boolean(
        string="Tiene refrigerio",
        default=True,
        help="Indica si este día tiene un intervalo de refrigerio.",
    )

    break_start = fields.Float(
        string="Inicio refrigerio",
        default=13.0,
        help="Hora de inicio del refrigerio en formato decimal.",
    )

    break_end = fields.Float(
        string="Fin refrigerio",
        default=14.0,
        help="Hora de fin del refrigerio en formato decimal.",
    )

    # ==========================================================
    # Saludos por período del día
    # ==========================================================
    morning_end = fields.Float(
        string="Fin de la mañana",
        default=12.0,
        help=(
            "Hora hasta la cual se considera 'mañana' para seleccionar "
            "el saludo correspondiente."
        ),
    )

    afternoon_end = fields.Float(
        string="Fin de la tarde",
        default=19.0,
        help=(
            "Hora hasta la cual se considera 'tarde' para seleccionar "
            "el saludo correspondiente."
        ),
    )

    # ==========================================================
    # Mensajes de respaldo
    # ==========================================================
    after_hours_message = fields.Text(
        string="Mensaje fuera de horario",
        default=(
            "En este momento nuestro equipo se encuentra fuera del horario "
            "habitual de atención. Puedes registrar por este canal una "
            "solicitud de tóner o servicio técnico y nuestro equipo la "
            "revisará al retomar sus actividades. La asistencia remota y "
            "la atención directa con un técnico estarán disponibles "
            "nuevamente dentro del horario de atención."
        ),
        help=(
            "Mensaje de respaldo utilizado cuando no se puede renderizar "
            "la plantilla configurada para fuera de horario."
        ),
    )

    break_message = fields.Text(
        string="Mensaje en refrigerio",
        default=(
            "En este momento nuestro equipo se encuentra en horario de "
            "refrigerio. Puedes registrar por este canal una solicitud de "
            "tóner o servicio técnico y quedará disponible para continuar "
            "su atención al retomar nuestras actividades. La asistencia "
            "remota y la atención directa con un técnico estarán disponibles "
            "nuevamente al finalizar el horario de refrigerio."
        ),
        help=(
            "Mensaje de respaldo utilizado cuando no se puede renderizar "
            "la plantilla configurada para refrigerio."
        ),
    )

    # ==========================================================
    # Plantillas asociadas
    # ==========================================================
    template_after_hours = fields.Char(
        string="Plantilla fuera de horario",
        default="after_hours",
        help=(
            "Nombre técnico de whatsapp.template utilizado cuando la "
            "atención se encuentra fuera de horario."
        ),
    )

    template_break = fields.Char(
        string="Plantilla refrigerio",
        default="in_break",
        help=(
            "Nombre técnico de whatsapp.template utilizado durante el "
            "horario de refrigerio."
        ),
    )

    template_greeting_morning = fields.Char(
        string="Plantilla saludo mañana",
        default="greeting_morning",
        help="Nombre técnico de la plantilla utilizada para el saludo de mañana.",
    )

    template_greeting_afternoon = fields.Char(
        string="Plantilla saludo tarde",
        default="greeting_afternoon",
        help="Nombre técnico de la plantilla utilizada para el saludo de tarde.",
    )

    template_greeting_evening = fields.Char(
        string="Plantilla saludo noche",
        default="greeting_evening",
        help="Nombre técnico de la plantilla utilizada para el saludo de noche.",
    )

    note = fields.Text(
        string="Notas internas",
        help="Observaciones administrativas sobre la configuración del horario.",
    )

    # ==========================================================
    # Restricciones SQL
    # ==========================================================
    
    _unique_whatsapp_business_day = models.Constraint(
        'UNIQUE(day_of_week)',
        'Ya existe una configuración de horario para este día.',
    )


    # ==========================================================
    # Computes
    # ==========================================================
    @api.depends("day_of_week")
    def _compute_name(self):
        day_map = dict(self._fields["day_of_week"].selection)

        for rec in self:
            rec.name = day_map.get(rec.day_of_week, "Horario")

    # ==========================================================
    # Constraints
    # ==========================================================
    @api.constrains(
        "is_workday",
        "has_break",
        "open_time",
        "close_time",
        "break_start",
        "break_end",
        "morning_end",
        "afternoon_end",
    )
    def _check_hours(self):
        """
        Valida que todos los valores horarios sean coherentes.

        Se conserva la misma lógica funcional:
        - Todas las horas deben estar entre 0 y 23.99.
        - En un día laboral, apertura < cierre.
        - Si existe refrigerio, inicio < fin.
        - El refrigerio debe estar dentro del horario laboral.
        - El final de la mañana debe ser anterior al final de la tarde.
        """
        for rec in self:
            for field_name in [
                "open_time",
                "close_time",
                "break_start",
                "break_end",
                "morning_end",
                "afternoon_end",
            ]:
                value = rec[field_name]

                if value < 0 or value >= 24:
                    raise ValidationError(
                        _("Las horas deben estar entre 0 y 23.99.")
                    )

            if rec.is_workday and rec.open_time >= rec.close_time:
                raise ValidationError(
                    _("La hora de apertura debe ser menor que la hora de cierre.")
                )

            if rec.has_break:
                if rec.break_start >= rec.break_end:
                    raise ValidationError(
                        _(
                            "El inicio de refrigerio debe ser menor "
                            "que el fin de refrigerio."
                        )
                    )

                if (
                    rec.break_start < rec.open_time
                    or rec.break_end > rec.close_time
                ):
                    raise ValidationError(
                        _("El refrigerio debe estar dentro del horario laboral.")
                    )

            if rec.morning_end >= rec.afternoon_end:
                raise ValidationError(
                    _(
                        "El fin de la mañana debe ser menor "
                        "que el fin de la tarde."
                    )
                )

    # ==========================================================
    # Intervalos laborales compartidos con el planificador SAT
    # ==========================================================
    @api.model
    def get_working_intervals(self, work_date):
        """Devuelve intervalos regulares en horas decimales locales.

        No aplica feriados ni excepciones individuales: corresponden al
        calendario y al perfil técnico, respectivamente. No altera la
        lógica conversacional de WhatsApp.
        """
        if not work_date:
            raise ValidationError(_("Debe indicar una fecha laboral."))

        work_date = fields.Date.to_date(work_date)
        horario = self.search([
            ("day_of_week", "=", str(work_date.weekday())),
            ("active", "=", True),
        ], limit=1)

        resultado = {
            "disponible": False,
            "intervalos": [],
            "horas_laborales": 0.0,
            "origen": "sin_configuracion",
        }

        if not horario:
            _logger.warning("[WA-HOURS] Sin horario activo para %s", work_date)
            return resultado

        if not horario.is_workday:
            resultado["origen"] = "dia_no_laboral"
            return resultado

        inicio = horario.open_time
        fin = horario.close_time
        if not 0.0 <= inicio < fin < 24.0:
            resultado["origen"] = "horario_invalido"
            _logger.warning("[WA-HOURS] Horario inválido para %s", work_date)
            return resultado

        intervalos = [(inicio, fin)]
        if horario.has_break:
            pausa_inicio = horario.break_start
            pausa_fin = horario.break_end
            if not inicio <= pausa_inicio < pausa_fin <= fin:
                resultado["origen"] = "horario_invalido"
                _logger.warning("[WA-HOURS] Refrigerio inválido para %s", work_date)
                return resultado
            intervalos = [(inicio, pausa_inicio), (pausa_fin, fin)]

        intervalos = [(a, b) for a, b in intervalos if a < b]
        resultado.update({
            "disponible": bool(intervalos),
            "intervalos": intervalos,
            "horas_laborales": sum(b - a for a, b in intervalos),
            "origen": "horario_regular",
        })
        return resultado

    # ==========================================================
    # Helpers de presentación
    # ==========================================================
    def _float_to_hhmm(self, value):
        """
        Convierte una hora decimal a HH:MM.

        Ejemplos:
            8.5  -> 08:30
            13.0 -> 13:00
        """
        hours = int(value)
        minutes = int(round((value - hours) * 60))

        if minutes == 60:
            hours += 1
            minutes = 0

        return "%02d:%02d" % (hours, minutes)

    def get_display_hours(self):
        """
        Devuelve una representación legible del horario configurado.
        """
        self.ensure_one()

        if not self.is_workday:
            return "Cerrado"

        text = "%s - %s" % (
            self._float_to_hhmm(self.open_time),
            self._float_to_hhmm(self.close_time),
        )

        if self.has_break:
            text += " / Refrigerio %s - %s" % (
                self._float_to_hhmm(self.break_start),
                self._float_to_hhmm(self.break_end),
            )

        return text

    # ==========================================================
    # Helpers de saludo
    # ==========================================================
    def get_greeting_period(self, current_hour_float):
        """
        Determina el período del día según la hora.

        :param current_hour_float: hora decimal, por ejemplo 14.5 = 14:30.
        :return: 'morning' | 'afternoon' | 'evening'
        """
        self.ensure_one()

        if current_hour_float < self.morning_end:
            return "morning"

        if current_hour_float < self.afternoon_end:
            return "afternoon"

        return "evening"

    def get_greeting_template_name(self, current_hour_float):
        """
        Devuelve el nombre técnico de la plantilla de saludo correspondiente
        al período actual.
        """
        self.ensure_one()

        period = self.get_greeting_period(current_hour_float)

        if period == "morning":
            return self.template_greeting_morning or "greeting_morning"

        if period == "afternoon":
            return self.template_greeting_afternoon or "greeting_afternoon"

        return self.template_greeting_evening or "greeting_evening"

    # ==========================================================
    # Evaluación del estado del horario
    # ==========================================================
    def evaluate_status(self, current_hour_float):
        """
        Evalúa el estado de atención para una hora determinada.

        IMPORTANTE:
        Este método únicamente clasifica el estado del horario.

        No decide qué servicios puede o no puede utilizar el cliente.
        Esa decisión corresponde a la capa conversacional/controlador.

        Estados conservados:
            open
                Horario laboral y fuera del intervalo de refrigerio.

            break
                Dentro del intervalo configurado como refrigerio.

            after_hours
                Día laboral, pero antes de apertura o después del cierre.

            closed_day
                Día configurado como no laboral.

        :param current_hour_float: hora decimal.
        :return: dict con is_open, reason, message, template_name,
                 display_hours y period.
        """
        self.ensure_one()

        # ------------------------------------------------------
        # Día configurado como no laboral
        # ------------------------------------------------------
        if not self.is_workday:
            _logger.info(
                "[WA-HOURS] Estado horario | "
                "day=%s hour=%s status=closed_day is_open=False "
                "display_hours=%s",
                self.day_of_week,
                current_hour_float,
                self.get_display_hours(),
            )

            return {
                "is_open": False,
                "reason": "closed_day",
                "reason_label": "Día no laboral",
                "message": self.after_hours_message,
                "template_name": self.template_after_hours or "after_hours",
                "display_hours": self.get_display_hours(),
                "period": self.get_greeting_period(current_hour_float),
            }

        # ------------------------------------------------------
        # Cálculo normal del día
        # ------------------------------------------------------
        in_work = self.open_time <= current_hour_float < self.close_time

        in_break = (
            self.has_break
            and self.break_start <= current_hour_float < self.break_end
        )

        # ------------------------------------------------------
        # Refrigerio
        # ------------------------------------------------------
        if in_break:
            _logger.info(
                "[WA-HOURS] Estado horario | "
                "day=%s hour=%s status=break is_open=False "
                "open=%s close=%s break_start=%s break_end=%s",
                self.day_of_week,
                current_hour_float,
                self.open_time,
                self.close_time,
                self.break_start,
                self.break_end,
            )

            return {
                "is_open": False,
                "reason": "break",
                "reason_label": "Refrigerio",
                "message": self.break_message,
                "template_name": self.template_break or "in_break",
                "display_hours": self.get_display_hours(),
                "period": self.get_greeting_period(current_hour_float),
            }

        # ------------------------------------------------------
        # Fuera de horario
        # ------------------------------------------------------
        if not in_work:
            _logger.info(
                "[WA-HOURS] Estado horario | "
                "day=%s hour=%s status=after_hours is_open=False "
                "open=%s close=%s",
                self.day_of_week,
                current_hour_float,
                self.open_time,
                self.close_time,
            )

            return {
                "is_open": False,
                "reason": "after_hours",
                "reason_label": "Fuera de horario",
                "message": self.after_hours_message,
                "template_name": self.template_after_hours or "after_hours",
                "display_hours": self.get_display_hours(),
                "period": self.get_greeting_period(current_hour_float),
            }

        # ------------------------------------------------------
        # Horario abierto
        # ------------------------------------------------------
        _logger.info(
            "[WA-HOURS] Estado horario | "
            "day=%s hour=%s status=open is_open=True "
            "open=%s close=%s",
            self.day_of_week,
            current_hour_float,
            self.open_time,
            self.close_time,
        )

        return {
            "is_open": True,
            "reason": "open",
            "reason_label": "Abierto",
            "message": False,
            "template_name": False,
            "display_hours": self.get_display_hours(),
            "period": self.get_greeting_period(current_hour_float),
        }

    # ==========================================================
    # Inicialización de datos por defecto
    # ==========================================================
    @api.model
    def init_default_hours(self):
        """
        Crea o actualiza la configuración horaria base.

        Se conserva exactamente la configuración funcional existente.
        """
        _logger.info(
            "[WA-HOURS] Inicializando configuración de horarios por defecto"
        )

        defaults = [
            ("0", True, 8.5, 18.5, True, 13.0, 14.0),   # Lunes
            ("1", True, 8.5, 18.5, True, 13.0, 14.0),   # Martes
            ("2", True, 8.5, 18.5, True, 13.0, 14.0),   # Miércoles
            ("3", True, 8.5, 18.0, True, 13.0, 14.0),   # Jueves
            ("4", True, 8.5, 18.0, True, 13.0, 14.0),   # Viernes
            ("5", True, 9.0, 13.0, False, 0.0, 0.0),    # Sábado
            ("6", False, 0.0, 0.0, False, 0.0, 0.0),    # Domingo
        ]

        created = 0
        updated = 0

        for (
            day,
            is_workday,
            open_time,
            close_time,
            has_break,
            break_start,
            break_end,
        ) in defaults:
            existing = self.search(
                [("day_of_week", "=", day)],
                limit=1,
            )

            vals = {
                "day_of_week": day,
                "is_workday": is_workday,
                "open_time": open_time,
                "close_time": close_time,
                "has_break": has_break,
                "break_start": break_start,
                "break_end": break_end,
                "active": True,
            }

            if existing:
                existing.write(vals)
                updated += 1

                _logger.info(
                    "[WA-HOURS] Horario actualizado | "
                    "day=%s open=%s close=%s has_break=%s "
                    "break_start=%s break_end=%s is_workday=%s",
                    day,
                    open_time,
                    close_time,
                    has_break,
                    break_start,
                    break_end,
                    is_workday,
                )

            else:
                self.create(vals)
                created += 1

                _logger.info(
                    "[WA-HOURS] Horario creado | "
                    "day=%s open=%s close=%s has_break=%s "
                    "break_start=%s break_end=%s is_workday=%s",
                    day,
                    open_time,
                    close_time,
                    has_break,
                    break_start,
                    break_end,
                    is_workday,
                )

        _logger.info(
            "[WA-HOURS] Inicialización completada | created=%s updated=%s",
            created,
            updated,
        )

        return {
            "created": created,
            "updated": updated,
        }


    # ==========================================================
    # API de calendario conversacional (sin modificar el planificador)
    # ==========================================================
    @api.model
    def _conversation_now(self):
        return datetime.now(ZoneInfo("America/Lima"))

    @api.model
    def _conversation_day(self, work_date):
        """Fuente única de horarios efectivos, sin escribir en el calendario."""
        if not work_date:
            raise ValidationError(_("Debe indicar una fecha."))
        work_date = fields.Date.to_date(work_date)
        Calendar = self.env["whatsapp.calendar.event"].sudo()
        effective = Calendar.get_working_intervals(work_date)
        origin = effective.get("origen")
        intervals = effective.get("intervalos") or []
        event = Calendar.browse(effective.get("evento_id") or []).exists()
        regular = self.sudo().search([
            ("day_of_week", "=", str(work_date.weekday())),
            ("active", "=", True),
        ], limit=1)
        known = origin in ("horario_regular", "horario_especial", "dia_no_laboral", "cierre_calendario")
        working = bool(known and intervals)
        opening = closing = break_start = break_end = None
        if working:
            if origin == "horario_especial" and event:
                opening, closing = event.special_open_time, event.special_close_time
                if event.has_special_break:
                    break_start, break_end = event.special_break_start, event.special_break_end
            elif regular:
                opening, closing = regular.open_time, regular.close_time
                if regular.has_break:
                    break_start, break_end = regular.break_start, regular.break_end
        fmt = lambda value: self._float_to_hhmm(value) if value is not None else None
        label = (event.name if event else False) or {
            "horario_regular": "Horario habitual",
            "dia_no_laboral": "Día no laboral",
            "sin_configuracion": "Sin horario configurado",
            "horario_invalido": "Horario inválido",
            "horario_especial_invalido": "Horario especial inválido",
            "conflicto_horarios_especiales": "Horarios especiales en conflicto",
        }.get(origin, "Horario no confirmado")
        display = "Horario no confirmado" if not known else "Cerrado"
        if working:
            display = "%s - %s" % (fmt(opening), fmt(closing))
            if break_start is not None:
                display += " / Refrigerio %s - %s" % (fmt(break_start), fmt(break_end))
        return {
            "date": work_date.isoformat(),
            "weekday": dict(self._fields["day_of_week"].selection)[str(work_date.weekday())],
            "timezone": "America/Lima",
            "configured": known,
            "is_workday": working,
            "origin": origin,
            "reason_label": label,
            "holiday": bool(effective.get("feriado")),
            "event_id": event.id if event else False,
            "display_hours": display,
            "opening": fmt(opening), "closing": fmt(closing),
            "break_start": fmt(break_start), "break_end": fmt(break_end),
            "intervals": [{"start": fmt(a), "end": fmt(b)} for a, b in intervals],
            "_intervals": intervals,
            "_break": (break_start, break_end),
        }

    @api.model
    def get_conversation_schedule(self, dates):
        """Consulta de 1 a 31 fechas ISO; no confundir día laboral con abierto ahora."""
        if not isinstance(dates, (list, tuple)) or not 1 <= len(dates) <= 31:
            raise ValidationError(_("Indique entre 1 y 31 fechas."))
        result = []
        for value in dates:
            day = self._conversation_day(value)
            day.pop("_intervals")
            day.pop("_break")
            result.append(day)
        return result

    @api.model
    def get_conversation_status(self, check_dt=None):
        """Estado para un instante concreto. Naive datetime se interpreta en Lima."""
        zone = ZoneInfo("America/Lima")
        check_dt = check_dt or self._conversation_now()
        if not isinstance(check_dt, datetime):
            raise ValidationError(_("Debe indicar una fecha y hora válida."))
        check_dt = check_dt.replace(tzinfo=zone) if check_dt.tzinfo is None else check_dt.astimezone(zone)
        day = self._conversation_day(check_dt.date())
        intervals = day.pop("_intervals")
        break_start, break_end = day.pop("_break")
        hour = check_dt.hour + check_dt.minute / 60 + check_dt.second / 3600
        is_open = any(a <= hour < b for a, b in intervals)
        in_break = break_start is not None and break_start <= hour < break_end
        special = day["origin"] == "horario_especial"
        if not day["configured"]:
            reason = "no_hours_config"
        elif day["origin"] == "cierre_calendario":
            event = self.env["whatsapp.calendar.event"].sudo().browse(day["event_id"])
            reason = event.event_type
        elif not day["is_workday"]:
            reason = "closed_day"
        elif in_break:
            reason = "special_hours_break" if special else "break"
        elif is_open:
            reason = "special_hours_open" if special else "open"
        else:
            reason = "special_hours_closed" if special else "after_hours"
        day.update({"is_open": is_open, "reason": reason,
                    "checked_at": check_dt.isoformat(), "in_break": in_break})
        return day

    @api.model
    def get_next_conversation_opening(self, check_dt=None, max_days=31):
        """Próximo inicio de intervalo; no supone que días sin configurar estén abiertos."""
        zone = ZoneInfo("America/Lima")
        check_dt = check_dt or self._conversation_now()
        if not isinstance(check_dt, datetime):
            raise ValidationError(_("Debe indicar una fecha y hora válida."))
        check_dt = check_dt.replace(tzinfo=zone) if check_dt.tzinfo is None else check_dt.astimezone(zone)
        max_days = max(1, min(int(max_days), 90))
        for offset in range(max_days + 1):
            date = check_dt.date() + timedelta(days=offset)
            day = self._conversation_day(date)
            if not day["configured"]:
                return {"found": False, "reason": "calendar_unconfirmed", "date": date.isoformat()}
            for start, end in day["_intervals"]:
                midnight = datetime.combine(date, datetime.min.time(), tzinfo=zone)
                opening = midnight + timedelta(seconds=round(start * 3600))
                if opening > check_dt:
                    return {"found": True, "date": date.isoformat(), "time": self._float_to_hhmm(start),
                            "datetime": opening.isoformat(), "timezone": "America/Lima"}
        return {"found": False, "reason": "no_opening_in_range"}
