"""select_related / prefetch_related suggestions, from real N+1s (SQLite in
memory) recorded with QueryRecorder."""

import pytest
from django.db import connection

from dev_insights.formatters import format_output
from dev_insights.recorder import QueryRecorder
from dev_insights.suggest import format_suggestion, suggest
from testapp.db import create_tables, seed
from testapp.models import Author, Book, Profile, Review, Tag


@pytest.fixture(autouse=True)
def data():
    create_tables()
    seed(authors=3)
    authors = list(Author.objects.order_by("id"))
    books = list(Book.objects.order_by("id"))
    for author in authors:
        Profile.objects.create(owner=author)
    for i in range(3):
        tag = Tag.objects.create(name=f"tag {i}")
        tag.books.set(books)
    for i, author in enumerate(authors):
        Review.objects.create(writer=author, editor=authors[(i + 1) % 3])


def top_suggestion(run):
    with QueryRecorder() as rec:
        run()
    similar = rec.metrics()["similar_sqls"]
    assert similar, "expected an N+1"
    return similar[0].get("suggestion")


# ---- the four relation kinds, forward and reverse --------------------------------


def test_foreign_key_suggests_select_related():
    def run():
        for book in Book.objects.order_by("id"):
            book.author.name

    s = top_suggestion(run)
    assert s["code"] == 'Book.objects.select_related("author")'
    assert (s["method"], s["model"], s["field"], s["relation"]) == (
        "select_related",
        "testapp.Book",
        "author",
        "fk",
    )


def test_one_to_one_suggests_select_related_both_ways():
    def forward():
        for profile in Profile.objects.order_by("id"):
            profile.owner.name

    def reverse():
        for author in Author.objects.order_by("id"):
            author.profile.bio

    assert top_suggestion(forward)["code"] == 'Profile.objects.select_related("owner")'
    s = top_suggestion(reverse)
    assert s["code"] == 'Author.objects.select_related("profile")'
    assert s["relation"] == "reverse_one_to_one"


def test_many_to_many_suggests_prefetch_related_both_ways():
    def forward():
        for tag in Tag.objects.order_by("id"):
            list(tag.books.all())

    def reverse():
        for book in Book.objects.order_by("id"):
            list(book.tags.all())

    s = top_suggestion(forward)
    assert s["code"] == 'Tag.objects.prefetch_related("books")'
    assert s["relation"] == "m2m"
    s = top_suggestion(reverse)
    assert s["code"] == 'Book.objects.prefetch_related("tags")'
    assert s["relation"] == "reverse_m2m"


def test_reverse_foreign_key_suggests_prefetch_related():
    def run():
        for author in Author.objects.order_by("id"):
            list(author.book_set.all())

    s = top_suggestion(run)
    assert s["code"] == 'Author.objects.prefetch_related("book_set")'
    assert s["relation"] == "reverse_fk"


# ---- never guess ------------------------------------------------------------------


def test_no_suggestion_when_the_sql_is_not_a_relation():
    def run():
        with connection.cursor() as cursor:
            for name in ("author 0", "author 1", "author 2"):
                cursor.execute("SELECT id FROM testapp_author WHERE name = %s", [name])

    assert top_suggestion(run) is None


def test_no_suggestion_for_an_unknown_table_or_a_write():
    assert suggest('SELECT "x"."id" FROM "x" WHERE "x"."id" = ?') is None
    assert suggest('UPDATE "testapp_book" SET "title" = ? WHERE "id" = ?') is None
    assert suggest("") is None


def test_two_fks_to_the_same_table_use_the_line_that_ran_the_query():
    def by_name():
        for review in Review.objects.order_by("id"):
            review.writer.name

    s = top_suggestion(by_name)
    assert s["code"] == 'Review.objects.select_related("writer")'


def test_two_fks_and_a_line_that_names_neither_gives_nothing():
    def hidden():
        for review in Review.objects.order_by("id"):
            getattr(review, "edi" + "tor").name

    assert top_suggestion(hidden) is None


def test_same_fix_for_every_candidate_is_given_without_a_model():
    signature = (
        'SELECT "testapp_author"."id", "testapp_author"."name" '
        'FROM "testapp_author" WHERE "testapp_author"."id" = ? LIMIT ?'
    )
    # without a line to choose: Book.author, Profile.owner, Review.writer and
    # Review.editor all run this query, with different fixes
    assert suggest(signature) is None
    # backticks (MySQL) parse the same way
    assert suggest(signature.replace('"', "`")) is None


# ---- where it shows -----------------------------------------------------------------


def test_text_output_shows_the_suggestion():
    def run():
        for book in Book.objects.order_by("id"):
            book.author.name

    with QueryRecorder() as rec:
        run()
    text = format_output(
        {"path": "/books/", "total_time_ms": 1, "db_metrics": rec.metrics()}
    )
    assert 'try Book.objects.select_related("author") on the queryset' in text
    assert format_suggestion(None) == ""


def test_panel_shows_the_suggestion():
    from django.test import RequestFactory

    from dev_insights import store, views

    def run():
        for author in Author.objects.order_by("id"):
            list(author.book_set.all())

    with QueryRecorder() as rec:
        run()
    store.clear_history()
    store.record_metrics(
        {"path": "/a/", "total_time_ms": 1, "db_metrics": rec.metrics()}
    )
    html = views.panel_view(RequestFactory().get("/__dev_insights__/")).content.decode()
    assert "Author.objects.prefetch_related(&quot;book_set&quot;)" in html
    assert 'class="fix"' in html
