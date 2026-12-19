from odoo import models, fields


class ComponenteColor(models.Model):
    _name = 'componente.color'
    _description = 'Color de componente'
    _order = 'sequence, name'
    _rec_name = 'name'

    name = fields.Char(required=True)

    key = fields.Selection([
        # Colores estándar
        ('k', 'K'),
        ('c', 'C'),
        ('m', 'M'),
        ('y', 'Y'),

        # Colores adicionales para plotters
        ('mk', 'MK'),
        ('pk', 'PK'),
        ('lc', 'LC'),
        ('lm', 'LM'),
        ('gy', 'GY'),
        ('lgy', 'LGY'),
        ('dgy', 'DGY'),
        ('r', 'R'),
        ('g', 'G'),
        ('b', 'B'),
        ('o', 'O'),
        ('v', 'V'),
        ('w', 'W'),
        ('co', 'CO'),

    ], required=True, index=True)

    sequence = fields.Integer(default=10)

    _key_uniq = models.Constraint(
        'UNIQUE(key)',
        'Color repetido.',
    )