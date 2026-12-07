"""
ppAge proteomic clocks (version 2026-12_ppAge_bioRxiv): PCR, AE, Transformer and BayesAge 2.0.

Self-contained inference (no AnnData / swppy / pytorch-lightning required).
Mirrors ``run_ppage.py --mode infer`` of SWP__single-worm-proteomics.

Clock versions are listed in ``VERSIONS`` (label shown in the app -> folder). Each folder under
``$PROTCLOCK_DIR`` (default /flaski_private/protclock/) holds a ``ppage_bundle.pt``,
built from the training artifacts with utils/export_protclock_bundle.py. It holds plain tensors only, so it
loads on any torch / numpy / scikit-learn version (scikit-learn is not needed at all).
"""
import base64
import io
import json
import os
import re
import threading
from typing import List, Optional

import numpy as np
import pandas as pd
import torch
import torch.nn as nn

path_dir = os.environ.get("PROTCLOCK_DIR", "/flaski_private/protclock")

# clock versions: label shown in the app -> folder under path_dir. Add new releases here.
VERSIONS = {"v1.0-bioRxiv": "2026-12_ppAge_bioRxiv"}
DEFAULT_VERSION = "v1.0-bioRxiv"

BUNDLE_FILE = "ppage_bundle.pt"
MODELS = ["PCR", "AE", "TF", "BA2"]
# key of each clock inside ppage_bundle.pt (the PCR clock is stored under its original name "PCA")
BUNDLE_KEYS = {"PCR": "PCA", "AE": "AE", "TF": "TF", "BA2": "BA2"}
# output column per clock (PCR = principal-component regression clock)
AGE_COLUMNS = {"PCR": "ppAge_PCR", "AE": "ppAge_AE", "TF": "ppAge_TF", "BA2": "ppAge_BA2"}
# clocks used when none are requested explicitly
DEFAULT_MODELS = ["PCR", "BA2"]
# label shown in the app for each clock
MODEL_LABELS = {"PCR": "ppAge-PCR", "BA2": "BayesAge2.0", "AE": "ppAge-AE", "TF": "ppAge-TF"}
# minimum fraction of a model's gene list that must be present in the input
MIN_GENE_OVERLAP = 0.2


# ── AE ────────────────────────────────────────────────────────────────────────

class AE(nn.Module):
    def __init__(self, input_len):
        super().__init__()
        self.encoder = nn.Sequential(
            nn.Dropout(0.1),
            nn.Linear(input_len, 512), nn.GELU(),
            nn.Dropout(0.1),
            nn.Linear(512, 256), nn.GELU(),
            nn.Linear(256, 128), nn.GELU(),
            nn.Linear(128, 64),
        )
        self.decoder = nn.Sequential(
            nn.Linear(64, 128), nn.GELU(),
            nn.Linear(128, 256), nn.GELU(),
            nn.Linear(256, input_len), nn.Sigmoid(),
        )

    def encode(self, x):
        return self.encoder(x)


# ── Transformer ───────────────────────────────────────────────────────────────

class TransformerEncoderModel(nn.Module):
    def __init__(self, num_genes, d_model=256, nhead=4, num_layers=4,
                 dim_feedforward=2048, max_seq_len=1024, pad_token_id=-1, dropout=0.1):
        super().__init__()
        self.pad_token_id = pad_token_id
        self._pad_internal = num_genes if pad_token_id < 0 else pad_token_id
        vocab_size = num_genes + (1 if pad_token_id < 0 else 0)
        self.gene_embedding = nn.Embedding(vocab_size, d_model)
        self.expr_proj = nn.Linear(1, d_model)
        self.pos_embedding = nn.Embedding(max_seq_len, d_model)
        layer = nn.TransformerEncoderLayer(
            d_model=d_model, nhead=nhead, dim_feedforward=dim_feedforward,
            dropout=dropout, activation="relu", batch_first=True, norm_first=True)
        self.transformer = nn.TransformerEncoder(layer, num_layers=num_layers)
        self.dropout = nn.Dropout(dropout)
        self.norm = nn.LayerNorm(d_model)
        self.pred_head = nn.Linear(d_model, 1)

    def pooled(self, gene_idx, expr_vals, attention_mask):
        B, L = gene_idx.shape
        gi = gene_idx.clone()
        gi[gi < 0] = self._pad_internal
        x = self.gene_embedding(gi) + self.expr_proj(expr_vals.unsqueeze(-1))
        pos = torch.arange(L, device=x.device).unsqueeze(0).expand(B, L)
        x = self.norm(self.dropout(x + self.pos_embedding(pos)))
        out = self.transformer(x, src_key_padding_mask=~attention_mask)
        valid = attention_mask.unsqueeze(-1).float()
        return (out * valid).sum(1) / valid.sum(1).clamp(min=1.0)


def _tokenize(vec, top_k, normalize, pad_token_id=-1):
    """Top-k (gene_index, value) tokens of one sample; identical to training ExpressionTokenizer."""
    v = np.nan_to_num(vec.astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    if normalize == "log1p_scale":
        v = np.log1p(v)
        n = np.linalg.norm(v)
        v = v / n if n > 0 else v
    elif normalize == "zscore":
        mu, sd = v.mean(), v.std()
        v = (v - mu) / sd if sd > 0 else (v - mu)
    k = min(top_k, v.shape[0])
    if k < v.shape[0]:
        top_unsorted = np.argpartition(-v, k - 1)[:k]
        top_idx = top_unsorted[np.argsort(-v[top_unsorted])]
    else:
        top_idx = np.argsort(-v)
    gi = np.full(top_k, pad_token_id, dtype=np.int64)
    ev = np.zeros(top_k, dtype=np.float32)
    gi[:k] = top_idx
    ev[:k] = v[top_idx]
    return gi, ev


# ── loading (cached per process) ──────────────────────────────────────────────

_LOCK = threading.Lock()
_LOADED = {}


def _check_version(version):
    if version not in VERSIONS:
        raise ValueError(f"Unknown ppAge clock version '{version}'. Available: {', '.join(VERSIONS)}")
    return version


def _bundle(version=DEFAULT_VERSION):
    key = (_check_version(version), "_bundle")
    if key not in _LOADED:
        _LOADED[key] = torch.load(os.path.join(path_dir, VERSIONS[version], BUNDLE_FILE),
                                  map_location="cpu", weights_only=True)
    return _LOADED[key]


def _load(name, version=DEFAULT_VERSION):
    with _LOCK:
        if (version, name) in _LOADED:
            return _LOADED[(version, name)]
        b = _bundle(version)[BUNDLE_KEYS[name]]
        m = {"gene_names": list(b["gene_names"])}
        if "regressor" in b:
            m["coef"] = b["regressor"]["coef"].numpy()
            m["intercept"] = float(b["regressor"]["intercept"])
        if name == "PCR":
            m["mean"] = b["mean"].numpy()
            m["components"] = b["components"].numpy()
        elif name == "BA2":
            m = {"gene_names": list(b["gene_names"]), "age_range": b["age_range"].numpy(),
                 "expected": b["expected"].numpy(), "spearman_r": b["spearman_r"].numpy(),
                 "n_genes": int(b["n_genes"])}
            m["top"] = np.argsort(-np.abs(m["spearman_r"]), kind="stable")[:m["n_genes"]]
        elif name == "AE":
            n_genes = len(m["gene_names"])
            enc = AE(n_genes).encoder
            enc.load_state_dict({k[len("encoder."):]: v for k, v in b["state"].items()})
            m["model"] = enc.eval()
        else:
            a = b["arch"]
            model = TransformerEncoderModel(
                num_genes=len(m["gene_names"]), d_model=a["d_model"], nhead=a["nhead"],
                num_layers=a["num_layers"], dim_feedforward=a["dim_feedforward"],
                max_seq_len=b["top_k"], dropout=a["dropout"])
            model.load_state_dict(b["state"])
            m["model"] = model.eval()
            m["top_k"], m["normalize"] = b["top_k"], b["normalize"]
        _LOADED[(version, name)] = m
        return m


# ── preprocessing / embedding ─────────────────────────────────────────────────

def _cpm_max(X):
    """NaN->0, CPM (x1e4), divide by per-sample max -> [0, 1] (as in training)."""
    X = np.nan_to_num(X, nan=0.0)
    s = X.sum(axis=1, keepdims=True)
    s[s == 0] = 1.0
    X = X / s * 1e4
    m = X.max(axis=1, keepdims=True)
    m[m == 0] = 1.0
    return np.nan_to_num(X / m, nan=0.0)


_WBGENE = re.compile(r"WBGene\d{8}")
# columns that carry annotation rather than expression values
_META_COLS = {"Protein IDs", "Protein_IDs", "WormBase", "Gene name", "Gene names", "Protein names"}


def _wbgene_or_na(x):
    """First semicolon-separated token if it is a valid WBGene ID, else 'NA' (as in swppy load_lfq)."""
    first = str(x).split(";")[0].strip() if isinstance(x, str) else str(x)
    return first if _WBGENE.fullmatch(first) else "NA"


def _symbol_to_wbgene(series, version=DEFAULT_VERSION):
    """Map gene symbols / sequence names (first of 'a;b') to WBGene via the WS298 map in the bundle."""
    mapping = _bundle(version).get("symbol_map", {})
    out = []
    for x in series.fillna("").astype(str):
        g = x.split(";")[0].strip()
        out.append(mapping.get(g.replace("CELE_", ""), mapping.get(g, "NA")))
    return pd.Series(out, index=series.index)


def resolve_gene_ids(df, gene_id_column, version=DEFAULT_VERSION):
    """WBGene ID per row. Order: selected column -> any column holding WBGene IDs ('WormBase')
    -> selected column read as gene symbols -> 'Gene name(s)' column read as symbols."""
    if gene_id_column not in df.columns:
        raise ValueError(f"Gene ID column '{gene_id_column}' not found in the input.")
    attempts = [lambda: df[gene_id_column].map(_wbgene_or_na)]
    alt = detect_gene_id_column(df)
    if alt is not None:
        attempts.append(lambda: df[alt].map(_wbgene_or_na))
    attempts.append(lambda: _symbol_to_wbgene(df[gene_id_column], version))
    for c in ("Gene name", "Gene names"):
        if c in df.columns:
            attempts.append(lambda c=c: _symbol_to_wbgene(df[c], version))
    best = None
    for f in attempts:
        ids = f()
        n = int((ids != "NA").sum())
        if best is None or n > best[0]:
            best = (n, ids)
        if n >= 0.2 * len(df):   # good enough: stop at the first usable resolution
            return ids
    if best[0] == 0:
        raise ValueError(
            "No WormBase gene IDs (WBGene########) could be found. Select the column holding WormBase "
            "IDs, or provide a 'Gene name' column with gene symbols.")
    return best[1]


def _prepare_matrix(target_df, gene_id_column, version=DEFAULT_VERSION):
    """Return a samples x genes float32 DataFrame indexed by WBGene ID (training-loader conventions).

    Annotation columns are dropped, negatives clipped to 0, duplicate genes keep the first row.
    Values are expected as log2 intensities (as in training); raw-scale intensities are detected
    (max > 100) and log2-transformed.
    """
    df = target_df.copy()
    ids = resolve_gene_ids(df, gene_id_column, version)
    df = df.drop(columns=[c for c in df.columns if c in _META_COLS or c == gene_id_column], errors="ignore")
    df.index = ids.values
    df = df[df.index != "NA"]
    df = df[~df.index.duplicated(keep="first")]
    empty_columns = df.isna().all()
    df = df.apply(pd.to_numeric, errors="coerce")
    # Keep empty samples so the result can flag them. Ignore text-only annotation columns.
    df = df.loc[:, df.notna().any() | empty_columns].replace([np.inf, -np.inf], np.nan)
    if df.shape[1] == 0:
        raise ValueError("No numeric sample columns found in the input.")
    if df.max().max() > 100:
        df = np.log2(df.where(df > 0))  # raw intensities -> log2; zeros/negatives -> missing
    df = df.clip(lower=0)
    return df.T.astype(np.float32)  # samples x genes


def detect_gene_id_column(df):
    """Column whose values look most like WormBase gene IDs (WBGene########), or None."""
    best, best_n = None, 0
    for c in df.columns:
        n = int((df[c].map(_wbgene_or_na) != "NA").sum())
        if n > best_n:
            best, best_n = c, n
    return best


def read_table(source, filename=None):
    """Read a csv / tsv / xls(x) table from a path, raw bytes, file-like object or a Dash
    upload string ('data:...;base64,<payload>'). ``filename`` decides the format for non-path input."""
    if isinstance(source, (str, os.PathLike)) and not str(source).startswith("data:"):
        filename = filename or str(source)
        with open(source, "rb") as f:
            raw = f.read()
    elif isinstance(source, str):
        raw = base64.b64decode(source.split(",", 1)[1])
    elif isinstance(source, (bytes, bytearray)):
        raw = bytes(source)
    else:
        raw = source.read()
    if not filename:
        raise ValueError("filename is required to detect the file format.")
    ext = filename.lower().rsplit(".", 1)[-1]
    if ext in ("csv", "tsv", "txt"):
        return pd.read_csv(io.BytesIO(raw), sep="\t" if ext in ("tsv", "txt") else ",", encoding="utf-8-sig")
    if ext in ("xls", "xlsx"):
        return pd.read_excel(io.BytesIO(raw))
    raise ValueError("Only csv, tsv, xls and xlsx files can be parsed.")


def _gene_matrix(samples_by_gene, gene_names):
    """Re-order columns to the training gene order; genes absent from the input -> 0."""
    return samples_by_gene.reindex(columns=gene_names, fill_value=0.0).to_numpy(dtype=np.float32)


def _bayesage2_predict(m, samples_by_gene):
    """BayesAge 2.0 (Costa et al. 2023 adaptation): Poisson log-likelihood over the age grid, using the
    top-|Spearman r| genes of the stored LOWESS reference. Mirrors swppy BayesAge2Clock._predict_one_sample."""
    genes = m["gene_names"]
    top = m["top"]
    expected = m["expected"][top]
    expected = np.where((expected <= 0) | np.isnan(expected), 1e-6, expected)       # (G, A)
    # total counts per sample over ALL input genes (training normalises by the whole proteome)
    totals = np.nansum(samples_by_gene.to_numpy(dtype=np.float64), axis=1)
    obs_all = samples_by_gene.reindex(columns=[genes[i] for i in top]).to_numpy(dtype=np.float64)
    obs_all = np.nan_to_num(obs_all, nan=0.0)
    floor = np.log(1e-3)
    preds = []
    for obs, tot in zip(obs_all, totals):
        lam = expected * tot
        lgam = torch.lgamma(torch.from_numpy(np.floor(obs) + 1.0)).numpy()[:, None]  # int(k) as in training
        logp = np.maximum(obs[:, None] * np.log(lam) - lam - lgam, floor)
        preds.append(m["age_range"][np.argmax(logp.sum(axis=0))])
    return np.asarray(preds, dtype=np.float64)


def _embed_and_predict(name, samples_by_gene, version=DEFAULT_VERSION):
    m = _load(name, version)
    if name == "BA2":
        return _bayesage2_predict(m, samples_by_gene)
    X = _gene_matrix(samples_by_gene, m["gene_names"])
    with torch.no_grad():
        if name == "PCR":
            emb = (_cpm_max(X).astype(np.float64) - m["mean"]) @ m["components"].T
        elif name == "AE":
            emb = m["model"](torch.from_numpy(_cpm_max(X))).numpy()
        else:
            X = np.nan_to_num(X, nan=0.0)
            parts = []
            for i in range(0, X.shape[0], 32):
                toks = [_tokenize(v, m["top_k"], m["normalize"]) for v in X[i:i + 32]]
                gi = torch.from_numpy(np.stack([t[0] for t in toks])).long()
                ev = torch.from_numpy(np.stack([t[1] for t in toks])).float()
                parts.append(m["model"].pooled(gi, ev, gi != -1).numpy())
            emb = np.vstack(parts)
    return np.asarray(emb, dtype=np.float64) @ m["coef"] + m["intercept"]


def gene_coverage(samples_by_gene, version=DEFAULT_VERSION, models=None):
    """Fraction of each model's feature genes present in the input."""
    out = {}
    present = set(samples_by_gene.columns)
    for name in (models or MODELS):
        genes = _load(name, version)["gene_names"]
        out[name] = sum(g in present for g in genes) / len(genes)
    return out


def inference(target_df, gene_id_column, cache=None, models: Optional[List[str]] = None, version=DEFAULT_VERSION):
    """
    Predict pseudoage with the PCR, AE, Transformer and BayesAge clocks.

    target_df : DataFrame, one row per gene, one column per sample plus ``gene_id_column``
                (WormBase gene IDs, e.g. WBGene00000001).
    Returns a DataFrame with columns
        sampleID, condition, then one ppAge_* column per selected clock (ppAge_PCR, ppAge_AE, ppAge_TF, ppAge_BA2). Per-model gene coverage is in ``.attrs['coverage']``.
    """
    if models is not None and len(models) == 0:
        raise ValueError("Select at least one clock model (PCR, BayesAge, AE or TF).")
    models = list(models) if models is not None else list(DEFAULT_MODELS)
    bad = [m for m in models if m not in MODELS]
    if bad:
        raise ValueError(f"Unknown clock model(s) {bad}. Available: {MODELS}")
    models = [m for m in MODELS if m in models]  # fixed column order
    _check_version(version)
    samples_by_gene = _prepare_matrix(target_df, gene_id_column, version)

    coverage = gene_coverage(samples_by_gene, version, models)
    low = {k: v for k, v in coverage.items() if v < MIN_GENE_OVERLAP}
    if low:
        raise ValueError(
            "Too few input genes match the clock features "
            + ", ".join(f"{k}: {v:.0%}" for k, v in coverage.items())
            + f" (need >= {MIN_GENE_OVERLAP:.0%}). Check that the selected column holds WormBase gene IDs (WBGene...)."
        )

    sample_ids = list(samples_by_gene.index.astype(str))
    result_df = pd.DataFrame({"sampleID": sample_ids})
    result_df["condition"] = ["_".join(x.split("_")[:-1]) if "_" in x else x for x in sample_ids]
    unscorable = [[] for _ in sample_ids]
    for name in models:
        model = _load(name, version)
        genes = model["gene_names"]
        if name == "BA2":
            genes = [genes[i] for i in model["top"]]
        measured = samples_by_gene.columns.intersection(genes)
        usable = samples_by_gene[measured].gt(0).any(axis=1).to_numpy()
        result_df[AGE_COLUMNS[name]] = np.nan
        if usable.any():
            result_df.loc[usable, AGE_COLUMNS[name]] = _embed_and_predict(name, samples_by_gene.loc[usable], version)
        for i in np.flatnonzero(~usable):
            unscorable[i].append(MODEL_LABELS[name])
    if any(unscorable):
        result_df["unscorable_clocks"] = [", ".join(names) for names in unscorable]
    result_df.attrs["coverage"] = coverage
    result_df.attrs["version"] = version
    return result_df


def example_input(n_per_group=3, seed=0, version=DEFAULT_VERSION):
    """Synthetic example table (WormbaseID + 2 groups x n samples) over the AE/TF gene list."""
    rng = np.random.default_rng(seed)
    genes = _load("AE", version)["gene_names"]
    base = rng.lognormal(mean=3.0, sigma=1.5, size=len(genes))
    out = {"WormBaseID": genes}
    for grp in ("Group1", "Group2"):
        for i in range(1, n_per_group + 1):
            out[f"{grp}_{i}"] = np.round(base * rng.lognormal(0, 0.2, size=len(genes)), 3)
    return pd.DataFrame(out)


def inference_from_file(source, gene_id_column=None, filename=None, models: Optional[List[str]] = None,
                        version=DEFAULT_VERSION):
    """File-level entry point (e.g. for a web upload): parse csv/xlsx, find the gene ID column
    (auto-detected when not given), and run :func:`inference`."""
    df = read_table(source, filename)
    gene_id_column = gene_id_column or detect_gene_id_column(df) or df.columns[0]
    return inference(df, gene_id_column, models=models, version=version)


def run_info_line(version, filename, columns, when=None, user=None):
    """One-line run description for the first row of the downloaded results."""
    from datetime import datetime
    when = when or datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    clocks = [MODEL_LABELS[k] for k in MODELS if AGE_COLUMNS[k] in columns]
    line = f"ppAge {version} | run: {when} | input file: {filename or 'NA'} | clocks: {', '.join(clocks)}"
    return f"{line} | user: {user}" if user else line


def write_results_xlsx(buf, df, info_line, sheet_name="data"):
    """Excel results: row 1 = run info, row 2 = column headers, data below
    (read back with pandas.read_excel(..., skiprows=1))."""
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name=sheet_name, index=False, startrow=1)
        ws = writer.sheets[sheet_name]
        ws["A1"] = info_line
        ws["A1"].font = ws["A1"].font.copy(bold=True)
