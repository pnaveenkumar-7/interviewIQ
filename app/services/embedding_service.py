"""
Lightweight Ideal-Point Coverage Service
========================================
Computes which ideal answer points an interview answer covers using:
  1. Local Ollama text embeddings (/api/embed) + cosine similarity
  2. STT-tolerant token/fuzzy keyword-match fallback when embeddings are unavailable
"""

from difflib import SequenceMatcher
import json
import logging
import math
import re
import time
import urllib.request

from config import Config

logger = logging.getLogger(__name__)

_STOPWORDS = {
    "a", "an", "the", "and", "or", "but", "if", "in", "on", "at", "to", "for",
    "of", "with", "by", "from", "as", "is", "are", "was", "were", "be", "been",
    "it", "its", "this", "that", "these", "those", "how", "what", "when", "where",
    "why", "which", "can", "could", "should", "would", "do", "does", "did", "using",
}


def parse_ideal_points(ideal_points_text):
    """Splits newline- or semicolon-delimited ideal points into clean short phrases."""
    if not ideal_points_text or not isinstance(ideal_points_text, str):
        return []
    lines = [
        line.strip(" -•*\t")
        for line in re.split(r"[\r\n]+", ideal_points_text)
        if line.strip(" -•*\t")
    ]
    if len(lines) == 1 and ";" in lines[0]:
        lines = [part.strip() for part in lines[0].split(";") if part.strip()]
    return lines


def _tokenize(text):
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [w for w in words if len(w) >= 2 and w not in _STOPWORDS]


def _cosine_similarity(vec_a, vec_b):
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def get_ollama_embeddings(
    texts,
    base_url=None,
    model=None,
    timeout_seconds=None,
    urlopen_override=None,
):
    """
    Calls Ollama POST /api/embed to obtain dense embeddings for a list of strings.
    Returns list[list[float]] or None if unavailable/slow/invalid. Never raises.
    """
    if not texts:
        return []
    url = (base_url or getattr(Config, "LOCAL_LLM_URL", "http://127.0.0.1:11434")).rstrip("/")
    embed_model = model or getattr(Config, "OLLAMA_EMBED_MODEL", "nomic-embed-text")
    timeout = float(timeout_seconds or getattr(Config, "EMBEDDING_TIMEOUT_SECONDS", 1.2))
    opener = urlopen_override or urllib.request.urlopen

    payload = json.dumps({"model": embed_model, "input": list(texts)}).encode("utf-8")
    req = urllib.request.Request(
        f"{url}/api/embed",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            body = json.loads(resp.read().decode("utf-8"))
            embeddings = body.get("embeddings")
            if isinstance(embeddings, list) and len(embeddings) == len(texts):
                return embeddings
            return None
    except Exception:
        return None


def keyword_coverage_scores(answer_text, points):
    """
    STT-tolerant keyword + fuzzy token overlap score in [0.0, 1.0] for each ideal point.
    """
    ans_tokens = _tokenize(answer_text)
    if not ans_tokens:
        return [0.0 for _ in points]

    scores = []
    for pt in points:
        pt_tokens = _tokenize(pt)
        if not pt_tokens:
            scores.append(0.0)
            continue
        matched = 0
        for p_tok in pt_tokens:
            if p_tok in ans_tokens:
                matched += 1
            elif len(p_tok) >= 4 and any(
                SequenceMatcher(None, p_tok, a_tok).ratio() >= 0.78
                for a_tok in ans_tokens
                if len(a_tok) >= 4
            ):
                matched += 1
        scores.append(matched / float(len(pt_tokens)))
    return scores


def evaluate_ideal_point_coverage(
    answer_text,
    ideal_points_text,
    use_embeddings=True,
    threshold=None,
    urlopen_override=None,
):
    """
    Determines which ideal points are covered vs missing in `answer_text`.
    Uses Ollama embeddings when enabled and reachable, falling back silently
    to STT-tolerant keyword matching.
    """
    t0 = time.monotonic()
    points = parse_ideal_points(ideal_points_text)
    if not points:
        return {
            "covered": [],
            "missing": [],
            "coverage_ratio": 0.0,
            "method": "none",
            "latency_ms": 0.0,
        }

    sim_threshold = float(threshold or getattr(Config, "EMBEDDING_COVERAGE_THRESHOLD", 0.55))
    method = "keyword_fallback"
    sims = None

    if use_embeddings:
        vectors = get_ollama_embeddings(
            [answer_text or ""] + points,
            urlopen_override=urlopen_override,
        )
        if vectors and len(vectors) == len(points) + 1:
            ans_vec = vectors[0]
            sims = [_cosine_similarity(ans_vec, pt_vec) for pt_vec in vectors[1:]]
            method = "ollama_embeddings"

    if sims is None:
        sims = keyword_coverage_scores(answer_text, points)
        sim_threshold = 0.40

    covered = []
    missing = []
    for pt, score in zip(points, sims):
        if score >= sim_threshold:
            covered.append(pt)
        else:
            missing.append(pt)

    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
    ratio = round(len(covered) / float(len(points)), 3) if points else 0.0
    logger.info(
        "[Coverage] method=%s covered=%d missing=%d ratio=%.2f latency_ms=%.1f",
        method,
        len(covered),
        len(missing),
        ratio,
        latency_ms,
    )
    return {
        "covered": covered,
        "missing": missing,
        "coverage_ratio": ratio,
        "method": method,
        "latency_ms": latency_ms,
    }
