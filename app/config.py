"""Configuration, read once from the environment at import time."""

import os
import re
from dataclasses import dataclass, field


def _csv(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [p.strip().lower() for p in raw.split(",") if p.strip()]


def _optional_float(name: str) -> float | None:
    """A float, or None when unset, empty or not a number - `validate`
    reports the last, since a ceiling silently ignored is a rule nobody set."""
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


def _bool(name: str, *, default: bool = False) -> bool:
    return os.environ.get(name, "1" if default else "0").lower() in ("1", "true", "yes")


def _name_map(name: str) -> dict[str, str]:
    """Parse `email=Name,email=Name` into a lookup. Malformed entries are skipped."""
    raw = os.environ.get(name, "")
    out: dict[str, str] = {}
    for raw_pair in raw.split(","):
        pair = raw_pair.strip()
        if "=" not in pair:
            continue
        email, _, display = pair.partition("=")
        email = email.strip().lower()
        display = display.strip()
        if email and display:
            out[email] = display
    return out


# Every decision app/decide.py may ask Jev about. A name outside this set in
# JEV_PURPOSES or JEV_ENFORCE is a typo, and a typo there is silent - the
# purpose is simply never asked, or never acts - so validate() reports it.
JEV_PURPOSES = ("reflect", "search", "deferral", "effort")
# The reasoning-effort levels the CLI accepts (`--effort`).
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


# Shared with scripts/deploy_plan.py, which checks an operator's households.json
# against the same rule before anything is deployed.
# A household's part of a public site's address (publicsite/ uses the same rule).
SITE_HANDLE_PATTERN = re.compile(r"[a-z][a-z0-9-]{1,29}")
BEADS_PREFIX_PATTERN = re.compile(r"[a-z][a-z0-9]{1,9}")
REPO_BEADS_PREFIX = "img"


@dataclass(frozen=True)
class Config:
    anthropic_api_key: str = os.environ.get("ANTHROPIC_API_KEY", "")
    agent_model: str = os.environ.get("AGENT_MODEL", "claude-sonnet-5-5")
    # The reasoning effort every turn starts at. Set explicitly, because the
    # CLI's own default differs by model and has moved between versions
    # (measured: `high` for Sonnet 4.6, `medium` for Sonnet 5.5). Set but
    # empty passes nothing and leaves the choice to the CLI. The `effort`
    # decision purpose (app/decide.py) may raise a conversation above it.
    agent_effort: str = os.environ.get("AGENT_EFFORT", "medium")
    # Passed to the CLI as ENABLE_TOOL_SEARCH: "true" defers every MCP tool's
    # schema until a turn searches for it, "false" loads them all upfront. Not
    # "auto" - that flips at a context-share threshold which moves whenever a
    # server is added, so the agent's world would change under it unannounced.
    tool_search: str = os.environ.get("AGENT_TOOL_SEARCH", "true")
    # The model behind the `consultant` subagent (agent._named_agents): a
    # stronger model the main one may ask for a second opinion, which costs
    # nothing on a turn that does not ask. A full ID rather than the `opus`
    # alias, so the bill does not change when an alias moves. Set but empty
    # declares no consultant at all.
    consultant_model: str = os.environ.get("CONSULTANT_MODEL", "claude-opus-5-5")

    kb_database_url: str = os.environ.get("KB_DATABASE_URL", "")
    kb_mount: str = os.environ.get("KB_MOUNT", "/mnt/kb")
    # The connection household tables are reached with (app/tablestore.py,
    # docs/decisions/0032): a role that owns the `household` schema and can
    # touch nothing else, since what runs on it is SQL the agent wrote. Never
    # a fallback to KB_DATABASE_URL - that is the owning role, and the role
    # is the control. Unset turns tables off: no tool, no view.
    kb_tables_database_url: str = os.environ.get("KB_TABLES_DATABASE_URL", "")
    # Public sites over those tables (app/sitestore.py). The address of the
    # public app (publicsite/), and this household's handle there: a site is
    # reached at <SITE_PUBLIC_URL>/<SITE_HANDLE>/<slug>. Either unset, or no
    # tables connection, and there are no sites and no site tools.
    site_public_url: str = os.environ.get("SITE_PUBLIC_URL", "").rstrip("/")
    site_handle: str = os.environ.get("SITE_HANDLE", "").strip().lower()

    session_database_url: str = os.environ.get("SESSION_DATABASE_URL", "")
    work_dir: str = os.environ.get("WORK_DIR", "/work")

    # Where app/mcp_catalog.py writes the credential files its servers insist on
    # reading from disk. Container-local ON PURPOSE, and the default should stay
    # that way: not WORK_DIR, because the volume outlives the process and has no
    # savepoint covering it, and not KB_MOUNT, which the agent can read. Nothing
    # here is state - it is rewritten from the environment at every boot.
    mcp_state_dir: str = os.environ.get("MCP_STATE_DIR", "/tmp/mcp-catalog")  # noqa: S108

    cf_team_domain: str = os.environ.get("CF_ACCESS_TEAM_DOMAIN", "")
    cf_aud: str = os.environ.get("CF_ACCESS_AUD", "")
    # Two independent allowlists, checked as OR: a caller passes if their email
    # matches EITHER list. Domain matching is for "anyone at this company";
    # explicit emails are for "these specific people", which matters whenever
    # the addresses aren't on a domain you control (e.g. personal Gmail
    # accounts) - allowlisting "gmail.com" would let in every Gmail user alive.
    # Leaving both empty allows anyone Access itself lets through.
    allowed_email_domains: list[str] = field(
        default_factory=lambda: _csv("ALLOWED_EMAIL_DOMAINS")
    )
    allowed_emails: list[str] = field(default_factory=lambda: _csv("ALLOWED_EMAILS"))

    dev_bypass_auth: bool = _bool("DEV_BYPASS_AUTH")
    dev_fake_email: str = os.environ.get("DEV_FAKE_EMAIL", "dev@localhost")

    max_turns: int = int(os.environ.get("MAX_TURNS", "30"))

    # A whole-turn backstop, independent of max_turns (which counts model turns,
    # not wall-clock time - a single slow tool call never trips it). Exists
    # because a stuck turn is never evicted (see turns.Registry._evict) and
    # blocks the whole household behind it until the process restarts. See
    # img-r7o and docs/decisions/0017.
    turn_timeout_seconds: float = float(os.environ.get("TURN_TIMEOUT_SECONDS", "900"))

    # How many turns that went WELL may be reviewed for something worth
    # keeping, per 24 hours (agent.review_turn). A review is a whole agent
    # turn nobody asked for, so the cap is what bounds its cost; 0 turns
    # reviews off and leaves reflection on failures exactly as it was.
    review_max_per_day: int = int(os.environ.get("REVIEW_MAX_PER_DAY", "3"))

    # Pages the wiki already holds about a message, offered to the agent in
    # front of it (app/related.py). How many per message; 0 turns it off and
    # leaves every turn exactly as it was. With VOYAGE_API_KEY set this
    # embeds the text of each message a person sends, where before only page
    # text and the agent's own queries went to Voyage.
    related_max_pages: int = int(os.environ.get("RELATED_MAX_PAGES", "5"))
    # Cosine distance within which a page only the dense half found is
    # offered: a paraphrase. Unset here, which offers none on meaning alone,
    # and set in fly.toml, because the number belongs to one embedding model
    # (docs/decisions/0020 has the measurement). Each `related` event records
    # the distances it saw, so it can be fitted on a real wiki.
    related_max_distance: float | None = _optional_float("RELATED_MAX_DISTANCE")
    # How many scheduled runs may start per 24 hours, across every schedule
    # (app/schedule.py). Each is a whole agent turn with nobody watching, so
    # the cap bounds the spend whatever has been scheduled; 0 turns the
    # scheduler off.
    schedule_max_runs_per_day: int = int(
        os.environ.get("SCHEDULE_MAX_RUNS_PER_DAY", "8")
    )

    # Display names for the household chat, since Cloudflare Access does not
    # reliably carry a name claim. Reviewed config, same shape and same
    # argument as MCP_CLIENT_IDS/MCP_IDENTITY_EMAIL (ADR 0014): a name is
    # config, not KB content, because the prompt is built before any KB read.
    # An email missing from this map falls back to its local part - see
    # agent.display_name_for - never to blank.
    household_names: dict[str, str] = field(
        default_factory=lambda: _name_map("HOUSEHOLD_NAMES")
    )

    # How long a turn waits for a human. The two differ because their timeouts
    # resolve in opposite directions: an unanswered *question* proceeds on the
    # agent's judgement, so waiting longer costs only latency; an unanswered
    # *permission request* is denied, so waiting longer wastes a turn's budget
    # on something that was never going to be allowed.
    ask_timeout_seconds: float = float(os.environ.get("ASK_TIMEOUT_SECONDS", "600"))
    permission_timeout_seconds: float = float(
        os.environ.get("PERMISSION_TIMEOUT_SECONDS", "300")
    )
    # A location request resolves like a question (the agent proceeds without)
    # but is far shorter: it is answered by one tap or by nobody, and a turn
    # waiting ten minutes for a device fix is waiting for a closed tab.
    locate_timeout_seconds: float = float(
        os.environ.get("LOCATE_TIMEOUT_SECONDS", "60")
    )

    # Identity for a machine caller (the /mcp surface). Cloudflare Access
    # service tokens carry `common_name`, not `email`, so verify() would reject
    # one outright; these two turn an allowlisted token into a real identity.
    # Empty MCP_CLIENT_IDS - the default - keeps that rejection exactly as it
    # was. See docs/decisions/0014-the-machine-is-a-caller.md.
    mcp_client_ids: list[str] = field(default_factory=lambda: _csv("MCP_CLIENT_IDS"))
    mcp_identity_email: str = os.environ.get("MCP_IDENTITY_EMAIL", "")

    # A second, real-per-person path onto /mcp (ADR 0014 amendment): a household
    # member's own OAuth-authenticated email, permitted to drive the surface as
    # THEMSELVES rather than collapsed onto MCP_IDENTITY_EMAIL. Deliberately its
    # own list rather than a reuse of ALLOWED_EMAIL_DOMAINS/ALLOWED_EMAILS - the
    # same reasoning MCP_CLIENT_IDS already rests on: browsing and driving an
    # unattended, non-interactive turn are different grants. Empty by default,
    # so an untouched deployment refuses every real identity here. It guards
    # /mcp only: /mcp/chat starts no paid turn and admits any household
    # member.
    mcp_oauth_emails: list[str] = field(
        default_factory=lambda: _csv("MCP_OAUTH_EMAILS")
    )

    # Embedding provider for app/search.py's dense half (app/embed.py).
    # UNSET IS A SUPPORTED STATE AND THE DEFAULT: with no key, no wiki text
    # ever leaves this process, and search runs lexical-only against Postgres
    # full-text (see app/search.py). Setting it is the capability grant
    # (ADR 0015's spine): a human puts it in the environment through a
    # reviewed deploy. Deliberately NOT routed through app/mcp_catalog.py -
    # that grants the AGENT a tool; this key is used by the app and is never
    # reachable from a turn. See docs/decisions/0020.
    voyage_api_key: str = os.environ.get("VOYAGE_API_KEY", "")
    voyage_model: str = os.environ.get("VOYAGE_MODEL", "voyage-4-lite")

    # Typed decisions from TypeSafe's Jev model (app/decide.py). Same posture
    # as VOYAGE_API_KEY above, for the same reason: UNSET IS THE DEFAULT, and
    # with no key no request is made and every caller does what it did before
    # this existed. Setting the key sends text out of this process - which text
    # depends on the purpose, and docs/decisions/0022 lists each one.
    #
    # Two lists, because "may be asked" and "may change what the app does" are
    # different grants. JEV_PURPOSES is what is asked at all, and defaults to
    # every purpose so a key alone starts collecting evidence; narrow it to
    # keep a class of text in-process. JEV_ENFORCE is what may ACT on an
    # answer, and defaults to nothing: a purpose not listed there is asked,
    # logged beside what today's rule did, and otherwise ignored.
    #
    # The model is pinned to a version, not `jev-latest`: every threshold in
    # the callers was chosen against one model, and the alias moves a week
    # after each preview.
    typesafe_api_key: str = os.environ.get("TYPESAFE_API_KEY", "")
    jev_model: str = os.environ.get("JEV_MODEL", "jev-1.14.0")
    jev_purposes: list[str] = field(
        default_factory=lambda: (
            _csv("JEV_PURPOSES") if "JEV_PURPOSES" in os.environ else list(JEV_PURPOSES)
        )
    )
    jev_enforce: list[str] = field(default_factory=lambda: _csv("JEV_ENFORCE"))

    # The id prefix of this deployment's bead ledger. Ids are the join key
    # between a volume ledger and this repo's (scripts/beads-pull.sh,
    # docs/shipped-beads.jsonl), so each household's deployment needs its own
    # (docs/decisions/0023). Fixed when the ledger is first created: changing
    # it later renames nothing. The deploy passes it from the registry.
    beads_prefix: str = os.environ.get("BEADS_PREFIX", "").strip() or "kb"

    # The commit this image was built from, passed by the deploy with
    # `flyctl deploy --env` and reported by /healthz as `commit`. It is what
    # scripts/deploy_plan.py diffs against, so it has to be what is actually
    # running. Empty for a deploy made by hand, which the next pipeline run
    # then treats as "unknown" and deploys over.
    app_commit: str = os.environ.get("APP_COMMIT", "").strip()

    # Attachments arrive base64-encoded inside a JSON body, which has no
    # natural size limit: without a cap, one large file is decoded into memory
    # and written to the volume before anything can object. The per-request cap
    # is what stops ten files each just under the per-file one.
    max_upload_bytes: int = int(os.environ.get("MAX_UPLOAD_BYTES", str(10 * 1024**2)))
    max_upload_total_bytes: int = int(
        os.environ.get("MAX_UPLOAD_TOTAL_BYTES", str(25 * 1024**2))
    )
    # A hand edit from the centre pane replaces one page's body. A wiki page is
    # prose; a megabyte is far past any real one and well short of a request
    # that could hold the event loop.
    max_edit_bytes: int = int(os.environ.get("MAX_EDIT_BYTES", str(1024**2)))

    # How long after its last write a stretch of wiki writes from a chat held
    # in another Claude app keeps the instance (app/outside_writes.py). It
    # normally ends sooner, when that chat's reply is logged; this is for a
    # chat that logs nothing, or a tab left open mid-reply. Measured on the
    # wall clock, since a suspended machine ticks no timer.
    outside_write_idle_seconds: float = float(
        os.environ.get("OUTSIDE_WRITE_IDLE_SECONDS", "120")
    )

    @property
    def certs_url(self) -> str:
        return f"https://{self.cf_team_domain}/cdn-cgi/access/certs"

    def validate(self) -> list[str]:
        """Return a list of fatal misconfigurations. Empty list means OK."""
        problems: list[str] = []
        if not self.anthropic_api_key:
            problems.append("ANTHROPIC_API_KEY is not set")
        if not self.kb_database_url:
            problems.append("KB_DATABASE_URL is not set")
        if self.dev_bypass_auth:
            # Loud, because shipping this to production would expose the agent
            # to anyone who can reach the origin.
            problems.append(
                "DEV_BYPASS_AUTH=1 — authentication is DISABLED. "
                "Never set this in production."
            )
        else:
            if not self.cf_team_domain:
                problems.append("CF_ACCESS_TEAM_DOMAIN is not set")
            if not self.cf_aud:
                problems.append("CF_ACCESS_AUD is not set")
        if self.mcp_client_ids and not self.mcp_identity_email:
            # Fails closed either way - an empty email cannot pass the allowlist
            # check - but silently, and the operator believes they enabled MCP.
            problems.append(
                "MCP_CLIENT_IDS is set but MCP_IDENTITY_EMAIL is not, so every "
                "machine caller will be rejected"
            )
        if self.agent_effort and self.agent_effort not in EFFORT_LEVELS:
            # The CLI would refuse it, and every turn would fail at start.
            problems.append(
                f"AGENT_EFFORT {self.agent_effort!r} is not one of "
                f"{list(EFFORT_LEVELS)}"
            )
        unknown = sorted(
            (set(self.jev_purposes) | set(self.jev_enforce)) - set(JEV_PURPOSES)
        )
        if unknown:
            problems.append(
                f"JEV_PURPOSES/JEV_ENFORCE name unknown purpose(s) {unknown}; "
                f"the known ones are {list(JEV_PURPOSES)}"
            )
        unasked = sorted(set(self.jev_enforce) - set(self.jev_purposes))
        if unasked:
            problems.append(
                f"JEV_ENFORCE lists {unasked}, which JEV_PURPOSES does not, so "
                "they are never asked and can never act"
            )
        if not BEADS_PREFIX_PATTERN.fullmatch(self.beads_prefix):
            problems.append(
                f"BEADS_PREFIX {self.beads_prefix!r} must be 2-10 lowercase "
                "letters or digits, starting with a letter"
            )
        elif self.beads_prefix == REPO_BEADS_PREFIX:
            problems.append(
                f"BEADS_PREFIX may not be {REPO_BEADS_PREFIX!r}: that is this "
                "repository's own ledger, and a pulled bead would collide"
            )
        raw_distance = os.environ.get("RELATED_MAX_DISTANCE", "").strip()
        if raw_distance and self.related_max_distance is None:
            problems.append(
                f"RELATED_MAX_DISTANCE {raw_distance!r} is not a number, so no "
                "page is offered on meaning alone"
            )
        if self.jev_enforce and not self.typesafe_api_key:
            problems.append(
                "JEV_ENFORCE is set but TYPESAFE_API_KEY is not, so nothing is "
                "asked and nothing is enforced"
            )
        if bool(self.site_public_url) != bool(self.site_handle):
            problems.append(
                "SITE_PUBLIC_URL and SITE_HANDLE must be set together; with "
                "one of them there are no sites"
            )
        if self.site_handle and not SITE_HANDLE_PATTERN.fullmatch(self.site_handle):
            problems.append(
                f"SITE_HANDLE {self.site_handle!r} must be 2-30 lowercase "
                "letters, digits or hyphens, starting with a letter"
            )
        if self.site_public_url and not self.site_public_url.startswith(
            ("https://", "http://localhost", "http://127.0.0.1")
        ):
            problems.append("SITE_PUBLIC_URL must be an https:// address")
        if self.site_public_url and not self.kb_tables_database_url:
            problems.append(
                "SITE_PUBLIC_URL is set but KB_TABLES_DATABASE_URL is not: a "
                "site is a face on a table, so there are no sites"
            )
        return problems


config = Config()
