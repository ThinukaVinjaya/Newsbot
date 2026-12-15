def verification_status(article: dict, corroborating_sources: list[dict] | None = None) -> str:
    corroborating_sources = corroborating_sources or []
    if article.get("source_type") == "arxiv":
        return "PRELIMINARY_RESEARCH"
    if article.get("content_status") in {"metadata_only", "insufficient_content"}:
        return "INSUFFICIENT_CONTENT"
    if int(article.get("source_tier", 4)) == 1:
        return "PRIMARY_SOURCE"
    if any(source.get("publisher") != article.get("publisher") for source in corroborating_sources):
        return "INDEPENDENTLY_CORROBORATED"
    return "SINGLE_SOURCE"
