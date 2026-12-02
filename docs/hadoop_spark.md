# Hadoop y Spark

## Levantar

```
docker compose up -d
docker exec smartcity_namenode hdfs dfsadmin -safemode wait
```

La primera vez hay que cargar HDFS y preparar las lecturas para Spark:

```
python hadoop/cargar_hdfs.py
docker exec smartcity_spark_master /opt/spark/bin/spark-submit /proyecto/spark/etl_lecturas.py
```

Paginas: HDFS `localhost:9870`, YARN `localhost:8088`, Spark `localhost:8080`.

## HDFS

| Carpeta | Contenido |
| --- | --- |
| `/smartcity/raw/madrid` | `data/raw` tal cual (aire, clima, energia, trafico) |
| `/smartcity/raw/mongo` | Las 4 colecciones exportadas a JSON |
| `/smartcity/procesado/lecturas` | Lecturas en Parquet por anio (las deja `etl_lecturas.py`) |
| `/smartcity/resultados` | Salidas de MapReduce |

Una sola computadora, entonces `dfs.replication=1`. Comandos de la demo en `hadoop/comandos_hdfs.sh`.

## Spark

Los scripts van en `spark/` y se corren con:

```
docker exec smartcity_spark_master /opt/spark/bin/spark-submit /proyecto/spark/<script>.py
```

`spark/comun_spark.py` tiene `crear_spark`, `leer_lecturas` (3.151.581 lecturas, una columna por variable), `leer_pg` y `guardar_pg`. Los resultados se guardan en Postgres con prefijo `spark_`.

Cobertura de fechas: aire y clima 2024-2026, energia 2025-2026, trafico, parqueo y ruido solo jun-ago 2026.

## MapReduce

El `nodemanager` tiene Python 3.6. `./hadoop` esta montado en el namenode como `/proyecto/hadoop`. El jar de streaming es `/opt/hadoop/share/hadoop/tools/lib/hadoop-streaming-3.4.1.jar`.

## Indicadores estimados (`spark/indicadores.py`)

Madrid no publica CO2, velocidad en calles normales ni tiempo de recorrido. Se calculan con datos reales:

- Velocidad: solo 16 puntos de la M30 la miden. Con sus lecturas se sacó cuanto baja la velocidad segun la ocupacion (tabla `spark_curva_velocidad`; a partir de 20 % de ocupacion empieza a caer). En las demas calles: `50 km/h x factor de su ocupacion`. Revision en `spark/revisar_velocidad.py` (la carga casi no se relaciona con la velocidad, la ocupacion si: -0,375).
- Tiempo de recorrido: `60 / velocidad` minutos por km.
- CO2: `420 + 60 x CO` ppm. El 60 es un supuesto nuestro, es una estimacion.

Tablas en Postgres: `spark_kpi_movilidad` y `spark_kpi_ambiente` (por distrito y hora). Limitaciones: no considera semaforos y los promedios esconden presas puntuales; en la ciudad la ocupacion casi nunca pasa de 15 %, por eso la velocidad urbana estimada casi no cambia en el dia (47 km/h) aunque la congestion si (3,5 de madrugada, 24 a mediodia).

## Dashboard (`dashboard/`)

```
pip install -r requirements.txt
python -m streamlit run dashboard/app.py
```

Abre en `localhost:8501`. Necesita la carga completa: los 5 scripts del README (incluido `crear.py`, que crea las vistas) y `spark/indicadores.py` para las tablas `spark_kpi_*`. El grafico 4 necesita `spark/horas_pico.py` (tablas `spark_horas_pico` y `spark_contaminacion_pico`).

### Graficos, mapa y tabla (Luis)

| Componente | Fuente | Que muestra |
| --- | --- | --- |
| 1. Serie temporal | PostgreSQL (`v_medicion_detalle`) | Promedio por hora, dia o semana de la variable elegida; una linea por distrito si se eligen 6 o menos |
| 2. Comparativa por zonas | MongoDB (`lecturas`, aggregation) | Promedio de la variable elegida por distrito, con los datos crudos |
| 3. Distribucion proporcional | PostgreSQL o MongoDB | Dona de sensores por tipo, lecturas por tipo o vehiculos por tipo |
| 4. Resultado de Spark | Spark → PostgreSQL | Zonas donde mas sube (o menos baja) un contaminante en horas pico. Las horas pico las saca Spark de los datos de trafico (las 6 horas con mas vehiculos) |
| Mapa | PostgreSQL + MongoDB | Sensores como puntos por tipo, o capa de calor pesada por las alertas del periodo |
| Tabla de detalle | PostgreSQL o MongoDB | Mediciones, lecturas crudas o eventos, con busqueda por sensor, variable, rango de valores, tipo de evento y paginacion en la base |

Con julio 2026, Spark marca como horas pico 12-15 h y 18-19 h. El NO2 baja en esas horas en casi todos los distritos segun los datos. Una posible explicacion es la quimica con la luz del sol, pero aqui no se demuestra.

Cada quien trabaja en su archivo de `dashboard/secciones/` para no chocar: `indicadores.py` (Cesar), `graficos.py` y `detalle.py` (Luis), `consultas.py` (Sebastian). En `dashboard/conexiones.py` estan `pg_df`, `mongo`, `hdfs`, `correr_spark` y `origen` (la etiqueta de fuente que pide el enunciado debajo de cada grafico).
