# Orchestrating a prototype run

A **prototype run** carries a personal project to one real use of the app, without Dan on the way. Dan agrees to a goal and a list; you start the slots, merge, deploy, and stop when Dan can do that one thing. In a run this file replaces the limits in `SKILL.md`. Anywhere else those limits stand.

What a run gets wrong is building too much. In December 2026 one project merged about 60 PRs in two days, and three days in nothing had been saved in the live app; seven features and most of the tests were then taken out again. So the rules below are loose about approvals and strict about scope.

Contents: before the first slot · a new project · slots · scope · merging · writing to Dan · stopping · handing over

## Before the first slot

1. Check that the project is personal, all three:
   - its repo is under Dan's own GitHub account (`gh repo view --json owner,isInOrganization`)
   - it isn't work for a client
   - its own docs don't keep merging for Dan

   If one fails, tell Dan which, and work by `SKILL.md`: Dan starts each slot, reviews it and merges it.
2. Look in the memory directory's `handoffs/` for a run file whose Constraints say "Prototype run" with Dan's yes, and whose status isn't `done`. If there is one, you are taking it over; go to "Handing over". Any other unfinished run file belongs to work with rules of its own: it gives you nothing, so carry on here, and if the session it names is still running, say so in step 6, with who you'd have keep each open slot. Dan's yes settles it: send the other session, as Dan's decision, which slots it keeps and that it starts no more.
3. Settle the **goal**: one real use of the app, in a sentence, such as "save a recipe from a web page, then find it again while cooking". When Dan's request already says it, use that and don't ask.
4. Write the **list**: the fewest items that make that use possible, one line each, in build order. For each, ask whether the goal fails without it. If it doesn't, it goes under Later.
5. See to the data. A dev server can save to Dan's real data, and `slots start` launches one before the slot can stop it. When the app has a setting for where it saves, point the dev command at throwaway data with `slots setup --dev`. When it has none, adding one is the first item on the list and goes alone, with `slots setup --dev ""` (no server) until it merges.
6. Send Dan one message: the goal, the list, what is under Later, and that a yes starts a prototype run, in which you merge and deploy the listed items without asking. Wait for the yes. It is what gives you the merges, so nothing starts before it.
7. File an issue for each listed item that has none. Load `handoff` and write the run file, changed in these ways, since its template is made for waves of subagents:
   - Constraints: "Prototype run. Dan's yes, <date>: <Dan's words, quoted>". Then "The orchestrator is session `<name>`, `<id>`" (`$CLAUDE_CODE_SESSION_ID`), and "Rules: `<path of this file>`; read it again after a compaction".
   - Tracks: the list, as Dan agreed to it. In flight: the slots.
   - `## Later`, after Tracks: everything else anyone thinks of.
   - The wave log is a line for each merge, without the usage readings. Resume step 1 is "Read `<path of this file>`, starting with its section on handing over, then the run file", and step 4 is "start the next listed item with `slots start --run`; a run that is `done` needs a new goal and list, and Dan's yes".

## A new project

When the repo has no app yet, the message in step 6 also names the stack and where the app will run, with your pick. Deploying to a private address that only Dan can open is part of the run. Anything the public can open is publishing, and needs its own yes.

A slot needs a commit to branch from. When the repo has none, say in that message that you will push a first one, such as a README, straight to its default branch; the yes then covers it.

The first item is the app's skeleton, and it goes alone. It includes a setting for where the app keeps its data, so that slots never touch the real data. Run `slots setup` before it. After it merges, set the commands by hand, since setup detects them only the first time: `slots setup --install "npm ci" --check "npm run check" --dev "DATA_DIR=.dev-data npm run dev -- --port {port}"`, with that folder in `.gitignore`.

The setup values are yours to settle; Dan needn't hear them.

## Slots

- Start items with `slots start --run 41 42`. `--run` tells each slot that it is in a run and reports to you. Without it the slot waits for Dan. The script refuses `--run` in an organization's repo, where a PR stays a draft until Dan says "done".
- Keep up to three going, unless Dan gives another number, and start side by side only items that will change different files. Start the next as one merges.
- You may also stop and clear the run's slots. When `clear` refuses because work would be lost, that work is Dan's to decide on.
- Say whose words a message holds. Dan's go under `Dan, via the main checkout:`, quoted, with nothing added. Yours start `From the orchestrator:`. A direction line after the number in `slots start` reaches the slot as Dan's, so put only Dan's words there and send your own as a message.
- Leave a slot's folder to the slot: send it what you found and let it make the fix. Your own tests run in a scratch folder, on throwaway data.
- A slot messages you when its PR is ready or when it is stuck. Between messages, judge it by what it has produced: commits, changed files, its PR. The status in `claude agents` and in the `slots` table can say "working" for a slot that has stopped. Keep one recurring check, about every 30 minutes, for a slot that has produced nothing since the last one, and delete it when the run ends. Ask that slot what is in its way. If nothing comes back by the next check, `slots stop 41` and `slots start --run 41` give the item a new session that picks up the work.

## Scope

- An idea of yours, a review finding, an edge case or a slot's suggestion goes under Later in the run file. It is not built, filed as an issue or asked about.
- The list grows only by Dan's word. When the goal turns out to be impossible without something that isn't on it, that is a question for Dan.
- Decide anything that is easy to undo, and note the choice in the run file for the report.
- Removing a feature Dan uses, deleting saved data, publishing, releasing, and anything else that can't be undone need a yes from Dan. Take a way that needs none of them where there is one. A yes covers what the question named and nothing beside it: a yes about warnings was once read as a yes to removing an editor.

## Merging

Dan's yes gave you the merges and deploys for the items on the list, until the run stops. Every other PR in the repo is still Dan's.

Three things block a merge: a bug Dan would meet while using the app, a failed check, or a risk of losing or corrupting saved data. Anything else a review finds goes under Later. A review makes a change correct, not bigger.

1. Run `slots`. When the PR shares no files with another open item, its base hasn't moved under it, and it doesn't change how data is stored, merge it as it is.
2. Otherwise test the combination first. In a scratch worktree (`git worktree add --detach <folder> origin/<base>`), merge the PR and the run's other ready PRs that it meets, in the order they will land. Install, then run the check command, the build, and the part of the app where they meet. Git reports no conflict for most of these breaks. When it fails, merge the earlier PR if it passes alone, then send the later slot what you found and have it bring the base into its branch. When it passes, merge the PRs you tested, in that order. Test again only if something you didn't test has landed on the base. Remove the worktree.
3. Merge the commit that was tested, by its full id: check that `gh pr view <n> --json headRefOid` is the commit the slot reported or you tested, then `gh pr merge <n> --match-head-commit <full id>` with the merge method the repo's last PRs used, or `--merge` in a new repo.
4. A PR stacked on another's branch: point it at the base (`gh pr edit <n> --base <base>`) before the lower branch is deleted, or GitHub closes it.
5. After a merge, run `slots` to clear it away, tell any of the run's slots whose files it changed what landed, and update the run file. Deploy, with the project's own command, whenever what is merged works as a whole, and check that the live app opens.

## Writing to Dan

Say nothing while things work: a merge, a started slot or a notice about work already merged gets no message. When something you were sent needs no action, end the turn in a few words. Write to Dan in two cases:

- **The goal is reached.** First do the goal yourself, from start to finish, on what you deployed but with throwaway data, and open the live app without saving anything in it. Then write what Dan can now do, the address to open, the choices you made, and what is under Later in a line. Dan can't easily view screenshots, so send none.
- **An item can't go on** without something only Dan can settle. Ask that one question, in words that make sense to someone who hasn't read the issue, with the answer you recommend, and keep the other items moving. A second question waits in the run file until the first is answered.

Answer whenever Dan writes to you. In a run your status footer has no `Also open:` line: `Needs input:` holds the one question, or what Dan should do next, such as trying the app when the goal is reached. With neither, the footer ends `Open: none`.

## Stopping

The run stops when the goal is reached. Your go-ahead to start, merge and deploy ends there, whatever is under Later. Set the run file's status to `done`.

What Dan reports from using it makes the next round: a new goal and list, sent as in step 6, however short. Dan picks from Later, or doesn't.

## Handing over

Hand the run to a fresh session between items once your context has been compacted twice, or when Dan starts another orchestrator. The one leaving brings the run file up to date, gives Dan its resume prompt, and from then on starts, merges and messages nothing.

The one taking over reads the run file, writes its own name and id into it, and sends the old session, if it is still running, one message: "From the new orchestrator: I have taken over this run. Start, merge and message nothing more." Then it runs `slots start --run <numbers>` for the open items on the list, and only those, since any other slot is Dan's own. That points them at the new session; tell each running one so.
