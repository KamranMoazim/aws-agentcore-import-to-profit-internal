# Moving TrueMargin to a public repo

A step-by-step guide for making the public copy. [public-release.md](public-release.md) explains the rules and the scanner; this page is the checklist to follow on the day.

## Where things stand

| | |
| --- | --- |
| Private repo (stays private, keeps its history) | `KamranMoazim/aws-agentcore-import-to-profit-internal` |
| Public repo (to create) | `KamranMoazim/aws-agentcore-import-to-profit` |
| Scanner result on main today | remove 0, scrub 63, review 104. One scrub hit is this page, which is not copied, so the copy starts at 62 |

The public repo is a **copy, not a fork**. It starts with one fresh commit. None of the private history goes with it, because anything removed in a later commit is still readable in an earlier one.

## What gets copied

| Path | Goes public? | Changes before it goes |
| --- | --- | --- |
| `truemargin/`, `truemargin_stack/`, `lambdas/`, `agents/`, `db/`, `integrations/`, `policies/`, `web/`, `config/` | Yes | None expected |
| `app.py`, `cdk.json`, `Makefile`, `docker-compose.yml`, `requirements*.txt`, `pytest.ini` | Yes | None |
| `tests/` | Yes | Sandbox tokens, account IDs, emails and shop domains (see below) |
| `evals/` | Yes | Review the one email address the scan lists |
| `scripts/` | Yes | None |
| `docs/adr/`, `docs/diagrams/`, `docs/examples/` | Yes | None |
| `docs/articles/` (30 articles, covers, LinkedIn posts) | Yes | Delete the "[Before posting: ...]" line from each article |
| `docs/public-release.md` | Yes | It's part of day 30's story |
| `docs/testing.md`, `docs/articles/images/` | Yes | Screenshots cropped first (see testing.md) |
| `docs/test-runs/` | Your choice | The pytest summaries are fine. `aws-outputs.txt` is ignored by git and never goes |
| `PLAN.md`, `README.md` | Yes | Replace the private repo names |
| `docs/public-repo-migration.md` (this page) | **No** | It's your own runbook |
| Git history | **No** | Fresh `git init` |
| `cdk.out/`, `.build/`, `.env*`, `cdk.context.json`, `*.local.*`, `.venv/`, `__pycache__/` | **No** | Not tracked by git, so `git archive` leaves them out |

## What has to change (scrub, 62)

The scanner fails until all of these are gone.

| Where | Count | Change it to |
| --- | --- | --- |
| "[Before posting: ...]" line in each article | 30 | Delete the line |
| QuickBooks sandbox token fields in `tests/fixtures/quickbooks/` and `tests/support/qbo.py` | 21 | An obviously fake value, like `example-access-token` |
| Mercury sandbox token in `tests/support/mercury_fake.py` | 1 | `example-mercury-token` |
| EventBridge `account` field `111111111111` in the Shopify fixture | 6 | `111122223333` (AWS's documentation account) |
| Private repo names in `PLAN.md` | 4 | `aws-agentcore-import-to-profit`, and "CartLock" without the `-internal` repo name |

## What a person decides (review, 104)

These don't fail the scan, but each needs a look.

- **Email addresses (25).** Made-up supplier and forwarder names at `.com` and `.cn` domains that could belong to someone real. Change the domain to `.example`, for example `accounts@foshan-lianyi.example`.
- **Shop domains (12).** `*.myshopify.com` names. Change to a name you're sure nobody owns, or keep if the test needs the Shopify format and the name is clearly made up.
- **Integration fixtures (67).** Every one was written by hand or by a script in `scripts/`. Add a note near the top of each file that says so, such as `"_note": "synthetic, written by hand"`, and the scanner marks it keep.

## The steps

### 1. Create the public repo on GitHub

On github.com: New repository.

- Owner `KamranMoazim`, name `aws-agentcore-import-to-profit`, **Public**.
- Description: `TrueMargin: an importer's back office on AWS in 30 days, from the factory invoice to the real profit on each Shopify order.`
- Leave README, .gitignore and license **unticked**, so the repo is empty.

Pick a license before you push. There is none in the private repo. MIT is the usual choice for learning builds; without one, others can read the code but not reuse it.

### 2. Make the copy

On your Mac, in the private repo's folder:

```
git pull
mkdir -p ~/Desktop/pros/aws-agentcore-import-to-profit
git archive --format=tar HEAD | tar -x -C ~/Desktop/pros/aws-agentcore-import-to-profit
rm ~/Desktop/pros/aws-agentcore-import-to-profit/docs/public-repo-migration.md
```

### 3. Apply the changes

Make every change from the two tables above, in the copy only. Then run the scan on the copy (Docker, nothing to install):

```
cd ~/Desktop/pros/aws-agentcore-import-to-profit
docker run --rm -v "$PWD":/app -w /app python:3.13 python3 scripts/public_release.py --dry-run
```

Repeat until it ends with `remove 0, scrub 0`.

### 4. Run the tests on the copy

One test has to change first. `test_this_repo_has_no_keys_and_its_private_names_are_on_the_list` in `tests/unit/test_public_release.py` checks that PLAN.md still names the private repo, which is true in the private repo and must be false in the copy. In the copy, replace its two `plan` lines with one that checks no private repo name is left:

```
    assert not [h for h in hits if h.rule == "internal_repo"]
```

Fixture edits can break tests, so run the suite and `cdk synth` before anything is public. The CDK tests need Node, so the container installs it first:

```
docker compose up -d db
docker run --rm --network aws-agentcore-import-to-profit_default -e TRUEMARGIN_PG_DSN=postgresql://postgres:postgres@db:5432/truemargin_test -v "$PWD":/app -w /app python:3.13 sh -c "apt-get update -qq && apt-get install -y -qq nodejs npm > /dev/null && pip install -q -r requirements-dev.txt && python3 -m pytest -q && npx -y aws-cdk synth --quiet"
docker compose down
```

Expect what the private repo gets: about 2,488 passed and 3 skipped.

### 5. Commit and push

```
git init -b main
git add .
git commit -m "TrueMargin: an importer's back office on AWS in 30 days"
git remote add origin https://github.com/KamranMoazim/aws-agentcore-import-to-profit.git
git push -u origin main
```

Don't add the private repo as a remote of the copy.

### 6. Repo settings

- Settings, then Code security: turn on **Secret scanning** and **Push protection**.
- About (the gear on the repo page): add the topics `aws`, `bedrock`, `agentcore`, `cdk`, `postgresql`, `importing`, `ai-agents`.
- Branches: protect `main` so it can't be force-pushed.

### 7. After it's public

- Point the articles and LinkedIn posts at the public repo, never the private one.
- Keep working in the private repo. When something changes, copy just those files over with the same scan before each push.

## Checklist

- [ ] Public repo created, empty
- [ ] License chosen
- [ ] Copy made with `git archive`, this page removed from it
- [ ] Scan on the copy shows `remove 0, scrub 0`
- [ ] Review list gone through: emails, shop domains, fixture notes
- [ ] Tests pass on the copy
- [ ] One commit pushed to the public repo
- [ ] Secret scanning and push protection on
