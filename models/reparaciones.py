from odoo import _, models, fields, api, exceptions, _
from dateutil.relativedelta import relativedelta
from datetime import datetime, timedelta
import xml.etree.ElementTree as ET
import logging
_logger = logging.getLogger(__name__)
import xlwt
from io import BytesIO
import base64
import re
import qrcode
from odoo.exceptions import ValidationError
_logger = logging.getLogger(__name__)
import requests
import json
from odoo.tools import config
from odoo.exceptions import UserError
import zipfile
import io
from odoo.http import request
import uuid
from psycopg2.errors import LockNotAvailable, SerializationFailure, UniqueViolation

class Reparaciones(models.Model):
    _name = 'reparaciones.reparaciones'
    _description = 'Reparaciones Ventas'
    _inherit = ['mail.thread', 'mail.activity.mixin']

    # Identidad privada del proceso Python. Un valor de contexto enviado por
    # XML-RPC, JSON-RPC o un controlador no puede reproducir este objeto.
    _sat_informe_write_token = object()
    _sat_informe_protected_fields = frozenset({
        'informe_generado', 'informe_fecha_generacion',
        'informe_generado_por_id', 'informe_original',
        'informe_generado_por_ia', 'observaciones_tecnico_original',
        'calidad_justificacion', 'informe_desactualizado',
        'informe_editado', 'informe_fecha_edicion', 'informe_editado_por_id',
    })

    name = fields.Char('Reparacion N°', default=lambda self: _('New'),
                       copy=False, readonly=True, required=True, tracking=True)
    fotos_ids = fields.One2many('reparaciones.foto', 'reparacion_id', string='Galería de Fotos')
    foto_galeria_nombre = fields.Char(string='Nombre de Carpeta')
    def action_print_reparacion_pdf(self):
        """Imprimir / descargar el PDF de la reparación"""
        self.ensure_one()
        try:
            report = self.env.ref('sat.action_report_reparaciones_ventas')
        except ValueError:
            raise UserError(_("No se encontró la acción de reporte 'sat.action_report_reparaciones_ventas'."))
        return report.report_action(self)

    # ============================================================
    # DISPONIBILIDAD DEL TÉCNICO / PERMISOS Y AUSENCIAS
    # ============================================================

    def _datetime_local_reparacion(self, value=None):
        """
        Convierte un Datetime de Odoo a hora local de Lima.

        Reparaciones no tiene una agenda programada como ticket.alquiler,
        por lo que la validación se realiza contra la fecha/hora actual
        cuando se asigna un responsable.
        """
        value = value or fields.Datetime.now()
        value = fields.Datetime.to_datetime(value)

        local_dt = fields.Datetime.context_timestamp(
            self.with_context(tz='America/Lima'),
            value,
        )

        # Para las comparaciones internas no necesitamos conservar tzinfo.
        return local_dt.replace(tzinfo=None)

    def _get_ausencias_activas_tecnico_reparacion(self, tecnico, fecha_local):
        """
        Obtiene permisos/ausencias ya aprobados que afectan al técnico
        en la fecha indicada.

        Solo bloquean estados realmente aprobados/activos. Una solicitud
        pendiente, rechazada, cancelada o cerrada no impide asignar.
        """
        if not tecnico or not fecha_local:
            return self.env['mantenimiento.tecnico.ausencia']

        if isinstance(fecha_local, datetime):
            fecha_local = fecha_local.date()

        return self.env['mantenimiento.tecnico.ausencia'].search([
            ('tecnico_id', '=', tecnico.id),
            ('estado', 'in', ['aprobado', 'ausente_activo']),
            ('fecha_inicio', '<=', fecha_local),
            '|',
            ('fecha_fin', '=', False),
            ('fecha_fin', '>=', fecha_local),
        ], order='fecha_inicio desc, id desc')

    def _format_hora_reparacion(self, value):
        """Formatea un Float de Odoo (8.5) como 08:30."""
        value = float(value or 0.0)
        horas = int(value)
        minutos = int(round((value - horas) * 60))

        if minutos >= 60:
            horas += 1
            minutos = 0

        return '%02d:%02d' % (horas, minutos)

    def _validar_disponibilidad_tecnico_reparacion(
        self,
        tecnico,
        fecha_hora=None,
        raise_error=True,
    ):
        """
        Valida si un técnico puede recibir una reparación en este momento.

        Reglas:
        - Día completo: bloquea toda asignación durante esa fecha.
        - Permiso por horas: bloquea únicamente mientras la hora actual
          se encuentre dentro del rango aprobado.
        - Pendiente/rechazado/cancelado/cerrado: no bloquean.

        Retorna True si puede asignarse y False si está bloqueado cuando
        raise_error=False. Si raise_error=True lanza UserError.
        """
        if not tecnico:
            return True

        fecha_local = self._datetime_local_reparacion(fecha_hora)
        ausencias = self._get_ausencias_activas_tecnico_reparacion(
            tecnico,
            fecha_local,
        )

        if not ausencias:
            return True

        hora_actual = (
            fecha_local.hour
            + (fecha_local.minute / 60.0)
            + (fecha_local.second / 3600.0)
        )

        for ausencia in ausencias:
            tipo_label = dict(ausencia._fields['tipo'].selection).get(
                ausencia.tipo,
                ausencia.tipo or 'Ausencia',
            )

            # Día completo: bloqueo absoluto durante la fecha.
            if ausencia.dia_completo:
                mensaje = _(
                    "El técnico %s no puede recibir una reparación en este momento.\n\n"
                    "Fecha: %s\n"
                    "Motivo: %s\n"
                    "La ausencia está aprobada por día completo."
                ) % (
                    tecnico.name,
                    fecha_local.strftime('%d/%m/%Y'),
                    tipo_label,
                )

                if raise_error:
                    raise UserError(mensaje)

                return False

            # Permiso/ausencia por horas.
            hora_inicio = ausencia.hora_inicio or 0.0
            hora_fin = ausencia.hora_fin or 0.0

            if hora_fin > hora_inicio and hora_inicio <= hora_actual < hora_fin:
                mensaje = _(
                    "El técnico %s no puede recibir una reparación en este momento.\n\n"
                    "Fecha: %s\n"
                    "Hora actual: %s\n"
                    "Horario bloqueado: %s - %s\n"
                    "Motivo: %s"
                ) % (
                    tecnico.name,
                    fecha_local.strftime('%d/%m/%Y'),
                    fecha_local.strftime('%H:%M'),
                    self._format_hora_reparacion(hora_inicio),
                    self._format_hora_reparacion(hora_fin),
                    tipo_label,
                )

                if raise_error:
                    raise UserError(mensaje)

                return False

        return True

    @api.model_create_multi
    def create(self, vals_list):
        """ Crea una secuencia para el modelo de reparaciones y gestiona la creación de carpetas en pCloud """

        # Resolver también la máquina cuando llega como valor por defecto
        # del contexto y no está incluida explícitamente en vals.
        vals_list = [dict(vals) for vals in vals_list]
        # El campo informe admite un borrador manual al crear. Los datos
        # de generación siguen siendo exclusivos del servidor.
        for vals in vals_list:
            if any(vals.get(campo) for campo in self._sat_informe_protected_fields):
                raise ValidationError(_('Los campos de generación del informe son administrados por el sistema.'))
            vals.setdefault('informe', False)
            for campo in self._sat_informe_protected_fields:
                if campo in self._fields:
                    vals[campo] = False

        if any('maquina_id' not in vals for vals in vals_list):
            maquina_default = self.default_get(['maquina_id']).get('maquina_id')
            for vals in vals_list:
                if 'maquina_id' not in vals and maquina_default:
                    vals['maquina_id'] = maquina_default

        # ========================================
        # VALIDACIÓN PREVIA: DISPONIBILIDAD DEL TÉCNICO
        # ========================================
        for vals in vals_list:
            responsable_id = vals.get('responsable_id')
            if responsable_id:
                tecnico = self.env['res.users'].browse(responsable_id)
                if tecnico.exists():
                    self._validar_disponibilidad_tecnico_reparacion(
                        tecnico=tecnico,
                        fecha_hora=fields.Datetime.now(),
                        raise_error=True,
                    )

        # ========================================
        # VALIDACIÓN PREVIA: Verificar configuración del modelo
        # ========================================
        for vals in vals_list:
            maquina_id = vals.get('maquina_id')
            if maquina_id:
                maquina = self.env['sat.sat'].browse(maquina_id)
                if maquina and maquina.name:
                    modelo = maquina.name

                    componentes = self.env['modelo.maquina.componente'].search_count([
                        ('modelo_id', '=', modelo.id)
                    ])
                    accesorios = self.env['modelo.maquina.accesorio'].search_count([
                        ('modelo_id', '=', modelo.id)
                    ])

                    if componentes == 0 and accesorios == 0:
                        raise ValidationError(_(
                            "⚠️ Configuración Incompleta del Modelo\n\n"
                            "El modelo '%s' no tiene componentes ni accesorios configurados.\n\n"
                            "Para crear una reparación de este modelo, primero debe configurar:\n"
                            "• Componentes: Sistema de taller → Configuración → Componentes por Modelo\n"
                            "• Accesorios: Sistema de taller → Configuración → Accesorios por Modelo\n\n"
                            "Es obligatorio configurar al menos un componente o accesorio."
                        ) % modelo.name)

                    if componentes == 0:
                        raise ValidationError(_(
                            "⚠️ Modelo sin Componentes Configurados\n\n"
                            "El modelo '%s' no tiene componentes técnicos configurados.\n\n"
                            "Configure al menos los componentes básicos en:\n"
                            "Sistema de taller → Configuración → Componentes por Modelo"
                        ) % modelo.name)

                    if accesorios == 0:
                        _logger.warning(f"⚠️ Modelo {modelo.name} no tiene accesorios configurados")

        # ========================================
        # CONTINUAR CON CREACIÓN NORMAL
        # ========================================
        for vals in vals_list:
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].sudo().next_by_code('reparaciones.reparaciones') or '/'
                _logger.info("Número secuencial asignado al campo 'name': %s", vals['name'])

            # Copiar el contómetro inicial incluso cuando el formulario
            # envía el campo con False, None o una cadena vacía.
            maquina = self.env['sat.sat'].browse(
                vals.get('maquina_id') or []
            ).exists()

            if not maquina:
                raise ValidationError(_(
                    "Debe seleccionar una máquina válida para crear la reparación."
                ))

            # contometrok_id es un related editable: no enviar un valor
            # vacío que pueda borrar el contómetro real de la máquina.
            if 'contometrok_id' in vals and not self._normalizar_contometro(
                vals['contometrok_id']
            ):
                vals.pop('contometrok_id')

            if not self._normalizar_contometro(vals.get('contometro_inicial')):
                if self._normalizar_contometro(vals.get('contometrok_id')):
                    vals['contometro_inicial'] = vals['contometrok_id']
                else:
                    vals['contometro_inicial'] = maquina.contometro

            if not self._normalizar_contometro(vals.get('contometro_inicial')):
                raise ValidationError(_(
                    "La máquina con serie %s no tiene un contómetro válido. "
                    "Registre el contómetro antes de crear la reparación."
                ) % (maquina.serie_id or ''))

            _logger.info(
                "Contómetro inicial asignado: %s",
                vals.get('contometro_inicial')
            )

        try:
            records = super(Reparaciones, self).create(vals_list)
            for record in records:
                _logger.info("Registro de reparación creado exitosamente con ID: %s", record.id)

                # ----------------------------------------
                # CREAR REGISTRO DE PRUEBA AUTOMÁTICA
                # ----------------------------------------
                maquina = record.maquina_id
                if maquina:
                    def to_int(value):
                        import re
                        digits = re.sub(r'[^\d]', '', str(value or '0'))
                        return int(digits) if digits else 0

                    existe = self.env['sat.prueba.maquina'].search([
                        ('reparacion_id', '=', record.id)
                    ], limit=1)

                    if existe:
                        _logger.warning("[PRUEBA] Ya existe registro para reparación ID %s, se omite", record.id)
                    else:
                        # Validar que responsable_id exista como hr.employee
                        tecnico_id = False
                        if record.responsable_id:
                            empleado = self.env['hr.employee'].search([
                                ('id', '=', record.responsable_id.id)
                            ], limit=1)
                            if empleado:
                                tecnico_id = empleado.id
                            else:
                                _logger.warning(
                                    "[PRUEBA] responsable_id=%s no existe en hr.employee, tecnico_id quedará False",
                                    record.responsable_id.id
                                )

                        try:
                            with self.env.cr.savepoint():
                                self.env['sat.prueba.maquina'].create({
                                    'maquina_id': maquina.id,
                                    'reparacion_id': record.id,
                                    'tecnico_id': tecnico_id,
                                    'contador_inicial_total': to_int(maquina.contometro),
                                    'contador_inicial_bn': 0,
                                    'contador_inicial_color': 0,
                                    'contador_inicial_impresiones': 0,
                                    'contador_inicial_copias': 0,
                                    'contador_inicial_scanner': 0,
                                    'contador_inicial_duplex': 0,
                                    'fecha_inicio': fields.Datetime.now(),
                                })
                            _logger.info("[PRUEBA] Registro creado para reparación ID %s — tecnico_id: %s", record.id, tecnico_id)
                        except Exception as e:
                            _logger.error("[PRUEBA] Error al crear prueba para reparación ID %s: %s", record.id, str(e))
                else:
                    _logger.warning("[PRUEBA] Reparación ID %s sin máquina asociada, se omite prueba", record.id)

                # ----------------------------------------
                # CREAR CARPETA EN PCLOUD
                # ----------------------------------------
                try:
                    folder_id = record.create_folder_in_pcloud()
                    record.write({
                        'pcloud_folder_id': str(folder_id),
                        'foto_galeria_nombre': f"{record.maquina_id.name.name}_{record.serie_id or 'sin_serie'}"
                    })
                    _logger.info("Carpeta en pCloud creada o asignada correctamente para el registro ID: %s", record.id)
                except Exception as folder_error:
                    _logger.error("Error al crear la carpeta en pCloud para el registro ID %s: %s", record.id, str(folder_error))
                    raise ValidationError(_("Error al crear la carpeta en pCloud: %s") % str(folder_error))

                # ----------------------------------------
                # GENERAR CÓDIGO QR
                # ----------------------------------------
                try:
                    record.sudo().generate_qr_code()
                    _logger.info("Código QR generado correctamente para el registro ID: %s", record.id)
                except Exception as qr_error:
                    _logger.error("Error al generar el código QR para el registro ID %s: %s", record.id, str(qr_error))

                # ----------------------------------------
                # AUTO-CARGAR EVALUACIONES
                # ----------------------------------------
                try:
                    record._seed_evaluaciones_from_modelo()
                    _logger.info("Evaluaciones auto-cargadas para reparación ID: %s", record.id)
                except Exception as eval_error:
                    _logger.warning("No se pudieron auto-cargar evaluaciones para reparación ID %s: %s", record.id, str(eval_error))

            return records

        except KeyError as e:
            _logger.error("KeyError: Campo faltante o no definido - %s", str(e))
            raise ValidationError(_("Ocurrió un error al intentar crear la reparación. Verifique los campos: %s") % str(e))

        except Exception as create_error:
            _logger.error("Error durante la creación de la reparación: %s", str(create_error))
            raise
    def _seed_evaluaciones_from_modelo(self):
        """Carga automáticamente componentes y accesorios según el modelo"""
        self.ensure_one()
        
        if not self.maquina_id or not self.maquina_id.name:
            _logger.info(f"Reparación {self.id}: No tiene máquina o modelo asignado")
            return
        
        modelo = self.maquina_id.name
        _logger.info(f"Auto-cargando evaluaciones para reparación {self.id}, modelo: {modelo.name}")
        
        # ========================================
        # AUTO-CARGAR COMPONENTES
        # ========================================
        componentes_modelo = self.env['modelo.maquina.componente'].search([
            ('modelo_id', '=', modelo.id)
        ])
        
        if not componentes_modelo:
            _logger.warning(f"⚠️ Modelo {modelo.name} no tiene componentes configurados")
            return
        
        Eval = self.env['reparacion.componente.evaluacion']
        Color = self.env['color.tipo']
        componentes_creados = 0
        
        for comp_line in componentes_modelo:
            # ✅ CONVERTIR color (Selection) a color_id (Many2one)
            color_id = False
            if comp_line.color:
                # Buscar el registro de color.tipo correspondiente
                color_obj = Color.search([('code', '=', comp_line.color)], limit=1)
                if color_obj:
                    color_id = color_obj.id
                else:
                    _logger.warning(f"Color '{comp_line.color}' no encontrado en color.tipo")
            
            # Evitar duplicados
            dup_domain = [
                ('reparacion_id', '=', self.id),
                ('componente_tipo_id', '=', comp_line.tipo_id.id),
            ]
            if color_id:
                dup_domain.append(('color_id', '=', color_id))
            else:
                dup_domain.append(('color_id', '=', False))
            
            exists = Eval.search(dup_domain, limit=1)
            if exists:
                _logger.debug(f"Componente {comp_line.tipo_id.name} ({comp_line.color or 'sin color'}) ya existe, skip")
                continue
            
            # Crear evaluación
            vals = {
                'reparacion_id': self.id,
                'componente_tipo_id': comp_line.tipo_id.id,
                'color_id': color_id,
                'estado_id': comp_line.estado_sugerido_id.id if comp_line.estado_sugerido_id else False,
                'observaciones': comp_line.frase_desgaste or '',
            }
            
            try:
                Eval.create(vals)
                componentes_creados += 1
                _logger.debug(f"✓ Creado: {comp_line.tipo_id.name} ({comp_line.color or 'sin color'})")
            except Exception as e:
                _logger.error(f"Error creando evaluación para {comp_line.tipo_id.name}: {e}")
        
        _logger.info(f"✅ Creados {componentes_creados} componentes para reparación {self.id}")
        
        # ========================================
        # AUTO-CARGAR ACCESORIOS
        # ========================================
        accesorios_modelo = self.env['modelo.maquina.accesorio'].search([
            ('modelo_id', '=', modelo.id)
        ])
        
        if not accesorios_modelo:
            _logger.warning(f"⚠️ Modelo {modelo.name} no tiene accesorios configurados")
            return
        
        AccEval = self.env['reparacion.accesorio.evaluacion']
        accesorios_creados = 0
        
        for acc_line in accesorios_modelo:
            # Evitar duplicados
            exists = AccEval.search([
                ('reparacion_id', '=', self.id),
                ('tipo_id', '=', acc_line.tipo_id.id)
            ], limit=1)
            
            if exists:
                _logger.debug(f"Accesorio {acc_line.tipo_id.name} ya existe, skip")
                continue
            
            # Crear evaluación
            vals = {
                'reparacion_id': self.id,
                'tipo_id': acc_line.tipo_id.id,
                'estado_id': acc_line.estado_predeterminado_id.id if acc_line.estado_predeterminado_id else False,
                'observaciones': acc_line.nota or '',
            }
            
            try:
                AccEval.create(vals)
                accesorios_creados += 1
                _logger.debug(f"✓ Creado: {acc_line.tipo_id.name}")
            except Exception as e:
                _logger.error(f"Error creando evaluación de accesorio {acc_line.tipo_id.name}: {e}")
        
        _logger.info(f"✅ Creados {accesorios_creados} accesorios para reparación {self.id}")
        _logger.info(f"🎉 Total evaluaciones auto-cargadas: {componentes_creados + accesorios_creados}")
    # --- NUEVOS CAMPOS EN Reparaciones ---
    last_photo_sequence = fields.Integer(
    string="Última secuencia de foto",
    default=0
)
    pcloud_folder_id = fields.Char(string='pCloud Folder ID', copy=False)
    pcloud_upload_code = fields.Char(string='pCloud Upload Code', copy=False)
    pcloud_upload_expires = fields.Datetime(string='pCloud Upload Expira', copy=False)
    pcloud_upload_maxfiles = fields.Integer(string='pCloud Max Files', copy=False)
    pcloud_upload_maxspace = fields.Integer(string='pCloud Max Bytes', copy=False)

    def _ensure_pcloud_folder(self):
        """Asegura y devuelve el folder_id en pCloud para esta reparación."""
        self.ensure_one()
        # Reutiliza tu lógica existente para crear/obtener carpeta:
        folder_id = self.pcloud_folder_id
        if not folder_id:
            folder_id = str(self.create_folder_in_pcloud())  # ya tienes create_folder_in_pcloud()
            self.pcloud_folder_id = folder_id
        return int(folder_id)

    def _ensure_upload_link(self, file_count=1, total_size=10_000_000, hours_valid=3):
        """Crea o reutiliza un upload link de pCloud (code) para subir desde el browser sin exponer token."""
        self.ensure_one()
        pcloud_config = self.env['pcloud.configuracion'].sudo().search([], limit=1)
        if not pcloud_config or not pcloud_config.access_token:
            raise ValidationError("Falta configuración de pCloud o access_token.")

        # Reutilizar si sigue vigente y cubre el lote actual:
        if (self.pcloud_upload_code and self.pcloud_upload_expires and
            fields.Datetime.now() < self.pcloud_upload_expires and
            (not self.pcloud_upload_maxfiles or self.pcloud_upload_maxfiles >= file_count) and
            (not self.pcloud_upload_maxspace or self.pcloud_upload_maxspace >= total_size)):
            return {
                'code': self.pcloud_upload_code,
                'expires': self.pcloud_upload_expires,
            }

        folder_id = self._ensure_pcloud_folder()

        # Crear upload link en pCloud
        import requests
        from datetime import timedelta
        expires_dt = fields.Datetime.now() + timedelta(hours=hours_valid)

        url = f"{pcloud_config.hostname}/createuploadlink"
        params = {
            'access_token': pcloud_config.access_token,
            'folderid': folder_id,
            'comment': f"Upload desde Odoo – Reparación {self.name or self.id}",
            'expire': fields.Datetime.to_string(expires_dt),
            'maxspace': int(total_size),         # bytes
            'maxfiles': int(file_count)
        }
        resp = requests.get(url, params=params, timeout=15)
        data = resp.json()
        if resp.status_code != 200 or data.get('result') != 0:
            raise ValidationError(f"No se pudo crear upload link en pCloud: {data}")

        # Guardar para reusar
        self.write({
            'pcloud_upload_code': data.get('code'),
            'pcloud_upload_expires': expires_dt,
            'pcloud_upload_maxfiles': file_count,
            'pcloud_upload_maxspace': total_size,
        })
        return {
            'code': data.get('code'),
            'expires': expires_dt,
        }

    def create_folder_in_pcloud(self):
        """Crea una subcarpeta dentro de 'fotos_reparaciones' en pCloud."""
        pcloud_config = self.env['pcloud.configuracion'].search([], limit=1)
        if not pcloud_config or not pcloud_config.access_token:
            raise ValidationError(_("Falta la configuración de pCloud o el token de acceso."))

        fotos_reparaciones_id = self.get_or_create_folder_id('fotos_reparaciones')
        if not fotos_reparaciones_id:
            raise ValidationError(_("No se encontró ni se pudo crear la carpeta principal 'fotos_reparaciones'."))

        # Nombre seguro
        serie = self.serie_id if self.serie_id else 'sin_serie'
        maquina = self.maquina_id.name.name if self.maquina_id and self.maquina_id.name else 'sin_maquina'
        folder_name = f"{maquina}_{serie}".replace("/", "_").replace("\\", "_").strip()
        _logger.info("Intentando crear carpeta '%s' en pCloud dentro de 'fotos_reparaciones'", folder_name)

        # Verificar si ya existe
        existing_id = self.get_folder_id(folder_name, fotos_reparaciones_id)
        if existing_id:
            _logger.info("Carpeta '%s' ya existe en pCloud con ID %s", folder_name, existing_id)
            return existing_id

        # Crear la carpeta
        try:
            url = f"{pcloud_config.hostname}/createfolder"
            params = {
                'access_token': pcloud_config.access_token,
                'folderid': fotos_reparaciones_id,
                'name': folder_name
            }
            response = requests.get(url, params=params)
            result = response.json()
            _logger.info("Respuesta de pCloud al crear carpeta: %s", result)

            if result.get('result') == 0 and 'metadata' in result:
                return result['metadata']['folderid']
            elif result.get('result') == 2004:
                return self.get_folder_id(folder_name, fotos_reparaciones_id)
            else:
                raise ValidationError(_("Error al crear la carpeta '%s': %s") %
                                    (folder_name, result.get('error', 'Sin detalle')))
        except Exception as e:
            _logger.error("Error HTTP al crear carpeta en pCloud: %s", str(e))
            raise ValidationError(_("No se pudo crear la carpeta en pCloud: %s") % str(e))


    def get_folder_id(self, folder_name, parent_id):
        """Busca una carpeta por nombre dentro del folder_id especificado."""
        pcloud_config = self.env['pcloud.configuracion'].search([], limit=1)
        try:
            url = f"{pcloud_config.hostname}/listfolder"
            params = {
                'access_token': pcloud_config.access_token,
                'folderid': parent_id
            }
            response = requests.get(url, params=params)
            result = response.json()

            if result.get('result') == 0:
                for item in result['metadata'].get('contents', []):
                    if item['isfolder'] and item['name'] == folder_name:
                        return item['folderid']
            return None
        except Exception as e:
            _logger.error("Error al obtener folder ID desde pCloud: %s", str(e))
            raise ValidationError(_("No se pudo obtener folder ID de pCloud: %s") % str(e))


    def get_or_create_folder_id(self, folder_name):
        """Busca o crea una carpeta directamente en la raíz de pCloud."""
        folder_id = self.get_folder_id(folder_name, 0)
        if folder_id:
            return folder_id

        pcloud_config = self.env['pcloud.configuracion'].search([], limit=1)
        url = f"{pcloud_config.hostname}/createfolder"
        params = {
            'access_token': pcloud_config.access_token,
            'folderid': 0,
            'name': folder_name
        }
        response = requests.get(url, params=params)
        result = response.json()

        if result.get('result') == 0 and 'metadata' in result:
            return result['metadata']['folderid']
        else:
            _logger.error("Error al crear carpeta raíz '%s': %s", folder_name, result)
            return None

    def action_open_gallery(self):
        """Abre la galería de fotos asociada a esta reparación."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_url',
            'url': f'/gallery/{self.id}',
            'target': 'new',  # Abrir en una nueva pestaña
        }

    
    maquina_id = fields.Many2one('sat.sat', string='Maquina',  tracking=True )
     # Restricción SQL para evitar duplicados de serie_id
    
    _unique_serie_id = models.Constraint(
        'UNIQUE(serie_id)',
        'El número de serie ya existe.',
    )

    

    marca = fields.Char(string='Marca', related='maquina_id.marca', readonly=True, store=True)
    importacion = fields.Char(string='Importación',
                              related='maquina_id.importacion')
    nombre_proveedor = fields.Char(
        related='maquina_id.proveedor_id.name', string="Proveedor")
    nombre_maquina = fields.Char(related='maquina_id.name.name', store=True)

    
    tipo_machine = fields.Char(string='Tipo de maquina', related='maquina_id.tipo_maquina',
                               readonly=True

                               )
   
    tipo_revision = fields.Selection(related='maquina_id.tipo_revision', readonly=True,store=True)
    ubicacion_id = fields.Selection(related='maquina_id.ubicacion_id', readonly=True, store=True)
    prioridad = fields.Selection(related='maquina_id.prioridad',readonly=True,store=True)

    
    estado_id = fields.Selection(
        string='Estado de revisión',
        related='maquina_id.estado_ventas_id',
        readonly=False,
        store=True,
    )

    serie_id = fields.Char(string='Serie', related='maquina_id.serie_id', readonly=False, store=True )
    # Campos de estado físico exterior
    tapas_id = fields.Selection([
        ('blancas', 'Carcasa Original Color Blanco - Todo el Contorno en Buen Estado'),
        ('amarillas', 'Carcasa Color Amarillo por Desgaste - Todo el Contorno Afectado'),
        ('rotas', 'Carcasa con Daños o Roturas en Alguna Sección del Contorno'),
        ('le_faltan', 'Carcasa con Piezas Faltantes en el Contorno'),
        ('no_aplica', 'Evaluación de Carcasa No Aplicable')
    ], string='Estado General de la Carcasa', tracking=True)

    panel_id = fields.Selection([
        ('blanco', 'Panel de Control Color Blanco Original Sin Desgaste'),
        ('amarillo', 'Panel de Control Amarillento por Uso y Exposición'),
        ('no_aplica', 'Evaluación de Panel No Aplicable')
    ], string='Estado del Panel de Control', tracking=True)

    # Componentes básicos y accesorios
    lct_id = fields.Selection([
        ('si', 'Bandeja LCT Presente y en Condiciones Operativas'),
        ('no', 'Bandeja LCT No Instalada o Faltante')
    ], string='Bandeja de Alta Capacidad (LCT)', tracking=True)

    ot_id = fields.Selection([
        ('si', 'Bandeja de Salida OT Instalada y Funcional'),
        ('no', 'Bandeja de Salida OT No Presente')
    ], string='Estado Bandeja de Salida OT', tracking=True)

    hdd_id = fields.Selection([
        ('si', 'Disco Duro Interno Instalado y Operativo'),
        ('no', 'Sin Disco Duro Interno Instalado')
    ], string='Estado del Disco Duro', tracking=True)

    
    tipo_id = fields.Selection(
        string='Tipo de Sistema Multifuncional',
        related='maquina_id.tipo_id',
        readonly=True
    )


    tray_id = fields.Char("Número Total de Bandejas de Papel Instaladas", tracking=True)

    # Componentes de alimentación de documentos
    adf_simple_id = fields.Selection([
        ("si", "Alimentador de Documentos Simple Instalado y Funcional"),
        ("no", "Sin Alimentador de Documentos Simple")
    ], string="Alimentador Automático Simple", tracking=True)

    adf_dual_id = fields.Selection([
        ("si", "Alimentador Dual Scan Instalado y Operativo"),
        ("no", "Sin Sistema de Escaneo Dual")
    ], string="Alimentador Automático Doble Cara", tracking=True)
    # Sistemas de finalizado y accesorios
    finalizador_interno_id = fields.Selection([
        ("si", "Finalizador Interno Instalado y en Funcionamiento"),
        ("no", "Sin Finalizador Interno")
    ], string="Sistema de Finalizado Interno", tracking=True)

    finalizador_externo_id = fields.Selection([
        ("si", "Finalizador Externo Instalado y en Funcionamiento"),
        ("no", "Sin Finalizador Externo")
    ], string="Sistema de Finalizado Externo", tracking=True)

    mueble_id = fields.Selection([
        ("si", "Mueble Base Original Instalado y Estable"),
        ("no", "Sin Mueble Base")
    ], string="Estado del Mueble Base", tracking=True)

    # Tipos de panel y conectividad
    panel_smart_id = fields.Selection([
        ("si", "Panel Smart Touch Instalado y Respondiendo"),
        ("no", "Sin Panel Smart Touch")
    ], string="Panel Táctil Inteligente", tracking=True)

    panel_normal_id = fields.Selection([
        ("si", "Panel LCD Estándar Instalado y Funcionando"),
        ("no", "Sin Panel LCD Estándar")
    ], string="Panel LCD Básico", tracking=True)

    wi_fi_id = fields.Selection([
        ("si", "Módulo Wi-Fi Instalado y Conectando"),
        ("no", "Sin Capacidad Wi-Fi")
    ], string="Conectividad Inalámbrica", tracking=True)

    cable_poder_id = fields.Selection([
        ("si", "Cable de Alimentación Original en Buen Estado"),
        ("no", "Cable de Alimentación Ausente")
    ], string="Cable de Alimentación Principal", tracking=True)
    # Estado de tóners y consumibles
    toner_black_id = fields.Selection([
        ("nuevo", "Tóner Negro Nuevo - Capacidad al 100%"),
        ("regular", "Tóner Negro en Uso - Aproximadamente 50%"),
        ("bajo", "Tóner Negro en Uso - Aproximadamente 25%"),
        ("vacio", "Tóner Negro Agotado - 0% Restante"),
        ("sin_botella", "Contenedor de Tóner Negro No Instalado")
    ], string="Estado Tóner Negro", tracking=True)

    toner_magenta_id = fields.Selection([
        ("nuevo", "Tóner Magenta Nuevo - Capacidad al 100%"),
        ("regular", "Tóner Magenta en Uso - Aproximadamente 50%"),
        ("bajo", "Tóner Magenta en Uso - Aproximadamente 25%"),
        ("vacio", "Tóner Magenta Agotado - 0% Restante"),
        ("sin_botella", "Contenedor de Tóner Magenta No Instalado"),
        ("no_aplica", "Tóner Magenta No Aplica en Este Modelo")
    ], string="Estado Tóner Magenta", tracking=True)

    toner_cyan_id = fields.Selection([
        ("nuevo", "Tóner Cyan Nuevo - Capacidad al 100%"),
        ("regular", "Tóner Cyan en Uso - Aproximadamente 50%"),
        ("bajo", "Tóner Cyan en Uso - Aproximadamente 25%"),
        ("vacio", "Tóner Cyan Agotado - 0% Restante"),
        ("sin_botella", "Contenedor de Tóner Cyan No Instalado"),
        ("no_aplica", "Tóner Cyan No Aplica en Este Modelo")
    ], string="Estado Tóner Cyan", tracking=True)

    toner_yellow_id = fields.Selection([
        ("nuevo", "Tóner Amarillo Nuevo - Capacidad al 100%"),
        ("regular", "Tóner Amarillo en Uso - Aproximadamente 50%"),
        ("bajo", "Tóner Amarillo en Uso - Aproximadamente 25%"),
        ("vacio", "Tóner Amarillo Agotado - 0% Restante"),
        ("sin_botella", "Contenedor de Tóner Amarillo No Instalado"),
        ("no_aplica", "Tóner Amarillo No Aplica en Este Modelo")
    ], string="Estado Tóner Amarillo", tracking=True)
    # Estado de funciones principales
    copia_id = fields.Selection([
        ("correcto", "Función de Copiado Funcionando Correctamente"),
        ("sin_probar", "Función de Copiado Sin Verificación"),
        ("falla", "Función de Copiado Presenta Errores")
    ], string="Funcionalidad de Copiado", tracking=True)

    impresion_id = fields.Selection([
        ("correcto", "Función de Impresión en Red Operativa"),
        ("sin_probar", "Función de Impresión Sin Verificación"),
        ("falla", "Función de Impresión con Errores"),
        ("no_aplica", "Función de Impresión No Disponible")
    ], string="Funcionalidad de Impresión", tracking=True)

    impresion_usb_id = fields.Selection([
        ("correcto", "Impresión desde USB Funcionando"),
        ("sin_probar", "Impresión USB Sin Verificación"),
        ("falla", "Impresión USB con Errores"),
        ("no_aplica", "Impresión USB No Disponible")
    ], string="Funcionalidad Impresión USB", tracking=True)

    # Funcionalidades de escaneo
    scaner_smb_id = fields.Selection([
        ("correcto", "Escaneo a Carpeta de Red Funcionando"),
        ("sin_probar", "Escaneo a Red Sin Verificación"),
        ("falla", "Escaneo a Red con Errores"),
        ("no_aplica", "Escaneo a Red No Disponible")
    ], string="Funcionalidad Escaneo a Red", tracking=True)

    scaner_usb_id = fields.Selection([
        ("correcto", "Escaneo a USB Funcionando"),
        ("sin_probar", "Escaneo a USB Sin Verificación"),
        ("falla", "Escaneo a USB con Errores"),
        ("no_aplica", "Escaneo a USB No Disponible")
    ], string="Funcionalidad Escaneo a USB", tracking=True)

    scaner_ftp_id = fields.Selection([
        ("correcto", "Escaneo a FTP Funcionando"),
        ("sin_probar", "Escaneo a FTP Sin Verificación"),
        ("falla", "Escaneo a FTP con Errores"),
        ("no_aplica", "Escaneo a FTP No Disponible")
    ], string="Funcionalidad Escaneo a FTP", tracking=True)

    scaner_mail_id = fields.Selection([
        ("correcto", "Escaneo a Email Funcionando"),
        ("sin_probar", "Escaneo a Email Sin Verificación"),
        ("falla", "Escaneo a Email con Errores"),
        ("no_aplica", "Escaneo a Email No Disponible")
    ], string="Funcionalidad Escaneo a Email", tracking=True)
    # Estado de bandejas y alimentador
    adf_id = fields.Selection([
        ("sin_revisar", "ADF Pendiente de Revisión Técnica"),
        ("mantenimiento", "ADF Necesita Mantenimiento Preventivo"),
        ("cambio_de_repuestos", "ADF Requiere Reemplazo de Componentes"),
        ("revisado", "ADF Verificado y Funcionando"),
        ("no_aplica", "ADF No Presente en Este Modelo")
    ], string="Estado del Alimentador Automático", tracking=True)

    tray1_id = fields.Selection([
        ("sin_revisar", "Bandeja 1 Pendiente de Revisión"),
        ("revisado", "Bandeja 1 Verificada y Operativa")
    ], string="Estado Bandeja Principal", tracking=True)

    tray2_id = fields.Selection([
        ("sin_revisar", "Bandeja 2 Pendiente de Revisión"),
        ("revisado", "Bandeja 2 Verificada y Operativa"),
        ("no_aplica", "Bandeja 2 No Instalada")
    ], string="Estado Segunda Bandeja", tracking=True)

    tray3_id = fields.Selection([
        ("sin_revisar", "Bandeja 3 Pendiente de Revisión"),
        ("revisado", "Bandeja 3 Verificada y Operativa"),
        ("no_aplica", "Bandeja 3 No Instalada")
    ], string="Estado Tercera Bandeja", tracking=True)

    tray4_id = fields.Selection([
        ("sin_revisar", "Bandeja 4 Pendiente de Revisión"),
        ("revisado", "Bandeja 4 Verificada y Operativa"),
        ("no_aplica", "Bandeja 4 No Instalada")
    ], string="Estado Cuarta Bandeja", tracking=True)

    bypass_id = fields.Selection([
        ("sin_revisar", "Bypass Pendiente de Revisión"),
        ("revisado", "Bypass Verificado y Operativo"),
        ("no_aplica", "Bypass No Instalado")
    ], string="Estado Bandeja Bypass", tracking=True)

    finalizador_id = fields.Selection([
        ("sin_revisar", "Finalizador Pendiente de Revisión"),
        ("revisado", "Finalizador Verificado y Operativo"),
        ("no_aplica", "Sin Sistema de Finalizado")
    ], string="Estado Sistema Finalizador", tracking=True)
    # Unidades de imagen y developers negro
    black_id = fields.Selection([
        ('requiere_cambio', 'Unidad de Imagen Negro Requiere Reemplazo Urgente'),
        ('nuevo', 'Unidad de Imagen Negro Nueva - 100% Vida Útil'),
        ('regular', 'Unidad de Imagen Negro con Desgaste Normal - 50% Vida Útil'),
        ('gastada_pero_puede_trabajar', 'Unidad de Imagen Negro Desgastada pero Funcional - 25% Vida Útil')
    ], string="Estado Unidad de Imagen Negro", tracking=True)

    developerk_id = fields.Selection([
        ('requiere_cambio', 'Developer Negro Requiere Reemplazo Urgente'),
        ('nuevo', 'Developer Negro Nuevo - 100% Rendimiento'),
        ('regular', 'Developer Negro con Desgaste Normal - 50% Rendimiento'),
        ('gastada_pero_puede_trabajar', 'Developer Negro Desgastado pero Funcional - 25% Rendimiento')
    ], string="Estado Developer Negro", tracking=True)

    # Unidades de imagen y developers magenta
    magenta_id = fields.Selection([
        ('requiere_cambio', 'Unidad de Imagen Magenta Requiere Reemplazo Urgente'),
        ('no_aplica', 'No Aplica en Modelo Monocromático'),
        ('nuevo', 'Unidad de Imagen Magenta Nueva - 100% Vida Útil'),
        ('regular', 'Unidad de Imagen Magenta con Desgaste Normal - 50% Vida Útil'),
        ('gastada_pero_puede_trabajar', 'Unidad de Imagen Magenta Desgastada pero Funcional - 25% Vida Útil')
    ], string="Estado Unidad de Imagen Magenta", tracking=True)

    developerm_id = fields.Selection([
        ('requiere_cambio', 'Developer Magenta Requiere Reemplazo Urgente'),
        ('no_aplica', 'No Aplica en Modelo Monocromático'),
        ('nuevo', 'Developer Magenta Nuevo - 100% Rendimiento'),
        ('regular', 'Developer Magenta con Desgaste Normal - 50% Rendimiento'),
        ('gastada_pero_puede_trabajar', 'Developer Magenta Desgastado pero Funcional - 25% Rendimiento')
    ], string="Estado Developer Magenta", tracking=True)

    # Unidades de imagen y developers cyan
    cyan_id = fields.Selection([
        ('requiere_cambio', 'Unidad de Imagen Cyan Requiere Reemplazo Urgente'),
        ('no_aplica', 'No Aplica en Modelo Monocromático'),
        ('nuevo', 'Unidad de Imagen Cyan Nueva - 100% Vida Útil'),
        ('regular', 'Unidad de Imagen Cyan con Desgaste Normal - 50% Vida Útil'),
        ('gastada_pero_puede_trabajar', 'Unidad de Imagen Cyan Desgastada pero Funcional - 25% Vida Útil')
    ], string="Estado Unidad de Imagen Cyan", tracking=True)

    developerc_id = fields.Selection([
        ('requiere_cambio', 'Developer Cyan Requiere Reemplazo Urgente'),
        ('no_aplica', 'No Aplica en Modelo Monocromático'),
        ('nuevo', 'Developer Cyan Nuevo - 100% Rendimiento'),
        ('regular', 'Developer Cyan con Desgaste Normal - 50% Rendimiento'),
        ('gastada_pero_puede_trabajar', 'Developer Cyan Desgastado pero Funcional - 25% Rendimiento')
    ], string="Estado Developer Cyan", tracking=True)

    # Unidades de imagen y developers amarillo
    yellow_id = fields.Selection([
        ('requiere_cambio', 'Unidad de Imagen Amarillo Requiere Reemplazo Urgente'),
        ('no_aplica', 'No Aplica en Modelo Monocromático'),
        ('nuevo', 'Unidad de Imagen Amarillo Nueva - 100% Vida Útil'),
        ('regular', 'Unidad de Imagen Amarillo con Desgaste Normal - 50% Vida Útil'),
        ('gastada_pero_puede_trabajar', 'Unidad de Imagen Amarillo Desgastada pero Funcional - 25% Vida Útil')
    ], string="Estado Unidad de Imagen Amarillo", tracking=True)

    developery_id = fields.Selection([
        ('requiere_cambio', 'Developer Amarillo Requiere Reemplazo Urgente'),
        ('no_aplica', 'No Aplica en Modelo Monocromático'),
        ('nuevo', 'Developer Amarillo Nuevo - 100% Rendimiento'),
        ('regular', 'Developer Amarillo con Desgaste Normal - 50% Rendimiento'),
        ('gastada_pero_puede_trabajar', 'Developer Amarillo Desgastado pero Funcional - 25% Rendimiento')
    ], string="Estado Developer Amarillo", tracking=True)
    calidad_id = fields.Selection([
        ('buena', 'Calidad buena - Sin defectos visibles'),
        ('regular', 'Calidad regular - Presenta desgaste, pero puede trabajar'),
        ('mala', 'Calidad mala - Requiere reparación o cambio de piezas'),
        ('sin_probar', 'Sin evaluar - Pendiente de evaluación'),
    ], string='Calidad de Imagen', tracking=True,
       help='Clasificación técnico-comercial según las piezas relacionadas con la imagen. '
            'No equivale a una autorización de entrega.')

    def _obtener_diagnostico_calidad(self):
        """Una sola fuente de reglas y motivos para el formulario y el informe."""
        self.ensure_one()
        grupos = {k: [] for k in (
            'criticos', 'moderados', 'favorables', 'pendientes',
            'no_aplica', 'excluidos',
        )}
        favorables = {'nuevo', 'correcto', 'revisado'}
        moderados = {'regular', 'mantenimiento', 'gastada_pero_puede_trabajar'}
        criticos = {'requiere_cambio', 'falla'}
        motivos_pendientes = {
            '': _('Falta seleccionar el estado'),
            'sin_revisar': _('Falta revisar el componente'),
            'sin_probar': _('Falta probar el componente'),
            'no_instalado': _('Componente no instalado; verificar si corresponde No aplica'),
        }
        configurados = 0
        for e in self.evaluacion_ids:
            tipo = e.componente_tipo_id
            estado = (e.estado_id.code or '').strip().lower()
            nombre = tipo.name or _('Componente sin tipo')
            if e.color_id:
                nombre += ' (%s)' % e.color_id.name
            detalle = '%s: %s' % (nombre, e.estado_id.name or _('Sin estado'))
            if not tipo.afecta_calidad:
                grupos['excluidos'].append('%s [%s]' % (nombre, tipo.code or '-'))
                continue
            configurados += 1
            if estado == 'no_aplica':
                grupos['no_aplica'].append(detalle)
            elif estado in criticos:
                grupos['criticos'].append(detalle)
            elif estado in moderados:
                grupos['moderados'].append(detalle)
            elif estado in favorables:
                grupos['favorables'].append(detalle)
            else:
                motivo = motivos_pendientes.get(estado) or (
                    _('Código de estado no reconocido: %s') % estado
                )
                grupos['pendientes'].append('%s — %s' % (detalle, motivo))

        # Mantener la prioridad acordada: crítico > pendiente > desgaste > correcto.
        if grupos['criticos']:
            calidad = 'mala'
        elif grupos['pendientes'] or not (grupos['favorables'] or grupos['moderados']):
            calidad = 'sin_probar'
        elif grupos['moderados']:
            calidad = 'regular'
        else:
            calidad = 'buena'
        grupos.update(calidad=calidad, configurados=configurados,
                      total=len(self.evaluacion_ids))
        _logger.info(
            '[CALIDAD] Reparacion=%s total=%s configurados=%s calidad=%s '
            'criticos=%s moderados=%s pendientes=%s excluidos=%s',
            self.id, grupos['total'], configurados, calidad,
            grupos['criticos'], grupos['moderados'], grupos['pendientes'],
            grupos['excluidos'],
        )
        return grupos

    def _obtener_calidades_permitidas(self):
        self.ensure_one()
        return [self._obtener_diagnostico_calidad()['calidad']]

    def _obtener_detalle_calidad(self, diagnostico=None):
        self.ensure_one()
        d = diagnostico if diagnostico is not None else self._obtener_diagnostico_calidad()
        etiquetas = dict(self._fields['calidad_id'].selection)
        lineas = [
            _('Calidad seleccionada: %s') % etiquetas.get(self.calidad_id, _('Sin evaluar')),
            _('Calidad requerida: %s') % etiquetas[d['calidad']],
        ]
        if not d['total']:
            lineas.extend(['', _('Faltan todas las evaluaciones de componentes de esta reparación.')])
        elif not d['configurados']:
            lineas.extend(['', _('Ningún componente tiene activado el campo Afecta la calidad de imagen.'),
                           _('Revise el catálogo de tipos de componentes. Códigos encontrados:')])
            lineas.extend('• ' + x for x in d['excluidos'])
        elif not any(d[k] for k in ('criticos', 'moderados', 'favorables', 'pendientes')):
            lineas.extend(['', _('Todos los componentes de calidad están marcados como No aplica.')])
            lineas.extend('• ' + x for x in d['no_aplica'])
        for clave, titulo in (
            ('criticos', _('Piezas que requieren cambio o presentan falla:')),
            ('pendientes', _('Evaluaciones pendientes o estados no reconocidos:')),
            ('moderados', _('Piezas con desgaste, estado regular o mantenimiento:')),
        ):
            if d[clave]:
                lineas.extend(['', titulo])
                lineas.extend('• ' + x for x in d[clave])
        if d['calidad'] == 'buena':
            lineas.extend(['', _('Piezas evaluadas sin observaciones de calidad:')])
            lineas.extend('• ' + x for x in d['favorables'])
        if not self.calidad_id:
            lineas.extend(['', _('Falta seleccionar la calidad en el formulario.')])
        if d['calidad'] == 'sin_probar':
            lineas.extend(['', _('Complete las evaluaciones o corrija la configuración antes de generar el informe.')])
        elif self.calidad_id != d['calidad']:
            lineas.extend(['', _('Seleccione la calidad requerida o corrija la evaluación técnica.')])
        elif d['pendientes']:
            lineas.extend(['', _('Complete también las evaluaciones pendientes antes de generar el informe.')])
        return '\n'.join(lineas)

    def _validar_coherencia_calidad(self):
        for rec in self:
            d = rec._obtener_diagnostico_calidad()
            if (d['calidad'] == 'sin_probar' or d['pendientes']
                    or rec.calidad_id != d['calidad']):
                mensaje = rec._obtener_detalle_calidad(d)
                _logger.warning('[CALIDAD-DETALLE] Reparacion=%s %s', rec.id, mensaje)
                raise ValidationError(mensaje)

    @api.onchange('calidad_id', 'evaluacion_ids')
    def _onchange_coherencia_calidad(self):
        for rec in self:
            d = rec._obtener_diagnostico_calidad()
            if rec.calidad_id and (rec.calidad_id != d['calidad'] or d['pendientes']):
                mensaje = rec._obtener_detalle_calidad(d)
                _logger.info('[CALIDAD-DETALLE] Reparacion=%s %s', rec.id, mensaje)
                return {'warning': {
                    'title': _('Calidad incompatible') if rec.calidad_id != d['calidad'] else _('Evaluación de calidad incompleta'),
                    'message': mensaje,
                }}

    # Sistema óptico y transfer
    optico_id = fields.Selection([
        ("sin_revisar", "Sistema Óptico Pendiente de Revisión Técnica"),
        ("mantenimiento", "Sistema Óptico Requiere Limpieza y Mantenimiento"),
        ("revisado", "Sistema Óptico Revisado y Calibrado Correctamente")
    ], string="Estado Sistema Óptico", tracking=True)

    transfer_id = fields.Selection([
        ('requiere_cambio', 'Banda de Transferencia Requiere Reemplazo Urgente'),
        ('no_aplica', 'No Aplica en Este Modelo'),
        ('nuevo', 'Banda de Transferencia Nueva - 100% Vida Útil'),
        ('regular', 'Banda de Transferencia con Desgaste Normal - 50% Vida Útil'),
        ('gastada_pero_puede_trabajar', 'Banda de Transferencia Desgastada pero Operativa - 25% Vida Útil')
    ], string="Estado Banda de Transferencia", tracking=True)
    calor_id = fields.Selection([
        ('requiere_cambio', 'Rodillo de Calor Requiere Reemplazo Urgente'),
        ('no_aplica', 'No Aplica en Este Modelo'),
        ('nuevo', 'Rodillo de Calor Nuevo - 100% Vida Útil'),
        ('regular', 'Rodillo de Calor con Desgaste Normal - 50% Vida Útil'),
        ('gastada_pero_puede_trabajar', 'Rodillo de Calor Desgastado pero Operativo - 25% Vida Útil')
    ], string="Estado Rodillo de Calor", tracking=True)
    tacho_id = fields.Selection([
        ("si", "Contenedor de Residuos Instalado y en Buen Estado"),
        ("no", "Contenedor de Residuos Faltante o Dañado"),
        ("no_aplica", "No Requiere Contenedor de Residuos")
    ], string="Estado Contenedor de Residuos de Tóner", tracking=True)
    fusora_id = fields.Selection([
        ('requiere_cambio', 'Faja Fusora Requiere Reemplazo Inmediato'),
        ('nuevo', 'Faja Fusora Nueva'),
        ('regular', 'Faja Fusora en Estado Regular'),
        ('gastada_pero_puede_trabajar', 'Faja Fusora Desgastada pero Operativa'),
        ("no_aplica", "No Aplica")
    ], string="Estado Faja Fusora", tracking=True)
    rodillo_id = fields.Selection([
        ('requiere_cambio', 'Rodillo de Presión Requiere Reemplazo Inmediato'),
        ('nuevo', 'Rodillo de Presión Nuevo'),
        ('regular', 'Rodillo de Presión Estado Regular'),
        ('gastada_pero_puede_trabajar', 'Rodillo de Presión Desgastado pero Operativo'),
        ("no_aplica", "No Aplica")
    ], string="Estado Rodillo de Presión", tracking=True)

    foto_problema = fields.Binary(related='maquina_id.foto_problema', string="Foto de problema")
    # Campo de descripción
    informe = fields.Html(string='Descripción Detallada de la Revisión', copy=False)
    informe_editado = fields.Boolean(
        string='Informe editado', readonly=True, default=False, copy=False,
    )
    informe_fecha_edicion = fields.Datetime(
        string='Última edición del informe', readonly=True, copy=False,
    )
    informe_editado_por_id = fields.Many2one(
        'res.users', string='Informe editado por', readonly=True, copy=False,
    )
    contometrok_id = fields.Char(string="Contometro", related='maquina_id.contometro', readonly=False, store=True,  tracking=True)
    contometro_inicial = fields.Char(string="Contometro Inicial", tracking=True )
    responsable_id = fields.Many2one( 'res.users', string='Responsable', tracking=True )
    nombre_responsable  = fields.Char(related='responsable_id.name', string='Nombre responsable',store=True )
    cliente_id = fields.Many2one('res.partner', string='Cliente', related='maquina_id.cliente_id', readonly=True, store=True, tracking=True)
    
    falla_proveedor = fields.Html(string="Descripción")
    falla_ventas = fields.Text(string='Descripción',related='maquina_id.descripcion',readonly=False, store=True)
    responsable_mobile_clean = fields.Char(string='Número de celular (limpio)', compute='_compute_responsable_mobile_clean', store=True )
    asesora_id  = fields.Char(related='maquina_id.asesora_id',string='Asesora')
    
    fecha_finalizacion = fields.Datetime(string='Fecha de Finalización', readonly=True, store=True)

    

   
    asesora_mobile_clean = fields.Char(
        string='Número de celular asesora (limpio)',
        compute='_compute_asesora_mobile_clean',
        store=True
    )

   
    
    @api.depends('maquina_id.cliente_id.asesora_id.phone')
    def _compute_asesora_mobile_clean(self):
        for record in self:
            asesora = record.maquina_id.cliente_id.asesora_id
            phone = asesora.phone or ''

            if phone:
                # Conservar solo números
                phone = ''.join(
                    char for char in phone
                    if char.isdigit()
                )

                # Eliminar prefijo internacional 00
                if phone.startswith('00'):
                    phone = phone[2:]

                # Agregar código de Perú
                if phone and not phone.startswith('51'):
                    phone = '51' + phone

                record.asesora_mobile_clean = phone
            else:
                record.asesora_mobile_clean = ''


    solicitudes_parte_tecnico_ids = fields.One2many(
    'solicitud.parte.tecnico', 'reparacion_id', string='Solicitudes de Partes Técnico')

    def action_solicitar_parte(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Solicitar Parte',
            'res_model': 'solicitud.parte.tecnico.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_reparacion_id': self.id},
        }
    qr_code_ventas = fields.Binary(string='QR Code Relacionado', related='maquina_id.qr_image', readonly=True)
    

    qr_image = fields.Binary("QR Image", compute="generate_qr_code", attachment=True, store=True)
    qr_url = fields.Char("QR URL", compute="generate_qr_code", store=True)

    @api.depends('name')
    def generate_qr_code(self):
        for record in self:
            try:
                _logger.info("Generating QR code for record ID: %s", record.id)
                url = self.generate_record_url(record)
                _logger.info("Generated URL for record ID %s: %s", record.id, url)
                record.qr_url = url

                if not url:
                    _logger.error("No URL generated for record %s", record.id)
                    continue

                qr = qrcode.QRCode(
                    version=1,
                    error_correction=qrcode.constants.ERROR_CORRECT_L,
                    box_size=10,
                    border=4
                )
                qr.add_data(url)
                qr.make(fit=True)

                img = qr.make_image(fill_color="black", back_color="white")
                temp = BytesIO()
                img.save(temp, format="PNG")
                temp.seek(0)
                qr_base64 = base64.b64encode(temp.read()).decode('utf-8')
                record.qr_image = qr_base64

                _logger.info("QR code generated and stored for record %s", record.id)

            except Exception as e:
                _logger.error("Error generating QR code for record %s: %s", record.id, str(e))

    @api.model
    def generate_record_url(self, record):
        """Genera la URL completa para acceder al registro"""
        try:
            base_url = self.get_base_url()
            action_id = self.env.ref('sat.action_reparaciones_window').id
            menu_id = self.env.ref('sat.reparaciones').id
            url = f"{base_url}/web#id={record.id}&view_type=form&model=reparaciones.reparaciones&action={action_id}&menu_id={menu_id}"
            return url
        except Exception as e:
            _logger.error("Error generating URL: %s", str(e))
            return ""

    def action_generate_qr_for_all(self):
        all_records = self.search([])
        for record in all_records:
            record.generate_qr_code()
        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }
    
          
                
    
            
    def write(self, vals):
        vals = dict(vals or {})
        # El contexto privado se establece exclusivamente al guardar el
        # resultado del generador en reparaciones_informe.py.
        generacion_interna = (
            self.env.context.get('_sat_informe_write_token')
            is self._sat_informe_write_token
        )
        if not generacion_interna:
            campos_protegidos = self._sat_informe_protected_fields.intersection(vals)
            # Los modelos de evaluación pueden marcar el informe pendiente de
            # regenerar. Marcarlo desactualizado no concede autorización.
            if vals.get('informe_desactualizado') is True:
                campos_protegidos = campos_protegidos - {'informe_desactualizado'}
            if campos_protegidos:
                raise ValidationError(_(
                    'Los datos de generación y auditoría del informe no pueden '
                    'modificarse manualmente.'
                ))

            # Si se modifica información usada en la introducción o calidad,
            # el informe existente queda desactualizado. No se invalida
            # simplemente por reenviar el mismo valor desde un controlador.
            datos_modificados = self.filtered(
                lambda rec: rec.informe_generado and (
                    ('observaciones_tecnico' in vals and
                     rec._rep__html_to_text(vals['observaciones_tecnico']) !=
                     rec._rep__html_to_text(rec.observaciones_tecnico))
                    or ('calidad_id' in vals and
                        (vals['calidad_id'] or False) != (rec.calidad_id or False))
                    or ('maquina_id' in vals and
                        (vals['maquina_id'] or False) != (rec.maquina_id.id or False))
                )
            )

            if 'informe' in vals:
                # Separar borradores e informes generados en escrituras masivas:
                # la auditoría de edición solo corresponde al segundo grupo.
                generados = self.filtered(lambda rec: rec.informe_generado)
                borradores = self - generados
                if generados and borradores:
                    generados.write(dict(vals))
                    borradores.write(dict(vals))
                    return True

                # Algunos controladores reenvían el informe sin modificarlo.
                # No bloquear esa actualización ni registrar una edición falsa.
                modificados = self.filtered(
                    lambda rec: (vals['informe'] or False) != (rec.informe or False)
                )
                if not modificados:
                    vals.pop('informe')
                else:
                    if self._rep__html_is_empty(vals['informe']) and all(
                        not rec.informe_generado and rec._rep__html_is_empty(rec.informe)
                        for rec in modificados
                    ):
                        # No existe informe todavía: el editor puede enviar HTML vacío.
                        vals.pop('informe')
                    else:
                        for rec in modificados:
                            if rec.estado_id in ('finalizado', 'entregada'):
                                raise ValidationError(_('No puede editar el informe de una reparación finalizada o entregada.'))
                            if not rec.informe_generado:
                                # El texto manual es un borrador, no un informe
                                # generado. Los informes automáticos anteriores
                                # deben regenerarse para incorporarlos al flujo.
                                if (rec.informe_original or rec.informe_generado_por_ia
                                        or rec._rep__is_autogen_informe()):
                                    raise ValidationError(_('Genere el informe técnico antes de editar un informe automático anterior.'))
                                continue
                            if (rec.informe_desactualizado or rec in datos_modificados
                                    or vals.get('informe_desactualizado')):
                                raise ValidationError(_('El informe está desactualizado. Regénere el informe antes de editarlo.'))
                            if rec._rep__html_is_empty(vals['informe']):
                                raise ValidationError(_('El informe técnico no puede quedar vacío.'))
                        # Mantener el original generado intacto. El borrador
                        # no crea datos de edición de un informe generado.
                        if generados:
                            vals['informe_editado'] = True
                            vals['informe_fecha_edicion'] = fields.Datetime.now()
                            vals['informe_editado_por_id'] = self.env.user.id
            if datos_modificados:
                vals['informe_desactualizado'] = True

        # ============================================================
        # VALIDAR CAMBIO DE RESPONSABLE
        # ============================================================
        if 'responsable_id' in vals and vals.get('responsable_id'):
            nuevo_tecnico = self.env['res.users'].browse(vals['responsable_id'])

            if nuevo_tecnico.exists():
                for rec in self:
                    responsable_actual_id = rec.responsable_id.id if rec.responsable_id else False

                    # Validar únicamente cuando realmente se asigna o cambia técnico.
                    # Así un técnico que entra en permiso no queda impedido de guardar
                    # avances de una reparación que ya tenía asignada previamente.
                    if responsable_actual_id != nuevo_tecnico.id:
                        rec._validar_disponibilidad_tecnico_reparacion(
                            tecnico=nuevo_tecnico,
                            fecha_hora=fields.Datetime.now(),
                            raise_error=True,
                        )

        finalizado = vals.get('estado_id') == 'finalizado'
        a_finalizar = self.filtered(lambda rec: rec.estado_id != 'finalizado') if finalizado else self.browse()
        if finalizado:
            for rec in self:
                if rec.estado_id == 'en_revision':
                    vals['fecha_finalizacion'] = fields.Datetime.now()

        res = super(Reparaciones, self).write(vals)

        if a_finalizar:
            a_finalizar._validar_coherencia_calidad()
            for rec in a_finalizar:
                rec._validar_campos_basicos()
                rec._validar_evaluaciones_componentes()
                rec._validar_evaluaciones_accesorios()

        if 'falla_proveedor' in vals:
            for rec in self:
                existing_record = rec.env['fallas'].search([
                    ('name', '=', rec.maquina_id.invoice),
                    ('modelo_id', '=', rec.maquina_id.name.name),
                    ('importacion', '=', rec.maquina_id.importacion),
                    ('proveedor_id', '=', rec.maquina_id.proveedor_id.name),
                    ('marca', '=', rec.maquina_id.marca),
                    ('serie', '=', rec.maquina_id.serie_id),
                    ('usuario_id', '=', rec.responsable_id.name),
                ], limit=1)
                if existing_record:
                    existing_record.write({
                        'descripcion': rec.falla_proveedor,
                        'foto': rec.foto_problema,  # Agregamos el campo foto
                    })
                else:
                    rec.env['fallas'].create({
                        'descripcion': rec.falla_proveedor,
                        'name': rec.maquina_id.invoice,
                        'modelo_id': rec.maquina_id.name.name,
                        'importacion': rec.maquina_id.importacion,
                        'proveedor_id': rec.maquina_id.proveedor_id.name,
                        'marca': rec.maquina_id.marca,
                        'serie': rec.maquina_id.serie_id,
                        'usuario_id': rec.responsable_id.name,
                        'foto': rec.foto_problema,  # Agregamos el campo foto
                    })

        return res
        

  
    def generate_pdf_report_url(self):
        # Obtener el reporte
        report = self.env.ref('sat.report_reparaciones_ventas')
        
        if not report:
            raise UserError("No se encontró el reporte especificado.")
        
        # Obtener la URL base
        base_url = self.env['ir.config_parameter'].sudo().get_param('web.base.url')
        
        # Generar la URL del PDF
        pdf_url = f"{base_url}/report/pdf/sat.report_reparaciones_ventas/{self.id}?cid=1"

        return pdf_url


    

    autorizacion_cambio_digitos = fields.Boolean(related='maquina_id.autorizacion_cambio_digitos',readonly=False, string="Autorización de Modificación")
            
    
    autenticacion_correcta = fields.Boolean(string="Autenticación Correcta", default=False)
    def get_base_url(self):
        """Obtener la URL base del sistema"""
        return self.env['ir.config_parameter'].sudo().get_param('web.base.url')

    def _create_next_reparacion(self):
        _logger.info('Inicio de la función _create_next_reparacion para el registro con ID %s', self.id)

        # ============================================================
        # VALIDAR DISPONIBILIDAD ANTES DE AUTOASIGNAR OTRA MÁQUINA
        # ============================================================
        if not self.responsable_id:
            _logger.info(
                'La reparación %s no tiene responsable. No se autoasigna otra máquina.',
                self.id,
            )
            return

        tecnico_disponible = self._validar_disponibilidad_tecnico_reparacion(
            tecnico=self.responsable_id,
            fecha_hora=fields.Datetime.now(),
            raise_error=False,
        )

        if not tecnico_disponible:
            _logger.info(
                'El técnico %s está con permiso/ausencia aprobada. '
                'No se le asignará automáticamente otra reparación.',
                self.responsable_id.name,
            )

            self.message_post(
                body=_(
                    "⛔ <b>No se realizó la autoasignación de la siguiente máquina.</b><br/>"
                    "El técnico <b>%s</b> tiene un permiso o ausencia aprobada "
                    "vigente en este momento."
                ) % (self.responsable_id.name or 'N/A')
            )
            return

        # No asignar otra máquina si el técnico ya tiene una revisión activa.
        Reparacion = self.env['reparaciones.reparaciones']
        Maquina = self.env['sat.sat']
        responsable = self.responsable_id
        empleado = self.env['hr.employee'].search([
            ('user_id', '=', responsable.id),
        ], limit=1)
        if not empleado:
            _logger.warning('El responsable %s no tiene empleado vinculado.', responsable.id)
            return

        # Serializar también las autoasignaciones simultáneas al mismo técnico.
        self.env.cr.execute(
            'SELECT id FROM hr_employee WHERE id = %s FOR UPDATE SKIP LOCKED',
            (empleado.id,),
        )
        if not self.env.cr.fetchone():
            _logger.info('[AUTOASIGNACION] Técnico ocupado por otra asignación: %s', responsable.id)
            return

        if Reparacion.search_count([
            ('responsable_id', '=', responsable.id),
            ('estado_id', '=', 'en_revision'),
        ]):
            _logger.info('El técnico %s ya tiene una revisión activa.', responsable.id)
            return

        # Mantener el orden original de selección. No detenerse en una máquina
        # bloqueada por otro técnico ni en una serie que ya tenga reparación.
        criterios = [
            ([
                ('estado_ventas_id', '=', 'para_revision'),
                ('contometro', '!=', False),
                ('contometro', '!=', '0'),
            ], 'fecha_para_revision asc, id asc'),
            ([
                ('estado_ventas_id', '=', 'sin_revisar'),
                ('disponibilidad_id', '=', 'disponible'),
                ('ubicacion_id', 'in', ['primer_piso', 'tercer_piso']),
                ('contometro', '!=', False),
                ('contometro', '!=', '0'),
            ], 'create_date asc, id asc'),
        ]

        for dominio, orden in criterios:
            for maquina in Maquina.search(dominio, order=orden):
                if Reparacion.search_count([('serie_id', '=', maquina.serie_id)]):
                    continue
                try:
                    with self.env.cr.savepoint():
                        # El bloqueo dura hasta que Odoo confirme la transacción.
                        # Otra petición simultánea salta esta máquina.
                        self.env.cr.execute(
                            'SELECT id FROM sat_sat WHERE id = %s FOR UPDATE SKIP LOCKED',
                            (maquina.id,),
                        )
                        if not self.env.cr.fetchone():
                            continue
                        maquina.invalidate_recordset()

                        # Revalidar después de obtener el bloqueo.
                        if not Maquina.search_count(dominio + [('id', '=', maquina.id)]):
                            continue
                        if Reparacion.search_count([('serie_id', '=', maquina.serie_id)]):
                            continue
                        if Reparacion.search_count([
                            ('responsable_id', '=', responsable.id),
                            ('estado_id', '=', 'en_revision'),
                        ]):
                            return

                        maquina.write({
                            'estado_ventas_id': 'en_revision',
                            'trabajadores_id': empleado.id,
                        })
                        nueva_reparacion = Reparacion.create({
                            'maquina_id': maquina.id,
                            'responsable_id': responsable.id,
                            'contometro_inicial': maquina.contometro,
                            'contometrok_id': maquina.contometro,
                        })
                        # El método registra el envío para después del commit.
                        nueva_reparacion.enviar_mensaje_whatsapp_reparaciones()
                        _logger.info(
                            '[AUTOASIGNACION] Máquina %s asignada al usuario %s; reparación %s',
                            maquina.id, responsable.id, nueva_reparacion.id,
                        )
                    return
                except SerializationFailure:
                    # La máquina cambió en otra transacción después de nuestra
                    # búsqueda. No reutilizar el registro ni el estado anterior.
                    _logger.info('[AUTOASIGNACION] Máquina %s modificada concurrentemente; omitida.', maquina.id)
                    continue
                except UniqueViolation as exc:
                    # Mantener la restricción SQL de serie como última defensa.
                    if 'serie_id' not in (exc.diag.constraint_name or ''):
                        raise
                    _logger.info('[AUTOASIGNACION] Serie ya asignada en otra transacción; máquina %s omitida.', maquina.id)
                    continue

        _logger.info('[AUTOASIGNACION] No hay otra máquina disponible para el usuario %s.', responsable.id)


    def action_finalizar_reparacion(self):
        """
        Finaliza la reparación validando todos los requisitos necesarios.
        """
        self.ensure_one()

        # Impedir dos finalizaciones concurrentes de la misma máquina.
        if self.maquina_id:
            try:
                with self.env.cr.savepoint():
                    self.env.cr.execute(
                        'SELECT id FROM sat_sat WHERE id = %s FOR UPDATE NOWAIT',
                        (self.maquina_id.id,),
                    )
                    if not self.env.cr.fetchone():
                        raise UserError(_('La máquina ya no está disponible.'))
            except (LockNotAvailable, SerializationFailure):
                raise UserError(_('Ya hay una operación en curso sobre esta máquina. Actualice la reparación antes de continuar.'))
            self.invalidate_recordset()

        _logger.info(
            "[action_finalizar_reparacion] Iniciando proceso de finalización para reparación ID: %s",
            self.id,
        )

        # ==========================================================
        # 0) Reutilizar lógica de generar informe / wizard subpartes
        # ==========================================================
        if self.estado_id == 'finalizado':
            return {
                'type': 'ir.actions.act_window',
                'view_mode': 'list',
                'res_model': 'reparaciones.reparaciones',
                'view_id': False,
                'target': 'main',
            }
        if self.estado_id == 'entregada':
            raise UserError(_('No puede finalizar una máquina que ya fue entregada.'))

        self._validar_coherencia_calidad()
        self._validar_evaluaciones_componentes()
        self._validar_evaluaciones_accesorios()

        # Reutilizar el informe válido, incluyendo las ediciones del técnico.
        # Cuando no existe informe o cambió la evaluación, mantener la ruta
        # original de generación y del wizard de subpartes.
        if (not self.informe_generado or self.informe_desactualizado
                or self._rep__html_is_empty(self.informe)
                or self._check_campos_requieren_cambio_sin_intervencion()):
            res = self.with_context(from_finalizar_reparacion=True).action_generar_informe()
            if res:
                _logger.info(
                    "[action_finalizar_reparacion] ID %s -> Se devuelve acción de generar_informe (probable wizard)",
                    self.id,
                )
                return res

        # ====== VALIDACIONES ======
        self._validar_campos_basicos()
        self._validar_evaluaciones_componentes()
        self._validar_evaluaciones_accesorios()

        if not self._validar_autenticacion():
            _logger.info(
                "[action_finalizar_reparacion] ID %s -> Autenticación pendiente, abriendo wizard.",
                self.id,
            )
            return self._abrir_wizard_autenticacion()

        self._validar_contometro()
        self._validar_fotos_minimas()

        _logger.info(
            "[action_finalizar_reparacion] Todas las validaciones pasaron. Procediendo con la finalización para ID: %s",
            self.id,
        )

        # Trabajar con sudo solo para escrituras críticas
        self_sudo = self.sudo()

        # ====== OPERACIONES NO CRÍTICAS ======
        self._generar_reporte_qr()

        # ====== CAMBIO DE ESTADO (CORRECCIÓN CLAVE) ======
        _logger.info(
            "[action_finalizar_reparacion] Cambiando estado de la máquina a 'finalizado' para reparación ID: %s",
            self.id,
        )

        # Escribir en el campo REAL del modelo sat.sat (no en el related)
        self_sudo.maquina_id.write({
            'estado_ventas_id': 'finalizado'
        })

        # Guardar fecha de finalización en la reparación
        self_sudo.write({
            'fecha_finalizacion': fields.Datetime.now()
        })

        _logger.info(
            "[action_finalizar_reparacion] Estado actualizado y fecha de finalización registrada para ID: %s",
            self.id,
        )

        # Registrar notificaciones de finalización con la reparación ya marcada.
        # El técnico puede perder acceso por sus reglas al cambiar el estado.
        self_sudo._enviar_notificaciones()

        # ====== CREAR SIGUIENTE REPARACIÓN ======
        try:
            _logger.info(
                "[action_finalizar_reparacion] Creando siguiente reparación para ID: %s",
                self.id,
            )
            # Un fallo de autoasignación no debe dejar la próxima máquina
            # modificada parcialmente ni revertir la reparación finalizada.
            with self.env.cr.savepoint():
                self_sudo._create_next_reparacion()
            _logger.info(
                "[action_finalizar_reparacion] Siguiente reparación creada exitosamente para ID: %s",
                self.id,
            )
        except Exception as e:
            _logger.error(
                "[action_finalizar_reparacion] Error creando siguiente reparación para ID %s: %s",
                self.id,
                e,
            )

        _logger.info(
            "[action_finalizar_reparacion] Proceso de finalización completado exitosamente para reparación ID: %s",
            self.id,
        )

        # Retornar a la vista de lista
        return {
            'type': 'ir.actions.act_window',
            'view_mode': 'list',
            'res_model': 'reparaciones.reparaciones',
            'view_id': False,
            'target': 'main',
        }


    def _validar_campos_basicos(self):
        """Valida que los campos básicos estén completados"""
        self.ensure_one()
        
        campos_faltantes = []
        
        if not self.informe_generado or self._rep__html_is_empty(self.informe):
            campos_faltantes.append(_('Informe técnico generado'))
        elif self.informe_desactualizado:
            campos_faltantes.append(_('Regenerar informe técnico: los datos han cambiado'))
        
        if not self.calidad_id:
            campos_faltantes.append('Calidad')
        
        if campos_faltantes:
            raise ValidationError(_(
                "❗ <b>Campos Requeridos Incompletos</b>\n\n"
                "Para finalizar la reparación, debes completar los siguientes campos:\n"
                "• %s"
            ) % "\n• ".join(campos_faltantes))
        
        _logger.info(f"Validación de campos básicos completada para reparación ID: {self.id}")


    def _validar_evaluaciones_componentes(self):
        """Valida que todos los componentes tengan estado completado"""
        self.ensure_one()
        
        evaluaciones_componentes = self.env['reparacion.componente.evaluacion'].search([
            ('reparacion_id', '=', self.id)
        ])
        
        if not evaluaciones_componentes:
            _logger.warning(f"No se encontraron evaluaciones de componentes para reparación ID: {self.id}")
            return
        
        sin_estado = evaluaciones_componentes.filtered(lambda e: not e.estado_id)
        
        if sin_estado:
            nombres_faltantes = []
            for evaluacion in sin_estado:
                nombre = evaluacion.componente_tipo_id.name
                if evaluacion.color_id:
                    nombre += f" ({evaluacion.color_id.name})"
                nombres_faltantes.append(nombre)
            
            raise ValidationError(_(
                "❗ <b>Evaluación de Componentes Incompleta</b>\n\n"
                "Para finalizar la reparación, debes completar el estado de los siguientes componentes:\n"
                "• %s"
            ) % "\n• ".join(nombres_faltantes))
        
        _logger.info(f"Validación de componentes completada: {len(evaluaciones_componentes)} componentes evaluados")


    def _validar_evaluaciones_accesorios(self):
        """Valida que todos los accesorios tengan estado completado"""
        self.ensure_one()
        
        evaluaciones_accesorios = self.env['reparacion.accesorio.evaluacion'].search([
            ('reparacion_id', '=', self.id)
        ])
        
        if not evaluaciones_accesorios:
            _logger.warning(f"No se encontraron evaluaciones de accesorios para reparación ID: {self.id}")
            return
        
        sin_estado = evaluaciones_accesorios.filtered(lambda e: not e.estado_id)
        
        if sin_estado:
            nombres_faltantes = [e.tipo_id.name for e in sin_estado]
            
            raise ValidationError(_(
                "❗ <b>Evaluación de Accesorios Incompleta</b>\n\n"
                "Para finalizar la reparación, debes completar el estado de los siguientes accesorios:\n"
                "• %s"
            ) % "\n• ".join(nombres_faltantes))
        
        _logger.info(f"Validación de accesorios completada: {len(evaluaciones_accesorios)} accesorios evaluados")


    def _validar_autenticacion(self):
        """Verifica si el técnico debe confirmar serie y modelo."""
        self.ensure_one()

        if self.autenticacion_correcta:
            _logger.info(
                "[REPARACION][AUTH] Reparación %s ya autenticada",
                self.id,
            )
            return True

        necesita_autenticacion = self.env.user.has_group(
            'sat.sat_tecnica_group_user'
        )

        _logger.info(
            "[REPARACION][AUTH] Reparación=%s Usuario=%s "
            "Grupo técnico=%s Autenticada=%s",
            self.id,
            self.env.user.id,
            necesita_autenticacion,
            self.autenticacion_correcta,
        )

        return not necesita_autenticacion


    def _abrir_wizard_autenticacion(self):
        """Abre el wizard de autenticación SIN precargar serie/modelo."""
        self.ensure_one()
        _logger.info(f"Abriendo wizard de autenticación para usuario {self.env.user.name}")

        return {
            'type': 'ir.actions.act_window',
            'res_model': 'reparacion.autenticacion.wizard',
            'view_mode': 'form',
            'target': 'new',
            # 👇 NO mandes defaults de serie/modelo
            # 👇 Deja active_id para que el wizard valide contra esta reparación
            'context': {
                'active_model': 'reparaciones.reparaciones',
                'active_id': self.id,
                'active_ids': [self.id],
                # ✅ bandera para que el wizard sepa que se abrió desde finalizar
                'from_finalizar_reparacion': True,
            },
        }



    def _normalizar_contometro(self, valor):
        """
        Normaliza el valor del contómetro eliminando caracteres no numéricos.
        
        Args:
            valor: Valor del contómetro (puede contener comas, puntos, espacios, letras)
        
        Returns:
            str: Solo los dígitos numéricos
        """
        if not valor:
            return ""
        
        import re
        valor_limpio = re.sub(r'[^\d]', '', str(valor))
        
        return valor_limpio


    def _validar_contometro(self):
        """
        Valida que el contómetro haya sido actualizado correctamente con lógica inteligente
        que considera las actualizaciones de SNMP durante la reparación.
        """
        self.ensure_one()
        
        # ====== VALIDACIÓN INICIAL ======
        if not self.contometrok_id or not self.contometro_inicial:
            raise UserError(_(
                "❗ <b>Error en el Contómetro</b>\n\n"
                "Los valores del contómetro no están configurados correctamente.\n"
                "Verifique e intente nuevamente."
            ))
        
        # ====== NORMALIZAR VALORES ======
        contometro_tecnico = self._normalizar_contometro(self.contometrok_id)
        contometro_inicial = self._normalizar_contometro(self.contometro_inicial)
        contometro_maquina_actual = self._normalizar_contometro(self.maquina_id.contometro)
        
        _logger.info(f"[Validación Contador] Reparación ID: {self.id}")
        _logger.info(f"[Validación Contador] Inicial: {contometro_inicial}")
        _logger.info(f"[Validación Contador] Técnico ingresó: {contometro_tecnico}")
        _logger.info(f"[Validación Contador] Máquina actual (SNMP): {contometro_maquina_actual}")
        
        # ====== VALIDAR FORMATO ======
        if not contometro_tecnico or not contometro_inicial:
            raise UserError(_(
                "❗ <b>Error en el Contómetro</b>\n\n"
                "Los valores del contómetro no contienen números válidos.\n"
                "Contómetro ingresado: %s\n"
                "Contómetro inicial: %s"
            ) % (self.contometrok_id, self.contometro_inicial))
        
        # ====== CONVERTIR A ENTEROS ======
        try:
            contador_tecnico_int = int(contometro_tecnico)
            contador_inicial_int = int(contometro_inicial)
            contador_maquina_int = int(contometro_maquina_actual)
        except ValueError as e:
            _logger.error(f"Error convirtiendo contómetros a enteros: {e}")
            raise UserError(_(
                "❗ <b>Error en el Contómetro</b>\n\n"
                "Los valores del contómetro contienen caracteres inválidos.\n"
                "Solo se permiten números."
            ))
        
        # ====== PARÁMETROS DE TOLERANCIA ======
        TOLERANCIA_INFERIOR = 100   # Puede estar hasta 100 copias por debajo del SNMP
        TOLERANCIA_SUPERIOR = 500   # Puede estar hasta 500 copias por encima del SNMP
        
        _logger.info(f"[Validación Contador] Tolerancias: -{TOLERANCIA_INFERIOR} / +{TOLERANCIA_SUPERIOR}")
        
        # ====== CASO 1: Contador menor que el inicial (ERROR) ======
        if contador_tecnico_int < contador_inicial_int:
            raise UserError(_(
                "❌ <b>Error: Contador Menor que el Inicial</b>\n\n"
                "El contador no puede retroceder.\n\n"
                "• Contador inicial: <b>%s</b>\n"
                "• Contador ingresado: <b>%s</b>\n"
                "• Diferencia: <b>-%s</b>\n\n"
                "Por favor, verifique el valor ingresado."
            ) % (
                f"{contador_inicial_int:,}",
                f"{contador_tecnico_int:,}",
                f"{contador_inicial_int - contador_tecnico_int:,}"
            ))
        
        # ====== CASO 2: Contador igual al SNMP actual (ACEPTAR) ======
        if contador_tecnico_int == contador_maquina_int:
            _logger.info(f"[Validación Contador] ✅ ACEPTADO: Igual al SNMP ({contador_maquina_int})")
            
            # Registrar actualización en la máquina
            self.maquina_id.sudo().write({
                'ultima_fuente_actualizacion': 'reparacion',
            })
            
            self.message_post(
                body=_(
                    "✅ <b>Contador Validado Automáticamente</b><br/>"
                    "El contador coincide con la última actualización SNMP.<br/>"
                    "Valor: <b>%s</b>"
                ) % f"{contador_tecnico_int:,}"
            )
            return True
        
        # ====== CASO 3: Técnico está dentro de tolerancia INFERIOR del SNMP ======
        if contador_maquina_int - TOLERANCIA_INFERIOR <= contador_tecnico_int < contador_maquina_int:
            diferencia = contador_maquina_int - contador_tecnico_int
            _logger.info(f"[Validación Contador] ✅ ACEPTADO: Dentro de tolerancia inferior (-%s)", diferencia)
            
            # Registrar actualización
            self.maquina_id.sudo().write({
                'contometro': contometro_tecnico,
                'ultima_fuente_actualizacion': 'reparacion',
            })
            
            self.message_post(
                body=_(
                    "✅ <b>Contador Validado con Tolerancia</b><br/>"
                    "El técnico tomó el contador antes de la actualización SNMP.<br/>"
                    "• Contador ingresado: <b>%s</b><br/>"
                    "• Último SNMP: <b>%s</b><br/>"
                    "• Diferencia aceptable: <b>-%s copias</b>"
                ) % (
                    f"{contador_tecnico_int:,}",
                    f"{contador_maquina_int:,}",
                    f"{diferencia:,}"
                )
            )
            return True
        
        # ====== CASO 4: Técnico está dentro de tolerancia SUPERIOR ======
        if contador_maquina_int < contador_tecnico_int <= contador_maquina_int + TOLERANCIA_SUPERIOR:
            diferencia = contador_tecnico_int - contador_maquina_int
            _logger.info(f"[Validación Contador] ✅ ACEPTADO: Copias de prueba (+%s)", diferencia)
            
            # Actualizar contador de la máquina
            self.maquina_id.sudo().write({
                'contometro': contometro_tecnico,
                'ultima_fuente_actualizacion': 'reparacion',
            })
            
            self.message_post(
                body=_(
                    "✅ <b>Contador Actualizado: Copias de Prueba</b><br/>"
                    "El técnico realizó copias de prueba adicionales.<br/>"
                    "• Contador ingresado: <b>%s</b><br/>"
                    "• Último SNMP: <b>%s</b><br/>"
                    "• Copias de prueba: <b>+%s</b>"
                ) % (
                    f"{contador_tecnico_int:,}",
                    f"{contador_maquina_int:,}",
                    f"{diferencia:,}"
                )
            )
            return True
        
        # ====== CASO 5: Contador demasiado bajo (ERROR) ======
        if contador_tecnico_int < contador_maquina_int - TOLERANCIA_INFERIOR:
            diferencia = contador_maquina_int - contador_tecnico_int
            raise UserError(_(
                "❌ <b>Error: Contador Demasiado Bajo</b>\n\n"
                "El contador ingresado está muy por debajo del valor reportado por SNMP.\n\n"
                "• Contador inicial: <b>%s</b>\n"
                "• Último SNMP: <b>%s</b>\n"
                "• Contador ingresado: <b>%s</b>\n"
                "• Diferencia: <b>-%s</b>\n\n"
                "Tolerancia máxima: <b>-%s copias</b>\n\n"
                "Por favor, verifique el contador de la máquina."
            ) % (
                f"{contador_inicial_int:,}",
                f"{contador_maquina_int:,}",
                f"{contador_tecnico_int:,}",
                f"{diferencia:,}",
                TOLERANCIA_INFERIOR
            ))
        
        # ====== CASO 6: Contador demasiado alto (ERROR) ======
        if contador_tecnico_int > contador_maquina_int + TOLERANCIA_SUPERIOR:
            diferencia = contador_tecnico_int - contador_maquina_int
            raise UserError(_(
                "❌ <b>Error: Contador Irreal</b>\n\n"
                "El contador ingresado es demasiado alto en comparación con el SNMP.\n\n"
                "• Contador inicial: <b>%s</b>\n"
                "• Último SNMP: <b>%s</b>\n"
                "• Contador ingresado: <b>%s</b>\n"
                "• Diferencia: <b>+%s</b>\n\n"
                "Tolerancia máxima: <b>+%s copias</b>\n\n"
                "¿Realmente se hicieron tantas copias de prueba?"
            ) % (
                f"{contador_inicial_int:,}",
                f"{contador_maquina_int:,}",
                f"{contador_tecnico_int:,}",
                f"{diferencia:,}",
                TOLERANCIA_SUPERIOR
            ))
        
        # ====== VALIDACIÓN DE CAMBIO DE DÍGITOS ======
        if len(contometro_tecnico) != len(contometro_inicial):
            if not self.autorizacion_cambio_digitos:
                raise UserError(_(
                    "❗ <b>Error en el Número de Dígitos</b>\n\n"
                    "La cantidad de dígitos del contómetro ha cambiado:\n"
                    "• Contómetro inicial: %s dígitos (%s)\n"
                    "• Contómetro actual: %s dígitos (%s)\n\n"
                    "Contacte al administrador para obtener autorización de cambio."
                ) % (
                    len(contometro_inicial), f"{contador_inicial_int:,}",
                    len(contometro_tecnico), f"{contador_tecnico_int:,}"
                ))
            else:
                _logger.info(f"Cambio de dígitos autorizado para reparación ID: {self.id}")
        
        _logger.info(f"[Validación Contador] ✅ Validación completada exitosamente")
        return True
    def _validar_fotos_minimas(self):
        """
        Valida que la reparación tenga el mínimo de fotos requeridas
        antes de poder finalizar.
        """
        self.ensure_one()

        min_fotos = 10  # o el número que uses
        # 👇 CORREGIDO: usar el nombre real del campo: fotos_ids
        fotos_actuales = len(self.fotos_ids) if hasattr(self, 'fotos_ids') else 0

        if fotos_actuales < min_fotos:
            faltan = min_fotos - fotos_actuales
            raise UserError(_(
                "Error en la documentación fotográfica\n\n"
                "Se requieren al menos %(min)d fotos para finalizar la reparación.\n"
                "Actualmente hay %(actual)d foto(s) adjuntas.\n\n"
                "Por favor, agregue %(faltan)d foto(s) más."
            ) % {
                'min': min_fotos,
                'actual': fotos_actuales,
                'faltan': faltan,
            })


    def _generar_reporte_qr(self):
        """Genera el reporte QR de la reparación (operación no crítica)"""
        try:
            _logger.info(f"Generando reporte QR para reparación ID: {self.id}")
            report = self.env.ref('sat.action_report_qr_codes_reparaciones_template')
            report.with_context(discard_logo_check=True).report_action(self)
            _logger.info(f"Reporte QR generado exitosamente")
        except Exception as e:
            _logger.warning(f"No se pudo generar el reporte QR para reparación ID {self.id}: {e}")


    def _enviar_notificaciones(self):
        """Enviar notificaciones de finalización solo si Odoo confirma el registro."""
        self.ensure_one()
        registry = self.env.registry
        uid = self.env.uid
        contexto = dict(self.env.context)
        reparacion_id = self.id
        maquina_id = self.maquina_id.id
        responsable_id = self.responsable_id.id

        def notificar_confirmado():
            try:
                with registry.cursor() as cr:
                    env = api.Environment(cr, uid, contexto)
                    # Operación interna iniciada por la finalización autorizada.
                    rec = env['reparaciones.reparaciones'].sudo().browse(reparacion_id).exists()
                    if (not rec or rec.maquina_id.id != maquina_id
                            or rec.responsable_id.id != responsable_id
                            or rec.estado_id != 'finalizado'
                            or not rec.fecha_finalizacion):
                        return
                    try:
                        with cr.savepoint():
                            rec.enviar_mensaje_finalizacion_asesora()
                    except Exception:
                        _logger.exception('[REPARACION] Error notificando a asesora: %s', reparacion_id)
                    try:
                        with cr.savepoint():
                            env.ref('sat.email_template_finalizacion_reparacion').sudo().send_mail(
                                rec.id, force_send=False,
                            )
                    except Exception:
                        _logger.exception('[REPARACION] Error encolando correo de finalización: %s', reparacion_id)
            except Exception:
                _logger.exception('[REPARACION] Error de notificación postcommit: %s', reparacion_id)

        self.env.cr.postcommit.add(notificar_confirmado)


    def imprimir_reporte_qr(self):
        self.ensure_one()
        try:
            _logger.info(f"Generando reporte QR para reparación ID: {self.id}")
            report = self.env.ref('sat.action_report_qr_codes_reparaciones_template')
            return report.with_context(discard_logo_check=True).report_action(self)
        except Exception as e:
            _logger.error(f"Error generando reporte QR para reparación ID {self.id}: {e}")
            raise UserError(_("❗ Error generando el reporte QR. Por favor, contacte al administrador."))
            
    @api.depends('tipo_revision')
    def obtener_tipo_revision_legible(self):
        tipo_revision_legible = ""
        selection = self._fields['tipo_revision'].selection
        if callable(selection):
            selection = selection(self)
        tipo_revision_legible = dict(selection).get(self.tipo_revision)
        return tipo_revision_legible

    @api.depends('ubicacion_id')
    def obtener_ubicacion_legible(self):
        ubicacion_legible = ""
        selection = self._fields['ubicacion_id'].selection
        if callable(selection):
            selection = selection(self)
        ubicacion_legible = dict(selection).get(self.ubicacion_id)
        return ubicacion_legible

    @api.depends('prioridad')
    def obtener_prioridad_legible(self):
        prioridad_legible = ""
        selection = self._fields['prioridad'].selection
        if callable(selection):
            selection = selection(self)
        prioridad_legible = dict(selection).get(self.prioridad)
        return prioridad_legible
    @api.depends('estado_id')
    def obtener_estado_legible(self):
        estado_legible = ""
        selection = self._fields['estado_id'].selection
        if callable(selection):
            selection = selection(self)
        estado_legible = dict(selection).get(self.estado_id)
        return estado_legible

    parts_request_ids = fields.One2many(
        'copier.parts.request', 
        'reparacion_id', 
        string='Solicitudes de Partes'
    )

    parts_request_count = fields.Integer(
        'Cantidad de Solicitudes', 
        compute='_compute_parts_request_count'
    )

    def _compute_parts_request_count(self):
        for record in self:
            record.parts_request_count = len(record.parts_request_ids)

    def action_request_parts(self):
        """Abre el formulario de solicitud de partes precargando los datos de la reparación"""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Solicitar Partes',
            'res_model': 'copier.parts.request',
            'view_mode': 'form',
            'target': 'current',
            'context': {
                'default_maquina_id': self.maquina_id.id,
                'default_reparacion_id': self.id,
                'default_solicitante_id': self.env.user.id,
            }
        }

    def action_view_parts_requests(self):
        """Abre la vista de solicitudes de partes relacionadas"""
        self.ensure_one()
        return {
            'name': 'Solicitudes de Partes',
            'type': 'ir.actions.act_window',
            'res_model': 'copier.parts.request',
            'view_mode': 'list,form',
            'domain': [('reparacion_id', '=', self.id)],
            'context': {'default_reparacion_id': self.id, 'default_maquina_id': self.maquina_id.id}
        }
        # --- SMART BUTTONS: Componentes y Accesorios ---

    componente_eval_ids = fields.One2many(
        'reparacion.componente.evaluacion',
        'reparacion_id',
        string='Evaluaciones de Componentes'
    )

    componente_eval_count = fields.Integer(
        string='Componentes',
        compute='_compute_componente_eval_count'
    )

    accesorio_eval_ids = fields.One2many(
        'reparacion.accesorio.evaluacion',
        'reparacion_id',
        string='Evaluaciones de Accesorios'
    )

    accesorio_eval_count = fields.Integer(
        string='Accesorios',
        compute='_compute_accesorio_eval_count'
    )
    @api.depends('componente_eval_ids')
    def _compute_componente_eval_count(self):
        for record in self:
            record.componente_eval_count = len(record.componente_eval_ids)

    @api.depends('accesorio_eval_ids')
    def _compute_accesorio_eval_count(self):
        for record in self:
            record.accesorio_eval_count = len(record.accesorio_eval_ids)

    def action_view_component_evaluations(self):
        """Abrir las evaluaciones de componentes relacionadas a esta reparación."""
        self.ensure_one()
        return {
            'name': 'Evaluación de Componentes',
            'type': 'ir.actions.act_window',
            'res_model': 'reparacion.componente.evaluacion',
            'view_mode': 'list,form',
            'domain': [('reparacion_id', '=', self.id)],
            'context': {
                'default_reparacion_id': self.id,
            },
        }

    def action_view_accessory_evaluations(self):
        """Abrir las evaluaciones de accesorios relacionadas a esta reparación."""
        self.ensure_one()
        return {
            'name': 'Evaluación de Accesorios',
            'type': 'ir.actions.act_window',
            'res_model': 'reparacion.accesorio.evaluacion',
            'view_mode': 'list,form',
            'domain': [('reparacion_id', '=', self.id)],
            'context': {
                'default_reparacion_id': self.id,
            },
        }

class ReportReparacionView(models.AbstractModel):
    _name = 'report.sat.report_reparaciones_ventas'
    _description = 'Reporte de Reparaciones y Ventas'


    @api.model
    def _get_report_values(self, docids, data=None):
        docs = self.env['reparaciones.reparaciones'].browse(docids)
        selection_labels = {}
        for doc in docs:
            selection_labels[doc.id] = doc.get_selection_labels() if doc else {}
        return {
            'doc_ids': docids,
            'doc_model': 'reparaciones.reparaciones',
            'docs': docs,
            'selection_labels': selection_labels,
        }
