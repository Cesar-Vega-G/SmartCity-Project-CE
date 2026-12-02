"""Las 10 consultas obligatorias de Spark (Sprint 2, Luis).

El dashboard llama a ejecutar_consulta(spark, consulta, filtros) por medio de
consultas_dashboard.py. Cada consulta devuelve un DataFrame de Spark.

filtros (todos opcionales):
    desde, hasta  fechas ISO; hasta es exclusivo (el dashboard ya suma un dia)
    distritos     lista de distritos
    tipos         lista de tipos de sensor

Para correrlas todas desde la terminal y guardar los resultados en Postgres:
    docker exec smartcity_spark_master /opt/spark/bin/spark-submit \
        /proyecto/spark/consultas.py --desde 2026-07-01 --hasta 2026-08-01 --guardar
"""
import argparse
from datetime import datetime, timedelta

from pyspark.sql import Window
from pyspark.sql import functions as F
from pyspark.sql.types import DoubleType, StringType, StructField, StructType

from comun_spark import HDFS, crear_spark, guardar_pg, leer_lecturas, leer_pg

MONGO = f"{HDFS}/raw/mongo"
ANIOS = [2024, 2025, 2026]
TIPOS_EVENTO = ["congestion", "pico_contaminacion", "ruido_excesivo", "falla_sensor", "pico_consumo"]

# variables que se usan como indicadores urbanos (una por tema)
INDICADORES = ["no2", "pm25", "temperatura", "ruido_db", "intensidad", "carga", "ocupacion_parking", "consumo_kwh"]

FECHA = StructType([StructField("$date", StringType())])
UBICACION = StructType([StructField("distrito", StringType())])

# esquemas fijos de las colecciones exportadas de mongo
ESQUEMA_EVENTO = StructType([
    StructField("tipo_evento", StringType()),
    StructField("severidad", StringType()),
    StructField("id_sensor", StringType()),
    StructField("ubicacion", UBICACION),
    StructField("timestamp", FECHA),
])
ESQUEMA_ALERTA = StructType([
    StructField("id_sensor", StringType()),
    StructField("variable", StringType()),
    StructField("valor", DoubleType()),
    StructField("limite", DoubleType()),
    StructField("nivel", StringType()),
    StructField("ubicacion", UBICACION),
    StructField("timestamp", FECHA),
])
ESQUEMA_INCIDENTE = StructType([
    StructField("categoria", StringType()),
    StructField("estado", StringType()),
    StructField("ubicacion", UBICACION),
    StructField("fecha_reporte", FECHA),
])


# ---------------------------------------------------------------- lectura y filtros

def _fecha(texto):
    return datetime.fromisoformat(str(texto)[:19]) if texto else None


def periodo(filtros):
    return _fecha(filtros.get("desde")), _fecha(filtros.get("hasta"))


def valor(var):
    """El valor de una variable, en null si la lectura la marco como invalida."""
    malo = F.array_contains(F.coalesce(F.col("invalidos"), F.array().cast("array<string>")), var)
    return F.when(malo, None).otherwise(F.col(var))


def filtrar(df, filtros, col_fecha, tipos=True):
    desde, hasta = periodo(filtros)
    if desde:
        df = df.filter(F.col(col_fecha) >= F.lit(desde))
    if hasta:
        df = df.filter(F.col(col_fecha) < F.lit(hasta))
    if filtros.get("distritos"):
        df = df.filter(F.col("distrito").isin(filtros["distritos"]))
    if tipos and filtros.get("tipos"):
        df = df.filter(F.col("tipo").isin(filtros["tipos"]))
    return df


def lecturas(spark, filtros, tipos=True):
    """Lecturas en Parquet con el periodo, distritos y tipos del dashboard."""
    df = leer_lecturas(spark)
    desde, hasta = periodo(filtros)
    # el parquet esta particionado por anio: asi solo se leen las carpetas necesarias
    if desde:
        df = df.filter(F.col("anio") >= desde.year)
    if hasta:
        df = df.filter(F.col("anio") <= (hasta - timedelta(seconds=1)).year)
    return filtrar(df, filtros, "fecha_hora", tipos)


def coleccion(spark, nombre, esquema, campo_fecha, filtros):
    """Eventos, alertas o incidentes desde el JSON que se exporto de Mongo a HDFS."""
    df = spark.read.schema(esquema).json(f"{MONGO}/{nombre}.json")
    df = (df.withColumn("distrito", F.col("ubicacion.distrito"))
          .withColumn("fecha_hora", F.to_timestamp(F.col(f"{campo_fecha}.`$date`")))
          .drop("ubicacion", campo_fecha))
    return filtrar(df, filtros, "fecha_hora", tipos=False)


def largo(df, variables, claves):
    """Pasa las variables de columnas a filas (variable, valor) con stack, solo valores validos."""
    pares = ", ".join(f"'{v}', `{v}`" for v in variables)
    limpio = df.select(*claves, *[valor(v).alias(v) for v in variables])
    return (limpio.select(*claves, F.expr(f"stack({len(variables)}, {pares}) as (variable, valor)"))
            .filter(F.col("valor").isNotNull()))


def granularidad(filtros, corta="dia"):
    """hora, dia, semana o mes segun lo largo del periodo, para que la serie no quede enorme."""
    desde, hasta = periodo(filtros)
    if not desde or not hasta:
        return "month"
    dias = (hasta - desde).days
    if dias <= 3:
        return "hour"
    if dias <= 92:
        return "day" if corta == "dia" else "week"
    return "month"


# ---------------------------------------------------------------- las 10 consultas

def c01_sensores_mas_informacion(spark, f):
    """Sensores que generan mas informacion. DataFrames + join con el catalogo de Postgres."""
    df = lecturas(spark, f)
    por_sensor = (df.groupBy("id_sensor", "tipo", "distrito", "lugar")
                  .agg(F.count("*").alias("lecturas"),
                       F.sum(F.when(F.col("valido"), 0).otherwise(1)).alias("invalidas"),
                       F.min("fecha_hora").alias("primera"),
                       F.max("fecha_hora").alias("ultima")))
    catalogo = leer_pg(spark, "(SELECT s.id_sensor, s.estado, o.nombre AS organismo "
                              "FROM sensor s JOIN organismo o USING (id_organismo)) c")
    total = Window.partitionBy()
    return (por_sensor.join(F.broadcast(catalogo), "id_sensor", "left")
            .withColumn("pct_del_total", F.round(100 * F.col("lecturas") / F.sum("lecturas").over(total), 3))
            .withColumn("pct_invalidas", F.round(100 * F.col("invalidas") / F.col("lecturas"), 2))
            .withColumn("puesto", F.dense_rank().over(Window.orderBy(F.desc("lecturas"))))
            .select("puesto", "id_sensor", "tipo", "distrito", "lugar", "estado", "organismo",
                    "lecturas", "pct_del_total", "invalidas", "pct_invalidas", "primera", "ultima")
            .orderBy("puesto", "id_sensor"))


def c02_distribucion_geografica_eventos(spark, f):
    """Distribucion geografica de eventos: pivote por tipo de evento y centro del distrito (Postgres)."""
    eventos = coleccion(spark, "eventos", ESQUEMA_EVENTO, "timestamp", f)
    eventos.createOrReplaceTempView("eventos_f")
    leer_pg(spark, "(SELECT d.nombre AS distrito, AVG(u.latitud)::float8 AS lat, AVG(u.longitud)::float8 AS lon "
                   "FROM distrito d JOIN ubicacion u USING (id_distrito) GROUP BY d.nombre) c"
            ).createOrReplaceTempView("centro_distrito")
    columnas = ", ".join(f"COALESCE(`{t}`, 0) AS {t}" for t in TIPOS_EVENTO)
    lista = ", ".join(f"'{t}'" for t in TIPOS_EVENTO)
    return spark.sql(f"""
        WITH conteo AS (
            SELECT * FROM (SELECT distrito, tipo_evento FROM eventos_f)
            PIVOT (COUNT(*) FOR tipo_evento IN ({lista}))
        ), resumen AS (
            SELECT distrito, COUNT(*) AS total,
                   SUM(CASE WHEN severidad = 'critica' THEN 1 ELSE 0 END) AS severidad_critica
            FROM eventos_f GROUP BY distrito
        )
        SELECT r.distrito, ROUND(c.lat, 5) AS lat, ROUND(c.lon, 5) AS lon, r.total,
               ROUND(100 * r.total / SUM(r.total) OVER (), 2) AS pct_del_total,
               r.severidad_critica, {columnas}
        FROM resumen r
        JOIN conteo p USING (distrito)
        LEFT JOIN centro_distrito c USING (distrito)
        ORDER BY r.total DESC, r.distrito
    """)


def c03_evolucion_temporal(spark, f):
    """Evolucion temporal de indicadores urbanos (por hora, dia o mes segun el periodo). Spark SQL."""
    paso = granularidad(f)
    df = lecturas(spark, f)
    df.select("fecha_hora", *[valor(v).alias(v) for v in INDICADORES], valor("co").alias("co_ok")
              ).createOrReplaceTempView("lecturas_f")
    columnas = ",\n".join(f"ROUND(AVG({v}), 2) AS {v}" for v in INDICADORES)
    return spark.sql(f"""
        SELECT DATE_TRUNC('{paso}', fecha_hora) AS periodo,
               {columnas},
               ROUND(420 + 60 * AVG(co_ok), 1) AS co2_estimado_ppm,
               COUNT(*) AS lecturas
        FROM lecturas_f
        GROUP BY DATE_TRUNC('{paso}', fecha_hora)
        ORDER BY periodo
    """)


# pares que tienen sentido para la ciudad
PARES = [("intensidad", "no2"), ("carga", "no2"), ("intensidad", "co"), ("intensidad", "ruido_db"),
         ("carga", "pm10"), ("temperatura", "o3"), ("temperatura", "no2"), ("temperatura", "consumo_kwh"),
         ("humedad", "pm10"), ("precipitacion", "pm10")]


def c04_correlacion_variables(spark, f):
    """Correlacion de Pearson entre variables, cruzando distrito y hora. No aplica el filtro de tipo."""
    df = lecturas(spark, f, tipos=False).withColumn("hora", F.date_trunc("hour", "fecha_hora"))
    locales = ["intensidad", "carga", "no2", "co", "o3", "pm10", "ruido_db", "consumo_kwh"]
    ciudad = ["temperatura", "humedad", "precipitacion"]
    # lo que se mide en cada distrito, promedio por distrito y hora
    por_distrito = df.groupBy("distrito", "hora").agg(*[F.avg(valor(v)).alias(v) for v in locales])
    # el clima se mide en pocas estaciones: se usa el promedio de la ciudad en esa hora
    clima = (df.filter(F.col("tipo") == "meteorologico").groupBy("hora")
             .agg(*[F.avg(valor(v)).alias(v) for v in ciudad]))
    tabla = por_distrito.join(clima, "hora", "left").cache()
    filas = []
    for x, y in PARES:
        r = (tabla.filter(F.col(x).isNotNull() & F.col(y).isNotNull())
             .agg(F.corr(x, y).alias("r"), F.count("*").alias("n")).first())
        filas.append((x, y, None if r["r"] is None else round(float(r["r"]), 4), int(r["n"])))
    tabla.unpersist()
    res = spark.createDataFrame(filas, "variable_x string, variable_y string, correlacion double, pares long")
    fuerza = F.abs(F.col("correlacion"))
    return (res.withColumn("relacion", F.when(F.col("correlacion").isNull(), "sin datos en el periodo")
                           .when(fuerza >= 0.7, "fuerte").when(fuerza >= 0.4, "moderada")
                           .when(fuerza >= 0.2, "debil").otherwise("casi nula"))
            .withColumn("sentido", F.when(F.col("correlacion") > 0, "positiva")
                        .when(F.col("correlacion") < 0, "negativa"))
            .orderBy(F.desc_nulls_last(fuerza)))


def c05_ranking_zonas_actividad(spark, f):
    """Ranking de zonas con mayor actividad: lecturas, eventos, alertas e incidentes. Spark SQL."""
    lecturas(spark, f).createOrReplaceTempView("lecturas_f")
    coleccion(spark, "eventos", ESQUEMA_EVENTO, "timestamp", f).createOrReplaceTempView("eventos_f")
    coleccion(spark, "alertas", ESQUEMA_ALERTA, "timestamp", f).createOrReplaceTempView("alertas_f")
    coleccion(spark, "incidentes", ESQUEMA_INCIDENTE, "fecha_reporte", f).createOrReplaceTempView("incidentes_f")
    return spark.sql("""
        WITH l AS (SELECT distrito, COUNT(*) AS lecturas, COUNT(DISTINCT id_sensor) AS sensores
                   FROM lecturas_f GROUP BY distrito),
             e AS (SELECT distrito, COUNT(*) AS eventos FROM eventos_f GROUP BY distrito),
             a AS (SELECT distrito, COUNT(*) AS alertas FROM alertas_f GROUP BY distrito),
             i AS (SELECT distrito, COUNT(*) AS incidentes FROM incidentes_f GROUP BY distrito),
             todo AS (
                SELECT distrito,
                       COALESCE(l.sensores, 0) AS sensores, COALESCE(l.lecturas, 0) AS lecturas,
                       COALESCE(e.eventos, 0) AS eventos, COALESCE(a.alertas, 0) AS alertas,
                       COALESCE(i.incidentes, 0) AS incidentes
                FROM l FULL OUTER JOIN e USING (distrito)
                       FULL OUTER JOIN a USING (distrito)
                       FULL OUTER JOIN i USING (distrito)
                WHERE distrito IS NOT NULL
             ),
             -- cada medida se lleva a 0..1 dividiendo entre el maximo, y el indice es su promedio
             indice AS (
                SELECT *, ROUND(100 * (
                         lecturas / GREATEST(MAX(lecturas) OVER (), 1)
                       + eventos / GREATEST(MAX(eventos) OVER (), 1)
                       + alertas / GREATEST(MAX(alertas) OVER (), 1)
                       + incidentes / GREATEST(MAX(incidentes) OVER (), 1)) / 4, 1) AS indice_actividad
                FROM todo
             )
        SELECT RANK() OVER (ORDER BY indice_actividad DESC) AS puesto, distrito, indice_actividad,
               sensores, lecturas, eventos, alertas, incidentes
        FROM indice
        ORDER BY puesto, distrito
    """)


def c06_tendencias_periodo(spark, f):
    """Tendencias por periodo (semana o mes): variacion, media movil y pendiente con regr_slope."""
    paso = granularidad(f, corta="semana")
    df = lecturas(spark, f)
    largo(df, INDICADORES, ["fecha_hora"]).createOrReplaceTempView("valores_f")
    return spark.sql(f"""
        WITH p AS (
            SELECT variable, DATE_TRUNC('{paso}', fecha_hora) AS periodo,
                   AVG(valor) AS promedio, COUNT(*) AS lecturas
            FROM valores_f GROUP BY variable, DATE_TRUNC('{paso}', fecha_hora)
        ), w AS (
            SELECT *,
                   ROW_NUMBER() OVER (PARTITION BY variable ORDER BY periodo) AS n,
                   LAG(promedio) OVER (PARTITION BY variable ORDER BY periodo) AS anterior,
                   AVG(promedio) OVER (PARTITION BY variable ORDER BY periodo
                                       ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) AS media_movil_3
            FROM p
        ), t AS (
            SELECT *, REGR_SLOPE(promedio, n) OVER (PARTITION BY variable) AS pendiente,
                      AVG(promedio) OVER (PARTITION BY variable) AS media_variable
            FROM w
        )
        SELECT variable, periodo, ROUND(promedio, 3) AS promedio, ROUND(media_movil_3, 3) AS media_movil_3,
               ROUND(100 * (promedio - anterior) / NULLIF(ABS(anterior), 0), 2) AS variacion_pct,
               ROUND(pendiente, 4) AS pendiente_por_periodo,
               CASE WHEN pendiente IS NULL THEN 'sin datos suficientes'
                    WHEN ABS(pendiente) < 0.01 * ABS(media_variable) THEN 'estable'
                    WHEN pendiente > 0 THEN 'al alza' ELSE 'a la baja' END AS tendencia,
               lecturas
        FROM t
        ORDER BY variable, periodo
    """)


def c07_deteccion_anomalias(spark, f):
    """Deteccion de anomalias: lecturas a mas de 3 desviaciones de lo normal de su sensor (z-score)."""
    variables = ["no2", "pm10", "pm25", "co", "o3", "temperatura", "ruido_db",
                 "intensidad", "carga", "ocupacion_parking", "consumo_kwh"]
    df = lecturas(spark, f)
    vals = largo(df, variables, ["id_sensor", "tipo", "distrito", "fecha_hora"])
    grupo = Window.partitionBy("id_sensor", "variable")
    return (vals.withColumn("media", F.avg("valor").over(grupo))
            .withColumn("desviacion", F.stddev("valor").over(grupo))
            .withColumn("muestras", F.count("*").over(grupo))
            # al menos 30 lecturas para que la media del sensor sea confiable
            .filter((F.col("muestras") >= 30) & (F.col("desviacion") > 0))
            .withColumn("z", (F.col("valor") - F.col("media")) / F.col("desviacion"))
            .filter(F.abs("z") >= 3)
            .select("id_sensor", "tipo", "distrito", "variable", "fecha_hora",
                    F.round("valor", 2).alias("valor"), F.round("media", 2).alias("media_sensor"),
                    F.round("desviacion", 2).alias("desviacion"), F.round("z", 2).alias("z"),
                    F.when(F.col("z") > 0, "pico").otherwise("caida").alias("tipo_anomalia"))
            .orderBy(F.desc(F.abs("z")), "id_sensor"))


def c08_agrupamiento_categorias(spark, f):
    """Agrupamiento por categoria y tipo de sensor con subtotales (ROLLUP) y alertas por grupo."""
    lecturas(spark, f).createOrReplaceTempView("lecturas_f")
    coleccion(spark, "alertas", ESQUEMA_ALERTA, "timestamp", f).createOrReplaceTempView("alertas_f")
    return spark.sql("""
        WITH s AS (
            SELECT categoria, tipo, id_sensor, COUNT(*) AS lecturas,
                   SUM(CASE WHEN valido THEN 0 ELSE 1 END) AS invalidas
            FROM lecturas_f GROUP BY categoria, tipo, id_sensor
        ), a AS (
            SELECT id_sensor, COUNT(*) AS alertas,
                   SUM(CASE WHEN nivel = 'critica' THEN 1 ELSE 0 END) AS criticas
            FROM alertas_f GROUP BY id_sensor
        ), g AS (
            SELECT categoria AS cat, tipo AS tip, GROUPING(categoria) AS g_cat, GROUPING(tipo) AS g_tipo,
                   COUNT(*) AS sensores,
                   SUM(s.lecturas) AS lecturas,
                   SUM(s.invalidas) AS invalidas,
                   SUM(COALESCE(a.alertas, 0)) AS alertas,
                   SUM(COALESCE(a.criticas, 0)) AS alertas_criticas
            FROM s LEFT JOIN a USING (id_sensor)
            GROUP BY ROLLUP (categoria, tipo)
        )
        SELECT CASE WHEN g_cat = 1 THEN 'TOTAL' ELSE cat END AS categoria,
               CASE WHEN g_cat = 1 THEN '' WHEN g_tipo = 1 THEN '(subtotal)' ELSE tip END AS tipo,
               sensores, lecturas,
               ROUND(lecturas / sensores, 1) AS lecturas_por_sensor,
               ROUND(100 * invalidas / lecturas, 2) AS pct_invalidas,
               alertas, alertas_criticas
        FROM g
        ORDER BY g_cat, cat, g_tipo, tip
    """)


def c09_comparacion_anios(spark, f):
    """Comparacion historica entre anios: los meses del periodo elegido, en 2024, 2025 y 2026."""
    desde, hasta = periodo(f)
    if desde and hasta and (hasta - desde).days < 365:
        meses, d = [], desde.replace(day=1)
        while d < hasta:
            meses.append(d.month)
            d = (d + timedelta(days=32)).replace(day=1)
    else:
        meses = list(range(1, 13))
    # se usan todos los anios: solo se filtran los meses, los distritos y los tipos
    sin_fechas = {k: v for k, v in f.items() if k not in ("desde", "hasta")}
    df = lecturas(spark, sin_fechas).filter(F.month("fecha_hora").isin(sorted(set(meses))))
    variables = ["no2", "pm10", "pm25", "o3", "temperatura", "humedad", "precipitacion",
                 "intensidad", "carga", "consumo_kwh"]
    tabla = (largo(df, variables, ["anio", "fecha_hora"])
             .withColumn("mes", F.month("fecha_hora"))
             .groupBy("variable", "mes").pivot("anio", ANIOS).agg(F.round(F.avg("valor"), 3)))
    cambio = lambda a, b: F.round(100 * (F.col(str(b)) - F.col(str(a))) / F.abs(F.col(str(a))), 2)
    return (tabla.withColumn("cambio_2025_vs_2024_pct", cambio(2024, 2025))
            .withColumn("cambio_2026_vs_2025_pct", cambio(2025, 2026))
            .withColumnRenamed("2024", "promedio_2024")
            .withColumnRenamed("2025", "promedio_2025")
            .withColumnRenamed("2026", "promedio_2026")
            .orderBy("variable", "mes"))


def c10_reporte_consolidado(spark, f):
    """Reporte consolidado por distrito con fila total de los distritos elegidos. No aplica el filtro de tipo."""
    df = lecturas(spark, f, tipos=False)
    medidas = [F.countDistinct("id_sensor").alias("sensores"), F.count("*").alias("lecturas"),
               F.round(F.avg(valor("no2")), 2).alias("no2"),
               F.round(F.avg(valor("pm25")), 2).alias("pm25"),
               F.round(420 + 60 * F.avg(valor("co")), 1).alias("co2_estimado_ppm"),
               F.round(F.avg(valor("temperatura")), 2).alias("temperatura"),
               F.round(F.avg(valor("ruido_db")), 2).alias("ruido_db"),
               F.round(F.avg(valor("intensidad")), 1).alias("intensidad_vehicular"),
               F.round(F.avg(valor("carga")), 2).alias("congestion_carga"),
               F.round(F.avg(valor("consumo_kwh")), 2).alias("consumo_kwh")]
    por_distrito = df.groupBy("distrito").agg(*medidas)
    madrid = df.agg(*medidas).withColumn("distrito", F.lit("TOTAL SELECCION"))

    def contar(nombre, esquema, campo, extra=None):
        c = coleccion(spark, nombre, esquema, campo, f)
        aggs = [F.count("*").alias(nombre)] + ([extra] if extra is not None else [])
        uno = c.groupBy("distrito").agg(*aggs)
        return uno.unionByName(c.agg(*aggs).withColumn("distrito", F.lit("TOTAL SELECCION")))

    eventos = contar("eventos", ESQUEMA_EVENTO, "timestamp")
    alertas = contar("alertas", ESQUEMA_ALERTA, "timestamp",
                     F.sum(F.when(F.col("nivel") == "critica", 1).otherwise(0)).alias("alertas_criticas"))
    incidentes = contar("incidentes", ESQUEMA_INCIDENTE, "fecha_reporte")
    reporte = (por_distrito.unionByName(madrid)
               .join(eventos, "distrito", "left").join(alertas, "distrito", "left")
               .join(incidentes, "distrito", "left")
               .fillna(0, ["eventos", "alertas", "alertas_criticas", "incidentes"]))
    # referencia: 40 ug/m3 es un limite anual; aqui solo sirve para comparar zonas
    nivel = (F.when(F.col("no2").isNull(), "sin datos").when(F.col("no2") > 40, "alto")
             .when(F.col("no2") > 25, "medio").otherwise("bajo"))
    columnas = ["distrito", "referencia_no2", "sensores", "lecturas", "no2", "pm25", "co2_estimado_ppm",
                "temperatura", "ruido_db", "intensidad_vehicular", "congestion_carga", "consumo_kwh",
                "eventos", "alertas", "alertas_criticas", "incidentes"]
    return (reporte.withColumn("referencia_no2", nivel).select(*columnas)
            .orderBy(F.when(F.col("distrito") == "TOTAL SELECCION", 1).otherwise(0), "distrito"))


CONSULTAS = {
    1: c01_sensores_mas_informacion,
    2: c02_distribucion_geografica_eventos,
    3: c03_evolucion_temporal,
    4: c04_correlacion_variables,
    5: c05_ranking_zonas_actividad,
    6: c06_tendencias_periodo,
    7: c07_deteccion_anomalias,
    8: c08_agrupamiento_categorias,
    9: c09_comparacion_anios,
    10: c10_reporte_consolidado,
}


def ejecutar_consulta(spark, consulta, filtros):
    """Contrato con el dashboard (consultas_dashboard.py): devuelve el DataFrame de la consulta."""
    if consulta not in CONSULTAS:
        raise ValueError(f"consulta {consulta} no existe, son de 1 a 10")
    return CONSULTAS[consulta](spark, filtros or {})


def main():
    p = argparse.ArgumentParser(description="Corre las 10 consultas de Spark")
    p.add_argument("consultas", nargs="*", type=int, default=list(CONSULTAS))
    p.add_argument("--desde", default="2026-07-01")
    p.add_argument("--hasta", default="2026-08-01", help="exclusivo")
    p.add_argument("--distrito", action="append", dest="distritos")
    p.add_argument("--tipo", action="append", dest="tipos")
    p.add_argument("--guardar", action="store_true", help="guarda cada resultado en Postgres como spark_consulta_NN")
    a = p.parse_args()
    filtros = {"desde": a.desde, "hasta": a.hasta, "distritos": a.distritos, "tipos": a.tipos}

    spark = crear_spark("consultas_spark")
    try:
        for n in a.consultas:
            print(f"\n=== Consulta {n}: {CONSULTAS[n].__doc__.splitlines()[0]}")
            df = ejecutar_consulta(spark, n, filtros)
            df.show(20, truncate=False)
            if a.guardar:
                guardar_pg(df, f"spark_consulta_{n:02d}")
                print(f"guardada en spark_consulta_{n:02d}")
    finally:
        spark.stop()


if __name__ == "__main__":
    main()
