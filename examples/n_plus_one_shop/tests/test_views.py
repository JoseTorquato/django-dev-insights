"""One test per view, measured by django-dev-insights."""

import pytest
from django.test import Client


@pytest.mark.dev_insights
def test_book_list():
    data = Client().get("/books/").json()
    assert len(data["books"]) == 6
    assert data["books"][0] == {"title": "book 0.0", "author": "author 0"}


@pytest.mark.dev_insights
def test_book_tags():
    data = Client().get("/tags/").json()
    assert data["tags"]["book 0.0"] == ["python", "django", "sql"]


@pytest.mark.dev_insights
def test_author_books():
    data = Client().get("/authors/").json()
    assert data["authors"]["author 1"] == ["book 1.0", "book 1.1"]


@pytest.mark.dev_insights
def test_books_page():
    html = Client().get("/books/page/").content.decode()
    assert html.count("<li>") == 6
    assert "book 2.1 by author 2" in html
