import asyncio
import datetime as dt
import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from backend.ingestion import blogspot

SITE = blogspot.BLOGS["basta-ka"]


def listing(identifiers, *, total=None, site=SITE):
    return json.dumps(
        {
            "feed": {
                "id": {"$t": "tag:blogger.com,1999:blog-123"},
                "title": {"$t": "Theatre blog"},
                "openSearch$totalResults": {"$t": str(len(identifiers) if total is None else total)},
                "entry": [
                    {
                        "id": {"$t": f"tag:blogger.com,1999:blog-123.post-{identifier}"},
                        "title": {"$t": f"Post {identifier}"},
                        "published": {"$t": "2026-11-27T00:24:00+01:00"},
                        "updated": {"$t": "2026-11-28T00:24:00+01:00"},
                        "author": [{"name": {"$t": "Test author"}}],
                        "category": [{"term": "Opera"}],
                        "link": [{"rel": "alternate", "href": f"{site}/2026/11/post-{identifier}.html"}],
                        "summary": {"$t": "A teaser, never used as full text"},
                    }
                    for identifier in identifiers
                ],
            }
        }
    )


def detail(post):
    return f"""
        <link rel="canonical" href="{post.url}">
        <h3 class="post-title">{post.title}</h3>
        <div class="post-body entry-content" id="post-body-{post.external_id}">
          <div><b>Opening</b><br>First <i>scene</i>.</div>
          <a name="more"></a><div>After the jump. <a href="/reference">Reference</a></div>
          <div>Cast: Example performer</div>
          <script>tracking()</script><style>.ad{{}}</style><iframe>Video</iframe><img src="photo.jpg">
        </div>
        <div class="post-footer">Share this</div><div id="comments">Reader comment</div>
        <aside>Archive navigation</aside>"""


@pytest.mark.parametrize("site", blogspot.BLOGS.values())
def test_full_post_and_metadata_without_comments_or_teaser(site):
    total, posts = blogspot.parse_listing(listing([1], site=site), site + "/feeds/posts/default?alt=json")
    post = posts[0]
    article = blogspot.parse_detail(detail(post), post)
    assert total == 1
    assert article.authors == ["Test author"]
    assert article.keywords == ["Opera"]
    assert article.published_at == dt.datetime(2026, 11, 26, 23, 24, tzinfo=dt.UTC)
    assert article.modified_at == dt.datetime(2026, 11, 27, 23, 24, tzinfo=dt.UTC)
    assert article.source_metadata["blog_url"] == site
    for text in ("**Opening**", "*scene*", "After the jump.", "Reference", "Cast: Example performer"):
        assert text in article.body
    for text in ("Reader comment", "Share this", "Archive navigation", "teaser", "tracking", "Video", "photo.jpg"):
        assert text not in article.body


@pytest.mark.parametrize("failure", ["canonical", "id", "missing", "empty"])
def test_detail_rejects_wrong_or_missing_posts(failure):
    _, posts = blogspot.parse_listing(listing([1]), SITE + "/feeds/posts/default")
    post = posts[0]
    html = {
        "canonical": detail(post).replace(post.url, "https://example.com/post.html"),
        "id": detail(post).replace("post-body-1", "post-body-2"),
        "missing": "<html>Access denied</html>",
        "empty": f'<link rel="canonical" href="{post.url}"><div class="post-body" id="post-body-1"></div>',
    }[failure]
    with pytest.raises(ValueError):
        blogspot.parse_detail(html, post)


def test_listing_refuses_cross_blog_and_foreign_identities():
    url = SITE + "/feeds/posts/default"
    for data in (
        listing([1], site=blogspot.BLOGS["badisches-staatstheater-karlsruhe"]),
        listing([1]).replace("blog-123.post-1", "blog-999.post-1"),
        listing([1], site="https://example.com"),
    ):
        with pytest.raises(ValueError):
            blogspot.parse_listing(data, url)


def test_download_paginates_resumes_and_keeps_blog_ids_separate(tmp_path, monkeypatch):
    requests = []

    def fetch(_session, url):
        requests.append(url)
        parts = urlsplit(url)
        site = f"{parts.scheme}://{parts.netloc}"
        if parts.path == "/feeds/posts/default":
            query = parse_qs(parts.query)
            start, size = int(query["start-index"][0]), int(query["max-results"][0])
            return listing(list(range(start, min(start + size, 4))), total=3, site=site)
        identifier = int(parts.path.rsplit("-", 1)[1].removesuffix(".html"))
        _, posts = blogspot.parse_listing(listing([identifier], site=site), site + "/feeds/posts/default")
        return detail(posts[0])

    monkeypatch.setattr(blogspot, "PAGE_SIZE", 2)
    monkeypatch.setattr(blogspot._Fetcher, "fetch", AsyncMock(side_effect=fetch))
    assert asyncio.run(blogspot.download(tmp_path)) == 6
    for blog in blogspot.BLOGS:
        assert len(list((tmp_path / blog / "articles").glob("*.json"))) == 3
        assert json.loads((tmp_path / blog / "manifest.json").read_text())["complete"] is True
    requests.clear()
    assert asyncio.run(blogspot.download(tmp_path, limit=1)) == 2
    assert len(requests) == 2
    assert all("/feeds/posts/default?" in url for url in requests)
    assert not json.loads((tmp_path / "basta-ka" / "manifest.json").read_text())["complete"]
    path = tmp_path / "basta-ka" / "articles" / "1.json"
    path.write_text("{}")
    with pytest.raises(ValueError):
        asyncio.run(blogspot.download(tmp_path, blogs=["basta-ka"], limit=1))


@pytest.mark.parametrize("failure", ["repeated", "truncated", "changed-total", "http"])
def test_interrupted_download_never_claims_completeness(tmp_path, monkeypatch, failure):
    def fetch(_session, url):
        if "/feeds/posts/default?" in url:
            start = int(parse_qs(urlsplit(url).query)["start-index"][0])
            if start == 1:
                return listing([1], total=2)
            if failure == "http":
                raise TimeoutError("offline")
            return {
                "repeated": listing([1], total=2),
                "truncated": listing([], total=2),
                "changed-total": listing([2], total=3),
            }[failure]
        _, posts = blogspot.parse_listing(listing([1]), SITE + "/feeds/posts/default")
        return detail(posts[0])

    monkeypatch.setattr(blogspot, "PAGE_SIZE", 1)
    monkeypatch.setattr(blogspot._Fetcher, "fetch", AsyncMock(side_effect=fetch))
    with pytest.raises((ValueError, TimeoutError)):
        asyncio.run(blogspot.download(tmp_path, blogs=["basta-ka"]))
    destination = tmp_path / "basta-ka"
    assert (destination / "articles" / "1.json").exists()
    assert not json.loads((destination / "manifest.json").read_text())["complete"]


def test_empty_feed_and_empty_optional_lists_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(blogspot._Fetcher, "fetch", AsyncMock(return_value=listing([])))
    assert asyncio.run(blogspot.download(tmp_path, blogs=["basta-ka"])) == 0
    assert json.loads((tmp_path / "basta-ka" / "manifest.json").read_text())["complete"]
    data = listing([1]).replace('"author":', '"unused-author":').replace('"category":', '"unused-category":')
    _, posts = blogspot.parse_listing(data, SITE + "/feeds/posts/default")
    article = blogspot.parse_detail(detail(posts[0]), posts[0])
    path = tmp_path / "post.json"
    blogspot.write_json(path, article.model_dump(mode="json"))
    restored = blogspot.Article.model_validate_json(path.read_text())
    assert restored.authors == restored.keywords == []
