from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from ipaddress import ip_network
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.files.storage import default_storage
from django.utils import timezone
from django.test import TestCase, override_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from redis.exceptions import RedisError
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework.authtoken.models import Token

from matrimony.settings import database_config_from_url, resolve_media_environment
from matrimony.settings import cache_config_for_environment
from .throttling import (
    ApiRequestRateLimitMiddleware,
    ThrottleCacheUnavailable,
    TrustedClientAnonRateThrottle,
)
from .models import (
    AdminAuditLog,
    AdminGroup,
    AdminUser,
    CustomUser,
    IDProof,
    Interest,
    ProfileViewLog,
    Shortlist,
    UserPhoto,
)
from .id_proofs import cloudinary_public_id
from .media_storage import private_id_proof_storage
from .views import AdminAuditLogListView, AdminAuditLogSerializer


class ApiRateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def tearDown(self):
        cache.clear()

    def test_default_anonymous_rate_limit_applies_to_public_api(self):
        responses = [self.client.get("/api/stats/") for _ in range(31)]

        self.assertTrue(all(response.status_code == 200 for response in responses[:30]))
        self.assertEqual(responses[30].status_code, 429)

    def test_login_has_a_stricter_endpoint_rate_limit(self):
        responses = [
            self.client.post(
                "/api/login/",
                {"username": "not-a-user", "password": "wrong"},
                format="json",
            )
            for _ in range(6)
        ]

        self.assertTrue(all(response.status_code == 401 for response in responses[:5]))
        self.assertEqual(responses[5].status_code, 429)

    def test_cloudflare_client_ip_is_trusted_only_from_configured_proxy_networks(self):
        throttle = TrustedClientAnonRateThrottle()
        request = APIClient().get(
            "/api/stats/",
            REMOTE_ADDR="203.0.113.12",
            HTTP_CF_CONNECTING_IP="198.51.100.22",
        )
        request = request.wsgi_request

        with override_settings(TRUSTED_PROXY_NETWORKS=()):
            self.assertEqual(throttle.get_ident(request), "203.0.113.12")

        with override_settings(
            TRUSTED_PROXY_NETWORKS=(ip_network("203.0.113.0/24"),)
        ):
            self.assertEqual(throttle.get_ident(request), "198.51.100.22")

    def test_production_cache_requires_shared_redis(self):
        with self.assertRaises(ImproperlyConfigured):
            cache_config_for_environment("", "prod")

        config = cache_config_for_environment("rediss://cache.example:6379/0", "prod")
        self.assertEqual(
            config["default"]["BACKEND"],
            "django.core.cache.backends.redis.RedisCache",
        )

    def test_api_middleware_limits_requests_before_authentication(self):
        request = APIRequestFactory().get(
            "/api/me/",
            REMOTE_ADDR="192.0.2.45",
            HTTP_AUTHORIZATION="Token invalid",
        )
        middleware = ApiRequestRateLimitMiddleware(
            lambda _request: HttpResponse(status=401)
        )
        with patch.object(ApiRequestRateLimitMiddleware, "requests_per_minute", 1):
            first = middleware(request)
            second = middleware(request)

        self.assertEqual(first.status_code, 401)
        self.assertEqual(second.status_code, 429)
        self.assertEqual(second["Retry-After"], "60")

    def test_api_middleware_fails_closed_when_redis_is_unavailable(self):
        request = APIRequestFactory().get(
            "/api/stats/",
            REMOTE_ADDR="192.0.2.46",
        )
        middleware = ApiRequestRateLimitMiddleware(
            lambda _request: HttpResponse(status=200)
        )
        with (
            patch("profiles.throttling.cache.add", side_effect=RedisError("offline")),
            patch("profiles.throttling.logger.exception"),
        ):
            response = middleware(request)

        self.assertEqual(response.status_code, 503)

    def test_drf_throttles_fail_closed_when_redis_is_unavailable(self):
        view = object()
        request = APIClient().get(
            "/api/stats/",
            REMOTE_ADDR="192.0.2.47",
        ).wsgi_request
        request.user = type("AnonymousUser", (), {"is_authenticated": False})()
        throttle = TrustedClientAnonRateThrottle()
        with (
            patch.object(throttle.cache, "get", side_effect=RedisError("offline")),
            patch("profiles.throttling.logger.exception"),
        ):
            with self.assertRaises(ThrottleCacheUnavailable):
                throttle.allow_request(request, view)


class IDProofPersistenceTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.candidate = CustomUser.objects.create_user(
            username="candidate",
            password="password123",
            first_name="Test",
            last_name="Candidate",
            gender="female",
            date_of_birth=date(1995, 1, 1),
        )

    def test_database_urls_select_different_supported_engines(self):
        sqlite = database_config_from_url("sqlite:///db/dev.sqlite3")
        postgres = database_config_from_url(
            "postgresql://test-user:p%40ss@db.example:5432/matrimony?sslmode=require"
        )
        mysql = database_config_from_url("mysql://test-user:pass@db.example:3306/matrimony")

        self.assertEqual(sqlite["ENGINE"], "django.db.backends.sqlite3")
        self.assertEqual(postgres["ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(postgres["PASSWORD"], "p@ss")
        self.assertEqual(postgres["OPTIONS"], {"sslmode": "require"})
        self.assertEqual(mysql["ENGINE"], "django.db.backends.mysql")

    def test_media_environment_is_independent_from_database_environment(self):
        self.assertEqual(resolve_media_environment("uat", "dev"), "uat")
        self.assertEqual(resolve_media_environment(None, "dev"), "local")
        self.assertEqual(resolve_media_environment(None, "uat"), "uat")

    def test_cloudinary_public_id_parser_handles_transformations_and_versions(self):
        image_url = (
            "https://res.cloudinary.com/demo/image/upload/c_fill,w_300/"
            "v1234567890/matrimony_profiles/id-card.jpg"
        )

        self.assertEqual(
            cloudinary_public_id(image_url, "demo"),
            "matrimony_profiles/id-card",
        )

    def test_onboarding_saves_id_proofs_separately_from_profile_photos(self):
        proof = IDProof.objects.create(
            user=self.candidate,
            public_id="matrimony_id_proofs/candidate-proof",
        )
        self.client.force_authenticate(self.candidate)

        response = self.client.post(
            "/api/complete-onboarding/",
            {
                "photos": ["/media/profiles/profile.jpg"],
                "id_proofs": [proof.pk],
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            list(self.candidate.id_proofs.values_list("public_id", flat=True)),
            ["matrimony_id_proofs/candidate-proof"],
        )
        proof.refresh_from_db()
        self.assertTrue(proof.is_submitted)
        profile_response = self.client.get("/api/me/")
        self.assertEqual(profile_response.data["verification_status"], "pending")
        self.assertEqual(
            list(self.candidate.photos.values_list("image_url", flat=True)),
            ["/media/profiles/profile.jpg"],
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                metadata__event_type="id_proof_submitted",
                resource_id=str(proof.pk),
            ).exists()
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(metadata__event_type="profile_photo_uploaded").exists()
        )

    @patch(
        "cloudinary.uploader.upload",
        return_value={"public_id": "matrimony_id_proofs/candidate-proof"},
    )
    @override_settings(MEDIA_STORAGE="cloudinary", CLOUDINARY_ID_PROOF_FOLDER="matrimony_uat/id_proofs")
    def test_id_proof_upload_stores_private_asset_without_returning_public_url(self, upload):
        self.client.force_authenticate(self.candidate)

        response = self.client.post(
            "/api/cloudinary-upload/",
            {
                "file": SimpleUploadedFile(
                    "id-proof.jpg",
                    b"image-bytes",
                    content_type="image/jpeg",
                ),
                "purpose": "id_proof",
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        upload.assert_called_once()
        self.assertEqual(upload.call_args.kwargs["type"], "authenticated")
        proof = IDProof.objects.get(user=self.candidate)
        self.assertEqual(response.data, {"id_proof_id": proof.pk})
        self.assertEqual(proof.public_id, "matrimony_id_proofs/candidate-proof")
        self.assertEqual(proof.image_url, "")
        self.assertFalse(proof.is_submitted)
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(proof.pk),
                metadata__event_type="id_proof_uploaded",
            ).exists()
        )

    def test_dev_uploads_use_local_public_and_private_storage(self):
        with TemporaryDirectory() as media_root, TemporaryDirectory() as private_root:
            with override_settings(
                MEDIA_STORAGE="local",
                MEDIA_ROOT=media_root,
                PRIVATE_ID_PROOFS_ROOT=Path(private_root),
            ):
                self.client.force_authenticate(self.candidate)
                proof_response = self.client.post(
                    "/api/cloudinary-upload/",
                    {
                        "file": SimpleUploadedFile(
                            "proof.png",
                            b"private-image",
                            content_type="image/png",
                        ),
                        "purpose": "id_proof",
                    },
                    format="multipart",
                )
                photo_response = self.client.post(
                    "/api/cloudinary-upload/",
                    {
                        "file": SimpleUploadedFile(
                            "profile.png",
                            b"profile-image",
                            content_type="image/png",
                        ),
                    },
                    format="multipart",
                )

                proof = IDProof.objects.get(pk=proof_response.data["id_proof_id"])
                self.assertEqual(proof_response.status_code, 201)
                self.assertTrue(private_id_proof_storage().exists(proof.public_id))
                self.assertFalse(default_storage.exists(proof.public_id))
                self.assertTrue(photo_response.data["secure_url"].startswith(
                    "http://testserver/media/profiles/"
                ))
                self.assertTrue(default_storage.exists(photo_response.data["public_id"]))

    def test_admin_user_list_includes_saved_id_proofs(self):
        admin = CustomUser.objects.create_user(
            username="test-admin",
            password="password123",
            email="test-admin@example.com",
            first_name="Test",
            last_name="Admin",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="TEST-ADMIN")
        view_group = AdminGroup.objects.create(
            name="Candidate list viewers",
            permissions=["users.view", "verifications.view"],
        )
        admin_profile.groups.add(view_group)
        self.candidate.is_verified = True
        self.candidate.save(update_fields=["is_verified"])
        proof = IDProof.objects.create(
            user=self.candidate,
            public_id="matrimony_id_proofs/candidate-proof",
        )

        self.client.force_authenticate(admin)
        response = self.client.get("/api/admin/manage-users/")

        self.assertEqual(response.status_code, 200)
        candidate = next(user for user in response.data if user["id"] == self.candidate.id)
        self.assertEqual(
            candidate["id_proofs"],
            [{"id": proof.pk, "url": f"/api/admin/id-proofs/{proof.pk}/image/"}],
        )

    @patch(
        "profiles.views.cloudinary.utils.cloudinary_url",
        return_value=("https://cloudinary.example/authenticated-image", {}),
    )
    @patch("profiles.views.requests.get")
    @override_settings(MEDIA_STORAGE="cloudinary")
    def test_private_id_proof_image_requires_admin_access(self, get_image, cloudinary_url):
        proof = IDProof.objects.create(
            user=self.candidate,
            public_id="matrimony_id_proofs/candidate-proof",
        )
        image_response = Mock(
            ok=True,
            content=b"private-image",
            headers={"Content-Type": "image/jpeg"},
        )
        get_image.return_value = image_response
        image_path = f"/api/admin/id-proofs/{proof.pk}/image/"
        admin = CustomUser.objects.create_user(
            username="proof-admin",
            password="password123",
            email="proof-admin@example.com",
            first_name="Proof",
            last_name="Admin",
            is_admin_user=True,
        )
        AdminUser.objects.create(user=admin, employee_id="PROOF-ADMIN")

        self.client.force_authenticate(self.candidate)
        denied = self.client.get(image_path)
        self.assertEqual(denied.status_code, 403)
        get_image.assert_not_called()

        self.client.force_authenticate(admin)
        denied = self.client.get(image_path)
        self.assertEqual(denied.status_code, 403)
        get_image.assert_not_called()

        proof_view_group = AdminGroup.objects.create(
            name="Proof reviewers",
            permissions=["verifications.view"],
        )
        admin.admin_profile_rel.groups.add(proof_view_group)
        allowed = self.client.get(image_path)

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.content, b"private-image")
        self.assertEqual(allowed["Cache-Control"], "private, no-store")
        cloudinary_url.assert_called_once_with(
            proof.public_id,
            resource_type="image",
            type="authenticated",
            secure=True,
            sign_url=True,
        )
        get_image.assert_called_once_with(
            "https://cloudinary.example/authenticated-image",
            timeout=(3, 20),
        )

    def test_opposite_gender_profile_view_does_not_expose_id_proofs(self):
        proof_url = "https://example.com/private-id-proof.jpg"
        IDProof.objects.create(user=self.candidate, image_url=proof_url)
        self.candidate.is_verified = True
        self.candidate.visibility_expires_at = timezone.now() + timedelta(days=180)
        self.candidate.save(update_fields=["is_verified", "visibility_expires_at"])
        viewer = CustomUser.objects.create_user(
            username="male-viewer",
            password="password123",
            email="male-viewer@example.com",
            first_name="Male",
            last_name="Viewer",
            gender="male",
            date_of_birth=date(1994, 1, 1),
            is_verified=True,
            visibility_expires_at=timezone.now() + timedelta(days=180),
        )
        self.client.force_authenticate(viewer)

        response = self.client.get(f"/api/users/{self.candidate.pk}/")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("id_proofs", response.data)
        self.assertNotIn(proof_url, response.data.values())

    def test_admin_can_move_misfiled_photo_to_private_id_proofs(self):
        admin = CustomUser.objects.create_user(
            username="test-admin",
            password="password123",
            email="test-admin@example.com",
            first_name="Test",
            last_name="Admin",
            is_admin_user=True,
        )
        AdminUser.objects.create(user=admin, employee_id="TEST-ADMIN")
        image_url = "https://example.com/misfiled-id.jpg"
        photo = UserPhoto.objects.create(
            user=self.candidate, image_url=image_url, is_profile_pic=True
        )
        self.client.force_authenticate(admin)

        with (
            override_settings(MEDIA_STORAGE="cloudinary"),
            patch("profiles.views.cloudinary_public_id", return_value="source-photo"),
            patch(
                "cloudinary.uploader.upload",
                return_value={"public_id": "matrimony_id_proofs/moved-photo"},
            ),
            patch("cloudinary.uploader.destroy", return_value={"result": "ok"}),
        ):
            response = self.client.post(
                f"/api/admin/manage-users/{self.candidate.id}/photos/move-to-id-proof/",
                {"url": image_url},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(UserPhoto.objects.filter(pk=photo.pk).exists())
        self.assertTrue(
            IDProof.objects.filter(
                user=self.candidate,
                public_id="matrimony_id_proofs/moved-photo",
            ).exists()
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                metadata__event_type="id_proof_uploaded",
                metadata__target_user_id=self.candidate.pk,
            ).exists()
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                metadata__event_type="profile_photo_moved_to_id_proof",
                metadata__target_user_id=self.candidate.pk,
            ).exists()
        )


class ProfileWorkflowTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.owner = CustomUser.objects.create_user(
            username="profile-owner",
            password="password123",
            first_name="Profile",
            last_name="Owner",
            email="owner@example.com",
            gender="female",
            date_of_birth=date(1995, 1, 1),
            is_verified=True,
            visibility_expires_at=timezone.now() + timedelta(days=180),
        )
        self.viewer = CustomUser.objects.create_user(
            username="profile-viewer",
            password="password123",
            first_name="Profile",
            last_name="Viewer",
            email="viewer@example.com",
            gender="male",
            date_of_birth=date(1994, 1, 1),
            is_verified=True,
            visibility_expires_at=timezone.now() + timedelta(days=180),
        )

    def test_admin_analytics_returns_live_profile_and_engagement_counts(self):
        self.viewer.is_verified = False
        self.viewer.visibility_expires_at = None
        self.viewer.save(update_fields=["is_verified", "visibility_expires_at"])
        admin = CustomUser.objects.create_user(
            username="analytics-admin",
            password="password123",
            is_admin_user=True,
        )
        AdminUser.objects.create(user=admin, employee_id="ANALYTICS-1")

        self.owner.visibility_expires_at = timezone.now() + timedelta(days=5)
        self.owner.cast = "Brahmin"
        self.owner.save(update_fields=["visibility_expires_at", "cast"])
        UserPhoto.objects.create(
            user=self.owner,
            image_url="https://example.com/pending.jpg",
            public_id="pending-photo",
            moderation_status="pending",
        )
        Shortlist.objects.create(user=self.viewer, shortlisted_user=self.owner)
        ProfileViewLog.objects.create(visitor=self.viewer, host=self.owner)

        self.client.force_authenticate(admin)
        response = self.client.get("/api/admin/analytics/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["total_profiles"], 2)
        self.assertEqual(response.data["verified_profiles"], 1)
        self.assertEqual(response.data["visible_profiles"], 1)
        self.assertEqual(response.data["pending_verifications"], 1)
        self.assertEqual(response.data["pending_photos"], 1)
        self.assertEqual(response.data["renewals_due"], 1)
        self.assertEqual(response.data["active_shortlists"], 1)
        self.assertEqual(response.data["unique_profile_visitors"], 1)
        self.assertEqual(response.data["community_distribution"][0]["community"], "Brahmin")
        self.assertEqual(len(response.data["user_growth"]), 12)

    def test_registration_sets_180_day_visibility_and_records_milestone(self):
        response = self.client.post(
            "/api/users/",
            {
                "password": "password123",
                "email": "new-member@example.com",
                "first_name": "New",
                "last_name": "Member",
                "phone_number": "9876543210",
                "date_of_birth": "01/01/1995",
                "gender": "female",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        user = CustomUser.objects.get(pk=response.data["id"])
        expected_expiry = user.date_joined + timedelta(days=180)
        self.assertLessEqual(
            abs((user.visibility_expires_at - expected_expiry).total_seconds()), 2
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(user.pk),
                metadata__event_type="profile_registered",
            ).exists()
        )

    def test_pending_photos_are_not_public_and_cannot_be_selected_as_main(self):
        pending = UserPhoto.objects.create(
            user=self.owner,
            image_url="https://example.com/pending.jpg",
            public_id="pending-photo",
            is_profile_pic=True,
        )
        self.client.force_authenticate(self.viewer)
        response = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["profile_picture"])
        self.assertEqual(response.data["album"], [])

        self.client.force_authenticate(self.owner)
        response = self.client.post(
            "/api/me/photos/set-profile/",
            {"url": pending.image_url},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

        pending.moderation_status = "approved"
        pending.save(update_fields=["moderation_status"])
        replacement = UserPhoto.objects.create(
            user=self.owner,
            image_url="https://example.com/approved-replacement.jpg",
            public_id="approved-replacement",
            moderation_status="approved",
        )
        response = self.client.post(
            "/api/me/photos/set-profile/",
            {"url": replacement.image_url},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            AdminAuditLog.objects.filter(
                metadata__event_type="profile_picture_changed",
                metadata__target_user_id=self.owner.pk,
            ).exists()
        )

    def test_photo_completion_counts_are_actual_and_private_to_profile_owner(self):
        self.owner.visibility_expires_at = timezone.now() + timedelta(days=180)
        self.owner.save(update_fields=["visibility_expires_at"])
        for index, photo_status in enumerate(("approved", "pending", "rejected"), start=1):
            UserPhoto.objects.create(
                user=self.owner,
                image_url=f"https://example.com/photo-{index}.jpg",
                public_id=f"photo-{index}",
                moderation_status=photo_status,
            )

        self.client.force_authenticate(self.owner)
        own_profile = self.client.get("/api/me/")
        self.assertEqual(
            own_profile.data["photo_summary"],
            {"approved": 1, "pending": 1, "rejected": 1, "total": 3},
        )

        self.client.force_authenticate(self.viewer)
        public_profile = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(public_profile.status_code, 200)
        self.assertNotIn("photo_summary", public_profile.data)

    def test_expired_profiles_are_not_available_to_members(self):
        self.owner.visibility_expires_at = timezone.now() - timedelta(days=1)
        self.owner.save(update_fields=["visibility_expires_at"])
        self.client.force_authenticate(self.viewer)

        response = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(response.status_code, 404)

        response = self.client.get("/api/users/")
        visible_ids = [profile["id"] for profile in response.data]
        self.assertNotIn(self.owner.pk, visible_ids)

    def test_unverified_member_cannot_browse_or_view_profiles(self):
        unverified = CustomUser.objects.create_user(
            username="unverified-viewer",
            password="password123",
            first_name="Unverified",
            last_name="Viewer",
            email="unverified-viewer@example.com",
            gender="male",
        )
        self.client.force_authenticate(unverified)

        self.assertEqual(self.client.get("/api/users/").status_code, 403)
        self.assertEqual(self.client.get(f"/api/users/{self.owner.pk}/").status_code, 403)
        self.assertEqual(self.client.get(f"/api/users/{self.owner.pk}/contact/").status_code, 403)
        self.assertEqual(self.client.get("/api/me/shortlists/").status_code, 403)

    def test_expired_member_cannot_browse_or_view_profiles(self):
        self.viewer.visibility_expires_at = timezone.now() - timedelta(seconds=1)
        self.viewer.renewal_pending = False
        self.viewer.save(update_fields=["visibility_expires_at", "renewal_pending"])
        self.client.force_authenticate(self.viewer)

        self.assertEqual(self.client.get("/api/users/").status_code, 403)
        self.assertEqual(self.client.get(f"/api/users/{self.owner.pk}/").status_code, 403)
        self.assertEqual(self.client.get(f"/api/users/{self.owner.pk}/contact/").status_code, 403)
        self.assertEqual(self.client.get("/api/me/shortlists/").status_code, 403)

        self.viewer.visibility_expires_at = timezone.now() + timedelta(days=60)
        self.viewer.renewal_pending = True
        self.viewer.save(update_fields=["visibility_expires_at", "renewal_pending"])
        self.assertEqual(self.client.get("/api/users/").status_code, 403)

    def test_renewal_pending_target_is_hidden_before_expiry(self):
        self.owner.renewal_pending = True
        self.owner.save(update_fields=["renewal_pending"])
        self.client.force_authenticate(self.viewer)

        self.assertEqual(self.client.get(f"/api/users/{self.owner.pk}/").status_code, 404)
        self.assertEqual(self.client.get(f"/api/users/{self.owner.pk}/contact/").status_code, 404)
        self.assertEqual(self.client.post(f"/api/users/{self.owner.pk}/shortlist/").status_code, 404)
        visible_ids = [profile["id"] for profile in self.client.get("/api/users/").data]
        self.assertNotIn(self.owner.pk, visible_ids)

    def test_profile_views_and_member_edits_are_audited(self):
        self.client.force_authenticate(self.viewer)
        view_response = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(view_response.status_code, 200)
        edit_response = self.client.patch(
            "/api/me/",
            {"bio": "Updated by member"},
            format="json",
        )
        self.assertEqual(edit_response.status_code, 200)

        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(self.owner.pk),
                metadata__event_type="profile_view",
            ).exists()
        )
        profile_view = AdminAuditLog.objects.get(
            resource_id=str(self.owner.pk),
            metadata__event_type="profile_view",
        )
        self.assertEqual(profile_view.metadata["target_username"], self.owner.username)
        self.assertEqual(profile_view.metadata["target_name"], self.owner.get_full_name())
        self.assertEqual(profile_view.metadata["actor_username"], self.viewer.username)
        serialized = AdminAuditLogSerializer(profile_view).data
        self.assertEqual(
            serialized["actor_display_name"],
            f"{self.viewer.get_full_name()} ({self.viewer.username})",
        )
        self.assertEqual(
            serialized["target_label"],
            f"{self.owner.get_full_name()} ({self.owner.username})",
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(self.viewer.pk),
                metadata__event_type="profile_edited",
            ).exists()
        )

    def test_profile_deletion_deactivates_and_audits_the_user(self):
        self.client.force_authenticate(self.viewer)
        response = self.client.delete(f"/api/users/{self.viewer.pk}/")

        self.assertEqual(response.status_code, 204)
        self.viewer.refresh_from_db()
        self.assertFalse(self.viewer.is_active)
        deletion_log = AdminAuditLog.objects.get(
            metadata__event_type="profile_deactivated",
        )
        self.assertEqual(deletion_log.metadata["target_user_id"], self.viewer.pk)
        self.assertEqual(deletion_log.metadata["target_name"], "Profile Viewer")

    def test_registration_does_not_require_email(self):
        response = self.client.post(
            "/api/users/",
            {
                "password": "password123",
                "first_name": "No",
                "last_name": "Email",
                "phone_number": "9876543211",
                "date_of_birth": "01/01/1995",
                "gender": "female",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertIsNone(CustomUser.objects.get(pk=response.data["id"]).email)

    def test_admin_can_soft_delete_and_restore_candidate(self):
        admin = CustomUser.objects.create_user(
            username="soft-delete-admin",
            password="password123",
            email="soft-delete-admin@example.com",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="SOFT-DELETE-ADMIN")
        delete_group = AdminGroup.objects.create(
            name="Candidate account deletion",
            permissions=["users.delete"],
        )
        admin_profile.groups.add(delete_group)
        candidate_token = Token.objects.create(user=self.owner)
        self.client.force_authenticate(admin)

        response = self.client.delete(f"/api/admin/manage-users/{self.owner.pk}/")
        self.assertEqual(response.status_code, 204)
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.is_active)
        self.assertTrue(CustomUser.objects.filter(pk=self.owner.pk).exists())
        self.assertFalse(Token.objects.filter(pk=candidate_token.pk).exists())
        self.assertEqual(
            self.client.get(f"/api/users/{self.owner.pk}/").status_code,
            404,
        )

        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {candidate_token.key}")
        self.assertEqual(self.client.get("/api/me/").status_code, 401)
        self.client.credentials()
        self.client.force_authenticate(admin)
        response = self.client.post(f"/api/admin/manage-users/{self.owner.pk}/restore/")
        self.assertEqual(response.status_code, 200)
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.is_active)

    def test_admin_can_soft_delete_and_restore_staff(self):
        admin = CustomUser.objects.create_user(
            username="staff-delete-admin",
            password="password123",
            email="staff-delete-admin@example.com",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="STAFF-DELETE-ADMIN")
        delete_group = AdminGroup.objects.create(
            name="Staff account deletion",
            permissions=["admin_users.delete"],
        )
        admin_profile.groups.add(delete_group)
        staff_user = CustomUser.objects.create_user(
            username="staff-to-deactivate",
            password="password123",
            email="staff-to-deactivate@example.com",
            is_admin_user=True,
        )
        staff_profile = AdminUser.objects.create(user=staff_user, employee_id="STAFF-TO-DEACTIVATE")
        self.client.force_authenticate(admin)

        response = self.client.delete(f"/api/admin/staff/{staff_profile.pk}/")
        self.assertEqual(response.status_code, 204)
        staff_user.refresh_from_db()
        staff_profile.refresh_from_db()
        self.assertFalse(staff_user.is_active)
        self.assertFalse(staff_profile.is_active)

        response = self.client.post(f"/api/admin/staff/{staff_profile.pk}/restore/")
        self.assertEqual(response.status_code, 200)
        staff_user.refresh_from_db()
        staff_profile.refresh_from_db()
        self.assertTrue(staff_user.is_active)
        self.assertTrue(staff_profile.is_active)

    def test_contact_views_are_logged_once_and_visible_in_admin_milestones(self):
        self.owner.visibility_expires_at = timezone.now() + timedelta(days=30)
        self.owner.save(update_fields=["visibility_expires_at"])

        self.client.force_authenticate(self.viewer)
        first_response = self.client.get(f"/api/users/{self.owner.pk}/contact/")
        second_response = self.client.get(f"/api/users/{self.owner.pk}/contact/")
        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(
            AdminAuditLog.objects.filter(metadata__event_type="contact_view").count(),
            1,
        )

        admin = CustomUser.objects.create_user(
            username="contact-audit-admin",
            password="password123",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="CONTACT-1")
        audit_group = AdminGroup.objects.create(
            name="Contact audit viewer",
            permissions=["audit_logs.view"],
        )
        admin_profile.groups.add(audit_group)

        self.client.force_authenticate(admin)
        audit_response = self.client.get(
            "/api/admin/audit-logs/?event_type=contact_view"
        )

        self.assertEqual(audit_response.status_code, 200)
        logs = (
            audit_response.data.get("results", [])
            if isinstance(audit_response.data, dict)
            else audit_response.data
        )
        self.assertEqual(len(logs), 1)
        self.assertEqual(
            logs[0]["actor_display_name"],
            f"Profile Viewer ({self.viewer.username})",
        )
        self.assertEqual(
            logs[0]["target_label"],
            f"Profile Owner ({self.owner.username})",
        )

    def test_shortlist_add_and_remove_are_profile_milestones(self):
        self.owner.visibility_expires_at = timezone.now() + timedelta(days=180)
        self.owner.save(update_fields=["visibility_expires_at"])
        self.client.force_authenticate(self.viewer)

        added_response = self.client.post(f"/api/users/{self.owner.pk}/shortlist/")
        self.assertEqual(added_response.status_code, 200)
        self.assertEqual(added_response.data["status"], "added")
        profile_response = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(profile_response.status_code, 200)
        self.assertTrue(profile_response.data["is_shortlisted"])
        added_log = AdminAuditLog.objects.get(
            resource_id=str(self.owner.pk),
            metadata__event_type="profile_shortlisted",
        )
        self.assertEqual(added_log.metadata["actor_username"], self.viewer.username)
        self.assertEqual(added_log.metadata["target_username"], self.owner.username)
        self.assertEqual(
            added_log.resource_repr,
            f"{self.owner.get_full_name()} ({self.owner.username})",
        )

        removed_response = self.client.post(f"/api/users/{self.owner.pk}/shortlist/")
        self.assertEqual(removed_response.status_code, 200)
        self.assertEqual(removed_response.data["status"], "removed")
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(self.owner.pk),
                metadata__event_type="profile_unshortlisted",
            ).exists()
        )
        profile_response = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertFalse(profile_response.data["is_shortlisted"])

    def test_legacy_shortlist_api_logs_appear_in_milestones(self):
        legacy_log = AdminAuditLog.objects.create(
            action="create",
            resource_type="shortlist",
            resource_id=str(self.owner.pk),
            resource_repr=f"shortlist {self.owner.pk}",
            metadata={
                "actor_type": "participant",
                "actor_username": self.viewer.username,
            },
        )
        view = AdminAuditLogListView()
        view.request = SimpleNamespace(query_params={"scope": "milestones"})

        self.assertIn(legacy_log, view.get_queryset())
        self.assertEqual(
            AdminAuditLogSerializer(legacy_log).data["target_label"],
            f"{self.owner.get_full_name()} ({self.owner.username})",
        )

    def test_legacy_profile_view_log_resolves_names_without_showing_email(self):
        legacy_log = AdminAuditLog.objects.create(
            action="view",
            resource_type="profile",
            resource_id=str(self.owner.pk),
            resource_repr=f"{self.owner.username} ({self.owner.email})",
            metadata={
                "event_type": "profile_view",
                "actor_type": "participant",
                "actor_username": self.viewer.username,
            },
        )

        serialized = AdminAuditLogSerializer(legacy_log).data

        self.assertEqual(
            serialized["actor_display_name"],
            f"{self.viewer.get_full_name()} ({self.viewer.username})",
        )
        self.assertEqual(
            serialized["target_label"],
            f"{self.owner.get_full_name()} ({self.owner.username})",
        )
        self.assertNotIn(self.owner.email, serialized["target_label"])

    def test_admin_can_edit_full_profile_fields_and_change_visibility(self):
        admin = CustomUser.objects.create_user(
            username="manage-admin",
            password="password123",
            email="manage-admin@example.com",
            first_name="Manage",
            last_name="Admin",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="MANAGE-ADMIN")
        edit_group = AdminGroup.objects.create(
            name="Candidate profile editors",
            permissions=["users.edit", "users.view_contact"],
        )
        admin_profile.groups.add(edit_group)
        self.client.force_authenticate(admin)

        response = self.client.patch(
            f"/api/admin/manage-users/{self.owner.pk}/",
            {
                "gender": "female",
                "date_of_birth": "1994-02-03",
                "preferences": "Family-oriented",
                "mother_contact": "9876543210",
                "father_contact": "9876543211",
                "address": "123 Test Street",
                "mother_occupation": "Teacher",
                "family_location": "Mumbai",
                "is_hidden": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.preferences, "Family-oriented")
        self.assertEqual(self.owner.mother_contact, "9876543210")
        self.assertEqual(self.owner.address, "123 Test Street")
        self.assertTrue(self.owner.is_hidden)
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(self.owner.pk),
                metadata__event_type="profile_visibility_changed",
            ).exists()
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(self.owner.pk),
                metadata__event_type="profile_edited_by_admin",
            ).exists()
        )

    def test_candidate_management_requires_view_and_edit_permissions(self):
        self.owner.phone_number = "9876543214"
        self.owner.save(update_fields=["phone_number"])
        admin = CustomUser.objects.create_user(
            username="rbac-user-admin",
            password="password123",
            email="rbac-user-admin@example.com",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="RBAC-USER-ADMIN")
        self.client.force_authenticate(admin)

        self.assertEqual(self.client.get("/api/admin/manage-users/").status_code, 403)
        self.assertEqual(self.client.get(f"/api/users/{self.owner.pk}/").status_code, 403)
        self.assertEqual(
            self.client.patch(
                f"/api/admin/manage-users/{self.owner.pk}/",
                {"location": "Denied"},
                format="json",
            ).status_code,
            403,
        )

        view_group = AdminGroup.objects.create(
            name="RBAC candidate viewers",
            permissions=["users.view"],
        )
        admin_profile.groups.add(view_group)
        view_response = self.client.get("/api/admin/manage-users/")
        self.assertEqual(view_response.status_code, 200)
        owner_data = next(user for user in view_response.data if user["id"] == self.owner.pk)
        self.assertNotIn("phone_number", owner_data)
        self.assertNotIn("email", owner_data)
        self.assertNotIn("id_proofs", owner_data)
        profile_response = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(profile_response.status_code, 200)
        self.assertNotIn("email", profile_response.data)
        self.assertNotIn("phone_number", profile_response.data)
        self.assertEqual(self.client.get("/api/admin/export-pdf/").status_code, 403)
        self.assertEqual(
            self.client.patch(
                f"/api/admin/manage-users/{self.owner.pk}/",
                {"location": "Still denied"},
                format="json",
            ).status_code,
            403,
        )

        edit_group = AdminGroup.objects.create(
            name="RBAC candidate editors",
            permissions=["users.edit"],
        )
        admin_profile.groups.add(edit_group)
        response = self.client.patch(
            f"/api/admin/manage-users/{self.owner.pk}/",
            {"location": "Allowed"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.location, "Allowed")
        self.assertEqual(
            self.client.patch(
                f"/api/admin/manage-users/{self.owner.pk}/",
                {"phone_number": "9876543215"},
                format="json",
            ).status_code,
            403,
        )
        contact_group = AdminGroup.objects.create(
            name="RBAC contact viewers",
            permissions=["users.view_contact"],
        )
        admin_profile.groups.add(contact_group)
        contact_response = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(contact_response.data["phone_number"], "9876543214")
        self.assertEqual(contact_response.data["email"], self.owner.email)
        self.assertEqual(
            self.client.patch(
                f"/api/admin/manage-users/{self.owner.pk}/",
                {"phone_number": "9876543215"},
                format="json",
            ).status_code,
            200,
        )

    def test_member_profile_details_do_not_expose_contacts(self):
        self.owner.phone_number = "9876543214"
        self.owner.address = "Private address"
        self.owner.mother_contact = "9876543215"
        self.owner.save(update_fields=["phone_number", "address", "mother_contact"])
        self.client.force_authenticate(self.viewer)

        profile = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(profile.status_code, 200)
        for field in ("phone_number", "email", "address", "mother_contact", "father_contact"):
            self.assertNotIn(field, profile.data)

        contact = self.client.get(f"/api/users/{self.owner.pk}/contact/")
        self.assertEqual(contact.status_code, 200)
        self.assertEqual(contact.data["phone_number"], "9876543214")
        self.assertEqual(contact.data["email"], self.owner.email)

    def test_group_permissions_can_be_listed_created_and_edited_by_group_permissions(self):
        admin = CustomUser.objects.create_user(
            username="rbac-group-admin",
            password="password123",
            email="rbac-group-admin@example.com",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="RBAC-GROUP-ADMIN")
        group_admin = AdminGroup.objects.create(
            name="RBAC group administrators",
            permissions=["admin_groups.view", "admin_groups.create", "admin_groups.edit"],
        )
        admin_profile.groups.add(group_admin)
        self.client.force_authenticate(admin)

        available = self.client.get("/api/admin/groups/permissions/")
        self.assertEqual(available.status_code, 200)
        permission_names = {item["permission"] for item in available.data}
        self.assertIn("users.create", permission_names)
        self.assertIn("admin_users.edit", permission_names)

        created = self.client.post(
            "/api/admin/groups/",
            {
                "name": "Custom profile reviewers",
                "description": "Review profiles.",
                "permissions": ["users.view", "verifications.view", "verifications.approve"],
            },
            format="json",
        )
        self.assertEqual(created.status_code, 201)

        updated = self.client.patch(
            f"/api/admin/groups/{created.data['id']}/",
            {"permissions": ["users.view", "verifications.view", "verifications.reject"]},
            format="json",
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(
            updated.data["permissions"],
            ["users.view", "verifications.view", "verifications.reject"],
        )

    def test_super_admin_system_group_cannot_be_edited_or_deleted(self):
        admin = CustomUser.objects.create_user(
            username="rbac-super-group-admin",
            password="password123",
            email="rbac-super-group-admin@example.com",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="RBAC-SUPER-GROUP")
        group_admin = AdminGroup.objects.create(
            name="RBAC super group managers",
            permissions=[
                "admin_groups.view",
                "admin_groups.edit",
                "admin_groups.delete",
                "admin_groups.clone",
            ],
        )
        admin_profile.groups.add(group_admin)
        super_admin_group = AdminGroup.objects.create(
            name="Super Admins",
            description="Full access",
            permissions=["users.*", "admin_groups.*"],
            is_system_group=True,
        )
        self.client.force_authenticate(admin)

        update = self.client.patch(
            f"/api/admin/groups/{super_admin_group.pk}/",
            {"description": "Reduced access", "permissions": ["users.view"]},
            format="json",
        )
        self.assertEqual(update.status_code, 403)
        self.assertEqual(
            self.client.delete(f"/api/admin/groups/{super_admin_group.pk}/").status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                f"/api/admin/groups/{super_admin_group.pk}/clone/",
                {},
                format="json",
            ).status_code,
            403,
        )

    def test_staff_group_assignment_requires_assign_group_permission(self):
        admin = CustomUser.objects.create_user(
            username="rbac-staff-group-admin",
            password="password123",
            email="rbac-staff-group-admin@example.com",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="RBAC-STAFF-GROUP-ADMIN")
        staff_user = CustomUser.objects.create_user(
            username="rbac-group-target",
            password="password123",
            email="rbac-group-target@example.com",
            is_admin_user=True,
        )
        staff_profile = AdminUser.objects.create(user=staff_user, employee_id="RBAC-GROUP-TARGET")
        viewer_group = AdminGroup.objects.create(
            name="RBAC assignable viewer",
            permissions=["users.view"],
        )
        super_admin_group = AdminGroup.objects.create(
            name="Super Admins",
            permissions=["users.*", "admin_groups.*"],
            is_system_group=True,
        )
        admin_group = AdminGroup.objects.create(
            name="RBAC staff editors",
            permissions=["admin_users.view", "admin_users.edit"],
        )
        admin_profile.groups.add(admin_group)
        self.client.force_authenticate(admin)

        self.assertEqual(
            self.client.patch(
                f"/api/admin/staff/{staff_profile.pk}/",
                {"group_ids": [viewer_group.pk]},
                format="json",
            ).status_code,
            403,
        )

        assign_group_permission = AdminGroup.objects.create(
            name="RBAC staff group assigners",
            permissions=["admin_users.assign_group"],
        )
        admin_profile.groups.add(assign_group_permission)
        self.assertEqual(self.client.get("/api/admin/groups/").status_code, 200)

        assigned = self.client.patch(
            f"/api/admin/staff/{staff_profile.pk}/",
            {"group_ids": [viewer_group.pk]},
            format="json",
        )
        self.assertEqual(assigned.status_code, 200, assigned.data)
        staff_profile.refresh_from_db()
        self.assertEqual(list(staff_profile.groups.values_list("pk", flat=True)), [viewer_group.pk])

        denied_escalation = self.client.patch(
            f"/api/admin/staff/{staff_profile.pk}/",
            {"group_ids": [super_admin_group.pk]},
            format="json",
        )
        self.assertEqual(denied_escalation.status_code, 400)

    def test_staff_creation_assigns_default_viewer_permissions(self):
        admin = CustomUser.objects.create_user(
            username="rbac-staff-create-admin",
            password="password123",
            email="rbac-staff-create-admin@example.com",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="RBAC-STAFF-CREATE")
        create_permission = AdminGroup.objects.create(
            name="RBAC staff creators",
            permissions=["admin_users.create"],
        )
        admin_profile.groups.add(create_permission)
        self.client.force_authenticate(admin)

        response = self.client.post(
            "/api/admin/create-staff/",
            {"first_name": "New", "last_name": "Staff"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        staff_user = CustomUser.objects.get(pk=response.data["user"]["id"])
        viewer_group = AdminGroup.objects.get(name="Viewers")
        self.assertIn(viewer_group, staff_user.admin_profile_rel.groups.all())
        self.assertIn("users.view", viewer_group.permissions)

    def test_admin_profile_creation_requires_users_create_permission(self):
        admin = CustomUser.objects.create_user(
            username="rbac-create-admin",
            password="password123",
            email="rbac-create-admin@example.com",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="RBAC-CREATE-ADMIN")
        payload = {
            "first_name": "Created",
            "last_name": "Candidate",
            "gender": "female",
            "phone_number": "9876543216",
            "password": "password123",
        }
        self.client.force_authenticate(admin)

        self.assertEqual(
            self.client.post("/api/admin/create-user/", payload, format="json").status_code,
            403,
        )

        create_group = AdminGroup.objects.create(
            name="RBAC profile creators",
            permissions=["users.create"],
        )
        admin_profile.groups.add(create_group)
        response = self.client.post("/api/admin/create-user/", payload, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertTrue(
            CustomUser.objects.filter(
                username=response.data["username"],
                is_verified=True,
            ).exists()
        )

    def test_verification_endpoints_require_action_specific_permissions_and_allow_superuser(self):
        admin = CustomUser.objects.create_user(
            username="rbac-verification-admin",
            password="password123",
            email="rbac-verification-admin@example.com",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(
            user=admin,
            employee_id="RBAC-VERIFICATION-ADMIN",
        )
        candidate = CustomUser.objects.create_user(
            username="rbac-pending-candidate",
            password="password123",
            first_name="Pending",
            last_name="Candidate",
            email="rbac-pending-candidate@example.com",
            phone_number="9876543212",
            gender="female",
            date_of_birth=date(1995, 1, 1),
        )
        IDProof.objects.create(user=candidate, public_id="rbac-pending-proof")
        photo = UserPhoto.objects.create(
            user=candidate,
            image_url="https://example.com/rbac-pending.jpg",
            public_id="rbac-pending-photo",
        )
        self.client.force_authenticate(admin)

        self.assertEqual(
            self.client.get("/api/admin/pending-verifications/").status_code,
            403,
        )
        view_group = AdminGroup.objects.create(
            name="RBAC verification viewers",
            permissions=["verifications.view"],
        )
        admin_profile.groups.add(view_group)
        self.assertEqual(
            self.client.get("/api/admin/pending-verifications/").status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/admin/verify-user/{candidate.pk}/",
                {"action": "approve", "approved_photos": [photo.image_url]},
                format="json",
            ).status_code,
            403,
        )

        approve_group = AdminGroup.objects.create(
            name="RBAC profile approvers",
            permissions=["verifications.approve"],
        )
        admin_profile.groups.add(approve_group)
        self.assertEqual(
            self.client.post(
                f"/api/admin/verify-user/{candidate.pk}/",
                {"action": "reject"},
                format="json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/admin/verify-user/{candidate.pk}/",
                {"action": "approve", "approved_photos": [photo.image_url]},
                format="json",
            ).status_code,
            200,
        )

        reject_admin = CustomUser.objects.create_user(
            username="rbac-reject-admin",
            password="password123",
            email="rbac-reject-admin@example.com",
            is_admin_user=True,
        )
        reject_profile = AdminUser.objects.create(
            user=reject_admin,
            employee_id="RBAC-REJECT-ADMIN",
        )
        reject_group = AdminGroup.objects.create(
            name="RBAC profile rejectors",
            permissions=["verifications.view", "verifications.reject"],
        )
        reject_profile.groups.add(reject_group)
        reject_candidate = CustomUser.objects.create_user(
            username="rbac-reject-candidate",
            password="password123",
            first_name="Reject",
            last_name="Candidate",
            email="rbac-reject-candidate@example.com",
            phone_number="9876543213",
            gender="female",
            date_of_birth=date(1995, 1, 1),
        )
        IDProof.objects.create(user=reject_candidate, public_id="rbac-reject-proof")
        self.client.force_authenticate(reject_admin)
        self.assertEqual(
            self.client.post(
                f"/api/admin/verify-user/{reject_candidate.pk}/",
                {"action": "approve", "approved_photos": []},
                format="json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/admin/verify-user/{reject_candidate.pk}/",
                {"action": "reject"},
                format="json",
            ).status_code,
            200,
        )

        superuser = CustomUser.objects.create_user(
            username="rbac-superuser",
            password="password123",
            email="rbac-superuser@example.com",
            is_superuser=True,
        )
        self.client.force_authenticate(superuser)
        self.assertEqual(self.client.get("/api/admin/manage-users/").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/pending-verifications/").status_code, 200)

    def test_django_superuser_without_admin_profile_can_access_admin_auth(self):
        superuser = CustomUser.objects.create_user(
            username="django-superuser",
            password="password123",
            email="django-superuser@example.com",
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_authenticate(None)

        login = self.client.post(
            "/api/login/",
            {"username": superuser.username, "password": "password123"},
            format="json",
        )
        self.assertEqual(login.status_code, 200)
        token = login.data["token"]

        admin_me = self.client.get(
            "/api/admin/auth/me/",
            HTTP_AUTHORIZATION=f"Token {token}",
        )
        self.assertEqual(admin_me.status_code, 200)
        self.assertEqual(admin_me.data["user"]["permissions"], ["*"])
        self.assertEqual(admin_me.data["user"]["employee_id"], "Superuser")
        self.assertEqual(
            self.client.get(
                "/api/admin/pending-verifications/",
                HTTP_AUTHORIZATION=f"Token {token}",
            ).status_code,
            200,
        )

        admin_login = self.client.post(
            "/api/admin/auth/login/",
            {"email": superuser.email, "password": "password123"},
            format="json",
        )
        self.assertEqual(admin_login.status_code, 200)
        self.assertEqual(admin_login.data["user"]["permissions"], ["*"])

    def test_staff_can_log_in_with_staff_username_without_email(self):
        staff_user = CustomUser.objects.create_user(
            username="BSS9000",
            staff_username="jane_doe",
            password="password123",
            first_name="Jane",
            last_name="Doe",
            is_admin_user=True,
        )
        AdminUser.objects.create(user=staff_user, employee_id="STF9000")

        login = self.client.post(
            "/api/login/",
            {"username": "jane_doe", "password": "password123"},
            format="json",
        )
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.data["username"], staff_user.username)
        self.assertTrue(login.data["is_admin_user"])

        admin_login = self.client.post(
            "/api/admin/auth/login/",
            {"email": "jane_doe", "password": "password123"},
            format="json",
        )
        self.assertEqual(admin_login.status_code, 200)
        self.assertEqual(admin_login.data["user"]["username"], staff_user.username)

    def test_interest_acceptance_creates_mutual_match_and_audit_events(self):
        now = timezone.now()
        self.viewer.is_verified = True
        self.viewer.visibility_expires_at = now + timedelta(days=180)
        self.viewer.save(update_fields=["is_verified", "visibility_expires_at"])
        self.owner.visibility_expires_at = now + timedelta(days=180)
        self.owner.save(update_fields=["visibility_expires_at"])

        self.client.force_authenticate(self.viewer)
        sent = self.client.post(f"/api/users/{self.owner.pk}/interest/", {}, format="json")
        self.assertEqual(sent.status_code, 201)
        self.assertTrue(sent.data["created"])
        sent_again = self.client.post(f"/api/users/{self.owner.pk}/interest/", {}, format="json")
        self.assertEqual(sent_again.status_code, 200)
        self.assertFalse(sent_again.data["created"])

        self.client.force_authenticate(self.owner)
        reverse_sent = self.client.post(
            f"/api/users/{self.viewer.pk}/interest/",
            {},
            format="json",
        )
        self.assertEqual(reverse_sent.status_code, 201)
        received = self.client.get("/api/me/interests/received/")
        self.assertEqual(received.status_code, 200)
        self.assertEqual(len(received.data), 1)
        self.assertEqual(received.data[0]["sender_details"]["id"], self.viewer.pk)

        accepted = self.client.post(
            f"/api/interests/{sent.data['id']}/respond/",
            {"action": "accept"},
            format="json",
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertTrue(accepted.data["mutual_match"])
        self.assertEqual(
            Interest.objects.filter(status=Interest.STATUS_ACCEPTED).count(),
            2,
        )

        for participant, counterpart in (
            (self.owner, self.viewer),
            (self.viewer, self.owner),
        ):
            self.client.force_authenticate(participant)
            matches = self.client.get("/api/me/interests/matches/")
            self.assertEqual(matches.status_code, 200)
            self.assertEqual([match["id"] for match in matches.data], [counterpart.pk])

        self.assertEqual(
            AdminAuditLog.objects.filter(metadata__event_type="interest_sent").count(),
            2,
        )
        accepted_log = AdminAuditLog.objects.get(metadata__event_type="interest_accepted")
        self.assertEqual(accepted_log.metadata["target_user_id"], self.viewer.pk)
        generic_log = AdminAuditLog.objects.create(
            action="view",
            resource_type="admin_users",
            metadata={"method": "GET"},
        )
        view = AdminAuditLogListView()
        view.request = SimpleNamespace(query_params={"scope": "milestones"})
        milestone_logs = view.get_queryset()
        self.assertIn(accepted_log, milestone_logs)
        self.assertNotIn(generic_log, milestone_logs)

    def test_ignored_interest_can_be_resent_and_is_audited(self):
        now = timezone.now()
        self.viewer.is_verified = True
        self.viewer.visibility_expires_at = now + timedelta(days=180)
        self.viewer.save(update_fields=["is_verified", "visibility_expires_at"])
        self.owner.visibility_expires_at = now + timedelta(days=180)
        self.owner.save(update_fields=["visibility_expires_at"])

        self.client.force_authenticate(self.owner)
        sent = self.client.post(f"/api/users/{self.viewer.pk}/interest/", {}, format="json")
        self.assertEqual(sent.status_code, 201)

        self.client.force_authenticate(self.viewer)
        ignored = self.client.post(
            f"/api/interests/{sent.data['id']}/respond/",
            {"action": "ignore"},
            format="json",
        )
        self.assertEqual(ignored.status_code, 200)
        self.assertEqual(ignored.data["status"], Interest.STATUS_IGNORED)
        self.assertEqual(self.client.get("/api/me/interests/received/").data, [])

        self.client.force_authenticate(self.owner)
        sent_list = self.client.get("/api/me/interests/sent/")
        self.assertEqual(sent_list.status_code, 200)
        self.assertEqual(sent_list.data[0]["status"], Interest.STATUS_IGNORED)
        state = self.client.get(f"/api/users/{self.viewer.pk}/interest/")
        self.assertEqual(state.data["status"], Interest.STATUS_IGNORED)

        resent = self.client.post(f"/api/users/{self.viewer.pk}/interest/", {}, format="json")
        self.assertEqual(resent.status_code, 201)
        self.assertTrue(resent.data["created"])
        self.assertEqual(
            Interest.objects.get(sender=self.owner, recipient=self.viewer).status,
            Interest.STATUS_PENDING,
        )
        self.assertEqual(AdminAuditLog.objects.filter(metadata__event_type="interest_sent").count(), 2)
        self.assertTrue(
            AdminAuditLog.objects.filter(metadata__event_type="interest_ignored").exists()
        )

    def test_withdrawing_interest_removes_it_from_recipient_inbox_and_is_audited(self):
        now = timezone.now()
        self.viewer.is_verified = True
        self.viewer.visibility_expires_at = now + timedelta(days=180)
        self.viewer.save(update_fields=["is_verified", "visibility_expires_at"])
        self.owner.visibility_expires_at = now + timedelta(days=180)
        self.owner.save(update_fields=["visibility_expires_at"])

        self.client.force_authenticate(self.viewer)
        sent = self.client.post(f"/api/users/{self.owner.pk}/interest/", {}, format="json")
        self.assertEqual(sent.status_code, 201)

        withdrawn = self.client.delete(f"/api/interests/{sent.data['id']}/")
        self.assertEqual(withdrawn.status_code, 204)
        self.assertEqual(
            Interest.objects.get(pk=sent.data["id"]).status,
            Interest.STATUS_WITHDRAWN,
        )

        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get("/api/me/interests/received/").data, [])
        self.assertTrue(
            AdminAuditLog.objects.filter(metadata__event_type="interest_withdrawn").exists()
        )

    def test_admin_renewal_defaults_to_180_days_and_is_audited(self):
        admin = CustomUser.objects.create_user(
            username="renew-admin",
            password="password123",
            email="renew-admin@example.com",
            first_name="Renew",
            last_name="Admin",
            is_admin_user=True,
        )
        AdminUser.objects.create(user=admin, employee_id="RENEW-ADMIN")
        self.owner.visibility_expires_at = timezone.now() - timedelta(days=4)
        self.owner.renewal_pending = True
        self.owner.save(update_fields=["visibility_expires_at", "renewal_pending"])
        self.client.force_authenticate(admin)

        response = self.client.post(f"/api/admin/renew-user/{self.owner.pk}/", {}, format="json")
        self.assertEqual(response.status_code, 200)
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.renewal_pending)
        self.assertLessEqual(
            abs((self.owner.visibility_expires_at - (timezone.now() + timedelta(days=180))).total_seconds()),
            2,
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(self.owner.pk),
                metadata__event_type="profile_renewed",
            ).exists()
        )

    def test_admin_photo_moderation_lists_owner_and_moderates_pending_upload(self):
        admin = CustomUser.objects.create_user(
            username="photo-admin",
            password="password123",
            email="photo-admin@example.com",
            first_name="Photo",
            last_name="Admin",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="PHOTO-ADMIN")
        group = AdminGroup.objects.create(
            name="Photo approver",
            permissions=["photos.approve"],
        )
        admin_profile.groups.add(group)
        photo = UserPhoto.objects.create(
            user=self.owner,
            image_url="https://example.com/moderation.jpg",
            public_id="moderation-photo",
        )
        self.client.force_authenticate(admin)

        response = self.client.get("/api/admin/photos/pending/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["image_url"], photo.image_url)
        self.assertEqual(response.data[0]["user_full_name"], "Profile Owner")
        self.assertEqual(response.data[0]["user_email"], self.owner.email)

        response = self.client.post(
            f"/api/admin/photos/{photo.pk}/moderate/",
            {"action": "approve"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        photo.refresh_from_db()
        self.assertEqual(photo.moderation_status, "approved")
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(photo.pk),
                metadata__event_type="profile_photo_approved",
            ).exists()
        )

        response = self.client.get("/api/admin/photos/pending/?status=approved")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["id"], photo.pk)

    def test_initial_profile_photos_are_reviewed_with_profile_not_content_queue(self):
        admin = CustomUser.objects.create_user(
            username="verification-admin",
            password="password123",
            email="verification-admin@example.com",
            first_name="Verification",
            last_name="Admin",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="VERIFY-ADMIN")
        verify_group = AdminGroup.objects.create(
            name="Profile reviewers",
            permissions=["verifications.view", "verifications.approve"],
        )
        admin_profile.groups.add(verify_group)
        candidate = CustomUser.objects.create_user(
            username="new-candidate",
            password="password123",
            first_name="New",
            last_name="Candidate",
            email="new-candidate@example.com",
            gender="female",
            date_of_birth=date(1995, 1, 1),
        )
        IDProof.objects.create(
            user=candidate,
            public_id="matrimony_id_proofs/candidate-id",
        )
        selected = UserPhoto.objects.create(
            user=candidate,
            image_url="https://example.com/selected.jpg",
            public_id="selected",
            is_profile_pic=True,
        )
        unselected = UserPhoto.objects.create(
            user=candidate,
            image_url="https://example.com/unselected.jpg",
            public_id="unselected",
        )
        self.client.force_authenticate(admin)

        response = self.client.get("/api/admin/photos/pending/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

        response = self.client.get("/api/admin/pending-verifications/")
        self.assertEqual(response.status_code, 200)
        candidate_data = next(item for item in response.data if item["id"] == candidate.pk)
        self.assertEqual(
            set(candidate_data["profile_photos"]),
            {selected.image_url, unselected.image_url},
        )

        response = self.client.post(
            f"/api/admin/verify-user/{candidate.pk}/",
            {
                "action": "approve",
                "approved_photos": [selected.image_url],
                "first_name": "Reviewed",
                "address": "Reviewed by staff",
                "weight": "",
                "time_of_birth": "",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        candidate.refresh_from_db()
        selected.refresh_from_db()
        self.assertTrue(candidate.is_verified)
        self.assertEqual(candidate.first_name, "Reviewed")
        self.assertEqual(candidate.address, "Reviewed by staff")
        self.assertIsNone(candidate.weight)
        self.assertIsNone(candidate.time_of_birth)
        self.assertEqual(selected.moderation_status, "approved")
        self.assertFalse(UserPhoto.objects.filter(pk=unselected.pk).exists())
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(selected.pk),
                metadata__event_type="profile_photo_approved",
            ).exists()
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(unselected.pk),
                metadata__event_type="profile_photo_rejected",
            ).exists()
        )
        self.assertTrue(
            IDProof.objects.filter(
                user=candidate,
                public_id="matrimony_id_proofs/candidate-id",
            ).exists()
        )

        response = self.client.post(
            f"/api/admin/verify-user/{candidate.pk}/",
            {"action": "approve", "approved_photos": [selected.image_url]},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(UserPhoto.objects.filter(pk=selected.pk).exists())

        updated_photo = UserPhoto.objects.create(
            user=candidate,
            image_url="https://example.com/updated.jpg",
            public_id="updated",
        )
        response = self.client.get("/api/admin/photos/pending/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["id"] for item in response.data], [updated_photo.pk])

    def test_admin_audit_view_defaults_to_profile_milestones(self):
        admin = CustomUser.objects.create_user(
            username="log-admin",
            password="password123",
            email="log-admin@example.com",
            first_name="Log",
            last_name="Admin",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="LOG-ADMIN")
        group = AdminGroup.objects.create(
            name="Audit viewer",
            permissions=["audit_logs.view"],
        )
        admin_profile.groups.add(group)
        AdminAuditLog.objects.create(
            action="view",
            resource_type="profile",
            resource_id=str(self.owner.pk),
            metadata={"event_type": "profile_view", "actor_type": "participant"},
        )
        AdminAuditLog.objects.create(
            action="view",
            resource_type="admin_users",
            resource_id="",
            metadata={"method": "GET"},
        )

        self.client.force_authenticate(admin)
        response = self.client.get("/api/admin/audit-logs/")
        self.assertEqual(response.status_code, 200)
        default_logs = (
            response.data.get("results", [])
            if isinstance(response.data, dict)
            else response.data
        )
        self.assertEqual(len(default_logs), 1)

        response = self.client.get("/api/admin/audit-logs/?scope=all")
        self.assertEqual(response.status_code, 200)
        all_logs = (
            response.data.get("results", [])
            if isinstance(response.data, dict)
            else response.data
        )
        self.assertEqual(len(all_logs), 2)
