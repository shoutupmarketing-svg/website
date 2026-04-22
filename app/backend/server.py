Now let me create all files in parallel.
Action: file_editor create /app/backend/server.py --file-text "from fastapi import FastAPI, APIRouter, HTTPException, Request, Response, Cookie
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
from pathlib import Path
from pydantic import BaseModel, Field, EmailStr
from typing import Optional, List
import uuid
import httpx
from datetime import datetime, timezone, timedelta
import resend

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# MongoDB
mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]

# Resend
resend.api_key = os.environ.get('RESEND_API_KEY', '')
CONTACT_EMAIL = os.environ.get('CONTACT_EMAIL', 'info@shoutup.in')
FROM_EMAIL = os.environ.get('FROM_EMAIL', 'onboarding@resend.dev')

app = FastAPI()
api_router = APIRouter(prefix=\"/api\")


# ============= Models =============
class User(BaseModel):
    user_id: str
    email: str
    name: str
    picture: Optional[str] = None
    created_at: datetime


class ContactCreate(BaseModel):
    name: str
    email: EmailStr
    company: Optional[str] = \"\"
    phone: Optional[str] = \"\"
    message: str
    budget: Optional[str] = \"\"


class ContactOut(BaseModel):
    id: str
    name: str
    email: str
    company: Optional[str]
    phone: Optional[str]
    message: str
    budget: Optional[str]
    created_at: datetime


class LeadCalcSave(BaseModel):
    daily_spend: int
    duration_days: int
    expected_volume: int
    total_investment: float
    email: Optional[EmailStr] = None


# ============= Auth helpers =============
async def get_current_user(request: Request) -> Optional[dict]:
    token = request.cookies.get(\"session_token\")
    if not token:
        auth = request.headers.get(\"Authorization\", \"\")
        if auth.startswith(\"Bearer \"):
            token = auth[7:]
    if not token:
        return None

    session = await db.user_sessions.find_one({\"session_token\": token}, {\"_id\": 0})
    if not session:
        return None

    expires_at = session.get(\"expires_at\")
    if isinstance(expires_at, str):
        expires_at = datetime.fromisoformat(expires_at)
    if expires_at and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at and expires_at < datetime.now(timezone.utc):
        return None

    user = await db.users.find_one({\"user_id\": session[\"user_id\"]}, {\"_id\": 0})
    return user


# ============= Routes =============
@api_router.get(\"/\")
async def root():
    return {\"message\": \"SHOUTUP API online\", \"status\": \"nominal\"}


# ---------- AUTH ----------
@api_router.post(\"/auth/session\")
async def auth_session(request: Request, response: Response):
    body = await request.json()
    session_id = body.get(\"session_id\")
    if not session_id:
        raise HTTPException(status_code=400, detail=\"session_id required\")

    async with httpx.AsyncClient(timeout=15.0) as hc:
        r = await hc.get(
            \"https://demobackend.emergentagent.com/auth/v1/env/oauth/session-data\",
            headers={\"X-Session-ID\": session_id},
        )
    if r.status_code != 200:
        raise HTTPException(status_code=401, detail=\"Invalid session\")

    data = r.json()
    email = data[\"email\"]
    name = data.get(\"name\", email.split(\"@\")[0])
    picture = data.get(\"picture\")
    session_token = data[\"session_token\"]

    # Upsert user
    existing = await db.users.find_one({\"email\": email}, {\"_id\": 0})
    if existing:
        user_id = existing[\"user_id\"]
        await db.users.update_one(
            {\"user_id\": user_id},
            {\"$set\": {\"name\": name, \"picture\": picture}},
        )
    else:
        user_id = f\"user_{uuid.uuid4().hex[:12]}\"
        await db.users.insert_one({
            \"user_id\": user_id,
            \"email\": email,
            \"name\": name,
            \"picture\": picture,
            \"created_at\": datetime.now(timezone.utc).isoformat(),
        })

    expires_at = datetime.now(timezone.utc) + timedelta(days=7)
    await db.user_sessions.insert_one({
        \"user_id\": user_id,
        \"session_token\": session_token,
        \"expires_at\": expires_at.isoformat(),
        \"created_at\": datetime.now(timezone.utc).isoformat(),
    })

    response.set_cookie(
        key=\"session_token\",
        value=session_token,
        httponly=True,
        secure=True,
        samesite=\"none\",
        path=\"/\",
        max_age=7 * 24 * 60 * 60,
    )

    return {
        \"user_id\": user_id,
        \"email\": email,
        \"name\": name,
        \"picture\": picture,
    }


@api_router.get(\"/auth/me\")
async def auth_me(request: Request):
    user = await get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail=\"Not authenticated\")
    created = user.get(\"created_at\")
    if isinstance(created, str):
        try:
            created = datetime.fromisoformat(created)
        except Exception:
            created = datetime.now(timezone.utc)
    return {
        \"user_id\": user[\"user_id\"],
        \"email\": user[\"email\"],
        \"name\": user[\"name\"],
        \"picture\": user.get(\"picture\"),
        \"created_at\": created,
    }


@api_router.post(\"/auth/logout\")
async def auth_logout(request: Request, response: Response):
    token = request.cookies.get(\"session_token\")
    if token:
        await db.user_sessions.delete_one({\"session_token\": token})
    response.delete_cookie(\"session_token\", path=\"/\")
    return {\"ok\": True}


# ---------- CONTACT ----------
@api_router.post(\"/contact\")
async def create_contact(payload: ContactCreate):
    doc_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    doc = {
        \"id\": doc_id,
        \"name\": payload.name,
        \"email\": payload.email,
        \"company\": payload.company,
        \"phone\": payload.phone,
        \"message\": payload.message,
        \"budget\": payload.budget,
        \"created_at\": now.isoformat(),
        \"email_sent\": False,
    }
    await db.contacts.insert_one(doc)

    # Send email via Resend
    email_sent = False
    try:
        html = f\"\"\"
        <div style=\"font-family:Manrope,Arial,sans-serif;background:#050505;color:#fafafa;padding:32px;border-radius:16px\">
          <h2 style=\"color:#FF6B00;margin:0 0 16px\">New SHOUTUP Lead</h2>
          <p style=\"color:#a3a3a3;margin:0 0 24px\">A fresh enquiry just landed.</p>
          <table style=\"width:100%;border-collapse:collapse;color:#fafafa\">
            <tr><td style=\"padding:8px;color:#737373;text-transform:uppercase;font-size:12px\">Name</td><td style=\"padding:8px\">{payload.name}</td></tr>
            <tr><td style=\"padding:8px;color:#737373;text-transform:uppercase;font-size:12px\">Email</td><td style=\"padding:8px\">{payload.email}</td></tr>
            <tr><td style=\"padding:8px;color:#737373;text-transform:uppercase;font-size:12px\">Phone</td><td style=\"padding:8px\">{payload.phone or '-'}</td></tr>
            <tr><td style=\"padding:8px;color:#737373;text-transform:uppercase;font-size:12px\">Company</td><td style=\"padding:8px\">{payload.company or '-'}</td></tr>
            <tr><td style=\"padding:8px;color:#737373;text-transform:uppercase;font-size:12px\">Budget</td><td style=\"padding:8px\">{payload.budget or '-'}</td></tr>
            <tr><td style=\"padding:8px;color:#737373;text-transform:uppercase;font-size:12px;vertical-align:top\">Message</td><td style=\"padding:8px;white-space:pre-wrap\">{payload.message}</td></tr>
          </table>
          <p style=\"color:#737373;font-size:12px;margin-top:24px\">Received at {now.strftime('%Y-%m-%d %H:%M UTC')}</p>
        </div>
        \"\"\"
        params = {
            \"from\": f\"SHOUTUP Leads <{FROM_EMAIL}>\",
            \"to\": [CONTACT_EMAIL],
            \"reply_to\": payload.email,
            \"subject\": f\"New Lead: {payload.name} — {payload.company or 'SHOUTUP'}\",
            \"html\": html,
        }
        resend.Emails.send(params)
        email_sent = True
        await db.contacts.update_one({\"id\": doc_id}, {\"$set\": {\"email_sent\": True}})
    except Exception as e:
        logging.error(f\"Resend email failed: {e}\")

    return {\"id\": doc_id, \"email_sent\": email_sent, \"message\": \"Received\"}


@api_router.get(\"/contacts\", response_model=List[ContactOut])
async def list_contacts(request: Request):
    user = await get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail=\"Not authenticated\")
    items = await db.contacts.find({}, {\"_id\": 0}).sort(\"created_at\", -1).to_list(500)
    for it in items:
        if isinstance(it.get(\"created_at\"), str):
            try:
                it[\"created_at\"] = datetime.fromisoformat(it[\"created_at\"])
            except Exception:
                it[\"created_at\"] = datetime.now(timezone.utc)
    return items


# ---------- ROI CALC SAVE ----------
@api_router.post(\"/leads/projection\")
async def save_projection(payload: LeadCalcSave):
    doc = {
        \"id\": str(uuid.uuid4()),
        \"daily_spend\": payload.daily_spend,
        \"duration_days\": payload.duration_days,
        \"expected_volume\": payload.expected_volume,
        \"total_investment\": payload.total_investment,
        \"email\": payload.email,
        \"created_at\": datetime.now(timezone.utc).isoformat(),
    }
    await db.projections.insert_one(doc)
    return {\"id\": doc[\"id\"], \"saved\": True}


# ---------- STATS ----------
@api_router.get(\"/stats/public\")
async def stats_public():
    total_contacts = await db.contacts.count_documents({})
    return {
        \"leads_per_month\": 1402 + total_contacts,
        \"avg_roas\": 5.8,
        \"elite_partners\": 50 + (total_contacts // 5),
    }


app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=[\"*\"],
    allow_headers=[\"*\"],
)

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


@app.on_event(\"shutdown\")
async def shutdown_db_client():
    client.close()
"
Observation: Overwrite successful: /app/backend/server.py