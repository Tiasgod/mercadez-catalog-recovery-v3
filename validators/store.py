def validate_store(expected, received):
    if expected != received: raise ValueError('Filial divergente')


def catalog_store_evidence(data, expected):
    """Accept only explicit source-returned store IDs, never the request URL."""
    from connectors.base import InvalidSource
    fields = [("storeId", data.get("storeId"))]
    search = data.get("productSearch")
    if isinstance(search, dict):
        fields.append(("productSearch.storeId", search.get("storeId")))
    found = []
    for field, value in fields:
        if value is None:
            continue
        if isinstance(value, bool) or str(value) not in (str(expected), "M_" + str(expected)):
            raise InvalidSource("Filial divergente: " + field)
        found.append(field + "=" + str(value))
    return ";".join(found) or None
