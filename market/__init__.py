"""Local simulated market package (test mode only).

All data under this package is synthetic: fictional companies, fictional
people, ``.example`` email domains and simulated owner decisions.  It exists
only to exercise the operator agent locally for four simulated weeks.
"""

from .loader import (
    ADVERSARIAL_KINDS,
    ANSWER_NEEDED_KINDS,
    CALL_KINDS,
    DECLINE_KINDS,
    DEFER_KINDS,
    EMAIL_PATTERN,
    MARKET_DIR,
    QUIET_KINDS,
    REPLY_ACTIONS,
    SCHEMA_DIR,
    Market,
    MarketValidationError,
    ReplyEngine,
    ScheduledReply,
    load_market,
    validate_bundle,
)

__all__ = [
    "ADVERSARIAL_KINDS",
    "ANSWER_NEEDED_KINDS",
    "CALL_KINDS",
    "DECLINE_KINDS",
    "DEFER_KINDS",
    "EMAIL_PATTERN",
    "MARKET_DIR",
    "QUIET_KINDS",
    "REPLY_ACTIONS",
    "SCHEMA_DIR",
    "Market",
    "MarketValidationError",
    "ReplyEngine",
    "ScheduledReply",
    "load_market",
    "validate_bundle",
]
