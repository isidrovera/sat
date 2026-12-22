# -*- coding: utf-8 -*-
from odoo import models, fields, api
import logging

_logger = logging.getLogger(__name__)


class ReparacionComponenteEvaluacion(models.Model):
    _name = 'reparacion.componente.evaluacion'
    _description = 'Evaluación de Componentes en Reparación'
    _order = 'reparacion_id, componente_tipo_id, color_id, id'

    reparacion_id = fields.Many2one(
        'reparaciones.reparaciones',
        ondelete='cascade',
        index=True,
        string='Reparación',
        required=True,
    )
    componente_tipo_id = fields.Many2one(
        'componente.tipo',
        ondelete='restrict',
        index=True,
        string='Tipo de Componente',
        required=True,
    )
    color_id = fields.Many2one(
        'color.tipo',
        ondelete='restrict',
        string='Color',
    )
    estado_id = fields.Many2one(
        'componente.estado',
        ondelete='restrict',
        string='Estado',
        required=False,
        help="Estado del componente. Debe ser completado por el técnico.",
    )
    subpartes_ids = fields.Many2many(
        'componente.subparte',
        'rep_comp_eval_subparte_rel',
        'eval_id', 'subparte_id',
        string='Subpartes Específicas',
        domain="[('tipo_id', '=', componente_tipo_id)]",
        help="Subpartes específicas de este componente que fueron intervenidos",
    )
    observaciones = fields.Text(string='Observaciones')

    _reparacion_componente_color_unique = models.Constraint(
        'UNIQUE(reparacion_id, componente_tipo_id, color_id)',
        'Ya existe una evaluación de este componente y color para esta reparación.',
    )

    @api.model_create_multi
    def create(self, vals_list):
        # Odoo entrega una lista de diccionarios, incluso para una sola evaluación.
        records = super().create(vals_list)
        _logger.debug(
            "Evaluaciones de componentes creadas: %s | reparaciones: %s",
            records.ids, records.mapped('reparacion_id').ids,
        )
        return records

    def write(self, vals):
        result = super().write(vals)
        _logger.debug(
            "Evaluaciones de componentes actualizadas: %s | campos: %s",
            self.ids, list(vals),
        )
        return result
