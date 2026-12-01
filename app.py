import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import tempfile
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

os.environ.setdefault("TF_ENABLE_ONEDNN_OPTS", "0")

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, send_from_directory, session
from flask_sqlalchemy import SQLAlchemy
from PIL import Image, ImageOps
from sqlalchemy import func, text
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename
import cv2
import numpy as np
import keras

# Load environment variables from .env before reading keys
load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
CONFIDENCE_LOCK_THRESHOLD = 0.65

# Initialize Flask
app = Flask(__name__)

BASE_DIR = Path(__file__).resolve().parent

# ==========================================================
# SECURITY / SESSIONS
# ==========================================================
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY") or os.urandom(32).hex()
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# ==========================================================
# DATABASE (Neon PostgreSQL)
# ==========================================================

DATABASE_URL = os.getenv("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is missing. Check your .env file.")

# Tell SQLAlchemy to use the psycopg (v3) driver.
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace(
        "postgresql://", "postgresql+psycopg://", 1
    )

app.config["SQLALCHEMY_DATABASE_URI"] = DATABASE_URL

# Neon pauses idle databases, so test each connection before using it.
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_pre_ping": True,
    "pool_recycle": 280,
}

db = SQLAlchemy(app)


class User(db.Model):
    """One registered EmotiScan account."""

    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    first_name = db.Column(db.String(60), nullable=False)
    last_name = db.Column(db.String(60), nullable=False)
    birthdate = db.Column(db.Date, nullable=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    username = db.Column(db.String(40), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    avatar = db.Column(db.LargeBinary, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    def to_dict(self):
        return {
            "id": self.id,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "username": self.username,
            "email": self.email,
            "birthdate": self.birthdate.isoformat() if self.birthdate else None,
            "member_since": self.created_at.strftime("%B %Y"),
            "created_at": self.created_at.isoformat(),
            "avatar_url": f"/api/users/{self.id}/avatar?t={int(time.time())}" if self.avatar else None,
        }


class Scan(db.Model):
    """One emotion analysis result, with a small copy of the photo."""

    __tablename__ = "scans"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    emotion = db.Column(db.String(20), nullable=False)
    score = db.Column(db.Float, nullable=False)
    reflection = db.Column(db.Text, nullable=True)
    image = db.Column(db.LargeBinary, nullable=False)   # JPEG thumbnail
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    def to_dict(self):
        return {
            "id": self.id,
            "emotion": self.emotion,
            "score": self.score,
            "reflection": self.reflection or "",
            "created_at": self.created_at.isoformat(),
            "image_url": f"/api/scans/{self.id}/image",
        }


class PasswordReset(db.Model):
    """One active password-reset request per user (OTP code + reset token)."""

    __tablename__ = "password_resets"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    code_hash = db.Column(db.String(64), nullable=True)      # hashed 6-digit code
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    attempts = db.Column(db.Integer, default=0, nullable=False)
    last_sent_at = db.Column(db.DateTime(timezone=True), nullable=False)
    token_hash = db.Column(db.String(64), nullable=True)     # hashed reset token
    token_expires_at = db.Column(db.DateTime(timezone=True), nullable=True)


# Create tables in Neon if missing and safely ensure the reflection column exists.
with app.app_context():
    db.create_all()
    db.session.execute(
        text("ALTER TABLE scans ADD COLUMN IF NOT EXISTS reflection TEXT;")
    )
    db.session.commit()

# ==========================================================
# OUR OWN EMOTION MODEL (trained in Google Colab)
# ==========================================================

MODEL_DIR = BASE_DIR / "model"

# Leave as None to use the newest .keras file in the model folder,
# or write the file name, for example "emotiscan_model_v3.keras".
MODEL_FILE = None

# Extra space kept around the detected face (0.1 = 10% of the face width).
FACE_MARGIN = 0.1

# Large photos are shrunk to this size (longest side) before face detection.
MAX_DETECT_SIZE = 1000

# Built-in OpenCV Haar Cascade face detector (replaces DeepFace).
FACE_CASCADE = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
)


def load_emotion_model():
    if MODEL_FILE:
        model_path = MODEL_DIR / MODEL_FILE
    else:
        keras_files = sorted(
            MODEL_DIR.glob("*.keras"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        if not keras_files:
            raise RuntimeError(f"No .keras model file found in {MODEL_DIR}")
        model_path = keras_files[0]

    print("EMOTISCAN MODEL FILE:", model_path.name)

    # compile=False: we only need predictions, not the training settings.
    model = keras.models.load_model(model_path, compile=False)

    # Emotion names, in the same order the model outputs them.
    with open(MODEL_DIR / "class_names.json") as file:
        class_names = json.load(file)

    # Image size the model was trained with.
    img_size = 160
    info_path = MODEL_DIR / "model_info.json"
    if info_path.exists():
        with open(info_path) as file:
            img_size = json.load(file).get("img_size", img_size)

    print("EMOTISCAN EMOTIONS:", class_names, "| IMAGE SIZE:", img_size)
    return model, class_names, img_size


# Load once when the server starts (not on every request).
emotion_model, CLASS_NAMES, IMG_SIZE = load_emotion_model()

# Re-balance disgust (2.25x training weight) vs angry (1.12x)
CLASS_BIAS = np.array(
    [
        1.15 if c == "angry" else (0.55 if c == "disgust" else 1.0)
        for c in CLASS_NAMES
    ],
    dtype="float32",
)

FALLBACK_REFLECTIONS = {
    "happy": "Your relaxed eyes and upward smile reflect a warm, positive mood.",
    "angry": "Tension around the brows and jaw suggests frustration—taking a slow breath can help reset.",
    "disgust": "A wrinkled nose bridge and raised upper lip point to strong distaste or discomfort.",
    "fear": "Widened eyes and raised brows signal alertness or unease—pause and ground yourself.",
    "neutral": "Calm, balanced facial features show a steady and composed state.",
    "sad": "Softened eyelids and downturned corners suggest heaviness or low energy right now.",
    "surprise": "Raised eyebrows and an open expression reflect a sudden, unexpected reaction.",
}


def read_photo_as_bgr(path):
    """Open the photo, fix phone rotation, and shrink very large photos."""
    with Image.open(path) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        rgb = np.array(img)

    bgr = np.ascontiguousarray(rgb[:, :, ::-1])   # OpenCV uses BGR order

    longest = max(bgr.shape[:2])
    if longest > MAX_DETECT_SIZE:
        scale = MAX_DETECT_SIZE / longest
        bgr = cv2.resize(bgr, None, fx=scale, fy=scale)

    return bgr


def crop_face(bgr):
    """Find the biggest face using OpenCV Haar Cascade and return it cropped."""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    faces = FACE_CASCADE.detectMultiScale(
        gray,
        scaleFactor=1.1,
        minNeighbors=5,
        minSize=(60, 60),
    )

    if len(faces) == 0:
        raise ValueError("Face could not be detected in the image.")

    x, y, w, h = max(faces, key=lambda f: f[2] * f[3])

    margin = int(FACE_MARGIN * w)
    top = max(y - margin, 0)
    bottom = min(y + h + margin, bgr.shape[0])
    left = max(x - margin, 0)
    right = min(x + w + margin, bgr.shape[1])

    return bgr[top:bottom, left:right]


def predict_emotion(face_bgr):
    """Return the model's calibrated probability (0 to 1) for every emotion."""
    rgb = cv2.cvtColor(face_bgr, cv2.COLOR_BGR2RGB)
    rgb = cv2.resize(rgb, (IMG_SIZE, IMG_SIZE), interpolation=cv2.INTER_LINEAR)
    face = rgb.astype("float32")

    # Average the prediction of the face and its mirror image (more stable).
    batch = np.stack([face, face[:, ::-1, :]])
    probs = emotion_model.predict(batch, verbose=0).mean(axis=0)
    probs = probs * CLASS_BIAS
    return probs / probs.sum()


def verify_and_reflect_with_ai(face_bgr, local_emotion, top_prob):
    """Lock confident local predictions; use Gemini Vision as tie-breaker on uncertain scans."""
    fallback_text = FALLBACK_REFLECTIONS.get(
        local_emotion, FALLBACK_REFLECTIONS["neutral"]
    )
    is_locked = top_prob >= CONFIDENCE_LOCK_THRESHOLD

    if not GEMINI_API_KEY:
        return local_emotion, fallback_text

    ok, buffer = cv2.imencode(
        ".jpg", face_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 85]
    )
    if not ok:
        return local_emotion, fallback_text

    img_b64 = base64.b64encode(buffer.tobytes()).decode("utf-8")

    if is_locked:
        prompt = (
            f"The user's facial expression has been confirmed as '{local_emotion}'. "
            f"Inspect the cropped face and write a warm, supportive 1-to-2 sentence reflection "
            f"describing the visible facial cue and a brief encouraging takeaway. "
            f"Keep the emotion strictly as '{local_emotion}'. "
            f"Do NOT mention percentages, scores, probabilities, or AI models."
        )
        allowed_emotions = [local_emotion]
    else:
        prompt = (
            f"Our primary vision model predicted '{local_emotion}' with low certainty. "
            f"Inspect the cropped face in the image and verify the true facial expression. "
            f"Choose the single best label strictly from: angry, disgust, fear, happy, neutral, sad, surprise. "
            f"Then write a warm, supportive 1-to-2 sentence reflection describing the visible facial cue "
            f"and a brief encouraging takeaway. "
            f"Do NOT mention percentages, scores, probabilities, or AI models."
        )
        allowed_emotions = [
            "angry",
            "disgust",
            "fear",
            "happy",
            "neutral",
            "sad",
            "surprise",
        ]

    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": img_b64,
                        }
                    },
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "emotion": {"type": "STRING", "enum": allowed_emotions},
                    "reflection": {"type": "STRING"},
                },
                "required": ["emotion", "reflection"],
            },
        },
    }

    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": GEMINI_API_KEY,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            raw_text = body["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(raw_text)

            verified_emotion = str(
                parsed.get("emotion", local_emotion)
            ).strip().lower()
            if is_locked or verified_emotion not in CLASS_NAMES:
                verified_emotion = local_emotion

            reflection = str(parsed.get("reflection", "")).strip() or (
                FALLBACK_REFLECTIONS.get(verified_emotion, fallback_text)
            )
            return verified_emotion, reflection
    except Exception as exc:
        print(f"AI verification fallback triggered: {exc}")
        return local_emotion, fallback_text


# ==========================================================
# SETTINGS
# ==========================================================

# Maximum image upload size: 10 MB
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024

# Allowed image formats
ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,30}$")
MIN_AGE = 13


def allowed_file(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


def make_thumbnail(path, max_size=400):
    """Shrink the photo to a small JPEG so it is cheap to store."""
    with Image.open(path) as img:
        img = ImageOps.exif_transpose(img)   # fix phone photo rotation
        img = img.convert("RGB")
        img.thumbnail((max_size, max_size))

        buffer = io.BytesIO()
        img.save(buffer, format="JPEG", quality=75)
        return buffer.getvalue()


def json_error(message, status=400):
    return jsonify({"success": False, "error": message}), status


def parse_birthdate(raw):
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def age_from(born):
    today = date.today()
    return today.year - born.year - (
        (today.month, today.day) < (born.month, born.day)
    )


# ==========================================================
# LOGIN HELPERS
# ==========================================================

def login_required(view):
    """Block the route unless the user is logged in."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return jsonify({"success": False, "error": "Please log in."}), 401
        return view(*args, **kwargs)
    return wrapped


def is_strong_password(password):
    return bool(
        len(password) >= 8
        and re.search(r"[A-Z]", password)
        and re.search(r"[a-z]", password)
        and re.search(r"\d", password)
        and re.search(r"[^A-Za-z0-9]", password)
    )


# ==========================================================
# FRONTEND FILES
# ==========================================================

# Homepage (login page)
@app.route("/")
def home():
    return send_from_directory(BASE_DIR, "index.html")


# Serve existing frontend files
@app.route("/<path:filename>")
def frontend_files(filename):
    allowed_extensions = {
        ".html", ".css", ".js", ".png", ".jpg",
        ".jpeg", ".webp", ".svg", ".ico"
    }

    file_path = BASE_DIR / filename
    if (
        file_path.is_file()
        and file_path.suffix.lower() in allowed_extensions
    ):
        return send_from_directory(BASE_DIR, filename)

    return jsonify({"error": "File not found"}), 404


# ==========================================================
# API ROUTES: ACCOUNTS
# ==========================================================

# Backend status
@app.route("/api/status")
def backend_status():
    return jsonify({
        "status": "running",
        "message": "EmotiScan backend is connected!"
    })


# Create a new account
@app.route("/api/register", methods=["POST"])
def register():
    data = request.get_json(silent=True) or {}

    first = (data.get("first_name") or "").strip()
    last = (data.get("last_name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    username = (data.get("username") or "").strip().lower()
    password = data.get("password") or ""

    if not (first and last and email and username and password):
        return jsonify({
            "success": False,
            "error": "Please fill in all required fields."
        }), 400

    if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({
            "success": False,
            "error": "Please enter a valid email address."
        }), 400

    if not is_strong_password(password):
        return jsonify({
            "success": False,
            "error": (
                "Password needs 8+ characters with uppercase, "
                "lowercase, a number and a special character."
            )
        }), 400

    # Birthdate must be sent as YYYY-MM-DD (convert it in register.js).
    birthdate = None
    if data.get("birthdate"):
        try:
            birthdate = date.fromisoformat(data["birthdate"])
        except ValueError:
            return jsonify({
                "success": False,
                "error": "Invalid birthdate."
            }), 400

        if birthdate >= date.today():
            return jsonify({
                "success": False,
                "error": "Birthdate must be in the past."
            }), 400

    if User.query.filter_by(username=username).first():
        return jsonify({
            "success": False,
            "error": "Username is already taken."
        }), 409

    if User.query.filter_by(email=email).first():
        return jsonify({
            "success": False,
            "error": "Email is already registered."
        }), 409

    user = User(
        first_name=first,
        last_name=last,
        birthdate=birthdate,
        email=email,
        username=username,
        password_hash=generate_password_hash(password),
    )
    db.session.add(user)
    db.session.commit()

    return jsonify({
        "success": True,
        "message": "Account created. You can log in now."
    }), 201


# Log in with username OR email
@app.route("/api/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}

    identifier = (data.get("username") or "").strip().lower()
    password = data.get("password") or ""

    user = User.query.filter(
        (User.username == identifier) | (User.email == identifier)
    ).first()

    if not user or not check_password_hash(user.password_hash, password):
        return jsonify({
            "success": False,
            "error": "Incorrect username or password."
        }), 401

    session.clear()
    session["user_id"] = user.id

    return jsonify({"success": True, "user": user.to_dict()})


# Log out
@app.route("/api/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"success": True})


# Current logged-in user (for Profile and the navbar)
@app.route("/api/me")
@login_required
def me():
    user = db.session.get(User, session["user_id"])

    if user is None:
        session.clear()
        return jsonify({"success": False, "error": "Please log in."}), 401

    return jsonify({"success": True, "user": user.to_dict()})


# ==========================================================
# API ROUTES: FORGOT PASSWORD (email OTP sent through Resend)
# ==========================================================

RESET_CODE_TTL = timedelta(minutes=10)     # how long the emailed code works
RESET_TOKEN_TTL = timedelta(minutes=10)    # time allowed to type the new password
RESEND_COOLDOWN_S = 60                     # matches the 60s countdown in the UI
MAX_CODE_ATTEMPTS = 5                      # wrong tries before the code is burned


def _hash_secret(value):
    """HMAC so codes/tokens are never stored in plain text."""
    return hmac.new(
        app.config["SECRET_KEY"].encode(), value.encode(), hashlib.sha256
    ).hexdigest()


def _cooldown_left(row):
    elapsed = (datetime.now(timezone.utc) - row.last_sent_at).total_seconds()
    return max(0, RESEND_COOLDOWN_S - int(elapsed))


def send_reset_email(to_email, code):
    """Send the OTP through Resend's HTTP API."""
    api_key = os.getenv("RESEND_API_KEY")
    if not api_key:
        print(f"[DEV] Password reset code for {to_email}: {code}")   # no key set
        return

    payload = {
        "from": os.getenv("MAIL_FROM", "EmotiScan <noreply@emotiscan.tryfitcheck.lol>"),
        "to": [to_email],
        "subject": "Your EmotiScan password reset code",
        "text": (
            f"Your verification code is {code}. It expires in 10 minutes. "
            "If you did not request this, you can ignore this email."
        ),
        "html": f"""
            <div style="font-family:Arial,sans-serif;max-width:420px;margin:auto">
              <h2>Reset your password</h2>
              <p>Your verification code is:</p>
              <h1 style="letter-spacing:8px">{code}</h1>
              <p>It expires in 10 minutes. If you did not request this,
                 you can ignore this email.</p>
            </div>""",
    }
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "EmotiScan/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"[MAIL] Resend accepted email to {to_email}: {resp.status} {resp.read().decode()}")
    except urllib.error.HTTPError as err:
        raise RuntimeError(f"Resend {err.code}: {err.read().decode()}")


def _send_reset_code(email):
    """Create/refresh the code and email it. Returns seconds until next resend."""
    user = User.query.filter(func.lower(User.email) == email).first()
    if user is None:
        print(f"[RESET] No account with email {email}, so nothing was sent.")
        return RESEND_COOLDOWN_S

    row = PasswordReset.query.filter_by(user_id=user.id).first()
    if row and _cooldown_left(row) > 0:
        print(f"[RESET] Cooldown active for {email}: {_cooldown_left(row)}s left, nothing sent.")
        return _cooldown_left(row)

    code = f"{secrets.randbelow(1_000_000):06d}"
    now = datetime.now(timezone.utc)

    if row is None:
        row = PasswordReset(user_id=user.id, expires_at=now, last_sent_at=now)
        db.session.add(row)

    row.code_hash = _hash_secret(f"{email}:{code}")
    row.expires_at = now + RESET_CODE_TTL
    row.attempts = 0
    row.last_sent_at = now
    row.token_hash = None
    row.token_expires_at = None
    db.session.commit()

    send_reset_email(user.email, code)
    return RESEND_COOLDOWN_S


# Screen 1 "Send Code"  and  Screen 2 "Resend Code"
@app.route("/api/forgot-password", methods=["POST"])
@app.route("/api/resend-code", methods=["POST"])
def forgot_password():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()

    if not EMAIL_RE.match(email):
        return json_error("Please enter a valid email address.", 400)

    try:
        resend_in = _send_reset_code(email)
    except Exception as error:
        db.session.rollback()
        print("Reset email error:", error)
        return json_error("Could not send the email. Please try again.", 500)

    return jsonify({
        "success": True,
        "message": "If that email is registered, a 6-digit code has been sent.",
        "resendIn": resend_in,
    })


# Screen 2 "Verify Code"
@app.route("/api/verify-code", methods=["POST"])
def verify_code():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    code = str(data.get("code") or "").strip()

    if not re.fullmatch(r"\d{6}", code):
        return json_error("Enter the 6-digit code.", 400)

    user = User.query.filter(func.lower(User.email) == email).first()
    row = PasswordReset.query.filter_by(user_id=user.id).first() if user else None
    now = datetime.now(timezone.utc)

    if row is None or not row.code_hash or now > row.expires_at:
        return json_error("Invalid or expired code.", 400)

    if row.attempts >= MAX_CODE_ATTEMPTS:
        db.session.delete(row)
        db.session.commit()
        return json_error("Too many attempts. Please request a new code.", 429)

    if not hmac.compare_digest(row.code_hash, _hash_secret(f"{email}:{code}")):
        row.attempts += 1
        db.session.commit()
        return json_error("Invalid or expired code.", 400)

    # Correct code: burn it and give back a short-lived, single-use reset token.
    reset_token = secrets.token_hex(32)
    row.code_hash = None
    row.token_hash = _hash_secret(reset_token)
    row.token_expires_at = now + RESET_TOKEN_TTL
    db.session.commit()

    return jsonify({
        "success": True,
        "message": "Code verified.",
        "resetToken": reset_token,
    })


# Screen 3 "Reset"
@app.route("/api/reset-password", methods=["POST"])
def reset_password():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    reset_token = data.get("resetToken") or ""
    new_password = data.get("newPassword") or ""
    confirm_password = data.get("confirmPassword") or ""

    user = User.query.filter(func.lower(User.email) == email).first()
    row = PasswordReset.query.filter_by(user_id=user.id).first() if user else None

    if (
        row is None
        or not row.token_hash
        or datetime.now(timezone.utc) > row.token_expires_at
        or not hmac.compare_digest(row.token_hash, _hash_secret(reset_token))
    ):
        return json_error("Reset session expired. Please start again.", 400)

    if new_password != confirm_password:
        return json_error("Passwords do not match.", 400)

    if not is_strong_password(new_password):
        return json_error(
            "Password needs 8+ characters with uppercase, lowercase, "
            "a number and a special character.", 400,
        )

    try:
        user.password_hash = generate_password_hash(new_password)
        db.session.delete(row)          # token is single-use
        db.session.commit()
    except Exception as error:
        db.session.rollback()
        print("Reset password error:", error)
        return json_error("Failed to reset password.", 500)

    return jsonify({
        "success": True,
        "message": "Password reset successful. You can log in now.",
    })


# ==========================================================
# API ROUTES: PROFILE MANAGEMENT
# ==========================================================

# Update profile details (First Name, Last Name, Username, Email, Birthdate)
@app.route("/api/profile", methods=["PUT"])
@login_required
def update_profile():
    user = db.session.get(User, session["user_id"])
    if user is None:
        session.clear()
        return json_error("User not found.", 404)

    data = request.get_json(silent=True) or {}
    first_name = (data.get("firstName") or "").strip()
    last_name = (data.get("lastName") or "").strip()
    email = (data.get("email") or "").strip().lower()
    username = (data.get("username") or "").strip()
    birthdate_raw = (data.get("birthdate") or "").strip()

    if not all([first_name, last_name, email, username]):
        return json_error("First name, last name, username, and email are required.", 400)

    if len(first_name) > 50 or len(last_name) > 50:
        return json_error("Names must be 50 characters or fewer.", 400)

    if not EMAIL_RE.match(email) or len(email) > 254:
        return json_error("Please enter a valid email address.", 400)

    if not USERNAME_RE.match(username):
        return json_error('Username must be 3-30 characters (letters, numbers, ".", "_" or "-").', 400)

    birthdate = None
    if birthdate_raw:
        try:
            birthdate = date.fromisoformat(birthdate_raw)
        except ValueError:
            birthdate = parse_birthdate(birthdate_raw)

        if birthdate is None:
            return json_error("Please enter a valid birthdate.", 400)
        if birthdate > date.today():
            return json_error("Birthdate cannot be in the future.", 400)
        if age_from(birthdate) < MIN_AGE:
            return json_error(f"You must be at least {MIN_AGE} years old.", 400)

    if User.query.filter(User.email == email, User.id != user.id).first():
        return json_error("That email is already in use by another account.", 409)

    if User.query.filter(func.lower(User.username) == username.lower(), User.id != user.id).first():
        return json_error("That username is already taken.", 409)

    try:
        user.first_name = first_name
        user.last_name = last_name
        user.email = email
        user.username = username
        user.birthdate = birthdate
        db.session.commit()
    except Exception as error:
        db.session.rollback()
        print("Profile update error:", error)
        return json_error("Failed to update profile.", 500)

    return jsonify({
        "success": True,
        "message": "Profile updated successfully!",
        "user": user.to_dict()
    })


# Change password
@app.route("/api/profile/password", methods=["PUT"])
@login_required
def update_password():
    user = db.session.get(User, session["user_id"])
    if user is None:
        session.clear()
        return json_error("User not found.", 404)

    data = request.get_json(silent=True) or {}
    current_password = data.get("currentPassword") or ""
    new_password = data.get("newPassword") or ""

    if not current_password or not new_password:
        return json_error("Please fill in all password fields.", 400)

    if not check_password_hash(user.password_hash, current_password):
        return json_error("Current password is incorrect.", 401)

    if not (8 <= len(new_password) <= 128) or not re.search(r"[a-zA-Z]", new_password) or not re.search(r"[0-9]", new_password):
        return json_error("New password must be at least 8 characters with letters & numbers.", 400)

    try:
        user.password_hash = generate_password_hash(new_password)
        db.session.commit()
    except Exception as error:
        db.session.rollback()
        print("Password update error:", error)
        return json_error("Failed to update password.", 500)

    return jsonify({"success": True, "message": "Password updated successfully!"})


# Upload profile picture
@app.route("/api/profile/avatar", methods=["POST"])
@login_required
def upload_avatar():
    user = db.session.get(User, session["user_id"])
    if user is None:
        return json_error("User not found.", 404)

    if "avatar" not in request.files:
        return json_error("No image provided.", 400)

    file = request.files["avatar"]
    if file.filename == "" or not allowed_file(file.filename):
        return json_error("Please upload JPG, JPEG, PNG, or WEBP.", 400)

    temp_path = None
    try:
        suffix = Path(secure_filename(file.filename)).suffix.lower()
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp_file:
            temp_path = temp_file.name
            file.save(temp_path)

        user.avatar = make_thumbnail(temp_path, max_size=300)
        db.session.commit()

        return jsonify({
            "success": True,
            "avatar_url": f"/api/users/{user.id}/avatar?t={int(time.time())}"
        })
    except Exception as error:
        db.session.rollback()
        print("Avatar upload error:", error)
        return json_error("Failed to upload avatar.", 500)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


# Serve user's profile picture
@app.route("/api/users/<int:user_id>/avatar")
def get_user_avatar(user_id):
    user = db.session.get(User, user_id)
    if user is None or not user.avatar:
        return json_error("Avatar not found.", 404)
    return Response(user.avatar, mimetype="image/jpeg")


# ==========================================================
# API ROUTES: SCANS & EMOTION ANALYSIS
# ==========================================================

# Analyze facial expression and save the result
@app.route("/api/analyze", methods=["POST"])
@login_required
def analyze_emotion():

    # Check if an image was uploaded
    if "image" not in request.files:
        return jsonify({
            "error": "No image was provided."
        }), 400

    image = request.files["image"]

    # Check if a filename exists
    if image.filename == "":
        return jsonify({
            "error": "Please select an image."
        }), 400

    # Check file format
    if not allowed_file(image.filename):
        return jsonify({
            "error": "Please upload JPG, JPEG, PNG, or WEBP."
        }), 400

    # Create a temporary image file
    temp_path = None

    try:
        filename = secure_filename(image.filename)

        suffix = Path(filename).suffix.lower()

        with tempfile.NamedTemporaryFile(
            suffix=suffix,
            delete=False
        ) as temp_file:

            temp_path = temp_file.name
            image.save(temp_path)

        # 1. Read the photo, 2. find and crop the face,
        # 3. let OUR model predict the emotion, 4. verify & reflect via Vision AI.
        photo = read_photo_as_bgr(temp_path)
        face = crop_face(photo)
        probabilities = predict_emotion(face)

        best_index = int(np.argmax(probabilities))
        local_emotion = CLASS_NAMES[best_index]
        top_prob = float(probabilities[best_index])

        dominant_emotion, reflection = verify_and_reflect_with_ai(
            face, local_emotion, top_prob
        )
        emotion_score = round(top_prob * 100, 2)

        all_scores = {
            name: round(float(p) * 100, 2)
            for name, p in zip(CLASS_NAMES, probabilities)
        }

        print("EMOTISCAN LOCAL EMOTION:", local_emotion, f"({emotion_score}%)")
        print("EMOTISCAN VERIFIED EMOTION:", dominant_emotion)

        # Save the result and a small copy of the photo for this user.
        scan = Scan(
            user_id=session["user_id"],
            emotion=dominant_emotion,
            score=emotion_score,
            reflection=reflection,
            image=make_thumbnail(temp_path),
        )
        db.session.add(scan)
        db.session.commit()

        return jsonify({
            "success": True,
            "id": scan.id,
            "emotion": dominant_emotion,
            "reflection": reflection,
            "score": emotion_score,
            "scores": all_scores,
            "message": "Facial expression analyzed successfully."
        })

    except ValueError as error:

        # Raised by crop_face() when OpenCV cannot find a face.
        db.session.rollback()
        print("Emotion analysis error:", error)

        if "Face could not be detected" in str(error):
            return jsonify({
                "error": "No face was detected. Try a clearer photo."
            }), 400

        return jsonify({
            "error": (
                "Unable to analyze this image. "
                "Try a clear photo showing one face."
            )
        }), 500

    except Exception as error:

        db.session.rollback()
        print("Emotion analysis error:", error)

        return jsonify({
            "error": (
                "Unable to analyze this image. "
                "Try a clear photo showing one face."
            )
        }), 500

    finally:

        # Delete temporary image
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


# List the logged-in user's scans (newest first) for the History page
@app.route("/api/history")
@login_required
def get_history():
    scans = (
        Scan.query
        .filter_by(user_id=session["user_id"])
        .order_by(Scan.created_at.desc())
        .all()
    )
    return jsonify([scan.to_dict() for scan in scans])


# Show the saved photo of one scan
@app.route("/api/scans/<int:scan_id>/image")
@login_required
def get_scan_image(scan_id):
    scan = db.session.get(Scan, scan_id)

    if scan is None or scan.user_id != session["user_id"]:
        return jsonify({"error": "Scan not found."}), 404

    return Response(scan.image, mimetype="image/jpeg")


# Delete one scan (and its photo)
@app.route("/api/scans/<int:scan_id>", methods=["DELETE"])
@login_required
def delete_scan(scan_id):
    scan = db.session.get(Scan, scan_id)

    if scan is None or scan.user_id != session["user_id"]:
        return jsonify({"error": "Scan not found."}), 404

    db.session.delete(scan)
    db.session.commit()

    return jsonify({"success": True, "message": "Scan deleted."})


# Handle oversized uploads
@app.errorhandler(413)
def file_too_large(error):
    return jsonify({
        "error": "Image is too large. Maximum size is 10 MB."
    }), 413


# Start Flask
# use_reloader=False stops the model from loading twice in debug mode.
if __name__ == "__main__":
    app.run(debug=True, use_reloader=False)