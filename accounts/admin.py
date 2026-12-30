from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin

from .forms import PuzzlerChangeForm, PuzzlerCreationForm
from .models import ExtensionToken, Puzzler


class PuzzlerAdmin(UserAdmin):
    add_form = PuzzlerCreationForm
    form = PuzzlerChangeForm
    model = Puzzler
    list_display = [
        "email",
        "username",
    ]


class ExtensionTokenAdmin(admin.ModelAdmin):
    list_display = [
        "user",
        "name",
        "token_prefix",
        "created_at",
        "last_used_at",
        "expires_at",
    ]
    list_select_related = ["user"]
    readonly_fields = [
        "user",
        "token_prefix",
        "token_hash",
        "created_at",
        "last_used_at",
    ]
    search_fields = ["user__username", "user__email", "name", "token_prefix"]

    def has_add_permission(self, request):
        return False


admin.site.register(Puzzler, PuzzlerAdmin)
admin.site.register(ExtensionToken, ExtensionTokenAdmin)
