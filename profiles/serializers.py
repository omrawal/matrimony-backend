from rest_framework import serializers
from rest_framework.validators import UniqueValidator
from django.urls import reverse
from .models import CustomUser, IDProof, Interest, ProfileViewLog, UserPhoto, Report, SystemSetting, Event, SuccessStory
from .permissions import user_has_admin_permission
from datetime import datetime


def admin_id_proof_links(proofs):
    return [
        {
            "id": proof.pk,
            "url": reverse("admin-id-proof-image", kwargs={"proof_id": proof.pk}),
        }
        for proof in proofs
    ]


class IndianDateField(serializers.DateField):
    """
    Custom DateField that accepts DD/MM/YYYY format (Indian format)
    """
    def to_internal_value(self, value):
        if value == "" and self.allow_null:
            return None
        if isinstance(value, str):
            # Try DD/MM/YYYY format first
            try:
                return datetime.strptime(value, '%d/%m/%Y').date()
            except ValueError:
                pass
            # Fallback to ISO format (YYYY-MM-DD)
            try:
                return datetime.strptime(value, '%Y-%m-%d').date()
            except ValueError:
                pass
        return super().to_internal_value(value)


class UserSerializer(serializers.ModelSerializer):
    # Enforce clear validation constraints for incoming registration bodies
    first_name = serializers.CharField(required=True, max_length=150)
    last_name = serializers.CharField(required=True, max_length=150)
    phone_number = serializers.CharField(
        required=True,
        max_length=10,
        min_length=10,
        validators=[
            UniqueValidator(
                queryset=CustomUser.objects.all(),
                message="An account with this phone number is already registered.",
            )
        ],
    )
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    
    def validate_phone_number(self, value):
        """Validate phone number is exactly 10 digits"""
        if not value.isdigit():
            raise serializers.ValidationError("Phone number must contain only digits.")
        if len(value) != 10:
            raise serializers.ValidationError("Phone number must be exactly 10 digits.")
        return value

    def to_internal_value(self, data):
        normalized_data = data.copy()
        for field_name, field in self.fields.items():
            if (
                normalized_data.get(field_name) == ""
                and field.allow_null
                and not isinstance(field, serializers.CharField)
            ):
                normalized_data[field_name] = None
        return super().to_internal_value(normalized_data)

    def validate(self, attrs):
        if self.instance is None and not attrs.get("date_of_birth"):
            raise serializers.ValidationError(
                {"date_of_birth": "Date of birth is required."}
            )
        # If creating a new user, terms_accepted_at must be provided (set by frontend checkbox)
        if self.instance is None:
            terms_at = attrs.get("terms_accepted_at")
            if not terms_at:
                raise serializers.ValidationError(
                    {"terms_accepted_at": "Terms acceptance timestamp is required during registration."}
                )
        return attrs
    gender = serializers.ChoiceField(choices=CustomUser.GENDER_CHOICES, required=True)
    age = serializers.ReadOnlyField()
    date_of_birth = IndianDateField(required=False, allow_null=True)

    # Custom read-only field computed at runtime
    full_name = serializers.SerializerMethodField()
    album = serializers.SerializerMethodField()
    pending_photos = serializers.SerializerMethodField()
    photo_summary = serializers.SerializerMethodField()

    # photos_data = serializers.ListField(
    #     child=serializers.DictField(), write_only=True, required=False
    # )
    profile_picture = serializers.SerializerMethodField()
    verification_status = serializers.SerializerMethodField()
    id_proofs = serializers.SerializerMethodField()
    is_shortlisted = serializers.SerializerMethodField()

    class Meta:
        model = CustomUser
        fields = [
            "id",
            "username",
            "first_name",
            "last_name",
            "full_name",
            "phone_number",
            "email",
            "date_of_birth",
            "age",
            "height",
            "weight",
            "complexion",
            "education",
            "profession",
            "cast",
            "location",
            "gender",
            "preferences",
            "bio",
            "pref_age_min",
            "pref_age_max",
            "pref_location",
            "pref_cast",
            "time_of_birth",
            "place_of_birth",
            "astrology",
            "diet",
            "drink",
            "mother_name",
            "father_name",
            "mother_occupation",
            "father_occupation",
            "siblings",
            "family_type",
            "family_values",
            "family_location",
            "mother_tongue",
            "body_type",
            "marital_status",
            "manglik",
            "shani",
            "password",
            "profile_picture",
            "is_verified",
            "verification_status",
            "is_staff",
            "is_admin_user",
            "must_change_password",
            "album",
            "pending_photos",
            "photo_summary",
            "id_proofs",
            "is_hidden",
            "is_active",
            "is_shortlisted",  # Added here
            "mother_contact",
            "father_contact",
            "address",
            "visibility_expires_at",
            "renewal_pending",
        ]
        extra_kwargs = {
            "password": {"write_only": True, "required": False},
            "username": {"read_only": True},
            "is_staff": {"read_only": True},
            "is_admin_user": {"read_only": True},
            "is_verified": {"read_only": True},
            "must_change_password": {"read_only": True},
            "is_active": {"read_only": True},
            "visibility_expires_at": {"read_only": True},
            "renewal_pending": {"read_only": True},
        }

    def validate_email(self, value):
        if not value:
            return None

        user_id = self.instance.id if self.instance else None

        if CustomUser.objects.exclude(id=user_id).filter(email__iexact=value).exists():
            raise serializers.ValidationError(
                "An account with this email address is already registered."
            )

        return value

    def get_full_name(self, obj):
        # Safely constructs full name or defaults to username
        f_name = getattr(obj, "first_name", "") or ""
        l_name = getattr(obj, "last_name", "") or ""
        combined = f"{f_name} {l_name}".strip()
        return combined if combined else obj.username

    def create(self, validated_data):
        password = validated_data.pop("password", None)
        user = CustomUser(**validated_data)
        if password:
            user.set_password(password)
        user.save()
        return user

    def update(self, instance, validated_data):
        password = validated_data.pop("password", None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        if password:
            instance.set_password(password)
        instance.save()
        return instance

    def get_profile_picture(self, obj):
        photos = obj.photos.filter(is_profile_pic=True)
        request = self.context.get("request")
        if not request or not request.user.is_authenticated or (
            request.user.id != obj.id and not request.user.is_admin_user
        ):
            photos = photos.filter(moderation_status="approved")
        photo = photos.first()
        return photo.image_url if photo else None

    def get_verification_status(self, obj):
        if obj.is_verified:
            return "verified"
        # If they are not verified, ID proof status is admin-only
        request = self.context.get("request")
        if request and request.user and request.user.is_authenticated and request.user.is_staff:
            if obj.id_proofs.filter(is_submitted=True).exists():
                return "pending"
            return "unverified"
        # Regular users: if they have submitted ID proofs but not yet
        # verified, show "pending" only when viewing THEIR OWN profile.
        if (
            request
            and request.user
            and request.user.is_authenticated
            and obj.id_proofs.filter(is_submitted=True).exists()
            and obj.id == request.user.id
        ):
            return "pending"
        return "unverified"

    def get_id_proofs(self, obj):
        request = self.context.get("request")
        if request and user_has_admin_permission(
            request.user, "verifications.view"
        ):
            return admin_id_proof_links(obj.id_proofs.all())
        return []

    def get_album(self, obj):
        photos = obj.photos.all()
        request = self.context.get("request")
        if not request or not request.user.is_authenticated or (
            request.user.id != obj.id and not request.user.is_admin_user
        ):
            photos = photos.filter(moderation_status="approved")
        return [photo.image_url for photo in photos]

    def get_pending_photos(self, obj):
        request = self.context.get("request")
        if request and request.user.is_authenticated and (
            request.user.id == obj.id or request.user.is_admin_user
        ):
            return list(
                obj.photos.filter(moderation_status="pending").values_list("image_url", flat=True)
            )
        return []

    def get_photo_summary(self, obj):
        request = self.context.get("request")
        if not request or not request.user.is_authenticated or (
            request.user.id != obj.id and not request.user.is_admin_user
        ):
            return None

        counts = {"approved": 0, "pending": 0, "rejected": 0}
        for photo_status in obj.photos.values_list("moderation_status", flat=True):
            counts[photo_status] = counts.get(photo_status, 0) + 1
        return {
            **counts,
            "total": sum(counts.values()),
        }

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        user = getattr(request, "user", None)
        is_owner = bool(
            user
            and user.is_authenticated
            and user.id == instance.id
        )
        can_view_contacts = is_owner or user_has_admin_permission(
            user, "users.view_contact"
        )
        can_view_private_details = (
            is_owner
            or user_has_admin_permission(user, "users.view")
        )
        if not can_view_contacts:
            for field in ("phone_number", "email", "address", "mother_contact", "father_contact"):
                data.pop(field, None)
        if not can_view_private_details:
            data.pop("photo_summary", None)
        if not user_has_admin_permission(user, "verifications.view"):
            data.pop("id_proofs", None)
        return data

    def get_age(self, obj):
        return obj.age

    def get_is_shortlisted(self, obj):
        # Checks if the user making the request has shortlisted this profile
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            # We don't check for superusers or self
            if request.user.id == obj.id:
                return False
            return obj.shortlisted_by.filter(user=request.user).exists()
        return False


class ProfileViewLogSerializer(serializers.ModelSerializer):
    # This automatically picks up full_name now because it nests the updated UserSerializer!
    visitor_details = UserSerializer(source="visitor", read_only=True)

    class Meta:
        model = ProfileViewLog
        fields = ["id", "visitor_details", "timestamp"]


class UserContactDetailsSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomUser
        fields = [
            "phone_number",
            "email",
            "address",
            "mother_contact",
            "father_contact",
        ]




class EventSerializer(serializers.ModelSerializer):
    photos_count = serializers.SerializerMethodField()

    class Meta:
        model = Event
        fields = [
            "id",
            "event_date",
            "event_title",
            "description",
            "photo_urls",
            "thumbnail_url",
            "photos_count",
            "is_active",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]

    def get_photos_count(self, obj):
        return len(obj.photo_urls or [])

    def validate_photo_urls(self, value):
        if value and len(value) > 5:
            raise serializers.ValidationError("An event can have at most 5 photos.")
        return value


class SuccessStorySerializer(serializers.ModelSerializer):
    photo_type_display = serializers.SerializerMethodField()

    class Meta:
        model = SuccessStory
        fields = [
            "id",
            "date",
            "male_name",
            "male_title",
            "female_name",
            "female_title",
            "photo_url",
            "photo_type",
            "photo_type_display",
            "is_active",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]

    def get_photo_type_display(self, obj):
        choices = dict(obj.PHOTO_TYPE_CHOICES)
        return choices.get(obj.photo_type, obj.photo_type)

class InterestRequestSerializer(serializers.ModelSerializer):
    sender_details = UserSerializer(source="sender", read_only=True)
    recipient_details = UserSerializer(source="recipient", read_only=True)
    status = serializers.CharField(read_only=True)

    class Meta:
        model = Interest
        fields = [
            "id",
            "sender_details",
            "recipient_details",
            "status",
            "created_at",
            "responded_at",
        ]

class UserPhotoSerializer(serializers.ModelSerializer):
    user_full_name = serializers.SerializerMethodField()
    user_email = serializers.EmailField(source="user.email", read_only=True)

    class Meta:
        model = UserPhoto
        fields = [
            "id",
            "user",
            "user_full_name",
            "user_email",
            "image_url",
            "public_id",
            "is_profile_pic",
            "moderation_status",
            "uploaded_at",
        ]
        read_only_fields = ["id", "user", "uploaded_at"]

    def get_user_full_name(self, obj):
        return obj.user.get_full_name() or obj.user.username


class ReportSerializer(serializers.ModelSerializer):
    reporter_name = serializers.SerializerMethodField()
    reported_user_name = serializers.SerializerMethodField()
    
    class Meta:
        model = Report
        fields = [
            "id",
            "reporter",
            "reporter_name",
            "reported_user",
            "reported_user_name",
            "report_type",
            "description",
            "status",
            "admin_notes",
            "created_at",
            "reviewed_at",
            "reviewed_by",
        ]
        read_only_fields = ["id", "reporter", "created_at", "reviewed_at", "reviewed_by"]
    
    def get_reporter_name(self, obj):
        return obj.reporter.get_full_name() or obj.reporter.username
    
    def get_reported_user_name(self, obj):
        return obj.reported_user.get_full_name() or obj.reported_user.username


class SystemSettingSerializer(serializers.ModelSerializer):
    class Meta:
        model = SystemSetting
        fields = [
            "id",
            "key",
            "value",
            "description",
            "updated_at",
            "updated_by",
        ]
        read_only_fields = ["id", "updated_at", "updated_by"]
