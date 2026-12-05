# alchi 🦥

**alchi** (अल्छी, Nepali for "lazy") writes your daily standup and weekly timesheet for you.

It reads what you actually did, meaning git commits and recently edited files across all your project folders. A small open-weight model running on your own laptop ([Gemma 3 1B](https://ollama.com/library/gemma3) via [Ollama](https://ollama.com)) summarizes each project, and you get notes you can paste straight into Slack, Teams or Discord.

```
$ alchi -r ~/Development/Personal
**Standup, Mon 26 Oct** (since Fri 23 Oct)

**Done**
- **N-portfolio**: SEO and performance pass completed; Prerender the page at build time
- **backend-shorts**: Post twice a day to Instagram Reels via Cloudflare R2
- **ccsithub**: Worked on Explore, Shop, Visit the store

**Next**
- **alchi**: Test the time saved counter

**Blockers**
- None

alchi has saved you about 0h 10m over 1 run. Go lie down.
```

- **Private.** Your commit history, file names and code never leave your machine. The only network call goes to `localhost:11434`.
- **Light.** Gemma 3 1B takes about 870 MB of memory. A full week across 5 projects takes about 5 seconds on an M-series Mac, and the model unloads itself a minute later.
- **No dependencies.** One Python file, standard library only.
- **Honest.** A grounding check drops any bullet whose key words aren't in your actual activity, so it can't make up work you didn't do.

## Install

```sh
brew install ollama          # or see https://ollama.com/download
ollama pull gemma3:1b
git clone <this repo> && cd alchi
chmod +x alchi.py && ln -s "$PWD/alchi.py" /usr/local/bin/alchi
```

## Use

```sh
alchi                         # standup for the current folder of projects
alchi -r ~/work -r ~/side     # look in several places
alchi week                    # timesheet for the last 7 days, with estimated hours
alchi -b "Waiting on API keys" --copy   # add a blocker, copy to clipboard
alchi --show-data             # print exactly what the model will see, then stop
alchi --no-model              # skip the model and use raw commit messages
alchi saved                   # how much time alchi has saved you so far
```

To skip `-r`, set `ALCHI_ROOTS=~/work:~/side`. To use a bigger model, set `ALCHI_MODEL=llama3.2:3b`.

A standup on Monday (or Sunday) covers everything since Friday, so the weekend doesn't get lost.

## How it works

1. **Collect.** For each project folder: your own commits in the window (matched on `git config user.email`), uncommitted changes, and files saved in the window. Folders that aren't git repos still count. For those, alchi pulls page titles, headings and function or class names out of the edited files, so the model gets facts instead of just file names.
2. **Summarize.** Each project goes to the model separately, so the prompt stays small (2,048-token context). The prompt includes one worked example, and Ollama's structured output keeps the reply as `{"done": [...], "next": "..."}` JSON.
3. **Check.** A 1B model will happily invent features. Each bullet is compared against the activity log, and if most of its key words aren't there, the bullet is dropped.
4. **Estimate hours.** Commits and file saves less than 45 minutes apart are counted as one work session. Each session gets 15 minutes added for the reading and thinking before the first save.

If Ollama isn't running, alchi still works and falls back to your commit messages.

## The lazy maths

Writing a standup by hand takes about 10 minutes of scrolling through `git log` and trying to remember what you did on Friday. Over 240 working days that's **about 40 hours a year**. alchi takes about 2 seconds.

## License

MIT

---

Built by [Sandesh Gadal](https://www.sandeshgadal.com.np), backend and IoT developer in Chitwan, Nepal.
