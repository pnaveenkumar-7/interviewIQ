import os
import re

from app.extensions import db
from app.models import (
    ConsentRecord,
    CURRENT_POLICY_VERSION,
    InterviewSession,
    Question,
    User,
)


def _create_and_login_student(client, app, email="room3d@test.com"):
    with app.app_context():
        user = User(name="Room3D Tester", email=email, role="student")
        user.set_password("Password123")
        db.session.add(user)
        db.session.flush()
        db.session.add(ConsentRecord(user_id=user.id, policy_version=CURRENT_POLICY_VERSION))
        q = Question(
            text="Explain polymorphism.",
            type="technical",
            difficulty="easy",
            dimension_tag="clarity",
        )
        db.session.add(q)
        db.session.flush()
        sess = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed")
        sess.set_question_ids([q.id])
        db.session.add(sess)
        db.session.commit()
        sess_id = sess.id

    res_login = client.get("/auth/login")
    m = re.search(r'name="csrf_token"\s+value="([a-f0-9]+)"', res_login.get_data(as_text=True))
    assert m is not None
    client.post(
        "/auth/login",
        data={"csrf_token": m.group(1), "email": email, "password": "Password123"},
    )
    return sess_id


def test_session_default_disables_3d_room_and_preserves_standard_fallback(client, app):
    sess_id = _create_and_login_student(client, app, email="room3d_off@test.com")
    app.config["THREED_ROOM_ENABLED"] = False

    res = client.get(f"/interview/session/{sess_id}")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert 'data-room3d-enabled="0"' in html
    assert 'id="room3d-stage"' not in html
    assert "interview_room3d.js" not in html


def test_session_renders_3d_room_and_assets_are_vendored_when_enabled(client, app):
    sess_id = _create_and_login_student(client, app, email="room3d_on@test.com")

    # Query toggle ?room3d=1 works for safe staged testing even before making default True
    res = client.get(f"/interview/session/{sess_id}?room3d=1")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert 'data-room3d-enabled="1"' in html
    assert 'id="room3d-stage"' in html
    assert 'id="room3d-canvas"' in html
    assert 'id="room3d-loading"' in html
    assert 'id="btn-skip-intro"' in html
    assert 'id="room3d-fallback-notice"' in html
    assert "interview_room3d_logic.js" in html
    assert "interview_room3d.js" in html
    # Optional webcam element stays cleanly separate from Three.js virtual camera
    assert 'id="camera-preview"' in html

    # Confirm static vendored Three.js files & GLB asset are served locally
    for static_url in (
        "/static/models/interview_room.glb",
        "/static/vendor/three/three.module.min.js",
        "/static/vendor/three/addons/loaders/GLTFLoader.js",
        "/static/vendor/three/addons/utils/BufferGeometryUtils.js",
        "/static/vendor/three/addons/controls/OrbitControls.js",
    ):
        asset_res = client.get(static_url)
        assert asset_res.status_code == 200, f"Missing static asset: {static_url}"


def test_room3d_preview_route_requires_login_and_renders_checkpoint_controls(client, app):
    anon_res = client.get("/interview/room3d-preview")
    assert anon_res.status_code == 302
    assert "/auth/login" in anon_res.headers["Location"]

    _create_and_login_student(client, app, email="room3d_prev@test.com")
    res = client.get("/interview/room3d-preview")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "3D Interview Room Preview" in html
    assert "Play Doorway Intro" in html
    assert "Mobile Viewport (375px)" in html
    assert "OrbitControls.js" in html
