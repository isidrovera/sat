# -*- coding: utf-8 -*-
"""
SAT - Gestión de visitas físicas GPS
Odoo 19

Una visita puede contener varios tickets.

REGLAS:
1. Un técnico solo puede tener una visita física activa.
2. No inicia otra ruta sin salida confirmada de la anterior.
3. Varios equipos en una misma sede comparten desplazamiento.
4. La salida física no finaliza tickets.
5. Finalizar tickets no registra salida física.
6. Las fechas deben proceder de eventos comprobables.
7. Cada evento conserva origen, fecha y referencia.
8. No se inventan eventos históricos.
"""

import logging
import math
from datetime import timedelta

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError, ValidationError

_logger = logging.getLogger(__name__)

ESTADOS_ACTIVOS = (
    'en_ruta',
    'en_sitio',
    'salida_pendiente',
)

DISTANCIA_SEDE_MAXIMA = 200


class SatVisitaTecnica(models.Model):
    _name = 'sat.visita.tecnica'
    _description = 'Visita física SAT'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'agenda asc, id asc'

    name = fields.Char(
        string='Visita',
        default='Nueva visita',
        required=True,
        copy=False,
        tracking=True,
    )

    tecnico_id = fields.Many2one(
        'res.users',
        string='Técnico responsable',
        required=True,
        index=True,
        tracking=True,
    )

    partner_id = fields.Many2one(
        'res.partner',
        string='Cliente',
        required=True,
        index=True,
        tracking=True,
    )

    sede_descripcion = fields.Char(
        string='Sede de atención',
        required=True,
    )

    latitud = fields.Float(
        string='Latitud',
        digits=(10, 7),
    )

    longitud = fields.Float(
        string='Longitud',
        digits=(10, 7),
    )

    agenda = fields.Datetime(
        string='Fecha programada',
        required=True,
        index=True,
        tracking=True,
    )

    ticket_ids = fields.One2many(
        'ticket.alquiler',
        'gps_visita_id',
        string='Tickets de la visita',
    )

    participante_ids = fields.One2many(
        'sat.visita.tecnico', 'visita_id',
        string='Técnicos participantes', copy=False,
        help='Un registro independiente por técnico y visita. Los recorridos no se duplican por máquina.',
    )

    @api.model_create_multi
    def create(self, vals_list):
        visitas = super().create(vals_list)
        visitas._asegurar_participante_principal()
        return visitas

    def write(self, vals):
        if 'tecnico_id' in vals:
            for visita in self:
                if visita.tecnico_id.id != vals['tecnico_id'] and visita.estado != 'programada':
                    raise UserError(_('No puede cambiar el técnico principal después de iniciar el recorrido.'))
        resultado = super().write(vals)
        if {'tecnico_id', 'estado', 'fecha_en_ruta', 'fecha_llegada', 'fecha_salida'} & set(vals):
            self._asegurar_participante_principal()
        return resultado

    def _asegurar_participante_principal(self):
        """Conserva el flujo heredado y refleja sus eventos en un participante.

        No inventa fechas y no inicia/cierra los recorridos de otros técnicos.
        """
        Participante = self.env['sat.visita.tecnico'].sudo()
        for visita in self:
            if not visita.tecnico_id:
                continue
            participante = Participante.search([
                ('visita_id', '=', visita.id),
                ('tecnico_id', '=', visita.tecnico_id.id),
            ], limit=1)
            if not participante:
                participante = Participante.create({
                    'visita_id': visita.id,
                    'tecnico_id': visita.tecnico_id.id,
                })
            mapa = {
                'programada': 'programada', 'en_ruta': 'en_ruta',
                'en_sitio': 'en_sitio', 'salida_pendiente': 'salida_pendiente',
                'salida_confirmada': 'salida_confirmada', 'cancelada': 'cancelada',
            }
            valores = {
                'estado': mapa[visita.estado],
                'fecha_en_ruta': visita.fecha_en_ruta or False,
                'fecha_llegada': visita.fecha_llegada or False,
                'fecha_salida': visita.fecha_salida or False,
                'fuente_ruta': visita.fuente_ruta or False,
                'fuente_llegada': visita.fuente_llegada or False,
                'fuente_salida': visita.fuente_salida or False,
                'referencia_ruta': visita.referencia_ruta or False,
                'referencia_llegada': visita.referencia_llegada or False,
                'referencia_salida': visita.referencia_salida or False,
            }
            cambios = {clave: valor for clave, valor in valores.items()
                       if participante[clave] != valor}
            if cambios:
                participante.write(cambios)

    estado = fields.Selection(
        [
            ('programada', 'Programada'),
            ('en_ruta', 'En ruta'),
            ('en_sitio', 'En sitio'),
            ('salida_pendiente', 'Salida pendiente'),
            ('salida_confirmada', 'Salida confirmada'),
            ('cancelada', 'Cancelada'),
        ],
        string='Estado físico',
        default='programada',
        required=True,
        tracking=True,
        index=True,
    )

    fecha_en_ruta = fields.Datetime(
        string='Inicio real de ruta',
        readonly=True,
        copy=False,
    )

    fecha_llegada = fields.Datetime(
        string='Llegada física',
        readonly=True,
        copy=False,
    )

    fecha_salida = fields.Datetime(
        string='Salida física',
        readonly=True,
        copy=False,
    )

    fuente_ruta = fields.Selection(
        [
            ('manual', 'Acción del técnico'),
            ('traccar', 'Traccar'),
        ],
        readonly=True,
        copy=False,
    )

    fuente_llegada = fields.Selection(
        [
            ('manual', 'Confirmación manual'),
            ('traccar', 'Traccar'),
        ],
        readonly=True,
        copy=False,
    )

    fuente_salida = fields.Selection(
        [
            ('manual', 'Confirmación manual'),
            ('traccar', 'Traccar'),
        ],
        readonly=True,
        copy=False,
    )

    referencia_ruta = fields.Char(
        readonly=True,
        copy=False,
    )

    referencia_llegada = fields.Char(
        readonly=True,
        copy=False,
    )

    referencia_salida = fields.Char(
        readonly=True,
        copy=False,
    )

    evento_ids = fields.One2many(
        'sat.visita.evento',
        'visita_id',
        string='Historial de tracking',
    )

    tiempo_traslado_minutos = fields.Float(
        string='Tiempo de traslado',
        compute='_compute_tiempos',
        store=True,
    )

    tiempo_en_sitio_minutos = fields.Float(
        string='Permanencia física',
        compute='_compute_tiempos',
        store=True,
    )

    # ======================================================
    # UTILIDADES
    # ======================================================

    @staticmethod
    def _distancia_metros(lat1, lon1, lat2, lon2):
        radio = 6371000.0

        a1 = math.radians(lat1)
        a2 = math.radians(lat2)

        delta_lat = math.radians(lat2 - lat1)
        delta_lon = math.radians(lon2 - lon1)

        a = (
            math.sin(delta_lat / 2) ** 2
            + math.cos(a1)
            * math.cos(a2)
            * math.sin(delta_lon / 2) ** 2
        )

        return 2 * radio * math.asin(
            min(1.0, math.sqrt(a))
        )

    @staticmethod
    def _coordenadas_validas(lat, lon):
        return (
            lat is not None
            and lon is not None
            and -90 <= float(lat) <= 90
            and -180 <= float(lon) <= 180
            and not (float(lat) == 0 and float(lon) == 0)
        )

    @api.depends(
        'fecha_en_ruta',
        'fecha_llegada',
        'fecha_salida',
    )
    def _compute_tiempos(self):
        for visita in self:
            visita.tiempo_traslado_minutos = 0
            visita.tiempo_en_sitio_minutos = 0

            if (
                visita.fecha_en_ruta
                and visita.fecha_llegada
                and visita.fecha_llegada >= visita.fecha_en_ruta
            ):
                visita.tiempo_traslado_minutos = round(
                    (
                        visita.fecha_llegada
                        - visita.fecha_en_ruta
                    ).total_seconds() / 60,
                    2,
                )

            if (
                visita.fecha_llegada
                and visita.fecha_salida
                and visita.fecha_salida >= visita.fecha_llegada
            ):
                visita.tiempo_en_sitio_minutos = round(
                    (
                        visita.fecha_salida
                        - visita.fecha_llegada
                    ).total_seconds() / 60,
                    2,
                )

    # ======================================================
    # VALIDACIONES DE AGRUPACIÓN
    # ======================================================

    def _gps_puede_sincronizar_ubicacion(self):
        """Solo antes de la primera llegada física de cualquier participante."""
        self.ensure_one()
        return (
            self.estado in ('programada', 'en_ruta')
            and not self.fecha_llegada and not self.fecha_salida
            and not any(p.fecha_llegada or p.fecha_salida
                        for p in self.participante_ids)
            and not any(t.fecha_llegada or t.fecha_salida_sitio
                        for t in self.ticket_ids)
        )

    def _gps_sincronizar_ubicacion_desde_tickets(self):
        """Sincroniza una sede inequívoca desde las coordenadas de los equipos.

        No agrupa otras sedes, no toma el GPS del técnico como destino y no
        altera registros con evidencia de llegada o retiro.
        """
        self.ensure_one()
        tickets = self.ticket_ids.filtered('requiere_control_externo')
        if not tickets:
            return False
        puntos = []
        for ticket in tickets:
            if (ticket.partner_id != self.partner_id
                    or ticket.responsable not in self.participante_ids.mapped('tecnico_id')
                    or not self._coordenadas_validas(ticket.equipo_latitud, ticket.equipo_longitud)):
                _logger.warning('[GPS-SEDE] visita=%s ticket=%s sin ubicación/vínculo válido',
                                self.id, ticket.name)
                return False
            puntos.append((float(ticket.equipo_latitud), float(ticket.equipo_longitud)))
        if any(self._distancia_metros(*a, *b) > DISTANCIA_SEDE_MAXIMA
               for i, a in enumerate(puntos) for b in puntos[i + 1:]):
            _logger.warning('[GPS-SEDE] visita=%s tickets en sedes distintas; requiere revisión', self.id)
            return False
        # Una sola máquina: su ubicación exacta. Grupo: centro de sus equipos.
        lat = round(sum(p[0] for p in puntos) / len(puntos), 7)
        lon = round(sum(p[1] for p in puntos) / len(puntos), 7)
        valida = self._coordenadas_validas(self.latitud, self.longitud)
        distancia = self._distancia_metros(self.latitud, self.longitud, lat, lon) if valida else None
        if not self._gps_puede_sincronizar_ubicacion():
            # En sitio o con historial: conservar el centro original.
            coherente = valida and all(self._distancia_metros(self.latitud, self.longitud, *p)
                                       <= DISTANCIA_SEDE_MAXIMA for p in puntos)
            if not coherente:
                _logger.warning('[GPS-SEDE] visita=%s ubicación histórica no se modifica', self.id)
            return coherente
        if distancia is None or distancia > 1.0:
            anterior = (self.latitud, self.longitud)
            self.sudo().write({'latitud': lat, 'longitud': lon})
            self._registrar_evento('incidencia', 'odoo', detalle=(
                'Ubicación GPS sincronizada desde tickets %s: %s → (%s, %s). '
                'No se modificaron fechas ni estados físicos.' %
                (', '.join(tickets.mapped('name')), anterior, lat, lon)))
            _logger.info('[GPS-SEDE] visita=%s centro corregido distancia_anterior=%s',
                         self.id, distancia)
        return True

    def _validar_tickets(self):
        self.ensure_one()

        if self.estado == 'programada':
            # Regularizar únicamente vínculos pendientes sin eventos físicos.
            self.ticket_ids.filtered(lambda t: not t.requiere_control_externo)._gps_vincular_visita_si_corresponde()
        tickets = self.ticket_ids.filtered('requiere_control_externo')
        if not tickets:
            raise UserError(_('La visita necesita al menos un ticket de atención presencial en cliente.'))
        if self.estado == 'programada' and tickets != self.ticket_ids:
            raise UserError(_('La visita contiene tickets no presenciales con historial. Revise sus vínculos antes de iniciar la ruta.'))
        if not self._gps_sincronizar_ubicacion_desde_tickets():
            raise UserError(_('No se puede verificar una sede única para los tickets de la visita. '
                              'Revise las coordenadas y el cliente antes de continuar.'))

        for ticket in tickets:
            if ticket.responsable not in self.participante_ids.mapped('tecnico_id'):
                raise UserError(_(
                    "El técnico responsable del ticket %s no participa en esta visita."
                ) % ticket.name)

            if ticket.partner_id != self.partner_id:
                raise UserError(_(
                    "El ticket %s corresponde a otro cliente."
                ) % ticket.name)

            # No asumir que todos los equipos de una
            # empresa están en la misma dirección.
            lat = ticket.equipo_latitud
            lon = ticket.equipo_longitud

            if not (
                self._coordenadas_validas(
                    self.latitud,
                    self.longitud,
                )
                and self._coordenadas_validas(lat, lon)
            ):
                raise UserError(_(
                    "No se puede verificar la ubicación "
                    "del ticket %s.\n"
                    "Confirme primero las coordenadas "
                    "de la sede y del equipo."
                ) % ticket.name)

            distancia = self._distancia_metros(
                self.latitud,
                self.longitud,
                lat,
                lon,
            )

            if distancia > DISTANCIA_SEDE_MAXIMA:
                raise UserError(_(
                    "El ticket %s está a %.0f metros "
                    "de la ubicación de la visita.\n"
                    "Debe programarse en otra visita "
                    "o corregirse su ubicación."
                ) % (ticket.name, distancia))

    @api.constrains(
        'ticket_ids',
        'tecnico_id',
        'partner_id',
    )
    def _check_tickets(self):
        for visita in self:
            for ticket in visita.ticket_ids.filtered('requiere_control_externo'):
                if (
                    ticket.responsable not in visita.participante_ids.mapped('tecnico_id')
                    or ticket.partner_id != visita.partner_id
                ):
                    raise ValidationError(_(
                        "Todos los tickets deben corresponder al cliente "
                        "y a un técnico participante de la visita."
                    ))

    # ======================================================
    # BLOQUEO POR TÉCNICO
    # ======================================================

    def _lock_tecnico(self):
        self.ensure_one()

        self.env.cr.execute(
            """
            SELECT id
              FROM res_users
             WHERE id = %s
             FOR UPDATE
            """,
            [self.tecnico_id.id],
        )

    def _otra_visita_activa(self):
        self.ensure_one()

        return self.sudo().search([
            ('tecnico_id', '=', self.tecnico_id.id),
            ('id', '!=', self.id),
            ('estado', 'in', ESTADOS_ACTIVOS),
        ], limit=1)

    @api.model
    def _gps_siguiente_visita_principal(self, tecnico, desde, hasta):
        """Prioridad: recorrido activo (incluso de otro día), luego agenda de hoy.
        Un apoyo activo impide iniciar otro recorrido principal.
        """
        visitas = self.sudo()
        activa = visitas.search([
            ('tecnico_id', '=', tecnico.id),
            ('estado', 'in', ESTADOS_ACTIVOS),
        ], order='agenda asc, id asc', limit=1)
        if activa:
            _logger.info('[GPS-SECUENCIA] tecnico=%s visita_activa=%s estado=%s llegada=%s salida=%s',
                         tecnico.id, activa.id, activa.estado, activa.fecha_llegada, activa.fecha_salida)
            return activa
        apoyo = self.env['sat.visita.tecnico'].sudo().search([
            ('tecnico_id', '=', tecnico.id), ('estado', 'in', ESTADOS_ACTIVOS),
        ], limit=1)
        if apoyo:
            _logger.warning('[GPS-SECUENCIA] tecnico=%s apoyo_activo=%s visita=%s estado=%s',
                            tecnico.id, apoyo.id, apoyo.visita_id.id, apoyo.estado)
            return visitas.browse()
        # La agenda real del ticket manda, incluso si la agenda agregada quedó desactualizada.
        pendientes = self.env['ticket.alquiler'].sudo().search([
            ('responsable', '=', tecnico.id), ('estado', '=', 'proceso'),
            ('agenda', '>=', desde), ('agenda', '<=', hasta),
        ], order='agenda asc, id asc').filtered('requiere_control_externo')
        for ticket in pendientes:
            _logger.info('[GPS-SECUENCIA] tecnico=%s ticket=%s agenda=%s visita=%s estado_visita=%s geocerca=%s',
                         tecnico.id, ticket.name, ticket.agenda, ticket.gps_visita_id.id,
                         ticket.gps_visita_id.estado, ticket.traccar_geofence_id)
        if not pendientes:
            _logger.info('[GPS-SECUENCIA] tecnico=%s sin_tickets_asignados_hoy', tecnico.id)
            return visitas.browse()
        primero = pendientes[0]
        visita = primero.gps_visita_id
        if not visita or visita.estado != 'programada' or visita.tecnico_id != tecnico:
            _logger.warning('[GPS-SECUENCIA] tecnico=%s ticket=%s bloqueado_vinculo_o_estado visita=%s estado=%s principal=%s',
                            tecnico.id, primero.name, visita.id, visita.estado, visita.tecnico_id.id)
            return visitas.browse()
        # Una visita programada antigua puede contener un ticket de taller.
        # Solo desvincular si no existe ningún evento físico; el historial se conserva.
        visita.ticket_ids.filtered(lambda t: not t.requiere_control_externo)._gps_vincular_visita_si_corresponde()
        return visita

    def _validar_siguiente_ruta(self):
        self.ensure_one()

        self._lock_tecnico()

        anterior = self._otra_visita_activa()

        apoyo_abierto = self.env['sat.visita.tecnico'].sudo().search([
            ('tecnico_id', '=', self.tecnico_id.id),
            ('visita_id', '!=', self.id),
            ('estado', 'in', ['en_ruta', 'en_sitio', 'salida_pendiente']),
        ], limit=1)

        if apoyo_abierto:
            raise UserError(_(
                "El técnico participa en la visita %s y todavía no registra su salida."
            ) % apoyo_abierto.visita_id.name)

        if anterior:
            raise UserError(_(
                "No se puede iniciar otro desplazamiento.\n\n"
                "El técnico tiene la visita %s "
                "sin salida física confirmada.\n\n"
                "Debe registrar y confirmar su salida "
                "antes de iniciar otra ruta."
            ) % anterior.name)

    # ======================================================
    # AUDITORÍA
    # ======================================================

    def _registrar_evento(
        self,
        tipo,
        fuente,
        fecha_evento=False,
        referencia=False,
        detalle=False,
    ):
        self.ensure_one()

        return self.env['sat.visita.evento'].sudo().create({
            'visita_id': self.id,
            'tipo': tipo,
            'fuente': fuente,
            'fecha_evento': fecha_evento or False,
            'referencia': referencia or False,
            'detalle': detalle or False,
        })

    def _validar_fecha(self, fecha, evento):
        fecha = (
            fields.Datetime.to_datetime(fecha)
            if fecha else False
        )

        if not fecha:
            raise UserError(_(
                "%s necesita una fecha verificable."
            ) % evento)

        if fecha.tzinfo is not None:
            from datetime import timezone
            fecha = fecha.astimezone(
                timezone.utc
            ).replace(tzinfo=None)

        if fecha > fields.Datetime.now():
            raise UserError(_(
                "%s no puede tener fecha futura."
            ) % evento)

        return fecha

    def _validar_fuente(self, fuente, referencia):
        if fuente not in ('manual', 'traccar'):
            raise UserError(_("Fuente no válida."))

        if not referencia:
            raise UserError(_(
                "Se requiere referencia de evidencia."
            ))

    # ======================================================
    # INICIO DE RUTA
    # ======================================================

    def action_iniciar_ruta(self):
        for visita in self:
            visita._validar_siguiente_ruta()
            visita._validar_tickets()

            if visita.estado != 'programada':
                raise UserError(_(
                    "Solo puede iniciar una visita programada."
                ))

            ahora = fields.Datetime.now()

            visita.write({
                'estado': 'en_ruta',
                'fecha_en_ruta': ahora,
                'fuente_ruta': 'manual',
                'referencia_ruta': (
                    'odoo-user:%s' % self.env.uid
                ),
            })

            visita._registrar_evento(
                tipo='ruta',
                fuente='manual',
                fecha_evento=ahora,
                referencia='odoo-user:%s' % self.env.uid,
                detalle=(
                    "Inicio registrado mediante acción "
                    "de usuario en Odoo. No se atribuye "
                    "a un evento GPS."
                ),
            )

            for ticket in visita.ticket_ids.filtered(lambda t: t.requiere_control_externo and t.responsable == visita.tecnico_id):
                if ticket.estado == 'proceso':
                    ticket.with_context(
                        sat_gps_visita_operacion=visita.id
                    ).write({
                        'estado': 'en_ruta',
                        'fecha_en_ruta': ahora,
                    })

            # La visita agrupa varios tickets: emitir UN aviso en ruta.
            # Solo incluir mapa cuando Traccar devuelva posición reciente y válida.
            tickets_presenciales = visita.ticket_ids.filtered('requiere_control_externo')
            principal = tickets_presenciales[:1]
            if principal:
                ubicacion = None
                try:
                    vinculo = self.env['tecnico.dispositivo.gps'].sudo().search([
                        ('user_id', '=', visita.tecnico_id.id),
                        ('activo', '=', True),
                    ], limit=1)
                    if vinculo:
                        pos = self.env['traccar.api.service'].get_all_positions().get(vinculo.traccar_device_id)
                        if pos and principal._gps_posicion_valida(pos, max_edad_min=5):
                            lat, lon = pos.get('latitude'), pos.get('longitude')
                            if lat is not None and lon is not None:
                                ubicacion = {'latitude': lat, 'longitude': lon}
                except Exception:
                    _logger.exception('[TRACKING-WA] No se pudo consultar mapa para inicio de ruta visita=%s', visita.id)
                try:
                    aceptado = principal.notificar_en_ruta(
                        tickets_grupo=tickets_presenciales,
                        ubicacion_actual=ubicacion,
                    )
                    visita._registrar_evento(
                        'aviso', 'whatsapp',
                        detalle=('Inicio de ruta: solicitud aceptada' if aceptado
                                 else 'Inicio de ruta: envío rechazado'),
                    )
                    _logger.info('[TRACKING-WA] Aviso en ruta visita=%s aceptado=%s', visita.id, aceptado)
                except Exception:
                    _logger.exception('[TRACKING-WA] Error notificando inicio de ruta visita=%s', visita.id)

        return True

    def registrar_inicio_ruta_gps(self, fecha_evento, referencia, ubicacion_actual=None):
        """Inicio automático inferido de dos observaciones rumbo a la sede.

        No se presenta como pulsación manual ni como salida del cliente.
        """
        self.ensure_one()
        fecha = self._validar_fecha(fecha_evento, 'Inicio GPS de ruta')
        self._validar_fuente('traccar', referencia)
        self._validar_siguiente_ruta()
        desde, hasta = self.env['ticket.alquiler']._get_rango_hoy()
        if self._gps_siguiente_visita_principal(self.tecnico_id, desde, hasta) != self:
            return False
        self._validar_tickets()
        if self.estado != 'programada':
            return False
        tickets_proceso = self.ticket_ids.filtered(
            lambda t: t.requiere_control_externo and t.estado == 'proceso' and t.responsable == self.tecnico_id)
        if not tickets_proceso:
            return False
        self.write({
            'estado': 'en_ruta',
            'fecha_en_ruta': fecha,
            'fuente_ruta': 'traccar',
            'referencia_ruta': referencia,
        })
        self._registrar_evento(
            tipo='ruta', fuente='traccar', fecha_evento=fecha,
            referencia=referencia,
            detalle='Inicio inferido por desplazamiento GPS reciente hacia la sede; no es confirmación manual.',
        )
        for ticket in tickets_proceso:
            ticket.with_context(sat_gps_visita_operacion=self.id).write({
                'estado': 'en_ruta', 'fecha_en_ruta': fecha,
            })
        try:
            aceptado = tickets_proceso[0].notificar_en_ruta(
                tickets_grupo=self.ticket_ids.filtered('requiere_control_externo'),
                ubicacion_actual=ubicacion_actual,
            )
            self._registrar_evento(
                tipo='aviso', fuente='whatsapp',
                detalle='Inicio GPS: solicitud aceptada' if aceptado else 'Inicio GPS: solicitud rechazada',
            )
        except Exception:
            _logger.exception('[TRACKING-WA] Error notificando ruta automática visita=%s', self.id)
        return True

    # ======================================================
    # LLEGADA FÍSICA
    # ======================================================

    def registrar_llegada_verificada(
        self,
        fecha_evento,
        referencia,
        fuente='traccar',
    ):
        self.ensure_one()

        fecha = self._validar_fecha(
            fecha_evento,
            'Llegada',
        )

        self._validar_fuente(fuente, referencia)
        self._lock_tecnico()
        if fuente == 'traccar':
            desde, hasta = self.env['ticket.alquiler']._get_rango_hoy()
            if self._gps_siguiente_visita_principal(self.tecnico_id, desde, hasta) != self:
                return False
        self._validar_tickets()

        if self.fecha_llegada:
            return False

        if self.estado not in ('en_ruta', 'programada'):
            raise UserError(_(
                "Estado incompatible con la llegada."
            ))

        anterior = self._otra_visita_activa()

        if anterior:
            raise UserError(_(
                "Otra visita sigue físicamente abierta: %s"
            ) % anterior.name)

        if (
            self.fecha_en_ruta
            and fecha < self.fecha_en_ruta
        ):
            raise UserError(_(
                "La llegada es anterior al inicio de ruta."
            ))

        self.write({
            'estado': 'en_sitio',
            'fecha_llegada': fecha,
            'fuente_llegada': fuente,
            'referencia_llegada': referencia,
        })

        self._registrar_evento(
            'llegada',
            fuente,
            fecha,
            referencia,
        )

        for ticket in self.ticket_ids.filtered(lambda t: t.requiere_control_externo and t.responsable == self.tecnico_id):
            if ticket.estado in ('proceso', 'en_ruta'):
                ticket.with_context(
                    sat_gps_visita_operacion=self.id
                ).write({
                    'estado': 'en_sitio',
                    'fecha_llegada': fecha,
                })

        return True

    # ======================================================
    # POSIBLE SALIDA
    # ======================================================

    def registrar_salida_detectada(self, referencia=False, fecha_evento=False):
        """Guarda la detección con la fecha original si existe.

        No supone que el técnico abandonó definitivamente la sede.
        """
        self.ensure_one()
        if not referencia:
            raise UserError(_('La detección requiere referencia Traccar.'))
        fecha = self._validar_fecha(fecha_evento, 'Detección de salida') if fecha_evento else False
        self._lock_tecnico()
        if self.estado != 'en_sitio':
            return False
        if self.fecha_llegada and fecha and fecha < self.fecha_llegada:
            return False
        self.write({'estado': 'salida_pendiente'})
        self._registrar_evento(
            tipo='salida_detectada', fuente='traccar',
            fecha_evento=fecha, referencia=referencia,
            detalle='Salida detectada por geocerca; pendiente de verificación GPS posterior.',
        )
        return True

    # ======================================================
    # REGRESO AL SITIO
    # ======================================================

    def registrar_regreso(
        self,
        fecha_evento,
        referencia,
    ):
        self.ensure_one()

        fecha = self._validar_fecha(
            fecha_evento,
            'Regreso',
        )

        if not referencia:
            raise UserError(_(
                "El regreso necesita evidencia."
            ))

        self._lock_tecnico()

        if self.estado != 'salida_pendiente':
            return False

        self.write({
            'estado': 'en_sitio',
        })

        self._registrar_evento(
            tipo='regreso',
            fuente='traccar',
            fecha_evento=fecha,
            referencia=referencia,
        )

        return True

    # ======================================================
    # SALIDA FÍSICA CONFIRMADA
    # ======================================================

    def registrar_salida_confirmada(
        self,
        fecha_evento,
        fuente,
        referencia,
        ubicacion_actual=None,
    ):
        self.ensure_one()

        fecha = self._validar_fecha(
            fecha_evento,
            'Salida física',
        )

        self._validar_fuente(fuente, referencia)
        self._lock_tecnico()

        if self.fecha_salida:
            return False

        if self.estado not in (
            'en_sitio',
            'salida_pendiente',
        ):
            raise UserError(_(
                "No existe visita en sitio "
                "para registrar la salida."
            ))

        if not self.fecha_llegada:
            raise UserError(_(
                "No existe llegada registrada. "
                "Debe investigarse la inconsistencia "
                "sin inventar una fecha."
            ))

        if fecha < self.fecha_llegada:
            raise UserError(_(
                "La salida no puede ser anterior "
                "a la llegada."
            ))

        self.write({
            'estado': 'salida_confirmada',
            'fecha_salida': fecha,
            'fuente_salida': fuente,
            'referencia_salida': referencia,
        })

        self._registrar_evento(
            tipo='salida',
            fuente=fuente,
            fecha_evento=fecha,
            referencia=referencia,
        )

        for ticket in self.ticket_ids.filtered(
                lambda t: t.responsable == self.tecnico_id
                and (t.requiere_control_externo or t.fecha_llegada)):
            if not ticket.fecha_salida_sitio:
                ticket.with_context(
                    sat_gps_visita_operacion=self.id
                ).write({
                    'fecha_salida_sitio': fecha,
                })

        # Una notificación para todos los tickets
        # correspondientes a la misma visita.
        tickets_presenciales = self.ticket_ids.filtered('requiere_control_externo')
        if tickets_presenciales:
            principal = tickets_presenciales[0]

            try:
                enviado = principal.notificar_salida_sitio(
                    tickets_grupo=self.ticket_ids.filtered('requiere_control_externo'),
                    ubicacion_actual=ubicacion_actual,
                )

                self._registrar_evento(
                    tipo='aviso',
                    fuente='whatsapp',
                    detalle=(
                        'Solicitud de envío aceptada'
                        if enviado
                        else 'Solicitud de envío fallida'
                    ),
                )
            except Exception:
                _logger.exception(
                    "[SAT-GPS] Error notificando salida "
                    "de visita %s",
                    self.name,
                )

                self._registrar_evento(
                    tipo='incidencia',
                    fuente='whatsapp',
                    detalle='Excepción durante el envío',
                )

        _logger.info(
            "[SAT-GPS] Salida física registrada "
            "visita=%s fecha=%s tickets=%s",
            self.name,
            fecha,
            self.ticket_ids.ids,
        )

        # NO finaliza tickets.
        # NO ejecuta action_finalizar().
        # NO modifica fecha_finalizacion.

        return True

    # ======================================================
    # CANCELACIÓN
    # ======================================================

    def action_cancelar(self):
        for visita in self:
            visita._lock_tecnico()

            if visita.estado != 'programada':
                raise UserError(_(
                    "No puede cancelar una visita "
                    "que ya tiene desplazamiento."
                ))

            visita.write({
                'estado': 'cancelada',
            })

            visita._registrar_evento(
                tipo='incidencia',
                fuente='manual',
                detalle='Visita cancelada antes del inicio.',
            )

        return True


# ==========================================================
# HISTORIAL DE AUDITORÍA
# ==========================================================

class SatVisitaEvento(models.Model):
    _name = 'sat.visita.evento'
    _description = 'Auditoría de visitas SAT'
    _order = 'id desc'

    visita_id = fields.Many2one(
        'sat.visita.tecnica',
        required=True,
        ondelete='restrict',
        index=True,
    )

    tipo = fields.Selection(
        [
            ('ruta', 'Inicio de ruta'),
            ('llegada', 'Llegada'),
            ('salida_detectada', 'Salida detectada'),
            ('salida', 'Salida confirmada'),
            ('regreso', 'Regreso al sitio'),
            ('aviso', 'Notificación'),
            ('incidencia', 'Incidencia'),
        ],
        required=True,
    )

    fuente = fields.Char(
        string='Fuente',
        required=True,
    )

    fecha_evento = fields.Datetime(
        string='Fecha real del evento',
        readonly=True,
    )

    fecha_recepcion = fields.Datetime(
        string='Registrado en Odoo',
        default=fields.Datetime.now,
        required=True,
        readonly=True,
    )

    referencia = fields.Char(
        string='Referencia',
        readonly=True,
    )

    detalle = fields.Text(
        string='Detalle',
        readonly=True,
    )

    usuario_id = fields.Many2one(
        'res.users',
        default=lambda self: self.env.user,
        readonly=True,
    )

    def write(self, vals):
        raise UserError(_(
            "El historial no puede modificarse. "
            "Debe registrarse un evento correctivo."
        ))

    def unlink(self):
        raise UserError(_(
            "No se pueden eliminar eventos de auditoría."
        ))


# ==========================================================
# VÍNCULO CON TICKET.ALQUILER
# ==========================================================

class TicketAlquilerVisita(models.Model):
    _inherit = 'ticket.alquiler'

    gps_visita_id = fields.Many2one(
        'sat.visita.tecnica',
        string='Visita física GPS',
        ondelete='restrict',
        copy=False,
        index=True,
        tracking=True,
    )

    gps_participante_ids = fields.Many2many(
        'sat.visita.tecnico', 'sat_ticket_visita_participante_rel',
        'ticket_id', 'participante_id', string='Técnicos que atendieron',
        copy=False,
        help='Se conserva la participación real aunque cambie el responsable administrativo.',
    )

    def _gps_participante_responsable(self):
        self.ensure_one()
        if not self.gps_visita_id or not self.responsable:
            return self.env['sat.visita.tecnico']
        return self.gps_visita_id.participante_ids.filtered(
            lambda p: p.tecnico_id == self.responsable)[:1]

    def _gps_asegurar_responsable_participante(self):
        """Vincula al responsable con su visita, sin duplicar otros participantes."""
        Participante = self.env['sat.visita.tecnico'].sudo()
        for ticket in self:
            if not ticket.requiere_control_externo or not ticket.gps_visita_id or not ticket.responsable:
                continue
            visita = ticket.gps_visita_id
            participante = Participante.search([
                ('visita_id', '=', visita.id),
                ('tecnico_id', '=', ticket.responsable.id),
            ], limit=1)
            if not participante:
                participante = Participante.create({
                    'visita_id': visita.id, 'tecnico_id': ticket.responsable.id,
                })
            if participante not in ticket.gps_participante_ids:
                ticket.with_context(sat_gps_vinculacion_interna=True).sudo().write({
                    'gps_participante_ids': [(4, participante.id)],
                })

    # ==========================================================
    # VINCULACIÓN AUTOMÁTICA: UNA VISITA POR SEDE Y HORARIO
    # ==========================================================

    @api.model
    def _gps_ticket_elegible_para_visita(self, ticket):
        """No agrupar tickets históricos, sin programación o sin ubicación."""
        return bool(
            ticket
            and ticket.requiere_control_externo
            and not ticket.gps_visita_id
            and ticket.responsable
            and ticket.partner_id
            and ticket.agenda
            and ticket.estado in ('nuevo', 'proceso', 'en_ruta', 'en_sitio', 'en_revision')
            and self.env['sat.visita.tecnica']._coordenadas_validas(
                ticket.equipo_latitud, ticket.equipo_longitud
            )
        )

    def _gps_vincular_visita_si_corresponde(self):
        """Vincula sin cambiar estado ni crear fecha GPS para el ticket."""
        Visita = self.env['sat.visita.tecnica'].sudo()
        for ticket in self.sudo():
            if not ticket.requiere_control_externo:
                visita = ticket.gps_visita_id
                if visita and visita.estado == 'programada' and ticket.estado in ('nuevo', 'proceso'):
                    # No competir con el inicio de ruta del principal ni de sus apoyos.
                    # Si algún técnico está procesando un evento, se reintenta después.
                    usuarios = sorted(set((visita.tecnico_id | visita.participante_ids.mapped('tecnico_id')).ids))
                    if usuarios:
                        self.env.cr.execute(
                            'SELECT id FROM res_users WHERE id IN %s ORDER BY id FOR UPDATE SKIP LOCKED',
                            (tuple(usuarios),),
                        )
                        if len(self.env.cr.fetchall()) != len(usuarios):
                            continue
                    visita.invalidate_recordset()
                    visita.participante_ids.invalidate_recordset()
                    visita.ticket_ids.invalidate_recordset()
                    ticket.invalidate_recordset()
                    if ticket.gps_visita_id != visita or ticket.requiere_control_externo:
                        continue
                # Solo desvincular una programación errónea sin recorrido.
                # No eliminar visitas, participantes, geocercas ni auditoría.
                if (visita and ticket.estado in ('nuevo', 'proceso')
                        and visita.estado == 'programada'
                        and not any((visita.fecha_en_ruta, visita.fecha_llegada, visita.fecha_salida))
                        and not any((ticket.fecha_en_ruta, ticket.fecha_llegada,
                                     ticket.fecha_salida_sitio, ticket.fecha_inicio_revision,
                                     ticket.fecha_finalizacion))
                        and not any(p.estado != 'programada' or p.fecha_en_ruta or p.fecha_llegada or p.fecha_salida
                                    for p in visita.participante_ids)
                        and not visita.evento_ids.filtered(
                            lambda e: e.tipo in ('ruta', 'llegada', 'salida_detectada', 'salida', 'regreso'))
                        and not any(t.fecha_en_ruta or t.fecha_llegada or t.fecha_salida_sitio
                                    for t in visita.ticket_ids)):
                    ticket.with_context(sat_gps_vinculacion_interna=True).write({
                        'gps_visita_id': False, 'gps_participante_ids': [(5, 0, 0)],
                    })
                    visita._registrar_evento(
                        'incidencia', 'odoo',
                        detalle='Ticket %s desvinculado de la programación GPS por modalidad no presencial; sin eventos físicos.' % ticket.name,
                    )
                elif visita and ticket.estado in ('nuevo', 'proceso'):
                    _logger.warning('[SAT-GPS-VINCULO] ticket=%s visita=%s no presencial con historial; conservar vínculo', ticket.name, visita.id)
                continue
            if not self._gps_ticket_elegible_para_visita(ticket):
                continue

            # La selección se serializa por cliente: dos técnicos distintos
            # que llegan al mismo cliente/sede no crean visitas duplicadas.
            self.env.cr.execute(
                'SELECT id FROM res_partner WHERE id = %s FOR UPDATE',
                [ticket.partner_id.id],
            )
            ticket.invalidate_recordset(['gps_visita_id'])
            if not self._gps_ticket_elegible_para_visita(ticket):
                continue

            from datetime import datetime, time, timezone
            from zoneinfo import ZoneInfo
            lima = ZoneInfo('America/Lima')
            dia = ticket.agenda.replace(tzinfo=timezone.utc).astimezone(lima).date()
            desde = datetime.combine(dia, time.min, tzinfo=lima).astimezone(timezone.utc).replace(tzinfo=None)
            hasta = datetime.combine(dia, time.max, tzinfo=lima).astimezone(timezone.utc).replace(tzinfo=None)
            candidatas = Visita.search([
                ('partner_id', '=', ticket.partner_id.id),
                ('agenda', '>=', desde),
                ('agenda', '<=', hasta),
                ('estado', 'in', ['programada', 'en_ruta', 'en_sitio']),
            ], order='agenda asc, id asc')

            visita = False
            for candidata in candidatas:
                # No reutilizar una visita de taller ni añadir tickets a una mezcla histórica.
                presenciales = candidata.ticket_ids.filtered('requiere_control_externo')
                if candidata.ticket_ids and presenciales != candidata.ticket_ids:
                    continue
                if not Visita._coordenadas_validas(candidata.latitud, candidata.longitud):
                    continue
                distancia = Visita._distancia_metros(
                    candidata.latitud, candidata.longitud,
                    ticket.equipo_latitud, ticket.equipo_longitud,
                )
                if distancia > DISTANCIA_SEDE_MAXIMA:
                    continue
                if candidata.tecnico_id == ticket.responsable and candidata.estado != 'programada':
                    continue  # No atribuir eventos pasados a un ticket nuevo.
                if candidata.tecnico_id != ticket.responsable:
                    # Conservar la regla existente de apoyo/visita activa.
                    if abs((candidata.agenda - ticket.agenda).total_seconds()) > 1800:
                        continue
                else:
                    agendas = [t.agenda for t in candidata.ticket_ids if t.agenda] + [candidata.agenda, ticket.agenda]
                    intermedios = self.sudo().search([
                        ('responsable', '=', ticket.responsable.id),
                        ('id', '!=', ticket.id), ('id', 'not in', candidata.ticket_ids.ids),
                        ('agenda', '>=', min(agendas)), ('agenda', '<=', max(agendas)),
                        ('estado', 'in', ['nuevo', 'proceso', 'en_ruta', 'en_sitio', 'en_revision']),
                    ]).filtered('requiere_control_externo')
                    if any(t.partner_id != ticket.partner_id or not Visita._coordenadas_validas(t.equipo_latitud, t.equipo_longitud)
                           or Visita._distancia_metros(candidata.latitud, candidata.longitud, t.equipo_latitud, t.equipo_longitud) > DISTANCIA_SEDE_MAXIMA
                           for t in intermedios):
                        continue
                visita = candidata
                break

            if not visita:
                visita = Visita.create({
                    'name': 'Visita %s - %s' % (
                        ticket.name or ticket.id,
                        ticket.partner_id.display_name or 'Cliente',
                    ),
                    'tecnico_id': ticket.responsable.id,
                    'partner_id': ticket.partner_id.id,
                    'sede_descripcion': ticket.partner_id.display_name or 'Sede por verificar',
                    'latitud': ticket.equipo_latitud,
                    'longitud': ticket.equipo_longitud,
                    'agenda': ticket.agenda,
                    'estado': 'programada',
                })
                visita._registrar_evento(
                    tipo='incidencia',
                    fuente='odoo',
                    detalle=(
                        'Visita agrupadora creada a partir del ticket %s. '
                        'No se reconstruyen ni presumen llegadas o rutas pasadas.'
                    ) % ticket.name,
                )

            # Crear el participante antes de asignar la visita, porque la
            # restricción de integridad se evalúa dentro de write().
            Participante = self.env['sat.visita.tecnico'].sudo()
            if not Participante.search([
                ('visita_id', '=', visita.id),
                ('tecnico_id', '=', ticket.responsable.id),
            ], limit=1):
                Participante.create({
                    'visita_id': visita.id, 'tecnico_id': ticket.responsable.id,
                })
            ticket.with_context(sat_gps_vinculacion_interna=True).write({
                'gps_visita_id': visita.id,
            })
            ticket._gps_asegurar_responsable_participante()
            if visita.estado == 'programada' and ticket.agenda < visita.agenda:
                visita.write({'agenda': ticket.agenda})
            _logger.info(
                '[SAT-GPS-VINCULO] ticket=%s visita=%s tecnico=%s estado_ticket=%s',
                ticket.name, visita.id, ticket.responsable.id, ticket.estado,
            )
        return True

    def action_crear_vincular_visita_gps(self):
        """Botón manual: vincula/reutiliza y abre la visita sin cambiar estados."""
        self.ensure_one()
        ticket = self.sudo()
        if not ticket.requiere_control_externo and not ticket.gps_visita_id:
            raise UserError(_('La atención de taller o remota no requiere una visita GPS.'))
        if not ticket.gps_visita_id:
            faltantes = []
            if not ticket.responsable:
                faltantes.append('Técnico responsable')
            if not ticket.partner_id:
                faltantes.append('Cliente')
            if not ticket.agenda:
                faltantes.append('Fecha programada')
            Visita = self.env['sat.visita.tecnica']
            if not Visita._coordenadas_validas(ticket.equipo_latitud, ticket.equipo_longitud):
                faltantes.append('Coordenadas válidas de la sede')
            if faltantes:
                raise UserError(_('No se puede crear la visita del ticket %s.\nFaltan: %s') % (
                    ticket.name, ', '.join(faltantes)))
            if ticket.estado not in ('nuevo', 'proceso', 'en_ruta', 'en_sitio', 'en_revision'):
                raise UserError(_('El estado actual no permite programar una visita GPS.'))
            ticket._gps_vincular_visita_si_corresponde()
            ticket.invalidate_recordset(['gps_visita_id'])
        if not ticket.gps_visita_id:
            raise UserError(_('No fue posible vincular la visita. Revise la programación y la sede.'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Visita física GPS'),
            'res_model': 'sat.visita.tecnica',
            'res_id': ticket.gps_visita_id.id,
            'view_mode': 'form',
            'target': 'current',
        }

    @api.model
    def action_vincular_visitas_gps_pendientes(self):
        """Reparación explícita de los tickets de HOY sin visita.

        Se ejecuta a demanda desde odoo shell o una acción de servidor,
        sin alterar estado, fecha_llegada ni fecha_en_ruta de los tickets.
        """
        from datetime import datetime, time, timezone
        from zoneinfo import ZoneInfo
        hoy = datetime.now(ZoneInfo('America/Lima')).date()
        desde = datetime.combine(hoy, time.min, tzinfo=ZoneInfo('America/Lima')).astimezone(timezone.utc).replace(tzinfo=None)
        hasta = datetime.combine(hoy, time.max, tzinfo=ZoneInfo('America/Lima')).astimezone(timezone.utc).replace(tzinfo=None)
        tickets = self.sudo().search([
            ('gps_visita_id', '=', False),
            ('agenda', '>=', desde),
            ('agenda', '<=', hasta),
            ('estado', 'in', ['proceso', 'en_ruta', 'en_sitio', 'en_revision']),
        ], order='responsable, partner_id, agenda, id').filtered('requiere_control_externo')
        previos = len(tickets)
        tickets._gps_vincular_visita_si_corresponde()
        vinculados = len(tickets.filtered(lambda t: t.gps_visita_id))
        _logger.info('[SAT-GPS-VINCULO] Pendientes hoy=%s vinculados=%s', previos, vinculados)
        return {'candidatos': previos, 'vinculados': vinculados,
                'omitidos': previos - vinculados}

    @api.model_create_multi
    def create(self, vals_list):
        tickets = super().create(vals_list)
        if any(not t.requiere_control_externo and (t.gps_visita_id or t.gps_participante_ids)
               for t in tickets):
            raise ValidationError(_('No se puede asignar una visita GPS a un ticket de taller o remoto.'))
        if not self.env.context.get('sat_gps_vinculacion_interna'):
            tickets._gps_vincular_visita_si_corresponde()
            tickets._gps_asegurar_responsable_participante()
        return tickets

    @api.constrains(
        'gps_visita_id',
        'gps_participante_ids',
        'responsable',
        'partner_id',
    )
    def _check_gps_visita(self):
        for ticket in self:
            visita = ticket.gps_visita_id

            if not visita or not ticket.requiere_control_externo:
                continue

            if ticket.responsable not in visita.participante_ids.mapped('tecnico_id'):
                raise ValidationError(_(
                    "El técnico responsable debe participar en la visita física."
                ))

            if ticket.partner_id != visita.partner_id:
                raise ValidationError(_(
                    "El cliente del ticket no coincide "
                    "con la visita física."
                ))

            if any(p.visita_id != visita for p in ticket.gps_participante_ids):
                raise ValidationError(_(
                    "El ticket contiene técnicos participantes de otra visita."
                ))

    def write(self, vals):
        # Bloquear solamente vínculos nuevos no presenciales; las relaciones
        # históricas se conservan y pueden consultarse.
        anteriores = {}
        if 'gps_visita_id' in vals or 'gps_participante_ids' in vals:
            anteriores = {t.id: (t.gps_visita_id.id, set(t.gps_participante_ids.ids)) for t in self}
        if vals.get('responsable') and vals.get('gps_visita_id', True):
            Participante = self.env['sat.visita.tecnico'].sudo()
            for ticket in self.filtered('gps_visita_id'):
                modalidad = ticket._get_modalidad_atencion()
                if ticket.estado in ('nuevo', 'proceso') and {'product_alquiler', 'tipo_servicio_id'} & vals.keys():
                    equipo_id = vals.get('product_alquiler', ticket.product_alquiler.id)
                    equipo = self.env['alquiler'].browse(equipo_id) if equipo_id else self.env['alquiler']
                    modalidad = ticket._modalidad_segun_equipo(
                        equipo, vals.get('tipo_servicio_id', ticket.tipo_servicio_id))
                if modalidad != 'cliente':
                    continue
                if not Participante.search([
                    ('visita_id', '=', ticket.gps_visita_id.id),
                    ('tecnico_id', '=', vals['responsable']),
                ], limit=1):
                    Participante.create({
                        'visita_id': ticket.gps_visita_id.id,
                        'tecnico_id': vals['responsable'],
                    })
        if vals.get('estado') == 'en_ruta':
            for ticket in self:
                visita = ticket.gps_visita_id

                if not visita:
                    raise UserError(_(
                        "Debe asignar una visita física "
                        "antes de marcar En ruta."
                    ))

                participante = ticket._gps_participante_responsable()
                if not participante or participante.estado != 'en_ruta':
                    raise UserError(_(
                        "Primero debe iniciar la ruta del técnico responsable."
                    ))
                if participante.tecnico_id == visita.tecnico_id:
                    visita._lock_tecnico()
                    anterior = visita._otra_visita_activa()
                    if anterior:
                        raise UserError(_(
                            "No puede iniciar ruta. La visita anterior %s "
                            "no tiene salida confirmada."
                        ) % anterior.name)

        result = super().write(vals)
        if anteriores:
            for ticket in self:
                anterior, participantes_anteriores = anteriores[ticket.id]
                if (not ticket.requiere_control_externo
                        and ((ticket.gps_visita_id and ticket.gps_visita_id.id != anterior)
                             or set(ticket.gps_participante_ids.ids) - participantes_anteriores)):
                    raise ValidationError(_('No se puede asignar una visita GPS a un ticket de taller o remoto.'))
        if (not self.env.context.get('sat_gps_vinculacion_interna')
                and any(k in vals for k in ('responsable', 'gps_visita_id'))):
            self._gps_asegurar_responsable_participante()
        if (not self.env.context.get('sat_gps_vinculacion_interna')
                and any(clave in vals for clave in (
                    'responsable', 'partner_id', 'agenda', 'estado',
                    'equipo_latitud', 'equipo_longitud', 'product_alquiler', 'tipo_servicio_id',
                ))):
            self._gps_vincular_visita_si_corresponde()
        if (not self.env.context.get('sat_gps_vinculacion_interna')
                and {'equipo_latitud', 'equipo_longitud', 'gps_visita_id'} & set(vals)):
            for visita in self.mapped('gps_visita_id'):
                if visita._gps_puede_sincronizar_ubicacion():
                    visita._gps_sincronizar_ubicacion_desde_tickets()
        return result


class SatVisitaTecnico(models.Model):
    """Participación física individual; no representa un ticket ni una máquina.

    El técnico principal sigue gobernado por los métodos heredados de la visita.
    Sus eventos se reflejan aquí desde _asegurar_participante_principal().
    """
    _name = 'sat.visita.tecnico'
    _description = 'Participación de técnico en visita SAT'
    _rec_name = 'tecnico_id'
    _order = 'visita_id, id'

    visita_id = fields.Many2one(
        'sat.visita.tecnica', string='Visita', required=True,
        ondelete='cascade', index=True,
    )
    tecnico_id = fields.Many2one(
        'res.users', string='Técnico', required=True, index=True,
    )
    traccar_device_id = fields.Integer(
        string='Dispositivo Traccar', readonly=True, copy=False,
        help='Identificador del GPS asociado al técnico al incluirlo en la visita.',
    )
    estado = fields.Selection([
        ('programada', 'Programada'),
        ('en_ruta', 'En ruta'),
        ('en_sitio', 'En sitio'),
        ('salida_pendiente', 'Salida pendiente'),
        ('salida_confirmada', 'Salida confirmada'),
        ('cancelada', 'Cancelada'),
    ], required=True, default='programada', index=True)
    fecha_en_ruta = fields.Datetime(readonly=True, copy=False)
    fecha_llegada = fields.Datetime(readonly=True, copy=False)
    fecha_salida = fields.Datetime(readonly=True, copy=False)
    fuente_ruta = fields.Selection([
        ('manual', 'Manual'), ('traccar', 'Traccar'),
    ], readonly=True, copy=False)
    fuente_llegada = fields.Selection([
        ('manual', 'Manual'), ('traccar', 'Traccar'),
    ], readonly=True, copy=False)
    fuente_salida = fields.Selection([
        ('manual', 'Manual'), ('traccar', 'Traccar'),
    ], readonly=True, copy=False)
    referencia_ruta = fields.Char(readonly=True, copy=False)
    referencia_llegada = fields.Char(readonly=True, copy=False)
    referencia_salida = fields.Char(readonly=True, copy=False)
    tiempo_traslado_minutos = fields.Float(
        compute='_compute_tiempos', store=True, string='Traslado (min)',
    )
    tiempo_en_sitio_minutos = fields.Float(
        compute='_compute_tiempos', store=True, string='En sitio (min)',
    )

    _visita_tecnico_unico = models.Constraint(
        'UNIQUE(visita_id, tecnico_id)',
        'Un técnico no puede estar dos veces en la misma visita.',
    )

    @api.depends('fecha_en_ruta', 'fecha_llegada', 'fecha_salida')
    def _compute_tiempos(self):
        for rec in self:
            rec.tiempo_traslado_minutos = max(0.0, (
                (rec.fecha_llegada - rec.fecha_en_ruta).total_seconds() / 60
            )) if rec.fecha_en_ruta and rec.fecha_llegada else 0.0
            rec.tiempo_en_sitio_minutos = max(0.0, (
                (rec.fecha_salida - rec.fecha_llegada).total_seconds() / 60
            )) if rec.fecha_llegada and rec.fecha_salida else 0.0

    @api.model_create_multi
    def create(self, vals_list):
        Vinculo = self.env['tecnico.dispositivo.gps'].sudo()
        for vals in vals_list:
            if not vals.get('traccar_device_id') and vals.get('tecnico_id'):
                vinculos = Vinculo.search([
                    ('user_id', '=', vals['tecnico_id']), ('activo', '=', True),
                ], limit=2)
                if len(vinculos) > 1:
                    raise ValidationError(_('El técnico tiene más de un GPS activo. Revise sus vínculos Traccar.'))
                if vinculos:
                    vals['traccar_device_id'] = vinculos.traccar_device_id
        return super().create(vals_list)

    @api.constrains('fecha_en_ruta', 'fecha_llegada', 'fecha_salida')
    def _check_orden_fechas(self):
        for rec in self:
            if rec.fecha_en_ruta and rec.fecha_llegada and rec.fecha_llegada < rec.fecha_en_ruta:
                raise ValidationError(_('La llegada no puede preceder a la salida hacia el cliente.'))
            if rec.fecha_llegada and rec.fecha_salida and rec.fecha_salida < rec.fecha_llegada:
                raise ValidationError(_('La salida del cliente no puede preceder a la llegada.'))

    def _registrar_etapa(self, etapa, fecha_evento, fuente, referencia):
        """Eventos individuales para técnicos de apoyo, con evidencia verificable.

        Los eventos del principal deben seguir los métodos existentes de visita.
        """
        if etapa not in ('ruta', 'llegada', 'salida'):
            raise UserError(_('Tipo de evento GPS desconocido.'))
        for rec in self:
            if (not self.env.su and self.env.user != rec.tecnico_id
                    and not self.env.user.has_group('sat.sat_jefes_group_user')
                    and not self.env.user.has_group('base.group_system')):
                raise AccessError(_('No puede registrar el GPS de otro técnico.'))
            if rec.tecnico_id == rec.visita_id.tecnico_id:
                raise UserError(_('Use la acción de la visita para registrar al técnico principal.'))
            fecha = rec.visita_id._validar_fecha(fecha_evento, etapa)
            rec.visita_id._validar_fuente(fuente, referencia)
            self.env.cr.execute('SELECT id FROM res_users WHERE id = %s FOR UPDATE', [rec.tecnico_id.id])
            campos = {
                'ruta': ('programada', 'en_ruta', 'fecha_en_ruta'),
                'llegada': ('en_ruta', 'en_sitio', 'fecha_llegada'),
                'salida': ('en_sitio', 'salida_confirmada', 'fecha_salida'),
            }
            previo, siguiente, campo_fecha = campos[etapa]
            if rec.estado == siguiente and rec[campo_fecha]:
                continue  # Idempotencia de reintentos del mismo evento.
            if rec.estado != previo:
                raise UserError(_('Transición inválida para %s: %s.') % (rec.tecnico_id.name, etapa))
            if etapa == 'ruta':
                if not rec.visita_id.ticket_ids.filtered('requiere_control_externo'):
                    raise UserError(_('No hay tickets presenciales para iniciar el recorrido de apoyo.'))
                abierta = self.sudo().search([
                    ('tecnico_id', '=', rec.tecnico_id.id),
                    ('id', '!=', rec.id),
                    ('estado', 'in', ['en_ruta', 'en_sitio', 'salida_pendiente']),
                ], limit=1)
                if abierta:
                    raise UserError(_('El técnico ya tiene otro recorrido abierto.'))
            if etapa == 'llegada' and fecha < rec.fecha_en_ruta:
                raise UserError(_('La llegada es anterior al inicio de ruta.'))
            if etapa == 'salida' and fecha < rec.fecha_llegada:
                raise UserError(_('La salida es anterior a la llegada.'))
            rec.sudo().write({
                'estado': siguiente,
                campo_fecha: fecha,
                'fuente_' + etapa: fuente,
                'referencia_' + etapa: referencia,
            })
            rec.visita_id._registrar_evento(
                tipo={'ruta': 'ruta', 'llegada': 'llegada', 'salida': 'salida'}[etapa],
                fuente=fuente, fecha_evento=fecha,
                referencia=referencia,
                detalle='Técnico participante: %s (ID %s)' % (rec.tecnico_id.name, rec.tecnico_id.id),
            )
            # Los tickets de otros técnicos de la misma visita no cambian.
            propios = rec.visita_id.ticket_ids.filtered(
                lambda t: t.responsable == rec.tecnico_id
                and (t.requiere_control_externo or (etapa == 'salida' and t.fecha_llegada)))
            if etapa == 'ruta':
                for ticket in propios.filtered(lambda t: t.estado == 'proceso'):
                    ticket.with_context(sat_gps_visita_operacion=rec.visita_id.id).write({
                        'estado': 'en_ruta', 'fecha_en_ruta': fecha,
                    })
            elif etapa == 'llegada':
                for ticket in propios.filtered(lambda t: t.estado in ('proceso', 'en_ruta')):
                    ticket.with_context(sat_gps_visita_operacion=rec.visita_id.id).write({
                        'estado': 'en_sitio', 'fecha_llegada': fecha,
                    })
            else:
                for ticket in propios.filtered(lambda t: not t.fecha_salida_sitio):
                    ticket.with_context(sat_gps_visita_operacion=rec.visita_id.id).write({
                        'fecha_salida_sitio': fecha,
                    })
        return True

    def registrar_inicio_ruta(self, fecha_evento, fuente, referencia):
        return self._registrar_etapa('ruta', fecha_evento, fuente, referencia)

    def registrar_llegada(self, fecha_evento, fuente, referencia):
        return self._registrar_etapa('llegada', fecha_evento, fuente, referencia)

    def registrar_salida(self, fecha_evento, fuente, referencia):
        return self._registrar_etapa('salida', fecha_evento, fuente, referencia)
