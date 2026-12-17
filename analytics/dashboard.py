"""Fil Critique link quality, from the dbt marts: streamlit run dashboard.py

Reads only critique_status and source_quality_history, never app.db or the staging views.
The database is opened just long enough to load them, so `dbt build` can run while this is open.
"""
import os
from datetime import datetime
from pathlib import Path

import altair as alt
import duckdb
import pandas as pd
import streamlit as st

DATA = os.environ.get("ANALYTICS_DATA")  # set on the server, where a cron job refreshes the data
DB = Path(DATA or Path(__file__).parent) / "analytics.duckdb"
HOW_TO_REFRESH = "The server refreshes it every 6 hours." if DATA else "Refresh it with `python copy_db.py`, then `dbt build`."
STATUSES = ["linked", "no rule matched", "not placed by Wikidata"]
# one colour per status, in both themes (blue, orange, aqua: distinct for colour-blind readers)
COLOURS = {"light": ["#257de0", "#f47230", "#00b894"], "dark": ["#338ced", "#e76624", "#00a888"]}
BACKGROUND = {"light": "#ffffff", "dark": "#171614"}  # Streamlit's own, for the gaps between stacked bars
INK = {"light": "#191919", "dark": "#efefef"}


@st.cache_data
def load(path: str, modified: float) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The critiques and the history; `modified` makes Streamlit load them again after a dbt build."""
    with duckdb.connect(path, read_only=True) as con:
        return (con.execute("SELECT * FROM critique_status").df(),
                con.execute("SELECT * FROM source_quality_history").df())


def per_source(critiques: pd.DataFrame) -> pd.DataFrame:
    counts = critiques.groupby(["source_name", "status"]).size().unstack(fill_value=0)
    table = counts.reindex(columns=STATUSES, fill_value=0)
    table.insert(0, "critiques", table.sum(axis=1))
    table["link rate"] = 100 * table["linked"] / table["critiques"]
    by_source = critiques.groupby("source_name")["published_on"]
    table["no date"] = by_source.apply(lambda dates: dates.isna().sum())
    table["latest"] = by_source.max()
    return table.sort_values("link rate", ascending=False).reset_index()


def link_rate_chart(sources: pd.DataFrame, theme: str) -> alt.LayerChart:
    data = sources.assign(label=[f"{rate:.0f}% of {n:,}" for rate, n in zip(sources["link rate"], sources["critiques"])])
    base = alt.Chart(data).encode(
        y=alt.Y("source_name:N", sort=list(data["source_name"]), title=None, axis=alt.Axis(labelLimit=260)),
        x=alt.X("link rate:Q", title="Linked critiques (%)", scale=alt.Scale(domain=[0, 120]),
                axis=alt.Axis(values=[0, 25, 50, 75, 100])),
        tooltip=[alt.Tooltip("source_name:N", title="Source"), alt.Tooltip("link rate:Q", title="Link rate (%)", format=".1f"),
                 alt.Tooltip("linked:Q", title="Linked", format=","), alt.Tooltip("critiques:Q", title="Critiques", format=",")],
    )
    bars = base.mark_bar(size=18, cornerRadiusEnd=4, color=COLOURS[theme][0])
    labels = base.mark_text(align="left", dx=6, fontSize=13, color=INK[theme]).encode(text="label:N")
    return (bars + labels).properties(height=40 * len(data) + 50)


def status_chart(sources: pd.DataFrame, theme: str) -> alt.LayerChart:
    data = sources.melt("source_name", STATUSES, "status", "count")
    data["position"] = data["status"].map(STATUSES.index)
    order = list(sources.sort_values("critiques", ascending=False)["source_name"])
    y = alt.Y("source_name:N", sort=order, title=None, axis=alt.Axis(labelLimit=260))
    bars = alt.Chart(data).mark_bar(size=18, stroke=BACKGROUND[theme], strokeWidth=2).encode(
        y=y,
        x=alt.X("count:Q", title="Critiques"),
        color=alt.Color("status:N", scale=alt.Scale(domain=STATUSES, range=COLOURS[theme]),
                        legend=alt.Legend(title=None, orient="top", labelLimit=300)),
        order=alt.Order("position:Q"),
        tooltip=[alt.Tooltip("source_name:N", title="Source"), alt.Tooltip("status:N", title="Status"),
                 alt.Tooltip("count:Q", title="Critiques", format=",")],
    )
    totals = alt.Chart(sources).mark_text(align="left", dx=6, fontSize=13, color=INK[theme]).encode(
        y=y, x="critiques:Q", text=alt.Text("critiques:Q", format=","))
    return (bars + totals).properties(height=40 * len(sources) + 80)


def daily_totals(history: pd.DataFrame) -> pd.DataFrame:
    """One row per day observed, oldest first: unlinked critiques, as a count and as a share."""
    days = history.groupby("observed_on")[["critiques", "no_rule_matched", "not_placed"]].sum().reset_index()
    days["unlinked"] = days["no_rule_matched"] + days["not_placed"]
    days["share"] = 100 * days["unlinked"] / days["critiques"]
    return days.sort_values("observed_on")


def history_chart(days: pd.DataFrame, as_share: bool, theme: str) -> alt.LayerChart:
    data = days.rename(columns={"no_rule_matched": STATUSES[1], "not_placed": STATUSES[2]})
    reasons = data.melt(["observed_on", "critiques"], STATUSES[1:], "status", "count")
    reasons["value"] = 100 * reasons["count"] / reasons["critiques"] if as_share else reasons["count"]
    reasons["position"] = reasons["status"].map(STATUSES.index)
    total = "share" if as_share else "unlinked"
    x = alt.X("observed_on:T", title=None, axis=alt.Axis(format="%d %b %Y", labelOverlap=True, values=list(data["observed_on"])))
    y_title = "Unlinked critiques (%)" if as_share else "Unlinked critiques"
    areas = alt.Chart(reasons).mark_area(opacity=0.85, stroke=BACKGROUND[theme], strokeWidth=2).encode(
        x=x, y=alt.Y("value:Q", title=y_title, stack="zero"), order=alt.Order("position:Q"),
        color=alt.Color("status:N", scale=alt.Scale(domain=STATUSES[1:], range=COLOURS[theme][1:]),
                        legend=alt.Legend(title=None, orient="top", labelLimit=300)))
    line = alt.Chart(data).encode(x=x, y=alt.Y(f"{total}:Q", title=y_title))
    points = line.mark_point(size=70, filled=True, opacity=1, color=INK[theme]).encode(tooltip=[
        alt.Tooltip("observed_on:T", title="Observed", format="%d %B %Y"), alt.Tooltip("unlinked:Q", title="Unlinked", format=","),
        alt.Tooltip("share:Q", title="Unlinked (%)", format=".1f"), alt.Tooltip(f"{STATUSES[1]}:Q", format=","),
        alt.Tooltip(f"{STATUSES[2]}:Q", format=","), alt.Tooltip("critiques:Q", title="All critiques", format=",")])
    return (areas + line.mark_line(strokeWidth=2, color=INK[theme]) + points).properties(height=320)


st.set_page_config(page_title="Fil Critique quality", layout="wide")
st.title("Fil Critique link quality")

if not DB.exists():
    st.error(f"There is no data yet. {HOW_TO_REFRESH}")
    st.stop()
modified = DB.stat().st_mtime
try:
    critiques, history = load(str(DB), modified)
except duckdb.IOException:
    st.warning("Another program is using analytics.duckdb, probably `dbt build`. Reload the page when it has finished.")
    st.stop()
except duckdb.CatalogException:
    st.error(f"A table is missing. {HOW_TO_REFRESH}")
    st.stop()
st.caption(f"Data last built on {datetime.fromtimestamp(modified):%d %B %Y at %H:%M}. {HOW_TO_REFRESH}")

theme = "dark" if st.context.theme.type == "dark" else "light"

kind_filter, source_filter = st.columns([1, 3])
kinds = kind_filter.multiselect("Kind", sorted(critiques["kind"].unique()), placeholder="All kinds")
names = source_filter.multiselect("Sources", sorted(critiques["source_name"].unique()), placeholder="All sources")
shown = critiques
if kinds:
    shown = shown[shown["kind"].isin(kinds)]
if names:
    shown = shown[shown["source_name"].isin(names)]
if shown.empty:
    st.info("No critique matches these filters.")
    st.stop()

counts = shown["status"].value_counts().reindex(STATUSES, fill_value=0)
tiles = st.columns(4)
tiles[0].metric("Active critiques", f"{len(shown):,}")
tiles[1].metric("Linked", f"{100 * counts['linked'] / len(shown):.0f}%",
                help=f"{counts['linked']:,} critiques linked to a film or a director. This is coverage, not accuracy.")
tiles[2].metric("No rule matched", f"{counts['no rule matched']:,}", help="Fix these in sources.toml.")
tiles[3].metric("Not placed by Wikidata", f"{counts['not placed by Wikidata']:,}",
                help="A rule found a name, but Wikidata had no single match.")

st.subheader("Unlinked critiques over time")
days = daily_totals(history[history["source_name"].isin(shown["source_name"].unique())])
if len(days) < 2:
    st.info(f"The history needs at least two days; each refresh records its day. {HOW_TO_REFRESH}")
else:
    first, last = days.iloc[0], days.iloc[-1]
    st.caption(f"Since {first['observed_on']:%d %B %Y}: {last['unlinked'] - first['unlinked']:+,} unlinked critiques, "
               f"{last['critiques'] - first['critiques']:+,} critiques in all. "
               f"Unlinked share: {first['share']:.1f}% then, {last['share']:.1f}% now.")
    as_share = st.radio("Show", ["Share", "Count"], horizontal=True) == "Share"
    st.altair_chart(history_chart(days, as_share, theme), width="stretch")

sources = per_source(shown)
st.subheader("Link rate per source")
st.altair_chart(link_rate_chart(sources, theme), width="stretch")
st.subheader("Where critiques stand")
st.altair_chart(status_chart(sources, theme), width="stretch")

with st.expander("Table per source"):
    st.dataframe(sources, hide_index=True, width="stretch", column_config={
        "source_name": "Source", "critiques": "Critiques", "linked": "Linked", "no rule matched": "No rule matched",
        "not placed by Wikidata": "Not placed", "link rate": st.column_config.NumberColumn("Link rate", format="%.1f%%"),
        "no date": "No date", "latest": st.column_config.DateColumn("Latest")})

st.subheader("Critiques to fix")
status_filter, fix_source_filter, search_filter = st.columns([1, 2, 2])
reason = status_filter.selectbox("Reason", ["All unlinked", *STATUSES[1:]])
fix_names = fix_source_filter.multiselect("Sources to fix", sorted(shown["source_name"].unique()), key="fix_sources",
                                          placeholder="All sources shown above")
search = search_filter.text_input("Search titles", placeholder="Part of a title")
todo = shown[shown["status"] != "linked"] if reason == "All unlinked" else shown[shown["status"] == reason]
if fix_names:
    todo = todo[todo["source_name"].isin(fix_names)]
if search.strip():
    todo = todo[todo["title"].str.contains(search.strip(), case=False, regex=False)]
st.caption(f"{len(todo):,} critiques, newest first; those without a date are last.")
st.dataframe(
    todo.sort_values("published_on", ascending=False, na_position="last")[
        ["title", "source_name", "status", "published_on", "claim_count", "critique_url"]],
    hide_index=True, width="stretch", height=460, column_config={
        "title": st.column_config.TextColumn("Title", width="large"), "source_name": "Source", "status": "Reason",
        "published_on": st.column_config.DateColumn("Published"),
        "claim_count": st.column_config.NumberColumn("Claims", help="Names the rules found in the metadata"),
        "critique_url": st.column_config.LinkColumn("Link", display_text="Open")})
