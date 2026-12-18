from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable

import pandas as pd
import requests

# Diccionario canónico: nombre_final -> lista de variantes normalizadas
COLUMN_ALIASES: dict[str, set[str]] = {
    "fecha": {"fecha_hecho", "fecha", "fec_hecho", "fecha_reporte", "fecha_registro"},
    "cod_departamento": {"cod_depto", "cod_dpto", "codigo_departamento", "cod_departamento", "id_depto"},
    "departamento": {"departamento", "dpto", "depto", "nom_depto", "nombre_departamento"},
    "cod_municipio": {"cod_muni", "cod_mpio", "codigo_municipio", "cod_municipio", "id_muni"},
    "municipio": {"municipio", "mpio", "nom_mpio", "nombre_municipio"},
    "zona": {"zona", "area", "ubicacion_zona"},
    "sexo": {"sexo", "genero"},
    "cantidad": {"cantidad", "victimas", "casos", "total", "conteo", "numero_casos"},
    "arma_medio": {"id_arma_medio", "arma_medio", "arma", "medio"},
    "modalidad": {"modalidad_presunta", "modalidad", "conducta"},
    "caracterizacion": {"spoa_caracterizacion", "caracterizacion", "tipificacion"},
}

CONTEXT_COLS = [
    "categoria",
    "delito",
    "etiqueta_origen",
    "archivo_origen",
    "url_origen",
    "fecha",
    "anio",
    "mes",
    "departamento",
    "municipio",
    "cantidad",
]


def normalizar_texto(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", str(texto or ""))
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    texto = texto.lower().strip()
    texto = re.sub(r"[^a-z0-9]+", "_", texto)
    return texto.strip("_")


def construir_mapa_alias(aliases: dict[str, set[str]] = COLUMN_ALIASES) -> dict[str, str]:
    mapa: dict[str, str] = {}
    for canonico, variantes in aliases.items():
        mapa[normalizar_texto(canonico)] = canonico
        for v in variantes:
            mapa[normalizar_texto(v)] = canonico
    return mapa


def unificar_columnas(df: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, str]]:
    """Renombra columnas equivalentes al nombre canónico y fusiona duplicados si aparecen."""
    alias_map = construir_mapa_alias()
    renombrado_log: dict[str, str] = {}
    grupos: dict[str, list[str]] = {}

    for col in df.columns:
        norm = normalizar_texto(col) or "columna"
        if norm in {"delito", "categoria", "etiqueta_origen", "url_origen", "archivo_origen"}:
            canon = f"dato_{norm}"
        else:
            canon = alias_map.get(norm, norm)
        renombrado_log[str(col)] = canon
        grupos.setdefault(canon, []).append(col)

    out = pd.DataFrame(index=df.index)
    for canon, cols_origen in grupos.items():
        if len(cols_origen) == 1:
            out[canon] = df[cols_origen[0]]
        else:
            serie = df[cols_origen[0]]
            for extra in cols_origen[1:]:
                serie = serie.combine_first(df[extra])
            out[canon] = serie

    return out, renombrado_log


def parsear_fecha_colombia(serie: pd.Series) -> pd.Series:
    """Soporta seriales numéricos de Excel (ej. 46356) y fechas en texto."""
    como_num = pd.to_numeric(serie, errors="coerce")
    fechas = pd.Series(pd.NaT, index=serie.index, dtype="datetime64[ns]")

    mask_num = como_num.notna()
    if mask_num.any():
        fechas.loc[mask_num] = pd.to_datetime(
            como_num.loc[mask_num], unit="D", origin="1899-12-30", errors="coerce"
        )

    mask_resto = ~mask_num
    if mask_resto.any():
        fechas.loc[mask_resto] = pd.to_datetime(
            serie.loc[mask_resto], errors="coerce", dayfirst=True
        )
    return fechas


def _col_ref_to_idx(ref: str) -> int:
    letras = "".join(c for c in ref if c.isalpha())
    idx = 0
    for c in letras:
        idx = idx * 26 + (ord(c.upper()) - ord("A") + 1)
    return max(idx - 1, 0)


def leer_xlsx_streaming(xlsx_path: Path) -> pd.DataFrame:
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with zipfile.ZipFile(xlsx_path, "r") as zf:
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            with zf.open("xl/sharedStrings.xml") as f:
                for _, elem in ET.iterparse(f, events=("end",)):
                    if elem.tag == f"{ns}si":
                        shared_strings.append("".join(t.text or "" for t in elem.iter(f"{ns}t")))
                        elem.clear()

        filas: list[dict[int, object]] = []
        with zf.open("xl/worksheets/sheet1.xml") as f:
            for _, elem in ET.iterparse(f, events=("end",)):
                if elem.tag == f"{ns}row":
                    fila: dict[int, object] = {}
                    for c in elem.findall(f"{ns}c"):
                        col_idx = _col_ref_to_idx(c.attrib.get("r", "A1"))
                        t = c.attrib.get("t")
                        v_el = c.find(f"{ns}v")
                        is_el = c.find(f"{ns}is")
                        val = None
                        if t == "s" and v_el is not None and v_el.text is not None:
                            s_idx = int(v_el.text)
                            val = shared_strings[s_idx] if s_idx < len(shared_strings) else None
                        elif t == "inlineStr" and is_el is not None:
                            val = "".join(n.text or "" for n in is_el.iter(f"{ns}t"))
                        elif v_el is not None:
                            val = v_el.text
                        if val not in (None, ""):
                            fila[col_idx] = val
                    if fila:
                        filas.append(fila)
                    elem.clear()

    if not filas:
        return pd.DataFrame()

    max_col = max(max(r.keys()) for r in filas)
    df = pd.DataFrame([[r.get(i) for i in range(max_col + 1)] for r in filas]).dropna(how="all")

    header_idx = 0
    for i, row in enumerate(df.itertuples(index=False)):
        non_null = [x for x in row if pd.notna(x) and str(x).strip() != ""]
        if len(non_null) >= 3:
            header_idx = i
            break

    headers = [str(x).strip() if pd.notna(x) else f"col_{j}" for j, x in enumerate(df.iloc[header_idx])]
    df = df.iloc[header_idx + 1 :].copy()
    df.columns = headers
    return df.dropna(how="all").reset_index(drop=True)


def leer_excel_seguro(xlsx_path: Path) -> pd.DataFrame:
    try:
        df = pd.read_excel(xlsx_path, engine="openpyxl")
        if df.shape[0] > 1:
            return df
    except Exception:
        pass
    return leer_xlsx_streaming(xlsx_path)


def sha256_archivo(ruta: Path) -> str:
    h = hashlib.sha256()
    with ruta.open("rb") as f:
        for bloque in iter(lambda: f.read(1024 * 1024), b""):
            h.update(bloque)
    return h.hexdigest()


def descargar_desde_json(
    json_catalogo: Path,
    carpeta_raw: Path,
    log: Callable[[str], None] = print,
) -> list[dict]:
    if not json_catalogo.exists():
        return []
    carpeta_raw.mkdir(parents=True, exist_ok=True)
    items = json.loads(json_catalogo.read_text(encoding="utf-8"))
    reporte = []

    for item in items:
        url = (item.get("url") or "").strip()
        if not url:
            continue
        nombre = normalizar_texto(item.get("etiqueta_origen") or item.get("Delito") or "archivo").upper().replace("_", " ")
        destino = carpeta_raw / f"{nombre}.xlsx"
        hash_previo = sha256_archivo(destino) if destino.exists() else None

        try:
            resp = requests.get(url, timeout=60)
            resp.raise_for_status()
            tmp = destino.with_suffix(".part")
            tmp.write_bytes(resp.content)
            hash_nuevo = sha256_archivo(tmp)
            if hash_nuevo != hash_previo:
                tmp.replace(destino)
                estado = "actualizado"
            else:
                tmp.unlink(missing_ok=True)
                estado = "sin_cambios"
            reporte.append({"archivo": destino.name, "estado": estado, "sha256": hash_nuevo[:12]})
            log(f"[{estado}] {destino.name}")
        except Exception as exc:
            reporte.append({"archivo": destino.name, "estado": f"error: {exc}", "sha256": None})
            log(f"[error] {destino.name}: {exc}")
    return reporte


def cargar_catalogo(json_path: Path) -> dict[str, dict]:
    if not json_path.exists():
        return {}
    data = json.loads(json_path.read_text(encoding="utf-8"))
    catalogo: dict[str, dict] = {}
    for item in data:
        meta = {
            "delito": (item.get("Delito") or "").strip(),
            "categoria": (item.get("Categoria") or "").strip(),
            "etiqueta_origen": (item.get("etiqueta_origen") or "").strip(),
            "url": (item.get("url") or "").strip(),
        }
        for clave in {normalizar_texto(meta["etiqueta_origen"]), normalizar_texto(meta["delito"])}:
            if clave:
                catalogo[clave] = meta
    return catalogo


def buscar_meta_archivo(xlsx_path: Path, catalogo: dict[str, dict]) -> dict:
    clave = normalizar_texto(xlsx_path.stem)
    if clave in catalogo:
        return catalogo[clave]
    for k, meta in catalogo.items():
        if k and (k in clave or clave in k):
            return meta
    return {
        "delito": xlsx_path.stem.strip(),
        "categoria": "Sin clasificar",
        "etiqueta_origen": xlsx_path.stem.strip().upper(),
        "url": None,
    }


def consolidar_excels(
    carpeta_excels: Path,
    json_catalogo: Path,
    salida_parquet: Path,
    carpeta_raw: Path = Path("data/raw"),
    salida_csv: Path = Path("data/processed/delitos_consolidado.csv"),
    descargar_remoto: bool = False,
    log: Callable[[str], None] = print,
) -> dict:
    reporte_descarga = []
    if descargar_remoto:
        reporte_descarga = descargar_desde_json(json_catalogo, carpeta_raw, log=log)

    catalogo = cargar_catalogo(json_catalogo)
    candidatos = list(carpeta_excels.glob("*.xlsx"))
    if carpeta_raw.exists():
        candidatos.extend(carpeta_raw.glob("*.xlsx"))

    # Deduplicar por nombre normalizado priorizando data/raw si existe
    por_nombre: dict[str, Path] = {}
    for p in sorted(candidatos):
        if p.name.startswith("~$") or "consolidado" in p.stem.lower():
            continue
        key = normalizar_texto(p.stem)
        if key not in por_nombre or "raw" in p.parts:
            por_nombre[key] = p

    frames: list[pd.DataFrame] = []
    resumen_archivos: list[dict] = []
    mapeos_detectados: list[dict] = []

    for ruta in sorted(por_nombre.values()):
        meta = buscar_meta_archivo(ruta, catalogo)
        df_raw = leer_excel_seguro(ruta)
        if df_raw.empty:
            continue

        df, mapa_cols = unificar_columnas(df_raw)
        mapeos_detectados.append({"archivo": ruta.name, **mapa_cols})

        if "fecha" in df.columns:
            df["fecha"] = parsear_fecha_colombia(df["fecha"])
            df["anio"] = df["fecha"].dt.year
            df["mes"] = df["fecha"].dt.month
        else:
            df["fecha"] = pd.NaT
            df["anio"] = pd.NA
            df["mes"] = pd.NA

        if "cantidad" in df.columns:
            df["cantidad"] = pd.to_numeric(df["cantidad"], errors="coerce").fillna(0)
        else:
            df["cantidad"] = 0.0

        for texto_col in ("departamento", "municipio", "zona", "sexo"):
            if texto_col in df.columns:
                df[texto_col] = df[texto_col].astype(str).str.strip().replace({"nan": pd.NA, "None": pd.NA})

        df["categoria"] = meta["categoria"]
        df["delito"] = meta["delito"]
        df["etiqueta_origen"] = meta["etiqueta_origen"]
        df["archivo_origen"] = ruta.name
        df["url_origen"] = meta["url"]

        orden_cols = [c for c in CONTEXT_COLS if c in df.columns] + [
            c for c in df.columns if c not in CONTEXT_COLS
        ]
        df = df[orden_cols]
        frames.append(df)

        resumen_archivos.append({
            "archivo": ruta.name,
            "delito": meta["delito"],
            "filas": len(df),
            "columnas_unificadas": len(df.columns),
        })

    if not frames:
        raise RuntimeError("No se encontraron archivos .xlsx válidos para consolidar.")

    consolidado = pd.concat(frames, axis=0, ignore_index=True, sort=False)
    salida_parquet.parent.mkdir(parents=True, exist_ok=True)
    consolidado.to_parquet(salida_parquet, index=False)
    consolidado.to_csv(salida_csv, index=False, encoding="utf-8-sig")

    log(f"Consolidado listo: {len(consolidado):,} filas x {len(consolidado.columns)} columnas.")
    return {
        "df": consolidado,
        "archivos": resumen_archivos,
        "descargas": reporte_descarga,
        "mapeos": mapeos_detectados,
    }


if __name__ == "__main__":
    consolidar_excels()