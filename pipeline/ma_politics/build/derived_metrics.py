"""Derived analytics: district partisan lean and WAR (wins above
replacement, adapted from Split Ticket — see docs/PLAN.md §4 for the full
methodology writeup and citations).

Pipeline:
1. Take a statewide top-of-ticket race's *town-level* results (from
   fetch.pd43, e.g. Governor) and apportion each town's votes to districts
   using build.crosswalks' town<->district area-overlap shares. This is the
   same area-weighted-not-population-weighted simplification crosswalks.py
   documents — a town's votes are split across districts in proportion to
   how much of the town's *area* falls in each, not real precinct-level
   returns.
2. From apportioned district-level votes, compute each district's lean:
   the Democratic two-party vote share on that baseline race.
3. Match each state-legislative race (from fetch.pd43) to its district via
   name — PD43+'s district_raw strings ("Berkshire, Hampden, Franklin &
   Hampshire District") and the boundary files' district_name strings
   ("Berkshire-Hampden-Franklin-Hampshire District") use different
   separators for the same names; normalized comparison closes the gap.
   Logged, not silently dropped, for anything that doesn't resolve cleanly.
4. WAR = actual two-party vote share − expected share (district lean, or
   1 − lean for the opposing party). Only defined for Democratic/Republican
   candidates — a minor-party candidate has no meaningful "expected share"
   against a two-party baseline, so WAR is left null for them rather than
   computed against a baseline that doesn't apply.

**Known limitation, found while verifying against real 2022 House data**:
an *uncontested* major-party candidate mechanically gets
actual_two_party_share = 1.0 (no opponent to divide the vote against),
which inflates WAR for anyone running unopposed regardless of their real
strength as a candidate — the top of the real 2022 WAR ranking is
Republicans who won uncontested in Democratic-leaning districts, which is
a real signal (holding a seat the environment says you shouldn't) but gets
conflated here with "ran a strong campaign," which it may or may not
reflect. Split Ticket's own WAR reportedly handles uncontested races with
distinct logic rather than a raw two-party share; this project's baseline
doesn't yet. Treat uncontested-race WAR values as directionally meaningful
but not comparable on the same scale as contested ones until this is
addressed — a real fix, not just a caveat, is a good next iteration.
"""

from __future__ import annotations

import logging
import re
from difflib import get_close_matches
from pathlib import Path

import click
import pandas as pd

from ma_politics.util.names import normalize_district_name, normalize_town_name

logger = logging.getLogger(__name__)

MAJOR_PARTIES = {"Democratic", "Republican"}


def match_district_names(raw_names: list[str], boundary_names: list[str]) -> dict[str, str | None]:
    """raw_name (PD43+ district_raw) -> boundary_name, or None if unresolved.
    Exact match after normalization first; a close-match fallback (logged as
    such) catches anything with minor wording drift; unresolved names are
    logged with their nearest candidates so they can be fixed by hand."""
    norm_to_boundary = {normalize_district_name(b): b for b in boundary_names}
    result: dict[str, str | None] = {}
    for raw in raw_names:
        norm = normalize_district_name(raw)
        if norm in norm_to_boundary:
            result[raw] = norm_to_boundary[norm]
            continue
        # Ordinal normalization above should make exact matching handle
        # virtually everything; fuzzy matching is a fallback for genuine
        # spelling/punctuation drift only. Guarded by requiring the leading
        # ordinal number (if either name has one) to match exactly — a close
        # match with a *different* leading number is exactly the "4th" vs
        # "Third" failure mode found live, not the drift this is meant to
        # catch, so it's rejected rather than silently accepted.
        raw_num = re.match(r"^(\d+)\b", norm)
        for candidate in get_close_matches(norm, list(norm_to_boundary), n=3, cutoff=0.85):
            cand_num = re.match(r"^(\d+)\b", candidate)
            if (raw_num is None) != (cand_num is None):
                continue
            if raw_num and cand_num and raw_num.group(1) != cand_num.group(1):
                continue
            result[raw] = norm_to_boundary[candidate]
            logger.info("Fuzzy-matched district name %r -> %r", raw, result[raw])
            break
        if raw in result:
            continue
        result[raw] = None
        nearest = get_close_matches(norm, list(norm_to_boundary), n=3, cutoff=0.5)
        logger.warning("No district match for %r (nearest: %r)", raw, nearest)
    return result


def apportion_town_votes_to_districts(
    town_results: pd.DataFrame,
    overlap: pd.DataFrame,
    candidate_cols: list[str],
) -> pd.DataFrame:
    """town_results: one row per town for a single statewide race (from
    fetch.pd43's town_results table). overlap: town<->district rows for one
    chamber/vintage (from build.crosswalks), with a `pct_of_town` column.
    Returns one row per district_id with apportioned (float) vote totals."""
    overlap = overlap.copy()
    town_results = town_results.copy()
    overlap["_town_norm"] = overlap["town"].map(normalize_town_name)
    town_results["_town_norm"] = town_results["town"].map(normalize_town_name)

    merged = overlap.merge(town_results, on="_town_norm", how="inner", suffixes=("", "_pd43"))
    if len(merged) < len(overlap) * 0.99:
        logger.warning(
            "Only %d/%d overlap rows matched a town in town_results — check "
            "for town-name mismatches between the boundary and PD43+ sources.",
            len(merged),
            len(overlap),
        )
    for col in candidate_cols:
        merged[col] = merged[col] * merged["pct_of_town"]
    return merged.groupby(["district_id", "district_name"])[candidate_cols].sum().reset_index()


_TICKET_SPLIT_RE = re.compile(r"\s+and\s+|/\s*")


def _normalize_ticket_name(name: str) -> tuple[str, ...]:
    """PD43+'s own display name for a joint ticket (Governor/Lt. Governor,
    President/VP) joins running mates with " and " on the results/detail
    page, but the CSV download's column header for that same ticket isn't
    consistent about it — found live backfilling two decades of statewide
    baseline races: some years' CSVs use "X/ Y", others "X and Y", and it
    varies year to year, not just office to office (e.g. 2002's governor
    race is "/"-joined, 2018's is "and"-joined). A single-name candidate
    (no running mate in the display name) is unaffected either way. Splitting
    both sides on either separator before comparing avoids depending on
    which one a given year's CSV happened to use."""
    return tuple(p.strip() for p in _TICKET_SPLIT_RE.split(name))


def resolve_candidate_column(name: str, columns: list[str]) -> str:
    """Maps a candidate name from the results table to its actual column in
    the wide town-results CSV, tolerating the "/" vs "and" ticket-separator
    inconsistency above. Exact match first (the common case, and the only
    case for single-name candidates) before falling back to normalized
    comparison. Raises rather than returning None: an unresolved column
    would otherwise reach apportion_town_votes_to_districts as a KeyError
    deep inside a groupby, a much less useful failure than one that names
    the actual candidate and the columns it was compared against.

    `columns` MUST already be narrowed to this specific election — never
    pass every column of fetch.pd43's accumulated town-results table. That
    table is one wide, sparse frame across every year's elections (a new
    candidate just adds a new column, all-null/zero for elections they
    weren't in), so a repeat candidate whose ticket was formatted
    differently across two different years' CSVs (found live: Baker/Polito
    ran together in both 2014, as "Baker/ Polito", and 2018, as "Baker and
    Polito") has BOTH spellings present as columns somewhere in the full
    table. Against the unfiltered column list, the exact-match fast path
    above would happily match a same-named column left over from a
    *different* year — one that's all-zero for the actual election being
    processed — and silently return zero votes instead of erroring. Found
    the hard way: a first version of this fix passed the full column list
    and produced a bogus 100% "Safe D" result for every single 2014 House
    district, from Baker's real ~51% statewide showing as literally 0
    votes — caught by noticing that "every district identical" doesn't
    happen in real election data, not by any error or warning."""
    if name in columns:
        return name
    target = _normalize_ticket_name(name)
    for col in columns:
        if _normalize_ticket_name(col) == target:
            return col
    raise ValueError(f"No CSV column found matching candidate {name!r} among {columns!r}")


def compute_lean(
    apportioned: pd.DataFrame, dem_col: str, rep_col: str, out_col: str = "lean_dem_share"
) -> pd.DataFrame:
    out = apportioned[["district_id", "district_name"]].copy()
    two_party = apportioned[dem_col] + apportioned[rep_col]
    out[out_col] = apportioned[dem_col] / two_party
    out["baseline_two_party_votes"] = two_party
    return out


# (lower bound, label) pairs by two-party margin, standard Cook PVI-style
# bucketing — checked high to low against abs(lean_dem_share - 0.5) * 2.
_COMPETITIVENESS_BANDS = [
    (0.20, "Safe"),
    (0.10, "Likely"),
    (0.05, "Lean"),
    (0.0, "Tossup"),
]


def compute_competitiveness(lean: pd.DataFrame, lean_col: str = "lean_dem_share") -> pd.DataFrame:
    out = lean.copy()
    margin = (out[lean_col] - 0.5).abs() * 2
    out["party_favored"] = out[lean_col].apply(lambda x: "Democratic" if x >= 0.5 else "Republican")

    def _band(m: float) -> str:
        for lower, label in _COMPETITIVENESS_BANDS:
            if m >= lower:
                return label
        return _COMPETITIVENESS_BANDS[-1][1]

    out["competitiveness"] = margin.apply(_band)
    # e.g. "Safe D" / "Lean R" — built from the two columns above rather than
    # a separate lookup table so it can't drift out of sync with them.
    out["competitiveness_label"] = out["competitiveness"] + " " + out["party_favored"].map({"Democratic": "D", "Republican": "R"})
    return out


def compute_war(
    results: pd.DataFrame,
    races: pd.DataFrame,
    lean: pd.DataFrame,
    name_match: dict[str, str | None],
) -> pd.DataFrame:
    """results/races: from fetch.pd43 for one chamber/year (general-stage
    races only — WAR needs a clean D-vs-R two-party contest, not a primary).
    lean: from compute_lean, keyed by district_name. name_match: PD43+
    district_raw -> boundary district_name (from match_district_names).

    Special elections (mid-cycle vacancy fills) stay excluded here, same as
    before — a real, live complication found while adding primary support:
    30+ district-years have *two* general races in the same calendar year
    (a special filling a vacancy plus that year's regular cycle election),
    which this module's one-entry-per-(district, year) data model can't
    represent without risking the incumbency-chain logic several other
    pieces of this pipeline depend on. compute_primary_results below does
    include special primaries — no such same-year collision exists there
    (a district's own primary field is inherently one race at a time per
    party), so this asymmetry is deliberate, not an oversight."""
    r = results.merge(races[["election_id", "district_raw", "stage", "is_special"]], on="election_id")
    r = r[(r["stage"] == "general") & (~r["is_special"])].copy()
    r["district_name"] = r["district_raw"].map(name_match)

    lean_by_name = lean.set_index("district_name")["lean_dem_share"]
    baseline_votes_by_name = lean.set_index("district_name")["baseline_two_party_votes"]

    # Two-party vote share needs each race's D and R vote total, computed
    # once per election_id (not per row) then broadcast back.
    party_totals = (
        r[r["party"].isin(MAJOR_PARTIES)]
        .pivot_table(index="election_id", columns="party", values="votes", aggfunc="sum")
        .rename(columns={"Democratic": "dem_votes", "Republican": "rep_votes"})
    )
    r = r.merge(party_totals, on="election_id", how="left")
    two_party_votes = r["dem_votes"].fillna(0) + r["rep_votes"].fillna(0)

    # See module docstring's "Known limitation": an uncontested candidate's
    # WAR is mechanically inflated (actual_two_party_share = 1.0 with no
    # opponent), a real signal but not comparable to a contested race's WAR
    # — flagged explicitly rather than left for a downstream consumer to
    # rediscover.
    r["is_uncontested"] = r["dem_votes"].isna() | r["rep_votes"].isna()

    # Null, not inf, when a race has no Democrat *and* no Republican at all
    # — no two-party vote exists to take a share of. First seen live in
    # 2026 (2nd Franklin: an unenrolled incumbent, unopposed), where the
    # old plain division wrote `.inf` into the site's YAML and broke the
    # Jekyll build (jsonify refuses Infinity).
    r["actual_two_party_share"] = r["votes"] / two_party_votes.where(two_party_votes > 0)
    r["district_lean_dem_share"] = r["district_name"].map(lean_by_name)

    # Turnout, two-party-only (matching the rest of this module's framing):
    # this race's two-party vote total over the *same district's* apportioned
    # two-party vote total on the statewide baseline race. Reads as
    # "roll-off" — what share of baseline-race two-party voters also cast a
    # two-party vote in this legislative race — not a share of eligible
    # voters (no population denominator is used here). Can exceed 1.0 (a
    # hot legislative race outdrawing a sleepy top-of-ticket one in that
    # particular district) — that's a real result, not a bug.
    r["turnout_ratio"] = two_party_votes / r["district_name"].map(baseline_votes_by_name)

    expected = pd.Series(index=r.index, dtype=float)
    is_dem = r["party"] == "Democratic"
    is_rep = r["party"] == "Republican"
    expected[is_dem] = r.loc[is_dem, "district_lean_dem_share"]
    expected[is_rep] = 1 - r.loc[is_rep, "district_lean_dem_share"]
    r["expected_two_party_share"] = expected
    r["war"] = r["actual_two_party_share"] - r["expected_two_party_share"]
    r.loc[~r["party"].isin(MAJOR_PARTIES), "war"] = pd.NA

    return r


def compute_primary_results(
    results: pd.DataFrame,
    races: pd.DataFrame,
    name_match: dict[str, str | None],
) -> pd.DataFrame:
    """results/races: from fetch.pd43 for one chamber/year (primary-stage
    races only). Unlike compute_war, this needs no statewide baseline race
    at all — a primary's own vote totals are the only input — so it can run
    for a year before that year's Governor/President baseline has even been
    fetched — a real situation this project hit (2026's primaries were on
    PD43+ months before its general and Governor baseline were; see generate_site_data.py's own
    docstring for how the two-stage main() ordering that makes this
    possible works). Special-election primaries are included, same
    rationale as compute_war's own docstring.

    A primary race is intra-party (`races["party"]`, from the PD43+ page
    title, is never null for a primary and is the same for every candidate
    in it — unlike the per-candidate `party` field this shares a name with,
    which is occasionally null or, for ~20 rows across 3,381 primary races
    checked live, disagrees on a minor-party candidate's exact spelling;
    the race-level value is authoritative here), so there's no two-party
    share the way a general has. `actual_primary_share` is instead each
    candidate's share of votes cast *for named candidates in that specific
    race* (write-ins/blanks excluded, same "which votes count" convention
    compute_war already uses for two-party share); `fair_share` (1 /
    n_candidates) is the no-information baseline a primary's own field size
    implies — a 2-way primary's fair share is 50%, a 3-way's is ~33%, the
    same role lean_dem_share plays for a general. See fit_primary_war_model
    for how these feed the fitted expected share."""
    r = results.merge(
        races[["election_id", "district_raw", "stage", "party", "is_special"]],
        on="election_id",
        suffixes=("", "_race"),
    )
    r = r[(r["stage"] == "primary") & r["votes"].notna()].copy()
    r["district_name"] = r["district_raw"].map(name_match)
    # Race-level party (from the PD43+ title, e.g. "Democratic Primary"),
    # not the per-candidate one from results — see this function's own
    # docstring for why.
    r["party"] = r["party_race"]
    r = r.drop(columns=["party_race"])

    field_totals = r.groupby("election_id")["votes"].transform("sum")
    field_size = r.groupby("election_id")["candidate_slug"].transform("count")
    r["n_candidates"] = field_size
    r["is_contested"] = field_size > 1
    r["actual_primary_share"] = r["votes"] / field_totals
    r["fair_share"] = 1.0 / field_size

    return r


@click.command()
@click.option("--chamber", type=click.Choice(["house", "senate", "us-house"]), required=True)
@click.option("--year", type=int, required=True)
@click.option("--vintage", required=True, help="e.g. 2022-present")
@click.option("--pd43-dir", type=click.Path(path_type=Path), default=Path("data/raw/pd43"))
@click.option("--baseline-dir", type=click.Path(path_type=Path), default=Path("data/raw/pd43_statewide"))
@click.option("--baseline-office", default="governor")
@click.option("--crosswalks-dir", type=click.Path(path_type=Path), default=Path("data/interim/crosswalks"))
@click.option("--out-dir", type=click.Path(path_type=Path), default=Path("data/interim/derived_metrics"))
@click.option("-v", "--verbose", is_flag=True)
def main(chamber, year, vintage, pd43_dir, baseline_dir, baseline_office, crosswalks_dir, out_dir, verbose):
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format="%(levelname)s %(message)s")
    out_dir.mkdir(parents=True, exist_ok=True)

    overlap = pd.read_parquet(crosswalks_dir / "town_district_overlap.parquet")
    overlap = overlap[(overlap["chamber"] == chamber) & (overlap["vintage"] == vintage)]

    races = pd.read_parquet(pd43_dir / f"{chamber}_races.parquet")
    results = pd.read_parquet(pd43_dir / f"{chamber}_results.parquet")
    races_year = races[races["year"] == year]
    # A separate match against the crosswalk's own district roster (not the
    # war-fit's own name_match below, computed from that year's lean rows)
    # — needed so primary results can match districts and write their own
    # output *before* (and independent of) the baseline-race lookup a few
    # lines down, which primaries don't need at all (see
    # compute_primary_results' own docstring) and which can legitimately be
    # missing for a year whose primary has already happened but whose
    # Governor/President baseline hasn't been fetched yet (as 2026's was
    # between its September primary and November general). Kept distinct from compute_war's own
    # name_match rather than shared, even though the two district rosters
    # are usually identical in practice: found live, matching against
    # overlap's roster instead of lean's changed compute_war's own sample
    # size (1,494 -> 1,534 contested races) and R² (0.73 -> 0.69) when
    # first tried as one shared match — an unintended, unreviewed change to
    # the already-shipped general model this primary feature has no reason
    # to touch.
    name_match_overlap = match_district_names(races_year["district_raw"].unique().tolist(), overlap["district_name"].unique().tolist())

    primary = compute_primary_results(results, races_year, name_match_overlap)
    if len(primary):
        primary_path = out_dir / f"{chamber}_{year}_primary.parquet"
        primary.to_parquet(primary_path, index=False)
        logger.info(
            "Wrote %d primary rows to %s (%d races, %d contested)",
            len(primary),
            primary_path,
            primary["election_id"].nunique(),
            primary[primary["is_contested"]]["election_id"].nunique(),
        )
    else:
        logger.info("%s %s: no primary races on file, nothing to write for primary results.", chamber, year)

    baseline_races = pd.read_parquet(baseline_dir / f"{baseline_office}_races.parquet")
    baseline_town = pd.read_parquet(baseline_dir / f"{baseline_office}_town_results.parquet")
    baseline_general = baseline_races[
        (baseline_races["year"] == year) & (baseline_races["stage"] == "general")
    ]
    if len(baseline_general) != 1:
        raise ValueError(f"Expected exactly one {baseline_office} general race for {year}, got {len(baseline_general)}")
    election_id = baseline_general.iloc[0]["election_id"]
    town = baseline_town[baseline_town["election_id"] == election_id]

    baseline_results = pd.read_parquet(baseline_dir / f"{baseline_office}_results.parquet")
    baseline_results = baseline_results[baseline_results["election_id"] == election_id]
    dem_name = baseline_results[baseline_results["party"] == "Democratic"].iloc[0]["candidate_name"]
    rep_name = baseline_results[baseline_results["party"] == "Republican"].iloc[0]["candidate_name"]
    # Narrowed to columns with real data *for this election* — see
    # resolve_candidate_column's docstring for why the full accumulated
    # table's column list is unsafe to search here.
    town_columns = [c for c in town.columns if c not in ("election_id", "town") and town[c].fillna(0).sum() > 0]
    dem_col = resolve_candidate_column(dem_name, town_columns)
    rep_col = resolve_candidate_column(rep_name, town_columns)

    apportioned = apportion_town_votes_to_districts(town, overlap, [dem_col, rep_col])
    lean = compute_lean(apportioned, dem_col, rep_col)
    lean = compute_competitiveness(lean)
    # Year-scoped, not just vintage-scoped: lean is recomputed against a
    # different statewide baseline race every election cycle, so a vintage
    # spanning multiple years (e.g. 2022-present covers both 2022 and 2024)
    # needs one lean file per year, not one shared file that a later year's
    # run would silently overwrite for an earlier year already on disk.
    lean_path = out_dir / f"{chamber}_{vintage}_{year}_lean.parquet"
    lean.to_parquet(lean_path, index=False)
    logger.info(
        "Wrote %d district lean rows to %s (%s)",
        len(lean),
        lean_path,
        lean["competitiveness_label"].value_counts().to_dict(),
    )

    # Restored to its pre-primary-feature form exactly: matched against
    # lean's own district roster, not name_match_overlap above — see that
    # variable's own comment for why the two are kept separate.
    name_match = match_district_names(races_year["district_raw"].unique().tolist(), lean["district_name"].tolist())
    war = compute_war(results, races_year, lean, name_match)
    war_path = out_dir / f"{chamber}_{year}_war.parquet"
    war.to_parquet(war_path, index=False)
    logger.info("Wrote %d WAR rows to %s", len(war), war_path)


if __name__ == "__main__":
    main()
