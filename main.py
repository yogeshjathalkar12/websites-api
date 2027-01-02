import logging

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

# --- 1. IMPORT YOUR VENTURES ---
# raptor.utility/ is the set of heavy-compute tools (8 original + the AI
# Content Suite added after) -- each imported and mounted below.
from raptor.raptor_router import router as raptor_router
from raptor.relay_router import router as raptor_relay_router
from raptor.search_router import router as raptor_search_router
from raptor.audit.router import router as audit_router
from raptor.utility.chronos_router import router as chronos_router
from raptor.utility.kmeans_router import router as kmeans_router
from raptor.utility.diagnostic_router import router as diagnostic_router
from raptor.utility.montecarlo_router import router as montecarlo_router
from raptor.utility.resolver_router import router as resolver_router
from raptor.utility.spintax_router import router as spintax_router
from raptor.utility.threader_router import router as threader_router
from raptor.utility.vad_router import router as vad_router
from raptor.utility.video_router import router as video_router
from raptor.ai_integration.content_router import router as content_router
from raptor.email.router import router as email_router
from raptor.email.pc_steps import router as pc_steps_router
from raptor.email.away import router as mail_away_router
from raptor.telephony.router import router as telephony_router
from raptor.whatsapp.router import router as whatsapp_router
from raptor.sms.router import router as sms_router
from raptor.playground.router import router as playground_router
from raptor.crm.automations_router import router as automations_router
from raptor.chat_alerts import router as chat_alerts_router
from raptor.crm.quote_mail_router import router as quote_mail_router
from raptor.plan_checkout import router as plan_checkout_router
from raptor.data_lookup import router as data_lookup_router
from raptor.crm.calendar_router import router as calendar_router
from raptor.crm.public_api_router import router as crm_public_api_router
from raptor.crm.booking_mail_router import router as booking_mail_router
from raptor.cloud_sync.router import router as cloud_sync_router
from raptor.billing_router import router as billing_router
from raptor.team_router import router as team_router
from raptor.connections.router import router as connections_router
from raptor.connections.hooks import router as connection_hooks_router
from raptor.tick import router as tick_router
from raptor.push import router as push_router

# Initialize the main API hub
app = FastAPI(title="Websites Central API")

# --- 2. CORS POLICY (Crucial for GitHub Pages frontend) ---
# NOTE: allow_origins=["*"] together with allow_credentials=True is
# invalid per the CORS spec -- browsers will reject/ignore credentialed
# requests against a wildcard origin. Your auth currently uses Bearer
# tokens in headers (not cookies), so this wasn't actively breaking
# anything, but it's tightened here to your real domains so it stays
# correct if cookie-based auth is ever added, and so no arbitrary site
# can make credentialed requests against this API.
#
# Confirmed setup: site is hosted on GitHub Pages
# (yogeshjathalkar12.github.io) with shoonyaorigins.com mapped on top
# as a custom domain. Both URLs can serve the same content unless
# GitHub's "Enforce HTTPS"/custom-domain-only redirect fully blocks
# the .github.io URL, so both are allowed here to be safe.
ALLOWED_ORIGINS = [
    "https://shoonyaorigins.com",
    "https://www.shoonyaorigins.com",
    "https://yogeshjathalkar12.github.io",
    # Add your local dev origin here while testing, e.g.:
    # "http://127.0.0.1:5500",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- 2b. CATCH-ALL FOR UNHANDLED EXCEPTIONS ---
# FastAPI/Starlette gotcha: CORSMiddleware only attaches CORS headers to
# responses that come back through normal request handling (a route return,
# or a raised HTTPException). A raw, *unhandled* exception is caught by
# Starlette's ServerErrorMiddleware, which sits OUTSIDE CORSMiddleware in
# the stack - so its fallback 500 never gets CORS headers. The browser then
# blocks the frontend from reading it and reports a generic "Failed to
# fetch" / network error, hiding the real 500 and its message completely
# (this is exactly what happened with the AI Content Suite's /keys route:
# real 500 on the wire, CORS-blocked before JS ever saw it).
# Registering this handler ourselves means we build and return the response
# directly, so we control its headers regardless of where in the stack it's
# invoked from - no unhandled exception can produce a CORS-less response.
logger = logging.getLogger("uvicorn.error")


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
    origin = request.headers.get("origin")
    headers = {}
    if origin in ALLOWED_ORIGINS:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Credentials"] = "true"
        headers["Vary"] = "Origin"
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal server error: {exc}"},
        headers=headers,
    )


# --- 3. BASE SERVER ROUTE ---
@app.get("/")
def read_root():
    return {"status": "online", "message": "Central API Hub is running!"}

# --- 4. CONNECT YOUR VENTURE FOLDERS ---
# raptor_router keeps its existing top-level prefix (verify-email,
# generate-tracker, track, campaign-opens all still live at /api/raptor/...
# exactly as before -- nothing about the tracker/verifier URLs changes).
#
# The 8 utility tools each get their own sub-prefix under /api/raptor/,
# matching their file/folder location (raptor/utility/<tool>_router.py) so
# routes read as e.g. POST /api/raptor/kmeans/cluster,
# GET /api/raptor/chronos/scheduled, etc.
app.include_router(raptor_router, prefix="/api/raptor", tags=["Raptor"])
# Raptor mobile relay (see raptor/relay_router.py) - a WebSocket pairing/
# forwarding service so the Raptor mobile app can start a live-coached
# call from anywhere, not just the desktop's own Wi-Fi. Reachable at
# wss://<this-host>/api/raptor/relay/{client_id}. Never decodes audio or
# touches the desktop's local DNA/Pattern data - pure connectivity.
app.include_router(raptor_relay_router, prefix="/api/raptor", tags=["Raptor - Mobile Relay"])
# Web search for the desktop app (the SerpAPI key stays on the server): GET /api/raptor/search?query=... with the user's Supabase token.
app.include_router(raptor_search_router, prefix="/api/raptor/search", tags=["Raptor - Search"])
# Company Audit: a report on a company's website, domain, email set-up and visibility (raptor/audit/); every finding is measured and shows how to verify it.
app.include_router(data_lookup_router, prefix="/api/raptor/data", tags=["Raptor - Data lookups"])
app.include_router(audit_router, prefix="/api/raptor/audit", tags=["Raptor - Company Audit"])
app.include_router(chat_alerts_router, prefix="/api/raptor/chat", tags=["Raptor - Slack and Teams"])
app.include_router(quote_mail_router, prefix="/api/raptor/quote-mail", tags=["Raptor - Quote email"])
app.include_router(plan_checkout_router, prefix="/api/raptor/plan-checkout", tags=["Raptor - Buy a plan"])
app.include_router(chronos_router, prefix="/api/raptor/chronos", tags=["Raptor - Chronos"])
app.include_router(diagnostic_router, prefix="/api/raptor/diagnostic", tags=["Raptor - Deliverability Diagnostics"])
app.include_router(kmeans_router, prefix="/api/raptor/kmeans", tags=["Raptor - K-Means"])
app.include_router(montecarlo_router, prefix="/api/raptor/montecarlo", tags=["Raptor - Monte Carlo"])
app.include_router(resolver_router, prefix="/api/raptor/resolver", tags=["Raptor - IP Resolver"])
app.include_router(spintax_router, prefix="/api/raptor/spintax", tags=["Raptor - Spintax"])
app.include_router(threader_router, prefix="/api/raptor/threader", tags=["Raptor - IMAP Threader"])
app.include_router(vad_router, prefix="/api/raptor/vad", tags=["Raptor - Call VAD"])
app.include_router(video_router, prefix="/api/raptor/video", tags=["Raptor - Video Compressor"])
app.include_router(content_router, prefix="/api/raptor/content", tags=["Raptor - AI Content Suite"])
app.include_router(pc_steps_router, prefix="/api/raptor/email", tags=["Raptor - Email Automation"])
app.include_router(mail_away_router, prefix="/api/raptor/email", tags=["Raptor - Email Automation"])
app.include_router(email_router, prefix="/api/raptor/email", tags=["Raptor - Email Automation"])
app.include_router(telephony_router, prefix="/api/raptor/telephony", tags=["Raptor - Phone provider calls"])
app.include_router(whatsapp_router, prefix="/api/raptor/whatsapp", tags=["Raptor - WhatsApp Automation"])
app.include_router(sms_router, prefix="/api/raptor/sms", tags=["Raptor - SMS"])
app.include_router(playground_router, prefix="/api/raptor/playground", tags=["Raptor - AI Playground"])
app.include_router(team_router, prefix="/api/raptor/team", tags=["Raptor - Team"])
app.include_router(connections_router, prefix="/api/raptor/connections", tags=["Raptor - Connections"])
app.include_router(connection_hooks_router, prefix="/api/raptor/hooks", tags=["Raptor - Connection hooks"])

# crm/automations_router.py is a cron-driven background worker, not a
# normal user-facing tool -- it's guarded by X-Automation-Secret (see
# AUTOMATION_CRON_SECRET in raptor/crm/automations_router.py), not a user
# JWT, so it deliberately sits outside the get_current_user/deduct_credit
# pattern the other routers use.
#
# Mounted at /api/automations (top-level, NOT /api/raptor/automations) to
# match the setup instructions already written into crm/index.html's
# developer-setup comment block -- that comment is what you (or anyone
# else on this project) will actually read when wiring the cron job, so
# the backend matches it rather than the other way around.
# Point your scheduler at POST /api/automations/run.
#
# Two more cron-only endpoints now share this same X-Automation-Secret
# pattern and need the same scheduler hitting them every 1-3 minutes —
# this is what actually paces email/WhatsApp sends over time, since both
# routers process one small batch per call rather than blocking a thread:
#   POST /api/raptor/email/tick
#   POST /api/raptor/whatsapp/tick
app.include_router(automations_router, prefix="/api/automations", tags=["Raptor - CRM Automations"])
# ONE scheduler entry for all of the above and the CRM's WhatsApp / text queues (raptor/tick.py; the repository's raptor-tick workflow calls it).
app.include_router(tick_router, prefix="/api/raptor", tags=["Raptor - Scheduled run"])
app.include_router(push_router, prefix="/api/raptor", tags=["Raptor - Phone alerts"])
# A person's meetings and tasks for Google Calendar / Outlook; the secret is in the address (calendar services send no sign-in).
app.include_router(calendar_router, prefix="/api/raptor/calendar", tags=["Raptor - CRM Calendar"])
# The CRM API for other programs, with the keys an owner or admin makes in the CRM.
app.include_router(crm_public_api_router, prefix="/api/raptor/v1", tags=["Raptor - CRM API"])
# Booking emails from Raptor's own address (needs RESEND_API_KEY or RAPTOR_SYSTEM_RESEND_API_KEY).
app.include_router(booking_mail_router, prefix="/api/raptor/booking-mail", tags=["Raptor - CRM Booking Emails"])

# Google / Microsoft mail and calendar sync. Closed unless CLOUD_SYNC_OPEN=1 and the provider keys are set.
app.include_router(cloud_sync_router, prefix="/api/raptor/cloud-sync", tags=["Raptor - Mail and Calendar Sync"])

# billing_router.py -- Razorpay Standard Checkout (create-order / verify-payment).
# Mounted at /api/billing, matching every other tool's /api/<name> pattern.
# Uses the same get_current_user JWT auth as the raptor tool routers.
# Needs RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET set in Render's Environment
# tab -- without them, /api/billing/status will report "not_configured".
app.include_router(billing_router, prefix="/api/billing", tags=["Billing"])