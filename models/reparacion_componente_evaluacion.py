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
        reparaciones = records.mapped('reparacion_id')

        # Solo la marca técnica se escribe con sudo: la creación de la
        # evaluación ya fue autorizada por las reglas normales de Odoo.
        pendientes = reparaciones.sudo().filtered(
            lambda rep: rep.informe_generado
            and not rep.informe_desactualizado
            and rep.estado_id not in ('finalizado', 'entregada')
        )
        if pendientes:
            pendientes.write({'informe_desactualizado': True})

        _logger.debug(
            "Evaluaciones de componentes creadas: %s | reparaciones: %s",
            records.ids, reparaciones.ids,
        )
        return records

    def write(self, vals):
        campos_informe = {
            'reparacion_id', 'componente_tipo_id', 'color_id',
            'estado_id', 'subpartes_ids', 'observaciones',
        }

        # Capturar valores reales antes de guardar. Comparar las subpartes
        # como conjunto evita invalidar por el mero reenvío de comandos M2M.
        anteriores = {}
        if campos_informe.intersection(vals):
            for evaluacion in self:
                anteriores[evaluacion.id] = (
                    evaluacion.reparacion_id.id,
                    evaluacion.componente_tipo_id.id,
                    evaluacion.color_id.id,
                    evaluacion.estado_id.id,
                    tuple(sorted(evaluacion.subpartes_ids.ids)),
                    evaluacion.observaciones or '',
                )

        result = super().write(vals)

        reparacion_ids = set()
        if anteriores:
            for evaluacion in self:
                previo = anteriores[evaluacion.id]
                actual = (
                    evaluacion.reparacion_id.id,
                    evaluacion.componente_tipo_id.id,
                    evaluacion.color_id.id,
                    evaluacion.estado_id.id,
                    tuple(sorted(evaluacion.subpartes_ids.ids)),
                    evaluacion.observaciones or '',
                )
                if previo != actual:
                    # Si se reasigna la evaluación, ambos informes pueden
                    # quedar desactualizados: el anterior y el nuevo.
                    reparacion_ids.update(
                        rep_id for rep_id in (previo[0], actual[0]) if rep_id
                    )

        if reparacion_ids:
            pendientes = self.env['reparaciones.reparaciones'].sudo().browse(
                sorted(reparacion_ids)
            ).exists().filtered(
                lambda rep: rep.informe_generado
                and not rep.informe_desactualizado
                and rep.estado_id not in ('finalizado', 'entregada')
            )
            if pendientes:
                pendientes.write({'informe_desactualizado': True})

        _logger.debug(
            "Evaluaciones de componentes actualizadas: %s | campos: %s",
            self.ids, list(vals),
        )
        return result

    def unlink(self):
        # Guardar las reparaciones antes de eliminar las evaluaciones.
        reparaciones = self.mapped('reparacion_id')
        result = super().unlink()

        pendientes = reparaciones.sudo().exists().filtered(
            lambda rep: rep.informe_generado
            and not rep.informe_desactualizado
            and rep.estado_id not in ('finalizado', 'entregada')
        )
        if pendientes:
            pendientes.write({'informe_desactualizado': True})

        return result
