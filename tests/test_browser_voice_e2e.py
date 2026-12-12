import os
import threading
import time
import pytest
from werkzeug.serving import make_server

from app import create_app
from app.extensions import db
from app.models import User, InterviewSession, Question, ConsentRecord, CURRENT_POLICY_VERSION
from seed_questions import seed_questions

CHROME_EXE = r"C:\Program Files\Google\Chrome\Application\chrome.exe"


def _has_chrome_and_playwright():
    if not os.path.exists(CHROME_EXE):
        return False
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


pytestmark = [
    pytest.mark.browser_e2e,
    pytest.mark.skipif(
        os.environ.get("RUN_BROWSER_E2E") != "1",
        reason="Set RUN_BROWSER_E2E=1 to run the real camera/microphone browser test",
    ),
    pytest.mark.skipif(
        not _has_chrome_and_playwright(),
        reason="Playwright or Google Chrome not installed on this machine",
    ),
]


@pytest.fixture(scope="module")
def live_voice_server(tmp_path_factory):
    tmp_dir = tmp_path_factory.mktemp("voice_e2e")
    db_file = tmp_dir / "e2e.db"
    app = create_app(
        test_config={
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file}",
            "TESTING": False,
            "DEBUG": False,
            "FOLLOWUP_ENABLED": False,
            "THREED_ROOM_ENABLED": False,
            "FACE_VERIFICATION_ENFORCED": False,
            "ALLOW_SELF_REGISTRATION": True,
            "SECRET_KEY": "playwright-e2e-secret",
        }
    )
    with app.app_context():
        seed_questions(json_path="data/questions.json", app=app)
        user = User(name="Browser Tester", email="browser_e2e@test.com", role="student")
        user.set_password("Password123!")
        db.session.add(user)
        db.session.flush()
        db.session.add(ConsentRecord(user_id=user.id, policy_version=CURRENT_POLICY_VERSION))
        q_ids = [q.id for q in Question.query.filter_by(type="technical").limit(4).all()]
        sess = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed")
        sess.set_question_ids(q_ids)
        db.session.add(sess)
        db.session.commit()
        uid = user.id
        sid = sess.id

    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield app, f"http://127.0.0.1:{port}", uid, sid
    server.shutdown()
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def _make_auth_cookie(app, user_id, session_id):
    from flask.sessions import SecureCookieSessionInterface
    serializer = SecureCookieSessionInterface().get_signing_serializer(app)
    return serializer.dumps({"user_id": user_id, "authorized_interview_id": session_id})


def _launch_chrome(p):
    return p.chromium.launch(
        executable_path=CHROME_EXE,
        headless=True,
        args=[
            "--use-fake-ui-for-media-stream",
            "--use-fake-device-for-media-stream",
        ],
    )


def test_chrome_auto_advance_manual_fallback_and_error_recovery(live_voice_server):
    """
    Real Chrome Playwright E2E test covering:
    1. Auto-advance on silence (Q1 -> Q2) with CSRF token & JSON next_url.
    2. Failed POST (500 JSON error) recovering from 'Saving your answer...' with retry button.
    3. Manual '#btn-done-answering' button appearing after 10s when speech keeps firing, and advancing on click.
    """
    from playwright.sync_api import sync_playwright

    app, base_url, uid, sid = live_voice_server
    cookie_val = _make_auth_cookie(app, uid, sid)

    with sync_playwright() as p:
        browser = _launch_chrome(p)
        try:
            # --- 1. Auto-advance on silence (Q1 -> Q2) with cameraSamples > 0 and zero pageerrors ---
            ctx1 = browser.new_context()
            ctx1.add_cookies([{"name": "session", "value": cookie_val, "domain": "127.0.0.1", "path": "/"}])
            page1 = ctx1.new_page()
            p1_errs = []
            page1.on("pageerror", lambda e: p1_errs.append(str(e)))
            post_statuses = []
            post_bodies = []

            def on_resp(resp):
                if f"/interview/session/{sid}" in resp.url and resp.request.method == "POST":
                    post_statuses.append(resp.status)
                    post_bodies.append(resp.request.post_data or "")

            page1.on("response", on_resp)
            page1.add_init_script("""
              try { localStorage.setItem('ai_interview_voice_enabled', '0'); } catch (e) {}
              function FakeRec() { this.continuous = true; this.interimResults = true; }
              FakeRec.prototype.start = function() {
                if (this.onstart) this.onstart();
                var self = this;
                var waited = 0;
                var waitCam = setInterval(function() {
                  waited += 250;
                  var inspFace = document.getElementById('insp-face-count');
                  var ready = inspFace && inspFace.textContent && inspFace.textContent.trim() !== 'n/a';
                  if (ready || waited >= 15000) {
                    clearInterval(waitCam);
                    setTimeout(function() {
                      if (self.onresult) {
                        self.onresult({ resultIndex: 0, results: [{ isFinal: true, 0: { transcript: 'Indexing improves SQL query performance significantly.' } }] });
                      }
                    }, 500);
                  }
                }, 250);
              };
              FakeRec.prototype.stop = function() { if (this.onend) this.onend(); };
              window.SpeechRecognition = FakeRec;
              window.webkitSpeechRecognition = FakeRec;
            """)
            page1.goto(f"{base_url}/interview/session/{sid}", wait_until="domcontentloaded")
            page1.wait_for_function("document.title.includes('Question 2 of 4')", timeout=25000)
            assert p1_errs == [], f"Uncaught page errors during answer flow: {p1_errs}"
            assert post_statuses == [200]
            assert "csrf_token=" in post_bodies[0]
            assert "camera_used" in post_bodies[0], f"Expected camera_used in metrics_json, got: {post_bodies[0]}"
            ctx1.close()

            # --- 2. Failed POST recovers cleanly instead of staying stuck on Saving ---
            ctx2 = browser.new_context()
            ctx2.add_cookies([{"name": "session", "value": cookie_val, "domain": "127.0.0.1", "path": "/"}])
            page2 = ctx2.new_page()
            page2.add_init_script("""
              try { localStorage.setItem('ai_interview_voice_enabled', '0'); } catch (e) {}
              function FakeRec() { this.continuous = true; this.interimResults = true; }
              FakeRec.prototype.start = function() {
                if (this.onstart) this.onstart();
                var self = this;
                setTimeout(function() {
                  if (self.onresult) {
                    self.onresult({ resultIndex: 0, results: [{ isFinal: true, 0: { transcript: 'Testing error recovery path in Chrome.' } }] });
                  }
                }, 200);
              };
              FakeRec.prototype.stop = function() { if (this.onend) this.onend(); };
              window.SpeechRecognition = FakeRec;
              window.webkitSpeechRecognition = FakeRec;
            """)

            def fail_once(route):
                if route.request.method == "POST":
                    route.fulfill(status=500, content_type="application/json", body='{"error": "Simulated server failure"}')
                else:
                    route.continue_()

            page2.route(f"**/interview/session/{sid}", fail_once)
            page2.goto(f"{base_url}/interview/session/{sid}", wait_until="domcontentloaded")
            page2.locator("#voice-error-notice").wait_for(state="visible", timeout=15000)
            assert "Simulated server failure" in page2.locator("#voice-error-notice").inner_text()
            assert page2.locator("#btn-done-answering").is_visible()
            assert "Saving your answer" not in page2.locator("#flow-status-subtext").inner_text()
            ctx2.close()

            # --- 3. Manual '#btn-done-answering' appears after 10s when speech continues & advances ---
            ctx3 = browser.new_context()
            ctx3.add_cookies([{"name": "session", "value": cookie_val, "domain": "127.0.0.1", "path": "/"}])
            page3 = ctx3.new_page()
            page3.add_init_script("""
              try { localStorage.setItem('ai_interview_voice_enabled', '0'); } catch (e) {}
              function FakeRec() { this.continuous = true; this.interimResults = true; }
              FakeRec.prototype.start = function() {
                if (this.onstart) this.onstart();
                var self = this;
                var n = 0;
                self._iv = setInterval(function() {
                  n += 1;
                  if (self.onresult) {
                    self.onresult({ resultIndex: 0, results: [{ isFinal: true, 0: { transcript: 'word' + n } }] });
                  }
                }, 1000);
              };
              FakeRec.prototype.stop = function() {
                if (this._iv) clearInterval(this._iv);
                if (this.onend) this.onend();
              };
              window.SpeechRecognition = FakeRec;
              window.webkitSpeechRecognition = FakeRec;
            """)
            page3.goto(f"{base_url}/interview/session/{sid}", wait_until="domcontentloaded")
            done_btn = page3.locator("#btn-done-answering")
            assert not done_btn.is_visible()
            done_btn.wait_for(state="visible", timeout=13000)
            done_btn.click()
            page3.wait_for_function("document.title.includes('Question 3 of 4')", timeout=8000)
            ctx3.close()
        finally:
            browser.close()
