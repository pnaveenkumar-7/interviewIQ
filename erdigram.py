import math
import xml.etree.ElementTree as ET

TABLES = {
    "batches": {
        "pk": ["id"],
        "cols": ["id", "name", "created_at"],
    },
    "users": {
        "pk": ["id"],
        "cols": ["id", "name", "email", "password_hash", "role", "batch_id", "created_at"],
    },
    "student_profiles": {
        "pk": ["user_id"],
        "cols": ["user_id", "phone", "registration_number", "course_name", "face_template", "face_consent_at", "face_policy_version", "reference_file_path", "reference_file_name"],
    },
    "student_invitations": {
        "pk": ["id"],
        "cols": ["id", "email", "batch_id", "token_hash", "expires_at", "used_at", "created_by_id", "reference_file_path", "reference_file_name", "created_at"],
    },
    "verification_challenges": {
        "pk": ["id"],
        "cols": ["id", "user_id", "code_hash", "expires_at", "used_at", "failed_attempts", "created_at"],
    },
    "consent_records": {
        "pk": ["id"],
        "cols": ["id", "user_id", "policy_version", "accepted_at", "research_opt_in", "research_opt_in_at", "research_withdrawn_at", "research_policy_version"],
    },
    "student_resumes": {
        "pk": ["id"],
        "cols": ["id", "user_id", "cleaned_text", "analysis_json", "analysis_status", "target_role", "original_ext", "created_at", "updated_at"],
    },
    "questions": {
        "pk": ["id"],
        "cols": ["id", "text", "type", "difficulty", "dimension_tag", "source", "ideal_points", "role_slug", "skill_tags", "owner_user_id", "is_enabled", "ideal_points_reviewed", "updated_by_id", "updated_at"],
    },
    "question_audit_logs": {
        "pk": ["id"],
        "cols": ["id", "question_id", "admin_user_id", "action", "changes_json", "created_at"],
    },
    "interview_sessions": {
        "pk": ["id"],
        "cols": ["id", "user_id", "interview_type", "target_role", "mode", "persona", "speech_lang", "tab_switch_count", "started_at", "ended_at", "overall_score", "question_ids"],
    },
    "question_selection_logs": {
        "pk": ["id"],
        "cols": ["id", "session_id", "position", "question_id", "reason", "created_at"],
    },
    "answers": {
        "pk": ["id"],
        "cols": ["id", "session_id", "question_id", "transcript", "input_method", "started_at", "ended_at", "words_per_minute", "filler_count", "long_pause_count"],
    },
    "follow_ups": {
        "pk": ["id"],
        "cols": ["id", "session_id", "answer_id", "question_text", "answer_transcript", "input_method", "started_at", "ended_at", "words_per_minute", "filler_count", "long_pause_count", "created_at", "answered_at"],
    },
    "answer_metrics": {
        "pk": ["id"],
        "cols": ["id", "answer_id", "audio_used", "avg_volume", "volume_variation", "longest_pause_sec", "speaking_time_ratio", "camera_used", "face_visible_pct", "eye_contact_pct", "head_steadiness", "smile_pct", "created_at"],
    },
    "scores": {
        "pk": ["id"],
        "cols": ["id", "answer_id", "relevance", "clarity", "completeness", "technical_accuracy", "communication", "explanation", "improvement_tip"],
    },
    "skill_profiles": {
        "pk": ["id"],
        "cols": ["id", "user_id", "dimension", "running_avg", "count", "updated_at"],
    },
    "improvement_plan_items": {
        "pk": ["id"],
        "cols": ["id", "session_id", "position", "dimension", "exercise_id", "title", "instructions", "estimated_minutes", "is_stretch", "created_at"],
    },
    "session_comparisons": {
        "pk": ["id"],
        "cols": ["id", "session_id", "previous_session_id", "summary_text", "source", "created_at"],
    },
    "placement_drives": {
        "pk": ["id"],
        "cols": ["id", "company_name", "job_role", "package_ctc", "location", "description", "target_role_slug", "min_pri_score", "total_rounds", "rounds_detail", "custom_questions_json", "allowed_batch_id", "drive_date", "application_deadline", "status", "created_by_id", "created_at"],
    },
    "placement_applications": {
        "pk": ["id"],
        "cols": ["id", "drive_id", "student_id", "status", "current_round", "pri_snapshot", "notes", "custom_answers_json", "applied_at", "updated_at"],
    },
}

RELATIONS = [
    ("batches", "users", "Has", "1", "M"),
    ("users", "student_profiles", "Has Profile", "1", "1"),
    ("batches", "student_invitations", "Targets", "1", "M"),
    ("users", "student_invitations", "Creates", "1", "M"),
    ("users", "verification_challenges", "Verifies", "1", "M"),
    ("users", "consent_records", "Accepts", "1", "M"),
    ("users", "student_resumes", "Uploads", "1", "1"),
    ("users", "questions", "Owns", "1", "M"),
    ("questions", "question_audit_logs", "Logged In", "1", "M"),
    ("users", "question_audit_logs", "Audits", "1", "M"),
    ("users", "interview_sessions", "Takes", "1", "M"),
    ("interview_sessions", "question_selection_logs", "Selects", "1", "M"),
    ("questions", "question_selection_logs", "Chosen In", "1", "M"),
    ("interview_sessions", "answers", "Contains", "1", "M"),
    ("questions", "answers", "Answered By", "1", "M"),
    ("interview_sessions", "follow_ups", "Includes", "1", "M"),
    ("answers", "follow_ups", "Triggers", "1", "M"),
    ("answers", "answer_metrics", "Measured By", "1", "1"),
    ("answers", "scores", "Evaluated By", "1", "1"),
    ("users", "skill_profiles", "Tracks", "1", "M"),
    ("interview_sessions", "improvement_plan_items", "Generates", "1", "M"),
    ("interview_sessions", "session_comparisons", "Compared In", "1", "1"),
    ("batches", "placement_drives", "Allows", "1", "M"),
    ("users", "placement_drives", "Posts", "1", "M"),
    ("placement_drives", "placement_applications", "Receives", "1", "M"),
    ("users", "placement_applications", "Applies To", "1", "M"),
]

MODULES = [
    ("1_Users_and_Onboarding", [
        "batches", "users", "student_profiles", "student_invitations",
        "verification_challenges", "consent_records", "student_resumes"
    ]),
    ("2_Interview_and_Evaluation", [
        "users", "questions", "question_audit_logs", "interview_sessions",
        "question_selection_logs", "answers", "follow_ups", "answer_metrics",
        "scores", "skill_profiles", "improvement_plan_items", "session_comparisons"
    ]),
    ("3_Placements", [
        "batches", "users", "placement_drives", "placement_applications"
    ]),
]

def build_diagram_page(mxfile, page_name, table_list):
    diagram = ET.SubElement(mxfile, "diagram", id=page_name, name=page_name)
    model = ET.SubElement(diagram, "mxGraphModel", dx="1422", dy="794", grid="1", gridSize="10", guides="1", tooltips="1", connect="1", arrows="1", fold="1", page="1", pageScale="1", pageWidth="2400", pageHeight="1800")
    root = ET.SubElement(model, "root")
    ET.SubElement(root, "mxCell", id="0")
    ET.SubElement(root, "mxCell", id="1", parent="0")

    cell_id = 2
    entity_ids = {}
    entity_pos = {}

    cols_per_row = 3
    spacing_x = 760
    spacing_y = 660
    start_x = 380
    start_y = 330

    for idx, tname in enumerate(table_list):
        row = idx // cols_per_row
        col = idx % cols_per_row
        cx = start_x + col * spacing_x
        cy = start_y + row * spacing_y

        ew, eh = 180, 50
        eid = str(cell_id)
        cell_id += 1
        entity_ids[tname] = eid
        entity_pos[tname] = (cx, cy)

        c = ET.SubElement(root, "mxCell", id=eid, value=tname.upper(), style="rounded=0;whiteSpace=wrap;html=1;fontStyle=1;fillColor=#dae8fc;strokeColor=#6c8ebf;", vertex="1", parent="1")
        ET.SubElement(c, "mxGeometry", x=str(cx - ew / 2), y=str(cy - eh / 2), width=str(ew), height=str(eh), **{"as": "geometry"})

        tinfo = TABLES[tname]
        n_cols = len(tinfo["cols"])
        rx, ry = 250, 200

        for a_idx, col_name in enumerate(tinfo["cols"]):
            angle = (2 * math.pi * a_idx) / max(n_cols, 1)
            ax = cx + rx * math.cos(angle)
            ay = cy + ry * math.sin(angle)
            aw, ah = 135, 34

            aid = str(cell_id)
            cell_id += 1
            is_pk = col_name in tinfo["pk"]
            label = f"<u>{col_name}</u>" if is_pk else col_name
            style = "ellipse;whiteSpace=wrap;html=1;fillColor=#ffffff;strokeColor=#000000;fontSize=11;"

            ac = ET.SubElement(root, "mxCell", id=aid, value=label, style=style, vertex="1", parent="1")
            ET.SubElement(ac, "mxGeometry", x=str(int(ax - aw / 2)), y=str(int(ay - ah / 2)), width=str(aw), height=str(ah), **{"as": "geometry"})

            edge_id = str(cell_id)
            cell_id += 1
            ec = ET.SubElement(root, "mxCell", id=edge_id, value="", style="endArrow=none;html=1;strokeColor=#666666;", edge="1", parent="1", source=eid, target=aid)
            ET.SubElement(ec, "mxGeometry", relative="1", **{"as": "geometry"})

    for src, dst, rlabel, card1, card2 in RELATIONS:
        if src in entity_ids and dst in entity_ids:
            sx, sy = entity_pos[src]
            dx, dy = entity_pos[dst]
            mx, my = (sx + dx) / 2, (sy + dy) / 2

            rid = str(cell_id)
            cell_id += 1
            rc = ET.SubElement(root, "mxCell", id=rid, value=rlabel, style="rhombus;whiteSpace=wrap;html=1;fillColor=#fff2cc;strokeColor=#d6b656;fontSize=11;", vertex="1", parent="1")
            ET.SubElement(rc, "mxGeometry", x=str(int(mx - 55)), y=str(int(my - 35)), width="110", height="70", **{"as": "geometry"})

            e1 = str(cell_id)
            cell_id += 1
            c1 = ET.SubElement(root, "mxCell", id=e1, value=card1, style="endArrow=none;html=1;fontStyle=1;strokeColor=#000000;", edge="1", parent="1", source=entity_ids[src], target=rid)
            ET.SubElement(c1, "mxGeometry", relative="1", **{"as": "geometry"})

            e2 = str(cell_id)
            cell_id += 1
            c2 = ET.SubElement(root, "mxCell", id=e2, value=card2, style="endArrow=none;html=1;fontStyle=1;strokeColor=#000000;", edge="1", parent="1", source=rid, target=entity_ids[dst])
            ET.SubElement(c2, "mxGeometry", relative="1", **{"as": "geometry"})

mxfile = ET.Element("mxfile", host="app.diagrams.net")
for mod_name, tlist in MODULES:
    build_diagram_page(mxfile, mod_name, tlist)

tree = ET.ElementTree(mxfile)
ET.indent(tree, space="  ")
tree.write("ai_mock_interview_chen.drawio", encoding="utf-8", xml_declaration=True)
print("Generated ai_mock_interview_chen.drawio successfully.")