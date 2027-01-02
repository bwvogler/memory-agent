"""The two pages that say what this service is: `/` and `/privacy`.

Google's consent screen links to both, and both are read by people who have
not signed in, so neither asks the database anything, and neither names a
household or a page one has shared.

**Every sentence in `privacy` is a claim about the code.** What is stored is
in `app/sitestore.py` (`site_visitors`, `site_events`, the values
`statement_for` fills in), the cookies are in `main.py`, and what Google is
asked for is in `google.py`. A change to any of those is a change to this
page, in the same commit. tests/test_publicsite.py holds the parts that can
be held: the days, the cookies' names, and the columns.

Who runs this copy and what they call it are settings (`config.py`), since
the repository is public and every operator has their own.
"""

from __future__ import annotations

from html import escape

from .pages import shell

# How long the record of opens and changes is kept. The wiki app deletes it
# (EVENTS_KEPT_DAYS in app/sitestore.py); a test holds the two together.
EVENTS_KEPT_DAYS = 180


def _mailto(contact: str) -> str:
    return f'<a href="mailto:{escape(contact)}">{escape(contact)}</a>'


def home(*, service: str, contact: str, assets: dict[str, str]) -> str:
    asks = f"<p>Questions: {_mailto(contact)}</p>" if contact else ""
    body = (
        '<main class="card page">'
        f"<h1>{escape(service)}</h1>"
        "<p>This service hosts small web pages that a household shares with "
        "people it knows, such as a list of things to lend, a sign-up sheet or "
        "a gift list. You open a page with the link the household gave you, and "
        "depending on the page you can look things up, add to it or change what "
        "you added. Pages are not listed here.</p>"
        "<h2>Why it asks you to sign in with Google</h2>"
        "<p>So that the household knows who opened its page and who added what, "
        "and can share a page with only the people it names. The service keeps "
        "your name, email address and Google account ID, and cannot reach "
        "anything else in your Google account.</p>"
        '<p><a href="/privacy">Privacy policy</a></p>'
        f"{asks}</main>"
    )
    return shell(service, body, assets)


def privacy(
    *,
    service: str,
    contact: str,
    session_days: int,
    signin_minutes: int,
    cookies: tuple[str, str],
    assets: dict[str, str],
) -> str:
    name = escape(service)
    session_cookie, signin_cookie = (escape(c) for c in cookies)
    ask = (
        f"<p>Email {_mailto(contact)} from the address you signed in with, and "
        "say which page you opened. You can also ask the household that shared "
        "it.</p>"
        if contact
        else "<p>Ask the household that shared the page with you.</p>"
    )
    body = f"""<main class="card page">
<h1>Privacy policy</h1>
<p>{name} hosts web pages that households share with people they know. This is
what it keeps about you when you open one, and who can see it.</p>

<h2>What is collected</h2>
<ul>
<li><b>From Google, when you sign in:</b> your name, your email address and your
Google account ID. Anything else Google sends with them, such as your picture, is
not kept, and the service cannot see your password or anything else in your
account.</li>
<li><b>When you use a page:</b> when you first and last used one of that
household's pages, each time you open one or are turned away, and each time you
try to add or change something: which action it was, when, and whether it changed
anything.</li>
<li><b>What you put on a page:</b> whatever you enter or choose that the page
saves. The page may save your name, your email address and a number that stands
for you with it.</li>
<li><b>From the household:</b> if it shares a page with named people only, the
list of their email addresses.</li>
<li><b>Server logs:</b> your network (IP) address, the addresses you request
here, and when.</li>
</ul>

<h2>Why</h2>
<p>To let in the people a page is meant for, to show the household who opened it
and who added what, and to prevent misuse. It is not sold or used for
advertising, and no other company's trackers are on these pages.</p>

<h2>Who can see it</h2>
<ul>
<li><b>The household that shared the page.</b> Households do not see each
other's records.</li>
<li><b>The household's AI assistant,</b> which can read what is saved through its
pages and the addresses of people it names. What the assistant reads or writes
may be processed by the companies that provide it and the services it
uses.</li>
<li><b>Other people who can open the page,</b> if it shows them what you added.
That can include your name, and your email address if the household set the page
up that way.</li>
<li><b>Whoever operates this service,</b> who can reach everything above, and
the companies that host it and its databases for them.</li>
</ul>

<h2>How it is protected</h2>
<p>Pages are served over an encrypted connection. Each household's records are
kept apart, and a page can only do with them what that household approved for
it.</p>

<h2>Cookies</h2>
<ul>
<li><code>{session_cookie}</code> keeps you signed in, for up to {session_days}
days or until you sign out. It holds your name, email address and Google account
ID, signed so that it cannot be altered.</li>
<li><code>{signin_cookie}</code> is set while you sign in, for up to
{signin_minutes} minutes, and removed when you finish.</li>
</ul>
<p>The service sets no others.</p>

<h2>How long it is kept</h2>
<ul>
<li>The record of when you opened, added or changed something is deleted once it
is more than {EVENTS_KEPT_DAYS} days old, the next time that household's system
restarts.</li>
<li>Your name, email address, account ID and the times of your first and last
visit are kept until you ask for them to be deleted.</li>
<li>Lists of who may open a page, past ones included, are kept until you ask for
your address to be taken off them.</li>
<li>What you put on a page becomes part of the household's records. It is kept
until the household removes it, you remove it on a page that lets you, or you ask
for it to be deleted.</li>
<li>The household's history of changes to its records holds what you added, even
after it is removed, until that history is cleared.</li>
<li>The household's saved chats with its assistant, and notes made from them, can
repeat what you added. They have no set end.</li>
<li>Backups and server logs are kept for as long as the companies that host the
service keep them.</li>
</ul>

<h2>How to have it deleted</h2>
{ask}
<p>Your record, what you added and its place in the household's history of changes
are then deleted. Chats, notes, backups and server logs are not searched.</p>
<p>Sign out first: opening a page again while you are signed in records you
again.</p>

<p><a href="/">About this service</a></p>
</main>"""
    return shell(f"Privacy policy - {service}", body, assets)
