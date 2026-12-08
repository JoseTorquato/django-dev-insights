from django.db import models


class Author(models.Model):
    name = models.CharField(max_length=50)

    class Meta:
        app_label = "shop"


class Book(models.Model):
    title = models.CharField(max_length=50)
    author = models.ForeignKey(Author, on_delete=models.CASCADE)

    class Meta:
        app_label = "shop"

    @property
    def average_stars(self):
        """Mean of the review stars (used by shop/book_ratings.html)."""
        stars = [review.stars for review in self.review_set.all()]
        return round(sum(stars) / len(stars), 2) if stars else None


class Tag(models.Model):
    name = models.CharField(max_length=50)
    books = models.ManyToManyField(Book, related_name="tags")

    class Meta:
        app_label = "shop"


class Review(models.Model):
    book = models.ForeignKey(Book, on_delete=models.CASCADE)
    stars = models.PositiveSmallIntegerField()

    class Meta:
        app_label = "shop"
