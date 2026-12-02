# Consultas obligatorias de Spark

Archivo: `spark/consultas.py`. Cada consulta es una función que recibe la sesión de Spark y los filtros del dashboard (`desde`, `hasta`, `distritos`, `tipos`) y devuelve un DataFrame. El dashboard las llama con `ejecutar_consulta(spark, consulta, filtros)` por medio de `spark/consultas_dashboard.py`.

## Correrlas

Necesitan HDFS cargado y el Parquet de lecturas (ver `docs/hadoop_spark.md`):

```
python hadoop/cargar_hdfs.py
docker exec smartcity_spark_master /opt/spark/bin/spark-submit /proyecto/spark/etl_lecturas.py
```

Todas con el periodo por defecto (julio 2026, que tiene todos los tipos de sensor):

```
docker exec smartcity_spark_master /opt/spark/bin/spark-submit /proyecto/spark/consultas.py
```

Opciones: números de consulta (`... consultas.py 3 7`), `--desde 2025-01-01 --hasta 2026-01-01` (hasta es exclusivo), `--distrito Centro` y `--tipo trafico` (se pueden repetir) y `--guardar`, que escribe cada resultado en Postgres como `spark_consulta_01` a `spark_consulta_10`.

## De dónde salen los datos

| Fuente | Ruta | Uso |
| --- | --- | --- |
| Lecturas (Mongo → HDFS → Parquet) | `/smartcity/procesado/lecturas`, particionado por año | 1, 3, 4, 5, 6, 7, 8, 9, 10 |
| Eventos, alertas, incidentes (Mongo → HDFS, JSON) | `/smartcity/raw/mongo/*.json` | 2, 5, 8, 10 |
| Catálogos de PostgreSQL (JDBC) | `sensor`, `organismo`, `distrito`, `ubicacion` | 1, 2 |

En todas se descartan los valores que la lectura marca como inválidos (`invalidos`), igual que en `indicadores.py`. Al filtrar por fechas también se filtra la partición `anio`, así Spark solo lee las carpetas de los años necesarios.

## Las 10 consultas

| # | Consulta | Cómo se resuelve | Técnicas |
| --- | --- | --- | --- |
| 1 | Sensores que generan más información | Lecturas por sensor, % del total, % de inválidas y puesto. Se une con el catálogo de Postgres para traer estado y organismo | DataFrames, join con broadcast, ventanas (`dense_rank`, suma total) |
| 2 | Distribución geográfica de eventos | Eventos por distrito, una columna por tipo de evento, con el centro del distrito calculado con las ubicaciones de Postgres | Spark SQL, `PIVOT`, join, ventana |
| 3 | Evolución temporal de indicadores urbanos | Promedio de NO2, PM2.5, temperatura, ruido, intensidad, carga, ocupación de parqueo, consumo y CO2 estimado por hora, día o mes según el largo del periodo | Spark SQL, `DATE_TRUNC`, agregación temporal |
| 4 | Correlación entre variables | Correlación de Pearson de 10 pares (tráfico con NO2, CO y ruido; temperatura con O3 y consumo; lluvia con PM10, etc.). Las variables locales se cruzan por distrito y hora; el clima es el promedio de la ciudad en esa hora | DataFrames, join, `corr`, caché |
| 5 | Ranking de zonas con mayor actividad | Por distrito: lecturas, eventos, alertas e incidentes. Cada medida se divide entre su máximo y el índice es el promedio (0 a 100) | Spark SQL, CTE, `FULL OUTER JOIN`, ventanas, `RANK` |
| 6 | Tendencias por periodo | Promedio semanal (o mensual si el periodo pasa de 3 meses) de cada indicador, variación contra el periodo anterior, media móvil de 3 y pendiente con `REGR_SLOPE`. Si la pendiente es menor al 1 % de la media se marca como estable | Spark SQL, `LAG`, media móvil, regresión lineal |
| 7 | Detección de anomalías | Para cada sensor y variable se calcula su media y desviación en el periodo; una lectura es anómala si está a 3 desviaciones o más (z-score). Solo sensores con 30 lecturas o más | DataFrames, `stack`, ventanas |
| 8 | Agrupamiento por categorías | Por categoría y tipo de sensor: sensores, lecturas, % inválidas, alertas y alertas críticas, con subtotales por categoría y total | Spark SQL, `GROUP BY ROLLUP`, `GROUPING`, join |
| 9 | Comparación histórica entre años | Los meses del periodo elegido comparados en 2024, 2025 y 2026, con el cambio porcentual entre años | DataFrames, `pivot`, filtro por mes |
| 10 | Reporte consolidado | Por distrito y total de los distritos elegidos: sensores, lecturas, contaminación, CO2 estimado, clima, ruido, tráfico, consumo, eventos, alertas e incidentes, con una referencia de NO2 (más de 40 µg/m³ es alto; es un límite anual, así que no indica incumplimiento en periodos cortos) | DataFrames, unión, varios joins |

## Qué filtros aplica cada una

- Periodo y distritos: todas.
- Tipo de sensor: 1, 3, 5 (solo las lecturas), 6, 7, 8 y 9. No se aplica en 2 (los eventos no tienen tipo de sensor), en 4 (la correlación necesita varios tipos a la vez) ni en 10 (el reporte muestra todo).
- La 9 usa los meses del periodo, pero en todos los años. Si el periodo es de un año o más, compara los 12 meses.

## Limitaciones

- Tráfico, parqueo y ruido solo tienen datos de junio a agosto de 2026, así que en otros periodos esas columnas salen vacías y la comparación entre años solo sirve para aire, clima y energía.
- El CO2 es la misma estimación de `indicadores.py` (420 + 60 × CO), no una medición.
- Las fechas se usan tal como están guardadas (ver `docs/contrato_datos.md`).
