"""Branded transactional emails for HiveClash."""
from django.conf import settings
from django.core.mail import send_mail

BRAND = "HiveClash"
TAGLINE = "Code. Clash. Climb the hive."
PRIMARY = "#7C3AED"
ACCENT = "#EC4899"


def _shell(title, body_html):
    return f"""<!DOCTYPE html>
<html><body style="margin:0;padding:0;background:#f5f1e8;font-family:Segoe UI,Arial,sans-serif;">
  <div style="max-width:560px;margin:24px auto;background:#fffdf7;border-radius:14px;overflow:hidden;border:1px solid #e8ddc8;">
    <div style="background:linear-gradient(135deg,{PRIMARY},{ACCENT});padding:22px 28px;">
      <div style="color:#fff;font-size:22px;font-weight:800;letter-spacing:-0.5px;">{BRAND}</div>
      <div style="color:rgba(255,255,255,0.85);font-size:12px;margin-top:2px;">{TAGLINE}</div>
    </div>
    <div style="padding:28px;">
      <h2 style="margin:0 0 14px;color:#2a2118;font-size:18px;">{title}</h2>
      {body_html}
    </div>
    <div style="padding:16px 28px;border-top:1px solid #eee4cf;color:#9a8b74;font-size:12px;">
      {BRAND} by Techive IT Solutions &middot; You received this because you have an account.
    </div>
  </div>
</body></html>"""


def send_branded(subject, title, body_html, to):
    text = f"{BRAND}: {title}\n\n{subject}\n\n{TAGLINE}"
    send_mail(
        subject=f"{BRAND} — {subject}",
        message=text,
        html_message=_shell(title, body_html),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[to],
        fail_silently=False,
    )


def send_otp_email(email, code):
    body = f"""
      <p style="color:#4a4033;font-size:15px;line-height:1.6;">
        Use this code to verify your email address. It expires in <strong>15 minutes</strong>.
      </p>
      <div style="text-align:center;margin:22px 0;">
        <span style="display:inline-block;background:#f5f1e8;border:1px dashed {PRIMARY};border-radius:10px;
                     padding:14px 34px;font-size:30px;font-weight:800;letter-spacing:8px;color:{PRIMARY};">
          {code}
        </span>
      </div>
      <p style="color:#8a7d68;font-size:13px;">If you didn't request this, you can ignore this email.</p>
    """
    send_branded("Verify your email", "Email verification", body, [email])


def send_registration_email(user, contest, track, paid):
    body = f"""
      <p style="color:#4a4033;font-size:15px;line-height:1.6;">
        You're registered for <strong>{contest.title}</strong>
        ({"paid entry" if paid else "payment pending"}, {track} track).
      </p>
      <p style="color:#4a4033;font-size:15px;line-height:1.6;">
        Contest runs <strong>{contest.starts_at.strftime("%d %b %Y, %H:%M UTC")}</strong> →
        <strong>{contest.ends_at.strftime("%d %b %Y, %H:%M UTC")}</strong>.
        {"Head to the contest page and join the room when it starts." if paid else "Complete your payment from the contest page to unlock your spot."}
      </p>
      <p style="margin-top:18px;">
        <a href="{settings.FRONTEND_URL}/c/{contest.slug}" style="display:inline-block;background:{PRIMARY};color:#fff;
           text-decoration:none;padding:11px 22px;border-radius:9px;font-weight:600;">
          Open contest page
        </a>
      </p>
    """
    send_branded(
        "You're registered!" if paid else "Registration received",
        f"Registered for {contest.title}",
        body,
        [user.email],
    )


def send_receipt_email(registration, payment):
    body = f"""
      <p style="color:#4a4033;font-size:15px;line-height:1.6;">
        Payment confirmed — thank you for entering <strong>{registration.contest.title}</strong>.
      </p>
      <table style="width:100%;border-collapse:collapse;margin:14px 0;font-size:14px;">
        <tr><td style="padding:6px 0;color:#8a7d68;">Amount</td><td style="text-align:right;font-weight:700;">KES {payment.amount_kes}</td></tr>
        <tr><td style="padding:6px 0;color:#8a7d68;">Reference</td><td style="text-align:right;font-family:monospace;font-size:13px;">{payment.reference}</td></tr>
        <tr><td style="padding:6px 0;color:#8a7d68;">Track</td><td style="text-align:right;">{registration.get_track_display()}</td></tr>
      </table>
      <p style="color:#4a4033;font-size:15px;line-height:1.6;">
        Contest: <strong>{registration.contest.starts_at.strftime("%d %b %Y, %H:%M UTC")}</strong>.
        See you in the room — good luck!
      </p>
    """
    send_branded("Payment confirmed", f"Receipt — {registration.contest.title}", body, [registration.user.email])


def send_welcome_email(user):
    body = f"""
      <p style="color:#4a4033;font-size:15px;line-height:1.6;">
        Welcome to the hive, <strong>{user.get_full_name() or user.username}</strong>!
        Your account is ready — browse open contests and enter your first clash.
      </p>
      <p style="margin-top:18px;">
        <a href="{settings.FRONTEND_URL}/contests" style="display:inline-block;background:{PRIMARY};color:#fff;
           text-decoration:none;padding:11px 22px;border-radius:9px;font-weight:600;">
          Browse contests
        </a>
      </p>
    """
    send_branded("Welcome aboard!", "Welcome to HiveClash", body, [user.email])
