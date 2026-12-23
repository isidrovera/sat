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
            "Evaluaciones de accesorios creadas: %s | reparaciones: %s",
            records.ids, reparaciones.ids,
        )
        return records

    def write(self, vals):
        campos_informe = {
            'reparacion_id', 'tipo_id',
            'estado_id', 'subparte_ids', 'observaciones',
        }

        # Capturar valores reales antes de guardar. Comparar las subpartes
        # como conjunto evita invalidar por el mero reenvío de comandos M2M.
        anteriores = {}
        if campos_informe.intersection(vals):
            for evaluacion in self:
                anteriores[evaluacion.id] = (
                    evaluacion.reparacion_id.id,
                    evaluacion.tipo_id.id,
                    evaluacion.estado_id.id,
                    tuple(sorted(evaluacion.subparte_ids.ids)),
                    evaluacion.observaciones or '',
                )

        result = super().write(vals)

        reparacion_ids = set()
        if anteriores:
            for evaluacion in self:
                previo = anteriores[evaluacion.id]
                actual = (
                    evaluacion.reparacion_id.id,
                    evaluacion.tipo_id.id,
                    evaluacion.estado_id.id,
                    tuple(sorted(evaluacion.subparte_ids.ids)),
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
            "Evaluaciones de accesorios actualizadas: %s | campos: %s",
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
