# -*- coding: utf-8 -*-

import logging

from odoo import api, fields, models, _

_logger = logging.getLogger(__name__)


class ReparacionesNotificaciones(models.Model):
    _inherit = 'reparaciones.reparaciones'

    # ==========================================================
    # CREATE
    # ==========================================================

    @api.model_create_multi
    def create(self, vals_list):
        # El estado es related editable de maquina_id.estado_ventas_id.
        # Evitar que el write inverso de la máquina notifique antes de terminar
        # de crear la reparación. El create se encarga al final.
        records = super(
            ReparacionesNotificaciones,
            self.with_context(sat_revision_notif_desde_reparacion=True),
        ).create(vals_list)
        records = records.with_context(self.env.context)

        for record in records:
            estado = record.maquina_id.estado_ventas_id if record.maquina_id else record.estado_id
            _logger.info(
                "[SAT NOTIF REVISION_INICIADA] CREATE reparación=%s máquina=%s estado=%s",
                record.id, record.maquina_id.id, estado,
            )
            if estado == 'en_revision':
                record._sat_intentar_notificar_revision_iniciada('create')

        return records

    # ==========================================================
    # WRITE
    # ==========================================================
    def write(self, vals):
        vals = dict(vals or {})
        if vals.get('estado_id') != 'en_revision':
            return super().write(vals)

        estados_anteriores = {
            record.id: (
                record.maquina_id.estado_ventas_id
                if record.maquina_id else record.estado_id
            )
            for record in self
        }
        result = super(
            ReparacionesNotificaciones,
            self.with_context(sat_revision_notif_desde_reparacion=True),
        ).write(vals)

        for record in self:
            estado = record.maquina_id.estado_ventas_id if record.maquina_id else record.estado_id
            if estados_anteriores.get(record.id) != 'en_revision' and estado == 'en_revision':
                record._sat_intentar_notificar_revision_iniciada('write reparación')

        return result

    def _sat_intentar_notificar_revision_iniciada(self, origen):
        """Ejecutar el evento sin impedir el guardado por un fallo del aviso."""
        self.ensure_one()
        _logger.info(
            "[SAT NOTIF REVISION_INICIADA] Ejecutando reparación=%s origen=%s",
            self.id, origen,
        )
        try:
            with self.env.cr.savepoint():
                logs = self._sat_notificar_revision_iniciada()
            _logger.info(
                "[SAT NOTIF REVISION_INICIADA] Reparación=%s logs=%s estados=%s",
                self.id, logs.ids, logs.mapped('state'),
            )
            return logs
        except Exception:
            _logger.exception(
                "[SAT NOTIF REVISION_INICIADA] Falló reparación=%s origen=%s",
                self.id, origen,
            )
            try:
                with self.env.cr.savepoint():
                    self.message_post(
                        body=_("No se pudo generar la notificación de revisión iniciada. "
                               "Consulte el log del servidor."),
                        subtype_xmlid='mail.mt_note',
                    )
            except Exception:
                _logger.exception(
                    "[SAT NOTIF REVISION_INICIADA] No se pudo registrar aviso en chatter"
                )
            return self.env['sat.notificacion.log'].sudo().browse()

    # ==========================================================
    # HELPERS GENERALES
    # ==========================================================

    def _sat_get_copia_comercial_phone_revision(self):
        ICP = self.env['ir.config_parameter'].sudo()

        phone = ICP.get_param(
            'sat.notificaciones_comerciales_copia_phone',
            '19373717674'
        )

        return phone or ''

    def _sat_get_asesora_user_revision(self):
        self.ensure_one()
        cliente = self._sat_get_cliente_revision()
        asesora = getattr(cliente, 'asesora_id', False) if cliente else False
        if not asesora:
            return False

        if asesora._name == 'res.users':
            return asesora.exists() or False

        # Según la configuración del cliente, asesora_id puede ser res.partner.
        if asesora._name == 'res.partner':
            partner = asesora
        else:
            partner = getattr(asesora, 'partner_id', False)

        if not partner:
            return False

        user = self.env['res.users'].sudo().search([
            ('partner_id', '=', partner.id),
        ], limit=1)
        if not user:
            _logger.warning(
                "[SAT NOTIF REVISION_INICIADA] Asesora contacto=%s sin usuario asociado",
                partner.id,
            )
        return user or False

    def _sat_get_asesora_phone_revision(self):
        self.ensure_one()
        asesora = self._sat_get_asesora_user_revision()
        if not asesora:
            return ''

        # Mantener la normalización existente si está disponible.
        phone = getattr(self, 'asesora_mobile_clean', False)
        if not phone and self.maquina_id:
            phone = getattr(self.maquina_id, 'asesora_mobile_clean', False)

        if not phone and asesora.partner_id:
            partner = asesora.partner_id
            # En algunas versiones mobile no existe. No acceder directamente.
            phone = getattr(partner, 'mobile', False) or getattr(partner, 'phone', False)

        return phone or ''

    def _sat_get_cliente_revision(self):
        self.ensure_one()

        if self.maquina_id and self.maquina_id.cliente_id:
            return self.maquina_id.cliente_id

        if self.cliente_id:
            return self.cliente_id

        return False

    def _sat_get_modelo_revision(self):
        self.ensure_one()

        if self.nombre_maquina:
            return self.nombre_maquina

        if self.maquina_id and self.maquina_id.name:
            return self.maquina_id.name.name

        return 'NA'

    def _sat_get_serie_revision(self):
        self.ensure_one()

        if self.serie_id:
            return self.serie_id

        if self.maquina_id and self.maquina_id.serie_id:
            return self.maquina_id.serie_id

        return 'NA'

    # ==========================================================
    # MENSAJE: REVISIÓN INICIADA
    # ==========================================================

    def _sat_build_msg_revision_iniciada(self):
        self.ensure_one()

        cliente = self._sat_get_cliente_revision()
        cliente_name = cliente.name if cliente else 'NA'
        asesora_user = self._sat_get_asesora_user_revision()
        asesora = asesora_user.name if asesora_user else 'NA'

        modelo = self._sat_get_modelo_revision()
        serie = self._sat_get_serie_revision()
        tecnico = self.responsable_id.name if self.responsable_id else 'NA'

        msg = f"""*Revisión iniciada*

*Cliente:* {cliente_name}
*Asesora:* {asesora}
*Modelo:* {modelo}
*Serie:* {serie}
*Técnico:* {tecnico}

El equipo ya fue tomado por taller y se encuentra en revisión.
"""

        return msg

    # ==========================================================
    # NOTIFICACIÓN: REVISIÓN INICIADA
    # ==========================================================

    def _sat_get_or_create_log_revision(self, Log, **vals):
        # Una revisión se notifica una sola vez por destinatario. Si ya existe
        # un log pendiente o con error, su reintento corresponde al cron.
        key = vals.get('unique_key')
        existing = Log.search([('unique_key', '=', key)], limit=1) if key else Log.browse()
        if existing:
            _logger.info(
                "[SAT NOTIF REVISION_INICIADA] Notificación existente=%s estado=%s; no reenviar",
                existing.id, existing.state,
            )
            return existing
        # La restricción UNIQUE del log protege también frente a concurrencia.
        return Log.create_notification(**vals)

    def _sat_notificar_revision_iniciada(self):
        """
        Crea logs de notificación cuando la reparación entra en revisión.

        Condición obligatoria para notificar a asesora y copia comercial:
        1. La reparación/máquina debe tener cliente.
        2. El cliente debe tener asesora.
        3. La asesora debe tener celular.

        Si falta cualquiera de esos datos, NO se notifica ni a asesora ni a copia comercial.
        """
        self.ensure_one()

        Log = self.env['sat.notificacion.log'].sudo()

        maquina = self.maquina_id if self.maquina_id else False
        cliente = self._sat_get_cliente_revision()

        asesora_user = self._sat_get_asesora_user_revision()
        asesora_phone = self._sat_get_asesora_phone_revision()
        copia_phone = self._sat_get_copia_comercial_phone_revision()

        created_logs = self.env['sat.notificacion.log'].sudo().browse()

        # ------------------------------------------------------
        # VALIDACIONES OBLIGATORIAS
        # ------------------------------------------------------
        if not cliente:
            _logger.info("[SAT NOTIF REVISION_INICIADA] Omitida reparación=%s: sin cliente", self.id)
            self.message_post(
                body=_(
                    "ℹ️ No se generó notificación de <b>Revisión iniciada</b> "
                    "porque la reparación no tiene cliente asignado."
                ),
                subtype_xmlid='mail.mt_note',
            )
            return created_logs

        if not asesora_user:
            _logger.info("[SAT NOTIF REVISION_INICIADA] Omitida reparación=%s: sin asesora vinculada a usuario", self.id)
            self.message_post(
                body=_(
                    "ℹ️ No se generó notificación de <b>Revisión iniciada</b> "
                    "porque el cliente no tiene asesora asignada."
                ),
                subtype_xmlid='mail.mt_note',
            )
            return created_logs

        if not asesora_phone:
            _logger.info("[SAT NOTIF REVISION_INICIADA] Omitida reparación=%s: sin teléfono de asesora", self.id)
            self.message_post(
                body=_(
                    "ℹ️ No se generó notificación de <b>Revisión iniciada</b> "
                    "porque la asesora no tiene celular configurado."
                ),
                subtype_xmlid='mail.mt_note',
            )
            return created_logs

        msg = self._sat_build_msg_revision_iniciada()

        # ------------------------------------------------------
        # 1) Asesora
        # ------------------------------------------------------
        unique_key = "revision_iniciada:reparacion:%s:asesora:%s" % (
            self.id,
            asesora_phone,
        )

        log = self._sat_get_or_create_log_revision(
            Log,
            event_type='revision_iniciada',
            phone=asesora_phone,
            message=msg,
            recipient_type='asesora',
            recipient_name=asesora_user.name,
            maquina=maquina,
            reparacion=self,
            cliente=cliente,
            asesora_user=asesora_user,
            respect_business_hours=True,
            force_send=False,
            unique_key=unique_key,
            source_record=self,
            send_immediately=True,
            note='Notificación generada cuando la reparación entró en revisión.',
        )

        if log:
            created_logs |= log

        # ------------------------------------------------------
        # 2) Copia comercial
        # Solo se crea si también existe cliente + asesora + celular.
        # ------------------------------------------------------
        if copia_phone and copia_phone != asesora_phone:
            unique_key = "revision_iniciada:reparacion:%s:copia:%s" % (
                self.id,
                copia_phone,
            )

            log = self._sat_get_or_create_log_revision(
                Log,
                event_type='copia_comercial',
                phone=copia_phone,
                message=msg,
                recipient_type='copia_comercial',
                recipient_name='Copia comercial',
                maquina=maquina,
                reparacion=self,
                cliente=cliente,
                asesora_user=asesora_user,
                respect_business_hours=True,
                force_send=False,
                unique_key=unique_key,
                source_record=self,
                send_immediately=True,
                note='Copia comercial de revisión iniciada.',
            )

            if log:
                created_logs |= log

        # ------------------------------------------------------
        # Chatter resumen
        # ------------------------------------------------------
        try:
            body = _(
                "📲 <b>Notificaciones de revisión iniciada registradas</b><br/>"
                "<b>Reparación:</b> %(rep)s<br/>"
                "<b>Cliente:</b> %(cliente)s<br/>"
                "<b>Modelo:</b> %(modelo)s<br/>"
                "<b>Serie:</b> %(serie)s<br/>"
                "<b>Técnico:</b> %(tecnico)s<br/>"
                "<b>Asesora:</b> %(asesora_name)s<br/>"
                "<b>Celular asesora:</b> %(asesora_phone)s<br/>"
                "<b>Copia comercial:</b> %(copia)s<br/>"
                "<b>Registros asociados:</b> %(count)s"
            ) % {
                'rep': self.name or '',
                'cliente': cliente.name if cliente else '',
                'modelo': self._sat_get_modelo_revision(),
                'serie': self._sat_get_serie_revision(),
                'tecnico': self.responsable_id.name if self.responsable_id else '',
                'asesora_name': asesora_user.name if asesora_user else '',
                'asesora_phone': asesora_phone or '',
                'copia': copia_phone or 'Sin número',
                'count': len(created_logs),
            }

            with self.env.cr.savepoint():
                self.message_post(body=body, subtype_xmlid='mail.mt_note')

        except Exception as e:
            _logger.warning(
                "[SAT NOTIF REVISION_INICIADA] No se pudo publicar chatter reparación ID %s: %s",
                self.id,
                e,
            )

        return created_logs

    # ==========================================================
    # MENSAJE: FINALIZACIÓN
    # ==========================================================

    def _sat_build_msg_finalizacion(self):
        self.ensure_one()

        cliente = self._sat_get_cliente_revision()
        cliente_name = cliente.name if cliente else 'NA'

        asesora_user = self._sat_get_asesora_user_revision()
        asesora = asesora_user.name if asesora_user else 'NA'

        modelo = self._sat_get_modelo_revision()
        serie = self._sat_get_serie_revision()
        tecnico = self.responsable_id.name if self.responsable_id else 'NA'

        pdf_url = ''
        gallery_url = ''

        try:
            if hasattr(self, 'generate_pdf_report_url'):
                pdf_url = self.generate_pdf_report_url() or ''
        except Exception as e:
            _logger.warning(
                "[SAT NOTIF FINALIZACION] No se pudo generar URL PDF reparación ID %s: %s",
                self.id,
                e,
            )

        try:
            if hasattr(self, '_get_gallery_url'):
                gallery_url = self._get_gallery_url() or ''
        except Exception as e:
            _logger.warning(
                "[SAT NOTIF FINALIZACION] No se pudo generar URL galería reparación ID %s: %s",
                self.id,
                e,
            )

        extra_urls = ""

        if pdf_url:
            extra_urls += "\n*Reporte PDF:*\n%s\n" % pdf_url

        if gallery_url:
            extra_urls += "\n*Galería de fotos:*\n%s\n" % gallery_url

        msg = f"""*Reparación finalizada*

    *Cliente:* {cliente_name}
    *Asesora:* {asesora}
    *Modelo:* {modelo}
    *Serie:* {serie}
    *Técnico:* {tecnico}

    El equipo fue finalizado por taller.
    {extra_urls}"""

        return msg

    # ==========================================================
    # NOTIFICACIÓN: FINALIZACIÓN
    # ==========================================================

    def _sat_notificar_finalizacion_reparacion(self):
        """
        Crea logs de finalización de reparación.

        Condición obligatoria para notificar a asesora y copia comercial:
        1. La reparación/máquina debe tener cliente.
        2. El cliente debe tener asesora.
        3. La asesora debe tener celular.

        Si falta cualquiera de esos datos, NO se notifica ni a asesora ni a copia comercial.
        """
        self.ensure_one()

        Log = self.env['sat.notificacion.log'].sudo()

        maquina = self.maquina_id if self.maquina_id else False
        cliente = self._sat_get_cliente_revision()

        asesora_user = self._sat_get_asesora_user_revision()
        asesora_phone = self._sat_get_asesora_phone_revision()
        copia_phone = self._sat_get_copia_comercial_phone_revision()

        created_logs = self.env['sat.notificacion.log'].sudo().browse()

        # ------------------------------------------------------
        # VALIDACIONES OBLIGATORIAS
        # ------------------------------------------------------
        if not cliente:
            self.message_post(
                body=_(
                    "ℹ️ No se generó notificación de <b>Finalización</b> "
                    "porque la reparación no tiene cliente asignado."
                ),
                subtype_xmlid='mail.mt_note',
            )
            return created_logs

        if not asesora_user:
            self.message_post(
                body=_(
                    "ℹ️ No se generó notificación de <b>Finalización</b> "
                    "porque el cliente no tiene asesora asignada."
                ),
                subtype_xmlid='mail.mt_note',
            )
            return created_logs

        if not asesora_phone:
            self.message_post(
                body=_(
                    "ℹ️ No se generó notificación de <b>Finalización</b> "
                    "porque la asesora no tiene celular configurado."
                ),
                subtype_xmlid='mail.mt_note',
            )
            return created_logs

        msg = self._sat_build_msg_finalizacion()

        # ------------------------------------------------------
        # 1) Asesora
        # ------------------------------------------------------
        unique_key = "finalizacion:reparacion:%s:asesora:%s" % (
            self.id,
            asesora_phone,
        )

        log = Log.create_notification(
            event_type='finalizacion',
            phone=asesora_phone,
            message=msg,
            recipient_type='asesora',
            recipient_name=asesora_user.name,
            maquina=maquina,
            reparacion=self,
            cliente=cliente,
            asesora_user=asesora_user,
            respect_business_hours=True,
            force_send=False,
            unique_key=unique_key,
            source_record=self,
            send_immediately=True,
            note='Notificación generada al finalizar reparación.',
        )

        if log:
            created_logs |= log

        # ------------------------------------------------------
        # 2) Copia comercial
        # Solo se crea si también existe cliente + asesora + celular.
        # ------------------------------------------------------
        if copia_phone and copia_phone != asesora_phone:
            unique_key = "finalizacion:reparacion:%s:copia:%s" % (
                self.id,
                copia_phone,
            )

            log = Log.create_notification(
                event_type='copia_comercial',
                phone=copia_phone,
                message=msg,
                recipient_type='copia_comercial',
                recipient_name='Copia comercial',
                maquina=maquina,
                reparacion=self,
                cliente=cliente,
                asesora_user=asesora_user,
                respect_business_hours=True,
                force_send=False,
                unique_key=unique_key,
                source_record=self,
                send_immediately=True,
                note='Copia comercial de finalización de reparación.',
            )

            if log:
                created_logs |= log

        # ------------------------------------------------------
        # Chatter resumen
        # ------------------------------------------------------
        try:
            body = _(
                "📲 <b>Notificaciones de finalización generadas</b><br/>"
                "<b>Reparación:</b> %(rep)s<br/>"
                "<b>Cliente:</b> %(cliente)s<br/>"
                "<b>Modelo:</b> %(modelo)s<br/>"
                "<b>Serie:</b> %(serie)s<br/>"
                "<b>Técnico:</b> %(tecnico)s<br/>"
                "<b>Asesora:</b> %(asesora_name)s<br/>"
                "<b>Celular asesora:</b> %(asesora_phone)s<br/>"
                "<b>Copia comercial:</b> %(copia)s<br/>"
                "<b>Registros creados:</b> %(count)s"
            ) % {
                'rep': self.name or '',
                'cliente': cliente.name if cliente else '',
                'modelo': self._sat_get_modelo_revision(),
                'serie': self._sat_get_serie_revision(),
                'tecnico': self.responsable_id.name if self.responsable_id else '',
                'asesora_name': asesora_user.name if asesora_user else '',
                'asesora_phone': asesora_phone or '',
                'copia': copia_phone or 'Sin número',
                'count': len(created_logs),
            }

            self.message_post(body=body, subtype_xmlid='mail.mt_note')

        except Exception as e:
            _logger.warning(
                "[SAT NOTIF FINALIZACION] No se pudo publicar chatter reparación ID %s: %s",
                self.id,
                e,
            )

        return created_logs
    # ==========================================================
    # OVERRIDE DEL MÉTODO EXISTENTE
    # ==========================================================

    def enviar_mensaje_finalizacion_asesora(self):
        """
        Reemplaza el envío directo anterior.

        Antes:
            enviaba WhatsApp directo a la asesora.

        Ahora:
            crea registros en sat.notificacion.log para que:
            - se registre todo,
            - se respete horario laboral,
            - se pueda reintentar,
            - se envíe copia comercial,
            - quede historial en máquina/reparación.
        """
        logs = self.env['sat.notificacion.log'].sudo().browse()

        for record in self:
            try:
                new_logs = record._sat_notificar_finalizacion_reparacion()
                if new_logs:
                    logs |= new_logs
            except Exception as e:
                _logger.exception(
                    "[SAT NOTIF FINALIZACION] Error notificando finalización reparación ID %s: %s",
                    record.id,
                    e,
                )

                try:
                    record.message_post(
                        body=_(
                            "⚠️ Error generando notificación de finalización:<br/>%s"
                        ) % str(e),
                        subtype_xmlid='mail.mt_note',
                    )
                except Exception:
                    pass

        return logs