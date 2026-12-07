from django.db import models


class Author(models.Model):
    name = models.CharField(max_length=50)

    class Meta:
        app_label = "testapp"


class Book(models.Model):
    title = models.CharField(max_length=50)
    author = models.ForeignKey(Author, on_delete=models.CASCADE)

    class Meta:
        app_label = "testapp"


# relations used by tests/test_suggest.py (select_related / prefetch_related)


class Profile(models.Model):
    owner = models.OneToOneField(
        Author, on_delete=models.CASCADE, related_name="profile"
    )
    bio = models.CharField(max_length=50, default="")

    class Meta:
        app_label = "testapp"


class Tag(models.Model):
    name = models.CharField(max_length=50)
    books = models.ManyToManyField(Book, related_name="tags")

    class Meta:
        app_label = "testapp"


class Review(models.Model):
    """Two FKs to the same table: the same query, two possible fixes."""

    writer = models.ForeignKey(
        Author, on_delete=models.CASCADE, related_name="reviews_written"
    )
    editor = models.ForeignKey(
        Author, on_delete=models.CASCADE, related_name="reviews_edited"
    )

    class Meta:
        app_label = "testapp"


# classes the suggestion must NOT misread (review of PR #9)


class Badge(models.Model):
    """A unique ForeignKey: author.badge_set is still a manager."""

    holder = models.ForeignKey(Author, on_delete=models.CASCADE, unique=True)

    class Meta:
        app_label = "testapp"


class AuthorProxy(Author):
    class Meta:
        proxy = True
        app_label = "testapp"


class Post(models.Model):
    """A ForeignKey to a proxy model."""

    poster = models.ForeignKey(AuthorProxy, on_delete=models.CASCADE)

    class Meta:
        app_label = "testapp"


class Animal(models.Model):
    name = models.CharField(max_length=50)

    class Meta:
        app_label = "testapp"


class Dog(Animal):
    """Multi-table inheritance."""

    breed = models.CharField(max_length=50)

    class Meta:
        app_label = "testapp"


class Comment(models.Model):
    """A GenericForeignKey: not a select_related candidate."""

    from django.contrib.contenttypes.fields import GenericForeignKey
    from django.contrib.contenttypes.models import ContentType

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    target = GenericForeignKey("content_type", "object_id")

    class Meta:
        app_label = "testapp"


class Note(models.Model):
    """For relation chains: note.book.author, note.book.tags."""

    book = models.ForeignKey(Book, on_delete=models.CASCADE)

    class Meta:
        app_label = "testapp"


# round 3 of the review: a model common to the lines, chains with two owners


class Letter(models.Model):
    sender = models.ForeignKey(Author, on_delete=models.CASCADE, related_name="+")
    receiver = models.ForeignKey(Author, on_delete=models.CASCADE, related_name="+")

    class Meta:
        app_label = "testapp"


class Parcel(models.Model):
    """Another model with a "sender" FK to the same table."""

    sender = models.ForeignKey(Author, on_delete=models.CASCADE, related_name="+")

    class Meta:
        app_label = "testapp"


class Box(models.Model):
    item = models.ForeignKey(Book, on_delete=models.CASCADE, related_name="+")

    class Meta:
        app_label = "testapp"


class Crate(models.Model):
    """Another model with an "item" FK to Book: two owners for one step."""

    item = models.ForeignKey(Book, on_delete=models.CASCADE, related_name="+")

    class Meta:
        app_label = "testapp"
