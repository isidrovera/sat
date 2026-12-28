# -*- coding: utf-8 -*-

import base64
import logging
from datetime import datetime, time, timedelta

import pytz

from odoo import fields, http
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.http import request

from .base import AppBaseController


_logger = logging.getLogger(__name__)


class AppRepairController(AppBaseController):

    REPAIR_MODEL = "reparaciones.reparaciones"
    COMPONENT_EVAL_MODEL = "reparacion.componente.evaluacion"
    ACCESSORY_EVAL_MODEL = "reparacion.accesorio.evaluacion"
    INTERVENTION_MODEL = "reparacion.intervencion"
    INTERVENTION_DETAIL_MODEL = "reparacion.intervencion.detalle"
    PHOTO_MODEL = "reparaciones.foto"
    TECH_PART_REQUEST_MODEL = "solicitud.parte.tecnico"
    TECH_PART_REQUEST_LINE_MODEL = "solicitud.parte.tecnico.linea"
    GENERAL_PART_REQUEST_MODEL = "copier.parts.request"

    FINAL_STATES = {"finalizado", "entregada"}

    # ============================================================
    # OPTIONS
    # ============================================================

    @http.route(
        [
            "/api/app/repairs",
            "/api/app/repairs/summary",
            "/api/app/repairs/<int:repair_id>",
            "/api/app/repairs/<int:repair_id>/state",
            "/api/app/repairs/<int:repair_id>/finalize",
            "/api/app/repairs/<int:repair_id>/andes-verification/options",
            "/api/app/repairs/<int:repair_id>/andes-verification",
            "/api/app/repairs/<int:repair_id>/checklist",
            "/api/app/repairs/<int:repair_id>/components/<int:evaluation_id>",
            "/api/app/repairs/<int:repair_id>/accessories/<int:evaluation_id>",
            "/api/app/repairs/<int:repair_id>/components/<int:evaluation_id>/subparts",
            "/api/app/repairs/<int:repair_id>/accessories/<int:evaluation_id>/subparts",
            "/api/app/repairs/<int:repair_id>/interventions",
            "/api/app/repairs/<int:repair_id>/interventions/<int:intervention_id>",
            "/api/app/repairs/<int:repair_id>/photos",
            "/api/app/repairs/<int:repair_id>/photos/<int:photo_id>",
            "/api/app/repairs/<int:repair_id>/photos/<int:photo_id>/content",
            "/api/app/repairs/<int:repair_id>/part-requests/technician",
            "/api/app/repairs/<int:repair_id>/part-requests/general",
            "/api/app/repairs/<int:repair_id>/generate-report",
            "/api/app/repairs/<int:repair_id>/report-pdf",
            "/api/app/repairs/<int:repair_id>/qr-report",
        ],
        type="http",
        auth="none",
        methods=["OPTIONS"],
        csrf=False,
        save_session=False,
    )
    def repair_options(
        self,
        repair_id=None,
        evaluation_id=None,
        intervention_id=None,
        photo_id=None,
        **kwargs,
    ):
        return self._options_response()

    # ============================================================
    # GENERIC HELPERS
    # ============================================================

    def _repair_model_exists(self, model_name):
        return model_name in request.env.registry

    def _repair_safe_value(self, record, field_name, default=False):
        if record and field_name in record._fields:
            return record[field_name]
        return default

    def _repair_safe_text(self, value):
        if value in (None, False):
            return ""
        return str(value)

    def _repair_selection_label_safe(self, record, field_name):
        if (
            not record
            or field_name not in record._fields
        ):
            return ""

        value = record[field_name]

        if value in (None, False, ""):
            return ""

        field = record._fields[field_name]

        try:
            selection = field.selection

            if callable(selection):
                selection = selection(record)

            return dict(selection or []).get(
                value,
                str(value),
            )
        except Exception:
            try:
                selection = field._description_selection(
                    record.env
                )

                return dict(selection or []).get(
                    value,
                    str(value),
                )
            except Exception:
                return str(value)

    def _repair_many2one_or_false(self, record, field_name):
        if (
            field_name not in record._fields
            or not record[field_name]
        ):
            return False
        return self._many2one(record[field_name])

    def _repair_record_code(self, record):
        if not record:
            return ""

        for field_name in ("code", "codigo", "default_code"):
            if (
                field_name in record._fields
                and record[field_name]
            ):
                return str(record[field_name])

        return ""

    def _repair_selection_options(self, record, field_name):
        if field_name not in record._fields:
            return []

        selection = record._fields[field_name].selection
        if callable(selection):
            selection = selection(record)

        return [
            {"value": value, "label": label}
            for value, label in (selection or [])
        ]

    def _repair_many2one_options(self, record, field_name):
        if field_name not in record._fields:
            return []

        field = record._fields[field_name]
        if field.type != "many2one":
            return []

        model_name = field.comodel_name
        if not model_name or not self._repair_model_exists(model_name):
            return []

        Model = request.env[model_name]
        domain = []

        if "active" in Model._fields:
            domain.append(("active", "=", True))

        records = Model.search(domain, order="id asc")

        result = []
        for item in records:
            code = self._repair_record_code(item)
            result.append(
                {
                    "id": item.id,
                    "name": item.display_name,
                    "code": code,
                    "requires_change": code == "requiere_cambio",
                }
            )

        return result

    # ============================================================
    # DATE HELPERS
    # Reparaciones no tiene agenda propia.
    # Hoy/mes actual/mes pasado se calculan por create_date.
    # Finalizados se calculan por fecha_finalizacion.
    # ============================================================

    def _repair_timezone(self, user):
        try:
            return pytz.timezone(
                user.tz or "America/Lima"
            )
        except Exception:
            return pytz.timezone("America/Lima")

    def _repair_local_range_to_utc(
        self,
        timezone,
        start_date,
        end_date,
    ):
        start_local = timezone.localize(
            datetime.combine(start_date, time.min)
        )
        end_local = timezone.localize(
            datetime.combine(end_date, time.max)
        )

        start_utc = (
            start_local.astimezone(pytz.UTC)
            .replace(tzinfo=None)
        )
        end_utc = (
            end_local.astimezone(pytz.UTC)
            .replace(tzinfo=None)
        )

        return (
            fields.Datetime.to_string(start_utc),
            fields.Datetime.to_string(end_utc),
        )

    def _repair_today_range(self, user):
        timezone = self._repair_timezone(user)
        today = datetime.now(timezone).date()
        return self._repair_local_range_to_utc(
            timezone,
            today,
            today,
        )

    def _repair_month_ranges(self, user):
        timezone = self._repair_timezone(user)
        today = datetime.now(timezone).date()

        current_start = today.replace(day=1)

        if current_start.month == 12:
            next_start = current_start.replace(
                year=current_start.year + 1,
                month=1,
            )
        else:
            next_start = current_start.replace(
                month=current_start.month + 1,
            )

        current_end = next_start - timedelta(days=1)
        previous_end = current_start - timedelta(days=1)
        previous_start = previous_end.replace(day=1)

        return {
            "current": self._repair_local_range_to_utc(
                timezone,
                current_start,
                current_end,
            ),
            "previous": self._repair_local_range_to_utc(
                timezone,
                previous_start,
                previous_end,
            ),
        }

    # ============================================================
    # SECURITY
    # ============================================================

    def _repair_get_repair(self, repair_id, user):
        return request.env[self.REPAIR_MODEL].search(
            [
                ("id", "=", repair_id),
                ("responsable_id", "=", user.id),
            ],
            limit=1,
        )

    def _repair_or_error(self, repair_id, user):
        repair = self._repair_get_repair(repair_id, user)

        if repair:
            return repair, None

        return None, self._json_response(
            {
                "success": False,
                "code": "REPAIR_NOT_FOUND",
                "message": (
                    "La reparación no existe o "
                    "no está asignada al usuario."
                ),
            },
            status=404,
        )

    def _repair_is_finalized(self, repair):
        return repair.estado_id in self.FINAL_STATES

    # ============================================================
    # SUBPARTS
    # ============================================================

    def _repair_serialize_subpart(self, subpart):
        result = {
            "id": subpart.id,
            "name": subpart.display_name,
        }

        for field_name in (
            "default_code",
            "codigo",
            "code",
        ):
            if field_name in subpart._fields:
                result["code"] = (
                    subpart[field_name] or ""
                )
                break

        return result

    def _repair_available_component_subparts(
        self,
        evaluation,
    ):
        """
        Subpartes disponibles para una evaluación de componente
        de Reparaciones.

        Este helper NO se utiliza en Servicios.
        """
        if (
            "subpartes_ids" not in evaluation._fields
            or not evaluation.componente_tipo_id
        ):
            if "subpartes_ids" in evaluation._fields:
                model_name = (
                    evaluation._fields[
                        "subpartes_ids"
                    ].comodel_name
                )
                return request.env[
                    model_name
                ].browse([])

            return []

        model_name = (
            evaluation._fields[
                "subpartes_ids"
            ].comodel_name
        )

        Model = request.env[
            model_name
        ]

        domain = []

        if "tipo_id" in Model._fields:
            domain.append(
                (
                    "tipo_id",
                    "=",
                    evaluation.componente_tipo_id.id,
                )
            )

        if (
            "color_id" in Model._fields
            and "color_id" in evaluation._fields
            and evaluation.color_id
        ):
            domain.append(
                (
                    "color_id",
                    "in",
                    [
                        False,
                        evaluation.color_id.id,
                    ],
                )
            )

        if "active" in Model._fields:
            domain.append(
                ("active", "=", True)
            )

        return Model.search(
            domain,
            order="id asc",
        )


    def _repair_available_accessory_subparts(
        self,
        evaluation,
    ):
        """
        Subpartes disponibles para una evaluación de accesorio
        de Reparaciones.

        Este helper NO se utiliza en Servicios.
        """
        if "subparte_ids" not in evaluation._fields:
            return []

        model_name = (
            evaluation._fields[
                "subparte_ids"
            ].comodel_name
        )

        Model = request.env[
            model_name
        ]

        domain = []

        if (
            "tipo_id" in Model._fields
            and "tipo_id" in evaluation._fields
            and evaluation.tipo_id
        ):
            domain.append(
                (
                    "tipo_id",
                    "=",
                    evaluation.tipo_id.id,
                )
            )

        if "active" in Model._fields:
            domain.append(
                ("active", "=", True)
            )

        return Model.search(
            domain,
            order="id asc",
        )

    # ============================================================
    # CHECKLIST SERIALIZERS
    # ============================================================

    def _repair_serialize_component(
        self,
        item,
        include_options=False,
    ):
        """
        Serializa exclusivamente reparacion.componente.evaluacion.
        """
        state_code = (
            self._repair_record_code(
                item.estado_id
            )
            if item.estado_id
            else ""
        )

        selected = [
            self._repair_serialize_subpart(
                subpart
            )
            for subpart in item.subpartes_ids
        ]

        result = {
            "id": item.id,
            "component": (
                self._repair_many2one_or_false(
                    item,
                    "componente_tipo_id",
                )
            ),
            "color": (
                self._repair_many2one_or_false(
                    item,
                    "color_id",
                )
            ),
            "state": (
                self._repair_many2one_or_false(
                    item,
                    "estado_id",
                )
            ),
            "state_code": state_code,
            "requires_change": (
                state_code == "requiere_cambio"
            ),
            "observations": (
                item.observaciones or ""
            ),
            "selected_subparts": selected,
        }

        if include_options:
            result["state_options"] = (
                self._repair_many2one_options(
                    item,
                    "estado_id",
                )
            )

            result["available_subparts"] = [
                self._repair_serialize_subpart(
                    subpart
                )
                for subpart
                in self._repair_available_component_subparts(
                    item
                )
            ]

        return result


    def _repair_serialize_accessory(
        self,
        item,
        include_options=False,
    ):
        """
        Serializa exclusivamente reparacion.accesorio.evaluacion.
        """
        state_code = (
            self._repair_record_code(
                item.estado_id
            )
            if item.estado_id
            else ""
        )

        selected = [
            self._repair_serialize_subpart(
                subpart
            )
            for subpart in item.subparte_ids
        ]

        result = {
            "id": item.id,
            "accessory": (
                self._repair_many2one_or_false(
                    item,
                    "tipo_id",
                )
            ),
            "state": (
                self._repair_many2one_or_false(
                    item,
                    "estado_id",
                )
            ),
            "state_code": state_code,
            "requires_change": (
                state_code == "requiere_cambio"
            ),
            "observations": (
                item.observaciones or ""
            ),
            "selected_subparts": selected,
        }

        if include_options:
            result["state_options"] = (
                self._repair_many2one_options(
                    item,
                    "estado_id",
                )
            )

            result["available_subparts"] = [
                self._repair_serialize_subpart(
                    subpart
                )
                for subpart
                in self._repair_available_accessory_subparts(
                    item
                )
            ]

        return result

    # ============================================================
    # PHOTOS
    # Originales únicamente. Sin GPS, sin watermark.
    # ============================================================

    def _repair_serialize_photo(self, photo):
        return {
            "id": photo.id,
            "name": photo.nombre_foto or "",
            "sequence": photo.sequence or 0,
            "state": photo.state or "",
            "size": photo.size or 0,
            "mimetype": photo.mimetype or "",
            "file_id": photo.file_id or "",
            "url": photo.url_foto or "",
            "public_link": photo.public_link or "",
            "thumb_url": photo.thumb_url or "",
            "created_at": (
                fields.Datetime.to_string(
                    photo.create_date
                )
                if photo.create_date
                else False
            ),
        }

    # ============================================================
    # INTERVENTIONS
    # ============================================================

    def _repair_serialize_intervention_detail(self, detail):
        return {
            "id": detail.id,
            "subpart": self._repair_many2one_or_false(
                detail,
                "subparte_id",
            ),
            "action": detail.accion_sub or "",
            "code": detail.codigo or "",
            "quantity": detail.cantidad or 0.0,
            "note": detail.nota or "",
        }

    def _repair_serialize_intervention(self, item):
        return {
            "id": item.id,
            "component": item.componente or "",
            "component_code": (
                item.componente_code or ""
            ),
            "component_name": (
                item.componente_display or ""
            ),
            "action": item.accion or "",
            "observation": item.observacion or "",
            "is_replacement": bool(item.es_cambio),
            "details": [
                self._repair_serialize_intervention_detail(
                    detail
                )
                for detail in item.detalle_ids
            ],
        }

    # ============================================================
    # MOBILE ACTION HELPERS
    # ============================================================

    def _repair_sync_component_intervention(
        self,
        repair,
        evaluation,
        previous_subpart_ids=None,
    ):
        """
        Mantiene sincronizadas las subpartes seleccionadas
        del checklist con reparacion.intervencion.

        Es la misma relación que luego usa action_generar_informe().
        """
        get_code = getattr(
            repair,
            "_get_componente_code_from_evaluacion",
            None,
        )

        if not callable(get_code):
            return False

        component_code = get_code(
            evaluation
        )

        if not component_code:
            return False

        state_code = (
            self._repair_record_code(
                evaluation.estado_id
            )
            if evaluation.estado_id
            else ""
        )

        Intervention = request.env[
            self.INTERVENTION_MODEL
        ]

        intervention = Intervention.search(
            [
                (
                    "reparacion_id",
                    "=",
                    repair.id,
                ),
                (
                    "componente_code",
                    "=",
                    component_code,
                ),
            ],
            limit=1,
        )

        selected_subparts = (
            evaluation.subpartes_ids
            if (
                state_code == "requiere_cambio"
                and "subpartes_ids"
                in evaluation._fields
            )
            else request.env[
                "componente.subparte"
            ].browse([])
        )

        # Eliminar únicamente subpartes retiradas de la selección anterior;
        # conservar detalles de otros trabajos y datos de las seleccionadas.
        removed_ids = set(previous_subpart_ids or []) - set(selected_subparts.ids)
        if intervention and removed_ids:
            intervention.detalle_ids.filtered(
                lambda detail: detail.subparte_id.id in removed_ids
            ).unlink()

        if not selected_subparts:
            return intervention

        ensure_method = getattr(
            repair,
            "_ensure_intervencion_for_component",
            None,
        )

        if callable(ensure_method):
            intervention = ensure_method(
                component_code
            )

        if not intervention:
            intervention = Intervention.create(
                {
                    "reparacion_id": repair.id,
                    "componente": "otro",
                    "componente_code": (
                        component_code
                    ),
                    "accion": "cambiado",
                    "observacion": (
                        "Creado automáticamente "
                        "desde la app al marcar "
                        '"Requiere cambio".'
                    ),
                }
            )

        Detail = request.env[
            self.INTERVENTION_DETAIL_MODEL
        ]

        existing_ids = set(intervention.detalle_ids.mapped("subparte_id").ids)
        for subpart in selected_subparts:
            if subpart.id in existing_ids:
                continue
            code = ""

            for field_name in (
                "default_code",
                "codigo",
                "code",
            ):
                if (
                    field_name in subpart._fields
                    and subpart[field_name]
                ):
                    code = str(
                        subpart[field_name]
                    )
                    break

            Detail.create(
                {
                    "line_id": intervention.id,
                    "subparte_id": subpart.id,
                    "accion_sub": "cambiado",
                    "codigo": code,
                    "cantidad": 1.0,
                    "nota": "",
                }
            )

        return intervention


    def _repair_binary_report_base64(
        self,
        xml_id,
        repair,
    ):
        report = request.env.ref(
            xml_id,
            raise_if_not_found=False,
        )

        if not report:
            raise UserError(
                "No se encontró el reporte configurado."
            )

        report_name = (
            report.report_name
            if "report_name" in report._fields
            else False
        )

        if not report_name:
            raise UserError(
                "El reporte no tiene report_name configurado."
            )

        pdf_content, _ = request.env[
            "ir.actions.report"
        ]._render_qweb_pdf(
            report_name,
            res_ids=[repair.id],
        )

        return {
            "filename": (
                f"{repair.name or 'reparacion'}.pdf"
            ),
            "content_base64": (
                base64.b64encode(
                    pdf_content
                ).decode("ascii")
            ),
            "mimetype": "application/pdf",
        }


    def _repair_part_request_summary(
        self,
        repair,
    ):
        tech_count = 0
        general_count = 0

        if (
            "solicitudes_parte_tecnico_ids"
            in repair._fields
        ):
            tech_count = len(
                repair.solicitudes_parte_tecnico_ids
            )

        if "parts_request_ids" in repair._fields:
            general_count = len(
                repair.parts_request_ids
            )

        return {
            "technician": tech_count,
            "general": general_count,
            "total": tech_count + general_count,
        }


    # ============================================================
    # REPAIR SERIALIZER
    # ============================================================

    def _repair_serialize_repair(
        self,
        repair,
        detail=False,
    ):
        result = {
            "id": repair.id,
            "reference": repair.name or "",
            "state": repair.estado_id or "",
            "state_label": self._repair_selection_label_safe(
                repair,
                "estado_id",
            ),
            "finalized": self._repair_is_finalized(repair),
            "responsible": self._repair_many2one_or_false(
                repair,
                "responsable_id",
            ),
            "machine": self._repair_many2one_or_false(
                repair,
                "maquina_id",
            ),
            "serial": repair.serie_id or "",
            "client": self._repair_many2one_or_false(
                repair,
                "cliente_id",
            ),
            "priority": (
                repair.prioridad
                if "prioridad" in repair._fields
                else ""
            ) or "",
            "revision_type": (
                repair.tipo_revision
                if "tipo_revision" in repair._fields
                else ""
            ) or "",
            "location": (
                repair.ubicacion_id
                if "ubicacion_id" in repair._fields
                else ""
            ) or "",
            "meter_initial": (
                repair.contometro_inicial or ""
            ),
            "meter_current": (
                repair.contometrok_id or ""
            ),
            "created_at": (
                fields.Datetime.to_string(
                    repair.create_date
                )
                if repair.create_date
                else False
            ),
            "finish_date": (
                fields.Datetime.to_string(
                    repair.fecha_finalizacion
                )
                if (
                    "fecha_finalizacion"
                    in repair._fields
                    and repair.fecha_finalizacion
                )
                else False
            ),
            "photos_count": (
                len(repair.fotos_ids)
                if "fotos_ids" in repair._fields
                else 0
            ),
            "minimum_photos": 10,
        }

        if not detail:
            return result

        report_generated = bool(
            repair.informe_generado
            and not repair._rep__html_is_empty(repair.informe)
        )
        report_outdated = bool(repair.informe_desactualizado)

        components = [
            self._repair_serialize_component(
                item,
                include_options=True,
            )
            for item in repair.componente_eval_ids
        ]

        accessories = [
            self._repair_serialize_accessory(
                item,
                include_options=True,
            )
            for item in repair.accesorio_eval_ids
        ]

        photos = [
            self._repair_serialize_photo(photo)
            for photo in repair.fotos_ids.sorted(
                key=lambda photo: (
                    photo.sequence,
                    photo.id,
                )
            )
        ]

        interventions = []
        if self._repair_model_exists(
            self.INTERVENTION_MODEL
        ):
            interventions = [
                self._repair_serialize_intervention(item)
                for item
                in request.env[
                    self.INTERVENTION_MODEL
                ].search(
                    [
                        (
                            "reparacion_id",
                            "=",
                            repair.id,
                        )
                    ],
                    order="id desc",
                )
            ]

        result.update(
            {
                # ------------------------------------------------
                # CAMPOS HTML
                # ------------------------------------------------
                # Odoo guarda ambos valores como fields.Html.
                #
                # Se mantienen SIN convertir a texto plano para que
                # Flutter pueda renderizar correctamente párrafos,
                # listas, negritas, saltos de línea, etc.
                #
                # "report" se conserva por compatibilidad con la app
                # actual. Los nombres *_html son los campos explícitos
                # que usaremos en la nueva interfaz.
                "provider_failure_html": (
                    repair.falla_proveedor
                    if (
                        "falla_proveedor"
                        in repair._fields
                        and repair.falla_proveedor
                    )
                    else ""
                ),
                "report_html": (
                    repair.informe
                    if (
                        "informe"
                        in repair._fields
                        and repair.informe
                    )
                    else ""
                ),
                "report": (
                    repair.informe
                    if (
                        "informe"
                        in repair._fields
                        and repair.informe
                    )
                    else ""
                ),
                "technician_observations_html": repair.observaciones_tecnico or "",
                "report_generated": report_generated,
                "report_generated_by_ai": bool(
                    report_generated and repair.informe_generado_por_ia
                ),
                "report_outdated": report_outdated,
                "report_edited": bool(repair.informe_editado),
                "report_status": (
                    "outdated" if report_generated and report_outdated
                    else "generated" if report_generated
                    else "pending"
                ),
                "provider_problem_photo_available": bool(
                    "foto_problema" in repair._fields
                    and repair.foto_problema
                ),
                "quality": (
                    repair.calidad_id
                    if "calidad_id"
                    in repair._fields
                    else ""
                ) or "",
                "quality_label": (
                    self._repair_selection_label_safe(
                        repair,
                        "calidad_id",
                    )
                    if "calidad_id"
                    in repair._fields
                    else ""
                ),
                "quality_options": (
                    self._repair_selection_options(
                        repair,
                        "calidad_id",
                    )
                    if "calidad_id"
                    in repair._fields
                    else []
                ),
                "state_options": (
                    self._repair_selection_options(
                        repair,
                        "estado_id",
                    )
                ),
                "components": components,
                "accessories": accessories,
                "interventions": interventions,
                "photos": photos,
                "parts_requests_count": (
                    len(repair.parts_request_ids)
                    if "parts_request_ids"
                    in repair._fields
                    else 0
                ),
                "part_requests": (
                    self._repair_part_request_summary(
                        repair
                    )
                ),
                "andes_verification": {
                    "verified": bool(
                        "autenticacion_correcta"
                        in repair._fields
                        and repair.autenticacion_correcta
                    ),
                    "required": (
                        not self._repair_is_finalized(repair)
                        and not bool(
                            "autenticacion_correcta"
                            in repair._fields
                            and repair.autenticacion_correcta
                        )
                    ),
                },
                "actions": {
                    "can_request_parts": (
                        not self._repair_is_finalized(
                            repair
                        )
                    ),
                    "can_generate_report": (
                        not self._repair_is_finalized(
                            repair
                        )
                    ),
                    "can_edit_report": (
                        not self._repair_is_finalized(repair)
                        and (
                            (report_generated and not report_outdated)
                            or (not repair.informe_generado
                                and not repair.informe_original
                                and not repair.informe_generado_por_ia
                                and not repair._rep__is_autogen_informe())
                        )
                    ),
                    "can_edit_technician_observations": (
                        not self._repair_is_finalized(repair)
                    ),
                    "can_print_report": True,
                    "can_print_qr": True,
                },
                "checklist_summary": {
                    "components_total": len(components),
                    "components_completed": sum(
                        1
                        for item in components
                        if item["state"]
                    ),
                    "accessories_total": len(accessories),
                    "accessories_completed": sum(
                        1
                        for item in accessories
                        if item["state"]
                    ),
                },
                "photo_summary": {
                    "current": len(photos),
                    "minimum": 10,
                    "missing": max(
                        0,
                        10 - len(photos),
                    ),
                    "complete": len(photos) >= 10,
                },
            }
        )

        return result

    # ============================================================
    # SUMMARY
    # ============================================================

    def _repair_build_summary(self, user):
        Repair = request.env[self.REPAIR_MODEL]

        base_domain = [
            ("responsable_id", "=", user.id)
        ]

        today_start, today_end = (
            self._repair_today_range(user)
        )
        ranges = self._repair_month_ranges(user)
        current_start, current_end = (
            ranges["current"]
        )
        previous_start, previous_end = (
            ranges["previous"]
        )

        def count_created(start, end):
            return Repair.search_count(
                base_domain
                + [
                    ("create_date", ">=", start),
                    ("create_date", "<=", end),
                ]
            )

        def count_finished(start, end):
            return Repair.search_count(
                base_domain
                + [
                    (
                        "fecha_finalizacion",
                        ">=",
                        start,
                    ),
                    (
                        "fecha_finalizacion",
                        "<=",
                        end,
                    ),
                ]
            )

        active = Repair.search_count(
            base_domain
            + [
                (
                    "estado_id",
                    "not in",
                    list(self.FINAL_STATES),
                )
            ]
        )

        by_state = {}
        selection = (
            Repair._fields["estado_id"].selection
        )
        if callable(selection):
            selection = selection(Repair)

        for value, label in (selection or []):
            by_state[value] = {
                "label": label,
                "count": Repair.search_count(
                    base_domain
                    + [
                        (
                            "estado_id",
                            "=",
                            value,
                        )
                    ]
                ),
            }

        return {
            "active": active,
            "created_today": count_created(
                today_start,
                today_end,
            ),
            "current_month": count_created(
                current_start,
                current_end,
            ),
            "previous_month": count_created(
                previous_start,
                previous_end,
            ),
            "finalized_today": count_finished(
                today_start,
                today_end,
            ),
            "finalized_current_month": (
                count_finished(
                    current_start,
                    current_end,
                )
            ),
            "finalized_previous_month": (
                count_finished(
                    previous_start,
                    previous_end,
                )
            ),
            "by_state": by_state,
        }

    # ============================================================
    # LIST
    # period:
    # today | current_month | previous_month | active
    # ============================================================

    @http.route(
        "/api/app/repairs",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def repairs(self, **kwargs):
        user, error = self._require_user()
        if error:
            return error

        try:
            args = request.httprequest.args

            state = args.get("state")
            search_term = (
                args.get("search") or ""
            ).strip()
            period = (
                args.get("period") or ""
            ).strip()

            domain = [
                ("responsable_id", "=", user.id)
            ]

            if state:
                domain.append(
                    ("estado_id", "=", state)
                )

            if search_term:
                domain.extend(
                    [
                        "|",
                        "|",
                        (
                            "name",
                            "ilike",
                            search_term,
                        ),
                        (
                            "serie_id",
                            "ilike",
                            search_term,
                        ),
                        (
                            "cliente_id.name",
                            "ilike",
                            search_term,
                        ),
                    ]
                )

            if period == "active":
                domain.append(
                    (
                        "estado_id",
                        "not in",
                        list(self.FINAL_STATES),
                    )
                )

            elif period == "today":
                start, end = self._repair_today_range(
                    user
                )
                domain.extend(
                    [
                        (
                            "create_date",
                            ">=",
                            start,
                        ),
                        (
                            "create_date",
                            "<=",
                            end,
                        ),
                    ]
                )

            elif period in (
                "current_month",
                "previous_month",
            ):
                key = (
                    "current"
                    if period == "current_month"
                    else "previous"
                )
                start, end = (
                    self._repair_month_ranges(user)[key]
                )
                domain.extend(
                    [
                        (
                            "create_date",
                            ">=",
                            start,
                        ),
                        (
                            "create_date",
                            "<=",
                            end,
                        ),
                    ]
                )

            records = request.env[
                self.REPAIR_MODEL
            ].search(
                domain,
                order="id desc",
                limit=200,
            )

            return self._json_response(
                {
                    "success": True,
                    "count": len(records),
                    "summary": self._repair_build_summary(
                        user
                    ),
                    "items": [
                        self._repair_serialize_repair(
                            record
                        )
                        for record in records
                    ],
                }
            )

        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # SUMMARY ENDPOINT
    # ============================================================

    @http.route(
        "/api/app/repairs/summary",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def repair_summary(self, **kwargs):
        user, error = self._require_user()
        if error:
            return error

        try:
            return self._json_response(
                {
                    "success": True,
                    "summary": self._repair_build_summary(
                        user
                    ),
                }
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # DETAIL
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def repair_detail(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            return self._json_response(
                {
                    "success": True,
                    "repair": self._repair_serialize_repair(
                        repair,
                        detail=True,
                    ),
                }
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # GENERAL UPDATE
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>",
        type="http",
        auth="public",
        methods=["PATCH"],
        csrf=False,
        save_session=True,
    )
    def repair_update(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": (
                            "La reparación finalizada "
                            "es de solo lectura."
                        ),
                    },
                    status=409,
                )

            data = self._get_json_body()

            allowed = {
                "falla_proveedor",
                "informe",
                "observaciones_tecnico",
                "contometrok_id",
                "calidad_id",
            }

            vals = {}
            for field_name in allowed:
                if (
                    field_name in data
                    and field_name
                    in repair._fields
                ):
                    vals[field_name] = (
                        data[field_name]
                    )

            if not vals:
                return self._json_response(
                    {
                        "success": False,
                        "code": "NO_DATA",
                        "message": (
                            "No existen campos válidos "
                            "para actualizar."
                        ),
                    },
                    status=400,
                )

            # Validar solo cambios reales; clientes anteriores pueden reenviar
            # el informe sin editarlo o enviar el HTML vacío de un editor.
            for field_name in ("informe", "observaciones_tecnico"):
                if field_name in vals and not (
                    isinstance(vals[field_name], str)
                    or vals[field_name] is False
                    or vals[field_name] is None
                ):
                    raise ValidationError("El contenido del campo debe ser texto.")
                if field_name in vals and vals[field_name] is None:
                    vals[field_name] = False

            if "informe" in vals:
                nuevo = vals["informe"] or ""
                actual = repair.informe or ""
                if nuevo == actual or (
                    not repair.informe_generado
                    and repair._rep__html_is_empty(nuevo)
                    and repair._rep__html_is_empty(actual)
                ):
                    vals.pop("informe")
                elif (
                    (repair.informe_generado and repair.informe_desactualizado)
                    or (not repair.informe_generado and
                        (repair.informe_original or repair.informe_generado_por_ia
                         or repair._rep__is_autogen_informe()))
                ):
                    return self._json_response(
                        {
                            "success": False,
                            "code": "REPORT_OUTDATED" if repair.informe_generado else "REPORT_GENERATION_REQUIRED",
                            "message": "Debe generar o regenerar el informe técnico antes de editarlo.",
                        },
                        status=409,
                    )

            # El ORM valida además si la reparación quedó desactualizada
            # por cambios simultáneos de calidad u observaciones.
            if vals:
                with request.env.cr.savepoint():
                    repair.write(vals)

            return self._json_response(
                {
                    "success": True,
                    "message": (
                        "Reparación actualizada "
                        "correctamente."
                    ),
                    "repair": self._repair_serialize_repair(
                        repair,
                        detail=True,
                    ),
                }
            )
        except (ValidationError, UserError) as exc:
            return self._json_response(
                {
                    "success": False,
                    "code": "REPAIR_VALIDATION_ERROR",
                    "message": str(exc),
                },
                status=400,
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # STATE UPDATE
    # Finalizado siempre usa /finalize.
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/state",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=True,
    )
    def repair_change_state(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": (
                            "La reparación finalizada "
                            "es de solo lectura."
                        ),
                    },
                    status=409,
                )

            data = self._get_json_body()
            new_state = (
                data.get("state") or ""
            ).strip()

            valid_states = {
                item["value"]
                for item
                in self._repair_selection_options(
                    repair,
                    "estado_id",
                )
            }

            if new_state not in valid_states:
                return self._json_response(
                    {
                        "success": False,
                        "code": "INVALID_STATE",
                        "message": (
                            "El estado solicitado "
                            "no es válido."
                        ),
                    },
                    status=400,
                )

            if new_state == "finalizado":
                return self._json_response(
                    {
                        "success": False,
                        "code": (
                            "USE_FINALIZE_ENDPOINT"
                        ),
                        "message": (
                            "Para finalizar usa "
                            "/finalize."
                        ),
                    },
                    status=400,
                )

            if new_state == "entregada":
                return self._json_response(
                    {
                        "success": False,
                        "code": "DELIVERY_NOT_ALLOWED",
                        "message": "La entrega de la máquina se registra mediante el proceso comercial de Odoo.",
                    },
                    status=400,
                )

            repair.write(
                {"estado_id": new_state}
            )

            return self._json_response(
                {
                    "success": True,
                    "message": (
                        "Estado actualizado "
                        "correctamente."
                    ),
                    "repair": self._repair_serialize_repair(
                        repair,
                        detail=True,
                    ),
                }
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # CHECKLIST
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/checklist",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def repair_checklist(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            components = [
                self._repair_serialize_component(
                    item,
                    include_options=True,
                )
                for item
                in repair.componente_eval_ids
            ]
            accessories = [
                self._repair_serialize_accessory(
                    item,
                    include_options=True,
                )
                for item
                in repair.accesorio_eval_ids
            ]

            return self._json_response(
                {
                    "success": True,
                    "read_only": (
                        self._repair_is_finalized(repair)
                    ),
                    "components": components,
                    "accessories": accessories,
                    "summary": {
                        "components_total": (
                            len(components)
                        ),
                        "components_completed": sum(
                            1
                            for item in components
                            if item["state"]
                        ),
                        "accessories_total": (
                            len(accessories)
                        ),
                        "accessories_completed": sum(
                            1
                            for item in accessories
                            if item["state"]
                        ),
                    },
                }
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # COMPONENT UPDATE
    # state_id, observations, subpart_ids[]
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/components/<int:evaluation_id>",
        type="http",
        auth="public",
        methods=["PATCH"],
        csrf=False,
        save_session=True,
    )
    def repair_component_update(
        self,
        repair_id,
        evaluation_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": (
                            "La reparación finalizada "
                            "es de solo lectura."
                        ),
                    },
                    status=409,
                )

            evaluation = request.env[
                self.COMPONENT_EVAL_MODEL
            ].search(
                [
                    ("id", "=", evaluation_id),
                    (
                        "reparacion_id",
                        "=",
                        repair.id,
                    ),
                ],
                limit=1,
            )

            if not evaluation:
                return self._json_response(
                    {
                        "success": False,
                        "code": (
                            "COMPONENT_NOT_FOUND"
                        ),
                        "message": (
                            "Componente no encontrado."
                        ),
                    },
                    status=404,
                )

            data = self._get_json_body()
            vals = {}

            if "state_id" in data:
                state_id = int(
                    data.get("state_id") or 0
                )
                vals["estado_id"] = (
                    state_id or False
                )

            if "observations" in data:
                vals["observaciones"] = (
                    data.get("observations")
                    or ""
                )

            if "subpart_ids" in data:
                ids = [
                    int(item)
                    for item in (
                        data.get("subpart_ids")
                        or []
                    )
                    if int(item) > 0
                ]

                allowed = set(
                    self._repair_available_component_subparts(
                        evaluation
                    ).ids
                )

                if any(
                    item not in allowed
                    for item in ids
                ):
                    raise ValidationError(
                        "Hay subpartes que no "
                        "pertenecen al componente."
                    )

                vals["subpartes_ids"] = [
                    (6, 0, ids)
                ]

            if not vals:
                return self._json_response(
                    {
                        "success": False,
                        "code": "NO_DATA",
                        "message": (
                            "No existen cambios válidos."
                        ),
                    },
                    status=400,
                )

            previous_selection = (
                set(evaluation.subpartes_ids.ids)
                if self._repair_record_code(evaluation.estado_id) == "requiere_cambio"
                else set()
            )
            with request.env.cr.savepoint():
                evaluation.write(vals)

                # Reparar detalles faltantes si hay una selección efectiva,
                # pero nunca borrar/recrear detalles al reenviar el mismo valor.
                self._repair_sync_component_intervention(
                    repair,
                    evaluation,
                    previous_subpart_ids=previous_selection,
                )

            return self._json_response(
                {
                    "success": True,
                    "message": (
                        "Componente actualizado "
                        "correctamente."
                    ),
                    "item": self._repair_serialize_component(
                        evaluation,
                        include_options=True,
                    ),
                }
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # ACCESSORY UPDATE
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/accessories/<int:evaluation_id>",
        type="http",
        auth="public",
        methods=["PATCH"],
        csrf=False,
        save_session=True,
    )
    def repair_accessory_update(
        self,
        repair_id,
        evaluation_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": (
                            "La reparación finalizada "
                            "es de solo lectura."
                        ),
                    },
                    status=409,
                )

            evaluation = request.env[
                self.ACCESSORY_EVAL_MODEL
            ].search(
                [
                    ("id", "=", evaluation_id),
                    (
                        "reparacion_id",
                        "=",
                        repair.id,
                    ),
                ],
                limit=1,
            )

            if not evaluation:
                return self._json_response(
                    {
                        "success": False,
                        "code": (
                            "ACCESSORY_NOT_FOUND"
                        ),
                        "message": (
                            "Accesorio no encontrado."
                        ),
                    },
                    status=404,
                )

            data = self._get_json_body()
            vals = {}

            if "state_id" in data:
                state_id = int(
                    data.get("state_id") or 0
                )
                vals["estado_id"] = (
                    state_id or False
                )

            if "observations" in data:
                vals["observaciones"] = (
                    data.get("observations")
                    or ""
                )

            if "subpart_ids" in data:
                ids = [
                    int(item)
                    for item in (
                        data.get("subpart_ids")
                        or []
                    )
                    if int(item) > 0
                ]

                allowed = set(
                    self._repair_available_accessory_subparts(
                        evaluation
                    ).ids
                )

                if any(
                    item not in allowed
                    for item in ids
                ):
                    raise ValidationError(
                        "Hay subpartes que no "
                        "pertenecen al accesorio."
                    )

                vals["subparte_ids"] = [
                    (6, 0, ids)
                ]

            if not vals:
                return self._json_response(
                    {
                        "success": False,
                        "code": "NO_DATA",
                        "message": (
                            "No existen cambios válidos."
                        ),
                    },
                    status=400,
                )

            with request.env.cr.savepoint():
                evaluation.write(vals)

            return self._json_response(
                {
                    "success": True,
                    "message": (
                        "Accesorio actualizado "
                        "correctamente."
                    ),
                    "item": self._repair_serialize_accessory(
                        evaluation,
                        include_options=True,
                    ),
                }
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # COMPONENT SUBPARTS
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/components/<int:evaluation_id>/subparts",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def repair_component_subparts(
        self,
        repair_id,
        evaluation_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            evaluation = request.env[
                self.COMPONENT_EVAL_MODEL
            ].search(
                [
                    ("id", "=", evaluation_id),
                    (
                        "reparacion_id",
                        "=",
                        repair.id,
                    ),
                ],
                limit=1,
            )

            if not evaluation:
                return self._json_response(
                    {
                        "success": False,
                        "code": (
                            "COMPONENT_NOT_FOUND"
                        ),
                    },
                    status=404,
                )

            return self._json_response(
                {
                    "success": True,
                    "selected": [
                        self._repair_serialize_subpart(item)
                        for item
                        in evaluation.subpartes_ids
                    ],
                    "available": [
                        self._repair_serialize_subpart(item)
                        for item
                        in self._repair_available_component_subparts(
                            evaluation
                        )
                    ],
                }
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # ACCESSORY SUBPARTS
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/accessories/<int:evaluation_id>/subparts",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def repair_accessory_subparts(
        self,
        repair_id,
        evaluation_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            evaluation = request.env[
                self.ACCESSORY_EVAL_MODEL
            ].search(
                [
                    ("id", "=", evaluation_id),
                    (
                        "reparacion_id",
                        "=",
                        repair.id,
                    ),
                ],
                limit=1,
            )

            if not evaluation:
                return self._json_response(
                    {
                        "success": False,
                        "code": (
                            "ACCESSORY_NOT_FOUND"
                        ),
                    },
                    status=404,
                )

            return self._json_response(
                {
                    "success": True,
                    "selected": [
                        self._repair_serialize_subpart(item)
                        for item
                        in evaluation.subparte_ids
                    ],
                    "available": [
                        self._repair_serialize_subpart(item)
                        for item
                        in self._repair_available_accessory_subparts(
                            evaluation
                        )
                    ],
                }
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # INTERVENTIONS GET / POST
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/interventions",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        save_session=True,
    )
    def repair_interventions(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            Intervention = request.env[
                self.INTERVENTION_MODEL
            ]

            if request.httprequest.method == "GET":
                records = Intervention.search(
                    [
                        (
                            "reparacion_id",
                            "=",
                            repair.id,
                        )
                    ],
                    order="id desc",
                )

                return self._json_response(
                    {
                        "success": True,
                        "count": len(records),
                        "items": [
                            self._repair_serialize_intervention(
                                item
                            )
                            for item in records
                        ],
                    }
                )

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": (
                            "La reparación finalizada "
                            "es de solo lectura."
                        ),
                    },
                    status=409,
                )

            data = self._get_json_body()

            vals = {
                "reparacion_id": repair.id,
                "componente": (
                    data.get("component")
                    or False
                ),
                "componente_code": (
                    data.get("component_code")
                    or ""
                ),
                "accion": (
                    data.get("action")
                    or "cambiado"
                ),
                "observacion": (
                    data.get("observation")
                    or ""
                ),
            }

            with request.env.cr.savepoint():
                intervention = Intervention.create(
                    vals
                )

                Detail = request.env[
                    self.INTERVENTION_DETAIL_MODEL
                ]

                for detail in (
                    data.get("details") or []
                ):
                    subpart_id = int(
                        detail.get("subpart_id") or 0
                    )
                    if not subpart_id:
                        continue

                    Detail.create(
                        {
                            "line_id": intervention.id,
                            "subparte_id": subpart_id,
                            "accion_sub": (
                                detail.get("action")
                                or "cambiado"
                            ),
                            "codigo": (
                                detail.get("code")
                                or ""
                            ),
                            "cantidad": float(
                                detail.get("quantity", 1.0)
                                if detail.get("quantity") is not None else 1.0
                            ),
                            "nota": (
                                detail.get("note")
                                or ""
                            ),
                        }
                    )

            return self._json_response(
                {
                    "success": True,
                    "message": (
                        "Intervención registrada "
                        "correctamente."
                    ),
                    "item": self._repair_serialize_intervention(
                        intervention
                    ),
                },
                status=201,
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # INTERVENTION PATCH / DELETE
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/interventions/<int:intervention_id>",
        type="http",
        auth="public",
        methods=["PATCH", "DELETE"],
        csrf=False,
        save_session=True,
    )
    def repair_intervention_detail(
        self,
        repair_id,
        intervention_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": (
                            "La reparación finalizada "
                            "es de solo lectura."
                        ),
                    },
                    status=409,
                )

            intervention = request.env[
                self.INTERVENTION_MODEL
            ].search(
                [
                    ("id", "=", intervention_id),
                    (
                        "reparacion_id",
                        "=",
                        repair.id,
                    ),
                ],
                limit=1,
            )

            if not intervention:
                return self._json_response(
                    {
                        "success": False,
                        "code": (
                            "INTERVENTION_NOT_FOUND"
                        ),
                    },
                    status=404,
                )

            if (
                request.httprequest.method
                == "DELETE"
            ):
                intervention.unlink()
                return self._json_response(
                    {
                        "success": True,
                        "message": (
                            "Intervención eliminada "
                            "correctamente."
                        ),
                    }
                )

            data = self._get_json_body()
            vals = {}

            mapping = {
                "component": "componente",
                "component_code": (
                    "componente_code"
                ),
                "action": "accion",
                "observation": "observacion",
            }

            for api_name, field_name in (
                mapping.items()
            ):
                if api_name in data:
                    vals[field_name] = data[
                        api_name
                    ]

            with request.env.cr.savepoint():
                if vals:
                    intervention.write(vals)

                if "details" in data:
                    details_vals = []
                    for detail in (data.get("details") or []):
                        subpart_id = int(detail.get("subpart_id") or 0)
                        if not subpart_id:
                            continue

                        quantity = detail.get("quantity")
                        details_vals.append({
                            "line_id": intervention.id,
                            "subparte_id": subpart_id,
                            "accion_sub": detail.get("action") or "cambiado",
                            "codigo": detail.get("code") or "",
                            "cantidad": float(1.0 if quantity is None else quantity),
                            "nota": detail.get("note") or "",
                        })

                    anteriores = sorted(
                        (d.subparte_id.id, d.accion_sub, d.codigo or "",
                         d.cantidad, d.nota or "")
                        for d in intervention.detalle_ids
                    )
                    nuevos = sorted(
                        (d["subparte_id"], d["accion_sub"], d["codigo"],
                         d["cantidad"], d["nota"])
                        for d in details_vals
                    )
                    if anteriores != nuevos:
                        intervention.detalle_ids.unlink()
                        if details_vals:
                            request.env[self.INTERVENTION_DETAIL_MODEL].create(details_vals)

            return self._json_response(
                {
                    "success": True,
                    "message": (
                        "Intervención actualizada "
                        "correctamente."
                    ),
                    "item": self._repair_serialize_intervention(
                        intervention
                    ),
                }
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # PHOTOS GET / POST
    # SOLO ORIGINAL.
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/photos",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        save_session=True,
    )
    def repair_photos(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            Photo = request.env[self.PHOTO_MODEL]

            if request.httprequest.method == "GET":
                photos = Photo.search(
                    [
                        (
                            "reparacion_id",
                            "=",
                            repair.id,
                        ),
                        ("active", "=", True),
                    ],
                    order=(
                        "sequence asc, "
                        "create_date asc"
                    ),
                )

                count = len(photos)

                return self._json_response(
                    {
                        "success": True,
                        "count": count,
                        "minimum": 10,
                        "missing": max(
                            0,
                            10 - count,
                        ),
                        "complete": count >= 10,
                        "items": [
                            self._repair_serialize_photo(
                                photo
                            )
                            for photo in photos
                        ],
                    }
                )

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": (
                            "La reparación finalizada "
                            "es de solo lectura."
                        ),
                    },
                    status=409,
                )

            data = self._get_json_body()

            filename = (
                data.get("filename")
                or data.get("name")
                or ""
            ).strip()

            image_base64 = (
                data.get("image_base64")
                or data.get(
                    "original_image_base64"
                )
                or ""
            )

            if not filename or not image_base64:
                return self._json_response(
                    {
                        "success": False,
                        "code": (
                            "PHOTO_DATA_REQUIRED"
                        ),
                        "message": (
                            "Falta el nombre o "
                            "la imagen original."
                        ),
                    },
                    status=400,
                )

            if "," in image_base64:
                image_base64 = (
                    image_base64.split(",", 1)[1]
                )

            try:
                base64.b64decode(
                    image_base64,
                    validate=True,
                )
            except Exception:
                return self._json_response(
                    {
                        "success": False,
                        "code": (
                            "INVALID_PHOTO_BASE64"
                        ),
                        "message": (
                            "La imagen enviada "
                            "no es válida."
                        ),
                    },
                    status=400,
                )

            photo = Photo.create(
                {
                    "reparacion_id": repair.id,
                    "nombre_foto": filename,
                    "foto_binario": image_base64,
                }
            )

            count = Photo.search_count(
                [
                    (
                        "reparacion_id",
                        "=",
                        repair.id,
                    ),
                    ("active", "=", True),
                ]
            )

            return self._json_response(
                {
                    "success": True,
                    "message": (
                        "Foto original subida "
                        "correctamente."
                    ),
                    "photo": self._repair_serialize_photo(
                        photo
                    ),
                    "photos_count": count,
                    "minimum": 10,
                    "missing": max(
                        0,
                        10 - count,
                    ),
                    "complete": count >= 10,
                },
                status=201,
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # PHOTO DELETE
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/photos/<int:photo_id>",
        type="http",
        auth="public",
        methods=["DELETE"],
        csrf=False,
        save_session=True,
    )
    def repair_photo_delete(
        self,
        repair_id,
        photo_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": (
                            "La reparación finalizada "
                            "es de solo lectura."
                        ),
                    },
                    status=409,
                )

            photo = request.env[
                self.PHOTO_MODEL
            ].search(
                [
                    ("id", "=", photo_id),
                    (
                        "reparacion_id",
                        "=",
                        repair.id,
                    ),
                ],
                limit=1,
            )

            if not photo:
                return self._json_response(
                    {
                        "success": False,
                        "code": "PHOTO_NOT_FOUND",
                        "message": (
                            "Foto no encontrada."
                        ),
                    },
                    status=404,
                )

            photo.unlink()

            count = request.env[
                self.PHOTO_MODEL
            ].search_count(
                [
                    (
                        "reparacion_id",
                        "=",
                        repair.id,
                    ),
                    ("active", "=", True),
                ]
            )

            return self._json_response(
                {
                    "success": True,
                    "message": (
                        "Foto eliminada "
                        "correctamente."
                    ),
                    "photos_count": count,
                    "minimum": 10,
                    "missing": max(
                        0,
                        10 - count,
                    ),
                    "complete": count >= 10,
                }
            )
        except Exception as exc:
            return self._error_response(exc)

    # ============================================================
    # PHOTO CONTENT
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/photos/<int:photo_id>/content",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def repair_photo_content(
        self,
        repair_id,
        photo_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = self._repair_or_error(
                repair_id,
                user,
            )
            if error:
                return error

            photo = request.env[
                self.PHOTO_MODEL
            ].search(
                [
                    ("id", "=", photo_id),
                    ("reparacion_id", "=", repair.id),
                    ("active", "=", True),
                ],
                limit=1,
            )

            if not photo:
                return request.make_response(
                    b"",
                    headers=[
                        (
                            "Content-Type",
                            "text/plain; charset=utf-8",
                        )
                    ],
                    status=404,
                )

            method = getattr(
                photo.sudo(),
                "get_download_content",
                None,
            )

            if not callable(method):
                raise UserError(
                    "La foto no dispone de método de descarga."
                )

            result = method() or {}
            content = result.get("content") or ""

            if not content:
                raise UserError(
                    "No fue posible obtener el contenido de la foto."
                )

            binary = base64.b64decode(
                content
            )

            mimetype = (
                result.get("content_type")
                or result.get("mimetype")
                or photo.mimetype
                or "image/jpeg"
            )

            filename = (
                result.get("filename")
                or photo.nombre_foto
                or f"foto_{photo.id}.jpg"
            )

            return request.make_response(
                binary,
                headers=[
                    ("Content-Type", mimetype),
                    (
                        "Content-Disposition",
                        f'inline; filename="{filename}"',
                    ),
                    (
                        "Cache-Control",
                        "private, max-age=300",
                    ),
                ],
            )

        except Exception as exc:
            return self._error_response(exc)


    # ============================================================
    # TECHNICIAN PART REQUEST
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/part-requests/technician",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=True,
    )
    def repair_technician_part_request(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = self._repair_or_error(
                repair_id,
                user,
            )
            if error:
                return error

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": (
                            "La reparación finalizada "
                            "es de solo lectura."
                        ),
                    },
                    status=409,
                )

            data = self._get_json_body()
            lines = data.get("items") or []

            if not isinstance(lines, list) or not lines:
                return self._json_response(
                    {
                        "success": False,
                        "code": "PARTS_REQUIRED",
                        "message": (
                            "Agregue al menos una parte."
                        ),
                    },
                    status=400,
                )

            RequestModel = request.env[
                self.TECH_PART_REQUEST_MODEL
            ]
            LineModel = request.env[
                self.TECH_PART_REQUEST_LINE_MODEL
            ]

            clean_lines = []

            for index, item in enumerate(
                lines,
                start=1,
            ):
                if not isinstance(item, dict):
                    continue

                part = (
                    item.get("part")
                    or item.get("parte")
                    or ""
                ).strip()

                if not part:
                    raise ValidationError(
                        f"La parte #{index} no tiene nombre."
                    )

                description = (
                    item.get("description")
                    or item.get("descripcion")
                    or ""
                ).strip()

                image_base64 = (
                    item.get("image_base64")
                    or item.get("foto_referencia")
                    or ""
                )

                filename = (
                    item.get("filename")
                    or item.get(
                        "foto_referencia_filename"
                    )
                    or ""
                ).strip()

                if image_base64 and "," in image_base64:
                    image_base64 = image_base64.split(
                        ",",
                        1,
                    )[1]

                if image_base64:
                    try:
                        base64.b64decode(
                            image_base64,
                            validate=True,
                        )
                    except Exception:
                        raise ValidationError(
                            f"La foto de referencia de "
                            f"la parte #{index} no es válida."
                        )

                clean_lines.append(
                    {
                        "part": part,
                        "description": description,
                        "image_base64": image_base64,
                        "filename": filename,
                    }
                )

            if not clean_lines:
                raise ValidationError(
                    "Agregue al menos una parte válida."
                )

            solicitud = RequestModel.create(
                {
                    "reparacion_id": repair.id,
                    "tecnico_id": user.id,
                }
            )

            for item in clean_lines:
                LineModel.create(
                    {
                        "solicitud_id": solicitud.id,
                        "parte": item["part"],
                        "descripcion": item["description"],
                        "foto_referencia": (
                            item["image_base64"]
                            or False
                        ),
                        "foto_referencia_filename": (
                            item["filename"]
                            or False
                        ),
                    }
                )

            notify = getattr(
                solicitud,
                "_notificar_jefe_nueva_solicitud",
                None,
            )
            if callable(notify):
                notify()

            parts_text = ", ".join(
                item["part"]
                for item in clean_lines
            )

            repair.message_post(
                body=(
                    "🔧 <b>Solicitud de parte creada:</b> "
                    f"{solicitud.name}<br/>"
                    f"Partes: {parts_text}"
                )
            )

            return self._json_response(
                {
                    "success": True,
                    "message": (
                        "Solicitud de parte enviada "
                        "correctamente."
                    ),
                    "request": {
                        "id": solicitud.id,
                        "name": solicitud.name or "",
                        "state": solicitud.state or "",
                        "parts_count": len(
                            solicitud.linea_ids
                        ),
                    },
                },
                status=201,
            )

        except (ValidationError, UserError) as exc:
            return self._json_response(
                {
                    "success": False,
                    "code": "PART_REQUEST_ERROR",
                    "message": str(exc),
                },
                status=400,
            )
        except Exception as exc:
            return self._error_response(exc)


    # ============================================================
    # GENERAL PART REQUEST
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/part-requests/general",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=True,
    )
    def repair_general_part_request(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = self._repair_or_error(
                repair_id,
                user,
            )
            if error:
                return error

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": (
                            "La reparación finalizada "
                            "es de solo lectura."
                        ),
                    },
                    status=409,
                )

            if not repair.maquina_id:
                raise ValidationError(
                    "La reparación no tiene máquina."
                )

            data = self._get_json_body()

            hard_drive = (
                data.get("hard_drive_required")
                is True
            )
            wheels = (
                data.get("wheels_required")
                is True
            )
            power_cable = (
                data.get("power_cable_required")
                is True
            )

            if not any(
                [
                    hard_drive,
                    wheels,
                    power_cable,
                ]
            ):
                raise ValidationError(
                    "Debe seleccionar al menos una parte: "
                    "Disco Duro, Ruedas o Cable de Poder."
                )

            disk_reason = (
                data.get("hard_drive_reason")
                or ""
            ).strip()

            cable_reason = (
                data.get("power_cable_reason")
                or ""
            ).strip()

            if (
                hard_drive
                and disk_reason
                not in {
                    "sin_disco",
                    "malogrado",
                }
            ):
                raise ValidationError(
                    "Debe seleccionar el motivo "
                    "del Disco Duro."
                )

            if (
                power_cable
                and cable_reason
                not in {
                    "sin_cable",
                    "danado",
                    "extraviado",
                }
            ):
                raise ValidationError(
                    "Debe seleccionar el motivo "
                    "del Cable de Poder."
                )

            quantity_wheels = int(
                data.get("wheels_quantity")
                or 0
            )

            if wheels and quantity_wheels <= 0:
                quantity_wheels = 4

            RequestModel = request.env[
                self.GENERAL_PART_REQUEST_MODEL
            ]

            record = RequestModel.create(
                {
                    "maquina_id": repair.maquina_id.id,
                    "reparacion_id": repair.id,
                    "solicitante_id": user.id,
                    "disco_duro_requerido": hard_drive,
                    "motivo_disco": (
                        disk_reason
                        if hard_drive
                        else False
                    ),
                    "ruedas_requeridas": wheels,
                    "cantidad_ruedas": (
                        quantity_wheels
                        if wheels
                        else 0
                    ),
                    "cable_poder_requerido": power_cable,
                    "motivo_cable": (
                        cable_reason
                        if power_cable
                        else False
                    ),
                }
            )

            notes = (
                data.get("notes")
                or ""
            ).strip()

            msg = (
                "<b>Solicitud de Partes Creada:</b><br/>"
            )

            if hard_drive:
                labels = {
                    "sin_disco": "Llegó sin Disco",
                    "malogrado": "Disco Malogrado",
                }
                msg += (
                    "- Disco Duro: "
                    f"{labels.get(disk_reason, '')}<br/>"
                )

            if wheels:
                msg += (
                    f"- Ruedas: {quantity_wheels}<br/>"
                )

            if power_cable:
                labels = {
                    "sin_cable": "Llegó sin Cable",
                    "danado": "Cable Dañado",
                    "extraviado": "Cable Extraviado",
                }
                msg += (
                    "- Cable de Poder: "
                    f"{labels.get(cable_reason, '')}<br/>"
                )

            if notes:
                msg += (
                    "<b>Notas:</b><br/>"
                    f"{notes}"
                )

            repair.message_post(
                body=msg
            )

            return self._json_response(
                {
                    "success": True,
                    "message": (
                        "Solicitud general de partes "
                        "creada correctamente."
                    ),
                    "request": {
                        "id": record.id,
                        "name": record.name or "",
                        "state": record.state or "",
                    },
                },
                status=201,
            )

        except (ValidationError, UserError) as exc:
            return self._json_response(
                {
                    "success": False,
                    "code": "GENERAL_PART_REQUEST_ERROR",
                    "message": str(exc),
                },
                status=400,
            )
        except Exception as exc:
            return self._error_response(exc)


    # ============================================================
    # GENERATE TECHNICAL REPORT
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/generate-report",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=True,
    )
    def repair_generate_report(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = self._repair_or_error(
                repair_id,
                user,
            )
            if error:
                return error

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": "La reparación finalizada es de solo lectura.",
                    },
                    status=409,
                )

            pending_method = getattr(
                repair,
                "_check_campos_requieren_cambio_sin_intervencion",
                None,
            )

            pending = (
                pending_method()
                if callable(pending_method)
                else []
            )

            if pending:
                return self._json_response(
                    {
                        "success": False,
                        "code": "INTERVENTIONS_REQUIRED",
                        "message": (
                            "Hay componentes con "
                            "\"Requiere cambio\" que aún "
                            "no tienen una intervención "
                            "con subpartes."
                        ),
                        "pending": pending,
                    },
                    status=409,
                )

            method = getattr(
                repair,
                "action_generar_informe",
                None,
            )

            if not callable(method):
                raise UserError(
                    "No existe action_generar_informe()."
                )

            with request.env.cr.savepoint():
                result = method()
                repair.invalidate_recordset()
                is_wizard = (
                    isinstance(result, dict)
                    and result.get("type") == "ir.actions.act_window"
                )
                if not is_wizard and (
                    not repair.informe_generado
                    or repair.informe_desactualizado
                    or repair._rep__html_is_empty(repair.informe)
                ):
                    raise UserError("No se pudo generar un informe técnico válido.")

            if (
                isinstance(result, dict)
                and result.get("type")
                == "ir.actions.act_window"
            ):
                return self._json_response(
                    {
                        "success": False,
                        "code": "ODOO_ACTION_REQUIRED",
                        "message": (
                            "Odoo requiere completar "
                            "datos adicionales antes de "
                            "generar el informe."
                        ),
                    },
                    status=409,
                )

            repair.invalidate_recordset()

            return self._json_response(
                {
                    "success": True,
                    "message": (
                        "Informe generado correctamente."
                    ),
                    "repair": (
                        self._repair_serialize_repair(
                            repair,
                            detail=True,
                        )
                    ),
                }
            )

        except (ValidationError, UserError) as exc:
            return self._json_response(
                {
                    "success": False,
                    "code": "REPORT_GENERATION_ERROR",
                    "message": str(exc),
                },
                status=400,
            )
        except Exception as exc:
            return self._error_response(exc)


    # ============================================================
    # REPAIR PDF
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/report-pdf",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def repair_report_pdf(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = self._repair_or_error(
                repair_id,
                user,
            )
            if error:
                return error

            payload = (
                self._repair_binary_report_base64(
                    "sat.action_report_reparaciones_ventas",
                    repair,
                )
            )

            payload.update(
                {
                    "success": True,
                    "kind": "repair_report",
                }
            )

            return self._json_response(
                payload
            )

        except (ValidationError, UserError) as exc:
            return self._json_response(
                {
                    "success": False,
                    "code": "REPORT_PDF_ERROR",
                    "message": str(exc),
                },
                status=400,
            )
        except Exception as exc:
            return self._error_response(exc)


    # ============================================================
    # QR REPORT
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/qr-report",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def repair_qr_report(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = self._repair_or_error(
                repair_id,
                user,
            )
            if error:
                return error

            payload = (
                self._repair_binary_report_base64(
                    "sat.action_report_qr_codes_reparaciones_template",
                    repair,
                )
            )

            payload["filename"] = (
                f"QR_{repair.name or repair.id}.pdf"
            )
            payload.update(
                {
                    "success": True,
                    "kind": "qr_report",
                }
            )

            return self._json_response(
                payload
            )

        except (ValidationError, UserError) as exc:
            return self._json_response(
                {
                    "success": False,
                    "code": "QR_REPORT_ERROR",
                    "message": str(exc),
                },
                status=400,
            )
        except Exception as exc:
            return self._error_response(exc)


    # ============================================================
    # VERIFICACIÓN ANDES
    # Reutiliza reparacion.autenticacion.wizard.
    # No devuelve la serie ni el modelo correctos.
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/andes-verification/options",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def repair_andes_verification_options(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )

            if error:
                return error

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": (
                            "La reparación finalizada "
                            "es de solo lectura."
                        ),
                    },
                    status=409,
                )

            if (
                "reparacion.autenticacion.wizard"
                not in request.env.registry
            ):
                raise UserError(
                    "No está disponible el wizard "
                    "de Verificación Andes."
                )

            Wizard = request.env[
                "reparacion.autenticacion.wizard"
            ]

            if "modelo_id" not in Wizard._fields:
                raise UserError(
                    "El wizard de Verificación Andes "
                    "no tiene el campo modelo_id."
                )

            model_name = (
                Wizard._fields[
                    "modelo_id"
                ].comodel_name
            )

            if (
                not model_name
                or model_name
                not in request.env.registry
            ):
                raise UserError(
                    "No está disponible el catálogo "
                    "de modelos de máquina."
                )

            Model = request.env[model_name]

            domain = []

            if "active" in Model._fields:
                domain.append(
                    ("active", "=", True)
                )

            models = Model.search(
                domain,
                order="name asc, id asc",
            )

            verified = bool(
                "autenticacion_correcta"
                in repair._fields
                and repair.autenticacion_correcta
            )

            return self._json_response(
                {
                    "success": True,
                    "verified": verified,
                    "models": [
                        {
                            "id": item.id,
                            "name": item.display_name,
                        }
                        for item in models
                    ],
                }
            )

        except (ValidationError, UserError) as exc:
            return self._json_response(
                {
                    "success": False,
                    "code": (
                        "ANDES_VERIFICATION_OPTIONS_ERROR"
                    ),
                    "message": str(exc),
                },
                status=400,
            )

        except Exception as exc:
            return self._error_response(exc)


    @http.route(
        "/api/app/repairs/<int:repair_id>/andes-verification",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=True,
    )
    def repair_andes_verification(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )

            if error:
                return error

            if self._repair_is_finalized(repair):
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": (
                            "La reparación finalizada "
                            "es de solo lectura."
                        ),
                    },
                    status=409,
                )

            data = self._get_json_body()

            serie = (
                data.get("serie")
                or ""
            ).strip()

            try:
                modelo_id = int(
                    data.get("modelo_id")
                    or 0
                )
            except (TypeError, ValueError):
                modelo_id = 0

            if not serie:
                return self._json_response(
                    {
                        "success": False,
                        "code": "SERIAL_REQUIRED",
                        "message": (
                            "Debe ingresar la serie "
                            "del equipo."
                        ),
                    },
                    status=400,
                )

            if modelo_id <= 0:
                return self._json_response(
                    {
                        "success": False,
                        "code": "MODEL_REQUIRED",
                        "message": (
                            "Debe seleccionar el modelo "
                            "del equipo."
                        ),
                    },
                    status=400,
                )

            wizard_model = (
                "reparacion.autenticacion.wizard"
            )

            if wizard_model not in request.env.registry:
                raise UserError(
                    "No está disponible el wizard "
                    "de Verificación Andes."
                )

            Wizard = request.env[
                wizard_model
            ].with_context(
                active_model=self.REPAIR_MODEL,
                active_id=repair.id,
                active_ids=[repair.id],
                from_finalizar_reparacion=True,
            )

            wizard = Wizard.create(
                {
                    "serie": serie,
                    "modelo_id": modelo_id,
                }
            )

            # IMPORTANTE:
            # Se llama al método real del wizard para conservar
            # exactamente la misma validación usada dentro de Odoo.
            wizard.validar_acceso()

            repair.invalidate_recordset()

            verified = bool(
                "autenticacion_correcta"
                in repair._fields
                and repair.autenticacion_correcta
            )

            if not verified:
                raise ValidationError(
                    "La Verificación Andes no pudo "
                    "ser confirmada."
                )

            return self._json_response(
                {
                    "success": True,
                    "code": "ANDES_VERIFIED",
                    "message": (
                        "Verificación Andes completada "
                        "correctamente."
                    ),
                    "verified": True,
                }
            )

        except (ValidationError, UserError) as exc:
            return self._json_response(
                {
                    "success": False,
                    "code": "ANDES_VERIFICATION_FAILED",
                    "message": str(exc),
                    "verified": False,
                },
                status=400,
            )

        except Exception as exc:
            return self._error_response(exc)


    # ============================================================
    # FINALIZE
    # Odoo sigue siendo la autoridad.
    # ============================================================

    @http.route(
        "/api/app/repairs/<int:repair_id>/finalize",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=True,
    )
    def repair_finalize(
        self,
        repair_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            repair, error = (
                self._repair_or_error(
                    repair_id,
                    user,
                )
            )
            if error:
                return error

            if repair.estado_id == "finalizado":
                return self._json_response(
                    {
                        "success": True,
                        "message": (
                            "La reparación ya está "
                            "finalizada."
                        ),
                        "repair": (
                            self._repair_serialize_repair(
                                repair,
                                detail=True,
                            )
                        ),
                    }
                )

            if repair.estado_id == "entregada":
                return self._json_response(
                    {
                        "success": False,
                        "code": "REPAIR_READ_ONLY",
                        "message": "La máquina ya fue entregada.",
                    },
                    status=409,
                )

            method = getattr(
                repair,
                "action_finalizar_reparacion",
                None,
            )

            if not callable(method):
                raise UserError(
                    "No existe "
                    "action_finalizar_reparacion()."
                )

            # Capturar únicamente el resumen que el técnico ya podía leer.
            # Las reglas pueden retirar el acceso cuando cambia el estado.
            resumen_autorizado = self._repair_serialize_repair(
                repair, detail=False,
            )
            with request.env.cr.savepoint():
                # Ejecutar el método con los permisos normales del usuario.
                result = method()
                requires_action = (
                    isinstance(result, dict) and result.get("target") == "new"
                )
                if not requires_action:
                    # El registro ya fue autorizado por _repair_or_error.
                    # Elevar solo para verificar el resultado de esta operación,
                    # nunca para ejecutar la finalización o leer el informe HTML.
                    confirmado = repair.sudo()
                    confirmado.invalidate_recordset()
                    datos_finales = confirmado.read([
                        "estado_id", "fecha_finalizacion",
                        "informe_generado", "informe_generado_por_ia",
                        "informe_desactualizado", "informe_editado",
                    ])[0]
                    if datos_finales["estado_id"] != "finalizado":
                        raise UserError("No se pudo finalizar la reparación.")

            if (
                isinstance(result, dict)
                and result.get("target") == "new"
            ):
                action_model = (
                    result.get("res_model")
                    or ""
                )

                if (
                    action_model
                    == "reparacion.autenticacion.wizard"
                ):
                    return self._json_response(
                        {
                            "success": False,
                            "code": (
                                "ANDES_VERIFICATION_REQUIRED"
                            ),
                            "message": (
                                "Debe completar la "
                                "Verificación Andes antes "
                                "de finalizar la reparación."
                            ),
                            "verified": False,
                        },
                        status=409,
                    )

                return self._json_response(
                    {
                        "success": False,
                        "code": (
                            "ODOO_ACTION_REQUIRED"
                        ),
                        "message": (
                            "Odoo requiere completar "
                            "una validación adicional "
                            "antes de finalizar."
                        ),
                        "pending": (
                            repair._check_campos_requieren_cambio_sin_intervencion()
                            if action_model == "reparacion.add.sub.parts.wizard"
                            else []
                        ),
                    },
                    status=409,
                )

            # La finalización ya fue verificada. Intentar devolver el detalle
            # solo con los permisos normales y aislar cualquier AccessError
            # para que no revierta la operación que acaba de completarse.
            try:
                with request.env.cr.savepoint():
                    repair.invalidate_recordset()
                    detalle = self._repair_serialize_repair(repair, detail=True)
                detalle_disponible = True
            except AccessError:
                _logger.info(
                    "[REPARACION API] Finalización confirmada; detalle restringido "
                    "por reglas de acceso. Reparación %s, usuario %s",
                    repair_id, user.id,
                )
                # No usar sudo para serializar datos técnicos, clientes,
                # fotografías o documentos. El cliente Flutter actual requiere
                # un objeto repair incluso cuando no puede consultar el detalle.
                detalle = dict(resumen_autorizado)
                detalle.update({
                    "state": "finalizado",
                    "state_label": "Finalizado",
                    "finalized": True,
                    "finish_date": (
                        datos_finales["fecha_finalizacion"]
                        if isinstance(datos_finales["fecha_finalizacion"], str)
                        else fields.Datetime.to_string(datos_finales["fecha_finalizacion"])
                        if datos_finales["fecha_finalizacion"]
                        else False
                    ),
                    "report_generated": bool(datos_finales["informe_generado"]),
                    "report_generated_by_ai": bool(
                        datos_finales["informe_generado"]
                        and datos_finales["informe_generado_por_ia"]
                    ),
                    "report_outdated": bool(datos_finales["informe_desactualizado"]),
                    "report_edited": bool(datos_finales["informe_editado"]),
                    "actions": {
                        "can_request_parts": False,
                        "can_generate_report": False,
                        "can_edit_report": False,
                        "can_edit_technician_observations": False,
                        "can_print_report": False,
                        "can_print_qr": False,
                    },
                })
                detalle_disponible = False

            return self._json_response({
                "success": True,
                "message": "Reparación finalizada correctamente.",
                "repair": detalle,
                "detail_available": detalle_disponible,
            })

        except (ValidationError, UserError) as exc:
            return self._json_response(
                {
                    "success": False,
                    "code": (
                        "REPAIR_VALIDATION_ERROR"
                    ),
                    "message": str(exc),
                },
                status=400,
            )

        except Exception as exc:
            return self._error_response(exc)
