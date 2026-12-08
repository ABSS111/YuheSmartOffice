"""Associate text hits with verified pages from the same source document."""


def chunk_page_numbers(chunk: dict) -> list[int]:
    if "page_numbers" in chunk:
        values = chunk["page_numbers"]
    elif "page_nums_int" in chunk:
        values = chunk["page_nums_int"]
    else:
        values = [chunk.get("page")]
    if not isinstance(values, (list, tuple)):
        values = [values]
    return sorted({value for value in values if type(value) is int and value > 0})


def _chunk_origin(chunk):
    kb_id = chunk.get("kb_id")
    if isinstance(kb_id, (list, tuple)):
        kb_id = kb_id[0] if len(kb_id) == 1 else None
    return kb_id, chunk.get("doc_id")


def _same_version(page, chunk):
    page_version = page["source"].get("version_id")
    chunk_version = chunk.get("document_version_id_kwd")
    if page_version and chunk_version and page_version != chunk_version:
        return False
    page_digest = page["source"].get("content_sha256")
    chunk_digest = chunk.get("source_sha256_kwd")
    return not (page_digest and chunk_digest) or page_digest == chunk_digest


def _page_origin(page):
    source = page.get("source")
    if source and page.get("url"):
        return source["kb_id"], source["document_id"], source["page_no"]
    return None


def link_page_references(chunks, pages, *, supplement_kb_id=None, limit=None):
    """Spend one page budget on ranked text evidence first, then visual results."""
    budget = len(pages) if limit is None else max(0, limit)
    recalled = list(pages)
    available = {}
    for page in recalled:
        if key := _page_origin(page):
            available.setdefault(key, page)

    groups = []
    for chunk in chunks:
        chunk.pop("page_refs", None)
        kb_id, doc_id = _chunk_origin(chunk)
        numbers = chunk_page_numbers(chunk)
        if kb_id and doc_id and numbers:
            groups.append((chunk, [(kb_id, doc_id, number) for number in numbers]))

    def matched(key, chunk):
        page = available.get(key)
        return page is not None and _same_version(page, chunk)

    if supplement_kb_id:
        planned = set()
        missing = {}
        for chunk, keys in groups:
            planned_with_group = planned.union(keys)
            if len(planned_with_group) > budget:
                continue
            absent = [key for key in keys if not matched(key, chunk)]
            if any(kb_id != supplement_kb_id for kb_id, _, _ in absent):
                continue
            # Request only missing pages for groups that fit as a whole.
            planned = planned_with_group
            for _, doc_id, number in absent:
                missing.setdefault((doc_id, number), chunk.get("source_sha256_kwd") or "")
        if missing:
            from __010__colpali.retrieve.retriever import retrieve_pages_by_source

            for page in retrieve_pages_by_source(supplement_kb_id, missing):
                if key := _page_origin(page):
                    available[key] = page

    selected_by_origin = {}
    for chunk, keys in groups:
        new_keys = [key for key in keys if key not in selected_by_origin]
        if len(selected_by_origin) + len(new_keys) <= budget and all(matched(key, chunk) for key in keys):
            for key in new_keys:
                selected_by_origin[key] = available[key]

    final_pages = list(selected_by_origin.values())
    for page in recalled:
        if len(final_pages) >= budget:
            break
        key = _page_origin(page)
        if key in selected_by_origin:
            continue
        final_pages.append(page)
        if key:
            selected_by_origin[key] = page
    pages[:] = final_pages

    for index, page in enumerate(pages, start=1):
        if _page_origin(page):
            page["page_ref"] = f"page-{index}"

    for chunk, keys in groups:
        matched_pages = [selected_by_origin.get(key) for key in keys]
        if all(page and _same_version(page, chunk) for page in matched_pages):
            chunk["page_refs"] = [page["page_ref"] for page in matched_pages]
