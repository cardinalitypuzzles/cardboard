from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse, reverse_lazy
from django.views import generic
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .forms import PuzzlerCreationForm
from .models import ExtensionAuthSession, ExtensionToken


class SignUp(generic.CreateView):
    form_class = PuzzlerCreationForm
    success_url = reverse_lazy("login")
    template_name = "registration/signup.html"


def _redirect_done(status):
    return redirect(f"{reverse('extension_auth_done')}?status={status}")


@never_cache
@require_http_methods(["GET"])
def extension_auth_done(request):
    result = request.GET.get("status")
    state = result if result in ("approved", "denied") else "expired"
    return render(request, "accounts/extension_auth.html", {"state": state})


@never_cache
@require_http_methods(["GET", "POST"])
def extension_auth_authorize(request, session_id):
    session = ExtensionAuthSession.objects.filter(session_id=session_id).first()
    if session is None or session.is_expired():
        return render(
            request,
            "accounts/extension_auth.html",
            {"state": "expired"},
            status=410 if session is not None else 404,
        )

    if not request.user.is_authenticated:
        if request.method == "POST":
            return redirect("extension_auth_authorize", session_id=session.session_id)
        return render(
            request,
            "accounts/extension_auth.html",
            {"state": "login_required", "session": session},
        )

    if not request.user.is_active:
        return render(
            request,
            "accounts/extension_auth.html",
            {"state": "denied"},
            status=403,
        )

    if request.method == "POST":
        action = request.POST.get("action")
        if action not in ("approve", "deny"):
            return HttpResponseBadRequest("Invalid action.")

        done_status = None
        code_error = None
        expired = False
        locked = None
        with transaction.atomic():
            locked = (
                ExtensionAuthSession.objects.select_for_update()
                .filter(pk=session.pk)
                .first()
            )
            if locked is None or locked.is_expired():
                expired = True
            elif locked.status != ExtensionAuthSession.STATUS_PENDING:
                done_status = (
                    "approved"
                    if locked.status == ExtensionAuthSession.STATUS_APPROVED
                    else "denied"
                )
            elif action == "deny":
                locked.status = ExtensionAuthSession.STATUS_DENIED
                locked.save(update_fields=["status"])
                done_status = "denied"
            else:
                submitted_code = request.POST.get("user_code", "")
                if not locked.verify_user_code(submitted_code):
                    locked.failed_code_attempts += 1
                    if (
                        locked.failed_code_attempts
                        >= ExtensionAuthSession.MAX_CODE_ATTEMPTS
                    ):
                        locked.status = ExtensionAuthSession.STATUS_DENIED
                        locked.save(update_fields=["failed_code_attempts", "status"])
                        done_status = "denied"
                    else:
                        locked.save(update_fields=["failed_code_attempts"])
                        remaining = (
                            ExtensionAuthSession.MAX_CODE_ATTEMPTS
                            - locked.failed_code_attempts
                        )
                        code_error = (
                            "Verification code did not match. "
                            f"{remaining} attempt(s) remaining."
                        )
                else:
                    locked.status = ExtensionAuthSession.STATUS_APPROVED
                    locked.user = request.user
                    locked.save(update_fields=["status", "user"])
                    done_status = "approved"

        if expired:
            return render(
                request,
                "accounts/extension_auth.html",
                {"state": "expired"},
                status=410,
            )
        if code_error:
            return render(
                request,
                "accounts/extension_auth.html",
                {"state": "confirm", "session": locked, "code_error": code_error},
                status=400,
            )
        return _redirect_done(done_status)

    if session.status == ExtensionAuthSession.STATUS_APPROVED:
        return _redirect_done("approved")
    if session.status == ExtensionAuthSession.STATUS_DENIED:
        return _redirect_done("denied")

    return render(
        request,
        "accounts/extension_auth.html",
        {"state": "confirm", "session": session},
    )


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
