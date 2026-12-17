"""Track A batch orchestrator: web search -> document fetch -> extract -> Sanity-Check."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from math import isfinite
import json
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

import geopandas as gpd
import pandas as pd

from ..enrichment import allocate_total, normal
from ..registry import service_registry
from ..sanity import check_capacity_sanity
from ..schemas import missing
from .cache import WebCache
from .entity_normalizer import normalize_entity
from .extractors import ExtractedCandidate, confirms_one_campus, extract_candidates_from_document
from .parsers import build_sveden_probe_urls, fetch_rich_document, select_pdf_links
from .registries import BusGovRegistry, WikipediaRuRegistry
from .search import CachedSearchClient, DuckDuckGoProvider, SearchProvider


@dataclass
class TrackAConfig:
    max_queries_per_service: int = 2
    max_urls_per_service: int = 5
    max_subpages_per_domain: int = 3
    use_bus_gov: bool = True
    use_wikipedia: bool = True
    searxng_url: str | None = None
    max_pdfs_per_domain: int = 1
    use_ocr: bool = True
    offline_only: bool = False
    accept_actual_headcount_fallback: bool = True
    checkpoint_path: Path | None = None


def _formula_midpoint(formula: str, inputs: dict[str, int]) -> tuple[int, list[int]] | None:
    if formula == "school_total_classes" and "total_classes" in inputs:
        c = int(inputs["total_classes"])
        val = c * 25
        return val, [c * 22, c * 28]
    if formula == "school_classes" and "classes" in inputs:
        val = int(inputs["classes"]) * 25 * 11
        return val, [val, val]
    if formula == "school_teachers" and "teachers" in inputs:
        t = int(inputs["teachers"])
        lo, hi = t * 10, t * 12
        return t * 11, [lo, hi]
    if formula == "kindergarten_groups" and "groups" in inputs:
        g = int(inputs["groups"])
        lo, hi = g * 18, g * 25
        return int(round((lo + hi) / 2)), [lo, hi]
    if formula == "clinic_doctors" and "doctors" in inputs:
        d = int(inputs["doctors"])
        lo, hi = d * 5, d * 7
        return int(round((lo + hi) / 2)), [lo, hi]
    return None


def _rank_hits(hits: list[Any], entity: Any) -> list[Any]:
    try:
        from .search import rank_search_results

        return rank_search_results(hits, entity)
    except ImportError:
        return hits


def campus_addresses(addresses: Iterable[Any]) -> frozenset[str]:
    """Collect normalized addresses once, ignoring absent and empty entries."""
    return frozenset(normal(addr) for addr in addresses if not missing(addr)) - {""}


def enrich_single_service(
    row: dict[str, Any],
    city: str,
    district: str,
    search_client: CachedSearchClient,
    cache: WebCache | None,
    bus_registry: BusGovRegistry | None = None,
    config: TrackAConfig | None = None,
    effective_area_m2: float | None = None,
    placement_type: str = "standalone",
    as_of: date | None = None,
    wiki_registry: WikipediaRuRegistry | None = None,
    storeys_known: bool = True,
    known_addresses: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Run Track A lookup + extraction + physical Sanity-Check for one service."""
    cfg = config or TrackAConfig()
    sid = str(row["service_id"])
    stype = str(row["service_type"])
    name = None if missing(row.get("name")) else str(row["name"])
    address = None if missing(row.get("address")) else str(row["address"])
    mo = None if missing(row.get("mo_name")) else str(row["mo_name"])
    known_website = None if missing(row.get("website")) else str(row["website"])

    entity = normalize_entity(name, stype, city, district, municipality=mo, address=address)
    result: dict[str, Any] = {
        "service_id": sid,
        "service_type": stype,
        "canonical_name": entity.canonical_name,
        "district": district,
        "status": "not_found",
        "method": None,
        "capacity": None,
        "capacity_unit": None,
        "metric": None,
        "scope": None,
        "sanity": None,
        "candidate": None,
        "urls_tried": [],
        "errors": [],
    }

    if entity.likely_private or entity.likely_specialized_school:
        result["status"] = "skipped_non_normative"
        result["reason"] = "likely_private" if entity.likely_private else "likely_specialized_school"
        return result

    candidate_urls: list[str] = []
    if known_website:
        url = known_website if known_website.startswith(("http://", "https://")) else "https://" + known_website
        candidate_urls.append(url)

    # Tier 1: bus.gov.ru lookup for official website & INN/ownership.
    if cfg.use_bus_gov and bus_registry is not None:
        for rec in bus_registry.lookup(entity, max_results=3):
            if rec.website and rec.website not in candidate_urls:
                candidate_urls.append(rec.website)

    # Tier 1b: Russian Wikipedia (free) for universities, hospitals, stadiums, colleges.
    wiki_urls: list[str] = []
    if wiki_registry is not None and cfg.use_wikipedia and wiki_registry.supports(stype):
        try:
            for wdoc in wiki_registry.lookup(entity, max_results=2):
                wiki_urls.append(wdoc.url)
        except Exception as exc:
            result["errors"].append(f"wikipedia: {exc}")

    # Tier 2: web search with geo-anchored queries, ranked by entity relevance first.
    search_hits: list[Any] = []
    for query in entity.queries[: cfg.max_queries_per_service]:
        search_hits.extend(search_client.search(query, max_results=6))
    for hit in _rank_hits(search_hits, entity):
        if hit.url not in candidate_urls:
            candidate_urls.append(hit.url)
    candidate_urls = candidate_urls[: cfg.max_urls_per_service] + [u for u in wiki_urls if u not in candidate_urls]

    extracted: list[ExtractedCandidate] = []
    fetched_urls: set[str] = set()
    is_edu = stype in ("school", "kindergarten", "college", "university")

    def _has_source() -> bool:
        return any(c.metric in ("design_capacity", "capacity") and c.method == "source" for c in extracted)

    def _extract(doc: dict[str, Any]) -> list[ExtractedCandidate]:
        return extract_candidates_from_document(doc, entity, as_of=as_of, known_addresses=known_addresses)

    def _process_urls(urls_to_try: list[str]) -> None:
        for url in urls_to_try:
            if url in fetched_urls:
                continue
            fetched_urls.add(url)
            result["urls_tried"].append(url)
            try:
                doc = fetch_rich_document(
                    url,
                    cache=cache,
                    offline_only=cfg.offline_only,
                    use_ocr=cfg.use_ocr,
                    probe_sveden=is_edu,
                )
            except Exception as exc:
                result["errors"].append(f"{url}: {exc}")
                continue

            cands = _extract(doc)
            extracted.extend(cands)

            # If landing page had no direct design_capacity, follow up to N high-value same-domain links (/sveden/*).
            if not _has_source():
                all_links = list(doc.get("discovered_links") or [])
                subpages = [u for u in all_links if not urlsplit(u).path.lower().endswith(".pdf")]
                if not all_links and is_edu and "/sveden/" not in url.lower():
                    subpages = build_sveden_probe_urls(url)
                pdf_pool = select_pdf_links(all_links, limit=3)
                for sub_url in subpages[: cfg.max_subpages_per_domain]:
                    if sub_url in fetched_urls:
                        continue
                    fetched_urls.add(sub_url)
                    result["urls_tried"].append(sub_url)
                    try:
                        sub_doc = fetch_rich_document(
                            sub_url,
                            cache=cache,
                            offline_only=cfg.offline_only,
                            use_ocr=cfg.use_ocr,
                            probe_sveden=False,
                        )
                        extracted.extend(_extract(sub_doc))
                        pdf_pool.extend(select_pdf_links(list(sub_doc.get("discovered_links") or []), limit=3))
                    except Exception as exc:
                        result["errors"].append(f"{sub_url}: {exc}")
                    if _has_source():
                        break
                # Fall back to one PDF self-examination report / passport when HTML had no capacity.
                if not _has_source() and cfg.max_pdfs_per_domain > 0:
                    fetched_pdfs = 0
                    for pdf_url in select_pdf_links(pdf_pool, limit=len(pdf_pool)):
                        if pdf_url in fetched_urls or fetched_pdfs >= cfg.max_pdfs_per_domain:
                            continue
                        fetched_urls.add(pdf_url)
                        fetched_pdfs += 1
                        result["urls_tried"].append(pdf_url)
                        try:
                            pdf_doc = fetch_rich_document(
                                pdf_url,
                                cache=cache,
                                offline_only=cfg.offline_only,
                                use_ocr=cfg.use_ocr,
                                probe_sveden=False,
                            )
                            extracted.extend(_extract(pdf_doc))
                        except Exception as exc:
                            result["errors"].append(f"{pdf_url}: {exc}")

            if _has_source():
                break

    _process_urls(candidate_urls[: cfg.max_urls_per_service + len(wiki_urls)])

    # Second-pass address-based query if name-based search yielded nothing.
    addr_queries = getattr(entity, "address_queries", ()) or ()
    if not extracted and addr_queries:
        addr_hits = _rank_hits(search_client.search(addr_queries[0], max_results=6), entity)
        addr_urls = [h.url for h in addr_hits if h.url not in fetched_urls][:3]
        if addr_urls:
            _process_urls(addr_urls)

    if not extracted:
        return result

    extracted.sort(key=lambda c: (c.priority, -(c.value or 0)))
    chosen = extracted[0]
    if chosen.metric == "actual_headcount" and not cfg.accept_actual_headcount_fallback:
        result["status"] = "headcount_only"
        result["candidate"] = chosen.to_dict()
        return result

    est_val = chosen.value
    est_bounds = None
    if chosen.method == "formula_estimate" and chosen.formula:
        calc = _formula_midpoint(chosen.formula, chosen.inputs)
        if calc is not None:
            est_val, est_bounds = calc

    if est_val is None:
        return result

    if stype in ("university", "college") and chosen.metric == "actual_headcount":
        if chosen.scope == "organization":
            result.update(
                status="organization_only",
                scope=chosen.scope,
                metric=chosen.metric,
                candidate=chosen.to_dict(),
            )
            return result
        result["address_confirmed"] = True

    sanity = check_capacity_sanity(
        stype,
        est_val,
        effective_area_m2=effective_area_m2,
        placement_type=placement_type,
        storeys_known=storeys_known,
        organization_level=(
            stype in ("university", "college")
            and chosen.scope == "organization"
        ),
    )
    result["sanity"] = sanity.to_dict()
    result["candidate"] = chosen.to_dict()
    if est_bounds is not None:
        result["estimate_bounds"] = est_bounds

    if not sanity.ok:
        result["status"] = "sanity_conflict"
        return result

    spec = service_registry("extended")[stype]
    result["status"] = "found"
    result["method"] = chosen.method
    result["capacity"] = int(est_val)
    result["capacity_unit"] = spec.capacity_unit
    result["metric"] = chosen.metric
    result["scope"] = chosen.scope
    return result


def normalize_checkpoint_record(
    rec: dict[str, Any],
    address: str | None = None,
    known_addresses: frozenset[str] = frozenset(),
    area_entry: Any = None,
) -> dict[str, Any]:
    """Older runs marked unverified university totals as object-level counts."""
    if rec.get("service_type") not in ("university", "college") or rec.get("status") != "found":
        return rec
    if rec.get("method") == "allocation" and rec.get("allocated_from_total"):
        return rec
    candidate = rec.get("candidate") or {}
    if (rec.get("metric") or candidate.get("metric")) != "actual_headcount":
        return rec
    if not missing(address) and confirms_one_campus(candidate.get("excerpt") or "", address, known_addresses):
        area, placement, storeys_known = _unpack_area_entry(area_entry)
        checked = {**rec, "scope": "object", "address_confirmed": True}
        if not missing(area) and isfinite(float(area)) and float(area) > 0:
            sanity = check_capacity_sanity(
                rec["service_type"], rec["capacity"], effective_area_m2=float(area),
                placement_type=placement, storeys_known=storeys_known,
            )
            checked["sanity"] = sanity.to_dict()
            if not sanity.ok:
                checked.update(status="sanity_conflict", capacity=None, capacity_unit=None)
        elif (rec.get("sanity") or {}).get("reason") == "ok_organization_level":
            # The old run accepted an impossible area ratio only for the institution.
            checked.update(
                status="sanity_conflict", capacity=None, capacity_unit=None,
                sanity={"ok": False, "reason": "requires_object_area_check"},
            )
        return checked
    return {
        **rec,
        "address_confirmed": False,
        "status": "organization_only",
        "capacity": None,
        "capacity_unit": None,
        "scope": "organization",
        "candidate": {**candidate, "scope": "organization", "value": candidate.get("value") or rec.get("capacity")},
    }


def run_web_enrichment(
    layer: gpd.GeoDataFrame,
    city: str,
    district_col: str | None = "district",
    default_district: str | None = None,
    profile: str = "extended",
    cache_path: str | Path = "cache/web_enrichment_cache.sqlite",
    providers: list[SearchProvider] | None = None,
    config: TrackAConfig | None = None,
    building_areas: dict[str, tuple | float | None] | None = None,
    as_of: date | None = None,
) -> tuple[gpd.GeoDataFrame, dict[str, Any]]:
    """Run Track A web enrichment over all capacity-required services in ``layer``."""
    cfg = config or TrackAConfig()
    registry = service_registry(profile)
    cache = WebCache(cache_path)
    if providers is not None:
        active_providers = providers
    else:
        try:
            from .search import build_default_providers

            active_providers = build_default_providers(cfg.searxng_url)
        except ImportError:
            active_providers = [DuckDuckGoProvider()]
    search_client = CachedSearchClient(active_providers, cache=cache, offline_only=cfg.offline_only)
    bus_reg = BusGovRegistry(cache=cache, offline_only=cfg.offline_only) if cfg.use_bus_gov else None
    wiki_reg = WikipediaRuRegistry(cache=cache, offline_only=cfg.offline_only) if cfg.use_wikipedia else None

    # Resume from checkpoint if present.
    completed: dict[str, dict[str, Any]] = {}
    if cfg.checkpoint_path and cfg.checkpoint_path.exists():
        for line in cfg.checkpoint_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                completed[rec["service_id"]] = rec

    out = layer.copy()
    if "capacity" not in out.columns:
        out["capacity"] = pd.Series([pd.NA] * len(out), dtype="Int64")
    if "capacity_unit" not in out.columns:
        out["capacity_unit"] = pd.Series([pd.NA] * len(out), dtype="string")

    known_addresses = campus_addresses(
        out.loc[out["service_type"].isin(("university", "college")), "address"]
    ) if "address" in out else frozenset()
    records: list[dict[str, Any]] = []
    for idx, row in out.iterrows():
        stype = str(row["service_type"])
        if stype not in registry or registry[stype].capacity_requirement == "none":
            continue
        if not missing(row.get("capacity")):
            continue
        sid = str(row["service_id"])
        district = (
            str(row[district_col])
            if district_col and district_col in out.columns and not missing(row.get(district_col))
            else (default_district or "")
        )
        area_entry = (building_areas or {}).get(sid, (None, "standalone"))
        storeys_known = True
        if isinstance(area_entry, (tuple, list)):
            area_m2, placement = area_entry[0], area_entry[1] if len(area_entry) > 1 else "standalone"
            if len(area_entry) > 2:
                storeys_known = bool(area_entry[2])
        else:
            area_m2, placement = area_entry, "standalone"

        if sid in completed:
            rec = normalize_checkpoint_record(completed[sid], row.get("address"), known_addresses, area_entry)
        else:
            rec = enrich_single_service(
                row=row.to_dict(),
                city=city,
                district=district,
                search_client=search_client,
                cache=cache,
                bus_registry=bus_reg,
                config=cfg,
                effective_area_m2=area_m2,
                placement_type=placement,
                as_of=as_of,
                wiki_registry=wiki_reg,
                known_addresses=known_addresses,
                storeys_known=storeys_known,
            )
            if cfg.checkpoint_path:
                cfg.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
                with cfg.checkpoint_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

        records.append(rec)
        if rec["status"] == "found" and rec["capacity"] is not None:
            out.loc[idx, "capacity"] = int(rec["capacity"])
            out.loc[idx, "capacity_unit"] = rec["capacity_unit"]

    apply_multi_campus_allocation(out, records, building_areas=building_areas)

    found = [r for r in records if r["status"] == "found"]
    conflicts = [r for r in records if r["status"] == "sanity_conflict"]
    not_found = [r for r in records if r["status"] == "not_found"]
    report = {
        "total_processed": len(records),
        "found_count": len(found),
        "organization_only_count": sum(r["status"] == "organization_only" for r in records),
        "sanity_conflict_count": len(conflicts),
        "not_found_count": len(not_found),
        "coverage": round(len(found) / len(records), 4) if records else 0.0,
        "records": records,
    }
    return out, report


def _unpack_area_entry(area_entry: Any) -> tuple[float | None, str, bool]:
    storeys_known = True
    if isinstance(area_entry, (tuple, list)):
        area_m2 = area_entry[0]
        placement = area_entry[1] if len(area_entry) > 1 else "standalone"
        if len(area_entry) > 2:
            storeys_known = bool(area_entry[2])
        return area_m2, placement, storeys_known
    return area_entry, "standalone", True


def apply_multi_campus_allocation(
    out: gpd.GeoDataFrame,
    records: list[dict[str, Any]],
    building_areas: dict[str, tuple | float | None] | None = None,
) -> int:
    """Allocate shared organization-wide totals across sibling campuses proportionally to area.

    Returns the number of sibling campus records updated via ``allocate_total``.
    """
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for rec in records:
        cname = (rec.get("canonical_name") or "").strip().casefold()
        if not cname:
            continue
        key = (str(rec.get("service_type") or ""), str(rec.get("district") or "").strip().casefold(), cname)
        groups.setdefault(key, []).append(rec)

    sid_to_idx = {str(row["service_id"]): idx for idx, row in out.iterrows()}
    updated = 0
    reg = service_registry("extended")

    for (stype, _, _), grp in groups.items():
        if len(grp) < 2:
            continue
        # Identify sibling records that share the exact same organization-level total.
        eligible: list[tuple[dict[str, Any], int]] = []
        for rec in grp:
            cand = rec.get("candidate") or {}
            raw_val = rec.get("capacity") if rec.get("capacity") is not None else cand.get("value")
            if raw_val is None or int(raw_val) <= 0:
                continue
            if rec.get("method") == "allocation" or rec.get("address_confirmed"):
                continue
            is_org_total = rec.get("scope") == "organization" or bool(cand.get("multi_campus_detected"))
            if not is_org_total:
                continue
            if rec.get("status") in ("found", "organization_only") or (
                rec.get("status") == "sanity_conflict"
                and (rec.get("sanity") or {}).get("reason") == "area_per_unit_too_small"
            ):
                eligible.append((rec, int(raw_val)))

        if len(eligible) < 2:
            continue
        # A partial group cannot safely absorb the institution's entire headcount.
        # Keep verified campus values and let Track B fill unresolved objects.
        if stype in ("university", "college") and len(eligible) != len(grp):
            continue
        totals = {val for _, val in eligible}
        if len(totals) != 1:
            continue
        shared_total = next(iter(totals))

        members: list[dict[str, Any]] = []
        for rec, _ in eligible:
            sid = str(rec["service_id"])
            area_m2, _, _ = _unpack_area_entry((building_areas or {}).get(sid, (None, "standalone")))
            valid_area = not missing(area_m2) and isfinite(float(area_m2)) and float(area_m2) > 0
            if not valid_area and stype in ("university", "college"):
                break
            weight = float(area_m2) if valid_area else 1.0
            members.append({"campus_id": sid, "weight": weight})

        if len(members) != len(eligible):
            continue
        allocated = allocate_total(shared_total, members)
        spec = reg.get(stype)
        for rec, _ in eligible:
            sid = str(rec["service_id"])
            alloc_val = int(allocated[sid])
            area_m2, placement, storeys_known = _unpack_area_entry((building_areas or {}).get(sid, (None, "standalone")))
            sanity = check_capacity_sanity(
                stype,
                alloc_val,
                effective_area_m2=area_m2,
                placement_type=placement,
                storeys_known=storeys_known,
            )
            rec["sanity"] = sanity.to_dict()
            rec["allocated_from_total"] = shared_total
            rec["sibling_campuses"] = len(eligible)
            if sanity.ok:
                rec["status"] = "found"
                rec["method"] = "allocation"
                rec["scope"] = "object"
                rec["capacity"] = alloc_val
                rec["capacity_unit"] = spec.capacity_unit if spec else rec.get("capacity_unit")
                if sid in sid_to_idx:
                    out.loc[sid_to_idx[sid], "capacity"] = alloc_val
                    out.loc[sid_to_idx[sid], "capacity_unit"] = rec["capacity_unit"]
                updated += 1
            else:
                rec["status"] = "sanity_conflict"
                rec["capacity"] = None
                if sid in sid_to_idx:
                    out.loc[sid_to_idx[sid], "capacity"] = pd.NA
    return updated
