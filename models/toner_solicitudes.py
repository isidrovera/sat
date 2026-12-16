# -*- coding: utf-8 -*-
# Actualización conservadora sobre el modelo original: rendimiento catálogo,
# saldo de respaldo, selección del motor y soporte de mensaje único.
# El enlace público y el selector visual se activarán al actualizar los
# archivos existentes correspondientes; no habilitar tracking antes.

import json
import logging
import secrets
from datetime import timedelta

import re

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError, ValidationError

_logger = logging.getLogger(__name__)


class TonerCounterSubmission(models.Model):
    """
    Solicitud de tóner y evaluación interna.

    Flujo:
    recibida -> evaluacion -> pendiente_gerencia -> aprobada_gerencia
    -> confirmacion_ventas -> lista_despacho -> en_despacho -> entregada

    El cliente nunca aprueba ni autoriza el despacho desde el portal.
    """
    _name = "toner.counter.submission"
    _description = "Solicitud y evaluación de tóner"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "submission_date desc, id desc"
    _rec_name = "display_name"

    COLOR_LABELS = {
        "black": "Negro",
        "cyan": "Cian",
        "magenta": "Magenta",
        "yellow": "Amarillo",
    }

    OPEN_STATES = [
        "recibida",
        "evaluacion",
        "pendiente_gerencia",
        "aprobada_gerencia",
        "confirmacion_ventas",
        "lista_despacho",
        "en_despacho",
    ]

    # -------------------------------------------------------------------------
    # Identificación
    # -------------------------------------------------------------------------

    display_name = fields.Char(
        string="Nombre",
        compute="_compute_display_name",
        store=True,
    )

    equipment_serie = fields.Char(related="equipment_id.serie", string="Serie", readonly=True)
    history_snapshot_json = fields.Text(string="Referencia histórica por color", readonly=True, copy=False)
    # Configuración efectiva capturada al crear la solicitud. El selector visual
    # de res.config.settings y el controlador n8n se integran en sus archivos.
    control_engine = fields.Selection(
        [("odoo", "Motor Odoo"), ("n8n", "Motor n8n + IA")],
        string="Motor que originó la evaluación",
        default=lambda self: self._get_toner_control_engine(),
        readonly=True, copy=False, index=True,
    )
    tracking_access_token = fields.Char(
        string="Token de seguimiento del cliente", readonly=True,
        copy=False, index=True, groups="base.group_system",
    )
    tracking_message_sent_at = fields.Datetime(
        string="Fecha de mensaje único de seguimiento", readonly=True,
        copy=False,
    )

    toner_brand_black_id = fields.Many2one("toner.brand", string="Marca del tóner a enviar", tracking=True, ondelete="restrict", copy=False)
    history_available_black = fields.Boolean(string="Con historial", compute="_compute_color_analysis")
    base_counter_black = fields.Integer(string="Contador anterior", compute="_compute_color_analysis")
    consumed_copies_black = fields.Integer(string="Copias consumidas", compute="_compute_color_analysis")
    consumption_percent_black = fields.Float(string="Rendimiento consumido (%)", compute="_compute_color_analysis")
    days_since_delivery_black = fields.Integer(string="Días desde entrega", compute="_compute_color_analysis")
    last_delivery_date_black = fields.Datetime(string="Última entrega", compute="_compute_color_analysis")
    expected_yield_black = fields.Integer(string="Rendimiento esperado", compute="_compute_color_analysis")
    toner_brand_cyan_id = fields.Many2one("toner.brand", string="Marca del tóner a enviar", tracking=True, ondelete="restrict", copy=False)
    history_available_cyan = fields.Boolean(string="Con historial", compute="_compute_color_analysis")
    base_counter_cyan = fields.Integer(string="Contador anterior", compute="_compute_color_analysis")
    consumed_copies_cyan = fields.Integer(string="Copias consumidas", compute="_compute_color_analysis")
    consumption_percent_cyan = fields.Float(string="Rendimiento consumido (%)", compute="_compute_color_analysis")
    days_since_delivery_cyan = fields.Integer(string="Días desde entrega", compute="_compute_color_analysis")
    last_delivery_date_cyan = fields.Datetime(string="Última entrega", compute="_compute_color_analysis")
    expected_yield_cyan = fields.Integer(string="Rendimiento esperado", compute="_compute_color_analysis")
    toner_brand_magenta_id = fields.Many2one("toner.brand", string="Marca del tóner a enviar", tracking=True, ondelete="restrict", copy=False)
    history_available_magenta = fields.Boolean(string="Con historial", compute="_compute_color_analysis")
    base_counter_magenta = fields.Integer(string="Contador anterior", compute="_compute_color_analysis")
    consumed_copies_magenta = fields.Integer(string="Copias consumidas", compute="_compute_color_analysis")
    consumption_percent_magenta = fields.Float(string="Rendimiento consumido (%)", compute="_compute_color_analysis")
    days_since_delivery_magenta = fields.Integer(string="Días desde entrega", compute="_compute_color_analysis")
    last_delivery_date_magenta = fields.Datetime(string="Última entrega", compute="_compute_color_analysis")
    expected_yield_magenta = fields.Integer(string="Rendimiento esperado", compute="_compute_color_analysis")
    toner_brand_yellow_id = fields.Many2one("toner.brand", string="Marca del tóner a enviar", tracking=True, ondelete="restrict", copy=False)
    history_available_yellow = fields.Boolean(string="Con historial", compute="_compute_color_analysis")
    base_counter_yellow = fields.Integer(string="Contador anterior", compute="_compute_color_analysis")
    consumed_copies_yellow = fields.Integer(string="Copias consumidas", compute="_compute_color_analysis")
    consumption_percent_yellow = fields.Float(string="Rendimiento consumido (%)", compute="_compute_color_analysis")
    days_since_delivery_yellow = fields.Integer(string="Días desde entrega", compute="_compute_color_analysis")
    last_delivery_date_yellow = fields.Datetime(string="Última entrega", compute="_compute_color_analysis")
    expected_yield_yellow = fields.Integer(string="Rendimiento esperado", compute="_compute_color_analysis")

    equipment_id = fields.Many2one(
        "alquiler",
        string="Equipo",
        required=True,
        tracking=True,
        index=True,
        domain=[("estado_alquiler_id", "=", "alquilada")],
    )
    tipo_maquina_id = fields.Selection(
        related="equipment_id.tipo_maquina_id",
        string="Tipo de Equipo",
        readonly=True,
        store=True,
    )

    partner_id = fields.Many2one(
        "res.partner",
        string="Cliente",
        related="equipment_id.cliente_id",
        store=True,
        readonly=True,
        index=True,
    )

    submission_date = fields.Datetime(
        string="Fecha de solicitud",
        default=fields.Datetime.now,
        required=True,
        tracking=True,
        index=True,
    )

    secuencia = fields.Char(
        string="Número de solicitud",
        default="New",
        copy=False,
        readonly=True,
        required=True,
        index=True,
    )

    source = fields.Selection(
        [
            ("portal", "Portal del cliente"),
            ("manual", "Registro manual"),
            ("api", "Integración/API"),
        ],
        string="Origen",
        default="manual",
        required=True,
        readonly=True,
        tracking=True,
        index=True,
    )

    automation_event_id = fields.Many2one(
        "sat.automation.event",
        string="Evento de automatización SAT",
        ondelete="set null",
        index=True,
        copy=False,
        readonly=True,
        help=(
            "Evento central que originó esta solicitud. Se utiliza para "
            "idempotencia y trazabilidad de correo/IA/PrintTracker."
        ),
    )

    created_by_user_id = fields.Many2one(
        "res.users",
        string="Registrado por",
        default=lambda self: self.env.user,
        readonly=True,
        required=True,
        tracking=True,
        index=True,
    )

    # -------------------------------------------------------------------------
    # Solicitante
    # -------------------------------------------------------------------------

    client_name = fields.Char(
        string="Nombre del solicitante",
        required=True,
        tracking=True,
        default=lambda self: self.env.user.name or "",
    )

    client_email = fields.Char(
        string="Correo del solicitante",
        required=True,
        tracking=True,
        default=lambda self: (
            self.env.user.email
            or self.env.user.partner_id.email
            or "soporte@andescopiers.com.pe"
        ),
    )

    client_phone = fields.Char(
        string="Teléfono del solicitante",
        tracking=True,
        default=lambda self: (
            (
                self.env.user.partner_id.mobile
                if "mobile" in self.env.user.partner_id._fields
                else False
            )
            or (
                self.env.user.partner_id.phone
                if "phone" in self.env.user.partner_id._fields
                else False
            )
            or (
                self.env.user.mobile
                if "mobile" in self.env.user._fields
                else False
            )
            or ""
        ),
    )

    client_phone_clean = fields.Char(
        string="Teléfono limpio",
        compute="_compute_client_phone_clean",
        store=True,
    )

    # -------------------------------------------------------------------------
    # Contadores
    # -------------------------------------------------------------------------

    counter_bn = fields.Integer(
        string="Contador B/N actual",
        required=True,
        tracking=True,
    )

    counter_color = fields.Integer(
        string="Contador color actual",
        default=0,
        tracking=True,
    )

    previous_counter_bn = fields.Integer(
        string="Contador B/N anterior",
        default=0,
        tracking=True,
        help=(
            "Referencia automática de la última entrega confirmada. "
            "Consultar las bases individuales en cada tarjeta de color."
        ),
    )

    previous_counter_color = fields.Integer(
        string="Contador color anterior",
        default=0,
        tracking=True,
        help=(
            "Referencia automática de la última entrega confirmada. "
            "Consultar las bases individuales en cada tarjeta de color."
        ),
    )

    manual_base_bn = fields.Boolean(
        string="Corregir base B/N manualmente", tracking=True, copy=False,
        help="Usa el contador anterior ingresado en lugar de la entrega histórica.",
    )
    manual_base_color = fields.Boolean(
        string="Corregir base color manualmente", tracking=True, copy=False,
        help="Aplica la base manual a todos los tóneres C/M/Y solicitados en esta solicitud.",
    )

    copies_bn_period = fields.Integer(
        string="Copias B/N desde la base",
        compute="_compute_period_copies",
        store=True,
    )

    copies_color_period = fields.Integer(
        string="Copias color desde la base",
        compute="_compute_period_copies",
        store=True,
    )

    total_copies_period = fields.Integer(
        string="Copias totales desde la base",
        compute="_compute_period_copies",
        store=True,
    )

    # -------------------------------------------------------------------------
    # Tóner solicitado
    # -------------------------------------------------------------------------

    requiere_toner_black = fields.Boolean(
        string="Solicita tóner negro",
        tracking=True,
    )
    requiere_toner_cyan = fields.Boolean(
        string="Solicita tóner cian",
        tracking=True,
    )
    requiere_toner_magenta = fields.Boolean(
        string="Solicita tóner magenta",
        tracking=True,
    )
    requiere_toner_yellow = fields.Boolean(
        string="Solicita tóner amarillo",
        tracking=True,
    )

    cantidad_solicitada_black = fields.Integer(
        string="Cantidad solicitada negro",
        default=0,
        tracking=True,
    )
    cantidad_solicitada_cyan = fields.Integer(
        string="Cantidad solicitada cian",
        default=0,
        tracking=True,
    )
    cantidad_solicitada_magenta = fields.Integer(
        string="Cantidad solicitada magenta",
        default=0,
        tracking=True,
    )
    cantidad_solicitada_yellow = fields.Integer(
        string="Cantidad solicitada amarillo",
        default=0,
        tracking=True,
    )

    cantidad_sugerida_black = fields.Integer(
        string="Cantidad sugerida negro",
        default=0,
        tracking=True,
    )
    cantidad_sugerida_cyan = fields.Integer(
        string="Cantidad sugerida cian",
        default=0,
        tracking=True,
    )
    cantidad_sugerida_magenta = fields.Integer(
        string="Cantidad sugerida magenta",
        default=0,
        tracking=True,
    )
    cantidad_sugerida_yellow = fields.Integer(
        string="Cantidad sugerida amarillo",
        default=0,
        tracking=True,
    )

    # -------------------------------------------------------------------------
    # Evaluación comercial por color
    # -------------------------------------------------------------------------

    COMMERCIAL_COLOR_DECISIONS = [
        ("pending", "Pendiente"),
        ("procede", "Procede"),
        ("no_procede", "No procede"),
    ]

    decision_black = fields.Selection(
        COMMERCIAL_COLOR_DECISIONS, string="Evaluación negro", default="pending", tracking=True
    )
    decision_cyan = fields.Selection(
        COMMERCIAL_COLOR_DECISIONS, string="Evaluación cian", default="pending", tracking=True
    )
    decision_magenta = fields.Selection(
        COMMERCIAL_COLOR_DECISIONS, string="Evaluación magenta", default="pending", tracking=True
    )
    decision_yellow = fields.Selection(
        COMMERCIAL_COLOR_DECISIONS, string="Evaluación amarillo", default="pending", tracking=True
    )

    motivo_no_procede_black = fields.Char(string="Motivo negro", tracking=True)
    motivo_no_procede_cyan = fields.Char(string="Motivo cian", tracking=True)
    motivo_no_procede_magenta = fields.Char(string="Motivo magenta", tracking=True)
    motivo_no_procede_yellow = fields.Char(string="Motivo amarillo", tracking=True)

    cantidad_aprobada_black = fields.Integer(
        string="Cantidad aprobada negro",
        default=0,
        tracking=True,
    )
    cantidad_aprobada_cyan = fields.Integer(
        string="Cantidad aprobada cian",
        default=0,
        tracking=True,
    )
    cantidad_aprobada_magenta = fields.Integer(
        string="Cantidad aprobada magenta",
        default=0,
        tracking=True,
    )
    cantidad_aprobada_yellow = fields.Integer(
        string="Cantidad aprobada amarillo",
        default=0,
        tracking=True,
    )

    # -------------------------------------------------------------------------
    # Stock reportado y nivel instalado
    # -------------------------------------------------------------------------

    stock_reportado_black = fields.Integer(string="Stock cliente negro", default=0)
    stock_reportado_cyan = fields.Integer(string="Stock cliente cian", default=0)
    stock_reportado_magenta = fields.Integer(string="Stock cliente magenta", default=0)
    stock_reportado_yellow = fields.Integer(string="Stock cliente amarillo", default=0)

    nivel_toner_black = fields.Selection(
        [
            ("lleno", "Lleno"),
            ("medio", "Medio"),
            ("bajo", "Bajo"),
            ("critico", "Crítico"),
            ("agotado", "Agotado"),
        ],
        string="Nivel negro",
    )
    nivel_toner_cyan = fields.Selection(
        [
            ("lleno", "Lleno"),
            ("medio", "Medio"),
            ("bajo", "Bajo"),
            ("critico", "Crítico"),
            ("agotado", "Agotado"),
        ],
        string="Nivel cian",
    )
    nivel_toner_magenta = fields.Selection(
        [
            ("lleno", "Lleno"),
            ("medio", "Medio"),
            ("bajo", "Bajo"),
            ("critico", "Crítico"),
            ("agotado", "Agotado"),
        ],
        string="Nivel magenta",
    )
    nivel_toner_yellow = fields.Selection(
        [
            ("lleno", "Lleno"),
            ("medio", "Medio"),
            ("bajo", "Bajo"),
            ("critico", "Crítico"),
            ("agotado", "Agotado"),
        ],
        string="Nivel amarillo",
    )

    # -------------------------------------------------------------------------
    # Resultado de evaluación automática
    # -------------------------------------------------------------------------

    analysis_result = fields.Selection(
        [
            ("normal", "Consumo razonable"),
            ("early_consumption", "Consumo anticipado"),
            ("duplicate", "Solicitud duplicada"),
            ("no_history", "Sin historial suficiente"),
            ("manual_review", "Revisión manual"),
        ],
        string="Resultado automático",
        default="manual_review",
        tracking=True,
        index=True,
    )

    analysis_summary = fields.Text(
        string="Resumen del análisis",
        readonly=True,
    )

    analysis_json = fields.Text(
        string="Detalle técnico JSON",
        readonly=True,
    )

    requires_evidence = fields.Boolean(
        string="Requiere justificación por consumo anticipado",
        tracking=True,
        help=(
            "Indica que el consumo calculado está por debajo del umbral esperado y "
            "que la asesora debe clasificar el motivo antes de enviarlo a gerencia. "
            "Las fotografías son opcionales."
        ),
    )

    early_request_type = fields.Selection(
        [
            ("client_stock", "Pedido para stock del cliente"),
            ("previous_manual", "Pedido registrado manualmente anteriormente"),
            ("defective_toner", "Tóner defectuoso / con falla"),
            ("print_quality", "Cambio por calidad de impresión"),
            ("real_early_consumption", "Consumo real anticipado"),
            ("incorrect_history", "Contador o historial incorrecto"),
            ("equipment_change", "Cambio de equipo / reinstalación / contingencia"),
            ("other", "Otro"),
        ],
        string="Tipo de excepción por consumo anticipado",
        tracking=True,
        copy=False,
        help=(
            "Clasifica por qué el pedido aparece como consumo anticipado. "
            "La foto del contador y la foto del tóner son siempre opcionales."
        ),
    )

    early_request_reason = fields.Text(
        string="Detalle / justificación",
        tracking=True,
        copy=False,
        help=(
            "Detalle adicional de la excepción. Solo es obligatorio cuando se "
            "selecciona 'Otro'."
        ),
    )

    duplicate_submission_id = fields.Many2one(
        "toner.counter.submission",
        string="Solicitud duplicada encontrada",
        readonly=True,
    )

    last_delivery_date = fields.Datetime(
        string="Última entrega de referencia",
        readonly=True,
    )

    days_since_last_delivery = fields.Integer(
        string="Días desde la última entrega",
        readonly=True,
    )

    expected_yield = fields.Integer(
        string="Rendimiento esperado",
        readonly=True,
    )

    consumed_copies = fields.Integer(
        string="Copias consumidas",
        readonly=True,
    )

    consumption_percent = fields.Float(
        string="% de rendimiento consumido",
        digits=(16, 2),
        readonly=True,
    )

    # -------------------------------------------------------------------------
    # Gestión interna
    # -------------------------------------------------------------------------

    state = fields.Selection(
        [
            ("recibida", "Solicitud recibida"),
            ("evaluacion", "En evaluación"),
            ("pendiente_gerencia", "Pendiente de gerencia"),
            ("aprobada_gerencia", "Aprobada por gerencia"),
            ("rechazada_gerencia", "Rechazada por gerencia"),
            ("devuelta", "Devuelta para corrección"),
            ("confirmacion_ventas", "Pendiente de confirmación de stock"),
            ("lista_despacho", "Lista para despacho"),
            ("en_despacho", "En despacho"),
            ("entregada", "Entregada"),
            ("cancelada", "Cancelada"),
        ],
        string="Estado",
        default="recibida",
        tracking=True,
        index=True,
        required=True,
    )

    reviewer_id = fields.Many2one("res.users", string="Evaluado por", tracking=True)
    review_date = fields.Datetime(string="Fecha de evaluación", tracking=True)
    review_notes = fields.Text(string="Evaluación de asesora/alquiler", tracking=True)

    management_user_id = fields.Many2one("res.users", string="Gerencia", tracking=True)
    management_date = fields.Datetime(string="Fecha decisión gerencia", tracking=True)
    management_notes = fields.Text(string="Decisión de gerencia", tracking=True)

    management_decision = fields.Selection(
        [
            ("approved", "Aprobada"),
            ("information_requested", "Solicitó información"),
            ("rejected", "Rechazada"),
            ("cancelled", "Cancelada"),
        ],
        string="Decisión de gerencia",
        readonly=True,
        tracking=True,
        index=True,
    )

    management_decision_name = fields.Char(
        string="Nombre de quien decidió",
        readonly=True,
        tracking=True,
    )

    management_decision_ip = fields.Char(
        string="IP de decisión",
        readonly=True,
    )

    management_access_token = fields.Char(
        string="Token de decisión",
        copy=False,
        readonly=True,
        index=True,
    )

    management_token_expires_at = fields.Datetime(
        string="Vencimiento del enlace",
        copy=False,
        readonly=True,
    )

    management_token_used_at = fields.Datetime(
        string="Enlace utilizado",
        copy=False,
        readonly=True,
    )

    stock_confirmed_by_id = fields.Many2one(
        "res.users",
        string="Stock confirmado por",
        readonly=True,
        tracking=True,
    )

    stock_confirmation_date = fields.Datetime(
        string="Fecha de confirmación de stock",
        readonly=True,
        tracking=True,
    )

    stock_confirmation_notes = fields.Text(
        string="Observaciones de stock",
        tracking=True,
    )

    sales_user_id = fields.Many2one("res.users", string="Confirmado por ventas", tracking=True)
    sales_confirmation_date = fields.Datetime(
        string="Fecha de confirmación comercial",
        tracking=True,
    )
    sales_notes = fields.Text(string="Coordinación comercial", tracking=True)

    delivery_scheduled_id = fields.Many2one(
        "toner.delivery.schedule",
        string="Entrega programada",
        readonly=True,
        tracking=True,
    )

    # Campos puente para operar el despacho desde la solicitud principal.
    delivery_state = fields.Selection(
        related="delivery_scheduled_id.state", string="Estado del despacho", readonly=True
    )
    delivery_confirmation_id = fields.Many2one(
        related="delivery_scheduled_id.confirmation_id",
        string="Confirmación de entrega",
        readonly=True,
    )
    delivery_date_planned_ui = fields.Date(
        related="delivery_scheduled_id.delivery_date_planned",
        string="Fecha programada",
        readonly=False,
    )
    delivery_assigned_user_id = fields.Many2one(
        related="delivery_scheduled_id.assigned_user",
        string="Responsable de entrega",
        readonly=False,
    )
    delivery_method_ui = fields.Selection(
        related="delivery_scheduled_id.delivery_method",
        string="Método de entrega",
        readonly=False,
    )
    delivery_tracking_number_ui = fields.Char(
        related="delivery_scheduled_id.tracking_number",
        string="Número de seguimiento",
        readonly=False,
    )
    delivery_address_ui = fields.Text(
        related="delivery_scheduled_id.delivery_address",
        string="Dirección de entrega",
        readonly=True,
    )
    delivery_contact_person_ui = fields.Char(
        related="delivery_scheduled_id.contact_person",
        string="Contacto de entrega",
        readonly=True,
    )
    delivery_contact_phone_ui = fields.Char(
        related="delivery_scheduled_id.contact_phone",
        string="Teléfono de entrega",
        readonly=True,
    )

    notes = fields.Text(string="Observaciones del cliente")
    photo_counter = fields.Binary(string="Foto del contador")
    photo_counter_filename = fields.Char(string="Archivo contador")
    photo_toner = fields.Binary(string="Foto del tóner")
    photo_toner_filename = fields.Char(string="Archivo tóner")

    # -------------------------------------------------------------------------
    # Cálculos
    # -------------------------------------------------------------------------

    @api.depends("equipment_id", "submission_date", "client_name", "secuencia")
    def _compute_display_name(self):
        for record in self:
            equipment_name = (
                record.equipment_id.name.name
                if record.equipment_id and record.equipment_id.name
                else "Sin equipo"
            )
            record.display_name = "%s - %s - %s" % (
                record.secuencia or "Nueva",
                equipment_name,
                record.client_name or "Sin solicitante",
            )

    @api.depends("client_phone")
    def _compute_client_phone_clean(self):
        for record in self:
            record.client_phone_clean = record._clean_phone(record.client_phone)

    @api.depends(
        "counter_bn",
        "counter_color",
        "previous_counter_bn",
        "previous_counter_color",
        "analysis_json",
        "history_snapshot_json",
    )
    def _compute_period_copies(self):
        """Calcula el resumen sin mezclar referencias de C/M/Y."""
        for record in self:
            try:
                results = json.loads(record.analysis_json or "{}").get("colors", [])
            except (ValueError, TypeError):
                results = []

            bn = next((r for r in results if r.get("color") == "black"), {})
            record.copies_bn_period = int(bn.get("consumed_copies", 0) or 0)

            color_results = [
                r for r in results
                if r.get("color") in ("cyan", "magenta", "yellow")
                and (r.get("history_available") or r.get("base_source") in ("history", "manual"))
            ]
            if not color_results:
                color_copies = 0
            elif len(color_results) == 1:
                color_copies = int(color_results[0].get("consumed_copies", 0) or 0)
            else:
                bases = {int(r.get("base_counter", 0) or 0) for r in color_results}
                copies = {int(r.get("consumed_copies", 0) or 0) for r in color_results}
                color_copies = next(iter(copies)) if len(bases) == 1 and len(copies) == 1 else 0

            record.copies_color_period = color_copies
            record.total_copies_period = record.copies_bn_period + record.copies_color_period

    # -------------------------------------------------------------------------
    # Utilidades
    # -------------------------------------------------------------------------

    @api.model
    def _get_color_history(self, equipment, color):
        delivery = self._find_last_delivered_schedule(equipment.id, color)
        submission = delivery.submission_id if delivery else False
        # No usar el contador mutable del equipo si falta la solicitud histórica.
        if not submission:
            return {"history_available": False, "last_delivery_id": False,
                    "last_delivery_date": False, "base_counter": 0}
        return {"history_available": True, "last_delivery_id": delivery.id,
                "last_delivery_date": fields.Datetime.to_string(delivery.delivery_date_actual or delivery.creation_date),
                "base_counter": int(submission.counter_bn if color == "black" else submission.counter_color)}

    def _capture_toner_history(self):
        self.ensure_one()
        service = self.with_context(toner_history_before=fields.Datetime.to_string(self.submission_date or fields.Datetime.now()), toner_history_exclude=self._origin.id or False)
        return json.dumps({color: service._get_color_history(self.equipment_id, color)
                           for color in self.COLOR_LABELS}, default=str)

    @api.depends("analysis_json", "history_snapshot_json")
    def _compute_color_analysis(self):
        for record in self:
            try:
                results = {r["color"]: r for r in json.loads(record.analysis_json or "{}").get("colors", [])}
                history = json.loads(record.history_snapshot_json or "{}")
            except (ValueError, TypeError, KeyError):
                results, history = {}, {}
            for color in record.COLOR_LABELS:
                item = dict(history.get(color, {}), **results.get(color, {}))
                for prefix, key in [("history_available", "history_available"),
                                    ("base_counter", "base_counter"),
                                    ("consumed_copies", "consumed_copies"),
                                    ("consumption_percent", "consumption_percent"),
                                    ("days_since_delivery", "days_since_last_delivery"),
                                    ("expected_yield", "expected_yield"),
                                    ("last_delivery_date", "last_delivery_date")]:
                    setattr(record, prefix + "_" + color, item.get(key) or False)

    @api.model
    def _clean_phone(self, phone):
        """Normaliza teléfonos sin fijar el prefijo del país en el código."""
        phone = str(phone or "").strip()
        if not phone:
            return ""
        params = self.env["ir.config_parameter"].sudo()
        country = str(params.get_param("sat.openwa_country_code", "51") or "").strip().lstrip("+")
        suffix = str(params.get_param("sat.openwa_contact_suffix", "@c.us") or "").strip()
        if suffix and phone.endswith(suffix):
            phone = phone[:-len(suffix)]
            international = True
        elif phone.endswith("@s.whatsapp.net"):
            phone = phone[:-len("@s.whatsapp.net")]
            international = True
        else:
            international = phone.startswith("+") or phone.startswith("00")

        if not re.fullmatch(r"\+?[0-9\s().-]+", phone):
            return ""
        number = re.sub(r"[^0-9]", "", phone)
        if number.startswith("00"):
            number = number[2:]
        if len(number) == 9 and not international:
            if not re.fullmatch(r"[1-9][0-9]{0,2}", country):
                return ""
            number = country + number
        if not re.fullmatch(r"[1-9][0-9]{6,14}", number):
            return ""
        return number


    @api.model
    def _requested_colors_from_values(self, values):
        colors = []
        for color in self.COLOR_LABELS:
            if values.get("requires_%s" % color):
                colors.append(color)
        return colors

    @api.model
    def _color_boolean_field(self, color):
        return {
            "black": "requiere_toner_black",
            "cyan": "requiere_toner_cyan",
            "magenta": "requiere_toner_magenta",
            "yellow": "requiere_toner_yellow",
        }[color]

    @api.model
    def _delivery_quantity_field(self, color):
        return {
            "black": "toner_black_qty",
            "cyan": "toner_cyan_qty",
            "magenta": "toner_magenta_qty",
            "yellow": "toner_yellow_qty",
        }[color]

    @api.model
    def _requested_quantity_field(self, color):
        return "cantidad_solicitada_%s" % color

    @api.model
    def _suggested_quantity_field(self, color):
        return "cantidad_sugerida_%s" % color

    @api.model
    def _approved_quantity_field(self, color):
        return "cantidad_aprobada_%s" % color

    @api.model
    def _get_toner_control_engine(self):
        """Lee el selector central. No crea dependencias con n8n."""
        value = (self.env["ir.config_parameter"].sudo().get_param(
            "sat.toner_control_engine", "odoo") or "odoo").strip().lower()
        return value if value in ("odoo", "n8n") else "odoo"

    @api.model
    def _get_expected_yield(self, equipment, color):
        """Rendimiento del tóner asociado al modelo antes que defaults antiguos.

        La duración fabricante y la duración referencial se conservan en el
        catálogo. Un eventual rendimiento aprendido se incorpora a esta misma
        función cuando el historial tenga suficientes ciclos validados.
        """
        model = equipment.name
        if model:
            # Campos de relación usados por el catálogo de modelo de máquina.
            # Solo se lee cuando la relación apunta realmente a modelo.toner.
            candidates = (
                "toner_modelo_%s" % color,
                "modelo_toner_%s_id" % color,
                "toner_%s_id" % color,
            )
            for name in candidates:
                field = model._fields.get(name)
                if not field or getattr(field, "comodel_name", None) != "modelo.toner":
                    continue
                toner = model[name]
                if not toner or not toner.exists():
                    continue
                if toner.color and toner.color != color:
                    continue
                if not toner.usar_para_analisis_consumo:
                    continue
                value = int(toner.duracion_aplicable or 0)
                if value > 0:
                    return value

            legacy_fields = {
                "black": ("durabilidad_toner_black", "rendimiento_toner_black", "rendimiento_black"),
                "cyan": ("durabilidad_toner_cyan", "rendimiento_toner_cyan", "rendimiento_cyan"),
                "magenta": ("durabilidad_toner_magenta", "rendimiento_toner_magenta", "rendimiento_magenta"),
                "yellow": ("durabilidad_toner_yellow", "rendimiento_toner_yellow", "rendimiento_yellow"),
            }
            for field_name in legacy_fields[color]:
                if field_name in model._fields:
                    value = int(getattr(model, field_name) or 0)
                    if value > 0:
                        return value
        parameter = self.env["ir.config_parameter"].sudo()
        try:
            default_value = int(parameter.get_param(
                "sat.toner_default_yield_%s" % color,
                "10000" if color == "black" else "8000",
            ) or 0)
        except (TypeError, ValueError):
            default_value = 10000 if color == "black" else 8000
        return max(default_value, 1)

    @api.model
    def _get_customer_reserve(self, equipment, color):
        """Saldo del kardex sin sumar cartucho instalado ni material en tránsito.

        Si no hay movimientos, stock_known=False: 0 no se interpreta como un
        inventario físico confirmado.
        """
        Movement = self.env["toner.stock.movement"].sudo()
        last = Movement.search([
            ("equipment_id", "=", equipment.id),
            ("color", "=", color),
            ("state", "=", "posted"),
        ], order="movement_date desc, id desc", limit=1)
        return {
            "stock_known": bool(last),
            "stock_reserve": max(int(last.stock_after or 0), 0) if last else 0,
            "last_movement_id": last.id if last else False,
        }

    @api.model
    def _get_stock_replenishment_context(self, equipment, colors):
        """La referencia mínima es uno; no limita stock real del cliente."""
        result = {}
        model = equipment.name
        for color in colors:
            minimum_field = "stock_minimo_%s" % color
            configured = 1
            if model and minimum_field in model._fields:
                configured = max(int(model[minimum_field] or 0), 1)
            entry = self._get_customer_reserve(equipment, color)
            entry["stock_minimum"] = configured
            # Solo stock 0 confirmado dispara reposición automática ordinaria.
            entry["needs_replenishment"] = (
                entry["stock_known"] and entry["stock_reserve"] == 0
            )
            result[color] = entry
        return result

    @api.model
    def _find_open_duplicate(self, equipment_id, color, exclude_submission_id=False):
        field_name = self._color_boolean_field(color)
        domain = [
            ("equipment_id", "=", equipment_id),
            (field_name, "=", True),
            ("state", "in", self.OPEN_STATES),
        ]
        if exclude_submission_id:
            domain.append(("id", "!=", int(exclude_submission_id)))

        return self.search(
            domain,
            order="submission_date desc, id desc",
            limit=1,
        )

    @api.model
    def _find_last_delivered_schedule(self, equipment_id, color):
        """Devuelve la última entrega real válida del tóner por color."""
        quantity_field = self._delivery_quantity_field(color)
        decision_field = self._commercial_decision_field(color)

        domain = [
            ("equipment_id", "=", equipment_id),
            ("state", "=", "entregado"),
            (quantity_field, ">", 0),
            ("submission_id", "!=", False),
            ("submission_id.%s" % decision_field, "!=", "no_procede"),
        ]

        exclude = self.env.context.get("toner_history_exclude")
        if exclude:
            domain.append(("submission_id", "!=", exclude))

        before = self.env.context.get("toner_history_before")
        if before:
            domain += [
                "|",
                ("delivery_date_actual", "<=", before),
                "&",
                ("delivery_date_actual", "=", False),
                ("creation_date", "<=", before),
            ]

        delivery = self.env["toner.delivery.schedule"].sudo().search(
            domain,
            order="delivery_date_actual desc, creation_date desc, id desc",
            limit=1,
        )

        if delivery:
            _logger.info(
                "[TONER][HISTORY] equipo=%s color=%s delivery=%s "
                "submission=%s qty=%s base_bn=%s base_color=%s",
                equipment_id,
                color,
                delivery.id,
                delivery.submission_id.id,
                getattr(delivery, quantity_field, 0),
                delivery.submission_id.counter_bn,
                delivery.submission_id.counter_color,
            )
        else:
            _logger.info(
                "[TONER][HISTORY] equipo=%s color=%s sin entrega previa valida",
                equipment_id,
                color,
            )

        return delivery


    @api.model
    def _get_known_counter_floor(self, equipment):
        """Devuelve el mayor contador técnico conocido del equipo.

        Se conserva como utilidad de diagnóstico/monitoreo. NO se utiliza como
        contador anterior de una solicitud de tóner porque puede contener una
        lectura posterior al momento del pedido. La base del pedido se obtiene
        de la última entrega de tóner o, si no existe, del valor manual.
        """
        known_bn = int(equipment.contador_bn or 0)
        known_color = int(equipment.contador_color or 0)

        try:
            Event = self.env["toner.monitoring.event"].sudo()

            max_bn_event = Event.search(
                [
                    ("equipment_id", "=", equipment.id),
                    ("counter_bn", ">", 0),
                ],
                order="counter_bn desc, event_date desc, id desc",
                limit=1,
            )
            if max_bn_event:
                known_bn = max(known_bn, int(max_bn_event.counter_bn or 0))

            if equipment.tipo_maquina_id == "color":
                max_color_event = Event.search(
                    [
                        ("equipment_id", "=", equipment.id),
                        ("counter_color", ">", 0),
                    ],
                    order="counter_color desc, event_date desc, id desc",
                    limit=1,
                )
                if max_color_event:
                    known_color = max(
                        known_color,
                        int(max_color_event.counter_color or 0),
                    )
        except Exception:
            # La solicitud no debe fallar solo porque el modelo de monitoreo no
            # esté disponible. Los contadores del equipo siguen siendo una base
            # válida y la excepción queda registrada para diagnóstico.
            _logger.exception(
                "[TONER] No se pudo consultar historial de contadores equipo=%s",
                equipment.id,
            )

        return {
            "bn": known_bn,
            "color": known_color if equipment.tipo_maquina_id == "color" else 0,
        }

    @api.model
    def _analyze_color(self, equipment, color, current_counters,
                       exclude_submission_id=False, base_counters=None):
        """
        Analiza el consumo de un color.

        Regla de contador base:
        - Si existe una entrega anterior, usa su contador salvo corrección
          manual explícita de la base.
        - Si no existe ninguna entrega anterior, permite usar el contador
          anterior ingresado manualmente en el formulario.
        """
        duplicate = self._find_open_duplicate(
            equipment.id, color, exclude_submission_id
        )
        if duplicate:
            return {
                "color": color,
                "label": self.COLOR_LABELS[color],
                "status": "duplicate",
                "can_create": False,
                "duplicate_id": duplicate.id,
                "duplicate_sequence": duplicate.secuencia,
                "message": _(
                    "Ya existe una solicitud activa para el tóner %s."
                ) % self.COLOR_LABELS[color],
            }

        history = None
        record = False
        if exclude_submission_id:
            record = self.browse(exclude_submission_id).exists()
            if (
                record
                and record.equipment_id == equipment
                and record.history_snapshot_json
            ):
                try:
                    history = json.loads(record.history_snapshot_json).get(color)
                except (ValueError, TypeError):
                    history = None

        if history is None:
            service = self
            if exclude_submission_id and record:
                service = self.with_context(
                    toner_history_before=fields.Datetime.to_string(
                        record.submission_date
                    ),
                    toner_history_exclude=record.id,
                )
            history = service._get_color_history(equipment, color)

        history = history or {
            "history_available": False,
            "last_delivery_id": False,
            "last_delivery_date": False,
            "base_counter": 0,
        }

        counter_key = "bn" if color == "black" else "color"
        current = int(current_counters.get(counter_key, 0) or 0)
        expected = self._get_expected_yield(equipment, color)

        manual_base = 0
        if base_counters:
            manual_base = int(base_counters.get(counter_key, 0) or 0)

        # La entrega anterior tiene prioridad salvo corrección manual explícita.
        manual_override = bool((base_counters or {}).get("override_" + counter_key))
        if manual_override and manual_base >= 0:
            base = manual_base
            base_source = "manual"
        elif history.get("history_available"):
            base = int(history.get("base_counter", 0) or 0)
            base_source = "history"
        elif manual_base > 0:
            base = manual_base
            base_source = "manual"
        else:
            base = 0
            base_source = "none"

        result = dict(
            history,
            color=color,
            label=self.COLOR_LABELS[color],
            current_counter=current,
            expected_yield=expected,
            can_create=True,
            requires_evidence=False,
            consumed_copies=0,
            consumption_percent=0.0,
            days_since_last_delivery=0,
            base_counter=base,
            base_source=base_source,
            manual_base=(base_source == "manual"),
        )

        if base_source == "none":
            result.update(
                status="no_history",
                message=_(
                    "Sin historial anterior para el tóner %s. "
                    "Puede ingresar manualmente el contador anterior."
                ) % self.COLOR_LABELS[color],
            )
            return result

        if current < base:
            result.update(
                status="invalid_counter",
                can_create=False,
                message=_(
                    "El contador actual de %s no puede ser menor al contador anterior."
                ) % self.COLOR_LABELS[color],
            )
            return result

        consumed = current - base
        percent = consumed / expected * 100 if expected else 0.0
        threshold = float(
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("sat.toner_early_consumption_percent", "50")
        )

        reference_date = fields.Datetime.now()
        if exclude_submission_id and record:
            reference_date = fields.Datetime.to_datetime(record.submission_date)

        delivery_date = fields.Datetime.to_datetime(
            history.get("last_delivery_date")
        )
        days = (
            max(0, (reference_date - delivery_date).days)
            if delivery_date
            else 0
        )

        result.update(
            status="early_consumption" if percent < threshold else "normal",
            requires_evidence=percent < threshold,
            consumed_copies=consumed,
            consumption_percent=round(percent, 2),
            days_since_last_delivery=days,
            message=_(
                "%(color)s: %(copies)s de %(yield)s copias "
                "(%(percent).2f%%), %(days)s días desde la entrega."
            ) % {
                "color": self.COLOR_LABELS[color],
                "copies": consumed,
                "yield": expected,
                "percent": percent,
                "days": days,
            },
        )
        return result

    @api.model
    def validate_web_toner_request(
        self,
        equipment_id,
        requested_toners,
        current_counters=None,
        exclude_submission_id=False,
        base_counters=None,
    ):
        current_counters = current_counters or {}
        equipment = (
            self.env["alquiler"]
            .sudo()
            .browse(int(equipment_id))
            .exists()
        )

        if not equipment:
            return {
                "valid": False,
                "can_create": False,
                "reason": "equipment_not_found",
                "message": _("El equipo no existe."),
                "colors": [],
            }

        selected_colors = [
            color
            for color in self.COLOR_LABELS
            if requested_toners.get(color)
        ]
        if not selected_colors:
            return {
                "valid": False,
                "can_create": False,
                "reason": "no_toner_selected",
                "message": _(
                    "Debe seleccionar al menos un tóner."
                ),
                "colors": [],
            }

        if equipment.tipo_maquina_id != "color":
            selected_colors = [
                color
                for color in selected_colors
                if color == "black"
            ]

        counter_bn = int(
            current_counters.get(
                "bn",
                0,
            )
            or 0
        )
        counter_color = int(
            current_counters.get(
                "color",
                0,
            )
            or 0
        )

        if counter_bn <= 0:
            return {
                "valid": False,
                "can_create": False,
                "reason": "invalid_counter",
                "message": _(
                    "El contador B/N debe ser mayor que cero."
                ),
                "colors": [],
            }

        if equipment.tipo_maquina_id == "color" and counter_color <= 0:
            return {
                "valid": False,
                "can_create": False,
                "reason": "invalid_counter",
                "message": _(
                    "El contador color debe ser mayor que cero."
                ),
                "colors": [],
            }

        # IMPORTANTE:
        # No se compara el contador del pedido contra equipment.contador_bn ni
        # contra el máximo de toner.monitoring.event. Esos valores pueden ser
        # lecturas posteriores (por ejemplo PrintTracker) y no representan la
        # base de consumo de este pedido.
        #
        # La base válida se resuelve por color en _analyze_color():
        #   1) última entrega de tóner anterior a la solicitud;
        #   2) si no existe entrega, contador anterior ingresado manualmente.
        _logger.info(
            "[TONER] Validación pedido equipo=%s serie=%s "
            "actual_bn=%s base_manual_bn=%s actual_color=%s base_manual_color=%s",
            equipment.id,
            equipment.serie,
            counter_bn,
            int((base_counters or {}).get("bn", 0) or 0),
            counter_color,
            int((base_counters or {}).get("color", 0) or 0),
        )

        results = [
            self._analyze_color(
                equipment,
                color,
                {
                    "bn": counter_bn,
                    "color": counter_color,
                },
                exclude_submission_id=(
                    exclude_submission_id
                ),
                base_counters=base_counters,
            )
            for color in selected_colors
        ]

        blocking = [
            item
            for item in results
            if not item.get("can_create")
        ]
        review_required = any(
            item.get("requires_evidence")
            for item in results
        )

        if blocking:
            duplicate = next(
                (
                    item
                    for item in blocking
                    if item.get("status") == "duplicate"
                ),
                None,
            )
            return {
                "valid": False,
                "can_create": False,
                "reason": (
                    duplicate.get("status")
                    if duplicate
                    else "blocked"
                ),
                "message": " ".join(
                    item["message"]
                    for item in blocking
                ),
                "colors": results,
                "duplicate_submission_id": (
                    duplicate.get("duplicate_id")
                    if duplicate
                    else False
                ),
                "duplicate_sequence": (
                    duplicate.get("duplicate_sequence")
                    if duplicate
                    else False
                ),
            }

        return {
            "valid": True,
            "can_create": True,
            "reason": (
                "review_required"
                if review_required
                else "received"
            ),
            "review_required": review_required,
            "requires_evidence": review_required,
            "message": (
                _(
                    "La solicitud puede registrarse, "
                    "pero requiere revisión por consumo anticipado."
                )
                if review_required
                else _(
                    "La solicitud puede registrarse "
                    "para evaluación interna."
                )
            ),
            "colors": results,
        }

    @api.model
    def create_from_web_request(self, web_data):
        try:
            if "counter_bn" not in web_data:
                raise ValidationError(_("Debe enviar el contador B/N actual."))
            equipment = self.env["alquiler"].sudo().browse(
                int(web_data["equipment_id"])
            ).exists()
            if not equipment:
                return {"success": False, "error": _("Equipo no encontrado.")}

            if equipment.tipo_maquina_id == "color":
                if "counter_color" not in web_data:
                    raise ValidationError(_("Debe enviar el contador color actual."))
                if int(web_data.get("counter_color", 0) or 0) <= 0:
                    raise ValidationError(_("El contador color debe ser mayor que cero."))
            requested_toners = {
                color: bool(web_data.get("requires_%s" % color))
                for color in self.COLOR_LABELS
            }

            validation = self.validate_web_toner_request(
                equipment_id=equipment.id,
                requested_toners=requested_toners,
                current_counters={
                    "bn": int(web_data.get("counter_bn", 0) or 0),
                    "color": int(web_data.get("counter_color", 0) or 0),
                },
                base_counters={
                    "bn": int(web_data.get("previous_counter_bn", 0) or 0),
                    "color": int(web_data.get("previous_counter_color", 0) or 0),
                },
            )

            # Las solicitudes provenientes del motor central no deben crear
            # reposiciones por LOW/EMPTY si aún existen cartuchos de respaldo.
            # El portal y el registro manual siguen permitiendo excepciones
            # justificadas que evalúa la asesora/gerencia.
            stock_context = self._get_stock_replenishment_context(
                equipment,
                [c for c, selected in requested_toners.items() if selected],
            )
            validation["customer_stock"] = stock_context
            is_automatic = bool(web_data.get("automation_event_id"))
            if is_automatic:
                stock_sufficient = [
                    c for c, item in stock_context.items()
                    if item["stock_known"] and item["stock_reserve"] > 0
                ]
                stock_unknown = [
                    c for c, item in stock_context.items()
                    if not item["stock_known"]
                ]
                # En esta fase los eventos mixtos o sin saldo confirmado se
                # dejan para revisión; jamás se inventa un stock cero.
                if stock_sufficient or stock_unknown:
                    return {
                        "success": False, "blocked": True,
                        "reason": "stock_sufficient" if stock_sufficient else "stock_unknown",
                        "error": _(
                            "No se crea una solicitud automática: stock de "
                            "respaldo disponible o sin conciliación física."
                        ),
                        "validation": validation,
                    }

            if not validation.get("can_create"):
                return {
                    "success": False,
                    "blocked": True,
                    "validation": validation,
                    "error": validation.get("message"),
                }

            color_results = validation.get("colors", [])

            # El contador anterior que se guarda en la solicitud es exactamente
            # la base utilizada por el análisis:
            # - automático: contador actual de la última solicitud ENTREGADA;
            # - manual: valor recibido en previous_counter_* cuando no hay historial.
            black_result = next(
                (item for item in color_results if item.get("color") == "black"),
                {},
            )
            chromatic_results = [
                item
                for item in color_results
                if item.get("color") in ("cyan", "magenta", "yellow")
            ]

            previous_bn = int(black_result.get("base_counter", 0) or 0)

            # previous_counter_color es únicamente un resumen. Si C/M/Y tienen
            # bases diferentes no se fuerza una sola base; el análisis conserva
            # cada base por color dentro de analysis_json/history_snapshot_json.
            chromatic_bases = {
                int(item.get("base_counter", 0) or 0)
                for item in chromatic_results
                if int(item.get("base_counter", 0) or 0) > 0
            }
            if len(chromatic_bases) == 1:
                previous_color = next(iter(chromatic_bases))
            elif len(chromatic_bases) > 1:
                previous_color = 0
            else:
                previous_color = int(
                    web_data.get("previous_counter_color", 0) or 0
                )

            most_restrictive = next(
                (
                    item
                    for item in color_results
                    if item.get("status") == "early_consumption"
                ),
                color_results[0] if color_results else {},
            )

            vals = {
                "equipment_id": equipment.id,
                "automation_event_id": (
                    int(web_data.get("automation_event_id"))
                    if web_data.get("automation_event_id")
                    else False
                ),
                "source": (
                    web_data.get("source")
                    if web_data.get("source") in ("portal", "manual", "api")
                    else "portal"
                ),
                "created_by_user_id": self.env.user.id,
                "client_name": web_data.get("client_name") or _("Sin nombre"),
                "client_email": web_data.get("client_email")
                or "soporte@andescopiers.com.pe",
                "client_phone": self._clean_phone(web_data.get("client_phone")),
                "counter_bn": int(web_data.get("counter_bn", 0) or 0),
                "counter_color": int(web_data.get("counter_color", 0) or 0),
                "previous_counter_bn": previous_bn,
                "previous_counter_color": previous_color,
                "requiere_toner_black": requested_toners["black"],
                "requiere_toner_cyan": requested_toners["cyan"],
                "requiere_toner_magenta": requested_toners["magenta"],
                "requiere_toner_yellow": requested_toners["yellow"],
                "cantidad_solicitada_black": (
                    max(int(web_data.get("quantity_black", 1) or 1), 1)
                    if requested_toners["black"]
                    else 0
                ),
                "cantidad_solicitada_cyan": (
                    max(int(web_data.get("quantity_cyan", 1) or 1), 1)
                    if requested_toners["cyan"]
                    else 0
                ),
                "cantidad_solicitada_magenta": (
                    max(int(web_data.get("quantity_magenta", 1) or 1), 1)
                    if requested_toners["magenta"]
                    else 0
                ),
                "cantidad_solicitada_yellow": (
                    max(int(web_data.get("quantity_yellow", 1) or 1), 1)
                    if requested_toners["yellow"]
                    else 0
                ),
                "cantidad_sugerida_black": 1
                if requested_toners["black"]
                and not next(
                    (
                        item.get("requires_evidence")
                        for item in color_results
                        if item["color"] == "black"
                    ),
                    False,
                )
                else 0,
                "cantidad_sugerida_cyan": 1
                if requested_toners["cyan"]
                and not next(
                    (
                        item.get("requires_evidence")
                        for item in color_results
                        if item["color"] == "cyan"
                    ),
                    False,
                )
                else 0,
                "cantidad_sugerida_magenta": 1
                if requested_toners["magenta"]
                and not next(
                    (
                        item.get("requires_evidence")
                        for item in color_results
                        if item["color"] == "magenta"
                    ),
                    False,
                )
                else 0,
                "cantidad_sugerida_yellow": 1
                if requested_toners["yellow"]
                and not next(
                    (
                        item.get("requires_evidence")
                        for item in color_results
                        if item["color"] == "yellow"
                    ),
                    False,
                )
                else 0,
                "analysis_result": (
                    "early_consumption"
                    if validation.get("review_required")
                    else (
                        "no_history"
                        if any(
                            item.get("status") == "no_history"
                            for item in color_results
                        )
                        else "normal"
                    )
                ),
                "analysis_summary": "\n".join(
                    item.get("message", "") for item in color_results
                ),
                "analysis_json": json.dumps(
                    validation,
                    ensure_ascii=False,
                    default=str,
                    indent=2,
                ),
                "requires_evidence": bool(validation.get("requires_evidence")),
                "last_delivery_date": most_restrictive.get("last_delivery_date"),
                "days_since_last_delivery": int(
                    most_restrictive.get("days_since_last_delivery", 0) or 0
                ),
                "expected_yield": int(
                    most_restrictive.get("expected_yield", 0) or 0
                ),
                "consumed_copies": int(
                    most_restrictive.get("consumed_copies", 0) or 0
                ),
                "consumption_percent": float(
                    most_restrictive.get("consumption_percent", 0.0) or 0.0
                ),
                "notes": web_data.get("notes"),
                "state": "recibida",
            }

            submission = self.sudo().create(vals)
            submission._create_internal_activity()

            _logger.info(
                "[TONER] Solicitud creada secuencia=%s equipo=%s colores=%s "
                "resultado=%s evidencia=%s",
                submission.secuencia,
                equipment.id,
                self._requested_colors_from_values(web_data),
                submission.analysis_result,
                submission.requires_evidence,
            )

            return {
                "success": True,
                "submission_id": submission.id,
                "secuencia": submission.secuencia,
                "state": submission.state,
                "message": _(
                    "Solicitud registrada correctamente. Será evaluada por el área responsable."
                ),
                "requires_evidence": submission.requires_evidence,
                "analysis_result": submission.analysis_result,
                "validation": validation,
            }
        except Exception as error:
            _logger.exception(
                "[TONER] Error creando solicitud web data=%s error=%s",
                web_data,
                str(error),
            )
            return {"success": False, "error": str(error)}


    # -------------------------------------------------------------------------
    # Integración con motor central SAT
    # -------------------------------------------------------------------------

    @api.model
    def automation_create_toner_request(self, automation_event):
        """
        Crea una solicitud explícita de tóner originada por el motor SAT.

        Reutiliza create_from_web_request() y validate_web_toner_request();
        por tanto conserva las reglas actuales de:
            - equipo;
            - contadores;
            - historial;
            - consumo temprano;
            - duplicados;
            - evidencia;
            - actividad interna.

        La IA únicamente interpreta el correo. Nunca aprueba ni despacha.
        """
        if not automation_event or not automation_event.exists():
            raise ValidationError(_("El evento de automatización no existe."))

        if automation_event.event_type != "toner_request":
            raise ValidationError(
                _(
                    "El evento SAT debe ser 'toner_request'. Tipo recibido: %s"
                ) % automation_event.event_type
            )

        # Idempotencia fuerte: un evento SAT no debe crear dos solicitudes.
        existing = self.sudo().search(
            [("automation_event_id", "=", automation_event.id)],
            order="id desc",
            limit=1,
        )
        if existing:
            _logger.info(
                "[TONER][AUTOMATION][DUPLICATE] automation_event=%s "
                "submission=%s",
                automation_event.id,
                existing.id,
            )
            return {
                "model": existing._name,
                "record_id": existing.id,
                "description": _(
                    "La solicitud ya existía para este evento de automatización."
                ),
            }

        equipment = automation_event.equipment_id
        if not equipment and automation_event.serial_number:
            equipment = self.env["alquiler"].sudo().search(
                [("serie", "=ilike", automation_event.serial_number.strip())],
                limit=1,
            )

        if not equipment:
            raise ValidationError(
                _("No se pudo identificar el equipo de la solicitud de tóner.")
            )

        color = automation_event.supply_color or "unknown"
        if color not in self.COLOR_LABELS:
            raise ValidationError(
                _(
                    "No se pudo identificar un color de tóner válido. "
                    "Valor recibido: %s"
                ) % color
            )

        # --------------------------------------------------------
        # Contadores: primero evento; luego equipo automático reciente.
        # --------------------------------------------------------
        counter_bn = int(automation_event.meter_bn or 0)
        counter_color = int(automation_event.meter_color or 0)

        if (
            counter_bn <= 0
            and "has_auto_counters" in equipment._fields
            and equipment.has_auto_counters
        ):
            counter_bn = int(equipment.contador_bn or 0)
            counter_color = int(equipment.contador_color or 0)

            _logger.info(
                "[TONER][AUTOMATION][COUNTERS] automation_event=%s "
                "using_recent_equipment_counters equipment=%s bn=%s color=%s",
                automation_event.id,
                equipment.id,
                counter_bn,
                counter_color,
            )

        if counter_bn <= 0:
            raise ValidationError(
                _(
                    "No existe contador B/N válido en el evento ni un contador "
                    "automático reciente del equipo."
                )
            )

        if equipment.tipo_maquina_id == "color" and counter_color <= 0:
            raise ValidationError(
                _(
                    "El equipo es color y no existe contador color válido en "
                    "el evento ni en los contadores automáticos recientes."
                )
            )

        quantity = max(int(automation_event.requested_quantity or 1), 1)

        sender = automation_event.sender or ""
        contact = automation_event.contact_id

        client_name = (
            contact.name
            if contact
            else sender
            or _("Solicitud automática")
        )
        client_email = (
            contact.email
            if contact and contact.email
            else sender
            if "@" in sender
            else self.env.company.email
            or "soporte@andescopiers.com.pe"
        )
        client_phone = (
            (contact.mobile or contact.phone or "")
            if contact
            else ""
        )

        web_data = {
            "equipment_id": equipment.id,
            "automation_event_id": automation_event.id,
            "source": "api",
            "client_name": client_name,
            "client_email": client_email,
            "client_phone": client_phone,
            "counter_bn": counter_bn,
            "counter_color": counter_color,
            "requires_black": color == "black",
            "requires_cyan": color == "cyan",
            "requires_magenta": color == "magenta",
            "requires_yellow": color == "yellow",
            "quantity_black": quantity if color == "black" else 0,
            "quantity_cyan": quantity if color == "cyan" else 0,
            "quantity_magenta": quantity if color == "magenta" else 0,
            "quantity_yellow": quantity if color == "yellow" else 0,
            "notes": _(
                "Solicitud creada por Automatización SAT.\n"
                "Evento: %(event)s\n"
                "Origen: %(source)s\n"
                "Asunto: %(subject)s\n"
                "Detalle: %(detail)s"
            ) % {
                "event": automation_event.display_name,
                "source": automation_event.source,
                "subject": automation_event.subject or "-",
                "detail": (
                    automation_event.issue_description
                    or automation_event.body_plain
                    or "-"
                ),
            },
        }

        _logger.info(
            "[TONER][AUTOMATION][CREATE_START] automation_event=%s "
            "equipment=%s color=%s quantity=%s bn=%s color_counter=%s",
            automation_event.id,
            equipment.id,
            color,
            quantity,
            counter_bn,
            counter_color,
        )

        result = self.sudo().create_from_web_request(web_data)

        if not result.get("success"):
            duplicate_id = (
                (result.get("validation") or {}).get("duplicate_submission_id")
                or (result.get("validation") or {}).get("duplicate_id")
            )

            if duplicate_id:
                duplicate = self.sudo().browse(int(duplicate_id)).exists()
                if duplicate:
                    _logger.info(
                        "[TONER][AUTOMATION][EXISTING_OPEN] "
                        "automation_event=%s submission=%s",
                        automation_event.id,
                        duplicate.id,
                    )
                    return {
                        "model": duplicate._name,
                        "record_id": duplicate.id,
                        "description": result.get("error") or _(
                            "Se relacionó una solicitud de tóner activa existente."
                        ),
                    }

            raise ValidationError(
                result.get("error")
                or _("No se pudo crear la solicitud de tóner.")
            )

        submission = self.sudo().browse(
            int(result["submission_id"])
        ).exists()

        if not submission:
            raise ValidationError(
                _("La creación indicó éxito pero no devolvió una solicitud válida.")
            )

        # Garantizar relación aunque una personalización futura de
        # create_from_web_request omita el campo.
        if submission.automation_event_id != automation_event:
            submission.sudo().write({
                "automation_event_id": automation_event.id,
            })

        _logger.info(
            "[TONER][AUTOMATION][CREATE_OK] automation_event=%s "
            "submission=%s sequence=%s state=%s",
            automation_event.id,
            submission.id,
            submission.secuencia,
            submission.state,
        )

        return {
            "model": submission._name,
            "record_id": submission.id,
            "description": result.get("message") or _(
                "Solicitud de tóner creada correctamente."
            ),
        }

    # -------------------------------------------------------------------------
    # Creación manual segura
    # -------------------------------------------------------------------------

    def _get_requested_toners_from_record(self):
        self.ensure_one()
        return {
            "black": bool(
                self.requiere_toner_black
                or self.cantidad_solicitada_black > 0
            ),
            "cyan": bool(
                self.requiere_toner_cyan
                or self.cantidad_solicitada_cyan > 0
            ),
            "magenta": bool(
                self.requiere_toner_magenta
                or self.cantidad_solicitada_magenta > 0
            ),
            "yellow": bool(
                self.requiere_toner_yellow
                or self.cantidad_solicitada_yellow > 0
            ),
        }

    def _get_current_counters_from_record(self):
        self.ensure_one()
        return {
            "bn": int(self.counter_bn or 0),
            "color": int(self.counter_color or 0),
        }

    def _apply_validation_result(self, validation):
        """Aplica el análisis sin cambiar el estado ni aprobar la solicitud."""
        self.ensure_one()

        self = self.with_context(toner_analysis_write=True)
        color_results = validation.get("colors", [])
        primary = next(
            (
                item
                for item in color_results
                if item.get("status") == "early_consumption"
            ),
            color_results[0] if color_results else {},
        )

        self.analysis_result = (
            "duplicate"
            if validation.get("reason") == "duplicate"
            else "early_consumption"
            if validation.get("review_required")
            else "no_history"
            if any(item.get("status") == "no_history" for item in color_results)
            else "normal"
            if validation.get("can_create")
            else "manual_review"
        )
        self.analysis_summary = "\n".join(
            item.get("message", "") for item in color_results
        ) or validation.get("message", "")
        self.analysis_json = json.dumps(
            validation,
            ensure_ascii=False,
            default=str,
            indent=2,
        )
        self.requires_evidence = bool(validation.get("requires_evidence"))
        self.duplicate_submission_id = validation.get(
            "duplicate_submission_id"
        ) or False
        self.last_delivery_date = primary.get("last_delivery_date") or False
        self.days_since_last_delivery = int(
            primary.get("days_since_last_delivery", 0) or 0
        )
        self.expected_yield = int(primary.get("expected_yield", 0) or 0)
        self.consumed_copies = int(primary.get("consumed_copies", 0) or 0)
        self.consumption_percent = float(
            primary.get("consumption_percent", 0.0) or 0.0
        )

        by_color = {item["color"]: item for item in color_results}

        # B/N: si existe historial real, el contador actual de la última
        # solicitud entregada se convierte en el contador anterior.
        # Si no existe historial, se conserva exactamente el valor manual.
        black_result = by_color.get("black", {})
        if black_result.get("base_source") == "history" and not self.manual_base_bn:
            automatic_previous_bn = int(
                black_result.get("base_counter", 0) or 0
            )
            if automatic_previous_bn > 0:
                self.previous_counter_bn = automatic_previous_bn

        # C/M/Y comparten el contador físico de color, pero cada tóner tiene
        # su propia última entrega. El campo previous_counter_color es solo un
        # resumen visual; nunca se usa para mezclar historiales.
        requested_chromatic = [
            by_color[c]
            for c in ("cyan", "magenta", "yellow")
            if c in by_color
        ]
        historical_chromatic = [
            item
            for item in requested_chromatic
            if item.get("history_available")
            and int(item.get("base_counter", 0) or 0) > 0
        ]

        # Solo mostramos una base general cuando todos los colores solicitados
        # con historial comparten exactamente la misma base. Si cada color tiene
        # una entrega distinta, las bases correctas se muestran en sus tarjetas
        # base_counter_cyan/magenta/yellow y no elegimos una arbitrariamente.
        color_bases = {
            int(item.get("base_counter", 0) or 0)
            for item in historical_chromatic
        }
        if not self.manual_base_color and requested_chromatic:
            # Una base histórica no debe reemplazar una base manual de un
            # color sin historial dentro de la misma solicitud.
            if all(item.get("base_source") == "history" for item in requested_chromatic):
                self.previous_counter_color = next(iter(color_bases)) if len(color_bases) == 1 else 0

        for color in self.COLOR_LABELS:
            requested_field = self._requested_quantity_field(color)
            suggested_field = self._suggested_quantity_field(color)
            boolean_field = self._color_boolean_field(color)

            current_requested_qty = int(
                getattr(self, requested_field, 0) or 0
            )
            requested = bool(
                getattr(self, boolean_field)
                or current_requested_qty > 0
            )

            setattr(self, boolean_field, requested)

            if requested and current_requested_qty <= 0:
                current_requested_qty = 1
            elif not requested:
                current_requested_qty = 0

            setattr(self, requested_field, current_requested_qty)

            result = next(
                (
                    item
                    for item in color_results
                    if item.get("color") == color
                ),
                {},
            )

            current_suggested_qty = int(
                getattr(self, suggested_field, 0) or 0
            )

            if (
                requested
                and result.get("can_create", True)
                and not result.get("requires_evidence")
            ):
                suggested = (
                    current_suggested_qty
                    if current_suggested_qty > 0
                    else current_requested_qty
                )
            else:
                suggested = 0

            setattr(self, suggested_field, suggested)

    def _validate_record_for_workflow(self):
        """Validación definitiva para portal, formulario manual, API e importación."""
        self.ensure_one()

        if not self.equipment_id:
            raise UserError(_("Debe seleccionar un equipo."))

        requested_toners = self._get_requested_toners_from_record()
        if not any(requested_toners.values()):
            raise UserError(_("Debe seleccionar al menos un tóner."))

        base_counters = {
            "bn": int(self.previous_counter_bn or 0),
            "color": int(self.previous_counter_color or 0),
            "override_bn": bool(self.manual_base_bn),
            "override_color": bool(self.manual_base_color),
        }

        validation = self.validate_web_toner_request(
            equipment_id=self.equipment_id.id,
            requested_toners=requested_toners,
            current_counters=(
                self._get_current_counters_from_record()
            ),
            exclude_submission_id=self.id,
            base_counters=base_counters,
        )

        if not validation.get("can_create"):
            raise UserError(
                validation.get("message")
                or _("La solicitud no supera la validación.")
            )

        return validation

    @api.onchange("equipment_id")
    def _onchange_equipment_id_manual(self):
        """Carga equipo, contadores y usuario sin alterar el flujo."""
        for record in self:
            record.previous_counter_bn = 0
            record.previous_counter_color = 0
            record.manual_base_bn = False
            record.manual_base_color = False
            if not record.equipment_id:
                record.history_snapshot_json = False
                record.counter_bn = 0
                record.counter_color = 0
                continue

            record.counter_bn = 0
            record.counter_color = 0
            record.history_snapshot_json = record._capture_toner_history()

            if not record.client_name:
                record.client_name = record.env.user.name or ""
            if not record.client_email:
                record.client_email = (
                    record.env.user.email
                    or record.env.user.partner_id.email
                    or "soporte@andescopiers.com.pe"
                )
            if not record.client_phone:
                record.client_phone = (
                    record.env.user.partner_id.mobile
                    or record.env.user.partner_id.phone
                    or ""
                )

            if record.equipment_id.tipo_maquina_id != "color":
                record.requiere_toner_cyan = False
                record.requiere_toner_magenta = False
                record.requiere_toner_yellow = False
                record.cantidad_solicitada_cyan = 0
                record.cantidad_solicitada_magenta = 0
                record.cantidad_solicitada_yellow = 0
                record.previous_counter_color = 0
                record.counter_color = 0


    @api.onchange(
        "cantidad_solicitada_black",
        "cantidad_solicitada_cyan",
        "cantidad_solicitada_magenta",
        "cantidad_solicitada_yellow",
    )
    def _onchange_requested_quantities(self):
        for record in self:
            for color in self.COLOR_LABELS:
                quantity_field = record._requested_quantity_field(color)
                boolean_field = record._color_boolean_field(color)
                quantity = int(getattr(record, quantity_field, 0) or 0)

                if quantity < 0:
                    setattr(record, quantity_field, 0)
                    quantity = 0

                setattr(record, boolean_field, quantity > 0)

            if (
                record.equipment_id
                and record.equipment_id.tipo_maquina_id != "color"
            ):
                record.requiere_toner_cyan = False
                record.requiere_toner_magenta = False
                record.requiere_toner_yellow = False
                record.cantidad_solicitada_cyan = 0
                record.cantidad_solicitada_magenta = 0
                record.cantidad_solicitada_yellow = 0

    @api.onchange(
        "requiere_toner_black",
        "requiere_toner_cyan",
        "requiere_toner_magenta",
        "requiere_toner_yellow",
    )
    def _onchange_requested_toner_flags(self):
        for record in self:
            for color in self.COLOR_LABELS:
                boolean_field = record._color_boolean_field(color)
                quantity_field = record._requested_quantity_field(color)
                selected = bool(getattr(record, boolean_field))
                quantity = int(getattr(record, quantity_field, 0) or 0)

                if selected and quantity <= 0:
                    setattr(record, quantity_field, 1)
                elif not selected:
                    setattr(record, quantity_field, 0)

            if (
                record.equipment_id
                and record.equipment_id.tipo_maquina_id != "color"
            ):
                record.requiere_toner_cyan = False
                record.requiere_toner_magenta = False
                record.requiere_toner_yellow = False
                record.cantidad_solicitada_cyan = 0
                record.cantidad_solicitada_magenta = 0
                record.cantidad_solicitada_yellow = 0

    @api.onchange(
        "equipment_id",
        "counter_bn",
        "counter_color",
        "previous_counter_bn",
        "previous_counter_color",
        "manual_base_bn",
        "manual_base_color",
        "requiere_toner_black",
        "requiere_toner_cyan",
        "requiere_toner_magenta",
        "requiere_toner_yellow",
        "cantidad_solicitada_black",
        "cantidad_solicitada_cyan",
        "cantidad_solicitada_magenta",
        "cantidad_solicitada_yellow",
    )
    def _onchange_manual_analysis(self):
        for record in self:
            if not record.equipment_id:
                continue

            requested = record._get_requested_toners_from_record()
            if not any(requested.values()):
                record.analysis_result = "manual_review"
                record.analysis_summary = False
                record.analysis_json = False
                record.requires_evidence = False
                record.duplicate_submission_id = False
                continue

            base_counters = {
                "bn": int(record.previous_counter_bn or 0),
                "color": int(record.previous_counter_color or 0),
                "override_bn": bool(record.manual_base_bn),
                "override_color": bool(record.manual_base_color),
            }

            validation = record.validate_web_toner_request(
                equipment_id=record.equipment_id.id,
                requested_toners=requested,
                current_counters=(
                    record._get_current_counters_from_record()
                ),
                exclude_submission_id=record._origin.id or False,
                base_counters=base_counters,
            )
            record._apply_validation_result(validation)

            if not validation.get("can_create"):
                return {
                    "warning": {
                        "title": _("Solicitud bloqueada"),
                        "message": validation.get("message"),
                    }
                }

            if validation.get("requires_evidence"):
                return {
                    "warning": {
                        "title": _("Consumo anticipado"),
                        "message": validation.get("message"),
                    }
                }

    # -------------------------------------------------------------------------
    # Create, restricciones y chatter
    # -------------------------------------------------------------------------

    
    @api.model_create_multi
    def create(self, vals_list):
        with self.env.cr.savepoint():
            current_user = self.env.user
            current_partner = current_user.partner_id

            # Odoo 19: comprobar la existencia de los campos
            # antes de acceder a ellos.
            partner_mobile = (
                current_partner.mobile
                if current_partner and "mobile" in current_partner._fields
                else False
            )

            partner_phone = (
                current_partner.phone
                if current_partner and "phone" in current_partner._fields
                else False
            )

            client_phone = (
                partner_mobile
                or partner_phone
                or ""
            )

            for vals in vals_list:
                vals.setdefault(
                    "created_by_user_id",
                    current_user.id,
                )
                vals.setdefault(
                    "source",
                    "manual",
                )
                vals.setdefault("control_engine", self._get_toner_control_engine())
                vals.setdefault("tracking_access_token", secrets.token_urlsafe(32))
                vals.setdefault(
                    "client_name",
                    current_user.name or "",
                )
                vals.setdefault(
                    "client_email",
                    current_user.email
                    or current_partner.email
                    or "soporte@andescopiers.com.pe",
                )
                vals.setdefault(
                    "client_phone",
                    client_phone,
                )

                # Validación obligatoria del contador B/N.
                if (
                    "counter_bn" not in vals
                    or int(vals.get("counter_bn") or 0) <= 0
                ):
                    raise ValidationError(
                        _(
                            "Debe enviar el contador B/N actual "
                            "de esta solicitud."
                        )
                    )

                equipment = (
                    self.env["alquiler"]
                    .browse(vals.get("equipment_id"))
                    .exists()
                )

                # En equipos a color, validar también
                # el contador de impresiones a color.
                if equipment and equipment.tipo_maquina_id == "color":
                    if "counter_color" not in vals:
                        raise ValidationError(
                            _(
                                "Debe enviar el contador color "
                                "actual de esta solicitud."
                            )
                        )

                    if int(vals.get("counter_color") or 0) <= 0:
                        raise ValidationError(
                            _(
                                "El contador color debe ser "
                                "mayor que cero."
                            )
                        )

                # Mantener los valores anteriores ingresados
                # manualmente. El historial válido será
                # determinado después por el análisis.
                vals.setdefault("previous_counter_bn", 0)
                vals.setdefault("previous_counter_color", 0)

                # Reiniciar snapshot para recalcularlo.
                vals["history_snapshot_json"] = False

                # Generar secuencia.
                if vals.get("secuencia", "New") == "New":
                    vals["secuencia"] = (
                        self.env["ir.sequence"].next_by_code(
                            "toner.counter.submission"
                        )
                        or "TCS/001"
                    )

            # Crear registros respetando model_create_multi.
            records = super().create(vals_list)

            # Capturar historial y ejecutar validaciones.
            for record in records:
                record.with_context(
                    toner_analysis_write=True
                ).write({
                    "history_snapshot_json":
                        record._capture_toner_history(),
                })

                record._apply_validation_result(
                    record._validate_record_for_workflow()
                )

            # Mantener las notificaciones existentes.
            for record in records:
                try:
                    record._create_chatter_note()

                    record.send_whatsapp_received()

                    record._notify_new_request_to_commercial()

                except Exception:
                    _logger.exception(
                        "[TONER] Error en notificación "
                        "inicial solicitud=%s",
                        record.id,
                    )

            return records

    def write(self, vals):
        if self.env.context.get("toner_analysis_write"):
            return super().write(vals)
        vals = dict(vals)
        vals.pop("history_snapshot_json", None)
        # previous_counter_bn y previous_counter_color NO se eliminan.
        # Deben poder guardarse manualmente cuando no existe historial.
        triggers = {
            "equipment_id",
            "counter_bn",
            "counter_color",
            "previous_counter_bn",
            "previous_counter_color",
            "manual_base_bn",
            "manual_base_color",
        }
        triggers.update("requiere_toner_" + c for c in self.COLOR_LABELS)
        triggers.update("cantidad_solicitada_" + c for c in self.COLOR_LABELS)
        if "equipment_id" in vals:
            for record in self:
                if vals["equipment_id"] != record.equipment_id.id:
                    if "counter_bn" not in vals or "counter_color" not in vals:
                        raise ValidationError(_("Al cambiar de equipo, registre sus contadores actuales."))
                    vals.setdefault("previous_counter_bn", 0)
                    vals.setdefault("previous_counter_color", 0)
                    vals.setdefault("manual_base_bn", False)
                    vals.setdefault("manual_base_color", False)
        result = super().write(vals)
        if triggers.intersection(vals):
            for record in self:
                if "equipment_id" in vals or not record.history_snapshot_json:
                    record.with_context(toner_analysis_write=True).write({
                        "history_snapshot_json": record._capture_toner_history()})
                record._apply_validation_result(record._validate_record_for_workflow())
        return result

    @api.constrains(
        "counter_bn",
        "counter_color",
        "previous_counter_bn",
        "previous_counter_color",
    )
    def _check_counters(self):
        # La reconstrucción histórica puede tocar solicitudes antiguas que
        # fueron creadas antes de que el contador color fuera obligatorio.
        # En ese proceso no debemos bloquear el saneamiento por datos legados.
        if self.env.context.get("toner_legacy_rebuild"):
            return

        for record in self:
            if any(getattr(record, name) < 0 for name in
                   ("counter_bn", "counter_color", "previous_counter_bn", "previous_counter_color")):
                raise ValidationError(_("Los contadores no pueden ser negativos."))

            if record.counter_bn <= 0:
                raise ValidationError(_("El contador B/N debe ser mayor que cero."))

            if (
                record.equipment_id
                and record.equipment_id.tipo_maquina_id == "color"
                and record.counter_color <= 0
            ):
                raise ValidationError(_("El contador color debe ser mayor que cero."))

            # El contador anterior siempre debe ser menor o igual al actual.
            # Si existe una entrega anterior, previous_counter_* se llena
            # automáticamente desde esa entrega. Si no existe, se permite el
            # ingreso manual.
            if (
                record.previous_counter_bn > 0
                and record.counter_bn < record.previous_counter_bn
            ):
                raise ValidationError(
                    _(
                        "El contador B/N actual (%(current)s) no puede ser menor "
                        "al contador B/N anterior (%(previous)s)."
                    ) % {
                        "current": record.counter_bn,
                        "previous": record.previous_counter_bn,
                    }
                )

            if (
                record.equipment_id
                and record.equipment_id.tipo_maquina_id == "color"
                and record.previous_counter_color > 0
                and record.counter_color < record.previous_counter_color
            ):
                raise ValidationError(
                    _(
                        "El contador color actual (%(current)s) no puede ser menor "
                        "al contador color anterior (%(previous)s)."
                    ) % {
                        "current": record.counter_color,
                        "previous": record.previous_counter_color,
                    }
                )

    @api.constrains(
        "cantidad_solicitada_black",
        "cantidad_solicitada_cyan",
        "cantidad_solicitada_magenta",
        "cantidad_solicitada_yellow",
        "cantidad_sugerida_black",
        "cantidad_sugerida_cyan",
        "cantidad_sugerida_magenta",
        "cantidad_sugerida_yellow",
        "cantidad_aprobada_black",
        "cantidad_aprobada_cyan",
        "cantidad_aprobada_magenta",
        "cantidad_aprobada_yellow",
    )
    def _check_quantities(self):
        for record in self:
            for field_name in [
                "cantidad_solicitada_black",
                "cantidad_solicitada_cyan",
                "cantidad_solicitada_magenta",
                "cantidad_solicitada_yellow",
                "cantidad_sugerida_black",
                "cantidad_sugerida_cyan",
                "cantidad_sugerida_magenta",
                "cantidad_sugerida_yellow",
                "cantidad_aprobada_black",
                "cantidad_aprobada_cyan",
                "cantidad_aprobada_magenta",
                "cantidad_aprobada_yellow",
            ]:
                if getattr(record, field_name) < 0:
                    raise ValidationError(_("Las cantidades no pueden ser negativas."))

    def _create_chatter_note(self):
        for record in self:
            colors = [
                self.COLOR_LABELS[color]
                for color in self.COLOR_LABELS
                if getattr(record, record._color_boolean_field(color))
            ]
            record.message_post(
                body=_(
                    """
                    <b>Nueva solicitud de tóner recibida</b><br/>
                    <b>Equipo:</b> %(equipment)s<br/>
                    <b>Serie:</b> %(serie)s<br/>
                    <b>Cliente:</b> %(client)s<br/>
                    <b>Solicitante:</b> %(reporter)s<br/>
                    <b>Tóner:</b> %(colors)s<br/>
                    <b>Contador B/N:</b> %(bn)s<br/>
                    <b>Contador color:</b> %(color)s<br/>
                    <b>Resultado automático:</b> %(analysis)s<br/>
                    <b>Requiere justificación:</b> %(evidence)s<br/><br/>
                    <b>Análisis:</b><br/>%(summary)s
                    """
                )
                % {
                    "equipment": record.equipment_id.name.name
                    if record.equipment_id.name
                    else "Sin modelo",
                    "serie": record.equipment_id.serie or "Sin serie",
                    "client": record.partner_id.name
                    if record.partner_id
                    else "Sin cliente",
                    "reporter": record.client_name,
                    "colors": ", ".join(colors),
                    "bn": record.counter_bn,
                    "color": record.counter_color,
                    "analysis": dict(
                        record._fields["analysis_result"].selection
                    ).get(record.analysis_result),
                    "evidence": "Sí" if record.requires_evidence else "No",
                    "summary": (record.analysis_summary or "").replace("\n", "<br/>"),
                },
                message_type="notification",
            )

    def _create_internal_activity(self):
        self.ensure_one()
        try:
            group = self.env.ref("sales_team.group_sale_salesman", False)
            assignee = group.users[:1] if group and group.users else self.env.user
            user = assignee[0] if hasattr(assignee, "__len__") else assignee
            self.activity_schedule(
                "mail.mail_activity_data_todo",
                user_id=user.id,
                date_deadline=fields.Date.today() + timedelta(days=1),
                summary=_("Evaluar solicitud de tóner %s") % self.secuencia,
                note=_(
                    "Revisar contadores, consumo, historial y clasificar la excepción antes de enviar a gerencia."
                ),
            )
        except Exception:
            _logger.exception(
                "[TONER] No se pudo crear actividad solicitud=%s",
                self.id,
            )


    # -------------------------------------------------------------------------
    # Correos XML, enlaces y decisión segura de gerencia
    # -------------------------------------------------------------------------

    def get_commercial_emails(self):
        self.ensure_one()
        return (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param(
                "sat.toner_commercial_emails",
                "comercial01@andescopiers.com.pe,comercial@andescopiers.com.pe",
            )
        )

    def get_management_emails(self):
        self.ensure_one()
        return (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param(
                "sat.toner_management_emails",
                "gerencia@corapsac.com",
            )
        )

    def get_dispatch_emails(self):
        self.ensure_one()
        return (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param(
                "sat.toner_dispatch_emails",
                "comercial01@andescopiers.com.pe,comercial@andescopiers.com.pe",
            )
        )

    def _commercial_decision_field(self, color):
        return "decision_%s" % color

    def _commercial_reason_field(self, color):
        return "motivo_no_procede_%s" % color

    def _validate_commercial_color_decisions(self):
        """Valida colores solicitados y limpia cantidades rechazadas."""
        self.ensure_one()
        errors = []
        for color, label in self.COLOR_LABELS.items():
            requested_qty = int(
                getattr(self, self._requested_quantity_field(color), 0) or 0
            )
            selected = bool(
                getattr(self, self._color_boolean_field(color), False)
                or requested_qty > 0
            )
            if not selected:
                continue

            decision_field = self._commercial_decision_field(color)
            reason_field = self._commercial_reason_field(color)
            suggested_field = self._suggested_quantity_field(color)
            approved_field = self._approved_quantity_field(color)

            decision = getattr(self, decision_field, False) or "pending"
            suggested_qty = int(getattr(self, suggested_field, 0) or 0)
            reason = (getattr(self, reason_field, False) or "").strip()

            if decision == "pending":
                errors.append(
                    _("%(color)s: indique si procede o no procede.")
                    % {"color": label}
                )
            elif decision == "procede" and suggested_qty <= 0:
                errors.append(
                    _("%(color)s: si procede, la cantidad propuesta debe ser mayor a cero.")
                    % {"color": label}
                )
            elif decision == "no_procede":
                # Un color rechazado no puede conservar cantidades que luego
                # lleguen a Gerencia o al despacho.
                setattr(self, suggested_field, 0)
                setattr(self, approved_field, 0)
                if not reason:
                    errors.append(
                        _("%(color)s: indique el motivo de 'No procede'.")
                        % {"color": label}
                    )

        if errors:
            raise UserError(
                _(
                    "Complete la evaluación comercial antes de enviar a gerencia:\n\n%s"
                )
                % "\n".join("• %s" % e for e in errors)
            )

    def _commercial_decision_label(self, color):
        self.ensure_one()
        value = getattr(self, self._commercial_decision_field(color), False) or "pending"
        return dict(self.COMMERCIAL_COLOR_DECISIONS).get(value, value)

    def get_requested_toner_email_lines(self):
        """
        Devuelve una línea por cada tóner solicitado.
        Usa el booleano o la cantidad para no omitir colores.
        """
        self.ensure_one()

        lines = []
        for color, label in self.COLOR_LABELS.items():
            boolean_field = self._color_boolean_field(color)
            requested_field = self._requested_quantity_field(color)
            suggested_field = self._suggested_quantity_field(color)
            approved_field = self._approved_quantity_field(color)

            requested_qty = int(
                getattr(self, requested_field, 0) or 0
            )
            selected = bool(
                getattr(self, boolean_field, False)
                or requested_qty > 0
            )

            if not selected:
                continue

            lines.append(
                {
                    "color": color,
                    "label": label,
                    "brand": getattr(self, "toner_brand_%s_id" % color).name or "",
                    "requested_qty": requested_qty,
                    "suggested_qty": int(
                        getattr(self, suggested_field, 0) or 0
                    ),
                    "decision": getattr(
                        self, self._commercial_decision_field(color), "pending"
                    ) or "pending",
                    "decision_label": self._commercial_decision_label(color),
                    "reason": getattr(
                        self, self._commercial_reason_field(color), False
                    ) or "",
                    "approved_qty": int(
                        getattr(self, approved_field, 0) or 0
                    ),
                }
            )

        return lines

    def get_toner_consumption_email_lines(self):
        """
        Devuelve el análisis separado por cada color solicitado.

        Para negro usa contador B/N.
        Para cian, magenta y amarillo usa contador color.
        """
        self.ensure_one()

        requested = self._get_requested_toners_from_record()
        current_counters = {
            "bn": int(self.counter_bn or 0),
            "color": int(self.counter_color or 0),
        }

        base_counters = {
            "bn": int(self.previous_counter_bn or 0),
            "color": int(self.previous_counter_color or 0),
            "override_bn": bool(self.manual_base_bn),
            "override_color": bool(self.manual_base_color),
        }

        lines = []
        for color, label in self.COLOR_LABELS.items():
            if not requested.get(color):
                continue

            saved = json.loads(self.analysis_json or "{}").get("colors", [])
            result = next((item for item in saved if item.get("color") == color), {})
            if not result:
                result = self._analyze_color(
                    self.equipment_id,
                    color,
                    current_counters,
                    exclude_submission_id=self.id,
                    base_counters=base_counters,
                )

            counter_key = "bn" if color == "black" else "color"
            lines.append(
                {
                    "color": color,
                    "label": label,
                    "counter_type": (
                        "B/N" if color == "black" else "Color"
                    ),
                    "base_counter": int(
                        result.get(
                            "base_counter",
                            self.previous_counter_bn
                            if color == "black"
                            else self.previous_counter_color,
                        )
                        or 0
                    ),
                    "current_counter": int(
                        result.get(
                            "current_counter",
                            current_counters[counter_key],
                        )
                        or 0
                    ),
                    "consumed_copies": int(
                        result.get("consumed_copies", 0) or 0
                    ),
                    "expected_yield": int(
                        result.get(
                            "expected_yield",
                            self._get_expected_yield(
                                self.equipment_id,
                                color,
                            ),
                        )
                        or 0
                    ),
                    "consumption_percent": float(
                        result.get("consumption_percent", 0.0)
                        or 0.0
                    ),
                    "days": int(
                        result.get(
                            "days_since_last_delivery",
                            0,
                        )
                        or 0
                    ),
                    "last_delivery_date": result.get(
                        "last_delivery_date"
                    )
                    or False,
                    "status": result.get("status")
                    or "manual_review",
                    "message": result.get("message") or "",
                    "requires_evidence": bool(
                        result.get("requires_evidence")
                    ),
                }
            )

        return lines

    def get_backend_record_url(self):
        self.ensure_one()
        base_url = (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("web.base.url", "")
            .rstrip("/")
        )
        if not base_url:
            return ""

        action = self.env.ref(
            "sat.action_toner_counter_submission",
            raise_if_not_found=False,
        )
        if action:
            return "%s/odoo/action-%s/%s" % (
                base_url,
                action.id,
                self.id,
            )

        return "%s/odoo/%s/%s" % (
            base_url,
            self._name,
            self.id,
        )

    def _generate_management_access_token(self):
        self.ensure_one()
        token_hours = int(
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("sat.toner_management_token_hours", "72")
        )
        token = secrets.token_urlsafe(40)
        self.write(
            {
                "management_access_token": token,
                "management_token_expires_at": (
                    fields.Datetime.now()
                    + timedelta(hours=max(token_hours, 1))
                ),
                "management_token_used_at": False,
            }
        )
        return token

    def get_management_decision_url(self, decision):
        self.ensure_one()
        valid_decisions = {
            "approve",
            "request_information",
            "reject",
            "cancel",
        }
        if decision not in valid_decisions:
            return "#"

        base_url = (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("web.base.url", "")
            .rstrip("/")
        )
        if not base_url or not self.management_access_token:
            return "#"

        return "%s/toner/management/%s/%s" % (
            base_url,
            self.management_access_token,
            decision,
        )

    def _send_mail_template(self, xmlid, force_send=True):
        self.ensure_one()
        template = self.env.ref(xmlid, raise_if_not_found=False)
        if not template:
            _logger.error(
                "[TONER] Plantilla no encontrada xmlid=%s solicitud=%s",
                xmlid,
                self.id,
            )
            return False

        try:
            mail_id = template.sudo().send_mail(
                self.id,
                force_send=force_send,
                raise_exception=True,
            )
            _logger.info(
                "[TONER] Plantilla enviada xmlid=%s solicitud=%s mail_id=%s",
                xmlid,
                self.id,
                mail_id,
            )
            self.message_post(
                body=_("Correo enviado: %s") % template.name
            )
            return mail_id
        except Exception:
            _logger.exception(
                "[TONER] Error enviando plantilla xmlid=%s solicitud=%s",
                xmlid,
                self.id,
            )
            return False

    def _notify_new_request_to_commercial(self):
        for record in self:
            record._send_mail_template(
                "sat.mail_template_toner_new_request_commercial"
            )

    def _notify_management(self):
        for record in self:
            record._generate_management_access_token()
            record._send_mail_template(
                "sat.mail_template_toner_management_decision"
            )

    def _notify_commercial_management_result(self):
        self.ensure_one()
        template_by_decision = {
            "approved": "sat.mail_template_toner_management_approved_commercial",
            "information_requested": "sat.mail_template_toner_management_information_requested",
            "rejected": "sat.mail_template_toner_management_rejected_commercial",
            "cancelled": "sat.mail_template_toner_management_cancelled_commercial",
        }
        xmlid = template_by_decision.get(self.management_decision)
        if xmlid:
            self._send_mail_template(xmlid)

    def _notify_ready_for_dispatch(self):
        for record in self:
            record._send_mail_template(
                "sat.mail_template_toner_ready_for_dispatch"
            )

    def _ensure_management_token_valid(self, token):
        self.ensure_one()

        if not token or token != self.management_access_token:
            raise UserError(_("El enlace de decisión no es válido."))

        if self.management_token_used_at:
            raise UserError(_("Este enlace ya fue utilizado."))

        if (
            not self.management_token_expires_at
            or fields.Datetime.now() > self.management_token_expires_at
        ):
            raise UserError(_("El enlace de decisión venció."))

        if self.state != "pendiente_gerencia":
            raise UserError(
                _("La solicitud ya no está pendiente de gerencia.")
            )

    def _prepare_management_approved_values(self):
        """Devuelve cantidades finales de Gerencia respetando cada color."""
        self.ensure_one()
        values = {}

        for color in self.COLOR_LABELS:
            approved_field = self._approved_quantity_field(color)
            requested_field = self._requested_quantity_field(color)
            boolean_field = self._color_boolean_field(color)
            decision_field = self._commercial_decision_field(color)

            selected = bool(
                getattr(self, boolean_field, False)
                or int(getattr(self, requested_field, 0) or 0) > 0
            )
            decision = getattr(self, decision_field, False) or "pending"
            qty = max(int(getattr(self, approved_field, 0) or 0), 0)

            # Solo un color solicitado y marcado como "Procede" puede llegar
            # con cantidad positiva al despacho.
            if not selected or decision != "procede":
                qty = 0

            values[approved_field] = qty

        return values

    def register_management_decision(
        self,
        token,
        decision,
        decision_name,
        notes=False,
        remote_ip=False,
    ):
        self.ensure_one()
        self._ensure_management_token_valid(token)

        valid_decisions = {
            "approve",
            "request_information",
            "reject",
            "cancel",
        }
        if decision not in valid_decisions:
            raise UserError(_("La decisión no es válida."))

        decision_name = (decision_name or "").strip()
        notes = (notes or "").strip()

        if not decision_name:
            raise UserError(
                _("Ingrese el nombre de quien toma la decisión.")
            )

        if decision in {
            "request_information",
            "reject",
            "cancel",
        } and not notes:
            raise UserError(
                _("Debe indicar el motivo de la decisión.")
            )

        now = fields.Datetime.now()
        values = {
            "management_date": now,
            "management_notes": notes,
            "management_decision_name": decision_name,
            "management_decision_ip": remote_ip or False,
            "management_token_used_at": now,
        }

        if decision == "approve":
            approved_values = self._prepare_management_approved_values()

            if not any(
                quantity > 0
                for quantity in approved_values.values()
            ):
                raise UserError(
                    _("Gerencia debe aprobar al menos una cantidad para un color marcado como Procede.")
                )

            values.update(approved_values)
            values.update(
                {
                    "management_decision": "approved",
                    "state": "confirmacion_ventas",
                }
            )
            message = _(
                "Gerencia aprobó la solicitud. "
                "Queda pendiente la confirmación de stock."
            )

        elif decision == "request_information":
            values.update(
                {
                    "management_decision": "information_requested",
                    "state": "devuelta",
                }
            )
            message = _(
                "Gerencia solicitó información adicional."
            )

        elif decision == "reject":
            values.update(
                {
                    "management_decision": "rejected",
                    "state": "rechazada_gerencia",
                }
            )
            message = _("Gerencia rechazó la solicitud.")

        else:
            values.update(
                {
                    "management_decision": "cancelled",
                    "state": "cancelada",
                }
            )
            message = _("Gerencia canceló la solicitud.")

        self.sudo().write(values)
        self.message_post(
            body=_(
                "%(message)s<br/>"
                "<b>Decidido por:</b> %(name)s<br/>"
                "<b>Observación:</b> %(notes)s"
            )
            % {
                "message": message,
                "name": decision_name,
                "notes": notes or _("Sin observaciones"),
            }
        )

        _logger.info(
            "[TONER] Decisión gerencia solicitud=%s decision=%s "
            "name=%s ip=%s",
            self.id,
            decision,
            decision_name,
            remote_ip,
        )

        self._notify_commercial_management_result()

        if decision == "approve":
            self.send_whatsapp_management_approved()
        elif decision == "reject":
            self.send_whatsapp_management_rejected()

        return True

    def action_rebuild_legacy_color_history(self):
        """Reconstruye pedidos antiguos usando únicamente entregas reales por color.

        Este método se mantiene para el botón administrativo de actualización.
        Los pedidos nuevos ya usan la lógica separada por color y no necesitan
        ejecutarlo.
        """
        Submission = self.env["toner.counter.submission"].sudo()
        records = Submission.search(
            [
                ("equipment_id", "!=", False),
                ("counter_bn", ">", 0),
                ("manual_base_bn", "=", False),
                ("manual_base_color", "=", False),
            ],
            order="submission_date asc, id asc",
        )

        processed = 0
        errors = 0

        for record in records:
            try:
                reference_date = (
                    record.submission_date
                    or record.create_date
                    or fields.Datetime.now()
                )

                service = record.with_context(
                    toner_history_before=fields.Datetime.to_string(reference_date),
                    toner_history_exclude=record.id,
                )

                history = {
                    color: service._get_color_history(
                        record.equipment_id,
                        color,
                    )
                    for color in record.COLOR_LABELS
                }

                record.with_context(
                    toner_analysis_write=True
                ).write(
                    {
                        "history_snapshot_json": json.dumps(
                            history,
                            ensure_ascii=False,
                            default=str,
                        )
                    }
                )

                requested = record._get_requested_toners_from_record()

                if not any(requested.values()):
                    processed += 1
                    continue

                # Para registros legados NO usamos previous_counter_bn/color
                # como base, porque podían provenir de la lógica general anterior.
                # Solo una entrega previa real del mismo color genera historial.
                # Solicitudes antiguas pueden pertenecer a una máquina color
                # pero no tener counter_color, porque fueron creadas antes de
                # que ese dato fuera obligatorio. No inventamos un contador.
                # Reconstruimos B/N cuando corresponda y dejamos los colores
                # sin contador histórico como no verificables, sin activar
                # falsamente consumo anticipado.
                missing_legacy_color_counter = (
                    record.equipment_id.tipo_maquina_id == "color"
                    and int(record.counter_color or 0) <= 0
                )

                if missing_legacy_color_counter:
                    color_results = []

                    if requested.get("black") and int(record.counter_bn or 0) > 0:
                        color_results.append(
                            record._analyze_color(
                                record.equipment_id,
                                "black",
                                {
                                    "bn": int(record.counter_bn or 0),
                                    "color": 0,
                                },
                                exclude_submission_id=record.id,
                                base_counters={"bn": 0, "color": 0},
                            )
                        )

                    for legacy_color in ("cyan", "magenta", "yellow"):
                        if not requested.get(legacy_color):
                            continue

                        history_item = history.get(legacy_color, {})
                        color_results.append({
                            **(history_item or {}),
                            "color": legacy_color,
                            "label": record.COLOR_LABELS[legacy_color],
                            "status": "no_history",
                            "can_create": True,
                            "requires_evidence": False,
                            "current_counter": 0,
                            "expected_yield": record._get_expected_yield(
                                record.equipment_id, legacy_color
                            ),
                            "consumed_copies": 0,
                            "consumption_percent": 0.0,
                            "days_since_last_delivery": 0,
                            "base_counter": int(
                                (history_item or {}).get("base_counter", 0) or 0
                            ),
                            "base_source": (
                                "history"
                                if (history_item or {}).get("history_available")
                                else "none"
                            ),
                            "manual_base": False,
                            "message": _(
                                "Solicitud histórica sin contador color válido para %(color)s; "
                                "no se calcula consumo anticipado."
                            ) % {
                                "color": record.COLOR_LABELS[legacy_color],
                            },
                        })

                    review_required = any(
                        item.get("requires_evidence")
                        for item in color_results
                    )
                    validation = {
                        "valid": True,
                        "can_create": True,
                        "reason": (
                            "review_required"
                            if review_required
                            else "legacy_rebuild"
                        ),
                        "review_required": review_required,
                        "requires_evidence": review_required,
                        "message": _(
                            "Historial antiguo reconstruido. El registro no tenía "
                            "contador color válido; no se inventó ningún valor."
                        ),
                        "colors": color_results,
                    }

                    _logger.warning(
                        "[TONER][REBUILD][LEGACY] solicitud=%s secuencia=%s "
                        "equipo=%s sin counter_color; colores=%s",
                        record.id,
                        record.secuencia,
                        record.equipment_id.id,
                        [
                            color
                            for color, selected in requested.items()
                            if selected
                        ],
                    )
                else:
                    validation = record.validate_web_toner_request(
                        equipment_id=record.equipment_id.id,
                        requested_toners=requested,
                        current_counters={
                            "bn": int(record.counter_bn or 0),
                            "color": int(record.counter_color or 0),
                        },
                        exclude_submission_id=record.id,
                        base_counters={
                            "bn": 0,
                            "color": 0,
                        },
                    )

                record._apply_validation_result(validation)

                by_color = {
                    item.get("color"): item
                    for item in validation.get("colors", [])
                    if item.get("color")
                }

                vals = {}

                # Compatibilidad visual con el campo general B/N.
                if requested.get("black"):
                    black = by_color.get("black", {})
                    vals["previous_counter_bn"] = (
                        int(black.get("base_counter", 0) or 0)
                        if black.get("history_available")
                        else 0
                    )

                # Compatibilidad visual con el campo general color.
                # Si C/M/Y tienen bases distintas, se deja 0 y el detalle
                # correcto se mantiene en cada tarjeta individual.
                color_bases = []
                has_requested_color = False

                for color in ("cyan", "magenta", "yellow"):
                    if not requested.get(color):
                        continue

                    has_requested_color = True
                    item = by_color.get(color, {})

                    if item.get("history_available"):
                        base = int(item.get("base_counter", 0) or 0)
                        if base > 0:
                            color_bases.append(base)

                if has_requested_color:
                    unique_bases = set(color_bases)
                    vals["previous_counter_color"] = (
                        next(iter(unique_bases))
                        if len(unique_bases) == 1
                        else 0
                    )

                if vals:
                    record.with_context(
                        toner_analysis_write=True,
                        toner_legacy_rebuild=True,
                    ).write(vals)

                processed += 1

                _logger.info(
                    "[TONER][REBUILD] OK solicitud=%s secuencia=%s "
                    "equipo=%s fecha=%s colores=%s requires_evidence=%s",
                    record.id,
                    record.secuencia,
                    record.equipment_id.id,
                    record.submission_date,
                    [
                        color
                        for color, selected in requested.items()
                        if selected
                    ],
                    record.requires_evidence,
                )

            except Exception as error:
                errors += 1
                _logger.exception(
                    "[TONER][REBUILD] ERROR solicitud=%s "
                    "secuencia=%s: %s",
                    record.id,
                    record.secuencia,
                    error,
                )

        _logger.info(
            "[TONER][REBUILD] FINALIZADO procesados=%s errores=%s",
            processed,
            errors,
        )

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Reconstrucción de historial de tóner"),
                "message": _(
                    "Proceso terminado. Solicitudes procesadas: %(processed)s. "
                    "Errores: %(errors)s."
                )
                % {
                    "processed": processed,
                    "errors": errors,
                },
                "type": "success" if not errors else "warning",
                "sticky": True,
            },
        }

    # -------------------------------------------------------------------------
    # Flujo interno
    # -------------------------------------------------------------------------

    def action_start_review(self):
        for record in self:
            if record.state not in ("recibida", "devuelta"):
                raise UserError(_("Solo se pueden evaluar solicitudes recibidas o devueltas."))

            validation = record._validate_record_for_workflow()
            record._apply_validation_result(validation)

            record.write(
                {
                    "analysis_result": record.analysis_result,
                    "analysis_summary": record.analysis_summary,
                    "analysis_json": record.analysis_json,
                    "requires_evidence": record.requires_evidence,
                    "duplicate_submission_id": record.duplicate_submission_id.id
                    if record.duplicate_submission_id
                    else False,
                    "last_delivery_date": record.last_delivery_date,
                    "days_since_last_delivery": record.days_since_last_delivery,
                    "expected_yield": record.expected_yield,
                    "consumed_copies": record.consumed_copies,
                    "consumption_percent": record.consumption_percent,
                    "previous_counter_bn": record.previous_counter_bn,
                    "previous_counter_color": record.previous_counter_color,
                    "cantidad_solicitada_black": record.cantidad_solicitada_black,
                    "cantidad_solicitada_cyan": record.cantidad_solicitada_cyan,
                    "cantidad_solicitada_magenta": record.cantidad_solicitada_magenta,
                    "cantidad_solicitada_yellow": record.cantidad_solicitada_yellow,
                    "cantidad_sugerida_black": record.cantidad_sugerida_black,
                    "cantidad_sugerida_cyan": record.cantidad_sugerida_cyan,
                    "cantidad_sugerida_magenta": record.cantidad_sugerida_magenta,
                    "cantidad_sugerida_yellow": record.cantidad_sugerida_yellow,
                    "state": "evaluacion",
                    "reviewer_id": self.env.user.id,
                    "review_date": fields.Datetime.now(),
                }
            )
            record.message_post(
                body=_("Evaluación iniciada por %s.") % self.env.user.name
            )

    def action_send_to_management(self):
        for record in self:
            if record.state != "evaluacion":
                raise UserError(_("La solicitud debe estar en evaluación."))

            # Cuando el análisis detecta consumo anticipado, la asesora debe
            # CLASIFICAR el motivo. Las fotografías son siempre opcionales.
            if record.requires_evidence:
                if not record.early_request_type:
                    raise UserError(
                        _(
                            "El consumo es anticipado. Seleccione el tipo de "
                            "excepción antes de enviarlo a gerencia."
                        )
                    )

                # Solo la opción "Otro" obliga a escribir una explicación.
                if (
                    record.early_request_type == "other"
                    and not (record.early_request_reason or "").strip()
                ):
                    raise UserError(
                        _(
                            "Ha seleccionado 'Otro'. Ingrese el detalle o "
                            "justificación antes de enviarlo a gerencia."
                        )
                    )

            # Comercial debe resolver cada color solicitado antes de que Gerencia vea la solicitud.
            record._validate_commercial_color_decisions()

            record.write({"state": "pendiente_gerencia"})

            if record.requires_evidence:
                reason_label = dict(
                    record._fields["early_request_type"].selection
                ).get(record.early_request_type, record.early_request_type or "")
                detail = (record.early_request_reason or "").strip()
                record.message_post(
                    body=_(
                        "Solicitud enviada a gerencia por %(user)s.<br/>"
                        "<b>Excepción por consumo anticipado:</b> %(reason)s"
                        "%(detail)s"
                    )
                    % {
                        "user": self.env.user.name,
                        "reason": reason_label,
                        "detail": (
                            "<br/><b>Detalle:</b> %s" % detail
                            if detail
                            else ""
                        ),
                    }
                )
            else:
                record.message_post(
                    body=_("Solicitud enviada a gerencia por %s.")
                    % self.env.user.name
                )

            record._notify_management()

    def action_management_approve(self):
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Solo los usuarios del grupo Administración / Ajustes pueden aprobar desde Odoo."))
        for record in self:
            if record.state != "pendiente_gerencia":
                raise UserError(
                    _("La solicitud no está pendiente de gerencia.")
                )

            approved_values = record._prepare_management_approved_values()

            if not any(
                quantity > 0
                for quantity in approved_values.values()
            ):
                raise UserError(
                    _("Gerencia debe aprobar al menos una cantidad.")
                )

            approved_values.update(
                {
                    "state": "confirmacion_ventas",
                    "management_decision": "approved",
                    "management_user_id": self.env.user.id,
                    "management_decision_name": self.env.user.name,
                    "management_date": fields.Datetime.now(),
                    "management_token_used_at": fields.Datetime.now(),
                }
            )
            record.write(approved_values)
            record.message_post(
                body=_(
                    "Solicitud aprobada por gerencia. "
                    "Queda pendiente la confirmación de stock."
                )
            )
            record._notify_commercial_management_result()
            record.send_whatsapp_management_approved()

    def action_management_reject(self):
        for record in self:
            if record.state != "pendiente_gerencia":
                raise UserError(
                    _("La solicitud no está pendiente de gerencia.")
                )
            if not record.management_notes:
                raise UserError(
                    _("Ingrese el motivo del rechazo.")
                )

            record.write(
                {
                    "state": "rechazada_gerencia",
                    "management_decision": "rejected",
                    "management_user_id": self.env.user.id,
                    "management_decision_name": self.env.user.name,
                    "management_date": fields.Datetime.now(),
                    "management_token_used_at": fields.Datetime.now(),
                }
            )
            record.message_post(
                body=_(
                    "Solicitud rechazada por gerencia: %s."
                )
                % self.env.user.name
            )
            record._notify_commercial_management_result()
            record.send_whatsapp_management_rejected()

    def action_return_for_correction(self):
        for record in self:
            if record.state != "pendiente_gerencia":
                raise UserError(
                    _("La solicitud no está pendiente de gerencia.")
                )
            if not record.management_notes:
                raise UserError(
                    _("Indique la información adicional requerida.")
                )

            record.write(
                {
                    "state": "devuelta",
                    "management_decision": "information_requested",
                    "management_user_id": self.env.user.id,
                    "management_decision_name": self.env.user.name,
                    "management_date": fields.Datetime.now(),
                    "management_token_used_at": fields.Datetime.now(),
                }
            )
            record.message_post(
                body=_("Gerencia solicitó información adicional.")
            )
            record._notify_commercial_management_result()

    def action_send_to_sales_confirmation(self):
        """Compatibilidad con solicitudes antiguas aprobadas."""
        for record in self:
            if record.state != "aprobada_gerencia":
                raise UserError(
                    _("La solicitud debe estar aprobada por gerencia.")
                )
            record.write({"state": "confirmacion_ventas"})
            record.message_post(
                body=_("Solicitud pendiente de confirmación de stock.")
            )

    def action_sales_confirm(self):
        for record in self:
            if record.state != "confirmacion_ventas":
                raise UserError(
                    _("La solicitud no está pendiente de confirmación de stock.")
                )

            if not any(
                getattr(
                    record,
                    record._approved_quantity_field(color),
                ) > 0
                for color in self.COLOR_LABELS
            ):
                raise UserError(
                    _("No existen cantidades aprobadas para confirmar.")
                )

            record.write(
                {
                    "state": "lista_despacho",
                    "stock_confirmed_by_id": self.env.user.id,
                    "stock_confirmation_date": fields.Datetime.now(),
                    "sales_user_id": self.env.user.id,
                    "sales_confirmation_date": fields.Datetime.now(),
                }
            )
            record.message_post(
                body=_(
                    "Stock confirmado por %s. "
                    "La solicitud está lista para despacho."
                )
                % self.env.user.name
            )
            record._notify_ready_for_dispatch()
            record.send_whatsapp_ready_for_dispatch()

    def action_create_dispatch(self):
        self.ensure_one()
        if self.state != "lista_despacho":
            raise UserError(_("La solicitud debe estar lista para despacho."))
        if self.delivery_scheduled_id:
            return self.action_view_delivery()

        # Segunda barrera de seguridad: solo llegan al despacho colores
        # solicitados, marcados como "Procede" y con cantidad final > 0.
        dispatch_qty = {}
        for color in self.COLOR_LABELS:
            requested = bool(
                getattr(self, self._color_boolean_field(color), False)
                or int(getattr(self, self._requested_quantity_field(color), 0) or 0) > 0
            )
            decision = (
                getattr(self, self._commercial_decision_field(color), False)
                or "pending"
            )
            approved = max(
                int(getattr(self, self._approved_quantity_field(color), 0) or 0),
                0,
            )
            dispatch_qty[color] = (
                approved if requested and decision == "procede" else 0
            )

        if not any(dispatch_qty.values()):
            raise UserError(
                _("No existen cantidades válidas aprobadas para crear el despacho.")
            )

        delivery_values = {
            "equipment_id": self.equipment_id.id,
            "submission_id": self.id,
            "delivery_date_planned": fields.Date.today() + timedelta(days=1),
            "toner_black_qty": dispatch_qty["black"],
            "toner_cyan_qty": dispatch_qty["cyan"],
            "toner_magenta_qty": dispatch_qty["magenta"],
            "toner_yellow_qty": dispatch_qty["yellow"],
            "calculation_basis": "reporte_cliente",
            "priority": "alta" if self.requires_evidence else "normal",
            "notes": _(
                "Generado desde la solicitud %(sequence)s.\n%(notes)s"
            )
            % {
                "sequence": self.secuencia,
                "notes": self.sales_notes or "",
            },
        }

        brand_lines = []
        for color, label in self.COLOR_LABELS.items():
            if dispatch_qty[color] > 0:
                brand = getattr(self, "toner_brand_%s_id" % color)
                brand_lines.append(
                    "%s: %s"
                    % (label, brand.name or _("Sin marca indicada"))
                )

        if brand_lines:
            delivery_values["notes"] += (
                "\n"
                + _("Marcas de tóner a enviar:")
                + "\n"
                + "\n".join(brand_lines)
            )

        delivery = self.env["toner.delivery.schedule"].sudo().create(
            delivery_values
        )
        self.write(
            {
                "delivery_scheduled_id": delivery.id,
                "state": "en_despacho",
            }
        )
        self.message_post(
            body=_("Proceso de despacho creado: %s.") % delivery.display_name
        )
        return self.action_view_delivery()

    def action_confirm_stock_and_prepare(self):
        """Un solo paso visible: confirma stock, crea el despacho y lo deja preparando.

        Reutiliza los métodos existentes para conservar chatter, correos y WhatsApp.
        """
        self.ensure_one()

        if self.state == "confirmacion_ventas":
            self.action_sales_confirm()

        if self.state == "lista_despacho":
            self.action_create_dispatch()

        delivery = self.delivery_scheduled_id
        if not delivery:
            raise UserError(_("No se pudo crear el despacho."))

        if delivery.state == "programado":
            delivery.action_confirm()
        if delivery.state == "confirmado":
            delivery.action_prepare()

        self.message_post(body=_("Stock confirmado y despacho enviado a preparación."))
        return {"type": "ir.actions.client", "tag": "reload"}

    def action_prepare_dispatch(self):
        self.ensure_one()
        delivery = self.delivery_scheduled_id
        if not delivery:
            raise UserError(_("Primero debe existir un despacho."))
        if delivery.state == "programado":
            delivery.action_confirm()
        if delivery.state == "confirmado":
            delivery.action_prepare()
        return {"type": "ir.actions.client", "tag": "reload"}

    def action_send_dispatch(self):
        self.ensure_one()
        delivery = self.delivery_scheduled_id
        if not delivery:
            raise UserError(_("Primero debe existir un despacho."))
        if delivery.state != "preparando":
            raise UserError(_("El despacho debe estar en preparación antes de enviarlo."))
        # action_send conserva la notificación WhatsApp existente al cliente.
        delivery.action_send()
        return {"type": "ir.actions.client", "tag": "reload"}

    def action_register_delivery(self):
        """Abre la confirmación existente o crea la confirmación mediante la lógica actual."""
        self.ensure_one()
        delivery = self.delivery_scheduled_id
        if not delivery:
            raise UserError(_("Primero debe existir un despacho."))

        if delivery.confirmation_id:
            return delivery.action_view_confirmation()

        if delivery.state not in ("enviado", "preparando"):
            raise UserError(_("El despacho debe estar en preparación o enviado."))

        return delivery.action_deliver()

    def action_mark_delivered(self):
        for record in self:
            if (
                not record.delivery_scheduled_id
                or record.delivery_scheduled_id.state != "entregado"
            ):
                raise UserError(
                    _("Primero debe confirmarse la entrega en el proceso de despacho.")
                )
            record.write({"state": "entregada"})
            record._update_equipment_counters()
            record.message_post(body=_("Solicitud cerrada como entregada."))

    def action_cancel(self):
        for record in self:
            if record.state == "entregada":
                raise UserError(_("No se puede cancelar una solicitud entregada."))
            record.write({"state": "cancelada"})
            record.message_post(
                body=_("Solicitud cancelada por %s.") % self.env.user.name
            )

    def action_view_delivery(self):
        self.ensure_one()
        if not self.delivery_scheduled_id:
            raise UserError(_("No existe un despacho relacionado."))
        return {
            "name": _("Entrega de tóner"),
            "type": "ir.actions.act_window",
            "res_model": "toner.delivery.schedule",
            "view_mode": "form",
            "res_id": self.delivery_scheduled_id.id,
            "target": "current",
        }

    def _update_equipment_counters(self):
        """Actualiza el equipo sin retroceder contadores ni rejuvenecer lecturas.

        El contador de la solicitud corresponde a ``submission_date``. Si entre
        la solicitud y la entrega el equipo ya recibió una lectura mayor, esa
        lectura más reciente se conserva y el cierre de la entrega no la pisa.
        """
        for record in self:
            equipment = record.equipment_id
            request_bn = int(record.counter_bn or 0)
            request_color = int(record.counter_color or 0)

            if request_bn <= 0:
                raise ValidationError(_("El contador B/N debe ser mayor que cero."))
            if equipment.tipo_maquina_id == "color" and request_color <= 0:
                raise ValidationError(_("El contador color debe ser mayor que cero."))

            stored_bn = int(equipment.contador_bn or 0)
            stored_color = int(equipment.contador_color or 0)
            request_date = fields.Datetime.to_datetime(
                record.submission_date or fields.Datetime.now()
            )
            stored_date = fields.Datetime.to_datetime(
                equipment.fecha_ultima_actualizacion
            ) if equipment.fecha_ultima_actualizacion else False

            vals = {}
            counter_updated = False

            if request_bn >= stored_bn:
                vals["contador_bn"] = request_bn
                counter_updated = request_bn > stored_bn

            if equipment.tipo_maquina_id == "color" and request_color >= stored_color:
                vals["contador_color"] = request_color
                counter_updated = counter_updated or request_color > stored_color

            # La fecha solo avanza hasta la fecha real de la lectura de la
            # solicitud; nunca hasta la fecha posterior de entrega.
            if not stored_date or request_date > stored_date:
                vals["fecha_ultima_actualizacion"] = request_date

            if vals:
                equipment.write(vals)

            _logger.info(
                "[TONER] Cierre solicitud=%s equipo=%s request_bn=%s "
                "stored_bn=%s request_color=%s stored_color=%s "
                "fecha_solicitud=%s contador_actualizado=%s vals=%s",
                record.secuencia,
                equipment.id,
                request_bn,
                stored_bn,
                request_color if equipment.tipo_maquina_id == "color" else 0,
                stored_color if equipment.tipo_maquina_id == "color" else 0,
                request_date,
                counter_updated,
                vals,
            )

    # -------------------------------------------------------------------------
    # Notificaciones
    # -------------------------------------------------------------------------

    def _notify_management_legacy(self):
        for record in self:
            record._notify_management()

    def _send_internal_email(self, subject, title):
        """Método conservado por compatibilidad; los correos usan mail.template XML."""
        self.ensure_one()
        _logger.warning(
            "[TONER] _send_internal_email obsoleto solicitud=%s subject=%s title=%s",
            self.id,
            subject,
            title,
        )
        return False

    def get_customer_tracking_url(self):
        """URL preparada para el controlador público de seguimiento.

        Debe habilitarse solo después de añadir la ruta al controlador
        existente. Nunca se utiliza el token de decisión de gerencia.
        """
        self.ensure_one()
        token = self.tracking_access_token
        if not token:
            token = secrets.token_urlsafe(32)
            self.with_context(toner_analysis_write=True).write({
                "tracking_access_token": token,
            })
        base_url = self.env["ir.config_parameter"].sudo().get_param("web.base.url", "")
        return "%s/toner/seguimiento/%s" % (base_url.rstrip("/"), token)

    def send_whatsapp_received(self):
        for record in self:
            tracking_enabled = (self.env["ir.config_parameter"].sudo().get_param(
                "sat.toner_tracking_enabled", "False") or "False").lower() in ("1", "true", "yes")
            if tracking_enabled:
                if record.tracking_message_sent_at:
                    continue
                # Cliente contractual del equipo y contacto que presentó el pedido.
                # No confundir la empresa remitente con la empresa solicitante.
                customer_name = (record.partner_id.name or "").strip() if record.partner_id else ""
                requester_name = (record.client_name or "").strip()
                if not customer_name:
                    customer_name = "Cliente"
                if not requester_name:
                    requester_name = customer_name

                color_quantities = (
                    ("black", "Negro", "⚫"),
                    ("cyan", "Cian", "🔵"),
                    ("magenta", "Magenta", "🟣"),
                    ("yellow", "Amarillo", "🟡"),
                )
                toner_lines = []
                for color_key, color_label, color_icon in color_quantities:
                    quantity = max(0, int(getattr(
                        record, "cantidad_solicitada_%s" % color_key, 0
                    ) or 0))
                    if quantity:
                        toner_lines.append("%s %s: %s" % (color_icon, color_label, quantity))
                toner_detail = "\n".join(toner_lines) if toner_lines else "Por confirmar"
                model_name = (
                    record.equipment_id.name.name
                    if record.equipment_id and record.equipment_id.name
                    else "Sin modelo"
                )
                serial = record.equipment_id.serie if record.equipment_id else ""
                message = (
                    "📦 *SOLICITUD DE TÓNER REGISTRADA*\n\n"
                    "Estimado/a *%(requester)s*,\n"
                    "Hemos recibido su solicitud para *%(customer)s*.\n\n"
                    "📋 *Solicitud:* %(sequence)s\n"
                    "🖨️ *Equipo:* %(model)s\n"
                    "🔢 *Serie:* %(serial)s\n\n"
                    "*Tóner solicitado:*\n%(toners)s\n\n"
                    "🔗 *Consulte el estado de su pedido aquí:*\n%(url)s\n\n"
                    "Este enlace le permitirá revisar el avance sin solicitar "
                    "actualizaciones por WhatsApp.\n\n"
                    
                ) % {
                    "requester": requester_name,
                    "customer": customer_name,
                    "sequence": record.secuencia or "",
                    "model": model_name,
                    "serial": serial or "Sin serie",
                    "toners": toner_detail,
                    "url": record.get_customer_tracking_url(),
                }
                if record.send_whatsapp_message(record.client_phone or record.client_phone_clean, message):
                    record.with_context(toner_analysis_write=True).write({
                        "tracking_message_sent_at": fields.Datetime.now(),
                    })
                continue
            message = (
                "*🏢 Soporte*\n\n"
                "✅ *Solicitud de tóner recibida*\n\n"
                "Estimado/a %s,\n\n"
                "Registramos su solicitud con el número *%s*.\n"
                "Será evaluada por el área responsable. "
                "Este mensaje no autoriza todavía el despacho.\n\n"
                "🖨️ *Equipo:* %s\n"
                "🔢 *Serie:* %s\n"
            ) % (
                record.client_name,
                record.secuencia,
                record.equipment_id.name.name
                if record.equipment_id.name
                else "Sin modelo",
                record.equipment_id.serie or "Sin serie",
            )
            record.send_whatsapp_message(record.client_phone or record.client_phone_clean, message)

    def send_whatsapp_management_approved(self):
        for record in self:
            tracking_enabled = (self.env["ir.config_parameter"].sudo().get_param(
                "sat.toner_tracking_enabled", "False") or "False").lower() in ("1", "true", "yes")
            if tracking_enabled:
                continue
            message = (
                "*🏢 Soporte*\n\n"
                "✅ *Solicitud aprobada por gerencia*\n\n"
                "Su solicitud *%s* fue aprobada y regresó al área comercial "
                "para coordinar el despacho.\n"
            ) % record.secuencia
            record.send_whatsapp_message(record.client_phone or record.client_phone_clean, message)

    def send_whatsapp_management_rejected(self):
        for record in self:
            tracking_enabled = (self.env["ir.config_parameter"].sudo().get_param(
                "sat.toner_tracking_enabled", "False") or "False").lower() in ("1", "true", "yes")
            if tracking_enabled:
                continue
            message = (
                "*🏢 Soporte*\n\n"
                "❌ *Solicitud no aprobada*\n\n"
                "La solicitud *%s* no fue aprobada.\n"
                "Motivo: %s\n"
            ) % (
                record.secuencia,
                record.management_notes or "No especificado",
            )
            record.send_whatsapp_message(record.client_phone or record.client_phone_clean, message)

    def send_whatsapp_ready_for_dispatch(self):
        for record in self:
            tracking_enabled = (self.env["ir.config_parameter"].sudo().get_param(
                "sat.toner_tracking_enabled", "False") or "False").lower() in ("1", "true", "yes")
            if tracking_enabled:
                continue
            message = (
                "*🏢 Soporte*\n\n"
                "📦 *Pedido confirmado para preparación*\n\n"
                "La solicitud *%s* tiene stock confirmado y pasará al proceso de despacho.\n"
            ) % record.secuencia
            record.send_whatsapp_message(record.client_phone or record.client_phone_clean, message)

    def send_whatsapp_message(self, phone, message):
        """Reutiliza el transporte OpenWA de SAT y conserva el resultado booleano."""
        self.ensure_one()
        if not phone:
            _logger.warning(
                "[TONER] Sin teléfono para WhatsApp solicitud=%s", self.id
            )
            return False

        try:
            # El método central de ticket.alquiler no requiere un ticket:
            # usa los parámetros del sistema para resolver y enviar a un JID.
            # No crear tickets ficticios ni duplicar credenciales o endpoints.
            result = self.env["ticket.alquiler"].send_whatsapp_message(phone, message)
            if isinstance(result, dict) and result.get("success"):
                _logger.info(
                    "[TONER] WhatsApp aceptado por OpenWA solicitud=%s", self.id
                )
                return True

            result = result if isinstance(result, dict) else {}
            _logger.warning(
                "[TONER] WhatsApp no confirmado solicitud=%s HTTP=%s resultado_incierto=%s",
                self.id,
                result.get("status_code"),
                bool(result.get("outcome_unknown")),
            )
            # No marcar tracking_message_sent_at ni reintentar a ciegas.
            return False
        except Exception:
            # Mantener el comportamiento original: un error de WhatsApp
            # no impide que continúe el flujo de la solicitud de tóner.
            _logger.error(
                "[TONER] Error inesperado al enviar por OpenWA solicitud=%s", self.id
            )
            return False


    # -------------------------------------------------------------------------
    # Resumen diario de solicitudes de tóner pendientes
    # -------------------------------------------------------------------------

    @api.model
    def _daily_pending_summary_states(self):
        """Estados que deben aparecer en el resumen diario.

        Se excluyen expresamente los estados finales o sin acción pendiente:
        entregada, cancelada y rechazada_gerencia.
        """
        return [
            "recibida",
            "evaluacion",
            "devuelta",
            "pendiente_gerencia",
            "aprobada_gerencia",
            "confirmacion_ventas",
            "lista_despacho",
            "en_despacho",
        ]

    @api.model
    def _daily_pending_summary_section_config(self):
        """Configuración visual del correo, sin modificar el flujo del pedido."""
        return [
            {
                "state": "recibida",
                "title": "Solicitudes recibidas",
                "icon": "📥",
                "color": "#2563eb",
                "background": "#eff6ff",
                "button": "Revisar solicitud",
            },
            {
                "state": "evaluacion",
                "title": "En evaluación",
                "icon": "🔎",
                "color": "#ea580c",
                "background": "#fff7ed",
                "button": "Continuar evaluación",
            },
            {
                "state": "devuelta",
                "title": "Devueltas para corrección",
                "icon": "↩️",
                "color": "#c2410c",
                "background": "#fff7ed",
                "button": "Completar información",
            },
            {
                "state": "pendiente_gerencia",
                "title": "Pendientes de gerencia",
                "icon": "👥",
                "color": "#dc2626",
                "background": "#fef2f2",
                "button": "Ver solicitud",
            },
            {
                "state": "aprobada_gerencia",
                "title": "Aprobadas por gerencia",
                "icon": "✅",
                "color": "#16a34a",
                "background": "#f0fdf4",
                "button": "Continuar proceso",
            },
            {
                "state": "confirmacion_ventas",
                "title": "Pendientes de confirmación de stock",
                "icon": "📦",
                "color": "#ca8a04",
                "background": "#fefce8",
                "button": "Confirmar stock",
            },
            {
                "state": "lista_despacho",
                "title": "Listas para despacho",
                "icon": "🧾",
                "color": "#0891b2",
                "background": "#ecfeff",
                "button": "Crear despacho",
            },
            {
                "state": "en_despacho",
                "title": "En despacho",
                "icon": "🚚",
                "color": "#059669",
                "background": "#ecfdf5",
                "button": "Ver despacho",
            },
        ]

    def _daily_summary_requested_toners(self):
        """Texto compacto de los tóners solicitados y sus cantidades."""
        self.ensure_one()
        parts = []
        for color, label in self.COLOR_LABELS.items():
            qty = int(getattr(self, self._requested_quantity_field(color), 0) or 0)
            selected = bool(
                getattr(self, self._color_boolean_field(color), False)
                or qty > 0
            )
            if not selected:
                continue
            parts.append("%s x%s" % (label, max(qty, 1)))
        return ", ".join(parts) or "Sin detalle"

    @api.model
    def _daily_summary_panel_url(self):
        """URL del listado general de solicitudes de tóner."""
        base_url = (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("web.base.url", "")
            .rstrip("/")
        )
        if not base_url:
            return ""

        action = self.env.ref(
            "sat.action_toner_counter_submission",
            raise_if_not_found=False,
        )
        if action:
            return "%s/odoo/action-%s" % (base_url, action.id)
        return "%s/odoo" % base_url

    @api.model
    def _prepare_daily_pending_summary_data(self, records):
        """Prepara únicamente datos de lectura para el correo diario."""
        today = fields.Date.context_today(self)
        sections = []
        warning_count = 0

        for config in self._daily_pending_summary_section_config():
            section_records = records.filtered(
                lambda record, state=config["state"]: record.state == state
            )
            if not section_records:
                continue

            items = []
            for record in section_records.sorted(
                key=lambda rec: (rec.submission_date or fields.Datetime.now(), rec.id)
            ):
                request_dt = fields.Datetime.to_datetime(record.submission_date)
                if request_dt:
                    local_dt = fields.Datetime.context_timestamp(record, request_dt)
                    request_date = local_dt.date()
                    request_date_text = request_date.strftime("%d/%m/%Y")
                    days_pending = max((today - request_date).days, 0)
                else:
                    request_date_text = "Sin fecha"
                    days_pending = 0

                if days_pending > 5:
                    age_background = "#fee2e2"
                    age_color = "#b91c1c"
                    warning_count += 1
                elif days_pending >= 3:
                    age_background = "#ffedd5"
                    age_color = "#c2410c"
                else:
                    age_background = "#dbeafe"
                    age_color = "#1d4ed8"

                equipment = record.equipment_id
                model_name = (
                    equipment.name.name
                    if equipment and equipment.name
                    else "Sin modelo"
                )
                serie = equipment.serie if equipment else ""

                items.append(
                    {
                        "sequence": record.secuencia or ("#%s" % record.id),
                        "client": record.partner_id.name if record.partner_id else "Sin cliente",
                        "equipment": model_name,
                        "serie": serie or "Sin serie",
                        "toners": record._daily_summary_requested_toners(),
                        "date": request_date_text,
                        "days": days_pending,
                        "days_label": "%s día%s" % (
                            days_pending,
                            "" if days_pending == 1 else "s",
                        ),
                        "age_background": age_background,
                        "age_color": age_color,
                        "url": record.get_backend_record_url(),
                        "button": config["button"],
                    }
                )

            section = dict(config)
            section.update(
                {
                    "count": len(items),
                    "items": items,
                }
            )
            sections.append(section)

        counts = {
            "total": len(records),
            "evaluation": len(
                records.filtered(lambda rec: rec.state in ("recibida", "evaluacion", "devuelta"))
            ),
            "management": len(
                records.filtered(lambda rec: rec.state in ("pendiente_gerencia", "aprobada_gerencia"))
            ),
            "stock": len(
                records.filtered(lambda rec: rec.state in ("confirmacion_ventas", "lista_despacho"))
            ),
            "dispatch": len(records.filtered(lambda rec: rec.state == "en_despacho")),
        }

        return {
            "summary_date": today.strftime("%d/%m/%Y"),
            "sections": sections,
            "counts": counts,
            "warning_count": warning_count,
            "panel_url": self._daily_summary_panel_url(),
        }

    @api.model
    def cron_send_daily_pending_summary(self):
        """
        Envía un único correo diario con todas las solicitudes de tóner pendientes.

        Reglas:
        - El ir.cron se programa diariamente a las 09:00 a. m. hora Perú.
        - Solo envía si el día está configurado como laboral.
        - Respeta whatsapp.business.hours.
        - Respeta feriados y cierres manuales de whatsapp.calendar.event.
        - Si no existen solicitudes pendientes, no envía correo.
        - No modifica pedidos.
        - No cambia estados.
        - No confirma stock.
        - No crea despachos.
        - No modifica contadores.
        """

        today = fields.Date.context_today(self)

        _logger.info(
            "[TONER][DAILY SUMMARY] Iniciando evaluación del resumen diario | fecha=%s",
            today,
        )

        # ==========================================================
        # 1. VALIDAR DÍA LABORAL
        # ==========================================================
        #
        # Python:
        # 0 = lunes
        # 1 = martes
        # ...
        # 5 = sábado
        # 6 = domingo
        #
        # Coincide con whatsapp.business.hours.day_of_week.
        # ==========================================================
        weekday = str(today.weekday())

        BusinessHours = self.env["whatsapp.business.hours"].sudo()

        business_hours = BusinessHours.search(
            [
                ("day_of_week", "=", weekday),
                ("active", "=", True),
            ],
            limit=1,
        )

        if not business_hours:
            _logger.warning(
                "[TONER][DAILY SUMMARY] No existe configuración de horario "
                "para fecha=%s weekday=%s. No se envía resumen.",
                today,
                weekday,
            )
            return True

        if not business_hours.is_workday:
            _logger.info(
                "[TONER][DAILY SUMMARY] Día no laboral según "
                "whatsapp.business.hours | fecha=%s weekday=%s",
                today,
                weekday,
            )
            return True

        # ==========================================================
        # 2. VALIDAR FERIADOS Y CIERRES MANUALES
        # ==========================================================
        CalendarEvent = self.env["whatsapp.calendar.event"].sudo()

        if CalendarEvent.is_closed_date(today):
            closing_event = CalendarEvent.search(
                [
                    ("event_date", "=", today),
                    ("active", "=", True),
                    ("is_closed", "=", True),
                    (
                        "event_type",
                        "in",
                        [
                            "holiday",
                            "manual_closed",
                        ],
                    ),
                ],
                limit=1,
            )

            _logger.info(
                "[TONER][DAILY SUMMARY] Fecha cerrada por calendario | "
                "fecha=%s evento=%s tipo=%s. No se envía resumen.",
                today,
                closing_event.name if closing_event else "Sin detalle",
                closing_event.event_type if closing_event else "Sin detalle",
            )

            return True

        # ==========================================================
        # 3. BUSCAR SOLICITUDES PENDIENTES
        # ==========================================================
        #
        # Se conserva la función existente para determinar qué
        # estados participan en el resumen.
        #
        # Esto deja fuera:
        # - entregada
        # - cancelada
        # - rechazada_gerencia
        # ==========================================================
        pending = self.sudo().search(
            [
                (
                    "state",
                    "in",
                    self._daily_pending_summary_states(),
                )
            ],
            order="submission_date asc, id asc",
        )

        if not pending:
            _logger.info(
                "[TONER][DAILY SUMMARY] No existen solicitudes pendientes | "
                "fecha=%s. No se envía correo.",
                today,
            )
            return True

        # ==========================================================
        # 4. OBTENER PLANTILLA
        # ==========================================================
        template = self.env.ref(
            "sat.mail_template_toner_daily_pending_summary",
            raise_if_not_found=False,
        )

        if not template:
            _logger.error(
                "[TONER][DAILY SUMMARY] No se encontró la plantilla "
                "sat.mail_template_toner_daily_pending_summary"
            )
            return False

        # ==========================================================
        # 5. PREPARAR RESUMEN
        # ==========================================================
        #
        # Se utiliza el primer pedido únicamente como registro
        # ancla para mail.template.
        #
        # NO se modifica ese pedido.
        # ==========================================================
        anchor = pending[0]

        summary = self._prepare_daily_pending_summary_data(
            pending
        )

        # ==========================================================
        # 6. DESTINATARIOS
        # ==========================================================
        #
        # Reutiliza la configuración existente:
        #
        # sat.toner_commercial_emails
        #
        # No se escriben correos nuevos directamente aquí.
        # ==========================================================
        recipients = (
            anchor.get_commercial_emails()
            or ""
        ).strip()

        if not recipients:
            _logger.warning(
                "[TONER][DAILY SUMMARY] No hay destinatarios configurados "
                "en sat.toner_commercial_emails"
            )
            return False

        # ==========================================================
        # 7. CONTEXTO PARA LA PLANTILLA
        # ==========================================================
        ctx = dict(
            self.env.context,

            summary_date=summary["summary_date"],

            summary_sections=summary["sections"],

            summary_counts=summary["counts"],

            summary_warning_count=summary[
                "warning_count"
            ],

            summary_panel_url=summary[
                "panel_url"
            ],
        )

        # ==========================================================
        # 8. ENVIAR CORREO
        # ==========================================================
        try:
            mail_id = (
                template
                .sudo()
                .with_context(ctx)
                .send_mail(
                    anchor.id,
                    force_send=True,
                    raise_exception=True,
                    email_values={
                        "email_to": recipients,
                        "email_from": (
                            "soporte@andescopiers.com.pe"
                        ),
                    },
                )
            )

            _logger.info(
                "[TONER][DAILY SUMMARY] Resumen enviado correctamente | "
                "fecha=%s pendientes=%s destinatarios=%s mail_id=%s",
                today,
                len(pending),
                recipients,
                mail_id,
            )

            return True

        except Exception as error:
            _logger.exception(
                "[TONER][DAILY SUMMARY] Error enviando resumen diario | "
                "fecha=%s error=%s",
                today,
                str(error),
            )

            return False



class TonerBrand(models.Model):
    _name = "toner.brand"
    _description = "Marca de tóner"
    _order = "name, id"

    name = fields.Char(string="Marca", required=True, index=True)
    active = fields.Boolean(string="Activo", default=True)

    
    _name_unique = models.Constraint(
        'UNIQUE(name)',
        'Esta marca de tóner ya existe.',
    )
