"""Named-field extractors for FOMO API JSON.

Brain's LIVE free-cash input is the 'cash' key of GET /balances (see Brain rules).
This module does not call the network; pass the raw payload from api.balances()
(or a stub in tests). The exact /balances shape is not fully verified — cash()
looks for the specified 'cash' key first, then a few obvious aliases / nestings.
"""

CASH_KEY = "cash"
CASH_ALIASES = ("free_cash", "freeCash", "available_cash", "availableCash", "cashUsd", "cash_usd")
NESTED_OBJECTS = ("account", "balances", "data", "wallet", "portfolio")


class FieldsError(ValueError):
    """Balances payload has no usable cash field."""


def _as_number(value, label):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            raise FieldsError(f"{label} is not a number: {value!r}")
    return None


def _from_mapping(d, keys):
    for k in keys:
        if k in d and d[k] is not None:
            n = _as_number(d[k], k)
            if n is not None:
                return n
    return None


def cash(balances_raw):
    """Return the USD cash figure from a /balances payload. Raises FieldsError if absent."""
    if not isinstance(balances_raw, dict):
        raise FieldsError(f"/balances is not an object, cannot read '{CASH_KEY}': {type(balances_raw).__name__}")
    keys = (CASH_KEY,) + CASH_ALIASES
    n = _from_mapping(balances_raw, keys)
    if n is not None:
        return n
    for nest in NESTED_OBJECTS:
        inner = balances_raw.get(nest)
        if isinstance(inner, dict):
            n = _from_mapping(inner, keys)
            if n is not None:
                return n
    raise FieldsError(f"/balances has no '{CASH_KEY}' key")
