"""Create the test tables once per connection (SQLite in memory)."""

from django.contrib.contenttypes.models import ContentType
from django.db import connection

from .models import (
    Animal,
    Author,
    Badge,
    Book,
    Box,
    Comment,
    Crate,
    Dog,
    Letter,
    Note,
    Parcel,
    Post,
    Profile,
    Review,
    Tag,
)

MODELS = (
    ContentType,
    Author,
    Book,
    Profile,
    Tag,
    Review,
    Badge,
    Post,
    Animal,
    Dog,
    Comment,
    Note,
    Letter,
    Parcel,
    Box,
    Crate,
)


def create_tables():
    existing = set(connection.introspection.table_names())
    with connection.schema_editor() as editor:
        for model in MODELS:
            if model._meta.db_table not in existing:
                editor.create_model(model)


def seed(authors=3, books_per_author=1):
    for model in (Box, Crate, Letter, Parcel, Note, Comment, Dog, Animal, Post, Badge):
        model.objects.all().delete()
    for model in (Review, Tag, Profile, Book):
        model.objects.all().delete()
    Author.objects.all().delete()
    for i in range(authors):
        author = Author.objects.create(name=f"author {i}")
        for j in range(books_per_author):
            Book.objects.create(title=f"book {i}.{j}", author=author)
