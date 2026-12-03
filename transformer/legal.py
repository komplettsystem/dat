"""The imprint and privacy pages: texts in transformer/web, filled in with the operator's details from the environment.

Nothing personal is in the code or the repository. The operator sets these in the service's environment (deploy/.env):

  TRANSFORMER_LEGAL_NAME       who is responsible (required)
  TRANSFORMER_LEGAL_ADDRESS    postal address, lines separated by \\n (required)
  TRANSFORMER_CONTACT_EMAIL    where questions and requests go (required)
  TRANSFORMER_HOSTING_LABEL    the hosting company and place, named in the privacy text (required)
  TRANSFORMER_LEGAL_EXTRA      anything else the law asks of this operator, such as a VAT id; lines separated by \\n (optional)
  TRANSFORMER_BACKUP_LABEL     where the encrypted nightly backup is kept, named in the privacy text (optional; set it when deploy/backup.sh is in use)
  TRANSFORMER_LEGAL_REVIEWED   "1" once someone who knows the law has read both pages; until then both show a draft banner

The pages are always served. The request-an-invitation page, which collects email addresses, is served only when the four required
details are set (see `complete`). The privacy text states what the code does (what is held and for how long, what goes to a model), so
a change to any of that has to change the text: tests/test_legal.py checks the numbers it quotes against the configuration.
"""
import html
import os
import re

REQUIRED = ("TRANSFORMER_LEGAL_NAME", "TRANSFORMER_LEGAL_ADDRESS", "TRANSFORMER_CONTACT_EMAIL", "TRANSFORMER_HOSTING_LABEL")
LEGAL_PAGES = ("imprint.html", "privacy.html")
FILLED_PAGES = (*LEGAL_PAGES, "claim.html")  # the invitation page carries the notice about the language model, with the same placeholders
NOTICE_VERSION = 1  # the notice about the language model on the invitation page; raise it when what that notice says changes
DRAFT = '<p class="draft">Draft text, not yet read by someone who knows the law. The operator has not marked it as reviewed.</p>'
REQUEST_SECTION = ('<h2>If you ask for an invitation</h2><p>The request page stores the email address you type and the time of your request, for at most '
                   '{{request_days}} days, only to send you an invitation by hand. It is deleted when the request has been handled. Nothing is sent to you '
                   'automatically. Your network address is kept in memory for an hour to limit how often one visitor can ask, and is not written to disk. '
                   'Basis: your request, so that we can answer it (Article 6(1)(b) of the GDPR).</p>')
BACKUP_DAYS = 14  # how long snapshots are kept: the same number as `--keep-daily` in deploy/backup.sh (tests/test_legal.py compares them)
MODEL_ROUTES = {"openrouter": "OpenRouter, which passes each request on to the company that runs the model",
                "claude-cli": "Anthropic, through the operator's own account"}


def env_value(name: str, env=None) -> str:
    return ((env if env is not None else os.environ).get(name) or "").strip()


def complete(env=None) -> bool:
    """All details the imprint needs are set."""
    return all(env_value(k, env) for k in REQUIRED)


def reviewed(env=None) -> bool:
    return env_value("TRANSFORMER_LEGAL_REVIEWED", env) == "1"


def mailto_hint(env=None) -> str:
    """The sentence shown on the start page in place of the request form: a mail link to the operator's contact address, or nothing if none is set."""
    email = env_value("TRANSFORMER_CONTACT_EMAIL", env)
    return f' Or write to <a href="mailto:{html.escape(email, quote=True)}">{html.escape(email)}</a>.' if email else ""


def _lines(text: str) -> str:
    parts = [x.strip() for x in text.replace("\\n", "\n").split("\n") if x.strip()]
    return "<br>".join(html.escape(x) for x in parts)


def fill(template: str, cfg, env=None) -> str:
    """The template with every {{placeholder}} replaced. Everything from the environment is escaped; an unknown placeholder is an error."""
    unset = "(not set)"
    name, email = env_value("TRANSFORMER_LEGAL_NAME", env), env_value("TRANSFORMER_CONTACT_EMAIL", env)
    extra = _lines(env_value("TRANSFORMER_LEGAL_EXTRA", env))
    backup = env_value("TRANSFORMER_BACKUP_LABEL", env)
    values = {
        "name": html.escape(name) or unset,
        "address": _lines(env_value("TRANSFORMER_LEGAL_ADDRESS", env)) or unset,
        "email": html.escape(email) or unset,
        "email_link": f'<a href="mailto:{html.escape(email, quote=True)}">{html.escape(email)}</a>' if email else unset,
        "hosting": html.escape(env_value("TRANSFORMER_HOSTING_LABEL", env)) or unset,
        "extra": f"<p>{extra}</p>" if extra else "",
        "draft": "" if reviewed(env) else DRAFT,
        "retention_days": f"{cfg.retention_days:g}",
        "request_days": f"{cfg.invitation_request_days:g}",
        "model_route": MODEL_ROUTES.get(cfg.provider, html.escape(cfg.provider)),
        "request_section": REQUEST_SECTION if cfg.invitation_requests else "",
        "backup_days": str(BACKUP_DAYS),
        "notice_version": str(NOTICE_VERSION),
        "backup_recipient": f" The encrypted nightly backup of the service's data (not of uploaded files or results) is kept at {html.escape(backup)}." if backup else "",
    }
    values["request_section"] = re.sub(r"\{\{request_days\}\}", values["request_days"], values["request_section"])
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values[m.group(1)], template)
