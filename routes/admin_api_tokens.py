"""
Сторінка власника магазину для керування API-токенами (/admin/api-tokens):
створити токен з обмеженими правами й терміном дії, побачити його один раз,
відкликати. Лише власник магазину (не staff) і лише реальний вхід - навіть
у DEMO_MODE (токен - це довгоживучий доступ, демо-обхід тут неприйнятний).
"""
from datetime import datetime
from functools import wraps

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for, current_app
from flask_babel import gettext as _
from flask_login import current_user

from extensions import db
from models.api_token import (
    ApiToken, ALL_SCOPES, ALLOWED_EXPIRY_DAYS, MAX_ACTIVE_TOKENS_PER_STORE,
    SCOPE_READ, SCOPE_CATALOG_WRITE, SCOPE_CONTENT_WRITE, SCOPE_AUTOMATION_WRITE,
)

api_tokens_bp = Blueprint("api_tokens", __name__)

SCOPE_LABELS = {
    SCOPE_READ: "Читання налаштувань, категорій, товарів, блоків і блогу",
    SCOPE_CATALOG_WRITE: "Створення та зміна категорій і товарів (нові товари - вимкнені)",
    SCOPE_CONTENT_WRITE: "Тексти, дизайн-пресети, блоки головної, чернетки блогу",
    SCOPE_AUTOMATION_WRITE: "Вмикання ШІ-продавця та ШІ-блогера, розклад і автогенерація статей (витрати платформи; автопублікація лишається за власником)",
}


def store_owner_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated:
            flash(_("Потрібен вхід в адмін-панель."), "warning")
            return redirect(url_for("user_auth.user_login", next=request.path))
        store = g.get("store")
        if store is None or store.owner_user_id != current_user.id:
            abort(403)
        return fn(*args, **kwargs)
    return wrapper


@api_tokens_bp.route("/admin/api-tokens", methods=["GET"])
@store_owner_required
def admin_api_tokens():
    tokens = (
        ApiToken.query.filter_by(store_id=g.store.id)
        .order_by(ApiToken.created_at.desc())
        .all()
    )
    return render_template(
        "admin/api_tokens.html",
        tokens=tokens,
        scopes=ALL_SCOPES,
        scope_labels=SCOPE_LABELS,
        expiry_days=ALLOWED_EXPIRY_DAYS,
        new_token=None,
        now=datetime.utcnow(),
    )


@api_tokens_bp.route("/admin/api-tokens", methods=["POST"])
@store_owner_required
def admin_api_tokens_create():
    name = (request.form.get("name") or "").strip()[:100]
    try:
        days = int(request.form.get("days", "7"))
    except ValueError:
        days = 0
    scopes = [s for s in request.form.getlist("scopes") if s in ALL_SCOPES]
    if not name:
        flash(_("Вкажіть назву токена (наприклад, «Felix»)."), "danger")
        return redirect(url_for(".admin_api_tokens"))
    if days not in ALLOWED_EXPIRY_DAYS:
        flash(_("Недопустимий термін дії."), "danger")
        return redirect(url_for(".admin_api_tokens"))
    if ApiToken.active_count(g.store.id) >= MAX_ACTIVE_TOKENS_PER_STORE:
        flash(_("Забагато активних токенів. Відкличте непотрібні."), "danger")
        return redirect(url_for(".admin_api_tokens"))

    row, raw = ApiToken.issue(g.store.id, name, scopes, days, user_id=current_user.id)
    db.session.commit()
    current_app.logger.info("api token created store=%s token=%s scopes=%s", g.store.id, row.prefix, row.scopes)

    tokens = ApiToken.query.filter_by(store_id=g.store.id).order_by(ApiToken.created_at.desc()).all()
    response = current_app.make_response(render_template(
        "admin/api_tokens.html",
        tokens=tokens,
        scopes=ALL_SCOPES,
        scope_labels=SCOPE_LABELS,
        expiry_days=ALLOWED_EXPIRY_DAYS,
        new_token=raw,
        now=datetime.utcnow(),
    ))
    response.headers["Cache-Control"] = "no-store"
    return response


@api_tokens_bp.route("/admin/api-tokens/<int:token_id>/revoke", methods=["POST"])
@store_owner_required
def admin_api_tokens_revoke(token_id):
    row = ApiToken.query.filter_by(id=token_id, store_id=g.store.id).first_or_404()
    if row.revoked_at is None:
        row.revoked_at = datetime.utcnow()
        db.session.commit()
        current_app.logger.info("api token revoked store=%s token=%s", g.store.id, row.prefix)
    flash(_("Токен відкликано."), "success")
    return redirect(url_for(".admin_api_tokens"))
