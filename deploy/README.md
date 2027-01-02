# Auto-deploy

Every commit on `main` goes live by itself. `telegram-ai-digest-deploy.timer` (systemd user
timer, every 2 minutes) runs `deploy.sh`, which on a new commit:

1. builds `telegram-ai-digest:<sha>` from a deploy-only clone (`~/.telegram-ai-digest/repo`)
2. in that image: runs the tests, renders the fixture digest with no network and no secrets,
   checks the production `.env` has every setting the new code requires, and loads the WhatsApp script
3. runs new deploy steps (below)
4. installs `run.sh` and moves the `prod` tag to the new image

Cron runs `/opt/telegram-news-digest/run.sh prod`, so the next digest uses it. If anything fails,
`prod` stays where it was. A commit is tried 3 times, 30 minutes apart, then left until a newer one.

Not covered: the checks make no live Telegram or Claude call. Check the first digest after a
change to fetching or to the prompt.

## See deploys

```bash
tail ~/.telegram-ai-digest/deploy.log        # one line per outcome: "deployed <sha> ok", or why not
less ~/.telegram-ai-digest/build.log         # full output of the last pass
docker run --rm telegram-ai-digest:prod printenv DIGEST_GIT_COMMIT    # what the next digest runs
```

`deploy.log` holds only outcome lines because dev-poller reports each one to the dev group.

## Roll back

```bash
docker tag telegram-ai-digest:prod-previous telegram-ai-digest:prod
```

Any older `telegram-ai-digest:<sha>` works too. It holds until the next merge to `main`, so revert
the bad commit as well. Deploy steps are not undone.

## Retry a failed deploy now

```bash
rm ~/.telegram-ai-digest/deploy.failed
```

## When a change needs something done at deploy time

Say so in the PR by adding a file to `deploy/steps/`. Each runs once per server, in name order,
after the checks and before the new image goes live. Names of finished steps are in
`~/.telegram-ai-digest/steps.done`.

- `<issue>-<name>.sh`: runs by itself. It must be idempotent, because a failed step is retried, and
  safe for the old image, which stays live if it fails. It gets `$IMAGE` (the new image) and
  `$APP_DIR` (`/opt/telegram-news-digest`), has 5 minutes, and never overlaps a digest run. Back up
  what it changes. Example, for a change to the page navigation:

  ```bash
  set -e
  cp -a /opt/nginx/digest "$HOME/.telegram-ai-digest/backups/digest-$(date +%Y%m%d-%H%M%S)"
  docker run --rm --network none -v "$APP_DIR/.env:/app/.env:ro" -v /opt/nginx/digest:/var/www/digest \
    "$IMAGE" python digest.py --refresh-nav
  ```

- `<issue>-<name>.manual.md`: for what a person must do. The deploy stops and reports it. After
  doing it:

  ```bash
  bash ~/.telegram-ai-digest/repo/deploy/deploy.sh --step-done <file name>
  ```

A new required setting needs no step: the `.env` check stops the deploy until it is set.

## Install

`bash deploy/install.sh`, once, from a checkout of `main`. Cron must call `run.sh prod`.
