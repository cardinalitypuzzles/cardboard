import datetime
import logging
import re

from dateutil import tz
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from guardian.shortcuts import get_objects_for_user
from rest_framework import status, viewsets
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

import chat.tasks
import google_api_lib
import google_api_lib.tasks
from accounts.models import ExtensionAuthSession, ExtensionToken
from answers.models import Answer
from chat.models import ChatRoom
from hunts.models import Hunt
from puzzles.models import Puzzle, PuzzleModelError, is_ancestor
from puzzles.puzzle_tag import META_COLOR, PuzzleTag, PuzzleTagColor

from .permissions import HuntAccessPermission, HuntAdminPermission
from .serializers import (
    AnswerSerializer,
    HuntSerializer,
    PuzzleNotesSerializer,
    PuzzleSerializer,
    PuzzleTagSerializer,
)

logger = logging.getLogger(__name__)

# Right now IsAuthenticated ensures that only logged-in users
# can use the API, but it does not test permissions beyond that.
# TODO: per-hunt user permissions/authentication


class HuntViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, HuntAdminPermission]
    serializer_class = HuntSerializer
    queryset = Hunt.objects.all()
    # Keeps every route's hunt reachable the same way, rather than using pk
    lookup_url_kwarg = "hunt_id"


class AnswerViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, HuntAccessPermission]
    serializer_class = AnswerSerializer

    @staticmethod
    def _maybe_update_meta_sheets_for_feeder(feeder):
        if google_api_lib.enabled():
            for meta in feeder.metas.all():
                google_api_lib.tasks.update_meta_and_metameta_sheets_delayed(meta)

    def get_queryset(self):
        puzzle_id = self.kwargs["puzzle_id"]
        return Answer.objects.filter(puzzle__id=puzzle_id)

    @staticmethod
    def _maybe_update_sheets_title(puzzle):
        if google_api_lib.enabled() and puzzle.sheet:
            google_api_lib.tasks.rename_sheet.delay(
                sheet_url=puzzle.sheet, name=puzzle.sheet_title()
            )

    def create(self, request, **kwargs):
        puzzle = None
        with transaction.atomic():
            puzzle = get_object_or_404(Puzzle, pk=self.kwargs["puzzle_id"])
            serializer = self.get_serializer(
                data=request.data, context={"puzzle": puzzle}
            )
            serializer.is_valid(raise_exception=True)
            text = serializer.validated_data["text"]
            answer = Answer(text=text, puzzle=puzzle)
            if puzzle.hunt.settings.answer_queue_enabled:
                puzzle.status = Puzzle.PENDING
            else:
                # If no answer queue, we assume that the submitted answer is the
                # correct answer.
                puzzle.status = Puzzle.SOLVED
                answer.status = Answer.CORRECT
                puzzle.answer = answer.text
                if puzzle.chat_room:
                    transaction.on_commit(
                        lambda: chat.tasks.handle_puzzle_solved.delay(
                            puzzle.id, answer.text
                        )
                    )
                    transaction.on_commit(
                        lambda: chat.tasks.cleanup_puzzle_channels.apply_async(
                            args=(puzzle.id,), countdown=1800  # clean up in 30 minutes
                        )
                    )
                answer.save()
                transaction.on_commit(
                    lambda: AnswerViewSet._maybe_update_meta_sheets_for_feeder(puzzle)
                )
                transaction.on_commit(
                    lambda: AnswerViewSet._maybe_update_sheets_title(puzzle)
                )

            puzzle.save()

        return Response(PuzzleSerializer(puzzle).data)

    def destroy(self, request, pk=None, **kwargs):
        puzzle = None
        with transaction.atomic():
            answer = self.get_object()
            puzzle = get_object_or_404(Puzzle, pk=self.kwargs["puzzle_id"])
            was_backsolved = puzzle.is_backsolved()
            answer.hard_delete()
            # If a SOLVED puzzle has no more correct answers, revert status to SOLVING.
            if (
                not puzzle.guesses.filter(status=Answer.CORRECT)
                and puzzle.status == Puzzle.SOLVED
            ) or (not puzzle.guesses.all() and puzzle.status == Puzzle.PENDING):
                puzzle.status = Puzzle.SOLVING
                if puzzle.chat_room:
                    transaction.on_commit(
                        lambda: chat.tasks.handle_puzzle_unsolved.delay(puzzle.id)
                    )
                elif settings.CHAT_DEFAULT_SERVICE:
                    # recreate chat if they had already been cleaned up from being marked as SOLVED
                    transaction.on_commit(
                        lambda: chat.tasks.create_channels_for_puzzle.delay(puzzle.id)
                    )
                # remove backsolve tag if puzzle is no longer solved
                if was_backsolved:
                    backsolve_tag = PuzzleTag.objects.filter(
                        name__iexact=PuzzleTag.BACKSOLVED, hunt=puzzle.hunt
                    )

                    puzzle.tags.remove(backsolve_tag[0])

                puzzle.save()

            transaction.on_commit(
                lambda: AnswerViewSet._maybe_update_sheets_title(puzzle)
            )
            transaction.on_commit(
                lambda: AnswerViewSet._maybe_update_meta_sheets_for_feeder(puzzle)
            )

        return Response(PuzzleSerializer(puzzle).data)

    def partial_update(self, request, pk=None, **kwargs):
        puzzle = None
        with transaction.atomic():
            answer = self.get_object()
            old_answer = answer.text
            super().partial_update(request, pk, **kwargs)

            puzzle = get_object_or_404(Puzzle, pk=self.kwargs["puzzle_id"])

            serializer = self.get_serializer(answer, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            new_answer = data["text"]

            if old_answer == new_answer:
                return Response(PuzzleSerializer(puzzle).data)

            transaction.on_commit(
                lambda: AnswerViewSet._maybe_update_meta_sheets_for_feeder(puzzle)
            )

            if puzzle.chat_room:
                transaction.on_commit(
                    lambda: chat.tasks.handle_answer_change.delay(
                        puzzle.id, old_answer, new_answer
                    )
                )

            transaction.on_commit(
                lambda: AnswerViewSet._maybe_update_sheets_title(puzzle)
            )

        return Response(PuzzleSerializer(puzzle).data)


class PuzzleViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, HuntAccessPermission]
    serializer_class = PuzzleSerializer

    def get_queryset(self):
        hunt_id = self.kwargs["hunt_id"]
        hunt = get_object_or_404(Hunt.objects.select_related("settings"), pk=hunt_id)
        before_time = (
            datetime.datetime.now(tz=tz.UTC) - hunt.settings.active_user_lookback
        )

        return (
            Puzzle.objects.filter(hunt__id=hunt_id)
            .select_related("chat_room")
            .prefetch_related("metas", "feeders")
            .prefetch_related("tags")
            .prefetch_related(
                Prefetch(
                    "guesses",
                    queryset=Answer.objects.filter(status=Answer.CORRECT),
                    to_attr="_prefetched_correct_answers",
                )
            )
            .prefetch_related(
                Prefetch(
                    "active_users",
                    queryset=get_user_model()
                    .objects.filter(puzzle_activities__last_edit_time__gt=before_time)
                    .distinct(),
                    to_attr="_recent_editors",
                )
            )
            .prefetch_related(
                Prefetch(
                    "active_users",
                    queryset=get_user_model()
                    .objects.filter(puzzle_activities__num_edits__gt=5)
                    .order_by("-puzzle_activities__num_edits"),
                    to_attr="_top_editors",
                )
            )
            .prefetch_related("puzzle_activities")
        )

    def destroy(self, request, pk=None, **kwargs):
        with transaction.atomic():
            puzzle = self.get_object()
            if not puzzle.can_delete():
                return Response(
                    {
                        "detail": "Metapuzzles can only be deleted or made non-meta if no "
                        "other puzzles are assigned to it."
                    },
                    status=400,
                )
            puzzle.delete()

        return Response({})

    def partial_update(self, request, pk=None, **kwargs):
        puzzle = None
        try:
            with transaction.atomic():
                puzzle = self.get_object()
                old_name = puzzle.name
                serializer = self.get_serializer(
                    puzzle, data=request.data, partial=True
                )
                serializer.is_valid(raise_exception=True)
                data = serializer.validated_data
                new_url = data.get("url", puzzle.url)
                url_changed = new_url != puzzle.url
                new_is_meta = data.get("is_meta", puzzle.is_meta)
                meta_status_changed = new_is_meta != puzzle.is_meta
                puzzle.update_metadata(
                    new_name=data.get("name", puzzle.name),
                    new_url=new_url,
                    new_is_meta=new_is_meta,
                )
                if "status" in data:
                    old_status = puzzle.status
                    puzzle.status = data["status"]
                    puzzle.save()
                    if puzzle.status == Puzzle.SOLVED:
                        if puzzle.chat_room:
                            # TODO: handle multiple answers here
                            transaction.on_commit(
                                lambda: chat.tasks.handle_puzzle_solved.delay(
                                    puzzle.id,
                                    puzzle.guesses.filter(status=Answer.CORRECT)
                                    .first()
                                    .text,
                                )
                            )
                            transaction.on_commit(
                                lambda: chat.tasks.cleanup_puzzle_channels.apply_async(
                                    args=(puzzle.id,),
                                    countdown=1800,  # clean up in 30 minutes
                                )
                            )
                        transaction.on_commit(
                            lambda: AnswerViewSet._maybe_update_sheets_title(puzzle)
                        )
                    elif old_status == Puzzle.SOLVED and puzzle.status != Puzzle.SOLVED:
                        if puzzle.chat_room:
                            transaction.on_commit(
                                lambda: chat.tasks.handle_puzzle_unsolved.delay(
                                    puzzle.id
                                )
                            )
                        transaction.on_commit(
                            lambda: AnswerViewSet._maybe_update_sheets_title(puzzle)
                        )

                if "name" in data and data["name"] != old_name:
                    if puzzle.chat_room:
                        puzzle.chat_room.name = data["name"]
                        puzzle.chat_room.save()
                        transaction.on_commit(
                            lambda: chat.tasks.handle_puzzle_rename.delay(
                                puzzle.id, old_name, data["name"]
                            )
                        )
                    transaction.on_commit(
                        lambda: AnswerViewSet._maybe_update_sheets_title(puzzle)
                    )

                if url_changed and google_api_lib.enabled():
                    transaction.on_commit(
                        lambda: google_api_lib.tasks.add_puzzle_link_to_sheet.delay(
                            new_url, puzzle.sheet
                        )
                    )
                if puzzle.is_meta and google_api_lib.enabled():
                    transaction.on_commit(
                        lambda: google_api_lib.tasks.update_meta_and_metameta_sheets_delayed(
                            puzzle
                        )
                    )

                if meta_status_changed and puzzle.chat_room:
                    transaction.on_commit(
                        lambda: chat.tasks.handle_puzzle_meta_change.delay(puzzle.id)
                    )

                if (
                    "create_channels" in request.data
                    and request.data["create_channels"]
                    and puzzle.chat_room
                    and not puzzle.chat_room.text_channel_id
                ):
                    transaction.on_commit(
                        lambda: chat.tasks.create_channels_for_puzzle.delay(puzzle.id)
                    )

        except PuzzleModelError as e:
            return Response(
                {"detail": str(e)},
                status=400,
            )

        return Response(PuzzleSerializer(puzzle).data)

    def create(self, request, **kwargs):
        puzzle = None
        with transaction.atomic():
            hunt = get_object_or_404(Hunt, pk=self.kwargs["hunt_id"])
            serializer = self.get_serializer(data=request.data, context={"hunt": hunt})
            serializer.is_valid(raise_exception=True)

            name = serializer.validated_data["name"]

            if settings.CHAT_DEFAULT_SERVICE:
                chat_room = ChatRoom.objects.create(
                    service=settings.CHAT_DEFAULT_SERVICE, name=name
                )
                transaction.on_commit(
                    lambda: chat.tasks.announce_puzzle_unlock.delay(puzzle.id)
                )
                if (
                    "create_channels" in request.data
                    and request.data["create_channels"]
                ):
                    transaction.on_commit(
                        lambda: chat.tasks.create_channels_for_puzzle.delay(puzzle.id)
                    )
            else:
                logger.warning("Chat room not created for puzzle %s" % name)
                chat_room = None

            puzzle = serializer.save(hunt=hunt, chat_room=chat_room)

            if "assigned_meta" in request.data and request.data["assigned_meta"]:
                meta = get_object_or_404(
                    Puzzle, name=request.data["assigned_meta"], hunt=puzzle.hunt
                )
                puzzle.metas.add(meta)

            if google_api_lib.enabled():
                transaction.on_commit(
                    lambda: google_api_lib.tasks.create_google_sheets.delay(puzzle.id)
                )
            else:
                logger.warning("Sheet not created for puzzle %s" % name)

        return Response(PuzzleSerializer(puzzle).data)


class PuzzleTagViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, HuntAccessPermission]
    serializer_class = PuzzleTagSerializer

    def get_queryset(self):
        puzzle_id = self.kwargs["puzzle_id"]
        return PuzzleTag.objects.filter(puzzles__id=puzzle_id)

    def destroy(self, request, pk=None, **kwargs):
        puzzle = None
        meta = None
        with transaction.atomic():
            tag = self.get_object()
            puzzle = get_object_or_404(Puzzle, pk=self.kwargs["puzzle_id"])
            if puzzle.name == tag.name and tag.is_meta:
                return Response(
                    {
                        "detail": "You cannot remove a meta's tag (%s) from itself"
                        % tag.name
                    },
                    status=400,
                )
            if tag.is_meta:
                meta = Puzzle.objects.get(name=tag.name, hunt=puzzle.hunt)
                # the post m2m hook will remove tag
                puzzle.metas.remove(meta)
            else:
                puzzle.tags.remove(tag)

            # clear db of dangling tags
            if not tag.is_default and not tag.puzzles.exists():
                tag.delete()

            if puzzle.chat_room:
                transaction.on_commit(
                    lambda: chat.tasks.handle_tag_removed.delay(puzzle.id, tag.name)
                )

            if tag.name.upper() == PuzzleTag.BACKSOLVED.upper():
                transaction.on_commit(
                    lambda: AnswerViewSet._maybe_update_sheets_title(puzzle)
                )
        if meta:
            return Response(
                [PuzzleSerializer(puzzle).data, PuzzleSerializer(meta).data]
            )
        else:
            return Response([PuzzleSerializer(puzzle).data])

    def create(self, request, **kwargs):
        puzzle = None
        meta = None
        with transaction.atomic():
            puzzle = get_object_or_404(Puzzle, pk=self.kwargs["puzzle_id"])
            data = request.data.copy()
            raw_name = data.get("name", "")
            trimmed_name = raw_name.strip() if isinstance(raw_name, str) else ""
            existing_tag = (
                PuzzleTag.objects.filter(
                    name__iexact=trimmed_name, hunt=puzzle.hunt
                ).first()
                if trimmed_name
                else None
            )
            if trimmed_name:
                reserved_color = PuzzleTag.RESERVED_TAG_COLORS.get(trimmed_name.lower())
                if existing_tag and existing_tag.is_meta:
                    data["color"] = META_COLOR
                elif reserved_color is not None:
                    data["color"] = reserved_color

            serializer = self.get_serializer(data=data, context={"hunt": puzzle.hunt})
            serializer.is_valid(raise_exception=True)
            tag_name, tag_color = (
                serializer.validated_data["name"],
                PuzzleTagColor(serializer.validated_data["color"]),
            )
            is_existing_meta = existing_tag is not None and existing_tag.is_meta
            if not is_existing_meta and tag_color == META_COLOR:
                return Response(
                    {"detail": "Cannot assign meta color to a non-meta tag."},
                    status=400,
                )

            tag, _ = PuzzleTag.objects.get_or_create(
                name__iexact=tag_name,
                hunt=puzzle.hunt,
                defaults={"name": tag_name, "color": tag_color},
            )
            if tag.is_meta:
                # Look up the meta and then add it to puzzle.metas
                meta = get_object_or_404(
                    Puzzle, name__iexact=tag.name, hunt=puzzle.hunt
                )
                if is_ancestor(puzzle, meta):
                    return Response(
                        {
                            "detail": '"Unable to assign metapuzzle since doing so would introduce a meta-cycle."'
                        },
                        status=400,
                    )
                else:
                    # the post m2m hook will add tag
                    puzzle.metas.add(meta)
            else:
                puzzle.tags.add(tag)
                if (
                    tag.name == PuzzleTag.HIGH_PRIORITY
                    or tag.name == PuzzleTag.LOW_PRIORITY
                ):
                    opposite_tag_name = (
                        PuzzleTag.LOW_PRIORITY
                        if tag.name == PuzzleTag.HIGH_PRIORITY
                        else PuzzleTag.HIGH_PRIORITY
                    )
                    # This should be 0 or 1 entries.
                    maybe_tag_to_remove = PuzzleTag.objects.filter(
                        name=opposite_tag_name, hunt=puzzle.hunt
                    )
                    if maybe_tag_to_remove:
                        puzzle.tags.remove(maybe_tag_to_remove[0])

            if puzzle.chat_room:
                transaction.on_commit(
                    lambda: chat.tasks.handle_tag_added.delay(puzzle.id, tag.name)
                )

            if tag.name.upper() == PuzzleTag.BACKSOLVED.upper():
                transaction.on_commit(
                    lambda: AnswerViewSet._maybe_update_sheets_title(puzzle)
                )

        if meta:
            return Response(
                [PuzzleSerializer(puzzle).data, PuzzleSerializer(meta).data]
            )
        else:
            return Response([PuzzleSerializer(puzzle).data])


class PuzzleNotesView(viewsets.ViewSet):
    permission_classes = [IsAuthenticated, HuntAccessPermission]

    def update(self, request, puzzle_id=None):
        puzzle = get_object_or_404(Puzzle, pk=puzzle_id)
        serializer = PuzzleNotesSerializer(
            puzzle, data={"notes": request.data.get("text")}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(PuzzleNotesSerializer(puzzle).data)


SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}\Z")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")


def _serialize_user_summary(user):
    return {
        "username": user.username,
        "email": user.email,
        "name": user.get_full_name() or user.username,
    }


@method_decorator(never_cache, name="dispatch")
class HuntListView(APIView):
    """Return the hunts the authenticated user has access to."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        hunts = (
            get_objects_for_user(request.user, "hunt_access", klass=Hunt)
            .select_related("settings")
            .order_by("-active", "-created_on")
        )
        hunt_list = [
            {
                "id": hunt.id,
                "name": hunt.name,
                "slug": hunt.slug,
                "active": hunt.active,
                "create_channel_by_default": hunt.settings.create_channel_by_default,
            }
            for hunt in hunts
        ]
        accessible_ids = {hunt["id"] for hunt in hunt_list}
        last_accessed_id = (
            request.user.last_accessed_hunt_id
            if request.user.last_accessed_hunt_id in accessible_ids
            else None
        )
        # Bundle user summary, last accessed hunt, and sheets_enabled so the Chrome
        # extension can initialize its popup in a single round trip.
        return Response(
            {
                "hunts": hunt_list,
                "last_accessed_hunt_id": last_accessed_id,
                "sheets_enabled": google_api_lib.enabled(),
                "user": _serialize_user_summary(request.user),
            }
        )


@method_decorator(never_cache, name="dispatch")
class ExtensionAuthStartView(APIView):
    """Initiate a short-lived PKCE-bound Chrome extension authorization session."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "extension_auth_start"

    def post(self, request):
        if not isinstance(request.data, dict):
            return Response(
                {"detail": "JSON object body is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        verifier_hash = request.data.get("verifier_hash")
        if not isinstance(verifier_hash, str) or not SHA256_HEX_RE.match(verifier_hash):
            return Response(
                {"detail": "A valid SHA-256 hex verifier_hash is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        client_name = request.data.get("client_name", "Cardboard")
        if not isinstance(client_name, str) or "\x00" in client_name:
            return Response(
                {"detail": "client_name must be a valid string."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Prune long-expired sessions with a grace window so recently expired
        # sessions still return 410 Gone to the caller who initiated them.
        cutoff = timezone.now() - datetime.timedelta(minutes=15)
        ExtensionAuthSession.objects.filter(expires_at__lte=cutoff).delete()

        session = ExtensionAuthSession.create_session(
            verifier_hash=verifier_hash,
            client_name=client_name,
        )
        authorize_url = request.build_absolute_uri(
            reverse(
                "extension_auth_authorize",
                kwargs={"session_id": session.session_id},
            )
        )
        expires_in = max(0, int((session.expires_at - timezone.now()).total_seconds()))
        return Response(
            {
                "session_id": session.session_id,
                "user_code": session.user_code,
                "authorize_url": authorize_url,
                "expires_in": expires_in,
            },
            status=status.HTTP_201_CREATED,
        )


@method_decorator(never_cache, name="dispatch")
class ExtensionAuthExchangeView(APIView):
    """Poll/exchange an approved PKCE-bound extension auth session for an API token."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "extension_auth_exchange"

    def post(self, request):
        if not isinstance(request.data, dict):
            return Response(
                {"detail": "JSON object body is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        session_id = request.data.get("session_id")
        code_verifier = request.data.get("code_verifier")
        if (
            not isinstance(session_id, str)
            or not SESSION_ID_RE.match(session_id)
            or not isinstance(code_verifier, str)
            or not (32 <= len(code_verifier) <= 128)
            or not code_verifier.isascii()
        ):
            return Response(
                {"detail": "session_id and code_verifier are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            # Avoid select_related("user") here: PostgreSQL rejects FOR UPDATE
            # on the nullable side of an outer join.
            session = (
                ExtensionAuthSession.objects.select_for_update()
                .filter(session_id=session_id)
                .first()
            )
            if session is None or not session.verify_code_verifier(code_verifier):
                return Response(
                    {"detail": "Invalid authorization session."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if session.is_expired():
                session.delete()
                return Response(
                    {"status": "expired", "detail": "Authorization session expired."},
                    status=status.HTTP_410_GONE,
                )

            if session.status == ExtensionAuthSession.STATUS_PENDING:
                return Response({"status": "pending"}, status=status.HTTP_202_ACCEPTED)

            if session.status == ExtensionAuthSession.STATUS_DENIED:
                session.delete()
                return Response(
                    {"status": "denied", "detail": "Authorization was denied."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            user = session.user
            if (
                session.status == ExtensionAuthSession.STATUS_APPROVED
                and user is not None
                and user.is_active
            ):
                token_obj, raw_token = ExtensionToken.create_for_user(
                    user, name=session.client_name
                )
                session.delete()
                return Response(
                    {
                        "status": "approved",
                        "token": raw_token,
                        "expires_at": token_obj.expires_at.isoformat(),
                        "user": _serialize_user_summary(user),
                    },
                    status=status.HTTP_200_OK,
                )

            session.delete()
            return Response(
                {"status": "denied", "detail": "User account is inactive."},
                status=status.HTTP_403_FORBIDDEN,
            )


@method_decorator(never_cache, name="dispatch")
class ExtensionTokenRevokeView(APIView):
    """Revoke the Bearer token used to authenticate this request."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if isinstance(request.auth, ExtensionToken):
            request.auth.delete()
            return Response({"revoked": True}, status=status.HTTP_200_OK)
        return Response(
            {"detail": "No extension token used for this request."},
            status=status.HTTP_400_BAD_REQUEST,
        )
