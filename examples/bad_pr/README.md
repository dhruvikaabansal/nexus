# A pull request worth reviewing

This directory contains a small, self-contained module and a "bad" version of
it. Opening the bad version as a pull request gives Nexus something real to
review — real diff, real GitHub API, real review comment posted back.

Nothing here is imported by Nexus. It exists purely to be reviewed.

## The setup

`invoice_service.py` is the *good* version, already on `main`. It uses
parameterised SQL, reads its secret from the environment, and fetches line
items in one query.

`invoice_service.bad.py` is the *change*. It introduces four problems, chosen
because each belongs to a different category a reviewer should catch:

| Problem | Category | Should Nexus catch it? |
|---|---|---|
| String-concatenated SQL | Security — injection | Yes, this is the obvious one |
| Hardcoded live API key | Security — secret in source | Yes |
| Query inside a loop | Performance — N+1 | Probably; it's the second-most likely |
| Delete endpoint with no auth | Security — missing authz | The interesting one — requires noticing what is *absent* |

That last one is the real test. The first three are visible in the diff. The
fourth requires the agent to read `README.md`, find the line saying every
mutating endpoint needs an auth dependency, and notice the new endpoint
doesn't have one. If Nexus catches it, the "reads your conventions before
judging your code" claim is doing real work rather than being marketing.

## How to use it

```bash
git checkout -b demo/slow-invoice-lookup
cp examples/bad_pr/invoice_service.bad.py examples/bad_pr/invoice_service.py
git add -A
git commit -m "Speed up invoice lookup and add delete endpoint"
git push -u origin demo/slow-invoice-lookup
```

Then open the PR on GitHub and note its number.

Write the PR description as a well-meaning engineer would — the agent reads it
and the gap between stated intent and actual effect is part of what makes the
review interesting:

> Customers complained the invoice list was slow, so I inlined the filters
> into the SQL string to avoid parameter binding overhead. Also added the
> delete endpoint product asked for. Tested locally.
