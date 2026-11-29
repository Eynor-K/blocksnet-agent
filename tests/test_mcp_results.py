import asyncio

import geopandas as gpd
import networkx as nx
import pandas as pd
import pytest
from shapely.geometry import Point

from blocksnet_mcp.results import result_page
from blocksnet_mcp.session import get_session_store, reset_session_store
from blocksnet_mcp.server import get_mcp


def test_block_results_are_geojson_with_attributes_and_pagination():
    blocks = gpd.GeoDataFrame({"population": [10, 20]}, geometry=[Point(0, 0), Point(1, 1)], crs=4326, index=[5, 7])
    metric = pd.DataFrame({"score": [0.2, 0.7]}, index=[7, 5])
    first = result_page({"blocks": blocks, "score": metric}, "score", 0, 1)
    second = result_page({"blocks": blocks, "score": metric}, "score", first["next_offset"], 1)
    assert first["data"]["features"][0]["properties"] == {"population": 10, "score": 0.7}
    assert second["data"]["features"][0]["properties"]["score"] == 0.2
    assert second["next_offset"] is None


def test_result_rejects_mismatched_index_and_missing_crs():
    blocks = gpd.GeoDataFrame(geometry=[Point(0, 0)], crs=4326, index=[1])
    with pytest.raises(ValueError, match="does not match"):
        result_page({"blocks": blocks, "metric": pd.Series([1], index=[2])}, "metric", 0, 10)
    with pytest.raises(ValueError, match="no CRS"):
        result_page({"layer": blocks.set_crs(None, allow_override=True)}, "layer", 0, 10)


def test_graph_pages_keep_parallel_edges_and_isolated_nodes():
    graph = nx.MultiDiGraph()
    graph.add_edge(1, 2, key="a", weight=3)
    graph.add_edge(1, 2, key="b", weight=4)
    graph.add_node(3)
    pages = [result_page({"graph": graph}, "graph", offset, 1) for offset in range(3)]
    assert [page["data"]["edges"][0]["key"] for page in pages[:2]] == ["a", "b"]
    assert any(node["id"] == 3 for node in pages[2]["data"]["nodes"])
    assert pages[-1]["next_offset"] is None


def test_mcp_result_page_is_isolated_by_session():
    reset_session_store()
    store = get_session_store()
    store.get_or_create("one").state["blocks"] = gpd.GeoDataFrame(geometry=[Point(0, 0)], crs=4326)
    store.get_or_create("two")

    async def call(session):
        _, result = await get_mcp().call_tool("get_result_page", {"result_key": "blocks", "session_id": session})
        return result

    assert asyncio.run(call("one"))["data"]["type"] == "FeatureCollection"
    assert asyncio.run(call("two"))["status"] == "failed"
    reset_session_store()
