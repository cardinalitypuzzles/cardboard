from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.views import generic
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .forms import PuzzlerCreationForm
from .models import ExtensionToken


class SignUp(generic.CreateView):
    form_class = PuzzlerCreationForm
    success_url = reverse_lazy("login")
    template_name = "registration/signup.html"


@never_cache
@login_required(login_url="/")
@require_http_methods(["GET", "POST"])
def extension_tokens(request):
    if request.method == "POST":
        if request.POST.get("revoke_all"):
            deleted_count, _ = ExtensionToken.objects.filter(user=request.user).delete()
            if deleted_count:
                messages.success(
                    request, f"Revoked {deleted_count} Chrome extension token(s)."
                )
        elif raw_token_id := request.POST.get("token_id"):
            try:
                token_id = int(raw_token_id)
            except ValueError:
                return HttpResponseBadRequest("Invalid token ID.")
            if 1 <= token_id <= 2**63 - 1:
                deleted_count, _ = ExtensionToken.objects.filter(
                    pk=token_id,
                    user=request.user,
                ).delete()
                if deleted_count:
                    messages.success(request, "Chrome extension token revoked.")
        return redirect("extension_tokens")

    tokens = ExtensionToken.objects.filter(user=request.user)
    return render(
        request,
        "accounts/extension_tokens.html",
        {"tokens": tokens},
    )
