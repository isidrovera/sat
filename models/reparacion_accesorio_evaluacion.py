# -*- coding: utf-8 -*-
from odoo import models, fields, api
import logging

_logger = logging.getLogger(__name__)


class ReparacionAccesorioEvaluacion(models.Model):
    _name = 'reparacion.accesorio.evaluacion'
    _description = 'Evaluación de Accesorios en Reparación'
    _order = 'reparacion_id, tipo_id'

    reparacion_id = fields.Many2one(
        'reparaciones.reparaciones',
        string='Reparación',
        required=True,
        ondelete='cascade',
        index=True,
    )
    tipo_id = fields.Many2one(
        'accesorio.tipo',
        string='Tipo de Accesorio',
        required=True,
        ondelete='restrict',
    )
    estado_id = fields.Many2one(
        'accesorio.estado',
        string='Estado',
        required=False,
        ondelete='restrict',
        help="Estado del accesorio. Debe ser completado por el técnico.",
    )
    subparte_ids = fields.Many2many(
        'accesorio.subparte',
        'rep_acc_eval_subparte_rel',
        'eval_id', 'subparte_id',
        string='Subpartes Específicas',
        domain="[('tipo_id', '=', tipo_id)]",
        help="Subpartes específicas de este accesorio que fueron intervenidas",
    )
    observaciones = fields.Text('Observaciones')

    _reparacion_tipo_unique = models.Constraint(
        'UNIQUE(reparacion_id, tipo_id)',
        'Ya existe una evaluación de este accesorio para esta reparación.',
    )

    @api.model_create_multi
    def create(self, vals_list):
        # Odoo entrega una lista de diccionarios, incluso para una sola evaluación.
        records = super().create(vals_list)
        _logger.debug(
            "Evaluaciones de accesorios creadas: %s | reparaciones: %s",
            records.ids, records.mapped('reparacion_id').ids,
        )
        return records

    def write(self, vals):
        result = super().write(vals)
        _logger.debug(
            "Evaluaciones de accesorios actualizadas: %s | campos: %s",
            self.ids, list(vals),
        )
        return result
