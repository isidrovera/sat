# -*- coding: utf-8 -*-
import json
import logging
import math

from markupsafe import Markup
from odoo import models, fields, api
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)

try:
    from google import genai
    from google.genai import types
    GEMINI_AVAILABLE = True
except ImportError:
    GEMINI_AVAILABLE = False
    _logger.warning("google-genai no está instalado. Instala con: pip install google-genai")


class GeminiConfiguracion(models.Model):
    _name = 'gemini.configuracion'
    _description = 'Configuración de Google Gemini API'
    _inherit = ['mail.thread', 'mail.activity.mixin']

    # ========================================
    # CAMPOS
    # ========================================
    name = fields.Char(
        string='Nombre',
        default='Configuración Gemini',
        required=True,
        tracking=True,
    )

    api_key = fields.Char(
        string='API Key de Gemini',
        required=True,
        tracking=False,
        copy=False,
        help='Obtén tu API key en https://aistudio.google.com/apikey',
    )

    modelo = fields.Selection([
        ('gemini-3.1-flash-lite', 'Gemini 3.1 Flash-Lite (Recomendado)'),
        # Conservamos los valores anteriores para no invalidar registros
        # existentes. Deben cambiarse explícitamente al modelo compatible.
        ('gemini-2.0-flash-exp', 'Gemini 2.0 Flash Experimental (Heredado)'),
        ('gemini-1.5-flash', 'Gemini 1.5 Flash (Heredado)'),
        ('gemini-1.5-pro', 'Gemini 1.5 Pro (Heredado)'),
        ('gemini-1.0-pro', 'Gemini 1.0 Pro (Heredado)'),
    ], string='Modelo',
       default='gemini-3.1-flash-lite',
       required=True,
       tracking=True,
       help='Modelo de IA a utilizar para generar informes')

    activo = fields.Boolean(
        string='Activo',
        default=True,
        tracking=True,
        help='Solo puede haber una configuración activa a la vez',
    )

    max_output_tokens = fields.Integer(
        string='Máximo tokens de salida',
        default=2048,
        help='Límite máximo de tokens en la respuesta.',
    )

    temperature = fields.Float(
        string='Temperature',
        default=1.0,
        help='Temperatura de generación. Para Gemini 3.1 Flash-Lite se recomienda mantener 1.0.',
    )

    total_llamadas = fields.Integer(
        string='Total de llamadas',
        readonly=True,
        default=0,
        copy=False,
    )

    ultima_llamada = fields.Datetime(
        string='Última llamada',
        readonly=True,
        copy=False,
    )

    # ========================================
    # RESTRICCIONES
    # ========================================
    @api.constrains('activo')
    def _check_activo_unico(self):
        for record in self:
            if record.activo and self.search_count([
                ('activo', '=', True),
                ('id', '!=', record.id),
            ]):
                raise ValidationError(
                    'Solo puede haber una configuración activa.'
                )

    @api.constrains('max_output_tokens', 'temperature')
    def _check_parametros_generacion(self):
        for record in self:
            if record.max_output_tokens <= 0:
                raise ValidationError(
                    'El máximo de tokens de salida debe ser mayor que cero.'
                )
            if (not math.isfinite(record.temperature)
                    or not 0.0 <= record.temperature <= 2.0):
                raise ValidationError(
                    'La temperatura debe estar entre 0.0 y 2.0.'
                )

    # ========================================
    # MÉTODOS
    # ========================================
    @api.model
    def get_config_activa(self):
        """Obtiene la configuración activa."""
        config = self.search([
            ('activo', '=', True),
        ], limit=1)
        if not config:
            raise UserError(
                "No hay configuración de Gemini activa.\n\n"
                "Para usar IA:\n"
                "1. Ve a: Sistema de taller → Configuración → Gemini API\n"
                "2. Crea una configuración con tu API key\n"
                "3. Márcala como 'Activa'\n\n"
                "Obtén tu API key en: https://aistudio.google.com/apikey"
            )
        return config

    def incrementar_contador(self):
        """Registra el uso exitoso de la API desde el generador de informes."""
        self.ensure_one()
        config = self.sudo()
        config.write({
            'total_llamadas': config.total_llamadas + 1,
            'ultima_llamada': fields.Datetime.now(),
        })
        _logger.info("Gemini API usada. Total: %s", config.total_llamadas)

    def action_test_connection(self):
        """Prueba la misma configuración de respuesta JSON que usa el informe."""
        self.ensure_one()

        if not GEMINI_AVAILABLE:
            raise UserError(
                "La librería google-genai no está instalada.\n\n"
                "Instálala en el entorno de Python de Odoo."
            )

        if not (self.api_key or '').strip():
            raise UserError("Debe configurar una API Key de Gemini.")

        try:
            _logger.info("Probando Gemini API - Modelo: %s", self.modelo)

            client = genai.Client(api_key=self.api_key.strip())
            response = client.models.generate_content(
                model=self.modelo,
                contents='Responde únicamente con un objeto JSON: {"estado":"OK"}.',
                config=types.GenerateContentConfig(
                    temperature=self.temperature,
                    max_output_tokens=self.max_output_tokens,
                    response_mime_type='application/json',
                ),
            )

            respuesta_texto = (response.text or '').strip()
            if not respuesta_texto:
                raise UserError("Gemini devolvió una respuesta vacía.")

            resultado = json.loads(respuesta_texto)
            if not isinstance(resultado, dict) or resultado.get('estado') != 'OK':
                raise UserError("Gemini no devolvió la respuesta JSON esperada.")

            _logger.info("Conexión Gemini correcta - Modelo: %s", self.modelo)

            self.message_post(
                body=Markup(
                    "<b>Prueba de conexión exitosa</b><br/>"
                    "<b>Modelo:</b> %s<br/>"
                    "<b>Respuesta:</b> OK<br/>"
                    "<b>Fecha:</b> %s"
                ) % (self.modelo, fields.Datetime.now())
            )

            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': '✅ Conexión exitosa',
                    'message': (
                        'Gemini funcionando correctamente.\n\n'
                        f'Modelo: {self.modelo}\nRespuesta: OK'
                    ),
                    'type': 'success',
                    'sticky': False,
                }
            }

        except Exception as exc:
            # Evitar que el contenido del error del proveedor, incluidos
            # posibles secretos, se guarde en el chatter o en los logs.
            error_msg = str(exc)
            error_code = getattr(exc, 'code', None)
            _logger.warning(
                "Error Gemini - Modelo: %s | Tipo: %s | Código: %s",
                self.modelo, type(exc).__name__,
                error_code if isinstance(error_code, int) else '-',
            )

            mensaje_ayuda = self._get_mensaje_error_ayuda(error_msg)
            if isinstance(exc, json.JSONDecodeError):
                mensaje_ayuda = (
                    'El modelo no devolvió un JSON válido. '
                    'Verifica el modelo y el máximo de tokens configurado.'
                )
            elif isinstance(exc, UserError):
                # Solo errores internos y conocidos, sin texto del proveedor.
                mensaje_ayuda = str(exc)

            raise UserError(
                "Error al probar la conexión con Gemini.\n\n"
                + mensaje_ayuda
            ) from None

    def _get_mensaje_error_ayuda(self, error_msg):
        """Mensaje de ayuda según el error, sin exponer la API Key."""
        error_lower = error_msg.lower()

        if any(x in error_lower for x in ('429', 'quota', 'rate limit', 'resource_exhausted')):
            return (
                "Límite de cuota excedido.\n\n"
                "Consulta la cuota disponible de tu proyecto en Google AI Studio. "
                "Los límites dependen del modelo y del plan."
            )
        if any(x in error_lower for x in ('404', 'not found', 'model_not_found')):
            return (
                "Modelo no encontrado o no disponible en tu proyecto.\n\n"
                "Selecciona gemini-3.1-flash-lite y vuelve a probar la conexión."
            )
        if any(x in error_lower for x in ('api key', 'api_key', '401', '403', 'permission_denied')):
            return (
                "No se pudo autenticar la solicitud.\n\n"
                "Verifica que la API Key esté completa, activa y autorizada "
                "para Gemini API en https://aistudio.google.com/apikey."
            )
        if any(x in error_lower for x in ('400', 'invalid_argument', 'max_output_tokens')):
            return (
                "Gemini rechazó los parámetros de generación.\n\n"
                "Verifica el modelo, la temperatura y el máximo de tokens."
            )
        return (
            "Verifica:\n"
            "• API Key correcta y proyecto habilitado.\n"
            "• Conexión a internet del servidor Odoo.\n"
            "• Modelo y parámetros compatibles.\n"
            "• Logs del servidor."
        )

    @api.model_create_multi
    def create(self, vals_list):
        """Desactiva otras configuraciones al crear una activa."""
        vals_list = [dict(vals) for vals in vals_list]
        for vals in vals_list:
            if isinstance(vals.get('api_key'), str):
                vals['api_key'] = vals['api_key'].strip()
        default_activo = self.default_get(['activo']).get('activo', True)
        activas = [
            vals for vals in vals_list
            if vals.get('activo', default_activo)
        ]
        if len(activas) > 1:
            raise ValidationError(
                'Solo puede crear una configuración activa a la vez.'
            )

        with self.env.cr.savepoint():
            if activas:
                self.search([('activo', '=', True)]).write({'activo': False})
            return super().create(vals_list)

    def write(self, vals):
        """Desactiva otras configuraciones cuando se activa una."""
        vals = dict(vals)
        if isinstance(vals.get('api_key'), str):
            vals['api_key'] = vals['api_key'].strip()
        if vals.get('activo') and len(self) > 1:
            raise ValidationError(
                'Solo puede activar una configuración a la vez.'
            )
        with self.env.cr.savepoint():
            if vals.get('activo'):
                self.search([
                    ('activo', '=', True),
                    ('id', 'not in', self.ids),
                ]).write({'activo': False})
            return super().write(vals)

    def action_reset_stats(self):
        """Reinicia las estadísticas."""
        self.ensure_one()
        self.write({
            'total_llamadas': 0,
            'ultima_llamada': False,
        })
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': '🔄 Estadísticas reiniciadas',
                'message': 'Contador reiniciado a cero.',
                'type': 'info',
            }
        }
