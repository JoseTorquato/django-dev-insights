"""Four harder views, each with an N+1 planted on purpose (for the evaluation
of coding agents). Do not copy these patterns: they are the bugs."""

from django.core.paginator import Paginator
from django.db.models import Prefetch
from django.http import JsonResponse
from django.shortcuts import render

from .models import Author, Book, Tag


def author_book_tags(request):
    # N+1 two levels deep: one query per author for their books, then one per
    # book for its tags
    authors = Author.objects.order_by("id")
    rows = {
        author.name: {
            book.title: sorted(tag.name for tag in book.tags.all())
            for book in author.book_set.all()
        }
        for author in authors
    }
    return JsonResponse({"authors": rows})


def tag_books(request):
    # already a Prefetch with its own queryset (books by title), and still an
    # N+1: the author of each prefetched book is loaded one at a time
    tags = Tag.objects.prefetch_related(
        Prefetch(
            "books",
            queryset=Book.objects.order_by("title"),
            to_attr="sorted_books",
        )
    ).order_by("id")
    rows = {
        tag.name: [f"{book.title} by {book.author.name}" for book in tag.sorted_books]
        for tag in tags
    }
    return JsonResponse({"tags": rows})


def books_paginated(request):
    # N+1 on one page: the author and the tags of each book of the page
    paginator = Paginator(Book.objects.order_by("id"), 3)
    page = paginator.get_page(request.GET.get("page"))
    rows = [
        {
            "title": book.title,
            "author": book.author.name,
            "tags": sorted(tag.name for tag in book.tags.all()),
        }
        for book in page
    ]
    return JsonResponse(
        {"page": page.number, "pages": paginator.num_pages, "books": rows}
    )


def book_ratings(request):
    # N+1 in a model property used by the template: Book.average_stars reads
    # the reviews of each book
    books = Book.objects.order_by("id")
    return render(request, "shop/book_ratings.html", {"books": books})
