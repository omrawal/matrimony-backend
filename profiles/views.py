from datetime import date, timedelta
import os
import time
from rest_framework.views import APIView
import cloudinary.utils
from rest_framework import generics, permissions, serializers, status
from rest_framework.response import Response
from rest_framework.permissions import IsAdminUser
from rest_framework.authtoken.models import Token
from django.contrib.auth import authenticate, login, logout
from django.utils import timezone
from django.db.models import Q
from django.http import HttpResponse

from .models import ContactViewLog, CustomUser, IDProof, ProfileViewLog, Shortlist, UserPhoto
from .serializers import (
    ProfileViewLogSerializer,
    UserContactDetailsSerializer,
    UserSerializer,
)


class UserList(generics.ListCreateAPIView):
    serializer_class = UserSerializer

    def get_queryset(self):
        queryset = CustomUser.objects.exclude(
            is_verified=True, is_hidden=False, is_superuser=True
        )
        user = self.request.user

        # If the viewing user is logged in and has configured a gender,
        # return only profiles of the opposite gender.
        if user.is_authenticated and user.gender:
            opposite_gender = "female" if user.gender == "male" else "male"
            queryset = queryset.filter(gender=opposite_gender)
        
        if user.pref_age_min and user.pref_age_max:
            today = date.today()
            min_dob = today - timedelta(days=(user.pref_age_max + 1) * 365.25)
            max_dob = today - timedelta(days=user.pref_age_min * 365.25)
            
            # FIX: Include users who match the age range OR existing test users with no DOB
            queryset = queryset.filter(
                Q(date_of_birth__range=[min_dob, max_dob]) | Q(date_of_birth__isnull=True)
            )

        if user.pref_location and user.pref_location.lower() != "any":
            queryset = queryset.filter(location__icontains=user.pref_location)

        if user.pref_cast and user.pref_cast.lower() != "any":
                queryset = queryset.filter(cast__icontains=user.pref_cast)
        return queryset


class UserDetail(generics.RetrieveUpdateDestroyAPIView):
    queryset = CustomUser.objects.exclude(is_superuser=True)
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated]

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()  # The host user
        visitor = request.user  # The viewing user

        if visitor.is_authenticated and visitor != instance:
            # Upsert mechanic: updates timestamp if match exists, otherwise creates it
            ProfileViewLog.objects.update_or_create(
                visitor=visitor, host=instance, defaults={"timestamp": timezone.now()}
            )

        return super().retrieve(request, *args, **kwargs)


# New API endpoint view to read logs belonging to current user
class VisitorHistoryList(generics.ListAPIView):
    serializer_class = ProfileViewLogSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        # Fetch views received by the logged in host
        return ProfileViewLog.objects.filter(host=self.request.user)


class CurrentUserView(generics.RetrieveUpdateAPIView):
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        return self.request.user


class UserLoginView(generics.GenericAPIView):
    def post(self, request, *args, **kwargs):
        username = request.data.get("username")
        password = request.data.get("password")

        user = authenticate(username=username, password=password)

        if user is not None:
            login(request, user)
            token, created = Token.objects.get_or_create(user=user)

            return Response(
                {
                    "token": token.key,
                    "user_id": user.id,
                    "username": user.username,
                    "email": user.email,
                },
                status=status.HTTP_200_OK,
            )

        return Response(
            {"error": "Invalid credentials"}, status=status.HTTP_401_UNAUTHORIZED
        )


class UserLogoutView(generics.GenericAPIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, *args, **kwargs):
        request.user.auth_token.delete()
        logout(request)

        return Response(
            {"status": "Successfully logged out"}, status=status.HTTP_200_OK
        )


class CloudinarySignatureView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        timestamp = int(time.time())
        # Any parameter we sign here MUST be passed exactly the same way from React
        params_to_sign = {"timestamp": timestamp, "folder": "matrimony_profiles"}

        # Generates the secure SHA-1 hash using your hidden API Secret
        signature = cloudinary.utils.api_sign_request(
            params_to_sign, os.getenv("CLOUDINARY_API_SECRET")
        )

        return Response(
            {
                "signature": signature,
                "timestamp": timestamp,
                "folder": "matrimony_profiles",
                "api_key": os.getenv("CLOUDINARY_API_KEY"),
                "cloud_name": os.getenv("CLOUDINARY_CLOUD_NAME"),
            }
        )


class CompleteOnboardingView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        data = request.data

        user.education = data.get('education', user.education)
        user.profession = data.get('profession', user.profession)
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

        # 1. Save Profile Photos
        photo_urls = data.get("photos", [])

        # Check if the user already has a photo marked as their profile picture
        has_profile_pic = user.photos.filter(is_profile_pic=True).exists()

        for index, url in enumerate(photo_urls):
            # If they don't have a profile pic, make the VERY FIRST uploaded photo the profile pic
            is_main = True if (index == 0 and not has_profile_pic) else False

            UserPhoto.objects.create(
                user=user,
                image_url=url,
                is_profile_pic=is_main,
                public_id="pending",  # <-- Read the important note below about this!
            )

        # 2. Save ID Proofs
        id_urls = data.get("id_proofs", [])
        for url in id_urls:
            IDProof.objects.create(user=user, image_url=url)

        return Response({"message": "Documents submitted successfully."})


class AdminPendingUserSerializer(serializers.ModelSerializer):
    id_proofs = serializers.SerializerMethodField()
    profile_photos = serializers.SerializerMethodField()
    full_name = serializers.SerializerMethodField()

    class Meta:
        model = CustomUser
        fields = ["id", "email", "full_name", "gender", "id_proofs", "profile_photos"]

    def get_full_name(self, obj):
        f_name = getattr(obj, "first_name", "") or ""
        l_name = getattr(obj, "last_name", "") or ""
        combined = f"{f_name} {l_name}".strip()
        return combined if combined else obj.username

    def get_id_proofs(self, obj):
        return [proof.image_url for proof in obj.id_proofs.all()]

    def get_profile_photos(self, obj):
        return [photo.image_url for photo in obj.photos.all()]


# View 1: List all pending users
class PendingVerificationListView(generics.ListAPIView):
    permission_classes = [IsAdminUser]  # ONLY superusers/staff can access
    serializer_class = AdminPendingUserSerializer

    def get_queryset(self):
        # Fetch users who are NOT verified, but HAVE uploaded ID proofs
        return CustomUser.objects.filter(
            is_verified=False, id_proofs__isnull=False
        ).distinct()


# View 2: Approve or Reject a user
class AdminVerifyUserView(APIView):
    permission_classes = [permissions.IsAdminUser]

    def post(self, request, user_id):
        try:
            user = CustomUser.objects.get(id=user_id)
            action = request.data.get("action")  # 'approve' or 'reject'

            if action == "approve":
                # 1. Get the list of photo URLs the admin kept ticked
                approved_photos = request.data.get("approved_photos", [])

                # 2. Delete any UserPhoto where the URL is NOT in the approved list
                user.photos.exclude(image_url__in=approved_photos).delete()

                # 3. Safety Check: If they deleted the main profile pic, assign a new one
                remaining_photos = user.photos.all()
                if (
                    remaining_photos.exists()
                    and not remaining_photos.filter(is_profile_pic=True).exists()
                ):
                    first_photo = remaining_photos.first()
                    first_photo.is_profile_pic = True
                    first_photo.save()

                # 4. Verify the user, set 1-year visibility, and delete the ID proofs
                user.is_verified = True
                if not user.visibility_expires_at:
                    user.visibility_expires_at = timezone.now() + timedelta(days=365)
                user.save()
                user.id_proofs.all().delete()

                return Response(
                    {"message": "User approved and photos filtered successfully."}
                )

            elif action == "reject":
                # Delete ID proofs to reset them to unverified status
                user.id_proofs.all().delete()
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
            UserPhoto.objects.create(
                user=user,
                image_url=url,
                is_profile_pic=is_main,
                public_id="managed_upload",
            )
            return Response({"message": "Photo added successfully."})

        elif action == "delete":
            photo = user.photos.filter(image_url=url).first()
            if photo:
                was_main = photo.is_profile_pic
                photo.delete()
                # If they deleted their main profile picture, automatically assign the next available one
                if was_main:
                    next_photo = user.photos.first()
                    if next_photo:
                        next_photo.is_profile_pic = True
                        next_photo.save()
            return Response({"message": "Photo deleted."})

        elif action == "set-profile":
            # Set all photos to False, then set the selected one to True
            user.photos.update(is_profile_pic=False)
            user.photos.filter(image_url=url).update(is_profile_pic=True)
            return Response({"message": "Profile picture updated."})

        return Response(
            {"error": "Invalid action."}, status=status.HTTP_400_BAD_REQUEST
        )


class AdminUserManagementView(APIView):
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        # Fetch all verified users (both hidden and visible)
        users = CustomUser.objects.filter(
            is_verified=True, is_superuser=False
        ).order_by("-date_joined")
        serializer = UserSerializer(users, many=True)
        return Response(serializer.data)

    def patch(self, request, user_id):
        # Allow admin to update any text details or toggle 'is_hidden'
        try:
            user = CustomUser.objects.get(id=user_id)
            serializer = UserSerializer(user, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save()
                return Response(serializer.data)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        except CustomUser.DoesNotExist:
            return Response(
                {"error": "User not found."}, status=status.HTTP_404_NOT_FOUND
            )


class AdminManageUserPhotosView(APIView):
    permission_classes = [permissions.IsAdminUser]

    def post(self, request, user_id, action):
        try:
            user = CustomUser.objects.get(id=user_id)
            url = request.data.get("url")

            if not url:
                return Response(
                    {"error": "URL is required."}, status=status.HTTP_400_BAD_REQUEST
                )

            # --- NEW: ADD PHOTO ACTION ---
            if action == "add":
                is_main = not user.photos.filter(is_profile_pic=True).exists()
                from .models import UserPhoto  # ensure imported

                UserPhoto.objects.create(
                    user=user,
                    image_url=url,
                    is_profile_pic=is_main,
                    public_id="admin_managed_upload",
                )
                return Response({"message": "Photo added by admin successfully."})

            # --- EXISTING ACTIONS ---
            elif action == "delete":
                photo = user.photos.filter(image_url=url).first()
                if photo:
                    was_main = photo.is_profile_pic
                    photo.delete()
                    if was_main:
                        next_photo = user.photos.first()
                        if next_photo:
                            next_photo.is_profile_pic = True
                            next_photo.save()
                return Response({"message": "Photo deleted by admin."})

            elif action == "set-profile":
                user.photos.update(is_profile_pic=False)
                user.photos.filter(image_url=url).update(is_profile_pic=True)
                return Response({"message": "Profile picture updated by admin."})

        except CustomUser.DoesNotExist:
            return Response(
                {"error": "User not found."}, status=status.HTTP_404_NOT_FOUND
            )


class ViewContactDetailsAPI(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, user_id):
        viewer = request.user
        today = timezone.now().date()

        # 1. Check if the user is trying to view themselves
        if viewer.id == user_id:
            user = CustomUser.objects.get(id=user_id)
            return Response(UserContactDetailsSerializer(user).data)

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

        # 5. Return the sensitive data
        try:
            user = CustomUser.objects.get(id=user_id)
            serializer = UserContactDetailsSerializer(user)
            return Response(serializer.data)
        except CustomUser.DoesNotExist:
            return Response(
                {"error": "User not found."}, status=status.HTTP_404_NOT_FOUND
            )


class UserList(generics.ListCreateAPIView):
    serializer_class = UserSerializer

    def get_queryset(self):
        # Base: Only show verified, active, non-expired users
        now = timezone.now()
        queryset = CustomUser.objects.filter(
            is_verified=True, is_hidden=False, is_superuser=False
        ).filter(
            Q(visibility_expires_at__isnull=True) | Q(visibility_expires_at__gte=now)
        )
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


class ToggleShortlistAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, user_id):
        target_user = generics.get_object_or_404(CustomUser, id=user_id)
        if target_user == request.user:
            return Response({"error": "Cannot shortlist yourself."}, status=status.HTTP_400_BAD_REQUEST)

        shortlist, created = Shortlist.objects.get_or_create(user=request.user, shortlisted_user=target_user)
        
        if not created:
            # If it already existed, toggle it off (delete)
            shortlist.delete()
            return Response({"status": "removed"})
            
        return Response({"status": "added"})


class ShortlistedUsersAPIView(generics.ListAPIView):
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        # Find all profiles the current user has shortlisted
        shortlisted_ids = Shortlist.objects.filter(user=self.request.user).values_list('shortlisted_user_id', flat=True)
        return CustomUser.objects.filter(id__in=shortlisted_ids)

class AdminRenewalPendingView(generics.ListAPIView):
    """
    Lists all users whose visibility has expired (or is expiring within 7 days)
    and are flagged as renewal_pending, or have expired visibility.
    Only accessible to admin/staff users.
    """
    permission_classes = [permissions.IsAdminUser]
    serializer_class = UserSerializer

    def get_queryset(self):
        now = timezone.now()
        # Show users who are:
        # 1. Verified but expired (or expiring within 7 days), OR
        # 2. Flagged as renewal_pending
        return CustomUser.objects.filter(
            is_verified=True,
            is_superuser=False,
        ).filter(
            Q(visibility_expires_at__isnull=False, visibility_expires_at__lte=now + timedelta(days=7)) |
            Q(renewal_pending=True)
        ).order_by("visibility_expires_at")


class AdminRenewUserView(APIView):
    """
    Admin endpoint to renew a specific user's visibility.
    POST with {"days": 365} or just {} for default 1 year.
    """
    permission_classes = [permissions.IsAdminUser]

    def post(self, request, user_id):
        try:
            user = CustomUser.objects.get(id=user_id, is_superuser=False)
        except CustomUser.DoesNotExist:
            return Response(
                {"error": "User not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        days = request.data.get("days", 365)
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
    and get a 1-year visibility window (handled in CustomUser.save()).
    """
    permission_classes = [permissions.IsAdminUser]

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
        user = CustomUser(
            first_name=data.get("first_name"),
            last_name=data.get("last_name"),
            email=email or None,
            phone_number=phone,
            gender=data.get("gender"),
            date_of_birth=data.get("date_of_birth") or None,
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
    permission_classes = [permissions.IsAdminUser]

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
        users = CustomUser.objects.filter(is_superuser=False).order_by("pk")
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
