from django.contrib import admin
from django.urls import include, path
from config.status import health, status_page


urlpatterns = [
    path("", status_page),
    path("api/health/", health),
    path("admin/", admin.site.urls),
    path("api/", include("contests.urls")),
]
