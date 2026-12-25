"""
Pronote MCP Server — Universal Custom Connector
=================================================

Exposes a Pronote student account (via the unofficial `pronotepy` library)
as a set of MCP tools: timetable, homework, grades, averages, absences,
punishments, evaluations, school documents/attachments, news/information,
discussions, and the canteen menu.

Transports:
    python server.py                  # stdio (local, for Claude Desktop / Antigravity)
    python server.py --http           # HTTP with MCP_SECRET in URL path (for Render / cloud)

Required environment variables (in .env file or system environment):

    PRONOTE_URL       Full URL to your school's Pronote *eleve.html* page
    PRONOTE_USERNAME  Your Pronote login
    PRONOTE_PASSWORD  Your Pronote password
    MCP_SECRET        A random string for HTTP auth (required in HTTP mode only)

Optional:

    PRONOTE_ENT           Name of a pronotepy.ent function to use for SSO
                           login (e.g. "ent_multi"). Leave unset for a
                           direct Pronote login.
    PRONOTE_ACCOUNT_PIN   Only needed if your account has a double-auth PIN.
    HOST                  Defaults to 127.0.0.1
    PORT                  Defaults to 8000
    CORS_ORIGINS          Optional comma-separated allowed CORS origins for HTTP mode
"""

from __future__ import annotations

import base64
import datetime
import os
import sys
import urllib.parse
from typing import Any, Optional

from dotenv import load_dotenv
import pronotepy
from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse

_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(_env_path):
    load_dotenv(_env_path, override=True)
load_dotenv(override=True)

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

PRONOTE_URL = os.environ.get("PRONOTE_URL", "")
PRONOTE_USERNAME = os.environ.get("PRONOTE_USERNAME", "")
PRONOTE_PASSWORD = os.environ.get("PRONOTE_PASSWORD", "")
PRONOTE_ENT = os.environ.get("PRONOTE_ENT", "").strip() or None
PRONOTE_ACCOUNT_PIN = os.environ.get("PRONOTE_ACCOUNT_PIN", "").strip() or None
MCP_SECRET = os.environ.get("MCP_SECRET", "").strip()

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
CORS_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]

MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024  # 8 MB cap on inline document downloads

mcp = FastMCP("pronote-mcp")
READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)

# --------------------------------------------------------------------------
# Pronote session handling
# --------------------------------------------------------------------------

_client: Optional[pronotepy.Client] = None


def _resolve_ent():
    if not PRONOTE_ENT:
        return None
    import pronotepy.ent as ent_module

    fn = getattr(ent_module, PRONOTE_ENT, None)
    if fn is None:
        raise RuntimeError(
            f"PRONOTE_ENT is set to '{PRONOTE_ENT}' but pronotepy.ent has no such function."
        )
    return fn


def get_client() -> pronotepy.Client:
    """Return a live, logged-in Pronote client, reconnecting if the session died."""
    global _client

    if not PRONOTE_URL or not PRONOTE_USERNAME or not PRONOTE_PASSWORD:
        raise RuntimeError(
            "Missing PRONOTE_URL / PRONOTE_USERNAME / PRONOTE_PASSWORD environment variables."
        )

    if _client is not None:
        try:
            if _client.session_check():
                return _client
        except Exception:
            pass  # fall through and reconnect

    kwargs: dict[str, Any] = dict(
        pronote_url=PRONOTE_URL,
        username=PRONOTE_USERNAME,
        password=PRONOTE_PASSWORD,
    )
    ent_fn = _resolve_ent()
    if ent_fn is not None:
        kwargs["ent"] = ent_fn
    if PRONOTE_ACCOUNT_PIN:
        kwargs["account_pin"] = PRONOTE_ACCOUNT_PIN

    _client = pronotepy.Client(**kwargs)
    if not _client.logged_in:
        raise RuntimeError("Pronote login failed. Check PRONOTE_URL / username / password.")
    return _client


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def _parse_date(value: Optional[str], default: Optional[datetime.date] = None) -> Optional[datetime.date]:
    if value is None or value == "":
        return default
    return datetime.date.fromisoformat(value)


def _find_period(client: pronotepy.Client, period_name: Optional[str]):
    if period_name:
        for p in client.periods:
            if p.name.lower() == period_name.lower():
                return p
        available = ", ".join(p.name for p in client.periods)
        raise ValueError(f"No period named '{period_name}'. Available periods: {available}")
    return client.current_period


def _attachment_dict(a) -> dict:
    return {"id": a.id, "name": a.name, "url": a.url, "type": a.type}


def _lesson_dict(lesson, include_content: bool = False) -> dict:
    entry = {
        "id": lesson.id,
        "subject": lesson.subject.name if lesson.subject else None,
        "teacher": lesson.teacher_name,
        "teachers": lesson.teacher_names,
        "room": lesson.classroom,
        "rooms": lesson.classrooms,
        "start": lesson.start.isoformat(),
        "end": lesson.end.isoformat(),
        "canceled": lesson.canceled,
        "status": lesson.status,
        "memo": lesson.memo,
        "test": lesson.test,
        "outing": lesson.outing,
        "group_name": lesson.group_name,
        "groups": lesson.group_names,
        "detention": lesson.detention,
        "exempted": lesson.exempted,
    }
    if include_content:
        content = lesson.content
        entry["content"] = (
            {
                "title": content.title,
                "description": content.description,
                "category": content.category,
                "files": [_attachment_dict(f) for f in content.files],
            }
            if content is not None
            else None
        )
    return entry


def _lesson_range(date_from: str, date_to: str) -> tuple[datetime.date, datetime.date]:
    d_from = _parse_date(date_from, datetime.date.today())
    d_to = _parse_date(date_to, d_from + datetime.timedelta(days=6))
    if d_to < d_from:
        raise ValueError("date_to must be on or after date_from.")
    # pronotepy treats any date or datetime passed as date_to as midnight (00:00:00)
    # via datetime.combine(date_to, min.time()). To include all lessons on d_to,
    # we advance d_to by one day so the bound covers until the end of d_to.
    return d_from, d_to + datetime.timedelta(days=1)


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------


@mcp.tool(name="obtenir_profil", description="Obtenir le nom de l'élève, sa classe et les informations de l'établissement.", annotations=READ_ONLY)
def get_profile() -> dict:
    """Get the logged-in student's name, class, and school info."""
    c = get_client()
    info = c.info
    return {
        "name": getattr(info, "name", None),
        "class_name": getattr(info, "class_name", None),
        "establishment": getattr(info, "establishment", None),
        "current_period": c.current_period.name if c.current_period else None,
    }


@mcp.tool(name="obtenir_periodes", description="Lister les périodes scolaires et leurs dates.", annotations=READ_ONLY)
def get_periods() -> list[dict]:
    """List the school's grading periods (trimesters/semesters) with id, name and dates."""
    c = get_client()
    return [
        {"id": p.id, "name": p.name, "start": p.start.isoformat(), "end": p.end.isoformat()}
        for p in c.periods
    ]


@mcp.tool(name="obtenir_emploi_du_temps", description="Obtenir l'emploi du temps entre deux dates, avec les cours, horaires, salles et annulations.", annotations=READ_ONLY)
def get_timetable(date_from: str = "", date_to: str = "", include_content: bool = False) -> list[dict]:
    """Get the class timetable/schedule between two dates.

    Args:
        date_from: ISO date (YYYY-MM-DD). Defaults to today.
        date_to: ISO date (YYYY-MM-DD). Defaults to 6 days after date_from.
        include_content: If true, also fetches lesson content/materials for
            each lesson (subject notes and attached documents). This is
            slower since it costs one extra request per lesson, so leave it
            false unless you specifically need lesson documents.
    """
    c = get_client()
    d_from, d_to = _lesson_range(date_from, date_to)
    return [_lesson_dict(lesson, include_content) for lesson in c.lessons(d_from, d_to)]


@mcp.tool(name="obtenir_ressources_pedagogiques", description="Obtenir le cahier de textes, les notes de cours et les ressources pédagogiques.", annotations=READ_ONLY)
def get_lesson_resources(date_from: str = "", date_to: str = "") -> list[dict]:
    """Get lesson notes and pedagogical resources from the Pronote lesson notebook.

    Each result includes the lesson details, teacher notes, and downloadable
    attachment metadata. Defaults to today through the next six days.
    """
    c = get_client()
    d_from, d_to = _lesson_range(date_from, date_to)
    return [_lesson_dict(lesson, include_content=True) for lesson in c.lessons(d_from, d_to)]


@mcp.tool(name="obtenir_documents_des_cours", description="Lister les documents et liens joints aux cours du cahier de textes, avec les notes de la séance.", annotations=READ_ONLY)
def get_lesson_documents(
    date_from: str = "", date_to: str = "", subject: str = ""
) -> list[dict]:
    """Get every document/link and lesson note from the Pronote cahier de texte.

    Results are flattened so the AI can find files directly. Each item keeps
    the lesson date, subject, teacher, notebook text, and attachment URL for
    use with download_document. Optionally filter by subject name.
    """
    c = get_client()
    d_from, d_to = _lesson_range(date_from, date_to)
    subject_filter = subject.strip().casefold()
    documents = []
    for lesson in c.lessons(d_from, d_to):
        lesson_subject = lesson.subject.name if lesson.subject else None
        if subject_filter and subject_filter not in (lesson_subject or "").casefold():
            continue
        content = lesson.content
        if content is None:
            continue
        lesson_info = {
            "lesson_id": lesson.id,
            "date": lesson.start.date().isoformat(),
            "start": lesson.start.isoformat(),
            "end": lesson.end.isoformat(),
            "subject": lesson_subject,
            "teacher": lesson.teacher_name,
            "title": content.title,
            "description": content.description,
            "category": content.category,
        }
        for attachment in content.files:
            documents.append(
                {
                    **lesson_info,
                    "document": _attachment_dict(attachment),
                }
            )
    return documents


@mcp.tool(
    name="obtenir_controles_et_quiz",
    description="Obtenir les contrôles, devoirs surveillés, QCM et quiz signalés dans l'emploi du temps Pronote.",
    annotations=READ_ONLY,
)
def get_tests_and_quizzes(
    date_from: str = "", date_to: str = "", subject: str = ""
) -> list[dict]:
    """Get upcoming tests and quizzes marked in the Pronote timetable.

    Pronote exposes this as the lesson's test marker. When available, the
    result also includes the cahier de textes title, instructions, and files.
    """
    c = get_client()
    d_from, d_to = _lesson_range(date_from, date_to)
    subject_filter = subject.strip().casefold()
    results = []
    for lesson in c.lessons(d_from, d_to):
        lesson_subject = lesson.subject.name if lesson.subject else None
        if not lesson.test or (
            subject_filter and subject_filter not in (lesson_subject or "").casefold()
        ):
            continue
        content = lesson.content
        results.append(
            {
                "lesson_id": lesson.id,
                "date": lesson.start.date().isoformat(),
                "start": lesson.start.isoformat(),
                "end": lesson.end.isoformat(),
                "subject": lesson_subject,
                "teacher": lesson.teacher_name,
                "room": lesson.classroom,
                "title": content.title if content else None,
                "description": content.description if content else None,
                "category": content.category if content else None,
                "files": [_attachment_dict(f) for f in content.files] if content else [],
            }
        )
    return results


@mcp.tool(name="obtenir_devoirs", description="Obtenir les devoirs entre deux dates, avec leurs pièces jointes.", annotations=READ_ONLY)
def get_homework(date_from: str = "", date_to: str = "") -> list[dict]:
    """Get homework/assignments due between two dates, including attached documents.

    Args:
        date_from: ISO date (YYYY-MM-DD). Defaults to today.
        date_to: ISO date (YYYY-MM-DD). Defaults to 13 days after date_from.
    """
    c = get_client()
    d_from = _parse_date(date_from, datetime.date.today())
    d_to = _parse_date(date_to, d_from + datetime.timedelta(days=13))

    hw_list = c.homework(d_from, d_to)
    out = []
    for hw in hw_list:
        out.append(
            {
                "id": hw.id,
                "subject": hw.subject.name if hw.subject else None,
                "description": hw.description,
                "date_due": hw.date.isoformat(),
                "files": [_attachment_dict(f) for f in hw.files],
            }
        )
    return out


@mcp.tool(name="obtenir_notes", description="Obtenir les notes d'une période scolaire.", annotations=READ_ONLY)
def get_grades(period: str = "") -> list[dict]:
    """Get grades for a grading period.

    Args:
        period: Period name, e.g. "Trimestre 1". Leave empty for the current period.
    """
    c = get_client()
    p = _find_period(c, period or None)
    return [
        {
            "id": g.id,
            "subject": g.subject.name if g.subject else None,
            "grade": g.grade,
            "out_of": g.out_of,
            "default_out_of": g.default_out_of,
            "average": g.average,
            "min": g.min,
            "max": g.max,
            "date": g.date.isoformat() if g.date else None,
            "coefficient": g.coefficient,
            "comment": g.comment,
            "is_bonus": g.is_bonus,
            "is_optional": g.is_optionnal,
        }
        for g in p.grades
    ]


@mcp.tool(name="obtenir_moyennes", description="Obtenir les moyennes par matière et la moyenne générale.", annotations=READ_ONLY)
def get_averages(period: str = "") -> dict:
    """Get subject averages and the overall average for a grading period.

    Args:
        period: Period name, e.g. "Trimestre 1". Leave empty for the current period.
    """
    c = get_client()
    p = _find_period(c, period or None)
    return {
        "overall_average": p.overall_average,
        "class_overall_average": p.class_overall_average,
        "subjects": [
            {
                "subject": a.subject.name if a.subject else None,
                "student_average": a.student,
                "class_average": a.class_average,
                "min": a.min,
                "max": a.max,
                "out_of": a.out_of,
            }
            for a in p.averages
        ],
    }


@mcp.tool(name="obtenir_absences", description="Obtenir les absences d'une période scolaire.", annotations=READ_ONLY)
def get_absences(period: str = "") -> list[dict]:
    """Get absences for a grading period.

    Args:
        period: Period name, e.g. "Trimestre 1". Leave empty for the current period.
    """
    c = get_client()
    p = _find_period(c, period or None)
    return [
        {
            "id": a.id,
            "from": a.from_date.isoformat(),
            "to": a.to_date.isoformat(),
            "hours": a.hours,
            "days": a.days,
            "justified": a.justified,
            "reasons": a.reasons,
        }
        for a in p.absences
    ]


@mcp.tool(name="obtenir_retards", description="Obtenir les retards, leur durée et leurs justificatifs.", annotations=READ_ONLY)
def get_delays(period: str = "") -> list[dict]:
    """Get recorded late arrivals for a grading period."""
    c = get_client()
    p = _find_period(c, period or None)
    return [
        {
            "id": d.id,
            "date": d.date.isoformat() if d.date else None,
            "justified": d.justified,
            "minutes": d.minutes,
            "justification": d.justification,
            "reasons": d.reasons,
        }
        for d in p.delays
    ]


@mcp.tool(name="obtenir_punitions", description="Obtenir les punitions et incidents disciplinaires d'une période.", annotations=READ_ONLY)
def get_punishments(period: str = "") -> list[dict]:
    """Get disciplinary punishments/incidents for a grading period.

    Args:
        period: Period name, e.g. "Trimestre 1". Leave empty for the current period.
    """
    c = get_client()
    p = _find_period(c, period or None)
    return [
        {
            "id": pu.id,
            "date": pu.date.isoformat() if getattr(pu, "date", None) else None,
            "given_by": pu.giver,
            "reasons": pu.reasons,
            "nature": pu.nature,
            "duration": str(pu.duration) if pu.duration else None,
            "during_lesson": pu.during_lesson,
            "exclusion": pu.exclusion,
            "circumstances": pu.circumstances,
        }
        for pu in p.punishments
    ]


@mcp.tool(name="obtenir_evaluations", description="Obtenir les évaluations de compétences d'une période.", annotations=READ_ONLY)
def get_evaluations(period: str = "") -> list[dict]:
    """Get skill-based evaluations (competences) for a grading period.

    Args:
        period: Period name, e.g. "Trimestre 1". Leave empty for the current period.
    """
    c = get_client()
    p = _find_period(c, period or None)
    return [
        {
            "id": e.id,
            "name": e.name,
            "subject": e.subject.name if e.subject else None,
            "teacher": e.teacher,
            "date": e.date.isoformat() if e.date else None,
            "description": e.description,
            "acquisitions": [
                {"name": acq.name, "level": acq.level, "domain": getattr(acq, "domain", None)}
                for acq in e.acquisitions
            ],
        }
        for e in p.evaluations
    ]


@mcp.tool(name="obtenir_bulletin", description="Obtenir le bulletin publié d'une période, avec les appréciations et moyennes.", annotations=READ_ONLY)
def get_reports(period: str = "") -> Optional[dict]:
    """Get the published report card for a grading period, including comments."""
    c = get_client()
    report = _find_period(c, period or None).report
    if report is None:
        return None
    return {
        "subjects": [
            {
                "id": subject.id,
                "subject": subject.name,
                "comments": subject.comments,
                "student_average": subject.student_average,
                "class_average": subject.class_average,
                "min_average": subject.min_average,
                "max_average": subject.max_average,
                "coefficient": subject.coefficient,
                "teachers": subject.teachers,
            }
            for subject in report.subjects
        ],
        "comments": report.comments,
    }


@mcp.tool(name="obtenir_equipe_pedagogique", description="Lister les enseignants et personnels, leurs matières et leurs fonctions.", annotations=READ_ONLY)
def get_teaching_staff() -> list[dict]:
    """List teachers and school staff, including subjects and contact roles."""
    c = get_client()
    return [
        {
            "id": staff.id,
            "name": staff.name,
            "type": staff.type,
            "subjects": [
                {
                    "id": subject.id,
                    "name": subject.name,
                    "duration": str(subject.duration) if subject.duration else None,
                    "parent_subject": subject.parent_subject_name,
                }
                for subject in staff.subjects
            ],
        }
        for staff in c.get_teaching_staff()
    ]


@mcp.tool(name="obtenir_destinataires_messages", description="Lister les enseignants et personnels contactables par la messagerie Pronote.", annotations=READ_ONLY)
def get_message_recipients() -> list[dict]:
    """List teachers and staff who can be contacted through Pronote messaging."""
    c = get_client()
    return [
        {
            "id": recipient.id,
            "name": recipient.name,
            "type": recipient.type,
            "email": recipient.email,
            "functions": recipient.functions,
            "with_discussion": recipient.with_discussion,
        }
        for recipient in c.get_recipients()
    ]


@mcp.tool(name="obtenir_informations", description="Obtenir les actualités, annonces et sondages de l'établissement avec leurs pièces jointes.", annotations=READ_ONLY)
def get_information(date_from: str = "", date_to: str = "", only_unread: bool = False) -> list[dict]:
    """Get school news / information posts (announcements), with any attached documents.

    Args:
        date_from: ISO date (YYYY-MM-DD). Leave empty for no lower bound.
        date_to: ISO date (YYYY-MM-DD). Leave empty for no upper bound.
        only_unread: If true, only return unread items.
    """
    c = get_client()
    d_from = datetime.datetime.fromisoformat(date_from) if date_from else None
    d_to = datetime.datetime.fromisoformat(date_to) if date_to else None
    items = c.information_and_surveys(date_from=d_from, date_to=d_to, only_unread=only_unread)
    return [
        {
            "id": i.id,
            "title": i.title,
            "author": i.author,
            "category": i.category,
            "content": i.content() if callable(i.content) else i.content,
            "creation_date": i.creation_date.isoformat() if i.creation_date else None,
            "start_date": i.start_date.isoformat() if i.start_date else None,
            "end_date": i.end_date.isoformat() if i.end_date else None,
            "read": i.read,
            "survey": i.survey,
            "attachments": [
                _attachment_dict(a)
                for a in (i.attachments() if callable(i.attachments) else (i.attachments or []))
            ],
        }
        for i in items
    ]


@mcp.tool(name="obtenir_discussions", description="Obtenir les discussions et messages de la messagerie Pronote.", annotations=READ_ONLY)
def get_discussions(include_messages: bool = True) -> list[dict]:
    """Get discussion/mail threads from Pronote's messaging.

    Args:
        include_messages: If true, include each thread's messages.
    """
    c = get_client()
    out = []
    for d in c.discussions():
        entry = {
            "subject": d.subject,
            "creator": d.creator,
            "date": d.date.isoformat() if d.date else None,
            "unread": d.unread,
            "closed": d.closed,
            "participants": d.participants,
        }
        if include_messages:
            entry["messages"] = [
                {
                    "author": m.author,
                    "content": m.content,
                    "date": m.date.isoformat() if m.date else None,
                    "seen": m.seen,
                }
                for m in d.messages
            ]
        out.append(entry)
    return out


@mcp.tool(name="obtenir_menu_cantine", description="Obtenir le menu de la cantine entre deux dates.", annotations=READ_ONLY)
def get_menus(date_from: str = "", date_to: str = "") -> list[dict]:
    """Get the canteen (cafeteria) menu between two dates.

    Args:
        date_from: ISO date (YYYY-MM-DD). Defaults to today.
        date_to: ISO date (YYYY-MM-DD). Defaults to 6 days after date_from.
    """
    c = get_client()
    d_from = _parse_date(date_from, datetime.date.today())
    d_to = _parse_date(date_to, d_from + datetime.timedelta(days=6))

    def _dish_list(food):
        if not food:
            return []
        return [f.name for f in food]

    return [
        {
            "date": m.date.isoformat(),
            "is_lunch": m.is_lunch,
            "is_dinner": m.is_dinner,
            "first_meal": _dish_list(m.first_meal),
            "main_meal": _dish_list(m.main_meal),
            "side_meal": _dish_list(m.side_meal),
            "cheese": _dish_list(m.cheese),
            "dessert": _dish_list(m.dessert),
        }
        for m in c.menus(d_from, d_to)
    ]


@mcp.tool(name="telecharger_document", description="Télécharger une pièce jointe Pronote et retourner son contenu encodé.", annotations=READ_ONLY)
def download_document(url: str, name: str = "document") -> dict:
    """Download a Pronote document/attachment by URL and return its content.

    Use the 'url' field from get_homework / get_timetable (include_content) /
    get_information attachment entries. Small files (<8MB) are returned as
    base64. Larger files are refused with a note, since MCP responses aren't
    meant to carry huge binaries.

    Args:
        url: The attachment URL, exactly as returned by another tool.
        name: A filename to report back (cosmetic only).
    """
    c = get_client()
    base_parsed = urllib.parse.urlparse(PRONOTE_URL)
    target_parsed = urllib.parse.urlparse(url)
    allowed_scheme = base_parsed.scheme or "https"
    if (
        target_parsed.scheme not in ("https", allowed_scheme)
        or not target_parsed.hostname
        or not base_parsed.hostname
        or target_parsed.hostname.lower() != base_parsed.hostname.lower()
    ):
        raise ValueError("Refusing to download URL outside the configured PRONOTE_URL host.")

    with c.communication.session.get(
        url, timeout=15, allow_redirects=False, stream=True
    ) as response:
        if response.status_code != 200:
            raise RuntimeError(f"Failed to download attachment (HTTP {response.status_code}).")

        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_ATTACHMENT_BYTES:
                return {
                    "name": name,
                    "ok": False,
                    "reason": f"File exceeds the {MAX_ATTACHMENT_BYTES} byte limit.",
                }
            chunks.append(chunk)
        content = b"".join(chunks)
        content_type = response.headers.get("Content-Type")

    return {
        "name": name,
        "ok": True,
        "content_type": content_type,
        "size_bytes": len(content),
        "base64": base64.b64encode(content).decode("ascii"),
    }


@mcp.tool(name="obtenir_url_calendrier", description="Obtenir l'URL iCalendar personnelle de l'emploi du temps.", annotations=READ_ONLY)
def get_ical_url() -> str:
    """Get a personal iCalendar (.ics) URL for the timetable, importable into any calendar app."""
    c = get_client()
    return c.export_ical()


@mcp.tool(name="obtenir_emploi_du_temps_pdf", description="Générer l'URL d'un PDF de l'emploi du temps de la semaine.", annotations=READ_ONLY)
def get_timetable_pdf(day: str = "") -> str:
    """Generate a downloadable PDF timetable URL for the week containing a date."""
    c = get_client()
    selected_day = _parse_date(day, None)
    return c.generate_timetable_pdf(selected_day)


@mcp.custom_route("/", methods=["GET"])
async def health(_request: Request) -> PlainTextResponse:
    return PlainTextResponse("pronote-mcp: ok")


# --------------------------------------------------------------------------
# Entrypoint
# --------------------------------------------------------------------------

if __name__ == "__main__":
    if "--http" in sys.argv:
        if len(MCP_SECRET) < 16:
            raise SystemExit(
                "MCP_SECRET must be set (at least 16 characters) in HTTP mode. Refusing to start unprotected."
            )

        safe_secret = urllib.parse.quote(MCP_SECRET, safe="")
        middleware = []
        if CORS_ORIGINS:
            middleware.append(
                Middleware(
                    CORSMiddleware,
                    allow_origins=CORS_ORIGINS,
                    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
                    allow_headers=["*"],
                    expose_headers=["Mcp-Session-Id"],
                )
            )

        mcp.run(
            transport="http",
            host=HOST,
            port=PORT,
            path=f"/mcp/{safe_secret}",
            middleware=middleware or None,
        )
    else:
        mcp.run(transport="stdio")
