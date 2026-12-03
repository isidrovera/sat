# -*- coding: utf-8 -*-

import json
import logging
import re

from odoo import api, fields, models, _
from odoo.exceptions import ValidationError, UserError

_logger = logging.getLogger(__name__)


class WhatsappHandoff(models.Model):
    """
    Derivaciones de WhatsApp hacia atención humana o revisión manual.

    Un handoff puede permanecer en estado pending sin activar modo humano.
    Esto permite registrar casos fuera de horario sin prometer atención
    inmediata.

    El modo humano se sincroniza cuando un handoff es realmente tomado y
    se libera de forma segura cuando ya no quedan derivaciones activas.
    """

    _name = "whatsapp.handoff"
    _description = "Derivación humana WhatsApp"
    _order = "taken_at desc, id desc"

    name = fields.Char(
        string="Referencia",
        default="Derivación WhatsApp",
        required=True,
        index=True,
    )

    session_id = fields.Many2one(
        comodel_name="whatsapp.session",
        string="Sesión",
        index=True,
        ondelete="set null",
    )

    partner_id = fields.Many2one(
        comodel_name="res.partner",
        string="Contacto",
        required=True,
        index=True,
        ondelete="cascade",
    )

    company_id = fields.Many2one(
        comodel_name="res.partner",
        string="Empresa",
        domain=[("is_company", "=", True)],
        index=True,
        ondelete="set null",
    )

    # ==========================================================
    # Estado y prioridad
    # ==========================================================
    state = fields.Selection(
        selection=[
            ("pending", "Pendiente"),
            ("assigned", "Asignado"),
            ("open", "Activo"),
            ("released", "Liberado"),
            ("cancelled", "Cancelado"),
            ("escalated", "Escalado"),
        ],
        string="Estado",
        default="pending",
        required=True,
        index=True,
    )

    priority = fields.Selection(
        selection=[
            ("0", "Baja"),
            ("1", "Normal"),
            ("2", "Alta"),
            ("3", "Crítica"),
        ],
        string="Prioridad",
        default="1",
        index=True,
    )

    handoff_type = fields.Selection(
        selection=[
            ("remote_support", "Soporte remoto"),
            ("onsite_support", "Soporte presencial"),
            ("unknown_intent", "Intención no reconocida"),
            ("complex_inquiry", "Consulta compleja"),
            ("complaint", "Reclamo"),
            ("vip", "Cliente VIP"),
            ("manual", "Manual"),
            ("other", "Otro"),
        ],
        string="Tipo de derivación",
        default="manual",
        required=True,
        index=True,
    )

    # ==========================================================
    # Asignación
    # ==========================================================
    taken_by_id = fields.Many2one(
        comodel_name="res.users",
        string="Tomado por",
        ondelete="set null",
    )

    taken_by_name = fields.Char(string="Tomado por nombre")
    taken_at = fields.Datetime(
        string="Tomado el",
        default=fields.Datetime.now,
        required=True,
        index=True,
    )

    assigned_to_id = fields.Many2one(
        comodel_name="res.users",
        string="Asignado a",
        index=True,
        ondelete="set null",
    )

    assigned_at = fields.Datetime(string="Asignado el")

    released_by_id = fields.Many2one(
        comodel_name="res.users",
        string="Liberado por",
        ondelete="set null",
    )

    released_by_name = fields.Char(string="Liberado por nombre")
    released_at = fields.Datetime(string="Liberado el", index=True)

    # ==========================================================
    # Contexto y motivo
    # ==========================================================
    reason = fields.Text(string="Motivo")
    note = fields.Text(string="Notas internas")

    initial_message = fields.Text(
        string="Mensaje inicial",
        help="Mensaje del cliente que disparó la derivación.",
    )

    context_data = fields.Text(
        string="Datos de contexto (JSON)",
        default="{}",
        help="Snapshot del contexto conversacional al momento del handoff (machine_id, anydesk_code, etc.).",
    )

    machine_id = fields.Many2one(
        comodel_name="alquiler",
        string="Equipo relacionado",
        ondelete="set null",
        index=True,
    )

    anydesk_code = fields.Char(
        string="Código AnyDesk",
        index=True,
        help="Si la derivación es por soporte remoto, código AnyDesk del cliente.",
    )

    remote_provider = fields.Selection(
        [("anydesk", "AnyDesk"), ("rustdesk", "RustDesk")],
        string="Programa de asistencia remota", index=True, copy=False,
    )
    rustdesk_id = fields.Char(string="ID RustDesk", index=True, copy=False)
    rustdesk_password_mask = fields.Char(
        string="Contraseña temporal (parcial)", copy=False,
        help="Solo referencia enmascarada. Consultar el mensaje original de WhatsApp.",
    )
    rustdesk_manual_authorization = fields.Boolean(
        string="Autorización manual de conexión", copy=False,
    )

    media_ids = fields.Many2many(
        comodel_name="whatsapp.media",
        relation="whatsapp_handoff_media_rel",
        column1="handoff_id",
        column2="media_id",
        string="Archivos adjuntos",
    )

    # ==========================================================
    # Métricas
    # ==========================================================
    response_time_seconds = fields.Integer(
        string="Tiempo de respuesta (seg)",
        compute="_compute_durations",
        store=True,
    )

    resolution_time_seconds = fields.Integer(
        string="Tiempo de resolución (seg)",
        compute="_compute_durations",
        store=True,
    )

    response_time_minutes = fields.Float(
        string="Tiempo de respuesta (min)",
        compute="_compute_durations",
        store=True,
    )

    resolution_time_minutes = fields.Float(
        string="Tiempo de resolución (min)",
        compute="_compute_durations",
        store=True,
    )

    related_ticket_id = fields.Many2one(
        comodel_name="ticket.alquiler",
        string="Ticket relacionado",
        ondelete="set null",
        help="Si la derivación generó un ticket, referencia aquí.",
    )

    # ==========================================================
    # Computes
    # ==========================================================
    @api.depends("taken_at", "assigned_at", "released_at")
    def _compute_durations(self):
        for rec in self:
            response_seconds = 0
            resolution_seconds = 0

            if rec.taken_at and rec.assigned_at:
                response_seconds = int(
                    (rec.assigned_at - rec.taken_at).total_seconds()
                )

            if rec.taken_at and rec.released_at:
                resolution_seconds = int(
                    (rec.released_at - rec.taken_at).total_seconds()
                )

            rec.response_time_seconds = max(response_seconds, 0)
            rec.resolution_time_seconds = max(resolution_seconds, 0)
            rec.response_time_minutes = rec.response_time_seconds / 60.0
            rec.resolution_time_minutes = rec.resolution_time_seconds / 60.0

    # ==========================================================
    # Helpers JSON
    # ==========================================================
    def get_context_data(self):
        self.ensure_one()
        if not self.context_data:
            return {}
        try:
            return json.loads(self.context_data)
        except Exception as e:
            _logger.error(
                "[WA-HANDOFF] Error parseando context_data id=%s error=%s",
                self.id, str(e),
            )
            return {}

    def set_context_data(self, data):
        self.ensure_one()
        if not isinstance(data, dict):
            raise ValidationError(_("context_data debe ser un diccionario."))
        try:
            serialized = json.dumps(data, ensure_ascii=False, default=str)
        except Exception as e:
            _logger.exception(
                "[WA-HANDOFF] Error serializando context_data id=%s error=%s",
                self.id, str(e),
            )
            raise ValidationError(_("No se pudo serializar el contexto: %s") % str(e))
        self.write({"context_data": serialized})
        return True

    # ==========================================================
    # Sincronización partner / sesión
    # ==========================================================
    def _active_handoff_domain(
        self,
        partner=False,
        session=False,
        exclude_ids=None,
    ):
        domain = [
            ("state", "in", ["pending", "assigned", "open", "escalated"]),
        ]

        if partner:
            domain.append(("partner_id", "=", partner.id))

        if session:
            domain.append(("session_id", "=", session.id))

        if exclude_ids:
            domain.append(("id", "not in", list(exclude_ids)))

        return domain

    def _activate_human_context(self):
        """
        Sincroniza contacto y sesión cuando un handoff es realmente tomado.

        Crear un handoff pending NO activa atención humana.
        """
        for handoff in self:
            partner = handoff.partner_id
            session = handoff.session_id

            if partner and not partner.whatsapp_human_mode:
                try:
                    partner.sudo().whatsapp_enable_human_mode_api(
                        taken_by_name=(
                            handoff.taken_by_name
                            or (
                                handoff.assigned_to_id.name
                                if handoff.assigned_to_id
                                else False
                            )
                            or self.env.user.name
                        )
                    )
                except Exception:
                    _logger.exception(
                        "[WA-HANDOFF] Error activando modo humano | "
                        "handoff_id=%s partner_id=%s",
                        handoff.id,
                        partner.id,
                    )

            if session and session.state != "human":
                try:
                    session.sudo().action_set_human()
                except Exception:
                    _logger.exception(
                        "[WA-HANDOFF] Error sincronizando sesión humana | "
                        "handoff_id=%s session_id=%s",
                        handoff.id,
                        session.id,
                    )

        return True

    def _release_human_context_if_unused(self):
        """
        Libera partner y sesión únicamente cuando ya no existe otro
        handoff activo relacionado con la misma conversación.
        """
        for handoff in self:
            partner = handoff.partner_id
            session = handoff.session_id

            if not partner:
                continue

            remaining = self.sudo().search_count(
                self._active_handoff_domain(
                    partner=partner,
                    session=session if session else False,
                    exclude_ids=handoff.ids,
                )
            )

            if remaining:
                _logger.info(
                    "[WA-HANDOFF] Contexto humano permanece activo | "
                    "handoff_id=%s partner_id=%s session_id=%s remaining=%s",
                    handoff.id,
                    partner.id,
                    session.id if session else False,
                    remaining,
                )
                continue

            if partner.whatsapp_human_mode:
                try:
                    partner.sudo().whatsapp_release_human_mode_api()
                except Exception:
                    _logger.exception(
                        "[WA-HANDOFF] Error liberando modo humano | "
                        "handoff_id=%s partner_id=%s",
                        handoff.id,
                        partner.id,
                    )

            if session and session.state == "human":
                try:
                    session.sudo().action_reopen()
                except Exception:
                    _logger.exception(
                        "[WA-HANDOFF] Error reabriendo sesión | "
                        "handoff_id=%s session_id=%s",
                        handoff.id,
                        session.id,
                    )

        return True

    def _prepare_creation_context(
        self,
        context=None,
        default_reason=False,
    ):
        context = dict(context or {})
        reason = (
            context.get("reason")
            or default_reason
            or False
        )
        return context, reason

    def _attach_media_safe(
        self,
        handoff,
        media=False,
    ):
        if not handoff or not media:
            return True

        try:
            media_ids = (
                media.ids
                if hasattr(media, "ids")
                else []
            )

            if not media_ids and getattr(media, "id", False):
                media_ids = [media.id]

            if media_ids:
                handoff.write({
                    "media_ids": [
                        (4, media_id)
                        for media_id in media_ids
                    ],
                })

                _logger.info(
                    "[WA-HANDOFF] Media vinculada | "
                    "handoff_id=%s media_ids=%s",
                    handoff.id,
                    media_ids,
                )

        except Exception:
            _logger.exception(
                "[WA-HANDOFF] Error vinculando media | handoff_id=%s",
                handoff.id if handoff else False,
            )

        return True

    # ==========================================================
    # Create con logs
    # ==========================================================
    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get("context_data"):
                vals["context_data"] = "{}"
            if isinstance(vals.get("context_data"), dict):
                try:
                    vals["context_data"] = json.dumps(
                        vals["context_data"], ensure_ascii=False, default=str,
                    )
                except Exception as e:
                    _logger.error(
                        "[WA-HANDOFF] No se pudo serializar context_data: %s", str(e),
                    )
                    vals["context_data"] = "{}"

        records = super().create(vals_list)

        for rec in records:
            context = rec.get_context_data()

            _logger.info(
                "[WA-HANDOFF] Creado | "
                "id=%s partner=%s session=%s company=%s machine=%s "
                "type=%s state=%s priority=%s "
                "pending_until_business_hours=%s reason=%r",
                rec.id,
                rec.partner_id.id,
                rec.session_id.id if rec.session_id else False,
                rec.company_id.id if rec.company_id else False,
                rec.machine_id.id if rec.machine_id else False,
                rec.handoff_type,
                rec.state,
                rec.priority,
                bool(context.get("pending_until_business_hours")),
                rec.reason,
            )

        return records

    # ==========================================================
    # Acciones de estado
    # ==========================================================
    def action_assign(self, user_id=False):
        """Asigna el handoff a un usuario (técnico/agente)."""
        user_id = user_id or self.env.user.id
        for handoff in self:
            _logger.info(
                "[WA-HANDOFF] Asignando | id=%s from_state=%s user=%s",
                handoff.id,
                handoff.state,
                user_id,
            )
            handoff.write({
                "state": "assigned",
                "assigned_to_id": user_id,
                "assigned_at": fields.Datetime.now(),
            })
        return True

    def action_take(self):
        """Un usuario toma el handoff (se asigna a sí mismo y pasa a open)."""
        for handoff in self:
            _logger.info(
                "[WA-HANDOFF] Tomado id=%s user=%s",
                handoff.id, self.env.user.id,
            )
            now = fields.Datetime.now()

            handoff.write({
                "state": "open",
                "assigned_to_id": self.env.user.id,
                "assigned_at": handoff.assigned_at or now,
                "taken_by_id": self.env.user.id,
                "taken_by_name": self.env.user.name,
            })

            handoff._activate_human_context()

        return True

    def action_release(self):
        for handoff in self:
            if handoff.state in ("released", "cancelled"):
                _logger.warning(
                    "[WA-HANDOFF] Intento de liberar handoff ya cerrado id=%s state=%s",
                    handoff.id, handoff.state,
                )
                continue
            _logger.info(
                "[WA-HANDOFF] Liberado id=%s user=%s",
                handoff.id, self.env.user.id,
            )
            handoff.write({
                "state": "released",
                "released_at": fields.Datetime.now(),
                "released_by_id": self.env.user.id,
                "released_by_name": self.env.user.name,
            })

            handoff._release_human_context_if_unused()

        return True

    def action_cancel(self, reason=False):
        for handoff in self:
            _logger.info(
                "[WA-HANDOFF] Cancelado id=%s user=%s reason=%s",
                handoff.id, self.env.user.id, reason,
            )
            vals = {
                "state": "cancelled",
                "released_at": fields.Datetime.now(),
                "released_by_id": self.env.user.id,
                "released_by_name": self.env.user.name,
            }
            if reason:
                vals["reason"] = (
                    (handoff.reason or "")
                    + "\n[Cancelación] "
                    + reason
                )

            handoff.write(vals)
            handoff._release_human_context_if_unused()

        return True

    def action_escalate(self, reason=False):
        """Escala el handoff (cambia state a escalated y sube prioridad)."""
        for handoff in self:
            new_priority = str(min(int(handoff.priority or "1") + 1, 3))
            _logger.warning(
                "[WA-HANDOFF] Escalado id=%s nueva_prioridad=%s reason=%s",
                handoff.id, new_priority, reason,
            )
            handoff.write({
                "state": "escalated",
                "priority": new_priority,
                "note": (handoff.note or "") + "\n[Escalado] " + (reason or "Sin motivo"),
            })
        return True

    # ==========================================================
    # Helpers de creación rápida
    # ==========================================================
    @api.model
    def create_remote_support_handoff(
        self,
        partner,
        session=False,
        machine=False,
        anydesk_code=False,
        initial_message=False,
        media=False,
        context=None,
    ):
        """
        Crea un handoff de soporte remoto.

        Respeta context['reason'] cuando el flujo que llama necesita
        explicar una causa más específica.
        """
        context, reason = self._prepare_creation_context(
            context=context,
            default_reason="Soporte remoto solicitado por cliente.",
        )

        remote_vals = {}
        if context.get("remote_provider") == "rustdesk":
            flow = context.get("flow_context") or {}
            if not isinstance(flow, dict):
                raise ValidationError(_("Contexto RustDesk inválido."))
            remote_id = str(flow.get("rustdesk_id") or "").strip()
            mask = str(flow.get("rustdesk_password_mask") or "").strip()
            manual = flow.get("rustdesk_manual_authorization") is True
            if not re.fullmatch(r"[0-9]{6,20}", remote_id):
                raise ValidationError(_("ID RustDesk inválido."))
            # Aceptar solo una máscara; jamás guardar aquí una contraseña íntegra.
            if mask and not re.fullmatch(r"[•*]{2,32}[^\s•*]{0,2}", mask):
                raise ValidationError(_("La contraseña temporal debe estar enmascarada."))
            if not mask and not manual:
                raise ValidationError(_("Faltan datos de autorización de RustDesk."))
            if media:
                for item in media:
                    if (not session or item.session_id != session or
                            item.partner_id != partner or item.media_type != "image"):
                        raise ValidationError(_("La captura no pertenece a esta solicitud."))
            safe_flow = {
                "remote_provider": "rustdesk", "rustdesk_id": remote_id,
                "rustdesk_password_mask": mask or False,
                "rustdesk_manual_authorization": manual,
            }
            reference = flow.get("rustdesk_password_message_id")
            if isinstance(reference, str) and len(reference) <= 512:
                safe_flow["rustdesk_password_message_id"] = reference
            if media:
                safe_flow["rustdesk_media_id"] = media[0].id
            context = {
                "remote_provider": "rustdesk", "flow_context": safe_flow,
                "reason": "Solicitud de asistencia remota RustDesk.",
                "pending_until_business_hours": bool(context.get("pending_until_business_hours")),
            }
            reason = context["reason"]
            anydesk_code = False
            initial_message = "Asistencia remota RustDesk | ID: %s" % remote_id
            remote_vals = {
                "remote_provider": "rustdesk", "rustdesk_id": remote_id,
                "rustdesk_password_mask": mask or False,
                "rustdesk_manual_authorization": manual,
            }
        elif anydesk_code:
            context["anydesk_code"] = anydesk_code
            remote_vals = {"remote_provider": "anydesk"}

        _logger.info(
            "[WA-HANDOFF] Creando remote_support | "
            "partner=%s session=%s machine=%s provider=%s "
            "pending_after_hours=%s",
            partner.id if partner else False,
            session.id if session else False,
            machine.id if machine else False,
            remote_vals.get("remote_provider") or "unspecified",
            bool(context.get("pending_until_business_hours")),
        )

        handoff = self.create({
            "partner_id": partner.id if partner else False,
            "session_id": session.id if session else False,
            "company_id": (
                partner.whatsapp_active_company_id.id
                if partner and partner.whatsapp_active_company_id
                else False
            ),
            "machine_id": machine.id if machine else False,
            "anydesk_code": anydesk_code or False,
            "handoff_type": "remote_support",
            "priority": "2",
            "state": "pending",
            "initial_message": initial_message or False,
            "context_data": context,
            "reason": reason,
            **remote_vals,
        })

        if remote_vals.get("remote_provider") == "rustdesk" and media:
            # La vinculación debe completarse antes de activar modo humano.
            handoff.write({"media_ids": [(4, item.id) for item in media]})
        else:
            self._attach_media_safe(handoff, media=media)

        return handoff

    @api.model
    def create_unknown_intent_handoff(
        self,
        partner,
        session=False,
        initial_message=False,
        context=None,
    ):
        """
        Crea un handoff para intención desconocida o revisión manual.
        """
        context, reason = self._prepare_creation_context(
            context=context,
            default_reason="Intención no reconocida automáticamente.",
        )

        _logger.info(
            "[WA-HANDOFF] Creando unknown_intent | "
            "partner=%s session=%s pending_after_hours=%s message=%r",
            partner.id if partner else False,
            session.id if session else False,
            bool(context.get("pending_until_business_hours")),
            (
                initial_message[:80] + "..."
                if initial_message and len(initial_message) > 80
                else initial_message
            ),
        )

        return self.create({
            "partner_id": partner.id if partner else False,
            "session_id": session.id if session else False,
            "company_id": (
                partner.whatsapp_active_company_id.id
                if partner and partner.whatsapp_active_company_id
                else False
            ),
            "handoff_type": "unknown_intent",
            "priority": "1",
            "state": "pending",
            "initial_message": initial_message or False,
            "context_data": context,
            "reason": reason,
        })

    @api.model
    def create_onsite_handoff(
        self,
        partner,
        session=False,
        machine=False,
        initial_message=False,
        media=False,
        context=None,
    ):
        """
        Crea un handoff asociado a servicio presencial/revisión manual.
        """
        context, reason = self._prepare_creation_context(
            context=context,
            default_reason="Servicio presencial solicitado por cliente.",
        )

        _logger.info(
            "[WA-HANDOFF] Creando onsite_support | "
            "partner=%s session=%s machine=%s pending_after_hours=%s",
            partner.id if partner else False,
            session.id if session else False,
            machine.id if machine else False,
            bool(context.get("pending_until_business_hours")),
        )

        handoff = self.create({
            "partner_id": partner.id if partner else False,
            "session_id": session.id if session else False,
            "company_id": (
                partner.whatsapp_active_company_id.id
                if partner and partner.whatsapp_active_company_id
                else False
            ),
            "machine_id": machine.id if machine else False,
            "handoff_type": "onsite_support",
            "priority": "1",
            "state": "pending",
            "initial_message": initial_message or False,
            "context_data": context,
            "reason": reason,
        })

        self._attach_media_safe(
            handoff,
            media=media,
        )

        return handoff

    # ==========================================================
    # Consulta para dashboards / n8n
    # ==========================================================
    @api.model
    def get_pending_handoffs(self, limit=50, handoff_type=False):
        """Devuelve handoffs pendientes para notificar a técnicos."""
        domain = [("state", "in", ["pending", "assigned"])]
        if handoff_type:
            domain.append(("handoff_type", "=", handoff_type))

        records = self.search(
            domain,
            order="priority desc, taken_at asc",
            limit=limit,
        )

        _logger.info(
            "[WA-HANDOFF] get_pending_handoffs found=%s type=%s",
            len(records), handoff_type,
        )

        return [rec.to_payload() for rec in records]

    def to_payload(self):
        self.ensure_one()

        context = self.get_context_data()

        return {
            "id": self.id,
            "name": self.name,

            "partner_id": (
                self.partner_id.id
                if self.partner_id
                else False
            ),
            "partner_name": (
                self.partner_id.name
                if self.partner_id
                else False
            ),

            "company_id": (
                self.company_id.id
                if self.company_id
                else False
            ),
            "company_name": (
                self.company_id.name
                if self.company_id
                else False
            ),

            "machine_id": (
                self.machine_id.id
                if self.machine_id
                else False
            ),
            "machine_serie": (
                self.machine_id.serie
                if self.machine_id
                and "serie" in self.machine_id._fields
                else False
            ),

            "handoff_type": self.handoff_type,
            "state": self.state,
            "priority": self.priority,

            "anydesk_code": self.anydesk_code,
            "initial_message": self.initial_message,
            "reason": self.reason,

            "taken_at": (
                self.taken_at.isoformat()
                if self.taken_at
                else False
            ),

            "assigned_to_id": (
                self.assigned_to_id.id
                if self.assigned_to_id
                else False
            ),
            "assigned_to_name": (
                self.assigned_to_id.name
                if self.assigned_to_id
                else False
            ),

            "released_at": (
                self.released_at.isoformat()
                if self.released_at
                else False
            ),
            "released_by_id": (
                self.released_by_id.id
                if self.released_by_id
                else False
            ),
            "released_by_name": (
                self.released_by_name
                or False
            ),

            "pending_until_business_hours": bool(
                context.get("pending_until_business_hours")
            ),

            "context": context,
        }
