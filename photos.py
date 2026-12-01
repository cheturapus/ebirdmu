"""
Reads the capture time and GPS information from photo files (JPEG and HEIC).

Only the photo's own EXIF metadata is used. File-system dates (Finder's
"Created"/"Modified") are deliberately ignored: AirDrop and time zone settings
can make them wrong, while EXIF "Date Time Original" is the phone's local clock
at the moment the photo was taken -- the same local time eBird uses.
"""

import os
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Tuple

from PIL import Image

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIF_AVAILABLE = True
except ImportError:  # pillow-heif not installed
    HEIF_AVAILABLE = False

PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".heic", ".heif"}

# EXIF tag numbers
_EXIF_IFD = 0x8769
_GPS_IFD = 0x8825
_DATETIME_ORIGINAL = 0x9003
_DATETIME_DIGITIZED = 0x9004
_GPS_LAT_REF, _GPS_LAT, _GPS_LON_REF, _GPS_LON = 1, 2, 3, 4
_GPS_H_POSITIONING_ERROR = 31   # the photo's own estimate of GPS error, in metres


@dataclass
class PhotoInfo:
    path: str
    taken: Optional[datetime] = None
    gps: Optional[Tuple[float, float]] = None   # (lat, lon)
    accuracy_m: Optional[float] = None          # GPS horizontal error, if the phone recorded it
    problem: str = ""                           # non-empty => couldn't use this photo

    @property
    def name(self) -> str:
        return os.path.basename(self.path)


def _parse_exif_datetime(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("ascii", errors="ignore")
    value = str(value).strip().strip("\x00")
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _dms_to_degrees(dms, ref) -> Optional[float]:
    try:
        d, m, s = (float(x) for x in dms)
    except (TypeError, ValueError):
        return None
    deg = d + m / 60.0 + s / 3600.0
    if isinstance(ref, bytes):
        ref = ref.decode("ascii", errors="ignore")
    if str(ref).strip().upper() in ("S", "W"):
        deg = -deg
    return deg


def read_photo(path: str) -> PhotoInfo:
    info = PhotoInfo(path=path)

    ext = os.path.splitext(path)[1].lower()
    if ext in (".heic", ".heif") and not HEIF_AVAILABLE:
        info.problem = "HEIC photo but pillow-heif isn't installed (run: pip3 install pillow-heif)"
        return info

    try:
        with Image.open(path) as im:
            exif = im.getexif()
            exif_ifd = exif.get_ifd(_EXIF_IFD) if exif else {}
            gps_ifd = exif.get_ifd(_GPS_IFD) if exif else {}
    except Exception as e:  # unreadable / corrupt / unsupported
        info.problem = f"couldn't read file: {e}"
        return info

    taken = _parse_exif_datetime(exif_ifd.get(_DATETIME_ORIGINAL)) \
        or _parse_exif_datetime(exif_ifd.get(_DATETIME_DIGITIZED))
    if taken is None:
        info.problem = "no capture time in EXIF (edited/exported/screenshot?)"
        return info
    info.taken = taken

    # GPS is optional: a photo without it can still match by time
    if gps_ifd:
        lat = _dms_to_degrees(gps_ifd.get(_GPS_LAT), gps_ifd.get(_GPS_LAT_REF))
        lon = _dms_to_degrees(gps_ifd.get(_GPS_LON), gps_ifd.get(_GPS_LON_REF))
        if lat is not None and lon is not None and not (lat == 0 and lon == 0):
            info.gps = (lat, lon)
            err = gps_ifd.get(_GPS_H_POSITIONING_ERROR)
            try:
                info.accuracy_m = float(err) if err is not None else None
            except (TypeError, ValueError):
                info.accuracy_m = None
    return info


def scan_folder(folder: str, recursive: bool = False) -> List[str]:
    """Paths of photo files in a folder (ignores hidden files such as ._IMG_1.jpg)."""
    paths = []
    if recursive:
        for root, _dirs, files in os.walk(folder):
            for f in files:
                paths.append(os.path.join(root, f))
    else:
        for f in os.listdir(folder):
            paths.append(os.path.join(folder, f))
    keep = [p for p in paths
            if os.path.isfile(p)
            and not os.path.basename(p).startswith(".")
            and os.path.splitext(p)[1].lower() in PHOTO_EXTENSIONS]
    return sorted(keep)


# --- preparing photos for eBird's uploader ---------------------------------------
# eBird's media uploader accepts JPEG, PNG and TIFF images (not HEIC), so iPhone
# HEIC photos are converted to JPEG copies first. The original is never touched.

UPLOAD_OK_EXTENSIONS = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}


def prepare_for_upload(path: str, out_dir: str):
    """
    Returns (path_to_upload, note). JPEG/PNG/TIFF are used as they are.
    HEIC/HEIF are converted to a high-quality JPEG copy in out_dir, with the
    EXIF data (capture time, GPS) kept and the rotation baked into the pixels.
    """
    from PIL import ImageOps

    ext = os.path.splitext(path)[1].lower()
    if ext in UPLOAD_OK_EXTENSIONS:
        return path, ""
    if ext not in (".heic", ".heif"):
        raise ValueError(f"{os.path.basename(path)}: eBird's uploader doesn't accept {ext} files")
    if not HEIF_AVAILABLE:
        raise RuntimeError("HEIC photo but pillow-heif isn't installed (run: python3 -m pip install pillow-heif)")

    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, os.path.splitext(os.path.basename(path))[0] + ".jpg")
    with Image.open(path) as im:
        im.load()
        upright = ImageOps.exif_transpose(im)      # bake any rotation into the pixels; orientation tag becomes 1
        exif = upright.getexif()
        kwargs = {"quality": 95, "subsampling": 0}
        if len(exif):
            kwargs["exif"] = exif
        upright.convert("RGB").save(out, "JPEG", **kwargs)
    return out, "converted HEIC to JPEG (capture time and GPS kept)"
