from modules.catalog.dto import CatalogNodeRequestDto, CatalogSearchRequestDto
from modules.catalog.mapper import CatalogMapper


def search_catalog(payload, session, catalog_service):
    request = CatalogSearchRequestDto.from_payload(payload)
    snapshot = session.require_snapshot()
    nodes, total_matches = catalog_service.search(snapshot, request.query)
    return CatalogMapper.search(
        snapshot, nodes, total_matches, session.node_ids_by_identity(),
    ).to_dict()


def catalog_children(payload, session):
    request = CatalogNodeRequestDto.from_payload(payload)
    node = session.get_node(request.node_id)
    ids_by_identity = session.node_ids_by_identity()
    return [
        CatalogMapper.node(child, ids_by_identity).to_dict()
        for child in node.children
    ]
