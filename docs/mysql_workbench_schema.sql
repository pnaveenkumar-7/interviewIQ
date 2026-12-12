-- ============================================================================
-- AI Mock Interview & Placement Coaching System - MySQL Workbench DDL Script
-- ============================================================================
-- Derived directly from app/models.py (all 20 tables + FKs + indexes).
-- Compatible with MySQL 8.0+ and MySQL Workbench Reverse Engineering:
--   In MySQL Workbench: File -> Import -> Reverse Engineer MySQL Create Script...
-- ============================================================================

CREATE DATABASE IF NOT EXISTS ai_mock_interview
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

USE ai_mock_interview;

-- 1. batches
CREATE TABLE batches (
    id INT NOT NULL AUTO_INCREMENT,
    name VARCHAR(100) NOT NULL,
    created_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 2. users
CREATE TABLE users (
    id INT NOT NULL AUTO_INCREMENT,
    name VARCHAR(100) NOT NULL,
    email VARCHAR(120) NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    role VARCHAR(20) NOT NULL DEFAULT 'student',
    batch_id INT NULL,
    created_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_users_email (email),
    KEY ix_users_batch_id (batch_id),
    CONSTRAINT fk_users_batch FOREIGN KEY (batch_id) REFERENCES batches (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 3. student_profiles (1-to-1 with users)
CREATE TABLE student_profiles (
    user_id INT NOT NULL,
    phone VARCHAR(32) NULL,
    registration_number VARCHAR(64) NULL,
    course_name VARCHAR(120) NULL,
    face_template LONGTEXT NULL,
    face_consent_at DATETIME NULL,
    face_policy_version VARCHAR(20) NULL,
    reference_file_path VARCHAR(512) NULL,
    reference_file_name VARCHAR(255) NULL,
    PRIMARY KEY (user_id),
    CONSTRAINT fk_student_profiles_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 4. student_invitations
CREATE TABLE student_invitations (
    id INT NOT NULL AUTO_INCREMENT,
    email VARCHAR(120) NOT NULL,
    batch_id INT NULL,
    token_hash VARCHAR(64) NOT NULL,
    expires_at DATETIME NOT NULL,
    used_at DATETIME NULL,
    created_by_id INT NOT NULL,
    reference_file_path VARCHAR(512) NULL,
    reference_file_name VARCHAR(255) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_student_invitations_token_hash (token_hash),
    KEY ix_student_invitations_email (email),
    KEY ix_student_invitations_batch (batch_id),
    KEY ix_student_invitations_created_by (created_by_id),
    CONSTRAINT fk_invitations_batch FOREIGN KEY (batch_id) REFERENCES batches (id),
    CONSTRAINT fk_invitations_created_by FOREIGN KEY (created_by_id) REFERENCES users (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 5. verification_challenges
CREATE TABLE verification_challenges (
    id INT NOT NULL AUTO_INCREMENT,
    user_id INT NOT NULL,
    code_hash VARCHAR(64) NOT NULL,
    expires_at DATETIME NOT NULL,
    used_at DATETIME NULL,
    failed_attempts INT NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY ix_verification_challenges_user_id (user_id),
    CONSTRAINT fk_verification_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 6. consent_records
CREATE TABLE consent_records (
    id INT NOT NULL AUTO_INCREMENT,
    user_id INT NOT NULL,
    policy_version VARCHAR(20) NOT NULL DEFAULT '1.4',
    accepted_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
    research_opt_in TINYINT(1) NOT NULL DEFAULT 0,
    research_opt_in_at DATETIME NULL,
    research_withdrawn_at DATETIME NULL,
    research_policy_version VARCHAR(20) NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_user_policy_version (user_id, policy_version),
    CONSTRAINT fk_consent_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 7. student_resumes (1-to-1 with users)
CREATE TABLE student_resumes (
    id INT NOT NULL AUTO_INCREMENT,
    user_id INT NOT NULL,
    cleaned_text LONGTEXT NOT NULL,
    analysis_json LONGTEXT NULL,
    analysis_status VARCHAR(30) NOT NULL DEFAULT 'pending_analysis',
    target_role VARCHAR(100) NULL,
    original_ext VARCHAR(16) NULL,
    created_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_student_resumes_user_id (user_id),
    CONSTRAINT fk_resumes_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 8. questions
CREATE TABLE questions (
    id INT NOT NULL AUTO_INCREMENT,
    text TEXT NOT NULL,
    type VARCHAR(30) NOT NULL,
    difficulty VARCHAR(20) NOT NULL,
    dimension_tag VARCHAR(50) NOT NULL,
    source VARCHAR(20) NOT NULL DEFAULT 'bank',
    ideal_points TEXT NULL,
    role_slug VARCHAR(64) NULL,
    skill_tags TEXT NULL,
    owner_user_id INT NULL,
    is_enabled TINYINT(1) NOT NULL DEFAULT 1,
    ideal_points_reviewed TINYINT(1) NOT NULL DEFAULT 1,
    updated_by_id INT NULL,
    updated_at DATETIME NULL,
    PRIMARY KEY (id),
    KEY ix_questions_role_slug (role_slug),
    KEY ix_questions_owner_user_id (owner_user_id),
    KEY ix_questions_updated_by_id (updated_by_id),
    CONSTRAINT fk_questions_owner FOREIGN KEY (owner_user_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_questions_updated_by FOREIGN KEY (updated_by_id) REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 9. question_audit_logs
CREATE TABLE question_audit_logs (
    id INT NOT NULL AUTO_INCREMENT,
    question_id INT NOT NULL,
    admin_user_id INT NOT NULL,
    action VARCHAR(20) NOT NULL,
    changes_json TEXT NULL,
    created_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY ix_q_audit_question_id (question_id),
    KEY ix_q_audit_admin_user_id (admin_user_id),
    CONSTRAINT fk_q_audit_question FOREIGN KEY (question_id) REFERENCES questions (id) ON DELETE CASCADE,
    CONSTRAINT fk_q_audit_admin FOREIGN KEY (admin_user_id) REFERENCES users (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 10. interview_sessions
CREATE TABLE interview_sessions (
    id INT NOT NULL AUTO_INCREMENT,
    user_id INT NOT NULL,
    interview_type VARCHAR(50) NOT NULL,
    target_role VARCHAR(64) NULL,
    mode VARCHAR(20) NOT NULL DEFAULT 'adaptive',
    persona VARCHAR(32) NOT NULL DEFAULT 'mentor',
    speech_lang VARCHAR(16) NOT NULL DEFAULT 'en-IN',
    tab_switch_count INT NOT NULL DEFAULT 0,
    started_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
    ended_at DATETIME NULL,
    overall_score DOUBLE NULL,
    question_ids TEXT NULL,
    PRIMARY KEY (id),
    KEY ix_sessions_user_id (user_id),
    KEY ix_sessions_target_role (target_role),
    CONSTRAINT fk_sessions_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 11. question_selection_logs
CREATE TABLE question_selection_logs (
    id INT NOT NULL AUTO_INCREMENT,
    session_id INT NOT NULL,
    position INT NOT NULL,
    question_id INT NOT NULL,
    reason TEXT NOT NULL,
    created_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY ix_qsel_session_id (session_id),
    KEY ix_qsel_question_id (question_id),
    CONSTRAINT fk_qsel_session FOREIGN KEY (session_id) REFERENCES interview_sessions (id) ON DELETE CASCADE,
    CONSTRAINT fk_qsel_question FOREIGN KEY (question_id) REFERENCES questions (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 12. answers
CREATE TABLE answers (
    id INT NOT NULL AUTO_INCREMENT,
    session_id INT NOT NULL,
    question_id INT NOT NULL,
    transcript LONGTEXT NOT NULL,
    input_method VARCHAR(20) NOT NULL DEFAULT 'voice',
    started_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
    ended_at DATETIME NULL,
    words_per_minute DOUBLE NULL,
    filler_count INT NULL DEFAULT 0,
    long_pause_count INT NULL DEFAULT 0,
    PRIMARY KEY (id),
    UNIQUE KEY uq_session_question (session_id, question_id),
    KEY ix_answers_question_id (question_id),
    CONSTRAINT fk_answers_session FOREIGN KEY (session_id) REFERENCES interview_sessions (id) ON DELETE CASCADE,
    CONSTRAINT fk_answers_question FOREIGN KEY (question_id) REFERENCES questions (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 13. follow_ups
-- Note: SQLite enforces a partial unique index on (answer_id) WHERE answered_at IS NULL.
CREATE TABLE follow_ups (
    id INT NOT NULL AUTO_INCREMENT,
    session_id INT NOT NULL,
    answer_id INT NOT NULL,
    question_text TEXT NOT NULL,
    answer_transcript LONGTEXT NULL,
    input_method VARCHAR(20) NULL,
    started_at DATETIME NULL,
    ended_at DATETIME NULL,
    words_per_minute DOUBLE NULL,
    filler_count INT NULL DEFAULT 0,
    long_pause_count INT NULL DEFAULT 0,
    created_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
    answered_at DATETIME NULL,
    PRIMARY KEY (id),
    KEY ix_followups_session_id (session_id),
    KEY ix_followups_answer_id (answer_id),
    CONSTRAINT fk_followups_session FOREIGN KEY (session_id) REFERENCES interview_sessions (id) ON DELETE CASCADE,
    CONSTRAINT fk_followups_answer FOREIGN KEY (answer_id) REFERENCES answers (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 14. answer_metrics (1-to-1 with answers)
CREATE TABLE answer_metrics (
    id INT NOT NULL AUTO_INCREMENT,
    answer_id INT NOT NULL,
    audio_used TINYINT(1) NOT NULL DEFAULT 0,
    avg_volume DOUBLE NULL,
    volume_variation DOUBLE NULL,
    longest_pause_sec DOUBLE NULL,
    speaking_time_ratio DOUBLE NULL,
    camera_used TINYINT(1) NOT NULL DEFAULT 0,
    face_visible_pct DOUBLE NULL,
    eye_contact_pct DOUBLE NULL,
    head_steadiness DOUBLE NULL,
    smile_pct DOUBLE NULL,
    created_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_answer_metrics_answer_id (answer_id),
    CONSTRAINT fk_metrics_answer FOREIGN KEY (answer_id) REFERENCES answers (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 15. scores (1-to-1 with answers)
CREATE TABLE scores (
    id INT NOT NULL AUTO_INCREMENT,
    answer_id INT NOT NULL,
    relevance INT NOT NULL,
    clarity INT NOT NULL,
    completeness INT NOT NULL,
    technical_accuracy INT NOT NULL,
    communication INT NOT NULL,
    explanation LONGTEXT NULL,
    improvement_tip TEXT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_scores_answer_id (answer_id),
    CONSTRAINT fk_scores_answer FOREIGN KEY (answer_id) REFERENCES answers (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 16. skill_profiles
CREATE TABLE skill_profiles (
    id INT NOT NULL AUTO_INCREMENT,
    user_id INT NOT NULL,
    dimension VARCHAR(50) NOT NULL,
    running_avg DOUBLE NOT NULL DEFAULT 0.0,
    count INT NOT NULL DEFAULT 0,
    updated_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_user_dimension (user_id, dimension),
    CONSTRAINT fk_skill_profiles_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 17. improvement_plan_items
CREATE TABLE improvement_plan_items (
    id INT NOT NULL AUTO_INCREMENT,
    session_id INT NOT NULL,
    position INT NOT NULL,
    dimension VARCHAR(50) NOT NULL,
    exercise_id VARCHAR(50) NOT NULL,
    title VARCHAR(150) NOT NULL,
    instructions TEXT NOT NULL,
    estimated_minutes INT NOT NULL DEFAULT 10,
    is_stretch TINYINT(1) NOT NULL DEFAULT 0,
    created_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_session_plan_pos (session_id, position),
    CONSTRAINT fk_plan_items_session FOREIGN KEY (session_id) REFERENCES interview_sessions (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 18. session_comparisons (1-to-1 with interview_sessions)
CREATE TABLE session_comparisons (
    id INT NOT NULL AUTO_INCREMENT,
    session_id INT NOT NULL,
    previous_session_id INT NULL,
    summary_text TEXT NOT NULL,
    source VARCHAR(20) NOT NULL DEFAULT 'template',
    created_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_session_comparisons_session_id (session_id),
    KEY ix_session_comparisons_prev_id (previous_session_id),
    CONSTRAINT fk_comparisons_session FOREIGN KEY (session_id) REFERENCES interview_sessions (id) ON DELETE CASCADE,
    CONSTRAINT fk_comparisons_prev_session FOREIGN KEY (previous_session_id) REFERENCES interview_sessions (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 19. placement_drives
CREATE TABLE placement_drives (
    id INT NOT NULL AUTO_INCREMENT,
    company_name VARCHAR(120) NOT NULL,
    job_role VARCHAR(120) NOT NULL,
    package_ctc VARCHAR(64) NULL,
    location VARCHAR(120) NULL,
    description TEXT NULL,
    target_role_slug VARCHAR(64) NULL,
    min_pri_score DOUBLE NOT NULL DEFAULT 0.0,
    total_rounds INT NOT NULL DEFAULT 1,
    rounds_detail TEXT NULL,
    custom_questions_json LONGTEXT NULL,
    allowed_batch_id INT NULL,
    drive_date DATETIME NULL,
    application_deadline DATETIME NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'open',
    created_by_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY ix_drives_allowed_batch_id (allowed_batch_id),
    KEY ix_drives_created_by_id (created_by_id),
    CONSTRAINT fk_drives_batch FOREIGN KEY (allowed_batch_id) REFERENCES batches (id) ON DELETE SET NULL,
    CONSTRAINT fk_drives_created_by FOREIGN KEY (created_by_id) REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 20. placement_applications
CREATE TABLE placement_applications (
    id INT NOT NULL AUTO_INCREMENT,
    drive_id INT NOT NULL,
    student_id INT NOT NULL,
    status VARCHAR(24) NOT NULL DEFAULT 'applied',
    current_round VARCHAR(64) NULL,
    pri_snapshot DOUBLE NULL,
    notes TEXT NULL,
    custom_answers_json LONGTEXT NULL,
    applied_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_drive_student (drive_id, student_id),
    KEY ix_applications_drive_id (drive_id),
    KEY ix_applications_student_id (student_id),
    CONSTRAINT fk_applications_drive FOREIGN KEY (drive_id) REFERENCES placement_drives (id) ON DELETE CASCADE,
    CONSTRAINT fk_applications_student FOREIGN KEY (student_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
