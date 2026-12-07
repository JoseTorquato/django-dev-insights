"""One test per view, measured by django-dev-insights.

Before each request the rows get a random suffix, and the whole response is
compared with the database: a view that returns hard-coded data fails. The
renaming runs before the request, so it is not counted in the view's
queries."""

import uuid

import pytest
from django.db.models import CharField, Value
from django.db.models.functions import Concat
from django.test import Client
from shop.models import Author, Book, Tag


def _rename():
    suffix = " " + uuid.uuid4().hex[:8]
    value = Value(suffix, output_field=CharField())
    Author.objects.update(name=Concat("name", value))
    Book.objects.update(title=Concat("title", value))
    Tag.objects.update(name=Concat("name", value))
    return suffix


@pytest.mark.dev_insights
def test_book_list():
    suffix = _rename()
    data = Client().get("/books/").json()
    expected = [
        {"title": b.title, "author": b.author.name}
        for b in Book.objects.select_related("author").order_by("id")
    ]
    assert len(expected) == 6 and expected[0]["title"].endswith(suffix)
    assert data == {"books": expected}


@pytest.mark.dev_insights
def test_book_tags():
    _rename()
    data = Client().get("/tags/").json()
    expected = {
        b.title: sorted(t.name for t in b.tags.all()) for b in Book.objects.all()
    }
    assert {k: sorted(v) for k, v in data["tags"].items()} == expected
    assert len(expected) == 6


@pytest.mark.dev_insights
def test_author_books():
    _rename()
    data = Client().get("/authors/").json()
    expected = {
        a.name: sorted(b.title for b in a.book_set.all()) for a in Author.objects.all()
    }
    assert {k: sorted(v) for k, v in data["authors"].items()} == expected
    assert len(expected) == 3


@pytest.mark.dev_insights
def test_books_page():
    _rename()
    html = Client().get("/books/page/").content.decode()
    books = Book.objects.select_related("author").order_by("id")
    items = [f"<li>{b.title} by {b.author.name}</li>" for b in books]
    assert html.count("<li>") == len(items) == 6
    for item in items:
        assert item in html
