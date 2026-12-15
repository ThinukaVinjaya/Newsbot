from collectors.arxiv_collector import parse_arxiv


def test_parse_arxiv_metadata_keeps_preprint_status():
    xml = """<feed xmlns="http://www.w3.org/2005/Atom">
    <entry><id>https://arxiv.org/abs/2601.01234</id>
    <updated>2026-01-02T00:00:00Z</updated><published>2026-01-01T00:00:00Z</published>
    <title> A New Method </title><summary>Abstract text.</summary>
    <author><name>Researcher</name></author><category term="cs.AI"/>
    <link href="https://arxiv.org/abs/2601.01234" rel="alternate"/></entry></feed>"""
    paper = parse_arxiv(xml)[0]
    assert paper["title"] == "A New Method"
    assert paper["arxiv_id"] == "2601.01234"
    assert paper["peer_reviewed"] is False
    assert paper["content_status"] == "research_abstract"

