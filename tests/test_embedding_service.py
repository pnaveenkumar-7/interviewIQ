import json
from app.extensions import db
from app.models import Answer, InterviewSession, Question, User
from app.services.embedding_service import evaluate_ideal_point_coverage
from app.services.followup_service import maybe_generate_followup


def test_embedding_coverage_with_ollama_up_and_down():
    ideal = "B-tree keeps keys sorted\nImproves WHERE and JOIN lookup speed\nIncreases INSERT and UPDATE write overhead"
    ans = "A B-tree keeps keys sorted and improves WHERE lookup speed."

    class FakeResp:
        status = 200
        def __init__(self, payload):
            self._b = json.dumps(payload).encode("utf-8")
        def read(self):
            return self._b
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    # Ollama UP: mock embeddings where point 1 & 2 align with answer, point 3 is orthogonal
    def fake_open_up(req, timeout=1.2):
        return FakeResp({
            "embeddings": [
                [1.0, 0.0, 0.0],  # answer
                [0.9, 0.1, 0.0],  # point 1 (covered)
                [0.8, 0.2, 0.0],  # point 2 (covered)
                [0.0, 0.0, 1.0],  # point 3 (missing)
            ]
        })

    cov_up = evaluate_ideal_point_coverage(ans, ideal, use_embeddings=True, urlopen_override=fake_open_up)
    assert cov_up["method"] == "ollama_embeddings"
    assert len(cov_up["covered"]) == 2
    assert cov_up["missing"] == ["Increases INSERT and UPDATE write overhead"]

    # Ollama DOWN: silently falls back to STT-tolerant keyword matching
    def fake_open_down(req, timeout=1.2):
        raise OSError("Connection refused")

    cov_down = evaluate_ideal_point_coverage(ans, ideal, use_embeddings=True, urlopen_override=fake_open_down)
    assert cov_down["method"] == "keyword_fallback"
    assert "Increases INSERT and UPDATE write overhead" in cov_down["missing"]


def test_followup_targets_missing_ideal_point_when_enabled(app, monkeypatch):
    with app.app_context():
        user = User(name="Emb Student", email="emb@test.com", role="student")
        user.set_password("Password123")
        db.session.add(user)
        db.session.flush()

        q = Question(
            text="How does database indexing work?",
            type="technical",
            difficulty="medium",
            dimension_tag="technical_accuracy",
            ideal_points="B-tree keeps keys sorted\nWrite overhead on inserts",
        )
        db.session.add(q)
        db.session.flush()

        sess = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed")
        sess.set_question_ids([q.id])
        db.session.add(sess)
        db.session.flush()

        ans = Answer(
            session_id=sess.id,
            question_id=q.id,
            transcript="Database indexing uses a B-tree structure to keep keys sorted for faster SELECT queries.",
            input_method="voice",
        )
        db.session.add(ans)
        db.session.commit()

        captured_prompts = []

        def fake_gen(prompt, **kw):
            captured_prompts.append(prompt)
            return {"success": True, "data": {"follow_up": "What happens to write performance during inserts?"}}

        monkeypatch.setattr(
            "app.services.embedding_service.evaluate_ideal_point_coverage",
            lambda **kw: {"covered": ["B-tree keeps keys sorted"], "missing": ["Write overhead on inserts"], "coverage_ratio": 0.5},
        )

        fu = maybe_generate_followup(
            session_obj=sess,
            answer_obj=ans,
            question_obj=q,
            app_config={"FOLLOWUP_ENABLED": True, "EMBEDDING_COVERAGE_ENABLED": True},
            availability_fn=lambda **kw: {"available": True},
            generate_fn=fake_gen,
        )
        assert fu is not None
        assert len(captured_prompts) == 1
        assert "Write overhead on inserts" in captured_prompts[0]
