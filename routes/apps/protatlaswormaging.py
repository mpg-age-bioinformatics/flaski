from myapp import app, PAGE_PREFIX
from flask_login import current_user
from flask_caching import Cache
import dash
from dash import dcc, html
from dash.dependencies import Input, Output, State
from dash.exceptions import PreventUpdate
from myapp.routes._utils import META_TAGS, navbar_A, protect_dashviews, make_navbar_logged
import dash_bootstrap_components as dbc
from myapp.routes.apps._utils import make_table, make_options
import io
import json
import os
import uuid
from datetime import datetime
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from myapp import db
from myapp.models import UserLogging
from ._protatlaswormaging import read_meta_table, study_names, genotype_options, condition_options, gene_options, load_expression, run_pca, read_overview_pca, data_embargoed, ExpressionEmbargoed, EMBARGO_MESSAGE

FONT_AWESOME = "https://use.fontawesome.com/releases/v5.7.2/css/all.css"

dashapp = dash.Dash("protatlaswormaging", url_base_pathname=f'{PAGE_PREFIX}/protatlaswormaging/', meta_tags=META_TAGS, server=app, external_stylesheets=[dbc.themes.BOOTSTRAP, FONT_AWESOME], title="Proteome Atlas of Worm Aging", assets_folder=app.config["APP_ASSETS"])

protect_dashviews(dashapp)

if app.config["CACHE_TYPE"] == "RedisCache":
    cache = Cache(dashapp.server, config={
        'CACHE_TYPE': 'RedisCache',
        'CACHE_REDIS_URL': 'redis://:%s@%s' % (os.environ.get('REDIS_PASSWORD'), app.config['REDIS_ADDRESS'])
    })
elif app.config["CACHE_TYPE"] == "RedisSentinelCache":
    cache = Cache(dashapp.server, config={
        'CACHE_TYPE': 'RedisSentinelCache',
        'CACHE_REDIS_SENTINELS': [
            [os.environ.get('CACHE_REDIS_SENTINELS_address'), os.environ.get('CACHE_REDIS_SENTINELS_port')]
        ],
        'CACHE_REDIS_SENTINEL_MASTER': os.environ.get('CACHE_REDIS_SENTINEL_MASTER')
    })

dashapp.layout = html.Div(
    [
        dcc.Store(data=str(uuid.uuid4()), id='session-id'),
        dcc.Location(id='url', refresh=False),
        html.Div(id="protected-content"),
    ]
)


# fixed widths (px) for long text columns of the overview table; their text wraps onto several lines
WRAP_COLUMNS = {"Note": 300, "Genotypes": 220, "Related work": 160, "Reference (doi)": 240}


def wrap_long_columns(table):
    """Wrap text in the overview table and cap the width of long columns instead of letting them grow."""
    table.style_cell = {"whiteSpace": "normal", "height": "auto", "textAlign": "left", "wordBreak": "break-word"}
    table.style_cell_conditional = [
        {"if": {"column_id": c}, "width": f"{w}px", "maxWidth": f"{w}px"}
        for c, w in WRAP_COLUMNS.items() if c in [col["id"] for col in table.columns]
    ]
    return table


APP_TITLE = "Proteome Atlas of Worm Aging"


def make_studies_table(meta=None):
    """Study overview table (meta_table.csv); double-clicking a Study_name cell adds it to the Studies filter."""
    return wrap_long_columns(make_table(meta if meta is not None else read_meta_table(cache), "meta_table"))


def make_overview_figure(scores, x="TSNE1", y="TSNE2"):
    """t-SNE of every sample of the atlas (precomputed); one trace per study. The last trace is an empty overlay the
    hover script fills with the hovered study so that it is drawn on top of the overlapping clusters."""
    fig = go.Figure()
    studies = list(dict.fromkeys(scores["study"]))
    palette = px.colors.qualitative.Alphabet + px.colors.qualitative.Dark24
    for i, study in enumerate(studies):
        d = scores[scores["study"] == study]
        fig.add_trace(go.Scattergl(
            x=d[x], y=d[y], mode="markers", name=study, legendgroup=study,
            marker=dict(size=6, color=palette[i % len(palette)], opacity=0.85),
            hovertemplate="<b>" + study + "</b><extra></extra>"))      # study only: no sample ids / labels
    fig.add_trace(go.Scattergl(x=[], y=[], mode="markers", showlegend=False, hoverinfo="skip", name="_highlight",
                               marker=dict(size=9, opacity=1, line=dict(width=1, color="#222222"))))
    # no axis lines / ticks / titles (t-SNE axes carry no scale) and fixed margins so the plot area cannot drift
    fig.update_layout(template="simple_white", autosize=True, height=700, margin=dict(l=10, r=10, t=10, b=10),
                      legend=dict(itemsizing="constant", font=dict(size=10)), hovermode="closest")
    fig.update_xaxes(visible=False, showgrid=False, zeroline=False, automargin=False)
    fig.update_yaxes(visible=False, showgrid=False, zeroline=False, automargin=False)
    return fig


def make_overview_tab():
    try:
        scores, info = read_overview_pca(cache)
    except Exception as e:
        return dbc.Alert(f"The t-SNE overview of the atlas is not available: {e}", color="warning", style={"margin": "10px"})
    return html.Div([
        dcc.Graph(id="overview-graph", figure=make_overview_figure(scores), config={"responsive": True}, style={"width": "100%", "height": "700px"}),
        #html.Small(f"t-SNE of all {len(scores)} samples of {scores['study'].nunique()} studies (computed on the first 30 PCs "
        #           f"of {int(info['n_genes'].iloc[0])} genes detected in at least {info['min_presence'].iloc[0]:.0%} of the "
        #           "samples; precomputed, not batch-corrected). Hover over a point to highlight its study; click a legend "
        #           "entry to hide / show a study.", style={"color": "#6c757d"}),
    ])


def make_batch_overview_tab():
    try:
        scores, info = read_overview_pca(cache, batch_corrected=True)
    except Exception as e:
        return dbc.Alert(f"The batch-corrected PCA of the atlas is not available: {e}", color="warning", style={"margin": "10px"})
    return html.Div([
        dcc.Graph(id="overview-batch-graph",
                  figure=make_overview_figure(scores, "PC1", "PC2"),
                  config={"responsive": True}, style={"width": "100%", "height": "700px"}),
        html.Small(f"PCA (PC1 vs PC2) of all {len(scores)} samples after batch correction ({info['method'].iloc[0]}) on the "
                   f"{int(info['n_genes'].iloc[0])} proteins quantified in every study; precomputed. ComBat equalises "
                   "each protein's mean across studies, so a study that covers only one age or condition loses that "
                   "difference too. Hover over a point to highlight its study.", style={"color": "#6c757d"}),
    ])


def make_landing(meta=None):
    """First page: Dataset Overview (t-SNE), Aligned Overview and Metadata. Under embargo the aligned (batch-corrected)
    PCA is left out: only the t-SNE overview and the metadata table are shown."""
    if data_embargoed():
        return dcc.Tabs(id="base-tabs", children=[dcc.Tab([make_overview_tab()], label="Dataset Overview", id="tab-overview"),
                                                  dcc.Tab([make_studies_table(meta)], label="Metadata", id="tab-metadata")],
                        mobile_breakpoint=0, style={"height": "50px", "width": "100%"})
    return make_base_tabs()


def make_base_tabs():
    """Landing page: PCA overview of the whole atlas and the study metadata table."""
    return dcc.Tabs(id="base-tabs", children=[dcc.Tab([make_overview_tab()], label="Dataset Overview", id="tab-overview"),
                     dcc.Tab([make_batch_overview_tab()], label="Aligned Overview", id="tab-overview-batch"),
                     dcc.Tab([make_studies_table()], label="Metadata", id="tab-metadata")],
                    mobile_breakpoint=0, style={"height": "50px", "width": "100%"})


def make_loading(children, i):
    return dcc.Loading(id=f"menu-load-{i}", type="default", children=children)


@dashapp.callback(
    Output('protected-content', 'children'),
    Input('session-id', 'data'))
def make_layout(session_id):
    eventlog = UserLogging(email=current_user.email, action="visit protatlaswormaging")
    db.session.add(eventlog)
    db.session.commit()

    # first page: overview of the studies in the atlas
    try:
        meta = read_meta_table(cache)
        table = make_landing(meta)
        studies = make_options(study_names(meta))
        genotypes = make_options(genotype_options(cache, meta))
    except Exception as e:
        table = dbc.Alert(f"Study overview table (meta_table.csv) could not be loaded: {e}", color="warning")
        studies, genotypes = [], []

    filters = dbc.Card(
        [
            html.H5("Filters", style={"margin-top": 10}),
            html.Label('Studies'),
            make_loading(dcc.Dropdown(id='opt-studies', options=studies, multi=True), 1),
            html.Small("Tip: double-click a Study_name cell in the table to add it here.", style={"color": "#6c757d"}),
            html.Div(dcc.Checklist(id='opt-shared', options=[{"label": " Use only the shared protein set", "value": "shared"}],
                                   value=[], inputStyle={"margin-right": "4px"}),
                     title="Drop every protein that has NA or 0 in any selected sample", style={"margin-top": 8}),
            html.Label('Genotypes', style={"margin-top": 10}),
            make_loading(dcc.Dropdown(id='opt-genotypes', options=genotypes, multi=True), 2),
            html.Label('Conditions', style={"margin-top": 10}),
            make_loading(dcc.Dropdown(id='opt-conditions', multi=True, placeholder="all conditions"), 3),
            html.Label('WormbaseID', style={"margin-top": 10}),
            make_loading(dcc.Dropdown(id='opt-geneids', multi=True, placeholder="WormBase ID or gene symbol"), 4),
        ],
        body=True
    )
    submit = dbc.Row(
        [
            dbc.Col(dbc.Button('Submit', id='submit-button-state', color="secondary", n_clicks=0,
                               style={"width": "100%"}), width=8, style={"padding-right": "2px"}),
            dbc.Col(dbc.Button('Clear', id='clear-button', color="light", n_clicks=0,
                               style={"width": "100%", "border": "1px solid #ced4da"}), width=4, style={"padding-left": "2px"}),
        ],
        className="g-0", style={"margin-top": "2px", "margin-bottom": "2px"})

    return html.Div(
        [
            make_navbar_logged(APP_TITLE, current_user),
            dcc.Store(id='dblclick-study'),
            dcc.Store(id='dblclick-init'),
            dcc.Store(id='resize-dummy'),
            dcc.Store(id='submitted'),
            dcc.Store(id='pca-store'),
            dcc.Download(id='download-pca'),
            dcc.Download(id='download-expr'),
            dbc.Row(
                [
                    dbc.Col([filters, submit], xs=12, sm=12, md=6, lg=4, xl=3, align="top",
                            style={"padding": "0px", "margin-bottom": "50px"}),
                    dbc.Col(dcc.Loading(id="loading-output", type="default",
                                        children=html.Div(table, id="my-output", style={"padding": "0px 10px"})),
                            xs=12, sm=12, md=6, lg=8, xl=9,
                            style={"margin-bottom": "50px"}),
                ],
                align="start", justify="left", className="g-0", style={"width": "100%"}
            ),
            navbar_A,
        ],
        style={"height": "100vh", "verticalAlign": "center"}
    )


# Plotly sizes a graph while its tab is hidden / being swapped and keeps the small size: after every tab change
# ask all graphs to re-fit their container (window resize) once the new tab is in the DOM.
_RESIZE_JS = """
function(value) {
    [50, 300, 800].forEach(function(ms) {
        setTimeout(function() {
            document.querySelectorAll('.js-plotly-plot').forEach(function(gd) {
                if (window.Plotly && gd.offsetWidth > 0) { window.Plotly.relayout(gd, {autosize: true}); window.Plotly.Plots.resize(gd); }
            });
            window.dispatchEvent(new Event('resize'));
        }, ms);
    });
    return window.dash_clientside.no_update;
}
"""
for _tabs_id in ("base-tabs", "result-tabs"):
    dashapp.clientside_callback(_RESIZE_JS, Output('resize-dummy', 'data', allow_duplicate=True),
                                Input(_tabs_id, 'value'), prevent_initial_call=True)


# Hover over a point of the overview t-SNE: highlight that study, dim the others (restored on unhover).
_HOVER_JS = """
    function(figure) {
        var gd = document.querySelector('#GRAPHID .js-plotly-plot');
        if (!gd || gd._studyHover || !window.Plotly) { return window.dash_clientside.no_update; }
        gd._studyHover = true;
        var n = function() { return gd.data.length; };            // last trace = highlight overlay
        var all = function(v) { var a = []; for (var i = 0; i < n() - 1; i++) { a.push(v); } return a; };
        var idx = function() { var a = []; for (var i = 0; i < n() - 1; i++) { a.push(i); } return a; };
        gd.on('plotly_hover', function(ev) {
            var k = ev.points[0].curveNumber;
            if (k >= n() - 1) { return; }
            var src = gd.data[k], op = all(0.18);
            op[k] = 0.18;                                          // the study itself is redrawn on top below
            window.Plotly.restyle(gd, {'marker.opacity': op}, idx());
            window.Plotly.restyle(gd, {x: [src.x], y: [src.y], 'marker.color': [src.marker.color]}, [n() - 1]);
        });
        gd.on('plotly_unhover', function() {
            window.Plotly.restyle(gd, {'marker.opacity': all(0.85)}, idx());
            window.Plotly.restyle(gd, {x: [[]], y: [[]]}, [n() - 1]);
        });
        return window.dash_clientside.no_update;
    }
"""
for _graph_id in ("overview-graph", "overview-batch-graph"):
    dashapp.clientside_callback(_HOVER_JS.replace("GRAPHID", _graph_id),
                                Output(_graph_id, 'className'), Input(_graph_id, 'figure'))


# DataTable has no double-click event: listen for it in the browser and publish the clicked Study_name.
dashapp.clientside_callback(
    """
    function(data) {
        if (!window._protAtlasDblClick) {
            window._protAtlasDblClick = true;
            document.addEventListener('dblclick', function(e) {
                var td = e.target && e.target.closest ? e.target.closest('td') : null;
                if (!td || td.getAttribute('data-dash-column') !== 'Study_name') { return; }
                var name = (td.textContent || '').trim();
                if (name) {
                    window.dash_clientside.set_props('dblclick-study', {data: {study: name, ts: Date.now()}});
                }
            });
        }
        return window.dash_clientside.no_update;
    }
    """,
    Output('dblclick-init', 'data'),
    Input('meta_table', 'data'),
)


@dashapp.callback(
    Output('opt-studies', 'value'),
    Input('dblclick-study', 'data'),
    State('opt-studies', 'value'),
    prevent_initial_call=True,
)
def add_study_from_table(clicked, selected):
    """Double-clicking a Study_name cell adds that study to the Studies selection."""
    if not clicked or not clicked.get("study"):
        raise PreventUpdate
    selected = list(selected or [])
    if clicked["study"] in selected:
        raise PreventUpdate
    return selected + [clicked["study"]]


@dashapp.callback(
    Output('opt-genotypes', 'options'),
    Output('opt-genotypes', 'value'),
    Input('opt-studies', 'value'),
    State('opt-genotypes', 'value'),
    prevent_initial_call=True,
)
def update_genotypes(studies, selected):
    """Offer only the genotypes present in the selected studies; drop selections that no longer apply."""
    options = genotype_options(cache, read_meta_table(cache), studies)
    keep = [g for g in (selected or []) if g in options]
    return make_options(options), keep


@dashapp.callback(
    Output('opt-conditions', 'options'),
    Output('opt-conditions', 'value'),
    Input('opt-studies', 'value'),
    Input('opt-genotypes', 'value'),
    State('opt-conditions', 'value'),
    prevent_initial_call=True,
)
def update_conditions(studies, genotypes, selected):
    """Offer only the conditions present in the selected studies (and genotypes)."""
    options = condition_options(cache, studies, genotypes, read_meta_table(cache))
    keep = [c for c in (selected or []) if c in options]
    return make_options(options), keep


def make_gene_options(genes):
    """Dropdown options: value = WormBase id, label = 'WBGene... (symbol)' so both can be searched."""
    return [{"label": f"{gid} ({sym})" if sym else gid, "value": gid} for gid, sym in genes]


@dashapp.callback(
    Output('opt-geneids', 'options'),
    Output('opt-geneids', 'value'),
    Input('opt-studies', 'value'),
    State('opt-geneids', 'value'),
)
def update_genes(studies, selected):
    """Offer the genes measured in the selected studies; drop selections that no longer apply."""
    genes = gene_options(cache, studies, read_meta_table(cache))
    available = {g for g, _ in genes}
    keep = [g for g in (selected or []) if g in available]
    return make_gene_options(genes), keep


MAX_TABLE_CELLS = 60000   # cap on cells shown in the Expression tab (the download always has everything)
BTN_STYLE = {"margin-top": 4, "background-color": "#5474d8", "color": "white"}
COLOR_BY = ["study", "genotype", "condition", "note"]


def make_pca_figure(scores, variance, color="study"):
    """PC1 vs PC2 scatter, one point per sample."""
    df = scores.copy()
    df["sample_id"] = df.index
    for c in COLOR_BY:
        if c in df.columns:
            df[c] = df[c].astype(str)
    fig = px.scatter(
        df, x="PC1", y="PC2", color=color if color in df.columns else None, hover_name="sample_id",
        hover_data=[c for c in ("study", "genotype", "condition") if c in df.columns],
        labels={"PC1": f"PC1 ({variance[0]:.1%})", "PC2": f"PC2 ({variance[1]:.1%})", color: color.capitalize()},
        template="simple_white", height=650,
    )
    fig.update_traces(marker=dict(size=8))
    return fig


def pca_store_frame(store):
    return pd.DataFrame(store["scores"]["data"], index=store["scores"]["index"], columns=store["scores"]["columns"])


def build_pca_store(expr, obs, selection):
    """Run the PCA and package everything the PCA tab and its download need (JSON-serialisable)."""
    min_presence = 0.0 if selection.get("genes") else 0.7      # explicitly chosen genes are all used
    only_shared = bool(selection.get("only_shared"))
    # with the shared set the matrix is already complete (filtered at load); no detection threshold needed
    pca = run_pca(expr, min_presence=0.0 if only_shared else min_presence)
    scores = pca["scores"].join(obs.drop(columns=["sample_id"]))
    return {"scores": json.loads(scores.to_json(orient="split")), "variance": [float(v) for v in pca["variance"]],
            "n_genes": pca["n_genes"], "n_samples": int(expr.shape[0]), "n_studies": len(set(obs["study"])),
            "min_presence": min_presence, "only_shared": bool(only_shared), "selection": selection,
            "run": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")}


def pca_caption(store):
    rule = ("genes with a value (not NA/0) in every selected sample" if store["only_shared"] else
            "only the selected genes; missing values replaced by the gene mean" if store["selection"].get("genes") else
            f"genes detected in at least {store['min_presence']:.0%} of the samples; remaining missing values "
            "replaced by the gene mean")
    return f"{store['n_samples']} samples from {store['n_studies']} studies; PCA on {store['n_genes']} genes ({rule})."


def make_pca_tab(store):
    scores = pca_store_frame(store)
    return html.Div([
        dbc.Row([
            dbc.Col([html.Label("Color by"),
                     dcc.Dropdown(id="pca-color", options=make_options([c for c in COLOR_BY if c in scores.columns]),
                                  value="study", clearable=False)], xs=12, md=4),
            dbc.Col(html.Button("Download PCA results", id="btn-pca-download", n_clicks=0, style=BTN_STYLE),
                    xs=12, md=5, style={"display": "flex", "alignItems": "flex-end"}),
        ], style={"margin": "10px 0"}),
        dcc.Graph(id="pca-graph", figure=make_pca_figure(scores, store["variance"]), config={"responsive": True}, style={"width": "100%"}),
        html.Small(pca_caption(store), id="pca-caption", style={"color": "#6c757d"}),
    ])


MAX_BAR_GENES = 10   # up to this many selected genes get a bar plot; more -> PCA on the selected genes only


def make_gene_bar_figure(expr, obs, symbols):
    """One panel per gene: mean expression per study/condition group (bars), +/- SD, individual samples as dots."""
    groups = (obs["study"].astype(str) + " | " + obs["condition"].astype(str)).values
    order = list(dict.fromkeys(groups))            # study, then condition, in file order
    genes = list(expr.columns)
    fig = make_subplots(rows=len(genes), cols=1, shared_xaxes=True, vertical_spacing=0.08 if len(genes) > 1 else 0,
                        subplot_titles=[f"{g} ({symbols[g]})" if symbols.get(g) else g for g in genes])
    for i, gene in enumerate(genes, start=1):
        values = expr[gene].astype(float)
        stats = values.groupby(groups).agg(["mean", "std"]).reindex(order)
        fig.add_trace(go.Bar(x=order, y=stats["mean"], error_y=dict(type="data", array=stats["std"].fillna(0)),
                             marker_color="#5474d8", opacity=0.75, name="mean ± SD", showlegend=(i == 1)), row=i, col=1)
        fig.add_trace(go.Scatter(x=groups, y=values, mode="markers", text=expr.index,
                                 marker=dict(color="#222222", size=5), name="samples", showlegend=(i == 1),
                                 hovertemplate="%{text}<br>%{y:.2f}<extra></extra>"), row=i, col=1)
        fig.update_yaxes(title_text="log2 intensity", row=i, col=1)
    fig.update_xaxes(categoryorder="array", categoryarray=order, tickangle=-45)
    fig.update_layout(template="simple_white", height=max(450, 300 * len(genes)), bargap=0.3,
                      legend=dict(orientation="h", y=1.04))
    return fig


def make_gene_bar_tab(expr, obs, symbols):
    return html.Div([dcc.Graph(figure=make_gene_bar_figure(expr, obs, symbols), config={"responsive": True}, style={"width": "100%"}),
                     html.Small(f"Mean ± SD per study | condition group; dots are single samples. "
                                f"Shown for up to {MAX_BAR_GENES} selected genes.", style={"color": "#6c757d"})])


def make_expression_tab(expr, symbols):
    """Selected expression matrix, genes as rows. Only the first rows are shown for big selections."""
    n_genes, n_samples = expr.shape[1], expr.shape[0]
    n_show = min(n_genes, max(20, MAX_TABLE_CELLS // max(n_samples, 1)))
    show = expr.iloc[:, :n_show].T.round(3)
    show.insert(0, "gene_symbol", [symbols.get(g, "") for g in show.index])
    show.insert(0, "gene_id", show.index)
    show = show.astype(object).where(show.notna(), None)
    note = f"{n_genes} genes x {n_samples} samples" + (f" (showing the first {n_show} genes; the download has all)" if n_show < n_genes else "")
    return html.Div([
        html.Div([html.Small(note, style={"color": "#6c757d"}),
                  html.Button("Download expression matrix", id="btn-expr-download", n_clicks=0,
                              style={**BTN_STYLE, "margin-left": 10})], style={"margin": "10px 0"}),
        make_table(show.reset_index(drop=True), "expression_table"),
    ])


@dashapp.callback(
    Output('my-output', 'children'),
    Output('submitted', 'data'),
    Output('pca-store', 'data'),
    Input('submit-button-state', 'n_clicks'),
    State('opt-studies', 'value'),
    State('opt-genotypes', 'value'),
    State('opt-conditions', 'value'),
    State('opt-geneids', 'value'),
    State('opt-shared', 'value'),
    prevent_initial_call=True,
)
def submit(n_clicks, studies, genotypes, conditions, genes, shared=None):
    """Load the selected studies' expression, filter by genotype / condition (/ genes), then show PCA and the matrix."""
    if not n_clicks:
        raise PreventUpdate
    try:
        expr, obs, symbols = load_expression(cache, studies, genotypes, conditions, genes, only_shared=bool(shared))
    except ExpressionEmbargoed:
        db.session.add(UserLogging(email=current_user.email, action="submit protatlaswormaging (embargoed)"))
        db.session.commit()
        return dbc.Alert(EMBARGO_MESSAGE, color="info", style={"margin": "10px"}), None, None
    except FileNotFoundError:
        return dbc.Alert(EMBARGO_MESSAGE, color="info", style={"margin": "10px"}), None, None
    except ValueError as e:
        return dbc.Alert(str(e), color="warning"), None, None

    eventlog = UserLogging(email=current_user.email, action="submit protatlaswormaging")
    db.session.add(eventlog)
    db.session.commit()

    selection = {"studies": studies, "genotypes": genotypes, "conditions": conditions, "genes": genes,
                 "only_shared": bool(shared)}
    store = None
    expression_tab = dcc.Tab([make_expression_tab(expr, symbols)], label="Expression", id="tab-expression")
    if genes and len(genes) <= MAX_BAR_GENES:
        # few genes selected: bar plot per group instead of PCA
        tab_list = [dcc.Tab([make_gene_bar_tab(expr, obs, symbols)], label="Bar plot", id="tab-bar"),
                    expression_tab]
    else:
        # no genes: PCA on the detected genes; more than MAX_BAR_GENES genes: PCA on only the selected genes
        try:
            store = build_pca_store(expr, obs, selection)
            pca_content = make_pca_tab(store)
        except ValueError as e:
            pca_content = dbc.Alert(str(e), color="warning", style={"margin": "10px"})
        tab_list = [dcc.Tab([pca_content], label="PCA", id="tab-pca"), expression_tab]

    tabs = dcc.Tabs(
        tab_list, id="result-tabs", mobile_breakpoint=0,
        style={"height": "50px", "margin-top": "0px", "margin-bottom": "0px", "width": "100%"})
    return tabs, selection, store


@dashapp.callback(
    Output('opt-studies', 'value', allow_duplicate=True),
    Output('opt-genotypes', 'value', allow_duplicate=True),
    Output('opt-conditions', 'value', allow_duplicate=True),
    Output('opt-geneids', 'value', allow_duplicate=True),
    Output('opt-shared', 'value'),
    Output('my-output', 'children', allow_duplicate=True),
    Output('submitted', 'data', allow_duplicate=True),
    Output('pca-store', 'data', allow_duplicate=True),
    Input('clear-button', 'n_clicks'),
    prevent_initial_call=True,
)
def clear_filters(n_clicks):
    """Reset all filters and go back to the landing tabs (Dataset Overview, Aligned Overview, Metadata)."""
    if not n_clicks:
        raise PreventUpdate
    return None, None, None, None, [], make_landing(), None, None


@dashapp.callback(
    Output('pca-graph', 'figure'),
    Input('pca-color', 'value'),
    State('pca-store', 'data'),
    prevent_initial_call=True,
)
def recolor_pca(color, store):
    if not store:
        raise PreventUpdate
    return make_pca_figure(pca_store_frame(store), store["variance"], color)


@dashapp.callback(
    Output('download-pca', 'data'),
    Input('btn-pca-download', 'n_clicks'),
    State('pca-store', 'data'),
    prevent_initial_call=True,
)
def download_pca(n_clicks, store):
    """PCA results as xlsx: sample scores with metadata, explained variance and the selection used."""
    if not n_clicks or not store:
        raise PreventUpdate
    scores = pca_store_frame(store)
    scores.index.name = "sample_id"
    variance = pd.DataFrame({"PC": [f"PC{i + 1}" for i in range(len(store["variance"]))],
                             "explained_variance_ratio": store["variance"]})
    sel = store["selection"]
    info = pd.DataFrame({"Field": ["Run", "Studies", "Genotypes", "Conditions", "Genes (selected)", "Samples",
                                   "Genes used for PCA", "Gene filter", "Missing values", "Shared protein set only"],
                         "Value": [store["run"], ", ".join(sel["studies"] or []), ", ".join(sel["genotypes"] or []) or "all",
                                   ", ".join(sel["conditions"] or []) or "all", ", ".join(sel["genes"] or []) or "all",
                                   store["n_samples"], store["n_genes"],
                                   f"detected in >= {store['min_presence']:.0%} of samples",
                                   "none (shared protein set)" if store["only_shared"] else "replaced by the gene mean",
                                   "yes (no NA/0 in any selected sample)" if store["only_shared"] else "no"]})

    def write(buf):
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            scores.to_excel(writer, sheet_name="PCA")
            variance.to_excel(writer, sheet_name="ExplainedVariance", index=False)
            info.to_excel(writer, sheet_name="Info", index=False)

    eventlog = UserLogging(email=current_user.email, action="download PCA protatlaswormaging")
    db.session.add(eventlog)
    db.session.commit()
    return dcc.send_bytes(write, "ProtAtlasWormAging_PCA.xlsx")


@dashapp.callback(
    Output('download-expr', 'data'),
    Input('btn-expr-download', 'n_clicks'),
    State('submitted', 'data'),
    prevent_initial_call=True,
)
def download_expression(n_clicks, selection):
    """Selected expression matrix (genes as rows, samples as columns) as csv."""
    if not n_clicks or not selection:
        raise PreventUpdate
    try:
        expr, obs, symbols = load_expression(cache, selection["studies"], selection["genotypes"],
                                             selection["conditions"], selection["genes"], only_shared=selection.get("only_shared", False))
    except ExpressionEmbargoed:
        raise PreventUpdate
    out = expr.T
    out.insert(0, "gene_symbol", [symbols.get(g, "") for g in out.index])
    out.index.name = "gene_id"
    eventlog = UserLogging(email=current_user.email, action="download expression protatlaswormaging")
    db.session.add(eventlog)
    db.session.commit()
    return dcc.send_data_frame(out.to_csv, "ProtAtlasWormAging_expression.csv")


@dashapp.callback(
    Output('meta_table', 'style_data_conditional'),
    Input('opt-studies', 'value'),
)
def highlight_selected_studies(studies):
    """Highlight the rows of the selected studies in the overview table."""
    base = make_table(read_meta_table(cache), "meta_table").style_data_conditional
    marks = [{'if': {'filter_query': '{Study_name} = "%s"' % str(s).replace('"', '\\"')},
              'backgroundColor': '#cfe0ff'} for s in (studies or [])]
    return base + marks
