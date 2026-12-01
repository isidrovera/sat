# -*- coding: utf-8 -*-

from odoo import models, api

import base64
import io
import logging

import matplotlib
matplotlib.use('Agg')

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pytz
from collections import Counter
from odoo import fields


_logger = logging.getLogger(__name__)


class EvaluacionPersonalReport(models.AbstractModel):
    """
    Extiende el modelo evaluacion.personal para generar los gráficos
    correspondientes al reporte de productividad individual del taller.

    La productividad se calcula únicamente con las reparaciones realizadas
    por el técnico evaluado.

    La meta mensual y la producción válida provienen de la evaluación oficial.
    """

    _inherit = 'evaluacion.personal'


    # -------------------------------------------------------------------------
    # MÉTODOS AUXILIARES
    # -------------------------------------------------------------------------

    @api.model
    def _convertir_figura_base64(self, fig):
        """
        Convierte una figura de Matplotlib en una imagen PNG codificada
        en base64.

        Args:
            fig: Figura de Matplotlib.

        Returns:
            str: Imagen codificada en base64.
        """
        buffer = io.BytesIO()

        try:
            fig.savefig(
                buffer,
                format='png',
                bbox_inches='tight',
                dpi=150,
                facecolor='white',
                edgecolor='none',
            )

            buffer.seek(0)

            return base64.b64encode(
                buffer.read()
            ).decode('utf-8')

        finally:
            buffer.close()
            plt.close(fig)

    @api.model
    def _obtener_detalle_laboral(self, evaluacion):
        """
        Obtiene los detalles correspondientes únicamente a días laborales,
        ordenados por fecha.
        """
        return evaluacion.detalle_diario_ids.filtered(
            'es_dia_laboral'
        ).sorted(
            'fecha'
        )

    @api.model
    def _produccion_diaria_reporte(self, evaluacion, servicios=False):
        """Usa los mismos registros que la producción oficial del bono."""
        conteo = Counter()
        zona = pytz.timezone('America/Lima')
        def fecha_local(valor, es_fecha=False):
            if es_fecha:
                return fields.Date.to_date(valor)
            dt = fields.Datetime.to_datetime(valor)
            return pytz.utc.localize(dt).astimezone(zona).date()
        if not evaluacion.fecha or not evaluacion.usuario_id:
            return conteo
        if servicios:
            if evaluacion.tipo_operativo not in ('mixto', 'servicios'):
                return conteo
            inicio, fin = evaluacion._get_rango_mes_bono()
            for ticket in evaluacion._get_tickets_bono(inicio, fin):
                if ticket.agenda:
                    conteo[fecha_local(ticket.agenda, ticket._fields['agenda'].type == 'date')] += 1
        elif evaluacion.tipo_operativo in ('taller', 'mixto'):
            cierre, linea = evaluacion._buscar_linea_cierre_confirmado()
            if cierre and linea:
                for maquina in cierre.maquina_line_ids.filtered(
                    lambda m: m.finalizada_mes and m.tecnico_id == evaluacion.usuario_id
                ):
                    if maquina.fecha_finalizacion:
                        conteo[fecha_local(maquina.fecha_finalizacion)] += 1
        return conteo

    @api.model
    def _serie_reporte(self, evaluacion, servicios=False):
        """Distribución diaria orientativa de la meta oficial, no una nueva regla de bono."""
        from datetime import timedelta
        if not evaluacion.fecha:
            return [], [], []
        inicio, fin = evaluacion._get_rango_mes_bono()
        fechas = [inicio + timedelta(days=i) for i in range((fin-inicio).days)]
        detalles = {d.fecha: d for d in evaluacion.detalle_diario_ids}
        campo = 'meta_servicio_dia' if servicios else 'meta_taller_dia'
        pesos = [max(0.0, getattr(detalles[f], campo) or 0.0) if f in detalles else 0.0 for f in fechas]
        meta = (evaluacion.meta_servicios_ajustada if servicios else evaluacion.meta_taller_ajustada) or 0.0
        if not sum(pesos):
            pesos = [max(0.0, evaluacion._get_factor_dia_bono(f)) for f in fechas]
        suma = sum(pesos)
        objetivos = [meta * p / suma if suma else 0.0 for p in pesos]
        conteo = self._produccion_diaria_reporte(evaluacion, servicios)
        return fechas, [conteo[f] for f in fechas], objetivos

    # -------------------------------------------------------------------------
    # GRÁFICO DE TENDENCIA DIARIA
    # -------------------------------------------------------------------------

    @api.model
    def _generar_grafico_tendencia_diaria(self, evaluacion, servicios=False):
        """
        Genera el gráfico de productividad diaria individual.

        Para el taller únicamente se consideran las reparaciones realizadas
        por el técnico evaluado. No se mezclan tickets, servicios ni trabajos
        realizados por otros técnicos.

        Returns:
            str | bool: Imagen codificada en base64 o False.
        """
        try:
            fechas, reparaciones, objetivos_diarios = self._serie_reporte(evaluacion, servicios)
            if not fechas:
                return False
            unidad = 'servicios' if servicios else 'reparaciones'
            meta = (evaluacion.meta_servicios_ajustada if servicios else evaluacion.meta_taller_ajustada) or 0.0

            plt.style.use('seaborn-v0_8-darkgrid')

            fig, ax = plt.subplots(
                figsize=(12, 5),
                dpi=150,
            )

            ax.plot(
                fechas,
                reparaciones,
                marker='o',
                linestyle='-',
                color='#2ecc71',
                linewidth=2.5,
                markersize=6,
                label='Servicios realizados' if servicios else 'Reparaciones realizadas',
                zorder=3,
            )

            ax.plot(
                fechas,
                objetivos_diarios,
                linestyle=':',
                color='#7f8c8d',
                linewidth=2,
                label='Meta diaria orientativa',
                alpha=0.90,
                zorder=2,
            )

            ax.fill_between(
                fechas,
                0,
                reparaciones,
                color='#2ecc71',
                alpha=0.12,
            )

            for fecha, cantidad in zip(
                fechas,
                reparaciones,
            ):
                if cantidad > 0:
                    ax.annotate(
                        str(int(cantidad)),
                        xy=(fecha, cantidad),
                        xytext=(0, 7),
                        textcoords='offset points',
                        ha='center',
                        va='bottom',
                        fontsize=8,
                        fontweight='bold',
                    )

            ax.set_xlabel(
                'Fecha',
                fontsize=11,
                fontweight='bold',
            )

            ax.set_ylabel(
                f'Cantidad de {unidad}',
                fontsize=11,
                fontweight='bold',
            )

            ax.set_title(
                (
                    'Productividad diaria individual '
                    f'— Meta mensual: {meta:g} {unidad}'
                ),
                fontsize=13,
                fontweight='bold',
                pad=15,
            )

            ax.xaxis.set_major_formatter(
                mdates.DateFormatter('%d/%m')
            )

            intervalo_fechas = max(
                1,
                len(fechas) // 10,
            )

            ax.xaxis.set_major_locator(
                mdates.DayLocator(
                    interval=intervalo_fechas
                )
            )

            ax.tick_params(
                axis='x',
                rotation=45,
            )

            ax.grid(
                True,
                alpha=0.30,
                linestyle='-',
                linewidth=0.5,
            )

            ax.legend(
                loc='upper left',
                framealpha=0.90,
                fontsize=9,
            )

            limite_superior = max(
                reparaciones + objetivos_diarios + [1]
            )

            ax.set_ylim(
                bottom=0,
                top=limite_superior * 1.20,
            )

            fig.tight_layout()

            return self._convertir_figura_base64(
                fig
            )

        except Exception:
            _logger.exception(
                'Error generando el gráfico de tendencia diaria '
                'para la evaluación %s.',
                evaluacion.id,
            )
            return False

    # -------------------------------------------------------------------------
    # GRÁFICO SEMANAL
    # -------------------------------------------------------------------------

    @api.model
    def _generar_grafico_barras_semanal(self, evaluacion, servicios=False):
        """
        Genera el gráfico semanal del técnico evaluado.

        Únicamente suma las reparaciones realizadas por el técnico.
        No incluye tickets ni trabajos de otros técnicos.

        Returns:
            str | bool: Imagen codificada en base64 o False.
        """
        try:
            fechas, reales, metas = self._serie_reporte(evaluacion, servicios)
            if not fechas:
                return False
            unidad = 'servicios' if servicios else 'reparaciones'
            semanas = {}
            for fecha, real, objetivo in zip(fechas, reales, metas):
                clave = fecha.isocalendar()[:2]
                datos = semanas.setdefault(clave, {'reparaciones': 0, 'objetivo': 0.0})
                datos['reparaciones'] += real
                datos['objetivo'] += objetivo
            semanas_ordenadas = sorted(semanas)

            reparaciones = [
                semanas[semana]['reparaciones']
                for semana in semanas_ordenadas
            ]

            objetivos = [
                semanas[semana]['objetivo']
                for semana in semanas_ordenadas
            ]

            posiciones = np.arange(
                len(semanas_ordenadas)
            )

            ancho = 0.36

            fig, ax = plt.subplots(
                figsize=(10, 5),
                dpi=150,
            )

            barras_reparaciones = ax.bar(
                posiciones - ancho / 2,
                reparaciones,
                ancho,
                label='Servicios realizados' if servicios else 'Reparaciones realizadas',
                color='#2ecc71',
                alpha=0.88,
            )

            barras_objetivo = ax.bar(
                posiciones + ancho / 2,
                objetivos,
                ancho,
                label='Meta semanal orientativa',
                color='#95a5a6',
                alpha=0.75,
            )

            for barras in (
                barras_reparaciones,
                barras_objetivo,
            ):
                for barra in barras:
                    cantidad = barra.get_height()

                    if cantidad > 0:
                        ax.text(
                            barra.get_x() + barra.get_width() / 2,
                            cantidad,
                            f'{cantidad:.2f}'.rstrip('0').rstrip('.'),
                            ha='center',
                            va='bottom',
                            fontsize=9,
                            fontweight='bold',
                        )

            ax.set_xlabel(
                'Semana',
                fontsize=11,
                fontweight='bold',
            )

            ax.set_ylabel(
                f'Cantidad de {unidad}',
                fontsize=11,
                fontweight='bold',
            )

            ax.set_title(
                f'{unidad.capitalize()} semanales del técnico',
                fontsize=13,
                fontweight='bold',
                pad=15,
            )

            ax.set_xticks(
                posiciones
            )

            ax.set_xticklabels([
                f'Semana {semana[1]}'
                for semana in semanas_ordenadas
            ])

            ax.legend(
                framealpha=0.90
            )

            ax.grid(
                True,
                alpha=0.30,
                axis='y',
            )

            limite_superior = max(
                reparaciones + objetivos + [1]
            )

            ax.set_ylim(
                bottom=0,
                top=limite_superior * 1.20,
            )

            fig.tight_layout()

            return self._convertir_figura_base64(
                fig
            )

        except Exception:
            _logger.exception(
                'Error generando el gráfico semanal '
                'para la evaluación %s.',
                evaluacion.id,
            )
            return False

    # -------------------------------------------------------------------------
    # MAPA DE CALOR
    # -------------------------------------------------------------------------

    @api.model
    def _generar_heatmap_actividad(self, evaluacion, servicios=False):
        """
        Genera un mapa de calor de reparaciones realizadas por día.

        El mapa utiliza únicamente cantidad_reparaciones y no total_trabajos,
        porque total_trabajos podría incluir tickets u otras actividades.

        Returns:
            str | bool: Imagen codificada en base64 o False.
        """
        try:
            fechas, reales, _ = self._serie_reporte(evaluacion, servicios)
            if not fechas:
                return False
            unidad = 'servicios' if servicios else 'reparaciones'
            primer_dia = fechas[0]
            desplazamiento = primer_dia.weekday()
            cantidad_semanas = (desplazamiento + len(fechas) - 1) // 7 + 1
            matriz = np.zeros((7, cantidad_semanas))
            for fecha, real in zip(fechas, reales):
                columna = (desplazamiento + (fecha - primer_dia).days) // 7
                matriz[fecha.weekday(), columna] = real

            fig, ax = plt.subplots(
                figsize=(12, 3.5),
                dpi=150,
            )

            mapa_colores = plt.cm.YlGnBu

            imagen = ax.imshow(
                matriz,
                cmap=mapa_colores,
                aspect='auto',
                interpolation='nearest',
            )

            dias_semana = [
                'Lun',
                'Mar',
                'Mié',
                'Jue',
                'Vie',
                'Sáb',
                'Dom',
            ]

            ax.set_yticks(
                np.arange(7)
            )

            ax.set_yticklabels(
                dias_semana
            )

            ax.set_xticks(
                np.arange(cantidad_semanas)
            )

            ax.set_xticklabels([
                f'S{i + 1}'
                for i in range(cantidad_semanas)
            ])

            ax.set_title(
                f'Mapa de actividad de {unidad} del técnico',
                fontsize=13,
                fontweight='bold',
                pad=15,
            )

            barra_color = plt.colorbar(
                imagen,
                ax=ax,
                orientation='horizontal',
                pad=0.15,
                aspect=30,
                shrink=0.80,
            )

            barra_color.set_label(
                'Servicios realizados' if servicios else 'Reparaciones realizadas',
                fontsize=9,
            )

            valor_maximo = matriz.max() if matriz.size else 0

            for fila in range(7):
                for columna in range(cantidad_semanas):
                    cantidad = matriz[
                        fila,
                        columna,
                    ]

                    if cantidad > 0:
                        color_texto = (
                            'white'
                            if valor_maximo > 0
                            and cantidad >= valor_maximo * 0.60
                            else 'black'
                        )

                        ax.text(
                            columna,
                            fila,
                            str(int(cantidad)),
                            ha='center',
                            va='center',
                            color=color_texto,
                            fontsize=8,
                            fontweight='bold',
                        )

            fig.tight_layout()

            return self._convertir_figura_base64(
                fig
            )

        except Exception:
            _logger.exception(
                'Error generando el mapa de calor '
                'para la evaluación %s.',
                evaluacion.id,
            )
            return False

    # -------------------------------------------------------------------------
    # GRÁFICO DE CUMPLIMIENTO DE META
    # -------------------------------------------------------------------------

    @api.model
    def _generar_grafico_distribucion(self, evaluacion, servicios=False):
        """Gráfico de cumplimiento de la meta oficial por actividad."""
        try:
            unidad = 'servicios' if servicios else 'reparaciones'
            total_reparaciones = (evaluacion.tickets_validos_bono if servicios else evaluacion.reparaciones_validas_bono) or 0
            meta_mensual = (evaluacion.meta_servicios_ajustada if servicios else evaluacion.meta_taller_ajustada) or 0.0
            if meta_mensual <= 0:
                return False

            reparaciones_para_meta = min(
                total_reparaciones,
                meta_mensual,
            )

            reparaciones_pendientes = max(
                meta_mensual - total_reparaciones,
                0,
            )

            reparaciones_excedentes = max(
                total_reparaciones - meta_mensual,
                0,
            )

            porcentaje_real = (evaluacion.porcentaje_produccion_servicios if servicios else evaluacion.porcentaje_produccion_taller) or 0.0

            etiquetas = [
                'Realizadas',
                'Pendientes',
            ]

            cantidades = [
                reparaciones_para_meta,
                reparaciones_pendientes,
            ]

            colores = [
                '#2ecc71',
                '#ecf0f1',
            ]

            separar = (
                0.04,
                0,
            )

            fig, ax = plt.subplots(
                figsize=(8, 6),
                dpi=150,
            )

            if sum(cantidades) <= 0:
                cantidades = [
                    0,
                    meta_mensual,
                ]

            def formato_porcentaje(porcentaje):
                if porcentaje <= 0:
                    return ''

                return f'{porcentaje:.1f}%'

            sectores, textos, porcentajes = ax.pie(
                cantidades,
                explode=separar,
                labels=etiquetas,
                colors=colores,
                autopct=formato_porcentaje,
                shadow=False,
                startangle=90,
                counterclock=False,
                wedgeprops={
                    'linewidth': 1,
                    'edgecolor': 'white',
                },
            )

            for texto in textos:
                texto.set_fontsize(11)
                texto.set_fontweight('bold')

            for texto_porcentaje in porcentajes:
                texto_porcentaje.set_fontsize(10)
                texto_porcentaje.set_fontweight('bold')

            titulo = (
                f'Cumplimiento de meta: '
                f'{total_reparaciones} de {meta_mensual:g} {unidad} '
                f'({porcentaje_real:.2f} % para bono)'
            )

            if reparaciones_excedentes > 0:
                titulo += (
                    f'\nExcedente: '
                    f'{reparaciones_excedentes:g} {unidad}'
                )

            ax.set_title(
                titulo,
                fontsize=13,
                fontweight='bold',
                pad=20,
            )

            ax.text(
                0,
                0,
                (
                    f'{total_reparaciones}\n{unidad}'
                ),
                ha='center',
                va='center',
                fontsize=14,
                fontweight='bold',
                color='#2c3e50',
            )

            circulo_central = plt.Circle(
                (0, 0),
                0.55,
                color='white',
            )

            ax.add_artist(
                circulo_central
            )

            ax.text(
                0,
                0,
                (
                    f'{porcentaje_real:.2f}%\n'
                    f'{total_reparaciones}/{meta_mensual:g}'
                ),
                ha='center',
                va='center',
                fontsize=13,
                fontweight='bold',
                color='#2c3e50',
                zorder=5,
            )

            fig.tight_layout()

            return self._convertir_figura_base64(
                fig
            )

        except Exception:
            _logger.exception(
                'Error generando el gráfico de cumplimiento '
                'para la evaluación %s.',
                evaluacion.id,
            )
            return False

    # -------------------------------------------------------------------------
    # PREPARACIÓN DE DATOS DEL REPORTE
    # -------------------------------------------------------------------------

    @api.model
    def _preparar_datos_reporte(self, evaluacion):
        """
        Prepara todos los datos y gráficos para el reporte individual.

        Returns:
            dict: Información procesada para la plantilla del reporte.
        """
        aplica_taller = evaluacion.tipo_operativo in ('taller', 'mixto')
        aplica_servicios = evaluacion.tipo_operativo in ('servicios', 'mixto')
        cantidad_reparaciones = evaluacion.reparaciones_validas_bono or 0
        meta_mensual = evaluacion.meta_taller_ajustada or 0.0
        meta_servicios = evaluacion.meta_servicios_ajustada or 0.0
        servicios = evaluacion.tickets_validos_bono or 0
        datos = {
            'evaluacion': evaluacion,
            'meta_mensual_taller': meta_mensual,
            'cantidad_reparaciones_reporte': cantidad_reparaciones,
            'porcentaje_cumplimiento_reporte': evaluacion.porcentaje_produccion_taller or 0.0,
            'reparaciones_pendientes': max(meta_mensual - cantidad_reparaciones, 0),
            'reparaciones_excedentes': max(cantidad_reparaciones - meta_mensual, 0),
            'aplica_taller': aplica_taller,
            'aplica_servicios': aplica_servicios,
            'meta_mensual_servicios': meta_servicios,
            'cantidad_servicios_reporte': servicios,
            'porcentaje_cumplimiento_servicios': evaluacion.porcentaje_produccion_servicios or 0.0,
            'porcentaje_cumplimiento_total': evaluacion.porcentaje_produccion_total or 0.0,
            'servicios_pendientes': max(meta_servicios - servicios, 0),
            'servicios_excedentes': max(servicios - meta_servicios, 0),
            'encuestas_requeridas': evaluacion.evaluaciones_servicio_minimas or 0,
            'encuestas_respondidas': evaluacion.evaluaciones_servicio_count or 0,
            'encuestas_faltantes': evaluacion.evaluaciones_servicio_faltantes or 0,
            'reclamos_procedentes': evaluacion.reclamos_procedentes_count or 0,
            'puntaje_total_bono': evaluacion.puntaje_total_bono or 0.0,
            'bono_final': evaluacion.bono_final or 0.0,
            'motivo_bono': evaluacion.motivo_bono or '',
            'grafico_tendencia': self._generar_grafico_tendencia_diaria(evaluacion) if aplica_taller else False,
            'grafico_semanal': self._generar_grafico_barras_semanal(evaluacion) if aplica_taller else False,
            'heatmap_actividad': self._generar_heatmap_actividad(evaluacion) if aplica_taller else False,
            'grafico_distribucion': self._generar_grafico_distribucion(evaluacion) if aplica_taller else False,
            'grafico_tendencia_servicios': self._generar_grafico_tendencia_diaria(evaluacion, servicios=True) if aplica_servicios else False,
            'grafico_semanal_servicios': self._generar_grafico_barras_semanal(evaluacion, servicios=True) if aplica_servicios else False,
            'heatmap_actividad_servicios': self._generar_heatmap_actividad(evaluacion, servicios=True) if aplica_servicios else False,
            'grafico_distribucion_servicios': self._generar_grafico_distribucion(evaluacion, servicios=True) if aplica_servicios else False,
        }
        return datos
