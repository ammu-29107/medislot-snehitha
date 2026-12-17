import os
import json
import hmac
import secrets
import logging
import uuid
import calendar
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from time import perf_counter
from zoneinfo import ZoneInfo

import requests
from cachelib import FileSystemCache
from flask import (
    Flask,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_session import Session


IST = ZoneInfo("Asia/Kolkata")


def shift_calendar_month(value, offset):
    """Move by whole calendar months, clamping the day to the target month."""
    month_index = value.year * 12 + (value.month - 1) + offset
    year, month_zero_based = divmod(month_index, 12)
    month = month_zero_based + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)
app = Flask(__name__)

secret_key = os.environ.get("FLASK_SECRET_KEY")
if not secret_key:
    raise RuntimeError(
        "FLASK_SECRET_KEY is not set. Set it before starting the dashboard."
    )

API_BASE_URL = os.environ.get("MEDISLOT_API_BASE_URL", "").rstrip("/")
if not API_BASE_URL:
    raise RuntimeError(
        "MEDISLOT_API_BASE_URL is not set. Set it to the MediSlot HTTP API endpoint."
    )

session_directory = Path(
    os.environ.get(
        "FLASK_SESSION_DIR",
        str(Path(app.root_path) / "flask_session"),
    )
)
session_directory.mkdir(parents=True, exist_ok=True)

app.config.update(
    SECRET_KEY=secret_key,
    SESSION_TYPE="cachelib",
    SESSION_CACHELIB=FileSystemCache(
        str(session_directory),
        threshold=500,
        mode=0o600,
    ),
    SESSION_PERMANENT=False,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "false").lower()
    == "true",
)
Session(app)

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))


@app.before_request
def start_request_timer():
    request.environ["medislot_start_time"] = perf_counter()
    request.environ["medislot_correlation_id"] = (
        request.headers.get("X-Correlation-ID") or uuid.uuid4().hex
    )


@app.after_request
def log_dashboard_request(response):
    started = request.environ.get("medislot_start_time", perf_counter())
    correlation_id = request.environ.get("medislot_correlation_id")

    log_record = {
        "event": "dashboard_request",
        "correlation_id": correlation_id,
        "method": request.method,
        "route": request.path,
        "status": response.status_code,
        "duration_ms": round((perf_counter() - started) * 1000),
    }

    app.logger.info(json.dumps(log_record))
    response.headers["X-Correlation-ID"] = correlation_id
    return response

def _decode_response(response):
    try:
        data = response.json()
        return data if isinstance(data, dict) else {"data": data}
    except ValueError:
        return {"message": "The MediSlot API returned a non-JSON response."}


def _send_api_request(method, path, *, token=None, correlation_id=None, **kwargs):
    headers = dict(kwargs.pop("headers", {}) or {})
    headers.setdefault("Accept", "application/json")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if "json" in kwargs:
        headers.setdefault("Content-Type", "application/json")
    if correlation_id:
        headers["X-Correlation-ID"] = correlation_id

    started = perf_counter()
    response = requests.request(
        method,
        f"{API_BASE_URL}{path}",
        headers=headers,
        timeout=25,
        **kwargs,
    )
    elapsed_ms = round((perf_counter() - started) * 1000)
    api_request_id = (
        response.headers.get("apigw-requestid")
        or response.headers.get("x-amzn-requestid")
        or "not-returned"
    )
    app.logger.info(
        "MediSlot API %s %s -> %s (%sms, correlation_id=%s, api_request_id=%s)",
        method.upper(),
        path,
        response.status_code,
        elapsed_ms,
        correlation_id or "not-set",
        api_request_id,
    )
    return response


def call_doctor_api(method, path, *, retry_after_refresh=True, **kwargs):
    """Call the authenticated API and refresh the short-lived access JWT once."""
    access_token = session.get("access_token")
    if not access_token:
        return {"message": "Your dashboard session has expired. Please sign in again."}, 401

    correlation_id = uuid.uuid4().hex

    try:
        response = _send_api_request(
            method,
            path,
            token=access_token,
            correlation_id=correlation_id,
            **kwargs,
        )

        if response.status_code in (401, 403) and retry_after_refresh:
            refresh_token = session.get("refresh_token")
            if not refresh_token:
                session.clear()
                return {"message": "Your session has expired. Please sign in again."}, 401

            refresh_response = _send_api_request(
                "POST",
                "/refresh",
                json={"refreshToken": refresh_token},
                correlation_id=correlation_id,
            )
            refresh_data = _decode_response(refresh_response)

            if refresh_response.status_code != 200 or not refresh_data.get("accessToken"):
                session.clear()
                return {
                    "message": refresh_data.get(
                        "message", "Your session has expired. Please sign in again."
                    )
                }, 401

            # The MediSlot refresh endpoint deliberately reuses the existing
            # seven-day refresh token and returns only a new access token.
            session["access_token"] = refresh_data["accessToken"]
            response = _send_api_request(
                method,
                path,
                token=session["access_token"],
                correlation_id=correlation_id,
                **kwargs,
            )

        return _decode_response(response), response.status_code

    except requests.RequestException:
        app.logger.exception(
            "MediSlot API connection failed: %s %s (correlation_id=%s)",
            method.upper(),
            path,
            correlation_id,
        )
        return {"message": "Unable to connect to the MediSlot API. Please try again."}, 503


def doctor_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("access_token") or session.get("role") != "DOCTOR":
            return redirect(url_for("login", role="doctor"))
        return view(*args, **kwargs)

    return wrapped


def patient_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("access_token") or session.get("role") != "PATIENT":
            return redirect(url_for("login", role="patient"))
        return view(*args, **kwargs)

    return wrapped


def dashboard_csrf_token():
    return session.setdefault(
        "dashboard_csrf_token", secrets.token_urlsafe(32)
    )


app.jinja_env.globals["dashboard_csrf_token"] = dashboard_csrf_token


def dashboard_csrf_valid():
    submitted = request.form.get("csrf_token", "")
    expected = session.get("dashboard_csrf_token", "")
    return bool(
        submitted and expected and hmac.compare_digest(submitted, expected)
    )


def get_active_consultation_types():
    data, status = call_doctor_api("GET", "/doctor/consultation-types")
    if status != 200:
        return [], status, data
    types = data.get("consultation_types", [])
    return [item for item in types if item.get("status") == "ACTIVE"], status, data


@app.template_filter("ist_datetime")
def ist_datetime(value, fmt="%d %b %Y, %I:%M %p"):
    if not value:
        return "—"
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo:
            parsed = parsed.astimezone(IST)
        return parsed.strftime(fmt)
    except (TypeError, ValueError):
        return str(value)


@app.template_filter("ist_time")
def ist_time(value):
    if not value:
        return "—"
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo:
            parsed = parsed.astimezone(IST)
        return parsed.strftime("%I:%M %p")
    except (TypeError, ValueError):
        return str(value)


@app.route("/")
def index():
    if session.get("access_token"):
        if session.get("role") == "DOCTOR":
            return redirect(url_for("dashboard"))
        if session.get("role") == "PATIENT":
            return redirect(url_for("patient_dashboard"))
    return render_template("index.html")


@app.route("/healthz")
def healthz():
    return {"status": "ok"}, 200


def _normalise_role(role):
    role = (role or "").strip().lower()
    return role if role in {"doctor", "patient"} else None


def _load_registration_options():
    try:
        response = _send_api_request("GET", "/registration/options")
        data = _decode_response(response)
        if response.status_code == 200:
            return data, None
        return {"hospitals": [], "specialities": []}, data.get(
            "message", "Unable to load hospital and speciality options."
        )
    except requests.RequestException:
        app.logger.exception("Unable to load doctor registration options")
        return {"hospitals": [], "specialities": []}, (
            "Unable to load hospital and speciality options. Please try again."
        )


def _render_registration(role, form_data=None):
    options = {"hospitals": [], "specialities": []}
    options_error = None
    if role == "doctor":
        options, options_error = _load_registration_options()
    return render_template(
        "register.html",
        role=role,
        hospitals=options.get("hospitals", []),
        specialities=options.get("specialities", []),
        options_error=options_error,
        form_data=form_data or {},
        today=date.today().isoformat(),
    )


@app.route("/login", defaults={"role": None}, methods=["GET", "POST"])
@app.route("/login/<role>", methods=["GET", "POST"])
def login(role):
    role = _normalise_role(role)
    if role is None:
        return redirect(url_for("index"))

    if session.get("access_token"):
        if session.get("role") == "DOCTOR":
            return redirect(url_for("dashboard"))
        if session.get("role") == "PATIENT":
            return redirect(url_for("patient_dashboard"))

    if request.method == "POST":
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")

        if not email or not password:
            flash("Please enter your email address and password.", "error")
            return render_template("login.html", role=role)

        try:
            response = _send_api_request(
                "POST",
                f"/login/{role}",
                json={"email": email, "password": password},
            )
            data = _decode_response(response)

            if (
                response.status_code == 200
                and data.get("accessToken")
                and data.get("refreshToken")
            ):
                session.clear()
                session["access_token"] = data["accessToken"]
                session["refresh_token"] = data["refreshToken"]
                session["role"] = role.upper()
                flash("Signed in successfully.", "success")
                if role == "doctor":
                    return redirect(url_for("dashboard"))
                return redirect(url_for("patient_dashboard"))

            flash(data.get("message", "Login failed. Check your credentials."), "error")

        except requests.RequestException:
            app.logger.exception("Unable to reach the MediSlot login endpoint")
            flash("Unable to connect to MediSlot. Please try again.", "error")

    return render_template("login.html", role=role)


@app.route("/register/<role>", methods=["GET", "POST"])
def register(role):
    role = _normalise_role(role)
    if role is None:
        return redirect(url_for("index"))

    if session.get("access_token"):
        if session.get("role") == "DOCTOR":
            return redirect(url_for("dashboard"))
        if session.get("role") == "PATIENT":
            return redirect(url_for("patient_dashboard"))

    if request.method == "GET":
        return _render_registration(role)

    full_name = request.form.get("fullName", "").strip()
    email = request.form.get("email", "").strip()
    password = request.form.get("password", "")

    if not full_name or not email or not password:
        flash("Please complete all required fields.", "error")
        return _render_registration(role, request.form)

    payload = {
        "fullName": full_name,
        "email": email,
        "password": password,
    }

    if role == "doctor":
        hospital_id = request.form.get("hospitalId", "").strip()
        speciality_values = request.form.getlist("specialityIds")
        license_number = request.form.get("licenseNumber", "").strip()
        qualifications = request.form.get("qualifications", "").strip()
        experience_years = request.form.get("experienceYears", "").strip()

        try:
            payload["hospitalId"] = int(hospital_id)
            payload["specialityIds"] = [int(value) for value in speciality_values]
            if experience_years:
                payload["experienceYears"] = int(experience_years)
        except (TypeError, ValueError):
            flash("Select a valid hospital and at least one speciality.", "error")
            return _render_registration(role, request.form)

        payload["licenseNumber"] = license_number
        if qualifications:
            payload["qualifications"] = qualifications

        if not license_number or not payload["specialityIds"]:
            flash("License number and at least one speciality are required.", "error")
            return _render_registration(role, request.form)

    else:
        payload.update({
            "dateOfBirth": request.form.get("dateOfBirth", "").strip(),
            "phoneNumber": request.form.get("phoneNumber", "").strip(),
            "gender": request.form.get("gender", "").strip(),
            "city": request.form.get("city", "").strip(),
            "emergencyContactName": request.form.get(
                "emergencyContactName", ""
            ).strip(),
            "emergencyContactPhone": request.form.get(
                "emergencyContactPhone", ""
            ).strip(),
        })
        if not all(payload[key] for key in ("dateOfBirth", "phoneNumber", "gender")):
            flash("Please complete your date of birth, phone number and gender.", "error")
            return _render_registration(role, request.form)

    try:
        response = _send_api_request("POST", f"/register/{role}", json=payload)
        data = _decode_response(response)

        if response.status_code == 201:
            flash("Your account has been created. Please sign in.", "success")
            return redirect(url_for("login", role=role))

        flash(data.get("message", "Registration failed. Please review your details."), "error")

    except requests.RequestException:
        app.logger.exception("Unable to reach the MediSlot registration endpoint")
        flash("Unable to connect to MediSlot. Please try again.", "error")

    return _render_registration(role, request.form)



@app.route("/patient/dashboard")
@patient_required
def patient_dashboard():
    profile_data, profile_status = call_doctor_api(
        "GET", "/patient/profile"
    )

    profile = (
        profile_data.get("profile", {})
        if profile_status == 200
        else {}
    )

    if profile_status != 200:
        flash(
            profile_data.get(
                "message",
                "Unable to load your patient profile."
            ),
            "error",
        )

    appointments_data, appointments_status = call_doctor_api(
        "GET", "/patients/me/appointments"
    )

    appointments = (
        appointments_data.get("appointments", [])
        if appointments_status == 200
        else []
    )

    if appointments_status != 200:
        flash(
            appointments_data.get(
                "message",
                "Unable to load your appointments."
            ),
            "warning",
        )

    return render_template(
        "patient_dashboard.html",
        profile=profile,
        appointments=appointments,
        active_page="patient_dashboard",
    )


@app.route("/patient/appointments")
@patient_required
def patient_appointments():
    data, status = call_doctor_api(
        "GET", "/patients/me/appointments"
    )

    appointments = (
        data.get("appointments", [])
        if status == 200
        else []
    )

    if status != 200:
        flash(
            data.get(
                "message",
                "Unable to load your appointments."
            ),
            "error",
        )

    return render_template(
        "patient_appointments.html",
        appointments=appointments,
        csrf_token=dashboard_csrf_token(),
        active_page="patient_appointments",
    )


@app.route("/patient/appointments/<int:appointment_id>")
@patient_required
def patient_appointment_detail(appointment_id):
    data, status = call_doctor_api(
        "GET", f"/patients/me/appointments/{appointment_id}"
    )
    if status != 200:
        flash(data.get("message", "Unable to load appointment details."), "error")
        return redirect(url_for("patient_appointments"))
    appointment = data.get("appointment", {})
    reschedule_slots = []
    if appointment.get("status") == "CONFIRMED":
        slots_data, slots_status = call_doctor_api(
            "GET", f"/patients/me/appointments/{appointment_id}/reschedule-slots"
        )
        if slots_status == 200:
            reschedule_slots = slots_data.get("slots", [])
        else:
            flash(slots_data.get("message", "Unable to load reschedule slots."), "error")
    return render_template(
        "patient_appointment_detail.html",
        appointment=appointment,
        reschedule_slots=reschedule_slots,
        reschedule_idempotency_key=secrets.token_urlsafe(24),
        csrf_token=dashboard_csrf_token(),
        active_page="patient_appointments",
    )


@app.route("/patient/appointments/<int:appointment_id>/cancel", methods=["POST"])
@patient_required
def patient_cancel_appointment(appointment_id):
    if not dashboard_csrf_valid():
        flash("Your request could not be verified. Refresh the page and try again.", "error")
        return redirect(url_for("patient_appointments"))
    reason = request.form.get("reason", "Cancelled by patient").strip() or "Cancelled by patient"
    data, status = call_doctor_api(
        "POST", f"/appointments/{appointment_id}/cancel", json={"reason": reason}
    )
    if status == 200:
        flash(
            "Appointment cancelled. "
            f"₹{data.get('refund_amount', '0.00')} ({data.get('refund_percentage', '0')}%) "
            "Any positive refund amount is recorded in MediSlot's refund ledger; "
            "this workflow does not initiate a payment transfer.",
            "success",
        )
    else:
        flash(data.get("message", "Unable to cancel appointment."), "error")
    return redirect(url_for("patient_appointments"))


@app.route("/appointments/book", methods=["POST"])
@patient_required
def book_appointment():
    if not dashboard_csrf_valid():
        flash("Your request could not be verified. Refresh the page and try again.", "error")
        return redirect(url_for("doctor_search"))
    slot_id = request.form.get("slot_id", "").strip()
    doctor_id = request.form.get("doctor_id", "").strip()
    selected_date = request.form.get("selected_date", "").strip()
    consultation_type_id = request.form.get("consultation_type_id", "").strip()
    if not slot_id.isdigit():
        flash("Choose a valid appointment slot.", "error")
        return redirect(url_for("doctor_search"))
    idempotency_key = request.form.get("idempotency_key", "").strip()
    if not idempotency_key or len(idempotency_key) > 128:
        flash("The booking form expired. Please refresh and try again.", "warning")
        return redirect(url_for(
            "doctor_detail", doctor_id=doctor_id or 0,
            selected_date=selected_date or None,
            consultation_type_id=consultation_type_id or None,
        ))
    data, status = call_doctor_api(
        "POST", "/appointments", json={"slot_id": int(slot_id)},
        headers={"Idempotency-Key": idempotency_key},
    )
    if status in (200, 201):
        reference = data.get("booking_reference")
        flash(
            f"Appointment booked successfully{f' (reference: {reference})' if reference else ''}.",
            "success",
        )
        return redirect(url_for("patient_appointments"))
    flash(data.get("message", "Unable to book this slot. It may no longer be available."), "error")
    return redirect(url_for(
        "doctor_detail", doctor_id=doctor_id or 0,
        selected_date=selected_date or None,
        consultation_type_id=consultation_type_id or None,
    ))


@app.route("/patient/profile", methods=["GET", "POST"])
@patient_required
def patient_profile():
    if request.method == "POST":
        payload = {
            "full_name": request.form.get("full_name", "").strip(),
            "phone_number": request.form.get("phone_number", "").strip(),
            "gender": request.form.get("gender", "").strip(),
            "city": request.form.get("city", "").strip(),
            "emergency_contact_name": request.form.get("emergency_contact_name", "").strip(),
            "emergency_contact_phone": request.form.get("emergency_contact_phone", "").strip(),
        }
        data, status = call_doctor_api("PUT", "/patient/profile", json=payload)
        if status == 200:
            flash("Your profile was updated.", "success")
            return redirect(url_for("patient_profile"))
        flash(data.get("message", "Unable to update your profile."), "error")

    data, status = call_doctor_api("GET", "/patient/profile")
    if status != 200:
        flash(data.get("message", "Unable to load your profile."), "error")
        return redirect(url_for("patient_dashboard"))
    csrf_token = session.setdefault(
        "patient_delete_csrf_token",
        secrets.token_urlsafe(32)
    )

    return render_template(
        "patient_profile.html",
        profile=data.get("profile", {}),
        csrf_token=csrf_token,
        active_page="patient_profile"
    )


@app.route(
    "/patient/profile/deactivate",
    methods=["POST"]
)
@patient_required
def deactivate_patient_account():

    submitted_token = request.form.get("csrf_token", "")
    stored_token = session.get(
        "patient_delete_csrf_token", ""
    )

    if (
        not submitted_token
        or not stored_token
        or not hmac.compare_digest(
            submitted_token,
            stored_token
        )
    ):
        flash(
            "Your request could not be verified. Please try again.",
            "error"
        )
        return redirect(url_for("patient_profile"))

    data, status = call_doctor_api(
        "DELETE",
        "/patient/profile"
    )

    if status == 409:
        flash(
            data.get(
                "message",
                "You cannot deactivate your account while active appointments exist."
            ),
            "error"
        )
        return redirect(url_for("patient_profile"))

    if status == 200:
        # Clear all local authentication information.
        session.clear()

        flash(
            "Your patient account has been deactivated successfully.",
            "success"
        )

        # The index route now displays the public welcome page.
        return redirect(url_for("index"))

    if status == 401:
        session.clear()

        flash(
            "Your session has expired. Please sign in again.",
            "warning"
        )

        return redirect(
            url_for("login", role="patient")
        )

    flash(
        data.get(
            "message",
            "Unable to deactivate your account. Please try again."
        ),
        "error"
    )

    return redirect(url_for("patient_profile"))


@app.route("/doctor/appointments")
@doctor_required
def doctor_appointments():
    data, status = call_doctor_api("GET", "/doctors/me/appointments")
    appointments = data.get("appointments", []) if status == 200 else []
    if status != 200:
        flash(data.get("message", "Unable to load appointments."), "error")
    return render_template(
        "doctor_appointments.html",
        appointments=appointments,
        csrf_token=dashboard_csrf_token(),
        active_page="doctor_appointments",
    )


@app.route("/doctor/appointments/<int:appointment_id>/cancel", methods=["POST"])
@doctor_required
def doctor_cancel_appointment(appointment_id):
    if not dashboard_csrf_valid():
        flash("Your request could not be verified. Refresh the page and try again.", "error")
        return redirect(url_for("doctor_appointments"))
    reason = request.form.get("reason", "Cancelled by doctor").strip() or "Cancelled by doctor"
    data, status = call_doctor_api(
        "POST", f"/appointments/{appointment_id}/cancel", json={"reason": reason}
    )
    if status == 200:
        flash("Appointment cancelled.", "success")
    else:
        flash(data.get("message", "Unable to cancel appointment."), "error")
    return redirect(url_for("doctor_appointments"))


@app.route("/doctor/appointments/<int:appointment_id>/no-show", methods=["POST"])
@doctor_required
def doctor_mark_no_show_appointment(appointment_id):
    if not dashboard_csrf_valid():
        flash("Your request could not be verified. Refresh the page and try again.", "error")
    else:
        data, status = call_doctor_api(
            "POST", f"/appointments/{appointment_id}/no-show", json={}
        )
        if status == 200:
            flash("Appointment marked as NO_SHOW.", "success")
        else:
            flash(data.get("message", "Unable to mark this appointment as no-show."), "error")
    return redirect(url_for(
        "schedule",
        date=request.form.get("schedule_date") or None,
        view=request.form.get("calendar_view") or None,
    ))


@app.route("/doctor/appointments/<int:appointment_id>/complete", methods=["POST"])
@doctor_required
def doctor_complete_appointment(appointment_id):
    if not dashboard_csrf_valid():
        flash("Your request could not be verified. Refresh the page and try again.", "error")
    else:
        data, status = call_doctor_api(
            "POST", f"/appointments/{appointment_id}/complete", json={}
        )
        if status == 200:
            flash("Consultation marked as completed.", "success")
        else:
            flash(data.get("message", "Unable to complete this consultation."), "error")
    return redirect(url_for(
        "schedule",
        date=request.form.get("schedule_date") or None,
        view=request.form.get("calendar_view") or None,
    ))


@app.route("/doctor/slots/<int:slot_id>/cancel", methods=["POST"])
@doctor_required
def doctor_cancel_slot(slot_id):
    if not dashboard_csrf_valid():
        flash("Your request could not be verified. Refresh the page and try again.", "error")
        return redirect(url_for("schedule"))
    reason = request.form.get("reason", "Slot cancelled by doctor").strip() or "Slot cancelled by doctor"
    data, status = call_doctor_api(
        "POST", f"/doctors/me/slots/{slot_id}/cancel", json={"reason": reason}
    )
    if status == 200:
        count = data.get("count", data.get("appointments_cancelled", 0))
        flash(f"Slot cancelled. {count} appointment(s) affected.", "success")
    else:
        flash(data.get("message", "Unable to cancel slot."), "error")
    return redirect(url_for("schedule", date=request.form.get("schedule_date") or None,
                          view=request.form.get("calendar_view") or None))


@app.route("/doctor/slots/<int:slot_id>/block", methods=["POST"])
@doctor_required
def doctor_block_slot(slot_id):
    if not dashboard_csrf_valid():
        flash("Your request could not be verified. Refresh the page and try again.", "error")
        return redirect(url_for("schedule"))
    reason = request.form.get("reason", "Blocked by doctor").strip() or "Blocked by doctor"
    data, status = call_doctor_api(
        "POST", f"/doctors/me/slots/{slot_id}/block", json={"reason": reason}
    )
    if status == 200:
        flash("Slot blocked. It is unavailable for patient booking.", "success")
    else:
        flash(data.get("message", "Unable to block slot."), "error")
    return redirect(url_for("schedule", date=request.form.get("schedule_date") or None,
                          view=request.form.get("calendar_view") or None))


@app.route("/doctor/slots/<int:slot_id>/reactivate", methods=["POST"])
@doctor_required
def doctor_reactivate_slot(slot_id):
    if not dashboard_csrf_valid():
        flash("Your request could not be verified. Refresh the page and try again.", "error")
        return redirect(url_for("schedule"))
    data, status = call_doctor_api(
        "POST", f"/doctor/slots/{slot_id}/reactivate", json={}
    )
    if status == 200:
        flash("Cancelled slot reactivated and available for new bookings.", "success")
    else:
        flash(data.get("message", "Unable to reactivate this slot."), "error")
    return redirect(url_for(
        "schedule",
        date=request.form.get("schedule_date") or None,
        view=request.form.get("calendar_view") or None,
    ))


@app.route("/doctors")
@patient_required
def doctor_search():
    filters = {
        "name": request.args.get("name", "").strip(),
        "hospital": request.args.get("hospital", "").strip(),
        "speciality": request.args.get("speciality", "").strip(),
        "city": request.args.get("city", "").strip(),
        "page": request.args.get("page", "1"),
        "page_size": "10",
    }
    data, status = call_doctor_api("GET", "/doctors", params=filters)
    if status != 200:
        flash(data.get("message", "Unable to search doctors."), "error")
        data = {"doctors": [], "pagination": {"page": 1, "total_pages": 0}}
    return render_template("doctor_search.html", doctors=data.get("doctors", []),
                           pagination=data.get("pagination", {}), filters=filters,
                           active_page="doctor_search")



@app.route("/doctors/<int:doctor_id>")
@patient_required
def doctor_detail(doctor_id):
    data, status = call_doctor_api("GET", f"/doctors/{doctor_id}")
    if status != 200:
        flash(data.get("message", "Unable to load doctor profile."), "error")
        return redirect(url_for("doctor_search"))

    doctor = data.get("doctor", {})

    today = datetime.now(IST).date()
    today_iso = today.isoformat()

    selected_date = request.args.get(
        "selected_date",
        request.args.get("start_date", today_iso),
    )

    try:
        selected_day = date.fromisoformat(selected_date)

        if selected_day < today:
            flash("Past dates cannot be selected.", "warning")
            selected_day = today

    except (TypeError, ValueError):
        flash("Invalid date. Showing today's availability.", "warning")
        selected_day = today

    selected_date = selected_day.isoformat()

    consultation_type_id = request.args.get("consultation_type_id", "").strip()

    params = {
        "start_date": selected_date,
        "end_date": selected_date,
    }

    if consultation_type_id:
        params["consultation_type_id"] = consultation_type_id

    slots_data, slots_status = call_doctor_api(
        "GET",
        f"/doctors/{doctor_id}/slots",
        params=params,
    )

    slots = slots_data.get("slots", []) if slots_status == 200 else []

    # Enrich the slot cards with this patient's own booking/waitlist state.
    # These are patient-scoped APIs, so no other patient's data is exposed.
    appointments_data, appointments_status = call_doctor_api(
        "GET", "/patients/me/appointments"
    )
    confirmed_slot_ids = {
        int(item["slot_id"])
        for item in appointments_data.get("appointments", [])
        if item.get("status") == "CONFIRMED" and item.get("slot_id") is not None
    } if appointments_status == 200 else set()

    waitlists_data, waitlists_status = call_doctor_api(
        "GET", "/patients/me/waitlists"
    )
    active_waitlist_by_slot = {
        int(item["slot_id"]): item.get("status", "WAITING")
        for item in waitlists_data.get("waitlists", [])
        if item.get("slot_id") is not None
    } if waitlists_status == 200 else {}

    for slot in slots:
        slot_id = int(slot["slot_id"])
        slot["patient_has_booked"] = slot_id in confirmed_slot_ids
        slot["patient_waitlist_status"] = active_waitlist_by_slot.get(slot_id)
        slot["booking_key"] = secrets.token_urlsafe(24)

    if slots_status != 200:
        flash(
            slots_data.get("message", "Unable to load slot availability."),
            "error",
        )

    # Group the selected day's slots by IST time of day.
    periods = {
        "Morning": [],
        "Afternoon": [],
        "Evening": [],
    }

    for slot in slots:
        start_at = datetime.fromisoformat(
            slot["start_at"].replace("Z", "+00:00")
        )

        if start_at.tzinfo is not None:
            start_at = start_at.astimezone(IST)

        hour = start_at.hour

        if hour < 12:
            period = "Morning"
        elif hour < 17:
            period = "Afternoon"
        else:
            period = "Evening"

        periods[period].append(slot)

    slots_by_period = [
        {"name": name, "slots": period_slots}
        for name, period_slots in periods.items()
        if period_slots
    ]

    previous_date = (selected_day - timedelta(days=1)).isoformat()
    next_date = (selected_day + timedelta(days=1)).isoformat()

    return render_template(
        "doctor_detail.html",
        doctor=doctor,
        slots_by_period=slots_by_period,
        selected_date=selected_date,
        previous_date=previous_date,
        next_date=next_date,
        today=today_iso,
        consultation_type_id=consultation_type_id,
        csrf_token=dashboard_csrf_token(),
        active_page="doctor_search",
    )


@app.route("/dashboard")
@doctor_required
def dashboard():
    now = datetime.now(IST)
    today = now.date()
    range_end = today + timedelta(days=7)

    profile, profile_status = call_doctor_api("GET", "/doctor/profile")
    if profile_status != 200:
        flash(profile.get("message", "Unable to load your doctor profile."), "error")
        profile = {}

    slots_data, slots_status = call_doctor_api(
        "GET",
        "/doctor/slots",
        params={
            "start_at": datetime.combine(today, datetime.min.time()).isoformat(timespec="minutes"),
            "end_at": datetime.combine(range_end, datetime.min.time()).isoformat(timespec="minutes"),
        },
    )
    slots = slots_data.get("slots", []) if slots_status == 200 else []
    if slots_status != 200:
        app.logger.warning("Dashboard upcoming slots unavailable: %s", slots_data.get("message"))

    types, types_status, types_data = get_active_consultation_types()
    if types_status != 200:
        types = []
        app.logger.warning("Dashboard consultation types unavailable: %s", types_data.get("message"))
    type_names = {int(item["consultation_type_id"]): item.get("type_name", "Consultation") for item in types}

    patterns_data, patterns_status = call_doctor_api(
        "GET", "/doctor/availability-patterns", params={"status": "ACTIVE"}
    )
    patterns = patterns_data.get("availability_patterns", []) if patterns_status == 200 else []

    today_slots = [
        item for item in slots
        if str(item.get("start_at", ""))[:10] == today.isoformat()
    ]
    booked_count = sum(int(item.get("booked_count", 0)) for item in slots)

    upcoming_slots = []
    for item in slots:
        item = dict(item)
        try:
            item["consultation_type_name"] = type_names.get(
                int(item.get("consultation_type_id")), "Consultation"
            )
        except (TypeError, ValueError):
            item["consultation_type_name"] = "Consultation"
        upcoming_slots.append(item)
    upcoming_slots = upcoming_slots[:6]

    return render_template(
        "dashboard.html",
        profile=profile,
        today=today.isoformat(),
        today_slots_count=len(today_slots),
        booked_count=booked_count,
        consultation_type_count=len(types),
        availability_count=len(patterns),
        upcoming_slots=upcoming_slots,
        slots_loaded=slots_status == 200,
        active_page="dashboard",
    )


@app.route("/profile")
@doctor_required
def profile():
    data, status = call_doctor_api("GET", "/doctor/profile")
    if status != 200:
        flash(data.get("message", "Unable to load profile."), "error")
        return redirect(url_for("dashboard"))
    return render_template("profile.html", profile=data, active_page="profile")


@app.route("/profile/edit", methods=["GET", "POST"])
@doctor_required
def edit_profile():
    if request.method == "POST":
        speciality_text = request.form.get("speciality_ids", "").strip()
        try:
            speciality_ids = [int(value.strip()) for value in speciality_text.split(",") if value.strip()]
        except ValueError:
            flash("Enter valid speciality IDs separated by commas.", "error")
            return redirect(url_for("edit_profile"))

        try:
            experience_years = int(request.form.get("experience_years", "0"))
        except (TypeError, ValueError):
            flash("Enter a valid number of experience years.", "error")
            return redirect(url_for("edit_profile"))

        payload = {
            "full_name": request.form.get("full_name", "").strip(),
            "qualifications": request.form.get("qualifications", "").strip(),
            "experience_years": experience_years,
            "bio": request.form.get("bio", "").strip(),
            "hospital_id": request.form.get("hospital_id", "").strip(),
            "speciality_ids": speciality_ids,
        }

        uploaded_file = request.files.get("profile_photo")
        if uploaded_file and uploaded_file.filename:
            allowed_types = {"image/jpeg", "image/png", "image/webp"}
            if uploaded_file.mimetype not in allowed_types:
                flash("Only JPEG, PNG, and WEBP images are allowed.", "error")
                return redirect(url_for("edit_profile"))

            photo_bytes = uploaded_file.read()
            if not photo_bytes:
                flash("The selected photo is empty.", "error")
                return redirect(url_for("edit_profile"))
            if len(photo_bytes) > 5 * 1024 * 1024:
                flash("Profile photo must be 5 MB or smaller.", "error")
                return redirect(url_for("edit_profile"))

            upload_info, upload_status = call_doctor_api(
                "POST",
                "/doctor/profile/photo-upload-url",
                json={
                    "content_type": uploaded_file.mimetype,
                    "content_length": len(photo_bytes),
                },
            )
            if upload_status != 200 or not upload_info.get("upload_url") or not upload_info.get("photo_key"):
                flash(upload_info.get("message", "Could not generate a photo upload URL."), "error")
                return redirect(url_for("edit_profile"))

            try:
                upload_response = requests.put(
                    upload_info["upload_url"],
                    data=photo_bytes,
                    headers={
                        "Content-Type": upload_info["content_type"],
                        "Content-Length": str(len(photo_bytes)),
                    },
                    timeout=30,
                )
                upload_response.raise_for_status()
            except requests.RequestException:
                app.logger.exception("Profile photo upload to S3 failed")
                flash("Photo upload failed. Please try again.", "error")
                return redirect(url_for("edit_profile"))

            payload["profile_photo_key"] = upload_info["photo_key"]

        data, status = call_doctor_api("PUT", "/doctor/profile", json=payload)
        if status == 200:
            flash("Profile updated successfully.", "success")
            return redirect(url_for("profile"))
        flash(data.get("message", "Unable to update profile."), "error")

    data, status = call_doctor_api("GET", "/doctor/profile")
    if status != 200:
        flash(data.get("message", "Unable to load profile."), "error")
        return redirect(url_for("profile"))
    return render_template("profile_edit.html", profile=data, active_page="profile")


@app.route("/consultation-types", methods=["GET", "POST"])
@doctor_required
def consultation_types():
    if request.method == "POST":
        payload = {
            "catalogue_id": request.form.get("catalogue_id"),
            "description": request.form.get("description", "").strip(),
            "capacity": request.form.get("capacity", 1),
            "consultation_fee": request.form.get("consultation_fee", 0),
        }
        data, status = call_doctor_api("POST", "/doctor/consultation-types", json=payload)
        if status == 201:
            flash("Consultation type created successfully.", "success")
            return redirect(url_for("consultation_types"))
        flash(data.get("message", "Unable to create consultation type."), "error")

    data, status = call_doctor_api("GET", "/doctor/consultation-types")
    catalogue_types = data.get("catalogue", [])
    if status != 200:
        flash(data.get("message", "Unable to load consultation types."), "error")
        types = []
    else:
        types = data.get("consultation_types", [])
    return render_template(
        "consultation_types.html",
        consultation_types=types,
        catalogue_types=catalogue_types,
        active_page="consultation_types",
    )


@app.route("/consultation-types/<int:type_id>/update", methods=["POST"])
@doctor_required
def update_consultation_type(type_id):
    payload = {
        "description": request.form.get("description", "").strip(),
        "capacity": request.form.get("capacity", 1),
        "consultation_fee": request.form.get("consultation_fee", 0),
    }
    data, status = call_doctor_api(
        "PUT", f"/doctor/consultation-types/{type_id}", json=payload
    )
    if status == 200:
        flash("Consultation type updated.", "success")
    else:
        flash(data.get("message", "Unable to update consultation type."), "error")
    return redirect(url_for("consultation_types"))


@app.route("/consultation-types/<int:type_id>/delete", methods=["POST"])
@doctor_required
def delete_consultation_type(type_id):
    data, status = call_doctor_api("DELETE", f"/doctor/consultation-types/{type_id}")
    if status == 200:
        flash(
            "Consultation type permanently deleted. "
            f"{data.get('slots_deleted', 0)} generated slot(s) and "
            f"{data.get('availability_patterns_deleted', 0)} availability pattern(s) removed.",
            "success" if not data.get("inventory_cleanup_pending") else "warning",
        )
        if data.get("inventory_cleanup_pending"):
            flash(
                "Slot inventory cleanup is queued and will be retried automatically.",
                "warning",
            )
    else:
        flash(data.get("message", "Unable to delete consultation type."), "error")
    return redirect(url_for("consultation_types"))


@app.route("/availability", methods=["GET", "POST"])
@doctor_required
def availability():
    if request.method == "POST":
        try:
            payload = {
                "consultation_type_id": int(request.form.get("consultation_type_id", "")),
                "day_of_week": int(request.form.get("day_of_week", "")),
                "start_time": request.form.get("start_time", "").strip(),
                "end_time": request.form.get("end_time", "").strip(),
                "status": "ACTIVE",
            }
        except (TypeError, ValueError):
            flash("Select a valid consultation type and day.", "error")
            return redirect(url_for("availability"))

        data, status = call_doctor_api(
            "POST", "/doctor/availability-patterns", json=payload
        )
        if status == 201:
            flash("Weekly availability pattern created.", "success")
            return redirect(url_for("availability"))
        flash(data.get("message", "Unable to create availability pattern."), "error")

    patterns_data, patterns_status = call_doctor_api(
        "GET", "/doctor/availability-patterns"
    )
    all_types_data, types_status = call_doctor_api(
        "GET", "/doctor/consultation-types"
    )

    patterns_loaded = patterns_status == 200
    types_loaded = types_status == 200
    patterns = patterns_data.get("availability_patterns", []) if patterns_loaded else []
    all_types = all_types_data.get("consultation_types", []) if types_loaded else []
    type_map = {int(item["consultation_type_id"]): item for item in all_types}
    active_types = [item for item in all_types if item.get("status") == "ACTIVE"]

    for pattern in patterns:
        consultation = type_map.get(int(pattern.get("consultation_type_id", 0)))
        pattern["consultation_type_name"] = (
            consultation.get("type_name") if consultation else "Unavailable consultation type"
        )
        pattern["consultation_type_active"] = bool(
            consultation and consultation.get("status") == "ACTIVE"
        )
        pattern["consultation_type_status"] = consultation.get("status") if consultation else "UNKNOWN"

    return render_template(
        "availability.html",
        availability_patterns=patterns,
        consultation_types=active_types,
        availability_patterns_loaded=patterns_loaded,
        consultation_types_loaded=types_loaded,
        active_page="availability",
    )


@app.route("/availability/<int:pattern_id>/update", methods=["POST"])
@doctor_required
def update_availability(pattern_id):
    try:
        payload = {
            "consultation_type_id": int(request.form.get("consultation_type_id", "")),
            "day_of_week": int(request.form.get("day_of_week", "")),
            "start_time": request.form.get("start_time", "").strip(),
            "end_time": request.form.get("end_time", "").strip(),
            "status": request.form.get("status", "ACTIVE"),
        }
    except (TypeError, ValueError):
        flash("Invalid availability details.", "error")
        return redirect(url_for("availability"))

    data, status = call_doctor_api(
        "PUT", f"/doctor/availability-patterns/{pattern_id}", json=payload
    )
    if status == 200:
        flash(
            "Availability updated. "
            f"{data.get('slots_created', 0)} slot(s) created, "
            f"{data.get('slots_cancelled', 0)} obsolete slot(s) cancelled, "
            f"{data.get('slots_reopened', 0)} slot(s) reopened. "
            "Booked appointments are preserved.",
            "success",
        )
    else:
        flash(data.get("message", "Unable to update availability pattern."), "error")
    return redirect(url_for("availability"))


@app.route("/availability/<int:pattern_id>/deactivate", methods=["POST"])
@doctor_required
def deactivate_availability(pattern_id):
    data, status = call_doctor_api(
        "DELETE", f"/doctor/availability-patterns/{pattern_id}"
    )
    if status == 200:
        flash(
            "Availability pattern removed. "
            f"{data.get('slots_cancelled', 0)} future unbooked slot(s) cancelled. "
            "Already-booked appointments are preserved.",
            "success",
        )
    else:
        flash(data.get("message", "Unable to remove availability pattern."), "error")
    return redirect(url_for("availability"))


@app.route("/schedule", methods=["GET", "POST"])
@doctor_required
def schedule():
    """Render a day, week, or month calendar using the live doctor day-view API."""
    if request.method == "POST":
        selected_date = (
            request.form.get("schedule_date")
            or datetime.now(IST).date().isoformat()
        )
        selected_view = request.form.get("calendar_view", "day")
        if selected_view not in {"day", "week", "month"}:
            selected_view = "day"

        try:
            consultation_type_id = int(request.form.get("consultation_type_id", ""))
            start_at = datetime.fromisoformat(request.form.get("start_at", "").strip())
            if start_at.tzinfo:
                start_at = start_at.astimezone(IST).replace(tzinfo=None)
            selected_date = start_at.date().isoformat()
            payload = {
                "consultation_type_id": consultation_type_id,
                "start_at": start_at.isoformat(timespec="minutes"),
            }
        except (TypeError, ValueError):
            flash("Choose a consultation type and a valid start date/time.", "error")
            return redirect(url_for(
                "schedule", date=selected_date, view=selected_view
            ))

        data, status = call_doctor_api("POST", "/doctor/slots", json=payload)
        if status == 201:
            flash(
                f"Slot #{data.get('slot_id')} created. It ends at {data.get('end_at')}.",
                "success",
            )
            return redirect(url_for(
                "schedule", date=selected_date, view=selected_view
            ))
        flash(data.get("message", "Unable to create the slot."), "error")

    selected_date_text = (
        request.args.get("date") or datetime.now(IST).date().isoformat()
    )
    try:
        selected_day = date.fromisoformat(selected_date_text)
    except (TypeError, ValueError):
        selected_day = datetime.now(IST).date()
        selected_date_text = selected_day.isoformat()
        flash("Invalid date selected. Showing today instead.", "error")

    view = (request.args.get("view") or "week").lower()
    if view not in {"day", "week", "month"}:
        view = "week"

    # Calculate the exact inclusive date range to display.
    if view == "day":
        range_start = selected_day
        range_end = selected_day
        display_title = selected_day.strftime("%A, %d %B %Y")
    elif view == "week":
        range_start = selected_day - timedelta(days=selected_day.weekday())
        range_end = range_start + timedelta(days=6)
        display_title = (
            f"{range_start.strftime('%d %b')} – "
            f"{range_end.strftime('%d %b %Y')}"
        )
    else:
        month_first = selected_day.replace(day=1)
        next_month = (
            month_first.replace(year=month_first.year + 1, month=1)
            if month_first.month == 12
            else month_first.replace(month=month_first.month + 1)
        )
        month_last = next_month - timedelta(days=1)
        range_start = month_first - timedelta(days=month_first.weekday())
        range_end = month_last + timedelta(days=(6 - month_last.weekday()))
        display_title = selected_day.strftime("%B %Y")

    # The month grid can span at most 42 days (six calendar rows).
    day_count = (range_end - range_start).days + 1
    if day_count > 42:
        flash("The selected calendar range is too large.", "error")
        range_start = selected_day - timedelta(days=selected_day.weekday())
        range_end = range_start + timedelta(days=6)
        view = "week"
        day_count = 7

    api_data, api_status = call_doctor_api(
        "GET",
        "/doctor/day-view",
        params={
            "start_date": range_start.isoformat(),
            "end_date": range_end.isoformat(),
        },
    )
    slots = api_data.get("slots", []) if api_status == 200 else []
    if api_status != 200:
        flash(
            api_data.get("message", "Unable to load the selected calendar range."),
            "error",
        )

    # Group the API's live slots by local calendar date for the template.
    slots_by_date = {}
    for slot in slots:
        start_value = slot.get("start_at")
        if not start_value:
            continue
        try:
            parsed_start = (
                start_value
                if isinstance(start_value, datetime)
                else datetime.fromisoformat(str(start_value).replace("Z", "+00:00"))
            )
            if parsed_start.tzinfo:
                parsed_start = parsed_start.astimezone(IST)
            slot_day = parsed_start.date()
        except (TypeError, ValueError):
            continue
        slots_by_date.setdefault(slot_day, []).append(slot)

    calendar_days = []
    current_day = range_start
    while current_day <= range_end:
        day_slots = sorted(
            slots_by_date.get(current_day, []),
            key=lambda item: str(item.get("start_at", "")),
        )
        calendar_days.append({
            "date": current_day,
            "date_iso": current_day.isoformat(),
            "is_selected": current_day == selected_day,
            "is_today": current_day == datetime.now(IST).date(),
            "slots": day_slots,
            "appointment_count": sum(
                len(item.get("appointments", [])) for item in day_slots
            ),
        })
        current_day += timedelta(days=1)

    consultation_types, types_status, types_data = get_active_consultation_types()
    if types_status != 200:
        flash(types_data.get("message", "Unable to load consultation types."), "error")

    return render_template(
        "schedule.html",
        selected_date=selected_date_text,
        selected_day=selected_day,
        today_iso=datetime.now(IST).date().isoformat(),
        previous_date=(
            selected_day - timedelta(days=1) if view == "day"
            else selected_day - timedelta(days=7) if view == "week"
            else shift_calendar_month(selected_day.replace(day=1), -1)
        ).isoformat(),
        next_date=(
            selected_day + timedelta(days=1) if view == "day"
            else selected_day + timedelta(days=7) if view == "week"
            else shift_calendar_month(selected_day.replace(day=1), 1)
        ).isoformat(),
        previous_period_label=("Previous day" if view == "day" else "Previous week" if view == "week" else "Previous month"),
        next_period_label=("Next day" if view == "day" else "Next week" if view == "week" else "Next month"),
        calendar_view=view,
        display_title=display_title,
        range_start=range_start,
        range_end=range_end,
        calendar_days=calendar_days,
        slots=slots,
        consultation_types=consultation_types,
        schedule_loaded=api_status == 200,
        csrf_token=dashboard_csrf_token(),
        active_page="schedule",
    )

@app.route("/blackout-dates/<int:blackout_id>/delete", methods=["POST"])
@doctor_required
def delete_blackout_date_view(blackout_id):
    if not dashboard_csrf_valid():
        flash("Your request could not be verified. Refresh the page and try again.", "error")
        return redirect(url_for("blackout_dates"))

    data, status = call_doctor_api(
        "DELETE", f"/doctor/blackout-dates/{blackout_id}"
    )
    if status == 200:
        flash(
            "Blackout removed. "
            f"{data.get('slots_restored', 0)} future slot(s) restored.",
            "success",
        )
    else:
        flash(data.get("message", "Unable to remove the blackout period."), "error")
    return redirect(url_for("blackout_dates"))


@app.route("/blackout-dates", methods=["GET", "POST"])
@doctor_required
def blackout_dates():
    preview_data = None
    form_values = {"start_at": "", "end_at": "", "reason": ""}

    if request.method == "POST":
        if not dashboard_csrf_valid():
            flash("Your request could not be verified. Refresh the page and try again.", "error")
            return redirect(url_for("blackout_dates"))

        start_value = request.form.get("start_at", "").strip()
        end_value = request.form.get("end_at", "").strip()
        reason = request.form.get("reason", "").strip()
        form_values = {
            "start_at": start_value,
            "end_at": end_value,
            "reason": reason,
        }
        try:
            start_at = datetime.fromisoformat(start_value)
            end_at = datetime.fromisoformat(end_value)
            if end_at <= start_at:
                raise ValueError("The end date/time must be later than the start date/time.")
            if start_at.tzinfo:
                start_at = start_at.astimezone(IST).replace(tzinfo=None)
            if end_at.tzinfo:
                end_at = end_at.astimezone(IST).replace(tzinfo=None)
        except ValueError as exc:
            flash(str(exc) or "Enter valid blackout date/time values.", "error")
            return redirect(url_for("blackout_dates"))

        payload = {
            "start_at": start_at.isoformat(timespec="minutes"),
            "end_at": end_at.isoformat(timespec="minutes"),
            "reason": reason or None,
        }

        if request.form.get("confirm_blackout") == "1":
            data, status = call_doctor_api(
                "POST", "/doctors/me/blackouts/activate", json=payload
            )
            if status == 201:
                flash(
                    "Blackout activated. "
                    f"{data.get('slots_blocked', 0)} slot(s) blocked, "
                    f"{data.get('appointments_cancelled', 0)} appointment(s) cancelled, "
                    f"total refund entitlement: ₹{data.get('refund_total', '0.00')}. "
                    "Positive amounts are recorded in the refund ledger; no payment transfer is initiated here.",
                    "success",
                )
                return redirect(url_for("blackout_dates"))
            flash(data.get("message", "Unable to activate the blackout period."), "error")
            preview_data, preview_status = call_doctor_api(
                "POST", "/doctors/me/blackouts/preview", json=payload
            )
            if preview_status != 200:
                preview_data = None
        else:
            preview_data, status = call_doctor_api(
                "POST", "/doctors/me/blackouts/preview", json=payload
            )
            if status != 200:
                flash(preview_data.get("message", "Unable to preview the blackout period."), "error")
                preview_data = None

    data, status = call_doctor_api("GET", "/doctor/blackout-dates")
    blackouts = data.get("blackout_dates", []) if status == 200 else []
    if status != 200:
        flash(data.get("message", "Unable to load blackout dates."), "error")

    return render_template(
        "blackout_dates.html",
        blackout_dates=blackouts,
        blackouts_loaded=status == 200,
        blackout_preview=preview_data,
        blackout_form_values=form_values,
        csrf_token=dashboard_csrf_token(),
        active_page="blackout_dates",
    )


@app.route("/notifications")
def notifications():
    role = session.get("role")
    if role == "PATIENT":
        if not session.get("access_token"):
            return redirect(url_for("login", role="patient"))
    elif role == "DOCTOR":
        if not session.get("access_token"):
            return redirect(url_for("login", role="doctor"))
    else:
        return redirect(url_for("index"))

    data, status = call_doctor_api("GET", "/notifications")
    items = data.get("notifications", []) if status == 200 else []
    if status != 200:
        flash(data.get("message", "Unable to load notifications."), "error")
    return render_template(
        "notifications.html",
        notifications=items,
        unread_count=sum(1 for item in items if not item.get("is_read")),
        active_page="notifications",
        role_label="PATIENT" if role == "PATIENT" else "DOCTOR",
    )


@app.route("/notifications/<int:notification_id>/read", methods=["POST"])
def mark_notification_read(notification_id):
    if not session.get("access_token") or session.get("role") not in ("PATIENT", "DOCTOR"):
        return redirect(url_for("index"))
    if not dashboard_csrf_valid():
        flash("Your session token expired. Please try again.", "error")
        return redirect(url_for("notifications"))
    data, status = call_doctor_api("POST", f"/notifications/{notification_id}/read", json={})
    if status == 200:
        flash("Notification marked as read.", "success")
    else:
        flash(data.get("message", "Unable to update notification."), "error")
    return redirect(url_for("notifications"))


@app.route("/notifications/read-all", methods=["POST"])
def mark_all_notifications_read():
    if not session.get("access_token") or session.get("role") not in ("PATIENT", "DOCTOR"):
        return redirect(url_for("index"))
    if not dashboard_csrf_valid():
        flash("Your session token expired. Please try again.", "error")
        return redirect(url_for("notifications"))
    data, status = call_doctor_api("POST", "/notifications/read-all", json={})
    if status == 200:
        flash("All notifications marked as read.", "success")
    else:
        flash(data.get("message", "Unable to update notifications."), "error")
    return redirect(url_for("notifications"))


@app.route("/logout", methods=["GET", "POST"])
def logout():
    refresh_token = session.get("refresh_token")
    logout_status = None
    logout_data = {}

    if session.get("access_token") and refresh_token:
        logout_data, logout_status = call_doctor_api(
            "POST",
            "/logout",
            json={"refreshToken": refresh_token},
        )

    if logout_status == 200:
        session.clear()
        flash("You have been securely signed out.", "success")
    else:
        app.logger.warning(
            "Server-side logout was not confirmed: status=%s, message=%s",
            logout_status,
            logout_data.get("message", "No response"),
        )
        session.clear()

        if logout_status is None:
            flash(
                "You have been signed out locally. Server-side logout could not be reached.",
                "warning",
            )
        else:
            flash(
                "You have been signed out locally. Server-side logout could not be confirmed. Please sign in again.",
                "warning",
            )
    return redirect(url_for("index"))


@app.route("/patient/reschedule-operations/<operation_id>")
@patient_required
def patient_reschedule_operation(operation_id):
    try:
        operation_id = str(uuid.UUID(operation_id))
    except (ValueError, TypeError):
        flash("Invalid reschedule operation reference.", "error")
        return redirect(url_for("patient_appointments"))
    data, status = call_doctor_api("GET", f"/reschedule-operations/{operation_id}")
    if status != 200:
        flash(data.get("message", "Unable to load reschedule status."), "error")
        return redirect(url_for("patient_appointments"))
    operation = data.get("operation", {})
    return render_template(
        "patient_reschedule_operation.html",
        operation=operation,
        csrf_token=dashboard_csrf_token(),
        active_page="patient_appointments",
    )


@app.route("/patient/waitlists")
@patient_required
def patient_waitlists():
    data, status = call_doctor_api("GET", "/patients/me/waitlists")
    waitlists = data.get("waitlists", []) if status == 200 else []
    if status != 200:
        flash(data.get("message", "Unable to load your waitlists."), "error")
    return render_template(
        "patient_waitlists.html", waitlists=waitlists,
        csrf_token=dashboard_csrf_token(), active_page="patient_waitlists",
    )


@app.route("/patient/waitlists/<int:slot_id>/leave", methods=["POST"])
@patient_required
def patient_leave_waitlist(slot_id):
    if not dashboard_csrf_valid():
        flash("Your request could not be verified.", "error")
        return redirect(url_for("patient_waitlists"))
    data, status = call_doctor_api("DELETE", f"/slots/{slot_id}/waitlist")
    flash(data.get("message", "Waitlist updated." if status == 200 else "Unable to leave waitlist."), "success" if status == 200 else "error")
    return redirect(url_for("patient_waitlists"))


@app.route("/patient/waitlist-offers/<int:offer_id>/<action>", methods=["POST"])
@patient_required
def patient_respond_waitlist_offer(offer_id, action):
    if action not in ("accept", "decline") or not dashboard_csrf_valid():
        flash("Your request could not be verified.", "error")
        return redirect(url_for("patient_waitlists"))
    data, status = call_doctor_api("POST", f"/waitlist-offers/{offer_id}/{action}", json={})
    flash(data.get("message", "Offer response recorded." if status == 200 else "Unable to respond to offer."), "success" if status == 200 else "error")
    return redirect(url_for("patient_waitlists"))


@app.route("/patient/appointments/<int:appointment_id>/reschedule", methods=["POST"])
@patient_required
def patient_submit_reschedule(appointment_id):
    if not dashboard_csrf_valid():
        flash("Your request could not be verified.", "error")
        return redirect(url_for("patient_appointment_detail", appointment_id=appointment_id))
    target_slot_id = request.form.get("target_slot_id", "").strip()
    if not target_slot_id.isdigit():
        flash("Enter a valid target slot ID.", "error")
        return redirect(url_for("patient_appointment_detail", appointment_id=appointment_id))
    idempotency_key = request.form.get("idempotency_key", "").strip()
    if not idempotency_key or len(idempotency_key) > 128:
        flash("Refresh the appointment page and try again.", "error")
        return redirect(url_for("patient_appointment_detail", appointment_id=appointment_id))
    data, status = call_doctor_api(
        "POST", f"/appointments/{appointment_id}/reschedule",
        json={"target_slot_id": int(target_slot_id), "reason": request.form.get("reason", "Patient requested reschedule")},
        headers={"Idempotency-Key": idempotency_key},
    )
    if status == 202 and data.get("operation_id"):
        return redirect(url_for("patient_reschedule_operation", operation_id=data["operation_id"]))
    flash(data.get("message", "Unable to reschedule appointment."), "error")
    return redirect(url_for("patient_appointment_detail", appointment_id=appointment_id))


@app.route("/patient/waitlists/join/<int:slot_id>", methods=["POST"])
@patient_required
def patient_join_waitlist(slot_id):
    if not dashboard_csrf_valid():
        flash("Your request could not be verified.", "error")
        return redirect(url_for("doctor_search"))
    data, status = call_doctor_api("POST", f"/slots/{slot_id}/waitlist", json={})
    flash(data.get("message", "Joined the waitlist." if status in (200, 201) else "Unable to join the waitlist."), "success" if status in (200, 201) else "error")
    return redirect(request.referrer or url_for("patient_waitlists"))


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5000")),
        debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true",
    )
