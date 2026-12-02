"""BNK release-line identity is distinct from an exact FAR build identity."""

import re

_RELEASE_RE = re.compile(r"^v?(\d+\.\d+\.\d+)(?:-ehf-(\d+))?(?:-|$)", re.IGNORECASE)


def release_line(version: str) -> str:
    match = _RELEASE_RE.match(version.strip())
    if not match:
        return version.strip().lstrip("v")
    base = match.group(1)
    return f"{base}-ehf-{match.group(2)}" if match.group(2) else base


def effective_manifest_version(raw: str, tag: str | None) -> str:
    if tag is None:
        return raw
    raw_line = release_line(raw)
    tag_line = release_line(tag)
    # Some EHF charts carry only the canonical GA version in their YAML.
    if raw_line != tag_line and raw_line != tag_line.split("-ehf-")[0]:
        raise ValueError("OCI tag and manifest release identities disagree")
    if "-ehf-" in raw_line and raw_line != tag_line:
        raise ValueError("OCI tag and manifest EHF identities disagree")
    return tag
