import re
from urllib.parse import urlparse


VERSION_SEGMENT = re.compile(r"^v\d+$")


def cloudinary_public_id(image_url, cloud_name):
    parsed = urlparse(image_url)
    if parsed.hostname != "res.cloudinary.com":
        raise ValueError("ID-proof URL is not hosted on the Cloudinary delivery domain.")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 5 or parts[0] != cloud_name or parts[1:3] != ["image", "upload"]:
        raise ValueError("ID-proof URL is not a standard Cloudinary image upload URL.")

    version_index = next(
        (index for index, part in enumerate(parts[3:], start=3) if VERSION_SEGMENT.fullmatch(part)),
        None,
    )
    if version_index is None or version_index + 1 >= len(parts):
        raise ValueError("ID-proof URL does not contain a Cloudinary asset version.")

    public_id = "/".join(parts[version_index + 1:])
    return re.sub(r"\.[^./]+$", "", public_id)
