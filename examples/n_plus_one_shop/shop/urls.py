from django.urls import path

from . import views, views_hard

app_name = "shop"
urlpatterns = [
    path("books/", views.book_list, name="book_list"),
    path("tags/", views.book_tags, name="book_tags"),
    path("authors/", views.author_books, name="author_books"),
    path("books/page/", views.books_page, name="books_page"),
    # the harder ones
    path("authors/tags/", views_hard.author_book_tags, name="author_book_tags"),
    path("tags/books/", views_hard.tag_books, name="tag_books"),
    path("books/paginated/", views_hard.books_paginated, name="books_paginated"),
    path("books/ratings/", views_hard.book_ratings, name="book_ratings"),
]
