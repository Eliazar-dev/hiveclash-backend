"""Certificate PNG rendering (Pillow + QR code) and issuance helpers."""
import io
import os

import qrcode
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.conf import settings
from PIL import Image, ImageDraw, ImageFont

from .models import Certificate, Registration
from .scoring import build_leaderboard

W, H = 1600, 1000
CREAM = (250, 246, 239)
INK = (23, 23, 43)
VIOLET = (124, 92, 255)
CYAN = (6, 195, 255)
GRAY = (110, 104, 90)

_FONT_CANDIDATES = [
    ("DejaVuSans-Bold.ttf", "DejaVuSans.ttf"),
    ("arialbd.ttf", "arial.ttf"),
]
_FONT_DIRS = [
    "/usr/share/fonts/truetype/dejavu",
    "/usr/share/fonts/truetype/liberation",
    "/usr/share/fonts",
    "C:/Windows/Fonts",
    "C:/Windows/Fonts",
]
_font_cache = {}


def _font(size, bold=False):
    key = (size, bold)
    if key in _font_cache:
        return _font_cache[key]
    names = _FONT_CANDIDATES[0] if bold else _FONT_CANDIDATES[1]
    if isinstance(names, str):
        names = (names,)
    font = None
    for d in _FONT_DIRS:
        for n in names:
            p = os.path.join(d, n)
            if os.path.exists(p):
                try:
                    font = ImageFont.truetype(p, size)
                    break
                except OSError:
                    pass
        if font:
            break
    if font is None:
        font = ImageFont.load_default()
    _font_cache[key] = font
    return font


def _center(draw, y, text, font, fill):
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    draw.text(((W - w) / 2, y), text, font=font, fill=fill)


def _wrap(draw, text, font, max_w):
    words, lines, cur = text.split(), [], ""
    for word in words:
        trial = f"{cur} {word}".strip()
        if draw.textlength(trial, font=font) <= max_w:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def render_certificate(cert):
    img = Image.new("RGB", (W, H), CREAM)
    d = ImageDraw.Draw(img)

    # border + accent bars
    d.rectangle([24, 24, W - 24, H - 24], outline=(216, 204, 180), width=3)
    d.rectangle([24, 24, W - 24, 64], fill=VIOLET)
    d.rectangle([24, H - 64, W - 24, H - 24], fill=VIOLET)

    _center(d, 34, "HIVECLASH", _font(26, True), (255, 255, 255))
    _center(d, 128, "CERTIFICATE OF ACHIEVEMENT", _font(52, True), INK)
    _center(d, 205, "This certifies that", _font(26), GRAY)

    name = cert.holder_name
    name_font = _font(72, True)
    lines = _wrap(d, name, name_font, W - 300)
    y = 255
    for line in lines[:2]:
        _center(d, y, line, name_font, VIOLET)
        y += 84
    _center(d, y + 8, f"placed #{cert.rank} in", _font(30), GRAY)
    _center(d, y + 52, cert.contest.title.upper(), _font(40, True), INK)
    _center(d, y + 112, f"Issued {cert.issued_at.strftime('%d %B %Y')} · Code. Clash. Climb the hive.", _font(22), GRAY)

    # QR code -> public verification page
    verify_url = f"{settings.FRONTEND_URL}/verify/{cert.code}"
    qr = qrcode.QRCode(border=1, box_size=10)
    qr.add_data(verify_url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#17172b", back_color="white").convert("RGB")
    qr_img = qr_img.resize((180, 180), Image.NEAREST)
    img.paste(qr_img, (W - 250, H - 300))
    _center(d, H - 96, "Scan to verify", _font(20, True), GRAY)

    d.line([(W // 2 - 260, y + 190), (W // 2 + 260, y + 190)], fill=(216, 204, 180), width=2)
    _center(d, y + 205, "Techive IT Solutions · HiveClash", _font(22, True), VIOLET)

    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def certificate_payload(cert):
    return {
        "code": str(cert.code),
        "holder_name": cert.holder_name,
        "rank": cert.rank,
        "contest": cert.contest.slug,
        "contest_title": cert.contest.title,
        "issued_at": cert.issued_at.isoformat(),
        "verify_url": f"{settings.FRONTEND_URL}/verify/{cert.code}",
        "image_url": f"/api/certificates/{cert.code}/image/",
    }


def issue_certificates(contest, top=3):
    """Issue certificates for the top `top` prize-eligible leaderboard rows.
    Idempotent per (registration, rank). Returns the list of certificates."""
    rows = [r for r in build_leaderboard(contest, include_reg_ids=True) if r["prize_eligible"]][:top]
    regs = {r.id: r for r in Registration.objects.filter(id__in=[i for row in rows for i in row["_reg_ids"]]).select_related("user", "team", "contest")}
    certs = []
    for row in rows:
        rep = _representative_reg(row, regs)
        if rep is None:
            continue
        cert, created = Certificate.objects.get_or_create(
            registration=rep, rank=row["rank"],
            defaults={
                "contest": contest,
                "holder_name": row["name"][:160],
            },
        )
        if created or not cert.image_path:
            png = render_certificate(cert)
            path = f"certificates/{cert.code}.png"
            saved = default_storage.save(path, ContentFile(png))
            cert.image_path = saved
            cert.save(update_fields=["image_path"])
        certs.append(cert)
    return certs


def _representative_reg(row, regs):
    ids = row.get("_reg_ids") or []
    if not ids:
        return None
    if row.get("is_team"):
        # prefer the team captain's registration
        for rid in ids:
            r = regs.get(rid)
            if r and r.team and r.team.captain_id == r.user_id:
                return r
    return regs.get(ids[0])
