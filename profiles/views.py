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
    Admin endpoint to download a PDF summary of users.
    Each user is rendered as a card block containing:
      profile picture, full name, date of birth, contact number,
      location, and BSS ID (username).

    Query params (all optional):
      ids   - comma-separated user ids, e.g. ?ids=1,2,3
              (defaults to all non-superuser users)
      cols  - cards per row (default 3)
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
        from reportlab.lib.pagesizes import A4
        from reportlab.lib import colors
        from reportlab.lib.units import inch
        from reportlab.lib.utils import ImageReader
        from reportlab.platypus import (
            SimpleDocTemplate, Table, TableStyle, Paragraph, Image as RLImage, Spacer,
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

        try:
            cols = max(1, min(5, int(request.query_params.get("cols", 3))))
        except (ValueError, TypeError):
            cols = 3

        page_w, page_h = A4
        margin = 0.5 * inch
        gap = 12
        card_w = (page_w - 2 * margin - (cols - 1) * gap) / cols
        img_w, img_h = int(card_w), int(card_w * 1.25)

        buf = BytesIO()
        doc = SimpleDocTemplate(
            buf, pagesize=A4, title="Matrimony User Summary",
            leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=margin,
        )

        styles = getSampleStyleSheet()
        name_style = ParagraphStyle("card_name", parent=styles["Normal"],
                                    fontSize=11, leading=13, alignment=1,
                                    fontName="Helvetica-Bold")
        cap_style = ParagraphStyle("card_cap", parent=styles["Normal"],
                                   fontSize=8, leading=10, alignment=1)
        bss_style = ParagraphStyle("card_bss", parent=cap_style, textColor=colors.HexColor("#c0392b"))

        elements = []
        elements.append(Paragraph("Matrimony User Summary", styles["Title"]))
        elements.append(Paragraph(
            f"Generated: {timezone.now().strftime('%Y-%m-%d %H:%M')}  |  Total: {len(users)}",
            styles["Normal"],
        ))
        elements.append(Spacer(1, 12))

        def build_card(user):
            pic_url = self._get_profile_pic_url(user)
            img_buf = self._fetch_image(pic_url, img_w, img_h) if pic_url else None
            if img_buf:
                img_element = RLImage(img_buf, width=img_w, height=img_h)
            else:
                img_element = Table([[Paragraph("No Photo", cap_style)]], colWidths=[img_w], rowHeights=[img_h])
                img_element.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f0e9e3")),
                    ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ]))

            dob = user.date_of_birth.strftime("%d %b %Y") if user.date_of_birth else "-"
            contact = user.phone_number or "-"
            location = user.location or "-"
            rows = [
                [Paragraph(f"{user.first_name} {user.last_name}".strip(), name_style)],
                [Paragraph(f"DOB: {dob}", cap_style)],
                [Paragraph(f"Contact: {contact}", cap_style)],
                [Paragraph(f"Location: {location}", cap_style)],
                [Paragraph(f"BSS ID: {user.username}", bss_style)],
            ]
            info = Table(rows, colWidths=[card_w - 8])
            info.setStyle(TableStyle([
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]))
            card = Table([[img_element], [info]], colWidths=[card_w])
            card.setStyle(TableStyle([
                ("BOX", (0, 0), (-1, -1), 1, colors.HexColor("#d1c7bd")),
                ("BACKGROUND", (0, 0), (-1, -1), colors.whitesmoke),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]))
            return card

        for i in range(0, len(users), cols):
            chunk = users[i:i + cols]
            row = [build_card(u) for u in chunk]
            while len(row) < cols:
                row.append("")
            row_table = Table([row], colWidths=[card_w] * cols, hAlign="LEFT")
            row_table.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), gap // 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), gap // 2),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), gap),
            ]))
            elements.append(row_table)

        doc.build(elements)
        buf.seek(0)

        response = HttpResponse(buf.read(), content_type="application/pdf")
        ts = timezone.now().strftime("%Y%m%d_%H%M")
        response["Content-Disposition"] = f"attachment; filename=matrimony_users_summary_{ts}.pdf"
        return response
