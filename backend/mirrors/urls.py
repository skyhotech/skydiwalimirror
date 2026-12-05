from django.contrib.auth import views as auth_views
from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("mirrors", views.MirrorViewSet, basename="admin-mirror")
router.register("customers", views.CustomerViewSet, basename="admin-customer")
router.register("branches", views.BranchViewSet, basename="admin-branch")
router.register("spin-items", views.SpinItemViewSet, basename="admin-spin-item")

api_urlpatterns = [
    path("spin-items/<slug:slug>/image/<str:filename>/", views.spin_item_image, name="spin-item-image"),
    path("mirrors/", views.PublicMirrorList.as_view(), name="public-mirrors"),
    path("mirrors/stream/", views.mirror_stream, name="public-mirrors-stream"),
    path("mirrors/version/", views.PublicMirrorVersion.as_view(), name="public-mirrors-version"),
    path("customers/", views.CustomerUpload.as_view(), name="customer-upload"),
    path("customers/register/", views.CustomerRegister.as_view(), name="customer-register"),
    path("customers/link/<str:token>/", views.CustomerLink.as_view(), name="customer-link"),
    path("customers/link/<str:token>/qr/", views.customer_link_qr, name="customer-link-qr"),
    path("customers/spin/", views.CustomerSpin.as_view(), name="customer-spin"),
    path("manager/branches/", views.ManagerBranches.as_view(), name="manager-branches"),
    path("customers/terms/", views.CustomerTerms.as_view(), name="customer-terms"),
    path("customers/review/", views.CustomerReview.as_view(), name="customer-review"),
    path("live/", views.LivePing.as_view(), name="live-ping"),
    path("client-error/", views.ClientError.as_view(), name="client-error"),
    path("customers/instagram-proof/", views.CustomerProof.as_view(), {"kind": "instagram"}, name="customer-instagram-proof"),
    path("customers/more-proof/", views.CustomerProof.as_view(), {"kind": "more"}, name="customer-more-proof"),
    path("customers/whatsapp-proof/", views.CustomerProof.as_view(), {"kind": "whatsapp"}, name="customer-whatsapp-proof"),
    path("customers/follow-proof/", views.CustomerProof.as_view(), {"kind": "follow"}, name="customer-follow-proof"),
    path("customers/wa_poster1-proof/", views.CustomerProof.as_view(), {"kind": "wa_poster1"}, name="customer-wa-poster1-proof"),
    path("customers/wa_poster2-proof/", views.CustomerProof.as_view(), {"kind": "wa_poster2"}, name="customer-wa-poster2-proof"),
    path("customers/wa_poster3-proof/", views.CustomerProof.as_view(), {"kind": "wa_poster3"}, name="customer-wa-poster3-proof"),
    path("customers/ig_poster1-proof/", views.CustomerProof.as_view(), {"kind": "ig_poster1"}, name="customer-ig-poster1-proof"),
    path("customers/ig_poster2-proof/", views.CustomerProof.as_view(), {"kind": "ig_poster2"}, name="customer-ig-poster2-proof"),
    path("customers/ig_poster3-proof/", views.CustomerProof.as_view(), {"kind": "ig_poster3"}, name="customer-ig-poster3-proof"),
    path("admin/customers/<int:pk>/whatsapp-verify/", views.verify_proof, {"kind": "whatsapp"}, name="admin-whatsapp-verify"),
    path("admin/customers/<int:pk>/follow-verify/", views.verify_proof, {"kind": "follow"}, name="admin-follow-verify"),
    path("admin/customers/<int:pk>/instagram-verify/", views.verify_proof, {"kind": "instagram"}, name="admin-instagram-verify"),
    path("admin/customers/<int:pk>/more-verify/", views.verify_proof, {"kind": "more"}, name="admin-more-verify"),
    path("customers/profile/", views.CustomerProfile.as_view(), name="customer-profile"),
    path("customers/event/", views.CustomerEventView.as_view(), name="customer-event"),
    path("manager/sent/", views.ManagerSent.as_view(), name="manager-sent"),
    path("manager/scan/", views.ManagerScan.as_view(), name="manager-scan"),
    path("manager/check/", views.ManagerCheck.as_view(), name="manager-check"),
    path("branches/<slug:slug>/", views.PublicBranch.as_view(), name="public-branch"),
    path("admin/stats/", views.stats, name="admin-stats"),
    path("admin/analytics/", views.analytics, name="admin-analytics"),
    path("admin/verifications/", views.verifications, name="admin-verifications"),
    path("admin/activity/", views.activity_feed, name="admin-activity"),
    path("admin/diagnostics/clear/", views.clear_client_errors, name="admin-diagnostics-clear"),
    path("admin/server/", views.server_status, name="admin-server"),
    path("admin/rejections/", views.rejections, name="admin-rejections"),
    path("admin/sharers/<str:platform>/", views.sharers, name="admin-sharers"),
    path("admin/rejections/<int:pk>/approve/", views.approve_rejection, name="admin-rejection-approve"),
    path("admin/rejections/<int:pk>/dismiss/", views.dismiss_rejection, name="admin-rejection-dismiss"),
    path("admin/backup.sql", views.database_backup, name="admin-backup"),
    path("admin/backup-full.tar", views.full_backup, name="admin-backup-full"),
    path("admin/", include(router.urls)),
]

dashboard_urlpatterns = [
    path("", views.dashboard, name="mirror-dashboard"),
    path("login/", views.LockoutLoginView.as_view(), name="mirror-login"),
    path("logout/", auth_views.LogoutView.as_view(next_page="mirror-login"), name="mirror-logout"),
]
