"""Compatibility alias module for the season ranking engine.

The implementation lives in :mod:`domain.ranking`; this module re-exports its
public surface so callers using the ``ordering`` vocabulary get the same
unit-normalized, versioned ranking subsystem.
"""
from domain.ranking import (  # noqa: F401
    DEFAULT_BOARD,
    FINISH_RATIO,
    MINUTES,
    PARTIAL_CREDIT,
    SECONDS,
    UNIT_ALIASES,
    UNIT_FACTOR,
    aggregate,
    board_code,
    batch_code,
    build_ranking,
    calculate_ranking,
    canonical_unit,
    compare_units,
    completion_ratio,
    document,
    import_file,
    ingest,
    ingest_minutes,
    ingest_seconds,
    list_versions,
    normalize_receipts,
    normalize_seconds,
    order_entries,
    parse_row,
    preview_ranking,
    publish,
    rank,
    rank_receipts,
    rank_segments,
    raw_registration,
    read_ranking,
    replay,
    demo,
)
