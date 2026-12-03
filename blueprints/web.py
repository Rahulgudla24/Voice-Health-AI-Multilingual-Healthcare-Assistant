"""HTML pages: the chat app, history, and the printable summary."""
from __future__ import annotations

from typing import Any

from flask import Blueprint, Response, abort, g, redirect, render_template, request, session, url_for

from app import svc
from blueprints.api import account_id
from modules import guidance, i18n, security
from modules import risk as R

bp = Blueprint("web", __name__)


def _page_lang() -> dict[str, Any]:
    code = i18n.normalize_language(request.args.get("lang") or session.get("lang") or "en")
    meta = i18n.get_language(code).data["meta"]
    return {"lang": code, "html_lang": meta["html_lang"], "ui": i18n.ui_bundle(code), "meta": meta}


@bp.get("/")
def landing() -> str:
    """Public homepage; every call-to-action leads to the voice assistant at /app."""
    return render_template("landing.html")


@bp.get("/app")
def index() -> str:
    return render_template("index.html", page="chat", **_page_lang())


@bp.get("/history")
def history() -> str:
    return render_template("history.html", page="history", **_page_lang())


@bp.get("/favicon.ico")
def favicon() -> Response:
    return Response(status=204)


@bp.get("/summary/<sid>")
def summary(sid: str) -> str | Response:
    """Printable summary (browser "Save as PDF" shapes all six scripts correctly, unlike a server-side PDF library)."""
    s = svc()
    u = session.get("uid")
    if s.cfg.require_login and account_id() is None:
        return redirect(url_for("web.index"))                    # sign in first
    rec = s.storage.load_session(sid, u) if security.valid_id(sid) and security.valid_id(u) else None
    if rec is None or not rec["state"].get("assessment"):
        abort(404)
    state = rec["state"]
    lang = state["language"]
    g.lang = lang
    assessment = R.Assessment.from_dict(state["assessment"])
    result = guidance.build_result(state, assessment, lang, state.get("country") or s.cfg.default_country, llm=None)
    messages = [m for m in s.storage.list_messages(sid, u) if m["role"] == "user" and m.get("text")]
    docs = []
    for d in s.storage.list_documents(sid, u):
        used = [f for f in (d["findings"] or {}).get("findings", []) if f.get("confirmed") and not f.get("removed")]
        if used:
            docs.append({"filename": security.sanitize_filename(d["filename"]), "count": len(used)})
    meta = i18n.get_language(lang).data["meta"]
    import datetime as dt
    stamp = dt.datetime.fromtimestamp(rec["updated_at"]).strftime("%Y-%m-%d %H:%M")
    return render_template("summary.html", page="summary", lang=lang, html_lang=meta["html_lang"], ui=i18n.ui_bundle(lang), meta=meta, result=result,
                           said=[m["text"] for m in messages][:12], docs=docs, stamp=stamp, sid=sid[:8])
