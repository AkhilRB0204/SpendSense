"""
SpendSense load test: a realistic mix of people using the app.

    venv/bin/locust -f loadtest/locustfile.py --host http://127.0.0.1:8765

Run it only against the local server from loadtest/serve.py (local database, Claude mocked,
rate limits off). loadtest/run.py drives the 10 / 50 / 100-user runs and the stress ramp.

- 4 in 5 users are registered: they log in once (bcrypt) and then use the app.
- 1 in 5 starts a guest demo (which seeds sample data) and does the same.
- Each user then, with think time between actions: opens the dashboard (summary, trend, budget
  alerts, goals card), lists expenses, adds an expense, checks budgets and bills, and sometimes
  asks the assistant.

Set STRESS=1 to replace the fixed user count with the stepped ramp in StressShape.
"""
import os
import random
from datetime import date

from locust import FastHttpUser, LoadTestShape, between, events, task

PASSWORD = "LoadTest1!"
SEEDED_USERS = int(os.getenv("LOADTEST_SEEDED_USERS", "300"))
QUESTIONS = [
    "How much did I spend this month?",
    "How much did I spend on food last month?",
    "Am I over budget?",
    "Show my spending trend",
    "What's my highest spending category?",
    "How much did I spend on food compared to last month, and where should I cut back?",
    "Am I on track for my goals?",
    "Forecast my spending",
]


class SpendSenseUser(FastHttpUser):
    abstract = True
    wait_time = between(1, 4)          # think time between actions
    network_timeout = 30.0
    connection_timeout = 10.0

    def on_start(self):
        self.headers = {}
        self.categories = []
        self.ensure_signed_in()

    def ensure_signed_in(self) -> bool:
        """A person whose sign-in failed tries again rather than using the app without a token
        (which would only add 401s). Each failed attempt is still counted as a failure."""
        if not self.headers:
            self.sign_in()
            if self.headers:
                r = self.client.get("/categories", headers=self.headers, name="GET /categories")
                if r.status_code == 200:
                    self.categories = [c["category_id"] for c in r.json()]
        return bool(self.headers)

    def sign_in(self):
        raise NotImplementedError

    # ------------------------------------------------------------------ actions
    @task(5)
    def dashboard(self):
        if not self.ensure_signed_in():
            return
        today = date.today()
        h = self.headers
        self.client.get(f"/expenses/summary?month={today.month}&year={today.year}", headers=h,
                        name="GET /expenses/summary")
        self.client.get("/expenses/trend?months=6", headers=h, name="GET /expenses/trend")
        self.client.get("/budgets/alerts", headers=h, name="GET /budgets/alerts")
        self.client.get("/goals/summary", headers=h, name="GET /goals/summary")

    @task(3)
    def list_expenses(self):
        if not self.ensure_signed_in():
            return
        self.client.get("/expenses", headers=self.headers, name="GET /expenses")

    @task(2)
    def add_expense(self):
        if not self.ensure_signed_in():
            return
        if not self.categories:
            return
        body = {"category_id": random.choice(self.categories), "amount": f"{random.uniform(2, 80):.2f}",
                "description": f"lt-{random.randint(0, 10**9)}"}   # "lt-" marks load-test rows
        self.client.post("/expenses", json=body, headers=self.headers, name="POST /expenses")

    @task(2)
    def budgets(self):
        if not self.ensure_signed_in():
            return
        self.client.get("/budgets/status", headers=self.headers, name="GET /budgets/status")

    @task(1)
    def bills(self):
        if not self.ensure_signed_in():
            return
        self.client.get("/bills/upcoming", headers=self.headers, name="GET /bills/upcoming")

    @task(1)
    def ask_assistant(self):
        if not self.ensure_signed_in():
            return
        self.client.post("/ai/query", json={"query": random.choice(QUESTIONS)}, headers=self.headers,
                         name="POST /ai/query")


class RegisteredUser(SpendSenseUser):
    weight = 4

    def sign_in(self):
        email = f"loadtest-{random.randrange(SEEDED_USERS)}@example.test"
        r = self.client.post("/users/login", data={"username": email, "password": PASSWORD},
                             name="POST /users/login")
        if r.status_code == 200:
            self.headers = {"Authorization": f"Bearer {r.json()['access_token']}"}


class GuestUser(SpendSenseUser):
    weight = 1

    def sign_in(self):
        r = self.client.post("/users/guest", name="POST /users/guest")
        if r.status_code == 200:
            self.headers = {"Authorization": f"Bearer {r.json()['access_token']}"}


class StressShape(LoadTestShape):
    """Add STRESS_STEP users every STRESS_STEP_SECONDS, up to STRESS_MAX_USERS, then stop.
    run.py reads the per-second history to find where errors start."""
    use_common_options = False

    def __init__(self):
        super().__init__()
        self.step = int(os.getenv("STRESS_STEP", "50"))
        self.step_seconds = int(os.getenv("STRESS_STEP_SECONDS", "20"))
        self.max_users = int(os.getenv("STRESS_MAX_USERS", "1000"))

    def tick(self):
        users = (int(self.get_run_time() // self.step_seconds) + 1) * self.step
        if users > self.max_users:
            return None
        return users, max(1, self.step // 5)   # each step's new users arrive over about 5 s


if os.getenv("STRESS") != "1":
    # Locust picks up any LoadTestShape subclass in the file; only use it for stress runs
    del StressShape


@events.request.add_listener
def _count_writes(request_type, name, response, exception, **kwargs):
    """Count expenses the server confirmed, so run.py can compare them with the database."""
    if name == "POST /expenses" and exception is None and getattr(response, "status_code", 0) == 200:
        _count_writes.confirmed += 1


_count_writes.confirmed = 0


@events.quitting.add_listener
def _report_writes(environment, **kwargs):
    path = os.getenv("LOADTEST_WRITES_FILE")
    if path:
        with open(path, "w") as f:
            f.write(str(_count_writes.confirmed))
