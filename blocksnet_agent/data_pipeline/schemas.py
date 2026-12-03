"""Strict subject fields; source and processing fields live only in audit."""
from decimal import Decimal, InvalidOperation
import pandas as pd

STRING_FIELDS = ("service_id", "service_type", "name", "address", "organization_id",
                 "object_role", "ownership", "normative_scope", "capacity_unit")
INTEGER_FIELDS = ("capacity", "design_capacity", "actual_headcount")
SERVICE_FIELDS = (*STRING_FIELDS, "is_children", *INTEGER_FIELDS, "geometry")


def missing(value) -> bool:
    return value is None or (pd.api.types.is_scalar(value) and bool(pd.isna(value)))


def text_value(value):
    if missing(value):
        return None
    if not isinstance(value, str):
        raise ValueError("expected a string")
    text = " ".join(value.split())
    return None if text.casefold() in ("", "null", "none", "nan", "н/д", "n/a") else text


def integer_value(value):
    if missing(value) or (isinstance(value, str) and text_value(value) is None):
        return None
    if isinstance(value, bool):
        raise ValueError("boolean is not a capacity")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("expected a non-negative integer, not a range or placeholder") from exc
    if not number.is_finite() or number < 0 or number != number.to_integral_value() or number > 2**63 - 1:
        raise ValueError("expected a finite non-negative int64")
    return int(number)


def boolean_value(value):
    if missing(value):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        value = value.strip().casefold()
        if value in ("true", "yes", "1"):
            return True
        if value in ("false", "no", "0"):
            return False
    raise ValueError("expected a boolean")


def typed_frame(records, crs):
    import geopandas as gpd
    frame = gpd.GeoDataFrame(records, columns=SERVICE_FIELDS, geometry="geometry", crs=crs)
    for field in STRING_FIELDS:
        frame[field] = frame[field].astype("string")
    for field in INTEGER_FIELDS:
        frame[field] = frame[field].astype("Int64")
    frame["is_children"] = frame["is_children"].astype("boolean")
    return frame
