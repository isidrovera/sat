# -*- coding: utf-8 -*-
"""Visto bueno SAT: firma en SharePoint, metadatos en Odoo.

Conserva la interfaz conformidad_firma en Base64 utilizada por Copier OS.
No crea ir.attachment para firmas nuevas. Las firmas antiguas permanecen
accesibles en ir.attachment hasta migrarlas.
"""
import base64
import binascii
import logging
import uuid
import hashlib
import json

import requests

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError
from odoo.tools import html2plaintext
from ..services.evidencia_microsoft_service import EvidenciaMicrosoftService

_logger = logging.getLogger(__name__)
MAX_SIGNATURE_BYTES = 3 * 1024 * 1024
_LIMPIAR_CONFORMIDAD_INTERNO = object()

_CAMPOS_PERSONA = {
    'conformidad_contacto_id', 'conformidad_nombre', 'conformidad_dni',
    'conformidad_celular', 'conformidad_correo',
}
_CAMPOS_CONTROL = {
    'conformidad_firma_location_id', 'conformidad_firma_folder_id',
    'conformidad_firma_item_id', 'conformidad_firma_url',
    'conformidad_firma_filename', 'conformidad_fecha',
    'conformidad_tecnico_id', 'conformidad_informe_huella',
    'conformidad_firma_legacy_invalidada', 'conformidad_registrada',
}
# Nunca firmar junto con un cambio técnico/operativo. La firma debe
# corresponder al informe previamente guardado y revisado.
_CAMPOS_TECNICOS = {
    'informe_id', 'informe_generado', 'informe_generado_por_ia',
    'informe_original', 'informe_texto_tecnico_original', 'informe_huella_datos',
    'calidad_id', 'contometrok_id', 'contometroc_id', 'contometros_id', 'retorno_id',
    'product_alquiler', 'partner_id', 'tipo_servicio_id', 'modalidad_atencion',
    'ticket_componente_eval_ids', 'ticket_accesorio_eval_ids', 'ticket_intervencion_ids',
    'responsable', 'agenda', 'estado', 'duracion_programada_horas',
}


class TicketServiceApproval(models.Model):
    _inherit = 'ticket.alquiler'

    conformidad_contacto_id = fields.Many2one(
        'res.partner', string='Contacto que dio conformidad', tracking=True,
        copy=False, index=True,
        help='Contacto de la empresa que recibió el servicio y dio su visto bueno.',
    )
    conformidad_nombre = fields.Char(string='Nombre de quien dio conformidad', tracking=True, copy=False)
    conformidad_dni = fields.Char(string='DNI de quien dio conformidad', tracking=True, copy=False, index=True)
    conformidad_celular = fields.Char(string='Celular de quien dio conformidad', tracking=True, copy=False)
    conformidad_correo = fields.Char(string='Correo de quien dio conformidad', tracking=True, copy=False)

    # El controlador de Flutter sigue escribiendo/leyendo este mismo campo.
    # Sin store y sin attachment: no se guarda su contenido en PostgreSQL/filestore.
    conformidad_firma = fields.Binary(
        string='Firma de conformidad', compute='_compute_conformidad_firma',
        attachment=False, copy=False,
        help='Firma obtenida bajo demanda desde Microsoft 365.',
    )
    conformidad_firma_filename = fields.Char(string='Nombre archivo firma', copy=False)
    conformidad_firma_location_id = fields.Many2one(
        'microsoft.storage.location', string='Ubicación SharePoint de firma',
        copy=False, readonly=True, ondelete='restrict',
    )
    conformidad_firma_item_id = fields.Char(string='ID Microsoft de firma', copy=False, readonly=True)
    conformidad_firma_folder_id = fields.Char(string='Carpeta Microsoft de firma', copy=False, readonly=True)
    conformidad_firma_url = fields.Char(string='URL Microsoft de firma', copy=False, readonly=True)

    conformidad_fecha = fields.Datetime(string='Fecha y hora de conformidad', tracking=True,
                                        copy=False, readonly=True)
    conformidad_tecnico_id = fields.Many2one('res.users', string='Técnico que obtuvo la conformidad',
                                             tracking=True, copy=False, readonly=True, index=True)
    conformidad_registrada = fields.Boolean(
        string='Conformidad registrada', compute='_compute_conformidad_registrada',
        store=True, index=True, help='Datos mínimos y firma registrados.',
    )

    conformidad_informe_huella = fields.Char(
        string='Huella del informe aceptado', readonly=True, copy=False,
        help='Vincula la firma al contenido del informe y a su evaluación técnica.',
    )
    conformidad_firma_legacy_invalidada = fields.Boolean(
        string='Firma histórica sustituida o anulada', readonly=True, copy=False,
        default=False,
        help='Conserva el adjunto histórico sin volver a utilizarlo como firma vigente.',
    )

    @staticmethod
    def _decode_signature(value):
        if value in (None, False, '', b''):
            return None
        if isinstance(value, str):
            if value.startswith('data:') and ',' in value:
                value = value.split(',', 1)[1]
            try:
                value = value.encode('ascii')
            except UnicodeEncodeError as exc:
                raise UserError(_('La firma debe enviarse en Base64.')) from exc
        if not isinstance(value, (bytes, bytearray)) or len(value) > MAX_SIGNATURE_BYTES * 4 // 3 + 16:
            raise UserError(_('La firma tiene un formato o tamaño inválido.'))
        try:
            raw = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise UserError(_('La firma Base64 no es válida.')) from exc
        if not raw or len(raw) > MAX_SIGNATURE_BYTES:
            raise UserError(_('La firma no puede superar 3 MB.'))
        if raw.startswith(b'\x89PNG\r\n\x1a\n'):
            extension = '.png'
        elif raw.startswith(b'\xff\xd8\xff'):
            extension = '.jpg'
        else:
            raise UserError(_('Solo se admiten firmas PNG o JPEG.'))
        return raw, extension

    def _firma_legacy_attachment(self):
        self.ensure_one()
        Attachment = self.env['ir.attachment'].sudo()
        if self.conformidad_firma_legacy_invalidada:
            return Attachment
        return Attachment.search([
            ('res_model', '=', self._name),
            ('res_id', '=', self.id),
            ('res_field', '=', 'conformidad_firma'),
        ], limit=1)

    def _firma_storage_service(self):
        """Usa exclusivamente la ubicación y usuario técnico configurados en SAT."""
        self.ensure_one()
        icp = self.env['ir.config_parameter'].sudo()
        location_value = icp.get_param('sat.evidencia_microsoft_location_id')
        user_value = icp.get_param('sat.evidencia_microsoft_service_user_id')
        if not location_value or not str(location_value).isdigit():
            raise UserError(_('Configure sat.evidencia_microsoft_location_id.'))
        if not user_value or not str(user_value).isdigit():
            raise UserError(_('Configure sat.evidencia_microsoft_service_user_id.'))
        location = self.env['microsoft.storage.location'].sudo().browse(int(location_value)).exists()
        user = self.env['res.users'].sudo().browse(int(user_value)).exists()
        if not location or not location.active or not location.drive_id:
            raise UserError(_('La biblioteca SharePoint de SAT no está disponible.'))
        if not user or not user.active or user.share:
            raise UserError(_('El usuario técnico SAT debe ser interno y estar activo.'))
        location.with_user(user).check_operation('upload', user)
        service = EvidenciaMicrosoftService(location.with_user(user), user=user)
        return service, location

    def _firma_folder(self, service):
        """SAT/Evidencias/AÑO/Ticket-ID/CONFORMIDAD en la biblioteca configurada."""
        self.ensure_one()
        year = fields.Datetime.to_datetime(fields.Datetime.now()).year
        parts = ('SAT', 'Evidencias', str(year), 'Ticket-%s' % self.id, 'CONFORMIDAD')
        parent_id = None
        for name in parts:
            parent_id = service._ensure_folder(parent_id, name)
        return parent_id

    def _save_signature_microsoft(self, value):
        self.ensure_one()
        decoded = self._decode_signature(value)
        if decoded is None:
            return {
                'conformidad_firma_location_id': False,
                'conformidad_firma_folder_id': False,
                'conformidad_firma_item_id': False,
                'conformidad_firma_url': False,
            }
        raw, extension = decoded
        service, location = self._firma_storage_service()
        folder_id = self._firma_folder(service)
        filename = 'firma_conformidad_%s_%s%s' % (self.id, uuid.uuid4().hex, extension)
        # upload_file valida permiso de subida y confirma el ID de Microsoft.
        result = service.drive.upload_file(filename, raw, parent_id=folder_id)
        if not isinstance(result, dict) or not result.get('id'):
            raise UserError(_('Microsoft no confirmó la subida de la firma.'))
        _logger.info('[SAT][CONFORMIDAD] Firma en SharePoint ticket=%s item=%s',
                     self.id, result['id'])
        return {
            'conformidad_firma_location_id': location.id,
            'conformidad_firma_folder_id': folder_id,
            'conformidad_firma_item_id': result['id'],
            'conformidad_firma_url': result.get('webUrl') or False,
            'conformidad_firma_filename': result.get('name') or filename,
        }

    def _read_signature_microsoft(self):
        self.ensure_one()
        if not self.conformidad_firma_item_id:
            return False
        service, location = self._firma_storage_service()
        if location.id != self.conformidad_firma_location_id.id:
            raise UserError(_('La ubicación de la firma no coincide con SharePoint SAT.'))
        url, item = service.drive.get_download_url(self.conformidad_firma_item_id)
        if item.get('size') and int(item['size']) > MAX_SIGNATURE_BYTES:
            raise UserError(_('La firma supera el límite de visualización.'))
        # URL temporal validada por DriveService; sin reenviar tokens Graph.
        with requests.get(url, stream=True, timeout=45, allow_redirects=False) as response:
            if response.status_code != 200:
                raise UserError(_('No se pudo recuperar la firma desde Microsoft 365.'))
            chunks = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                chunks.extend(chunk)
                if len(chunks) > MAX_SIGNATURE_BYTES:
                    raise UserError(_('La firma descargada supera 3 MB.'))
        return base64.b64encode(bytes(chunks))

    def _conformidad_huella_actual(self):
        self.ensure_one()
        if not self.informe_generado or not self.informe_huella_datos:
            return False
        if not html2plaintext(self.informe_id or '').strip():
            return False
        datos = {
            'informe': str(self.informe_id or ''),
            'datos_tecnicos': self.informe_huella_datos,
        }
        return hashlib.sha256(json.dumps(
            datos, ensure_ascii=False, sort_keys=True,
        ).encode('utf-8')).hexdigest()

    def _validar_informe_para_conformidad(self):
        # No subir una firma hasta verificar que acepta un informe vigente.
        self.ensure_one()
        if self.estado == 'finalizado':
            raise UserError(_('No se puede modificar la conformidad de un ticket finalizado.'))
        if self.estado not in ('proceso', 'en_ruta', 'en_sitio', 'en_revision'):
            raise UserError(_('El ticket debe estar en atención antes de registrar la conformidad.'))
        if not self._conformidad_huella_actual():
            raise UserError(_('Primero genere y revise el informe técnico del ticket.'))
        self._validar_evaluaciones_ticket()
        if self._get_componentes_requieren_cambio_sin_subpartes():
            raise UserError(_('Complete las subpartes del informe antes de registrar la conformidad.'))
        if self.informe_huella_datos != self._calcular_huella_datos_informe():
            raise UserError(_('Los datos técnicos cambiaron. Revise y genere nuevamente el informe antes de firmar.'))
        if self.requiere_control_externo:
            self._validar_tracking_para_cierre()
            self._validar_evidencia_minima_para_finalizar()

    @api.depends('conformidad_firma_item_id', 'conformidad_firma_legacy_invalidada')
    def _compute_conformidad_firma(self):
        for ticket in self:
            if ticket.conformidad_firma_item_id:
                ticket.conformidad_firma = ticket._read_signature_microsoft()
            else:
                attachment = ticket._firma_legacy_attachment() if ticket.id else False
                ticket.conformidad_firma = attachment.datas if attachment else False

    @api.depends('conformidad_nombre', 'conformidad_dni', 'conformidad_celular',
                 'conformidad_correo', 'conformidad_firma_item_id', 'conformidad_fecha',
                 'conformidad_firma_legacy_invalidada', 'conformidad_informe_huella',
                 'informe_id', 'informe_generado', 'informe_huella_datos')
    def _compute_conformidad_registrada(self):
        for ticket in self:
            has_signature = bool(ticket.conformidad_firma_item_id)
            if not has_signature and ticket.id:
                has_signature = bool(ticket._firma_legacy_attachment())
            # Una firma antigua sin huella conserva su condición histórica.
            # Para un cierre nuevo, soporte_alquiler exige además informe
            # generado y huella vigente; las firmas anteriores se conservan.
            huella_valida = (
                not ticket.conformidad_informe_huella
                or ticket.conformidad_informe_huella == ticket._conformidad_huella_actual()
            )
            ticket.conformidad_registrada = bool(
                ticket.conformidad_nombre and ticket.conformidad_dni
                and ticket.conformidad_celular and ticket.conformidad_correo
                and has_signature and ticket.conformidad_fecha and huella_valida
            )

    @api.model_create_multi
    def create(self, vals_list):
        clean = []
        for vals in vals_list:
            vals = dict(vals)
            signature = vals.pop('conformidad_firma', False)
            if signature:
                raise UserError(_('Cree el ticket y genere el informe antes de registrar la firma.'))
            # No aceptar metadatos de SharePoint o firmas aportados por RPC
            # ni por defaults del contexto.
            for campo in _CAMPOS_CONTROL - {'conformidad_registrada'}:
                vals[campo] = False
            vals.pop('conformidad_registrada', None)
            clean.append(vals)
        return super().create(clean)

    def write(self, vals):
        clean = dict(vals)
        tiene_firma = 'conformidad_firma' in clean
        signature = clean.pop('conformidad_firma', False)
        limpiar = self.env.context.get('_sat_limpiar_conformidad') is _LIMPIAR_CONFORMIDAD_INTERNO

        # Los controladores históricos pueden enviar fecha, técnico y nombre
        # de archivo junto a Base64. El servidor determina sus valores reales.
        if tiene_firma or limpiar:
            for campo in _CAMPOS_CONTROL.intersection(clean):
                clean.pop(campo)
        else:
            for campo in _CAMPOS_CONTROL.intersection(clean):
                for ticket in self:
                    anterior = ticket[campo]
                    if ticket._fields[campo].type == 'many2one':
                        anterior = anterior.id or False
                    if (anterior or False) != (clean[campo] or False):
                        raise UserError(_('Los datos de la firma se gestionan mediante la acción de conformidad.'))
                clean.pop(campo)

        campos_protegidos = _CAMPOS_PERSONA | (_CAMPOS_TECNICOS - {
            'estado', 'agenda', 'responsable', 'duracion_programada_horas',
        })
        if not tiene_firma and not limpiar and not campos_protegidos.intersection(clean):
            return super().write(clean)

        self.check_access('write')

        # Validar todos los registros antes de subir archivos. Una firma nueva
        # o una anulación afectan solamente a un ticket.
        if signature or limpiar:
            self.ensure_one()
            # El cierre usa el mismo orden de bloqueo: equipo -> ticket.
            if self.product_alquiler:
                self.env.cr.execute('SELECT id FROM alquiler WHERE id = %s FOR UPDATE',
                                    (self.product_alquiler.id,))
                self.product_alquiler.invalidate_recordset()
            self.env.cr.execute('SELECT id FROM ticket_alquiler WHERE id = %s FOR UPDATE', (self.id,))
            self.invalidate_recordset()

        resultado = True
        for ticket in self:
            values = dict(clean)
            firma_existente = bool(ticket.conformidad_firma_item_id or ticket._firma_legacy_attachment())
            if ticket.estado == 'finalizado':
                for campo in _CAMPOS_PERSONA.intersection(values):
                    anterior = ticket[campo]
                    if ticket._fields[campo].type == 'many2one':
                        anterior = anterior.id or False
                    if (anterior or False) != (values[campo] or False):
                        raise UserError(_('No se pueden modificar los datos de conformidad de un ticket finalizado.'))

            # Para una firma histórica vigente, tampoco permitir que el
            # informe quede modificado por una llamada distinta.
            if firma_existente and not limpiar:
                for campo in (_CAMPOS_PERSONA | _CAMPOS_TECNICOS).intersection(values):
                    anterior = ticket[campo]
                    if ticket._fields[campo].type == 'many2one':
                        anterior = anterior.id or False
                    # No bloquear el cierre autorizado ni cambios de agenda
                    # ajenos al contenido firmado. El modelo principal
                    # controla la transición a finalizado.
                    if campo in ('estado', 'agenda', 'responsable', 'duracion_programada_horas'):
                        continue
                    if campo in ('ticket_componente_eval_ids', 'ticket_accesorio_eval_ids', 'ticket_intervencion_ids'):
                        if values[campo]:
                            raise UserError(_('Anule primero la conformidad para cambiar las evaluaciones firmadas.'))
                        continue
                    if (anterior or False) != (values[campo] or False):
                        raise UserError(_('Anule primero la conformidad para modificar el informe o sus datos.'))

            if limpiar:
                if ticket.estado == 'finalizado':
                    raise UserError(_('No se puede eliminar la conformidad de un ticket finalizado.'))
                # No eliminar el archivo remoto ni el adjunto histórico.
                values.update(ticket._save_signature_microsoft(False))
                values.update({
                    'conformidad_firma_filename': False,
                    'conformidad_fecha': False,
                    'conformidad_tecnico_id': False,
                    'conformidad_informe_huella': False,
                    'conformidad_firma_legacy_invalidada': bool(
                        ticket.conformidad_firma_legacy_invalidada or ticket._firma_legacy_attachment()
                    ),
                })
                resultado = super(TicketServiceApproval, ticket).write(values) and resultado
                continue

            if not tiene_firma or not signature:
                # Un autosave que envía Base64 vacío no debe borrar una firma.
                # La anulación se realiza únicamente con action_limpiar_conformidad.
                resultado = super(TicketServiceApproval, ticket).write(values) and resultado
                continue

            if firma_existente:
                # Reintento del mismo envío: no volver a subir una firma idéntica.
                actual = ticket.conformidad_firma
                if actual and ticket._decode_signature(actual) == ticket._decode_signature(signature):
                    if (not ticket.conformidad_informe_huella
                            or ticket.conformidad_informe_huella != ticket._conformidad_huella_actual()
                            or ticket.informe_huella_datos != ticket._calcular_huella_datos_informe()
                            or not ticket.conformidad_registrada):
                        raise UserError(_('La firma pertenece a un informe anterior. Anule la conformidad y registre una nueva.'))
                    # No volver a escribir ni subir el archivo en un reintento.
                    continue
                raise UserError(_('Ya existe una firma. Anule la conformidad antes de registrar otra.'))

            # Solo aceptar la firma del informe previamente guardado. Admitir
            # valores idénticos en payloads de Flutter, no modificaciones.
            for campo in _CAMPOS_TECNICOS.intersection(values):
                anterior = ticket[campo]
                if ticket._fields[campo].type == 'many2one':
                    anterior = anterior.id or False
                if ticket._fields[campo].type in ('one2many', 'many2many'):
                    if values[campo]:
                        raise UserError(_('Guarde el checklist antes de registrar la firma.'))
                elif (anterior or False) != (values[campo] or False):
                    raise UserError(_('Guarde los datos técnicos y genere el informe antes de registrar la firma.'))
                values.pop(campo)

            ticket._validar_informe_para_conformidad()
            # Verificar datos de quien firma antes de cualquier operación remota.
            datos = {
                campo: str(values.get(campo, ticket[campo]) or '').strip()
                for campo in ('conformidad_nombre', 'conformidad_dni',
                              'conformidad_celular', 'conformidad_correo')
            }
            if not all(datos.values()):
                raise UserError(_('Complete nombre, DNI, celular y correo de quien da la conformidad.'))
            dni = ''.join(c for c in datos['conformidad_dni'] if c.isdigit())
            if len(dni) != 8:
                raise ValidationError(_('El DNI de quien da conformidad debe contener exactamente 8 dígitos.'))
            correo = datos['conformidad_correo']
            if '@' not in correo or '.' not in correo.split('@')[-1]:
                raise ValidationError(_('El correo de quien da conformidad no tiene un formato válido.'))
            ticket._decode_signature(signature)
            huella = ticket._conformidad_huella_actual()
            # SharePoint, misma ubicación, servicio, carpeta y formato existentes.
            values.update(datos)
            values.update(ticket._save_signature_microsoft(signature))
            values.update({
                'conformidad_informe_huella': huella,
                'conformidad_fecha': fields.Datetime.now(),
                'conformidad_tecnico_id': ticket.env.user.id,
                'conformidad_firma_legacy_invalidada': True,
            })
            resultado = super(TicketServiceApproval, ticket).write(values) and resultado
        return resultado

    @api.constrains('conformidad_dni')
    def _check_conformidad_dni(self):
        for ticket in self:
            if ticket.conformidad_dni:
                dni = ''.join(c for c in str(ticket.conformidad_dni) if c.isdigit())
                if len(dni) != 8:
                    raise ValidationError(_('El DNI de quien da conformidad debe contener exactamente 8 dígitos.'))

    @api.constrains('conformidad_correo')
    def _check_conformidad_correo(self):
        for ticket in self:
            if ticket.conformidad_correo:
                email = ticket.conformidad_correo.strip()
                if '@' not in email or '.' not in email.split('@')[-1]:
                    raise ValidationError(_('El correo de quien da conformidad no tiene un formato válido.'))

    def action_limpiar_conformidad(self):
        for ticket in self:
            if ticket.estado == 'finalizado':
                raise ValidationError(_('No se puede eliminar la conformidad de un ticket ya finalizado.'))
            ticket.with_context(_sat_limpiar_conformidad=_LIMPIAR_CONFORMIDAD_INTERNO).write({
                'conformidad_contacto_id': False,
                'conformidad_nombre': False,
                'conformidad_dni': False,
                'conformidad_celular': False,
                'conformidad_correo': False,
                'conformidad_firma': False,
                'conformidad_firma_filename': False,
                'conformidad_fecha': False,
                'conformidad_tecnico_id': False,
            })
        return True
