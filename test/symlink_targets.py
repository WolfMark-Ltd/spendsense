"""Compare link spellings without resolving links or collapsing path components."""
import os


def link_target(text: str, *, windows: bool = os.name == "nt") -> str:
    if not windows:
        return text
    text = text.replace("\\", "/")
    if text.startswith("//?/UNC/"):
        return "//" + text[len("//?/UNC/"):]
    return text.removeprefix("//?/")
