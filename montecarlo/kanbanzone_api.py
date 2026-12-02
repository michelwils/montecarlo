"""
Fetch cards directly from the Kanban Zone Public API, as an
alternative to a manually exported CSV.

Cards are converted into rows shaped like a Kanban Zone CSV export and
written to a temporary CSV file, which KanbanZoneCSVLoader then reads
completely unchanged — this reuses all the existing parsing,
zero-week-filling, ALL_SCORES, and unplanned-work-exclusion logic
instead of duplicating it for a second data source.

API shape verified against a live board (2026-09-19); Kanban Zone's
own developer docs (docs.kanbanzone.io) are a JS-rendered site this
tool can't introspect automatically, so this is grounded in observed
responses rather than official reference documentation:

  GET {BASE_URL}/cards?board=...&page=...&count=...&includeArchived=...
  Auth: "Authorization: Basic base64(api_key)"
  Response: {"count", "totalAvailable", "cards": [...], "hasMore"}
  Each entry in "cards" is {"_id", "CardItem": {...}, "meta": {}} —
  the real fields live under "CardItem".
  CardItem fields used here: "doneAt" (ISO 8601 or null), "archivedAt"
  (ISO 8601 or null), "customFields" ([{"label", "value"}, ...] —
  labels have no "CF " prefix; that prefix is added by the CSV export
  itself, so it's reconstructed here for column-name compatibility).
  A checkbox-style custom field's "value" is a native JSON boolean,
  not the string "true" a CSV export would contain.

  Each card also carries "columnState", a normalized value assigned by
  Kanban Zone independent of that column's actual (freeform, per-board,
  possibly translated) title — confirmed via GET
  {BASE_URL}/boards/{{board}}/columns on two real boards (2026-09-19):
  "Backlog", "Start", "In Progress", "Buffer", "Done", "Archive".
  compute_board_target() uses this to derive a simulation target
  straight from cards currently on the board (see --include-todo/
  --include-wip/--include-backlog), instead of requiring it to be
  entered by hand. "Backlog" is deliberately excluded from
  --include-todo: it's an undated, not-yet-committed pool (e.g. ideas
  slated for some future session), unlike "Start" (committed, queued
  to begin soon) — see _TODO_STATES. It's opt-in via its own
  --include-backlog flag instead — see _BACKLOG_STATES.
"""
import base64
import csv
import hashlib
import json
import os
import tempfile
import time
import urllib.error
import urllib.request

from .constants import ALL_SCORES, SIZE_TIERS
from .loaders import OWNER_KEYS, _SIZE_COLUMNS, _get_field, _is_unplanned, card_owner_labels

BASE_URL = "https://integrations.kanbanzone.io/v1"
PAGE_SIZE = 100
REQUEST_TIMEOUT = 20

# Kanban Zone's own normalized column states (see module docstring).
# "To Do" = committed and queued to start soon ("Start" only — "Backlog"
# is an uncommitted pool, not yet scheduled work, so it's excluded);
# "Backlog" = that uncommitted pool, opt-in via --include-backlog;
# "WIP" = work already underway.
_TODO_STATES = {"Start"}
_BACKLOG_STATES = {"Backlog"}
_WIP_STATES = {"In Progress", "Buffer"}


class KanbanZoneAPIError(Exception):
    """Raised when the Kanban Zone API call fails or returns an unexpected shape."""


def _auth_header(api_key: str) -> str:
    encoded = base64.b64encode(api_key.encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


def fetch_cards(board: str, api_key: str, include_archived: bool = False) -> list[dict]:
    """
    Fetch every card on `board`, following pagination via the
    response's "hasMore" flag. Returns the list of CardItem dicts,
    already unwrapped from the API's {_id, CardItem, meta} envelope.
    """
    headers = {"Authorization": _auth_header(api_key), "Accept": "application/json"}
    cards: list[dict] = []
    page = 1
    while True:
        params = (
            f"board={board}&page={page}&count={PAGE_SIZE}"
            f"&includeArchived={'true' if include_archived else 'false'}"
        )
        req = urllib.request.Request(f"{BASE_URL}/cards?{params}", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                body = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise KanbanZoneAPIError(
                    "Kanban Zone API authentication failed — check the API key."
                ) from e
            raise KanbanZoneAPIError(
                f"Kanban Zone API returned HTTP {e.code}: {e.reason}"
            ) from e
        except urllib.error.URLError as e:
            raise KanbanZoneAPIError(f"Could not reach the Kanban Zone API: {e.reason}") from e

        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            raise KanbanZoneAPIError(
                "Kanban Zone API returned an unexpected (non-JSON) response."
            ) from e

        for wrapper in data.get("cards", []):
            item = wrapper.get("CardItem")
            if item is None:
                raise KanbanZoneAPIError(
                    "Unexpected card shape from the Kanban Zone API "
                    "(missing 'CardItem') — the API may have changed."
                )
            cards.append(item)

        if not data.get("hasMore"):
            break
        page += 1

    return cards


def _cache_path(cache_dir: str, board: str, include_archived: bool) -> str:
    # Hashed so a board id never has to be a valid filename. The API key
    # is deliberately not part of the name or the contents.
    digest = hashlib.sha256(board.encode("utf-8")).hexdigest()[:16]
    suffix = "archived" if include_archived else "active"
    return os.path.join(cache_dir, f"cards_{digest}_{suffix}.json")


def _read_cache(path: str, ttl_seconds: float) -> tuple[list[dict], float] | None:
    """Return (cards, age_seconds) from a fresh cache file, else None (missing, stale, corrupt)."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        age = time.time() - float(data["fetched_at"])
        cards = data["cards"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(cards, list) or age < 0 or age > ttl_seconds:
        return None
    return cards, age


def _write_cache(path: str, cards: list[dict]) -> None:
    """Best-effort atomic write; a cache that can't be written is just skipped."""
    tmp = f"{path}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"fetched_at": time.time(), "cards": cards}, f)
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def fetch_cards_cached(
    board: str,
    api_key: str,
    include_archived: bool = False,
    *,
    cache_dir: str,
    ttl_minutes: float,
    refresh: bool = False,
    fetch=fetch_cards,
) -> tuple[list[dict], float | None]:
    """
    fetch_cards() behind a small on-disk cache, keyed by board and
    include_archived. Returns (cards, cache_age_seconds); the age is None
    when the cards were just fetched from the API.

    ttl_minutes <= 0 disables the cache entirely (no read, no write).
    refresh skips the read but still rewrites the cache with fresh data.
    """
    if ttl_minutes <= 0:
        return fetch(board, api_key, include_archived=include_archived), None
    path = _cache_path(cache_dir, board, include_archived)
    if not refresh:
        hit = _read_cache(path, ttl_minutes * 60)
        if hit is not None:
            return hit
    cards = fetch(board, api_key, include_archived=include_archived)
    _write_cache(path, cards)
    return cards, None


def cards_to_csv_rows(cards: list[dict]) -> list[dict[str, str]]:
    """
    Adapt raw CardItem dicts into rows shaped like a Kanban Zone CSV
    export: {"Done At": ..., "Owners": ..., "CF <Label>": ...}. Only
    completion date, owners (for --owners/--xowners) and custom fields
    are carried over — title, description, etc. are not needed for
    throughput and are dropped here.
    """
    rows = []
    for card in cards:
        done_at = card.get("doneAt")
        row: dict[str, str] = {
            "Done At": done_at[:10] if done_at else "",
            "Owners": ", ".join(card_owner_labels(card, OWNER_KEYS)),
        }
        row.update(_custom_fields(card))
        rows.append(row)
    return rows


def write_cards_as_csv(cards: list[dict]) -> str:
    """
    Write cards_to_csv_rows(cards) to a new temporary CSV file and
    return its path. The caller is responsible for deleting it once
    done (it isn't cleaned up automatically).
    """
    rows = cards_to_csv_rows(cards)

    fieldnames: list[str] = ["Done At", "Owners"]
    seen = set(fieldnames)
    for row in rows:
        for key in row:
            if key not in seen:
                seen.add(key)
                fieldnames.append(key)

    fd, path = tempfile.mkstemp(suffix=".csv", prefix="kanbanzone_api_")
    with open(fd, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return path


def _custom_fields(card: dict) -> dict[str, str]:
    """The card's custom fields as CSV-export columns: {"CF <Label>": value}."""
    row: dict[str, str] = {}
    for cf in card.get("customFields") or []:
        label = (cf.get("label") or "").strip()
        if label:
            value = cf.get("value")
            row[f"CF {label}"] = "" if value is None else str(value)
    return row


def _card_size(card: dict) -> str:
    """The card's CF Size/CF Envergure value, or "" if it has none."""
    return _get_field(_custom_fields(card), _SIZE_COLUMNS)


def _card_size_points(card: dict, uniform_size: float | None) -> float | None:
    """
    Points for one card, or None if it can't be sized: no CF Size/CF
    Envergure value and no uniform_size override — same rule
    KanbanZoneCSVLoader applies to throughput.
    """
    if uniform_size is not None:
        return uniform_size
    return ALL_SCORES.get(_card_size(card))


def _board_cards_in(cards: list[dict], states: set[str]) -> list[dict]:
    """Non-archived cards whose columnState is one of `states`."""
    return [
        card for card in cards
        if not card.get("archivedAt") and card.get("columnState") in states
    ]


def _active_cards_in(cards: list[dict], states: set[str]) -> list[dict]:
    """
    _board_cards_in(), minus unplanned cards (CF Prioritaire/CF Exception).
    The history leaves their throughput out, so it already nets out the
    usual load of unplanned work; counting the ones on the board in the
    target too would charge for them twice.
    """
    return [
        card for card in _board_cards_in(cards, states)
        if not _is_unplanned(_custom_fields(card))
    ]


def _requested_states(include_todo: bool, include_wip: bool, include_backlog: bool) -> set[str]:
    states: set[str] = set()
    if include_todo:
        states |= _TODO_STATES
    if include_wip:
        states |= _WIP_STATES
    if include_backlog:
        states |= _BACKLOG_STATES
    return states


def count_unplanned_board_cards(
    cards: list[dict],
    include_todo: bool,
    include_wip: bool,
    include_backlog: bool = False,
) -> int:
    """Cards in the requested states left out of the target as unplanned work."""
    states = _requested_states(include_todo, include_wip, include_backlog)
    return sum(
        1 for card in _board_cards_in(cards, states)
        if _is_unplanned(_custom_fields(card))
    )


def compute_board_target(
    cards: list[dict],
    include_todo: bool,
    include_wip: bool,
    uniform_size: float | None = None,
    include_backlog: bool = False,
) -> dict[str, tuple[float, int, int]]:
    """
    Sum the point value of cards currently sitting in matching column
    states, as an alternative to entering -t/-s/-m/-l/-x/-p by hand.

    include_todo matches "Start" (committed, queued to begin soon —
    "Backlog" is deliberately excluded, see module docstring);
    include_wip matches "In Progress"/"Buffer" (work already underway);
    include_backlog matches "Backlog" (uncommitted pool, opt-in) — see
    _TODO_STATES/_WIP_STATES/_BACKLOG_STATES.

    Returns {"todo"|"wip"|"backlog": (points, matched_cards, skipped_cards)},
    with only the requested categories present. skipped_cards counts
    cards in a matching state that couldn't be sized (see
    _card_size_points) — they're excluded from points.

    Unplanned cards (CF Prioritaire/CF Exception) are excluded too, and
    not counted in skipped_cards — see _active_cards_in() and
    count_unplanned_board_cards().

    A card with "archivedAt" set is always excluded here, even if its
    columnState happens to be a to-do/WIP one — --include-archived (used
    to fetch it in the first place) is meant to widen the historical
    throughput to completed-but-archived cards, not to count cards that
    were archived (e.g. cancelled) while still queued or in progress.
    """
    result: dict[str, tuple[float, int, int]] = {}
    for key, states, wanted in (
        ("todo", _TODO_STATES, include_todo),
        ("wip", _WIP_STATES, include_wip),
        ("backlog", _BACKLOG_STATES, include_backlog),
    ):
        if not wanted:
            continue
        points = 0.0
        matched = 0
        skipped = 0
        for card in _active_cards_in(cards, states):
            card_points = _card_size_points(card, uniform_size)
            if card_points is None:
                skipped += 1
                continue
            points += card_points
            matched += 1
        result[key] = (points, matched, skipped)
    return result


def count_board_sizes(
    cards: list[dict],
    include_todo: bool,
    include_wip: bool,
    include_backlog: bool = False,
) -> dict[str, int]:
    """
    Count the cards compute_board_target() would size, per canonical
    SCORES tier ("Small", "Medium"...), across the requested to-do/WIP/
    backlog categories combined — so the chart can show the target's mix by
    size instead of a bare point total. Cards with no recognizable
    size are left out, as they are from the points.
    """
    states = _requested_states(include_todo, include_wip, include_backlog)
    counts: dict[str, int] = {}
    for card in _active_cards_in(cards, states):
        tier = SIZE_TIERS.get(_card_size(card))
        if tier is not None:
            counts[tier] = counts.get(tier, 0) + 1
    return counts


def wip_done_points(board_wip: tuple[float, int, int] | None, progress_pct: float) -> float:
    """
    Points of the board's WIP cards already done, given their estimated
    average progress (--wip-progress): taken off the target, so only the
    remaining share of in-progress work is simulated.
    """
    if board_wip is None or not progress_pct:
        return 0.0
    return round(board_wip[0] * progress_pct / 100, 2)
