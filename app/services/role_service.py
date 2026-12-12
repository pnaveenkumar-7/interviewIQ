"""
Job Role Loader Service
=======================
Loads and caches the data-driven list of job roles from data/roles.json.
"""

import json
import os

_ROLES_CACHE = None


def _default_roles_path():
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
        "data",
        "roles.json",
    )


def load_roles(json_path=None, force_reload=False):
    """Loads and validates job roles from data/roles.json."""
    global _ROLES_CACHE
    if _ROLES_CACHE is not None and not force_reload and json_path is None:
        return _ROLES_CACHE

    path = json_path or _default_roles_path()
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list) or not data:
        raise ValueError("roles.json must be a non-empty list.")

    seen = set()
    roles = []
    for idx, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Role #{idx} must be an object.")
        slug = (item.get("slug") or "").strip().lower()
        name = (item.get("display_name") or "").strip()
        desc = (item.get("short_description") or "").strip()
        if not slug or not name or not desc:
            raise ValueError(f"Role #{idx} must define slug, display_name, and short_description.")
        if slug in seen:
            raise ValueError(f"Duplicate role slug '{slug}'.")
        seen.add(slug)
        roles.append({
            "slug": slug,
            "display_name": name,
            "short_description": desc,
        })

    if json_path is None:
        _ROLES_CACHE = roles
    return roles


def get_role_by_slug(slug):
    """Returns the role dict for a slug, or None if not found."""
    if not slug:
        return None
    norm = slug.strip().lower()
    for role in load_roles():
        if role["slug"] == norm:
            return role
    return None


def get_role_display_name(slug):
    """Returns display name for a role slug, or a title-cased fallback."""
    role = get_role_by_slug(slug)
    if role:
        return role["display_name"]
    if not slug:
        return ""
    return slug.replace("_", " ").title()
