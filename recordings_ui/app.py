"""Kotak recording pipeline -- local web UI.

Run:  python app.py    then open http://127.0.0.1:5000

Stage 1 (Fill)     : empty Recording_Path cells get an S3 link from the NC pool.
Stage 2 (Download) : every Recording_Path is fetched into a per-product tree.

TW, CC, PL and Bandhan keep entirely separate uploads, sheets, jobs and output folders.
"""

import io
import json
import os
import secrets
import threading
import unicodedata
import webbrowser
from urllib.parse import urlsplit

import pandas as pd
import psycopg
from email_validator import EmailNotValidError, validate_email
from flask import (
    Flask, flash, jsonify, redirect, render_template, request, send_file,
    session, url_for,
)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFError, CSRFProtect
from dotenv import load_dotenv
from werkzeug.security import check_password_hash, generate_password_hash

from core import auth, fill, jobs, pool, sheets
from core.naming import PATTERN_BY_PRODUCT
from core.download import run as run_download

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
load_dotenv(os.path.join(BASE_DIR, ".env"))

os.makedirs(UPLOAD_DIR, exist_ok=True)

app = Flask(__name__)
configured_secret = os.environ.get("FLASK_SECRET_KEY", "").strip()
if configured_secret and (
    len(configured_secret) < 32
    or configured_secret == "replace-with-a-long-random-secret"
):
    raise RuntimeError(
        "FLASK_SECRET_KEY must be at least 32 characters. Set a private random "
        "value in .env before starting the app."
    )
app.secret_key = configured_secret or secrets.token_urlsafe(48)
app.config.update(
    TEMPLATES_AUTO_RELOAD=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 8,
    MAX_CONTENT_LENGTH=256 * 1024 * 1024,
)
CSRFProtect(app)
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://",
)

DEFAULT_CONFIG = {
    "output_tw": os.path.join(BASE_DIR, "Downloaded_Recordings", "TW"),
    "output_cc": os.path.join(BASE_DIR, "Downloaded_Recordings", "CC"),
    "output_pl": os.path.join(BASE_DIR, "Downloaded_Recordings", "PL"),
    "output_bandhan": os.path.join(BASE_DIR, "Downloaded_Recordings", "Bandhan"),
    "workers": 10,
    "retries": 3,
    "timeout": 60,
    "on_collision": "suffix",
    # Folder of not-connected outcome tones (Ringing.mp3, Busy.mp3, ...).
    # Sheet references are matched against this folder by filename, so a path
    # from the exporting machine still resolves here.
    "nc_folder": os.path.join(BASE_DIR, "test"),
}

# Uploaded workbooks for this server run: token -> saved path.
UPLOADS = {}


@app.before_request
def require_login():
    if request.endpoint in {"login", "signup", "static", "index"}:
        return None
    if session.get("user_id"):
        return None
    if request.path.startswith("/api/"):
        return jsonify({"error": "Please sign in to continue."}), 401
    return redirect(url_for("login", next=request.full_path.rstrip("?")))


def safe_next(value):
    """Only allow a same-site path after login."""
    if not value:
        return url_for("index")
    parsed = urlsplit(value)
    if (
        parsed.scheme or parsed.netloc or "\\" in value
        or not value.startswith("/") or value.startswith("//")
    ):
        return url_for("index")
    return value


def database_problem():
    app.logger.exception("PostgreSQL account operation failed")
    return (
        "The account service could not reach PostgreSQL. Check DATABASE_URL in "
        "the local .env file and confirm that PostgreSQL is running and the "
        "users table exists."
    )


def normalize_full_name(value):
    """Normalize a person's name and reject digits or non-name symbols."""
    name = " ".join(unicodedata.normalize("NFC", value).split())
    allowed_punctuation = {" ", "-", "'", "’", "."}
    valid = (
        bool(name)
        and len(name) <= 255
        and any(character.isalpha() for character in name)
        and name[0] not in allowed_punctuation - {" "}
        and all(
            character.isalpha() or character in allowed_punctuation
            for character in name
        )
    )
    return name, valid


@app.route("/signup", methods=["GET", "POST"])
@limiter.limit("5 per hour", methods=["POST"])
def signup():
    next_url = safe_next(request.values.get("next"))
    if request.method == "GET":
        return render_template("auth.html", mode="signup", next_url=next_url)

    name, name_is_valid = normalize_full_name(request.form.get("name", ""))
    email_input = request.form.get("email", "").strip()
    password = request.form.get("password", "")
    confirm = request.form.get("confirm_password", "")

    if not name_is_valid:
        flash(
            "Enter a valid full name.",
            "error",
        )
        return render_template("auth.html", mode="signup", next_url=next_url, name=name, email=email_input), 400
    if len(email_input) > 500:
        flash("Enter a valid email address.", "error")
        return render_template("auth.html", mode="signup", next_url=next_url, name=name, email=email_input), 400
    try:
        email = validate_email(
            email_input, check_deliverability=False, allow_smtputf8=False
        ).normalized.lower()
    except EmailNotValidError:
        flash("Enter a valid email address, such as name@example.com.", "error")
        return render_template("auth.html", mode="signup", next_url=next_url, name=name, email=email_input), 400
    if len(password) < 12 or len(password) > 128:
        flash("Use a password between 12 and 128 characters.", "error")
        return render_template("auth.html", mode="signup", next_url=next_url, name=name, email=email), 400
    if password != confirm:
        flash("The passwords do not match.", "error")
        return render_template("auth.html", mode="signup", next_url=next_url, name=name, email=email), 400

    password_hash = generate_password_hash(password, method="scrypt")
    try:
        with auth.connect() as conn:
            conn.execute(
                """INSERT INTO users
                   (name, email, password, created_at, updated_at,
                    is_active, is_deleted, kyc_status)
                   VALUES (%s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP,
                           TRUE, FALSE, 'pending')""",
                (name, email, password_hash),
            )
    except psycopg.errors.UniqueViolation:
        flash(
            "An account already exists with this email address. Please sign in.",
            "account_exists",
        )
        return render_template("auth.html", mode="signup", next_url=next_url, name=name, email=email), 409
    except (auth.DatabaseNotConfigured, psycopg.Error):
        flash(database_problem(), "error")
        return render_template("auth.html", mode="signup", next_url=next_url, name=name, email=email), 503

    flash("Your account was created. You can now sign in.", "success")
    return redirect(url_for("login", next=next_url))


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def login():
    next_url = request.args.get("next", "")
    if request.method == "GET":
        return render_template("auth.html", mode="login", next_url=safe_next(next_url))

    email_input = request.form.get("email", "").strip()
    password = request.form.get("password", "")
    if len(email_input) > 500:
        flash("Email address is invalid. Enter a valid email address.", "error")
        return render_template("auth.html", mode="login", next_url=safe_next(request.form.get("next")), email=email_input), 401
    try:
        email = validate_email(
            email_input, check_deliverability=False, allow_smtputf8=False
        ).normalized.lower()
    except EmailNotValidError:
        flash("Email address is invalid. Enter a valid email address.", "error")
        return render_template("auth.html", mode="login", next_url=safe_next(request.form.get("next")), email=email_input), 401

    try:
        with auth.connect() as conn:
            row = conn.execute(
                """SELECT id, name, email, password, is_active, is_deleted
                   FROM users
                   WHERE lower(email) = %s
                   LIMIT 1""",
                (email,),
            ).fetchone()
    except (auth.DatabaseNotConfigured, psycopg.Error):
        flash(database_problem(), "error")
        return render_template("auth.html", mode="login", next_url=safe_next(request.form.get("next")), email=email_input), 503

    if not row:
        flash("No account has been created with this email. Please sign up first.", "error")
        return render_template("auth.html", mode="login", next_url=safe_next(request.form.get("next")), email=email_input), 404

    if not row["is_active"] or row["is_deleted"]:
        flash("This account is inactive. Please contact the administrator.", "error")
        return render_template("auth.html", mode="login", next_url=safe_next(request.form.get("next")), email=email_input), 403

    if len(password) > 128:
        flash("Password is incorrect.", "error")
        return render_template("auth.html", mode="login", next_url=safe_next(request.form.get("next")), email=email_input), 401

    try:
        password_ok = check_password_hash(row["password"], password)
    except (TypeError, ValueError):
        # Treat a malformed or legacy plaintext database value as a mismatch.
        password_ok = False
    if not password_ok:
        flash("Password is incorrect.", "error")
        return render_template("auth.html", mode="login", next_url=safe_next(request.form.get("next")), email=email_input), 401

    session.clear()
    session.permanent = True
    session["user_id"] = row["id"]
    session["user_name"] = row["name"]
    session["user_email"] = row["email"]
    return redirect(safe_next(request.form.get("next")))


@app.post("/logout")
def logout():
    session.clear()
    flash("You have been signed out.", "success")
    return redirect(url_for("login"))


@app.errorhandler(429)
def too_many_attempts(_error):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Too many requests. Wait a little and try again."}), 429
    mode = "signup" if request.path == "/signup" else "login"
    flash("Too many attempts. Wait a little before trying again.", "error")
    return render_template(
        "auth.html", mode=mode,
        next_url=safe_next(request.args.get("next")),
    ), 429


@app.errorhandler(CSRFError)
def invalid_csrf_token(_error):
    if request.path.startswith("/api/"):
        return jsonify({"error": "The form expired. Refresh the page and try again."}), 400
    mode = "signup" if request.path == "/signup" else "login"
    flash("The form expired. Refresh the page and try again.", "error")
    return render_template(
        "auth.html", mode=mode,
        next_url=safe_next(request.values.get("next")),
    ), 400


def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg = dict(DEFAULT_CONFIG)
                cfg.update(json.load(f))
                return cfg
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def output_root(cfg, product):
    return cfg[f"output_{product.lower()}"]


def product_of(body):
    """TW, CC, PL or BANDHAN. The upload token carries it, so /api/inspect need not send it."""
    return body.get("product") or (body.get("token") or "").split(":", 1)[0] or "TW"


@app.route("/")
def index():
    # The filename pattern differs per product and the panel is built client
    # side, so hand the real map to the page rather than repeating it in JS.
    cfg = load_config()
    public_config = {
        key: cfg[key]
        for key in ("output_tw", "output_cc", "output_pl", "output_bandhan")
    }
    return render_template(
        "index.html",
        patterns=PATTERN_BY_PRODUCT,
        is_authenticated=bool(session.get("user_id")),
        public_config=public_config,
    )


@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    if request.method == "POST":
        cfg = load_config()
        cfg.update(request.get_json(force=True))
        save_config(cfg)
        return jsonify(cfg)
    return jsonify(load_config())


@app.route("/api/tones")
def api_tones():
    """What the NC tone folder currently holds, for the Settings panel."""
    folder = request.args.get("folder") or load_config()["nc_folder"]
    tones = pool.list_tones(folder)
    return jsonify({
        "folder": folder,
        "exists": os.path.isdir(folder),
        "tones": [
            {"label": pool.label(p), "file": os.path.basename(p),
             "size": os.path.getsize(p)}
            for p in tones
        ],
    })


@app.route("/api/upload", methods=["POST"])
def api_upload():
    product = request.form.get("product", "TW")
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"error": "No file received."}), 400
    if not file.filename.lower().endswith(sheets.EXTENSIONS):
        return jsonify(
            {"error": "Please upload an .xlsx, .xlsm, .xls, .xlsb or .csv file."}
        ), 400

    safe = os.path.basename(file.filename)
    saved = os.path.join(UPLOAD_DIR, f"{product}__{safe}")
    file.save(saved)

    try:
        names = sheets.sheet_names(saved)
    except Exception as e:
        return jsonify({"error": f"Could not read the workbook: {e}"}), 400

    token = f"{product}:{safe}"
    UPLOADS[token] = saved
    return jsonify({"token": token, "filename": safe, "sheets": names})


@app.route("/api/sample", methods=["POST"])
def api_sample():
    """Take N random rows of the loaded sheet into a new workbook, which then
    stands in for the upload in steps 2 and 3."""
    body = request.get_json(force=True)
    path = UPLOADS.get(body.get("token"))
    if not path:
        return jsonify({"error": "Upload the workbook again."}), 400
    try:
        out = sheets.sample(path, body["sheet"], int(body["rows"]), UPLOAD_DIR)
    except (ValueError, TypeError) as e:
        return jsonify({"error": str(e)}), 400

    name = os.path.basename(out)
    token = f"{product_of(body)}:{name}"
    UPLOADS[token] = out
    return jsonify({"token": token, "filename": name, "sheets": sheets.sheet_names(out)})


@app.route("/api/workbook")
def api_uploaded_workbook():
    """Download a workbook this run created or received, by its token."""
    path = UPLOADS.get(request.args.get("token", ""))
    if not path or not os.path.isfile(path):
        return jsonify({"error": "Unknown workbook."}), 404
    return send_file(path, as_attachment=True)


@app.route("/api/inspect", methods=["POST"])
def api_inspect():
    body = request.get_json(force=True)
    path = UPLOADS.get(body.get("token"))
    if not path:
        return jsonify({"error": "Upload the workbook again."}), 400
    try:
        df = sheets.load(path, body["sheet"])
    except Exception as e:
        return jsonify({"error": f"Could not read that sheet: {e}"}), 400
    return jsonify(
        sheets.inspect(df, load_config()["nc_folder"], product_of(body))
    )


@app.route("/api/fill", methods=["POST"])
def api_fill():
    body = request.get_json(force=True)
    cfg = load_config()
    path = UPLOADS.get(body.get("token"))
    if not path:
        return jsonify({"error": "Upload the workbook again."}), 400

    product = body.get("product", "TW")
    sheet = body["sheet"]
    df = sheets.load(path, sheet)

    tone_index = pool.index(cfg["nc_folder"])
    todo = int(
        df["Recording_Path"]
        .map(lambda v: pool.resolve(v, tone_index)[0] != pool.URL)
        .sum()
    )
    if todo == 0:
        return jsonify({"error": "Every row already has an http link."}), 400

    job = jobs.create("fill", product, todo)

    def worker():
        try:
            out = fill.fill_links(
                job, df, cfg["nc_folder"], path, sheet, UPLOAD_DIR
            )
            if out:
                job.output_path = out
                token = f"{product}:{os.path.basename(out)}"
                UPLOADS[token] = out
                job.message = token
                job.state = "finished"
        except Exception as e:
            job.state = "error"
            job.message = str(e)

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"job": job.id})


@app.route("/api/download", methods=["POST"])
def api_download():
    body = request.get_json(force=True)
    cfg = load_config()
    path = UPLOADS.get(body.get("token"))
    if not path:
        return jsonify({"error": "Upload the workbook again."}), 400

    product = body.get("product", "TW")
    df = sheets.load(path, body["sheet"])
    job = jobs.create("download", product, len(df))

    def worker():
        try:
            run_download(
                job,
                df,
                output_root(cfg, product),
                cfg["nc_folder"],
                int(cfg["workers"]),
                int(cfg["retries"]),
                int(cfg["timeout"]),
                cfg.get("on_collision", "suffix"),
            )
        except Exception as e:
            job.state = "error"
            job.message = str(e)

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"job": job.id})


@app.route("/api/job/<job_id>")
def api_job(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Unknown job."}), 404
    return jsonify(job.snapshot())


@app.route("/api/job/<job_id>/cancel", methods=["POST"])
def api_cancel(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Unknown job."}), 404
    job.cancel.set()
    return jsonify({"ok": True})


@app.route("/api/job/<job_id>/failures.csv")
def api_failures(job_id):
    job = jobs.get(job_id)
    if not job or not job.failures:
        return jsonify({"error": "No failures recorded."}), 404
    buf = io.StringIO()
    pd.DataFrame(job.failures).to_csv(buf, index=False)
    data = io.BytesIO(buf.getvalue().encode("utf-8"))
    return send_file(
        data,
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"failed_{job.product}_{job.id}.csv",
    )


@app.route("/api/job/<job_id>/workbook")
def api_workbook(job_id):
    job = jobs.get(job_id)
    if not job or not job.output_path or not os.path.isfile(job.output_path):
        return jsonify({"error": "No filled workbook for this job."}), 404
    return send_file(job.output_path, as_attachment=True)


if __name__ == "__main__":
    url = "http://127.0.0.1:5000"
    print(f"\n  Kotak recording pipeline  ->  {url}\n")
    threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
