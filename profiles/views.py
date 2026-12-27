from datetime import date, timedelta, datetime
import os
import time
import secrets
import mimetypes
import requests
from rest_framework.views import APIView
import cloudinary.utils
import cloudinary.uploader
from cloudinary.exceptions import Error as CloudinaryError
from rest_framework import generics, permissions, serializers, status
from rest_framework.exceptions import APIException
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.permissions import IsAdminUser
from rest_framework.authtoken.models import Token
from django.contrib.auth import authenticate, login, logout
from django.conf import settings
from django.core.files.storage import default_storage
from django.utils import timezone
from django.db.models import Count, Q
from django.db.models.functions import TruncMonth
from django.db import transaction
from django.http import Http404, HttpResponse, StreamingHttpResponse

from .models import (
    ContactViewLog, CustomUser, Event, IDProof, Interest, ProfileViewLog, Shortlist, SuccessStory, UserPhoto,
    AdminGroup, AdminUser, AdminAuditLog
)
from .serializers import (
    ProfileViewLogSerializer,
    UserContactDetailsSerializer,
    UserSerializer,
    admin_id_proof_links,
    InterestRequestSerializer,
    EventSerializer,
    SuccessStorySerializer,
)
from .permissions import (
    IsAdminUser as IsAdminUserPerm,
    HasAdminPermission,
    HasCurrentMemberVisibility,
    VerificationActionPermission,
    has_admin_permission,
    has_current_member_visibility,
    IsSuperUser,
    user_has_admin_permission,
)
from .audit import log_admin_action, log_participant_action
from .id_proofs import cloudinary_public_id
from .media_storage import (
    local_media_key_from_url,
    private_id_proof_storage,
    save_local_id_proof,
    save_local_profile_image,
)


class LegacyIDProofMigrationRequired(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "Migrate this legacy ID proof before deleting it."


def _upload_private_id_proof(user, file_or_url, is_submitted=True):
    if settings.MEDIA_STORAGE == "local":
        public_id = save_local_id_proof(file_or_url)
    else:
        result = cloudinary.uploader.upload(
            file_or_url,
            folder=settings.CLOUDINARY_ID_PROOF_FOLDER,
            resource_type="image",
            type="authenticated",
            use_filename=False,
            unique_filename=True,
        )
        public_id = result.get("public_id")
    if not public_id:
        raise APIException("The selected media storage did not return an asset identifier.")
    return IDProof.objects.create(
        user=user,
        public_id=public_id,
        is_submitted=is_submitted,
    )


def _delete_private_id_proof_asset(proof):
    if settings.MEDIA_STORAGE == "local":
        if proof.public_id:
            private_id_proof_storage().delete(proof.public_id)
        return
    if not proof.public_id:
        if proof.image_url:
            raise LegacyIDProofMigrationRequired()
        return
    result = cloudinary.uploader.destroy(
        proof.public_id,
        resource_type="image",
        type="authenticated",
        invalidate=True,
    )
    if result.get("result") not in {"ok", "not found"}:
        raise APIException("Cloudinary could not delete the ID-proof asset.")


def _delete_local_profile_image(photo):
    if settings.MEDIA_STORAGE == "local" and photo.public_id:
        default_storage.delete(photo.public_id)


def _audit_profile_event(
    request,
    target_user,
    event_type,
    action,
    resource_type,
    resource_id,
    resource_repr=None,
    changes=None,
):
    target_name = target_user.get_full_name() or target_user.username
    log_participant_action(
        request,
        action,
        resource_type,
        resource_id,
        resource_repr=resource_repr or f"{target_name} ({target_user.username})",
        changes=changes,
        metadata={
            "event_type": event_type,
            "participant": target_user.email or target_user.username,
            "target_user_id": target_user.pk,
            "target_username": target_user.username,
            "target_name": target_name,
        },
    )


def _deactivate_account(user):
    user.is_active = False
    user.save(update_fields=["is_active"])
    Token.objects.filter(user=user).delete()


class UserList(generics.ListCreateAPIView):
    serializer_class = UserSerializer

    def get_queryset(self):
        queryset = CustomUser.objects.filter(is_active=True).exclude(
            is_verified=True, is_hidden=False, is_superuser=True)
        user = self.request.user

        # If the viewing user is logged in and has configured a gender,
        # return only profiles of the opposite gender.
        if user.is_authenticated and user.gender:
            opposite_gender = "female" if user.gender == "male" else "male"
            queryset = queryset.filter(gender=opposite_gender)
        
        # Check if user has populated preferences
        has_preferences = (
            user.pref_age_min and user.pref_age_max and
            user.pref_age_min != 18 and user.pref_age_max != 40
        ) or (user.pref_location and user.pref_location.lower() != "any") or \
           (user.pref_cast and user.pref_cast.lower() != "any")

        if has_preferences:
            # Use user's explicit preferences
            if user.pref_age_min and user.pref_age_max:
                today = date.today()
                min_dob = today - timedelta(days=(user.pref_age_max + 1) * 365.25)
                max_dob = today - timedelta(days=user.pref_age_min * 365.25)
                
                queryset = queryset.filter(
                    Q(date_of_birth__range=[min_dob, max_dob]) | Q(date_of_birth__isnull=True)
                )

            if user.pref_location and user.pref_location.lower() != "any":
                queryset = queryset.filter(location__icontains=user.pref_location)

            if user.pref_cast and user.pref_cast.lower() != "any":
                queryset = queryset.filter(cast__icontains=user.pref_cast)
        else:
            # Default: age ± 2 years from user's age, latest registration first
            if user.date_of_birth:
                user_age = user.age
                if user_age:
                    today = date.today()
                    min_age = max(18, user_age - 2)
                    max_age = user_age + 2
                    min_dob = today - timedelta(days=(max_age + 1) * 365.25)
                    max_dob = today - timedelta(days=min_age * 365.25)
                    queryset = queryset.filter(
                        Q(date_of_birth__range=[min_dob, max_dob]) | Q(date_of_birth__isnull=True)
                    )

        # Order by latest registration first
        queryset = queryset.order_by('-date_joined')
        return queryset

class UserDetail(generics.RetrieveUpdateDestroyAPIView):
    queryset = CustomUser.objects.filter(is_active=True).exclude(is_superuser=True)
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated]
    throttle_scope = "profile_detail"

    def get_object(self):
        instance = super().get_object()
        user = self.request.user
        is_other_user = instance.pk != user.pk
        is_admin = user.is_admin_user or user.is_staff or user.is_superuser
        if (
            self.request.method == "GET"
            and is_other_user
            and not is_admin
            and not has_current_member_visibility(user)
        ):
            raise PermissionDenied(
                "Your profile must be approved and have an active renewal to view member profiles."
            )
        if is_other_user and (user.is_admin_user or user.is_staff or user.is_superuser):
            required_permission = {
                "GET": "users.view",
                "PUT": "users.edit",
                "PATCH": "users.edit",
                "DELETE": "users.delete",
            }.get(self.request.method)
            if required_permission and not user_has_admin_permission(user, required_permission):
                raise PermissionDenied(
                    f"You do not have permission to perform this action ({required_permission})."
                )
        if (
            self.request.method in {"PUT", "PATCH", "DELETE"}
            and instance.pk != user.pk
            and not (user.is_admin_user or user.is_staff or user.is_superuser)
        ):
            raise PermissionDenied("You can only edit your own profile.")
        if (
            self.request.method == "GET"
            and instance.pk != user.pk
            and not (user.is_admin_user or user.is_staff or user.is_superuser)
            and (
                not instance.is_verified
                or instance.is_hidden
                or instance.renewal_pending
                or not instance.visibility_expires_at
                or instance.visibility_expires_at < timezone.now()
                or instance.is_staff
                or instance.is_admin_user
                or instance.is_superuser
            )
        ):
            raise Http404("Profile is not currently visible.")
        return instance

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()  # The host user
        visitor = request.user  # The viewing user

        if visitor.is_authenticated and visitor != instance:
            # Upsert mechanic: updates timestamp if match exists, otherwise creates it
            ProfileViewLog.objects.update_or_create(
                visitor=visitor, host=instance, defaults={"timestamp": timezone.now()}
            )
            target_name = instance.get_full_name() or instance.username
            log_participant_action(
                request, "view", "profile", instance.pk,
                resource_repr=f"{target_name} ({instance.username})",
                metadata={
                    "event_type": "profile_view",
                    "participant": instance.email or instance.username,
                    "target_user_id": instance.pk,
                    "target_username": instance.username,
                    "target_name": target_name,
                },
            )

        return super().retrieve(request, *args, **kwargs)

    def perform_update(self, serializer):
        serializer.save()
        target = serializer.instance
        is_self_edit = target.pk == self.request.user.pk
        _audit_profile_event(
            self.request,
            target,
            "profile_edited" if is_self_edit else "profile_edited_by_admin",
            "update",
            "profile",
            target.pk,
            changes={"fields": sorted(serializer.validated_data.keys())},
        )

    def perform_destroy(self, instance):
        _audit_profile_event(
            self.request,
            instance,
            "profile_deactivated",
            "update",
            "profile",
            instance.pk,
        )
        _deactivate_account(instance)


# New API endpoint view to read logs belonging to current user
class VisitorHistoryList(generics.ListAPIView):
    serializer_class = ProfileViewLogSerializer
    permission_classes = [permissions.IsAuthenticated, HasCurrentMemberVisibility]

    def get_queryset(self):
        # Fetch views received by the logged in host
        return ProfileViewLog.objects.filter(
            host=self.request.user,
            visitor__is_active=True,
            visitor__is_verified=True,
            visitor__is_hidden=False,
            visitor__is_staff=False,
            visitor__is_admin_user=False,
            visitor__is_superuser=False,
            visitor__renewal_pending=False,
            visitor__visibility_expires_at__gte=timezone.now(),
        )


class CurrentUserView(generics.RetrieveUpdateAPIView):
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        return self.request.user

    def perform_update(self, serializer):
        serializer.save()
        _audit_profile_event(
            self.request,
            self.request.user,
            "profile_edited",
            "update",
            "profile",
            self.request.user.pk,
            changes={"fields": sorted(serializer.validated_data.keys())},
        )


class UserLoginView(generics.GenericAPIView):
    throttle_scope = "login"

    def post(self, request, *args, **kwargs):
        # Accept both username and email for login
        username = request.data.get("username") or request.data.get("email")
        password = request.data.get("password")

        user = authenticate(username=username, password=password)

        if user is not None:
            login(request, user)
            token, created = Token.objects.get_or_create(user=user)
            log_admin_action(request, 'login', 'auth', user.pk,
                             resource_repr=f'{user.username} ({user.email})',
                             metadata={'actor_type': 'participant'})

            return Response(
                {
                    "token": token.key,
                    "user_id": user.id,
                    "username": user.username,
                    "email": user.email,
                    "is_admin_user": user.is_admin_user,
                    "is_staff": user.is_staff,
                    "is_superuser": user.is_superuser,
                    "is_verified": user.is_verified,
                    "must_change_password": user.must_change_password,
                },
                status=status.HTTP_200_OK,
            )

        return Response(
            {"error": "Invalid credentials"}, status=status.HTTP_401_UNAUTHORIZED
        )


class UserLogoutView(generics.GenericAPIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, *args, **kwargs):
        log_admin_action(request, 'logout', 'auth', request.user.pk,
                         resource_repr=f'{request.user.username} ({request.user.email})',
                         metadata={'actor_type': 'participant'})
        request.user.auth_token.delete()
        logout(request)

        return Response(
            {"status": "Successfully logged out"}, status=status.HTTP_200_OK
        )


class CloudinarySignatureView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_scope = "media_signature"

    def get(self, request):
        if settings.MEDIA_STORAGE == "local":
            return Response(
                {"error": "Direct Cloudinary uploads are disabled in local mode."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        timestamp = int(time.time())
        cloudinary_config = cloudinary.config()
        # Any parameter we sign here MUST be passed exactly the same way from React
        params_to_sign = {
            "timestamp": timestamp,
            "folder": settings.CLOUDINARY_PROFILE_FOLDER,
        }

        # Generates the secure SHA-1 hash using your hidden API Secret
        signature = cloudinary.utils.api_sign_request(
            params_to_sign, cloudinary_config.api_secret
        )

        return Response(
            {
                "signature": signature,
                "timestamp": timestamp,
                "folder": settings.CLOUDINARY_PROFILE_FOLDER,
                "api_key": cloudinary_config.api_key,
                "cloud_name": cloudinary_config.cloud_name,
            }
        )


class CloudinaryUploadView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_scope = "media_upload"

    def get_permissions(self):
        if self.request.data.get("purpose") == "id_proof" and self.request.data.get("user_id"):
            return [IsAdminUserPerm()]
        return [permissions.IsAuthenticated()]

    def post(self, request):
        file = request.FILES.get('file')
        if not file:
            return Response({'error': 'No file provided'}, status=status.HTTP_400_BAD_REQUEST)
        is_id_proof = request.data.get("purpose") == "id_proof"
        if is_id_proof and (
            not file.content_type or not file.content_type.startswith("image/")
        ):
            return Response(
                {"error": "ID proofs must be image files."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if is_id_proof and file.size > 10 * 1024 * 1024:
            return Response(
                {"error": "Images must be 10 MB or smaller."},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        if is_id_proof:
            target_user = request.user
            target_user_id = request.data.get("user_id")
            if target_user_id:
                target_user = generics.get_object_or_404(CustomUser, pk=target_user_id)
            try:
                proof = _upload_private_id_proof(
                    target_user,
                    file,
                    is_submitted=target_user.pk != request.user.pk,
                )
            except CloudinaryError as exc:
                return Response(
                    {"error": f"Private ID-proof upload failed: {exc}"},
                    status=status.HTTP_502_BAD_GATEWAY,
                )
            _audit_profile_event(
                request,
                target_user,
                "id_proof_uploaded",
                "create",
                "id_proof",
                proof.pk,
                resource_repr=f"ID proof {proof.pk}",
            )
            return Response(
                {"id_proof_id": proof.pk},
                status=status.HTTP_201_CREATED,
            )

        if settings.MEDIA_STORAGE == "local":
            name, media_url = save_local_profile_image(file)
            return Response(
                {
                    "secure_url": request.build_absolute_uri(media_url),
                    "public_id": name,
                }
            )

        try:
            result = cloudinary.uploader.upload(
                file,
                folder=settings.CLOUDINARY_PROFILE_FOLDER,
                resource_type="image",
            )
        except CloudinaryError as exc:
            return Response(
                {"error": f"Image upload failed: {exc}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({
            "secure_url": result.get("secure_url"),
            "public_id": result.get("public_id"),
        })


class AdminIDProofImageView(APIView):
    permission_classes = [has_admin_permission("verifications.view")]
    throttle_scope = "media_private_read"

    def get(self, request, proof_id):
        proof = generics.get_object_or_404(IDProof, pk=proof_id)
        if not proof.user.is_active:
            raise Http404("ID proof not found.")
        if not proof.public_id:
            return Response(
                {"error": "This ID proof still needs private-storage migration."},
                status=status.HTTP_409_CONFLICT,
            )

        if settings.MEDIA_STORAGE == "local":
            try:
                with private_id_proof_storage().open(proof.public_id, "rb") as image_file:
                    image_bytes = image_file.read()
            except FileNotFoundError:
                return Response(
                    {"error": "The local ID-proof image is missing."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            content_type = mimetypes.guess_type(proof.public_id)[0] or "application/octet-stream"
            response = HttpResponse(image_bytes, content_type=content_type)
            response["Cache-Control"] = "private, no-store"
            response["X-Content-Type-Options"] = "nosniff"
            return response

        image_url, _ = cloudinary.utils.cloudinary_url(
            proof.public_id,
            resource_type="image",
            type="authenticated",
            secure=True,
            sign_url=True,
        )
        try:
            image_response = requests.get(image_url, timeout=(3, 20))
        except requests.RequestException:
            return Response(
                {"error": "Unable to retrieve the private ID-proof image."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        if not image_response.ok:
            return Response(
                {"error": "Unable to retrieve the private ID-proof image."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        content_type = image_response.headers.get("Content-Type", "")
        if not content_type.startswith("image/"):
            return Response(
                {"error": "Cloudinary returned an invalid ID-proof asset."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        response = HttpResponse(image_response.content, content_type=content_type)
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class CompleteOnboardingView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_scope = "onboarding"

    def post(self, request):
        user = request.user
        data = request.data
        raw_proof_ids = data.get("id_proofs", [])
        if not isinstance(raw_proof_ids, list) or not raw_proof_ids:
            return Response(
                {"id_proofs": "Upload at least one ID proof before submitting."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            proof_ids = [int(proof_id) for proof_id in raw_proof_ids]
        except (TypeError, ValueError):
            return Response(
                {"id_proofs": "ID proofs must reference uploaded documents."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(set(proof_ids)) != len(proof_ids):
            return Response(
                {"id_proofs": "Duplicate ID proofs are not allowed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        owned_proofs = IDProof.objects.filter(
            user=user,
            pk__in=proof_ids,
            public_id__gt="",
        )
        if owned_proofs.count() != len(proof_ids):
            return Response(
                {"id_proofs": "One or more uploaded ID proofs are invalid."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        photo_urls = data.get("photos", [])
        if not isinstance(photo_urls, list):
            return Response(
                {"photos": "Photos must be a list of uploaded images."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if any(not isinstance(url, str) for url in photo_urls):
            return Response(
                {"photos": "Photo URLs must be strings."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if settings.MEDIA_STORAGE == "local":
            try:
                photo_keys = [local_media_key_from_url(url) for url in photo_urls]
            except ValueError as exc:
                return Response(
                    {"photos": str(exc)},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            photo_keys = ["pending"] * len(photo_urls)

        user.education = data.get('education', user.education)
        user.profession = data.get('profession', user.profession)
        
        # Parse date_of_birth in DD/MM/YYYY format
        dob_str = data.get("date_of_birth")
        if dob_str:
            try:
                user.date_of_birth = datetime.strptime(dob_str, '%d/%m/%Y').date()
            except ValueError:
                try:
                    user.date_of_birth = datetime.strptime(dob_str, '%Y-%m-%d').date()
                except ValueError:
                    pass  # Keep existing value if parsing fails
        
        user.time_of_birth = data.get("time_of_birth", user.time_of_birth)
        user.place_of_birth = data.get("place_of_birth", user.place_of_birth)
        user.astrology = data.get("astrology", user.astrology)
        user.diet = data.get("diet", user.diet)
        user.drink = data.get("drink", user.drink)
        user.mother_name = data.get("mother_name", user.mother_name)
        user.father_name = data.get("father_name", user.father_name)
        user.mother_contact = data.get("mother_contact", user.mother_contact)
        user.father_contact = data.get("father_contact", user.father_contact)
        user.address = data.get("address", user.address)
        user.cast = data.get('cast', user.cast)
        user.location = data.get('location', user.location)
        user.height = data.get('height', user.height)
        user.weight = data.get('weight', user.weight)
        user.complexion = data.get('complexion', user.complexion)
        user.save()
        onboarding_fields = [
            "education", "profession", "date_of_birth", "time_of_birth",
            "place_of_birth", "astrology", "diet", "drink", "mother_name",
            "father_name", "mother_contact", "father_contact", "address",
            "cast", "location", "height", "weight", "complexion",
        ]
        _audit_profile_event(
            request,
            user,
            "profile_edited",
            "update",
            "profile",
            user.pk,
            changes={"fields": [field for field in onboarding_fields if field in data]},
        )

        # 1. Save Profile Photos
        # Check if the user already has a photo marked as their profile picture
        has_profile_pic = user.photos.filter(is_profile_pic=True).exists()

        for index, (url, photo_key) in enumerate(zip(photo_urls, photo_keys)):
            # If they don't have a profile pic, make the VERY FIRST uploaded photo the profile pic
            is_main = True if (index == 0 and not has_profile_pic) else False

            photo = UserPhoto.objects.create(
                user=user,
                image_url=url,
                is_profile_pic=is_main,
                public_id=photo_key,
            )
            _audit_profile_event(
                request,
                user,
                "profile_photo_uploaded",
                "create",
                "photo",
                photo.pk,
                resource_repr=f"Profile photo {photo.pk}",
            )

        submitted_proof_ids = list(owned_proofs.values_list("pk", flat=True))
        owned_proofs.update(is_submitted=True)
        for proof_id in submitted_proof_ids:
            _audit_profile_event(
                request,
                user,
                "id_proof_submitted",
                "update",
                "id_proof",
                proof_id,
                resource_repr=f"ID proof {proof_id}",
            )
        return Response({"message": "Documents submitted successfully."})


class AdminPendingUserSerializer(serializers.ModelSerializer):
    id_proofs = serializers.SerializerMethodField()
    profile_photos = serializers.SerializerMethodField()
    full_name = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField(source="date_joined", read_only=True)

    class Meta:
        model = CustomUser
        fields = [
            "id", "username", "email", "first_name", "last_name", "full_name",
            "phone_number", "date_of_birth", "gender", "height", "weight",
            "complexion", "education", "profession", "cast", "location",
            "preferences", "bio", "pref_age_min", "pref_age_max",
            "pref_location", "pref_cast", "time_of_birth", "place_of_birth",
            "astrology", "diet", "drink", "mother_name", "father_name",
            "mother_occupation", "father_occupation", "siblings", "family_type",
            "family_values", "family_location", "mother_tongue", "body_type",
            "marital_status", "manglik", "shani", "address", "mother_contact",
            "father_contact", "created_at", "id_proofs", "profile_photos",
        ]
        read_only_fields = [
            "id", "username", "full_name", "created_at", "id_proofs", "profile_photos"
        ]

    def get_full_name(self, obj):
        f_name = getattr(obj, "first_name", "") or ""
        l_name = getattr(obj, "last_name", "") or ""
        combined = f"{f_name} {l_name}".strip()
        return combined if combined else obj.username

    def get_id_proofs(self, obj):
        return admin_id_proof_links(obj.id_proofs.filter(is_submitted=True))

    def get_profile_photos(self, obj):
        return list(
            obj.photos.filter(moderation_status="pending").values_list("image_url", flat=True)
        )


# View 1: List all pending users
class PendingVerificationListView(generics.ListAPIView):
    permission_classes = [has_admin_permission("verifications.view")]
    serializer_class = AdminPendingUserSerializer

    def get_queryset(self):
        # Fetch users who are NOT verified, but HAVE uploaded ID proofs
        return CustomUser.objects.filter(
            is_active=True,
            is_verified=False,
            id_proofs__is_submitted=True,
        ).distinct()


# View 2: Approve or Reject a user
class AdminVerifyUserView(APIView):
    permission_classes = [VerificationActionPermission]

    def post(self, request, user_id):
        try:
            user = CustomUser.objects.get(id=user_id, is_active=True)
            action = request.data.get("action")  # 'approve' or 'reject'
            if action not in {"approve", "reject"}:
                return Response(
                    {"error": "Action must be 'approve' or 'reject'."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if user.is_verified:
                return Response(
                    {"error": "Profile is already approved. Review new photos in photo moderation."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if action == "approve":
                # 1. Get the list of photo URLs the admin kept ticked
                approved_photos = request.data.get("approved_photos", [])
                if (
                    not isinstance(approved_photos, list)
                    or not approved_photos
                    or not all(isinstance(url, str) for url in approved_photos)
                ):
                    return Response(
                        {"error": "Select at least one photo to approve."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                pending_photo_urls = set(
                    user.photos.filter(moderation_status="pending").values_list(
                        "image_url", flat=True
                    )
                )
                if not set(approved_photos).issubset(pending_photo_urls):
                    return Response(
                        {"error": "Selected photos must be pending photos on this profile."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                profile_serializer = UserSerializer(
                    user,
                    data={
                        key: value
                        for key, value in request.data.items()
                        if key not in {"action", "approved_photos"}
                    },
                    partial=True,
                    context={"request": request},
                )
                if not profile_serializer.is_valid():
                    return Response(profile_serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                edited_fields = sorted(profile_serializer.validated_data)
                if edited_fields:
                    profile_serializer.save()
                    _audit_profile_event(
                        request,
                        user,
                        "profile_edited_by_admin",
                        "update",
                        "profile",
                        user.pk,
                        changes={"fields": edited_fields},
                    )

                # 2. Delete any UserPhoto where the URL is NOT in the approved list
                rejected_photos = user.photos.filter(
                    moderation_status="pending"
                ).exclude(image_url__in=approved_photos)
                for photo in rejected_photos:
                    photo_id = photo.pk
                    _delete_local_profile_image(photo)
                    photo.delete()
                    _audit_profile_event(
                        request,
                        user,
                        "profile_photo_rejected",
                        "update",
                        "photo",
                        photo_id,
                        resource_repr=f"Profile photo {photo_id} rejected during profile review",
                    )

                for photo in user.photos.filter(
                    moderation_status="pending",
                    image_url__in=approved_photos,
                ):
                    photo.moderation_status = "approved"
                    photo.save(update_fields=["moderation_status"])
                    _audit_profile_event(
                        request,
                        user,
                        "profile_photo_approved",
                        "update",
                        "photo",
                        photo.pk,
                        resource_repr=f"Profile photo {photo.pk} approved during profile review",
                    )

                # 3. Safety Check: If they deleted the main profile pic, assign a new one
                remaining_photos = user.photos.filter(moderation_status="approved")
                if (
                    remaining_photos.exists()
                    and not remaining_photos.filter(is_profile_pic=True).exists()
                ):
                    first_photo = remaining_photos.first()
                    first_photo.is_profile_pic = True
                    first_photo.save()

                # 4. Verify the user for a fresh 180-day visibility period.
                user.is_verified = True
                user.visibility_expires_at = timezone.now() + timedelta(days=180)
                user.renewal_pending = False
                user.save()
                _audit_profile_event(
                    request,
                    user,
                    "profile_approved",
                    "update",
                    "verification",
                    user.pk,
                    changes={"verification": "approved"},
                )
                return Response(
                    {"message": "User approved and photos filtered successfully."}
                )

            elif action == "reject":
                for proof in user.id_proofs.all():
                    proof_id = proof.pk
                    _delete_private_id_proof_asset(proof)
                    proof.delete()
                    _audit_profile_event(
                        request,
                        user,
                        "id_proof_deleted",
                        "delete",
                        "id_proof",
                        proof_id,
                        resource_repr=f"ID proof {proof_id} removed during profile rejection",
                    )
                _audit_profile_event(
                    request,
                    user,
                    "profile_rejected",
                    "update",
                    "verification",
                    user.pk,
                    changes={"verification": "rejected"},
                )
                return Response({"message": "User rejected. They must re-upload."})

        except CustomUser.DoesNotExist:
            return Response(
                {"error": "User not found."}, status=status.HTTP_404_NOT_FOUND
            )


class ManagePhotosView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, action):
        user = request.user
        url = request.data.get("url")

        if not url:
            return Response(
                {"error": "URL is required."}, status=status.HTTP_400_BAD_REQUEST
            )

        if action == "add":
            # If they have no profile picture, make this one the profile picture
            is_main = not user.photos.filter(is_profile_pic=True).exists()
            if settings.MEDIA_STORAGE == "local":
                try:
                    photo_key = local_media_key_from_url(url)
                except ValueError as exc:
                    return Response(
                        {"error": str(exc)},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            else:
                photo_key = "managed_upload"
            photo = UserPhoto.objects.create(
                user=user,
                image_url=url,
                is_profile_pic=is_main,
                public_id=photo_key,
            )
            _audit_profile_event(
                request,
                user,
                "profile_photo_uploaded",
                "create",
                "photo",
                photo.pk,
                resource_repr=f"Profile photo {photo.pk}",
            )
            return Response({"message": "Photo added successfully."})

        elif action == "delete":
            photo = user.photos.filter(image_url=url).first()
            if photo:
                was_main = photo.is_profile_pic
                photo_id = photo.pk
                _delete_local_profile_image(photo)
                photo.delete()
                _audit_profile_event(
                    request,
                    user,
                    "profile_photo_deleted",
                    "delete",
                    "photo",
                    photo_id,
                    resource_repr=f"Profile photo {photo_id}",
                )
                # If they deleted their main profile picture, automatically assign the next available one
                if was_main:
                    next_photo = user.photos.filter(moderation_status="approved").first()
                    if next_photo:
                        next_photo.is_profile_pic = True
                        next_photo.save()
                        _audit_profile_event(
                            request,
                            user,
                            "profile_picture_changed",
                            "update",
                            "photo",
                            next_photo.pk,
                            resource_repr=f"Profile photo {next_photo.pk} selected",
                            changes={"selected_photo_id": next_photo.pk},
                        )
            return Response({"message": "Photo deleted."})

        elif action == "set-profile":
            photo = user.photos.filter(image_url=url, moderation_status="approved").first()
            if not photo:
                return Response(
                    {"error": "Only approved photos can be set as the profile picture."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            previous_photo = user.photos.filter(is_profile_pic=True).first()
            if previous_photo and previous_photo.pk == photo.pk:
                return Response({"message": "Profile picture is already selected."})
            user.photos.update(is_profile_pic=False)
            photo.is_profile_pic = True
            photo.save(update_fields=["is_profile_pic"])
            _audit_profile_event(
                request,
                user,
                "profile_picture_changed",
                "update",
                "photo",
                photo.pk,
                resource_repr=f"Profile photo {photo.pk} selected",
                changes={
                    "from_photo_id": previous_photo.pk if previous_photo else None,
                    "to_photo_id": photo.pk,
                },
            )
            return Response({"message": "Profile picture updated."})

        return Response(
            {"error": "Invalid action."}, status=status.HTTP_400_BAD_REQUEST
        )


class AdminUserManagementView(APIView):
    permission_classes = [IsAdminUserPerm]

    def get(self, request):
        user_filters = {
            "is_verified": True,
            "is_admin_user": False,
            "is_staff": False,
            "is_superuser": False,
        }
        if request.query_params.get("include_inactive") != "true":
            user_filters["is_active"] = True
        users = CustomUser.objects.filter(**user_filters).order_by("-date_joined")
        serializer = UserSerializer(users, many=True, context={"request": request})
        user_data = serializer.data
        if not user_has_admin_permission(request.user, "users.view_contact"):
            for user in user_data:
                for field in ("email", "phone_number", "address", "mother_contact", "father_contact"):
                    user.pop(field, None)
        if not user_has_admin_permission(request.user, "verifications.view"):
            for user in user_data:
                user.pop("id_proofs", None)
        return Response(user_data)

    def get_permissions(self):
        required_permissions = {
            "GET": "users.view",
            "PATCH": "users.edit",
            "DELETE": "users.delete",
        }
        permission = required_permissions.get(self.request.method)
        if permission:
            return [has_admin_permission(permission)()]
        return [IsAdminUserPerm()]

    def patch(self, request, user_id):
        # Allow admin to update any text details or toggle 'is_hidden'
        contact_fields = {
            "email",
            "phone_number",
            "address",
            "mother_contact",
            "father_contact",
        }
        if contact_fields.intersection(request.data) and not user_has_admin_permission(
            request.user, "users.view_contact"
        ):
            raise PermissionDenied(
                "The users.view_contact permission is required to edit contact details."
            )
        try:
            user = CustomUser.objects.get(
                id=user_id,
                is_active=True,
                is_admin_user=False,
                is_staff=False,
                is_superuser=False,
            )
            serializer = UserSerializer(
                user, data=request.data, partial=True, context={"request": request}
            )
            if serializer.is_valid():
                was_hidden = user.is_hidden
                serializer.save()
                edited_fields = sorted(set(serializer.validated_data) - {"is_hidden"})
                if edited_fields:
                    _audit_profile_event(
                        request,
                        user,
                        "profile_edited_by_admin",
                        "update",
                        "profile",
                        user.pk,
                        changes={"fields": edited_fields},
                    )
                if user.is_hidden != was_hidden:
                    _audit_profile_event(
                        request,
                        user,
                        "profile_visibility_changed",
                        "update",
                        "profile",
                        user.pk,
                        changes={"visible": {"from": not was_hidden, "to": not user.is_hidden}},
                    )
                return Response(serializer.data)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        except CustomUser.DoesNotExist:
            return Response(
                {"error": "User not found."}, status=status.HTTP_404_NOT_FOUND
            )

    def delete(self, request, user_id):
        user = CustomUser.objects.filter(
            id=user_id,
            is_active=True,
            is_admin_user=False,
            is_staff=False,
            is_superuser=False,
        ).first()
        if not user:
            return Response({"error": "User not found."}, status=status.HTTP_404_NOT_FOUND)
        _deactivate_account(user)
        _audit_profile_event(
            request, user, "profile_deactivated", "update", "profile", user.pk
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminRestoreUserView(APIView):
    permission_classes = [has_admin_permission("users.delete")]

    def post(self, request, user_id):
        user = CustomUser.objects.filter(
            id=user_id,
            is_active=False,
            is_verified=True,
            is_admin_user=False,
            is_staff=False,
            is_superuser=False,
        ).first()
        if not user:
            return Response({"error": "Inactive user not found."}, status=status.HTTP_404_NOT_FOUND)
        user.is_active = True
        user.save(update_fields=["is_active"])
        _audit_profile_event(
            request, user, "profile_reactivated", "update", "profile", user.pk
        )
        return Response({"message": "User account reactivated."})


class AdminManageUserPhotosView(APIView):
    permission_classes = [IsAdminUserPerm]

    def post(self, request, user_id, action):
        try:
            user = CustomUser.objects.get(id=user_id, is_active=True)
            url = request.data.get("url")

            # --- ID PROOF ACTIONS ---
            if action == "add-id-proof":
                return Response(
                    {"error": "Upload ID proofs through the private upload endpoint."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            elif action == "delete-id-proof":
                proof_id = request.data.get("proof_id")
                id_proof = user.id_proofs.filter(pk=proof_id).first()
                if id_proof:
                    if not id_proof.public_id:
                        return Response(
                            {"error": "Migrate this legacy ID proof before deleting it."},
                            status=status.HTTP_409_CONFLICT,
                        )
                    proof_id = id_proof.pk
                    _delete_private_id_proof_asset(id_proof)
                    id_proof.delete()
                    _audit_profile_event(
                        request,
                        user,
                        "id_proof_deleted",
                        "delete",
                        "id_proof",
                        proof_id,
                        resource_repr=f"ID proof {proof_id}",
                    )
                    return Response({"message": "ID Proof deleted by admin."})
                return Response({"error": "ID Proof not found."}, status=status.HTTP_404_NOT_FOUND)

            elif action == "move-to-id-proof":
                if not url:
                    return Response(
                        {"error": "URL is required."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                photo = user.photos.filter(image_url=url).first()
                if not photo:
                    return Response(
                        {"error": "Profile photo not found."},
                        status=status.HTTP_404_NOT_FOUND,
                    )
                if (
                    user.photos.filter(image_url=url).exclude(pk=photo.pk).exists()
                    or IDProof.objects.filter(image_url=url).exists()
                ):
                    return Response(
                        {"error": "This image is shared; separate it before moving to ID proofs."},
                        status=status.HTTP_409_CONFLICT,
                    )

                if settings.MEDIA_STORAGE == "local":
                    try:
                        photo_key = (
                            photo.public_id
                            if photo.public_id and photo.public_id != "pending"
                            else local_media_key_from_url(url)
                        )
                        with default_storage.open(photo_key, "rb") as photo_file:
                            proof = _upload_private_id_proof(user, photo_file)
                    except (FileNotFoundError, ValueError):
                        return Response(
                            {"error": "The local profile image could not be opened."},
                            status=status.HTTP_404_NOT_FOUND,
                        )
                    default_storage.delete(photo_key)
                else:
                    try:
                        source_public_id = cloudinary_public_id(
                            url, cloudinary.config().cloud_name
                        )
                    except ValueError as exc:
                        return Response(
                            {"error": str(exc)},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    proof = _upload_private_id_proof(user, url)
                    try:
                        deletion = cloudinary.uploader.destroy(
                            source_public_id,
                            resource_type="image",
                            type="upload",
                            invalidate=True,
                        )
                    except CloudinaryError:
                        _delete_private_id_proof_asset(proof)
                        proof.delete()
                        return Response(
                            {"error": "Could not invalidate the original public image."},
                            status=status.HTTP_502_BAD_GATEWAY,
                        )
                    if deletion.get("result") not in {"ok", "not found"}:
                        _delete_private_id_proof_asset(proof)
                        proof.delete()
                        return Response(
                            {"error": "Could not invalidate the original public image."},
                            status=status.HTTP_502_BAD_GATEWAY,
                        )

                with transaction.atomic():
                    was_profile_pic = photo.is_profile_pic
                    photo_id = photo.pk
                    photo.delete()
                    if was_profile_pic:
                        next_photo = user.photos.filter(moderation_status="approved").first()
                        if next_photo:
                            next_photo.is_profile_pic = True
                            next_photo.save(update_fields=["is_profile_pic"])
                _audit_profile_event(
                    request,
                    user,
                    "id_proof_uploaded",
                    "create",
                    "id_proof",
                    proof.pk,
                    resource_repr=f"ID proof {proof.pk}",
                )
                _audit_profile_event(
                    request,
                    user,
                    "profile_photo_moved_to_id_proof",
                    "update",
                    "photo",
                    photo_id,
                    resource_repr=f"Profile photo {photo_id} moved to ID proofs",
                )
                return Response(
                    {"message": "Photo moved to confidential ID proofs."}
                )

            # --- NEW: ADD PHOTO ACTION ---
            if action == "add":
                if settings.MEDIA_STORAGE == "local":
                    try:
                        photo_key = local_media_key_from_url(url)
                    except ValueError as exc:
                        return Response(
                            {"error": str(exc)},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                else:
                    photo_key = "admin_managed_upload"
                is_main = not user.photos.filter(is_profile_pic=True).exists()
                from .models import UserPhoto  # ensure imported

                photo = UserPhoto.objects.create(
                    user=user,
                    image_url=url,
                    is_profile_pic=is_main,
                    public_id=photo_key,
                    moderation_status="approved",
                )
                _audit_profile_event(
                    request,
                    user,
                    "profile_photo_uploaded",
                    "create",
                    "photo",
                    photo.pk,
                    resource_repr=f"Profile photo {photo.pk}",
                )
                return Response({"message": "Photo added by admin successfully."})

            # --- EXISTING ACTIONS ---
            elif action == "delete":
                photo = user.photos.filter(image_url=url).first()
                if photo:
                    was_main = photo.is_profile_pic
                    photo_id = photo.pk
                    _delete_local_profile_image(photo)
                    photo.delete()
                    _audit_profile_event(
                        request,
                        user,
                        "profile_photo_deleted",
                        "delete",
                        "photo",
                        photo_id,
                        resource_repr=f"Profile photo {photo_id}",
                    )
                    if was_main:
                        next_photo = user.photos.filter(moderation_status="approved").first()
                        if next_photo:
                            next_photo.is_profile_pic = True
                            next_photo.save()
                            _audit_profile_event(
                                request,
                                user,
                                "profile_picture_changed",
                                "update",
                                "photo",
                                next_photo.pk,
                                resource_repr=f"Profile photo {next_photo.pk} selected",
                                changes={"selected_photo_id": next_photo.pk},
                            )
                return Response({"message": "Photo deleted by admin."})

            elif action == "set-profile":
                photo = user.photos.filter(image_url=url, moderation_status="approved").first()
                if not photo:
                    return Response(
                        {"error": "Only approved photos can be set as the profile picture."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                previous_photo = user.photos.filter(is_profile_pic=True).first()
                if previous_photo and previous_photo.pk == photo.pk:
                    return Response({"message": "Profile picture is already selected."})
                user.photos.update(is_profile_pic=False)
                photo.is_profile_pic = True
                photo.save(update_fields=["is_profile_pic"])
                _audit_profile_event(
                    request,
                    user,
                    "profile_picture_changed",
                    "update",
                    "photo",
                    photo.pk,
                    resource_repr=f"Profile photo {photo.pk} selected",
                    changes={
                        "from_photo_id": previous_photo.pk if previous_photo else None,
                        "to_photo_id": photo.pk,
                    },
                )
                return Response({"message": "Profile picture updated by admin."})

        except CustomUser.DoesNotExist:
            return Response(
                {"error": "User not found."}, status=status.HTTP_404_NOT_FOUND
            )


class ViewContactDetailsAPI(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_scope = "contact_view"

    def get(self, request, user_id):
        viewer = request.user
        today = timezone.now().date()

        # 1. Check if the user is trying to view themselves
        if viewer.id == user_id:
            user = CustomUser.objects.get(id=user_id, is_active=True)
            return Response(UserContactDetailsSerializer(user).data)

        try:
            target = CustomUser.objects.get(id=user_id, is_active=True)
        except CustomUser.DoesNotExist:
            return Response({"error": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        is_admin = viewer.is_admin_user or viewer.is_staff or viewer.is_superuser
        if (
            viewer.pk != target.pk
            and not is_admin
            and not has_current_member_visibility(viewer)
        ):
            raise PermissionDenied(
                "Your profile must be approved and have an active renewal to view member details."
            )

        if (
            viewer.id != target.id
            and is_admin
            and not user_has_admin_permission(viewer, "users.view_contact")
        ):
            raise PermissionDenied("You do not have permission to view contact details.")

        if (
            not (viewer.is_admin_user or viewer.is_staff or viewer.is_superuser)
            and (
                not target.is_verified
                or target.is_hidden
                or target.renewal_pending
                or not target.visibility_expires_at
                or target.visibility_expires_at < timezone.now()
                or target.is_staff
                or target.is_admin_user
                or target.is_superuser
            )
        ):
            return Response({"error": "Profile is not currently visible."}, status=status.HTTP_404_NOT_FOUND)

        # 2. Check if they have already viewed this specific profile today (don't charge twice)
        already_viewed = ContactViewLog.objects.filter(
            viewer=viewer, viewed_user_id=user_id, timestamp__date=today
        ).exists()

        if not already_viewed:
            # 3. Check the Daily Limit (Max 10)
            views_today = ContactViewLog.objects.filter(
                viewer=viewer, timestamp__date=today
            ).count()

            if views_today >= 10:
                return Response(
                    {"error": "You have reached your daily limit of 10 contact views."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            # 4. Log the new view
            ContactViewLog.objects.create(viewer=viewer, viewed_user_id=user_id)
            target_name = target.get_full_name() or target.username
            log_participant_action(
                request,
                "view",
                "contact",
                target.pk,
                resource_repr=f"{target_name} ({target.username})",
                metadata={
                    "event_type": "contact_view",
                    "target_user_id": target.pk,
                    "target_username": target.username,
                    "target_name": target_name,
                },
            )

        # 5. Return the sensitive data
        try:
            user = CustomUser.objects.get(id=user_id, is_active=True)
            serializer = UserContactDetailsSerializer(user)
            return Response(serializer.data)
        except CustomUser.DoesNotExist:
            return Response(
                {"error": "User not found."}, status=status.HTTP_404_NOT_FOUND
            )


class UserList(generics.ListCreateAPIView):
    serializer_class = UserSerializer
    throttle_scope = "profile_search"

    def get_permissions(self):
        if self.request.method == "GET":
            return [permissions.IsAuthenticated(), HasCurrentMemberVisibility()]
        return super().get_permissions()

    def get_queryset(self):
        # Base: Only show verified, active, non-expired users
        now = timezone.now()
        queryset = CustomUser.objects.filter(
            is_active=True,
            is_verified=True,
            is_hidden=False,
            is_superuser=False,
            is_staff=False,
            is_admin_user=False,
            renewal_pending=False,
        ).filter(visibility_expires_at__gte=now)
        user = self.request.user

        if user.is_authenticated:
            # 1. Filter Opposite Gender
            if user.gender:
                opposite_gender = "female" if user.gender == "male" else "male"
                queryset = queryset.filter(gender=opposite_gender)

            # 2. Filter by Preferred Age (Calculated against DOB)
            if user.pref_age_min and user.pref_age_max:
                today = date.today()
                # To be max 30, you must be born AFTER (today - 31 years)
                min_dob = today - timedelta(days=(user.pref_age_max + 1) * 365.25)
                # To be min 20, you must be born BEFORE (today - 20 years)
                max_dob = today - timedelta(days=user.pref_age_min * 365.25)
                queryset = queryset.filter(date_of_birth__range=[min_dob, max_dob])

            # 3. Filter by Location
            if user.pref_location and user.pref_location != "Any":
                queryset = queryset.filter(location__icontains=user.pref_location)

            # 4. Filter by Cast
            if user.pref_cast and user.pref_cast != "Any":
                queryset = queryset.filter(cast__icontains=user.pref_cast)

        return queryset

    def perform_create(self, serializer):
        user = serializer.save()
        log_participant_action(
            self.request, "create", "profile", user.pk,
            resource_repr=f"{user.username} ({user.email or user.get_full_name()})",
            metadata={
                "event_type": "profile_registered",
                "participant": user.email or user.username,
                "actor_username": user.username,
                "actor_email": user.email,
            },
        )


class ToggleShortlistAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, user_id):
        if not has_current_member_visibility(request.user) and not (
            request.user.is_admin_user or request.user.is_staff or request.user.is_superuser
        ):
            raise PermissionDenied(
                "Your profile must be approved and have an active renewal to manage shortlists."
            )
        target_user = generics.get_object_or_404(CustomUser, id=user_id, is_active=True)
        if target_user == request.user:
            return Response({"error": "Cannot shortlist yourself."}, status=status.HTTP_400_BAD_REQUEST)
        if (
            not (request.user.is_admin_user or request.user.is_staff or request.user.is_superuser)
            and (
                not target_user.is_verified
                or target_user.is_hidden
                or target_user.renewal_pending
                or not target_user.visibility_expires_at
                or target_user.visibility_expires_at < timezone.now()
                or target_user.is_staff
                or target_user.is_admin_user
                or target_user.is_superuser
            )
        ):
            raise Http404("Profile is not currently visible.")

        shortlist, created = Shortlist.objects.get_or_create(user=request.user, shortlisted_user=target_user)
        target_name = target_user.get_full_name() or target_user.username
        if not created:
            shortlist.delete()
            log_participant_action(
                request,
                "delete",
                "profile",
                target_user.pk,
                resource_repr=f"{target_name} ({target_user.username})",
                metadata={
                    "event_type": "profile_unshortlisted",
                    "participant": target_name,
                    "target_user_id": target_user.pk,
                    "target_username": target_user.username,
                    "target_name": target_name,
                },
            )
            return Response({"status": "removed"})

        log_participant_action(
            request,
            "create",
            "profile",
            target_user.pk,
            resource_repr=f"{target_name} ({target_user.username})",
            metadata={
                "event_type": "profile_shortlisted",
                "participant": target_name,
                "target_user_id": target_user.pk,
                "target_username": target_user.username,
                "target_name": target_name,
            },
        )
        return Response({"status": "added"})


class ShortlistedUsersAPIView(generics.ListAPIView):
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated, HasCurrentMemberVisibility]

    def get_queryset(self):
        # Find all profiles the current user has shortlisted
        shortlisted_ids = Shortlist.objects.filter(user=self.request.user).values_list('shortlisted_user_id', flat=True)
        return CustomUser.objects.filter(
            id__in=shortlisted_ids,
            is_active=True,
            is_verified=True,
            is_hidden=False,
            is_staff=False,
            is_admin_user=False,
            is_superuser=False,
            renewal_pending=False,
            visibility_expires_at__gte=timezone.now(),
        )


def _interest_target(request, user_id):
    viewer = request.user
    if viewer.is_admin_user or viewer.is_staff or viewer.is_superuser:
        raise PermissionDenied("Admin and staff accounts cannot use member interests.")
    if not has_current_member_visibility(viewer):
        raise PermissionDenied("Your profile must be verified and visible to express interest.")
    if viewer.pk == user_id:
        raise serializers.ValidationError("You cannot express interest in your own profile.")

    target = CustomUser.objects.filter(
        pk=user_id,
        is_active=True,
        is_verified=True,
        is_hidden=False,
        is_superuser=False,
        is_staff=False,
        is_admin_user=False,
        renewal_pending=False,
        visibility_expires_at__gte=timezone.now(),
    ).first()
    if not target:
        raise Http404("Profile is not currently visible.")
    return target


class InterestRequestView(APIView):
    permission_classes = [permissions.IsAuthenticated, HasCurrentMemberVisibility]

    def get(self, request, user_id):
        target = _interest_target(request, user_id)
        interest = Interest.objects.filter(sender=request.user, recipient=target).first()
        if not interest:
            return Response({"status": "none", "interest_id": None})
        return Response({
            "status": interest.status,
            "interest_id": interest.pk,
        })

    def post(self, request, user_id):
        target = _interest_target(request, user_id)
        interest, created = Interest.objects.get_or_create(
            sender=request.user,
            recipient=target,
            defaults={"status": Interest.STATUS_PENDING},
        )
        previous_status = None
        if not created:
            with transaction.atomic():
                interest = Interest.objects.select_for_update().get(pk=interest.pk)
                if interest.status in {Interest.STATUS_WITHDRAWN, Interest.STATUS_IGNORED}:
                    previous_status = interest.status
                    now = timezone.now()
                    interest.status = Interest.STATUS_PENDING
                    interest.created_at = now
                    interest.responded_at = None
                    interest.save(update_fields=["status", "created_at", "responded_at", "updated_at"])
                    created = True
                else:
                    return Response({
                        "id": interest.pk,
                        "status": interest.status,
                        "created": False,
                    })

        _audit_profile_event(
            request,
            target,
            "interest_sent",
            "create",
            "interest",
            interest.pk,
            resource_repr=f"Interest for {target.get_full_name() or target.username}",
            changes={"status": {"from": previous_status, "to": Interest.STATUS_PENDING}},
        )
        return Response(
            {"id": interest.pk, "status": interest.status, "created": True},
            status=status.HTTP_201_CREATED,
        )


class MyInterestListView(generics.ListAPIView):
    serializer_class = InterestRequestSerializer
    permission_classes = [permissions.IsAuthenticated, HasCurrentMemberVisibility]

    def get_queryset(self):
        direction = self.kwargs["direction"]
        if direction == "received":
            return Interest.objects.filter(
                recipient=self.request.user,
                sender__is_active=True,
                sender__is_verified=True,
                sender__is_hidden=False,
                sender__is_staff=False,
                sender__is_admin_user=False,
                sender__is_superuser=False,
                sender__renewal_pending=False,
                sender__visibility_expires_at__gte=timezone.now(),
                status=Interest.STATUS_PENDING,
            ).select_related("sender", "recipient")
        if direction == "sent":
            return Interest.objects.filter(
                sender=self.request.user,
                recipient__is_active=True,
                recipient__is_verified=True,
                recipient__is_hidden=False,
                recipient__is_staff=False,
                recipient__is_admin_user=False,
                recipient__is_superuser=False,
                recipient__renewal_pending=False,
                recipient__visibility_expires_at__gte=timezone.now(),
                status__in=[
                    Interest.STATUS_PENDING,
                    Interest.STATUS_ACCEPTED,
                    Interest.STATUS_IGNORED,
                    Interest.STATUS_WITHDRAWN,
                ],
            ).select_related("sender", "recipient")
        raise Http404("Unknown interest list.")


class MyMutualMatchesView(APIView):
    permission_classes = [permissions.IsAuthenticated, HasCurrentMemberVisibility]

    def get(self, request):
        interests = Interest.objects.filter(
            status=Interest.STATUS_ACCEPTED,
        ).filter(
            Q(
                sender=request.user,
                recipient__is_active=True,
                recipient__is_verified=True,
                recipient__is_hidden=False,
                recipient__is_staff=False,
                recipient__is_admin_user=False,
                recipient__is_superuser=False,
                recipient__renewal_pending=False,
                recipient__visibility_expires_at__gte=timezone.now(),
            )
            | Q(
                recipient=request.user,
                sender__is_active=True,
                sender__is_verified=True,
                sender__is_hidden=False,
                sender__is_staff=False,
                sender__is_admin_user=False,
                sender__is_superuser=False,
                sender__renewal_pending=False,
                sender__visibility_expires_at__gte=timezone.now(),
            )
        ).select_related("sender", "recipient")
        matches_by_id = {}
        for interest in interests:
            match = interest.recipient if interest.sender_id == request.user.pk else interest.sender
            matches_by_id[match.pk] = match
        serializer = UserSerializer(
            list(matches_by_id.values()),
            many=True,
            context={"request": request},
        )
        return Response(serializer.data)


class InterestResponseView(APIView):
    permission_classes = [permissions.IsAuthenticated, HasCurrentMemberVisibility]

    @transaction.atomic
    def post(self, request, interest_id):
        action = request.data.get("action")
        if action not in {"accept", "ignore"}:
            return Response(
                {"detail": "Action must be 'accept' or 'ignore'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        initial_interest = Interest.objects.filter(pk=interest_id).first()
        if not initial_interest:
            raise Http404("Interest request not found.")
        if initial_interest.recipient_id != request.user.pk:
            raise PermissionDenied("Only the recipient can respond to this request.")
        interest_sender = initial_interest.sender
        if (
            not has_current_member_visibility(interest_sender)
            or interest_sender.is_hidden
            or interest_sender.is_staff
            or interest_sender.is_admin_user
            or interest_sender.is_superuser
        ):
            raise Http404("Profile is not currently visible.")

        sender_id = initial_interest.sender_id
        recipient_id = initial_interest.recipient_id
        related_interests = list(
            Interest.objects.select_for_update()
            .filter(
                Q(sender_id=sender_id, recipient_id=recipient_id)
                | Q(sender_id=recipient_id, recipient_id=sender_id)
            )
            .order_by("pk")
        )
        interest = next(
            (item for item in related_interests if item.pk == interest_id),
            None,
        )
        if not interest:
            raise Http404("Interest request not found.")
        if interest.status != Interest.STATUS_PENDING:
            return Response(
                {"detail": "This interest request has already been handled."},
                status=status.HTTP_409_CONFLICT,
            )

        now = timezone.now()
        accepted = action == "accept"
        interest.status = Interest.STATUS_ACCEPTED if accepted else Interest.STATUS_IGNORED
        interest.responded_at = now
        interest.save(update_fields=["status", "responded_at", "updated_at"])

        if accepted:
            reverse_interest = next(
                (
                    item
                    for item in related_interests
                    if item.sender_id == request.user.pk
                    and item.recipient_id == interest.sender_id
                    and item.status == Interest.STATUS_PENDING
                ),
                None,
            )
            if reverse_interest:
                reverse_interest.status = Interest.STATUS_ACCEPTED
                reverse_interest.responded_at = now
                reverse_interest.save(update_fields=["status", "responded_at", "updated_at"])

        event_type = "interest_accepted" if accepted else "interest_ignored"
        _audit_profile_event(
            request,
            interest.sender,
            event_type,
            "update",
            "interest",
            interest.pk,
            resource_repr=f"Interest from {interest.sender.get_full_name() or interest.sender.username}",
            changes={"status": {"from": Interest.STATUS_PENDING, "to": interest.status}},
        )
        return Response({
            "id": interest.pk,
            "status": interest.status,
            "mutual_match": accepted,
        })


class InterestWithdrawView(APIView):
    permission_classes = [permissions.IsAuthenticated, HasCurrentMemberVisibility]

    @transaction.atomic
    def delete(self, request, interest_id):
        interest = Interest.objects.select_for_update().filter(pk=interest_id).first()
        if not interest:
            raise Http404("Interest request not found.")
        if interest.sender_id != request.user.pk:
            raise PermissionDenied("Only the sender can withdraw this request.")
        if interest.status not in {Interest.STATUS_PENDING, Interest.STATUS_IGNORED}:
            return Response(
                {"detail": "Only unanswered requests can be withdrawn."},
                status=status.HTTP_409_CONFLICT,
            )

        interest.status = Interest.STATUS_WITHDRAWN
        interest.responded_at = timezone.now()
        interest.save(update_fields=["status", "responded_at", "updated_at"])
        _audit_profile_event(
            request,
            interest.recipient,
            "interest_withdrawn",
            "delete",
            "interest",
            interest.pk,
            resource_repr=f"Interest for {interest.recipient.get_full_name() or interest.recipient.username}",
            changes={"status": {"from": "pending", "to": Interest.STATUS_WITHDRAWN}},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminRenewalPendingView(generics.ListAPIView):
    """
    Lists all users whose visibility has expired (or is expiring within 7 days)
    and are flagged as renewal_pending, or have expired visibility.
    Only accessible to admin users with profile.
    """
    permission_classes = [IsAdminUserPerm]
    serializer_class = UserSerializer

    def get_queryset(self):
        now = timezone.now()
        # Show users who are:
        # 1. Verified but expired (or expiring within 7 days), OR
        # 2. Flagged as renewal_pending
        return CustomUser.objects.filter(
            is_active=True,
            is_verified=True,
            is_superuser=False,
        ).filter(
            Q(visibility_expires_at__isnull=False, visibility_expires_at__lte=now + timedelta(days=7)) |
            Q(renewal_pending=True)
        ).order_by("visibility_expires_at")


class AdminRenewUserView(APIView):
    """
    Admin endpoint to renew a specific user's visibility.
    POST with {"days": 180} or just {} for the default 180-day renewal.
    """
    permission_classes = [IsAdminUserPerm]

    def post(self, request, user_id):
        try:
            user = CustomUser.objects.get(id=user_id, is_active=True, is_superuser=False)
        except CustomUser.DoesNotExist:
            return Response(
                {"error": "User not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        days = request.data.get("days", 180)
        try:
            days = int(days)
            if days <= 0:
                raise ValueError()
        except (ValueError, TypeError):
            return Response(
                {"error": "Days must be a positive integer."},
                status=status.HTTP_400_BAD_REQUEST
            )

        new_expiry = user.renew_visibility(days=days)
        _audit_profile_event(
            request,
            user,
            "profile_renewed",
            "update",
            "renewal",
            user.pk,
            changes={"renewed_days": days, "new_expiry": new_expiry.isoformat()},
        )
        return Response({
            "message": f"Visibility renewed for {days} days.",
            "new_expiry": new_expiry.isoformat(),
            "user_id": user.id,
            "username": user.username,
        })



class AdminCreateUserView(APIView):
    """
    Admin endpoint to create a new user profile (male or female).
    Admin-created profiles are auto-verified and skip the approval workflow,
    and get a 180-day visibility window (handled in CustomUser.save()).
    """
    permission_classes = [has_admin_permission("users.create")]

    def post(self, request):
        data = request.data

        # Basic required fields
        required = ["first_name", "last_name", "gender", "phone_number"]
        missing = [f for f in required if not data.get(f)]
        if missing:
            return Response(
                {"error": f"Missing required fields: {', '.join(missing)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Phone must be unique
        phone = data.get("phone_number")
        if CustomUser.objects.filter(phone_number=phone).exists():
            return Response(
                {"error": "A profile with this phone number already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Email must be unique if provided
        email = data.get("email")
        if email and CustomUser.objects.filter(email__iexact=email).exists():
            return Response(
                {"error": "A profile with this email already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        password = data.get("password")
        if not password:
            return Response(
                {"error": "Password is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Build the user with all available fields
        dob_raw = data.get("date_of_birth") or None
        dob = None
        if dob_raw:
            try:
                dob = datetime.strptime(dob_raw, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                dob = None

        user = CustomUser(
            first_name=data.get("first_name"),
            last_name=data.get("last_name"),
            email=email or None,
            phone_number=phone,
            gender=data.get("gender"),
            date_of_birth=dob,
            time_of_birth=data.get("time_of_birth") or None,
            place_of_birth=data.get("place_of_birth") or None,
            cast=data.get("cast") or None,
            location=data.get("location") or None,
            height=data.get("height") or None,
            weight=data.get("weight") or None,
            complexion=data.get("complexion") or None,
            mother_name=data.get("mother_name") or None,
            father_name=data.get("father_name") or None,
            mother_contact=data.get("mother_contact") or None,
            father_contact=data.get("father_contact") or None,
            education=data.get("education") or None,
            profession=data.get("profession") or None,
            address=data.get("address") or None,
            diet=data.get("diet") or None,
            drink=data.get("drink") or None,
            astrology=data.get("astrology") or None,
            is_verified=True,  # Admin-created => skip approval, 1yr visibility
        )
        user.set_password(password)
        user.save()
        log_admin_action(
            request, "create", "profile", user.pk,
            resource_repr=f"{user.username} ({user.email or user.get_full_name()})",
            metadata={
                "participant": user.email or user.username,
                "event_type": "profile_registered",
            },
        )

        return Response(
            UserSerializer(user).data,
            status=status.HTTP_201_CREATED,
        )



class AdminExportPdfView(APIView):
    """
    Admin endpoint to download a landscape PDF summary of users.

    Layout:
      1. Photo grid pages — all males first, then all females — in color,
         4 rows × 9 cols = 36 photos per page, each with serial number,
         name + BSS ID + location below.
      2. Detailed data table pages — black-and-white friendly — with
         8 columns: Sr No, Name+Location, Mobile, Birth Details (DOB/TOB/POB),
         Profession+Income, Height/Weight/Mangal/Shani, Education, Caste+Subcast.

    Query params (all optional):
      ids   - comma-separated user ids, e.g. ?ids=1,2,3
              (defaults to all non-superuser users)
    """
    permission_classes = [has_admin_permission("users.export")]
    throttle_scope = "admin_export"

    def _fetch_image(self, url, width, height):
        """Download and crop/fit a remote image into a BytesIO. Returns None on failure."""
        if not url:
            return None
        try:
            import urllib.request
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                raw = resp.read()
            from io import BytesIO as _BIO
            from PIL import Image
            img = Image.open(_BIO(raw))
            if img.mode != "RGB":
                img = img.convert("RGB")
            # Center-crop to the target aspect ratio, then resize
            target_ratio = width / height
            w, h = img.size
            current_ratio = w / h
            if current_ratio > target_ratio:
                new_w = int(h * target_ratio)
                left = (w - new_w) // 2
                img = img.crop((left, 0, left + new_w, h))
            else:
                new_h = int(w / target_ratio)
                top = (h - new_h) // 2
                img = img.crop((0, top, w, top + new_h))
            img = img.resize((width, height))
            buf = _BIO()
            img.save(buf, format="PNG")
            buf.seek(0)
            return buf
        except Exception as exc:  # noqa: BLE001
            print(f"[PDF] Failed to load image {url}: {exc}")
            return None

    def _get_profile_pic_url(self, user):
        photo = user.photos.filter(is_profile_pic=True).first()
        if photo and photo.image_url:
            return photo.image_url
        first = user.photos.first()
        return first.image_url if first and first.image_url else None

    def get(self, request):
        from io import BytesIO
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib import colors
        from reportlab.lib.units import inch
        from reportlab.lib.utils import ImageReader
        from reportlab.platypus import (
            SimpleDocTemplate, Table, TableStyle, Paragraph, Image as RLImage,
            Spacer, PageBreak,
        )
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle

        # Build queryset
        users = CustomUser.objects.filter(is_active=True, is_superuser=False).order_by("pk")
        ids_param = request.query_params.get("ids")
        if ids_param:
            ids = [i.strip() for i in ids_param.split(",") if i.strip()]
            users = users.filter(pk__in=ids)
        users = list(users)
        if not users:
            return Response({"error": "No users to export."}, status=status.HTTP_400_BAD_REQUEST)

        # Fixed layout: 9 columns, 4 rows = 36 per page
        cols = 9
        rows_per_page = 4

        page_w, page_h = landscape(A4)
        margin = 0.3 * inch
        gap = 6

        buf = BytesIO()
        doc = SimpleDocTemplate(
            buf, pagesize=landscape(A4), title="Matrimony User Summary",
            leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=margin,
        )

        styles = getSampleStyleSheet()
        section_style = ParagraphStyle(
            "pdf_section", parent=styles["Heading2"], fontSize=12, leading=14,
            spaceBefore=6, spaceAfter=4, textColor=colors.black,
        )
        photo_name_style = ParagraphStyle(
            "photo_name", parent=styles["Normal"], fontSize=6, leading=7.5,
            alignment=1, fontName="Helvetica-Bold",
        )
        photo_loc_style = ParagraphStyle(
            "photo_loc", parent=styles["Normal"], fontSize=5, leading=6.5,
            alignment=1, textColor=colors.HexColor("#555555"),
        )
        table_header_style = ParagraphStyle(
            "table_header", parent=styles["Normal"], fontSize=6.5, leading=8,
            alignment=1, fontName="Helvetica-Bold", textColor=colors.white,
        )
        table_cell_style = ParagraphStyle(
            "table_cell", parent=styles["Normal"], fontSize=5.5, leading=7,
            alignment=1,
        )
        table_cell_left_style = ParagraphStyle(
            "table_cell_left", parent=table_cell_style, alignment=0,
        )

        elements = []

        # ------------------------------------------------------------------
        # Section 1: Photo grid — males first, then females — in color
        # 9 cols × 4 rows = 36 per page
        # ------------------------------------------------------------------
        males = [u for u in users if (u.gender or "").lower() == "male"]
        females = [u for u in users if (u.gender or "").lower() == "female"]
        others = [u for u in users if (u.gender or "").lower() not in ("male", "female")]

        # Global serial counter for photo grid (continues across genders)
        photo_serial = 0

        def build_photo_grid(user_list, section_title):
            """Build a grid of headshots with serial number, name + BSS ID + location."""
            nonlocal photo_serial
            grid_elements = []
            grid_elements.append(Paragraph(section_title, section_style))
            grid_elements.append(Spacer(1, 4))

            photo_w = (page_w - 2 * margin - (cols - 1) * gap) / cols
            photo_h = photo_w * 1.3  # portrait aspect for headshots

            def build_photo_cell(user):
                nonlocal photo_serial
                photo_serial += 1
                pic_url = self._get_profile_pic_url(user)
                img_buf = self._fetch_image(pic_url, int(photo_w), int(photo_h)) if pic_url else None
                if img_buf:
                    img_element = RLImage(img_buf, width=photo_w, height=photo_h)
                else:
                    img_element = Table(
                        [[Paragraph("No Photo", photo_loc_style)]],
                        colWidths=[photo_w], rowHeights=[photo_h],
                    )
                    img_element.setStyle(TableStyle([
                        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#e8e8e8")),
                        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ]))

                name = f"{user.first_name} {user.last_name}".strip() or user.username
                name_with_bss = f"{name} ({user.username})"
                location = user.location or "-"
                rows = [
                    [img_element],
                    [Paragraph(f"{photo_serial}. {name_with_bss}", photo_name_style)],
                    [Paragraph(location, photo_loc_style)],
                ]
                cell = Table(rows, colWidths=[photo_w])
                cell.setStyle(TableStyle([
                    ("TOPPADDING", (0, 0), (-1, -1), 1),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                    ("LEFTPADDING", (0, 0), (-1, -1), 1),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 1),
                    ("BOX", (0, 0), (-1, -1), 0.4, colors.HexColor("#999999")),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]))
                return cell

            # Process in chunks of cols * rows_per_page = 36 per page
            per_page = cols * rows_per_page
            for page_start in range(0, len(user_list), per_page):
                page_users = user_list[page_start:page_start + per_page]
                
                for row_start in range(0, len(page_users), cols):
                    chunk = page_users[row_start:row_start + cols]
                    row = [build_photo_cell(u) for u in chunk]
                    while len(row) < cols:
                        row.append("")
                    row_table = Table([row], colWidths=[photo_w] * cols, hAlign="LEFT")
                    row_table.setStyle(TableStyle([
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("TOPPADDING", (0, 0), (-1, -1), gap // 2),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), gap // 2),
                        ("LEFTPADDING", (0, 0), (-1, -1), 0),
                        ("RIGHTPADDING", (0, 0), (-1, -1), gap),
                    ]))
                    grid_elements.append(row_table)
                    grid_elements.append(Spacer(1, gap))
                
                # Page break after each page (36 photos) except the last
                if page_start + per_page < len(user_list):
                    grid_elements.append(PageBreak())
                    grid_elements.append(Paragraph(section_title, section_style))
                    grid_elements.append(Spacer(1, 4))

            return grid_elements

        if males:
            elements.extend(build_photo_grid(males, "MALE CANDIDATES"))
            elements.append(PageBreak())
        if females:
            elements.extend(build_photo_grid(females, "FEMALE CANDIDATES"))
            elements.append(PageBreak())

        # ------------------------------------------------------------------
        # Section 2: Detailed data table — black-and-white friendly
        # 8 columns as specified
        # ------------------------------------------------------------------
        elements.append(Paragraph("DETAILED CANDIDATE INFORMATION", section_style))
        elements.append(Spacer(1, 4))

        def fmt_date(d):
            return d.strftime("%d-%m-%Y") if d else "-"

        def fmt_time(t):
            return t.strftime("%H:%M") if t else "-"

        table_data = [
            [
                Paragraph("Sr No", table_header_style),
                Paragraph("Name\nLocation", table_header_style),
                Paragraph("Mobile", table_header_style),
                Paragraph("DOB\nTOB\nPOB", table_header_style),
                Paragraph("Profession\nIncome", table_header_style),
                Paragraph("Height\nWeight\nMangal\nShani", table_header_style),
                Paragraph("Education", table_header_style),
                Paragraph("Caste\nSubcast", table_header_style),
            ]
        ]

        # Calculate column widths to fit landscape A4
        # Page width: 841.89 - 2*margin(0.3*72=21.6) = ~798.7 pts
        # 8 columns with small gaps
        col_widths = [
            0.45 * inch,   # Sr No
            1.1 * inch,    # Name + Location
            0.85 * inch,   # Mobile
            1.0 * inch,    # DOB/TOB/POB
            1.0 * inch,    # Profession + Income
            0.9 * inch,    # Height/Weight/Mangal/Shani
            0.85 * inch,   # Education
            0.95 * inch,   # Caste/Subcast
        ]

        for idx, user in enumerate(users, start=1):
            name = f"{user.first_name} {user.last_name}".strip() or user.username
            name_with_bss = f"{name} ({user.username})"
            location = user.location or "-"
            name_loc = f"{name_with_bss}<br/>{location}"
            
            contact = user.phone_number or "-"
            
            dob = fmt_date(user.date_of_birth)
            tob = fmt_time(user.time_of_birth)
            pob = user.place_of_birth or user.location or "-"
            birth_details = f"DOB: {dob}<br/>TOB: {tob}<br/>POB: {pob}"
            
            profession = user.profession or "-"
            # Income field doesn't exist in model, use placeholder
            income = "Not specified"
            prof_income = f"{profession}<br/>Income: {income}"
            
            height = user.height or "-"
            weight = f"{user.weight} kg" if user.weight else "-"
            # Mangal/Shani from astrology field
            astrology = user.astrology or "-"
            mangal = "Yes" if "manglik" in astrology.lower() else "No"
            shani = "Yes" if "shani" in astrology.lower() else "No"
            hwms = f"Ht: {height}<br/>Wt: {weight}<br/>Mangal: {mangal}<br/>Shani: {shani}"
            
            education = user.education or "-"
            
            cast = user.cast or "-"
            # Subcast not in model, use placeholder
            subcast = "Not specified"
            caste_subcast = f"{cast}<br/>Subcast: {subcast}"

            table_data.append([
                Paragraph(str(idx), table_cell_style),
                Paragraph(name_loc, table_cell_left_style),
                Paragraph(contact, table_cell_style),
                Paragraph(birth_details, table_cell_style),
                Paragraph(prof_income, table_cell_left_style),
                Paragraph(hwms, table_cell_style),
                Paragraph(education, table_cell_style),
                Paragraph(caste_subcast, table_cell_left_style),
            ])

        detail_table = Table(table_data, colWidths=col_widths, repeatRows=1)
        detail_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.black),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.black),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ("LEFTPADDING", (0, 0), (-1, -1), 2),
            ("RIGHTPADDING", (0, 0), (-1, -1), 2),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f2f2")]),
        ]))
        elements.append(detail_table)

        doc.build(elements)
        buf.seek(0)

        response = HttpResponse(buf.read(), content_type="application/pdf")
        ts = timezone.now().strftime("%Y%m%d_%H%M")
        response["Content-Disposition"] = f"attachment; filename=matrimony_users_summary_{ts}.pdf"
        return response


# =============================================================================
# RBAC Admin API Views
# =============================================================================

class AdminGroupSerializer(serializers.ModelSerializer):
    admin_count = serializers.SerializerMethodField()
    
    class Meta:
        model = AdminGroup
        fields = ['id', 'name', 'description', 'permissions', 'is_system_group', 'admin_count', 'created_at', 'updated_at']
        read_only_fields = ['id', 'is_system_group', 'created_at', 'updated_at', 'admin_count']
    
    def get_admin_count(self, obj):
        return obj.admin_users.count()


class AdminGroupListCreateView(generics.ListCreateAPIView):
    queryset = AdminGroup.objects.all()
    serializer_class = AdminGroupSerializer

    def get_permissions(self):
        if self.request.method == "GET":
            return [has_admin_permission("admin_groups.view", "admin_users.assign_group")()]
        required_permission = {
            "POST": "admin_groups.create",
        }.get(self.request.method)
        if required_permission:
            return [has_admin_permission(required_permission)()]
        return [IsAdminUserPerm()]


class AdminGroupDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = AdminGroup.objects.all()
    serializer_class = AdminGroupSerializer

    def get_permissions(self):
        required_permission = {
            "GET": "admin_groups.view",
            "PUT": "admin_groups.edit",
            "PATCH": "admin_groups.edit",
            "DELETE": "admin_groups.delete",
        }.get(self.request.method)
        if required_permission:
            return [has_admin_permission(required_permission)()]
        return [IsAdminUserPerm()]

    def perform_update(self, serializer):
        group = serializer.instance
        if group.is_system_group and group.name == "Super Admins":
            raise PermissionDenied("The Super Admins group cannot be edited.")
        serializer.save()
    
    def destroy(self, request, *args, **kwargs):
        group = self.get_object()
        if group.is_system_group:
            return Response(
                {"error": "Cannot delete system groups."},
                status=status.HTTP_400_BAD_REQUEST
            )
        return super().destroy(request, *args, **kwargs)


class AdminGroupCloneView(APIView):
    permission_classes = [has_admin_permission("admin_groups.clone")]
    
    def post(self, request, pk):
        try:
            group = AdminGroup.objects.get(pk=pk)
        except AdminGroup.DoesNotExist:
            return Response({"error": "Group not found."}, status=status.HTTP_404_NOT_FOUND)

        if group.is_system_group and group.name == "Super Admins":
            raise PermissionDenied("The Super Admins group cannot be cloned.")
        
        new_name = request.data.get('name', f"{group.name} (Copy)")
        new_group = AdminGroup.objects.create(
            name=new_name,
            description=group.description,
            permissions=group.permissions,
            is_system_group=False,
            created_by=request.user
        )
        serializer = AdminGroupSerializer(new_group)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class AdminPermissionListView(APIView):
    permission_classes = [has_admin_permission("admin_groups.view")]
    
    def get(self, request):
        permissions_list = [
            # Users
            {"category": "users", "permission": "users.view", "description": "View user profiles"},
            {"category": "users", "permission": "users.view_contact", "description": "View contact details (phone, email)"},
            {"category": "users", "permission": "users.edit", "description": "Edit user profile fields"},
            {"category": "users", "permission": "users.create", "description": "Create user profiles"},
            {"category": "users", "permission": "users.delete", "description": "Delete user accounts"},
            {"category": "users", "permission": "users.verify", "description": "Verify/unverify users"},
            {"category": "users", "permission": "users.renew", "description": "Renew profile visibility"},
            {"category": "users", "permission": "users.hide", "description": "Hide/unhide profiles"},
            {"category": "users", "permission": "users.export", "description": "Export user data"},
            # Photos
            {"category": "photos", "permission": "photos.view", "description": "View user photos"},
            {"category": "photos", "permission": "photos.approve", "description": "Approve/reject photos"},
            {"category": "photos", "permission": "photos.delete", "description": "Delete photos"},
            {"category": "photos", "permission": "photos.set_profile", "description": "Set profile picture"},
            # Verifications
            {"category": "verifications", "permission": "verifications.view", "description": "View pending verifications"},
            {"category": "verifications", "permission": "verifications.approve", "description": "Approve ID proofs"},
            {"category": "verifications", "permission": "verifications.reject", "description": "Reject ID proofs"},
            {"category": "verifications", "permission": "verifications.bulk", "description": "Bulk approve/reject"},
            # Renewals
            {"category": "renewals", "permission": "renewals.view", "description": "View pending renewals"},
            {"category": "renewals", "permission": "renewals.approve", "description": "Approve renewals"},
            {"category": "renewals", "permission": "renewals.reject", "description": "Reject renewals"},
            {"category": "renewals", "permission": "renewals.bulk", "description": "Bulk process renewals"},
            # Reports
            {"category": "reports", "permission": "reports.view", "description": "View reported content"},
            {"category": "reports", "permission": "reports.resolve", "description": "Resolve reports"},
            {"category": "reports", "permission": "reports.dismiss", "description": "Dismiss reports"},
            {"category": "reports", "permission": "reports.ban", "description": "Ban reported users"},
            # Analytics
            {"category": "analytics", "permission": "analytics.view", "description": "View dashboard analytics"},
            {"category": "analytics", "permission": "analytics.export", "description": "Export analytics data"},
            {"category": "analytics", "permission": "analytics.realtime", "description": "Real-time metrics"},
            # Admin Users
            {"category": "admin_users", "permission": "admin_users.view", "description": "View admin users"},
            {"category": "admin_users", "permission": "admin_users.create", "description": "Create admin users"},
            {"category": "admin_users", "permission": "admin_users.edit", "description": "Edit admin users"},
            {"category": "admin_users", "permission": "admin_users.delete", "description": "Delete admin users"},
            {"category": "admin_users", "permission": "admin_users.assign_group", "description": "Assign groups to admins"},
            {"category": "admin_users", "permission": "admin_users.reset_password", "description": "Reset admin passwords"},
            # Admin Groups
            {"category": "admin_groups", "permission": "admin_groups.view", "description": "View groups"},
            {"category": "admin_groups", "permission": "admin_groups.create", "description": "Create groups"},
            {"category": "admin_groups", "permission": "admin_groups.edit", "description": "Edit group permissions"},
            {"category": "admin_groups", "permission": "admin_groups.delete", "description": "Delete groups"},
            {"category": "admin_groups", "permission": "admin_groups.clone", "description": "Clone groups"},
            # Settings
            {"category": "settings", "permission": "settings.view", "description": "View system settings"},
            {"category": "settings", "permission": "settings.edit", "description": "Edit system settings"},
            {"category": "settings", "permission": "settings.site_config", "description": "Site configuration"},
            {"category": "settings", "permission": "settings.email_templates", "description": "Email templates"},
            # Audit Logs
            {"category": "audit_logs", "permission": "audit_logs.view", "description": "View audit logs"},
            {"category": "audit_logs", "permission": "audit_logs.export", "description": "Export audit logs"},
        ]
        return Response(permissions_list)


class AdminUserSerializer(serializers.ModelSerializer):
    groups = AdminGroupSerializer(many=True, read_only=True)
    group_ids = serializers.ListField(
        child=serializers.IntegerField(), write_only=True, required=False
    )
    email = serializers.EmailField(source='user.email', required=False, allow_null=True)
    username = serializers.CharField(source='user.username')
    first_name = serializers.CharField(source='user.first_name')
    last_name = serializers.CharField(source='user.last_name')
    is_superuser = serializers.BooleanField(source='user.is_superuser', read_only=True)
    
    class Meta:
        model = AdminUser
        fields = [
            'id', 'employee_id', 'department', 'groups', 'group_ids',
            'is_active', 'last_login_ip', 'failed_login_attempts', 'locked_until',
            'created_at', 'updated_at', 'email', 'username', 'first_name', 'last_name', 'is_superuser'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'last_login_ip', 'failed_login_attempts', 'locked_until', 'is_superuser']

    def validate_group_ids(self, value):
        if len(set(value)) != len(value):
            raise serializers.ValidationError("Group IDs must be unique.")

        groups = AdminGroup.objects.filter(pk__in=value)
        if groups.count() != len(value):
            raise serializers.ValidationError("One or more selected groups do not exist.")
        if groups.filter(name__iexact="Super Admins", is_system_group=True).exists():
            raise serializers.ValidationError("Staff users cannot be assigned to the Super Admins group.")
        return value
    
    def update(self, instance, validated_data):
        user_data = {}
        group_ids = validated_data.pop("group_ids", None)
        # Extract user fields
        if 'user' in validated_data:
            user_data = validated_data.pop('user')
        else:
            # Handle flat structure from source fields
            for field in ['username', 'first_name', 'last_name', 'email']:
                if field in validated_data:
                    user_data[field] = validated_data.pop(field)
        
        # Update user if there are user fields
        if user_data:
            user = instance.user
            for attr, value in user_data.items():
                setattr(user, attr, value)
            user.save()
        
        # Update admin user fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if group_ids is not None:
            instance.groups.set(AdminGroup.objects.filter(pk__in=group_ids))

        if "is_active" in validated_data:
            instance.user.is_active = instance.is_active
            instance.user.save(update_fields=["is_active"])
            if not instance.is_active:
                Token.objects.filter(user=instance.user).delete()
        
        return instance


def _admin_user_update_permissions(request):
    provided_fields = set(request.data)
    required_permissions = []
    if "group_ids" in provided_fields:
        required_permissions.append("admin_users.assign_group")
    if provided_fields - {"group_ids"} or not required_permissions:
        required_permissions.append("admin_users.edit")
    return [has_admin_permission(permission)() for permission in required_permissions]


class AdminUserListCreateView(generics.ListCreateAPIView):
    serializer_class = AdminUserSerializer
    permission_classes = [has_admin_permission('admin_users.view', 'admin_users.create')]

    def get_queryset(self):
        users = AdminUser.objects.select_related('user').prefetch_related('groups').filter(
            user__is_superuser=False
        )
        if self.request.query_params.get("include_inactive") != "true":
            users = users.filter(user__is_active=True, is_active=True)
        return users
    
    def get_permissions(self):
        if self.request.method == 'POST':
            return [has_admin_permission('admin_users.create')()]
        return [has_admin_permission('admin_users.view')()]


class AdminUserDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = AdminUser.objects.select_related('user').prefetch_related('groups').filter(
        user__is_superuser=False
    )
    serializer_class = AdminUserSerializer
    permission_classes = [has_admin_permission('admin_users.view', 'admin_users.edit', 'admin_users.delete')]
    
    def get_permissions(self):
        if self.request.method in ['PUT', 'PATCH']:
            return _admin_user_update_permissions(self.request)
        elif self.request.method == 'DELETE':
            return [has_admin_permission('admin_users.delete')()]
        return [has_admin_permission('admin_users.view')()]

    def get_queryset(self):
        users = AdminUser.objects.select_related('user').prefetch_related('groups')
        if self.request.method != "POST" and self.request.query_params.get("include_inactive") != "true":
            users = users.filter(user__is_active=True, is_active=True)
        return users

    def destroy(self, request, *args, **kwargs):
        admin_user = self.get_object()
        if admin_user.user.is_superuser:
            return Response(
                {"error": "Cannot deactivate superuser accounts."},
                status=status.HTTP_403_FORBIDDEN,
            )
        _deactivate_account(admin_user.user)
        admin_user.is_active = False
        admin_user.save(update_fields=["is_active"])
        log_admin_action(
            request,
            "admin_user_deactivated",
            "admin_user",
            admin_user.pk,
            resource_repr=f"{admin_user.user.username} ({admin_user.user.email})",
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminUserRestoreView(APIView):
    permission_classes = [has_admin_permission("admin_users.delete")]

    def post(self, request, pk):
        admin_user = AdminUser.objects.filter(
            pk=pk,
            user__is_superuser=False,
        ).filter(Q(user__is_active=False) | Q(is_active=False)).first()
        if not admin_user:
            return Response({"error": "Inactive staff user not found."}, status=status.HTTP_404_NOT_FOUND)
        admin_user.user.is_active = True
        admin_user.user.save(update_fields=["is_active"])
        admin_user.is_active = True
        admin_user.save(update_fields=["is_active"])
        log_admin_action(
            request,
            "admin_user_reactivated",
            "admin_user",
            admin_user.pk,
            resource_repr=f"{admin_user.user.username} ({admin_user.user.email})",
        )
        return Response({"message": "Staff account reactivated."})


class AdminUserResetPasswordView(APIView):
    permission_classes = [has_admin_permission('admin_users.reset_password')]
    
    def post(self, request, pk):
        try:
            admin_user = AdminUser.objects.get(pk=pk, user__is_active=True)
        except AdminUser.DoesNotExist:
            return Response({"error": "Admin user not found."}, status=status.HTTP_404_NOT_FOUND)
        
        new_password = request.data.get('password')
        if not new_password:
            return Response({"error": "Password is required."}, status=status.HTTP_400_BAD_REQUEST)
        
        admin_user.user.set_password(new_password)
        admin_user.user.save()
        admin_user.password_changed_at = timezone.now()
        admin_user.save(update_fields=['password_changed_at'])
        
        return Response({"message": "Password reset successfully."})


class AdminUserUnlockView(APIView):
    permission_classes = [has_admin_permission('admin_users.edit')]
    
    def post(self, request, pk):
        try:
            admin_user = AdminUser.objects.get(pk=pk, user__is_active=True)
        except AdminUser.DoesNotExist:
            return Response({"error": "Admin user not found."}, status=status.HTTP_404_NOT_FOUND)
        
        admin_user.failed_login_attempts = 0
        admin_user.locked_until = None
        admin_user.save(update_fields=['failed_login_attempts', 'locked_until'])
        
        return Response({"message": "Account unlocked successfully."})


class AdminUserAuditLogsView(generics.ListAPIView):
    serializer_class = serializers.ModelSerializer
    permission_classes = [has_admin_permission('audit_logs.view')]
    
    def get_queryset(self):
        admin_user_id = self.kwargs['pk']
        return AdminAuditLog.objects.filter(admin_user_id=admin_user_id)
    
    class Meta:
        model = AdminAuditLog
        fields = '__all__'


class AdminStaffUserListView(generics.ListAPIView):
    """
    List all staff users (admin users who are not superusers).
    Excludes superusers from the list.
    """
    serializer_class = AdminUserSerializer
    permission_classes = [has_admin_permission('admin_users.view')]
    
    def get_queryset(self):
        users = AdminUser.objects.select_related('user').prefetch_related('groups').filter(
            user__is_superuser=False
        )
        if self.request.query_params.get("include_inactive") == "true":
            return users
        return users.filter(user__is_active=True, is_active=True)


class AdminStaffUserDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    Manage individual staff user:
    - Change username
    - Reset password
    - Delete (only non-superusers)
    - Cannot change superuser's password or permissions
    """
    queryset = AdminUser.objects.select_related('user').prefetch_related('groups')
    serializer_class = AdminUserSerializer
    permission_classes = [has_admin_permission('admin_users.view', 'admin_users.edit', 'admin_users.delete')]
    
    def get_permissions(self):
        if self.request.method in ['PUT', 'PATCH']:
            return _admin_user_update_permissions(self.request)
        elif self.request.method == 'DELETE':
            return [has_admin_permission('admin_users.delete')()]
        return [has_admin_permission('admin_users.view')()]
    
    def get_object(self):
        obj = super().get_object()
        # Prevent modification of superusers
        if obj.user.is_superuser:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Cannot modify superuser accounts.")
        return obj
    
    def update(self, request, *args, **kwargs):
        # Prevent changing superuser's password or permissions
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        
        # Check if trying to change password or permissions for superuser
        if instance.user.is_superuser:
            if 'password' in request.data or 'group_ids' in request.data or 'is_active' in request.data:
                return Response(
                    {"error": "Cannot change superuser's password, permissions, or active status."},
                    status=status.HTTP_403_FORBIDDEN
                )
        
        return super().update(request, *args, partial=partial, **kwargs)
    
    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        # Prevent deletion of superusers
        if instance.user.is_superuser:
            return Response(
                {"error": "Cannot delete superuser accounts."},
                status=status.HTTP_403_FORBIDDEN
            )
        _deactivate_account(instance.user)
        instance.is_active = False
        instance.save(update_fields=["is_active"])
        log_admin_action(
            request,
            "admin_user_deactivated",
            "admin_user",
            instance.pk,
            resource_repr=f"{instance.user.username} ({instance.user.email})",
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminStaffUserRestoreView(APIView):
    permission_classes = [has_admin_permission("admin_users.delete")]

    def post(self, request, pk):
        admin_user = AdminUser.objects.filter(
            pk=pk,
            user__is_superuser=False,
        ).filter(Q(user__is_active=False) | Q(is_active=False)).first()
        if not admin_user:
            return Response({"error": "Inactive staff user not found."}, status=status.HTTP_404_NOT_FOUND)
        admin_user.user.is_active = True
        admin_user.user.save(update_fields=["is_active"])
        admin_user.is_active = True
        admin_user.save(update_fields=["is_active"])
        log_admin_action(
            request,
            "admin_user_reactivated",
            "admin_user",
            admin_user.pk,
            resource_repr=f"{admin_user.user.username} ({admin_user.user.email})",
        )
        return Response({"message": "Staff account reactivated."})


class AdminStaffUserResetPasswordView(APIView):
    """
    Reset password for a staff user (non-superuser only).
    Returns a temporary password.
    """
    permission_classes = [has_admin_permission('admin_users.reset_password')]
    
    def post(self, request, pk):
        try:
            admin_user = AdminUser.objects.get(pk=pk, user__is_active=True)
        except AdminUser.DoesNotExist:
            return Response({"error": "Staff user not found."}, status=status.HTTP_404_NOT_FOUND)
        
        # Prevent resetting superuser password
        if admin_user.user.is_superuser:
            return Response(
                {"error": "Cannot reset superuser's password."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Generate temp password
        temp_password = generate_temp_password()
        
        admin_user.user.set_password(temp_password)
        admin_user.user.must_change_password = True
        admin_user.user.save(update_fields=['password', 'must_change_password'])
        admin_user.password_changed_at = timezone.now()
        admin_user.save(update_fields=['password_changed_at'])
        
        # Log the action
        log_admin_action(request, 'password_reset', 'admin_user', admin_user.pk,
                         resource_repr=f'{admin_user.user.username} ({admin_user.user.email})',
                         metadata={'actor_type': 'admin', 'temp_password_generated': True})
        
        return Response({
            "message": "Password reset successfully.",
            "temp_password": temp_password,
            "user": {
                "id": admin_user.user.id,
                "username": admin_user.user.username,
                "email": admin_user.user.email,
                "first_name": admin_user.user.first_name,
                "last_name": admin_user.user.last_name,
            }
        })


def generate_temp_password(length=12):
    """Generate a secure temporary password."""
    alphabet = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!@#$%^&*'
    return ''.join(secrets.choice(alphabet) for _ in range(length))


class AdminCreateStaffUserView(APIView):
    """
    Create a new staff (admin) user with a temporary password.
    Assigns the 'Viewers' group by default.
    """
    permission_classes = [has_admin_permission('admin_users.create')]
    
    def post(self, request):
        data = request.data
        
        # Required fields
        required = ['first_name', 'last_name']
        missing = [f for f in required if not data.get(f)]
        if missing:
            return Response(
                {"error": f"Missing required fields: {', '.join(missing)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        
        first_name = data.get('first_name').strip()
        last_name = data.get('last_name').strip()
        
        # Generate unique username: firstname_lastname, firstname1_lastname, firstname2_lastname, ...
        base_username = f"{first_name.lower()}_{last_name.lower()}"
        username = base_username
        counter = 1
        while CustomUser.objects.filter(username__iexact=username).exists():
            username = f"{base_username}{counter}"
            counter += 1
        
        # Generate temp password
        temp_password = generate_temp_password()
        
        # Create the CustomUser (email optional)
        user = CustomUser(
            email=data.get('email', '').strip().lower() or None,
            username=username,
            staff_username=username,  # Store firstname_lastname format for login
            first_name=first_name,
            last_name=last_name,
            is_admin_user=True,
            is_verified=True,  # staff users are verified by default
            must_change_password=True,
        )
        user.set_password(temp_password)
        user.save()
        
        # Update username to BSS format
        user.username = f"BSS{user.pk:04d}"
        user.save(update_fields=['username'])
        
        # Create AdminUser profile
        admin_user = AdminUser.objects.create(
            user=user,
            employee_id=f"STF{user.pk:04d}",
            department=data.get('department', 'General'),
            created_by=request.user,
        )
        
        # Assign 'Viewers' group by default
        viewers_group, _ = AdminGroup.objects.get_or_create(
            name="Viewers",
            defaults={
                "description": "Read-only access to admin features",
                "permissions": [
                    "users.view",
                    "photos.view",
                    "verifications.view",
                    "renewals.view",
                    "reports.view",
                    "analytics.view",
                ],
                "is_system_group": True,
            },
        )
        admin_user.groups.add(viewers_group)
        
        # Log the action
        log_admin_action(request, 'create', 'admin_user', admin_user.pk,
                         resource_repr=f'{user.username} ({user.email})',
                         metadata={'actor_type': 'admin', 'temp_password_generated': True})
        
        return Response({
            "message": "Staff user created successfully.",
            "user": {
                "id": user.id,
                "username": user.username,
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "employee_id": admin_user.employee_id,
                "department": admin_user.department,
                "groups": [g.name for g in admin_user.groups.all()],
            },
            "temp_password": temp_password,
        }, status=status.HTTP_201_CREATED)


class AdminResetUserPasswordView(APIView):
    """
    Reset password for any user (admin or regular) and return a temp password.
    Sets must_change_password=True so user must change on next login.
    """
    permission_classes = [has_admin_permission('admin_users.reset_password')]
    
    def post(self, request, pk):
        try:
            user = CustomUser.objects.get(pk=pk, is_active=True)
        except CustomUser.DoesNotExist:
            return Response({"error": "User not found."}, status=status.HTTP_404_NOT_FOUND)
        
        # Generate temp password
        temp_password = generate_temp_password()
        
        user.set_password(temp_password)
        user.must_change_password = True
        user.save(update_fields=['password', 'must_change_password'])
        
        # If this is an admin user, update their AdminUser profile too
        try:
            admin_profile = user.admin_profile_rel
            admin_profile.password_changed_at = timezone.now()
            admin_profile.save(update_fields=['password_changed_at'])
        except AttributeError:
            pass
        
        # Log the action
        log_admin_action(request, 'password_reset', 'user', user.pk,
                         resource_repr=f'{user.username} ({user.email})',
                         metadata={'actor_type': 'admin', 'temp_password_generated': True})
        
        return Response({
            "message": "Password reset successfully.",
            "temp_password": temp_password,
            "user": {
                "id": user.id,
                "username": user.username,
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
            }
        })


class UserChangePasswordView(APIView):
    """
    User-facing password change endpoint (for forced password change on first login).
    """
    permission_classes = [permissions.IsAuthenticated]
    throttle_scope = "password_change"
    
    def post(self, request):
        old_password = request.data.get('old_password')
        new_password = request.data.get('new_password')
        
        if not old_password or not new_password:
            return Response(
                {"error": "Old and new passwords are required."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if not request.user.check_password(old_password):
            return Response(
                {"error": "Current password is incorrect."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        request.user.set_password(new_password)
        request.user.must_change_password = False
        request.user.save(update_fields=['password', 'must_change_password'])
        
        # If admin user, update their profile too
        try:
            admin_profile = request.user.admin_profile_rel
            admin_profile.password_changed_at = timezone.now()
            admin_profile.save(update_fields=['password_changed_at'])
        except AttributeError:
            pass
        
        log_admin_action(request, 'password_reset', 'auth', request.user.pk,
                         resource_repr=f'{request.user.username} ({request.user.email})',
                         metadata={'actor_type': 'participant' if not request.user.is_admin_user else 'admin'})
        
        return Response({"message": "Password changed successfully."})


def _admin_auth_user_details(user):
    admin_profile = getattr(user, "admin_profile_rel", None)
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "employee_id": admin_profile.employee_id if admin_profile else "Superuser",
        "department": admin_profile.department if admin_profile else "Administration",
        "groups": (
            [group.name for group in admin_profile.groups.all()]
            if admin_profile
            else ["Superusers"]
        ),
        "permissions": admin_profile.get_all_permissions() if admin_profile else ["*"],
        "must_change_password": user.must_change_password,
    }


class AdminAuthLoginView(APIView):
    permission_classes = []
    throttle_scope = "admin_login"
    
    def post(self, request):
        from .permissions import AdminAuthenticationBackend
        backend = AdminAuthenticationBackend()
        email = request.data.get('email')
        password = request.data.get('password')
        
        if not email or not password:
            return Response(
                {"error": "Email and password are required."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        user = backend.authenticate(request, username=email, password=password)
        
        if user:
            token, _ = Token.objects.get_or_create(user=user)
            log_admin_action(request, 'login', 'auth', user.pk,
                             resource_repr=f'{user.username} ({user.email})',
                             metadata={'actor_type': 'admin'})
            return Response({
                "token": token.key,
                "user": _admin_auth_user_details(user),
            })
        
        return Response(
            {"error": "Invalid credentials or account locked."},
            status=status.HTTP_401_UNAUTHORIZED
        )


class AdminAuthMeView(APIView):
    permission_classes = [IsAdminUserPerm]
    
    def get(self, request):
        return Response({"user": _admin_auth_user_details(request.user)})


class AdminAuthChangePasswordView(APIView):
    permission_classes = [IsAdminUserPerm]
    
    def post(self, request):
        old_password = request.data.get('old_password')
        new_password = request.data.get('new_password')
        
        if not old_password or not new_password:
            return Response(
                {"error": "Old and new passwords are required."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if not request.user.check_password(old_password):
            return Response(
                {"error": "Current password is incorrect."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        request.user.set_password(new_password)
        request.user.save()
        
        admin_profile = getattr(request.user, "admin_profile_rel", None)
        if admin_profile:
            admin_profile.password_changed_at = timezone.now()
            admin_profile.save(update_fields=['password_changed_at'])
        log_admin_action(request, 'password_reset', 'auth', request.user.pk,
                         resource_repr=f'{request.user.username} ({request.user.email})')
        return Response({"message": "Password changed successfully."})


class AdminAuthLogoutView(APIView):
    permission_classes = [IsAdminUserPerm]
    
    def post(self, request):
        log_admin_action(request, 'logout', 'auth', request.user.pk,
                         resource_repr=f'{request.user.username} ({request.user.email})')
        # Delete the token to invalidate the session
        if hasattr(request.user, 'auth_token'):
            request.user.auth_token.delete()
        return Response({"message": "Logged out successfully."})


class AdminAuditLogSerializer(serializers.ModelSerializer):
    admin_user_name = serializers.SerializerMethodField()
    actor_label = serializers.SerializerMethodField()
    actor_display_name = serializers.SerializerMethodField()
    target_label = serializers.SerializerMethodField()

    class Meta:
        model = AdminAuditLog
        fields = '__all__'

    def get_admin_user_name(self, obj):
        if obj.admin_user_id and obj.admin_user and obj.admin_user.user:
            u = obj.admin_user.user
            return u.username or u.email
        return obj.metadata.get('actor_username') or 'System'

    def get_actor_label(self, obj):
        if obj.admin_user_id and obj.admin_user and obj.admin_user.user:
            return 'Admin'
        return {
            'admin': 'Admin',
            'participant': 'Participant',
        }.get(obj.metadata.get('actor_type'), 'System')

    def get_actor_display_name(self, obj):
        username = obj.metadata.get("actor_username")
        name = obj.metadata.get("actor_name")
        if not name and username:
            actor = CustomUser.objects.filter(username=username).only(
                "first_name", "last_name", "username"
            ).first()
            if actor:
                name = actor.get_full_name()
        if obj.admin_user_id and obj.admin_user and obj.admin_user.user:
            actor = obj.admin_user.user
            username = actor.username
            name = actor.get_full_name() or name
        if name and username and name != username:
            return f"{name} ({username})"
        return name or username or ""

    def get_target_label(self, obj):
        target_name = obj.metadata.get("target_name")
        target_username = obj.metadata.get("target_username")
        if not target_name or not target_username:
            target_id = obj.metadata.get("target_user_id") or obj.resource_id
            if obj.resource_type in {
                "profile", "contact", "shortlist", "photo", "id_proof",
                "interest", "verification", "renewal",
            } and str(target_id).isdigit():
                target = CustomUser.objects.filter(pk=target_id).only(
                    "first_name", "last_name", "username"
                ).first()
                if target:
                    target_name = target_name or target.get_full_name()
                    target_username = target_username or target.username
        if target_name and target_username and target_name != target_username:
            return f"{target_name} ({target_username})"
        if target_name:
            return target_name
        if target_username:
            return target_username
        return ""


class AdminAuditLogListView(generics.ListAPIView):
    queryset = AdminAuditLog.objects.select_related('admin_user__user')
    serializer_class = AdminAuditLogSerializer
    permission_classes = [has_admin_permission('audit_logs.view')]
    throttle_scope = "admin_heavy_read"
    
    def get_queryset(self):
        queryset = super().get_queryset()
        scope = self.request.query_params.get("scope", "milestones")
        event_type = self.request.query_params.get("event_type")
        milestone_events = [
            "profile_registered",
            "profile_view",
            "contact_view",
            "profile_edited",
            "profile_approved",
            "profile_rejected",
            "profile_visibility_changed",
            "profile_renewed",
            "profile_shortlisted",
            "profile_unshortlisted",
            "profile_edited_by_admin",
            "profile_deleted",
            "profile_photo_uploaded",
            "profile_photo_deleted",
            "profile_picture_changed",
            "profile_photo_approved",
            "profile_photo_rejected",
            "profile_photo_moved_to_id_proof",
            "id_proof_uploaded",
            "id_proof_submitted",
            "id_proof_deleted",
            "interest_sent",
            "interest_accepted",
            "interest_ignored",
            "interest_withdrawn",
        ]
        if scope != "all":
            queryset = queryset.filter(
                Q(metadata__event_type__in=milestone_events)
                | Q(resource_type="shortlist", metadata__event_type__isnull=True)
            )
        if event_type and scope != "all":
            if event_type == "legacy_shortlist":
                queryset = queryset.filter(
                    resource_type="shortlist",
                    metadata__event_type__isnull=True,
                )
            else:
                queryset = queryset.filter(metadata__event_type=event_type)
        action = self.request.query_params.get('action')
        resource_type = self.request.query_params.get('resource_type')
        admin_user = self.request.query_params.get('admin_user')
        start_date = self.request.query_params.get('start_date')
        end_date = self.request.query_params.get('end_date')
        participant = self.request.query_params.get('participant')
        
        if action:
            queryset = queryset.filter(action=action)
        if resource_type:
            queryset = queryset.filter(resource_type=resource_type)
        if admin_user:
            queryset = queryset.filter(
                Q(admin_user__user__username__icontains=admin_user) |
                Q(admin_user__user__email__icontains=admin_user) |
                Q(metadata__actor_username__icontains=admin_user) |
                Q(metadata__actor_email__icontains=admin_user)
            )
        if start_date:
            queryset = queryset.filter(timestamp__date__gte=start_date)
        if end_date:
            queryset = queryset.filter(timestamp__date__lte=end_date)
        if participant:
            queryset = queryset.filter(
                Q(resource_repr__icontains=participant) |
                Q(metadata__participant__icontains=participant) |
                Q(metadata__actor_email__icontains=participant) |
                Q(metadata__actor_username__icontains=participant)
            )

        return queryset.order_by('-timestamp')


class AdminAnalyticsView(APIView):
    permission_classes = [IsAdminUserPerm]
    throttle_scope = "admin_heavy_read"

    def get(self, request):
        now = timezone.now()
        profiles = CustomUser.objects.filter(
            is_active=True,
            is_admin_user=False,
            is_staff=False,
            is_superuser=False,
        )
        verified_profiles = profiles.filter(is_verified=True)
        visible_profiles = verified_profiles.filter(
            is_hidden=False,
            renewal_pending=False,
            visibility_expires_at__gte=now,
        )

        current_month = timezone.localdate().replace(day=1)
        month_starts = []
        year, month = current_month.year, current_month.month
        for _ in range(12):
            month_starts.append(date(year, month, 1))
            month -= 1
            if month == 0:
                year -= 1
                month = 12
        month_starts.reverse()
        growth_start = timezone.make_aware(
            datetime.combine(month_starts[0], datetime.min.time())
        )
        growth_counts = {
            row["month"].strftime("%Y-%m"): row["count"]
            for row in profiles.filter(date_joined__gte=growth_start)
            .annotate(month=TruncMonth("date_joined"))
            .values("month")
            .annotate(count=Count("pk"))
        }
        user_growth = [
            {
                "month": month_start.strftime("%b %Y"),
                "count": growth_counts.get(month_start.strftime("%Y-%m"), 0),
            }
            for month_start in month_starts
        ]

        community_counts = list(
            visible_profiles.exclude(cast__isnull=True)
            .exclude(cast__exact="")
            .values("cast")
            .annotate(count=Count("pk"))
            .order_by("-count", "cast")
        )
        community_total = sum(item["count"] for item in community_counts)
        community_distribution = [
            {
                "community": item["cast"],
                "count": item["count"],
                "percentage": round(item["count"] * 100 / community_total)
                if community_total
                else 0,
            }
            for item in community_counts
        ]

        pending_photos = UserPhoto.objects.filter(
            moderation_status="pending",
            user__is_active=True,
            user__is_verified=True,
            user__is_admin_user=False,
            user__is_staff=False,
            user__is_superuser=False,
        ).count()
        renewals_due = verified_profiles.filter(
            Q(visibility_expires_at__lte=now + timedelta(days=7))
            | Q(renewal_pending=True)
        ).count()
        active_shortlists = Shortlist.objects.filter(
            user__is_active=True,
            user__is_admin_user=False,
            user__is_staff=False,
            user__is_superuser=False,
            shortlisted_user__is_admin_user=False,
            shortlisted_user__is_active=True,
            shortlisted_user__is_staff=False,
            shortlisted_user__is_superuser=False,
        ).count()

        return Response({
            "total_profiles": profiles.count(),
            "verified_profiles": verified_profiles.count(),
            "visible_profiles": visible_profiles.count(),
            "new_this_week": profiles.filter(
                date_joined__gte=now - timedelta(days=7)
            ).count(),
            "pending_verifications": profiles.filter(is_verified=False).count(),
            "pending_photos": pending_photos,
            "renewals_due": renewals_due,
            "active_shortlists": active_shortlists,
            "unique_profile_visitors": ProfileViewLog.objects.filter(
                visitor__is_active=True,
                visitor__is_admin_user=False,
                visitor__is_staff=False,
                visitor__is_superuser=False,
            ).count(),
            "user_growth": user_growth,
            "community_distribution": community_distribution,
        })


class AdminPhotosPendingView(APIView):
    """
    Admin endpoint to get photos pending moderation.
    """
    permission_classes = [IsAdminUserPerm]

    def get(self, request):
        photo_status = request.query_params.get("status", "pending")
        allowed_statuses = {choice[0] for choice in UserPhoto.MODERATION_STATUS_CHOICES}
        if photo_status not in allowed_statuses:
            return Response(
                {"error": "Invalid status filter."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        photos = UserPhoto.objects.select_related("user").filter(
            moderation_status=photo_status,
            user__is_active=True,
            user__is_verified=True,
        )
        from .serializers import UserPhotoSerializer
        serializer = UserPhotoSerializer(photos, many=True)
        return Response(serializer.data)


class AdminPhotoModerateView(APIView):
    """
    Admin endpoint to moderate (approve/reject) a photo.
    """
    permission_classes = [has_admin_permission('photos.approve')]

    def post(self, request, pk):
        from .models import UserPhoto
        try:
            photo = UserPhoto.objects.select_related("user").get(pk=pk, user__is_active=True)
        except UserPhoto.DoesNotExist:
            return Response({"error": "Photo not found."}, status=status.HTTP_404_NOT_FOUND)

        if not photo.user.is_verified:
            return Response(
                {"error": "Unverified profile photos must be reviewed with the profile."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        
        action = request.data.get('action')
        if action == 'approve':
            photo.moderation_status = 'approved'
            photo.save(update_fields=['moderation_status'])
            _audit_profile_event(
                request,
                photo.user,
                "profile_photo_approved",
                "update",
                "photo",
                photo.pk,
                resource_repr=f"Profile photo {photo.pk} approved",
                changes={"moderation_status": "approved"},
            )
            return Response({"message": "Photo approved successfully."})
        elif action == 'reject':
            photo.moderation_status = 'rejected'
            photo.save(update_fields=['moderation_status'])
            _audit_profile_event(
                request,
                photo.user,
                "profile_photo_rejected",
                "update",
                "photo",
                photo.pk,
                resource_repr=f"Profile photo {photo.pk} rejected",
                changes={"moderation_status": "rejected"},
            )
            return Response({"message": "Photo rejected successfully."})
        else:
            return Response({"error": "Invalid action. Use 'approve' or 'reject'."}, status=status.HTTP_400_BAD_REQUEST)


class AdminReportsView(APIView):
    """
    Admin endpoint to get reports.
    """
    permission_classes = [IsAdminUserPerm]

    def get(self, request):
        from .models import Report
        reports = Report.objects.all()[:20]
        from .serializers import ReportSerializer
        serializer = ReportSerializer(reports, many=True)
        return Response(serializer.data)


class AdminReportResolveView(APIView):
    """
    Admin endpoint to resolve/dismiss a report.
    """
    permission_classes = [has_admin_permission('reports.resolve')]

    def post(self, request, pk):
        from .models import Report
        try:
            report = Report.objects.get(pk=pk)
        except Report.DoesNotExist:
            return Response({"error": "Report not found."}, status=status.HTTP_404_NOT_FOUND)
        
        action = request.data.get('action')
        if action == 'resolve':
            report.status = 'resolved'
            report.resolved_by = request.user.admin_profile_rel
            report.resolved_at = timezone.now()
            report.save(update_fields=['status', 'resolved_by', 'resolved_at'])
            log_admin_action(request, 'update', 'report', report.pk,
                             resource_repr=f'report {report.pk}',
                             changes={'status': 'resolved'})
            return Response({"message": "Report resolved successfully."})
        elif action == 'dismiss':
            report.status = 'dismissed'
            report.resolved_by = request.user.admin_profile_rel
            report.resolved_at = timezone.now()
            report.save(update_fields=['status', 'resolved_by', 'resolved_at'])
            log_admin_action(request, 'update', 'report', report.pk,
                             resource_repr=f'report {report.pk}',
                             changes={'status': 'dismissed'})
            return Response({"message": "Report dismissed successfully."})
        else:
            return Response({"error": "Invalid action. Use 'resolve' or 'dismiss'."}, status=status.HTTP_400_BAD_REQUEST)


class AdminSettingsView(APIView):
    """
    Admin endpoint to get settings.
    """
    permission_classes = [IsAdminUserPerm]

    def get(self, request):
        from .models import SystemSetting
        settings = SystemSetting.objects.all()
        from .serializers import SystemSettingSerializer
        serializer = SystemSettingSerializer(settings, many=True)
        return Response(serializer.data)

    def post(self, request):
        from .models import SystemSetting
        from .serializers import SystemSettingSerializer
        data = request.data
        if isinstance(data, dict) and 'key' in data:
            items = [data]
        elif isinstance(data, list):
            items = data
        else:
            items = [{'key': k, 'value': v} for k, v in data.items()]
        saved = []
        for item in items:
            key = item.get('key')
            if not key:
                continue
            obj, _ = SystemSetting.objects.update_or_create(
                key=key,
                defaults={'value': item.get('value', ''),
                          'description': item.get('description', '')},
            )
            saved.append(obj)
        serializer = SystemSettingSerializer(saved, many=True)
        return Response(serializer.data)


class CommunityListView(APIView):
    """
    Get list of communities/castes for the homepage
    """
    permission_classes = [permissions.AllowAny]
    
    def get(self, request):
        # Get distinct castes from verified users
        communities = CustomUser.objects.filter(
            is_active=True,
            is_verified=True,
            is_hidden=False,
            is_superuser=False,
            is_admin_user=False,
            is_staff=False,
            renewal_pending=False,
            visibility_expires_at__gte=timezone.now(),
        ).exclude(
            cast__isnull=True
        ).exclude(
            cast__iexact='any'
        ).exclude(
            cast__exact=''
        ).values_list('cast', flat=True).distinct().order_by('cast')
        
        # Format as list of objects with name and count
        community_data = []
        for community in communities:
            count = CustomUser.objects.filter(
                cast=community,
                is_active=True,
                is_verified=True,
                is_hidden=False,
                is_superuser=False,
                is_admin_user=False,
                is_staff=False,
                renewal_pending=False,
                visibility_expires_at__gte=timezone.now(),
            ).count()
            community_data.append({
                'name': community,
                'count': count
            })
        
        return Response(community_data)


class StatsView(APIView):
    """
    Get platform statistics for the homepage
    """
    permission_classes = [permissions.AllowAny]
    
    def get(self, request):
        visible_profiles = CustomUser.objects.filter(
            is_active=True,
            is_verified=True,
            is_hidden=False,
            is_superuser=False,
            is_admin_user=False,
            is_staff=False,
            renewal_pending=False,
            visibility_expires_at__gte=timezone.now(),
        )
        total_profiles = visible_profiles.count()
        male_profiles = visible_profiles.filter(gender="male").count()
        female_profiles = visible_profiles.filter(gender="female").count()

        return Response({
            'total_profiles': total_profiles,
            'male_profiles': male_profiles,
            'female_profiles': female_profiles,
            'years_of_service': 51
        })


class SuccessStoryListView(APIView):
    """
    Get success stories/testimonials for the homepage
    """
    permission_classes = [permissions.AllowAny]
    
    def get(self, request):
        # For now, return empty array - in a real app this would be a separate model
        # You can add a SuccessStory model later
        return Response([])


class SearchFiltersView(APIView):
    throttle_scope = "profile_search"

    """
    Get dynamic filter options for the Search page
    Returns distinct values from verified profiles for education, city, community, etc.
    """
    permission_classes = [permissions.IsAuthenticated, HasCurrentMemberVisibility]
    
    def get(self, request):
        # Base queryset: verified, non-hidden, non-superuser, non-admin users
        base_qs = CustomUser.objects.filter(
            is_active=True,
            is_verified=True,
            is_hidden=False,
            is_superuser=False,
            is_admin_user=False,
            is_staff=False,
            renewal_pending=False,
            visibility_expires_at__gte=timezone.now(),
        )
        
        # Get distinct values for each filter
        educations = base_qs.exclude(education__isnull=True).exclude(education__exact='').values_list('education', flat=True).distinct().order_by('education')
        cities = base_qs.exclude(location__isnull=True).exclude(location__exact='').values_list('location', flat=True).distinct().order_by('location')
        communities = base_qs.exclude(cast__isnull=True).exclude(cast__exact='').exclude(cast__iexact='any').values_list('cast', flat=True).distinct().order_by('cast')
        professions = base_qs.exclude(profession__isnull=True).exclude(profession__exact='').values_list('profession', flat=True).distinct().order_by('profession')
        diets = base_qs.exclude(diet__isnull=True).exclude(diet__exact='').values_list('diet', flat=True).distinct().order_by('diet')
        drinks = base_qs.exclude(drink__isnull=True).exclude(drink__exact='').values_list('drink', flat=True).distinct().order_by('drink')
        astrologies = base_qs.exclude(astrology__isnull=True).exclude(astrology__exact='').values_list('astrology', flat=True).distinct().order_by('astrology')
        
        # Get age range
        from django.db.models import Min, Max
        age_stats = base_qs.exclude(date_of_birth__isnull=True).aggregate(
            min_age=Min('date_of_birth'),
            max_age=Max('date_of_birth')
        )
        
        return Response({
            'educations': list(educations),
            'cities': list(cities),
            'communities': list(communities),
            'professions': list(professions),
            'diets': list(diets),
            'drinks': list(drinks),
            'astrologies': list(astrologies),
        })

class EventListCreateAPIView(generics.ListCreateAPIView):
    queryset = Event.objects.filter(is_active=True).order_by('-event_date', '-created_at')
    serializer_class = EventSerializer

    def get_permissions(self):
        if self.request.method == 'POST':
            return [IsAdminUserPerm()]
        return [permissions.AllowAny()]

class EventRetrieveUpdateDestroyAPIView(generics.RetrieveUpdateDestroyAPIView):
    queryset = Event.objects.filter(is_active=True).order_by('-event_date', '-created_at')
    serializer_class = EventSerializer
    permission_classes = [IsAdminUserPerm]

    def perform_destroy(self, instance):
        instance.is_active = False
        instance.save(update_fields=['is_active'])

class SuccessStoryListCreateAPIView(generics.ListCreateAPIView):
    queryset = SuccessStory.objects.filter(is_active=True).order_by('-date', '-created_at')
    serializer_class = SuccessStorySerializer

    def get_permissions(self):
        if self.request.method == 'POST':
            return [IsAdminUserPerm()]
        return [permissions.AllowAny()]

class SuccessStoryRetrieveUpdateDestroyAPIView(generics.RetrieveUpdateDestroyAPIView):
    queryset = SuccessStory.objects.filter(is_active=True).order_by('-date', '-created_at')
    serializer_class = SuccessStorySerializer
    permission_classes = [IsAdminUserPerm]

    def perform_destroy(self, instance):
        instance.is_active = False
        instance.save(update_fields=['is_active'])

