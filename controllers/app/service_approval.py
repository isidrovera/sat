# -*- coding: utf-8 -*-

import base64
import hashlib
import logging
import re

import requests
from markupsafe import Markup

from odoo import fields, http
from odoo.exceptions import UserError
from odoo.http import request

from .base import AppBaseController


_logger = logging.getLogger(__name__)


class AppServiceApprovalController(AppBaseController):
    """
    API completa para el visto bueno de un ticket de servicio.

    Permite consultar la conformidad, buscar/crear el contacto
    responsable y registrar el snapshot histórico con firma.
    """

    # ============================================================
    # OPTIONS
    # ============================================================

    @http.route(
        [
            (
                "/api/app/services/<int:service_id>"
                "/approval/contact"
            ),
            (
                "/api/app/services/<int:service_id>"
                "/approval/contacts"
            ),
            (
                "/api/app/services/<int:service_id>"
                "/approval"
            ),
        ],
        type="http",
        auth="none",
        methods=["OPTIONS"],
        csrf=False,
        save_session=False,
    )
    def service_approval_options(
        self,
        service_id=None,
        **kwargs,
    ):
        return self._options_response()

    # ============================================================
    # HELPERS
    # ============================================================

    def _approval_get_service(
        self,
        service_id,
        user,
    ):
        """
        Solo permite trabajar con tickets asignados
        al técnico autenticado.
        """
        _logger.info(
            "[APP APPROVAL] Buscando ticket service_id=%s user_id=%s",
            service_id,
            user.id,
        )

        ticket = request.env[
            "ticket.alquiler"
        ].search(
            [
                (
                    "id",
                    "=",
                    service_id,
                ),
                (
                    "responsable",
                    "=",
                    user.id,
                ),
            ],
            limit=1,
        )

        _logger.info(
            "[APP APPROVAL] Ticket encontrado=%s ticket_id=%s estado=%s",
            bool(ticket),
            ticket.id if ticket else False,
            ticket.estado if ticket else False,
        )

        return ticket

    def _approval_service_not_found_response(
        self,
    ):
        return self._json_response(
            {
                "success": False,
                "code": "SERVICE_NOT_FOUND",
                "message": (
                    "El servicio no existe o no está "
                    "asignado a este usuario."
                ),
            },
            status=404,
        )

    def _clean_dni(
        self,
        value,
    ):
        """
        Devuelve únicamente dígitos.
        Para DNI peruano se exigen 8 dígitos.
        """
        return re.sub(
            r"\D",
            "",
            str(
                value
                or ""
            ),
        )

    def _clean_text(
        self,
        value,
    ):
        if value in (
            None,
            False,
        ):
            return ""

        return str(
            value
        ).strip()

    def _serialize_contact(
        self,
        contact,
        company,
    ):
        if not contact:
            return False

        identification_type = False

        if (
            "l10n_latam_identification_type_id"
            in contact._fields
            and
            contact.l10n_latam_identification_type_id
        ):
            identification_type = self._many2one(
                contact.l10n_latam_identification_type_id
            )

        return {
            "id": contact.id,
            "name": (
                contact.name
                or ""
            ),
            "dni": (
                contact.vat
                if "vat" in contact._fields
                else False
            ),
            "phone": (
                contact.phone
                if "phone" in contact._fields
                else False
            ),
            "mobile": (
                contact.phone
                if "phone" in contact._fields
                else False
            ),
            "email": (
                contact.email
                if "email" in contact._fields
                else False
            ),
            "identification_type": (
                identification_type
            ),
            "company": (
                self._many2one(
                    company
                )
                if company
                else False
            ),
        }

    def _get_ticket_company(
        self,
        ticket,
    ):
        """
        Devuelve la empresa comercial del ticket.

        Si partner_id ya es la empresa, commercial_partner_id
        será la misma empresa.
        """
        partner = (
            ticket.partner_id
            if ticket.partner_id
            else False
        )

        if not partner:
            return False

        commercial = getattr(
            partner,
            "commercial_partner_id",
            False,
        )

        return (
            commercial
            or partner
        )

    def _find_contact_by_dni(
        self,
        company,
        dni,
    ):
        """
        Busca el DNI dentro del alcance autorizado de la empresa
        del ticket.

        Se consideran válidos:
        1) El propio registro de la empresa.
        2) Cualquier contacto de su jerarquía comercial.
        3) Un contacto vinculado mediante whatsapp_company_ids.

        Se normaliza el VAT en Python para evitar perder
        coincidencias por espacios o signos.
        """
        if (
            not company
            or
            not dni
        ):
            return False

        Partner = request.env[
            "res.partner"
        ]

        relation_domain = [
            "|",
            (
                "id",
                "=",
                company.id,
            ),
            (
                "commercial_partner_id",
                "=",
                company.id,
            ),
        ]

        if (
            "whatsapp_company_ids"
            in Partner._fields
        ):
            relation_domain = [
                "|",
                (
                    "whatsapp_company_ids",
                    "in",
                    [company.id],
                ),
            ] + relation_domain

        candidates = Partner.search(
            [
                (
                    "vat",
                    "!=",
                    False,
                ),
            ] + relation_domain,
            order="id asc",
        )

        for contact in candidates:
            contact_dni = self._clean_dni(
                contact.vat
            )

            if contact_dni == dni:
                return contact

        return False

    def _get_company_contacts(
        self,
        company,
    ):
        """
        Devuelve las personas vinculadas con la empresa del ticket.

        Un contacto puede estar relacionado con varias empresas. Por eso
        se consideran tanto los contactos de la jerarquía comercial como
        los vinculados mediante whatsapp_company_ids. La búsqueda devuelve
        cada res.partner una sola vez y no modifica ninguna relación.
        """
        if not company:
            return request.env["res.partner"]

        Partner = request.env["res.partner"]

        relation_domain = [
            (
                "commercial_partner_id",
                "=",
                company.id,
            ),
        ]

        if "whatsapp_company_ids" in Partner._fields:
            relation_domain = [
                "|",
                (
                    "commercial_partner_id",
                    "=",
                    company.id,
                ),
                (
                    "whatsapp_company_ids",
                    "in",
                    [company.id],
                ),
            ]

        domain = [
            (
                "id",
                "!=",
                company.id,
            ),
            (
                "is_company",
                "=",
                False,
            ),
        ]

        if "active" in Partner._fields:
            domain.append(
                (
                    "active",
                    "=",
                    True,
                )
            )

        return Partner.search(
            domain + relation_domain,
            order="name asc, id asc",
        )

    def _find_any_contact_by_dni(
        self,
        dni,
    ):
        """
        Busca un contacto existente fuera del alcance del ticket.
        Se usa solamente para evitar duplicarlo y poder vincularlo
        posteriormente mediante whatsapp_company_ids.
        """
        if not dni:
            return False

        Partner = request.env["res.partner"]

        exact = Partner.search(
            [("vat", "=", dni)],
            order="id asc",
            limit=1,
        )

        if exact:
            return exact

        candidates = Partner.search(
            [("vat", "ilike", dni)],
            order="id asc",
            limit=100,
        )

        for contact in candidates:
            if self._clean_dni(contact.vat) == dni:
                return contact

        return False

    def _lookup_dni_reniec(
        self,
        dni,
    ):
        """
        Replica la consulta DNI utilizada por el módulo
        pc_l10n_pe_vat_sunat, pero sin impedir el flujo cuando
        RENIEC no encuentra información o no está disponible.
        """
        try:
            response = requests.get(
                "https://api.apis.net.pe/v1/dni",
                params={"numero": dni},
                timeout=12,
            )

            if response.status_code != 200:
                _logger.info(
                    "[APP APPROVAL] RENIEC sin resultado "
                    "dni=%s status=%s",
                    dni,
                    response.status_code,
                )
                return ""

            data = response.json()

            name = " ".join(
                part
                for part in [
                    self._clean_text(data.get("nombres")),
                    self._clean_text(
                        data.get("apellidoPaterno")
                    ),
                    self._clean_text(
                        data.get("apellidoMaterno")
                    ),
                ]
                if part
            ).strip()

            return name

        except Exception as exc:
            _logger.warning(
                "[APP APPROVAL] Consulta RENIEC no disponible "
                "dni=%s error=%s",
                dni,
                exc,
            )
            return ""

    def _find_legacy_contact_by_name(
        self,
        company,
        name,
    ):
        """
        Localiza de forma conservadora un único contacto antiguo
        que heredó el RUC de la empresa en lugar de conservar su DNI.
        """
        name = self._clean_text(name)

        if not company or not name:
            return False

        candidates = request.env[
            "res.partner"
        ].search(
            [
                ("id", "!=", company.id),
                (
                    "commercial_partner_id",
                    "=",
                    company.id,
                ),
                ("name", "=ilike", name),
            ],
            order="id asc",
            limit=2,
        )

        if len(candidates) != 1:
            return False

        contact = candidates[0]
        contact_document = self._clean_dni(
            contact.vat
        )
        company_document = self._clean_dni(
            company.vat
        )

        inherited_company_document = bool(
            company_document
            and contact_document == company_document
        )

        invalid_person_document = (
            not contact_document
            or len(contact_document) != 8
        )

        if not (
            inherited_company_document
            or invalid_person_document
        ):
            return False

        return contact

    def _repair_legacy_contact(
        self,
        contact,
        company,
        values,
    ):
        """
        Separa el contacto de la jerarquía comercial para evitar
        que herede nuevamente el RUC, conserva el vínculo mediante
        whatsapp_company_ids y guarda su DNI personal.
        """
        Partner = request.env["res.partner"]

        if (
            not contact
            or not company
            or "whatsapp_company_ids"
            not in Partner._fields
        ):
            return False

        contact.write(
            {
                "parent_id": False,
                "company_type": "person",
                "type": "contact",
                "whatsapp_company_ids": [
                    (4, company.id),
                ],
            }
        )

        update_values = {
            "name": values["name"],
            "vat": values["dni"],
            "phone": values["mobile"],
            "email": values["email"],
        }

        identification_type = (
            self._find_dni_identification_type()
        )

        if (
            identification_type
            and
            "l10n_latam_identification_type_id"
            in Partner._fields
        ):
            update_values[
                "l10n_latam_identification_type_id"
            ] = identification_type.id

        contact.write(update_values)

        if self._clean_dni(contact.vat) != values["dni"]:
            return False

        return contact

    def _contact_belongs_to_company(
        self,
        contact,
        company,
    ):
        """
        Aplica el mismo alcance usado para mostrar los equipos
        a clientes vinculados por WhatsApp.
        """
        if not contact or not company:
            return False

        if contact.id == company.id:
            return True

        commercial = getattr(
            contact,
            "commercial_partner_id",
            False,
        )

        if (
            commercial
            and commercial.id == company.id
        ):
            return True

        if (
            "whatsapp_company_ids"
            in contact._fields
            and company.id
            in contact.whatsapp_company_ids.ids
        ):
            return True

        return False

    def _find_dni_identification_type(
        self,
    ):
        """
        Intenta localizar dinámicamente el tipo de identificación
        DNI existente en Odoo.

        No se fija un XML ID de otro módulo para mantener
        esta funcionalidad desacoplada.
        """
        try:
            IdentificationType = request.env[
                "l10n_latam.identification.type"
            ]
        except Exception:
            return False

        domain = [
            (
                "name",
                "ilike",
                "DNI",
            ),
        ]

        if (
            "active"
            in IdentificationType._fields
        ):
            domain.append(
                (
                    "active",
                    "=",
                    True,
                )
            )

        return IdentificationType.search(
            domain,
            limit=1,
        )

    def _validate_contact_payload(
        self,
        data,
    ):
        dni = self._clean_dni(
            data.get(
                "dni"
            )
        )

        name = self._clean_text(
            data.get(
                "name"
            )
        )

        mobile = self._clean_text(
            data.get(
                "mobile"
            )
        )

        email = self._clean_text(
            data.get(
                "email"
            )
        )

        errors = []

        if len(dni) != 8:
            errors.append(
                "El DNI debe contener exactamente 8 dígitos."
            )

        if not name:
            errors.append(
                "El nombre es obligatorio."
            )

        if not mobile:
            errors.append(
                "El celular es obligatorio."
            )

        if not email:
            errors.append(
                "El correo es obligatorio."
            )
        elif (
            "@" not in email
            or
            "." not in email.split(
                "@"
            )[-1]
        ):
            errors.append(
                "El correo no tiene un formato válido."
            )

        return {
            "dni": dni,
            "name": name,
            "mobile": mobile,
            "email": email,
            "errors": errors,
        }

    def _get_contact_for_company(
        self,
        company,
        contact_id,
    ):
        try:
            contact_id = int(contact_id or 0)
        except Exception:
            contact_id = 0

        if not company or not contact_id:
            return False

        contact = request.env["res.partner"].search(
            [
                ("id", "=", contact_id),
            ],
            limit=1,
        )

        if not self._contact_belongs_to_company(
            contact,
            company,
        ):
            return False

        return contact

    def _safe_signature_base64(
        self,
        value,
    ):
        if not value:
            return False, False

        value = str(value).strip()

        if "," in value:
            value = value.split(",", 1)[1]

        try:
            decoded = base64.b64decode(
                value,
                validate=True,
            )
        except Exception:
            return False, False

        if not decoded:
            return False, False

        if len(decoded) > 3 * 1024 * 1024:
            return False, False

        is_png = decoded.startswith(
            b"\x89PNG\r\n\x1a\n"
        )
        is_jpeg = decoded.startswith(
            b"\xff\xd8\xff"
        )

        if not (is_png or is_jpeg):
            return False, False

        return value, decoded

    def _approval_required_fields(self):
        return {
            "conformidad_contacto_id",
            "conformidad_nombre",
            "conformidad_dni",
            "conformidad_celular",
            "conformidad_correo",
            "conformidad_firma",
            "conformidad_firma_filename",
            "conformidad_fecha",
            "conformidad_tecnico_id",
            "conformidad_registrada",
            "conformidad_informe_huella",
            "conformidad_firma_item_id",
            "informe_id",
            "informe_generado",
            "informe_huella_datos",
            "requiere_control_externo",
        }

    def _approval_missing_fields(self, ticket):
        missing_fields = sorted(
            self._approval_required_fields()
            - set(ticket._fields.keys())
        )

        if missing_fields:
            _logger.error(
                "[APP APPROVAL] Campos de conformidad faltantes "
                "en ticket.alquiler: %s",
                ", ".join(missing_fields),
            )
        else:
            _logger.info(
                "[APP APPROVAL] Todos los campos de conformidad "
                "están registrados en ticket.alquiler."
            )

        return missing_fields

    def _approval_signature_text(self, ticket):
        signature = (
            ticket.conformidad_firma
            if (
                "conformidad_firma" in ticket._fields
                and ticket.conformidad_firma
            )
            else False
        )

        if not signature:
            return ""

        if isinstance(signature, bytes):
            try:
                return signature.decode("ascii")
            except Exception:
                return ""

        return str(signature)

    def _approval_datetime_peru(self, ticket):
        signed_at = (
            ticket.conformidad_fecha
            if (
                "conformidad_fecha" in ticket._fields
                and ticket.conformidad_fecha
            )
            else False
        )

        if not signed_at:
            return ""

        try:
            peru_ticket = ticket.with_context(
                tz="America/Lima"
            )
            peru_datetime = fields.Datetime.context_timestamp(
                peru_ticket,
                fields.Datetime.to_datetime(signed_at),
            )
            return peru_datetime.strftime(
                "%d/%m/%Y %H:%M"
            )
        except Exception:
            _logger.exception(
                "[APP APPROVAL] No se pudo convertir la fecha "
                "del visto bueno a America/Lima ticket_id=%s",
                ticket.id,
            )
            return self._clean_text(signed_at)

    def _approval_report_revision(self, ticket):
        # Misma revisión que devuelve AppServiceController en el detalle.
        content = "%s:%s" % (int(bool(ticket.informe_generado)), ticket.informe_id or "")
        return hashlib.sha256(content.encode("utf-8")).hexdigest()

    def _serialize_approval(self, ticket):
        _logger.info(
            "[APP APPROVAL] Serializando conformidad ticket_id=%s",
            ticket.id,
        )

        contact = (
            ticket.conformidad_contacto_id
            if (
                "conformidad_contacto_id" in ticket._fields
                and ticket.conformidad_contacto_id
            )
            else False
        )

        technician = (
            ticket.conformidad_tecnico_id
            if (
                "conformidad_tecnico_id" in ticket._fields
                and ticket.conformidad_tecnico_id
            )
            else False
        )

        registered = bool(ticket.conformidad_registrada)
        report_ready = False
        if ticket.informe_generado and ticket.informe_huella_datos and ticket.informe_id:
            try:
                report_ready = bool(
                    ticket._conformidad_huella_actual()
                    and ticket.informe_huella_datos == ticket._calcular_huella_datos_informe()
                )
            except Exception as exc:
                _logger.warning("[APP APPROVAL] No se verificó la vigencia ticket=%s (%s)",
                                ticket.id, type(exc).__name__)

        # La conformidad no desaparece si la descarga de SharePoint falla.
        # Se devuelve el estado registrado y se informa aparte la disponibilidad.
        signature = ""
        signature_unavailable = False
        try:
            signature = self._approval_signature_text(ticket)
        except Exception as exc:
            signature_unavailable = True
            _logger.warning("[APP APPROVAL] Firma no disponible ticket=%s (%s)",
                            ticket.id, type(exc).__name__)

        has_signature = bool(
            ticket.conformidad_firma_item_id or signature or registered
        )

        return {
            "required": bool(ticket.requiere_control_externo),
            "report_generated": bool(ticket.informe_generado),
            "report_ready": report_ready,
            "report_revision": self._approval_report_revision(ticket),
            "can_register": bool(
                report_ready and not has_signature
                and ticket.estado in ("proceso", "en_ruta", "en_sitio", "en_revision")
            ),
            "signature_available": bool(signature) and not signature_unavailable,
            "registered": bool(
                ticket.conformidad_registrada
                if "conformidad_registrada" in ticket._fields
                else False
            ),
            "contact": (
                self._many2one(contact)
                if contact
                else False
            ),
            "name": (
                ticket.conformidad_nombre
                if "conformidad_nombre" in ticket._fields
                else False
            ),
            "dni": (
                ticket.conformidad_dni
                if "conformidad_dni" in ticket._fields
                else False
            ),
            "mobile": (
                ticket.conformidad_celular
                if "conformidad_celular" in ticket._fields
                else False
            ),
            "email": (
                ticket.conformidad_correo
                if "conformidad_correo" in ticket._fields
                else False
            ),
            "signed_at": self._approval_datetime_peru(
                ticket
            ),
            "signed_at_timezone": "America/Lima",
            "technician": (
                self._many2one(technician)
                if technician
                else False
            ),
            "has_signature": has_signature,
            "signature": signature,
            "signature_filename": (
                ticket.conformidad_firma_filename
                if (
                    "conformidad_firma_filename"
                    in ticket._fields
                )
                else False
            ),
        }

    # ============================================================
    # LISTAR CONTACTOS VINCULADOS A LA EMPRESA DEL TICKET
    # GET /api/app/services/<id>/approval/contacts
    # ============================================================

    @http.route(
        (
            "/api/app/services/<int:service_id>"
            "/approval/contacts"
        ),
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def service_approval_contacts(
        self,
        service_id,
        **kwargs,
    ):
        _logger.info(
            "[APP APPROVAL] GET /approval/contacts iniciado "
            "service_id=%s",
            service_id,
        )

        user, error = self._require_user()

        if error:
            return error

        try:
            ticket = self._approval_get_service(
                service_id,
                user,
            )

            if not ticket:
                return self._approval_service_not_found_response()

            company = self._get_ticket_company(ticket)

            if not company:
                return self._json_response(
                    {
                        "success": False,
                        "code": "SERVICE_WITHOUT_CLIENT",
                        "message": (
                            "El ticket no tiene una empresa "
                            "cliente asociada."
                        ),
                    },
                    status=400,
                )

            contacts = self._get_company_contacts(company)
            serialized_contacts = [
                self._serialize_contact(contact, company)
                for contact in contacts
            ]

            _logger.info(
                "[APP APPROVAL] Contactos vinculados encontrados "
                "service_id=%s company_id=%s cantidad=%s",
                service_id,
                company.id,
                len(serialized_contacts),
            )

            return self._json_response(
                {
                    "success": True,
                    "client": self._many2one(company),
                    "count": len(serialized_contacts),
                    "contacts": serialized_contacts,
                }
            )

        except Exception as exc:
            _logger.exception(
                "[APP APPROVAL] ERROR GET /approval/contacts "
                "service_id=%s error=%s",
                service_id,
                exc,
            )
            return self._error_response(exc)

    # ============================================================
    # BUSCAR CONTACTO POR DNI
    # GET /api/app/services/<id>/approval/contact?dni=12345678
    # ============================================================

    @http.route(
        (
            "/api/app/services/<int:service_id>"
            "/approval/contact"
        ),
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def service_approval_contact_find(
        self,
        service_id,
        **kwargs,
    ):
        _logger.info(
            "[APP APPROVAL] GET /approval/contact iniciado "
            "service_id=%s dni=%s",
            service_id,
            kwargs.get("dni")
            or request.httprequest.args.get("dni"),
        )

        user, error = self._require_user()

        if error:
            return error

        try:
            ticket = self._approval_get_service(
                service_id,
                user,
            )

            if not ticket:
                return (
                    self
                    ._approval_service_not_found_response()
                )

            company = self._get_ticket_company(
                ticket
            )

            if not company:
                return self._json_response(
                    {
                        "success": False,
                        "code": "SERVICE_WITHOUT_CLIENT",
                        "message": (
                            "El ticket no tiene una empresa "
                            "cliente asociada."
                        ),
                    },
                    status=400,
                )

            dni = self._clean_dni(
                kwargs.get(
                    "dni"
                )
                or
                request.httprequest.args.get(
                    "dni"
                )
            )

            if len(dni) != 8:
                return self._json_response(
                    {
                        "success": False,
                        "code": "INVALID_DNI",
                        "message": (
                            "El DNI debe contener "
                            "exactamente 8 dígitos."
                        ),
                    },
                    status=400,
                )

            contact = self._find_contact_by_dni(
                company,
                dni,
            )

            if not contact:
                existing_contact = (
                    self._find_any_contact_by_dni(
                        dni
                    )
                )

                if existing_contact:
                    return self._json_response(
                        {
                            "success": True,
                            "found": False,
                            "dni": dni,
                            "source": "res_partner",
                            "prefill": {
                                "name": (
                                    existing_contact.name
                                    or ""
                                ),
                                "mobile": (
                                    existing_contact.phone
                                    or ""
                                ),
                                "email": (
                                    existing_contact.email
                                    or ""
                                ),
                            },
                            "client": self._many2one(
                                company
                            ),
                            "message": (
                                "El DNI ya existe en Odoo. "
                                "Completa los datos faltantes; "
                                "al guardar se vinculará con "
                                "este cliente para WhatsApp."
                            ),
                        }
                    )

                reniec_name = self._lookup_dni_reniec(
                    dni
                )

                legacy_contact = False

                if reniec_name:
                    legacy_contact = (
                        self._find_legacy_contact_by_name(
                            company,
                            reniec_name,
                        )
                    )

                if legacy_contact:
                    return self._json_response(
                        {
                            "success": True,
                            "found": False,
                            "dni": dni,
                            "source": "legacy_contact",
                            "prefill": {
                                "name": (
                                    legacy_contact.name
                                    or reniec_name
                                ),
                                "mobile": (
                                    legacy_contact.phone
                                    or ""
                                ),
                                "email": (
                                    legacy_contact.email
                                    or ""
                                ),
                            },
                            "client": self._many2one(
                                company
                            ),
                            "message": (
                                "Encontramos un contacto antiguo "
                                "con el RUC heredado del cliente. "
                                "Completa los datos faltantes; "
                                "se corregirá automáticamente "
                                "al guardar."
                            ),
                        }
                    )

                _logger.info(
                    "[APP APPROVAL] Contacto NO encontrado "
                    "service_id=%s company_id=%s dni=%s "
                    "reniec_found=%s",
                    service_id,
                    company.id,
                    dni,
                    bool(reniec_name),
                )

                return self._json_response(
                    {
                        "success": True,
                        "found": False,
                        "dni": dni,
                        "source": (
                            "reniec"
                            if reniec_name
                            else "manual"
                        ),
                        "prefill": {
                            "name": reniec_name,
                            "mobile": "",
                            "email": "",
                        },
                        "client": self._many2one(
                            company
                        ),
                        "message": (
                            "Datos encontrados en RENIEC. "
                            "Completa el celular y el correo."
                            if reniec_name
                            else
                            "El DNI no fue encontrado en Odoo "
                            "ni en RENIEC. Ingresa manualmente "
                            "el nombre, celular y correo."
                        ),
                    }
                )

            _logger.info(
                "[APP APPROVAL] Contacto encontrado "
                "service_id=%s contact_id=%s dni=%s",
                service_id,
                contact.id,
                dni,
            )

            return self._json_response(
                {
                    "success": True,
                    "found": True,
                    "contact": self._serialize_contact(
                        contact,
                        company,
                    ),
                }
            )

        except Exception as exc:
            _logger.exception(
                "[APP APPROVAL] ERROR GET /approval/contact "
                "service_id=%s error=%s",
                service_id,
                exc,
            )
            return self._error_response(
                exc
            )

    # ============================================================
    # CREAR CONTACTO PARA LA EMPRESA DEL TICKET
    #
    # POST /api/app/services/<id>/approval/contact
    #
    # JSON:
    # {
    #     "dni": "12345678",
    #     "name": "JUAN PEREZ",
    #     "mobile": "999999999",
    #     "email": "juan@empresa.com"
    # }
    # ============================================================

    @http.route(
        (
            "/api/app/services/<int:service_id>"
            "/approval/contact"
        ),
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=True,
    )
    def service_approval_contact_create(
        self,
        service_id,
        **kwargs,
    ):
        _logger.info(
            "[APP APPROVAL] POST /approval/contact iniciado "
            "service_id=%s",
            service_id,
        )

        user, error = self._require_user()

        if error:
            return error

        try:
            ticket = self._approval_get_service(
                service_id,
                user,
            )

            if not ticket:
                return (
                    self
                    ._approval_service_not_found_response()
                )

            if ticket.estado == "finalizado":
                return self._json_response(
                    {
                        "success": False,
                        "code": "SERVICE_READ_ONLY",
                        "message": (
                            "No se puede crear o modificar "
                            "el contacto de conformidad de "
                            "un ticket finalizado."
                        ),
                    },
                    status=409,
                )

            company = self._get_ticket_company(
                ticket
            )

            if not company:
                return self._json_response(
                    {
                        "success": False,
                        "code": "SERVICE_WITHOUT_CLIENT",
                        "message": (
                            "El ticket no tiene una empresa "
                            "cliente asociada."
                        ),
                    },
                    status=400,
                )

            data = self._get_json_body()

            values = self._validate_contact_payload(
                data
            )

            if values[
                "errors"
            ]:
                return self._json_response(
                    {
                        "success": False,
                        "code": "INVALID_CONTACT_DATA",
                        "message": (
                            "No se puede registrar el contacto."
                        ),
                        "errors": values[
                            "errors"
                        ],
                    },
                    status=400,
                )

            existing = self._find_contact_by_dni(
                company,
                values[
                    "dni"
                ],
            )

            if existing:
                return self._json_response(
                    {
                        "success": True,
                        "created": False,
                        "already_exists": True,
                        "message": (
                            "El contacto ya estaba registrado "
                            "para este cliente."
                        ),
                        "contact": self._serialize_contact(
                            existing,
                            company,
                        ),
                    }
                )

            Partner = request.env[
                "res.partner"
            ]

            existing_unlinked = (
                self._find_any_contact_by_dni(
                    values["dni"]
                )
            )

            if (
                existing_unlinked
                and "whatsapp_company_ids"
                in Partner._fields
            ):
                link_values = {
                    "whatsapp_company_ids": [
                        (4, company.id),
                    ],
                }

                if values["mobile"]:
                    link_values["phone"] = values["mobile"]

                if values["email"]:
                    link_values["email"] = values["email"]

                existing_unlinked.write(link_values)

                ticket.message_post(
                    body=(
                        "Contacto existente vinculado para "
                        "el visto bueno desde Copier OS App:<br/>"
                        f"<b>{existing_unlinked.name}</b><br/>"
                        f"DNI: {values['dni']}<br/>"
                        f"Empresa vinculada: {company.name}"
                    ),
                    message_type="notification",
                )

                return self._json_response(
                    {
                        "success": True,
                        "created": False,
                        "already_exists": True,
                        "linked_by_whatsapp": True,
                        "message": (
                            "El contacto existente fue vinculado "
                            "correctamente con este cliente."
                        ),
                        "contact": self._serialize_contact(
                            existing_unlinked,
                            company,
                        ),
                    }
                )

            legacy_contact = (
                self._find_legacy_contact_by_name(
                    company,
                    values["name"],
                )
            )

            if legacy_contact:
                repaired_contact = (
                    self._repair_legacy_contact(
                        legacy_contact,
                        company,
                        values,
                    )
                )

                if repaired_contact:
                    ticket.message_post(
                        body=(
                            "Contacto antiguo corregido para "
                            "el visto bueno desde Copier OS App:<br/>"
                            f"<b>{repaired_contact.name}</b><br/>"
                            f"DNI: {values['dni']}<br/>"
                            f"Empresa vinculada: {company.name}"
                        ),
                        message_type="notification",
                    )

                    return self._json_response(
                        {
                            "success": True,
                            "created": False,
                            "already_exists": True,
                            "legacy_repaired": True,
                            "message": (
                                "El contacto existente fue corregido "
                                "y vinculado correctamente."
                            ),
                            "contact": self._serialize_contact(
                                repaired_contact,
                                company,
                            ),
                        }
                    )

            partner_vals = {
                "name": values[
                    "name"
                ],
                "company_type": "person",
                "type": "contact",
                "vat": values[
                    "dni"
                ],
                "phone": values[
                    "mobile"
                ],
                "email": values[
                    "email"
                ],
            }

            if (
                "whatsapp_company_ids"
                in Partner._fields
            ):
                partner_vals[
                    "whatsapp_company_ids"
                ] = [
                    (4, company.id),
                ]
            else:
                # Compatibilidad para instalaciones que aún no
                # tengan el vínculo múltiple de WhatsApp.
                partner_vals[
                    "parent_id"
                ] = company.id

            identification_type = (
                self
                ._find_dni_identification_type()
            )

            if (
                identification_type
                and
                "l10n_latam_identification_type_id"
                in Partner._fields
            ):
                partner_vals[
                    "l10n_latam_identification_type_id"
                ] = identification_type.id

            _logger.info(
                "[APP APPROVAL] Creando contacto "
                "service_id=%s company_id=%s dni=%s name=%s",
                service_id,
                company.id,
                values["dni"],
                values["name"],
            )

            contact = Partner.create(
                partner_vals
            )

            _logger.info(
                "[APP APPROVAL] Contacto creado contact_id=%s",
                contact.id,
            )

            ticket.message_post(
                body=(
                    "Contacto para visto bueno creado "
                    "desde Copier OS App:<br/>"
                    f"<b>{contact.name}</b><br/>"
                    f"DNI: {values['dni']}<br/>"
                    f"Celular: {values['mobile']}<br/>"
                    f"Correo: {values['email']}"
                ),
                message_type="notification",
            )

            return self._json_response(
                {
                    "success": True,
                    "created": True,
                    "already_exists": False,
                    "message": (
                        "Contacto registrado correctamente "
                        "para este cliente."
                    ),
                    "contact": self._serialize_contact(
                        contact,
                        company,
                    ),
                },
                status=201,
            )

        except Exception as exc:
            _logger.exception(
                "[APP APPROVAL] ERROR POST /approval/contact "
                "service_id=%s error=%s",
                service_id,
                exc,
            )
            return self._error_response(
                exc
            )

    # ============================================================
    # CONSULTAR VISTO BUENO
    # GET /api/app/services/<id>/approval
    # ============================================================

    @http.route(
        (
            "/api/app/services/<int:service_id>"
            "/approval"
        ),
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=True,
    )
    def service_approval_get(
        self,
        service_id,
        **kwargs,
    ):
        _logger.info(
            "[APP APPROVAL] GET /approval iniciado service_id=%s",
            service_id,
        )

        user, error = self._require_user()

        if error:
            _logger.warning(
                "[APP APPROVAL] GET /approval sin sesión válida "
                "service_id=%s",
                service_id,
            )
            return error

        try:
            _logger.info(
                "[APP APPROVAL] Usuario autenticado user_id=%s login=%s",
                user.id,
                user.login,
            )

            ticket = self._approval_get_service(
                service_id,
                user,
            )

            if not ticket:
                return self._approval_service_not_found_response()

            missing_fields = self._approval_missing_fields(
                ticket
            )

            if missing_fields:
                return self._json_response(
                    {
                        "success": False,
                        "code": "APPROVAL_MODEL_NOT_READY",
                        "message": (
                            "La estructura de visto bueno todavía "
                            "no está disponible en Odoo. "
                            "Actualiza primero el módulo SAT."
                        ),
                        "missing_fields": missing_fields,
                    },
                    status=500,
                )

            approval_data = self._serialize_approval(
                ticket
            )

            _logger.info(
                "[APP APPROVAL] GET /approval OK "
                "service_id=%s registered=%s has_signature=%s",
                service_id,
                approval_data.get("registered"),
                approval_data.get("has_signature"),
            )

            return self._json_response(
                {
                    "success": True,
                    "approval": approval_data,
                }
            )

        except Exception as exc:
            _logger.exception(
                "[APP APPROVAL] ERROR GET /approval "
                "service_id=%s error=%s",
                service_id,
                exc,
            )
            return self._error_response(exc)

    # ============================================================
    # REGISTRAR VISTO BUENO + FIRMA
    # POST /api/app/services/<id>/approval
    # ============================================================

    @http.route(
        (
            "/api/app/services/<int:service_id>"
            "/approval"
        ),
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=True,
    )
    def service_approval_register(
        self,
        service_id,
        **kwargs,
    ):
        user, error = self._require_user()
        if error:
            return error

        try:
            ticket = self._approval_get_service(service_id, user)
            if not ticket:
                return self._approval_service_not_found_response()

            missing_fields = self._approval_missing_fields(ticket)
            if missing_fields:
                return self._json_response({
                    "success": False,
                    "code": "APPROVAL_MODEL_NOT_READY",
                    "message": "Primero debe actualizarse el módulo SAT con ticket_service_approval.py.",
                    "missing_fields": missing_fields,
                }, status=500)

            data = self._get_json_body()
            if not isinstance(data, dict):
                return self._json_response({
                    "success": False, "code": "INVALID_APPROVAL_DATA",
                    "message": "Debe enviar los datos de conformidad en un objeto JSON.",
                }, status=400)

            ticket.check_access("write")
            equipo_id = ticket.product_alquiler.id
            # Mismo orden que el cierre y el modelo de firma: equipo -> ticket.
            if equipo_id:
                request.env.cr.execute(
                    "SELECT id FROM alquiler WHERE id = %s FOR UPDATE", (equipo_id,)
                )
                ticket.product_alquiler.invalidate_recordset()
            request.env.cr.execute(
                "SELECT id FROM ticket_alquiler WHERE id = %s FOR UPDATE", (ticket.id,)
            )
            ticket.invalidate_recordset()
            ticket.check_access("write")
            if ticket.responsable.id != user.id:
                return self._approval_service_not_found_response()
            if ticket.product_alquiler.id != equipo_id:
                return self._json_response({
                    "success": False, "code": "SERVICE_CHANGED",
                    "message": "El equipo del ticket cambió. Actualice el servicio antes de continuar.",
                }, status=409)

            if ticket.estado == "finalizado":
                return self._json_response({
                    "success": False, "code": "SERVICE_READ_ONLY",
                    "message": "No se puede registrar o modificar el visto bueno de un ticket finalizado.",
                }, status=409)
            if ticket.estado not in ("proceso", "en_ruta", "en_sitio", "en_revision"):
                return self._json_response({
                    "success": False, "code": "SERVICE_NOT_IN_PROGRESS",
                    "message": "El servicio debe estar en atención antes de registrar el visto bueno.",
                }, status=409)

            if not ticket._conformidad_huella_actual():
                return self._json_response({
                    "success": False, "code": "REPORT_REQUIRED",
                    "message": "Primero genere y revise el informe técnico del servicio.",
                }, status=409)

            # El teléfono debe reenviar la revisión del HTML que se mostró
            # al cliente. Nunca asociar una firma dibujada a un informe nuevo.
            expected_revision = data.get("report_revision")
            if not isinstance(expected_revision, str) or not expected_revision:
                return self._json_response({
                    "success": False, "code": "REPORT_REVISION_REQUIRED",
                    "message": "Actualice la aplicación y vuelva a abrir el informe antes de firmar.",
                }, status=409)
            if expected_revision != self._approval_report_revision(ticket):
                return self._json_response({
                    "success": False, "code": "REPORT_CHANGED",
                    "message": "El informe cambió. Vuelva a revisarlo y solicite una nueva firma.",
                }, status=409)
            if ticket.informe_huella_datos != ticket._calcular_huella_datos_informe():
                return self._json_response({
                    "success": False, "code": "REPORT_OUTDATED",
                    "message": "Los datos técnicos cambiaron. Genere nuevamente el informe y revíselo antes de firmar.",
                }, status=409)

            company = self._get_ticket_company(ticket)
            if not company:
                return self._json_response({
                    "success": False, "code": "SERVICE_WITHOUT_CLIENT",
                    "message": "El ticket no tiene una empresa cliente asociada.",
                }, status=400)

            contact = self._get_contact_for_company(company, data.get("contact_id"))
            # Igual que la búsqueda existente: seleccionar una persona, no
            # modificar el RUC o los datos corporativos al firmar.
            if not contact or contact.is_company:
                return self._json_response({
                    "success": False, "code": "INVALID_APPROVAL_CONTACT",
                    "message": "Seleccione un contacto personal válido de la empresa del ticket.",
                }, status=400)

            values = self._validate_contact_payload(data)
            if values["errors"]:
                return self._json_response({
                    "success": False, "code": "INVALID_APPROVAL_DATA",
                    "message": "Los datos de quien da conformidad no están completos.",
                    "errors": values["errors"],
                }, status=400)

            signature_base64, signature_bytes = self._safe_signature_base64(data.get("signature"))
            if not signature_base64 or not signature_bytes:
                return self._json_response({
                    "success": False, "code": "INVALID_SIGNATURE",
                    "message": "La firma es obligatoria y debe ser una imagen PNG o JPEG válida de hasta 3 MB.",
                }, status=400)

            if ticket.conformidad_registrada:
                # Un reintento idéntico no vuelve a subir la firma a SharePoint
                # ni permite actualizar el contacto asociado al documento.
                approval = self._serialize_approval(ticket)
                _, current_bytes = self._safe_signature_base64(approval["signature"])
                same_person = (
                    ticket.conformidad_contacto_id == contact
                    and ticket.conformidad_nombre == values["name"]
                    and ticket.conformidad_dni == values["dni"]
                    and ticket.conformidad_celular == values["mobile"]
                    and ticket.conformidad_correo == values["email"]
                )
                if (same_person and current_bytes == signature_bytes
                        and ticket.conformidad_informe_huella == ticket._conformidad_huella_actual()):
                    return self._json_response({
                        "success": True, "message": "El visto bueno ya estaba registrado.",
                        "approval": approval,
                    })
                return self._json_response({
                    "success": False, "code": "APPROVAL_ALREADY_REGISTERED",
                    "message": "Ya existe una conformidad. Solicite su anulación autorizada antes de registrar otra.",
                    "approval": approval,
                }, status=409)

            # Dejar al modelo existente validar checklist, subpartes y, si
            # corresponde, GPS y evidencias. No generar informes al firmar.
            ticket._validar_informe_para_conformidad()

            contact_dni = self._clean_dni(contact.vat if "vat" in contact._fields else False)
            repair_contact = False
            if contact_dni and contact_dni != values["dni"]:
                company_document = self._clean_dni(company.vat)
                same_name = self._clean_text(contact.name).casefold() == values["name"].casefold()
                inherited_or_invalid = contact_dni == company_document or len(contact_dni) != 8
                repair_contact = bool(
                    contact.id != company.id and same_name and inherited_or_invalid
                )
                if not repair_contact:
                    return self._json_response({
                        "success": False, "code": "CONTACT_DNI_MISMATCH",
                        "message": "El DNI enviado no coincide con el contacto seleccionado.",
                    }, status=400)

            # Garantizar atomicidad local: si falla la firma, también se
            # revierten las correcciones o modificaciones del contacto.
            with request.env.cr.savepoint():
                if repair_contact:
                    repaired = self._repair_legacy_contact(contact, company, values)
                    if not repaired or self._clean_dni(repaired.vat) != values["dni"]:
                        raise UserError("No se pudo corregir el documento del contacto.")
                    contact = repaired

                if data.get("update_contact") is True:
                    contact.write({
                        "name": values["name"],
                        "phone": values["mobile"] or False,
                        "email": values["email"] or False,
                    })

                # El modelo genera el nombre del archivo, fecha, técnico,
                # huella y metadatos de Microsoft 365. No duplicar esa lógica.
                ticket.write({
                    "conformidad_contacto_id": contact.id,
                    "conformidad_nombre": values["name"],
                    "conformidad_dni": values["dni"],
                    "conformidad_celular": values["mobile"],
                    "conformidad_correo": values["email"],
                    "conformidad_firma": signature_base64,
                })
                ticket.invalidate_recordset()
                if not ticket.conformidad_registrada:
                    raise UserError("El visto bueno no quedó completo. No se guardaron cambios locales.")

                ticket.message_post(
                    body=Markup(
                        "✅ <b>Visto bueno del servicio registrado desde Copier OS App</b><br/>"
                        "Persona: %s<br/>Técnico: %s"
                    ) % (values["name"], user.name or "N/A"),
                    message_type="notification",
                )
                approval = self._serialize_approval(ticket)

            return self._json_response({
                "success": True,
                "message": "Visto bueno registrado correctamente.",
                "approval": approval,
            })

        except UserError as exc:
            return self._json_response({
                "success": False, "code": "APPROVAL_VALIDATION_ERROR",
                "message": str(exc),
            }, status=400)
        except Exception as exc:
            _logger.exception("[APP APPROVAL] ERROR POST /approval service_id=%s", service_id)
            return self._error_response(exc)
