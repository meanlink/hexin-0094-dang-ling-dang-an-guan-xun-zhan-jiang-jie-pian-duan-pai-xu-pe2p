"""Auditable operation names and role access for the archive desk."""
from domain import archive, exhibition, listeners, playback, programme

ALL = ("viewer", "operator", "admin")
STAFF = ("operator", "admin")
ADMIN = ("admin",)
OPERATIONS = {
    "register-recording": (archive.register, STAFF),
    "stage-take": (archive.add_take, STAFF),
    "approve-take": (archive.approve, ADMIN),
    "withdraw-recording": (archive.retire, ADMIN),
    "live-recordings": (archive.catalogue, ALL),
    "schedule-tour": (exhibition.schedule, STAFF),
    "schedule-gallery": (exhibition.assign_gallery, STAFF),
    "publish-tour": (exhibition.publish, ADMIN),
    "close-tour": (exhibition.close, ADMIN),
    "announce-gallery-closure": (exhibition.interrupt, STAFF),
    "visitor-calendar": (exhibition.visitor_calendar, ALL),
    "tour-programme": (exhibition.describe, ALL),
    "set-listening-profile": (listeners.set_profile, STAFF),
    "withdraw-listening-consent": (listeners.revoke, STAFF),
    "consent-history": (listeners.consent_history, ADMIN),
    "upcoming-expirations": (listeners.upcoming_expirations, STAFF),
    "profile-status": (listeners.explain, STAFF),
    "preview-listening-queue": (programme.preview, ALL),
    "issue-listening-queue": (programme.build, STAFF),
    "offer-segment": (playback.offer, STAFF),
    "acknowledge-segment": (playback.acknowledge, STAFF),
    "return-player": (playback.return_player, STAFF),
    "device-summary": (playback.device_summary, STAFF),
    "playback-history": (playback.history, STAFF),
}
NO_REPLAY = {"live-recordings", "tour-programme", "profile-status", "preview-listening-queue",
             "offer-segment", "playback-history", "visitor-calendar",
             "consent-history", "upcoming-expirations", "device-summary"}
