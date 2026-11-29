"""Mapa y tabla de detalle (Luis).

Mapa: sensores de PostgreSQL con sus coordenadas, como puntos por tipo o como
capa de calor pesada por las alertas de MongoDB en el periodo.
Tabla: tres fuentes a elegir (mediciones de PostgreSQL, lecturas crudas y eventos
de MongoDB), con filtros de sensor, variable, rango de valores y tipo de evento,
y paginacion en la base (LIMIT/OFFSET en Postgres, skip/limit en Mongo).
"""
import pandas as pd
import pydeck as pdk
import streamlit as st

from conexiones import mongo, origen, pg_df

# colores fijos por tipo de sensor (RGB)
COLORES = {
    "calidad_aire": [209, 73, 91], "meteorologico": [237, 174, 73], "ruido": [126, 87, 194],
    "trafico": [61, 122, 184], "estacionamiento": [0, 137, 123], "medidor_energia": [120, 144, 156],
}
TIPOS_EVENTO = ["congestion", "pico_contaminacion", "ruido_excesivo", "falla_sensor", "pico_consumo"]
POR_PAGINA = 50


@st.cache_data(ttl=600)
def sensores(distritos, tipos):
    df = pg_df("""
        SELECT id_sensor, nombre_sensor, tipo_sensor, distrito, estado,
               latitud::float AS lat, longitud::float AS lon
        FROM v_sensor_detalle
        WHERE distrito = ANY(%s) AND tipo_sensor = ANY(%s)""", (list(distritos), list(tipos)))
    return df


@st.cache_data(ttl=600)
def alertas_por_sensor(desde, hasta, distritos):
    filas = mongo().alertas.aggregate([
        {"$match": {"timestamp": {"$gte": desde, "$lt": hasta}, "ubicacion.distrito": {"$in": list(distritos)}}},
        {"$group": {"_id": "$id_sensor", "alertas": {"$sum": 1}}},
    ])
    return {r["_id"]: r["alertas"] for r in filas}


def mapa(f):
    st.markdown("#### Mapa de sensores")
    capa = st.radio("Capa", ["Puntos por tipo de sensor", "Calor de alertas"], horizontal=True, key="mapa_capa")
    df = sensores(tuple(f["distritos"]), tuple(f["tipos"]))
    if df.empty:
        st.info("No hay sensores con estos filtros.")
        return
    alertas = alertas_por_sensor(f["desde"], f["hasta"], tuple(f["distritos"]))
    df["alertas"] = df["id_sensor"].map(alertas).fillna(0).astype(int)
    df["color"] = df["tipo_sensor"].map(lambda t: COLORES.get(t, [80, 80, 80]))

    if capa == "Puntos por tipo de sensor":
        layer = pdk.Layer("ScatterplotLayer", df, get_position="[lon, lat]", get_fill_color="color",
                          get_radius=180, radius_min_pixels=3, radius_max_pixels=12, opacity=0.8,
                          stroked=True, get_line_color=[255, 255, 255], line_width_min_pixels=1, pickable=True)
    else:
        con_alertas = df[df["alertas"] > 0]
        if con_alertas.empty:
            st.info("No hubo alertas en el periodo; se muestran los sensores como puntos.")
        layer = pdk.Layer("HeatmapLayer", con_alertas, get_position="[lon, lat]", get_weight="alertas",
                          radius_pixels=60, opacity=0.85, pickable=False)
    vista = pdk.ViewState(latitude=float(df["lat"].mean()), longitude=float(df["lon"].mean()), zoom=10.3)
    tooltip = {"html": "<b>{id_sensor}</b> · {tipo_sensor}<br/>{nombre_sensor}<br/>{distrito} · {estado}"
                       "<br/>alertas en el periodo: {alertas}"}
    st.pydeck_chart(pdk.Deck(layers=[layer], initial_view_state=vista, tooltip=tooltip,
                             map_provider="carto", map_style=pdk.map_styles.CARTO_LIGHT), height=460)

    if capa == "Puntos por tipo de sensor":
        presentes = [t for t in COLORES if t in set(df["tipo_sensor"])]
        st.markdown(" ".join(
            f"<span style='color:rgb({','.join(map(str, COLORES[t]))})'>●</span> {t}" for t in presentes),
            unsafe_allow_html=True)
    st.caption(f"{len(df)} sensores · {int(df['alertas'].sum())} alertas en el periodo")
    origen("PostgreSQL (v_sensor_detalle: coordenadas y estado) · MongoDB (alertas por sensor)")


# ---------------------------------------------------------------- tabla

@st.cache_data(ttl=600)
def tabla_pg(desde, hasta, distritos, tipos, sensor, variable, rango, solo_limite, pagina):
    where = ["fecha_hora >= %s", "fecha_hora < %s", "distrito = ANY(%s)", "tipo_sensor = ANY(%s)"]
    params = [desde, hasta, list(distritos), list(tipos)]
    if sensor:
        where.append("id_sensor ILIKE %s")
        params.append(f"%{sensor}%")
    if variable:
        where.append("variable = %s")
        params.append(variable)
        if rango:
            where.append("valor BETWEEN %s AND %s")
            params += list(rango)
    if solo_limite:
        where.append("supera_limite")
    filtro = " AND ".join(where)
    total = int(pg_df(f"SELECT COUNT(*) AS n FROM v_medicion_detalle WHERE {filtro}", tuple(params))["n"].iloc[0])
    df = pg_df(f"""
        SELECT fecha_hora, id_sensor, tipo_sensor, distrito, variable, valor::float AS valor, unidad,
               limite_alerta::float AS limite, supera_limite
        FROM v_medicion_detalle WHERE {filtro}
        ORDER BY fecha_hora DESC, id_sensor, variable
        LIMIT %s OFFSET %s""", tuple(params + [POR_PAGINA, (pagina - 1) * POR_PAGINA]))
    return total, df


@st.cache_data(ttl=600)
def rango_variable(desde, hasta, distritos, variable):
    df = pg_df("""SELECT MIN(valor)::float AS lo, MAX(valor)::float AS hi FROM v_medicion_detalle
                  WHERE variable = %s AND fecha_hora >= %s AND fecha_hora < %s AND distrito = ANY(%s)""",
               (variable, desde, hasta, list(distritos)))
    lo, hi = df["lo"].iloc[0], df["hi"].iloc[0]
    return (None, None) if lo is None or pd.isna(lo) else (float(lo), float(hi))


@st.cache_data(ttl=600)
def tabla_mongo(coleccion, desde, hasta, distritos, tipos, sensor, eventos, pagina):
    filtro = {"timestamp": {"$gte": desde, "$lt": hasta}, "ubicacion.distrito": {"$in": list(distritos)}}
    if sensor:
        filtro["id_sensor"] = {"$regex": sensor, "$options": "i"}
    if coleccion == "lecturas":
        filtro["tipo"] = {"$in": list(tipos)}
        campos = {"_id": 0, "timestamp": 1, "id_sensor": 1, "tipo": 1, "ubicacion.distrito": 1,
                  "medicion": 1, "valido": 1, "invalidos": 1}
    else:
        if eventos:
            filtro["tipo_evento"] = {"$in": list(eventos)}
        campos = {"_id": 0, "timestamp": 1, "tipo_evento": 1, "severidad": 1, "id_sensor": 1,
                  "ubicacion.distrito": 1, "detalles": 1}
    col = mongo()[coleccion]
    total = col.count_documents(filtro)
    docs = list(col.find(filtro, campos).sort([("timestamp", -1), ("id_sensor", 1)])
                .skip((pagina - 1) * POR_PAGINA).limit(POR_PAGINA))
    df = pd.json_normalize(docs)
    df = df.rename(columns={"ubicacion.distrito": "distrito"})
    # las columnas anidadas (medicion.*, detalles.*) quedan aplanadas; las listas se muestran como texto
    for c in df.columns:
        if df[c].map(lambda v: isinstance(v, list)).any():
            df[c] = df[c].map(lambda v: ", ".join(map(str, v)) if isinstance(v, list) else v)
    return total, df


def tabla(f):
    st.markdown("#### Tabla de detalle")
    fuente = st.radio("Fuente", ["Mediciones por hora (PostgreSQL)", "Lecturas crudas (MongoDB)", "Eventos (MongoDB)"],
                      horizontal=True, key="tabla_fuente")
    c = st.columns([1, 1, 2])
    sensor = c[0].text_input("Buscar sensor", placeholder="S-00002", key="tabla_sensor").strip()
    variable, rango, solo_limite, eventos = None, None, False, None
    d, h, dis, tip = f["desde"], f["hasta"], tuple(f["distritos"]), tuple(f["tipos"])

    if fuente.startswith("Mediciones"):
        vars_ = pg_df("SELECT nombre FROM variable ORDER BY nombre")["nombre"].tolist()
        elegida = c[1].selectbox("Variable", ["(todas)"] + vars_, key="tabla_variable")
        if elegida != "(todas)":
            variable = elegida
            lo, hi = rango_variable(d, h, dis, variable)
            if lo is not None and hi > lo:
                rango = c[2].slider("Rango de valores", lo, hi, (lo, hi), key=f"tabla_rango_{variable}")
                rango = None if rango == (lo, hi) else rango
        solo_limite = st.checkbox("Solo valores que superan su limite de alerta", key="tabla_limite")
    elif fuente.startswith("Eventos"):
        eventos = c[1].multiselect("Tipo de evento", TIPOS_EVENTO, placeholder="Todos", key="tabla_eventos")

    # la pagina vuelve a 1 cuando cambia cualquier filtro
    firma = (fuente, sensor, variable, rango, solo_limite, tuple(eventos or ()), d, h, dis, tip)
    if st.session_state.get("tabla_firma") != firma:
        st.session_state["tabla_firma"] = firma
        st.session_state["tabla_pagina"] = 1
    pagina = st.session_state.get("tabla_pagina", 1)

    if fuente.startswith("Mediciones"):
        total, df = tabla_pg(d, h, dis, tip, sensor, variable, rango, solo_limite, pagina)
    else:
        coleccion = "lecturas" if fuente.startswith("Lecturas") else "eventos"
        total, df = tabla_mongo(coleccion, d, h, dis, tip, sensor, tuple(eventos or ()), pagina)

    paginas = max(1, -(-total // POR_PAGINA))
    st.dataframe(df, use_container_width=True, hide_index=True, height=420)
    c = st.columns([1, 1, 4])
    c[0].number_input("Pagina", 1, paginas, key="tabla_pagina")
    c[2].caption(f"{total:,} filas · {paginas:,} paginas de {POR_PAGINA}".replace(",", "."))
    if fuente.startswith("Mediciones"):
        origen("PostgreSQL (vista v_medicion_detalle: promedio por hora de valores validos)")
    else:
        origen(f"MongoDB (coleccion {coleccion}, documentos tal como se guardaron)")


def mostrar(f):
    mapa(f)
    st.divider()
    tabla(f)
