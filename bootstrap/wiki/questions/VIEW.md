---
view:
  v: 1
  layout: cards
  fields: [topic, about, since]
  labels:
    topic: Topic
    about: About
    since: Came up
    skipped: Skipped on
  excerpt: true
  sort: [-since]
  group_by: status
  group_order: [open, skipped, never]
  counts: true
  value_labels:
    status:
      open: To ask
      skipped: Skipped for now
      never: Do not ask
  empty_labels:
    status: Unsorted
    topic: no topic yet
    about: nothing linked yet
  empty: Nothing to ask right now. Questions appear here when something comes up that the wiki cannot explain.
page:
  header: [status, topic, about, since, skipped]
---
# How this directory is displayed

The frontmatter above is a **view spec**: it draws this folder as cards grouped
by whether a question is still to be asked, with the newest first.

The whole file is the spec, which is why it lives here rather than in
`GUIDE.md` - the store replaces a file's frontmatter wholesale on every write,
so a spec sharing a file with prose would be deleted by the first turn that
rewrote the prose without repeating it.

Ask the agent to change it in plain language: "group the questions by topic
instead".
