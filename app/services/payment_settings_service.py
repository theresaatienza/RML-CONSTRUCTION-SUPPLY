import base64
import io
import re
from PIL import Image, UnidentifiedImageError
from app.services.scheduling_service import get_delivery_setting

DEFAULT_PAYMENT_QR_PATH = "/static/images/gcash_qr.jpg"
DEFAULT_GCASH_ACCOUNT_NAME = "RE***A MO***A P."
QR_REMOVED_SENTINEL = "__NONE__"
MAX_QR_BYTES = 2 * 1024 * 1024  # 2 MB
ALLOWED_QR_FORMATS = {"PNG", "JPEG", "WEBP"}


def save_delivery_setting(conn, key, value):
    """Persist a key-value setting in delivery_settings (compatible with SQLite and PostgreSQL)."""
    conn.execute(
        """
        INSERT INTO delivery_settings (setting_key, setting_value)
        VALUES (?, ?)
        ON CONFLICT(setting_key) DO UPDATE SET setting_value = excluded.setting_value
        """,
        (str(key), str(value)),
    )


def get_payment_settings(conn):
    """Return normalized payment policies, GCash info, QR image URI, and method availability."""
    raw_qr = get_delivery_setting(conn, "payment_qr_image_url", DEFAULT_PAYMENT_QR_PATH)
    if raw_qr == QR_REMOVED_SENTINEL:
        qr_image_url = ""
    elif raw_qr:
        qr_image_url = raw_qr
    else:
        qr_image_url = DEFAULT_PAYMENT_QR_PATH

    return {
        "allow_partial_payment": get_delivery_setting(conn, "payment_allow_partial", "0") == "1",
        "show_qr_on_receipts": get_delivery_setting(conn, "payment_show_qr_on_receipts", "1") == "1",
        "gcash_account_name": get_delivery_setting(conn, "payment_gcash_account_name", DEFAULT_GCASH_ACCOUNT_NAME),
        "gcash_number": get_delivery_setting(conn, "payment_gcash_number", ""),
        "qr_image_url": qr_image_url,
        "has_qr_image": bool(qr_image_url),
        "cash_enabled": get_delivery_setting(conn, "payment_method_cash_enabled", "1") == "1",
        "qr_enabled": get_delivery_setting(conn, "payment_method_qr_enabled", "1") == "1",
    }


def validate_gcash_info(account_name, gcash_number):
    """Validate admin-entered GCash account name and public identifier/number."""
    name = (account_name or "").strip()
    number = (gcash_number or "").strip()
    if len(name) > 80:
        return False, "GCash Account Name must be 80 characters or fewer.", name, number
    if len(number) > 30:
        return False, "GCash Number or Public Identifier must be 30 characters or fewer.", name, number
    if number and not re.match(r"^[0-9+\-\s()]+$", number):
        return False, "GCash Number may contain digits, spaces, +, (), or - only.", name, number
    return True, None, name, number


def process_and_encode_qr_upload(file_storage):
    """
    Validate an uploaded QR image (PNG, JPEG, WebP; <= 2 MB; 100-2000 px per side),
    re-encode it cleanly with Pillow to strip metadata, and return a persistent data URI.
    """
    if not file_storage or not getattr(file_storage, "filename", ""):
        return False, "Please select a PNG, JPEG, or WebP image file to upload."

    raw_bytes = file_storage.read(MAX_QR_BYTES + 1)
    if not raw_bytes:
        return False, "Uploaded file is empty."
    if len(raw_bytes) > MAX_QR_BYTES:
        return False, "QR image exceeds the 2 MB maximum file size."

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            fmt = (img.format or "").upper()
            if fmt not in ALLOWED_QR_FORMATS:
                return False, "Unsupported image format. Please upload a PNG, JPEG, or WebP file."
            w, h = img.size
            if w < 100 or h < 100 or w > 2000 or h > 2000:
                return False, f"Image dimensions ({w}x{h} px) must be between 100 and 2000 pixels per side."

            # Re-encode cleanly to PNG (strips EXIF/metadata and guarantees safe browser rendering)
            clean_img = img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") else "RGB")
            buf = io.BytesIO()
            clean_img.save(buf, format="PNG", optimize=True)
            encoded = base64.b64encode(buf.getvalue()).decode("ascii")
            return True, f"data:image/png;base64,{encoded}"
    except (UnidentifiedImageError, OSError, ValueError):
        return False, "Invalid or corrupted image file. Please upload a valid PNG, JPEG, or WebP image."
