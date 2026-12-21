# Changelog

## 0.3.0 "lossless" (unreleased)

### Added
- `handoff --full` also writes a readable, chronological full transcript next to the output
  (`HANDOFF.md` → `HANDOFF-transcript.md`): every user prompt and assistant message, every tool
  call with its complete input (exact edit text, full `Write` content, `apply_patch` patches),
  and each result labelled OK / FAILED / REJECTED/DENIED / NO RESULT RECORDED /
  NOT CONFIRMED. Codex nested
  commands, web searches and file changes are shown under the call that ran them. HANDOFF.md
  names the transcript (with the generation id) and its Next-Agent Prompt points at it. Each file is written
  atomically with mode 0600, the transcript first (a new summary never points at a missing
  transcript). Both files name the same generation id, so a mismatch (e.g. HANDOFF.md failed to
  write after the transcript was replaced) is visible; concurrent runs writing the same
  directory are serialized with an advisory lock where supported. Hook updates take the same
  lock, waiting only until their deadline; if the lock is busy that long they skip the update.
- Codex tool output in the transcript is decoded losslessly (the limit is applied only when
  rendering); non-envelope JSON results and extra envelope fields are kept. Legacy
  `exec_command_end` / `patch_apply_end` completions are shown.
- `--transcript-max-output N` (with `--full`): characters kept per tool output in the
  transcript, head and tail (default 4000; `0` = unlimited).
- `skills/lossless-handoff/SKILL.md`: an agent skill for orchestrators that switch between
  Claude Code and Codex when one stops (always uses `--redact`).

### Changed
- Tool calls rejected or denied by the user or the permission system are no longer reported as
  failures. They are listed separately under "Failing Tests & Commands" ("Rejected or denied by
  the user / permission system (not failures)"), denied edits show as "rejected/denied; not
  applied" under "Files Changed", and the Next-Agent Prompt says not to retry them without the
  user's approval instead of asking to fix them. Recognizes Claude Code 2.1.3xx's
  non-interactive "Permission for this tool use was denied … requires approval", "This command
  requires approval", "… was blocked. For security …" and explicit-approval refusals, besides
  the older "doesn't want to proceed" wording and Codex declined / "rejected by user" results.
  HANDOFF.md and the transcript share one detection rule (`handoff.rejection`): a structured
  Codex status `declined` / `rejected` / `denied` (commands and file changes), or a Claude Code
  result already marked as an error whose output *starts with* a known harness refusal message
  (Codex command output is raw program text and is never matched against these). The
  decision is made on the full output, before it is shortened, and is kept through merges.
- Codex shell / `apply_patch` / `exec` outputs that start with "exec command rejected by user" /
  "patch rejected by user" (no exit code and no error flag in the log) now count as refused and
  not applied instead of as successful edits; this is the only unflagged case. In both
  HANDOFF.md and the transcript, this text-only evidence is overridden by an explicit
  `success: true`, an error flag, a recorded exit code, or a structured completion of the same
  call (a `CommandExecution` / `FileChange` item with a final status such as `completed` or
  `failed`, with or without an exit code, or a `patch_apply_end` with a success flag),
  whichever record comes first. `in_progress` / `pending` items are not completions.
- A Codex `FileChange` item with a final status is the result of its `apply_patch` call:
  `completed` confirms the edit, `failed` lists it as failed, in both files (the transcript no
  longer also says "NO RESULT RECORDED"). A completed file change made inside a code-mode
  `exec` script (no matching call) is listed as a confirmed edit; before, only refused file
  changes were reported. Only an affirmative completion confirms: a file change with a
  missing, `pending`, `in_progress` or unknown status is an unconfirmed edit in HANDOFF.md
  and is labelled `NOT CONFIRMED` in the transcript.
- A Codex code-mode `exec` script that reports "Script failed" (directly or through `wait`) is
  now listed as a failing command in HANDOFF.md, as it already was in the transcript, even when
  the script's own printed output contains "Exit code: 0". Conversely, an `Exit code: N`
  printed by the script (after the wrapper's `Output:` line) no longer marks a
  "Script completed" result as failed in either file; only the wrapper header counts.
- `--redact` masks credential-bearing Codex argv items on the raw list, before shell joining
  or quoting, in both files: a whole assignment whose key names a password/secret/token/key
  (`DB_PASSWORD=abc' def`) keeps the key and loses the value, and the item after a credential
  flag (`--password VALUE`, `--api-key VALUE`) is masked whole. Argv lists inside JSON tool
  input get the same treatment; the script of `sh -c` stays shell text. The text patterns
  still run as a second pass.
- `--redact` also applies to the transcript; strings inside JSON are redacted before they are
  serialized, and `key=\"value\"` assignments inside JSON text are caught too.
- `--redact` masks quoted credential values (`password="two words"`)
  through their closing quote instead of stopping at the first space or separator, and masks
  string values stored under credential-named JSON keys (`{"password": ...}`) as a whole.
  A whole assignment inside shell quotes, as a shell-joined Codex argv item is written
  (`env 'DB_PASSWORD=abc def' make`, `"--api-key=a b"`), is masked through
  its closing quote, and an argv item that is a whole assignment is masked after `=`, spaces
  included. Quoted pieces glued to an unquoted credential value (`DB_PASSWORD=abc'def ghi'`) and
  backslash-escaped spaces are part of the value. Unquoted values still end at whitespace; values
  shorter than 6 characters (except separator values on config lines, below) and quoted prose such
  as `"Password: at least 8 characters"` are left alone.
- `--redact` reads shell scripts as shell words before the text patterns run (Codex `bash -lc`
  scripts, Claude Bash commands, commands echoed in output), so a credential value hidden
  behind quoting or separators is masked whole: `env 'DB_PASSWORD=abc'"'"' def' make`,
  `DB_PASSWORD=abc,def`, `--password 'two words'`, nested `bash -lc '...'` and heredoc lines. Lines
  with backslash-escaped quotes (a command shown in Python repr form, such as
  `['env \'DB_PASSWORD=abc\'"\'"\' def\' make']`) are also read unescaped, an unquoted value
  whose apostrophe opens a quote that is never closed (`DB_PASSWORD=abc' def`) is masked to the
  end of the line (or of its Markdown code span), and an apostrophe earlier in prose no longer
  makes a quoted assignment swallow the rest of the line.
- `--redact` masks the whole value of a line that is only a credential assignment, as in a
  `.env` / config file or a diff of one, commas and semicolons included: `DB_PASSWORD=apple;pie`,
  `+DB_PASSWORD=one,two`, `export API_TOKEN=apple;pie`, `  password: apple;pie`, also when the
  line is a quoted string in code. On such a line an unquoted value with a comma or semicolon
  between two other characters is masked from 3 characters on (`+DB_PASSWORD=a;b`, `password: a;b`,
  `"password": a;b`); other values still need 6. Shell commands with a blank after `;`, such as
  `DB_PASSWORD=x; make test`, keep `; make test`; a short list under a bare `token` key, such as
  `token: one,two` or `token: a,b`, and a literal there such as `token: false,` are kept. Under any
  other key a literal followed by a separator, such as `DB_PASSWORD=false;`,
  `DB_PASSWORD = false,`, `password: true,`, `API_KEY: true;` or `password: true, extra`, is
  masked, except `none` / `nil` with a single separator in a `key:` line, such as `password: none,`, and Python's
  `password=None,`, which stay readable; a literal alone (`DB_PASSWORD=false`, `password: true`)
  stays readable too. The first word of a YAML value that goes on after a blank is masked when
  it holds a separator (`password: apple;pie more`, `password: a;b more`). Password aliases
  count as credential keys: `pwd`, `pass`, `passphrase`, `passcode`, `credentials`, also with a
  prefix (`mysql_pwd`, `DB_PASS`) or as a quoted YAML key (`"password": apple;pie`, also inside
  a quoted string), and so do `signing_key` and `session_key`; ordinary words (`passport`,
  `bypass`, `PWD=/path`, `PASS: test-name`, `PASS: "suite one"`) are not, but `pass: "Lemon7"` at
  the start of a line (also with an escaped quote inside: `pass: "abcdef\"more"`), `PASS: a;b`
  (with a separator) and `PASS: "Lemon7"` (quoted, without blanks, 6 characters or more) are. Inside serialized JSON a
  quote escaped for the shell inside a quoted value (`password: \"abcdef\\\"more\"`, once or
  twice serialized) no longer ends the value. A value on the line after a credential flag or an
  empty assignment continued with a backslash (`docker login --password \` / `  VALUE`, also
  with trailing blanks, CRLF, or escaped inside serialized JSON) is masked too, including quoted
  values (also with an escaped quote inside, or an empty or blank first quoted piece with more of
  the word glued to it: `''Lemon7`, `" "Lemon7`, `' x'Lemon7`), values starting with a backslash
  escape in serialized text (`\Lemon7`, `\ Lemon7`, `\'Lemon7`), and added or removed diff lines (also indented, tab-indented, or with the
  marker glued to the value, even when the value starts with `-`, `[`, a quoted piece or an
  earlier `[REDACTED]` with more of the value attached). In serialized text (once or twice
  serialized) the value is decoded and read as one shell word: escaped blanks, JSON unicode
  escapes and glued quoted pieces are part of it (`prefix\ x`, `prefix"a b"`, `prefix" a"`,
  `prefix",a"`, `prefix''x`, `prefix" "x`, `prefix" !!!"`, `prefix'\x'`, `prefix'"x"'`, and
  punctuation-only pieces such as `prefix','x`, `prefix' + 'x` when no following quote
  looks like the end of a string in code). The word
  still ends where code around the text appears to take over: at a quote closing the string the
  text is in, at a quoted piece that holds only list or operator punctuation when the same quote
  comes again later on the same decoded line and plausibly closes the next string in code (not
  glued to a word, with no comment or `&&` / `||` command before it, and followed by list
  or argument punctuation or the end of the string, or by a blank after a gap that holds blanks;
  the next string in code: `abcdef', 'next'`,
  `abc' + 'def'`, `abc' -> 'def'`, `abcdef': 'value'`), or when a credential assignment follows it, and
  at a blank-only single-quoted piece when a single quote is open before the flag on its line,
  read with shell quoting (two quoted shell arguments; an apostrophe inside double quotes, as in
  `echo "don't"`, between two letters, as in `it's`, or a trailing possessive before a blank,
  also after punctuation, as in `users' docker`, `users': docker` or `users', docker`, does not
  count). A later quote that more likely opens a later shell argument or command, or ends an
  enclosing string, is not such a closing quote: the next string must not end in a blank or in
  closing punctuation (`db; echo '/tmp'`, `db | grep '.*'`, `db '--help'`, `db]'`, `db,'`, `db)'`),
  and one holding a blank must not be followed by a closing bracket that no bracket opened
  before it on the line (`db']`, `db')`; `['--password \
  abcdef', 'next item']` keeps), by
  list punctuation other than before another string or inside such a bracket, or, with a single
  quote open before the flag, by the end of the string (`'... prefix','Lemon7!xQ db'`); it must
  also follow a gap holding blanks or a `,` / `:` one (not `prefix'='Lemon7!xQ db'`,
  `prefix';'Lemon7!xQ db'`). The text before the blank is then masked as more of the value.
  Ambiguous forms remain: a serialized `prefix','Lemon7!xQ db'`, `prefix':'Lemon7!xQ db'`,
  `prefix', 'Lemon7!xQ db'` or `prefix' + 'Lemon7!xQ db'` ending the string with no quote open
  before the flag; the same followed by `,`, `;` or `.` (`prefix','Lemon7!xQ db',`,
  `prefix','Lemon7!xQ db';`); another string or more text after it
  (`prefix','Lemon7!xQ db', 'x'`, `prefix', 'Lemon7!xQ db', 'x'`); a one-word suffix such as
  `prefix','Lemon7!xQ'` or `prefix', 'Lemon7!xQ']`; a later quoted option value, assignment or
  redirection (`prefix','Lemon7!xQ db; curl --output='/tmp'`, `prefix','Lemon7!xQ db; echo >'/tmp'`);
  or `prefix','Lemon7!xQ db']` with a `[` still open earlier on the line. Each reads like code
  with a next string and still shows `Lemon7!xQ` (see README Limitations). The possessive fix covers
  `,` `:` `;` `.` `!` `?` followed by a blank; other punctuation after a possessive
  (`users') `, `users'] `) still leaks. Conversely, serialized continued code whose following
  string fails the same checks can lose that string's first word, for example
  `abcdef','next item']`, `abcdef','next item')`, `abcdef','next item,'`, `abcdef'='next item'`
  or `abcdef', 'next item'; echo ok`. After a diff marker and a blank a value may also start with `-`
  or `[`, and a mixed-case word such as `--Lemon7xQ` is not taken for an option. Literal
  backslashes in plain config values and in quoted assignments (`"DB_PASSWORD=abc\new-pass"`)
  stay part of the masked value. Credential key matching no longer slows down quadratically on
  long unbroken strings.
- The output writer opens and validates the destination directory once per run (the opened
  directory must be the one the path resolves to and, for hooks, inside the repository) and
  performs every later step through that descriptor (POSIX): target checks, the lock, the
  generated-file check and both writes. Swapping a parent directory mid-run cannot redirect
  either file.
- `HANDOFF-transcript.md` is in this repository's `.gitignore`; the README recommends excluding it.

### Rules
- `--full` cannot be combined with `--stdout` or `--list`; `--transcript-max-output` requires
  `--full`. `--hook --full` is accepted, but the transcript is skipped with a warning (hooks run
  under a deadline).

## 0.2.0

- Published on PyPI as `handoff-md` (the command stays `handoff`).
