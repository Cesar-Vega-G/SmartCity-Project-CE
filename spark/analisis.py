"""Los 8 analisis obligatorios de Spark (Sprint 2, Luis).

Cada analisis usa todo el historico (2024-01 a 2026-08) y guarda sus tablas en
Postgres con prefijo spark_analisis_. Las conclusiones estan en docs/spark_analisis.md.

    1 descriptivo    estadisticas por variable y sensores mas activos
    2 temporal       evolucion mensual de contaminantes y temperatura a lo largo del dia
    3 correlacional  trafico contra contaminacion, en la misma hora y con retraso
    4 predictivo     prediccion del flujo vehicular diario (tendencia + dia de la semana)
    5 espacial       zonas con mayor contaminacion
    6 movilidad      horas de mayor trafico, entre semana y fin de semana
    7 anomalias      sensores con valores anormales
    8 comparacion    almendra central (dentro de la M-30) contra la periferia

    docker exec smartcity_spark_master /opt/spark/bin/spark-submit /proyecto/spark/analisis.py
    docker exec smartcity_spark_master /opt/spark/bin/spark-submit /proyecto/spark/analisis.py 4 7 --no-guardar
"""
import argparse

from pyspark.sql import Window
from pyspark.sql import functions as F

from comun_spark import crear_spark, guardar_pg, leer_lecturas, leer_pg
from consultas import c04_correlacion_variables, largo, valor

CONTAMINANTES = ["no2", "pm10", "pm25", "o3", "co"]
TODAS = ["no2", "pm10", "pm25", "co", "o3", "temperatura", "humedad", "precipitacion", "ruido_db",
         "intensidad", "ocupacion", "carga", "velocidad", "ocupacion_parking", "consumo_kwh"]
# distritos dentro de la M-30
ALMENDRA = ["Centro", "Arganzuela", "Retiro", "Salamanca", "Chamartin", "Tetuan", "Chamberi"]


def a1_descriptivo(spark, lect):
    """Estadisticas de cada variable (validos) y los sensores que mas lecturas dan."""
    vals = largo(lect, TODAS, ["id_sensor"])
    estad = (vals.groupBy("variable")
             .agg(F.count("*").alias("n"), F.countDistinct("id_sensor").alias("sensores"),
                  F.round(F.avg("valor"), 3).alias("media"), F.round(F.stddev("valor"), 3).alias("desviacion"),
                  F.round(F.min("valor"), 3).alias("minimo"),
                  F.expr("percentile_approx(valor, array(0.25, 0.5, 0.75, 0.95), 1000)").alias("p"),
                  F.round(F.max("valor"), 3).alias("maximo"))
             .select("variable", "n", "sensores", "media", "desviacion", "minimo",
                     F.col("p")[0].alias("p25"), F.col("p")[1].alias("mediana"), F.col("p")[2].alias("p75"),
                     F.col("p")[3].alias("p95"), "maximo")
             .orderBy("variable"))
    activos = (lect.groupBy("id_sensor", "tipo", "distrito")
               .agg(F.count("*").alias("lecturas"),
                    F.round(100 * F.avg(F.when(F.col("valido"), 1).otherwise(0)), 2).alias("pct_validas"),
                    F.min("fecha_hora").alias("desde"), F.max("fecha_hora").alias("hasta"))
               .withColumn("lecturas_por_dia", F.round(F.col("lecturas") / (
                   (F.unix_timestamp("hasta") - F.unix_timestamp("desde")) / 86400 + 1), 1))
               .orderBy(F.desc("lecturas"), "id_sensor").limit(20))
    return {"descriptivo": estad, "sensores_activos": activos}


def a2_temporal(spark, lect):
    """Evolucion mensual de contaminantes y como cambia la temperatura durante el dia."""
    aire = lect.filter(F.col("tipo") == "calidad_aire")
    mensual = (aire.groupBy(F.date_trunc("month", "fecha_hora").alias("mes"))
               .agg(*[F.round(F.avg(valor(v)), 2).alias(v) for v in CONTAMINANTES])
               .orderBy("mes"))
    clima = lect.filter(F.col("tipo") == "meteorologico")
    estacion = (F.when(F.month("fecha_hora").isin(12, 1, 2), "invierno")
                .when(F.month("fecha_hora").isin(3, 4, 5), "primavera")
                .when(F.month("fecha_hora").isin(6, 7, 8), "verano").otherwise("otono"))
    perfil = (clima.withColumn("estacion", estacion)
              .groupBy(F.hour("fecha_hora").alias("hora"))
              .pivot("estacion", ["invierno", "primavera", "verano", "otono"])
              .agg(F.round(F.avg(valor("temperatura")), 2))
              .orderBy("hora"))
    return {"mensual": mensual, "temperatura_por_hora": perfil}


def a3_correlacional(spark, lect):
    """Trafico contra contaminacion: pares de variables y efecto con 0 a 3 horas de retraso."""
    # periodo con datos de trafico
    filtros = {"desde": "2026-06-01", "hasta": "2026-09-01"}
    pares = c04_correlacion_variables(spark, filtros)
    t = lect.filter(F.col("fecha_hora") >= "2026-06-01").withColumn("hora", F.date_trunc("hour", "fecha_hora"))
    trafico = (t.filter(F.col("tipo") == "trafico").groupBy("distrito", "hora")
               .agg(F.avg(valor("intensidad")).alias("intensidad")))
    aire = (t.filter(F.col("tipo") == "calidad_aire").groupBy("distrito", "hora")
            .agg(F.avg(valor("no2")).alias("no2")))
    filas = []
    for retraso in range(4):
        r = (trafico.withColumn("hora", F.col("hora") + F.expr(f"INTERVAL {retraso} HOURS"))
             .join(aire, ["distrito", "hora"])
             .filter(F.col("intensidad").isNotNull() & F.col("no2").isNotNull())
             .agg(F.corr("intensidad", "no2").alias("r"), F.count("*").alias("n")).first())
        filas.append((retraso, round(float(r["r"]), 4), int(r["n"])))
    retraso = spark.createDataFrame(filas, "retraso_horas int, correlacion_intensidad_no2 double, pares long")
    return {"correlacion": pares, "correlacion_retraso": retraso}


def a4_predictivo(spark, lect):
    """Prediccion del flujo vehicular diario: tendencia lineal por el efecto del dia de la semana.

    Se entrena con junio y julio, se valida con agosto (error porcentual medio) y despues
    se reentrena con los 3 meses para predecir las 2 semanas siguientes."""
    diario = (lect.filter(F.col("tipo") == "trafico")
              .groupBy(F.to_date("fecha_hora").alias("dia"))
              .agg(F.avg(valor("intensidad")).alias("intensidad")))
    inicio = diario.agg(F.min("dia")).first()[0]
    diario = (diario.withColumn("t", F.datediff("dia", F.lit(inicio)))
              .withColumn("dow", F.dayofweek("dia")).cache())

    def ajustar(entrena):
        # efecto de cada dia de la semana: su promedio dividido entre el promedio general
        media = entrena.agg(F.avg("intensidad")).first()[0]
        factor = entrena.groupBy("dow").agg((F.avg("intensidad") / F.lit(media)).alias("factor"))
        sin_semana = entrena.join(factor, "dow").withColumn("base", F.col("intensidad") / F.col("factor"))
        m = sin_semana.agg(F.expr("regr_slope(base, t)").alias("b"), F.expr("regr_intercept(base, t)").alias("a")).first()
        return factor, float(m["a"]), float(m["b"])

    def predecir(df, factor, a, b):
        return (df.join(F.broadcast(factor), "dow")
                .withColumn("prediccion", (F.lit(a) + F.lit(b) * F.col("t")) * F.col("factor")))

    entrena = diario.filter(F.col("dia") < "2026-08-01")
    prueba = diario.filter(F.col("dia") >= "2026-08-01")
    factor, a, b = ajustar(entrena)
    validacion = predecir(prueba, factor, a, b)
    error = validacion.agg(F.avg(F.abs(F.col("prediccion") - F.col("intensidad")) / F.col("intensidad"))).first()[0]
    print(f"error porcentual medio en agosto: {100 * error:.2f} %  (pendiente {b:.3f} veh/h por dia)")

    factor, a, b = ajustar(diario)
    ultimo = diario.agg(F.max("t")).first()[0]
    futuro = (spark.range(ultimo + 1, ultimo + 15).withColumnRenamed("id", "t")
              .withColumn("dia", F.date_add(F.lit(inicio), F.col("t").cast("int")))
              .withColumn("dow", F.dayofweek("dia")).withColumn("intensidad", F.lit(None).cast("double")))
    serie = (predecir(validacion.select("dia", "t", "dow", "intensidad").unionByName(
                 entrena.select("dia", "t", "dow", "intensidad")), factor, a, b)
             .withColumn("conjunto", F.when(F.col("dia") < "2026-08-01", "entrenamiento").otherwise("validacion"))
             .unionByName(predecir(futuro, factor, a, b).withColumn("conjunto", F.lit("prediccion")))
             .select("dia", "conjunto", F.round("intensidad", 1).alias("real"),
                     F.round("prediccion", 1).alias("prediccion"))
             .orderBy("dia"))
    modelo = spark.createDataFrame(
        [(round(a, 3), round(b, 4), round(100 * b * 30 / a, 2), round(100 * error, 2))],
        "intercepto double, pendiente_por_dia double, crecimiento_mensual_pct double, error_validacion_pct double")
    return {"prediccion_trafico": serie, "modelo_trafico": modelo}


def a5_espacial(spark, lect):
    """Zonas con mayor contaminacion: promedio, horas sobre el limite e indice combinado."""
    limites = {r["nombre"]: float(r["limite_alerta"]) for r in
               leer_pg(spark, "variable").filter(F.col("limite_alerta").isNotNull()).collect()}
    aire = largo(lect.filter(F.col("tipo") == "calidad_aire"), CONTAMINANTES, ["distrito"])
    limite = F.create_map(*[x for v in CONTAMINANTES for x in (F.lit(v), F.lit(limites[v]))])
    por_var = (aire.withColumn("sobre", (F.col("valor") > limite[F.col("variable")]).cast("int"))
               .groupBy("distrito").pivot("variable", CONTAMINANTES)
               .agg(F.round(F.avg("valor"), 2).alias("prom"), F.round(100 * F.avg("sobre"), 3).alias("pct_sobre")))
    # indice: cada contaminante dividido entre el promedio de la ciudad; 100 = ciudad promedio
    medidos = ["no2", "pm10", "pm25"]
    for v in medidos:
        por_var = por_var.withColumn(f"_r_{v}", F.col(f"{v}_prom") / F.avg(f"{v}_prom").over(Window.partitionBy()))
    partes = [F.col(f"_r_{v}") for v in medidos]
    usados = sum(F.when(p.isNotNull(), 1).otherwise(0) for p in partes)
    suma = sum(F.coalesce(p, F.lit(0)) for p in partes)
    centro = leer_pg(spark, "(SELECT d.nombre AS distrito, AVG(u.latitud)::float8 AS lat, AVG(u.longitud)::float8 AS lon "
                            "FROM distrito d JOIN ubicacion u USING (id_distrito) GROUP BY d.nombre) c")
    res = (por_var.withColumn("indice_contaminacion", F.round(100 * suma / usados, 1))
           .withColumn("contaminantes_en_indice", usados)
           .drop(*[f"_r_{v}" for v in medidos])
           .join(centro, "distrito", "left")
           .filter(F.col("indice_contaminacion").isNotNull())
           .withColumn("puesto", F.rank().over(Window.orderBy(F.desc("indice_contaminacion"))))
           .orderBy("puesto"))
    return {"espacial": res}


def a6_movilidad(spark, lect):
    """Horas de mayor trafico entre semana y fin de semana, y la hora pico de cada distrito."""
    t = (lect.filter(F.col("tipo") == "trafico")
         .withColumn("tipo_dia", F.when(F.dayofweek("fecha_hora").isin(1, 7), "fin_de_semana").otherwise("laborable"))
         .withColumn("hora", F.hour("fecha_hora")))
    horas = (t.groupBy("tipo_dia", "hora")
             .agg(F.round(F.avg(valor("intensidad")), 1).alias("intensidad"),
                  F.round(F.avg(valor("carga")), 2).alias("carga"),
                  F.round(F.avg(valor("ocupacion")), 2).alias("ocupacion"))
             .withColumn("puesto", F.rank().over(Window.partitionBy("tipo_dia").orderBy(F.desc("intensidad"))))
             .orderBy("tipo_dia", "hora"))
    por_distrito = (t.filter(F.col("tipo_dia") == "laborable").groupBy("distrito", "hora")
                    .agg(F.avg(valor("intensidad")).alias("intensidad"))
                    .withColumn("n", F.row_number().over(Window.partitionBy("distrito").orderBy(F.desc("intensidad"))))
                    .filter(F.col("n") == 1)
                    .select("distrito", F.col("hora").alias("hora_pico"), F.round("intensidad", 1).alias("intensidad_pico"))
                    .orderBy(F.desc("intensidad_pico")))
    return {"movilidad_horas": horas, "movilidad_hora_pico_distrito": por_distrito}


def a7_anomalias(spark, lect):
    """Sensores con valores anormales: lecturas a 3 desviaciones de lo normal para ese sensor a esa hora."""
    vals = (largo(lect, [v for v in TODAS if v != "precipitacion"], ["id_sensor", "tipo", "distrito", "fecha_hora"])
            .withColumn("hora", F.hour("fecha_hora")))
    # lo normal se mide por sensor, variable y hora del dia: asi el trafico de la hora pico no cuenta como anomalia
    stats = vals.groupBy("id_sensor", "variable", "hora").agg(F.avg("valor").alias("media"),
                                                              F.stddev("valor").alias("sd"), F.count("*").alias("n"))
    z = (vals.join(stats, ["id_sensor", "variable", "hora"])
         .filter((F.col("n") >= 30) & (F.col("sd") > 0))
         .withColumn("z", (F.col("valor") - F.col("media")) / F.col("sd")))
    por_sensor = (z.groupBy("id_sensor", "tipo", "distrito", "variable")
                  .agg(F.count("*").alias("lecturas"),
                       F.sum((F.abs("z") >= 3).cast("int")).alias("anomalias"),
                       F.round(F.max(F.abs("z")), 2).alias("z_maximo"),
                       F.max(F.when(F.abs("z") >= 3, F.col("fecha_hora"))).alias("ultima_anomalia"))
                  .withColumn("pct_anomalias", F.round(100 * F.col("anomalias") / F.col("lecturas"), 3))
                  .filter(F.col("anomalias") > 0)
                  .orderBy(F.desc("pct_anomalias"), F.desc("z_maximo")))
    # dias con muchas anomalias a la vez: episodios de toda la ciudad, no fallas de un sensor
    episodios = (z.filter(F.abs("z") >= 3).groupBy(F.to_date("fecha_hora").alias("dia"), "variable")
                 .agg(F.countDistinct("id_sensor").alias("sensores"), F.count("*").alias("anomalias"),
                      F.round(F.max("z"), 1).alias("z_maximo"))
                 .filter(F.col("sensores") >= 5)
                 .orderBy(F.desc("sensores"), F.desc("anomalias")))
    return {"anomalias_sensor": por_sensor, "anomalias_episodios": episodios}


def a8_comparacion(spark, lect):
    """Almendra central (dentro de la M-30) contra la periferia, por anio."""
    zona = F.when(F.col("distrito").isin(ALMENDRA), "almendra_central").otherwise("periferia")
    vars_ = ["no2", "pm10", "pm25", "o3", "temperatura", "ruido_db", "intensidad", "carga", "ocupacion_parking", "consumo_kwh"]
    vals = largo(lect.withColumn("zona", zona), vars_, ["zona", "anio"])
    tabla = (vals.groupBy("variable", "anio").pivot("zona", ["almendra_central", "periferia"])
             .agg(F.round(F.avg("valor"), 3))
             .withColumn("diferencia_pct", F.round(100 * (F.col("almendra_central") - F.col("periferia"))
                                                   / F.abs(F.col("periferia")), 2))
             .orderBy("variable", "anio"))
    return {"comparacion_zonas": tabla}


ANALISIS = {1: a1_descriptivo, 2: a2_temporal, 3: a3_correlacional, 4: a4_predictivo,
            5: a5_espacial, 6: a6_movilidad, 7: a7_anomalias, 8: a8_comparacion}


def main():
    p = argparse.ArgumentParser(description="Corre los 8 analisis de Spark")
    p.add_argument("analisis", nargs="*", type=int, default=list(ANALISIS))
    p.add_argument("--no-guardar", action="store_true", help="solo muestra, no escribe en Postgres")
    a = p.parse_args()

    spark = crear_spark("analisis_spark")
    try:
        lect = leer_lecturas(spark).cache()
        for n in a.analisis:
            f = ANALISIS[n]
            print(f"\n=== Analisis {n}: {f.__doc__.splitlines()[0]}")
            for nombre, df in f(spark, lect).items():
                print(f"--- {nombre}")
                df.show(30, truncate=False)
                if not a.no_guardar:
                    guardar_pg(df, f"spark_analisis_{nombre}")
    finally:
        spark.stop()


if __name__ == "__main__":
    main()
