# -*- coding: utf-8 -*-

import logging

from odoo import api, models


_logger = logging.getLogger(__name__)


class RepairPushNotification(models.Model):
    _inherit = "reparaciones.reparaciones"

    # ============================================================
    # CUERPO DE LA NOTIFICACIÓN
    # ============================================================

    def _push_repair_body(self):
        self.ensure_one()

        parts = []

        if self.name:
            parts.append(self.name)

        if self.nombre_maquina:
            parts.append(self.nombre_maquina)

        if self.serie_id:
            parts.append(f"Serie {self.serie_id}")

        if self.cliente_id:
            parts.append(self.cliente_id.name)

        return " • ".join(parts)

    # ============================================================
    # ENVIAR PUSH SOLO DESPUÉS DE CONFIRMAR LA TRANSACCIÓN
    # ============================================================

    def _send_repair_push(self, user, title, action):
        self.ensure_one()

        if not user:
            return False

        registry = self.env.registry
        uid = self.env.uid
        contexto = dict(self.env.context)
        repair_id = self.id
        user_id = user.id
        machine_id = self.maquina_id.id

        def send_confirmed():
            try:
                with registry.cursor() as cr:
                    env = api.Environment(cr, uid, contexto)
                    repair = env["reparaciones.reparaciones"].sudo().browse(repair_id).exists()
                    # Nunca notificar un registro revertido, reasignado o cerrado.
                    if (
                        not repair
                        or repair.responsable_id.id != user_id
                        or repair.maquina_id.id != machine_id
                        or repair.estado_id in ("finalizado", "entregada")
                    ):
                        _logger.info(
                            "Push reparación omitido | reparación=%s | usuario=%s | asignación no vigente",
                            repair_id, user_id,
                        )
                        return

                    result = env["app.push.service"].sudo().send_to_user(
                        user=repair.responsable_id,
                        title=title,
                        body=repair._push_repair_body(),
                        data={
                            "type": "repair",
                            "action": action,
                            "model": "reparaciones.reparaciones",
                            "record_id": repair_id,
                            "repair_id": repair_id,
                        },
                    )

                    _logger.info(
                        "Push reparación %s | reparación=%s | usuario=%s | sent=%s | failed=%s",
                        action, repair_id, user_id,
                        result.get("sent", 0), result.get("failed", 0),
                    )

            except Exception:
                _logger.exception(
                    "Error enviando push confirmado de reparación | reparación=%s | usuario=%s",
                    repair_id, user_id,
                )

        self.env.cr.postcommit.add(send_confirmed)
        return True

    # ============================================================
    # CREACIÓN
    # ============================================================

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)

        for record in records:
            if not record.responsable_id:
                continue

            record._send_repair_push(
                user=record.responsable_id,
                title="Nueva reparación asignada",
                action="assigned",
            )

        return records

    # ============================================================
    # CAMBIO DE RESPONSABLE
    # ============================================================

    def write(self, vals):
        if "responsable_id" not in vals:
            return super().write(vals)

        previous_users = {}

        for record in self:
            previous_users[record.id] = (
                record.responsable_id.id
                if record.responsable_id
                else False
            )

        result = super().write(vals)

        for record in self:
            old_user_id = previous_users.get(record.id)
            new_user_id = (
                record.responsable_id.id
                if record.responsable_id
                else False
            )

            if old_user_id == new_user_id:
                continue

            if not record.responsable_id:
                continue

            if old_user_id:
                title = "Reparación reasignada"
                action = "reassigned"
            else:
                title = "Nueva reparación asignada"
                action = "assigned"

            record._send_repair_push(
                user=record.responsable_id,
                title=title,
                action=action,
            )

        return result
