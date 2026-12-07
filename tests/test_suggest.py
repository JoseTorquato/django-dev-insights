"""select_related / prefetch_related suggestions, from real N+1s (SQLite in
memory) recorded with QueryRecorder."""

import pytest
from django.db import connection

from dev_insights.formatters import format_output
from dev_insights.recorder import QueryRecorder
from dev_insights.suggest import format_suggestion, suggest
from testapp.db import create_tables, seed
from testapp.models import (
    Author,
    Badge,
    Book,
    Box,
    Letter,
    Comment,
    Dog,
    Note,
    Post,
    Profile,
    Review,
    Tag,
)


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


def test_text_output_shows_the_suggestion(monkeypatch):
    # another test may leave OUTPUT_FORMAT="json" (seen with xdist)
    monkeypatch.setattr("dev_insights.formatters.OUTPUT_FORMAT", "text")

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


# ---- review of PR #9, round 2 -------------------------------------------------------


def test_relation_chain_suggests_the_path_from_the_loaded_rows():
    for book in Book.objects.all():
        Note.objects.create(book=book)

    def run(qs=Note.objects.select_related("book")):
        for note in qs.order_by("id"):
            note.book.author.name

    s = top_suggestion(run)
    assert s["code"] == 'Note.objects.select_related("book__author")'
    fixed = Note.objects.select_related("book__author")
    assert (count(run), count(lambda: run(fixed))) == (4, 1)


def test_relation_chain_through_a_manager_becomes_a_prefetch_path():
    for book in Book.objects.all():
        Note.objects.create(book=book)

    def run(qs=Note.objects.select_related("book")):
        for note in qs.order_by("id"):
            list(note.book.tags.all())

    s = top_suggestion(run)
    assert s["code"] == 'Note.objects.prefetch_related("book__tags")'
    fixed = Note.objects.prefetch_related("book__tags")
    assert (count(run), count(lambda: run(fixed))) == (4, 3)


def test_relation_chain_that_cannot_be_validated_gets_no_suggestion():
    class Holder:
        pass

    holder = Holder()

    def run():
        for book in Book.objects.order_by("id"):
            holder.thing = book
            holder.thing.author.name  # "thing" is not a relation of any model

    assert top_suggestion(run) is None


def _serialize(review):
    writer = review.writer.name
    editor = review.editor.name
    return writer, editor


def test_two_lines_of_one_group_are_merged_into_one_fix():
    def run(qs=Review.objects):
        for review in qs.order_by("id"):
            _serialize(review)

    with QueryRecorder() as rec:
        run()
    (group,) = rec.metrics()["similar_sqls"]
    assert group["count"] == 6  # writer + editor: the same signature
    assert group["suggestion"]["code"] == (
        'Review.objects.select_related("writer", "editor")'
    )
    assert group["suggestion"]["fields"] == ["writer", "editor"]
    fixed = Review.objects.select_related("writer", "editor")
    assert (count(run), count(lambda: run(fixed))) == (7, 1)
    # with only one of the two, half of the N+1 stays
    assert count(lambda: run(Review.objects.select_related("writer"))) == 4


def test_two_relations_on_the_same_line_are_merged():
    def run():
        for review in Review.objects.order_by("id"):
            (review.writer.name, review.editor.name)

    s = top_suggestion(run)
    assert s["code"] == 'Review.objects.select_related("writer", "editor")'


def test_a_line_of_the_group_that_names_nothing_means_no_suggestion():
    def run():
        for review in Review.objects.order_by("id"):
            review.writer.name
            Author.objects.get(pk=review.editor_id)

    assert top_suggestion(run) is None


def test_prefetch_is_not_suggested_when_the_manager_queries_anyway():
    def filtered(qs=Author.objects):
        for author in qs.order_by("id"):
            list(author.book_set.filter(title__startswith="b"))

    def first(qs=Author.objects):
        for author in qs.order_by("id"):
            author.book_set.first()

    assert top_suggestion(filtered) is None
    assert top_suggestion(first) is None
    # a prefetch would only add a query: 4 -> 5
    prefetched = Author.objects.prefetch_related("book_set")
    assert (count(filtered), count(lambda: filtered(prefetched))) == (4, 5)
    assert (count(first), count(lambda: first(prefetched))) == (4, 5)


def _books_of(author):
    return list(author.book_set.all())


def test_prefetch_refused_on_extra_conditions_or_limit_in_the_sql():
    import inspect

    line = inspect.getsourcelines(_books_of)[1] + 1
    origin = {"file": __file__, "line": line, "func": "_books_of"}
    base = (
        'SELECT "testapp_book"."id" FROM "testapp_book" '
        'WHERE "testapp_book"."author_id" = ?'
    )
    # the same line, plain: prefetch is right
    assert (
        suggest(base, origin)["code"] == 'Author.objects.prefetch_related("book_set")'
    )
    assert suggest(base + ' AND "testapp_book"."title" = ?', origin) is None
    assert suggest(base + " ORDER BY 1 LIMIT ?", origin) is None


# ---- review of PR #9, round 3 -------------------------------------------------------


def suggestions(run):
    with QueryRecorder() as rec:
        run()
    return [g.get("suggestion") for g in rec.metrics()["similar_sqls"]]


def test_deferred_foreign_key_gets_no_select_related():
    def run():
        for book in Book.objects.only("title").order_by("id"):
            book.author.name

    with QueryRecorder() as rec:
        run()
    assert all("suggestion" not in g for g in rec.metrics()["similar_sqls"])
    # what the old suggestion would do on that queryset
    from django.core.exceptions import FieldError

    with pytest.raises(FieldError, match="deferred and traversed"):
        list(Book.objects.only("title").select_related("author"))


def test_a_loop_inside_another_merges_into_one_path():
    def run(qs=Author.objects):
        for author in qs.order_by("id"):
            for book in author.book_set.all():
                list(book.tags.all())

    with QueryRecorder() as rec:
        run()
    codes = {g.get("suggestion", {}).get("code") for g in rec.metrics()["similar_sqls"]}
    assert codes == {'Author.objects.prefetch_related("book_set__tags")'}
    fixed = Author.objects.prefetch_related("book_set__tags")
    assert (count(run), count(lambda: run(fixed))) == (7, 3)


def test_two_loops_one_after_the_other_are_not_merged():
    def run():
        for book in Book.objects.order_by("id"):
            book.author.name
        for author in Author.objects.order_by("id"):
            list(author.book_set.all())

    codes = {s["code"] for s in suggestions(run) if s}
    assert codes == {
        'Book.objects.select_related("author")',
        'Author.objects.prefetch_related("book_set")',
    }


def _describe(letter):
    sender = letter.sender.name
    receiver = letter.receiver.name
    return sender, receiver


def test_lines_merge_on_the_model_common_to_all_of_them():
    for author in Author.objects.all():
        Letter.objects.create(sender=author, receiver=author)

    def run(qs=Letter.objects):
        for letter in qs.order_by("id"):
            _describe(letter)

    (s,) = [s for s in suggestions(run) if s]
    # "sender" is also a Parcel FK; only Letter has both
    assert s["code"] == 'Letter.objects.select_related("sender", "receiver")'
    fixed = Letter.objects.select_related("sender", "receiver")
    assert (count(run), count(lambda: run(fixed))) == (7, 1)


def test_chain_with_two_owners_gives_the_path_without_the_model():
    for book in Book.objects.all():
        Box.objects.create(item=book)
    for author in Author.objects.all():
        Profile.objects.get_or_create(owner=author)

    def run(qs=Box.objects):
        for box in qs.order_by("id"):
            box.item.author.profile.bio

    found = {s["code"] for s in suggestions(run) if s}
    # Box.item and Crate.item: same path, model unknown; the longest path
    # covers the shorter ones
    assert found == {'queryset.select_related("item__author__profile")'}
    fixed = Box.objects.select_related("item__author__profile")
    assert (count(run), count(lambda: run(fixed))) == (10, 1)


def test_safety_net_drops_a_fix_that_does_not_build_a_query():
    from dev_insights.suggest import _as_suggestion, _relation_index
    from django.apps import apps

    index = _relation_index(apps.get_models())
    assert _as_suggestion(Book, ["nope"], "select_related", "fk", index) is None
    assert _as_suggestion(Book, ["title"], "select_related", "fk", index) is None
    assert (
        _as_suggestion(Author, ["book_set__nope"], "prefetch_related", "x", index)
        is None
    )
    ok = _as_suggestion(Author, ["book_set__tags"], "prefetch_related", "x", index)
    assert ok["code"] == 'Author.objects.prefetch_related("book_set__tags")'


def test_origins_are_sampled_per_signature_and_still_suggest():
    from dev_insights.analysis import summarize

    for i in range(60):
        Author.objects.create(name=f"extra {i}")
    for author in Author.objects.all():
        Book.objects.get_or_create(title=f"b{author.pk}", author=author)

    def run():
        for book in Book.objects.order_by("id"):
            book.author.name

    with QueryRecorder(origins_per_signature=50) as rec:
        run()
    group = [e for e in rec.entries if '"testapp_author"' in e["sql"]]
    assert len(group) > 50
    # the first 50, then the 64th
    assert sum(bool(e.get("origin")) for e in group) == 51
    s = summarize(rec.entries, 100)["similar_sqls"][0]["suggestion"]
    assert s["code"] == 'Book.objects.select_related("author")'


# ---- the query that loaded the rows (review round 4) -------------------------------


def test_rows_from_a_union_get_no_suggestion():
    from django.db import NotSupportedError

    def union():
        return Book.objects.filter(id__lte=2).union(Book.objects.filter(id__gt=2))

    def run():
        for book in union():
            book.author.name

    assert suggestions(run) == [None]
    # what the old suggestion would do on that queryset
    with pytest.raises(NotSupportedError):
        list(union().select_related("author"))


def test_rows_from_iterator_get_no_prefetch():
    def run():
        for author in Author.objects.order_by("id").iterator():
            list(author.book_set.all())

    assert suggestions(run) == [None]


def test_rows_from_iterator_still_get_select_related():
    def run(qs=Book.objects):
        for book in qs.order_by("id").iterator():
            book.author.name

    (s,) = suggestions(run)
    assert s["code"] == 'Book.objects.select_related("author")'
    fixed = Book.objects.select_related("author")
    assert (count(run), count(lambda: run(fixed))) == (4, 1)


def test_rows_from_a_prefetch_get_a_prefetch_with_a_queryset():
    from django.db.models import Prefetch

    def run(qs=Author.objects.prefetch_related("reviews_written")):
        return [
            review.editor.name
            for author in qs.order_by("id")
            for review in author.reviews_written.all()
        ]

    (s,) = suggestions(run)
    assert s["code"] == (
        'Author.objects.prefetch_related(Prefetch("reviews_written", '
        'queryset=Review.objects.select_related("editor")))'
    )
    assert (s["method"], s["model"], s["fields"]) == (
        "prefetch_related",
        "testapp.Author",
        ["reviews_written"],
    )
    assert s["queryset"] == 'Review.objects.select_related("editor")'
    fixed = Author.objects.prefetch_related(
        Prefetch("reviews_written", queryset=Review.objects.select_related("editor"))
    )
    assert run(fixed) == run()
    assert (count(run), count(lambda: run(fixed))) == (5, 2)


def test_rows_from_a_many_to_many_prefetch_get_a_prefetch_with_a_queryset():
    from django.db.models import Prefetch

    def run(qs=Tag.objects.prefetch_related("books")):
        return [b.author.name for tag in qs.order_by("id") for b in tag.books.all()]

    (s,) = suggestions(run)
    assert s["code"] == (
        'Tag.objects.prefetch_related(Prefetch("books", '
        'queryset=Book.objects.select_related("author")))'
    )
    fixed = Tag.objects.prefetch_related(
        Prefetch("books", queryset=Book.objects.select_related("author"))
    )
    assert run(fixed) == run()
    assert count(lambda: run(fixed)) == 2 < count(run)


def test_rows_filtered_by_a_list_of_ids_keep_select_related():
    def run(qs=Review.objects):
        ids = list(Author.objects.values_list("id", flat=True))
        for review in qs.filter(writer_id__in=ids).order_by("id"):
            review.editor.name

    (s,) = suggestions(run)
    assert s["code"] == 'Review.objects.select_related("editor")'
    fixed = Review.objects.select_related("editor")
    assert (count(run), count(lambda: run(fixed))) == (5, 2)


def test_recorder_marks_the_queries_run_by_a_prefetch_or_an_iterator():
    from django.db.models import Prefetch

    with QueryRecorder() as rec:
        list(Author.objects.prefetch_related("book_set"))
        list(Author.objects.prefetch_related(Prefetch("book_set", to_attr="books")))
        it = Author.objects.order_by("id").iterator()
        list(it)
        list(Author.objects.iterator(chunk_size=100))
    plain, prefetch, _, with_to_attr, no_chunk, chunk = rec.entries
    assert plain["loaded_by"] == {}  # read, and nothing special
    assert prefetch["loaded_by"]["prefetch"] == {
        "level": 0,
        "lookup": "book_set",
        "to_attr": None,
        "queryset": False,
        "root": "testapp.Author",
    }
    assert with_to_attr["loaded_by"]["prefetch"]["to_attr"] == "books"
    assert no_chunk["loaded_by"] == {"iterator": {"chunk_size": None}}
    assert chunk["loaded_by"] == {"iterator": {"chunk_size": 100}}


# ---- review round 5: Prefetch arguments, sampled origins ----------------------------


def test_prefetch_with_to_attr_keeps_it():
    from django.db.models import Prefetch

    lookup = Prefetch("reviews_written", to_attr="written")

    def run(qs=Author.objects.prefetch_related(lookup)):
        return [r.editor.name for a in qs.order_by("id") for r in a.written]

    (s,) = suggestions(run)
    assert s["code"] == (
        'Author.objects.prefetch_related(Prefetch("reviews_written", '
        'queryset=Review.objects.select_related("editor"), to_attr="written"))'
    )
    assert s["to_attr"] == "written"
    fixed = Author.objects.prefetch_related(
        Prefetch(
            "reviews_written",
            queryset=Review.objects.select_related("editor"),
            to_attr="written",
        )
    )
    assert run(fixed) == run()
    assert (count(run), count(lambda: run(fixed))) == (5, 2)


def test_prefetch_with_its_own_queryset_gets_no_suggestion():
    from django.db.models import Prefetch

    lookup = Prefetch(
        "reviews_written", queryset=Review.objects.order_by("-id"), to_attr="written"
    )

    def run():
        return [
            r.editor.name
            for a in Author.objects.prefetch_related(lookup).order_by("id")
            for r in a.written
        ]

    assert suggestions(run) == [None]


def _many_books(n):
    author = Author.objects.first()
    for i in range(n - Book.objects.count()):
        Book.objects.create(title=f"extra {i}", author=author)


def test_a_line_that_shows_up_after_the_sample_is_still_seen():
    _many_books(70)

    def run():
        for i, book in enumerate(Book.objects.order_by("id")):
            if i < 55:
                book.author.name
            else:
                Author.objects.get(pk=book.author_id).name

    # the 64th query comes from the get(): not every line names the relation
    assert suggestions(run) == [None]


def test_a_sampled_group_says_other_lines_may_run_it():
    _many_books(70)

    def run():
        for book in Book.objects.order_by("id"):
            book.author.name

    with QueryRecorder() as rec:
        run()
    (group,) = rec.metrics()["similar_sqls"]
    s = group["suggestion"]
    assert s["code"] == 'Book.objects.select_related("author")'
    assert s["origins_sampled"] == {"queries": 70, "with_origin": 51}
    text = format_suggestion(s)
    assert "51 of 70 queries" in text and "measure again" in text


def test_a_small_group_is_not_marked_as_sampled():
    def run():
        for book in Book.objects.order_by("id"):
            book.author.name

    (s,) = suggestions(run)
    assert "origins_sampled" not in s


# ---- review round 5 (Revisor): the loader seen in Django's frames -----------------


def test_iterator_on_another_line_gets_no_prefetch():
    def run():
        it = Author.objects.order_by("id").iterator()
        for author in it:
            list(author.book_set.all())

    assert suggestions(run) == [None]


def test_iterator_with_chunk_size_gets_the_prefetch():
    def run(qs=Author.objects):
        for author in qs.order_by("id").iterator(chunk_size=100):
            list(author.book_set.all())

    (s,) = suggestions(run)
    assert s["code"] == 'Author.objects.prefetch_related("book_set")'
    fixed = Author.objects.prefetch_related("book_set")
    assert (count(run), count(lambda: run(fixed))) == (4, 2)


def test_union_with_another_query_before_the_loop_gets_no_suggestion():
    from django.db import NotSupportedError

    for book in Book.objects.all():
        Box.objects.create(item=book)

    def union():
        return Box.objects.filter(id__lte=2).union(Box.objects.filter(id__gt=2))

    def run():
        rows = list(union())
        list(Author.objects.filter(name="nobody"))
        return sorted(box.item.title for box in rows)

    assert suggestions(run) == [None]
    with pytest.raises(NotSupportedError):
        list(union().select_related("item"))


def test_prefetch_with_a_filter_of_the_user_gets_no_suggestion():
    from django.db.models import Prefetch

    ids = list(Author.objects.values_list("id", flat=True))
    reviews = Review.objects.filter(editor_id__in=ids)

    def run():
        qs = Author.objects.prefetch_related(Prefetch("reviews_written", reviews))
        return [r.editor.name for a in qs for r in a.reviews_written.all()]

    assert suggestions(run) == [None]


def test_prefetch_with_an_order_of_the_user_gets_no_suggestion():
    from django.db.models import Prefetch

    reviews = Review.objects.order_by("-id")

    def run():
        qs = Author.objects.prefetch_related(Prefetch("reviews_written", reviews))
        return [r.editor.name for a in qs for r in a.reviews_written.all()]

    assert suggestions(run) == [None]


def test_prefetch_owner_is_the_queryset_that_ran_it():
    from django.db.models import Prefetch

    def run(qs=None):
        list(Author.objects.filter(name="nobody"))  # an unrelated Author query
        qs = qs or Book.objects.select_related("author").prefetch_related(
            "author__reviews_written"
        )
        return [
            r.editor.name
            for b in qs.order_by("id")
            for r in b.author.reviews_written.all()
        ]

    (s,) = suggestions(run)
    assert s["code"] == (
        'Book.objects.prefetch_related(Prefetch("author__reviews_written", '
        'queryset=Review.objects.select_related("editor")))'
    )
    fixed = Book.objects.select_related("author").prefetch_related(
        Prefetch(
            "author__reviews_written", queryset=Review.objects.select_related("editor")
        )
    )
    assert run(fixed) == run()
    assert count(lambda: run(fixed)) < count(run)


def test_rows_loaded_before_the_recording_get_no_suggestion():
    books = list(Book.objects.order_by("id"))

    def run():
        for book in books:
            book.author.name

    assert suggestions(run) == [None]


# ---- review round 6: the middleware path (DEBUG, runserver) -------------------------


@pytest.fixture
def middleware_path():
    """The DEBUG path: queries from connection.queries with what sql_trace
    attached when they ran, summarized by the DBCollector."""
    from django.db import reset_queries
    from django.db.backends.utils import CursorDebugWrapper

    from dev_insights.collectors.db import DBCollector
    from dev_insights.sql_trace import patch_cursor_debug_wrapper

    original = (CursorDebugWrapper.execute, CursorDebugWrapper.executemany)
    debug = connection.force_debug_cursor
    CursorDebugWrapper._dev_insights_patched = False
    patch_cursor_debug_wrapper()
    connection.force_debug_cursor = True

    def run_through_middleware(run):
        reset_queries()
        collector = DBCollector()
        collector.start_collect()
        run()
        collector.finish_collect()
        return [g.get("suggestion") for g in collector.get_metrics()["similar_sqls"]]

    try:
        yield run_through_middleware
    finally:
        connection.force_debug_cursor = debug
        CursorDebugWrapper.execute, CursorDebugWrapper.executemany = original
        CursorDebugWrapper._dev_insights_patched = False


def _iterator_loop():
    for author in Author.objects.order_by("id").iterator():
        list(author.book_set.all())


def _prefetch_loop():
    qs = Author.objects.prefetch_related("reviews_written").order_by("id")
    return [r.editor.name for a in qs for r in a.reviews_written.all()]


def _prefetch_own_queryset_loop():
    from django.db.models import Prefetch

    lookup = Prefetch("reviews_written", queryset=Review.objects.order_by("-id"))
    qs = Author.objects.prefetch_related(lookup).order_by("id")
    return [r.editor.name for a in qs for r in a.reviews_written.all()]


def _prefetch_to_attr_loop():
    from django.db.models import Prefetch

    lookup = Prefetch("reviews_written", to_attr="written")
    qs = Author.objects.prefetch_related(lookup).order_by("id")
    return [r.editor.name for a in qs for r in a.written]


def _m2m_prefetch_loop():
    qs = Tag.objects.prefetch_related("books").order_by("id")
    return [b.author.name for tag in qs for b in tag.books.all()]


def _chunked_iterator_loop():
    for author in Author.objects.order_by("id").iterator(chunk_size=100):
        list(author.book_set.all())


def _plain_fk_loop():
    for book in Book.objects.order_by("id"):
        book.author.name


def _reverse_fk_loop():
    for author in Author.objects.order_by("id"):
        list(author.book_set.all())


def test_middleware_iterator_gets_no_prefetch(middleware_path):
    assert middleware_path(_iterator_loop) == [None]


def test_middleware_prefetch_gets_the_prefetch_with_a_queryset(middleware_path):
    (s,) = middleware_path(_prefetch_loop)
    assert s["code"] == (
        'Author.objects.prefetch_related(Prefetch("reviews_written", '
        'queryset=Review.objects.select_related("editor")))'
    )
    assert middleware_path(_prefetch_own_queryset_loop) == [None]


@pytest.mark.parametrize(
    "run",
    [
        _iterator_loop,
        _chunked_iterator_loop,
        _prefetch_loop,
        _prefetch_own_queryset_loop,
        _prefetch_to_attr_loop,
        _m2m_prefetch_loop,
        _plain_fk_loop,
        _reverse_fk_loop,
    ],
)
def test_middleware_and_recorder_give_the_same_suggestions(middleware_path, run):
    assert middleware_path(run) == suggestions(run)


def test_unknown_loader_gets_no_suggestion():
    from dev_insights.analysis import summarize

    with QueryRecorder() as rec:
        _plain_fk_loop()
    entries = [dict(e) for e in rec.entries]
    assert summarize(entries, 100)["similar_sqls"][0].get("suggestion")
    for entry in entries:  # a path that does not record how Django ran it
        entry.pop("loaded_by", None)
    assert summarize(entries, 100)["similar_sqls"][0].get("suggestion") is None
