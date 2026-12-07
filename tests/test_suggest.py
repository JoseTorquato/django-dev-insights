"""select_related / prefetch_related suggestions, from real N+1s (SQLite in
memory) recorded with QueryRecorder."""

import pytest
from django.db import connection

from dev_insights.formatters import format_output
from dev_insights.recorder import QueryRecorder
from dev_insights.suggest import format_suggestion, suggest
from testapp.db import create_tables, seed
from testapp.models import Author, Badge, Book, Comment, Dog, Post, Profile, Review, Tag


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


# ---- review of PR #9: each class that got a WRONG suggestion now gets none ------


def count(run):
    with QueryRecorder() as rec:
        run()
    return rec.metrics()["query_count"]


def test_get_by_pk_in_a_loop_is_not_a_relation():
    def over_ids():
        for pk in Author.objects.values_list("pk", flat=True):
            Author.objects.get(pk=pk)

    def over_books():
        for book in Book.objects.order_by("id"):
            Author.objects.get(pk=book.author_id)

    assert top_suggestion(over_ids) is None
    assert top_suggestion(over_books) is None


def test_count_and_exists_in_a_loop_get_no_suggestion():
    def counts():
        for author in Author.objects.order_by("id"):
            Book.objects.filter(author_id=author.id).count()

    def exists():
        for author in Author.objects.order_by("id"):
            Book.objects.filter(author_id=author.id).exists()

    assert top_suggestion(counts) is None
    assert top_suggestion(exists) is None


def test_generic_foreign_key_gets_no_suggestion():
    from django.contrib.contenttypes.models import ContentType

    kind = ContentType.objects.get_for_model(Author)
    for author in Author.objects.all():
        Comment.objects.create(content_type=kind, object_id=author.pk)

    def run():
        for comment in Comment.objects.order_by("id"):
            comment.target.name

    assert top_suggestion(run) is None


def test_deferred_field_in_multi_table_inheritance_gets_no_suggestion():
    for i in range(3):
        Dog.objects.create(name=f"dog {i}", breed="mutt")

    def run():
        for dog in Dog.objects.only("breed").order_by("pk"):
            dog.name

    assert top_suggestion(run) is None


def test_no_origin_line_no_suggestion():
    signature = (
        'SELECT "testapp_book"."id", "testapp_book"."title", '
        '"testapp_book"."author_id" FROM "testapp_book" '
        'WHERE "testapp_book"."author_id" = ?'
    )
    assert suggest(signature, None) is None


def test_n_plus_one_from_a_template_gets_no_suggestion():
    from django.template import engines

    template = engines["django"].from_string(
        "{% for b in books %}{{ b.author.name }}{% endfor %}"
    )

    def run():
        template.render({"books": Book.objects.order_by("id")})

    assert top_suggestion(run) is None  # the origin is the render() line


def test_unique_foreign_key_reverse_is_a_manager_so_prefetch():
    for author in Author.objects.all():
        Badge.objects.create(holder=author)

    def run():
        for author in Author.objects.order_by("id"):
            list(author.badge_set.all())

    s = top_suggestion(run)
    assert s["code"] == 'Author.objects.prefetch_related("badge_set")'
    assert s["relation"] == "reverse_fk"

    def fixed():
        for author in Author.objects.prefetch_related("badge_set").order_by("id"):
            list(author.badge_set.all())

    assert (count(run), count(fixed)) == (4, 2)


def test_foreign_key_to_a_proxy_model():
    for author in Author.objects.all():
        Post.objects.create(poster_id=author.pk)

    def run():
        for post in Post.objects.order_by("id"):
            post.poster.name

    s = top_suggestion(run)
    assert s["code"] == 'Post.objects.select_related("poster")'

    def fixed():
        for post in Post.objects.select_related("poster").order_by("id"):
            post.poster.name

    assert (count(run), count(fixed)) == (4, 1)


def test_every_suggestion_applied_reduces_the_queries():
    """Before / after counts for each kind, with the suggestion applied
    (profiles and tags come from the ``data`` fixture)."""

    def fk(qs=Book.objects):
        for book in qs.order_by("id"):
            book.author.name

    def reverse_fk(qs=Author.objects):
        for author in qs.order_by("id"):
            list(author.book_set.all())

    def reverse_m2m(qs=Book.objects):
        for book in qs.order_by("id"):
            list(book.tags.all())

    def reverse_o2o(qs=Author.objects):
        for author in qs.order_by("id"):
            author.profile.bio

    assert top_suggestion(fk)["code"] == 'Book.objects.select_related("author")'
    assert (count(fk), count(lambda: fk(Book.objects.select_related("author")))) == (
        4,
        1,
    )
    assert (
        count(reverse_fk),
        count(lambda: reverse_fk(Author.objects.prefetch_related("book_set"))),
    ) == (4, 2)
    assert (
        count(reverse_m2m),
        count(lambda: reverse_m2m(Book.objects.prefetch_related("tags"))),
    ) == (4, 2)
    assert (
        count(reverse_o2o),
        count(lambda: reverse_o2o(Author.objects.select_related("profile"))),
    ) == (4, 1)
