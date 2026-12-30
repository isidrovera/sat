# -*- coding: utf-8 -*-
"""
Tracking GPS de técnicos en campo.
Corrección: fechas por transición real de estado, diagnóstico persistente,
fecha local de Lima y salida GPS separada del cierre del servicio.
La salida física no reemplaza las validaciones de action_finalizar.
"""
import math
import re
import json
import logging
import requests
from datetime import timedelta, datetime, timezone

from odoo import models, fields, api, _
from odoo.exceptions import AccessError, UserError

_logger = logging.getLogger(__name__)
# Marcador privado: el contexto RPC no puede simular la identidad del objeto.
_SAT_FECHA_REVISION_MANUAL = object()

# Umbrales para confirmar salida física sin preguntar
UMBRAL_MINUTOS_SITIO = 0    # sin permanencia mínima obligatoria
UMBRAL_METROS_SALIDA = 150  # radio mínimo para comprobar el retiro físico


# ═══════════════════════════════════════════════════════════════════
#  MODELO: Vínculo Técnico ↔ Dispositivo Traccar
# ═══════════════════════════════════════════════════════════════════

class TecnicoDispositivoGPS(models.Model):
    _name = 'tecnico.dispositivo.gps'
    _description = 'Vínculo Técnico - Dispositivo GPS'
    _rec_name = 'user_id'

    user_id = fields.Many2one(
        'res.users', string='Técnico', required=True, index=True,
    )
    traccar_device_id = fields.Integer(
        string='Device ID (Traccar)', required=True,
        help='ID del dispositivo en Traccar',
    )
    traccar_unique_id = fields.Char(
        string='Identificador único',
        help='uniqueId del dispositivo en Traccar (ej: IMEI)',
    )
    nombre_dispositivo = fields.Char(
        string='Nombre dispositivo',
        help='Ej: "Celular Juan - Samsung A54"',
    )
    activo = fields.Boolean(string='Activo', default=True)

    
    _traccar_device_unique = models.Constraint(
        'UNIQUE(traccar_device_id)',
        'Este dispositivo de Traccar ya está vinculado a otro técnico.',
    )



# ═══════════════════════════════════════════════════════════════════
#  SERVICIO TRACCAR API
# ═══════════════════════════════════════════════════════════════════

class TraccarAPIService(models.AbstractModel):
    _name = 'traccar.api.service'
    _description = 'Servicio API Traccar'

    def _get_config(self):
        get = lambda k, d='': self.env['ir.config_parameter'].sudo().get_param(k, default=d)
        return {
            'url':      get('traccar.url', 'https://gps.andessolutioncopiers.com'),
            'email':    get('traccar.email'),
            'password': get('traccar.password'),
            'timeout':  int(get('traccar.timeout', '10')),
        }

    def _get_session(self):
        cfg = self._get_config()
        if not cfg['email'] or not cfg['password']:
            raise UserError(
                "Traccar no configurado.\n"
                "Configure traccar.url, traccar.email y traccar.password "
                "en Ajustes → Parámetros del sistema."
            )
        session = requests.Session()
        resp = session.post(
            f"{cfg['url']}/api/session",
            data={'email': cfg['email'], 'password': cfg['password']},
            timeout=cfg['timeout'],
        )
        if resp.status_code != 200:
            raise UserError(
                f"Error autenticando en Traccar: {resp.status_code} — {resp.text[:200]}"
            )
        _logger.info("[TRACCAR-API] Sesion iniciada como %s", cfg['email'])
        return session, cfg

    def get_all_positions(self):
        """
        Retorna dict {device_id: position_data} con todas las posiciones.
        Una sola llamada para todos los devices — eficiente para crons.
        """
        try:
            session, cfg = self._get_session()
            resp = session.get(
                f"{cfg['url']}/api/positions",
                timeout=cfg['timeout'],
            )
            if resp.status_code == 200:
                positions = resp.json()
                resultado = {p['deviceId']: p for p in positions}
                _logger.info('[GPS-API] posiciones recibidas=%s devices=%s', len(positions), sorted(resultado))
                return resultado
            else:
                _logger.error(
                    "[TRACCAR-API] Error obteniendo posiciones: %s", resp.status_code
                )
                return {}
        except Exception as e:
            _logger.exception('[GPS-API] Error solicitando posiciones de Traccar: %s', e)
            return {}

    def get_all_geofences(self):
        """None = consulta fallida; {} = consulta válida sin geocercas."""
        try:
            session, cfg = self._get_session()
            resp = session.get(f"{cfg['url']}/api/geofences", timeout=cfg['timeout'])
            resp.raise_for_status()
            datos = resp.json()
            if not isinstance(datos, list):
                raise ValueError('Respuesta de geocercas no es una lista')
            return {int(g['id']): g for g in datos}
        except Exception:
            _logger.exception('[GPS-GEO] No se pudo consultar geocercas; no recrear a ciegas')
            return None

    def crear_geocerca(self, nombre, latitud, longitud, radio_metros=150):
        try:
            session, cfg = self._get_session()
            payload = {
                'name':       nombre,
                'area':       f"CIRCLE({latitud} {longitud}, {radio_metros})",
                'attributes': {},
            }
            resp = session.post(
                f"{cfg['url']}/api/geofences",
                json=payload,
                timeout=cfg['timeout'],
            )
            if resp.status_code in (200, 201):
                geofence = resp.json()
                gid = geofence.get('id')
                _logger.info(
                    "[TRACCAR-API] Geocerca creada: '%s' ID=%s (%.6f, %.6f r=%dm)",
                    nombre, gid, latitud, longitud, radio_metros
                )
                return gid
            else:
                _logger.error(
                    "[TRACCAR-API] Error creando geocerca '%s': %s",
                    nombre, resp.status_code
                )
                return None
        except Exception as e:
            _logger.error("[TRACCAR-API] Excepcion creando geocerca '%s': %s", nombre, e)
            return None

    def borrar_geocerca(self, geofence_id):
        if not geofence_id:
            return False
        try:
            session, cfg = self._get_session()
            resp = session.delete(
                f"{cfg['url']}/api/geofences/{geofence_id}",
                timeout=cfg['timeout'],
            )
            if resp.status_code in (200, 204, 404):
                _logger.info("[TRACCAR-API] Geocerca ID=%s eliminada", geofence_id)
                return True
            else:
                _logger.warning(
                    "[TRACCAR-API] No se pudo borrar geocerca ID=%s: %s",
                    geofence_id, resp.status_code
                )
                return False
        except Exception as e:
            _logger.error("[TRACCAR-API] Excepcion borrando geocerca %s: %s", geofence_id, e)
            return False

    def vincular_geocerca_dispositivo(self, geofence_id, device_id):
        try:
            session, cfg = self._get_session()
            resp = session.post(
                f"{cfg['url']}/api/permissions",
                json={'deviceId': device_id, 'geofenceId': geofence_id},
                timeout=cfg['timeout'],
            )
            if resp.status_code in (200, 204):
                _logger.info(
                    "[TRACCAR-API] Geocerca %s vinculada a device %s",
                    geofence_id, device_id
                )
                return True
            else:
                _logger.warning(
                    "[TRACCAR-API] Error vinculando geocerca %s device %s: %s",
                    geofence_id, device_id, resp.status_code
                )
                return False
        except Exception as e:
            _logger.error(
                "[TRACCAR-API] Excepcion vinculando geocerca %s device %s: %s",
                geofence_id, device_id, e
            )
            return False

    def desvincular_geocerca_dispositivo(self, geofence_id, device_id):
        try:
            session, cfg = self._get_session()
            resp = session.delete(
                f"{cfg['url']}/api/permissions",
                json={'deviceId': device_id, 'geofenceId': geofence_id},
                timeout=cfg['timeout'],
            )
            if resp.status_code in (200, 204):
                _logger.info(
                    "[TRACCAR-API] Geocerca %s desvinculada de device %s",
                    geofence_id, device_id
                )
                return True
            else:
                _logger.warning(
                    "[TRACCAR-API] Error desvinculando: %s", resp.status_code
                )
                return False
        except Exception as e:
            _logger.error("[TRACCAR-API] Excepcion desvinculando: %s", e)
            return False


# ═══════════════════════════════════════════════════════════════════
#  HERENCIA: ticket.alquiler
# ═══════════════════════════════════════════════════════════════════

class TicketAlquilerTracking(models.Model):
    _inherit = 'ticket.alquiler'

    fecha_asignacion = fields.Datetime(
        string='Fecha asignacion', readonly=True, tracking=True,
    )
    fecha_en_ruta = fields.Datetime(
        string='Tecnico en ruta', readonly=True, tracking=True,
    )
    fecha_llegada = fields.Datetime(
        string='Llegada al sitio', readonly=True, tracking=True,
    )
    fecha_inicio_revision = fields.Datetime(
        string='Inicio revision', readonly=True, tracking=True,
    )
    fecha_salida_sitio = fields.Datetime(
        string='Salida del sitio', readonly=True, tracking=True,
    )
    fecha_finalizacion = fields.Datetime(
        string='Fecha finalizacion', readonly=True, tracking=True,
    )
    tiempo_traslado_minutos = fields.Float(
        string='Tiempo traslado (min)',
        compute='_compute_tiempos_tracking', store=True,
    )
    tiempo_en_sitio_minutos = fields.Float(
        string='Tiempo en sitio (min)',
        compute='_compute_tiempos_tracking', store=True,
    )
    tiempo_total_atencion_minutos = fields.Float(
        string='Tiempo total atencion (min)',
        compute='_compute_tiempos_tracking', store=True,
    )
    diferencia_puntualidad_minutos = fields.Float(
        string='Puntualidad (min)',
        compute='_compute_tiempos_tracking', store=True,
        help='Negativo = llego antes, Positivo = llego tarde',
    )
    es_puntual = fields.Boolean(
        string='Fue puntual?',
        compute='_compute_tiempos_tracking', store=True,
    )
    gps_geofence_device_id = fields.Integer(string='Dispositivo vinculado a geocerca', readonly=True, copy=False)
    gps_salida_detectada_utc = fields.Datetime(string='Detección GPS de retiro', readonly=True, copy=False)
    gps_aviso_retiro_estado = fields.Selection([('pendiente', 'Pendiente'), ('solicitado', 'Solicitado al proveedor'), ('error', 'Error de envío')], string='Estado aviso de retiro', readonly=True, copy=False)
    gps_aviso_retiro_error = fields.Text(string='Error aviso retiro', readonly=True, copy=False)
    gps_salida_fuente = fields.Selection([('webhook', 'Evento Traccar'), ('cron', 'Observación GPS'), ('manual', 'Confirmación manual')], string='Fuente detección de retiro', readonly=True, copy=False)
    gps_salida_latitud = fields.Float(string='Latitud última detección', digits=(10, 7), readonly=True, copy=False)
    gps_salida_longitud = fields.Float(string='Longitud última detección', digits=(10, 7), readonly=True, copy=False)
    traccar_geofence_id = fields.Integer(
        string='Geocerca Traccar ID',
        readonly=True,
        help='ID de la geocerca creada automaticamente en Traccar para este ticket',
    )
    tracking_log = fields.Text(
        string='Log de tracking GPS', readonly=True,
    )

    # ═══════════════════════════════════════════════════════════════
    #  CREATE / WRITE
    # ═══════════════════════════════════════════════════════════════

    @api.model_create_multi
    def create(self, vals_list):
        ahora = fields.Datetime.now()
        for vals in vals_list:
            if vals.get('responsable') and not vals.get('fecha_asignacion'):
                vals['fecha_asignacion'] = ahora
        records = super().create(vals_list)
        for rec in records:
            if rec.responsable and rec.fecha_asignacion:
                rec._registrar_evento(
                    f"Ticket creado y asignado a {rec.responsable.name}"
                )
            if (rec.requiere_control_externo and rec.responsable
                    and rec.equipo_tiene_coordenadas and not rec.traccar_geofence_id):
                rec._geocerca_crear()
        return records

    # Datos de confirmación manual para recuperar eventos que el GPS no
    # capturó. Son entradas temporales, solo visibles para jefes del SAT.
    fecha_ruta_manual = fields.Datetime(
        string='Inicio de ruta confirmado', copy=False,
        groups='sat.sat_jefes_group_user',
        help='Fecha y hora reales, solo si es necesario recuperar la ruta de un técnico de apoyo.',
    )
    fecha_llegada_manual = fields.Datetime(
        string='Llegada física confirmada', copy=False,
        groups='sat.sat_jefes_group_user',
        help='Fecha y hora reales de llegada cuando no existe evento GPS. No se deduce de la agenda.',
    )
    fecha_revision_manual = fields.Datetime(
        string='Inicio real de revisión', copy=False,
        groups='sat.sat_jefes_group_user',
        help='Fecha y hora reales de inicio de revisión para atenciones históricas.',
    )

    def web_save(self, vals, *args, **kwargs):
        """Compatibilidad con formularios heredados que aún editan estado.

        No intercepta write() automático, acciones de servidor ni crons.
        """
        valores = dict(vals)
        if self and 'estado' in valores:
            self.ensure_one()
            destino = valores.pop('estado')
            if destino != self.estado:
                if not self.env.user.has_group('sat.sat_jefes_group_user'):
                    raise AccessError(_('Solo los jefes del SAT pueden cambiar el estado desde el formulario.'))
                if 'estado_manual' not in self._fields:
                    raise UserError(_('Actualice el módulo SAT con la barra de estados manual.'))
                if 'estado_manual' in valores and valores['estado_manual'] != destino:
                    raise UserError(_('Se recibieron dos estados diferentes. Recargue el ticket.'))
                valores['estado_manual'] = destino
        return super().web_save(valores, *args, **kwargs)

    def _sat_fecha_evento_manual(self, campo, etiqueta, permite_hoy=True):
        self.ensure_one()
        fecha = self[campo]
        ahora = fields.Datetime.now()
        desde, hasta = self._get_rango_hoy()
        historico = bool(self.agenda and self.agenda < desde)
        if not fecha:
            if historico or not permite_hoy:
                raise UserError(_('Indique la fecha y hora reales de %s en Tiempos y GPS > Confirmación manual (jefes), guarde y vuelva a seleccionar el estado.') % etiqueta)
            fecha = ahora
        fecha = fields.Datetime.to_datetime(fecha)
        if fecha > ahora:
            raise UserError(_('La fecha de %s no puede estar en el futuro.') % etiqueta)
        return fecha

    def _aplicar_estado_manual_sat(self, destino):
        """Amplía la barra manual sin relajar las validaciones de write()."""
        self.ensure_one()
        if not self.env.user.has_group('sat.sat_jefes_group_user'):
            raise AccessError(_('Solo los jefes del SAT pueden cambiar manualmente el estado.'))
        self.check_access('write')
        anterior = self.estado
        if destino == anterior:
            return True
        if (destino not in ('en_sitio', 'en_revision')
                or anterior not in ('proceso', 'en_ruta', 'en_sitio')
                or self._get_modalidad_atencion() != 'cliente'):
            return super()._aplicar_estado_manual_sat(destino)

        # La selección manual de En revisión constituye una confirmación de
        # presencia; si falta evidencia histórica se solicita su fecha real.
        if not self.responsable:
            raise UserError(_('Asigne un técnico responsable.'))
        if not self.gps_visita_id:
            self._gps_vincular_visita_si_corresponde()
            self.invalidate_recordset(['gps_visita_id'])
        visita = self.gps_visita_id
        if not visita:
            raise UserError(_('Vincule la visita física del ticket. Revise su cliente, agenda y coordenadas.'))
        self._gps_asegurar_responsable_participante()
        participante = self._gps_participante_responsable()
        if not participante:
            raise UserError(_('El técnico responsable no está vinculado a la visita.'))
        if participante.fecha_salida or participante.estado in ('salida_pendiente', 'salida_confirmada', 'cancelada'):
            raise UserError(_('La visita del responsable ya tiene salida o está cancelada. No se puede simular una nueva llegada.'))

        referencia = 'odoo-user:%s' % self.env.uid
        principal = participante.tecnico_id == visita.tecnico_id
        nueva_llegada = not participante.fecha_llegada
        if nueva_llegada:
            fecha = self._sat_fecha_evento_manual('fecha_llegada_manual', _('llegada'))
            if principal:
                visita.registrar_llegada_verificada(fecha, referencia, 'manual')
            else:
                if participante.estado == 'programada':
                    ruta = self._sat_fecha_evento_manual(
                        'fecha_ruta_manual', _('inicio de ruta'), permite_hoy=False)
                    if ruta > fecha:
                        raise UserError(_('La ruta no puede comenzar después de la llegada.'))
                    participante.registrar_inicio_ruta(ruta, 'manual', referencia)
                participante.registrar_llegada(fecha, 'manual', referencia)

        participante = self._gps_participante_responsable()
        if (not participante or participante.estado != 'en_sitio'
                or not participante.fecha_llegada or participante.fecha_salida):
            raise UserError(_('No se pudo confirmar una llegada física activa del técnico responsable.'))

        if self.estado in ('proceso', 'en_ruta'):
            self.action_en_sitio(notificar=False)
        if self.estado != 'en_sitio':
            raise UserError(_('No se pudo sincronizar el ticket con la llegada manual.'))
        # Recuperar la fecha cuando el ticket antiguo ya estaba En sitio pero
        # no tenía fecha propia. La fuente válida es el participante.
        if self.fecha_llegada != participante.fecha_llegada:
            self.write({'fecha_llegada': participante.fecha_llegada})

        grupo = visita.ticket_ids.filtered(
            lambda t: t.requiere_control_externo and t.responsable == self.responsable
            and t.estado == 'en_sitio')
        for ticket in grupo:
            ticket._cancelar_tokens_retiro_pendientes()

        if destino == 'en_revision':
            fecha_revision = self.fecha_inicio_revision or self._sat_fecha_evento_manual(
                'fecha_revision_manual', _('inicio de revisión'))
            if fecha_revision < participante.fecha_llegada:
                raise UserError(_('El inicio de la revisión no puede ser anterior a la llegada.'))
            if fecha_revision > fields.Datetime.now():
                raise UserError(_('El inicio de revisión no puede estar en el futuro.'))
            self.with_context(
                _sat_revision_manual_marca=_SAT_FECHA_REVISION_MANUAL,
                _sat_revision_manual_fecha=fecha_revision,
            ).action_en_revision()

        if self.estado != destino:
            raise UserError(_('No se pudo completar el cambio manual.'))
        # Solo se notifica una llegada nueva del día; no se envían falsos
        # avisos de llegada actual por una regularización histórica. Si se
        # eligió directamente En revisión, su único aviso es el de revisión.
        desde, hasta = self._get_rango_hoy()
        if (destino == 'en_sitio' and nueva_llegada and grupo
                and desde <= participante.fecha_llegada <= hasta):
            try:
                grupo[0].notificar_en_sitio(tickets_grupo=grupo, ubicacion_actual=None)
            except Exception:
                _logger.exception('[SAT-MANUAL] Error notificando llegada visita=%s', visita.id)
        limpiar = {'fecha_ruta_manual': False, 'fecha_llegada_manual': False}
        if destino == 'en_revision':
            limpiar['fecha_revision_manual'] = False
        self.write(limpiar)
        self.message_post(body=_(
            'Cambio manual autorizado por %s: %s → %s. Llegada confirmada: %s.'
        ) % (self.env.user.name, anterior, destino, fields.Datetime.to_string(participante.fecha_llegada)))
        _logger.info('[SAT-MANUAL] ticket=%s usuario=%s anterior=%s destino=%s',
                     self.id, self.env.uid, anterior, destino)
        return True

    def write(self, vals):
        # Completar solo la fecha del estado que realmente se está registrando.
        # No reconstruir horarios anteriores con la hora actual.
        ahora = fields.Datetime.now()
        campos_estado = {
            'en_ruta': 'fecha_en_ruta',
            'en_sitio': 'fecha_llegada',
            'en_revision': 'fecha_inicio_revision',
            'finalizado': 'fecha_finalizacion',
        }
        resultado = True
        for rec in self:
            anterior = rec.estado
            tecnico_anterior = rec.responsable.id
            valores = dict(vals)
            nuevo_estado = valores.get('estado')
            cambio_estado = 'estado' in valores and nuevo_estado != anterior
            campo = campos_estado.get(nuevo_estado) if cambio_estado else None
            # Evaluar también los cambios simultáneos de equipo/tipo desde RPC.
            modalidad = False
            if cambio_estado and nuevo_estado in ('en_ruta', 'en_sitio', 'en_revision'):
                modalidad = rec._get_modalidad_atencion()
                if anterior in ('nuevo', 'proceso') and {'product_alquiler', 'tipo_servicio_id'} & valores.keys():
                    equipo_id = valores.get('product_alquiler', rec.product_alquiler.id)
                    equipo = self.env['alquiler'].browse(equipo_id) if equipo_id else self.env['alquiler']
                    modalidad = rec._modalidad_segun_equipo(
                        equipo, valores.get('tipo_servicio_id', rec.tipo_servicio_id))
            if cambio_estado and nuevo_estado in ('en_ruta', 'en_sitio'):
                if modalidad != 'cliente':
                    raise UserError(_('La atención de taller o remota no utiliza estados de ruta ni llegada.'))
                if valores.get('responsable', rec.responsable.id) != rec.responsable.id:
                    raise UserError(_('Guarde primero la asignación del técnico antes de registrar ruta o llegada.'))
                participante = rec._gps_participante_responsable() if rec.gps_visita_id else False
                origen = (participante.fecha_en_ruta if nuevo_estado == 'en_ruta'
                          else participante.fecha_llegada) if participante else False
                if (not origen or participante.fecha_salida
                        or participante.estado != nuevo_estado):
                    raise UserError(_('El técnico responsable no tiene un evento GPS activo verificado para este estado.'))
                # El origen es siempre el evento del participante, no la fecha enviada por la app.
                valores[campo] = origen
            elif cambio_estado and nuevo_estado == 'en_revision':
                if not modalidad:
                    raise UserError(_('Indique el equipo antes de iniciar la revisión.'))
                if modalidad == 'cliente':
                    if valores.get('responsable', rec.responsable.id) != rec.responsable.id:
                        raise UserError(_('Guarde primero la asignación del técnico antes de iniciar la revisión.'))
                    participante = rec._gps_participante_responsable() if rec.gps_visita_id else False
                    if (anterior != 'en_sitio' or not participante
                            or participante.estado != 'en_sitio'
                            or not participante.fecha_llegada or participante.fecha_salida):
                        raise UserError(_('Debe confirmar la llegada física del técnico responsable antes de iniciar la revisión.'))
                else:
                    if anterior != 'proceso':
                        raise UserError(_('La revisión de taller o remota se inicia desde Asignado.'))
                    if not valores.get('responsable', rec.responsable.id):
                        raise UserError(_('Asigne un técnico responsable antes de iniciar la revisión.'))
                fecha_revision = ahora
                if (self.env.context.get('_sat_revision_manual_marca') is _SAT_FECHA_REVISION_MANUAL
                        and self.env.user.has_group('sat.sat_jefes_group_user')):
                    fecha_revision = fields.Datetime.to_datetime(
                        self.env.context.get('_sat_revision_manual_fecha')) or ahora
                    if fecha_revision > ahora or (modalidad == 'cliente' and fecha_revision < participante.fecha_llegada):
                        raise UserError(_('La fecha manual de revisión no es compatible con la llegada.'))
                valores[campo] = rec[campo] or fecha_revision
            elif campo and not valores.get(campo) and not rec[campo]:
                valores[campo] = ahora
            if (valores.get('responsable') and not rec.fecha_asignacion
                    and not valores.get('fecha_asignacion')):
                valores['fecha_asignacion'] = ahora
            resultado = super(TicketAlquilerTracking, rec).write(valores) and resultado
            if cambio_estado:
                _logger.info('[GPS-TRANSICION] write ticket=%s anterior=%s nuevo=%s visita=%s usuario=%s',
                             rec.name, anterior, rec.estado, rec.gps_visita_id.id, self.env.uid)
                rec._registrar_evento(
                    f"Estado: {anterior} → {rec.estado}. "
                    f"Registrado por: {self.env.user.name}"
                )
            if 'responsable' in vals:
                tecnico_cambio = tecnico_anterior != rec.responsable.id
                if tecnico_cambio:
                    rec._registrar_evento(
                        f"Responsable actualizado: {rec.responsable.name or 'Sin asignar'}"
                    )
            if (not self.env.context.get('sat_gps_geocerca_interna')
                    and (('responsable' in vals and tecnico_anterior != rec.responsable.id)
                         or {'equipo_latitud', 'equipo_longitud', 'product_alquiler', 'tipo_servicio_id'} & set(vals))
                    and rec.requiere_control_externo
                    and rec.estado in ('nuevo', 'proceso', 'en_ruta')
                    and rec.responsable and rec.equipo_tiene_coordenadas):
                vista = rec.gps_visita_id
                if not vista or (vista._gps_puede_sincronizar_ubicacion()
                                  and vista._gps_sincronizar_ubicacion_desde_tickets()):
                    rec._gps_reconciliar_geocerca({})
        return resultado

    # ═══════════════════════════════════════════════════════════════
    #  GEOCERCAS
    # ═══════════════════════════════════════════════════════════════

    def _geocerca_crear(self):
        self.ensure_one()
        if not self.requiere_control_externo:
            return False
        if not self.env['sat.visita.tecnica']._coordenadas_validas(
                self.equipo_latitud, self.equipo_longitud):
            self._registrar_evento('Geocerca pendiente: coordenadas del equipo inválidas')
            return False
        if not self.responsable:
            self._registrar_evento('Geocerca pendiente: falta asignar responsable')
            return False
        vinculo = self.env['tecnico.dispositivo.gps'].sudo().search([
            ('user_id', '=', self.responsable.id),
            ('activo', '=', True),
        ], limit=1)
        if not vinculo:
            self._registrar_evento(
                f"Geocerca pendiente: {self.responsable.name} no tiene dispositivo GPS activo vinculado"
            )
            _logger.warning("[GEO-AUTO] Tecnico %s sin dispositivo GPS", self.responsable.name)
            return False
        cliente = self.partner_id.name or 'Cliente'
        nombre  = f"{self.name} - {cliente}"[:100]
        radio = self._gps_radio_llegada()
        traccar     = self.env['traccar.api.service']
        geofence_id = traccar.crear_geocerca(
            nombre=nombre,
            latitud=self.equipo_latitud,
            longitud=self.equipo_longitud,
            radio_metros=radio,
        )
        if not geofence_id:
            self._registrar_evento("No se pudo crear geocerca en Traccar")
            return False
        vinculado = traccar.vincular_geocerca_dispositivo(
            geofence_id=geofence_id,
            device_id=vinculo.traccar_device_id,
        )
        if not vinculado:
            traccar.borrar_geocerca(geofence_id)
            self._registrar_evento('Geocerca no vinculada; no se registró como activa')
            return False
        self.sudo().with_context(sat_gps_geocerca_interna=True).write({'traccar_geofence_id': geofence_id, 'gps_geofence_device_id': vinculo.traccar_device_id})
        self._registrar_evento(
            f"Geocerca Traccar creada automaticamente "
            f"(ID:{geofence_id}, radio:{radio}m) - "
            f"{self.equipo_latitud:.6f}, {self.equipo_longitud:.6f}"
        )
        return geofence_id

    def _geocerca_borrar(self):
        self.ensure_one()
        if not self.traccar_geofence_id:
            return False
        gid = self.traccar_geofence_id
        device_id = self.gps_geofence_device_id
        api = self.env['traccar.api.service']
        # Retener referencias si Traccar está inaccesible; evitar geocercas huérfanas.
        if device_id and not api.desvincular_geocerca_dispositivo(gid, device_id):
            self._registrar_evento('Geocerca no eliminada: falló desvinculación en Traccar')
            return False
        if not api.borrar_geocerca(gid):
            self._registrar_evento('Geocerca pendiente de eliminación en Traccar')
            return False
        self.sudo().write({'traccar_geofence_id': 0, 'gps_geofence_device_id': 0})
        self._registrar_evento(f'Geocerca Traccar ID:{gid} eliminada')
        return True

    @staticmethod
    def _gps_area_circular(area):
        """Formato CIRCLE(lat lon, radio) creado por este módulo."""
        try:
            m = re.fullmatch(r'\s*CIRCLE\s*\(\s*([+-]?[\d.eE+-]+)\s+([+-]?[\d.eE+-]+)\s*,\s*([+-]?[\d.eE+-]+)\s*\)\s*',
                             str(area or ''), flags=re.I)
            if m:
                centro = tuple(float(x) for x in m.groups())
                if all(math.isfinite(x) for x in centro) and centro[2] > 0:
                    return centro
        except (ValueError, TypeError):
            pass
        return None

    def _gps_reconciliar_geocerca(self, cache, forzar=False):
        """Reutiliza la geocerca correcta, o crea y vincula otra ANTES de retirar la anterior.

        Solo modifica visitas sin llegada. Una falla de API nunca significa
        que la geocerca fue borrada. No elimina una geocerca ajena/compartida.
        """
        self.ensure_one()
        ticket = self.sudo()
        if not ticket.requiere_control_externo:
            return False
        if ticket.estado not in ('nuevo', 'proceso', 'en_ruta') or not ticket.responsable:
            return False
        visita = ticket.gps_visita_id
        if visita and not visita._gps_puede_sincronizar_ubicacion():
            return bool(ticket.traccar_geofence_id)
        if not self.env['sat.visita.tecnica']._coordenadas_validas(
                ticket.equipo_latitud, ticket.equipo_longitud):
            _logger.warning('[GPS-GEO] ticket=%s coordenadas inválidas; no recrear', ticket.name)
            return False
        vinculos = self.env['tecnico.dispositivo.gps'].sudo().search([
            ('user_id', '=', ticket.responsable.id), ('activo', '=', True)], limit=2)
        if len(vinculos) != 1:
            _logger.warning('[GPS-GEO] ticket=%s dispositivo ausente o ambiguo', ticket.name)
            return False
        device = vinculos.traccar_device_id
        # Serializar regeneraciones automáticas/manuales sin esperar otro cron.
        self.env.cr.execute('SELECT pg_try_advisory_xact_lock(%s, %s)', (731904, ticket.id))
        if not self.env.cr.fetchone()[0]:
            _logger.info('[GPS-GEO] ticket=%s regeneración concurrente; siguiente ciclo', ticket.name)
            return False
        ticket.invalidate_recordset(['traccar_geofence_id', 'gps_geofence_device_id'])
        old_id = ticket.traccar_geofence_id
        api = self.env['traccar.api.service']
        if 'geocercas' not in cache:
            cache['geocercas'] = api.get_all_geofences()
        remotas = cache['geocercas']
        if remotas is None and old_id:
            _logger.warning('[GPS-GEO] ticket=%s consulta no disponible; se conserva geocerca=%s', ticket.name, old_id)
            return not forzar and ticket.gps_geofence_device_id == device
        anterior = remotas.get(old_id) if remotas is not None else None
        # El snapshot puede haberse tomado antes de otra regeneración.
        if old_id and anterior is None and remotas is not None:
            remotas = api.get_all_geofences()
            cache['geocercas'] = remotas
            if remotas is None:
                return not forzar and ticket.gps_geofence_device_id == device
            anterior = remotas.get(old_id)
        circulo = self._gps_area_circular(anterior.get('area')) if anterior else None
        radio = ticket._gps_radio_llegada()
        correcta = (circulo and abs(circulo[2] - radio) <= 1
                    and self._haversine_metros(circulo[0], circulo[1],
                                                ticket.equipo_latitud, ticket.equipo_longitud) <= 2
                    and ticket.gps_geofence_device_id == device)
        if correcta and not forzar:
            return True
        nuevo = ticket._geocerca_crear()
        if not nuevo:
            _logger.warning('[GPS-GEO] ticket=%s no se pudo regenerar; anterior=%s conservada',
                            ticket.name, old_id)
            return False
        if remotas is not None:
            remotas[nuevo] = {'id': nuevo, 'name': '%s - %s' % (ticket.name, ticket.partner_id.name or 'Cliente'),
                              'area': 'CIRCLE(%s %s, %s)' % (ticket.equipo_latitud, ticket.equipo_longitud, radio)}
        if old_id and old_id != nuevo and anterior:
            propia = str(anterior.get('name') or '').startswith('%s - ' % ticket.name)
            compartida = ticket.search_count([('id', '!=', ticket.id),
                                               ('traccar_geofence_id', '=', old_id)])
            if propia and not compartida:
                if api.borrar_geocerca(old_id):
                    remotas.pop(old_id, None)
                else:
                    ticket._registrar_evento('Geocerca anterior ID:%s no pudo retirarse; revisar en Traccar' % old_id)
                    _logger.warning('[GPS-GEO] ticket=%s limpieza pendiente geocerca=%s', ticket.name, old_id)
            else:
                _logger.warning('[GPS-GEO] ticket=%s geocerca anterior=%s ajena o compartida; no se elimina', ticket.name, old_id)
        _logger.info('[GPS-GEO] ticket=%s anterior=%s nueva=%s device=%s',
                     ticket.name, old_id, nuevo, device)
        return True

    @api.model
    def _gps_preparar_ubicacion_visita(self, visita, cache, tecnico=None):
        """Verificación previa a movimiento/llegada, incluida la recuperación automática."""
        fisicos = visita.ticket_ids.filtered('requiere_control_externo')
        if visita.ticket_ids and not fisicos:
            return False
        # Una visita antigua mezclada debe regularizarse sin mover su ubicación.
        if (visita._gps_puede_sincronizar_ubicacion()
                and fisicos != visita.ticket_ids):
            _logger.warning('[GPS-GEO] visita=%s contiene tickets no presenciales; revisar vínculos', visita.id)
            return False
        if not visita._gps_sincronizar_ubicacion_desde_tickets():
            return False
        if not visita._gps_puede_sincronizar_ubicacion():
            return True  # Nunca mover el destino después de una llegada.
        tickets = fisicos.filtered(lambda t: t.estado in ('nuevo', 'proceso', 'en_ruta')
                                             and t.responsable and (not tecnico or t.responsable == tecnico))
        # Un apoyo puede participar sin tener un ticket propio.
        if not tickets:
            return bool(tecnico and tecnico != visita.tecnico_id)
        resultados = [t._gps_reconciliar_geocerca(cache) for t in tickets]
        return all(resultados)

    def action_crear_geocerca_manual(self):
        self.ensure_one()
        if not self.requiere_control_externo:
            raise UserError(_('Esta atención no requiere una geocerca de cliente.'))
        if self.estado not in ('nuevo', 'proceso', 'en_ruta'):
            raise UserError(_('Solo puede regenerar geocercas de tickets pendientes de llegada.'))
        if not self.gps_visita_id and self.estado in ('nuevo', 'proceso'):
            # Recuperar un vínculo faltante sin inventar una fecha de ruta.
            self._gps_vincular_visita_si_corresponde()
        visita = self.gps_visita_id
        if visita:
            if not visita._gps_puede_sincronizar_ubicacion():
                raise UserError(_('La visita tiene evidencia de llegada/salida; no se cambia su geocerca.'))
            if not visita._gps_sincronizar_ubicacion_desde_tickets():
                raise UserError(_('Los equipos de esta visita no tienen una ubicación de sede coherente.'))
        result = self._gps_reconciliar_geocerca({}, forzar=True)
        return {'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {'title': 'Geocerca regenerada' if result else 'Geocerca pendiente',
                           'message': ('Geocerca ID:%s sincronizada desde el ticket y la visita.' % self.traccar_geofence_id
                                       if result else 'No se pudo regenerar. Revise los registros; se conserva la referencia anterior.'),
                           'type': 'success' if result else 'warning',
                           'sticky': not result}}

    # ═══════════════════════════════════════════════════════════════
    #  CALCULO DE TIEMPOS
    # ═══════════════════════════════════════════════════════════════

    @api.depends(
        'fecha_en_ruta', 'fecha_llegada', 'fecha_salida_sitio',
        'fecha_finalizacion', 'fecha_asignacion', 'agenda',
    )
    def _compute_tiempos_tracking(self):
        for rec in self:
            if rec.fecha_en_ruta and rec.fecha_llegada:
                delta = rec.fecha_llegada - rec.fecha_en_ruta
                rec.tiempo_traslado_minutos = round(delta.total_seconds() / 60, 1)
            else:
                rec.tiempo_traslado_minutos = 0
            fin_sitio = rec.fecha_salida_sitio
            if rec.fecha_llegada and fin_sitio:
                delta = fin_sitio - rec.fecha_llegada
                rec.tiempo_en_sitio_minutos = round(delta.total_seconds() / 60, 1)
            else:
                rec.tiempo_en_sitio_minutos = 0
            if rec.fecha_asignacion and rec.fecha_finalizacion:
                delta = rec.fecha_finalizacion - rec.fecha_asignacion
                rec.tiempo_total_atencion_minutos = round(delta.total_seconds() / 60, 1)
            else:
                rec.tiempo_total_atencion_minutos = 0
            if rec.fecha_llegada and rec.agenda:
                delta = rec.fecha_llegada - rec.agenda
                rec.diferencia_puntualidad_minutos = round(delta.total_seconds() / 60, 1)
                rec.es_puntual = rec.diferencia_puntualidad_minutos <= 15
            else:
                rec.diferencia_puntualidad_minutos = 0
                rec.es_puntual = False

    # ═══════════════════════════════════════════════════════════════
    #  HELPERS DE REGISTRO
    # ═══════════════════════════════════════════════════════════════

    def _chatter_tracking(self, mensaje):
        try:
            self.message_post(
                body=mensaje,
                message_type='comment',
                subtype_xmlid='mail.mt_note',
            )
        except Exception as e:
            _logger.error("[TRACKING] Error chatter en %s: %s", self.name, e)

    def _append_tracking_log(self, mensaje):
        from pytz import timezone as pytz_tz, UTC
        ahora = fields.Datetime.now()
        try:
            local = UTC.localize(ahora).astimezone(pytz_tz('America/Lima'))
            ts = local.strftime('%d/%m/%Y %H:%M:%S')
        except Exception:
            ts = ahora.strftime('%d/%m/%Y %H:%M:%S')
        log_actual  = self.tracking_log or ''
        nueva_linea = f"[{ts}] {mensaje}"
        self.tracking_log = f"{log_actual}\n{nueva_linea}" if log_actual else nueva_linea

    def _registrar_impedimento_tracking(self, mensaje):
        for ticket in self:
            ultima = (ticket.tracking_log or '').splitlines()
            if not ultima or not ultima[-1].endswith(mensaje):
                ticket._registrar_evento(mensaje)

    def _registrar_evento(self, mensaje):
        self._append_tracking_log(mensaje)
        self._chatter_tracking(mensaje)

    def _get_tickets_misma_visita(self, tickets_pool):
        self.ensure_one()
        if not self.requiere_control_externo or not self.agenda or not self.partner_id:
            return self
        ventana    = timedelta(minutes=30)
        agenda_ini = self.agenda - ventana
        agenda_fin = self.agenda + ventana
        misma_visita = tickets_pool.filtered(lambda t: (
            t.requiere_control_externo
            and t.partner_id.id == self.partner_id.id
            and t.responsable.id == self.responsable.id
            and t.agenda
            and agenda_ini <= t.agenda <= agenda_fin
            and (not self.equipo_latitud or not self.equipo_longitud
                 or (t.equipo_latitud and t.equipo_longitud
                     and self._haversine_metros(self.equipo_latitud, self.equipo_longitud,
                                                t.equipo_latitud, t.equipo_longitud) <= 200))
        ))
        return misma_visita if misma_visita else self

    @staticmethod
    def _gps_fecha_evento(datos):
        """Solo devuelve una hora de evento explícita; nunca usa serverTime/fixTime como sustitutos."""
        valor = (datos or {}).get('eventTime')
        if not valor:
            return None
        try:
            if isinstance(valor, datetime):
                dt = valor
            else:
                dt = datetime.fromisoformat(str(valor).strip().replace('Z', '+00:00'))
            if not dt.tzinfo:
                return None
            utc = dt.astimezone(timezone.utc).replace(tzinfo=None)
            if utc > fields.Datetime.now() + timedelta(minutes=2):
                return None
            return utc
        except (ValueError, TypeError, OverflowError):
            return None

    @staticmethod
    def _gps_posicion_valida(pos, max_edad_min=10):
        """Para crons: la antigüedad y validez de una posición son obligatorias."""
        if not pos or pos.get('valid') is not True:
            return False
        valor = pos.get('fixTime')
        if not valor:
            return False
        try:
            dt = datetime.fromisoformat(str(valor).replace('Z', '+00:00'))
            if not dt.tzinfo:
                return False
            edad = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()
            return -120 <= edad <= max_edad_min * 60
        except (ValueError, TypeError, OverflowError):
            return False

    def _registrar_deteccion_salida(self, lat=None, lon=None, fecha_evento=None, fuente='cron'):
        """Detección != salida confirmada, != ticket finalizado."""
        self.ensure_one()
        if not self.requiere_control_externo or self.fecha_salida_sitio:
            return
        if self.gps_salida_detectada_utc and fecha_evento and fecha_evento >= self.gps_salida_detectada_utc:
            return
        vals = {'gps_salida_fuente': fuente}
        if fecha_evento:
            vals['gps_salida_detectada_utc'] = fecha_evento
        # Si falta hora de evento, no presentar 'ahora' como hora GPS.
        if lat is not None:
            vals['gps_salida_latitud'] = lat
        if lon is not None:
            vals['gps_salida_longitud'] = lon
        self.sudo().write(vals)

    # ═══════════════════════════════════════════════════════════════
    #  LÓGICA DE RETIRO PENDIENTE (NUEVO v7)
    #
    #  Punto de entrada único: _evaluar_salida_geocerca()
    #  Llamado SOLO desde _gps_procesar_salida y cron_gps_detectar_salida
    #  en reemplazo de action_registrar_salida_sitio directo.
    #
    #  Reglas:
    #   1. Ya tiene token pendiente → no hacer nada, ya se preguntó
    #   2. Tiempo >= 60 min Y distancia >= 2 km → registrar salida física
    #   3. Cualquier otro caso → crear token y enviar link al técnico
    # ═══════════════════════════════════════════════════════════════

    def _evaluar_salida_geocerca(self, lat_actual=None, lon_actual=None,
                                fecha_evento=None, fuente='cron'):
        """Un geofenceExit aislado NO solicita retiro ni genera tokens.

        El cron 115 debe verificar posiciones GPS sucesivas a >150 m antes
        de registrar una salida física. No se envían WhatsApp prematuros.
        """
        self.ensure_one()
        if not self.requiere_control_externo:
            return 'no_aplica'
        if self.fecha_salida_sitio:
            return 'salida_ya_registrada'
        _logger.info(
            '[RETIRO] ticket=%s aviso GPS preliminar (%s); '
            'pendiente de doble comprobación fuera de 150m',
            self.name, fuente,
        )
        return 'pendiente_verificacion_gps'

    def action_reenviar_aviso_retiro(self):
        """Reintento explícito si el proveedor falló, sin duplicar tokens."""
        for ticket in self:
            if not ticket.requiere_control_externo:
                raise UserError(_('Esta acción GPS solo corresponde a una atención presencial en cliente.'))
            token = self.env['ticket.retiro.token'].sudo().search([
                ('ticket_id', '=', ticket.id), ('estado', '=', 'pendiente')
            ], limit=1)
            if not token:
                raise UserError('No existe solicitud de retiro pendiente para reenviar.')
            base_url = self.env['ir.config_parameter'].sudo().get_param('web.base.url') or ''
            url = f"{base_url.rstrip('/')}/sat/retiro/{token.token}"
            minutos = max(0, (fields.Datetime.now() - ticket.fecha_llegada).total_seconds() / 60) if ticket.fecha_llegada else 0
            try:
                ticket.notificar_retiro_pendiente(link=url, tiempo_en_sitio=minutos)
                ticket.sudo().write({'gps_aviso_retiro_estado': 'solicitado', 'gps_aviso_retiro_error': False})
                ticket._registrar_evento('Reintento de aviso retiro solicitado al proveedor; entrega no verificada')
            except Exception as exc:
                ticket.sudo().write({'gps_aviso_retiro_estado': 'error', 'gps_aviso_retiro_error': str(exc)})
                ticket._registrar_evento(f'Fallo reintento aviso retiro: {exc}')
                raise UserError(f'No se pudo reenviar la notificación: {exc}') from exc
        return True

    def _cancelar_tokens_retiro_pendientes(self):
        """
        Cancela tokens pendientes del ticket cuando el técnico regresa a la geocerca.
        """
        self.ensure_one()
        tokens = self.env['ticket.retiro.token'].sudo().search([
            ('ticket_id', '=', self.id),
            ('estado',    '=', 'pendiente'),
        ])
        if tokens:
            for t in tokens:
                t.cancelar()
            self._registrar_evento(
                "Técnico regresó a la geocerca — confirmación de retiro cancelada"
            )
            try:
                self.notificar_retiro_cancelado()
            except Exception as e:
                _logger.error("[RETIRO] Error notificando cancelación: %s", e)

    # ═══════════════════════════════════════════════════════════════
    #  TRANSICIONES DE ESTADO
    #  Sin cambios respecto a v6
    # ═══════════════════════════════════════════════════════════════

    def action_en_ruta(self, notificar=True):
        """La ruta empieza en la visita; jamás por movimiento genérico."""
        for ticket in self:
            if not ticket.requiere_control_externo:
                raise UserError(_('Esta acción GPS solo corresponde a una atención presencial en cliente.'))
            visita = ticket.gps_visita_id
            _logger.info('[GPS-TRANSICION] action_en_ruta ticket=%s estado=%s visita=%s estado_visita=%s',
                         ticket.name, ticket.estado, visita.id if visita else None,
                         visita.estado if visita else None)
            if not visita:
                _logger.warning('[GPS-BLOQUEO] ticket=%s razon=sin_gps_visita', ticket.name)
                raise UserError(_('Asigne una visita física antes de iniciar ruta.'))
            participante = ticket._gps_participante_responsable()
            if not participante or participante.estado != 'en_ruta':
                _logger.warning('[GPS-BLOQUEO] ticket=%s visita=%s razon=visita_no_en_ruta estado=%s',
                                ticket.name, visita.id, visita.estado)
                raise UserError(_('Inicie el recorrido del técnico responsable.'))
            if ticket.responsable == visita.tecnico_id:
                visita._validar_siguiente_ruta()
            if ticket.estado == 'proceso':
                ticket.write({'estado': 'en_ruta', 'fecha_en_ruta': participante.fecha_en_ruta})
                _logger.info('[GPS-TRANSICION] ticket=%s estado_final=%s fecha_en_ruta=%s',
                             ticket.name, ticket.estado, ticket.fecha_en_ruta)
            else:
                _logger.info('[GPS-DIAG] ticket=%s sin transicion action_en_ruta estado_actual=%s',
                             ticket.name, ticket.estado)
        return True

    def action_en_sitio(self, notificar=True, fecha_evento=None):
        """La llegada física se registra y notifica UNA VEZ en la visita."""
        for ticket in self:
            if not ticket.requiere_control_externo:
                raise UserError(_('Esta acción GPS solo corresponde a una atención presencial en cliente.'))
            visita = ticket.gps_visita_id
            if not visita:
                raise UserError(_('El ticket no está asociado a una visita física.'))
            participante = ticket._gps_participante_responsable()
            if not participante or not participante.fecha_llegada:
                raise UserError(_('El técnico responsable no tiene llegada física confirmada.'))
            if ticket.estado in ('proceso', 'en_ruta'):
                ticket.write({'estado': 'en_sitio', 'fecha_llegada': participante.fecha_llegada})
            ticket._cancelar_tokens_retiro_pendientes()
        return True

    def action_en_revision(self):
        ahora = fields.Datetime.now()
        procesados = self.browse()
        for ticket in self:
            if ticket in procesados:
                continue
            modalidad = ticket._get_modalidad_atencion()
            if not modalidad:
                raise UserError(_('Indique el equipo antes de iniciar la revisión.'))
            if modalidad != 'cliente':
                if ticket.estado == 'en_revision':
                    continue
                if ticket.estado != 'proceso':
                    raise UserError(_('Solo puede iniciar la revisión desde Asignado.'))
                if not ticket.responsable:
                    raise UserError(_('Asigne un técnico responsable antes de iniciar la revisión.'))
                ticket.write({'estado': 'en_revision', 'fecha_inicio_revision': ahora})
                ticket._registrar_evento(
                    'Inicio de revisión en taller' if modalidad == 'taller'
                    else 'Inicio de asistencia remota')
                procesados |= ticket
                continue
            if ticket.estado != 'en_sitio':
                raise UserError(_('Solo puede iniciar revisión desde En sitio.'))
            participante = ticket._gps_participante_responsable() if ticket.gps_visita_id else False
            if (not participante or participante.estado != 'en_sitio'
                    or not participante.fecha_llegada or participante.fecha_salida):
                raise UserError(_('El técnico no tiene presencia física activa.'))
            grupo = ticket.gps_visita_id.ticket_ids.filtered(
                lambda t: t.requiere_control_externo and t.responsable == ticket.responsable
                and t.estado == 'en_sitio')
            for miembro in grupo:
                vals = {'estado': 'en_revision'}
                if not miembro.fecha_inicio_revision:
                    vals['fecha_inicio_revision'] = ahora
                miembro.write(vals)
                miembro._registrar_evento('Inicio de revisión de la visita física')
            procesados |= grupo
            try:
                desde, hasta = ticket._get_rango_hoy()
                fecha_manual = self.env.context.get('_sat_revision_manual_fecha') if (
                    self.env.context.get('_sat_revision_manual_marca') is _SAT_FECHA_REVISION_MANUAL) else False
                if not fecha_manual or desde <= fields.Datetime.to_datetime(fecha_manual) <= hasta:
                    ticket.notificar_en_revision()
            except Exception:
                _logger.exception('[TRACKING] Error notificando revisión visita=%s', ticket.gps_visita_id.id)
        return True

    def action_registrar_salida_sitio(self, notificar=True, fecha_salida=None, fuente='manual'):
        """La visita confirma la salida; este método no finaliza servicios."""
        for ticket in self:
            if not ticket.requiere_control_externo:
                raise UserError(_('Esta acción GPS solo corresponde a una atención presencial en cliente.'))
            visita = ticket.gps_visita_id
            if not visita:
                raise UserError(_('Vincule el ticket a una visita física.'))
            participante = ticket._gps_participante_responsable()
            if participante and participante.tecnico_id != visita.tecnico_id:
                if participante.fecha_salida:
                    if not ticket.fecha_salida_sitio:
                        ticket.write({'fecha_salida_sitio': participante.fecha_salida})
                    continue
                if fuente.lower() not in ('manual', 'confirmacion_manual', 'traccar'):
                    raise UserError(_('Fuente de salida no reconocida.'))
                fecha = fecha_salida or fields.Datetime.now()
                if fuente.lower() == 'traccar' and not fecha_salida:
                    raise UserError(_('La salida GPS requiere fecha original.'))
                referencia = ('odoo-user:%s' % self.env.uid if fuente.lower() != 'traccar'
                              else self.env.context.get('traccar_event_reference'))
                if not referencia:
                    raise UserError(_('Falta la referencia de la salida.'))
                participante.registrar_salida(
                    fecha, 'traccar' if fuente.lower() == 'traccar' else 'manual', referencia)
                if not ticket.fecha_salida_sitio:
                    ticket.write({'fecha_salida_sitio': participante.fecha_salida})
                continue
            if visita.fecha_salida:
                if not ticket.fecha_salida_sitio:
                    ticket.write({'fecha_salida_sitio': visita.fecha_salida})
                continue
            # No se permite inventar fechas GPS a partir de la hora de Odoo.
            if fuente.lower() not in ('manual', 'confirmacion_manual', 'traccar'):
                raise UserError(_('Fuente de salida no reconocida.'))
            if fuente.lower() == 'traccar' and not fecha_salida:
                raise UserError(_('La salida GPS requiere fecha original del evento.'))
            fecha = fecha_salida or fields.Datetime.now()
            referencia = 'odoo-user:%s' % self.env.uid if fuente.lower() != 'traccar' else self.env.context.get('traccar_event_reference')
            if not referencia:
                raise UserError(_('Falta referencia verificable del evento GPS.'))
            visita.registrar_salida_confirmada(fecha, 'traccar' if fuente.lower() == 'traccar' else 'manual', referencia)
        return True

    def action_proceso(self):
        ahora = fields.Datetime.now()
        for ticket in self:
            if not ticket.fecha_asignacion:
                ticket.fecha_asignacion = ahora
            ticket._registrar_evento(
                f"Ticket asignado a {ticket.responsable.name or 'N/A'}"
            )
        return super().action_proceso()

    def _registrar_finalizacion_tracking(self):
        self = self.filtered(lambda ticket: ticket.estado == 'finalizado')
        ahora = fields.Datetime.now()
        for ticket in self:
            vals = {}
            if not ticket.fecha_finalizacion:
                vals['fecha_finalizacion'] = ahora
            if vals:
                ticket.write(vals)
            ticket._registrar_evento("Ticket finalizado")
            if (ticket.requiere_control_externo and (not ticket.gps_visita_id
                    or ticket.gps_visita_id.estado in ('salida_confirmada', 'cancelada'))):
                ticket._geocerca_borrar()
            # Mantener el aviso de cierre existente para no perder el envío al cliente.
            try:
                ticket.notificar_finalizado()
            except Exception as e:
                _logger.error("[TRACKING] Error notificando finalizado: %s", e)

    # ═══════════════════════════════════════════════════════════════
    #  CRONS — RED DE SEGURIDAD GPS
    # ═══════════════════════════════════════════════════════════════

    @api.model
    def _gps_preparar_agenda_pendiente(self, tecnico, desde, hasta):
        """Recupera vínculos faltantes, sin alterar fechas ni visitas con historial."""
        pendientes = self.sudo().search([
            ('responsable', '=', tecnico.id), ('estado', '=', 'proceso'),
            ('agenda', '>=', desde), ('agenda', '<=', hasta),
        ], order='agenda asc, id asc').filtered('requiere_control_externo')
        for ticket in pendientes:
            try:
                with self.env.cr.savepoint():
                    visita = ticket.gps_visita_id
                    # Solo recuperar un vínculo cancelado o cerrado sin evidencia propia.
                    if visita and visita.estado in ('cancelada', 'salida_confirmada'):
                        if any((ticket.fecha_en_ruta, ticket.fecha_llegada,
                                ticket.fecha_inicio_revision, ticket.fecha_salida_sitio,
                                ticket.fecha_finalizacion)):
                            _logger.warning('[GPS-AGENDA] ticket=%s visita=%s requiere_revision_historial', ticket.name, visita.id)
                            continue
                        if any(p.fecha_en_ruta or p.fecha_llegada or p.fecha_salida
                               for p in ticket.gps_participante_ids):
                            _logger.warning('[GPS-AGENDA] ticket=%s visita=%s requiere_revision_participantes', ticket.name, visita.id)
                            continue
                        ticket.with_context(sat_gps_vinculacion_interna=True).write({
                            'gps_visita_id': False, 'gps_participante_ids': [(5, 0, 0)],
                        })
                        _logger.info('[GPS-AGENDA] ticket=%s desvinculado_de_visita_inactiva=%s sin_historial', ticket.name, visita.id)
                    if not ticket.gps_visita_id:
                        ticket._gps_vincular_visita_si_corresponde()
                        _logger.info('[GPS-AGENDA] ticket=%s recuperacion_vinculo=%s', ticket.name, ticket.gps_visita_id.id)
                    if not ticket.gps_visita_id:
                        _logger.warning('[GPS-BLOQUEO] ticket=%s sin_visita cliente=%s coordenadas=%s,%s',
                                        ticket.name, ticket.partner_id.id, ticket.equipo_latitud, ticket.equipo_longitud)
            except Exception:
                _logger.exception('[GPS-AGENDA] error_recuperando ticket=%s', ticket.name)
        return pendientes

    @api.model
    def cron_gps_detectar_movimiento(self):
        """Diagnóstico integral del cron 113 sin modificar reglas de elegibilidad.

        Cada rechazo deja una causa concreta en el log de Odoo. No escribe
        reiteradamente en chatter ni altera la evidencia GPS.
        """
        ahora = fields.Datetime.now()
        _logger.info('[CRON-MOVIMIENTO] INICIO cron=113 utc=%s', ahora)
        posiciones = self.env['traccar.api.service'].get_all_positions()
        if not posiciones:
            _logger.warning('[GPS-BLOQUEO] cron=113 razon=sin_posiciones_traccar')
            return True

        Config = self.env['ir.config_parameter'].sudo()
        Vinculo = self.env['tecnico.dispositivo.gps'].sudo()
        Visita = self.env['sat.visita.tecnica'].sudo()
        vinculos = Vinculo.search([('activo', '=', True)])
        _logger.info('[GPS-DIAG] cron=113 vinculos_activos=%s devices_con_posicion=%s',
                     len(vinculos), sorted(posiciones))
        contadores = {'evaluados': 0, 'candidatas': 0, 'inicios': 0, 'errores': 0}
        cache_geo = {}

        for vinculo in vinculos:
            contadores['evaluados'] += 1
            device = vinculo.traccar_device_id
            tecnico = vinculo.user_id
            try:
                pos = posiciones.get(device)
                _logger.info('[GPS-DIAG] device=%s tecnico_id=%s tecnico=%s pos_id=%s '
                             'valid=%s fixTime=%s accuracy=%s',
                             device, tecnico.id, tecnico.name,
                             pos.get('id') if pos else None,
                             pos.get('valid') if pos else None,
                             pos.get('fixTime') if pos else None,
                             (pos.get('accuracy', (pos.get('attributes') or {}).get('accuracy'))
                              if pos else None))
                if not self._gps_posicion_valida(pos, max_edad_min=5):
                    _logger.warning('[GPS-BLOQUEO] device=%s razon=posicion_invalida_o_antigua '
                                    'fixTime=%s valid=%s limite_min=5', device,
                                    pos.get('fixTime') if pos else None,
                                    pos.get('valid') if pos else None)
                    continue

                lat, lon = float(pos['latitude']), float(pos['longitude'])
                if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
                    _logger.warning('[GPS-BLOQUEO] device=%s razon=coordenadas_invalidas lat=%s lon=%s', device, lat, lon)
                    continue
                precision = pos.get('accuracy')
                if precision is None:
                    precision = (pos.get('attributes') or {}).get('accuracy')
                if precision is not None and float(precision) > 100:
                    _logger.warning('[GPS-BLOQUEO] device=%s razon=precision_insuficiente accuracy=%sm max=100m', device, precision)
                    continue
                dt = datetime.fromisoformat(str(pos['fixTime']).replace('Z', '+00:00'))
                instante = dt.astimezone(timezone.utc).replace(tzinfo=None)
                if instante > ahora + timedelta(minutes=2):
                    _logger.warning('[GPS-BLOQUEO] device=%s razon=fix_futuro fix=%s ahora=%s', device, instante, ahora)
                    continue

                agenda_desde, agenda_hasta = self._get_rango_hoy()
                clave = 'sat.gps.movimiento.%s' % device
                self._gps_preparar_agenda_pendiente(tecnico, agenda_desde, agenda_hasta)
                visita = Visita._gps_siguiente_visita_principal(tecnico, agenda_desde, agenda_hasta)
                if not visita or visita.estado != 'programada':
                    _logger.info('[GPS-SECUENCIA] device=%s sin_siguiente_programada visita=%s estado=%s', device, visita.id, visita.estado)
                    Config.set_param(clave, '')
                    continue
                if not self._gps_preparar_ubicacion_visita(visita, cache_geo, tecnico):
                    Config.set_param(clave, '')
                    _logger.warning('[GPS-BLOQUEO] movimiento visita=%s ubicación/geocerca pendiente', visita.id)
                    continue
                tickets = visita.ticket_ids.filtered(lambda t: t.requiere_control_externo and t.responsable == tecnico and t.estado == 'proceso')
                if (not tickets or not any(t.traccar_geofence_id for t in tickets)
                        or not visita._coordenadas_validas(visita.latitud, visita.longitud)):
                    Config.set_param(clave, '')
                    _logger.warning('[GPS-BLOQUEO] device=%s visita=%s primera_visita_no_elegible tickets=%s coordenadas=%s,%s', device, visita.id, [(t.name, t.estado, t.traccar_geofence_id) for t in tickets], visita.latitud, visita.longitud)
                    continue
                metros = self._haversine_metros(lat, lon, visita.latitud, visita.longitud)
                _logger.info('[GPS-AGENDA] device=%s visita=%s agenda=%s distancia_m=%.1f tickets=%s',
                             device, visita.id, visita.agenda, metros, tickets.mapped('name'))
                if metros <= 150:
                    # El cron de llegada verifica presencia sin inventar un recorrido.
                    Config.set_param(clave, '')
                    continue
                contadores['candidatas'] += 1

                actual = {'visita': visita.id, 'lat': lat, 'lon': lon,
                          'ts': instante.isoformat(), 'pos_id': pos.get('id'),
                          'sede': [visita.latitud, visita.longitud]}
                previo_txt = Config.get_param(clave, default='')
                try:
                    previo = json.loads(previo_txt) if previo_txt else None
                except (ValueError, TypeError):
                    previo = None
                    _logger.warning('[GPS-DIAG] device=%s visita=%s anclaje_json_invalido', device, visita.id)
                if previo and previo.get('visita') == visita.id and previo.get('sede') != actual['sede']:
                    Config.set_param(clave, json.dumps(actual))
                    continue
                if not previo or previo.get('visita') != visita.id:
                    salida_txt = Config.get_param('sat.gps.encadenamiento.%s' % device, default='')
                    try:
                        salida = json.loads(salida_txt) if salida_txt else {}
                        salida_dt = datetime.fromisoformat(salida['confirmada']) if salida else None
                        ancla = salida.get('ancla', {})
                        anterior_dt = datetime.fromisoformat(ancla['ts']) if ancla else None
                        if (salida_dt and anterior_dt and salida.get('tecnico') == tecnico.id
                                and salida.get('visita') != visita.id
                                and visita.agenda.date() >= agenda_desde.date()
                                and 0 <= (instante - salida_dt).total_seconds() <= 600
                                and 0 < (instante - anterior_dt).total_seconds() <= 600
                                and str(ancla.get('pos_id')) != str(actual['pos_id'])):
                            previo = dict(ancla, visita=visita.id, sede=actual['sede'])
                            Config.set_param(clave, json.dumps(previo))
                            _logger.info('[GPS-ENCADENAMIENTO] device=%s anterior=%s siguiente=%s anclaje_salida_reutilizado', device, salida['visita'], visita.id)
                    except (ValueError, TypeError, KeyError):
                        _logger.warning('[GPS-ENCADENAMIENTO] device=%s evidencia_invalida', device)
                if not previo or previo.get('visita') != visita.id:
                    Config.set_param(clave, json.dumps(actual))
                    _logger.info('[GPS-DIAG] device=%s visita=%s primera_observacion pos_id=%s fix=%s',
                                 device, visita.id, pos.get('id'), instante)
                    continue
                anterior = datetime.fromisoformat(previo['ts'])
                segundos = (instante - anterior).total_seconds()
                if segundos <= 0:
                    _logger.info('[GPS-BLOQUEO] device=%s visita=%s razon=tiempo_no_avanza segundos=%.0f',
                                 device, visita.id, segundos)
                    continue
                if str(previo.get('pos_id')) == str(actual['pos_id']):
                    _logger.info('[GPS-BLOQUEO] device=%s visita=%s razon=misma_posicion pos_id=%s',
                                 device, visita.id, actual['pos_id'])
                    continue
                # El anclaje puede permanecer durante toda la espera del día.
                # La posición ACTUAL sigue necesitando validez y antigüedad <= 5 min.
                if anterior < agenda_desde or anterior > agenda_hasta:
                    Config.set_param(clave, json.dumps(actual))
                    _logger.info('[GPS-DIAG] device=%s visita=%s anclaje_de_otro_dia_reiniciado', device, visita.id)
                    continue
                if segundos > 600:
                    _logger.info('[GPS-DIAG] device=%s visita=%s anclaje_conservado segundos=%.0f', device, visita.id, segundos)
                if segundos < 30:
                    _logger.info('[GPS-BLOQUEO] device=%s visita=%s razon=intervalo_inferior_30s segundos=%.0f',
                                 device, visita.id, segundos)
                    continue
                desplazamiento = self._haversine_metros(previo['lat'], previo['lon'], lat, lon)
                distancia_antes = self._haversine_metros(previo['lat'], previo['lon'], visita.latitud, visita.longitud)
                distancia_ahora = self._haversine_metros(lat, lon, visita.latitud, visita.longitud)
                if desplazamiento < 300:
                    _logger.info('[GPS-BLOQUEO] device=%s visita=%s razon=desplazamiento_menor_300m '
                                 'desplazamiento=%.0fm segundos=%.0f anclaje_conservado=si',
                                 device, visita.id, desplazamiento, segundos)
                    continue

                referencia = 'traccar-movement:%s@%s' % (device, instante.isoformat())
                _logger.info('[GPS-TRANSICION] INICIO device=%s visita=%s tickets=%s '
                             'desplazamiento=%.0fm acercamiento=%.0fm referencia=%s',
                             device, visita.id, [(t.name, t.estado) for t in visita.ticket_ids],
                             desplazamiento, distancia_antes - distancia_ahora, referencia)
                with self.env.cr.savepoint():
                    iniciado = visita.registrar_inicio_ruta_gps(
                        instante, referencia, ubicacion_actual={'latitude': lat, 'longitude': lon})
                if iniciado:
                    Config.set_param('sat.gps.encadenamiento.%s' % device, '')
                    contadores['inicios'] += 1
                    _logger.info('[GPS-TRANSICION] EXITO device=%s visita=%s estado_visita=%s '
                                 'tickets_despues=%s', device, visita.id, visita.estado,
                                 [(t.name, t.estado) for t in visita.ticket_ids])
                else:
                    _logger.warning('[GPS-TRANSICION] RECHAZADO device=%s visita=%s '
                                    'registrar_inicio_ruta_gps devolvio False', device, visita.id)
                Config.set_param(clave, '')
            except Exception:
                contadores['errores'] += 1
                _logger.exception('[GPS-ERROR] cron=113 device=%s tecnico=%s', device, tecnico.id)
        _logger.info('[CRON-MOVIMIENTO] FIN cron=113 resumen=%s', contadores)
        # Los técnicos de apoyo se verifican por separado. No se modifican
        # los estados del ticket ni el flujo heredado del técnico principal.
        try:
            self._cron_gps_participantes_apoyo(posiciones, ahora)
        except Exception:
            _logger.exception('[GPS-APOYO] Falló la evaluación de participantes; cron 113 principal conservado')
        return True

    @api.model
    def _gps_radio_llegada(self):
        """Usa el radio configurado, sin superar la zona de permanencia."""
        valor = self.env['ir.config_parameter'].sudo().get_param(
            'traccar.geocerca_radio_metros', '150')
        try:
            radio = float(valor)
            if not math.isfinite(radio) or radio <= 0:
                raise ValueError('Radio no válido')
        except (TypeError, ValueError):
            _logger.warning('[GPS-LLEGADA] radio inválido=%s; se usa 150m', valor)
            radio = 150.0
        if radio > UMBRAL_METROS_SALIDA:
            _logger.warning('[GPS-LLEGADA] radio configurado=%sm limitado a %sm '
                            'para no contradecir el umbral de salida',
                            radio, UMBRAL_METROS_SALIDA)
        return min(radio, UMBRAL_METROS_SALIDA)

    @api.model
    def _cron_gps_participantes_apoyo(self, posiciones, ahora):
        """Evalúa movimientos físicos de participantes que NO son el principal.

        Requiere observaciones distintas y consecutivas, sin inventar tiempos.
        Mantiene estados individuales, nunca cambia los tickets ni la visita.
        """
        Participante = self.env['sat.visita.tecnico'].sudo()
        Config = self.env['ir.config_parameter'].sudo()
        candidatos = Participante.search([
            ('estado', 'in', ['programada', 'en_ruta', 'en_sitio']),
            # La salida del principal no implica que los apoyos ya se retiraron.
            ('visita_id.estado', '!=', 'cancelada'),
            '|', ('estado', 'in', ['en_ruta', 'en_sitio']),
            '&', ('visita_id.agenda', '>=', ahora - timedelta(days=1)),
                 ('visita_id.agenda', '<=', ahora + timedelta(days=1)),
        ])
        radio_llegada = self._gps_radio_llegada()
        cache_geo = {}
        por_dispositivo = {}
        for participante in candidatos:
            visita = participante.visita_id
            if (participante.estado == 'programada' and visita.ticket_ids
                    and not visita.ticket_ids.filtered('requiere_control_externo')):
                continue
            if participante.tecnico_id == participante.visita_id.tecnico_id:
                continue  # El responsable conserva su circuito de GPS original.
            if participante.traccar_device_id:
                por_dispositivo.setdefault(participante.traccar_device_id, []).append(participante)

        for device, miembros in por_dispositivo.items():
            # Una visita activa tiene prioridad sobre las futuras programadas.
            # Nunca elegir arbitrariamente entre dos recorridos activos.
            activos = [m for m in miembros if m.estado in ('en_ruta', 'en_sitio')]
            if activos:
                miembros = activos
            if len(miembros) != 1:
                _logger.warning('[GPS-APOYO] device=%s candidatas=%s, se omite', device, [m.id for m in miembros])
                continue
            participante = miembros[0]
            visita = participante.visita_id
            pos = posiciones.get(device)
            if not self._gps_posicion_valida(pos, max_edad_min=5):
                continue
            try:
                lat, lon = float(pos['latitude']), float(pos['longitude'])
                if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
                    continue
                if participante.estado in ('programada', 'en_ruta'):
                    if not self._gps_preparar_ubicacion_visita(visita, cache_geo, participante.tecnico_id):
                        continue
                if not visita._coordenadas_validas(visita.latitud, visita.longitud):
                    continue
                precision = pos.get('accuracy')
                if precision is None:
                    precision = (pos.get('attributes') or {}).get('accuracy')
                if precision is not None and float(precision) > 100:
                    continue
                instante = datetime.fromisoformat(str(pos['fixTime']).replace('Z', '+00:00'))
                instante = instante.astimezone(timezone.utc).replace(tzinfo=None)
                if instante > ahora + timedelta(minutes=2):
                    continue
                metros = self._haversine_metros(lat, lon, visita.latitud, visita.longitud)
                clave = 'sat.gps.apoyo.%s.%s' % (device, participante.id)
                actual = {'ts': instante.isoformat(), 'pos_id': pos.get('id'),
                          'lat': lat, 'lon': lon, 'd': metros, 'sede': [visita.latitud, visita.longitud]}
                previo_txt = Config.get_param(clave, default='')
                try:
                    previo = json.loads(previo_txt) if previo_txt else {}
                except (ValueError, TypeError):
                    previo = {}
                if previo.get('sede') != actual['sede']:
                    previo = {}
                anterior = datetime.fromisoformat(previo['ts']) if previo.get('ts') else None
                # Reutilizar exactamente el mismo fix no es una segunda lectura.
                if anterior and (instante <= anterior or str(pos.get('id')) == str(previo.get('pos_id'))):
                    continue
                intervalo = (instante - anterior).total_seconds() if anterior else None
                serie = (int(previo.get('serie', 0)) if intervalo is not None
                         and 20 <= intervalo <= 300 else 0)
                referencia = 'traccar-apoyo:%s:%s@%s' % (
                    participante.id, pos.get('id'), instante.isoformat())

                if participante.estado == 'programada':
                    # Inicio: al menos 300 m de movimiento, acercándose al sitio.
                    if anterior and 30 <= intervalo <= 600 and metros >= 150:
                        desplazamiento = self._haversine_metros(
                            previo['lat'], previo['lon'], lat, lon)
                        acercamiento = float(previo['d']) - metros
                        if desplazamiento >= 300 and acercamiento > 100:
                            # Un apoyo no debe abrir desplazamiento mientras
                            # es principal de otra visita todavía activa.
                            otro_principal = self.env['sat.visita.tecnica'].sudo().search([
                                ('tecnico_id', '=', participante.tecnico_id.id),
                                ('id', '!=', visita.id),
                                ('estado', 'in', ['en_ruta', 'en_sitio', 'salida_pendiente']),
                            ], limit=1)
                            if not otro_principal:
                                participante.registrar_inicio_ruta(instante, 'traccar', referencia)
                                serie = 0
                    actual['serie'] = 0

                elif participante.estado == 'en_ruta':
                    # Dos posiciones distintas dentro del radio de llegada.
                    _logger.info('[GPS-APOYO] llegada device=%s participante=%s visita=%s '
                                 'distancia=%.1fm radio=%.1fm precision=%s',
                                 device, participante.id, visita.id, metros, radio_llegada, precision)
                    if not participante.fecha_en_ruta or instante < participante.fecha_en_ruta:
                        actual['serie'] = 0
                    elif metros > radio_llegada:
                        actual['serie'] = 0
                    elif (anterior and previo.get('serie', 0) >= 1
                          and float(previo.get('d', float('inf'))) <= radio_llegada
                          and intervalo < 20):
                        # Conservar la primera lectura; no reiniciar cada <20s.
                        continue
                    else:
                        # No contar una lectura anterior al inicio de ruta.
                        if (not anterior or anterior < participante.fecha_en_ruta
                                or float(previo.get('d', float('inf'))) > radio_llegada):
                            serie = 0
                        actual['serie'] = serie + 1
                        if actual['serie'] >= 2:
                            with self.env.cr.savepoint():
                                participante.registrar_llegada(instante, 'traccar', referencia)
                            _logger.info('[GPS-APOYO] llegada confirmada participante=%s visita=%s',
                                         participante.id, visita.id)
                            actual['serie'] = 0

                elif participante.estado == 'en_sitio':
                    # Retiro: tres observaciones consecutivas fuera de 150 m,
                    # con permanencia mínima que protege contra saltos GPS.
                    serie = (serie + 1) if metros > UMBRAL_METROS_SALIDA else 0
                    actual['serie'] = serie
                    if (serie >= 3 and participante.fecha_llegada
                            and instante >= participante.fecha_llegada + timedelta(minutes=UMBRAL_MINUTOS_SITIO)):
                        participante.registrar_salida(instante, 'traccar', referencia)
                        actual['serie'] = 0
                Config.set_param(clave, json.dumps(actual))
            except Exception:
                _logger.exception('[GPS-APOYO] Error device=%s participante=%s', device, participante.id)

    @api.model
    def cron_gps_detectar_llegada(self):
        """Confirma llegada mediante dos posiciones recientes y distintas.

        Respeta la visita activa y la sede asignada. Si Traccar no informa
        pertenencia a geocercas, usa dos mediciones dentro del radio de la
        visita con geocerca registrada; nunca usa coordenadas de otra sede.
        """
        posiciones = self.env['traccar.api.service'].get_all_positions()
        if not posiciones:
            _logger.warning('[CRON-LLEGADA] sin posiciones GPS')
            return True
        ahora = fields.Datetime.now()
        radio = self._gps_radio_llegada()
        _logger.info('[CRON-LLEGADA] INICIO devices_posiciones=%s radio=%.1fm',
                     sorted(posiciones), radio)
        parametros = self.env['ir.config_parameter'].sudo()
        Vinculo = self.env['tecnico.dispositivo.gps'].sudo()
        Visita = self.env['sat.visita.tecnica'].sudo()
        confirmadas = 0
        cache_geo = {}
        for vinculo in Vinculo.search([('activo', '=', True)]):
            device = vinculo.traccar_device_id
            try:
                pos = posiciones.get(device)
                if not self._gps_posicion_valida(pos, max_edad_min=5):
                    _logger.info('[GPS-BLOQUEO] llegada device=%s razon=posicion_invalida_o_antigua fix=%s',
                                 device, pos.get('fixTime') if pos else None)
                    continue
                lat, lon = pos.get('latitude'), pos.get('longitude')
                if not Visita._coordenadas_validas(lat, lon):
                    _logger.warning('[GPS-BLOQUEO] llegada device=%s razon=coordenadas_gps_invalidas', device)
                    continue
                lat, lon = float(lat), float(lon)
                precision = pos.get('accuracy')
                if precision is None:
                    precision = (pos.get('attributes') or {}).get('accuracy')
                if precision is not None and (not math.isfinite(float(precision))
                                              or not 0 <= float(precision) <= 100):
                    _logger.info('[GPS-BLOQUEO] llegada device=%s razon=precision_insuficiente accuracy=%s', device, precision)
                    continue
                fix = datetime.fromisoformat(str(pos['fixTime']).replace('Z', '+00:00'))
                fix_utc = fix.astimezone(timezone.utc).replace(tzinfo=None)
                if fix_utc > ahora + timedelta(minutes=2):
                    _logger.info('[GPS-BLOQUEO] llegada device=%s razon=fix_futuro', device)
                    continue
                desde, hasta = self._get_rango_hoy()
                visita = Visita._gps_siguiente_visita_principal(vinculo.user_id, desde, hasta)
                if not visita or visita.estado not in ('programada', 'en_ruta'):
                    provision = visita.id if visita else False
                    _logger.info('[GPS-BLOQUEO] llegada device=%s razon=sin_visita_principal_elegible visita=%s estado=%s',
                                 device, provision, visita.estado if visita else False)
                    continue
                clave = 'sat.gps.presencia.%s.%s' % (device, visita.id)
                if not self._gps_preparar_ubicacion_visita(visita, cache_geo, vinculo.user_id):
                    _logger.warning('[GPS-BLOQUEO] llegada visita=%s ubicación/geocerca pendiente', visita.id)
                    parametros.set_param(clave, '')
                    continue
                ids_visita = {t.traccar_geofence_id for t in visita.ticket_ids
                              if t.requiere_control_externo and t.traccar_geofence_id
                              and t.responsable == vinculo.user_id}
                if not visita.ticket_ids:
                    razon = 'visita_sin_tickets'
                elif not visita._coordenadas_validas(visita.latitud, visita.longitud):
                    razon = 'coordenadas_visita_invalidas'
                elif not ids_visita:
                    razon = 'visita_sin_geocerca'
                else:
                    razon = False
                if razon:
                    _logger.warning('[GPS-BLOQUEO] llegada device=%s visita=%s razon=%s',
                                    device, visita.id, razon)
                    parametros.set_param(clave, '')
                    continue
                metros = self._haversine_metros(lat, lon, visita.latitud, visita.longitud)
                gids = pos.get('geofenceIds')
                gids = set(gids) if isinstance(gids, list) else set()
                _logger.info('[GPS-DIAG] llegada device=%s visita=%s estado=%s distancia=%.1fm '
                             'radio=%.1fm precision=%s gps_ids=%s visita_ids=%s fix=%s',
                             device, visita.id, visita.estado, metros, radio, precision,
                             sorted(gids), sorted(ids_visita), fix_utc)
                if metros > radio:
                    _logger.info('[GPS-BLOQUEO] llegada visita=%s razon=fuera_radio distancia=%.1fm radio=%.1fm',
                                 visita.id, metros, radio)
                    parametros.set_param(clave, '')
                    continue
                # Una geocerca explícitamente distinta sigue siendo un bloqueo.
                # Una lista vacía/no informada no invalida la evidencia por distancia.
                if gids and not ids_visita.intersection(gids):
                    _logger.info('[GPS-BLOQUEO] llegada visita=%s razon=geocerca_no_corresponde gps_ids=%s visita_ids=%s',
                                 visita.id, sorted(gids), sorted(ids_visita))
                    parametros.set_param(clave, '')
                    continue
                if not gids:
                    _logger.info('[GPS-DIAG] llegada visita=%s geocerca_no_informada; verificación por distancia', visita.id)
                if visita.fecha_en_ruta and fix_utc < visita.fecha_en_ruta:
                    _logger.info('[GPS-BLOQUEO] llegada visita=%s razon=fix_anterior_inicio_ruta', visita.id)
                    parametros.set_param(clave, '')
                    continue
                pos_id = str(pos.get('id') or '')
                if not pos_id:
                    _logger.info('[GPS-BLOQUEO] llegada visita=%s razon=posicion_sin_id', visita.id)
                    continue
                actual = {'ts': fix_utc.isoformat(), 'pos_id': pos_id, 'radio': radio,
                          'sede': [visita.latitud, visita.longitud], 'geocercas': sorted(ids_visita)}
                try:
                    previo = json.loads(parametros.get_param(clave, default='') or '{}')
                    primera = datetime.fromisoformat(previo['ts']) if isinstance(previo, dict) and previo.get('ts') else None
                except (ValueError, TypeError, KeyError):
                    previo, primera = {}, None
                # Reinicia evidencias antiguas del formato previo y cambios de radio.
                if (not primera or primera.tzinfo is not None
                        or not previo.get('pos_id') or previo.get('radio') != radio
                        or previo.get('sede') != actual['sede']
                        or previo.get('geocercas') != actual['geocercas']
                        or (visita.fecha_en_ruta and primera < visita.fecha_en_ruta)
                        or (fix_utc - primera).total_seconds() > 300):
                    parametros.set_param(clave, json.dumps(actual))
                    _logger.info('[GPS-DIAG] llegada visita=%s primera_observacion=%s pos_id=%s',
                                 visita.id, fix_utc, pos_id)
                    continue
                intervalo = (fix_utc - primera).total_seconds()
                if intervalo <= 0 or pos_id == previo.get('pos_id'):
                    _logger.info('[GPS-BLOQUEO] llegada visita=%s razon=posicion_repetida_o_anterior', visita.id)
                    continue
                if intervalo < 20:
                    _logger.info('[GPS-BLOQUEO] llegada visita=%s razon=segunda_observacion_menor_20s intervalo=%.1fs',
                                 visita.id, intervalo)
                    continue
                referencia = 'traccar-position:%s@%s' % (pos_id, fix_utc.isoformat())
                _logger.info('[GPS-TRANSICION] llegada intento visita=%s fecha=%s referencia=%s intervalo=%.1fs',
                             visita.id, fix_utc, referencia, intervalo)
                # La visita y los tickets deben quedar consistentes ante un error.
                with self.env.cr.savepoint():
                    llegada = visita.registrar_llegada_verificada(fix_utc, referencia, 'traccar')
                    if llegada:
                        visita.ticket_ids.filtered(lambda t: t.requiere_control_externo and t.responsable == visita.tecnico_id and
                            t.estado in ('proceso', 'en_ruta')).action_en_sitio(
                                notificar=False, fecha_evento=fix_utc)
                if llegada:
                    confirmadas += 1
                    grupo = visita.ticket_ids.filtered(lambda t: t.requiere_control_externo and t.responsable == visita.tecnico_id and t.estado == 'en_sitio')
                    if grupo:
                        try:
                            grupo[0].notificar_en_sitio(tickets_grupo=grupo, ubicacion_actual={'latitude': lat, 'longitude': lon})
                        except Exception:
                            _logger.exception('[GPS] Error avisando llegada visita=%s', visita.id)
                    _logger.info('[CRON-LLEGADA] Llegada observada por doble posición: visita=%s tecnico=%s', visita.id, vinculo.user_id.id)
                else:
                    _logger.warning('[GPS-BLOQUEO] llegada visita=%s razon=registro_llegada_rechazado', visita.id)
                parametros.set_param(clave, '')
            except Exception:
                _logger.exception('[CRON-LLEGADA] Error verificando técnico %s; no se modificó llegada por esta observación', vinculo.user_id.id)
        _logger.info('[CRON-LLEGADA] FIN confirmadas=%s', confirmadas)
        return True

    @api.model
    def cron_gps_detectar_salida(self):
        """Comprueba salidas GPS reales de visitas en sitio o pendientes.

        Evento geofenceExit: se requieren dos posiciones externas posteriores.
        Sin webhook: se exigen tres posiciones externas verificadas: dos
        para detectar el retiro y una tercera para confirmarlo.
        Nunca depende del estado administrativo de los tickets.
        """
        Visita = self.env['sat.visita.tecnica'].sudo()
        Config = self.env['ir.config_parameter'].sudo()
        visitas = Visita.search([
            ('estado', 'in', ['en_sitio', 'salida_pendiente']),
            ('fecha_llegada', '!=', False),
            ('fecha_salida', '=', False),
        ], order='id asc')
        _logger.info('[CRON-SALIDA] visitas_abiertas=%s', len(visitas))
        if not visitas:
            return True
        posiciones = self.env['traccar.api.service'].get_all_positions()
        if not posiciones:
            _logger.warning('[CRON-SALIDA] Sin posiciones Traccar; no se confirma nada')
            return True
        confirmadas = 0
        for visita in visitas:
            clave = 'sat.gps.salida.verificacion.%s' % visita.id
            try:
                vinculo = self.env['tecnico.dispositivo.gps'].sudo().search([
                    ('user_id', '=', visita.tecnico_id.id),
                    ('activo', '=', True),
                ], limit=1)
                if not vinculo:
                    _logger.info('[CRON-SALIDA] visita=%s sin dispositivo asignado', visita.id)
                    continue
                pos = posiciones.get(vinculo.traccar_device_id)
                if not self._gps_posicion_valida(pos, max_edad_min=5):
                    _logger.info('[CRON-SALIDA] visita=%s sin posición GPS reciente', visita.id)
                    continue
                lat, lon = float(pos['latitude']), float(pos['longitude'])
                if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
                    continue
                precision = pos.get('accuracy')
                if precision is None:
                    precision = (pos.get('attributes') or {}).get('accuracy')
                if precision is not None and float(precision) > 100:
                    continue
                if not visita._coordenadas_validas(visita.latitud, visita.longitud):
                    _logger.warning('[CRON-SALIDA] visita=%s sin destino GPS válido', visita.id)
                    continue
                fix = datetime.fromisoformat(str(pos['fixTime']).replace('Z', '+00:00'))
                if fix.tzinfo is None:
                    continue
                instante = fix.astimezone(timezone.utc).replace(tzinfo=None)
                if instante <= visita.fecha_llegada or instante > fields.Datetime.now():
                    continue
                metros = visita._distancia_metros(lat, lon, visita.latitud, visita.longitud)
                # La zona de permanencia es de 150 m; se respetan también
                # los márgenes de precisión de las lecturas GPS.
                margen_precision = max(0.0, float(precision or 0.0))
                if metros <= UMBRAL_METROS_SALIDA + margen_precision:
                    Config.set_param(clave, '')
                    if visita.estado == 'salida_pendiente':
                        referencia_regreso = 'traccar-position:%s@%s' % (
                            pos.get('id'), instante.isoformat())
                        # Sólo revertir ante una posición posterior a la detección.
                        eventos_regreso = visita.evento_ids.filtered(
                            lambda e: e.tipo == 'salida_detectada')
                        ultima_salida = (eventos_regreso.sorted('id', reverse=True)[0]
                                         if eventos_regreso else False)
                        fecha_detectada = ((ultima_salida.fecha_evento or ultima_salida.fecha_recepcion)
                                           if ultima_salida else visita.fecha_llegada)
                        if instante > fecha_detectada and visita.registrar_regreso(
                                instante, referencia_regreso):
                            for ticket in visita.ticket_ids.filtered(
                                    lambda t: t.requiere_control_externo and t.responsable == visita.tecnico_id):
                                ticket._cancelar_tokens_retiro_pendientes()
                            _logger.info('[CRON-SALIDA] visita=%s regreso GPS confirmado a %.0fm',
                                         visita.id, metros)
                    _logger.info('[CRON-SALIDA] visita=%s a %.0fm de la sede '
                                 '(radio=150m, precisión=%sm); aún en zona',
                                 visita.id, metros, margen_precision)
                    continue
                eventos = visita.evento_ids.filtered(lambda e: e.tipo in ('salida_detectada', 'regreso'))
                ultimo = eventos.sorted('id', reverse=True)[0] if eventos else False
                # Un regreso no bloquea futuros retiros: reinicia la
                # comprobación y exige posiciones posteriores al regreso.
                limite = (ultimo.fecha_evento or ultimo.fecha_recepcion) if ultimo else visita.fecha_llegada
                if instante <= limite:
                    continue
                actual = {
                    'lat': lat, 'lon': lon, 'ts': instante.isoformat(),
                    'position_id': str(pos.get('id') or ''),
                    'evento_id': ultimo.id if ultimo else 0,
                    'visita_id': visita.id,
                }
                anterior_txt = Config.get_param(clave) or ''
                try:
                    anterior = json.loads(anterior_txt) if anterior_txt else None
                except (ValueError, TypeError):
                    anterior = None
                if (not anterior or anterior.get('visita_id') != visita.id
                        or anterior.get('evento_id') != actual['evento_id']):
                    Config.set_param(clave, json.dumps(actual))
                    _logger.info('[CRON-SALIDA] visita=%s primera posición externa %.0fm', visita.id, metros)
                    continue
                transcurrido = (instante - datetime.fromisoformat(anterior['ts'])).total_seconds()
                if transcurrido <= 0 or anterior['position_id'] == actual['position_id']:
                    continue
                if transcurrido > 1800:
                    Config.set_param(clave, json.dumps(actual))
                    continue
                if transcurrido < 120:
                    continue
                # Si no llegó el webhook, las dos observaciones externas generan
                # una detección fechada, y una tercera confirma el retiro.
                if visita.estado == 'en_sitio':
                    ref_detectada = 'traccar-posiciones:%s,%s' % (anterior['position_id'], actual['position_id'])
                    if visita.registrar_salida_detectada(referencia=ref_detectada, fecha_evento=instante):
                        Config.set_param(clave, json.dumps({
                            **actual, 'evento_id': visita.evento_ids.sorted('id', reverse=True)[0].id,
                        }))
                        _logger.info('[CRON-SALIDA] visita=%s retiro detectado por GPS sin webhook; requiere tercera posición', visita.id)
                    continue
                if visita.estado != 'salida_pendiente':
                    continue
                # En espera tras la detección por cron, la referencia guarda
                # como evidencia la fecha de las dos primeras posiciones.
                if ultimo and instante <= (ultimo.fecha_evento or ultimo.fecha_recepcion):
                    continue
                ref = 'traccar-posiciones:%s,%s@%s' % (
                    anterior['position_id'], actual['position_id'], instante.isoformat())
                with self.env.cr.savepoint():
                    if visita.registrar_salida_confirmada(
                        instante, 'traccar', ref,
                        ubicacion_actual={'latitude': lat, 'longitude': lon},
                    ):
                        confirmadas += 1
                        Config.set_param(clave, '')
                        _logger.info('[CRON-SALIDA] Confirmada visita=%s a %.0fm', visita.id, metros)
                        # Guardar evidencia real del retiro, independiente de la agenda siguiente.
                        Config.set_param('sat.gps.encadenamiento.%s' % vinculo.traccar_device_id, json.dumps({
                            'tecnico': visita.tecnico_id.id, 'visita': visita.id,
                            'confirmada': instante.isoformat(),
                            'ancla': {'lat': anterior['lat'], 'lon': anterior['lon'],
                                      'ts': anterior['ts'], 'pos_id': anterior['position_id']},
                        }))
                        _logger.info('[GPS-ENCADENAMIENTO] salida=%s device=%s evidencia_guardada', visita.id, vinculo.traccar_device_id)
            except Exception:
                _logger.exception('[CRON-SALIDA] Error procesando visita=%s', visita.id)
        _logger.info('[CRON-SALIDA] abiertas=%s confirmadas=%s', len(visitas), confirmadas)
        return True

    @api.model
    def cron_actualizar_en_revision(self):
        """Pasar de en_sitio a en_revision tras 10 min de llegada confirmada.

        Es una regla administrativa de SAT: el tiempo transcurrido no demuestra
        que el técnico haya empezado físicamente una revisión. No se cambia el
        estado de la visita ni se inventan eventos GPS.
        """
        ahora = fields.Datetime.now()
        umbral = ahora - timedelta(minutes=10)
        tickets = self.sudo().search([
            ('estado', '=', 'en_sitio'),
            ('gps_visita_id', '!=', False),
            ('fecha_llegada', '!=', False),
            ('fecha_llegada', '<=', umbral),
        ], order='fecha_llegada asc', limit=200).filtered('requiere_control_externo')
        actualizados = 0
        omitidos = 0
        for ticket in tickets:
            if ticket.estado != 'en_sitio':
                continue
            visita = ticket.gps_visita_id
            participante = ticket._gps_participante_responsable()
            # Si se detectó salida o la visita ya está cerrada, no iniciar revisión.
            if (not visita or not participante or participante.estado != 'en_sitio'
                    or not participante.fecha_llegada
                    or participante.fecha_llegada > umbral
                    or participante.fecha_salida):
                omitidos += 1
                continue
            try:
                with self.env.cr.savepoint():
                    # Reutiliza la acción existente: registra fecha, evento
                    # y notifica una sola vez cuando cambia el estado.
                    ticket.action_en_revision()
                    actualizados += 1
                    _logger.info(
                        '[CRON-REVISION] ticket=%s visita=%s '
                        'en_sitio -> en_revision tras %.1f min',
                        ticket.name, visita.id,
                        (ahora - participante.fecha_llegada).total_seconds() / 60.0,
                    )
            except Exception:
                _logger.exception(
                    '[CRON-REVISION] Falló ticket=%s visita=%s',
                    ticket.name, visita.id,
                )
        _logger.info(
            '[CRON-REVISION] candidatos=%s actualizados=%s omitidos=%s',
            len(tickets), actualizados, omitidos,
        )
        return True

    @api.model
    def api_actualizar_estado_gps(self, tecnico_traccar_device_id, evento_tipo, datos=None):
        datos = datos or {}
        datos['_fecha_evento_validada'] = self._gps_fecha_evento(datos)
        _logger.info(
            "[GPS-API] device=%s tipo=%s lat=%s lon=%s geofence_id=%s",
            tecnico_traccar_device_id, evento_tipo,
            datos.get('latitude'), datos.get('longitude'),
            datos.get('geofenceId'),
        )
        vinculo = self.env['tecnico.dispositivo.gps'].sudo().search([
            ('traccar_device_id', '=', tecnico_traccar_device_id),
            ('activo', '=', True),
        ], limit=1)
        if not vinculo:
            _logger.warning("[GPS-API] Sin tecnico para device_id=%s", tecnico_traccar_device_id)
            return {'success': False, 'error': f'Sin tecnico para dispositivo {tecnico_traccar_device_id}'}

        tecnico    = vinculo.user_id
        hoy_inicio, hoy_fin = self._get_rango_hoy()

        tickets_hoy = self.sudo().search([
            ('responsable', '=', tecnico.id),
            ('estado', 'in', ['proceso', 'en_ruta', 'en_sitio', 'en_revision']),
            ('agenda', '>=', hoy_inicio),
            ('agenda', '<=', hoy_fin),
        ], order='agenda asc').filtered('requiere_control_externo')

        _logger.info('[GPS-DIAG] webhook device=%s tecnico=%s ventana_hoy_utc=%s..%s '
                     'tickets_hoy=%s detalle=%s', tecnico_traccar_device_id, tecnico.id,
                     hoy_inicio, hoy_fin, len(tickets_hoy),
                     [(t.name, t.estado, t.agenda, t.gps_visita_id.id, t.traccar_geofence_id)
                      for t in tickets_hoy])

        if not tickets_hoy:
            tickets_otros = self.sudo().search([
                ('responsable', '=', tecnico.id),
                ('estado', 'in', ['proceso', 'en_ruta', 'en_sitio', 'en_revision']),
            ], limit=5).filtered('requiere_control_externo')
            if tickets_otros:
                detalle = ', '.join(f"{t.name}(agenda:{t.agenda})" for t in tickets_otros)
                return {
                    'success': True,
                    'message': f'Sin tickets HOY. Ignorados: {detalle}',
                    'tickets_actualizados': [],
                }
            return {
                'success': True,
                'message': f'Sin tickets activos para {tecnico.name}',
                'tickets_actualizados': [],
            }

        actualizados = self.env['ticket.alquiler']
        try:
            if evento_tipo == 'geofenceEnter':
                actualizados = self._gps_procesar_llegada(tickets_hoy, datos)
            elif evento_tipo == 'geofenceExit':
                actualizados = self._gps_procesar_salida(tickets_hoy, datos)
            elif evento_tipo == 'deviceMoving':
                actualizados = self._gps_procesar_movimiento(tickets_hoy, datos, tecnico_traccar_device_id)
            else:
                _logger.warning('[GPS-BLOQUEO] webhook evento_desconocido tipo=%s device=%s',
                                evento_tipo, tecnico_traccar_device_id)
        except Exception as e:
            _logger.exception("[GPS-API] Error: %s", e)
            for t in tickets_hoy:
                t.sudo()._registrar_evento(f"Error GPS [{evento_tipo}]: {str(e)}")
            return {'success': False, 'error': str(e), 'tickets_actualizados': []}

        _logger.info('[GPS-TRANSICION] webhook device=%s tipo=%s tickets_actualizados=%s',
                     tecnico_traccar_device_id, evento_tipo,
                     [(t.name, t.estado) for t in actualizados])
        return {
            'success': True,
            'tecnico': tecnico.name,
            'evento':  evento_tipo,
            'tickets_actualizados': [
                {'id': t.id, 'name': t.name, 'estado': t.estado}
                for t in actualizados
            ],
        }

    def _gps_procesar_llegada(self, tickets_hoy, datos):
        """Solo geofenceEnter explícito con visita y geocerca correspondiente."""
        resultado = self.env['ticket.alquiler']
        tickets_hoy = tickets_hoy.filtered('requiere_control_externo')
        if not tickets_hoy:
            return resultado
        gid = datos.get('geofenceId')
        fecha = datos.get('_fecha_evento_validada')
        if not gid or not fecha:
            _logger.warning('[GPS-BLOQUEO] geofenceEnter razon=geocerca_o_fecha_faltante gid=%s fecha=%s', gid, fecha)
            return resultado
        # Regreso a la geocerca durante una salida pendiente.
        regresos = tickets_hoy.filtered(lambda t: t.gps_visita_id and
            t.responsable == t.gps_visita_id.tecnico_id and
            t.gps_visita_id.estado == 'salida_pendiente' and
            t.traccar_geofence_id == gid).mapped('gps_visita_id')
        if len(regresos) == 1:
            visita_regreso = regresos[0]
            if fecha >= visita_regreso.fecha_llegada:
                referencia_regreso = ('traccar-event:%s' % datos.get('eventId')
                                      if datos.get('eventId') else
                                      'traccar-geofence:%s@%s' % (gid, fields.Datetime.to_string(fecha)))
                if visita_regreso.registrar_regreso(fecha, referencia_regreso):
                    self.env['ir.config_parameter'].sudo().set_param(
                        'sat.gps.salida.verificacion.%s' % visita_regreso.id, '')
                    _logger.info('[GPS] Regreso geocerca confirmado visita=%s', visita_regreso.id)
                    return visita_regreso.ticket_ids.filtered('requiere_control_externo')
        candidatos = tickets_hoy.filtered(lambda t: t.gps_visita_id and
            t.gps_visita_id.estado in ('programada', 'en_ruta') and
            t.traccar_geofence_id == gid)
        visitas = candidatos.mapped('gps_visita_id')
        if len(visitas) != 1:
            _logger.warning('[GPS-BLOQUEO] geofenceEnter gid=%s razon=visita_no_unica cantidad=%s '
                            'tickets=%s', gid, len(visitas),
                            [(t.name, t.estado, t.gps_visita_id.id, t.traccar_geofence_id) for t in tickets_hoy])
            return resultado
        visita = visitas[0]
        responsables = candidatos.mapped('responsable')
        if len(responsables) != 1:
            return resultado
        if not self._gps_preparar_ubicacion_visita(visita, {}, responsables):
            _logger.warning('[GPS-BLOQUEO] geofenceEnter visita=%s ubicación/geocerca pendiente', visita.id)
            return resultado
        candidatos = candidatos.filtered(lambda t: t.traccar_geofence_id == gid)
        if not candidatos:
            _logger.info('[GPS-BLOQUEO] geofenceEnter visita=%s evento de geocerca sustituida', visita.id)
            return resultado
        lat, lon = datos.get('latitude'), datos.get('longitude')
        if (lat is not None and lon is not None
                and (not visita._coordenadas_validas(lat, lon)
                     or self._haversine_metros(float(lat), float(lon), visita.latitud, visita.longitud) > self._gps_radio_llegada())):
            _logger.warning('[GPS-BLOQUEO] geofenceEnter visita=%s coordenadas fuera de sede; respaldo cron 114', visita.id)
            return resultado
        ref = 'traccar-event:%s' % datos.get('eventId') if datos.get('eventId') else 'traccar-geofence:%s@%s' % (gid, fields.Datetime.to_string(fecha))
        tecnicos_evento = candidatos.mapped('responsable')
        if len(tecnicos_evento) != 1:
            _logger.warning('[GPS-APOYO] geofenceEnter con técnicos ambiguos visita=%s', visita.id)
            return resultado
        if tecnicos_evento != visita.tecnico_id:
            participante = visita.participante_ids.filtered(
                lambda p: p.tecnico_id == tecnicos_evento)[:1]
            if participante and participante.estado == 'en_ruta':
                participante.registrar_llegada(fecha, 'traccar', ref)
                return candidatos
            return resultado
        desde, hasta = self._get_rango_hoy()
        siguiente = visita._gps_siguiente_visita_principal(visita.tecnico_id, desde, hasta)
        if siguiente != visita:
            _logger.info('[GPS-AGENDA] Llegada ignorada fuera de secuencia visita=%s', visita.id)
            return resultado
        if visita.registrar_llegada_verificada(fecha, ref, 'traccar'):
            visita.ticket_ids.filtered(lambda t: t.requiere_control_externo and t.responsable == visita.tecnico_id and
                t.estado in ('proceso', 'en_ruta')).action_en_sitio(
                notificar=False, fecha_evento=fecha)
            resultado = visita.ticket_ids.filtered(lambda t: t.requiere_control_externo and t.responsable == visita.tecnico_id)
            if resultado:
                try:
                    aceptado = resultado[0].notificar_en_sitio(
                        tickets_grupo=resultado, ubicacion_actual={
                            'latitude': datos.get('latitude'), 'longitude': datos.get('longitude')})
                    visita._registrar_evento('aviso', 'whatsapp', detalle='Solicitud aceptada' if aceptado else 'Envío rechazado')
                except Exception:
                    _logger.exception('[GPS] Error avisando llegada visita %s', visita.id)
        return resultado

    def _gps_procesar_salida(self, tickets_hoy, datos):
        """geofenceExit aislado: señal preliminar; no cambia visita ni envía WA.

        La salida se detecta por el cron 115 con dos lecturas fuera de 150m
        y se confirma con una tercera, evitando los falsos retiros por jitter.
        """
        resultado = self.env['ticket.alquiler']
        tickets_hoy = tickets_hoy.filtered('requiere_control_externo')
        if not tickets_hoy:
            return resultado
        gid = datos.get('geofenceId')
        fecha = datos.get('_fecha_evento_validada')
        if not gid or not fecha:
            _logger.warning('[GPS-BLOQUEO] geofenceExit razon=geocerca_o_fecha_faltante gid=%s fecha=%s', gid, fecha)
            return resultado
        candidatos = tickets_hoy.filtered(
            lambda t: t.gps_visita_id
            and t.gps_visita_id.estado in ('en_sitio', 'salida_pendiente')
            and t.traccar_geofence_id == gid
        )
        visitas = candidatos.mapped('gps_visita_id')
        if len(visitas) != 1:
            _logger.info('[GPS-BLOQUEO] geofenceExit gid=%s razon=visita_no_unica cantidad=%s', gid, len(visitas))
            return resultado
        visita = visitas[0]
        if visita.fecha_llegada and fecha < visita.fecha_llegada:
            _logger.info('[GPS-BLOQUEO] geofenceExit visita=%s razon=evento_anterior_llegada', visita.id)
            return resultado
        _logger.info(
            '[GPS-SALIDA] geofenceExit preliminar visita=%s geocerca=%s '
            'evento=%s; sin token ni cambio de estado (cron 115 verificará >150m)',
            visita.id, gid, datos.get('eventId'),
        )
        return resultado

    def _gps_procesar_movimiento(self, tickets_hoy, datos, device):
        """Evalúa deviceMoving autenticado; la agenda determina la visita, no el evento.

        Si falta evidencia reciente y fiable, el cron 113 conserva su función.
        La velocidad Traccar se expresa en nudos; 3 nudos son aproximadamente 5.6 km/h.
        """
        resultado = self.env['ticket.alquiler']
        tickets_hoy = tickets_hoy.filtered('requiere_control_externo')
        if not tickets_hoy:
            return resultado
        fecha = datos.get('_fecha_evento_validada')
        ahora = fields.Datetime.now()
        if (not fecha or not datos.get('eventId') or not datos.get('positionId')
                or not 0 <= (ahora - fecha).total_seconds() <= 300
                or not self._gps_posicion_valida(datos, max_edad_min=5)):
            _logger.info('[GPS-MOVING] device=%s evidencia_incompleta_o_antigua respaldo_cron=113', device)
            return resultado
        try:
            lat, lon = float(datos['latitude']), float(datos['longitude'])
            precision, velocidad = float(datos['accuracy']), float(datos['speed'])
            fix = datetime.fromisoformat(str(datos['fixTime']).replace('Z', '+00:00'))
            fix = fix.astimezone(timezone.utc).replace(tzinfo=None)
        except (ValueError, TypeError, KeyError, OverflowError):
            _logger.info('[GPS-MOVING] device=%s posicion_incompleta respaldo_cron=113', device)
            return resultado
        if (not all(math.isfinite(v) for v in (lat, lon, precision, velocidad))
                or not (-90 <= lat <= 90 and -180 <= lon <= 180)
                or (lat == 0 and lon == 0) or not 0 <= precision <= 30
                or velocidad < 3 or abs((fix - fecha).total_seconds()) > 120):
            _logger.info('[GPS-MOVING] device=%s evidencia_insuficiente respaldo_cron=113', device)
            return resultado
        tecnico = tickets_hoy[0].responsable
        desde, hasta = self._get_rango_hoy()
        if not desde <= fecha <= hasta:
            return resultado
        Visita = self.env['sat.visita.tecnica'].sudo()
        Config = self.env['ir.config_parameter'].sudo()
        with self.env.cr.savepoint():
            # Serializa el webhook con el inicio por cron (mismo bloqueo del técnico).
            self.env.cr.execute('SELECT id FROM res_users WHERE id = %s FOR UPDATE', [tecnico.id])
            self._gps_preparar_agenda_pendiente(tecnico, desde, hasta)
            visita = Visita._gps_siguiente_visita_principal(tecnico, desde, hasta)
            if not visita or visita.estado != 'programada':
                _logger.info('[GPS-MOVING] device=%s sin_siguiente_programada', device)
                return resultado
            if not self._gps_preparar_ubicacion_visita(visita, {}, tecnico):
                _logger.warning('[GPS-MOVING] visita=%s ubicación/geocerca pendiente', visita.id)
                return resultado
            tickets = visita.ticket_ids.filtered(lambda t: t.requiere_control_externo and t.responsable == tecnico and t.estado == 'proceso')
            if (not tickets or not any(t.traccar_geofence_id for t in tickets)
                    or not visita._coordenadas_validas(visita.latitud, visita.longitud)):
                return resultado
            if any(t.fecha_asignacion and fecha < t.fecha_asignacion for t in tickets):
                return resultado
            anterior = Visita.search([('tecnico_id', '=', tecnico.id), ('fecha_salida', '!=', False)],
                                     order='fecha_salida desc, id desc', limit=1)
            if anterior and fecha <= anterior.fecha_salida:
                _logger.info('[GPS-MOVING] device=%s evento_anterior_a_salida', device)
                return resultado
            if self._haversine_metros(lat, lon, visita.latitud, visita.longitud) <= 150:
                return resultado  # La llegada se comprueba por su propio circuito.
            referencia = 'traccar-deviceMoving:%s:%s' % (device, datos['eventId'])
            if not visita.registrar_inicio_ruta_gps(fecha, referencia,
                    ubicacion_actual={'latitude': lat, 'longitude': lon}):
                return resultado
            Config.set_param('sat.gps.movimiento.%s' % device, '')
            Config.set_param('sat.gps.encadenamiento.%s' % device, '')
            resultado = tickets.filtered(lambda t: t.estado == 'en_ruta')
            _logger.info('[GPS-MOVING] EXITO device=%s visita=%s tickets=%s', device, visita.id, resultado.mapped('name'))
        return resultado

    @staticmethod
    def _get_rango_hoy():
        from pytz import timezone as pytz_tz, UTC as pytz_UTC
        lima     = pytz_tz('America/Lima')
        hoy_lima = fields.Datetime.now().replace(tzinfo=pytz_UTC).astimezone(lima).date()
        inicio_lima = lima.localize(fields.Datetime.from_string(f"{hoy_lima} 00:00:00"))
        fin_lima    = lima.localize(fields.Datetime.from_string(f"{hoy_lima} 23:59:59"))
        return (
            inicio_lima.astimezone(pytz_UTC).replace(tzinfo=None),
            fin_lima.astimezone(pytz_UTC).replace(tzinfo=None),
        )

    @staticmethod
    def _haversine_metros(lat1, lon1, lat2, lon2):
        R    = 6371000
        phi1, phi2 = math.radians(lat1), math.radians(lat2)
        d_phi      = math.radians(lat2 - lat1)
        d_lambda   = math.radians(lon2 - lon1)
        a = (math.sin(d_phi / 2) ** 2
             + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2)
        return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    # ═══════════════════════════════════════════════════════════════
    #  RESUMEN WhatsApp
    # ═══════════════════════════════════════════════════════════════

    def get_tracking_summary(self):
        self.ensure_one()
        from pytz import timezone as pytz_tz, UTC

        def fmt_min(mins):
            if not mins:
                return '--'
            h, m = int(mins // 60), int(mins % 60)
            return f"{h}h {m}min" if h else f"{m} min"

        def fmt_hora(dt):
            if not dt:
                return '--'
            try:
                return UTC.localize(dt).astimezone(pytz_tz('America/Lima')).strftime('%H:%M')
            except Exception:
                return dt.strftime('%H:%M')

        lines = [
            f"Resumen — {self.name}",
            f"Tecnico: {self.responsable.name or 'N/A'}",
            f"Cliente: {self.partner_id.name or 'N/A'}",
            "",
            f"Asignado:  {fmt_hora(self.fecha_asignacion)}",
            f"Agendado:  {fmt_hora(self.agenda)}",
            f"En ruta:   {fmt_hora(self.fecha_en_ruta)}",
            f"Llegada:   {fmt_hora(self.fecha_llegada)}",
            f"Revision:  {fmt_hora(self.fecha_inicio_revision)}",
            f"Salida:    {fmt_hora(self.fecha_salida_sitio)}",
            f"Finalizado:{fmt_hora(self.fecha_finalizacion)}",
            "",
            f"Traslado:  {fmt_min(self.tiempo_traslado_minutos)}",
            f"En sitio:  {fmt_min(self.tiempo_en_sitio_minutos)}",
            f"Total:     {fmt_min(self.tiempo_total_atencion_minutos)}",
        ]

        if self.fecha_llegada and self.agenda:
            if self.es_puntual:
                lines.append("Puntualidad: A tiempo")
            elif self.diferencia_puntualidad_minutos > 0:
                lines.append(f"Llego {fmt_min(self.diferencia_puntualidad_minutos)} tarde")
            else:
                lines.append(f"Llego {fmt_min(abs(self.diferencia_puntualidad_minutos))} antes")

        return '\n'.join(lines)
