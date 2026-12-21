from django.urls import path

from accounts import views

urlpatterns = [
    path("signup/", views.SignUp.as_view(), name="signup"),
    path(
        "extension-auth/done/",
        views.extension_auth_done,
        name="extension_auth_done",
    ),
    path(
        "extension-auth/<slug:session_id>/",
        views.extension_auth_authorize,
        name="extension_auth_authorize",
    ),
    path(
        "extension-tokens/",
        views.extension_tokens,
        name="extension_tokens",
    ),
]
