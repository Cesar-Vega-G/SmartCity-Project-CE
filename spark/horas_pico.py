"""Resultado de Spark para el grafico 4 del dashboard.

Pregunta: que zonas tienen mas contaminacion durante las horas pico de trafico.

1. Con las lecturas de trafico, Spark busca las horas del dia con mas vehiculos
   (las 6 horas con mayor intensidad promedio). No se fijan a mano.
2. Para cada distrito, dia y contaminante guarda la suma y la cantidad de lecturas
   en horas pico y en el resto del dia. Asi el dashboard puede filtrar por periodo
   y distrito y calcular el incremento sin volver a correr Spark.

Tablas en Postgres: spark_horas_pico y spark_contaminacion_pico.

    docker exec smartcity_spark_master /opt/spark/bin/spark-submit /proyecto/spark/horas_pico.py
"""
from pyspark.sql import functions as F

from comun_spark import crear_spark, guardar_pg, leer_lecturas
from consultas import valor

HORAS_PICO = 6
CONTAMINANTES = ["no2", "pm10", "pm25", "co", "o3"]

spark = crear_spark("horas_pico")
lecturas = leer_lecturas(spark)

# 1. horas con mas trafico, promedio de intensidad de todos los puntos
horas = (lecturas.filter(F.col("tipo") == "trafico")
         .groupBy(F.hour("fecha_hora").alias("hora"))
         .agg(F.round(F.avg(valor("intensidad")), 1).alias("intensidad_media"),
              F.count("*").alias("lecturas")))
pico = [r["hora"] for r in horas.orderBy(F.desc("intensidad_media")).limit(HORAS_PICO).collect()]
horas = horas.withColumn("es_pico", F.col("hora").isin(pico)).orderBy("hora")
print("horas pico:", sorted(pico))
horas.show(24)
guardar_pg(horas, "spark_horas_pico")

# 2. contaminacion en horas pico contra el resto, por distrito y dia
pares = ", ".join(f"'{v}', `{v}`" for v in CONTAMINANTES)
aire = (lecturas.filter(F.col("tipo") == "calidad_aire")
        .select("distrito", "fecha_hora", *[valor(v).alias(v) for v in CONTAMINANTES])
        .select("distrito", F.to_date("fecha_hora").alias("dia"),
                F.hour("fecha_hora").isin(pico).alias("es_pico"),
                F.expr(f"stack({len(CONTAMINANTES)}, {pares}) as (variable, valor)"))
        .filter(F.col("valor").isNotNull()))

en_pico = F.col("es_pico")
resultado = (aire.groupBy("distrito", "dia", "variable")
             .agg(F.sum(F.when(en_pico, F.col("valor"))).alias("suma_pico"),
                  F.count(F.when(en_pico, 1)).alias("n_pico"),
                  F.sum(F.when(~en_pico, F.col("valor"))).alias("suma_resto"),
                  F.count(F.when(~en_pico, 1)).alias("n_resto")))
guardar_pg(resultado, "spark_contaminacion_pico")

# resumen de todo el historico para revisar
(resultado.filter(F.col("variable") == "no2").groupBy("distrito")
 .agg((F.sum("suma_pico") / F.sum("n_pico")).alias("no2_pico"),
      (F.sum("suma_resto") / F.sum("n_resto")).alias("no2_resto"))
 .withColumn("incremento_pct", F.round(100 * (F.col("no2_pico") - F.col("no2_resto")) / F.col("no2_resto"), 1))
 .orderBy(F.desc("incremento_pct")).show(25))

spark.stop()
