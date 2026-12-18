from pathlib import Path
import pandas as pd
import plotly.express as px
import streamlit as st

from scripts.consolidate_mindefensa import consolidar_excels

PARQUET_PATH = Path("data/processed/delitos_consolidado.parquet")
JSON_PATH = Path("config/fuentes.json")

st.set_page_config(
    page_title="Seguridad Mindefensa - Dashboard",
    page_icon="📊",
    layout="wide",
)

# --- Panel izquierdo: Navegación + Pipeline ---
with st.sidebar:
    st.title("Espacios")
    espacio = st.radio(
        "Ir a:",
        ["Resumen ejecutivo", "Tendencias temporales", "Territorio y perfil", "Datos y mapeo"],
        label_visibility="collapsed",
    )

    st.divider()
    st.subheader("Actualización de datos")
    descargar_remoto = st.checkbox("Descargar desde InfoDefensa.json", value=False)
    ejecutar_btn = st.button("Consolidar / Actualizar datos", type="primary", use_container_width=True)

    logs: list[str] = []
    if ejecutar_btn:
        with st.spinner("Consolidando archivos..."):
            try:
                resultado = consolidar_excels(
                    carpeta_excels=Path("."),
                    json_catalogo=JSON_PATH,
                    salida_parquet=PARQUET_PATH,
                    descargar_remoto=descargar_remoto,
                    log=logs.append,
                )
                st.cache_data.clear()
                st.session_state["ultimo_mapeo"] = resultado["mapeos"]
                st.success("Consolidación completada.")
            except Exception as exc:
                st.error(f"Error: {exc}")

    if logs:
        with st.expander("Bitácora de ejecución", expanded=True):
            st.code("\n".join(logs), language="text")


@st.cache_data
def cargar_datos(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    return pd.read_parquet(path)


df = cargar_datos(PARQUET_PATH)

if df.empty:
    st.title("Dashboard de Seguridad — Ministerio de Defensa")
    st.info(
        "Aún no existe `data/processed/delitos_consolidado.parquet`. "
        "Usa el botón **Consolidar / Actualizar datos** en el panel izquierdo para generarlo."
    )
    st.stop()

# --- Filtros globales en el panel izquierdo ---
with st.sidebar:
    st.divider()
    st.subheader("Filtros")
    delitos_disp = sorted(df["delito"].dropna().unique())
    delitos_sel = st.multiselect("Delito", delitos_disp, default=delitos_disp)

    deptos_disp = sorted(df["departamento"].dropna().unique()) if "departamento" in df.columns else []
    deptos_sel = st.multiselect("Departamento", deptos_disp, default=[])

    anios_disp = sorted(df["anio"].dropna().astype(int).unique()) if "anio" in df.columns else []
    if anios_disp:
        rango_anio = st.select_slider(
            "Rango de años",
            options=anios_disp,
            value=(anios_disp[0], anios_disp[-1]),
        )
    else:
        rango_anio = None

df_f = df.copy()
if delitos_sel:
    df_f = df_f[df_f["delito"].isin(delitos_sel)]
if deptos_sel and "departamento" in df_f.columns:
    df_f = df_f[df_f["departamento"].isin(deptos_sel)]
if rango_anio and "anio" in df_f.columns:
    df_f = df_f[df_f["anio"].between(rango_anio[0], rango_anio[1])]

# --- Espacios del dashboard ---
if espacio == "Resumen ejecutivo":
    st.title("Resumen ejecutivo")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Total registros", f"{len(df_f):,}")
    c2.metric("Suma cantidad/víctimas", f"{df_f['cantidad'].sum():,.0f}")
    c3.metric("Delitos activos", df_f["delito"].nunique())
    c4.metric("Departamentos", df_f["departamento"].nunique() if "departamento" in df_f.columns else 0)

    por_delito = (
        df_f.groupby(["categoria", "delito"], as_index=False)["cantidad"]
        .sum()
        .sort_values("cantidad", ascending=False)
    )
    fig = px.bar(por_delito, x="cantidad", y="delito", color="categoria", orientation="h", title="Total por delito")
    st.plotly_chart(fig, use_container_width=True)

elif espacio == "Tendencias temporales":
    st.title("Tendencias temporales")
    if "anio" in df_f.columns and df_f["anio"].notna().any():
        serie_anual = (
            df_f.dropna(subset=["anio"])
            .groupby(["anio", "delito"], as_index=False)["cantidad"]
            .sum()
        )
        fig = px.line(serie_anual, x="anio", y="cantidad", color="delito", markers=True, title="Evolución anual")
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.warning("No se encontraron fechas válidas para graficar tendencias.")

elif espacio == "Territorio y perfil":
    st.title("Territorio y perfil")
    col_a, col_b = st.columns(2)
    if "departamento" in df_f.columns:
        top_depto = (
            df_f.groupby("departamento", as_index=False)["cantidad"]
            .sum()
            .sort_values("cantidad", ascending=False)
            .head(15)
        )
        col_a.plotly_chart(
            px.bar(top_depto, x="cantidad", y="departamento", orientation="h", title="Top 15 departamentos"),
            use_container_width=True,
        )
    if "sexo" in df_f.columns:
        por_sexo = df_f.groupby(["delito", "sexo"], as_index=False)["cantidad"].sum()
        col_b.plotly_chart(
            px.bar(por_sexo, x="delito", y="cantidad", color="sexo", barmode="group", title="Distribución por sexo"),
            use_container_width=True,
        )

elif espacio == "Datos y mapeo":
    st.title("Datos consolidados y mapeo de columnas")
    st.caption(f"Columnas unificadas ({len(df_f.columns)}): {', '.join(df_f.columns)}")
    st.dataframe(df_f.head(500), use_container_width=True)

    if "ultimo_mapeo" in st.session_state:
        st.subheader("Último mapeo detectado por archivo")
        st.json(st.session_state["ultimo_mapeo"])