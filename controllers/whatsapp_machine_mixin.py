# -*- coding: utf-8 -*-

import logging
import re

from odoo.http import request


_logger = logging.getLogger(__name__)


class WhatsAppMachineMixin:
    """
    Helpers compartidos para equipos alquilados y lectura básica de
    respuestas conversacionales.

    Se conserva la lógica funcional existente de:
    - enlaces de tóner y servicio;
    - búsqueda de equipos por contacto/empresa;
    - exclusión de estados cerrados/cancelados;
    - fallback de búsqueda por coincidencia de cliente/empresa;
    - selección por índice;
    - validación SI/NO, DNI, RUC y AnyDesk;
    - creación segura de registros en modelos Odoo.

    Las mejoras de esta versión se concentran en presentación y logs.
    """

    # ==========================================================
    # Enlaces configurables
    # ==========================================================
    def _get_base_url(self):
        return (
            request.env["ir.config_parameter"]
            .sudo()
            .get_param("web.base.url", "")
            .rstrip("/")
        )

    def _get_toner_url(
        self,
        partner=False,
        company=False,
        machine=False,
    ):
        """
        Genera el enlace configurado para el formulario web de tóner.

        Se mantiene la estructura existente:
            /toner/solicitar_toner?id_registro=...&user_name=...&phone_number=...
        """
        ICP = request.env["ir.config_parameter"].sudo()
        base = self._get_base_url()

        url = (
            ICP.get_param("sat.whatsapp_toner_url")
            or "%s/toner/solicitar_toner" % base
        )

        params = []

        if machine:
            params.append(
                "id_registro=%s" % machine.id
            )

        if partner:
            user_name = partner.name or ""
            user_name = (
                str(user_name)
                .strip()
                .replace(" ", "%20")
            )

            if user_name:
                params.append(
                    "user_name=%s" % user_name
                )

            phone = (
                getattr(
                    partner,
                    "whatsapp_number",
                    False,
                )
                or getattr(partner, "mobile", False)
                or getattr(partner, "phone", False)
                or ""
            )

            phone = (
                str(phone or "")
                .replace("+", "")
                .replace(" ", "")
                .strip()
            )

            if phone:
                params.append(
                    "phone_number=%s" % phone
                )

        if params:
            joiner = (
                "&"
                if "?" in url
                else "?"
            )
            url = "%s%s%s" % (
                url,
                joiner,
                "&".join(params),
            )

        _logger.debug(
            "[WA-MACHINE] URL tóner generada | "
            "partner_id=%s company_id=%s machine_id=%s",
            partner.id if partner else False,
            company.id if company else False,
            machine.id if machine else False,
        )

        return url

    def _get_service_url(
        self,
        partner=False,
        company=False,
        machine=False,
    ):
        """
        Genera el enlace configurado para el formulario web de servicio.

        Se mantiene la estructura existente:
            /ticket/reportar_incidencia?id_registro=...&user_name=...&phone_number=...
        """
        ICP = request.env["ir.config_parameter"].sudo()
        base = self._get_base_url()

        url = (
            ICP.get_param("sat.whatsapp_service_url")
            or "%s/ticket/reportar_incidencia" % base
        )

        params = []

        if machine:
            params.append(
                "id_registro=%s" % machine.id
            )

        if partner:
            user_name = (
                str(partner.name or "")
                .strip()
                .replace(" ", "%20")
            )

            if user_name:
                params.append(
                    "user_name=%s" % user_name
                )

            phone = (
                getattr(
                    partner,
                    "whatsapp_number",
                    False,
                )
                or getattr(partner, "mobile", False)
                or getattr(partner, "phone", False)
                or ""
            )

            phone = (
                str(phone or "")
                .replace("+", "")
                .replace(" ", "")
                .replace("@c.us", "")
                .strip()
            )

            if phone:
                params.append(
                    "phone_number=%s" % phone
                )

        if params:
            joiner = (
                "&"
                if "?" in url
                else "?"
            )
            url = "%s%s%s" % (
                url,
                joiner,
                "&".join(params),
            )

        _logger.debug(
            "[WA-MACHINE] URL servicio generada | "
            "partner_id=%s company_id=%s machine_id=%s",
            partner.id if partner else False,
            company.id if company else False,
            machine.id if machine else False,
        )

        return url

    # ==========================================================
    # Máquinas alquiladas
    # ==========================================================
    def _field_exists(
        self,
        model,
        field_name,
    ):
        return field_name in model._fields

    def _get_machine_label_parts(self, machine):
        """
        Obtiene modelo, serie y área de instalación para WhatsApp.

        Se mantiene la misma prioridad funcional:
        modelo -> nombre -> serie -> área de instalación.
        """
        name = (
            machine.display_name
            or machine.name
            or "Equipo"
        )

        model_name = ""

        for field in [
            "modelo_id",
            "model_id",
            "modelo",
            "model",
            "equipo_modelo_id",
        ]:
            if field in machine._fields:
                value = machine[field]

                if value:
                    model_name = (
                        value.display_name
                        if hasattr(value, "display_name")
                        else str(value)
                    )
                    break

        serie = ""

        for field in [
            "serie",
            "serial",
            "serial_number",
            "numero_serie",
            "nro_serie",
            "codigo_serie",
        ]:
            if (
                field in machine._fields
                and machine[field]
            ):
                serie = machine[field]
                break

        area = machine.ubicacion_instalacion if "ubicacion_instalacion" in machine._fields else False
        clean = lambda value: " ".join(str(value or "").split())
        return clean(model_name or name), clean(serie), clean(area)

    def _get_machine_label(self, machine):
        """Etiqueta compacta sin dirección completa, también para confirmaciones."""
        model_name, serie, area = self._get_machine_label_parts(machine)
        label = model_name
        if serie:
            label += " | Serie: %s" % serie
        if area:
            label += " | Área de instalación: %s" % area
        return label

    def _record_matches_partner_company(
        self,
        rec,
        partner=False,
        company=False,
    ):
        """
        Fallback de compatibilidad para instalaciones donde el modelo
        alquiler relaciona al cliente mediante campos distintos.
        """
        partner_ids = set()
        partner_names = set()
        partner_vats = set()

        if partner:
            partner_ids.add(
                partner.id
            )

            if partner.name:
                partner_names.add(
                    partner.name.strip().lower()
                )

            if partner.vat:
                partner_vats.add(
                    str(partner.vat).strip()
                )

        if company:
            partner_ids.add(
                company.id
            )

            if company.name:
                partner_names.add(
                    company.name.strip().lower()
                )

            if company.vat:
                partner_vats.add(
                    str(company.vat).strip()
                )

        if (
            not partner_ids
            and not partner_names
            and not partner_vats
        ):
            return False

        candidate_fields = [
            "partner_id",
            "cliente_id",
            "customer_id",
            "empresa_id",
            "company_partner_id",
            "res_partner_id",
            "contacto_id",
            "titular_id",
            "cliente",
            "empresa",
            "razon_social",
            "ruc",
            "vat",
        ]

        for field in candidate_fields:
            if field not in rec._fields:
                continue

            value = rec[field]

            if not value:
                continue

            if hasattr(value, "id"):
                if value.id in partner_ids:
                    return True

                if getattr(value, "name", False):
                    if (
                        value.name.strip().lower()
                        in partner_names
                    ):
                        return True

                if getattr(value, "vat", False):
                    if (
                        str(value.vat).strip()
                        in partner_vats
                    ):
                        return True

                continue

            value_text = str(value).strip()
            value_lower = value_text.lower()

            if value_lower in partner_names:
                return True

            if value_text in partner_vats:
                return True

        return False

    def _get_partner_machines(
        self,
        partner,
        limit=20,
    ):
        """
        Obtiene equipos alquilados relacionados con el contacto y su
        empresa activa.

        No cambia la estrategia existente:
        1. búsqueda directa por campos relacionales conocidos;
        2. exclusión de estados cerrados/cancelados;
        3. fallback de búsqueda amplia + validación manual.
        """
        if (
            "alquiler" not in request.env
            or not partner
        ):
            _logger.warning(
                "[WA-MACHINE] No se puede buscar equipos | "
                "model_alquiler=%s partner_id=%s",
                "alquiler" in request.env,
                partner.id if partner else False,
            )
            return (
                request.env["ir.model"]
                .sudo()
                .browse()
            )

        Machine = request.env["alquiler"].sudo()

        company = (
            partner.whatsapp_active_company_id
            if partner.whatsapp_active_company_id
            else False
        )

        partner_ids = []

        if partner:
            partner_ids.append(
                partner.id
            )

        if company:
            partner_ids.append(
                company.id
            )

        if partner.commercial_partner_id:
            partner_ids.append(
                partner.commercial_partner_id.id
            )

        if (
            company
            and company.commercial_partner_id
        ):
            partner_ids.append(
                company.commercial_partner_id.id
            )

        partner_ids = list(
            set([
                pid
                for pid in partner_ids
                if pid
            ])
        )

        if not partner_ids:
            _logger.info(
                "[WA-MACHINE] Partner sin IDs utilizables | "
                "partner_id=%s company_id=%s",
                partner.id if partner else False,
                company.id if company else False,
            )
            return Machine.browse()

        excluded_states = [
            "cancel",
            "cancelado",
            "baja",
            "retirado",
            "finalizado",
            "closed",
        ]

        direct_domains = []

        if "cliente_id" in Machine._fields:
            direct_domains.append([
                ("cliente_id", "in", partner_ids),
            ])

        for field_name in [
            "partner_id",
            "customer_id",
            "empresa_id",
            "company_partner_id",
            "res_partner_id",
            "contacto_id",
            "titular_id",
        ]:
            if field_name in Machine._fields:
                direct_domains.append([
                    (field_name, "in", partner_ids),
                ])

        result = Machine.browse()

        for domain in direct_domains:
            search_domain = list(domain)

            if "estado_alquiler_id" in Machine._fields:
                search_domain.append((
                    "estado_alquiler_id",
                    "not in",
                    excluded_states,
                ))
            elif "state" in Machine._fields:
                search_domain.append((
                    "state",
                    "not in",
                    excluded_states,
                ))
            elif "estado" in Machine._fields:
                search_domain.append((
                    "estado",
                    "not in",
                    excluded_states,
                ))
            elif "status" in Machine._fields:
                search_domain.append((
                    "status",
                    "not in",
                    excluded_states,
                ))

            records = Machine.search(
                search_domain,
                order="id desc",
                limit=limit,
            )

            result |= records

            _logger.debug(
                "[WA-MACHINE] Búsqueda directa | "
                "partner_id=%s company_id=%s domain=%s found=%s total=%s",
                partner.id if partner else False,
                company.id if company else False,
                search_domain,
                len(records),
                len(result),
            )

            if len(result) >= limit:
                break

        if not result:
            _logger.info(
                "[WA-MACHINE] Sin coincidencia directa; ejecutando fallback | "
                "partner_id=%s company_id=%s",
                partner.id if partner else False,
                company.id if company else False,
            )

            records = Machine.search(
                [],
                order="id desc",
                limit=2000,
            )

            for rec in records:
                if self._record_matches_partner_company(
                    rec,
                    partner=partner,
                    company=company,
                ):
                    result |= rec

                if len(result) >= limit:
                    break

        result = result[:limit]

        _logger.info(
            "[WA-MACHINE] Equipos resueltos | "
            "partner_id=%s company_id=%s count=%s limit=%s",
            partner.id if partner else False,
            company.id if company else False,
            len(result),
            limit,
        )

        return result

    def _build_machine_menu(
        self,
        machines,
        title,
        footer=None,
        include_link=False,
        link=False,
    ):
        """
        Construye la lista numerada de equipos para WhatsApp.

        La posición numérica sigue siendo la única referencia utilizada por
        los flujos para seleccionar el equipo; solo cambia la presentación.
        """
        lines = [
            title,
            "",
        ]

        for index, machine in enumerate(machines, start=1):
            model_name, serie, area = self._get_machine_label_parts(machine)
            if index > 1:
                lines.append("")
            label = "*%s. %s*" % (index, model_name)
            if serie:
                label += " | Serie: %s" % serie
            lines.append(label)
            if area:
                lines.append("📍 %s" % area)

        if include_link and link:
            lines.extend([
                "",
                "🔗 *Formulario web*",
                "Si lo prefieres, también puedes utilizar este enlace:",
                link,
            ])

        if footer:
            lines.extend([
                "",
                footer,
            ])

        return "\n".join(lines)

    def _get_context_machine(self, context):
        """
        Recupera el equipo almacenado en el contexto del flujo.
        """
        context = (
            context
            if isinstance(context, dict)
            else {}
        )

        machine_id = context.get(
            "machine_id"
        )

        if (
            not machine_id
            or "alquiler" not in request.env
        ):
            return False

        try:
            machine = (
                request.env["alquiler"]
                .sudo()
                .browse(int(machine_id))
                .exists()
            )
        except Exception:
            _logger.exception(
                "[WA-MACHINE] Error recuperando equipo de contexto | "
                "machine_id=%s",
                machine_id,
            )
            return False

        return machine

    # ==========================================================
    # Conversación: lectura básica
    # ==========================================================
    def _parse_menu_indices(self, text, option_count=None):
        """Interpretar opciones explícitas, no números de serie ni errores.

        Los índices corresponden al menú mostrado, no a IDs de registros.
        El llamador debe comprobar empresa, permisos y opciones vigentes.
        """
        if not isinstance(text, str):
            return []
        value = text.strip().lower()
        if not value or len(value) > 200:
            return []
        value = re.sub(
            r"^(?:(?:el|la|los|las)\s+)?(?:equipos?|m[aá]quinas?|"
            r"opci[oó]n|opciones|impresoras?)\s+(?:n[°º]\s*)?",
            "", value, count=1,
        )
        if not re.fullmatch(r"[0-9]{1,5}(?:(?:\s*[,;]\s*|\s+y\s+|\s+e\s+|\s+)[0-9]{1,5})*", value):
            return []
        indices = list(dict.fromkeys(int(x) for x in re.findall(r"[0-9]+", value)))
        if any(x < 1 for x in indices):
            return []
        if option_count is not None:
            if isinstance(option_count, bool) or not isinstance(option_count, int) or option_count < 1:
                return []
            if any(x > option_count for x in indices):
                return []
        return indices

    def _parse_menu_index(self, text):
        """Compatibilidad con flujos de una sola opción.

        No concatenar opciones ni seleccionar silenciosamente la primera.
        """
        indices = self._parse_menu_indices(text)
        return indices[0] if len(indices) == 1 else False

    def _is_yes(self, text):
        text = (
            text
            or ""
        ).strip().lower()

        return text in [
            "si",
            "sí",
            "ok",
            "okay",
            "confirmo",
            "confirmar",
            "correcto",
            "dale",
            "ya",
        ]

    def _is_no(self, text):
        text = (
            text
            or ""
        ).strip().lower()

        return text in [
            "no",
            "cancelar",
            "cancela",
            "anular",
            "salir",
        ]

    def _looks_like_dni(self, text):
        digits = self._only_digits(
            text
        )
        return len(digits) == 8

    def _looks_like_ruc(self, text):
        digits = self._only_digits(
            text
        )
        return (
            len(digits) == 11
            and digits.startswith((
                "10",
                "20",
            ))
        )

    def _looks_like_anydesk(self, text):
        digits = self._only_digits(
            text
        )
        return (
            len(digits) >= 6
            and len(digits) <= 12
        )

    # ==========================================================
    # Creación genérica de documentos
    # ==========================================================
    def _safe_model_create(
        self,
        model_name,
        preferred_vals,
    ):
        """
        Crea un registro usando únicamente campos que realmente existen
        en el modelo destino.
        """
        if model_name not in request.env:
            _logger.error(
                "[WA-MODEL] Modelo no encontrado | model=%s",
                model_name,
            )
            return (
                False,
                "Modelo no encontrado: %s"
                % model_name,
            )

        Model = request.env[
            model_name
        ].sudo()

        vals = {}

        for key, value in (
            preferred_vals
            or {}
        ).items():
            if key in Model._fields:
                vals[key] = value

        try:
            rec = Model.create(
                vals
            )

            _logger.info(
                "[WA-MODEL] Registro creado | "
                "model=%s record_id=%s fields=%s",
                model_name,
                rec.id if rec else False,
                sorted(vals.keys()),
            )

            return rec, False

        except Exception as exc:
            _logger.exception(
                "[WA-MODEL] Error creando registro | "
                "model=%s vals=%s",
                model_name,
                vals,
            )

            return False, str(exc)
