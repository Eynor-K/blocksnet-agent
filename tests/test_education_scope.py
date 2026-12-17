import json
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

import pytest
import geopandas as gpd
import pandas as pd
from shapely.geometry import Point
from blocksnet_agent.data_pipeline.documents import register_text
from blocksnet_agent.data_pipeline.web.runner import TrackAConfig, run_web_enrichment

# The benchmark CLI is outside the installed packages.
_load_track_a = run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "eval_hybrid_spb.py"))["_load_track_a"]


def legacy():
    return dict(
        service_id="u",
        service_type="university",
        canonical_name="Казанский федеральный университет",
        district="Вахитовский",
        status="found",
        capacity=40000,
        metric="actual_headcount",
        scope="object",
        method="source",
        capacity_unit="places",
        candidate=dict(
            value=40000,
            metric="actual_headcount",
            scope="object",
            source_url="https://ru.wikipedia.org/wiki/KFU",
            excerpt="Студенты | 40 000",
            multi_campus_detected=False,
        ),
    )


def test_resume(tmp_path):
    path = tmp_path / "old.jsonl"
    path.write_text(json.dumps(legacy()) + "\n")
    layer = gpd.GeoDataFrame(
        [
            dict(
                service_id="u",
                service_type="university",
                name="Казанский федеральный университет",
                address=None,
            )
        ],
        geometry=[Point(0, 0)],
        crs=4326,
    )
    out, report = run_web_enrichment(
        layer,
        "Казань",
        cache_path=tmp_path / "c.db",
        providers=[],
        config=TrackAConfig(checkpoint_path=path, offline_only=True),
    )
    assert pd.isna(out.iloc[0].capacity)
    assert report["found_count"] == 0


def test_hybrid(tmp_path):
    path = tmp_path / "old.jsonl"
    path.write_text(json.dumps(legacy()) + "\n")
    rec = _load_track_a(path).get("u", {})
    assert not (rec.get("status") == "found" and rec.get("capacity"))


def test_alloc_preserved(tmp_path):
    path = tmp_path / "alloc.jsonl"
    rec = dict(
        legacy(),
        method="allocation",
        allocated_from_total=40000,
        sibling_campuses=2,
        capacity=15000,
    )
    path.write_text(json.dumps(rec) + "\n")
    assert _load_track_a(path)["u"]["capacity"] == 15000


def test_campus_sum(tmp_path):
    path = tmp_path / "two.jsonl"
    records = [
        dict(
            legacy(),
            service_id=sid,
            scope="organization",
            candidate=dict(legacy()["candidate"], scope="organization"),
        )
        for sid in ["a", "b"]
    ]
    path.write_text("".join(json.dumps(rec) + "\n" for rec in records))
    layer = gpd.GeoDataFrame(
        [
            dict(
                service_id=sid,
                service_type="university",
                name="Казанский федеральный университет",
                address=None,
            )
            for sid in ["a", "b"]
        ],
        geometry=[Point(0, 0), Point(1, 1)],
        crs=4326,
    )
    out, report = run_web_enrichment(
        layer,
        "Казань",
        cache_path=tmp_path / "c.db",
        providers=[],
        config=TrackAConfig(checkpoint_path=path, offline_only=True),
        building_areas={"a": 150000, "b": 250000},
    )
    assert list(out.capacity) == [15000, 25000]
    assert report["found_count"] == 2
    unresolved, _ = run_web_enrichment(
        layer,
        "Казань",
        cache_path=tmp_path / "c.db",
        providers=[],
        config=TrackAConfig(checkpoint_path=path, offline_only=True),
        building_areas={"a": 150000},
    )
    assert unresolved.capacity.isna().all()


def test_college_address_evidence(tmp_path):
    url = "https://college.example/sveden/common"
    street = "улица Ленина 17"
    name = "Самарский медицинский колледж"
    layer = gpd.GeoDataFrame(
        [
            dict(
                service_id="c",
                service_type="college",
                name=name,
                address=street,
                website=url,
            )
        ],
        geometry=[Point(0, 0)],
        crs=4326,
    )
    for address, expected in [("", "organization"), (street, "object")]:
        doc = register_text(
            url, f"{name}, Самара. {address}\nСтуденты | 750", "fetched", "text/html"
        )
        with patch(
            "blocksnet_agent.data_pipeline.web.runner.fetch_rich_document",
            return_value=doc,
        ):
            out, report = run_web_enrichment(
                layer,
                "Самара",
                providers=[],
                cache_path=tmp_path / "cache.db",
                config=TrackAConfig(
                    offline_only=True, use_wikipedia=False, use_bus_gov=False
                ),
            )
        rec = report["records"][0]
        assert rec["scope"] == expected
        assert rec["candidate"]["value"] == 750
        if address:
            assert out.iloc[0].capacity == 750
        else:
            assert pd.isna(out.iloc[0].capacity)


def test_checkpoint_requires_full_house_number(tmp_path):
    path = tmp_path / "address.jsonl"
    rec = legacy()
    rec["candidate"]["excerpt"] = "улица Ленина 17. Студенты | 40 000"
    path.write_text(json.dumps(rec) + "\n")
    assert _load_track_a(path, {"u": "улИца Ленина 17"})["u"]["capacity"] == 40000
    assert _load_track_a(path, {"u": "улица Ленина 1"})["u"]["capacity"] is None


_NAME = "Казанский федеральный университет"
_URL = "https://example.org/info"


def _campuses():
    return gpd.GeoDataFrame(
        [
            dict(
                service_id=sid,
                service_type="university",
                name=_NAME,
                address=f"улица Ленина {sid}",
                website=_URL,
            )
            for sid in ("1", "2")
        ],
        geometry=[Point(0, 0), Point(0, 1)],
        crs=4326,
    )


def _enrich(tmp_path, layer, text, areas, checkpoint=None):
    doc = register_text(_URL, text, "fetched", "text/html")
    with patch(
        "blocksnet_agent.data_pipeline.web.runner.fetch_rich_document", return_value=doc
    ):
        return run_web_enrichment(
            layer,
            "Казань",
            cache_path=tmp_path / "cache.sqlite",
            providers=[],
            config=TrackAConfig(
                offline_only=True,
                use_wikipedia=False,
                use_bus_gov=False,
                checkpoint_path=checkpoint,
            ),
            building_areas=areas,
        )


@pytest.mark.parametrize("areas", [{"1": 150000, "2": 250000}, None])
@pytest.mark.parametrize(
    "addresses",
    [
        "Корпус 1, улица Ленина 1. Корпус 2, улица Ленина 2.",
        "улица Ленина 1, улица Ленина 2.",
    ],
)
def test_shared_excerpt_naming_both_campuses(tmp_path, areas, addresses):
    text = f"{_NAME}, Казань. {addresses}\nСтуденты | 40 000"
    cp = tmp_path / "checkpoint.jsonl"
    out, _ = _enrich(tmp_path, _campuses(), text, areas, cp)
    replay, _ = _enrich(tmp_path, _campuses(), text, areas, cp)
    assert replay.capacity.equals(out.capacity)
    if areas:
        assert list(out.capacity) == [15000, 25000]
    else:
        assert out.capacity.isna().all()


def test_checkpoint_relaxed_sanity_is_not_object_evidence(tmp_path):
    text = f"{_NAME}, Казань. улица Ленина 1.\nСтуденты | 40 000"
    rec = dict(
        service_type="university",
        service_id="1",
        metric="actual_headcount",
        status="found",
        capacity=40000,
        scope="object",
        method="source",
        capacity_unit="people",
        candidate=dict(
            value=40000, excerpt=text, metric="actual_headcount", scope="object"
        ),
        sanity=dict(ok=True, reason="ok_organization_level"),
    )
    cp = tmp_path / "old.jsonl"
    cp.write_text(json.dumps(rec) + "\n")
    layer = _campuses().iloc[:1]
    fresh, _ = _enrich(tmp_path, layer, text, {"1": 500})
    replay, _ = _enrich(tmp_path, layer, text, {"1": 500}, cp)
    assert fresh.capacity.isna().all()
    assert replay.capacity.isna().all()

    assert (
        _load_track_a(cp, {"1": "улица Ленина 1"})["1"]["status"] == "sanity_conflict"
    )
    corrected, _ = _enrich(tmp_path, layer, text, {"1": 150000}, cp)
    assert corrected.iloc[0].capacity == 40000


def test_legacy_address_list_in_hybrid_checkpoint(tmp_path):
    cp = tmp_path / "old.jsonl"
    excerpt = "улица Ленина 1 и улица Ленина 2. Студенты | 40 000"
    rec = dict(
        service_type="university",
        service_id="1",
        metric="actual_headcount",
        status="found",
        capacity=40000,
        scope="object",
        address_confirmed=True,
        candidate=dict(
            value=40000, excerpt=excerpt, metric="actual_headcount", scope="object"
        ),
    )
    cp.write_text(json.dumps(rec) + "\n")
    addresses = {"1": "улица Ленина 1", "2": "улица Ленина 2"}
    record = _load_track_a(cp, addresses)["1"]
    assert record["status"] == "organization_only"
    assert record["capacity"] is None
    assert not record["address_confirmed"]


def test_partial_group_does_not_receive_the_whole_institution_total():
    from blocksnet_agent.data_pipeline.web.runner import apply_multi_campus_allocation

    records = [
        dict(legacy(), service_id="a", address_confirmed=True, capacity=10000),
        dict(legacy(), service_id="b", status="organization_only", scope="organization", capacity=None),
        dict(legacy(), service_id="c", status="organization_only", scope="organization", capacity=None),
    ]
    layer = gpd.GeoDataFrame(
        {"service_id": ["a", "b", "c"], "capacity": [10000, None, None]},
        geometry=[Point(0, i) for i in range(3)],
        crs=4326,
    )
    areas = {"a": 100000, "b": 150000, "c": 250000}
    assert apply_multi_campus_allocation(layer, records, areas) == 0
    assert layer.capacity.iloc[0] == 10000
    assert layer.capacity.iloc[1:].isna().all()
