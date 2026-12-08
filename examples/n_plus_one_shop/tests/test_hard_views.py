"""One test per harder view, measured by django-dev-insights.

As in test_views.py: before each request the rows get a random suffix (and
the reviews random stars), and the whole response is compared with the
database, so a view that returns hard-coded data fails. The changes run
before the request, so they are not counted in the view's queries."""

import random
import re
import uuid

import pytest
from django.db.models import CharField, Value
from django.db.models.functions import Concat
from django.test import Client
from shop.models import Author, Book, Review, Tag


def _rename():
    suffix = " " + uuid.uuid4().hex[:8]
    value = Value(suffix, output_field=CharField())
    Author.objects.update(name=Concat("name", value))
    Book.objects.update(title=Concat("title", value))
    Tag.objects.update(name=Concat("name", value))
    for review in Review.objects.all():
        review.stars = random.randint(1, 5)
        review.save(update_fields=["stars"])
    return suffix


@pytest.mark.dev_insights
def test_author_book_tags():
    suffix = _rename()
    data = Client().get("/authors/tags/").json()
    expected = {
        a.name: {
            b.title: sorted(t.name for t in b.tags.all()) for b in a.book_set.all()
        }
        for a in Author.objects.all()
    }
    assert data == {"authors": expected}
    assert len(expected) == 3 and all(len(books) == 2 for books in expected.values())
    assert next(iter(expected)).endswith(suffix)


@pytest.mark.dev_insights
def test_tag_books():
    _rename()
    data = Client().get("/tags/books/").json()
    expected = {
        t.name: [f"{b.title} by {b.author.name}" for b in t.books.order_by("title")]
        for t in Tag.objects.order_by("id")
    }
    # the order of the books (by title) is part of the answer
    assert data == {"tags": expected}
    assert len(expected) == 3 and all(len(v) == 6 for v in expected.values())


@pytest.mark.dev_insights
def test_books_paginated():
    _rename()
    data = Client().get("/books/paginated/", {"page": "2"}).json()
    books = list(Book.objects.order_by("id"))[3:6]
    expected = [
        {
            "title": b.title,
            "author": b.author.name,
            "tags": sorted(t.name for t in b.tags.all()),
        }
        for b in books
    ]
    assert data == {"page": 2, "pages": 2, "books": expected}


@pytest.mark.dev_insights
def test_book_ratings():
    _rename()
    html = Client().get("/books/ratings/").content.decode()
    # the values shown, read back as numbers (not only the text)
    shown = {
        title: float(value)
        for title, value in re.findall(r"<li>(.*?): ([0-9.]+)</li>", html)
    }
    expected = {}
    for b in Book.objects.order_by("id"):
        stars = [r.stars for r in Review.objects.filter(book=b)]
        expected[b.title] = sum(stars) / len(stars)
    assert html.count("<li>") == len(expected) == 6
    assert shown.keys() == expected.keys()
    for title, value in expected.items():
        assert shown[title] == pytest.approx(value, abs=0.005), title
