"""Invitation-only flight search page for the Travel Agent trial."""

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import os
import re
import secrets

from flask import Flask, redirect, render_template_string, request, session, url_for

from flights_agent import search_flights

app = Flask(__name__)
app.config.update(
    MAX_CONTENT_LENGTH=4096,
    SECRET_KEY=os.getenv("TRIAL_SESSION_KEY"),
    SESSION_COOKIE_NAME="travel_trial_session",
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)
PASSWORD_DIGEST = os.getenv("TRIAL_PASSWORD_DIGEST", "")
TRIAL_USERNAME = os.getenv("TRIAL_USERNAME", "trial")
AIRPORT_CODE = re.compile(r"[A-Z]{3}")
PAGE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ "Sign in" if login else "Flight Search" }} | Travel Agent</title>
  <style>
    :root { color-scheme: light; font: 100% system-ui, sans-serif; color: #172c36; background: #edf4f6; }
    * { box-sizing: border-box; }
    body { margin: 0; }
    main { width: min(100% - 2rem, 46rem); margin: 4rem auto; }
    h1 { font-size: clamp(2rem, 6vw, 3rem); letter-spacing: -.045em; margin: 0 0 .5rem; }
    p { line-height: 1.6; }
    form, section { padding: clamp(1.25rem, 5vw, 2rem); background: white; border: 1px solid #c8d9df; border-radius: 1rem; }
    form { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 1rem; margin: 1.5rem 0; }
    label { display: grid; align-content: start; gap: .4rem; font-weight: 600; }
    label small { font-weight: 400; font-size: .875rem; }
    input, button { width: 100%; min-width: 0; min-height: 2.8rem; border-radius: .5rem; font: inherit; }
    input { padding: .5rem .65rem; border: 1px solid #78949d; color: inherit; background: #fff; }
    button { grid-column: 1 / -1; border: 0; background: #075a62; color: white; font-weight: 650; cursor: pointer; }
    :focus-visible { outline: .2rem solid #167c83; outline-offset: .2rem; }
    section h2 { margin: 0 0 .5rem; font-size: 1.25rem; }
    li { margin-block: .5rem; line-height: 1.6; }
    .note { color: #3d5660; }
    @media (max-width: 33rem) { main { margin-block: 2rem; } form { grid-template-columns: 1fr; } }
  </style>
</head>
<body>
  <main>
    {% if login %}
    <h1>Sign in</h1>
    <p class="note">Use your Travel Agent trial account to search flights.</p>
    <form method="post" action="{{ url_for('login') }}">
      <input type="hidden" name="csrf" value="{{ csrf }}">
      <label for="username">Username
        <input id="username" name="username" autocomplete="username" required>
      </label>
      <label for="password">Password
        <input id="password" type="password" name="password" autocomplete="current-password" required>
      </label>
      <button type="submit">Sign in</button>
    </form>
    {% if error %}<p role="alert">{{ error }}</p>{% endif %}
    {% else %}
    <h1>Flight search</h1>
    <p class="note">Search one-way flights. Prices are cached in US dollars and can change before booking.</p>
    <form method="post">
      <label for="origin">From
        <input id="origin" name="origin" value="{{ form.origin }}" required pattern="[A-Za-z]{3}"
          maxlength="3" placeholder="BOS" autocapitalize="characters" aria-describedby="origin-hint">
        <small id="origin-hint">Airport or city code</small>
      </label>
      <label for="destination">To
        <input id="destination" name="destination" value="{{ form.destination }}" required pattern="[A-Za-z]{3}"
          maxlength="3" placeholder="CUN" autocapitalize="characters" aria-describedby="destination-hint">
        <small id="destination-hint">Airport or city code</small>
      </label>
      <label for="depart">Departure date
        <input type="date" id="depart" name="depart" value="{{ form.depart }}" min="{{ today }}" required>
      </label>
      <label for="budget">Maximum price (USD)
        <input type="number" id="budget" name="budget" value="{{ form.budget }}" min="1"
          max="100000" step="0.01" placeholder="500">
      </label>
      <button type="submit">Search flights</button>
    </form>
    {% if title %}
    <section aria-labelledby="result">
      <h2 id="result">{{ title }}</h2>
      <p>{{ details }}</p>
      {% if offers %}
      <ul>{% for offer in offers %}<li>{{ offer }}</li>{% endfor %}</ul>
      {% endif %}
    </section>
    {% endif %}
    {% endif %}
  </main>
</body>
</html>
"""


def _validate(form, today):
    origin, destination = form["origin"], form["destination"]
    if not AIRPORT_CODE.fullmatch(origin) or not AIRPORT_CODE.fullmatch(destination):
        raise ValueError("Enter three-letter airport or city codes, such as BOS and CUN.")
    if origin == destination:
        raise ValueError("Choose different departure and arrival codes.")
    try:
        depart = date.fromisoformat(form["depart"])
    except ValueError:
        raise ValueError("Enter a valid departure date.") from None
    if depart < today:
        raise ValueError("Choose today or a future date.")
    budget = form["budget"]
    if not budget:
        return depart, None
    try:
        amount = Decimal(budget)
    except InvalidOperation:
        raise ValueError("Enter a maximum price in US dollars.") from None
    if not amount.is_finite() or not 1 <= amount <= 100000:
        raise ValueError("Enter a maximum price between 1 and 100,000 US dollars.")
    return depart, float(amount)


@app.get("/health")
def health():
    return "ok\n", 200


@app.get("/auth")
def check_session():
    """Authenticate requests that Caddy forwards to the full Travel Agent."""
    if session.get("signed_in"):
        return "", 204
    return redirect(url_for("login"), code=303)


@app.route("/login", methods=["GET", "POST"])
def login():
    if not app.secret_key or not PASSWORD_DIGEST:
        return "Trial sign-in is unavailable.\n", 503
    if session.get("signed_in"):
        return redirect(url_for("index"))
    csrf = session.get("login_csrf") or secrets.token_urlsafe(24)
    session["login_csrf"] = csrf
    if request.method == "GET":
        error = None
        if request.args.get("cookies") == "blocked":
            error = "Your browser did not keep the sign-in cookie. Open this page in a regular browser tab and allow cookies for this site."
        return render_template_string(PAGE, login=True, csrf=csrf, error=error)
    if not hmac.compare_digest(request.form.get("csrf", "").encode(), csrf.encode()):
        return render_template_string(PAGE, login=True, csrf=csrf,
                                      error="The sign-in form expired or cookies are blocked. Reload this page and try again."), 400

    username = request.form.get("username", "").strip()
    digest = hashlib.sha256(request.form.get("password", "").encode()).hexdigest()
    if not hmac.compare_digest(digest, PASSWORD_DIGEST) or username != TRIAL_USERNAME:
        return render_template_string(PAGE, login=True, csrf=csrf,
                                      error="Check your username and password."), 401
    session.clear()
    session.permanent = True
    session["signed_in"] = True
    return redirect(url_for("index", signed_in=1), code=303)


@app.route("/", methods=["GET", "POST"])
def index():
    if not session.get("signed_in"):
        if request.args.get("signed_in") == "1":
            return redirect(url_for("login", cookies="blocked"), code=303)
        return redirect(url_for("login"), code=303)
    form = {field: request.form.get(field, "").strip()
            for field in ("origin", "destination", "depart", "budget")}
    form["origin"] = form["origin"].upper()
    form["destination"] = form["destination"].upper()
    today = date.today()
    title = details = ""
    offers = []
    status = 200
    if request.method == "POST":
        try:
            depart, budget = _validate(form, today)
        except ValueError as error:
            title, details, status = "Check your search", str(error), 400
        else:
            try:
                result = search_flights(form["origin"], form["destination"], depart.isoformat(), budget)
            except Exception:
                result = ""
                app.logger.warning("Flight search failed while processing the provider response.")
            if not result.startswith("Searched "):
                title, details, status = "Search unavailable", "Please try again in a moment.", 502
            elif "No cached flight data found" in result:
                title, details = "No matching cached flights", "Try another date or a higher price limit."
            else:
                details, *offers = result.splitlines()
                title = "Cached flight prices"
    return render_template_string(PAGE, form=form, today=today.isoformat(),
                                  title=title, details=details, offers=offers), status
