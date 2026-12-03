"""Return session results as bounded, transport-independent JSON pages."""

from __future__ import annotations

import json
import hashlib
import uuid
from pathlib import Path
from typing import Any


def result_page(state: dict[str, Any], key: str, offset: int, limit: int,
                bbox: list[float] | None = None, columns: list[str] | None = None) -> dict[str, Any]:
    import geopandas as gpd
    import networkx as nx
    import pandas as pd

    if offset < 0 or not 1 <= limit <= 1000:
        raise ValueError("offset must be non-negative and limit must be between 1 and 1000")
    if key not in state:
        raise ValueError(f"result {key!r} is not in this session")
    result = state[key]
    if isinstance(result, nx.Graph):
        if bbox is not None or columns is not None:
            raise ValueError("bbox and columns filters are only available for geographic layers")
        # Page nodes and edges independently, including edge endpoints on each page.
        edges = list(result.edges(keys=True, data=True)) if result.is_multigraph() else list(result.edges(data=True))
        selected = edges[offset:offset + limit]
        nodes = {node for edge in selected for node in edge[:2]}
        nodes.update(list(result.nodes)[offset:offset + limit])
        graph = result.edge_subgraph([edge[:3] if result.is_multigraph() else edge[:2] for edge in selected]).copy()
        graph.add_nodes_from((n, result.nodes[n]) for n in nodes if n not in graph)
        data = nx.node_link_data(graph, edges="edges")
        return {"kind": "graph", "data": json.loads(json.dumps(data, default=str)),
                "offset": offset, "next_offset": offset + limit if offset + limit < max(len(edges), len(result)) else None,
                "total_edges": len(edges), "total_nodes": len(result)}

    if isinstance(result, gpd.GeoDataFrame):
        layer = result.copy()
    elif isinstance(result, (pd.DataFrame, pd.Series)):
        blocks = state.get("blocks")
        if not isinstance(blocks, gpd.GeoDataFrame):
            raise ValueError("load blocks in this session before exporting a tabular result")
        frame = result.to_frame(name=result.name or key) if isinstance(result, pd.Series) else result.copy()
        if not blocks.index.is_unique or not frame.index.is_unique:
            raise ValueError("block and result indices must be unique")
        if not frame.index.isin(blocks.index).all():
            raise ValueError("result index does not match block index; cannot safely attach geometry")
        layer = blocks.join(frame, how="inner", rsuffix="_result")
    else:
        raise ValueError(f"result {key!r} is not a geographic layer, table, or graph")

    if layer.crs is None:
        raise ValueError("layer has no CRS; cannot return RFC 7946 GeoJSON")
    layer = layer.to_crs(4326)
    if bbox is not None:
        from shapely.geometry import box
        if len(bbox) != 4 or not (-180 <= bbox[0] < bbox[2] <= 180 and -90 <= bbox[1] < bbox[3] <= 90):
            raise ValueError("bbox must be [min_lon, min_lat, max_lon, max_lat] in WGS84")
        layer = layer.loc[layer.geometry.intersects(box(*bbox))]
    if columns is not None:
        missing = set(columns) - set(layer.columns)
        if missing:
            raise ValueError(f"unknown columns: {sorted(missing)}")
        layer = layer[list(dict.fromkeys([*columns, layer.geometry.name]))]
    page = layer.iloc[offset:offset + limit]
    data = json.loads(page.to_json(na="null", default=str))
    return {"kind": "geojson", "data": data, "offset": offset,
            "next_offset": offset + limit if offset + limit < len(layer) else None, "total": len(layer)}


def export_result(state: dict[str, Any], key: str, output_dir: Path) -> dict[str, Any]:
    """Create a downloadable file belonging to this session."""
    import geopandas as gpd
    import networkx as nx
    import pandas as pd

    obj = state.get(key)
    token = uuid.uuid4().hex
    directory = output_dir / ".mcp-artifacts"
    directory.mkdir(parents=True, exist_ok=True)
    if isinstance(obj, nx.Graph):
        graph = obj.copy()
        def normalize(attributes):
            for name, value in list(attributes.items()):
                if not isinstance(value, (str, int, float, bool)):
                    attributes[name] = value.wkt if hasattr(value, "wkt") else json.dumps(value, default=str)
        normalize(graph.graph)
        for _, attributes in graph.nodes(data=True):
            normalize(attributes)
        for edge in graph.edges(data=True):
            normalize(edge[-1])
        path = directory / (token + ".graphml")
        nx.write_graphml(graph, path)
        mime = "application/graphml+xml"
    elif isinstance(obj, (gpd.GeoDataFrame, pd.DataFrame, pd.Series)):
        if isinstance(obj, gpd.GeoDataFrame):
            layer = obj.copy()
        else:
            blocks = state.get("blocks")
            if not isinstance(blocks, gpd.GeoDataFrame):
                raise ValueError("load blocks before exporting a tabular result")
            frame = obj.to_frame(name=obj.name or key) if isinstance(obj, pd.Series) else obj
            if not blocks.index.is_unique or not frame.index.is_unique or not frame.index.isin(blocks.index).all():
                raise ValueError("result and block indices cannot be safely joined")
            layer = blocks.join(frame, how="inner", rsuffix="_result")
        if layer.crs is None:
            raise ValueError("layer CRS is missing")
        for col in layer.columns:
            if col != layer.geometry.name and layer[col].dtype == "object":
                layer[col] = layer[col].map(lambda x: x if x is None or isinstance(x, (str, int, float, bool)) else str(x))
        path = directory / (token + ".gpkg")
        if "block_id" not in layer.columns and "service_id" not in layer.columns:
            layer["block_id"] = layer.index.astype(str)
        layer.to_file(path, driver="GPKG", index=False)
        mime = "application/geopackage+sqlite3"
    else:
        raise ValueError("result is not an exportable layer, table, or graph")
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    state.setdefault("_mcp_artifacts", {})[token] = str(path)
    return {"artifact_id": token, "filename": path.name, "mime_type": mime,
            "size_bytes": path.stat().st_size, "sha256": digest.hexdigest()}


def artifact_chunk(state: dict[str, Any], artifact_id: str, offset: int, limit: int) -> dict[str, Any]:
    import base64
    if offset < 0 or not 1 <= limit <= 262144:
        raise ValueError("offset must be non-negative and limit between 1 and 262144 bytes")
    path_string = state.get("_mcp_artifacts", {}).get(artifact_id)
    if not path_string:
        raise ValueError("artifact not found in this session")
    path = Path(path_string)
    size = path.stat().st_size
    if offset > size:
        raise ValueError("offset exceeds artifact size")
    with path.open("rb") as source:
        source.seek(offset)
        chunk = source.read(limit)
    next_offset = offset + len(chunk)
    return {"data_base64": base64.b64encode(chunk).decode("ascii"), "offset": offset,
            "next_offset": next_offset if next_offset < size else None, "size_bytes": size}
