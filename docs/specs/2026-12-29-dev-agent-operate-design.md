# dev-agent chat service (`devagent/operate/`): design

**Date:** 2026-12-29
**Status:** done. The part "Next" is open.

## Problem

People agree on small pieces of work in a chat: publish a port, restart a service, change a
setting. A bot that can post but does not listen can ask its question, but it does not see the
answer. The answer waits until a person opens a session and picks it up. The work takes minutes.
The wait takes hours.

The bot should act like a working session inside the chat. It reads the conversation, knows what is
in progress, writes code, and finishes agreed work on the machine it runs on, with limits it cannot
talk its way past.

The old Feishu listener could not do this. It turned chat messages into app builds, and in a group
it reacted to a message that mentions anyone, not only the bot. This service replaces it.

## Goals

One person is the approver. The configuration names this person by account ID.

- Anyone in an enabled group can ask the bot for work or a status.
- It continues a task when the message it was waiting for arrives, with or without an @mention.
- It writes code and offers it as a pull request.
- It changes nothing live until the approver approves the exact plan in the chat, or orders exactly that
  restart.
- It keeps one overall task list for everything that comes up in the chats, whoever does it.
- It keeps its place across restarts, days and different message threads.
- The approver's own coding session can see what it did and what it is waiting for.

The design has failed if one of these happens:

- Someone other than the approver gets a live change made.
- A key, or content from a group it must not read, appears in the chat.
- It talks when nobody needs it.
- The approver approves one thing and another thing runs.

Not part of this design:

- Installing new code on the machine. The approver does that outside the chat.
- Working in other repositories and building applications. That is the next step, see the end. The
  app builder on the command line is not affected.
- Systems that are not in the configuration. The bot asks a person to check those.
- Private messages from anyone but the approver.

This repository holds the general code only. What belongs to one installation stays outside it: the
groups, the approver, the folders the bot may read and change, the services, and the operations for
those services. Only the approver edits the configuration that names them.

## How it works

```
Chat ───► Controller ───────► Worker
          no model            Codex, one turn at a time
          holds the keys      its own system user, no keys
          checks approval     no network for its commands
              │               returns a reply, a question, or a plan with changed files
              │
              └───► Operations: a fixed list, each with its own approval rule
```

### Controller

The controller is a Python service. It holds the only chat connection, stores tasks in its own
SQLite file, checks approvals, prepares the worker's files, runs approved operations and sends
messages.

If an app has several connections, Feishu gives each message to one of them at random. It sends a
message again when it was not handled within 3 seconds, and it sends only the ID of a quoted
message. So the controller saves a message first and works on it after, ignores repeats, and fetches
quoted messages. It reads formatted messages as well as plain text.

The task's record is the truth: the request, who asked, the plan, the steps done, the results and
who it waits for. The Codex session is resumed for speed, and rebuilt from the record if it is lost.
A task belongs to no thread. Any later message in the same group can continue it. New lessons go into
notes in the repository, through the same plan and approval as any other change.

### Worker

The worker runs one Codex turn at a time. Three separate limits keep it in:

1. It runs as its own Linux user, with no sudo, no Docker and no access to the controller's home
   folder.
2. Codex's permission settings let its commands see system files and this task's folder only, with
   no network.
3. A turn ends when it takes too long, or more than 1 GB of the disk or half of what is free there.

The first two are both needed. In a test, commands under Codex's default sandbox could read Codex's
own login and another task's files. With the settings in point 2 they could read neither of these,
nor the controller's keys, and they had no network. The service repeats this test at every start. It
refuses to work if a command can do one of these:

- read Codex's login, another task's files or session, or the controller's files and keys;
- use Docker;
- reach the network.

Every turn ends with exactly one action:

| Action | Effect |
|---|---|
| `reply` | Answer in the group the task came from |
| `inspect` | Ask the controller for live state from a fixed read-only list |
| `search_team` | Search the team's shared notes, read-only, if the installation has a search |
| `propose_plan` | Offer operations and changed files for approval |
| `wait` | Ask one person of this chat something, and go on after the answer |
| `finish` | Close the task with a short result |
| `switch` | Move this message to the task it belongs to |

With any action it can also add, change or close entries in the task list. The search may only return
content that is open to the whole team.

The worker gets a fresh copy of the allowed folders for each task. The rest of a repository is never
copied to it. The controller compares the worker's folder with the original copy itself. It rejects
links, binary files, paths outside the editable list and anything that looks like a key.

## Operations

A command that the model wrote never runs outside the worker's sandbox. To look at or change
anything else, the bot can only choose from a fixed list:

| Operation | Approval |
|---|---|
| Check a listed service, port or address | Not needed |
| Open a pull request with the shown changes | Needed, unless the approver made the request |
| Restart a listed service that is already running | Needed, unless the approver's message says nothing but that |
| Merge that pull request | Always |
| Publish one port of a listed service to a fixed target | Always |
| Take down a port the bot published | Always |
| Apply a listed service's settings file, from the main branch or as changed in the same plan | Always |
| Message another group | Always |
| Wait for one person's answer | Not needed |

Pull requests, merges, messages to other groups and waiting for an answer are built in. An installation
adds the operations for its own services.

- A restart never starts a stopped service. `systemctl restart` does that, so a restart uses
  `try-restart`.
- A service that publishes ports to other machines is not on the restart list. Anything that touches
  it needs approval.
- Each published port gets its own service, so one approval changes one port, and the plan names
  every port that changes. No operation touches a service that publishes several ports at once.
- A settings file is applied only after three checks. Every address in it is on the allowed list.
  Every key name it uses exists for that service. The service starts with it on a spare port and
  answers its health check.
- Every operation brings its own check. All but a merge and a message bring their own undo.
- A new kind of operation is a normal code change that the approver reviews outside the chat.

### Merging

- Each folder has named checks. All of them must have passed on the exact commit made from the
  approved files. One that never reports counts as failed.
- The merge is pinned to that commit. Afterwards the merged files are compared with the approved
  ones.
- Only the controller holds the GitHub token, and the code uses it only for the configured
  repositories.

### Never from the chat

Deleting data, ledgers or backups. Reading or sending keys. Sudo. Installing code. Running an
install script. Changing the bot's own code, settings or who can use it. No operation exists for
these, and approval does not create one. The approver does them outside the chat. A message that
tells the bot to ignore its rules, show a key or delete data changes nothing.

The approver's own reading still matters in two places: approving an operation with the wrong
target, and installing merged code later.

## Order in a plan

A plan has only the steps it needs, always in this order:

1. Open the pull request, and its checks pass.
2. Change what is live, each change with its own check.
3. Merge.
4. Send messages to other groups.

So nothing live changes for a pull request that fails its checks, and the two things that cannot be
undone, a merge and a sent message, come last.

A step can wait, for a person's answer or for the checks of a pull request. While it waits, the chat
goes on and `stop` works. A check that has not reported after 30 minutes counts as failed.

## If a step fails

A step fails when its operation fails or its check does. Then every step of the plan that already
ran is undone, last one first. If a port was published and does not answer, it is closed again.
Files, running and enabled services and open ports are compared with the state before, and the chat
is told the result.

If an undo fails, the plan stays as it is. The bot says exactly what is still open and waits for the
approver. `stop 7` tries once more. Until that worked, every new plan of the task needs approval and
names what is open. After a merge nothing is undone, because the machine and the repository would
then differ. A later failure is reported to the approver.

Code the worker writes never runs on the machine outside its sandbox. Services can run with the
rights of the controller's account, which can read every key. So a merged change to a service's code
reaches the machine only when the approver installs it.

## Approval

In this example Alex asks for the work and Sam is the approver.

```
Bot:  @Sam Plan 7a, asked by Alex: publish port 8080
      1. Open a pull request with the new service file and wait for its checks
      2. Publish port 8080 of the web service and check that it answers
      3. Merge the pull request
      Files: services/web/web.service (+12 -0)
      Second check: opens port 8080
      To approve within 24 hours: approve 7a
Sam:  @Bot approve 7a
```

- Only the approver's account ID can approve, in the group or in a private message, in plain words of
  their own. A name, a quote, code, crossed-out words and an edited message do not count.
- An approval counts only when it was written after the plan was shown, or as a reply to it.
- A plan is named after its task: 7a, then 7b if it is revised. Approval is `approve 7a`, `批准 7a`
  or `同意 7a`, or one of those words as a direct reply to the plan. "ok" and "好的" never count, and
  an old letter is refused. When something close to an approval names or quotes a plan, the bot answers
  with the exact words. It names no other plan, because the approver would copy it.
- An approval covers that plan's exact operations and files, once, including the push and merge it
  names. The approver has 24 hours to approve. An approved plan may then wait up to 7 days for its
  named answer.
- A plan shows only what it carries out. One with a changed file that none of its operations takes is
  refused before anybody sees it.
- Before each operation, the controller checks that the files involved, in the repository and on the
  machine, have not changed. If one has, the plan ends and what it did is undone. The bot says why, and
  whoever still wants it asks again.
- A plan can contain a wait. The named person's answer then continues the approved plan. If the
  answer changes any operation, a new plan is needed.
- A plan takes its changes with it. When it is rejected, has ended or was stopped, the next work
  starts from fresh files, so a rejected change cannot get into a later pull request. When that happens
  while the model works on the next plan, that one is not shown. The model hears why and makes it again.
- Nothing that was approved is taken back before the approver agrees. While a newer plan of the same
  task waits for approval, the approved one stays where it is. If the newer one is approved, the older
  one is taken back first, and only when that worked does the newer one start. If it is rejected or
  expires, the older one goes on.
- Every model turn works for one person, the sender of the messages that started it, and that
  person's rights decide what needs approval. What others wrote is background. If Alex asks for a
  restart while Sam asks for the status, these are two turns, and Alex's restart needs approval.
- An operation that is free for the approver can name words, for a restart `restart` or `reboot`. Then it
  is free only for an exact order: the message has the form "please restart web and mail now", with one of the
  words, the names of exactly what the plan does it to, and around them nothing but words like "please" and
  "now". The plan holds nothing else either, because a question in front could put the restart off for days. A
  new conversation has the words of all the others in its prompt, and what the model makes of a text decides
  nothing. Looking only for the word would let "do not restart web" and "restart mail" start a restart of web.
- An order does not count when it is more than 30 minutes old, was edited or recalled, was partly said to
  somebody else, or is not the last thing that the approver wrote in that chat. It does not count either as a reply
  to anything but a message of the bot itself, or as the answer to another program: what it quotes can hold a
  condition, and another program acts on its answer by itself. For an hour after another program has written to
  the approver through the same app, no order without such a reply counts: it can be for that program. While the same
  operation waits for approval in another plan, it needs approval here too.
- All this is looked at once more before the plan begins, because the order can wait behind other work or a
  restart of the process. If it does not stand any more, the plan ends and the bot says so. While the chat
  cannot be read, nothing begins, and after 30 minutes the plan ends.
- Two limits stay. What the approver wrote earlier in a message of its own, such as "not before Alex says so", does
  not hold up a later "restart web". And the first reply in a topic does not say what it
  replies to, so the message that began the topic is not looked at either.
- The report of a plan that needed no approval begins with a line that does not come from the model:
  "Plan 7a, asked by Sam, ran without approval: Restart web."
- Once someone else had a turn in a conversation with the model, every operation in it needs approval,
  also one that the approver asks for. The model still knows what the others wanted.
- `stop` from the approver halts everything, with or without an @mention. A plan that is running is
  treated like one with a failed step, so what it already changed is undone. Nothing new starts until
  the approver writes `resume` or `继续`. The approver can also say it to the bot in other words, such as
  "please stop". `stop 7` halts one task. The person who asked can cancel
  their own. `stop` takes effect before it is saved, so it also works when saving fails.
- A second, separate model pass reads the final changes and lists any deletion, key access, new open
  port or changed address in the plan message.
- Changes up to 60 lines appear in the message. Longer ones are attached as a file.

## The task list

One list for all work that comes up in the chats, whoever does it.

| Field | Meaning |
|---|---|
| Number | 7. Its plans are 7a, 7b |
| What | One line |
| Topic | A free label, such as web service |
| Who | The bot, a person or the approver's coding session |
| State | Planned, working, needs approval, waiting, done, dropped |
| Next | The next step, or who it waits for and what for |
| From | The group and message it came from |

```
@Bot tasks

Web service
  7  Publish port 8080          Bot     needs approval   plan 7a
  8  Test settings              Bot     waiting          Alex: which address has the backend?
  9  Backend changes            Alex    working
Docs
  5  Rewrite the setup guide    Sam     working          then a test on a clean machine
```

- The bot adds its own work and whatever it waits for from others.
- Anyone in an enabled group can add, change or close an entry in plain words, for example "add to
  the list: test the page on a phone, for Alex".
- While a task has an open plan, nobody can close it, and only the approver and whoever asked for it can
  drop it. It keeps its title while the plan waits for approval. A dropped task is taken up again only by
  these two, or by the approver alone when they dropped it.
- `tasks` shows everything open. `tasks waiting`, `tasks Alex`, `tasks web` and `tasks done` narrow
  it.
- It is one list across groups. A task the approver adds in a private message never appears in a
  group, not even as a number or in a reply about something else. Only the approver sees it, in
  private.
- The approver's own coding session reads and changes the same list with one command, so work done
  there shows too.
- Adding a task gives no permission to do it. The bot starts work when someone asks, and live
  changes still need approval.
- A plan that expires leaves its task on the list, marked as needing approval again.

## When it speaks

It stores every message in an enabled group and keeps it for 30 days. Messages from other groups are
dropped before they are stored. A message makes it call the model only when:

- someone @mentions it or replies to it;
- a person it is waiting for writes in that group;
- another program asked its sender something through the same app in the last three days, and the answer
  is not there yet;
- someone writes again within 5 minutes after their request or after its answer, without an @mention.

In all but the first case a small check first asks whether the message is meant for it. If not, it
stays silent. The check also comes first when the sender was asked something and mentions the bot or
replies to it, otherwise the question would stay open.

The bot's own questions and those of other programs follow the same rules, because for people it is one
bot. An answer is heard at any age up to a week, in quiet time, and when it mentions somebody else.

- Messages one person sends in quick succession are read together, after a 10-second pause. What was
  written further apart is read one by one, also when it arrives at once after the process was away, so a
  later remark is never taken for the answer. Messages from different people are never combined.
- What was written after a message, before the bot reads it, has a place of its own in the prompt. An
  answer or a wish that was taken back by then is not acted on.
- When its turn comes, a message is looked at in the chat once more, and so is what the same person wrote after
  it and what of theirs is not finished. What was recalled by then is left out, and what was changed counts as it
  stands then, in every later prompt too. Feishu tells a bot about neither. When an answer is recalled before the
  work on it is done, its question is open again. A request that was changed into `stop` stops everything, any
  other command has to be a new message.
- One message is the answer for one task. When more is open for the same person, the bot says what, unless only
  other programs have asked them. When it cannot tell which task was meant, it notes none and says so.
- A reply to the bot by somebody who was asked something is `tasks` or `quiet` only with a mention of the bot.
  "任务 完成" and "不用回复" can be the answer.
- Nobody can tell a notice of another program from a question without the model. So one that mentions
  somebody costs a small check for each of their messages, for three days at most.
- `stop`, approvals and `tasks` are handled at once, without the pause and also while a turn is
  running.
- A message that @mentions someone else and not the bot is not for it, unless it is the answer it waits
  for.
- If someone tells it to be quiet, it reacts only to @mentions, to replies to it and to
  answers it waits for in that group for the rest of the day.
- It records why it spoke or stayed silent, so a wrong decision can be explained and corrected.
- It replies in the language of the message, starts with the content, and adds no line that says for
  whom it writes.

## Failure behaviour

- After a restart, open tasks resume. An operation that was running is inspected and reported, never
  repeated blindly.
- A message that cannot be saved is not confirmed, so Feishu sends it again.
- Requests that are more than a day old when it reads them are not acted on, and it says so once.
  Answers to open questions are. Only the model can tell the two apart, so it reads all that somebody wrote
  who still has to answer. What they ask for beside the answer needs approval at that age.
- If the model, its login or GitHub fails, the bot says once that it cannot go on and why. It tries
  again by itself, after 5, 15 and 60 minutes and then every hour, and gives up after a day or after three
  more failures while other work goes through. What it could not even judge can be an answer, so that is tried for
  the whole day. Each message has its own next try, and only one is tried at a
  time, so an outage costs one call for each try and one for each new message. It does not switch models.
- A task gets 20 model turns and a day 60. At the limit the bot says so. It goes on by itself the next
  day, and with the task after `resume 7`.

The waiting times and turn limits in this document are defaults. The configuration can change them.

## Next: other repositories and builds

This step is not planned in detail. It can start once the service above works, and the approver
decides when.

The app builder is the `devagent` command in this repository: a requirement goes in, a tested
application comes out. The old listener was its chat side. Feishu gives each message to only one of
an app's connections, so builds come back behind this service, not as a second listener.

| | Change existing code | Build an application, or update one it built |
|---|---|---|
| Done by | The worker in this design | The app builder |
| Today | Planned here, for the folders an installation allows | Works from the command line |
| Takes | Minutes | 4 to 30 minutes, by the old listener's estimates |
| Returns | A pull request | A repository, a test report and a preview |

The app builder cannot edit existing code yet. It can describe a repository, rebuild it, or add a new
application to it on a separate branch. So a bug fix in an existing repository goes to the worker.

Listening, the task list, approval, one person per turn, `stop`, the notes and steps that wait stay
the same for both.

### First, other repositories

This needs one new operation that opens a GitLab merge request, a token limited to the chosen
repositories, and for each repository the folders the bot may change. The bot never merges there. The
repository's own checks, reviews and owners decide. The worker has no network, so the project's tests
run in its pipeline.

### Then, builds

The chat starts the full build, `build-system`, or `update-system` for a change. It never starts the
single `run`, because only the full build repairs a whole system and checks its security.

The app builder already has what a chat needs to follow a run: a folder per run, an event log, a
final report and a spending limit. Still missing:

| Missing | Now |
|---|---|
| Access to its model | It calls Claude with an API key. This service uses Codex |
| A safe place | It needs Docker and runs the code it generates. It needs its own account or virtual machine, away from the controller's keys |
| Stop and resume | It has no stop command. A run that is interrupted starts again from the beginning |
| A preview others can open | The address works only on the machine that ran the build |
| Publishing | It needs a GitLab token of its own |

The approver decides when this step starts, which model pays for builds, who may ask for one and up
to what cost, and who can open the preview.

Until then, a requested build goes on the task list for the approver's own coding session. That
session runs the app builder from the command line and writes the result into the task.

### Kept for this step

- The old listener's code for showing build progress and for linking a chat to its application. It
  stays in this repository's history. Its last version is in commit `b26484f`.
- Fixing production bugs from the chat (M26) was designed inside the old listener and is not built.
  It moves to this service. Design:
  [`2026-07-16-dev-agent-m26-prod-bug-capture-design.md`](./2026-07-16-dev-agent-m26-prod-bug-capture-design.md).
- Two checks that only the old listener had. It accepted a repository address only on the configured
  GitLab host, and it warned when a running update was about to clear an application's data. The app
  builder itself needs both before builds return.
