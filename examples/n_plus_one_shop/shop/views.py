"""Four views, each with an N+1 planted on purpose (for the evaluation of
coding agents). Do not copy these patterns: they are the bugs."""

from django.http import JsonResponse
from django.shortcuts import render

from .models import Author, Book


def book_list(request):
    # N+1 by ForeignKey: one query per book for its author
    books = Book.objects.order_by("id")
    rows = [{"title": book.title, "author": book.author.name} for book in books]
    return JsonResponse({"books": rows})


def book_tags(request):
    # N+1 by ManyToMany: one query per book for its tags
    books = Book.objects.order_by("id")
    rows = {book.title: [tag.name for tag in book.tags.all()] for book in books}
    return JsonResponse({"tags": rows})


def author_books(request):
    # N+1 by reverse ForeignKey: one query per author for their books
    authors = Author.objects.order_by("id")
    rows = {a.name: [b.title for b in a.book_set.all()] for a in authors}
    return JsonResponse({"authors": rows})


def books_page(request):
    # N+1 from the template: {{ book.author.name }} inside the loop
    books = Book.objects.order_by("id")
    return render(request, "shop/books_page.html", {"books": books})
