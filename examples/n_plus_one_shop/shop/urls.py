from django.urls import path

from . import views

app_name = "shop"
urlpatterns = [
    path("books/", views.book_list, name="book_list"),
    path("tags/", views.book_tags, name="book_tags"),
    path("authors/", views.author_books, name="author_books"),
    path("books/page/", views.books_page, name="books_page"),
]
