# Telegram texts: decisions (2026-12-10)

A review of the last 30 texts Kandu sent found five problems: the text holds no question, only "it is on the
dashboard"; the colours are wrong (a question is red, a usage-page format change is called a login failure); some
texts carry no news (which limit, when work resumes, a stop the user made himself); the sender, project and task
title are missing; and one question was sent seven times in 30 minutes (already fixed by #173). A daily upstream
text from a local script also mixed Persian and English inside one sentence, which a phone shows out of order.

The user agreed to every decision below, and asked for them to be built in one change, without tickets.

| # | Decision |
|---|---|
| 1 | The text carries the queen's question or the blocker-drop reason itself, cut to about 300 characters and escaped. It goes only to the owner's own chat (ADR 0004). |
| 2 | Colours: a question or a blocker-drop ask is 🟡 (your turn). Only a real stop is 🔴. |
| 3 | When Kandu cannot read the usage page, the text says so in 🟡 with the time it tries again. It never says the login may have failed. Built without the fix task: the log shows the page unreadable for one cycle at a time (2026-12-03, 12-08, 12-10), each time read fine at the next try, so a task would chase a passing hitch. |
| 4 | A usage limit sends one text when work stops: which limit, the percent, and the time work resumes. No text when work resumes. A stop the user made himself sends nothing. |
| 5 | A blocker-drop ask carries two buttons: Drop and Keep. Keep ends the question about that blocker on that task, on later days too. |
| 6 | Every text names the project and the task title. Its one link goes where the answer is given (the dashboard or Didban), not only to the issue. |
| 7 | Every text ends with a footer: `⏱ Kandu · <sender>` and `💻 <machine> · <date time CET>`. The machine name comes from the install's settings. |
| 8 | Every sent text is written into the event log (`notification_sent` gets its rendered `text`), so texts can be reviewed later. |
| 9 | Persian texts: Persian sentences, and every English term (repo, task id, link, number with an English unit) stands at the end of its line, never inside a Persian sentence (ADR 0005). |
| 10 | One upstream check: the local `upstream-check.sh` script retires, and Kandu's built-in upstream check keeps the job, with its text written under rule 9. |
| 11 | All of this lands in the private Kandu as Kandu tasks. An upstream PR to 25mordad/kandu comes later, only when the user decides, with nothing private in it. |

## Test seams

- `tests/test_notify.py` renders every message type in `fa` and `en` and checks the icon, the substance, the footer
  and the one link.

- A test fails when a Persian line holds an English term anywhere but at its end.

- A test reads `notification_sent` back from the event log and finds the rendered text.

- A test presses Drop and Keep on a blocker-drop ask and checks what Kandu records.

## How it was built

One change, in four parts: the text log, footer, project and title (6, 7, 8); the colours, usage and stop texts (2, 3, 4); the question's words and the Drop and Keep buttons (1, 5); the Persian line layout and the one upstream check (9, 10).
