import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from backend.ingestion import nachtkritik

URL = "https://nachtkritik.de/nachtkritiken/deutschland/example/article"
ARTICLE = """
<script type="application/ld+json">
{"@graph": [{"@type": "Article", "@id": "https://nachtkritik.de/#/schema/com_content/article/123"}]}
</script>
<div class="page nachtkritiken">
  <div class="page-header"><h2>Example - Theatre</h2></div>
  <div class="intro"><p class="text_titel">Subtitle</p><p><span class="text_datum">1. Januar 2026</span>
  Introduction.</p><p class="text_autor">Von Author</p></div>
  <div class="body">
    <p>Main article.</p>
    <p class="text_rundschau">Kritikenrundschau</p>
    <p>Roundup one.</p><p><a href="https://example.org/review">Roundup two.</a></p>
    <p><a class="article-spenden" href="/spenden">Donate</a></p>
  </div>
</div>
<div id="comments"><div id="comments-list">
  <div id="comment-item-42">
    <span class="comment-title">Comment title</span>
    <span itemprop="author"><span itemprop="name">Reader</span></span>
    <time itemprop="datePublished" datetime="2026-01-02T10:00:00+01:00"></time>
    <div id="comment-body-42">Reader comment.</div>
  </div>
</div></div>
"""
LISTING = f"""
<main><div class="nk-list nachtkritiken">
<div class="leading"><a href="{URL}">Article</a></div>
<div class="pages_counter"><p class="counter">Seite 1 von 1</p></div>
</div></main>
"""


def test_detail_keeps_comments_and_roundup_out_of_article():
    record = nachtkritik.parse_detail(ARTICLE, URL)
    assert record["external_id"] == "123"
    assert record["body"] == "Main article."
    assert record["roundup"] == [
        {"body": "Roundup one.", "links": []},
        {"body": "Roundup two.", "links": ["https://example.org/review"]},
    ]
    assert record["comments"][0]["url"] == URL + "#comment-42"
    assert record["comments"][0]["body"] == "Reader comment."


def test_refuses_missing_archive_navigation_and_paginated_comments():
    with pytest.raises(ValueError, match="pagination"):
        nachtkritik.parse_listing(LISTING.replace("Seite 1 von 1", "Seite 1 von 2"), URL)
    with pytest.raises(ValueError, match="Paginated"):
        nachtkritik.parse_detail(
            ARTICLE.replace(
                "</div></div>", "<a onclick=\"jcomments.showPage(123, 'com_content', 1)\">2</a></div></div>"
            ),
            URL,
        )


def test_download_stages_only_and_marks_bounded_run_incomplete(tmp_path, monkeypatch):
    fetch = AsyncMock(side_effect=[LISTING, ARTICLE])
    monkeypatch.setattr(nachtkritik.Fetcher, "fetch", fetch)
    assert asyncio.run(nachtkritik.download(tmp_path, limit=1)) == 1
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest == {"complete": False, "article_count": 1}
    record = json.loads((tmp_path / "articles" / "123.json").read_text())
    assert record["body"] == "Main article."
