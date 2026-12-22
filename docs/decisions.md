# Decisions

Short records of choices the code does not explain by itself.

| Choice | Reason |
|---|---|
| `DERIVATIVE_GUARD_THRESHOLD` is 0.80 | The writer model sometimes returns well-known published items word for word or with one word changed. A normalised text similarity of 0.80 or more counts as such a copy. |
| The copy check runs again as the last step of a run | The editor and the expert panel can bring a published wording back after the first check. |
| `OPENAI_TEMPERATURE` may be empty | Some models accept only their own default temperature. An empty value sends none. |
| A run has a total item limit (`MAX_ITEMS_PER_RUN` in `backend/agents/facet_utils.py`) | The facet count comes from the model, so items per facet alone does not bound the cost. The limit goes before the minimum per facet, with a warning in the audit. |
| A failed validation is accepted after 150 seconds | One more round of rewriting would use up a 300 second Vercel run. Budgets above 1800 seconds scale this up. |
| The frontend proxy never forwards `/v1/setup` | `next dev` listens on every network interface and the backend trusts local callers, so a forwarded request could rewrite `.env` from another machine. |
| The frontend proxy answers only on `localhost`, an IP address, Vercel or a name in `CORS_ORIGINS`, and on any name to a page whose address is listed there | On any other name, a hostile page can point its own domain at this computer and look like the MAPIG page. A reverse proxy may change the host name, but a page cannot change the origin that the browser sends. |
| Under the rule "Positively keyed only" the writer's reverse-keyed labels are reset and counted in an audit warning | The two generation endpoints add this rule to every run. The evaluation endpoint `/v1/run-evaluation` does not add it. Free text does not show reliably whether a user wants reverse keying, and a reverse-worded item labelled as positive spoils the score without any sign of it. |
