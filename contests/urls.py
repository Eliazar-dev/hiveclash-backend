from django.urls import path
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from . import staff_views as sv
from . import views as v

urlpatterns = [
    # auth (login with username = email)
    path("auth/register/", v.RegisterAccount.as_view()),
    path("auth/token/", TokenObtainPairView.as_view()),
    path("auth/token/refresh/", TokenRefreshView.as_view()),
    path("auth/me/", v.Me.as_view()),
    path("auth/google/", v.GoogleLogin.as_view()),
    path("auth/verify-otp/", v.VerifyOTP.as_view()),
    path("auth/resend-otp/", v.ResendOTP.as_view()),
    path("auth/profile/", v.ProfileView.as_view()),
    # contests
    path("contests/", v.ContestList.as_view()),
    path("contests/<slug:slug>/", v.ContestDetail.as_view()),
    path("contests/<slug:slug>/register/", v.ContestRegisterView.as_view()),
    path("contests/<slug:slug>/pay/", v.ContestPayView.as_view()),
    path("contests/<slug:slug>/me/", v.ContestMe.as_view()),
    path("contests/<slug:slug>/appeal/", v.ContestAppealView.as_view()),
    path("track/", v.TrackVisit.as_view()),
    path("certificates/<uuid:code>/", v.CertificateVerify.as_view()),
    path("certificates/<uuid:code>/image/", v.CertificateImage.as_view()),
    path("contests/<slug:slug>/problems/", v.ProblemList.as_view()),
    path("contests/<slug:slug>/problems/<int:pid>/submit/", v.SubmitView.as_view()),
    path("contests/<slug:slug>/problems/<int:pid>/run/", v.RunSamplesView.as_view()),
    path("contests/<slug:slug>/problems/<int:pid>/hints/<int:hid>/unlock/", v.HintUnlockView.as_view()),
    path("contests/<slug:slug>/submissions/", v.MySubmissions.as_view()),
    path("contests/<slug:slug>/submissions/<int:sid>/", v.SubmissionDetail.as_view()),
    path("contests/<slug:slug>/leaderboard/", v.LeaderboardView.as_view()),
    path("contests/<slug:slug>/proctor/events/", v.ProctorEventView.as_view()),
    path("contests/<slug:slug>/proctor/heartbeat/", v.ProctorHeartbeatView.as_view()),
    path("contests/<slug:slug>/proctor/chunks/presign/", v.ProctorChunkPresignView.as_view()),
    path("contests/<slug:slug>/proctor/chunks/", v.RecordingChunkView.as_view()),
    path("staff/contests/<slug:slug>/flags/", v.StaffFlagsView.as_view()),
    path("staff/contests/<slug:slug>/chunks/<int:cid>/", v.StaffChunkUrlView.as_view()),
    # React admin API
    path("staff/stats/", sv.StaffStats.as_view()),
    path("staff/contests/", sv.StaffContests.as_view()),
    path("staff/contests/<slug:slug>/", sv.StaffContestDetail.as_view()),
    path("staff/contests/<slug:slug>/problems/", sv.StaffProblems.as_view()),
    path("staff/problems/<int:pid>/", sv.StaffProblemDetail.as_view()),
    path("staff/registrations/", sv.StaffRegistrations.as_view()),
    path("staff/registrations/<uuid:uid>/", sv.StaffRegistrationAction.as_view()),
    path("staff/registrations/<uuid:uid>/chunks/", sv.StaffRegistrationChunks.as_view()),
    path("staff/contests/<slug:slug>/review/", sv.StaffContestReview.as_view()),
    path("staff/registrations/<uuid:uid>/review/", sv.StaffRegistrationReview.as_view()),
    path("staff/users/", sv.StaffUsers.as_view()),
    path("staff/submissions/", sv.StaffSubmissions.as_view()),
    path("staff/payments/", sv.StaffPayments.as_view()),
    path("staff/teams/", sv.StaffTeams.as_view()),
    path("staff/visits/", sv.StaffVisits.as_view()),
    path("staff/contests/<slug:slug>/certificates/", sv.StaffCertificates.as_view()),
    path("staff/contests/<slug:slug>/similarity/", sv.StaffSimilarity.as_view()),
    path("staff/contests/<slug:slug>/finalists/", sv.StaffFinalists.as_view()),
    # payments
    path("payments/verify/", v.PaymentVerify.as_view()),
    path("payments/simulate/", v.PaymentSimulate.as_view()),
    path("payments/webhook/paystack/", v.PaystackWebhook.as_view()),
]
