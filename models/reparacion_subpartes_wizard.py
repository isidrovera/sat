# -*- coding: utf-8 -*-
from odoo import models, fields, api, _
from odoo.exceptions import UserError
from html import escape
from math import isfinite

# Definir la selección localmente para evitar importación circular
COMPONENTE_SELECTION = [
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

class ReparacionAddSubpartsWizardLine(models.TransientModel):
    _name = 'reparacion.add.subparts.wizard.line'
    _description = 'Línea de subpartes wizard múltiple'

    wizard_id = fields.Many2one(
        'reparacion.add.subparts.wizard',
        required=True,
        ondelete='cascade'
    )

    # ⚠️ Campo CHAR dinámico (el que usamos realmente)
    componente_code = fields.Char(
        string='Código componente',
        required=True,
        help="Código interno del componente: ui_k, dev_c, fuser, t88_k, etc."
    )
    
    # ⚠️ Campo Selection LEGACY (mantener para evitar errores de BD, pero siempre será 'otro')
    componente = fields.Selection(
        COMPONENTE_SELECTION,
        string='Componente',
        default='otro',
    )

    # Nombre bonito calculado para mostrar en el wizard
    componente_display = fields.Char(
        'Componente',
        compute='_compute_componente_display',
        store=True
    )

    intervencion_id = fields.Many2one(
        'reparacion.intervencion',
        string='Intervención'
    )

    selected = fields.Boolean('Seleccionar', default=False)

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
    ], string='Acción', default='cambiado')

    codigo = fields.Char('Código/SKU')
    cantidad = fields.Float('Cantidad', default=1.0)
    nota = fields.Char('Nota')

    @api.depends('componente', 'componente_code')
    def _compute_componente_display(self):
        for record in self:
            if record.componente_code:
                # Intentar obtener nombre amigable
                try:
                    nombre = self.env['reparaciones.reparaciones']._get_component_display_name(
                        record.componente_code
                    )
                    record.componente_display = nombre
                except:
                    # Fallback si falla
                    comp_dict = dict(COMPONENTE_SELECTION)
                    record.componente_display = comp_dict.get(record.componente_code, record.componente_code)
            else:
                comp_dict = dict(COMPONENTE_SELECTION)
                record.componente_display = comp_dict.get(record.componente, record.componente or '')


class ReparacionAddSubpartsWizard(models.TransientModel):
    _name = 'reparacion.add.subparts.wizard'
    _description = 'Wizard: seleccionar subpartes múltiples componentes'

    reparacion_id = fields.Many2one('reparaciones.reparaciones', string='Reparación', required=True, readonly=True)
    componentes_info = fields.Html('Componentes', compute='_compute_componentes_info')
    line_ids = fields.One2many('reparacion.add.subparts.wizard.line', 'wizard_id', string='Subpartes')

    @api.depends('line_ids', 'line_ids.componente_display')
    def _compute_componentes_info(self):
        for record in self:
            if not record.line_ids:
                record.componentes_info = ""
                continue
            
            componentes = record.line_ids.mapped('componente_display')
            componentes_unicos = list(dict.fromkeys(c for c in componentes if c))
            info = f"<p><strong>Componentes que requieren especificación:</strong><br/>"
            info += "<br/>".join(f"• {escape(str(comp))}" for comp in componentes_unicos)
            info += "</p>"
            record.componentes_info = info

    def action_apply(self):
        """Guarda las subpartes y continúa por el generador oficial del informe."""
        self.ensure_one()
        repar = self.reparacion_id
        if not repar or not repar.exists():
            raise UserError(_('No se encontró la reparación asociada.'))

        if repar.estado_id in ('finalizado', 'entregada'):
            raise UserError(_('No puede modificar las subpartes de una reparación finalizada o entregada.'))

        from_action = self.env.context.get('from_action')
        auto_finalize = self.env.context.get('auto_finalize')
        from_generar_informe = self.env.context.get('from_generar_informe')
        from_finalizar_reparacion = self.env.context.get('from_finalizar_reparacion')
        finalizar = bool(auto_finalize and (
            from_finalizar_reparacion or from_action == 'finalizar_reparacion'
        ))
        generar = bool(
            from_generar_informe or from_finalizar_reparacion
            or from_action in ('generar_informe', 'finalizar_reparacion')
        )

        # Validar todas las líneas antes de realizar cualquier cambio.
        seleccionadas = self.line_ids.filtered('selected')
        claves = set()
        for wline in seleccionadas:
            interv = wline.intervencion_id
            if not interv or not interv.exists() or interv.reparacion_id != repar:
                raise UserError(_('La intervención seleccionada no pertenece a esta reparación.'))

            if (interv.componente_code and wline.componente_code
                    and interv.componente_code != wline.componente_code):
                raise UserError(_('El código del componente no corresponde a la intervención seleccionada.'))

            if not wline.subparte_id or not wline.subparte_id.exists():
                raise UserError(_('Seleccione una subparte válida.'))

            if (not wline.accion_sub or not isfinite(wline.cantidad)
                    or wline.cantidad < 0
                    or (wline.accion_sub == 'cambiado' and wline.cantidad <= 0)):
                raise UserError(_('Verifique la acción y la cantidad de la subparte %s.') % wline.subparte_id.display_name)

            clave = (interv.id, wline.subparte_id.id)
            if clave in claves:
                raise UserError(_('La subparte %s está seleccionada más de una vez para la misma intervención.') % wline.subparte_id.display_name)
            claves.add(clave)

        # El wizard generado desde el informe omite los detalles ya existentes.
        # No borrarlos: actualizar solamente los detalles seleccionados que ya
        # existan, o agregar los nuevos. Así se conserva el historial técnico.
        Detalle = self.env['reparacion.intervencion.detalle']
        cambios = False
        for wline in seleccionadas:
            interv = wline.intervencion_id
            existentes = interv.detalle_ids.filtered(
                lambda detalle: detalle.subparte_id == wline.subparte_id
            )
            if len(existentes) > 1:
                # No escoger arbitrariamente entre detalles históricos.
                coincidencias = existentes.filtered(
                    lambda detalle: (
                        detalle.accion_sub == wline.accion_sub
                        and (detalle.codigo or False) == (wline.codigo or False)
                    )
                )
                if len(coincidencias) != 1:
                    raise UserError(_(
                        'Existen varios detalles para la subparte %s. '
                        'Revise la intervención antes de continuar.'
                    ) % wline.subparte_id.display_name)
                existentes = coincidencias

            vals = {
                'accion_sub': wline.accion_sub,
                'codigo': wline.codigo or False,
                'cantidad': wline.cantidad,
                'nota': wline.nota or False,
            }
            if existentes:
                if any((existentes[campo] or False) != (valor or False)
                       for campo, valor in vals.items()):
                    existentes.write(vals)
                    cambios = True
            else:
                Detalle.create(dict(vals, line_id=interv.id, subparte_id=wline.subparte_id.id))
                cambios = True

        if cambios and repar.informe_generado and not repar.informe_desactualizado:
            repar.write({'informe_desactualizado': True})

        if finalizar or generar:
            # Exigir que todas las evaluaciones que requieren cambio tengan
            # sus subpartes antes de volver al generador. No saltar el control.
            pendientes = repar._check_campos_requieren_cambio_sin_intervencion()
            if pendientes:
                nombres = [
                    repar._get_component_display_name(item['componente_code'])
                    or item['componente_code']
                    for item in pendientes
                ]
                raise UserError(_(
                    'Seleccione las subpartes requeridas para los siguientes componentes:\n%s'
                ) % '\n'.join(nombres))

        # Solo finalizar automáticamente si el flujo de origen lo solicitó.
        # No se escribe directamente el campo informe: el servidor conserva
        # la calidad, el diseño, la auditoría y el respaldo de Gemini.
        if finalizar:
            return repar.with_context(from_finalizar_reparacion=False).action_finalizar_reparacion()

        if generar:
            # Devolver la acción original del generador, incluida cualquier
            # validación o asistente; no informar un éxito que no ocurrió.
            return repar.with_context(
                from_finalizar_reparacion=False,
                from_generar_informe=False,
                auto_finalize=False,
            ).action_generar_informe()

        # Edición independiente de una intervención: guardar y cerrar.
        return {'type': 'ir.actions.act_window_close'}
