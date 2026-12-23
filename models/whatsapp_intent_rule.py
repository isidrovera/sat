# -*- coding: utf-8 -*-

import logging
import re
import unicodedata

from odoo import api, fields, models, _
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class WhatsappIntentRule(models.Model):
    _name = "whatsapp.intent.rule"
    _description = "Regla de intención WhatsApp"
    _order = "priority desc, sequence asc, name asc"

    # ==========================================================
    # Identificación
    # ==========================================================
    name = fields.Char(
        string="Nombre",
        required=True,
        index=True,
    )

    active = fields.Boolean(
        string="Activo",
        default=True,
        index=True,
    )

    sequence = fields.Integer(
        string="Secuencia",
        default=10,
    )

    priority = fields.Integer(
        string="Prioridad",
        default=10,
        help="Mayor prioridad se evalúa primero.",
    )

    # ==========================================================
    # Intención y acción
    # ==========================================================
    intent = fields.Char(
        string="Intención",
        required=True,
        default="unknown",
        index=True,
        help=(
            "Nombre técnico de la intención. "
            "Es dinámico para poder agregar nuevas intenciones desde XML "
            "sin modificar Python. Ejemplos: greeting, toner, onsite_service, "
            "remote_service, billing, sales, human, counter_reading."
        ),
    )

    action = fields.Selection(
        selection=[
            ("reply", "Responder"),
            ("start_flow_toner", "Iniciar flujo tóner"),
            ("start_flow_onsite", "Iniciar flujo servicio presencial"),
            ("start_flow_remote", "Iniciar flujo soporte remoto"),
            ("ask_dni", "Pedir DNI"),
            ("ask_ruc", "Pedir RUC"),
            ("select_company", "Seleccionar empresa"),
            ("create_ticket", "Crear ticket"),
            ("send_service_link", "Enviar link de servicio"),
            ("handoff", "Derivar a humano"),
            ("cancel_flow", "Cancelar flujo activo"),
            ("ai", "Usar IA"),
            ("ignore", "Ignorar"),
        ],
        string="Acción sugerida",
        default="ai",
        required=True,
        index=True,
    )

    target_flow = fields.Selection(
        selection=[
            ("none", "Ninguno"),
            ("registration", "Registro"),
            ("toner", "Solicitud de tóner"),
            ("onsite", "Servicio presencial"),
            ("remote", "Soporte remoto"),
            ("greeting", "Saludo"),
            ("other", "Otro"),
        ],
        string="Flujo destino",
        default="none",
        index=True,
        help="Si la acción inicia un flujo, qué flujo arrancar.",
    )

    response_template = fields.Char(
        string="Plantilla de respuesta",
        help="Nombre técnico de whatsapp.template a usar si action=reply.",
    )

    # ==========================================================
    # Coincidencia
    # ==========================================================
    match_type = fields.Selection(
        selection=[
            ("exact", "Exacto"),
            ("contains", "Contiene"),
            ("starts_with", "Empieza con"),
            ("ends_with", "Termina con"),
            ("regex", "Regex"),
            ("word", "Palabra completa"),
        ],
        string="Tipo coincidencia",
        default="contains",
        required=True,
    )

    pattern = fields.Char(
        string="Patrón",
        required=True,
        help="Texto, palabra clave o expresión regular según el tipo de coincidencia.",
    )

    case_sensitive = fields.Boolean(
        string="Sensible a mayúsculas",
        default=False,
    )

    min_message_length = fields.Integer(
        string="Largo mínimo mensaje",
        default=0,
        help="Si > 0, el mensaje debe tener al menos esa longitud para evaluar la regla.",
    )

    max_message_length = fields.Integer(
        string="Largo máximo mensaje",
        default=0,
        help="Si > 0, el mensaje no debe superar esa longitud.",
    )

    confidence_score = fields.Float(
        string="Score de confianza",
        default=1.0,
        digits=(3, 2),
        help="Confianza asignada cuando esta regla matchea, de 0.00 a 1.00.",
    )

    # ==========================================================
    # Aplicabilidad
    # ==========================================================
    applies_to = fields.Selection(
        selection=[
            ("all", "Todos"),
            ("new", "Contactos nuevos"),
            ("registered", "Registrados"),
            ("blocked", "Bloqueados"),
            ("human", "Modo humano"),
            ("after_hours", "Fuera de horario"),
        ],
        string="Aplica a",
        default="all",
        required=True,
        index=True,
        help=(
            "Contexto funcional al que pertenece la regla. "
            "Este campo no debe confundirse con el estado horario recibido "
            "por is_after_hours en el motor de detección."
        ),
    )

    requires_registered = fields.Boolean(
        string="Requiere registrado",
        default=False,
    )

    requires_company = fields.Boolean(
        string="Requiere empresa activa",
        default=False,
    )

    only_during_business_hours = fields.Boolean(
        string="Solo en horario laboral",
        default=False,
        help=(
            "Si está activo, la regla no se evalúa cuando el motor recibe "
            "is_after_hours=True."
        ),
    )

    only_during_idle = fields.Boolean(
        string="Solo si no hay flujo activo",
        default=False,
        help="Si True, la regla solo se evalúa cuando el cliente no está en medio de un flujo conversacional.",
    )

    applies_to_flows = fields.Char(
        string="Aplica a flujos",
        help="Lista de flujos separados por coma donde esta regla aplica. Ejemplo: toner,onsite,remote. Vacío = todos.",
    )

    # ==========================================================
    # Control de flujo
    # ==========================================================
    stop_flow = fields.Boolean(
        string="Cortar flujo",
        default=False,
    )

    allow_ai_after = fields.Boolean(
        string="Permitir IA después",
        default=True,
    )

    cancels_active_flow = fields.Boolean(
        string="Cancela flujo activo",
        default=False,
        help="Si True, al matchear esta regla se cancela el flujo conversacional activo.",
    )

    # ==========================================================
    # Notas y métricas
    # ==========================================================
    note = fields.Text(string="Notas internas")

    description = fields.Text(
        string="Descripción",
        help="Para qué sirve esta regla, visible para administradores.",
    )

    last_used_at = fields.Datetime(
        string="Último uso",
        readonly=True,
    )

    use_count = fields.Integer(
        string="Cantidad de usos",
        default=0,
        readonly=True,
    )

    last_matched_message = fields.Text(
        string="Último mensaje que matcheó",
        readonly=True,
    )

    # ==========================================================
    # SQL constraints
    # ==========================================================
    
    _unique_intent_rule_name = models.Constraint(
        'UNIQUE(name)',
        'Ya existe una regla de intención con ese nombre.',
    )


    # ==========================================================
    # Constraints
    # ==========================================================
    @api.constrains("intent")
    def _check_intent(self):
        for rule in self:
            intent = (rule.intent or "").strip()
            if not intent:
                raise ValidationError(_("La intención no puede estar vacía."))

            if not re.match(r"^[a-zA-Z0-9_\.:-]+$", intent):
                raise ValidationError(_(
                    "La intención '%s' no es válida. Usa solo letras, números, guion bajo, punto, dos puntos o guion."
                ) % intent)

    @api.constrains("match_type", "pattern")
    def _check_pattern_validity(self):
        for rule in self:
            pattern = rule._clean_pattern(rule.pattern)

            if not pattern:
                raise ValidationError(_(
                    "El patrón no puede estar vacío en la regla '%s'."
                ) % rule.name)

            if rule.match_type == "regex":
                try:
                    re.compile(pattern)
                except re.error as e:
                    _logger.error(
                        "[WA-INTENT] Regex inválido en regla id=%s name=%s pattern_raw=%r pattern_clean=%r error=%s",
                        rule.id,
                        rule.name,
                        rule.pattern,
                        pattern,
                        str(e),
                    )
                    raise ValidationError(_(
                        "El patrón regex no es válido en la regla '%s': %s"
                    ) % (rule.name, str(e)))

    @api.constrains("confidence_score")
    def _check_confidence_score(self):
        for rule in self:
            if rule.confidence_score < 0 or rule.confidence_score > 1:
                raise ValidationError(_(
                    "El score de confianza debe estar entre 0.00 y 1.00. Regla: %s."
                ) % rule.name)

    @api.constrains("min_message_length", "max_message_length")
    def _check_message_length_bounds(self):
        for rule in self:
            if rule.min_message_length < 0:
                raise ValidationError(_(
                    "El largo mínimo no puede ser negativo. Regla: %s."
                ) % rule.name)

            if rule.max_message_length < 0:
                raise ValidationError(_(
                    "El largo máximo no puede ser negativo. Regla: %s."
                ) % rule.name)

            if rule.max_message_length > 0 and rule.min_message_length > rule.max_message_length:
                raise ValidationError(_(
                    "El largo mínimo no puede ser mayor al largo máximo. Regla: %s."
                ) % rule.name)

    # ==========================================================
    # Helpers de normalización
    # ==========================================================
    def _clean_pattern(self, pattern):
        """
        Limpia patrones cargados desde XML.

        Importante:
        Cuando el XML tiene:
            <field name="pattern">
                ^\\s*(hola)\\s*$
            </field>

        Odoo puede guardar saltos de línea antes y después.
        Esta función evita que esos saltos rompan los regex.
        """
        return (pattern or "").strip()

    def _normalize_text(self, text):
        """
        Normaliza texto para comparación no sensible a mayúsculas.

        No elimina tildes porque tus reglas pueden incluir ambas formas:
        tecnico|técnico, toner|tóner, etc.
        """
        text = (text or "").strip().lower()
        text = re.sub(r"\s+", " ", text)
        return text

    def _normalize_regex_pattern(self, pattern):
        """
        Normaliza regex para evitar errores causados por formato XML.

        - Quita espacios/saltos al inicio y final.
        - Colapsa saltos de línea internos a espacios.
        - No altera escapes regex como \\s, \\d, \\b.
        """
        pattern = self._clean_pattern(pattern)
        pattern = re.sub(r"[\r\n\t]+", " ", pattern)
        pattern = re.sub(r" {2,}", " ", pattern)
        return pattern.strip()

    def _get_applies_to_flows_list(self):
        self.ensure_one()
        if not self.applies_to_flows:
            return []

        return [
            flow.strip().lower()
            for flow in self.applies_to_flows.split(",")
            if flow and flow.strip()
        ]

    # ==========================================================
    # Match
    # ==========================================================
    def _match_text(self, message):
        self.ensure_one()

        raw_message = message or ""
        raw_pattern = self.pattern or ""

        message_clean = raw_message.strip()
        pattern_clean = self._clean_pattern(raw_pattern)

        if not message_clean or not pattern_clean:
            return False

        # Validar longitud usando mensaje limpio
        msg_len = len(message_clean)

        if self.min_message_length > 0 and msg_len < self.min_message_length:
            _logger.debug(
                "[WA-INTENT] Regla descartada por largo mínimo id=%s name=%s len=%s min=%s",
                self.id,
                self.name,
                msg_len,
                self.min_message_length,
            )
            return False

        if self.max_message_length > 0 and msg_len > self.max_message_length:
            _logger.debug(
                "[WA-INTENT] Regla descartada por largo máximo id=%s name=%s len=%s max=%s",
                self.id,
                self.name,
                msg_len,
                self.max_message_length,
            )
            return False

        if self.case_sensitive:
            message_cmp = message_clean
            pattern_cmp = pattern_clean
            regex_flags = 0
        else:
            message_cmp = self._normalize_text(message_clean)
            pattern_cmp = self._normalize_text(pattern_clean)
            regex_flags = re.IGNORECASE

        if not message_cmp or not pattern_cmp:
            return False

        try:
            result = False

            if self.match_type == "exact":
                result = message_cmp == pattern_cmp

            elif self.match_type == "contains":
                result = pattern_cmp in message_cmp

            elif self.match_type == "starts_with":
                result = message_cmp.startswith(pattern_cmp)

            elif self.match_type == "ends_with":
                result = message_cmp.endswith(pattern_cmp)

            elif self.match_type == "word":
                pattern_escaped = re.escape(pattern_cmp)
                result = bool(re.search(
                    r"\b" + pattern_escaped + r"\b",
                    message_cmp,
                    flags=regex_flags,
                ))

            elif self.match_type == "regex":
                regex_pattern = self._normalize_regex_pattern(pattern_clean)

                # IGNORECASE ya resuelve las mayúsculas. No convertir el
                # patrón a minúsculas: \D, \S y \B cambiarían de significado.

                result = bool(re.search(
                    regex_pattern,
                    message_cmp,
                    flags=regex_flags,
                ))

            _logger.debug(
                "[WA-INTENT] Match test id=%s name=%s type=%s intent=%s action=%s message=%r pattern_raw=%r pattern_cmp=%r result=%s",
                self.id,
                self.name,
                self.match_type,
                self.intent,
                self.action,
                message_cmp,
                raw_pattern,
                pattern_cmp,
                result,
            )

            return result

        except Exception as e:
            _logger.exception(
                "[WA-INTENT] Error matcheando regla id=%s name=%s type=%s message=%r pattern_raw=%r error=%s",
                self.id,
                self.name,
                self.match_type,
                message_cmp,
                raw_pattern,
                str(e),
            )
            return False

    def _is_applicable(self, applies_to=False, is_after_hours=False, current_flow=False):
        """
        Verifica si la regla aplica al contexto actual.

        IMPORTANTE:
        - ``applies_to`` representa el contexto funcional/contacto que el
          controlador decidió evaluar.
        - ``is_after_hours`` representa exclusivamente si la consulta ocurre
          fuera del horario disponible para atención en tiempo real.
        - ``current_flow`` representa el flujo conversacional activo.

        Se mantienen exactamente los mismos criterios funcionales del motor.
        Los logs DEBUG únicamente permiten saber por qué una regla fue
        descartada.
        """
        self.ensure_one()

        applies_to = applies_to or False
        current_flow = current_flow or "none"

        # Filtro por tipo de contacto/contexto
        if self.applies_to == "after_hours":
            if not is_after_hours:
                return False
        elif applies_to and self.applies_to not in ("all", applies_to):
            _logger.debug(
                "[WA-INTENT] Regla no aplicable por contexto | "
                "rule_id=%s name=%s rule_applies_to=%s requested_applies_to=%s",
                self.id,
                self.name,
                self.applies_to,
                applies_to,
            )
            return False

        # Solo en horario laboral
        if self.only_during_business_hours and is_after_hours:
            _logger.debug(
                "[WA-INTENT] Regla no aplicable por horario | "
                "rule_id=%s name=%s only_business_hours=True after_hours=True",
                self.id,
                self.name,
            )
            return False

        # Solo cuando no hay flujo activo
        if self.only_during_idle and current_flow and current_flow != "none":
            _logger.debug(
                "[WA-INTENT] Regla no aplicable por flujo activo | "
                "rule_id=%s name=%s current_flow=%s",
                self.id,
                self.name,
                current_flow,
            )
            return False

        # Filtro por flujos específicos
        if self.applies_to_flows:
            flows_filter = self._get_applies_to_flows_list()
            if flows_filter and current_flow.lower() not in flows_filter:
                _logger.debug(
                    "[WA-INTENT] Regla no aplicable por lista de flujos | "
                    "rule_id=%s name=%s current_flow=%s allowed_flows=%s",
                    self.id,
                    self.name,
                    current_flow,
                    flows_filter,
                )
                return False

        return True

    # ==========================================================
    # Create / Write
    # ==========================================================
    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("intent"):
                vals["intent"] = vals["intent"].strip()

            if vals.get("pattern"):
                vals["pattern"] = vals["pattern"].strip()

        rules = super().create(vals_list)

        for rule in rules:
            _logger.info(
                "[WA-INTENT] Regla creada id=%s name=%s intent=%s action=%s match_type=%s pattern=%r",
                rule.id,
                rule.name,
                rule.intent,
                rule.action,
                rule.match_type,
                rule.pattern,
            )

        return rules

    def write(self, vals):
        vals = dict(vals or {})

        if vals.get("intent"):
            vals["intent"] = vals["intent"].strip()

        if vals.get("pattern"):
            vals["pattern"] = vals["pattern"].strip()

        result = super().write(vals)

        if any(k in vals for k in ("pattern", "match_type", "intent", "action", "active", "applies_to")):
            for rule in self:
                _logger.info(
                    "[WA-INTENT] Regla modificada id=%s name=%s intent=%s action=%s active=%s applies_to=%s match_type=%s",
                    rule.id,
                    rule.name,
                    rule.intent,
                    rule.action,
                    rule.active,
                    rule.applies_to,
                    rule.match_type,
                )

        return result

    # ==========================================================
    # Detección de intent
    # ==========================================================
    @api.model
    def detect_intent(self, message, partner=False, applies_to=False, is_after_hours=False, current_flow=False):
        message_clean = (message or "").strip()

        if not message_clean:
            _logger.debug("[WA-INTENT] detect_intent sin mensaje")
            return {
                "found": False,
                "intent": "unknown",
                "action": "ai",
                "confidence_score": 0.0,
            }

        _logger.info(
            "[WA-INTENT] Detectando intención | message=%r contact_scope=%s after_hours=%s flow=%s partner=%s",
            (message_clean[:80] + "...") if len(message_clean) > 80 else message_clean,
            applies_to,
            is_after_hours,
            current_flow,
            partner.id if partner else False,
        )

        domain = [("active", "=", True)]
        rules = self.search(domain, order="priority desc, sequence asc, name asc")

        _logger.debug("[WA-INTENT] Evaluando %s reglas activas", len(rules))

        for rule in rules:
            try:
                if not rule._is_applicable(
                    applies_to=applies_to,
                    is_after_hours=is_after_hours,
                    current_flow=current_flow,
                ):
                    continue

                if rule.requires_registered and (not partner or partner.whatsapp_registration_state != "registered"):
                    continue
                if rule.requires_company and (not partner or not partner.whatsapp_active_company_id):
                    continue
                if not rule._match_text(message_clean):
                    continue

                try:
                    with self.env.cr.savepoint():
                        rule.sudo().write({
                            "last_used_at": fields.Datetime.now(),
                            "use_count": rule.use_count + 1,
                            "last_matched_message": message_clean[:500],
                        })
                except Exception as e:
                    _logger.warning(
                        "[WA-INTENT] No se pudo actualizar métricas regla id=%s error=%s",
                        rule.id,
                        str(e),
                    )

                _logger.info(
                    "[WA-INTENT] Regla seleccionada | rule=%s id=%s intent=%s action=%s score=%s template=%s target_flow=%s",
                    rule.name,
                    rule.id,
                    rule.intent,
                    rule.action,
                    rule.confidence_score,
                    rule.response_template or False,
                    rule.target_flow,
                )

                return {
                    "found": True,
                    "rule_id": rule.id,
                    "name": rule.name,
                    "intent": rule.intent,
                    "action": rule.action,
                    "target_flow": rule.target_flow,
                    "response_template": rule.response_template or False,
                    "requires_registered": rule.requires_registered,
                    "requires_company": rule.requires_company,
                    "stop_flow": rule.stop_flow,
                    "allow_ai_after": rule.allow_ai_after,
                    "cancels_active_flow": rule.cancels_active_flow,
                    "confidence_score": rule.confidence_score,
                }

            except Exception as e:
                _logger.exception(
                    "[WA-INTENT] Error evaluando regla id=%s name=%s error=%s",
                    rule.id,
                    rule.name,
                    str(e),
                )
                continue

        _logger.info(
            "[WA-INTENT] Sin coincidencia | message=%r contact_scope=%s flow=%s evaluated_rules=%s",
            (message_clean[:80] + "...") if len(message_clean) > 80 else message_clean,
            applies_to,
            current_flow,
            len(rules),
        )

        return {
            "found": False,
            "intent": "unknown",
            "action": "ai",
            "confidence_score": 0.0,
        }

    @api.model
    def detect_intent_with_alternatives(
        self,
        message,
        partner=False,
        applies_to=False,
        is_after_hours=False,
        current_flow=False,
        max_alternatives=3,
    ):
        """
        Devuelve la mejor coincidencia y alternativas.

        Se mantiene separado de detect_intent para que otro motor,
        por ejemplo IA/Gemini, pueda usar las alternativas como referencia.
        """
        message_clean = (message or "").strip()

        if not message_clean:
            return {
                "found": False,
                "matches": [],
            }

        domain = [("active", "=", True)]
        rules = self.search(domain, order="priority desc, sequence asc, name asc")

        matches = []

        for rule in rules:
            try:
                if not rule._is_applicable(
                    applies_to=applies_to,
                    is_after_hours=is_after_hours,
                    current_flow=current_flow,
                ):
                    continue

                if rule.requires_registered and (not partner or partner.whatsapp_registration_state != "registered"):
                    continue
                if rule.requires_company and (not partner or not partner.whatsapp_active_company_id):
                    continue
                if not rule._match_text(message_clean):
                    continue

                matches.append({
                    "rule_id": rule.id,
                    "name": rule.name,
                    "intent": rule.intent,
                    "action": rule.action,
                    "target_flow": rule.target_flow,
                    "response_template": rule.response_template or False,
                    "requires_registered": rule.requires_registered,
                    "requires_company": rule.requires_company,
                    "stop_flow": rule.stop_flow,
                    "allow_ai_after": rule.allow_ai_after,
                    "cancels_active_flow": rule.cancels_active_flow,
                    "confidence_score": rule.confidence_score,
                    "priority": rule.priority,
                    "sequence": rule.sequence,
                })

                if len(matches) >= max_alternatives:
                    break

            except Exception as e:
                _logger.exception(
                    "[WA-INTENT] Error en alternatives regla id=%s name=%s error=%s",
                    rule.id,
                    rule.name,
                    str(e),
                )

        _logger.info(
            "[WA-INTENT] Alternativas evaluadas | message=%r matches=%s",
            (message_clean[:80] + "...") if len(message_clean) > 80 else message_clean,
            len(matches),
        )

        return {
            "found": bool(matches),
            "matches": matches,
        }

    # ==========================================================
    # Clasificación conversacional OpenWA (sin ejecutar operaciones)
    # ==========================================================
    @api.model
    def _conversation_normalize(self, message):
        """Normalización exclusiva de comandos; no altera regex configurados."""
        text = unicodedata.normalize("NFD", str(message or "").casefold())
        text = "".join(c for c in text if not unicodedata.combining(c))
        return re.sub(r"\s+", " ", text).strip(" \t\r\n¿?¡!.,;")

    @api.model
    def _conversation_route(self, message, current_flow="none", step="idle",
                            menu_active=False, pending_confirmation=False):
        """Clasifica únicamente órdenes inequívocas y conserva los datos del flujo.

        El gateway debe llamar después de autenticar, identificar y verificar
        permisos. Los resultados son sugerencias de ruta, no autorizaciones.
        Los números fuera de un menú explícito nunca crean operaciones.
        El texto libre se entrega a Gemini, incluso con un flujo activo.
        """
        text = self._conversation_normalize(message)
        active = bool(current_flow and current_flow != "none" and step != "idle")
        result = {"route": "ai", "intent": False, "active_flow": active,
                  "preserve_flow": active, "requires_confirmation": False}
        if not text:
            return dict(result, route="empty")
        commands = {
            "menu": "menu", "inicio": "menu", "opciones": "menu", "ayuda": "menu",
            "atras": "back", "volver": "back", "regresar": "back", "retroceder": "back",
            "cancelar": "cancel", "cancela": "cancel", "anular": "cancel",
            "continuar": "resume", "retomar": "resume", "continuemos": "resume",
            "cambiar empresa": "select_company", "ver empresa": "select_company",
        }
        if text in commands:
            return dict(result, route="command", intent=commands[text])
        if pending_confirmation or (active and step.endswith("confirmation")):
            if text in {"si", "no", "confirmo", "confirmar"}:
                return dict(result, route="flow_input", intent="confirmation",
                            value=text, requires_confirmation=True)
        # Una petición expresa de persona no equivale a una avería.
        if re.fullmatch(r"(?:por favor |quiero |necesito |puedo |quisiera |deseo |me gustaria )?(?:hablar|comunicarme|contactar)(?: con)? (?:un |una |el |la )?(?:tecnico|asesor|persona|humano|operador)(?: por favor)?", text):
            return dict(result, route="command", intent="human")
        if text in {"gracias", "muchas gracias", "mil gracias", "muy amable"}:
            return dict(result, route="social", intent="thanks")
        if text in {"hasta luego", "hasta pronto", "adios", "chau", "chao"}:
            return dict(result, route="social", intent="goodbye")
        # Solo un número íntegro puede saltar la interpretación de Gemini,
        # y únicamente en pasos que esperan un dato numérico inequívoco.
        # No normalizar signos ni concatenar listas: 3, 10 no equivale a 310.
        raw = str(message or "").strip()
        numeric_steps = {
            "awaiting_company_selection",
            "awaiting_machine_selection_toner",
            "awaiting_machine_selection_onsite",
            "awaiting_toner_color",
            "awaiting_toner_quantity",
            "awaiting_toner_counter_bn",
            "awaiting_toner_counter_color",
        }
        if re.fullmatch(r"[0-9]+", raw):
            if active and not pending_confirmation and step in numeric_steps:
                return dict(result, route="flow_input", intent=False, value=raw)
            if not active and not pending_confirmation and menu_active and raw in {"1", "2", "3", "4", "5"}:
                return dict(result, route="menu_option", intent={
                    "1": "toner", "2": "onsite_service", "3": "remote_service",
                    "4": "human", "5": "select_company",
                }[raw])
        # El resto (listas, referencias, fechas, códigos y texto libre)
        # debe interpretarse con el contexto conversacional, no como índice.
        return result

    # ==========================================================
    # Acciones backend
    # ==========================================================
    def action_test_pattern(self):
        """
        Acción manual para ver configuración de la regla.
        """
        self.ensure_one()

        _logger.info(
            "[WA-INTENT] Test manual de regla id=%s name=%s",
            self.id,
            self.name,
        )

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Regla: %s") % self.name,
                "message": _(
                    "Patrón: %s\n"
                    "Tipo: %s\n"
                    "Intent: %s\n"
                    "Acción: %s\n\n"
                    "Para probar contra un texto, usa el método detect_intent desde la API."
                ) % (
                    self.pattern,
                    self.match_type,
                    self.intent,
                    self.action,
                ),
                "type": "info",
                "sticky": True,
            },
        }

    def action_reset_use_count(self):
        for rule in self:
            _logger.info(
                "[WA-INTENT] Reset use_count regla id=%s previo=%s",
                rule.id,
                rule.use_count,
            )
            rule.write({
                "use_count": 0,
                "last_used_at": False,
                "last_matched_message": False,
            })

        return True

    def action_toggle_active(self):
        for rule in self:
            rule.active = not rule.active
            _logger.info(
                "[WA-INTENT] Toggle active regla id=%s name=%s active=%s",
                rule.id,
                rule.name,
                rule.active,
            )

        return True