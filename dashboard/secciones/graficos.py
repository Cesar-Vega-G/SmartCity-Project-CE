"""Graficos analiticos (Luis): serie temporal, barras por zona, dona y resultado de Spark.

Cada grafico sale de un motor distinto y lo dice debajo con origen():
    1. Serie temporal ........ PostgreSQL (v_medicion_detalle)
    2. Comparativa por zonas . MongoDB (lecturas crudas, aggregation)
    3. Distribucion por tipo . PostgreSQL o MongoDB, segun lo que se elija
    4. Resultado de Spark .... Spark (spark/horas_pico.py) guardado en PostgreSQL
"""
import altair as alt
import pandas as pd
import streamlit as st
from psycopg.errors import UndefinedTable

from conexiones import mongo, origen, pg_df

CONTAMINANTES = ["no2", "pm10", "pm25", "co", "o3"]
TOP = 3
DESTACADO = "#d1495b"
NORMAL = "#9aa5b1"


# que variables mide cada tipo de sensor (docs/contrato_datos.md)
VARIABLES_POR_TIPO = {
    "calidad_aire": ["no2", "pm10", "pm25", "co", "o3"],
    "meteorologico": ["temperatura", "humedad", "precipitacion"],
    "ruido": ["ruido_db"],
    "trafico": ["intensidad", "ocupacion", "carga", "velocidad"],
    "estacionamiento": ["ocupacion_parking"],
    "medidor_energia": ["consumo_kwh"],
}


@st.cache_data(ttl=3600)
def variables():
    """Variables con su unidad (catalogo de Postgres) y el tipo de sensor que las mide."""
    unidades = pg_df("SELECT nombre, unidad FROM variable")
    unidades = dict(zip(unidades["nombre"], unidades["unidad"]))
    filas = [(v, unidades.get(v), t) for t, vs in VARIABLES_POR_TIPO.items() for v in vs]
    return pd.DataFrame(filas, columns=["variable", "unidad", "tipo"])


def paso(desde, hasta):
    dias = (hasta - desde).days
    if dias <= 3:
        return "hour", "hora"
    if dias <= 92:
        return "day", "dia"
    return "week", "semana"


@st.cache_data(ttl=600)
def serie(variable, desde, hasta, distritos, por_distrito):
    trunc, _ = paso(desde, hasta)
    grupo = "distrito" if por_distrito else "'Promedio de la seleccion'"
    return pg_df(f"""
        SELECT date_trunc('{trunc}', fecha_hora) AS periodo, {grupo} AS serie, AVG(valor)::float AS valor
        FROM v_medicion_detalle
        WHERE variable = %s AND fecha_hora >= %s AND fecha_hora < %s AND distrito = ANY(%s)
        GROUP BY 1, 2 ORDER BY 1""", (variable, desde, hasta, list(distritos)))


@st.cache_data(ttl=600)
def por_zona_mongo(variable, desde, hasta, distritos):
    campo = f"$medicion.{variable}"
    filas = mongo().lecturas.aggregate([
        {"$match": {"timestamp": {"$gte": desde, "$lt": hasta},
                    "ubicacion.distrito": {"$in": list(distritos)},
                    f"medicion.{variable}": {"$exists": True},
                    "invalidos": {"$ne": variable}}},
        {"$group": {"_id": "$ubicacion.distrito", "valor": {"$avg": campo}, "lecturas": {"$sum": 1}}},
        {"$sort": {"valor": -1}},
    ])
    df = pd.DataFrame(list(filas))
    return df.rename(columns={"_id": "distrito"}) if not df.empty else df


@st.cache_data(ttl=600)
def distribucion(que, desde, hasta, distritos, tipos):
    if que == "Sensores por tipo (PostgreSQL)":
        return pg_df("""
            SELECT tipo_sensor AS grupo, COUNT(*) AS cantidad FROM v_sensor_detalle
            WHERE distrito = ANY(%s) AND tipo_sensor = ANY(%s) GROUP BY 1 ORDER BY 2 DESC""",
                     (list(distritos), list(tipos)))
    if que == "Vehiculos por tipo (PostgreSQL)":
        return pg_df("SELECT tipo AS grupo, COUNT(*) AS cantidad FROM vehiculo GROUP BY 1 ORDER BY 2 DESC")
    filas = mongo().lecturas.aggregate([
        {"$match": {"timestamp": {"$gte": desde, "$lt": hasta},
                    "ubicacion.distrito": {"$in": list(distritos)}, "tipo": {"$in": list(tipos)}}},
        {"$group": {"_id": "$tipo", "cantidad": {"$sum": 1}}},
        {"$sort": {"cantidad": -1}},
    ])
    return pd.DataFrame([{"grupo": r["_id"], "cantidad": r["cantidad"]} for r in filas])


@st.cache_data(ttl=600)
def contaminacion_pico(variable, desde, hasta, distritos):
    df = pg_df("""
        SELECT distrito,
               SUM(suma_pico) / NULLIF(SUM(n_pico), 0) AS pico,
               SUM(suma_resto) / NULLIF(SUM(n_resto), 0) AS resto,
               SUM(n_pico + n_resto) AS lecturas
        FROM spark_contaminacion_pico
        WHERE variable = %s AND dia >= %s AND dia < %s AND distrito = ANY(%s)
        GROUP BY distrito""", (variable, desde.date(), hasta.date(), list(distritos)))
    if df.empty:
        return df
    df[["pico", "resto"]] = df[["pico", "resto"]].astype(float)
    df["incremento_pct"] = (100 * (df["pico"] - df["resto"]) / df["resto"]).round(1)
    return df.dropna(subset=["incremento_pct"]).sort_values("incremento_pct", ascending=False)


@st.cache_data(ttl=3600)
def horas_pico():
    df = pg_df("SELECT hora FROM spark_horas_pico WHERE es_pico ORDER BY hora")
    return df["hora"].tolist()


def etiqueta(variable, unidades):
    u = unidades.get(variable)
    return f"{variable} ({u})" if u else variable


def g1_serie_temporal(f, vars_df, unidades):
    st.markdown("#### 1. Serie temporal")
    disponibles = vars_df[vars_df["tipo"].isin(f["tipos"])]["variable"].drop_duplicates().tolist()
    if not disponibles:
        st.info("Ningun tipo de sensor seleccionado mide variables.")
        return
    var = st.selectbox("Variable", disponibles, index=disponibles.index("no2") if "no2" in disponibles else 0,
                       format_func=lambda v: etiqueta(v, unidades), key="g1_variable")
    por_distrito = len(f["distritos"]) <= 6
    df = serie(var, f["desde"], f["hasta"], tuple(f["distritos"]), por_distrito)
    if df.empty:
        st.info("No hay mediciones de esa variable en el periodo elegido.")
    else:
        _, nombre = paso(f["desde"], f["hasta"])
        graf = (alt.Chart(df).mark_line(point=len(df) < 60)
                .encode(x=alt.X("periodo:T", title=nombre),
                        y=alt.Y("valor:Q", title=etiqueta(var, unidades)),
                        color=alt.Color("serie:N", title=None, legend=alt.Legend(orient="bottom", columns=3)),
                        tooltip=["serie", alt.Tooltip("periodo:T", title=nombre), alt.Tooltip("valor:Q", format=".2f")])
                .properties(height=320))
        st.altair_chart(graf, use_container_width=True)
        if not por_distrito:
            st.caption("Con mas de 6 distritos se muestra el promedio de todos; elija menos para ver una linea por distrito.")
    origen("PostgreSQL (vista v_medicion_detalle, promedio por hora de valores validos)")


def g2_comparativa_zonas(f, vars_df, unidades):
    st.markdown("#### 2. Comparativa por zonas")
    disponibles = vars_df[vars_df["tipo"].isin(f["tipos"])]["variable"].drop_duplicates().tolist()
    if not disponibles:
        st.info("Ningun tipo de sensor seleccionado mide variables.")
        return
    var = st.selectbox("Variable", disponibles,
                       index=disponibles.index("intensidad") if "intensidad" in disponibles else 0,
                       format_func=lambda v: etiqueta(v, unidades), key="g2_variable")
    df = por_zona_mongo(var, f["desde"], f["hasta"], tuple(f["distritos"]))
    if df.empty:
        st.info("No hay lecturas de esa variable en el periodo elegido.")
    else:
        graf = (alt.Chart(df).mark_bar(color="#3d7ab8")
                .encode(x=alt.X("valor:Q", title=f"Promedio de {etiqueta(var, unidades)}"),
                        y=alt.Y("distrito:N", sort="-x", title=None, axis=alt.Axis(labelOverlap=False, labelLimit=200)),
                        tooltip=["distrito", alt.Tooltip("valor:Q", format=".2f"), "lecturas"])
                .properties(height=alt.Step(24)))
        st.altair_chart(graf, use_container_width=True)
    origen("MongoDB (coleccion lecturas, aggregation $match + $group sobre los datos crudos)")


def g3_distribucion(f):
    st.markdown("#### 3. Distribucion proporcional")
    que = st.radio("Mostrar", ["Sensores por tipo (PostgreSQL)", "Lecturas por tipo (MongoDB)",
                               "Vehiculos por tipo (PostgreSQL)"], horizontal=True, key="g3_que")
    df = distribucion(que, f["desde"], f["hasta"], tuple(f["distritos"]), tuple(f["tipos"]))
    if df.empty:
        st.info("No hay datos con estos filtros.")
    else:
        df["pct"] = (100 * df["cantidad"] / df["cantidad"].sum()).round(1)
        base = alt.Chart(df).encode(theta=alt.Theta("cantidad:Q", stack=True),
                                    color=alt.Color("grupo:N", title=None),
                                    tooltip=["grupo", "cantidad", alt.Tooltip("pct:Q", title="%")])
        dona = base.mark_arc(innerRadius=70, outerRadius=130)
        texto = base.mark_text(radius=150, size=12).encode(text=alt.Text("pct:Q", format=".1f"))
        st.altair_chart((dona + texto).properties(height=320), use_container_width=True)
    fuente = "MongoDB (lecturas por tipo)" if "MongoDB" in que else "PostgreSQL (" + (
        "v_sensor_detalle" if "Sensores" in que else "tabla vehiculo, sin filtros de zona") + ")"
    origen(fuente)


def g4_resultado_spark(f, unidades):
    st.markdown("#### 4. Resultado de Spark: zonas que mas se contaminan en horas pico")
    var = st.selectbox("Contaminante", CONTAMINANTES, format_func=lambda v: etiqueta(v, unidades), key="g4_variable")
    try:
        df = contaminacion_pico(var, f["desde"], f["hasta"], tuple(f["distritos"]))
        pico = horas_pico()
    except UndefinedTable:
        st.info("Falta correr spark/horas_pico.py para generar este resultado.")
        return
    if df.empty:
        st.info("No hay mediciones de ese contaminante en el periodo elegido.")
    else:
        top = df.head(TOP)
        frase = ", ".join(f"**{r.distrito}** ({r.incremento_pct:+.1f} %)" for r in top.itertuples())
        st.markdown(f"Las {len(top)} zonas donde {var} mas sube (o menos baja) en horas pico frente al resto del dia: {frase}.")
        if top["incremento_pct"].max() < 0:
            st.caption("En todas las zonas baja en horas pico. Con el NO2 pasa a mediodia: el sol lo transforma en O3, "
                       "por eso conviene comparar con el O3.")
        df["grupo"] = ["Top 3" if i < TOP else "Resto" for i in range(len(df))]
        graf = (alt.Chart(df).mark_bar()
                .encode(x=alt.X("incremento_pct:Q", title="Incremento en horas pico vs resto del dia (%)"),
                        y=alt.Y("distrito:N", sort="-x", title=None, axis=alt.Axis(labelOverlap=False, labelLimit=200)),
                        color=alt.Color("grupo:N", scale=alt.Scale(domain=["Top 3", "Resto"], range=[DESTACADO, NORMAL]),
                                        legend=None),
                        tooltip=["distrito", alt.Tooltip("pico:Q", title="promedio en pico", format=".2f"),
                                 alt.Tooltip("resto:Q", title="promedio resto", format=".2f"),
                                 alt.Tooltip("incremento_pct:Q", title="incremento %"), "lecturas"])
                .properties(height=alt.Step(24)))
        st.altair_chart(graf, use_container_width=True)
        st.caption(f"Horas pico detectadas por Spark con los datos de trafico: {', '.join(f'{h}:00' for h in pico)}.")
    origen("Spark SQL (HDFS → Spark → PostgreSQL, tablas spark_horas_pico y spark_contaminacion_pico)")


def mostrar(f):
    vars_df = variables()
    unidades = dict(zip(vars_df["variable"], vars_df["unidad"]))
    c1, c2 = st.columns(2)
    with c1:
        g1_serie_temporal(f, vars_df, unidades)
    with c2:
        g2_comparativa_zonas(f, vars_df, unidades)
    c3, c4 = st.columns(2)
    with c3:
        g3_distribucion(f)
    with c4:
        g4_resultado_spark(f, unidades)
