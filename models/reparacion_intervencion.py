# -*- coding: utf-8 -*-
from math import isfinite

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError


class ReparacionSubparte(models.Model):
    _name = 'reparacion.subparte'
    _description = 'Catálogo de Subpartes por Componente'
    _order = 'componente, name'

    COMPONENTE = [
        ('ui_k', 'Unidad de imagen Black'),
        ('ui_c', 'Unidad de imagen Cyan'),
        ('ui_m', 'Unidad de imagen Magenta'),
        ('ui_y', 'Unidad de imagen Yellow'),
        ('dev_k', 'Developer Black'),
        ('dev_c', 'Developer Cyan'),
        ('dev_m', 'Developer Magenta'),
        ('dev_y', 'Developer Yellow'),
        ('fuser', 'Fusora / Rodillos'),
        ('itb', 'Faja/Banda de transferencia'),
        ('adf', 'ADF'),
        ('fin', 'Finalizador'),
        ('opt', 'Óptico'),
        ('papel', 'Transporte de papel / bandejas / bypass'),
        ('otro', 'Otro'),
    ]

    name = fields.Char('Subparte', required=True)
    # Este catálogo puede seguir usando Selection tranquilamente
    componente = fields.Selection(COMPONENTE, string='Componente', required=True)
    default_code = fields.Char('Código sugerido')
    active = fields.Boolean(default=True)


class ReparacionIntervencionDetalle(models.Model):
    _name = 'reparacion.intervencion.detalle'
    _description = 'Detalle de Subpartes Intervenidas'

    line_id = fields.Many2one(
        'reparacion.intervencion',
        string='Intervención',
        required=True,
        ondelete='cascade'
    )
    subparte_id = fields.Many2one(
        'componente.subparte',
        string='Subparte',
        required=True
    )
    accion_sub = fields.Selection([
        ('cambiado', 'Cambiado'),
        ('ajustado', 'Ajustado'),
        ('limpieza', 'Limpieza'),
        ('diagnosticado', 'Diagnosticado'),
        ('na', 'No aplica'),
    ], string='Acción', required=True, default='cambiado')
    codigo = fields.Char('Código / SKU')
    cantidad = fields.Float('Cantidad', default=1.0)
    nota = fields.Char('Nota')


    @api.constrains('accion_sub', 'cantidad')
    def _check_cantidad(self):
        # Mismas reglas del wizard, también para escrituras directas desde
        # controladores, RPC o formularios de Odoo.
        for detalle in self:
            if (not isfinite(detalle.cantidad)
                    or detalle.cantidad < 0
                    or (detalle.accion_sub == 'cambiado' and detalle.cantidad <= 0)):
                raise ValidationError(_(
                    'Verifique la acción y la cantidad de la subparte %s.'
                ) % detalle.subparte_id.display_name)

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        pendientes = records.mapped('line_id.reparacion_id').sudo().filtered(
            lambda rep: rep.informe_generado
            and not rep.informe_desactualizado
            and rep.estado_id not in ('finalizado', 'entregada')
        )
        if pendientes:
            pendientes.write({'informe_desactualizado': True})
        return records

    def write(self, vals):
        campos_informe = {
            'line_id', 'subparte_id', 'accion_sub', 'codigo', 'cantidad', 'nota',
        }
        anteriores = {}
        if campos_informe.intersection(vals):
            for detalle in self:
                anteriores[detalle.id] = (
                    detalle.line_id.reparacion_id.id,
                    detalle.line_id.id,
                    detalle.subparte_id.id,
                    detalle.accion_sub,
                    detalle.codigo or '',
                    detalle.cantidad,
                    detalle.nota or '',
                )

        result = super().write(vals)

        reparacion_ids = set()
        for detalle in self if anteriores else ():
            previo = anteriores[detalle.id]
            actual = (
                detalle.line_id.reparacion_id.id,
                detalle.line_id.id,
                detalle.subparte_id.id,
                detalle.accion_sub,
                detalle.codigo or '',
                detalle.cantidad,
                detalle.nota or '',
            )
            if previo != actual:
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
        return result

    def unlink(self):
        reparaciones = self.mapped('line_id.reparacion_id')
        result = super().unlink()
        pendientes = reparaciones.sudo().exists().filtered(
            lambda rep: rep.informe_generado
            and not rep.informe_desactualizado
            and rep.estado_id not in ('finalizado', 'entregada')
        )
        if pendientes:
            pendientes.write({'informe_desactualizado': True})
        return result


class ReparacionIntervencion(models.Model):
    _name = 'reparacion.intervencion'
    _description = 'Intervenciones y Cambios en Reparaciones'
    _order = 'id desc'

    reparacion_id = fields.Many2one(
        'reparaciones.reparaciones',
        string='Reparación',
        required=True,
        ondelete='cascade'
    )

    # ⚠️ Campo original como Selection (NO lo tocamos más)
    componente = fields.Selection(
        ReparacionSubparte.COMPONENTE,
        string='Componente',
        required=True,
    )
    componente_display = fields.Char(
        string='Nombre del Componente',
        compute='_compute_componente_display',
        store=True,
        help='Nombre amigable del componente basado en componente_code'
    )
    @api.depends('componente_code', 'componente', 'reparacion_id')
    def _compute_componente_display(self):
        """Calcula el nombre amigable del componente"""
        for rec in self:
            if rec.componente_code:
                # Usar el método de reparaciones para obtener el nombre
                nombre = rec.reparacion_id._get_component_display_name(rec.componente_code)
                rec.componente_display = nombre
            else:
                # Fallback al componente Selection si no hay code
                comp_dict = dict(ReparacionSubparte.COMPONENTE)
                rec.componente_display = comp_dict.get(rec.componente, rec.componente or 'Sin definir')
    # ⚠️ Campo NUEVO dinámico para código técnico interno
    componente_code = fields.Char(
        string='Código componente',
        help="Código técnico interno (ej: ui_k, dev_c, t88_k, etc.)",
        index=True,
    )

    accion = fields.Selection([
        ('cambiado', 'Cambio de repuesto(s)'),
        ('ajustado', 'Ajuste / calibración'),
        ('limpieza', 'Limpieza'),
        ('diagnosticado', 'Diagnóstico'),
    ], string='Acción realizada', required=True, default='cambiado')

    detalle_ids = fields.One2many(
        'reparacion.intervencion.detalle',
        'line_id',
        string='Subpartes'
    )
    observacion = fields.Char('Observación')

    es_cambio = fields.Boolean(
        compute='_compute_es_cambio',
        store=True,
        string='Implica cambio de repuesto'
    )

    @api.depends('accion', 'detalle_ids.accion_sub')
    def _compute_es_cambio(self):
        for rec in self:
            rec.es_cambio = (
                rec.accion == 'cambiado'
                or any(d.accion_sub == 'cambiado' for d in rec.detalle_ids)
            )

    def action_open_subparts_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Añadir/Editar Subpartes',
            'res_model': 'reparacion.add.subparts.wizard',
            'view_mode': 'form',
            'view_id': self.env.ref('sat.view_reparacion_add_subparts_wizard_form').id,
            'target': 'new',
            'context': {
                'active_intervencion_id': self.id,
                'default_intervencion_id': self.id,
                'default_reparacion_id': self.reparacion_id.id,
            },
        }

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        pendientes = records.mapped('reparacion_id').sudo().filtered(
            lambda rep: rep.informe_generado
            and not rep.informe_desactualizado
            and rep.estado_id not in ('finalizado', 'entregada')
        )
        if pendientes:
            pendientes.write({'informe_desactualizado': True})
        return records

    def write(self, vals):
        campos_informe = {
            'reparacion_id', 'componente', 'componente_code',
            'accion', 'observacion', 'detalle_ids',
        }
        anteriores = {}
        if campos_informe.intersection(vals):
            for intervencion in self:
                anteriores[intervencion.id] = (
                    intervencion.reparacion_id.id,
                    intervencion.componente,
                    intervencion.componente_code or '',
                    intervencion.accion,
                    intervencion.observacion or '',
                    tuple(sorted(intervencion.detalle_ids.ids)),
                )

        # Las operaciones sobre detalle_ids también ejecutan los hooks
        # de ReparacionIntervencionDetalle, incluso si no cambia sus IDs.
        result = super().write(vals)

        reparacion_ids = set()
        for intervencion in self if anteriores else ():
            previo = anteriores[intervencion.id]
            actual = (
                intervencion.reparacion_id.id,
                intervencion.componente,
                intervencion.componente_code or '',
                intervencion.accion,
                intervencion.observacion or '',
                tuple(sorted(intervencion.detalle_ids.ids)),
            )
            if previo != actual:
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
        return result

    def unlink(self):
        # El borrado en cascada puede eliminar detalles sin ejecutar
        # su unlink; marcar la reparación también desde la intervención.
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

