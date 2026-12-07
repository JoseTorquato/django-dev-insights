"""Tables and data for the tests (no migrations: SQLite in memory)."""

from django.db import connection

from .models import Author, Book, Review, Tag

AUTHORS = 3
BOOKS_PER_AUTHOR = 2


def create_tables():
    existing = set(connection.introspection.table_names())
    with connection.schema_editor() as editor:
        for model in (Author, Book, Tag, Review):
            if model._meta.db_table not in existing:
                editor.create_model(model)


def seed():
    for model in (Review, Tag, Book, Author):
        model.objects.all().delete()
    books = []
    for a in range(AUTHORS):
        author = Author.objects.create(name=f"author {a}")
        for b in range(BOOKS_PER_AUTHOR):
            book = Book.objects.create(title=f"book {a}.{b}", author=author)
            books.append(book)
            for stars in (3, 5):
                Review.objects.create(book=book, stars=stars)
    for name in ("python", "django", "sql"):
        Tag.objects.create(name=name).books.set(books)
