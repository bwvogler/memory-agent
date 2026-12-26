---
view:
  v: 1
  layout: cards
  fields: [area, seen, since, revisit]
  labels:
    area: About
    seen: Times seen
    since: First noticed
    revisit: Look again
  excerpt: true
  sort: [-since]
  group_by: status
  group_order: [proposed, trying, forming, adopted, dropped, notebook]
  counts: true
  value_labels:
    status:
      proposed: Waiting for your answer
      trying: Trying it
      forming: Still forming
      adopted: How we do it now
      dropped: Not for us
      notebook: Notebook
  empty_labels:
    status: Unsorted
    area: no area yet
    revisit: no date set
  empty: No ideas yet. They appear here as the agent notices things - or ask it "what have you noticed?"
page:
  header: [status, area, seen, since, revisit]
---
# How this directory is displayed

The frontmatter above is a **view spec**: it draws this folder as cards grouped
by where each idea stands, with the ones waiting for an answer first.

The whole file is the spec, which is why it lives here rather than in
`GUIDE.md` - the store replaces a file's frontmatter wholesale on every write,
so a spec sharing a file with prose would be deleted by the first turn that
rewrote the prose without repeating it.

Ask the agent to change it in plain language: "group the ideas by what they are
about instead", or "show the dropped ones last".
