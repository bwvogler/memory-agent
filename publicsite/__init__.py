"""The public sites app: a separate program from the wiki (docs/decisions/0032).

It serves pages a household published to people outside it. It has no agent,
no volume and no household credential beyond one database role per household
that may execute a few functions. It imports nothing from `app/`.
"""
