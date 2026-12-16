"""Evidence-backed attribute updates and explicit territorial selection rules.

Source interpretation and official status remain the research client's
responsibility. Literal checks never certify semantic truth or model readiness.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_FLOOR
from hashlib import sha256
import json
import re
from typing import Literal
import unicodedata

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

from .registry import service_registry
from . import SCHEMA_VERSION
from .schemas import SERVICE_FIELDS, missing, typed_frame


class Attributes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ownership: Literal["public", "private", "other"] | None = None
    normative_scope: Literal["local_normative", "specialized", "commercial", "citywide_federal"] | None = None
    is_children: StrictBool | None = None
    is_active: StrictBool | None = None
    organization_id: str | None = Field(default=None, min_length=1)


class Capacity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    metric: Literal["capacity", "design_capacity", "actual_headcount"] = "capacity"
    unit: str
    method: Literal["source", "estimate"] = "source"
    value: StrictInt | None = Field(default=None, ge=0, le=2**63 - 1)
    formula: Literal["school_classes", "clinic_doctors"] | None = None
    inputs: dict[str, StrictInt] = Field(default_factory=dict)
    scope: Literal["object", "organization"] = "object"


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_id: str = Field(min_length=1)
    document_id: str = Field(min_length=1)
    identity_name: str = Field(min_length=1)
    identity_address: str = Field(min_length=1)
    city: str = Field(min_length=1)
    district: str = Field(min_length=1)
    geometry_identity_confirmed: Literal[True]
    observed_on: date
    excerpt: str = Field(min_length=10, max_length=4000)
    page: StrictInt | None = Field(default=None, ge=1, le=20)
    attributes: Attributes | None = None
    capacity: Capacity | None = None
    replace_existing: StrictBool = False

    @field_validator("geometry_identity_confirmed", mode="before")
    @classmethod
    def explicit_identity(cls, value):
        if value is not True:
            raise ValueError("geometry_identity_confirmed must be the boolean true")
        return value


def normal(value):
    return " ".join(re.sub(r"[^\w]+", " ", unicodedata.normalize("NFKC", str(value)).casefold().replace("ё", "е")).split())


def _contains(text, phrase):
    return bool(normal(phrase)) and (" " + normal(phrase) + " ") in (" " + normal(text) + " ")


def _numbers(text):
    text = unicodedata.normalize("NFKC", text)
    return {int(re.sub(r"\s", "", value)) for value in re.findall(r"(?<!\d)\d+(?:[ \u00a0]\d{3})*(?!\d)", text)}


def validate_layer(layer, profile):
    if set(layer.columns) != set(SERVICE_FIELDS) or layer.crs is None:
        raise ValueError("use a prepared subject layer with the complete service schema and CRS")
    if layer["service_id"].isna().any() or not layer["service_id"].is_unique:
        raise ValueError("service_id must be unique and non-null")
    if not layer["service_type"].isin(service_registry(profile)).all():
        raise ValueError("source categories do not belong to the requested profile")


def enrichment_tasks(layer, city, district, profile="core", previous=None, as_of=None, max_age_days=366):
    validate_layer(layer, profile)
    if not normal(city) or not normal(district):
        raise ValueError("city and district are required geographic anchors")
    registry = service_registry(profile)
    if not 0 <= max_age_days <= 3650:
        raise ValueError("max_age_days must be between 0 and 3650")
    if previous and (normal(previous["city"]) != normal(city) or normal(previous["district"]) != normal(district)):
        raise ValueError("an enriched source cannot be researched under a different geographic context")
    effective_date = date.fromisoformat(as_of) if isinstance(as_of, str) else as_of or date.today()
    verified = (previous or {}).get("verified_attributes", {})
    tasks = []
    for row in layer.sort_values("service_id").to_dict("records"):
        fields = [field for field in ("name", "address") if missing(row[field])]
        origins = (previous or {}).get("field_provenance", {}).get(row["service_id"], {})
        facts = {key: value for key, value in verified.get(row["service_id"], {}).items()
                 if origins.get(key, {}).get("observed_on") and
                 0 <= (effective_date - date.fromisoformat(origins[key]["observed_on"])).days <= max_age_days}
        fields.extend(field for field in ("ownership", "normative_scope", "is_active") if field not in facts)
        if registry[row["service_type"]].capacity_requirement != "none" and (
                "capacity" not in facts or origins.get("capacity", {}).get("method") != "source"):
            fields.append("capacity")
        if not fields:
            continue
        name = registry[row["service_type"]].name_ru if missing(row["name"]) else str(row["name"])
        address = "" if missing(row["address"]) else str(row["address"])
        anchor = f'"{name}" "{city}" "{district}" {address}'.strip()
        tasks.append({"service_id": row["service_id"], "service_type": row["service_type"],
                      "identity_required": bool(set(fields) & {"name", "address"}), "missing_fields": fields,
                      "city": city, "district": district, "name": name, "address": address or None,
                      "expected_unit": registry[row["service_type"]].capacity_unit,
                      "queries": [anchor + " официальный сайт", anchor + " проектная мощность вместимость",
                                  anchor + " численность обучающихся самообследование", anchor + " site:bus.gov.ru"],
                      "source_priority": ["institution", "public_registry", "authority_publication", "explicit_estimate"]})
    return tasks


ALLOWED_POLICIES = ("strict", "estimate_lower", "estimate_upper", "hybrid_median", "hybrid_calibrated")
_NON_STRICT_METHODS = ("estimate", "allocation", "ml_imputed", "calibrated_imputed")


def _capacity_updates(claim, kind, excerpt, policy):
    units = {"places": ("мест", "места", "место"), "beds": ("коек", "койки", "койко"),
             "visits_per_shift": ("посещений в смену", "п см"), "spectator_seats": ("зрительских мест",),
             "parking_spaces": ("машиномест", "машино мест"), "people": ("обучающихся", "студентов", "человек", "воспитанников")}
    expected = "people" if claim.metric == "actual_headcount" else kind.capacity_unit
    if claim.unit != expected or expected is None:
        raise ValueError(f"incompatible metric unit; expected {expected}")
    education = {"school", "kindergarten", "college", "university"}
    if claim.metric != "capacity" and kind.name not in education:
        raise ValueError("design_capacity and actual_headcount currently apply to education only")
    if claim.method == "source":
        if claim.value is None or claim.formula is not None or claim.inputs:
            raise ValueError("source capacity needs one integer value and no estimate formula")
        if claim.value not in _numbers(excerpt) or not any(normal(unit) in normal(excerpt) for unit in units[expected]):
            raise ValueError("quoted text does not contain the capacity value and compatible unit")
        number = r"\s*".join(str(claim.value))
        if re.search(rf"(?:[<>≤≥~≈]|(?<!\w)[-−–]|около|от)\s*{number}(?!\d)|(?<!\d){number}\s*[-–—]\s*\d|\d\s*[-–—]\s*{number}(?!\d)", excerpt, re.I):
            raise ValueError("a range, bound or approximate value is not an exact source capacity")
        selected, bounds = claim.value, None
    else:
        if claim.value is not None or claim.metric == "actual_headcount":
            raise ValueError("estimates must use a supported formula, not a supplied exact value")
        if claim.formula == "school_classes" and kind.name == "school" and set(claim.inputs) == {"classes"}:
            count = claim.inputs["classes"]
            if not 1 <= count <= 100 or count not in _numbers(excerpt):
                raise ValueError("first-year class count must be quoted and between 1 and 100")
            bounds = [count * 25 * 11, count * 25 * 11]
        elif claim.formula == "clinic_doctors" and kind.name == "polyclinic" and set(claim.inputs) == {"doctors"}:
            count = claim.inputs["doctors"]
            if not 1 <= count <= 10000 or count not in _numbers(excerpt):
                raise ValueError("doctor count must be quoted and between 1 and 10000")
            bounds = [count * 5, count * 7]
        else:
            raise ValueError("unsupported estimate formula/category or inputs")
        if policy == "strict":
            selected = None
        elif policy == "estimate_lower":
            selected = bounds[0]
        elif policy == "estimate_upper":
            selected = bounds[1]
        else:
            selected = int(round((bounds[0] + bounds[1]) / 2))
    updates = {}
    if selected is not None:
        updates[claim.metric] = selected
        if claim.metric != "actual_headcount":
            updates.update(capacity=selected, capacity_unit=expected)
    return updates, bounds


def eligibility(layer, verified, city, ruleset="generic"):
    if ruleset not in ("generic", "spb_2026"):
        raise ValueError("ruleset must be generic or spb_2026")
    if ruleset == "spb_2026" and normal(city) not in ("санкт петербург", "saint petersburg"):
        raise ValueError("spb_2026 rules may only be applied to Saint Petersburg")
    public_only = {"kindergarten", "school", "college", "university", "museum", "theatre", "polyclinic"}
    decisions = []
    for row in layer.to_dict("records"):
        facts = verified.get(row["service_id"], {})
        status, reason = "include", "classified_from_evidence"
        if facts.get("is_active") is False:
            status, reason = "exclude", "inactive"
        elif facts.get("is_active") is not True:
            status, reason = "review", "active_status_unverified"
        elif ruleset == "spb_2026" and row["service_type"] in public_only:
            if facts.get("ownership") is None:
                status, reason = "review", "ownership_unverified"
            elif facts["ownership"] != "public":
                status, reason = "exclude", "nonpublic_in_public_profile"
            elif row["service_type"] == "school" and facts.get("normative_scope") == "specialized":
                status, reason = "exclude", "specialized_school"
        if status == "include" and row["service_type"] in public_only and facts.get("normative_scope") is None:
            status, reason = "review", "normative_scope_unverified"
        decisions.append({"service_id": row["service_id"], "decision": status, "reason": reason})
    return decisions


def apply_evidence(layer, claims, documents, city, district, profile="core", policy="strict", ruleset="generic",
                   as_of=None, max_age_days=366, previous=None, _organization_total=False, preparation=None):
    validate_layer(layer, profile)
    if policy not in ALLOWED_POLICIES:
        raise ValueError(
            "policy must be strict, estimate_lower, estimate_upper, hybrid_median or hybrid_calibrated"
        )
    if not normal(city) or not normal(district) or not 0 <= max_age_days <= 3650:
        raise ValueError("city, district and a max_age_days between 0 and 3650 are required")
    if previous and (normal(previous["city"]) != normal(city) or normal(previous["district"]) != normal(district)):
        raise ValueError("an enriched source cannot be reused under a different geographic context")
    as_of = date.fromisoformat(as_of) if isinstance(as_of, str) else as_of or date.today()
    registry = service_registry(profile)
    rows = {row["service_id"]: {key: None if missing(value) else value for key, value in row.items()}
            for row in layer.to_dict("records")}
    accepted, rejected, proposals = [], [], []
    verified = json.loads(json.dumps((previous or {}).get("verified_attributes", {})))
    provenance = json.loads(json.dumps((previous or {}).get("field_provenance", {})))
    for sid, fields in provenance.items():
        for field, origin in fields.items():
            observed = origin.get("observed_on")
            if observed is not None and not 0 <= (as_of - date.fromisoformat(observed)).days <= max_age_days:
                verified.get(sid, {}).pop(field, None)
                if sid in rows and field in ("capacity", "design_capacity", "actual_headcount"):
                    rows[sid][field] = None
    if policy == "strict":
        for sid, fields in provenance.items():
            for field, origin in fields.items():
                if sid in rows and field in rows[sid] and origin.get("method") in _NON_STRICT_METHODS:
                    rows[sid][field] = None
                    verified.get(sid, {}).pop(field, None)
            if sid in rows and rows[sid]["capacity"] is None:
                rows[sid]["capacity_unit"] = None
    for raw in claims:
        try:
            claim = Evidence.model_validate(raw)
            if claim.service_id not in rows:
                raise ValueError("service_id is not in the source layer")
            row, doc = rows[claim.service_id], documents[claim.document_id]
            if doc.get("needs_ocr") or doc.get("needs_rendering"):
                raise ValueError("document requires OCR or rendering")
            if not _contains(doc["text"], claim.excerpt):
                raise ValueError("excerpt is not present in the stored document")
            if claim.page is not None and doc["origin"] == "fetched":
                pages = doc["text"].split("\f")
                if (doc["content_type"] != "application/pdf" or claim.page > len(pages)
                        or not _contains(pages[claim.page - 1], claim.excerpt)):
                    raise ValueError("excerpt is not present on the specified PDF page")
            if normal(claim.city) != normal(city) or normal(claim.district) != normal(district):
                raise ValueError("evidence geographic context differs from requested territory")
            for field, value in (("name", claim.identity_name), ("address", claim.identity_address)):
                if row[field] is not None and normal(row[field]) != normal(value):
                    raise ValueError(f"object {field} does not match evidence identity")
            for anchor in (claim.identity_name, claim.identity_address, city, district):
                if not _contains(doc["text"], anchor):
                    raise ValueError("document does not contain all identity/geographic anchors")
            age = (as_of - claim.observed_on).days
            if not 0 <= age <= max_age_days:
                raise ValueError("evidence date is future or older than permitted max_age_days")
            updates = {"name": claim.identity_name, "address": claim.identity_address}
            attrs = claim.attributes.model_dump(exclude_none=True) if claim.attributes else {}
            updates.update({k: v for k, v in attrs.items() if k != "is_active"})
            bounds = None
            if claim.capacity:
                if claim.capacity.scope == "organization" and not _organization_total:
                    raise ValueError("use organization allocation instead of copying an institution total into an object")
                if claim.capacity.scope == "object" and not _contains(claim.excerpt, claim.identity_address):
                    raise ValueError("object capacity excerpt must identify the physical address")
                capacity, bounds = _capacity_updates(claim.capacity, registry[row["service_type"]], claim.excerpt, policy)
                updates.update(capacity)
            if not claim.attributes and not claim.capacity:
                raise ValueError("evidence must provide classification attributes or capacity")
            for key, value in updates.items():
                if row[key] is not None and row[key] != value and not claim.replace_existing:
                    raise ValueError(f"existing {key} differs; explicit replace_existing is required")
            dump = claim.model_dump(mode="json")
            proposals.append({"evidence_id": "ev_" + sha256(json.dumps(dump, sort_keys=True).encode()).hexdigest()[:24],
                              "claim": dump, "updates": updates, "attributes": attrs, "estimate_bounds": bounds,
                              "source_url": doc["url"], "source_text_sha256": doc["text_sha256"],
                              "document_origin": doc["origin"], "authority_verified": False})
        except (ValueError, KeyError, TypeError) as exc:
            rejected.append({"service_id": raw.get("service_id") if isinstance(raw, dict) else None, "reason": str(exc), "claim": raw})
    conflicts = set()
    values = {}
    for proposal in proposals:
        sid = proposal["claim"]["service_id"]
        for field, value in {**proposal["updates"], **proposal["attributes"]}.items():
            values.setdefault((sid, field), set()).add(json.dumps(value))
    conflicts = {key for key, choices in values.items() if len(choices) > 1}
    shared_quotes = {}
    for proposal in proposals:
        claim = proposal["claim"]
        cap = claim.get("capacity")
        if cap and cap["method"] == "source" and cap["scope"] == "object":
            key = (claim["document_id"], normal(claim["excerpt"]), cap["value"], cap["unit"])
            shared_quotes.setdefault(key, set()).add(claim["service_id"])
    repeated_objects = set().union(*(ids for ids in shared_quotes.values() if len(ids) > 1)) if shared_quotes else set()
    for proposal in proposals:
        sid = proposal["claim"]["service_id"]
        if sid in repeated_objects or any((sid, key) in conflicts for key in {**proposal["updates"], **proposal["attributes"]}):
            rejected.append({"service_id": sid, "reason": "conflicting evidence in batch", "evidence_id": proposal["evidence_id"]})
            continue
        proposal["before"] = {key: rows[sid][key] for key in proposal["updates"]}
        rows[sid].update(proposal["updates"])
        verified.setdefault(sid, {}).update(proposal["attributes"])
        verified[sid].update({key: value for key, value in proposal["updates"].items() if key in ("capacity", "design_capacity", "actual_headcount")})
        method = (proposal["claim"].get("capacity") or {}).get("method", "source")
        for field in {**proposal["updates"], **proposal["attributes"]}:
            provenance.setdefault(sid, {})[field] = {"evidence_id": proposal["evidence_id"],
                                                     "observed_on": proposal["claim"]["observed_on"],
                                                     "method": method if field in ("capacity", "capacity_unit", "design_capacity", "actual_headcount") else "source"}
        accepted.append(proposal)
    result = typed_frame([rows[sid] for sid in sorted(rows)], layer.crs)
    decisions = eligibility(result, verified, city, ruleset)
    preparation = preparation or (previous or {}).get("preparation")
    unresolved = set()
    if preparation:
        source_ids = {}
        for link in preparation.get("lineage", []):
            for rid in link["record_ids"]:
                source_ids.setdefault(rid, set()).add(link["service_id"])
        for event in preparation.get("events", []):
            if event["code"] not in {"point_absorbed", "duplicate_removed", "geometry_repaired", "block_boundary_assignment"}:
                unresolved.update(event.get("candidate_service_ids", []))
                if event.get("service_id"):
                    unresolved.add(event["service_id"])
                for rid in event.get("record_ids", []):
                    unresolved.update(source_ids.get(rid, set()))
        for decision in decisions:
            if decision["service_id"] in unresolved and decision["decision"] == "include":
                decision.update(decision="review", reason="unresolved_preparation")
    incomplete = [sid for sid, row in rows.items() if registry[row["service_type"]].capacity_requirement == "required"
                  and (row["capacity"] is None or "capacity" not in verified.get(sid, {}))]
    report = {"status": "partial" if rejected or incomplete or any(d["decision"] == "review" for d in decisions) else "ok",
              "schema_version": SCHEMA_VERSION, "enrichment_version": 1,
              "profile": profile, "city": city, "district": district, "policy": policy, "ruleset": ruleset,
              "as_of": as_of.isoformat(), "max_age_days": max_age_days, "accepted": accepted, "rejected": rejected,
              "decisions": decisions, "verified_attributes": verified,
              "field_provenance": provenance, "missing_or_unverified_capacity": incomplete,
              "preparation": preparation,
              "history": list((previous or {}).get("history", [])) + list((previous or {}).get("accepted", [])),
              "documents": {key: value for key, value in documents.items() if key in (previous or {}).get("documents", {})
                            or any(isinstance(raw, dict) and raw.get("document_id") == key for raw in claims)},
              "allocations": list((previous or {}).get("allocations", [])), "provision_ready": False,
              "limitations": ["Document interpretation and official authority are asserted by the research client.",
                              "Literal matching is not semantic verification. Readiness requires model-level checks."]}
    return result, report


def allocate_total(total, members):
    """Largest-remainder allocation including outside campuses and fixed values."""
    if isinstance(total, bool) or not isinstance(total, int) or not 0 <= total <= 2**63 - 1:
        raise ValueError("total must be a non-negative int64")
    if not members or len({m["campus_id"] for m in members}) != len(members):
        raise ValueError("campus IDs must be unique and nonempty")
    result, weights = {}, {}
    for member in members:
        if member.get("known_capacity") is not None:
            value = member["known_capacity"]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("known campus capacity must be a non-negative integer")
            result[member["campus_id"]] = value
        else:
            weight = Decimal(str(member.get("weight", 1)))
            if not weight.is_finite() or weight <= 0:
                raise ValueError("allocation weight must be positive and finite")
            weights[member["campus_id"]] = weight
    remaining = total - sum(result.values())
    if remaining < 0 or (not weights and remaining != 0):
        raise ValueError("campus capacities are inconsistent with the organization total")
    if weights:
        shares = {key: Decimal(remaining) * weight / sum(weights.values()) for key, weight in weights.items()}
        rounded = {key: int(value.to_integral_value(rounding=ROUND_FLOOR)) for key, value in shares.items()}
        for key in sorted(shares, key=lambda key: (-(shares[key] - rounded[key]), key))[:remaining - sum(rounded.values())]:
            rounded[key] += 1
        result.update(rounded)
    assert sum(result.values()) == total
    return result


class Campus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    campus_id: str = Field(min_length=1)
    service_id: str | None = None
    address: str = Field(min_length=1)
    weight: float = Field(default=1, gt=0, allow_inf_nan=False, strict=True)
    known_capacity: StrictInt | None = Field(default=None, ge=0)


class OrganizationTotal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    organization_id: str = Field(min_length=1)
    document_id: str
    city: str
    district: str
    observed_on: date
    excerpt: str = Field(min_length=10, max_length=4000)
    total: StrictInt = Field(ge=0, le=2**63 - 1)
    unit: str
    all_campuses_known: Literal[True]
    members: list[Campus] = Field(min_length=1, max_length=500)

    @field_validator("all_campuses_known", mode="before")
    @classmethod
    def explicit_complete_set(cls, value):
        if value is not True:
            raise ValueError("all_campuses_known must be the boolean true")
        return value


def distribute_capacity(layer, allocation, documents, city, district, profile="core", policy="strict",
                        ruleset="generic", as_of=None, max_age_days=366, previous=None):
    claim = OrganizationTotal.model_validate(allocation)
    members = claim.members
    internal = [m for m in members if m.service_id is not None]
    if not internal or len({m.service_id for m in internal}) != len(internal):
        raise ValueError("allocation needs distinct internal service IDs")
    if len({normal(m.address) for m in members}) != len(members):
        raise ValueError("campus addresses must be distinct; shared-address buildings require review")
    lookup = layer.set_index("service_id")
    if any(m.service_id not in lookup.index for m in internal):
        raise ValueError("allocation contains unknown internal service IDs")
    first = lookup.loc[internal[0].service_id]
    if any(lookup.loc[m.service_id, "service_type"] != first.service_type for m in internal):
        raise ValueError("organization allocation must use one service category")
    same_org = layer[(layer.organization_id == claim.organization_id) & (layer.service_type == first.service_type)]
    if set(same_org.service_id) != {m.service_id for m in internal}:
        raise ValueError("members must include every known local campus of the organization/category")
    facts = (previous or {}).get("verified_attributes", {})
    effective_date = date.fromisoformat(as_of) if isinstance(as_of, str) else as_of or date.today()
    def current_provenance(sid, field):
        origin = (previous or {}).get("field_provenance", {}).get(sid, {}).get(field, {})
        observed = origin.get("observed_on")
        return bool(observed) and 0 <= (effective_date - date.fromisoformat(observed)).days <= max_age_days
    for member in internal:
        if (facts.get(member.service_id, {}).get("organization_id") != claim.organization_id
                or not current_provenance(member.service_id, "organization_id")):
            raise ValueError("campus organization must first be supported by evidence")
        if normal(lookup.loc[member.service_id, "address"]) != normal(member.address):
            raise ValueError("campus address does not match its service")
        existing = lookup.loc[member.service_id, "capacity"]
        if member.known_capacity is not None:
            if (missing(existing) or existing != member.known_capacity or
                    (previous or {}).get("field_provenance", {}).get(member.service_id, {}).get("capacity", {}).get("method") != "source"
                    or not current_provenance(member.service_id, "capacity")):
                raise ValueError("fixed campus capacity must match a source-backed existing value")
        elif not missing(existing) and (previous or {}).get("field_provenance", {}).get(member.service_id, {}).get("capacity", {}).get("method") != "allocation":
            raise ValueError("existing campus capacity must be declared as a fixed known value")
    doc = documents[claim.document_id]
    if any(not _contains(doc["text"], m.address) for m in members):
        raise ValueError("document must identify all campuses, including those outside the territory")
    validation = {"service_id": internal[0].service_id, "document_id": claim.document_id,
                  "identity_name": first["name"], "identity_address": internal[0].address,
                  "city": claim.city, "district": claim.district, "geometry_identity_confirmed": True,
                  "observed_on": claim.observed_on.isoformat(), "excerpt": claim.excerpt,
                  "capacity": {"value": claim.total, "unit": claim.unit, "scope": "organization"}, "replace_existing": True}
    _, checked = apply_evidence(layer, [validation], documents, city, district, profile, "strict", ruleset,
                                as_of, max_age_days, previous, _organization_total=True)
    if checked["rejected"]:
        raise ValueError(checked["rejected"][0]["reason"])
    result, report = apply_evidence(layer, [], documents, city, district, profile, policy, ruleset,
                                    as_of, max_age_days, previous)
    values = allocate_total(claim.total, [m.model_dump() for m in members])
    report["allocations"] = list((previous or {}).get("allocations", [])) + [{
        "claim": claim.model_dump(mode="json"), "values": values, "method": "allocation",
        "source_url": doc["url"], "source_text_sha256": doc["text_sha256"],
        "complete_campus_set_asserted_by_client": True, "applied": policy != "strict"}]
    report["documents"][claim.document_id] = doc
    if policy != "strict":
        for member in internal:
            sid = member.service_id
            if member.known_capacity is not None:
                continue
            result.loc[result.service_id == sid, "capacity"] = values[member.campus_id]
            result.loc[result.service_id == sid, "capacity_unit"] = claim.unit
            report["verified_attributes"].setdefault(sid, {})["capacity"] = values[member.campus_id]
            report["field_provenance"].setdefault(sid, {})["capacity"] = {
                "method": "allocation", "document_id": claim.document_id, "observed_on": claim.observed_on.isoformat()}
    capacities = result.set_index("service_id")["capacity"]
    report["missing_or_unverified_capacity"] = [sid for sid in report["missing_or_unverified_capacity"]
        if missing(capacities.loc[sid]) or "capacity" not in report["verified_attributes"].get(sid, {})]
    report["status"] = "partial" if (report["rejected"] or report["missing_or_unverified_capacity"]
                                      or any(d["decision"] == "review" for d in report["decisions"])) else "ok"
    return result, report
