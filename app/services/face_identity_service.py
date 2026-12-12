"""Local face embedding and encrypted-template helpers."""

import json
import os
from functools import lru_cache

import cv2
import numpy as np
from cryptography.fernet import Fernet, InvalidToken
from flask import current_app


class FaceIdentityError(ValueError):
    """Raised when an image, model, or encryption setting prevents face matching."""


def _jpeg_dimensions(image_bytes):
    if not image_bytes.startswith(b"\xff\xd8"):
        raise FaceIdentityError("Capture a face image in JPEG format.")
    position = 2
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
    }
    while position + 4 <= len(image_bytes):
        if image_bytes[position] != 0xFF:
            raise FaceIdentityError("The captured JPEG image is malformed.")
        while position < len(image_bytes) and image_bytes[position] == 0xFF:
            position += 1
        if position >= len(image_bytes):
            break
        marker = image_bytes[position]
        position += 1
        if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            continue
        if position + 2 > len(image_bytes):
            break
        segment_length = int.from_bytes(image_bytes[position:position + 2], "big")
        if segment_length < 2 or position + segment_length > len(image_bytes):
            break
        if marker in sof_markers:
            if segment_length < 7:
                break
            height = int.from_bytes(image_bytes[position + 3:position + 5], "big")
            width = int.from_bytes(image_bytes[position + 5:position + 7], "big")
            return width, height
        position += segment_length
    raise FaceIdentityError("The captured JPEG image has no valid dimensions.")


@lru_cache(maxsize=4)
def _load_models(detector_path, recognizer_path):
    if not os.path.isfile(detector_path) or not os.path.isfile(recognizer_path):
        raise FaceIdentityError("Face matching models are missing from the application.")
    try:
        detector = cv2.FaceDetectorYN.create(
            detector_path, "", (320, 320), 0.9, 0.3, 5000
        )
        recognizer = cv2.FaceRecognizerSF.create(recognizer_path, "")
    except cv2.error as exc:
        raise FaceIdentityError("The installed OpenCV version cannot load the face models.") from exc
    return detector, recognizer


def _get_models():
    model_dir = current_app.config.get("FACE_MODEL_DIR") or os.path.join(
        current_app.root_path, "static", "models"
    )
    return _load_models(
        os.path.join(model_dir, "face_detection_yunet_2023mar.onnx"),
        os.path.join(model_dir, "face_recognition_sface_2021dec.onnx"),
    )


def _fernet():
    key = str(current_app.config.get("FACE_ENCRYPTION_KEY") or "").strip()
    if not key:
        raise FaceIdentityError(
            "Face enrollment is unavailable until FACE_ENCRYPTION_KEY is configured."
        )
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise FaceIdentityError("FACE_ENCRYPTION_KEY is not a valid Fernet key.") from exc


def extract_face_embedding(image_bytes):
    """Return one normalized face embedding; never writes the supplied image to disk."""
    if not image_bytes:
        raise FaceIdentityError("Capture a clear photo of your face and try again.")

    width, height = _jpeg_dimensions(image_bytes)
    max_pixels = int(current_app.config.get("FACE_CAPTURE_MAX_PIXELS", 4_000_000))
    if width <= 0 or height <= 0 or width * height > max_pixels:
        raise FaceIdentityError("The captured image dimensions are too large.")
    image = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if (
        image is None
        or image.ndim != 3
        or image.shape[1] != width
        or image.shape[0] != height
    ):
        raise FaceIdentityError("The captured image could not be read.")

    detector, recognizer = _get_models()
    height, width = image.shape[:2]
    detector.setInputSize((width, height))
    try:
        _, faces = detector.detect(image)
        if faces is None or len(faces) != 1:
            raise FaceIdentityError("Keep exactly one face centered in the camera and try again.")
        aligned = recognizer.alignCrop(image, faces[0])
        embedding = recognizer.feature(aligned).astype(np.float32).reshape(-1)
    except cv2.error as exc:
        raise FaceIdentityError("The face image could not be processed. Please try again.") from exc

    norm = float(np.linalg.norm(embedding))
    if not np.isfinite(embedding).all() or norm == 0:
        raise FaceIdentityError("The face image could not be matched. Please try again.")
    return embedding / norm


def encrypt_face_embedding(embedding):
    serialized = json.dumps(np.asarray(embedding, dtype=np.float32).tolist()).encode("utf-8")
    return _fernet().encrypt(serialized).decode("ascii")


def face_matches(encrypted_template, image_bytes):
    """Compare a captured face against the encrypted template using cosine similarity."""
    try:
        known_values = json.loads(_fernet().decrypt(encrypted_template.encode("ascii")))
        known = np.asarray(known_values, dtype=np.float32).reshape(-1)
    except (InvalidToken, UnicodeEncodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise FaceIdentityError("The saved face template cannot be read. Contact an administrator.") from exc

    probe = extract_face_embedding(image_bytes)
    if known.shape != probe.shape or not np.isfinite(known).all():
        raise FaceIdentityError("The saved face template is invalid. Contact an administrator.")
    known_norm = float(np.linalg.norm(known))
    if known_norm == 0:
        raise FaceIdentityError("The saved face template is invalid. Contact an administrator.")
    similarity = float(np.dot(known / known_norm, probe))
    threshold = float(current_app.config.get("FACE_MATCH_THRESHOLD", 0.363))
    return bool(np.isfinite(similarity) and similarity >= threshold)
