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
