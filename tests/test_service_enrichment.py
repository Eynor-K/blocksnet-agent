import asyncio
import base64
import io
import json
import socket
import zipfile

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import Point

from blocksnet_agent.data_pipeline.documents import public_url, register_text
from blocksnet_agent.data_pipeline.enrichment import apply_evidence, allocate_total, distribute_capacity, enrichment_tasks
from blocksnet_agent.data_pipeline.preparation import prepare_services
from blocksnet_agent.data_pipeline.schemas import SERVICE_FIELDS
from blocksnet_mcp.server import get_mcp
from blocksnet_mcp.session import get_session_store, reset_session_store

CITY, DISTRICT, AS_OF = "Санкт-Петербург", "Центральный район", "2026-12-03"


def fixture(kind="school", addresses=("Улица 1",)):
    raw = gpd.GeoDataFrame([{"service_type": kind, "name": "Школа 1", "address": address,
                            "geometry": Point(i * 10, 0)} for i, address in enumerate(addresses)], crs=32636)
    layer, _ = prepare_services(raw)
    excerpt = f"{CITY}, {DISTRICT}. Школа 1, {addresses[0]}: проектная вместимость 150 мест."
    text = excerpt + " 2026 год. Все корпуса: " + "; ".join(addresses) + ". Организация org1. Действующая государственная школа."
    doc = register_text("https://school.example/education", text)
    return layer, doc, excerpt


def claim_for(layer, doc, source_excerpt, **changes):
    row = layer.iloc[0]
    claim = {"service_id": row.service_id, "document_id": doc["document_id"], "identity_name": row["name"],
             "identity_address": row.address, "city": CITY, "district": DISTRICT, "geometry_identity_confirmed": True,
             "observed_on": "2026-09-01", "excerpt": source_excerpt,
             "attributes": {"ownership": "public", "normative_scope": "local_normative", "is_active": True},
             "capacity": {"metric": "design_capacity", "value": 150, "unit": "places"}}
    claim.update(changes)
    return claim


def apply(layer, claims, doc, **kwargs):
    return apply_evidence(layer, claims, {doc["document_id"]: doc}, CITY, DISTRICT,
                          as_of=AS_OF, **kwargs)


def test_tasks_include_geographic_anchors_and_unknown_fields():
    layer, _, _ = fixture()
    tasks = enrichment_tasks(layer, CITY, DISTRICT)
    assert "capacity" in tasks[0]["missing_fields"]
    assert all(CITY in query and DISTRICT in query for query in tasks[0]["queries"])


def test_source_capacity_and_attributes_create_clean_immutable_result():
    layer, doc, excerpt = fixture()
    original = layer.copy()
    result, report = apply(layer, [claim_for(layer, doc, excerpt)], doc, ruleset="spb_2026")
    assert result.iloc[0].capacity == 150 and result.iloc[0].design_capacity == 150
    assert set(result) == set(SERVICE_FIELDS)
    assert report["accepted"][0]["source_text_sha256"] == doc["text_sha256"]
    assert report["decisions"][0]["decision"] == "include"
    assert not report["provision_ready"] and not report["accepted"][0]["authority_verified"]
    pd.testing.assert_frame_equal(layer, original)


@pytest.mark.parametrize("change", [
    {"district": "Другой район"}, {"identity_address": "Другая улица"},
    {"excerpt": "Несуществующий текст 150 мест"}, {"observed_on": "2027-01-01"},
    {"observed_on": "2020-01-01"}, {"capacity": {"value": 150, "unit": "beds"}},
    {"capacity": {"value": -1, "unit": "places"}},
    {"capacity": {"value": 150, "unit": "places", "scope": "organization"}},
])
def test_unmatched_stale_wrong_unit_or_organization_evidence_is_rejected(change):
    layer, doc, excerpt = fixture()
    result, report = apply(layer, [claim_for(layer, doc, excerpt, **change)], doc)
    assert len(report["rejected"]) == 1
    assert pd.isna(result.iloc[0].capacity)


def test_range_is_not_imported_as_an_exact_capacity():
    layer, _, _ = fixture()
    excerpt = f"{CITY}, {DISTRICT}, Школа 1, Улица 1: 100–200 мест."
    doc = register_text("https://school.example", excerpt)
    claim = claim_for(layer, doc, excerpt, capacity={"value": 100, "unit": "places"})
    _, report = apply(layer, [claim], doc)
    assert "range" in report["rejected"][0]["reason"]


def test_actual_headcount_does_not_become_capacity():
    layer, _, _ = fixture()
    excerpt = f"{CITY}, {DISTRICT}, Школа 1, Улица 1: 200 обучающихся."
    doc = register_text("https://school.example", excerpt)
    result, report = apply(layer, [claim_for(layer, doc, excerpt, capacity={"metric": "actual_headcount", "unit": "people", "value": 200})], doc)
    assert result.iloc[0].actual_headcount == 200 and pd.isna(result.iloc[0].capacity)
    assert report["missing_or_unverified_capacity"]


def test_pdf_evidence_must_quote_the_requested_page():
    layer, _, excerpt = fixture()
    doc = register_text("https://school.example/report.pdf", "Title page\f" + excerpt,
                        origin="fetched", content_type="application/pdf")
    claim = claim_for(layer, doc, excerpt, page=1)
    result, report = apply(layer, [claim], doc)
    assert report["rejected"] and pd.isna(result.iloc[0].capacity)
    claim["page"] = 2
    result, report = apply(layer, [claim], doc)
    assert result.iloc[0].capacity == 150 and not report["rejected"]


def test_spb_filters_private_specialized_and_inactive_services():
    layer, doc, excerpt = fixture()
    for attrs, expected in [({"ownership": "private", "is_active": True, "normative_scope": "commercial"}, "exclude"),
                            ({"ownership": "public", "is_active": True, "normative_scope": "specialized"}, "exclude"),
                            ({"ownership": "public", "is_active": False}, "exclude"), ({"ownership": "public"}, "review")]:
        _, report = apply(layer, [claim_for(layer, doc, excerpt, attributes=attrs, capacity=None)], doc, ruleset="spb_2026")
        assert report["decisions"][0]["decision"] == expected


def test_estimates_are_explicit_and_do_not_survive_strict_policy():
    layer, _, _ = fixture()
    excerpt = f"{CITY}, {DISTRICT}, Школа 1, Улица 1: набор в 2 первых класса."
    doc = register_text("https://school.example", excerpt)
    claim = claim_for(layer, doc, excerpt, capacity={"unit": "places", "method": "estimate", "formula": "school_classes", "inputs": {"classes": 2}})
    strict, report = apply(layer, [claim], doc)
    assert pd.isna(strict.iloc[0].capacity)
    estimated, report = apply(layer, [claim], doc, policy="estimate_lower")
    assert estimated.iloc[0].capacity == 550
    cleared, strict_report = apply(estimated, [], doc, previous=report)
    assert pd.isna(cleared.iloc[0].capacity)
    assert strict_report["policy"] == "strict"


def test_expired_parent_evidence_and_geographic_context_are_rechecked():
    layer, doc, excerpt = fixture()
    result, report = apply(layer, [claim_for(layer, doc, excerpt)], doc)
    expired, audit = apply_evidence(result, [], {doc["document_id"]: doc}, CITY, DISTRICT,
                                    as_of="2028-12-03", previous=report)
    assert pd.isna(expired.iloc[0].capacity)
    assert audit["decisions"][0]["decision"] == "review"
    with pytest.raises(ValueError, match="geographic"):
        apply_evidence(result, [], {}, CITY, "Другой район", previous=report)
    tasks = enrichment_tasks(result, CITY, DISTRICT, previous=report, as_of="2028-12-03")
    assert "capacity" in tasks[0]["missing_fields"]


def test_unresolved_geometry_cannot_be_cleared_by_attribute_evidence():
    layer, doc, excerpt = fixture()
    sid = layer.iloc[0].service_id
    preparation = {"events": [{"code": "ambiguous_intersection", "record_ids": ["raw1"]}],
                   "lineage": [{"service_id": sid, "record_ids": ["raw1"]}]}
    result, report = apply(layer, [claim_for(layer, doc, excerpt)], doc, preparation=preparation)
    assert result.iloc[0].capacity == 150
    assert report["decisions"][0]["reason"] == "unresolved_preparation"


def test_conflicting_batch_and_existing_value_are_not_silently_overwritten():
    layer, doc, excerpt = fixture()
    doc = register_text(doc["url"], doc["text"] + excerpt.replace("150", "200"))
    first = claim_for(layer, doc, excerpt)
    second = claim_for(layer, doc, excerpt.replace("150", "200"), capacity={"value": 200, "unit": "places"})
    result, report = apply(layer, [first, second], doc)
    assert len(report["rejected"]) == 2 and pd.isna(result.iloc[0].capacity)
    old, old_report = apply(layer, [first], doc)
    unchanged, report = apply(old, [second], doc, previous=old_report)
    assert unchanged.iloc[0].capacity == 150 and report["rejected"]


def test_allocation_is_order_independent_and_conserves_total_with_known_values():
    members = [{"campus_id": "a", "weight": 1}, {"campus_id": "b", "weight": 1},
               {"campus_id": "outside", "known_capacity": 20}]
    result = allocate_total(101, members)
    assert result == allocate_total(101, list(reversed(members)))
    assert sum(result.values()) == 101 and result["outside"] == 20
    with pytest.raises(ValueError):
        allocate_total(10, members)


def test_organization_allocation_includes_outside_campus_and_needs_complete_set():
    layer, doc, excerpt = fixture(addresses=("Улица 1", "Улица 2", "Улица 3"))
    # Third physical campus is outside the loaded study territory.
    layer = layer[layer.address != "Улица 3"].copy()
    claims = []
    for row in layer.itertuples(index=False):
        c = claim_for(layer, doc, excerpt, service_id=row.service_id, identity_address=row.address,
                      attributes={"organization_id": "org1", "ownership": "public", "is_active": True, "normative_scope": "local_normative"}, capacity=None)
        claims.append(c)
    source, previous = apply(layer, claims, doc)
    allocation = {"organization_id": "org1", "document_id": doc["document_id"], "city": CITY, "district": DISTRICT,
                  "observed_on": "2026-09-01", "excerpt": excerpt, "total": 150, "unit": "places", "all_campuses_known": True,
                  "members": [{"campus_id": row.service_id, "service_id": row.service_id, "address": row.address}
                              for row in source.itertuples(index=False)] + [{"campus_id": "outside", "address": "Улица 3"}]}
    args = ({doc["document_id"]: doc}, CITY, DISTRICT)
    strict, report = distribute_capacity(source, allocation, *args, as_of=AS_OF, previous=previous)
    assert strict.capacity.isna().all()
    estimated, report = distribute_capacity(source, allocation, *args, as_of=AS_OF, previous=previous, policy="estimate_lower")
    assert estimated.capacity.sum() == 100
    assert sum(report["allocations"][0]["values"].values()) == 150
    allocation["all_campuses_known"] = False
    with pytest.raises(ValueError):
        distribute_capacity(source, allocation, *args, as_of=AS_OF, previous=previous)


def test_document_reader_rejects_local_network_and_non_http(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))])
    for url in ("http://localhost/test", "file:///etc/passwd"):
        with pytest.raises(ValueError):
            public_url(url)


def test_mcp_documents_evidence_selection_and_download_are_session_scoped(tmp_path):
    reset_session_store()
    layer, doc, excerpt = fixture()
    session = get_session_store().get_or_create("evidence-one", output_dir=tmp_path)
    session.state["prepared_services"] = layer
    get_session_store().get_or_create("evidence-two").state["prepared_services"] = layer
    async def call(name, **args):
        _, result = await get_mcp().call_tool(name, args)
        return result
    def invoke(name, **args):
        return asyncio.run(call(name, **args))
    try:
        assert "evidence_schema" in invoke("get_service_enrichment_contract")
        imported = invoke("import_service_document", url=doc["url"], text=doc["text"], session_id="evidence-one")
        assert imported["status"] == "ok", imported
        doc["document_id"] = imported["document_id"]
        claim = claim_for(layer, doc, excerpt)
        enriched = invoke("apply_service_evidence", evidence=[claim], city=CITY, district=DISTRICT,
                          as_of=AS_OF, ruleset="spb_2026", session_id="evidence-one")
        assert enriched["accepted"] == 1, enriched
        assert invoke("get_service_document", document_id=doc["document_id"], session_id="evidence-two")["status"] == "failed"
        assert invoke("select_eligible_services", session_id="evidence-one")["features"] == 1
        artifact = invoke("export_service_enrichment", session_id="evidence-one")
        assert artifact["status"] == "ok", artifact
        chunks, offset = bytearray(), 0
        while offset is not None:
            chunk = invoke("get_artifact_chunk", artifact_id=artifact["artifact_id"], offset=offset, limit=4096, session_id="evidence-one")
            chunks.extend(base64.b64decode(chunk["data_base64"]))
            offset = chunk["next_offset"]
        with zipfile.ZipFile(io.BytesIO(chunks)) as archive:
            assert set(archive.namelist()) == {"services.gpkg", "audit.json"}
            audit = json.loads(archive.read("audit.json"))
            assert audit["accepted"][0]["source_url"] == doc["url"]
            path = tmp_path / "readback.gpkg"
            path.write_bytes(archive.read("services.gpkg"))
        assert set(gpd.read_file(path)) == set(SERVICE_FIELDS)
        assert pd.isna(layer.iloc[0].capacity)
    finally:
        reset_session_store()



def test_hybrid_policies_preserve_ml_and_calibrated_imputations_while_strict_strips_them():
    layer, doc, excerpt = fixture()
    sid = layer.iloc[0].service_id
    # Seed a layer with an ml_imputed capacity from Track B provenance.
    imputed = layer.copy()
    imputed.loc[imputed.service_id == sid, "capacity"] = 420
    imputed.loc[imputed.service_id == sid, "capacity_unit"] = "places"
    previous = {
        "city": CITY,
        "district": DISTRICT,
        "profile": "core",
        "policy": "hybrid_median",
        "ruleset": "generic",
        "max_age_days": 366,
        "verified_attributes": {
            sid: {"ownership": "public", "normative_scope": "local_normative", "is_active": True, "capacity": 420}
        },
        "field_provenance": {
            sid: {
                "ownership": {"method": "source", "observed_on": "2026-09-01"},
                "normative_scope": {"method": "source", "observed_on": "2026-09-01"},
                "is_active": {"method": "source", "observed_on": "2026-09-01"},
                "capacity": {"method": "ml_imputed", "observed_on": "2026-09-01"},
            }
        },
        "documents": {doc["document_id"]: doc},
        "accepted": [],
        "history": [],
        "allocations": [],
    }

    # Under hybrid_median, ml_imputed is preserved.
    kept, kept_report = apply(imputed, [], doc, policy="hybrid_median", previous=previous)
    assert kept.iloc[0].capacity == 420
    assert kept_report["verified_attributes"][sid]["capacity"] == 420
    assert kept_report["policy"] == "hybrid_median"

    # Under hybrid_calibrated, calibrated_imputed is preserved too.
    previous_cal = json.loads(json.dumps(previous))
    previous_cal["field_provenance"][sid]["capacity"]["method"] = "calibrated_imputed"
    kept_cal, cal_report = apply(imputed, [], doc, policy="hybrid_calibrated", previous=previous_cal)
    assert kept_cal.iloc[0].capacity == 420
    assert cal_report["policy"] == "hybrid_calibrated"

    # Under strict, both ml_imputed and calibrated_imputed are stripped from layer & verified_attributes,
    # while provenance history remains intact.
    for prev_state in (previous, previous_cal):
        stripped, strict_report = apply(imputed, [], doc, policy="strict", previous=prev_state)
        assert pd.isna(stripped.iloc[0].capacity)
        assert pd.isna(stripped.iloc[0].capacity_unit)
        assert "capacity" not in strict_report["verified_attributes"].get(sid, {})
        assert strict_report["field_provenance"][sid]["capacity"]["method"] in ("ml_imputed", "calibrated_imputed")


def test_hybrid_policy_uses_midpoint_for_range_estimates_and_allows_distribute_capacity():
    layer, _, _ = fixture(kind="polyclinic")
    excerpt = f"{CITY}, {DISTRICT}, Школа 1, Улица 1: работают 10 врачей."
    doc = register_text("https://clinic.example/about", excerpt)
    claim = claim_for(
        layer,
        doc,
        excerpt,
        capacity={"unit": "visits_per_shift", "method": "estimate", "formula": "clinic_doctors", "inputs": {"doctors": 10}},
    )
    # bounds = [50, 70], midpoint = 60
    res, report = apply(layer, [claim], doc, policy="hybrid_median")
    assert res.iloc[0].capacity == 60
    assert report["accepted"][0]["estimate_bounds"] == [50, 70]

    # distribute_capacity accepts hybrid_calibrated
    layer2, doc2, excerpt2 = fixture(addresses=("Улица 1", "Улица 2"))
    claims2 = [
        claim_for(
            layer2,
            doc2,
            excerpt2,
            service_id=row.service_id,
            identity_address=row.address,
            attributes={"organization_id": "org1", "ownership": "public", "is_active": True, "normative_scope": "local_normative"},
            capacity=None,
        )
        for row in layer2.itertuples(index=False)
    ]
    source2, prev2 = apply(layer2, claims2, doc2)
    alloc = {
        "organization_id": "org1",
        "document_id": doc2["document_id"],
        "city": CITY,
        "district": DISTRICT,
        "observed_on": "2026-09-01",
        "excerpt": excerpt2,
        "total": 150,
        "unit": "places",
        "all_campuses_known": True,
        "members": [
            {"campus_id": row.service_id, "service_id": row.service_id, "address": row.address}
            for row in source2.itertuples(index=False)
        ],
    }
    dist_res, dist_report = distribute_capacity(
        source2, alloc, {doc2["document_id"]: doc2}, CITY, DISTRICT, as_of=AS_OF, previous=prev2, policy="hybrid_calibrated"
    )
    assert dist_res.capacity.sum() == 150
    assert dist_report["policy"] == "hybrid_calibrated"
