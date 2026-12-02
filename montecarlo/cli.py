"""Command-line interface: argument parsing and the main entry point."""
import argparse
import os
import re
import sys
from datetime import date
from pathlib import Path

import numpy as np

from .annotations import load_annotations
from .charts import excluded_periods_label, make_charts, owner_filter_label
from .constants import (
    DEFAULT_ANNOTATIONS_FILE,
    DEFAULT_CACHE_DIR,
    DEFAULT_CACHE_TTL_MINUTES,
    DEFAULT_FILE,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_THROUGHPUT_TXT,
    N_SIMULATIONS,
    SCORES,
)
from .dates import next_monday, parse_date
from .kanbanzone_api import (
    KanbanZoneAPIError,
    compute_board_target,
    count_board_sizes,
    count_unplanned_board_cards,
    fetch_cards,
    fetch_cards_cached,
    wip_done_points,
    write_cards_as_csv,
)
from .loaders import (
    LOADERS,
    OWNER_KEYS,
    OwnerFilter,
    OwnerFilterError,
    card_owner_labels,
    get_loader,
    load_throughput_auto,
)
from .naming import DEFAULT_FILENAME_FORMAT, validate_filename_format
from .simulation import simulate, weekly_samples
from .strings import CHART_STRINGS

API_KEY_ENV_VAR = "KANBAN_ZONE_API_KEY"


def _ensure_utf8_streams() -> None:
    """
    Force stdout/stderr to UTF-8 so the emoji used in status messages
    (📋 🔄 🎯 ⚠️ ✅) never raise UnicodeEncodeError on a legacy console
    codepage (e.g. cp1252 on Windows) or when output is redirected.
    `errors="replace"` is a last-resort safety net in case reconfiguring
    the encoding itself isn't enough to make some character encodable.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass  # stream doesn't support reconfigure (e.g. captured in tests)


def compute_target_score(args: argparse.Namespace) -> float:
    """Total point target implied by the requested item mix."""
    return (
        args.tiny * SCORES["X-Small"]
        + args.small * SCORES["Small"]
        + args.medium * SCORES["Medium"]
        + args.large * SCORES["Large"]
        + args.xlarge * SCORES["X-Large"]
        + args.points
    )


def _parse_excluded_period(value: str) -> tuple[date, date]:
    try:
        start_raw, end_raw = value.split(":")
        start, end = date.fromisoformat(start_raw), date.fromisoformat(end_raw)
        if start.isoformat() != start_raw or end.isoformat() != end_raw:
            raise ValueError
    except ValueError:
        raise argparse.ArgumentTypeError(
            "--exclude-periods ranges must use YYYY-MM-DD:YYYY-MM-DD"
        ) from None
    if end < start:
        raise argparse.ArgumentTypeError("--exclude-periods end must be on or after start")
    return start, end


def _warn_unmatched_owners(owner_filter: OwnerFilter, s: dict[str, str]) -> None:
    """
    Warn about each --owners/--xowners term that matched no card owner,
    listing the owners actually found, so a typo or a name-vs-email
    mismatch doesn't silently forecast from the wrong cards.
    """
    unmatched = owner_filter.unmatched()
    if not unmatched:
        return
    seen = sorted(owner_filter.seen.values(), key=str.casefold)
    found = ", ".join(seen[:15]) + (", …" if len(seen) > 15 else "") if seen else s["none_val"]
    for flag, term in unmatched:
        print(f"⚠️  {s['console_owner_unmatched'].format(flag=flag, term=term)}", file=sys.stderr)
    print(f"   {s['console_owners_found'].format(owners=found)}", file=sys.stderr)


def resolve_window(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> tuple[date | None, date | None]:
    """
    Validate --window vs. --window-start/--window-end and parse the
    latter into dates. Either of --window-start/--window-end may be
    given on its own: an open end defaults to the last available
    history date, an open start to the first. Calls parser.error()
    (which prints usage and exits) on any invalid combination or format.
    """
    if args.window is not None and (args.window_start is not None or args.window_end is not None):
        parser.error("--window cannot be used with --window-start/--window-end")

    window_start = parse_date(args.window_start) if args.window_start else None
    window_end   = parse_date(args.window_end) if args.window_end else None
    if args.window_start and window_start is None:
        parser.error("Invalid --window-start date format; use YYYY-MM-DD")
    if args.window_end and window_end is None:
        parser.error("Invalid --window-end date format; use YYYY-MM-DD")
    if window_start is not None and window_end is not None and window_end < window_start:
        parser.error("--window-end must be on or after --window-start")

    return window_start, window_end


def resolve_weeks(
    args: argparse.Namespace, parser: argparse.ArgumentParser, start_date: date
) -> tuple[int, date | None]:
    """
    Return (weeks, target_date). Exactly one of --weeks/--target-date must
    be given; when --target-date is used, weeks is derived as
    ceil(days until the target / 7) — an approximation consistent with
    the rest of the tool treating a week as a fixed unit, not an exact
    business-day count.
    """
    if args.target_date is None:
        return args.weeks, None

    target_date = parse_date(args.target_date)
    if target_date is None:
        parser.error("Invalid --target-date format; use YYYY-MM-DD")
    if target_date <= start_date:
        parser.error("--target-date must be after the simulation start date")

    days_remaining = (target_date - start_date).days
    weeks = -(-days_remaining // 7)  # ceiling division
    return weeks, target_date


def resolve_data_file(
    args: argparse.Namespace, s: dict[str, str], owner_filter: OwnerFilter | None = None,
) -> tuple[str, list[dict] | None]:
    """
    Return (filepath, board_cards) — the throughput file to use, and
    the raw cards fetched from the Kanban Zone API when --board is
    used (None otherwise). board_cards is also needed for
    --include-todo/--include-wip, which read each card's current
    column state — information the materialized CSV doesn't carry.

    If --board is given, fetch cards from the Kanban Zone API and
    materialize them as a temporary CSV file (see kanbanzone_api.py);
    the caller is responsible for deleting this file once done with it
    (main() does, via a try/finally keyed on args.board being set).
    Otherwise, use the explicit -f/--file if given (validated to
    exist), or the first working default candidate.

    Prints a translated error and exits (code 1) on any failure.
    """
    if args.board is not None:
        if args.file is not None:
            print(f"\n❌ {s['console_file_and_board']}", file=sys.stderr)
            sys.exit(1)
        api_key = args.api_key or os.environ.get(API_KEY_ENV_VAR)
        if not api_key:
            print(
                f"\n❌ {s['console_missing_api_key'].format(env_var=API_KEY_ENV_VAR)}",
                file=sys.stderr,
            )
            sys.exit(1)
        try:
            cards, cache_age = fetch_cards_cached(
                args.board, api_key, include_archived=args.include_archived,
                cache_dir=args.cache_dir, ttl_minutes=args.cache_ttl,
                refresh=args.refresh, fetch=fetch_cards,
            )
        except KanbanZoneAPIError as e:
            print(f"\n❌ {s['console_api_error'].format(error=e)}", file=sys.stderr)
            sys.exit(1)
        if cache_age is not None:
            print(f"\n💾 {s['console_cache_hit'].format(minutes=cache_age / 60)}")
        if owner_filter is None:
            owner_filter = OwnerFilter(args.owners, args.xowners)
        # The CSV keeps every card: the loader applies the owner filter
        # itself, and needs the other owners' completions to know how far
        # the history runs. Only the board target (--include-todo/...),
        # computed from the returned cards, needs them filtered here.
        path = write_cards_as_csv(cards)
        if owner_filter:
            cards = [card for card in cards if owner_filter.keeps(card_owner_labels(card, OWNER_KEYS))]
        return path, cards

    if args.file is not None:
        if not Path(args.file).exists():
            print(f"\n❌ {s['console_file_not_found'].format(path=args.file)}", file=sys.stderr)
            sys.exit(1)
        return args.file, None

    candidates = []
    if Path(DEFAULT_FILE).exists():
        candidates.append(DEFAULT_FILE)
    if Path(DEFAULT_THROUGHPUT_TXT).exists():
        candidates.append(DEFAULT_THROUGHPUT_TXT)
    if not candidates:
        print(
            f"\n❌ {s['console_no_data_file'].format(a=DEFAULT_FILE, b=DEFAULT_THROUGHPUT_TXT)}",
            file=sys.stderr,
        )
        sys.exit(1)

    for candidate in candidates:
        if load_throughput_auto(candidate, window_weeks=None, uniform_size=args.uniform_size):
            return candidate, None
    print(f"\n❌ {s['console_no_valid_data_file']}", file=sys.stderr)
    sys.exit(1)


def resolve_start_date(args: argparse.Namespace, s: dict[str, str]) -> date:
    """Return the validated --start-date, or next Monday if omitted."""
    if args.start_date is None:
        return next_monday()
    start_date = parse_date(args.start_date)
    if start_date is None:
        print(f"❌ {s['console_invalid_date']}", file=sys.stderr)
        sys.exit(1)
    return start_date


# Matches one config-line token: a "..."/'...' quoted run (for values
# with spaces, e.g. a chart subtitle) or a run of non-space characters.
# Unlike shlex, backslashes are not treated as escapes, since these
# lines commonly hold Windows-style file paths (C:\Users\...).
_CONFIG_TOKEN_RE = re.compile(r'"([^"]*)"|\'([^\']*)\'|(\S+)')


class _ConfigArgumentParser(argparse.ArgumentParser):
    """
    ArgumentParser that also reads options from an @file (via the
    built-in fromfile_prefix_chars mechanism), one "flag [value...]"
    per line — e.g. "-m 5" or "--lang fr" — rather than argparse's
    default of one bare token per line. Blank lines and lines starting
    with '#' are ignored. See exemples/run.conf.
    """

    def convert_arg_line_to_args(self, arg_line: str) -> list[str]:
        line = arg_line.strip()
        if not line or line.startswith("#"):
            return []
        return [dbl or sgl or bare for dbl, sgl, bare in _CONFIG_TOKEN_RE.findall(line)]


class _StoreDuration(argparse.Action):
    """
    -w/--weeks and -e/--target-date are two ways to set the same duration,
    so setting one clears the other: the last one given wins. This is what
    lets a command-line flag override the other one set in an @config file.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, "target_date" if self.dest == "weeks" else "weeks", None)


def build_parser() -> argparse.ArgumentParser:
    p = _ConfigArgumentParser(
        description="Monte Carlo simulation for software delivery forecasting.",
        epilog="Dependencies: pip install -r requirements.txt\n"
               "Save frequently-used options in a file and reuse them with "
               "'@path/to/file' (see exemples/run.conf); combine with more "
               "flags on the command line to override just those.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        fromfile_prefix_chars="@",
    )
    p.add_argument("-f", "--file", default=None,
                   help=f"Data file (CSV or TXT). Default: {DEFAULT_FILE} then {DEFAULT_THROUGHPUT_TXT}. "
                        "Not used with --board.")
    p.add_argument("--board", type=str, default=None,
                   help="Fetch cards directly from the Kanban Zone API for this board's "
                        "publicId, instead of a CSV export. Requires an API key (see "
                        "--api-key). Not used with -f/--file.")
    p.add_argument("--api-key", type=str, default=None,
                   help=f"Kanban Zone API key, used with --board. Prefer setting the "
                        f"{API_KEY_ENV_VAR} environment variable instead of this flag, so the "
                        "key isn't stored in shell history or a config file.")
    p.add_argument("--include-archived", action="store_true",
                   help="With --board, also fetch archived cards (default: active cards only)")
    p.add_argument("--owners", nargs="+", default=None, metavar="OWNER",
                   help="Keep cards matching any listed owner (case-insensitive). "
                        "Unowned cards are kept in the history, but left out of a board-derived "
                        "target (see --include-unowned). Quote names containing spaces. "
                        "Applies to CSV and --board.")
    p.add_argument("--xowners", nargs="+", default=None, metavar="OWNER",
                   help="Exclude cards matching any listed owner (case-insensitive). "
                        "Takes precedence over --owners. Unowned cards are treated as with --owners.")
    p.add_argument("--include-unowned", action="store_true",
                   help="With --owners/--xowners, also count unowned cards in the target from "
                        "--include-todo/--include-wip/--include-backlog (default: left out, so "
                        "unassigned work isn't added to every owner's forecast).")
    p.add_argument("--hide-unplanned", action="store_true",
                   help="Don't stack priority/exception (CF Prioritaire/CF Exception) points on the "
                        "chart's history bars. They're shown by default, for context only: the "
                        "simulation never uses them.")
    p.add_argument("--hide-unplanned", action="store_true",
                   help="Don't stack priority/exception (CF Prioritaire/CF Exception) points on the "
                        "chart's history bars. They're shown by default, for context only: the "
                        "simulation never uses them.")
    p.add_argument("--cache-ttl", type=float, default=DEFAULT_CACHE_TTL_MINUTES,
                   metavar="MINUTES",
                   help="With --board, reuse cards fetched within the last MINUTES minutes "
                        "instead of calling the API again "
                        f"(default: {DEFAULT_CACHE_TTL_MINUTES:g}; 0 disables the cache)")
    p.add_argument("--refresh", action="store_true",
                   help="With --board, ignore any cached cards and fetch fresh ones "
                        "(the cache is updated)")
    p.add_argument("--cache-dir", default=DEFAULT_CACHE_DIR,
                   help=f"Directory for cached API responses (default: {DEFAULT_CACHE_DIR})")
    p.add_argument("--include-todo", action="store_true",
                   help="Add every card committed and queued to start soon (Kanban Zone's "
                        "'Start' column state — not 'Backlog', an uncommitted pool) to the "
                        "target, on top of -t/-s/-m/-l/-x/-p. Requires --board.")
    p.add_argument("--include-wip", action="store_true",
                   help="Add every card currently in progress (Kanban Zone's 'In Progress'/"
                        "'Buffer' column states, i.e. WIP) to the target, on top of "
                        "-t/-s/-m/-l/-x/-p. Requires --board.")
    p.add_argument("--wip-progress", type=float, default=0.0, metavar="PCT",
                   help="Estimated average completion (0-99) of the WIP cards added by "
                        "--include-wip (default: 0); only the remaining share is simulated.")
    p.add_argument("--include-backlog", action="store_true",
                   help="Add every card in the uncommitted, not-yet-scheduled 'Backlog' column "
                        "state to the target, on top of -t/-s/-m/-l/-x/-p (and "
                        "--include-todo/--include-wip, if used). Requires --board.")
    p.add_argument("-U", "--uniform-size", type=float, default=None,
                   metavar="POINTS",
                   help="Count every completed card as worth this many points, ignoring "
                        "CF Size/CF Envergure entirely — for a Kanban Zone CSV/API source "
                        "with no size field, where every card is treated as equivalent.")
    p.add_argument("-w", "--weeks", type=int, default=None, action=_StoreDuration,
                   help="Simulation duration in weeks (required, unless -e/--target-date is used). "
                        "Whichever of -w/-e comes last wins, so either one on the command line "
                        "overrides the other in an @config file.")
    p.add_argument("-e", "--target-date", type=str, default=None, action=_StoreDuration,
                   help="Target delivery date (YYYY-MM-DD) instead of -w/--weeks; "
                        "weeks is derived as the ceiling of (target date - start date) / 7 days")
    p.add_argument("-W", "--window", type=int, default=None,
                   help="Number of most recent history weeks to use (default: all)")
    p.add_argument("--window-start", type=str, default=None,
                   help="First completion date included in historical data (YYYY-MM-DD); "
                        "if --window-end is omitted, data runs through the latest available date")
    p.add_argument("--window-end", type=str, default=None,
                   help="Last completion date included in historical data (YYYY-MM-DD); "
                        "if --window-start is omitted, data starts from the earliest available date")
    p.add_argument("--exclude-periods", type=_parse_excluded_period, nargs="+", default=None,
                   metavar="START:END",
                   help="Exclude inclusive YYYY-MM-DD:YYYY-MM-DD ranges from history. "
                        "Every calendar week touched is removed after selecting the history "
                        "window, without replacement. Accepts multiple ranges.")
    p.add_argument("-G", "--chart-weeks", type=int, default=26,
                   metavar="N",
                   help="Weeks shown in the bottom chart (default: 26 ≈ 6 months, 0 = all)")
    p.add_argument("-t", "--tiny", type=int, default=0,
                   help="Number of X-Small items to deliver")
    p.add_argument("-s", "--small", type=int, default=0,
                   help="Number of Small items to deliver")
    p.add_argument("-m", "--medium", type=int, default=0,
                   help="Number of Medium items to deliver")
    p.add_argument("-l", "--large", type=int, default=0,
                   help="Number of Large items to deliver")
    p.add_argument("-x", "--xlarge", type=int, default=0,
                   help="Number of X-Large items to deliver")
    p.add_argument("-p", "--points", type=int, default=0,
                   help="Extra points added directly to the target")
    p.add_argument("-d", "--start-date", type=str, default=None,
               help="Simulation start date (format: YYYY-MM-DD)")
    p.add_argument("-v", "--days-off", type=int, default=0,
                   help="Non-working days to subtract (vacation, sick leave, public holidays…)")
    p.add_argument("-u", "--unplanned-ratio", type=float, default=0.0,
                   metavar="0-1",
                   help="Fraction of weekly throughput to discount for unplanned/ad hoc work "
                        "that can't be forecast (default: 0). Kanban Zone CSVs with a "
                        "'CF Exception'/'CF Prioritaire' field already exclude that work "
                        "automatically; use this for plain-text throughput files, or to add "
                        "extra margin.")
    p.add_argument("-n", "--simulations", type=int, default=N_SIMULATIONS,
                   metavar="N",
                   help=f"Number of Monte Carlo simulations (default: {N_SIMULATIONS:,})")
    p.add_argument("-c", "--certainties", type=int, nargs="+", default=[80],
                   metavar="PCT",
                   help="Certainty levels to display, e.g. --certainties 80 90 95 (default: 80)")
    p.add_argument("-a", "--annotations", default=None,
                   help=f"CSV annotations file (default: {DEFAULT_ANNOTATIONS_FILE} if present)")
    p.add_argument("-o", "--output-dir", default=DEFAULT_OUTPUT_DIR,
                   help=f"Directory for generated charts (default: {DEFAULT_OUTPUT_DIR})")
    p.add_argument("-P", "--output-prefix", type=str, default=None,
                   help="Prefix for the generated chart's filename (default: 'monte_carlo', "
                        "or the config file's own name when using --configs)")
    _filename_format_help = (
        "Template for the generated chart's filename (without extension). "
        "Placeholders: {prefix} {date} {target} {prob} {timestamp} {weeks} "
        "{simulations} — date/target/prob/weeks/simulations are the target "
        "delivery date, target volume, delivery probability, simulation "
        "duration and simulation count; all support Python format specs, "
        "e.g. {target:.0f} or {timestamp:%Y%m%d} "
        f"(default: '{DEFAULT_FILENAME_FORMAT}')"
    ).replace("%", "%%")  # argparse help strings are themselves %-formatted
    p.add_argument("--filename-format", type=str, default=None, metavar="TEMPLATE",
                   help=_filename_format_help)
    p.add_argument("--configs", type=str, nargs="+", default=None, metavar="FILE",
                   help="Run each of these @config files as a separate simulation in one "
                        "invocation. Combine with other flags on the command line to apply "
                        "them to every run, e.g. '--configs a.conf b.conf --lang fr -n 500'.")
    p.add_argument("--lang", choices=list(CHART_STRINGS.keys()), default="en",
                   help="Language for the generated chart (default: en)")
    p.add_argument("-T", "--title", type=str, default=None,
                   help="Custom chart title (default: language-specific title)")
    p.add_argument("-D", "--description", type=str, default=None,
                   help="Optional subtitle/description shown below the chart title")
    p.add_argument("--formats", action="store_true",
                   help="List supported data formats and exit")
    return p


def run_forecast(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Run one full simulation + chart from an already-parsed args namespace."""
    s = CHART_STRINGS[args.lang]  # console + chart string table

    include_board = args.include_todo or args.include_wip or args.include_backlog
    if include_board and args.board is None:
        parser.error("--include-todo/--include-wip/--include-backlog require --board (column state isn't "
                     "available from a CSV export)")

    if args.weeks is None and args.target_date is None:
        parser.print_help()
        sys.exit(1)

    target_score = compute_target_score(args)
    board_breakdown: dict[str, tuple[float, int, int]] = {}
    board_sizes: dict[str, int] | None = None
    # A manual mix of 0 is normally a mistake (help + exit below), unless
    # --include-todo/--include-wip/--include-backlog will add to it once the board is
    # fetched — so that check waits until after resolve_data_file() runs.
    if target_score == 0 and not include_board:
        parser.print_help()
        sys.exit(1)

    if not (0.0 <= args.wip_progress < 100.0):
        parser.error("--wip-progress must be between 0 and 100 (exclusive of 100)")
    if args.wip_progress and not args.include_wip:
        parser.error("--wip-progress requires --include-wip (it discounts the board's WIP cards)")

    if args.cache_ttl < 0:
        parser.error("--cache-ttl must be 0 or greater")

    if not (0.0 <= args.unplanned_ratio < 1.0):
        parser.error("--unplanned-ratio must be between 0 and 1 (exclusive of 1)")

    filename_format = args.filename_format or DEFAULT_FILENAME_FORMAT
    format_error = validate_filename_format(filename_format)
    if format_error is not None:
        parser.error(f"--filename-format: {format_error}")

    window_start, window_end = resolve_window(args, parser)
    owner_filter = OwnerFilter(args.owners, args.xowners)
    fpath, board_cards = resolve_data_file(args, s, owner_filter)
    source_label = (
        s["console_board_source"].format(board=args.board) if args.board is not None else fpath
    )

    unowned_left_out = 0
    wip_done = 0.0
    unplanned_left_out = 0
    if include_board:
        target_cards = board_cards
        if owner_filter and not args.include_unowned:
            # Unowned cards stay in the history (the team delivered them),
            # but aren't anyone's upcoming work: counting them would add the
            # same unassigned cards to every owner's target.
            target_cards = [c for c in board_cards if card_owner_labels(c, OWNER_KEYS)]
            unowned = [c for c in board_cards if not card_owner_labels(c, OWNER_KEYS)]
            unowned_left_out = sum(
                matched + skipped for _pts, matched, skipped in compute_board_target(
                    unowned, args.include_todo, args.include_wip, args.uniform_size,
                    include_backlog=args.include_backlog,
                ).values()
            )
        unplanned_left_out = count_unplanned_board_cards(
            board_cards, args.include_todo, args.include_wip, args.include_backlog,
        )
        board_breakdown = compute_board_target(
            target_cards, args.include_todo, args.include_wip, args.uniform_size,
            include_backlog=args.include_backlog,
        )
        target_score += sum(pts for pts, _matched, _skipped in board_breakdown.values())
        wip_done = wip_done_points(board_breakdown.get("wip"), args.wip_progress)
        target_score -= wip_done
        if args.uniform_size is None:
            board_sizes = count_board_sizes(
                target_cards, args.include_todo, args.include_wip, args.include_backlog
            )
        if target_score == 0:
            parser.print_help()
            sys.exit(1)

    try:
        start_date = resolve_start_date(args, s)
        weeks, target_date = resolve_weeks(args, parser, start_date)

        n_workdays  = weeks * 5 - args.days_off
        if n_workdays <= 0:
            print(f"❌ {s['console_zero_workdays']}", file=sys.stderr)
            sys.exit(1)

        # Load throughput
        try:
            daily = load_throughput_auto(
                fpath,
                window_weeks=args.window,
                window_start=window_start,
                window_end=window_end,
                uniform_size=args.uniform_size,
                owner_filter=owner_filter,
                exclude_periods=args.exclude_periods,
            )
        except OwnerFilterError as error:
            parser.error(str(error))
        except ValueError as error:
            print(f"❌ {s['console_data_error'].format(path=source_label, error=error)}",
                  file=sys.stderr)
            sys.exit(1)
        _warn_unmatched_owners(owner_filter, s)
        if not daily:
            print(f"❌ {s['console_could_not_load']}", file=sys.stderr)
            sys.exit(1)

        samples = weekly_samples(daily)

        # Summary
        loader = get_loader(fpath)
        if loader is not None:
            format_label = loader.FORMAT_NAME
        elif args.uniform_size is not None:
            # load_throughput_auto() force-selected KanbanZoneCSVLoader in
            # this case even though get_loader()'s own header-based
            # detection doesn't recognize this file (no size column).
            format_label = "kanban_zone"
        else:
            format_label = "?"
        label_width  = 14
        print(f"\n📋 {s['console_config_header']}")
        print(f"   {s['param_source']:<{label_width}}: {source_label}  [{format_label}]")
        uniform_size_str = f"{args.uniform_size:g} pts" if args.uniform_size is not None else s["none_val"]
        print(f"   {s['param_uniform_size']:<{label_width}}: {uniform_size_str}")
        print(f"   {s['console_sim_start']:<{label_width}}: {start_date} {s['console_monday_suffix']}")
        duration_str = f"{weeks} {s['console_weeks_word']}"
        if target_date is not None:
            duration_str += f" ({s['console_until'].format(date=target_date)})"
        print(f"   {s['param_duration']:<{label_width}}: {duration_str}")
        print(f"   {s['param_holidays']:<{label_width}}: {args.days_off} {s['console_days_word']}")
        print(f"   {s['param_workdays']:<{label_width}}: {n_workdays}")
        unplanned_str = f"{args.unplanned_ratio:.0%}" if args.unplanned_ratio else s["none_val"]
        print(f"   {s['param_unplanned']:<{label_width}}: {unplanned_str}")
        if window_start is not None and window_end is not None:
            history_window = s["window_range"].format(start=window_start, end=window_end)
        elif window_start is not None:
            history_window = s["window_since"].format(start=window_start)
        elif window_end is not None:
            history_window = s["window_until"].format(end=window_end)
        elif args.window is None:
            history_window = s["window_full"]
        else:
            history_window = f"{args.window} {s['console_weeks_word']}"
        print(f"   {s['param_window']:<{label_width}}: {history_window}")
        for label_key, value in (
            ("param_excluded", excluded_periods_label(args.exclude_periods)),
            ("param_owners", owner_filter_label(args.owners, args.xowners, s)),
        ):
            if value is not None:
                print(f"   {s[label_key]:<{label_width}}: {value}")
        print(f"   {s['param_certainties']:<{label_width}}: {', '.join(str(c)+'%' for c in sorted(args.certainties))}")
        size_counts = {
            "X-Small": args.tiny, "Small": args.small, "Medium": args.medium,
            "Large": args.large, "X-Large": args.xlarge,
        }
        for tier, count in (board_sizes or {}).items():
            size_counts[tier] += count
        mix = " + ".join(
            f"{size_counts[tier]}×{label}" for tier, label in (
                ("X-Small", s["size_tiny"]), ("Small", s["size_small"]),
                ("Medium", s["size_medium"]), ("Large", s["size_large"]),
                ("X-Large", s["size_xlarge"]),
            )
        )
        if args.points:
            mix += " + " + s["console_direct_pts"].format(n=args.points)
        skip_warnings = []
        board_sources = []
        for key, pts_key, skip_key in (
            ("todo", "console_board_todo_pts", "console_board_todo_skipped"),
            ("wip", "console_board_wip_pts", "console_board_wip_skipped"),
            ("backlog", "console_board_backlog_pts", "console_board_backlog_skipped"),
        ):
            if key not in board_breakdown:
                continue
            pts, matched, skipped = board_breakdown[key]
            # With board_sizes, these cards are already in the size mix
            # above; repeating their point total would count them twice
            # (the chart's Mix applies the same rule).
            if board_sizes is None:
                board_sources.append(s[pts_key].format(n=f"{pts:g}", count=matched))
            if skipped:
                skip_warnings.append(s[skip_key].format(n=skipped))
        if unowned_left_out:
            skip_warnings.append(s["console_board_unowned_skipped"].format(n=unowned_left_out))
        if unplanned_left_out:
            skip_warnings.append(s["console_board_unplanned_skipped"].format(n=unplanned_left_out))
        sources = f"  ({' + '.join(board_sources)})" if board_sources else ""
        if wip_done:
            sources += "  " + s["mix_wip_progress"].format(n=f"{wip_done:g}", pct=args.wip_progress)
        print(f"   {s['param_target']:<{label_width}}: {target_score:g} pts  ({mix}){sources}")
        for warning in skip_warnings:
            print(f"   ⚠️  {warning}")
        print(f"   {s['console_source_weeks_label']:<{label_width}}: "
              f"{s['console_source_weeks'].format(n=len(daily), avg=np.mean(samples))}\n")

        # Run simulation
        print(s["console_running"].format(n=args.simulations))
        rng = np.random.default_rng()
        weeks_arr, items_arr = simulate(
            samples, target_score, n_workdays, args.simulations, rng, n_weeks=weeks,
            unplanned_ratio=args.unplanned_ratio,
        )

        # Statistics
        pct_ok = 100 * np.sum(weeks_arr <= weeks) / args.simulations
        for p in sorted(args.certainties):
            val = np.nanpercentile(weeks_arr, p)
            print(f"   {s['console_certainty_line'].format(p=p, val=val)}")
        print(f"\n   🎯 {s['console_probability'].format(n=weeks, pct=pct_ok)}\n")

        # Annotations
        annots = load_annotations(args.annotations)
        if annots:
            print(f"   📌 {s['console_annotations_loaded'].format(n=len(annots))}")

        # Charts
        display_window = None if args.chart_weeks == 0 else args.chart_weeks
        make_charts(
            weeks_arr, items_arr, target_score, weeks,
            args.window, window_start, window_end, n_workdays, fpath, sorted(args.certainties), annots,
            display_window,
            days_off=args.days_off,
            start_date=start_date,
            target_date=target_date,
            unplanned_ratio=args.unplanned_ratio,
            uniform_size=args.uniform_size,
            source_label=source_label,
            exclude_periods=args.exclude_periods,
            owner_filter=owner_filter,
            show_unplanned=not args.hide_unplanned,
            tiny=args.tiny, small=args.small, medium=args.medium, large=args.large,
            xlarge=args.xlarge, points=args.points,
            board_todo=board_breakdown.get("todo"), board_wip=board_breakdown.get("wip"),
            board_backlog=board_breakdown.get("backlog"),
            wip_progress=args.wip_progress,
            board_sizes=board_sizes,
            annot_file=args.annotations,
            n_simulations=args.simulations,
            lang=args.lang,
            output_dir=args.output_dir,
            output_prefix=args.output_prefix or "monte_carlo",
            filename_format=filename_format,
            title=args.title,
            description=args.description,
        )
    finally:
        if args.board is not None:
            Path(fpath).unlink(missing_ok=True)


def main() -> None:
    _ensure_utf8_streams()

    parser = build_parser()
    args = parser.parse_args()

    # List supported formats
    if args.formats:
        s = CHART_STRINGS[args.lang]
        print(f"\n📋 {s['console_formats_header']}\n")
        for loader in LOADERS:
            exts = ", ".join(loader.EXTENSIONS)
            print(f"  [{loader.FORMAT_NAME}]  {exts}")
            print(f"  {loader.DESCRIPTION}\n")
        sys.exit(0)

    if args.configs:
        # Re-derive "everything except --configs and its file list" from
        # the raw argv, so those shared flags (e.g. --lang fr -n 500) can
        # be combined with each config file individually below. This
        # relies on --configs being spelled out in full (no abbreviation).
        argv = sys.argv[1:]
        idx = argv.index("--configs")
        shared_argv = argv[:idx] + argv[idx + 1 + len(args.configs):]
        for config_file in args.configs:
            config_args = parser.parse_args([f"@{config_file}"] + shared_argv)
            if config_args.output_prefix is None:
                config_args.output_prefix = Path(config_file).stem
            print(f"\n=== {config_file} ===")
            run_forecast(config_args, parser)
        return

    run_forecast(args, parser)
