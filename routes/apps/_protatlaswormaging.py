"""ProtAtlasWormAging data access (independent of the Datalake apps)."""
import os
import re
from pathlib import Path

import numpy as np
import pandas as pd

# data folder (mounted at runtime from the private volume); override with PROTATLAS_DIR
path_to_files = os.environ.get("PROTATLAS_DIR", "/flaski_private/ProtAtlasWormAging")
meta_table_path = os.path.join(path_to_files, "meta_table.csv")


def read_meta_table(cache):
    """Study overview table (one row per study); empty cells are shown blank."""
    stat = Path(meta_table_path).stat()

    @cache.memoize(60 * 60 * 2)  # 2 hours; the key includes the file's mtime/size so edits show up
    def _read(modified_ns, size_bytes):
        return pd.read_csv(meta_table_path, encoding="utf-8-sig").fillna("")

    return _read(stat.st_mtime_ns, stat.st_size).copy()


def study_names(meta):
    """Study_name values of the overview table, in file order."""
    return [str(x) for x in meta["Study_name"] if str(x).strip()]


studies_dir = os.path.join(path_to_files, "studies")
_STUDY_NAME = re.compile(r"[A-Za-z0-9_.-]+")
EMBARGO_MESSAGE = "Data will be available upon manuscript publication."


class ExpressionEmbargoed(PermissionError):
    """Expression data has not been released."""


def data_embargoed():
    """Release expression data only with an explicit PROTATLAS_EMBARGO=0 and deployed matrices."""
    if os.environ.get("PROTATLAS_EMBARGO", "").strip().lower() not in ("0", "false", "no", "off"):
        return True
    return next(Path(studies_dir).glob("*.X.npy"), None) is None if os.path.isdir(studies_dir) else True


def _study_file(study, suffix):
    """Path of a per-study metadata file; the study name is checked so it cannot point outside studies_dir."""
    study = str(study)
    if not _STUDY_NAME.fullmatch(study) or ".." in study:
        raise ValueError(f"invalid study name: {study!r}")
    return os.path.join(studies_dir, f"{study}{suffix}")


def read_study_obs(cache, study):
    """Sample metadata (sample_id, genotype, condition, ...) of ONE study from <study>.obs.csv, cached per study.
    The expression matrix (<study>.h5ad) is not opened. Raises FileNotFoundError if not deployed."""
    path = _study_file(study, ".obs.csv")
    stat = Path(path).stat()

    @cache.memoize(60 * 60 * 2)
    def _read(path, modified_ns, size_bytes):
        return pd.read_csv(path, dtype=str).fillna("")

    return _read(path, stat.st_mtime_ns, stat.st_size).copy()


def _sorted_unique(values):
    return sorted({str(v) for v in values if str(v).strip()}, key=str.casefold)


def _obs_of(cache, studies):
    """Metadata of the given studies (only their own small files are read); studies without files are skipped."""
    parts = []
    for study in studies:
        try:
            parts.append(read_study_obs(cache, study))
        except FileNotFoundError:
            continue
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["study", "genotype", "condition"])


def genotype_options(cache, meta, studies=None):
    """Genotypes of the selected studies (all studies of the overview table when none selected).
    A study without a metadata file falls back to the overview table's 'Genotypes' column."""
    studies = list(studies) if studies else study_names(meta)
    found = set()
    for study in studies:
        try:
            found.update(read_study_obs(cache, study)["genotype"])
        except FileNotFoundError:
            row = meta[meta["Study_name"] == study]
            found.update(g.strip() for v in row["Genotypes"] for g in str(v).split(","))
    return _sorted_unique(found)


def condition_options(cache, studies=None, genotypes=None, meta=None):
    """Conditions of the selected studies, narrowed to the selected genotypes when given."""
    if not studies:
        studies = study_names(meta) if meta is not None else []
    obs = _obs_of(cache, studies)
    if genotypes:
        obs = obs[obs["genotype"].isin(genotypes)]
    return _sorted_unique(obs["condition"])


def read_study_var(cache, study):
    """Genes measured in ONE study (gene_id, gene_symbol, protein_id) from <study>.var.csv, cached per study.
    The expression matrix is not opened. Raises FileNotFoundError if not deployed."""
    path = _study_file(study, ".var.csv")
    stat = Path(path).stat()

    @cache.memoize(60 * 60 * 2)
    def _read(path, modified_ns, size_bytes):
        return pd.read_csv(path, dtype=str).fillna("")

    return _read(path, stat.st_mtime_ns, stat.st_size).copy()


def gene_options(cache, studies=None, meta=None):
    """Genes measured in at least one of the selected studies (all studies of the overview table when none
    selected) as [(gene_id, gene_symbol), ...], sorted by gene id. Studies without a file are skipped."""
    if not studies:
        studies = study_names(meta) if meta is not None else []
    symbols = {}
    for study in studies:
        try:
            var = read_study_var(cache, study)
        except FileNotFoundError:
            continue
        for gene_id, symbol in zip(var["gene_id"], var["gene_symbol"]):
            if symbols.get(gene_id, "") == "":
                symbols[gene_id] = symbol
    return sorted(symbols.items())


def load_expression(cache, studies, genotypes=None, conditions=None, genes=None, only_shared=False):
    """Expression of the selected samples.

    For each selected study only the rows of the samples matching the genotype / condition filters (and only
    the selected genes) are read from <study>.X.npy through a memory map, so the full matrices are never loaded.
    Studies are combined with an outer join on genes (genes not measured in a study are NaN).

    Returns (expr, obs, symbols): expr = samples x genes float32 DataFrame (index sample_id, columns WBGene id),
    obs = sample metadata indexed like expr, symbols = {gene_id: gene_symbol}.
    """
    if data_embargoed():
        raise ExpressionEmbargoed(EMBARGO_MESSAGE)
    if not studies:
        raise ValueError("Select at least one study.")
    want_genes = list(dict.fromkeys(genes)) if genes else None
    exprs, obss, symbols = [], [], {}
    for study in studies:
        obs = read_study_obs(cache, study)
        var = read_study_var(cache, study)
        keep = np.ones(len(obs), dtype=bool)
        if genotypes:
            keep &= obs["genotype"].isin(genotypes).values
        if conditions:
            keep &= obs["condition"].isin(conditions).values
        rows = np.flatnonzero(keep)
        if rows.size == 0:
            continue
        gene_ids = var["gene_id"].tolist()
        if want_genes is not None:
            position = {g: i for i, g in enumerate(gene_ids)}
            cols = np.array([position[g] for g in want_genes if g in position], dtype=int)
        else:
            cols = np.arange(len(gene_ids))
        if cols.size == 0:
            continue
        X = np.load(_study_file(study, ".X.npy"), mmap_mode="r")
        if X.shape != (len(obs), len(var)):
            raise ValueError(f"{study}: matrix {X.shape} does not match its metadata ({len(obs)} x {len(var)}).")
        sub = np.asarray(X[rows][:, cols], dtype=np.float32)
        exprs.append(pd.DataFrame(sub, index=obs["sample_id"].values[rows], columns=[gene_ids[c] for c in cols]))
        obss.append(obs.iloc[rows])
        for gid, sym in zip(var["gene_id"], var["gene_symbol"]):
            if symbols.get(gid, "") == "":
                symbols[gid] = sym
    if not exprs:
        raise ValueError("No samples match the selected studies / genotypes / conditions / genes.")
    expr = pd.concat(exprs, axis=0, join="outer", sort=True)
    if only_shared:
        # shared protein set: drop every protein with NA or 0 in any selected sample
        expr = expr.loc[:, (expr.notna() & (expr != 0)).all(axis=0)]
        if expr.shape[1] == 0:
            raise ValueError("No protein has a value (not NA / 0) in every selected sample; untick the shared-proteins option or select fewer studies.")
    obs = pd.concat(obss, axis=0, ignore_index=True)
    obs.index = obs["sample_id"].values
    return expr, obs, symbols


def run_pca(expr, n_components=10, min_presence=0.7, groups=None, only_shared=False):
    """PCA of samples x genes expression (log2 intensities).

    Genes detected in at least `min_presence` of the samples are used; remaining missing values are replaced by
    the gene's mean. With `only_shared` only genes with a value (not NA, not 0) in EVERY selected sample are used.
    Returns {"scores": DataFrame (PC1..), "variance": explained variance ratios, "n_genes": used}.
    """
    from sklearn.decomposition import PCA
    presence = expr.notna().mean(axis=0)
    keep = (presence >= min_presence) & (presence > 0)
    if only_shared:
        # complete cases: a gene with NA or 0 in ANY selected sample is dropped (no filling-in needed afterwards)
        keep &= (expr.notna() & (expr != 0)).all(axis=0)
    used = expr.loc[:, keep]
    if expr.shape[0] < 3:
        raise ValueError(f"PCA needs at least 3 samples; {expr.shape[0]} selected.")
    if used.shape[1] < 2:
        need = f"detected in >= {min_presence:.0%} of the selected samples" if min_presence > 0 else "with data in the selected samples"
        need += " and non-zero in every selected sample" if only_shared else ""
        raise ValueError(f"PCA needs at least 2 genes {need}; {used.shape[1]} found.")
    filled = used.fillna(used.mean(axis=0))
    k = int(min(n_components, filled.shape[0] - 1, filled.shape[1]))
    pca = PCA(n_components=k, random_state=0)
    scores = pca.fit_transform(filled.to_numpy(dtype=np.float64))
    return {"scores": pd.DataFrame(scores, index=expr.index, columns=[f"PC{i + 1}" for i in range(k)]),
            "variance": pca.explained_variance_ratio_, "n_genes": int(used.shape[1])}


def read_overview_pca(cache, batch_corrected=False):
    """Precomputed overview of the whole atlas: (scores, info DataFrame). Default: t-SNE + PCA of the raw data
    (utils/build_protatlas_overview_pca.py); batch_corrected=True: PCA after ComBat (utils/build_protatlas_batch_pca.py).
    Raises FileNotFoundError if the file has not been deployed."""
    stem = "overview_pca_batch" if batch_corrected else "overview_pca"
    scores_path = os.path.join(path_to_files, f"{stem}.csv")
    var_path = os.path.join(path_to_files, f"{stem}.variance.csv")
    stat = Path(scores_path).stat()

    @cache.memoize(60 * 60 * 2)
    def _read(path, modified_ns, size_bytes):
        scores = pd.read_csv(path, dtype={"sample_id": str, "study": str, "genotype": str, "condition": str}).fillna("")
        return scores, pd.read_csv(var_path)

    scores, info = _read(scores_path, stat.st_mtime_ns, stat.st_size)
    return scores.copy(), info.copy()
