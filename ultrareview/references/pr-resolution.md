# Resolving a PR to correct review refs (read before reviewing any PR)

`ultrareview` reviews `base...head`. If you point it at a PR URL, or let it default to the local
checkout, every ref falls back (`repo=.`, `base=main`, `head=HEAD`) and the fleet reviews
`main...HEAD` of **whatever the local worktree currently holds** — not the PR. When local `main` is
stale (an ancestor of, or ahead of, the PR's real base), `base...head` becomes a **superset** of the
real diff and the fleet scores files that aren't in the PR, wasting large token budgets. Resolve the
real refs first — every time.

## The four steps

**1. Resolve refs from the PR itself (authoritative).**

For **GitHub** PRs (via `gh`):

```bash
REPO=owner/repo ; PID=<pr-id>
gh pr view "$PID" --repo "$REPO" --json baseRefOid,headRefOid,files \
  --jq '{base: .baseRefOid, head: .headRefOid}'
gh pr view "$PID" --repo "$REPO" --json files --jq '.files[].path' > pr_files.txt
```

For **Azure DevOps** PRs (via `az devops`, authenticated with `az login` or PAT). The PR's *last
iteration* carries the real refs:

```bash
ORG=https://dev.azure.com/<org>/ ; PROJ=<project> ; PID=<pr-id> ; REPO=<repo>
# last iteration -> its id (n), head (sourceRefCommit) and merge-base (commonRefCommit)
az devops invoke --organization "$ORG" --area git --resource pullRequestIterations \
  --route-parameters project=$PROJ repositoryId=$REPO pullRequestId=$PID \
  --http-method GET --api-version 7.1 -o json \
  --query "value[-1].{id:id, head:sourceRefCommit.commitId, base:commonRefCommit.commitId}"
# authoritative changed-file list for that iteration (iterationId=<n> is the id from above; compareTo=0 = whole PR)
az devops invoke --organization "$ORG" --area git --resource pullRequestIterationChanges \
  --route-parameters project=$PROJ repositoryId=$REPO pullRequestId=$PID iterationId=<n> \
  --http-method GET --api-version 7.1 --query-parameters '$compareTo=0' -o json \
  --query "changeEntries[].item.path" -o tsv | sed 's#^/##' > pr_files.txt
```

`base = commonRefCommit` / `baseRefOid` (the merge-base), `head = sourceRefCommit` / `headRefOid`
(the PR tip). **Never trust local `main` as the base.**

**2. Make local git contain the PR head.** The current worktree is usually on `main`, not the PR — so
file reads would show `main`'s versions, not the PR's. Add a worktree at the PR head:

```bash
git -C <repo> fetch origin <head-sha>
git -C <repo> worktree add /tmp/ur-<pid> <head-sha>
```

Run the driver with `--repo /tmp/ur-<pid>`. Remove the worktree (`git worktree remove`) when done.

**3. Pass structured refs.** `--mode branch --base <base-sha> --head <head-sha>
--changed-files-file pr_files.txt`. The driver reads the diff itself via `git diff base...head`; the
`--changed-files-file` is the authoritative list it cross-checks against.

**4. Verify scope BEFORE trusting findings.** The driver compares its derived `git diff --name-only
base...head` against `pr_files.txt` and **warns on mismatch**. Confirm there is **no** mismatch
warning (or the `diff-scope check OK` line is present). Manually: `git -C <repo> diff --name-only
<base>...<head>` must equal the PR file list. If a finding references a file not in the PR's diff,
the scope is wrong — stop and re-resolve.

## Three ways the wrong-diff fallback fires (all observed)

1. **Passing a PR URL (or a JSON string) as args.** Truthy but every field is `undefined` → all
   defaults → `main...HEAD` of the local checkout. Pass real `--base`/`--head`/`--changed-files-file`
   and confirm the driver's `== scope:` / `== changed files:` log shows YOUR refs, not `base=main
   head=HEAD … (0)`.
2. **Stale local `main`.** `main...HEAD` is only safe if local `main == ADO commonRefCommit`. It's
   often not. Always pass `base = commonRefCommit`.
3. **Version-specific API claims checked against the venv, not the pin.** A reviewer may flag a kwarg
   as unknown based on the installed `.venv` while the PR pins a different version where it's
   canonical. Verify such claims against the **pinned** dependency
   (`pip download --no-deps <pkg>==<pin> -d /tmp/x && unzip && grep`), not the live environment.

**General rule:** before acting on any automated review, cross-check that its findings reference files
actually in the PR's diff (authoritative = the ADO iteration change list), and self-verify each
finding in-tree before posting.
