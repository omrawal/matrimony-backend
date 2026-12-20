import cloudinary.uploader
from cloudinary.exceptions import Error as CloudinaryError
import requests
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from profiles.id_proofs import cloudinary_public_id
from profiles.media_storage import save_local_id_proof
from profiles.models import IDProof, UserPhoto

class Command(BaseCommand):
    help = "Move existing public ID-proof assets to authenticated Cloudinary storage."

    def add_arguments(self, parser):
        parser.add_argument(
            "--execute",
            action="store_true",
            help="Upload proofs privately and invalidate their old public assets.",
        )

    def handle(self, *args, **options):
        cloud_config = cloudinary.config()
        if not cloud_config.cloud_name:
            raise CommandError("Cloudinary cloud name is required to migrate legacy proofs.")
        if not cloud_config.api_key or not cloud_config.api_secret:
            raise CommandError("Cloudinary API credentials are required to invalidate public proofs.")

        proofs = list(IDProof.objects.exclude(image_url="").order_by("pk"))
        if not proofs:
            self.stdout.write(self.style.SUCCESS("No legacy ID proofs require migration."))
            return

        sources = {}
        for proof in proofs:
            try:
                old_public_id = cloudinary_public_id(
                    proof.image_url,
                    cloud_config.cloud_name,
                )
            except ValueError as exc:
                raise CommandError(f"ID proof {proof.pk}: {exc}") from exc
            if UserPhoto.objects.filter(image_url=proof.image_url).exists():
                raise CommandError(
                    f"ID proof {proof.pk} shares its public URL with a profile photo; "
                    "separate the assets before migration."
                )
            source = sources.setdefault(
                proof.image_url,
                {"old_public_id": old_public_id, "private_public_id": ""},
            )
            if proof.public_id and not source["private_public_id"]:
                source["private_public_id"] = proof.public_id

        if not options["execute"]:
            self.stdout.write(
                f"{len(proofs)} ID proof record(s) across {len(sources)} public asset(s) "
                "are ready. Run again with --execute to migrate and invalidate them."
            )
            return

        for image_url, source in sources.items():
            old_public_id = source["old_public_id"]
            if settings.MEDIA_STORAGE == "local":
                try:
                    response = requests.get(image_url, timeout=(3, 30))
                except requests.RequestException as exc:
                    raise CommandError(
                        f"Could not download a legacy ID proof: {exc}"
                    ) from exc
                if not response.ok or not response.headers.get("Content-Type", "").startswith("image/"):
                    raise CommandError("Cloudinary did not return a valid ID-proof image.")
                upload = ContentFile(response.content, name="legacy-id-proof")
                new_public_id = save_local_id_proof(upload)
            else:
                try:
                    private_asset = cloudinary.uploader.upload(
                        image_url,
                        folder=settings.CLOUDINARY_ID_PROOF_FOLDER,
                        resource_type="image",
                        type="authenticated",
                        use_filename=False,
                        unique_filename=True,
                    )
                except CloudinaryError as exc:
                    raise CommandError(
                        f"Could not upload an ID proof privately: {exc}"
                    ) from exc

                new_public_id = private_asset.get("public_id")
                if not new_public_id:
                    raise CommandError(
                        "Cloudinary did not return a private asset identifier."
                    )

            with transaction.atomic():
                IDProof.objects.filter(image_url=image_url).update(
                    public_id=new_public_id
                )

            try:
                deletion = cloudinary.uploader.destroy(
                    old_public_id,
                    resource_type="image",
                    type="upload",
                    invalidate=True,
                )
            except CloudinaryError as exc:
                raise CommandError(
                    f"Private copy created, but public asset {old_public_id} could not "
                    f"be invalidated: {exc}"
                ) from exc
            if deletion.get("result") not in {"ok", "not found"}:
                raise CommandError(
                    f"Private copy created, but public asset {old_public_id} was not "
                    "deleted. Review Cloudinary and retry invalidation."
                )

            IDProof.objects.filter(image_url=image_url).update(image_url="")
            self.stdout.write(f"Migrated and invalidated public asset {old_public_id}.")

        self.stdout.write(self.style.SUCCESS(f"Migrated {len(proofs)} ID proof record(s)."))
