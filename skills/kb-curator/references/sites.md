# What a site's page can do

A site's page is ONE HTML document: its markup, one or more `<style>` blocks
and one or more `<script>` blocks, all inline. It is shown to people outside
the household inside a sandbox the browser enforces. This file is the whole of
what the page can rely on. If something is not here, it does not work.

## What the sandbox takes away

The page belongs to no web address, and has no network.

- **Nothing loads from anywhere.** No `<script src>`, no `<link href>`, no
  web fonts, no images by URL, no `@import`. Put CSS and JavaScript in the
  page. An image is a `data:` address or inline `<svg>`.
- **No requests.** `fetch`, `XMLHttpRequest`, `WebSocket` and `sendBeacon`
  all fail.
- **No storage.** `document.cookie`, `localStorage` and `sessionStorage`
  throw. Keep state in variables; it lasts until the page is closed.
- **No forms that submit, no pop-ups, no `alert`/`confirm`/`prompt`, no
  `eval`.** Use a `<button>` with a click listener, not `<form action>`.
  Show a message by writing it into the page.
- **An ordinary link to another site does nothing.** Use `site.open(url)`.
- Use system fonts: `font-family: system-ui, sans-serif`.

## `window.site`

It is there before any of the page's scripts run.

| | |
|---|---|
| `site.me.name` | The signed-in visitor's display name. There is no id and no email here. |
| `site.preview` | `true` when a household member is looking at a draft. Writes are refused in a preview. |
| `site.statements` | The statements this site has: `[{name, kind, params}]`. |
| `site.query(name, args)` | Runs a read statement. Resolves to an array of row objects. |
| `site.run(name, args)` | Runs a write statement. Resolves to `{changed: n}`: how many rows it changed. |
| `site.onChange(fn)` | Calls `fn` after this visitor's own write, when the tab is looked at again, and about every 30 seconds. Use it to redraw. |
| `site.open(url)` | Asks the visitor, showing the address, then opens it in a new tab. |

`args` is an object whose keys are the statement's declared parameters:
`site.run("borrow", { id: 12 })`. Never pass who the visitor is: the server
fills `:visitor` in and ignores anything the page sends under that name.

A read returns at most 500 rows. Values arrive as JSON: numbers, strings,
booleans, `null`; a date is a string like `"2026-03-01"`.

### When a call fails

The promise rejects with an `Error` whose `code` is one of:

| `code` | Means |
|---|---|
| `failed` | The database refused it (a constraint, a bad value). `err.state` is the SQL error class. |
| `unknown_statement` | The site has no statement by that name. |
| `preview_reads_only` | A write, in a preview. Say "this is a preview". |
| `rate_limited` | Too many writes; try again later. |
| `too_large` | The arguments were too big. |
| `sign_in`, `not_allowed`, `not_found` | The visitor's session ended, or the site was unpublished. |

Always `catch`, and write what happened into the page in plain words.

`changed` is `0` when a write's conditions matched nothing: someone else
claimed the gift first, or the row was not this visitor's. Check it and say
so ("Someone got there first") and redraw.

## Draw with `textContent`, never `innerHTML`

Everything in a row may have been typed by a visitor. If it goes into the
page as markup, one visitor's text runs as script in the next visitor's
browser and can act as them. So:

```js
const li = document.createElement("li");
li.textContent = row.name;          // right
list.append(li);

list.innerHTML += "<li>" + row.name + "</li>";   // never
```

`innerHTML`, `outerHTML`, `insertAdjacentHTML` and `document.write` are
flagged by the checks wherever they appear. Build static markup in the HTML
itself, and fill it in with `textContent`, `append` and `replaceChildren`.

Never set `href`, `src` or `style` from a row's value either.

## A page that works

```html
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lending library</title>
<style>
  body { font: 16px/1.5 system-ui, sans-serif; margin: 0; padding: 24px; }
  ul { list-style: none; padding: 0; display: grid; gap: 10px; max-width: 520px; }
  li { display: flex; gap: 12px; align-items: center; padding: 12px 16px;
       border: 1px solid #dfe5d8; border-radius: 12px; }
  .name { flex: 1; font-weight: 600; overflow-wrap: anywhere; }
  #note { min-height: 1.5em; color: #8a2f2f; }
</style>
</head>
<body>
<h1>Lending library</h1>
<p id="hello"></p>
<ul id="list"></ul>
<p id="note" role="status"></p>
<script>
  const list = document.getElementById("list");
  const note = document.getElementById("note");
  document.getElementById("hello").textContent = "Hello " + site.me.name;

  async function draw() {
    let rows;
    try { rows = await site.query("items"); }
    catch (err) { note.textContent = "Could not load the list."; return; }
    list.replaceChildren(...rows.map((row) => {
      const li = document.createElement("li");
      const name = document.createElement("span");
      name.className = "name";
      name.textContent = row.name;
      const state = document.createElement("span");
      state.textContent = !row.taken ? "Available"
        : row.mine ? "You have it" : "Out with " + row.borrower;
      li.append(name, state);
      if (!row.taken || row.mine) {
        const button = document.createElement("button");
        button.textContent = row.mine ? "Give back" : "Borrow";
        button.addEventListener("click", async () => {
          note.textContent = "";
          try {
            const done = await site.run(row.mine ? "give_back" : "borrow", { id: row.id });
            if (!done.changed) note.textContent = "Someone got there first.";
          } catch (err) {
            note.textContent = err.code === "preview_reads_only"
              ? "This is a preview, so nothing was saved."
              : "That did not work. Try again.";
          }
        });
        li.append(button);
      }
      return li;
    }));
  }
  site.onChange(draw);
  draw();
</script>
</body>
</html>
```

With these statements:

```sql
-- items (read)
SELECT id, name, borrowed_by IS NOT NULL AS taken,
       borrowed_by = :visitor AS mine, borrowed_name AS borrower
FROM things ORDER BY name

-- borrow (write; id bigint)
UPDATE things SET borrowed_by = :visitor, borrowed_name = :visitor_name
WHERE id = :id AND borrowed_by IS NULL

-- give_back (write; id bigint)
UPDATE things SET borrowed_by = NULL, borrowed_name = NULL
WHERE id = :id AND borrowed_by = :visitor
```

## Design

- It will mostly be opened on a phone, from a message. One column, large tap
  targets, nothing that needs hover.
- The page sits under a thin bar that already shows the site's title and a
  sign-out button. Do not draw your own.
- Say what the page is for in its first line. A visitor arrives with no
  context.
- Keep it under 500 kB. A photo as a `data:` address uses that up quickly;
  prefer none, or a small one.
