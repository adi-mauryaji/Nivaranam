# The desk

The one screen a person uses. Everything else in this project runs without
anyone watching; this is where a human is asked a question that money depends
on, and the whole design is about making that question answerable.

Built with React, TypeScript and Vite, compiled into `nivaranam/web/static/`
and served by the same FastAPI process as the API. One port, one thing to run.

![One case, waiting for a person](desk/case.png)

## What the screen is for

The policy has already decided it cannot decide. The reviewer is not choosing
an amount and not picking an outcome — they are answering one question: *do I
waive the named soft rule on this case?* So the page is laid out as that
question with its evidence beside it, not as a dashboard.

Three kinds of statement collide in every case, and a tired reviewer has to
tell them apart before they can judge any of them:

| | what it is | where it came from |
|---|---|---|
| the record | order status, payments, courier scans | the shop's database |
| the claim | the customer's own message | a stranger, typed into a form |
| the summary | what the model made of the claim | a language model, unchecked |

**The typeface is the boundary.** Anything a database vouches for is set in the
system sans; anything a person or a model wrote is set in a serif. A reviewer
can see which kind of statement they are reading before they have read it.

**The order is the mitigation, not a preference.** Blueprint section 11.2 names
the reviewer as the system's remaining injection target: the model's summary
can be steered by the ticket into arguing for a refund. So the records come
first and in full, the customer's words after them, and the model's summary
last, under a label that says nobody checked it. `tests/test_desk.py` fixes
that order. The summary is *not* hidden behind a click either — a claim nobody
expands is worse than one read with suspicion.

## Three colours, one meaning each

| | used for | and nowhere else |
|---|---|---|
| brick `#8c2f23` | money refused: the case's left edge, the rule codes | — |
| ochre `#7a5b2e` | asserted but unchecked: the claimed line, the summary | — |
| green `#1f5d4c` | the one control that lets money move | — |

A colour never means two things, so the page is learned on the first case. The
recurring structural device is a coloured left edge, and it is never
decoration: if an edge has a colour, it is saying something.

**The amount is the loudest element on the screen**, and the Approve button
carries it — `Approve ₹899.00`, not `Approve`. A bare verb beside a figure
printed somewhere else is how the wrong case gets approved. It is also the only
filled control on the page.

## Reading the machine's words out loud

The policy writes its findings for the audit and the test suite, so two of them
carry raw paise:

```
89900 paise is above the 50000 allowed for a claim the records cannot prove
```

The desk rewrites exactly those two shapes and nothing else:

```
₹899.00 is above the ₹500.00 allowed for a claim the records cannot prove
```

Everything else a finding says — `17 days after delivery, past the 7-day
window` — is already plain English and is shown exactly as the rules' author
wrote it. A cleverer rewriter would be the desk editing the policy's own words.

The reason code is printed verbatim, underscores and all. `unclassified_ticket`
is a grep handle: `/explain`, the MCP door and the audit all say that same
string, and a reviewer who searches for what is on their screen has to find the
same ticket.

## Constraints it was built under

**No web fonts, no CDN, no images.** Phase 0's claim is that a seller runs this
on their own laptop; a page that needs the network to look right does not
honour that. Every face is a system face and every rule is a border. The one
graphic is the favicon, which is six rectangles of inline SVG.

**No amount field anywhere.** The same property `POST /tickets` has, checked
where a person types. A test greps the desk's source for one, and the API
refuses a body carrying an amount rather than ignoring it — ignoring it was
already safe, but silence leaves a caller believing they named a figure.

**No private door onto the queue.** The desk reads `GET /approvals` and sends
`POST /approvals/{id}`. That is the whole of it, so anything the desk can do,
`curl` can do, and a test of those two routes is a test of the desk's powers.
The server-rendered page used to have form routes of its own; a second way to
record an answer is always the one that forgets something.

**Escaping.** The blueprint accepted a template library on the condition that
the approval page escapes HTML, because this is where the customer's own words
and the shop's own line descriptions finally reach a person. jinja2 is gone;
React escapes every string by construction, and the condition is now "the desk
never asks for `dangerouslySetInnerHTML`", which a test greps for.

## Dark, and narrow

Both are tokens, not a second stylesheet: nine custom properties change and
nothing else does.

![The same queue in dark mode](desk/dark.png)

![The same case on a phone](desk/narrow.png)

## Importing orders

The other half of the desk. Paste one CSV table; the header says which of the
five layouts it is, and a header matching none of them is refused rather than
guessed at. A refused paste comes back with its reason — a seller told only
"400" will not work out which header to fix.

![The import page](desk/import.png)

## What it costs

22 top-level npm packages, 86 MB on disk, `npm audit` clean with and without
dev dependencies, everything MIT or Apache-2.0, nothing paid. The build is 232
kB of JavaScript, 73 kB gzipped, nearly all of it React itself.

Next.js was the obvious alternative and was refused: it wants a Node process
beside the Python one, which would make the "one process, one Postgres, a
laptop" claim false.

The move **removed** a Python dependency. jinja2 is no longer in
`pyproject.toml`, and `nivaranam/web/templates/` no longer exists.

## How it is tested

Three ways, and the limits of each are worth stating.

- **The API, in pytest.** Everything on the screen arrives through
  `GET /approvals`, so the tests that matter are route tests: that it carries
  the records and not just a reason code, that money is whole paise with no
  `_rupees` field invented, that an amount in an answer is refused, that a body
  with no verdict is a 422 rather than a refusal, that answering twice is a 409.
- **The arithmetic, in `node --test`.** Paise to rupees is the one piece of
  arithmetic in the client, and Node 24 runs TypeScript and ships a test
  runner, so it is tested without adding a framework to test it with.
- **The source, by grep.** The section order and the absence of
  `dangerouslySetInnerHTML` are properties of the source that nothing in Python
  can see. These checks do not prove what a browser draws — they fix what the
  file says. The screenshots above are the other half, and they were taken by
  driving a real Chrome against a real queue.
