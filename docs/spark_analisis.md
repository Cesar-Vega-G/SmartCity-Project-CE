# Análisis obligatorios con Spark

Archivo: `spark/analisis.py`. Los 8 análisis usan todo el histórico en Parquet (3.151.581 lecturas, enero 2024 a agosto 2026) y guardan sus resultados en PostgreSQL con prefijo `spark_analisis_`. Solo se usan valores válidos (los que la lectura no marca en `invalidos`).

```
docker exec smartcity_spark_master /opt/spark/bin/spark-submit /proyecto/spark/analisis.py
```

Tarda unos 2 minutos los 8 juntos. Se pueden correr algunos (`analisis.py 4 7`) o solo mostrar sin guardar (`--no-guardar`).

Cobertura de los datos: aire y clima 2024–2026, energía 2025–2026, tráfico, parqueo y ruido solo junio–agosto 2026. Las horas son las guardadas (ver `docs/contrato_datos.md`).

| # | Análisis | Tablas en Postgres | Técnicas de Spark |
| --- | --- | --- | --- |
| 1 | Descriptivo | `spark_analisis_descriptivo`, `spark_analisis_sensores_activos` | `stack`, `percentile_approx`, `stddev` |
| 2 | Temporal | `spark_analisis_mensual`, `spark_analisis_temperatura_por_hora` | `date_trunc`, `pivot` por estación |
| 3 | Correlacional | `spark_analisis_correlacion`, `spark_analisis_correlacion_retraso` | `corr`, joins por distrito y hora, desfase de horas |
| 4 | Predictivo | `spark_analisis_prediccion_trafico`, `spark_analisis_modelo_trafico` | `regr_slope`, `regr_intercept`, entrenamiento y validación |
| 5 | Espacial | `spark_analisis_espacial` | `pivot`, `create_map` con los límites de Postgres, ventanas |
| 6 | Movilidad | `spark_analisis_movilidad_horas`, `spark_analisis_movilidad_hora_pico_distrito` | ventanas `rank` y `row_number` |
| 7 | Anomalías | `spark_analisis_anomalias_sensor`, `spark_analisis_anomalias_episodios` | z-score con join de estadísticas por sensor, variable y hora |
| 8 | Comparación | `spark_analisis_comparacion_zonas` | `pivot` por zona |

## 1. Descriptivo: sensores más activos

- Los sensores de calidad del aire y meteorológicos dan 24 lecturas por día desde 2024 (23.376 cada uno). Los de tráfico dan 96 por día (una cada 15 minutos), pero solo tienen datos de tres meses.
- El tráfico produce el 55 % de todas las lecturas (1.737.741).
- Las variables de tráfico están muy sesgadas: la intensidad tiene mediana 139 veh/h pero media 307 y máximo 12.738, porque unas pocas vías grandes (M-30) tienen mucho más tráfico que las calles normales. Por eso en el análisis 7 no sirve comparar con la media general.
- NO2: mediana 15 µg/m³, percentil 95 de 61 µg/m³. Temperatura: de −5,5 a 40,8 °C.

## 2. Temporal: evolución mensual y temperatura durante el día

- El NO2 sigue un ciclo anual claro: sube en invierno (38,4 µg/m³ en diciembre 2024) y baja en verano (13,5 en junio 2026). El O3 hace lo contrario (24 en diciembre, 88–91 en julio y agosto), porque se forma con sol.
- El NO2 de invierno baja de un año a otro: diciembre 38,4 (2024) → 29,5 (2025); enero 35,5 (2024) → 31,6 (2025) → 24,6 (2026).
- En agosto de 2025 hubo un pico de PM10 (37,4) y PM2.5 (17,9), el más alto de la serie, que coincide con el episodio del 12 de agosto que detecta la consulta 7.
- Temperatura durante el día: la mínima es alrededor de las 7–9 h y la máxima a las 17 h en todas las estaciones. En verano va de 20 °C a 33 °C; en invierno de 4 °C a 11 °C.

## 3. Correlacional: tráfico y contaminación

Correlación de Pearson entre promedios por distrito y hora, junio a agosto 2026:

| Par | r | Lectura |
| --- | --- | --- |
| temperatura – O3 | 0,66 | moderada: más calor, más ozono |
| intensidad – ruido | 0,33 | débil: más autos, más ruido |
| temperatura – consumo eléctrico | 0,25 | débil: aire acondicionado |
| intensidad – NO2 | −0,05 | casi nula |

Lo esperable sería que el tráfico subiera el NO2. No pasa en estos datos, por dos razones: en verano el sol convierte el NO2 en O3 justo en las horas de más tráfico (12–15 h), y las estaciones de aire no están en las mismas calles que los aforos de tráfico, solo en el mismo distrito. Con 1 a 3 horas de retraso la correlación se vuelve un poco más negativa (−0,13 a las 3 horas), lo que apoya la explicación del sol y no un efecto del tráfico.

## 4. Predictivo: flujo vehicular

Modelo: promedio diario de intensidad = tendencia lineal × efecto del día de la semana. El efecto de cada día es su promedio dividido entre el promedio general; la tendencia se ajusta con `regr_slope` sobre la serie sin ese efecto. Se entrenó con junio y julio y se validó con agosto.

- Error porcentual medio en agosto: **18,25 %**. El modelo predice bien la forma de la semana (sábado y domingo bajan 20–30 %), pero no anticipa la caída de agosto por vacaciones, que no está en los meses de entrenamiento.
- Reentrenado con los 3 meses, la tendencia es de −1,6 veh/h por día (−12,5 % al mes) y predice unos 250 veh/h para los días laborables de la primera semana de septiembre.
- Limitación: con solo 3 meses de verano el modelo no puede ver la vuelta de vacaciones. El 31 de agosto ya marca 317 veh/h, por encima de la predicción. Con un año completo se podría agregar un efecto por mes.

## 5. Espacial: zonas con mayor contaminación

El índice compara el NO2, PM10 y PM2.5 de cada distrito con el promedio de la ciudad (100 = ciudad promedio), usando los contaminantes que mide cada distrito.

| Puesto | Distrito | Índice | NO2 | PM10 | PM2.5 | Medidos |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Villaverde | 119,3 | 26,3 | — | — | 1 |
| 2 | Carabanchel | 118,5 | 27,0 | 21,7 | 11,0 | 3 |
| 3 | Villa de Vallecas | 109,5 | 25,0 | 21,4 | 9,5 | 3 |
| 4 | Salamanca | 109,1 | 25,0 | 21,3 | 9,5 | 3 |
| … | | | | | | |
| 16 | Retiro | 72,8 | 16,0 | — | — | 1 |

- El sur (Carabanchel, Villaverde, Villa de Vallecas) es lo más contaminado. Carabanchel es el dato más sólido porque mide los tres contaminantes.
- Ningún promedio horario de NO2 pasó el límite de 200 µg/m³. El PM10 pasa su límite (50) entre el 2 % y el 6,5 % de las horas según el distrito.
- Limitación: 5 distritos no tienen estación de aire, y los que miden un solo contaminante (Villaverde, Centro, Retiro, Ciudad Lineal) tienen un índice menos confiable; la columna `contaminantes_en_indice` lo indica.

## 6. Movilidad: horas de mayor tráfico

| | 1.ª | 2.ª | 3.ª | 4.ª |
| --- | --- | --- | --- | --- |
| Laborable | 14 h (486 veh/h) | 15 h | 18 h | 8 h |
| Fin de semana | 13 h (386 veh/h) | 14 h | 20 h | 12 h |

- Entre semana hay tres picos: entrada al trabajo (8 h), mediodía (14–15 h) y salida (18 h). El fin de semana no hay pico de mañana y el tráfico se concentra a mediodía y en la noche.
- La hora pico cambia por distrito: Moncloa-Aravaca, Usera, Ciudad Lineal y Arganzuela tienen su pico a las 8–9 h (entrada a la ciudad), y Puente de Vallecas, Carabanchel y Hortaleza a las 18–19 h (salida). Retiro tiene la intensidad más alta (1.055 veh/h a las 14 h), por los aforos de la M-30.

## 7. Anomalías: sensores con valores anormales

Una lectura es anómala si está a 3 desviaciones o más de lo normal **para ese sensor, esa variable y esa hora del día**. La primera versión comparaba contra la media general del sensor y marcaba como anómalas las horas pico normales del tráfico; comparar por hora del día lo corrige.

- Sensores con más anomalías: S-00256 (velocidad, Ciudad Lineal, 4,1 % de sus lecturas), S-00247 (Moratalaz, anómalo en carga, ocupación, velocidad e intensidad a la vez, lo que apunta a una falla del aforo) y S-00127 (ocupación, Arganzuela, con z de hasta 13). El 84 % de las combinaciones de sensor y variable con anomalías son de tráfico.
- Episodios de ciudad (5 o más sensores anómalos el mismo día): el 20 de julio de 2026 marcan intensidad anómala 167 de los 208 aforos de tráfico a la vez, que es un evento de la ciudad o un problema en la fuente de datos, no una falla de un sensor. En el aire, los días de más anomalías de NO2 son de invierno (15 de enero de 2025, 18 de diciembre de 2024), con las 23–24 estaciones a la vez: episodios de contaminación por inversión térmica.
- Saber si es un sensor o toda la ciudad es lo que permite decidir entre mandar a revisar un sensor o emitir una alerta.

## 8. Comparación: almendra central contra periferia

Almendra central = los 7 distritos dentro de la M-30 (Centro, Arganzuela, Retiro, Salamanca, Chamartín, Tetuán, Chamberí).

| Variable | Año | Almendra | Periferia | Diferencia |
| --- | --- | --- | --- | --- |
| Intensidad (veh/h) | 2026 | 364,6 | 277,5 | +31,4 % |
| Carga (%) | 2026 | 17,6 | 15,6 | +12,8 % |
| Consumo (kWh) | 2025 | 231,5 | 224,8 | +3,0 % |
| NO2 (µg/m³) | 2025 | 22,3 | 22,5 | −0,7 % |
| PM2.5 (µg/m³) | 2024 | 9,2 | 7,9 | +16,5 % |
| PM2.5 (µg/m³) | 2026 | 9,2 | 9,4 | −2,8 % |
| Ruido (dB) | 2026 | 54,2 | 54,1 | 0,0 % |

- El centro tiene un 31 % más de tráfico y más congestión, pero casi la misma contaminación que la periferia. En 2024 el PM2.5 del centro era 16,5 % más alto, y en 2025 y 2026 ya no; coincide con la zona de bajas emisiones de Madrid, aunque con estos datos no se puede afirmar la causa.
- Junto con el análisis 5, esto muestra que la contaminación no sigue al tráfico de cada zona: el sur, con menos tráfico, está más contaminado que el centro.

## Limitaciones generales

- Todo corre en una sola computadora (1 worker de 2 núcleos), así que no se mide el beneficio de agregar máquinas.
- Solo hay 3 meses de tráfico, todos de verano; los análisis que cruzan tráfico con otras variables solo valen para ese periodo.
- Las estaciones de aire, clima y tráfico no están en los mismos puntos; se cruzan por distrito y hora.
