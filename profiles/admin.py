from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.utils import timezone
from django.http import HttpResponse
from datetime import timedelta

from .models import CustomUser, UserPhoto, IDProof
from .audit import log_admin_action


class UserPhotoInline(admin.TabularInline):
    model = UserPhoto
    extra = 1
    fields = ("image_url", "is_profile_pic", "uploaded_at")
    readonly_fields = ("uploaded_at",)


class IDProofInline(admin.TabularInline):
    model = IDProof
    extra = 0
    fields = ("public_id", "image_url", "uploaded_at")
    readonly_fields = ("uploaded_at",)


class CustomUserAdmin(UserAdmin):
    fieldsets = (
        (None, {"fields": ("username", "password", "last_login")}),
        ("Personal Info", {
            "fields": (
                "first_name", "last_name", "email", "phone_number",
                "date_of_birth", "time_of_birth", "place_of_birth", "gender",
            ),
        }),
        ("Physical Attributes", {
            "fields": ("height", "weight", "complexion"),
        }),
        ("Socio-Cultural", {
            "fields": ("cast", "location", "address", "diet", "astrology", "drink"),
        }),
        ("Family", {
            "fields": (
                "mother_name", "father_name",
                "mother_contact", "father_contact",
            ),
        }),
        ("Professional", {
            "fields": ("education", "profession", "bio"),
        }),
        ("Preferences", {
            "fields": (
                "pref_age_min", "pref_age_max",
                "pref_location", "pref_cast", "preferences",
            ),
        }),
        ("Status & Visibility", {
            "fields": (
                "is_verified", "is_hidden",
                "visibility_expires_at", "renewal_pending",
            ),
        }),
        ("Permissions", {
            "fields": (
                "is_active", "is_staff", "is_superuser",
                "groups", "user_permissions",
            ),
        }),
    )

    add_fieldsets = (
        (None, {
            "classes": ("wide",),
            "fields": (
                "username", "password1", "password2",
                "first_name", "last_name", "email", "phone_number",
                "date_of_birth", "time_of_birth", "place_of_birth", "gender",
                "cast", "location", "is_verified",
            ),
        }),
        ("Physical Attributes", {
            "classes": ("collapse",),
            "fields": ("height", "weight", "complexion"),
        }),
        ("Family & Professional", {
            "classes": ("collapse",),
            "fields": (
                "mother_name", "father_name",
                "mother_contact", "father_contact",
                "education", "profession", "address",
            ),
        }),
        ("Preferences", {
            "classes": ("collapse",),
            "fields": (
                "pref_age_min", "pref_age_max",
                "pref_location", "pref_cast", "preferences",
            ),
        }),
    )

    list_display = (
        "username", "full_name_short", "gender", "age_short",
        "cast", "location", "phone_number", "is_verified",
        "is_hidden", "visibility_status", "renewal_pending",
    )
    list_display_links = ("username", "full_name_short")
    list_filter = (
        "gender", "is_verified", "is_hidden", "renewal_pending",
        "cast", "location", "is_staff", "is_superuser",
    )
    search_fields = (
        "username", "first_name", "last_name",
        "email", "phone_number", "location", "cast",
    )
    ordering = ("-date_joined",)
    inlines = [UserPhotoInline, IDProofInline]

    def full_name_short(self, obj):
        return f"{obj.first_name} {obj.last_name}".strip() or obj.username
    full_name_short.short_description = "Full Name"

    def age_short(self, obj):
        return obj.age or "-"
    age_short.short_description = "Age"

    def visibility_status(self, obj):
        if not obj.is_verified:
            return "Not Verified"
        if obj.visibility_expires_at is None:
            return "No Expiry"
        delta = obj.visibility_expires_at - timezone.now()
        if delta.days < 0:
            return f"EXPIRED {abs(delta.days)}d"
        if delta.days < 30:
            return f"{delta.days}d left"
        return f"{delta.days}d left"
    visibility_status.short_description = "Visibility"
    visibility_status.admin_order_field = "visibility_expires_at"

    @admin.action(description="Renew visibility by 1 year for selected users")
    def renew_visibility_1yr(self, request, queryset):
        for user in queryset:
            expiry = user.renew_visibility(days=365)
            log_admin_action(
                request, "update", "renewal", user.pk,
                resource_repr=f"{user.username} ({user.email or user.username})",
                changes={"renewed_days": 365, "new_expiry": expiry.isoformat()},
                metadata={
                    "participant": user.email or user.username,
                    "event_type": "profile_renewed",
                },
            )
        self.message_user(request, f"Visibility renewed for {queryset.count()} user(s).")

    @admin.action(description="Renew visibility by 6 months for selected users")
    def renew_visibility_6mo(self, request, queryset):
        for user in queryset:
            expiry = user.renew_visibility(days=180)
            log_admin_action(
                request, "update", "renewal", user.pk,
                resource_repr=f"{user.username} ({user.email or user.username})",
                changes={"renewed_days": 180, "new_expiry": expiry.isoformat()},
                metadata={
                    "participant": user.email or user.username,
                    "event_type": "profile_renewed",
                },
            )
        self.message_user(request, f"Visibility renewed for {queryset.count()} user(s).")

    @admin.action(description="Flag selected users as renewal pending")
    def flag_renewal_pending(self, request, queryset):
        updated = queryset.update(renewal_pending=True)
        self.message_user(request, f"{updated} user(s) flagged as renewal pending.")

    @admin.action(description="Clear renewal pending flag for selected users")
    def clear_renewal_pending(self, request, queryset):
        updated = queryset.update(renewal_pending=False)
        self.message_user(request, f"{updated} user(s) cleared renewal pending flag.")

    @admin.action(description="Approve (verify) selected users")
    def approve_users(self, request, queryset):
        for user in queryset:
            user.is_verified = True
            user.visibility_expires_at = timezone.now() + timedelta(days=180)
            user.renewal_pending = False
            user.save()
            log_admin_action(
                request, "update", "verification", user.pk,
                resource_repr=f"{user.username} ({user.email or user.username})",
                changes={"verification": "approved"},
                metadata={
                    "participant": user.email or user.username,
                    "event_type": "profile_approved",
                },
            )
        self.message_user(request, f"{queryset.count()} user(s) approved.")

    @admin.action(description="Hide selected users from search")
    def hide_users(self, request, queryset):
        users = list(queryset)
        for user in users:
            if not user.is_hidden:
                user.is_hidden = True
                user.save(update_fields=["is_hidden"])
                log_admin_action(
                    request, "update", "profile", user.pk,
                    resource_repr=f"{user.username} ({user.email or user.username})",
                    changes={"visible": {"from": True, "to": False}},
                    metadata={
                        "participant": user.email or user.username,
                        "event_type": "profile_visibility_changed",
                    },
                )
        self.message_user(request, f"{len(users)} user(s) hidden.")

    @admin.action(description="Unhide selected users")
    def unhide_users(self, request, queryset):
        users = list(queryset)
        for user in users:
            if user.is_hidden:
                user.is_hidden = False
                user.save(update_fields=["is_hidden"])
                log_admin_action(
                    request, "update", "profile", user.pk,
                    resource_repr=f"{user.username} ({user.email or user.username})",
                    changes={"visible": {"from": False, "to": True}},
                    metadata={
                        "participant": user.email or user.username,
                        "event_type": "profile_visibility_changed",
                    },
                )
        self.message_user(request, f"{len(users)} user(s) unhidden.")

    @admin.action(description="Download PDF summary of selected users")
    def export_pdf(self, request, queryset):
        from io import BytesIO
        from reportlab.lib.pagesize import A4
        from reportlab.lib import colors
        from reportlab.lib.units import inch
        from reportlab.platypus import (
            SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
        )
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle

        buffer = BytesIO()
        doc = SimpleDocTemplate(
            buffer, pagesize=A4, title="Matrimony User Summary",
            leftMargin=0.5*inch, rightMargin=0.5*inch,
            topMargin=0.5*inch, bottomMargin=0.5*inch,
        )

        styles = getSampleStyleSheet()
        styles.add(ParagraphStyle(
            name="SmallCaption", parent=styles["Normal"],
            fontSize=8, leading=10, alignment=1,
        ))

        elements = []
        elements.append(Paragraph("Matrimony User Summary", styles["Title"]))
        elements.append(Paragraph(
            f"Generated: {timezone.now().strftime('%Y-%m-%d %H:%M')}", styles["Normal"]
        ))
        elements.append(Spacer(1, 0.3*inch))

        users = list(queryset)
        cols = 3
        card_w = (A4[0] - inch) / cols - 10

        for i in range(0, len(users), cols):
            row_users = users[i:i+cols]
            cells = []

            for user in row_users:
                photo = user.photos.filter(is_profile_pic=True).first()
                pic_label = "[Profile Pic]" if photo else "[No Photo]"
                pic_bg = colors.lightblue if photo else colors.beige

                pic_block = Table(
                    [[pic_label], [user.username]],
                    colWidths=[120], rowHeights=[100, 20],
                )
                pic_block.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (0, 0), pic_bg),
                    ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                    ("FONTSIZE", (0, 0), (-1, -1), 8),
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ]))

                dob = user.date_of_birth.strftime("%d-%m-%Y") if user.date_of_birth else "-"
                contact = user.phone_number or "-"
                location = user.location or "-"

                info_rows = [
                    [Paragraph(f"<b>{user.first_name} {user.last_name}</b>",
                               ParagraphStyle("N", parent=styles["Normal"],
                                             fontSize=10, leading=12, alignment=1))],
                    [Paragraph(f"DOB: {dob}", styles["SmallCaption"])],
                    [Paragraph(f"Contact: {contact}", styles["SmallCaption"])],
                    [Paragraph(f"Location: {location}", styles["SmallCaption"])],
                    [Paragraph(f"BSS ID: <b>{user.username}</b>",
                               ParagraphStyle("B", parent=styles["SmallCaption"],
                                             textColor=colors.red))],
                ]
                info_table = Table(info_rows, colWidths=[120])
                info_table.setStyle(TableStyle([
                    ("TOPPADDING", (0, 0), (-1, -1), 2),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                ]))

                card = Table([[pic_block], [info_table]], colWidths=[130])
                card.setStyle(TableStyle([
                    ("BOX", (0, 0), (-1, -1), 1, colors.grey),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.whitesmoke),
                ]))
                cells.append(card)

            while len(cells) < cols:
                cells.append("")

            row_table = Table([cells], colWidths=[card_w+10]*len(cells))
            row_table.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]))
            elements.append(row_table)
            elements.append(Spacer(1, 0.2*inch))

        doc.build(elements)
        buffer.seek(0)
        response = HttpResponse(buffer.read(), content_type="application/pdf")
        response["Content-Disposition"] = "attachment; filename=matrimony_users_summary.pdf"
        return response

    actions = [
        "renew_visibility_1yr",
        "renew_visibility_6mo",
        "flag_renewal_pending",
        "clear_renewal_pending",
        "approve_users",
        "hide_users",
        "unhide_users",
        "export_pdf",
    ]

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        initial.setdefault("is_verified", True)
        return initial


admin.site.register(CustomUser, CustomUserAdmin)
admin.site.register(UserPhoto)
admin.site.register(IDProof)
